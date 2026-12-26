//! 匿名遥测（数据埋点）模块
//!
//! 基于 Sentry Rust SDK，向资源作者在 `interface.json` 的 `telemetry.sentry.dsn`
//! 指定的 Sentry 项目上报崩溃与任务运行统计。
//!
//! 设计要点：
//! - DSN 仅来自 interface.json 的 `telemetry.sentry.dsn`；空 DSN 或未开启时不初始化、不上报。
//! - 初始化发生在 Tauri `setup()`（早于前端），使 WebView 起来之前的崩溃也能覆盖。
//! - 用户开关（帮助改进软件）与构建期闸门（调试 / 开发版本）都在本模块判定。
//! - `send_default_pii = false`；结构化日志与截图附件均随现有“帮助改进软件”开关启停。
//! - 网络：SDK 后台异步发送、队列有界，不阻塞主流程；`shutdown_timeout` 设小值避免退出卡顿。
//! - 事件模型：一次进程运行 = 一个 Session（Release Health），
//!   一次整批运行 = 一个 Transaction，每个 SavedTask = 一个 child Span，
//!   每个需要上报的 pipeline 节点 = 该任务 Span 下的一个 child Span。
//! - 节点是否上报由 PI v2.9.1 的 `focus.trace` 决定：失败节点默认报，其余消息需显式开启。
//! - 外层 SavedTask 终态失败时再产生一条可聚类的 Error Event，并可附任务级诊断证据。

mod failure_report;
mod hardware;
mod route_logs;
mod spans;

use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::Duration;

use sentry::protocol::SpanStatus;
use serde::Deserialize;

use crate::commands::AppConfigState;

pub use failure_report::{
    begin_pretask, capture_library_load_failure, on_pretask_failed, PretaskTelemetry,
};
pub use spans::{
    begin_posting, on_node_event, on_run_cancelled, on_run_finished, on_run_start,
    on_task_finished, on_task_start, PostingGuard,
};

/// Sentry 客户端守卫；持有期间遥测生效，置为 None 即关闭并 flush。
static TELEMETRY_GUARD: Mutex<Option<sentry::ClientInitGuard>> = Mutex::new(None);
/// 最近一次初始化配置，供运行时重新开启使用。
pub(super) static TELEMETRY_CONFIG: Mutex<Option<TelemetryInitConfig>> = Mutex::new(None);
/// 错误与运行诊断开关（崩溃、任务 Span、失败事件与截图）。
pub(super) static DIAGNOSTICS_ENABLED: AtomicBool = AtomicBool::new(true);
/// Revoking consent invalidates existing workers even if immediately re-enabled.
pub(super) static DIAGNOSTICS_CONSENT_EPOCH: AtomicU64 = AtomicU64::new(0);
/// 路线与坐标调优遥测开关（航点偏移、脱困与采集交互统计）。
static ROUTE_TELEMETRY_ENABLED: AtomicBool = AtomicBool::new(true);

/// 前端传入的初始化配置（camelCase 对应 invoke 参数）。
#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TelemetryInitConfig {
    /// Sentry DSN；空字符串表示不启用。
    pub dsn: String,
    /// 是否启用错误与运行诊断（用户 opt-in 且非调试版）。
    pub enabled: bool,
    /// 是否启用路线与坐标调优遥测（默认开启）。
    #[serde(default = "default_true")]
    pub route_telemetry_enabled: bool,
    /// release：MXU@<mxuVersion>+<appName>@<appVersion>。
    pub release: String,
    /// 环境标签，如 stable/beta/production。
    pub environment: String,
    /// 是否启用性能 / 事务上报。
    pub tracing: bool,
    /// 事务采样率 0~1。
    pub traces_sample_rate: f32,
    /// 节点 Span 按运行采样 0~1；任务级 Span 不受影响，用于统计成功率。
    #[serde(default = "default_sample_rate")]
    pub node_trace_sample_rate: f32,
    /// 失败截图附件独立采样率 0~1；Error Event 与结构化日志不受此值影响。
    #[serde(default = "default_sample_rate")]
    pub failure_attachments_sample_rate: f32,
    /// Optional private screenshot store. Empty preserves the generic Sentry transport.
    #[serde(default)]
    pub failure_upload_endpoint: String,
    /// 资源项目名（interface.name）。
    pub app_name: String,
    /// 资源项目版本（interface.version）。
    pub app_version: String,
    /// MXU 本体版本。
    pub mxu_version: String,
}

/// 单个 SavedTask 的遥测元数据，由前端在提交任务时给出。
#[derive(Debug, Clone, Default)]
pub struct TaskMeta {
    /// interface 任务名，作为 Span 的 description。
    pub name: String,
    /// 已脱敏的选项摘要。
    pub options: BTreeMap<String, String>,
}

const fn default_sample_rate() -> f32 {
    1.0
}

const fn default_true() -> bool {
    true
}

fn any_telemetry_enabled(config: &TelemetryInitConfig) -> bool {
    config.enabled || config.route_telemetry_enabled
}

fn sync_feature_flags(config: &TelemetryInitConfig) {
    set_diagnostics_enabled(config.enabled);
    ROUTE_TELEMETRY_ENABLED.store(config.route_telemetry_enabled, Ordering::SeqCst);
}

fn set_diagnostics_enabled(enabled: bool) {
    if DIAGNOSTICS_ENABLED.swap(enabled, Ordering::SeqCst) && !enabled {
        DIAGNOSTICS_CONSENT_EPOCH.fetch_add(1, Ordering::SeqCst);
        failure_report::pending_failure_workers().cancel_all();
    }
}

/// 遥测是否处于激活状态（已初始化且客户端存在）。
pub fn is_active() -> bool {
    TELEMETRY_GUARD.lock().map(|g| g.is_some()).unwrap_or(false)
}

/// 错误与运行诊断是否处于激活状态。
pub fn is_diagnostics_active() -> bool {
    is_active() && DIAGNOSTICS_ENABLED.load(Ordering::Relaxed)
}

/// 路线与坐标调优遥测是否处于激活状态。
pub fn is_route_telemetry_active() -> bool {
    is_active() && ROUTE_TELEMETRY_ENABLED.load(Ordering::Relaxed)
}

/// 启动期初始化，在 Tauri `setup()` 中调用（interface / config 加载之后）。
///
/// 相比等前端 `telemetry_init`，这里能覆盖 WebView2 缺失、interface 解析失败等
/// 启动即崩的场景；同时 Session 会挂在主线程 hub 上，退出时才能正确收尾。
pub fn init_at_startup(app_config: &AppConfigState) {
    // 无论是否启用都记录：用户反馈问题时可凭这行在 Sentry 后台按 user.id 定位
    log::info!(
        "[telemetry] 匿名机器 ID (Sentry user.id) = {}",
        hardware::machine_id()
    );

    let Some(config) = build_startup_config(app_config) else {
        log::info!("[telemetry] interface 未声明 telemetry.sentry.dsn，跳过初始化");
        return;
    };

    if is_blocked_by_build(&config.app_version) {
        log::info!("[telemetry] 调试 / 开发版本，跳过初始化（MXU_TELEMETRY_FORCE=1 可放行）");
        return;
    }

    sync_feature_flags(&config);
    cache_config(config.clone());

    if !any_telemetry_enabled(&config) || config.dsn.trim().is_empty() {
        log::info!("[telemetry] 用户未开启，跳过初始化");
        return;
    }

    do_init(&config);
}

/// 从已加载的 interface + config 组装初始化参数；未声明 DSN 时返回 None。
fn build_startup_config(app_config: &AppConfigState) -> Option<TelemetryInitConfig> {
    let project_interface = app_config
        .project_interface
        .lock()
        .ok()
        .and_then(|pi| pi.clone())?;

    let sentry_cfg = project_interface.get("telemetry")?.get("sentry")?;
    let dsn = sentry_cfg.get("dsn")?.as_str()?.trim().to_string();
    if dsn.is_empty() {
        return None;
    }

    let app_name = project_interface
        .get("name")
        .and_then(|v| v.as_str())
        .unwrap_or_default()
        .to_string();
    let app_version = project_interface
        .get("version")
        .and_then(|v| v.as_str())
        .unwrap_or("0.0.0")
        .to_string();

    // 用户开关缺省视为开启，与前端 `helpImproveSoftware ?? true` 一致
    let (enabled, route_telemetry_enabled, channel) = {
        let config = app_config.config.lock().ok()?;
        let settings = config.get("settings");
        let enabled = settings
            .and_then(|s| s.get("helpImproveSoftware"))
            .and_then(|v| v.as_bool())
            .unwrap_or(true);
        let route_telemetry_enabled = settings
            .and_then(|s| s.get("helpImproveRouteTelemetry"))
            .and_then(|v| v.as_bool())
            .unwrap_or(true);
        let channel = settings
            .and_then(|s| s.get("mirrorChyan"))
            .and_then(|m| m.get("channel"))
            .and_then(|v| v.as_str())
            .unwrap_or("production")
            .to_string();
        (enabled, route_telemetry_enabled, channel)
    };

    let mxu_version = env!("CARGO_PKG_VERSION").to_string();

    Some(TelemetryInitConfig {
        dsn,
        enabled,
        route_telemetry_enabled,
        release: format!("MXU@{mxu_version}+{app_name}@{app_version}"),
        environment: sentry_cfg
            .get("environment")
            .and_then(|v| v.as_str())
            .map(str::to_string)
            .unwrap_or(channel),
        tracing: sentry_cfg
            .get("tracing")
            .and_then(|v| v.as_bool())
            .unwrap_or(true),
        traces_sample_rate: sentry_cfg
            .get("traces_sample_rate")
            .and_then(|v| v.as_f64())
            .unwrap_or(1.0) as f32,
        node_trace_sample_rate: sentry_cfg
            .get("node_trace_sample_rate")
            .and_then(|v| v.as_f64())
            .unwrap_or(1.0) as f32,
        failure_attachments_sample_rate: sentry_cfg
            .get("failure_attachments_sample_rate")
            .and_then(|v| v.as_f64())
            .unwrap_or(1.0) as f32,
        failure_upload_endpoint: sentry_cfg
            .get("failure_upload_endpoint")
            .and_then(|v| v.as_str())
            .unwrap_or_default()
            .to_string(),
        app_name,
        app_version,
        mxu_version,
    })
}

/// 构建期闸门：调试 / 开发版本一律不上报，`MXU_TELEMETRY_FORCE=1` 用于本地联调放行。
fn is_blocked_by_build(app_version: &str) -> bool {
    if std::env::var("MXU_TELEMETRY_FORCE").is_ok_and(|v| v == "1") {
        return false;
    }
    cfg!(debug_assertions) || is_debug_version(app_version)
}

/// 资源项目版本是否为非正式版本，与前端 `isDebugVersion` 保持一致。
fn is_debug_version(version: &str) -> bool {
    if version.is_empty() {
        return false;
    }
    if version == "DEBUG_VERSION" {
        return true;
    }

    let normalized = version.trim_start_matches(['v', 'V']);

    if let Ok(parsed) = semver::Version::parse(normalized) {
        if parsed.pre.is_empty() {
            return false;
        }
        // 仅 beta / rc 属于对外预发布，其余（ci.123、alpha.1 等）按调试版处理
        return !parsed
            .pre
            .as_str()
            .split('.')
            .any(|tag| tag == "beta" || tag == "rc");
    }

    // 与前端一致：无法解析的版本不额外限制，也不以 1.0.0 为最低版本。
    false
}

/// 缓存初始化参数，供运行时开关复用。
fn cache_config(config: TelemetryInitConfig) {
    if let Ok(mut slot) = TELEMETRY_CONFIG.lock() {
        *slot = Some(config);
    }
}

/// 前端校正遥测配置；启动期已初始化时仅更新缓存与开关，不重复建客户端。
#[tauri::command]
pub fn telemetry_init(config: TelemetryInitConfig) {
    // 二次 sentry::init 会建出第二个 client 与第二条 Session，因此这里只做校正
    if is_active() {
        sync_feature_flags(&config);
        let should_keep = any_telemetry_enabled(&config);
        cache_config(config);
        if !should_keep {
            shutdown_telemetry_client();
        }
        return;
    }

    // 兜底：启动期初始化未成功（如 interface.json 读不到）时允许迟到初始化，
    // 闸门与启动期共用，避免调试版从这条路绕过
    if is_blocked_by_build(&config.app_version) {
        log::info!("[telemetry] 调试 / 开发版本，跳过初始化（MXU_TELEMETRY_FORCE=1 可放行）");
        return;
    }

    sync_feature_flags(&config);
    cache_config(config.clone());

    if !any_telemetry_enabled(&config) || config.dsn.trim().is_empty() {
        log::info!("[telemetry] 未启用或缺少 DSN，跳过初始化");
        return;
    }

    do_init(&config);
}

/// 运行时切换遥测子开关（错误与运行诊断 / 路线与坐标调优）。
#[tauri::command]
pub fn telemetry_set_enabled(enabled: bool, route_telemetry_enabled: Option<bool>) {
    let mut cached = TELEMETRY_CONFIG.lock().ok().and_then(|c| c.clone());
    let route_enabled = route_telemetry_enabled.unwrap_or_else(|| {
        cached
            .as_ref()
            .map(|c| c.route_telemetry_enabled)
            .unwrap_or(ROUTE_TELEMETRY_ENABLED.load(Ordering::Relaxed))
    });
    set_diagnostics_enabled(enabled);
    ROUTE_TELEMETRY_ENABLED.store(route_enabled, Ordering::SeqCst);
    if let Some(cfg) = cached.as_mut() {
        cfg.enabled = enabled;
        cfg.route_telemetry_enabled = route_enabled;
        cache_config(cfg.clone());
    }

    if enabled || route_enabled {
        // 已激活则无需重复初始化
        if is_active() {
            return;
        }
        if let Some(cfg) = cached {
            if !cfg.dsn.trim().is_empty() && !is_blocked_by_build(&cfg.app_version) {
                do_init(&cfg);
            }
        }
        return;
    }

    shutdown_telemetry_client();
}

fn shutdown_telemetry_client() {
    failure_report::FAILURE_WORKERS_CLOSING.store(true, Ordering::SeqCst);
    let _send_guard = failure_report::FAILURE_EVENT_SEND_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    // 用户主动关闭后不得再发送排队中的事件或附件。
    failure_report::pending_failure_workers().cancel_all();
    // 先正常结束 Session，否则它会一直挂着并最终被判为 abnormal，拉低 crash-free 率
    if is_active() {
        sentry::end_session_with_status(sentry::protocol::SessionStatus::Exited);
    }
    // 关闭：丢弃守卫（close 会 flush 并使后续 capture 变为 no-op）
    if let Ok(mut slot) = TELEMETRY_GUARD.lock() {
        *slot = None;
    }
    // 清理进行中的运行状态，避免悬挂事务
    if let Ok(mut runs) = spans::RUNS.lock() {
        runs.clear();
    }
}

/// 应用退出收尾：结束悬挂的 Transaction 与 Session，并 flush 队列。
///
/// 由 `RunEvent::Exit` 调用。最小化到托盘不算退出，不在那里收尾。
pub fn on_app_exit() {
    if !is_active() {
        return;
    }

    failure_report::FAILURE_WORKERS_CLOSING.store(true, Ordering::SeqCst);

    // 退出时仍在跑的整批运行按取消收尾，避免整条 Transaction 丢失
    let pending: Vec<String> = spans::RUNS
        .lock()
        .map(|runs| runs.keys().cloned().collect())
        .unwrap_or_default();
    for instance_id in pending {
        spans::finish_run(&instance_id, Some(SpanStatus::Cancelled));
    }

    let workers = failure_report::pending_failure_workers();
    let workers_completed = workers.wait_until_idle(failure_report::FAILURE_WORKER_DRAIN_TIMEOUT);
    let _send_guard = failure_report::FAILURE_EVENT_SEND_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    // Worker 超时后保留 Error Event，日志与截图证据会明确标记为不可用。发送锁保证后台线程
    // 无法在这里与 guard 释放交错，也不会产生重复事件。
    let fallback_reports = workers.drain();
    let fallback_count = fallback_reports.len();
    for report in fallback_reports {
        failure_report::capture_failure_event(
            report,
            None,
            failure_report::FailureAttachmentOutcome::Omitted {
                status: "shutdown_fallback",
                detail: "evidence worker did not finish before telemetry shutdown".to_string(),
                selected_raw_bytes: None,
                bundle_bytes: None,
            },
        );
    }

    sentry::end_session_with_status(sentry::protocol::SessionStatus::Exited);

    // 丢弃守卫触发 flush（上限为 shutdown_timeout）
    if let Ok(mut slot) = TELEMETRY_GUARD.lock() {
        *slot = None;
    }
    log::info!(
        "[telemetry] 已结束 Session 并 flush workers_completed={} fallback_events={}",
        workers_completed,
        fallback_count
    );
}

/// 实际执行 Sentry 初始化并配置 scope。
fn do_init(config: &TelemetryInitConfig) {
    if let Err(err) = config.dsn.parse::<sentry::types::Dsn>() {
        log::warn!("[telemetry] DSN 解析失败: {err}");
        return;
    }

    let traces_sample_rate = if config.tracing {
        config.traces_sample_rate.clamp(0.0, 1.0)
    } else {
        0.0
    };

    failure_report::pending_failure_workers().cancel_all();
    failure_report::FAILURE_WORKERS_CLOSING.store(false, Ordering::SeqCst);

    let options = sentry::ClientOptions::new()
        .dsn(&config.dsn)
        .release(config.release.clone())
        .environment(config.environment.clone())
        .traces_sample_rate(traces_sample_rate)
        // 任务失败日志走 Sentry Logs；截图附件使用独立采样率。
        .enable_logs(true)
        .before_send(failure_report::scrub_event_before_send)
        .before_send_log(failure_report::preserve_diagnostic_log_trace_id)
        // 隐私：不采集用户 IP、请求头等 PII
        .send_default_pii(false)
        // 隐私：不上报电脑名；留空时 SDK 会自动填入主机名
        .server_name("anonymous")
        // Session（Release Health）：一次进程运行一条，init 时自动开始
        .auto_session_tracking(true)
        .session_mode(sentry::SessionMode::Application)
        // 网络差时退出不长时间阻塞（退出路径还要清理 agent 子进程）
        .shutdown_timeout(Duration::from_secs(1));
    let guard = sentry::init(options);

    if let Ok(mut slot) = TELEMETRY_GUARD.lock() {
        *slot = Some(guard);
    }

    configure_scope(config);
    log::info!("[telemetry] 已初始化 (release={})", config.release);
}

/// 配置全局 scope：匿名用户、版本 tag、硬件 context。
fn configure_scope(config: &TelemetryInitConfig) {
    let hw = hardware::collect_hardware();

    sentry::configure_scope(|scope| {
        scope.set_user(Some(sentry::User {
            id: Some(hardware::machine_id().to_string()),
            ..Default::default()
        }));

        scope.set_tag("app.name", config.app_name.clone());
        scope.set_tag("app.version", config.app_version.clone());
        scope.set_tag("mxu.version", config.mxu_version.clone());

        let mut map: BTreeMap<String, sentry::protocol::Value> = BTreeMap::new();
        map.insert("cpu".into(), hw.cpu.clone().into());
        map.insert("cpu_cores".into(), hw.cpu_cores.into());
        map.insert("memory_total_mb".into(), hw.memory_total_mb.into());
        map.insert("gpu".into(), hw.gpu.clone().into());
        map.insert("os".into(), hw.os.clone().into());
        scope.set_context("hardware", sentry::protocol::Context::Other(map));
    });
}
