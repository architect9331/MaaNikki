//! 运行/任务/节点级 Sentry Transaction 与 Span 生命周期管理。

use std::collections::{BTreeMap, HashMap};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::{Instant, SystemTime};

use sentry::protocol::SpanStatus;

use crate::commands::task_diagnostics::{self, RouteTelemetryStart, TaskEvidenceStart};
use crate::commands::types::ControllerInfo;
use crate::commands::utils::get_logs_dir;

use super::failure_report::{
    submit_failure_report, FailureEventConfig, FailureSignal, TaskFailureReport,
};
use super::route_logs::capture_route_telemetry_logs;
use super::{
    is_active, is_diagnostics_active, is_route_telemetry_active, TaskMeta, TELEMETRY_CONFIG,
};

/// 进行中的运行遥测状态，按 instance_id 索引。
pub(super) static RUNS: Mutex<BTreeMap<String, RunState>> = Mutex::new(BTreeMap::new());
/// 每次有运行或任务开始时递增。失败截图补采只允许在创建快照的 epoch
/// 内发布结果，因此后续任务无法污染前一个任务的证据。
pub(super) static EVIDENCE_EPOCH: AtomicU64 = AtomicU64::new(0);

/// 单个任务最多上报的节点数（失败节点与 `trace` 显式开启的节点共用这份预算）。
///
/// SDK 对单个 Transaction 有 1000 个 Span 的硬上限且超出后静默丢弃，
/// 这里与该上限对齐，避免本侧更早截断。
const MAX_TRACED_NODES_PER_TASK: u32 = 1000;

/// 单次整批运行的遥测状态。
pub(super) struct RunState {
    /// 单次整批运行的随机关联 ID，同时写入本地日志与 Sentry。
    run_id: String,
    /// 整批运行对应的 Transaction。
    transaction: sentry::TransactionOrSpan,
    /// 每个 SavedTask（maa_task_id）对应的 child Span。
    children: HashMap<i64, sentry::TransactionOrSpan>,
    /// 已提交任务的元数据（maa_task_id → 任务名与选项摘要）。
    metas: HashMap<i64, TaskMeta>,
    /// 各任务当前 pipeline 步骤的起点（maa_task_id → 节点 id 与开始时刻），用于算出在失败节点上卡了多久。
    last_steps: HashMap<i64, (i64, Instant)>,
    /// 各任务直接观测到的失败节点数（maa_task_id → 计数），用于失败事件摘要。
    failed_nodes: HashMap<i64, u32>,
    /// 各任务已上报的节点数（maa_task_id → 计数），用于限流。
    traced_nodes: HashMap<i64, u32>,
    /// 各外层任务第一个直接观测到的失败节点，用于按根因稳定分组。
    failure_signals: HashMap<i64, FailureSignal>,
    /// 各外层任务最后一个直接观测到的失败节点，作为终态上下文保留。
    terminal_failure_signals: HashMap<i64, FailureSignal>,
    /// 各外层任务的运行时间和可选文件边界。
    task_runtime: HashMap<i64, TaskRuntime>,
    /// 当前正在执行的外层 SavedTask id。
    ///
    /// Tasker 用单线程 AsyncRunner 串行执行 posted task，同一时刻至多一个，
    /// 因此嵌套 `Context::run_task` 中失败的节点可据此归属回外层任务的 Span。
    active_task: Option<i64>,
    /// Transaction 级 tag，在 finish 时通过临时 scope 应用（SDK 未提供直接设置 tag 的接口）。
    tags: BTreeMap<String, String>,
    /// 是否已有任务失败。
    has_failed: bool,
    /// 本次运行是否上报节点 Span。
    trace_nodes: bool,
    /// 本次运行创建时的项目与截图附件配置，避免运行中切换项目导致事件错配。
    event_config: FailureEventConfig,
}

struct TaskRuntime {
    started_at: Instant,
    started_wall_time: SystemTime,
    evidence_start: Option<TaskEvidenceStart>,
    route_telemetry_start: Option<RouteTelemetryStart>,
    evidence_isolated: bool,
    evidence_epoch: u64,
}

pub(super) fn evidence_isolated_for_ids<'a>(
    current_instance: &str,
    mut running_instances: impl Iterator<Item = &'a str>,
) -> bool {
    !running_instances.any(|running_id| running_id != current_instance)
}

/// 整批运行开始：创建 Transaction，并记录本次使用的 controller。
pub fn on_run_start(instance_id: &str, task_names: &[String], controller: Option<&ControllerInfo>) {
    if !is_active() {
        return;
    }

    // A new run may write to the same process-wide debug directory. Active tasks
    // compare this epoch at their terminal callback and omit ambiguous evidence.
    EVIDENCE_EPOCH.fetch_add(1, Ordering::SeqCst);
    let run_id = sentry::types::random_uuid().to_string();
    let event_config = TELEMETRY_CONFIG
        .lock()
        .ok()
        .and_then(|config| config.as_ref().map(FailureEventConfig::from))
        .unwrap_or_default();
    let trace_nodes = (sentry::types::random_uuid().as_bytes()[0] as f32) / 256.0
        < event_config.node_trace_sample_rate;
    let ctx = sentry::TransactionContext::new("mxu.task_run", "mxu.run");
    let transaction: sentry::TransactionOrSpan = sentry::start_transaction(ctx).into();
    transaction.set_data("run_id", run_id.clone().into());
    transaction.set_data("task_count", (task_names.len() as u64).into());
    if !task_names.is_empty() {
        transaction.set_data("tasks", task_names.join(",").into());
    }

    // controller 既写 data（事件详情可见）又留作 tag（Sentry 中可搜索 / 分组）
    let mut tags = BTreeMap::from([("run.id".to_string(), run_id.clone())]);
    if let Some(controller) = controller {
        for (key, value) in [
            ("controller.name", controller.name.as_deref()),
            ("controller.type", controller.type_name.as_deref()),
        ] {
            let Some(value) = value.filter(|s| !s.is_empty()) else {
                continue;
            };
            transaction.set_data(key, value.into());
            tags.insert(key.to_string(), value.to_string());
        }
    }

    if let Ok(mut runs) = RUNS.lock() {
        runs.insert(
            instance_id.to_string(),
            RunState {
                run_id: run_id.clone(),
                transaction,
                children: HashMap::new(),
                metas: HashMap::new(),
                last_steps: HashMap::new(),
                failed_nodes: HashMap::new(),
                traced_nodes: HashMap::new(),
                failure_signals: HashMap::new(),
                terminal_failure_signals: HashMap::new(),
                task_runtime: HashMap::new(),
                active_task: None,
                tags,
                has_failed: false,
                trace_nodes,
                event_config,
            },
        );
    }
    log::info!("[telemetry] run started run_id={run_id} instance_id={instance_id}");
}

/// 提交任务期间的元数据登记句柄，持有遥测状态锁。
pub struct PostingGuard {
    runs: std::sync::MutexGuard<'static, BTreeMap<String, RunState>>,
    instance_id: String,
}

impl PostingGuard {
    /// 登记一个刚提交的任务的任务名与选项摘要。
    pub fn register(&mut self, maa_task_id: i64, meta: TaskMeta) {
        if let Some(run) = self.runs.get_mut(&self.instance_id) {
            run.metas.insert(maa_task_id, meta);
        }
    }
}

/// 开始提交任务：让 post_task 与元数据登记处于同一临界区。
///
/// MaaFW 会在 `post_task` 返回后立刻在通知线程发出 `Tasker.Task.Starting`，
/// 若元数据尚未登记，该任务的 Span 就会丢失任务名。持锁提交可让回调线程短暂等待
/// （仅数毫秒，不阻塞任务执行），从而保证 Span 一定能取到元数据。
pub fn begin_posting(instance_id: &str) -> Option<PostingGuard> {
    if !is_active() {
        return None;
    }

    let runs = RUNS.lock().ok()?;
    if !runs.contains_key(instance_id) {
        return None;
    }
    Some(PostingGuard {
        runs,
        instance_id: instance_id.to_string(),
    })
}

/// 单个 SavedTask 开始：创建 child Span，description 用 interface 任务名。
///
/// Span 上会带 MaaFW 的 task id。它是进程内自增计数器、跨用户没有可比性，
/// 因此只作为 data 供人工比对用户日志包里的 `maafw.log`，不设成可搜索的 tag。
pub fn on_task_start(instance_id: &str, maa_task_id: i64) {
    if !is_active() {
        return;
    }

    let capture_evidence = if let Ok(mut runs) = RUNS.lock() {
        let evidence_isolated =
            evidence_isolated_for_ids(instance_id, runs.keys().map(String::as_str));
        // Starting any task supersedes every older screenshot settle window,
        // including tasks belonging to another application instance.
        let evidence_epoch = EVIDENCE_EPOCH
            .fetch_add(1, Ordering::SeqCst)
            .wrapping_add(1);
        if let Some(run) = runs.get_mut(instance_id) {
            let meta = run.metas.get(&maa_task_id).cloned().unwrap_or_default();
            if crate::commands::task_stats::is_graphics_coordination(&meta.name) {
                return;
            }
            let span: sentry::TransactionOrSpan =
                run.transaction.start_child("mxu.task", &meta.name).into();
            span.set_data("run_id", run.run_id.clone().into());
            span.set_data("task", meta.name.clone().into());
            span.set_data("task_id", maa_task_id.into());
            for (key, value) in &meta.options {
                span.set_data(&format!("option.{key}"), value.clone().into());
            }
            run.children.insert(maa_task_id, span);
            run.task_runtime.insert(
                maa_task_id,
                TaskRuntime {
                    started_at: Instant::now(),
                    started_wall_time: SystemTime::now(),
                    evidence_start: None,
                    route_telemetry_start: None,
                    evidence_isolated,
                    evidence_epoch,
                },
            );
            run.active_task = Some(maa_task_id);
            // 日志采集独立于截图附件采样；仅多实例并行时因证据无法可靠归属而跳过。
            evidence_isolated
        } else {
            false
        }
    } else {
        false
    };

    // Filesystem discovery can be slower than a state update, so do it without the
    // telemetry-state lock. The log prelude covers lines written
    // between the callback and this snapshot.
    if capture_evidence {
        let logs_dir = get_logs_dir();
        let evidence_start =
            is_diagnostics_active().then(|| task_diagnostics::capture_task_start(&logs_dir));
        let route_telemetry_start = is_route_telemetry_active()
            .then(|| task_diagnostics::capture_route_telemetry_start(&logs_dir));
        if let Ok(mut runs) = RUNS.lock() {
            if let Some(runtime) = runs
                .get_mut(instance_id)
                .and_then(|run| run.task_runtime.get_mut(&maa_task_id))
            {
                runtime.evidence_start = evidence_start;
                runtime.route_telemetry_start = route_telemetry_start;
            }
        }
    }
}

/// 节点级回调：按 PI v2.9.1 的 `focus.trace` 决定是否把节点结果挂成任务 Span 的 child Span。
///
/// `Node.PipelineNode.Failed` 默认上报：它在 MaaFW 的每个 pipeline 步骤上恰好成对出现一次，
/// 而 `Node.NextList.Failed` 每次截图未命中都会发一次，`Node.Action.Failed` 又拿不到识别卡死的情况。
/// 其余 `Node.*` 消息需资源作者在 `focus` 里显式写 `"trace": true`。
///
/// 由 tasker 的 context sink 调用，属于高频回调，因此先比较消息名再解析 JSON。
pub fn on_node_event(instance_id: &str, message: &str, details: &str) {
    // Starting 要记步骤起点、Failed 默认上报，两者必须解析；其余消息的 detail 可达数 KB
    // （Succeeded 带完整识别结果），只有 detail 里出现过 trace 才值得整串解析
    let needs_parse = matches!(
        message,
        "Node.PipelineNode.Starting" | "Node.PipelineNode.Failed"
    ) || (message.starts_with("Node.") && details.contains("\"trace\""));
    if !needs_parse {
        return;
    }

    if !is_active() {
        return;
    }

    let Ok(detail) = serde_json::from_str::<serde_json::Value>(details) else {
        return;
    };
    let Some(task_id) = detail.get("task_id").and_then(|v| v.as_i64()) else {
        return;
    };
    let node_id = detail.get("node_id").and_then(|v| v.as_i64());

    // 步骤起点与是否上报无关：步骤收尾时靠它算出在该节点上停留了多久
    if message == "Node.PipelineNode.Starting" {
        if let Some(node_id) = node_id {
            mark_step_start(instance_id, task_id, node_id);
        }
    }

    if !resolve_trace(&detail, message) {
        return;
    }
    record_node_event(instance_id, message, task_id, node_id, &detail);
}

/// 解析本条消息的有效 `trace`（PI v2.9.1）：`focus` 对象里显式给出则用之，否则用协议默认值。
///
/// 默认仅 `Node.PipelineNode.Failed` 为 true，其余 `Node.*` 需显式开启。
fn resolve_trace(detail: &serde_json::Value, message: &str) -> bool {
    detail
        .get("focus")
        .and_then(|focus| focus.get(message))
        .and_then(|entry| entry.get("trace"))
        .and_then(|v| v.as_bool())
        .unwrap_or(message == "Node.PipelineNode.Failed")
}

/// 记录某任务当前 pipeline 步骤的起点。
fn mark_step_start(instance_id: &str, task_id: i64, node_id: i64) {
    let Ok(mut runs) = RUNS.lock() else {
        return;
    };
    let Some(run) = runs.get_mut(instance_id) else {
        return;
    };
    // 嵌套任务可能没有对应的结束事件，只保留最近的步骤起点。
    const MAX_STEP_STARTS: usize = 64;
    if run.last_steps.len() >= MAX_STEP_STARTS && !run.last_steps.contains_key(&task_id) {
        if let Some((&oldest, _)) = run.last_steps.iter().min_by_key(|(_, (_, start))| *start) {
            run.last_steps.remove(&oldest);
        }
    }
    run.last_steps.insert(task_id, (node_id, Instant::now()));
}

/// 为一个需要上报的节点事件建一条 child Span 并立刻收尾。
///
/// 是否上报由 `focus.trace` 决定（`focus` 与 `details.name` 同节点）。Span 名沿用 2.9.1 前逻辑：
/// `Node.PipelineNode.*` 若有 `node_details.name`（已命中并执行）优先用之，否则用搜 `next`
/// 的当前节点 `details.name`。因此 Span 名与配置了 `trace` 的节点在命中场景下可不一致。
///
/// `node_details` 亦用于区分失败阶段；有命中时把搜 next 的当前节点写入 `search_node`。
fn record_node_event(
    instance_id: &str,
    message: &str,
    task_id: i64,
    node_id: Option<i64>,
    detail: &serde_json::Value,
) {
    let search_node = detail
        .get("name")
        .and_then(|v| v.as_str())
        .filter(|n| !n.is_empty());
    let hit_node = message
        .starts_with("Node.PipelineNode.")
        .then(|| {
            detail
                .get("node_details")
                .and_then(|d| d.get("name"))
                .and_then(|v| v.as_str())
                .filter(|n| !n.is_empty())
        })
        .flatten();
    let Some(node) = hit_node.or(search_node) else {
        return;
    };
    // 失败落在哪一阶段：命中节点后动作执行失败，还是 next 列表在 reco_timeout 内始终未命中
    let stage = (message == "Node.PipelineNode.Failed").then(|| {
        if hit_node.is_some() {
            "action"
        } else {
            "recognition"
        }
    });

    let Ok(mut runs) = RUNS.lock() else {
        return;
    };
    let Some(run) = runs.get_mut(instance_id) else {
        return;
    };

    // `Context::run_task` 的子 pipeline 会新发 task_id，回调里的 id 未登记过时归属到当前活跃的外层任务，
    // 否则 FailureCollector 这类「子任务失败但吞掉」的流程只剩汇总节点能上报，看不到真正的根因节点
    let owner_id = if run.children.contains_key(&task_id) {
        task_id
    } else {
        match run.active_task {
            Some(id) if run.children.contains_key(&id) => id,
            _ => return,
        }
    };

    // 只有步骤收尾消息才结算耗时：步骤中途的消息若把起点取走，真正的步骤结果就算不出时长了。
    // 另外 node_id 对不上也不结算，宁可不写也不写错
    let duration_ms = matches!(
        message,
        "Node.PipelineNode.Succeeded" | "Node.PipelineNode.Failed"
    )
    .then(|| {
        run.last_steps
            .remove(&task_id)
            .filter(|(id, _)| Some(*id) == node_id)
            .map(|(_, started)| started.elapsed().as_millis() as u64)
    })
    .flatten();
    // 冗余任务名，否则 Sentry 侧无法把节点 Span 归属到具体任务（span 查询不能沿父子关系向上过滤）
    let task_name = run
        .metas
        .get(&owner_id)
        .map(|meta| meta.name.clone())
        .unwrap_or_default();

    // 失败事件摘要不依赖 trace Span 的数量预算；即使 Span 已达上限，仍保留根因和终态信号。
    if let Some(stage) = stage {
        *run.failed_nodes.entry(owner_id).or_insert(0) += 1;
        retain_failure_signals(
            &mut run.failure_signals,
            &mut run.terminal_failure_signals,
            owner_id,
            FailureSignal {
                node: node.to_string(),
                stage: stage.to_string(),
                source_task_id: task_id,
                node_id,
                duration_ms,
            },
        );
    }

    if !run.trace_nodes || !is_diagnostics_active() {
        return;
    }

    let count = run.traced_nodes.entry(owner_id).or_insert(0);
    *count += 1;
    if *count > MAX_TRACED_NODES_PER_TASK {
        return;
    }

    let Some(task_span) = run.children.get(&owner_id) else {
        return;
    };

    let span = task_span.start_child("mxu.node", node);
    span.set_status(if message.ends_with(".Failed") {
        SpanStatus::InternalError
    } else {
        SpanStatus::Ok
    });
    span.set_data("message", message.into());
    if hit_node.is_some() {
        if let Some(search_node) = search_node {
            span.set_data("search_node", search_node.into());
        }
    }
    if let Some(stage) = stage {
        span.set_data("stage", stage.into());
    }
    if !task_name.is_empty() {
        span.set_data("task", task_name.into());
    }
    // 嵌套 `Context::run_task` 时这是子 pipeline 的 id，与父 Span 上的外层任务不同
    span.set_data("task_id", task_id.into());
    if let Some(node_id) = node_id {
        span.set_data("node_id", node_id.into());
    }
    if let Some(duration_ms) = duration_ms {
        span.set_data("duration_ms", duration_ms.into());
    }
    span.finish();
}

fn retain_failure_signals(
    roots: &mut HashMap<i64, FailureSignal>,
    terminals: &mut HashMap<i64, FailureSignal>,
    owner_id: i64,
    signal: FailureSignal,
) {
    roots.entry(owner_id).or_insert_with(|| signal.clone());
    terminals.insert(owner_id, signal);
}

/// 单个 SavedTask 结束：为 child Span 打结果并 finish。
pub fn on_task_finished(instance_id: &str, maa_task_id: i64, success: bool) {
    if !is_active() {
        return;
    }

    let (report, route_telemetry_ctx) = if let Ok(mut runs) = RUNS.lock() {
        if let Some(run) = runs.get_mut(instance_id) {
            let task = run.metas.remove(&maa_task_id).unwrap_or_default();
            if crate::commands::task_stats::is_graphics_coordination(&task.name) {
                return;
            }
            if !success {
                run.has_failed = true;
            }
            let runtime = run.task_runtime.remove(&maa_task_id);
            run.last_steps.clear();
            let failed_node_count = run.failed_nodes.remove(&maa_task_id).unwrap_or(0);
            run.traced_nodes.remove(&maa_task_id);
            let failure = run.failure_signals.remove(&maa_task_id);
            let terminal_failure = run.terminal_failure_signals.remove(&maa_task_id);
            if run.active_task == Some(maa_task_id) {
                run.active_task = None;
            }
            let trace_context = run
                .children
                .get(&maa_task_id)
                .map(|span| span.get_trace_context());
            if let Some(span) = run.children.remove(&maa_task_id) {
                if is_diagnostics_active() {
                    span.set_data("result", if success { "success" } else { "failure" }.into());
                    span.set_status(if success {
                        sentry::protocol::SpanStatus::Ok
                    } else {
                        sentry::protocol::SpanStatus::InternalError
                    });
                    span.finish();
                }
            }

            let (
                duration_ms,
                started_wall_time,
                evidence_start,
                route_telemetry_start,
                evidence_isolated,
                evidence_epoch,
            ) = runtime
                .map(|runtime| {
                    (
                        Some(runtime.started_at.elapsed().as_millis() as u64),
                        Some(runtime.started_wall_time),
                        runtime.evidence_start,
                        runtime.route_telemetry_start,
                        runtime.evidence_isolated,
                        runtime.evidence_epoch,
                    )
                })
                .unwrap_or((
                    None,
                    None,
                    None,
                    None,
                    true,
                    EVIDENCE_EPOCH.load(Ordering::SeqCst),
                ));

            let route_ctx = route_telemetry_start
                .filter(|_| evidence_isolated && is_route_telemetry_active())
                .map(|start| {
                    (
                        start,
                        run.run_id.clone(),
                        task.name.clone(),
                        trace_context.as_ref().map(|c| c.trace_id),
                        trace_context.as_ref().map(|c| c.span_id),
                    )
                });

            let failure_report = if success || !is_diagnostics_active() {
                None
            } else {
                Some(TaskFailureReport {
                    run_id: run.run_id.clone(),
                    maa_task_id,
                    task,
                    duration_ms,
                    started_wall_time,
                    failure,
                    terminal_failure,
                    pretask_message: None,
                    failed_node_count,
                    trace_context,
                    tags: run.tags.clone(),
                    event_config: run.event_config.clone(),
                    evidence_start,
                    evidence_isolated,
                    evidence_epoch,
                })
            };
            (failure_report, route_ctx)
        } else {
            (None, None)
        }
    } else {
        (None, None)
    };

    if let Some((route_start, run_id, task_name, trace_id, span_id)) = route_telemetry_ctx {
        let records = task_diagnostics::read_route_telemetry_records(&route_start);
        if !records.is_empty() {
            capture_route_telemetry_logs(
                &records,
                &run_id,
                maa_task_id,
                &task_name,
                trace_id,
                span_id,
            );
        }
    }

    if let Some(report) = report {
        submit_failure_report(report);
    }
}

/// 整批运行结束：finish Transaction。
pub fn on_run_finished(instance_id: &str) {
    finish_run(instance_id, None);
}

/// 用户取消 / 停止：以 cancelled 结束 Transaction。
pub fn on_run_cancelled(instance_id: &str) {
    finish_run(instance_id, Some(SpanStatus::Cancelled));
}

/// Span / Transaction 的 `result` data 文案，与其状态保持一致。
fn result_label(status: SpanStatus) -> &'static str {
    match status {
        SpanStatus::Ok => "success",
        SpanStatus::Cancelled => "cancelled",
        _ => "failure",
    }
}

/// 结束一次运行：未 finish 的 child 一并收尾，再 finish Transaction。
pub(super) fn finish_run(instance_id: &str, forced_status: Option<SpanStatus>) {
    let Ok(mut runs) = RUNS.lock() else {
        return;
    };
    let Some(mut run) = runs.remove(instance_id) else {
        return;
    };

    if !is_diagnostics_active() {
        return;
    }

    // 收尾未完成的 child（如取消时仍在运行的任务）
    let pending: Vec<i64> = run.children.keys().copied().collect();
    for id in pending {
        if let Some(span) = run.children.remove(&id) {
            let status = forced_status.unwrap_or(SpanStatus::Cancelled);
            span.set_status(status);
            span.set_data("result", result_label(status).into());
            span.finish();
        }
    }

    let status = forced_status.unwrap_or(if run.has_failed {
        SpanStatus::InternalError
    } else {
        SpanStatus::Ok
    });
    run.transaction.set_status(status);
    run.transaction
        .set_data("result", result_label(status).into());

    // Transaction 的 tag 只能来自 finish 时当前 scope，故用临时 scope 承载本次运行的 tag
    let tags = std::mem::take(&mut run.tags);
    let transaction = run.transaction;
    sentry::with_scope(
        |scope| {
            for (key, value) in tags {
                scope.set_tag(&key, value);
            }
        },
        || transaction.finish(),
    );
}
