//! 任务失败证据采集、脱敏、截图附件打包/上传、结构化诊断日志分片与 Error Event 上报。

use std::borrow::Cow;
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use sha2::{Digest, Sha256};

use crate::commands::diagnostic_upload;
use crate::commands::task_diagnostics::{
    self, DiagnosticLogs, ImageBundle, ImageBundleError, TaskEvidenceStart,
};
use crate::commands::utils::get_logs_dir;

use super::spans::{evidence_isolated_for_ids, EVIDENCE_EPOCH, RUNS};
use super::{
    is_diagnostics_active, TaskMeta, TelemetryInitConfig, DIAGNOSTICS_CONSENT_EPOCH,
    DIAGNOSTICS_ENABLED, TELEMETRY_CONFIG,
};

/// 退出或用户关闭遥测后不再接受新的附件 worker。
pub(super) static FAILURE_WORKERS_CLOSING: AtomicBool = AtomicBool::new(false);
/// 串行化失败事件提交与 Sentry guard 的释放，避免退出竞态丢事件。
pub(super) static FAILURE_EVENT_SEND_LOCK: Mutex<()> = Mutex::new(());
/// 待完成的附件 worker；退出时从这里生成无附件兜底事件。
static PENDING_FAILURE_WORKERS: OnceLock<PendingFailureWorkers> = OnceLock::new();

/// 退出时给已经开始压缩的附件一个短暂完成窗口；超时则发送无附件兜底事件。
pub(super) const FAILURE_WORKER_DRAIN_TIMEOUT: Duration = Duration::from_millis(750);
/// MaaFramework may finish writing an on_error screenshot shortly after the terminal
/// callback. Poll only inside the task's evidence epoch and stop promptly on shutdown.
const IMAGE_SETTLE_TIMEOUT: Duration = Duration::from_secs(1);
const IMAGE_SETTLE_INTERVAL: Duration = Duration::from_millis(100);

/// Relay accepts at most 1 MiB for a logs envelope item, while sentry-rust batches
/// up to 100 records without considering their byte size. Keeping each locally
/// serialized record within 7 KiB leaves headroom for SDK-added attributes and the
/// JSON array framing of a full batch.
const MAX_SERIALIZED_DIAGNOSTIC_LOG_BYTES: usize = 7 * 1024;
const MAX_DIAGNOSTIC_LOG_ATTRIBUTE_CHARACTERS: usize = 200;

#[derive(Debug, Clone, Default)]
pub(super) struct FailureEventConfig {
    pub(super) app_name: String,
    pub(super) app_version: String,
    pub(super) mxu_version: String,
    pub(super) node_trace_sample_rate: f32,
    pub(super) failure_attachments_sample_rate: f32,
    pub(super) failure_upload_endpoint: String,
}

impl From<&TelemetryInitConfig> for FailureEventConfig {
    fn from(config: &TelemetryInitConfig) -> Self {
        Self {
            app_name: config.app_name.clone(),
            app_version: config.app_version.clone(),
            mxu_version: config.mxu_version.clone(),
            node_trace_sample_rate: config.node_trace_sample_rate.clamp(0.0, 1.0),
            failure_attachments_sample_rate: config.failure_attachments_sample_rate.clamp(0.0, 1.0),
            failure_upload_endpoint: config.failure_upload_endpoint.clone(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) struct FailureSignal {
    pub(super) node: String,
    pub(super) stage: String,
    pub(super) source_task_id: i64,
    pub(super) node_id: Option<i64>,
    pub(super) duration_ms: Option<u64>,
}

#[derive(Clone)]
pub(super) struct TaskFailureReport {
    pub(super) run_id: String,
    pub(super) maa_task_id: i64,
    pub(super) task: TaskMeta,
    pub(super) duration_ms: Option<u64>,
    pub(super) started_wall_time: Option<SystemTime>,
    pub(super) failure: Option<FailureSignal>,
    pub(super) terminal_failure: Option<FailureSignal>,
    pub(super) pretask_message: Option<String>,
    pub(super) failed_node_count: u32,
    pub(super) trace_context: Option<sentry::protocol::TraceContext>,
    pub(super) tags: BTreeMap<String, String>,
    pub(super) event_config: FailureEventConfig,
    pub(super) evidence_start: Option<TaskEvidenceStart>,
    pub(super) evidence_isolated: bool,
    pub(super) evidence_epoch: u64,
}

pub(super) struct PendingFailureWorkers {
    next_id: AtomicU64,
    reports: Mutex<BTreeMap<u64, TaskFailureReport>>,
    idle: Condvar,
}

impl PendingFailureWorkers {
    fn new() -> Self {
        Self {
            next_id: AtomicU64::new(1),
            reports: Mutex::new(BTreeMap::new()),
            idle: Condvar::new(),
        }
    }

    fn register(&self, report: TaskFailureReport, consent_epoch: u64) -> Option<u64> {
        let mut reports = self
            .reports
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if FAILURE_WORKERS_CLOSING.load(Ordering::SeqCst)
            || !DIAGNOSTICS_ENABLED.load(Ordering::SeqCst)
            || DIAGNOSTICS_CONSENT_EPOCH.load(Ordering::SeqCst) != consent_epoch
        {
            return None;
        }
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        reports.insert(id, report);
        Some(id)
    }

    fn take(&self, id: u64) -> Option<TaskFailureReport> {
        let report = self
            .reports
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .remove(&id);
        if report.is_some() {
            self.idle.notify_all();
        }
        report
    }

    pub(super) fn wait_until_idle(&self, timeout: Duration) -> bool {
        let reports = self
            .reports
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if reports.is_empty() {
            return true;
        }
        let (reports, _) = self
            .idle
            .wait_timeout_while(reports, timeout, |reports| !reports.is_empty())
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        reports.is_empty()
    }

    pub(super) fn drain(&self) -> Vec<TaskFailureReport> {
        let reports = std::mem::take(
            &mut *self
                .reports
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner()),
        );
        if !reports.is_empty() {
            self.idle.notify_all();
        }
        reports.into_values().collect()
    }

    pub(super) fn cancel_all(&self) {
        self.drain();
    }
}

pub(super) fn pending_failure_workers() -> &'static PendingFailureWorkers {
    PENDING_FAILURE_WORKERS.get_or_init(PendingFailureWorkers::new)
}

/// 每个进程首次加载失败时报告，绑定错误与失败后的独立诊断分开保留。
pub fn capture_library_load_failure(
    path: Option<&std::path::Path>,
    error: &str,
    diagnostics: &serde_json::Value,
) -> bool {
    if !is_diagnostics_active() {
        return false;
    }
    let mut event = sentry::protocol::Event {
        message: Some("MaaFramework library failed to load".to_string()),
        level: sentry::Level::Error,
        logger: Some("mxu.framework".to_string()),
        fingerprint: Cow::Owned(vec![Cow::Borrowed("mxu-framework-load-failure")]),
        ..Default::default()
    };
    let mut redacted_diagnostics = diagnostics.clone();
    scrub_json_value(&mut redacted_diagnostics);
    event.extra.insert(
        "loader.error".to_string(),
        crate::commands::redaction::redact_text(error).into(),
    );
    event
        .extra
        .insert("loader.diagnostics".to_string(), redacted_diagnostics.into());
    if let Some(category) = diagnostics["category"].as_str() {
        event
            .tags
            .insert("loader.category".to_string(), category.to_string());
    }
    if let Some(path) = path {
        event.extra.insert(
            "library.path".to_string(),
            crate::commands::redaction::redact_text(&path.to_string_lossy()).into(),
        );
    }
    sentry::capture_event(event);
    true
}

/// 预任务（pretask）执行期间的诊断证据窗口，用于上报连接 Controller 前的启动失败。
pub struct PretaskTelemetry {
    task_name: String,
    node_name: String,
    started_at: Instant,
    started_wall_time: SystemTime,
    evidence_start: Option<TaskEvidenceStart>,
    evidence_isolated: bool,
    evidence_epoch: u64,
}

fn infer_pretask_identity(program: &str, args: &[String]) -> (String, String) {
    let is_start_game = std::iter::once(program)
        .chain(args.iter().map(String::as_str))
        .any(|part| part.contains("start_game"));
    if is_start_game {
        ("start_game".to_string(), "MaaNikki_StartGame".to_string())
    } else {
        ("pretask".to_string(), "mxu.pretask".to_string())
    }
}

pub fn begin_pretask(
    instance_id: &str,
    program: &str,
    args: &[String],
) -> Option<PretaskTelemetry> {
    if !is_diagnostics_active() {
        return None;
    }
    let evidence_isolated = RUNS
        .lock()
        .ok()
        .map(|runs| evidence_isolated_for_ids(instance_id, runs.keys().map(String::as_str)))
        .unwrap_or(false);
    let evidence_epoch = EVIDENCE_EPOCH
        .fetch_add(1, Ordering::SeqCst)
        .wrapping_add(1);
    let evidence_start =
        evidence_isolated.then(|| task_diagnostics::capture_task_start(&get_logs_dir()));
    let (task_name, node_name) = infer_pretask_identity(program, args);
    Some(PretaskTelemetry {
        task_name,
        node_name,
        started_at: Instant::now(),
        started_wall_time: SystemTime::now(),
        evidence_start,
        evidence_isolated,
        evidence_epoch,
    })
}

pub fn on_pretask_failed(pretask: PretaskTelemetry, exit_code: i32, message: Option<&str>) {
    if !is_diagnostics_active() {
        return;
    }
    let run_id = sentry::types::random_uuid().to_string();
    let event_config = TELEMETRY_CONFIG
        .lock()
        .ok()
        .and_then(|config| config.as_ref().map(FailureEventConfig::from))
        .unwrap_or_default();
    let duration_ms = Some(pretask.started_at.elapsed().as_millis() as u64);
    let signal = FailureSignal {
        node: pretask.node_name,
        stage: "pretask".to_string(),
        source_task_id: 0,
        node_id: None,
        duration_ms,
    };
    let pretask_message = message
        .map(sanitize_pretask_message)
        .filter(|sanitized| !sanitized.is_empty());
    let tags = BTreeMap::from([
        ("run.id".to_string(), run_id.clone()),
        ("pretask.exit_code".to_string(), exit_code.to_string()),
    ]);
    submit_failure_report(TaskFailureReport {
        run_id,
        maa_task_id: 0,
        task: TaskMeta {
            name: pretask.task_name,
            options: BTreeMap::new(),
        },
        duration_ms,
        started_wall_time: Some(pretask.started_wall_time),
        failure: Some(signal.clone()),
        terminal_failure: Some(signal),
        pretask_message,
        failed_node_count: 1,
        trace_context: None,
        tags,
        event_config,
        evidence_start: pretask.evidence_start,
        evidence_isolated: pretask.evidence_isolated,
        evidence_epoch: pretask.evidence_epoch,
    });
}

pub(super) enum FailureAttachmentOutcome {
    NotSelected,
    Attached(ImageBundle),
    Uploaded(diagnostic_upload::UploadedBundle),
    Omitted {
        status: &'static str,
        detail: String,
        selected_raw_bytes: Option<u64>,
        bundle_bytes: Option<usize>,
    },
}

pub(super) fn submit_failure_report(mut report: TaskFailureReport) {
    let consent_epoch = DIAGNOSTICS_CONSENT_EPOCH.load(Ordering::SeqCst);
    if !is_diagnostics_active() {
        return;
    }
    if !report.evidence_isolated {
        report.evidence_start = None;
        send_failure_event(
            report,
            None,
            FailureAttachmentOutcome::Omitted {
                status: "concurrent_instance",
                detail: "another instance run overlapped this task evidence window".to_string(),
                selected_raw_bytes: None,
                bundle_bytes: None,
            },
        );
        return;
    }

    let Some(evidence_start) = report.evidence_start.take() else {
        send_failure_event(report, None, FailureAttachmentOutcome::NotSelected);
        return;
    };
    // Freeze logs and any already-visible screenshots immediately. An empty terminal
    // selection remains eligible for the bounded late-screenshot settle window.
    let selection = task_diagnostics::capture_task_end(evidence_start);
    if EVIDENCE_EPOCH.load(Ordering::SeqCst) != report.evidence_epoch {
        send_failure_event(
            report,
            None,
            FailureAttachmentOutcome::Omitted {
                status: "concurrent_instance",
                detail: "another instance run started before the evidence boundary was frozen"
                    .to_string(),
                selected_raw_bytes: None,
                bundle_bytes: None,
            },
        );
        return;
    }

    let workers = pending_failure_workers();
    let include_images = should_sample_attachment(
        &report.run_id,
        report.maa_task_id,
        report.event_config.failure_attachments_sample_rate,
    );
    let Some(worker_id) = workers.register(report.clone(), consent_epoch) else {
        if DIAGNOSTICS_CONSENT_EPOCH.load(Ordering::SeqCst) != consent_epoch {
            return;
        }
        send_failure_event(
            report,
            None,
            FailureAttachmentOutcome::Omitted {
                status: "shutdown_in_progress",
                detail: "telemetry shutdown started before evidence processing".to_string(),
                selected_raw_bytes: None,
                bundle_bytes: None,
            },
        );
        return;
    };

    // Preserve the configured client and top scope when crossing the thread boundary.
    // Stable file handles and end offsets are already frozen; bounded log reads and
    // optional screenshot compression run in the background. The pending registry
    // owns an event-only fallback for exit.
    let hub = Arc::new(sentry::Hub::new_from_top(sentry::Hub::current()));
    if let Err(error) = std::thread::Builder::new()
        .name("mxu-failure-evidence".to_string())
        .spawn(move || {
            sentry::Hub::run(hub, || {
                let mut selection = selection;
                settle_task_images(&mut selection, report.evidence_epoch);
                let logs = task_diagnostics::build_diagnostic_logs(&mut selection);
                let outcome = if include_images {
                    match task_diagnostics::build_image_bundle(
                        selection,
                        &report.run_id,
                        report.maa_task_id,
                    ) {
                        Ok(bundle) if !report.event_config.failure_upload_endpoint.is_empty() => {
                            let selected_raw_bytes = bundle.selected_raw_bytes;
                            let bundle_bytes = bundle.buffer.len();
                            match diagnostic_upload::upload(
                                &report.event_config.failure_upload_endpoint,
                                bundle,
                                || {
                                    !FAILURE_WORKERS_CLOSING.load(Ordering::SeqCst)
                                        && DIAGNOSTICS_ENABLED.load(Ordering::SeqCst)
                                        && DIAGNOSTICS_CONSENT_EPOCH.load(Ordering::SeqCst)
                                            == consent_epoch
                                },
                            ) {
                                Ok(uploaded) => FailureAttachmentOutcome::Uploaded(uploaded),
                                Err(detail) => FailureAttachmentOutcome::Omitted {
                                    status: "external_upload_failed",
                                    detail,
                                    selected_raw_bytes: Some(selected_raw_bytes),
                                    bundle_bytes: Some(bundle_bytes),
                                },
                            }
                        }
                        Ok(bundle) => FailureAttachmentOutcome::Attached(bundle),
                        Err(error) => attachment_error_outcome(error),
                    }
                } else {
                    FailureAttachmentOutcome::NotSelected
                };
                complete_failure_worker(worker_id, report, Some(logs), outcome);
            });
        })
    {
        log::warn!("[telemetry] failed to start evidence worker: {error}");
        if let Some(report) = workers.take(worker_id) {
            send_failure_event(
                report,
                None,
                FailureAttachmentOutcome::Omitted {
                    status: "worker_unavailable",
                    detail: error.to_string(),
                    selected_raw_bytes: None,
                    bundle_bytes: None,
                },
            );
        }
    }
}

fn settle_task_images(
    selection: &mut task_diagnostics::TaskEvidenceSelection,
    expected_epoch: u64,
) {
    let deadline = Instant::now() + IMAGE_SETTLE_TIMEOUT;
    loop {
        if FAILURE_WORKERS_CLOSING.load(Ordering::SeqCst)
            || EVIDENCE_EPOCH.load(Ordering::SeqCst) != expected_epoch
        {
            return;
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return;
        }
        std::thread::sleep(remaining.min(IMAGE_SETTLE_INTERVAL));

        if FAILURE_WORKERS_CLOSING.load(Ordering::SeqCst)
            || EVIDENCE_EPOCH.load(Ordering::SeqCst) != expected_epoch
        {
            return;
        }
        let refresh = task_diagnostics::capture_task_image_refresh(selection);
        // A new task may have started during discovery. Never publish that stale scan.
        if EVIDENCE_EPOCH.load(Ordering::SeqCst) != expected_epoch {
            return;
        }
        task_diagnostics::apply_task_image_refresh(selection, refresh);
    }
}

fn complete_failure_worker(
    worker_id: u64,
    report: TaskFailureReport,
    logs: Option<DiagnosticLogs>,
    outcome: FailureAttachmentOutcome,
) {
    let _send_guard = FAILURE_EVENT_SEND_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    // Shutdown or an explicit opt-out may already have consumed/cancelled this
    // worker's fallback. In that case the detached compressor must remain silent.
    if pending_failure_workers().take(worker_id).is_some() && is_diagnostics_active() {
        capture_failure_event(report, logs, outcome);
    }
}

fn send_failure_event(
    report: TaskFailureReport,
    logs: Option<DiagnosticLogs>,
    outcome: FailureAttachmentOutcome,
) {
    let _send_guard = FAILURE_EVENT_SEND_LOCK
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    if is_diagnostics_active() {
        capture_failure_event(report, logs, outcome);
    }
}

fn attachment_error_outcome(error: ImageBundleError) -> FailureAttachmentOutcome {
    match error {
        ImageBundleError::NoEvidence => FailureAttachmentOutcome::Omitted {
            status: "no_evidence",
            detail: ImageBundleError::NoEvidence.to_string(),
            selected_raw_bytes: None,
            bundle_bytes: None,
        },
        ImageBundleError::TooLarge {
            selected_raw_bytes,
            bundle_bytes,
        } => FailureAttachmentOutcome::Omitted {
            status: if bundle_bytes.is_some() {
                "bundle_too_large"
            } else {
                "raw_too_large"
            },
            detail: ImageBundleError::TooLarge {
                selected_raw_bytes,
                bundle_bytes,
            }
            .to_string(),
            selected_raw_bytes: Some(selected_raw_bytes),
            bundle_bytes,
        },
        error => FailureAttachmentOutcome::Omitted {
            status: "build_failed",
            detail: error.to_string(),
            selected_raw_bytes: None,
            bundle_bytes: None,
        },
    }
}

pub(super) fn capture_failure_event(
    report: TaskFailureReport,
    logs: Option<DiagnosticLogs>,
    outcome: FailureAttachmentOutcome,
) {
    let task_name = if report.task.name.is_empty() {
        "unknown-task".to_string()
    } else {
        report.task.name.clone()
    };
    let observed_node = report
        .failure
        .as_ref()
        .map(|failure| failure.node.as_str())
        .unwrap_or("terminal_failure");
    let observed_stage = report
        .failure
        .as_ref()
        .map(|failure| failure.stage.as_str())
        .unwrap_or("unknown");
    let trace_id = report
        .trace_context
        .as_ref()
        .map(|context| context.trace_id);
    let span_id = report.trace_context.as_ref().map(|context| context.span_id);

    let mut event = sentry::protocol::Event {
        message: Some(format!(
            "Maa task failed: {task_name} at {observed_node} ({observed_stage})"
        )),
        logger: Some("mxu.task".to_string()),
        transaction: Some("mxu.task.failure".to_string()),
        fingerprint: Cow::Owned(vec![
            Cow::Borrowed("mxu-task-failure"),
            Cow::Owned(report.event_config.app_name.clone()),
            Cow::Owned(task_name.clone()),
            Cow::Owned(observed_node.to_string()),
            Cow::Owned(observed_stage.to_string()),
        ]),
        ..Default::default()
    };

    event.tags = report.tags;
    for (key, value) in [
        ("app.name", report.event_config.app_name.as_str()),
        ("app.version", report.event_config.app_version.as_str()),
        ("mxu.version", report.event_config.mxu_version.as_str()),
        ("task.name", task_name.as_str()),
        ("failure.node", observed_node),
        ("failure.stage", observed_stage),
        ("result", "failure"),
    ] {
        if !value.is_empty() {
            event.tags.insert(key.to_string(), tag_value(value));
        }
    }

    event
        .extra
        .insert("run.id".to_string(), report.run_id.clone().into());
    event
        .extra
        .insert("task.id".to_string(), report.maa_task_id.into());
    event.extra.insert(
        "failure.count".to_string(),
        (report.failed_node_count as u64).into(),
    );
    if let Some(duration_ms) = report.duration_ms {
        event
            .extra
            .insert("task.duration_ms".to_string(), duration_ms.into());
    }
    if let Some(started_at_ms) = report.started_wall_time.and_then(unix_time_ms) {
        event
            .extra
            .insert("task.started_at_ms".to_string(), started_at_ms.into());
    }
    if let Some(failure) = &report.failure {
        set_failure_extra(&mut event, "failure", failure);
    }
    if let Some(terminal) = report
        .terminal_failure
        .as_ref()
        .filter(|terminal| report.failure.as_ref() != Some(*terminal))
    {
        set_failure_extra(&mut event, "terminal_failure", terminal);
    }
    if let Some(pretask_message) = report.pretask_message {
        event
            .extra
            .insert("pretask.message".to_string(), pretask_message.into());
    }
    for (key, value) in report.task.options {
        event.extra.insert(format!("option.{key}"), value.into());
    }
    if let Some(trace_context) = report.trace_context {
        event.contexts.insert(
            "trace".to_string(),
            sentry::protocol::Context::Trace(Box::new(trace_context)),
        );
    }

    set_log_evidence_data(&mut event, logs.as_ref());

    let attachment = match outcome {
        FailureAttachmentOutcome::NotSelected => {
            event
                .extra
                .insert("attachment.status".to_string(), "not_selected".into());
            None
        }
        FailureAttachmentOutcome::Attached(bundle) => {
            event
                .extra
                .insert("attachment.status".to_string(), "attached".into());
            event.extra.insert(
                "attachment.image_count".to_string(),
                (bundle.image_count as u64).into(),
            );
            event.extra.insert(
                "attachment.selected_raw_bytes".to_string(),
                bundle.selected_raw_bytes.into(),
            );
            event.extra.insert(
                "attachment.bundle_bytes".to_string(),
                (bundle.buffer.len() as u64).into(),
            );
            event.extra.insert(
                "attachment.selection".to_string(),
                "new_on_error_screenshots".into(),
            );
            if !bundle.warnings.is_empty() {
                event.extra.insert(
                    "attachment.warnings".to_string(),
                    bundle.warnings.join(",").into(),
                );
            }
            Some(sentry::protocol::Attachment {
                buffer: bundle.buffer,
                filename: bundle.filename,
                content_type: Some("application/zip".to_string()),
                ..Default::default()
            })
        }
        FailureAttachmentOutcome::Uploaded(uploaded) => {
            event
                .extra
                .insert("attachment.status".into(), "external".into());
            event
                .extra
                .insert("attachment.url".into(), uploaded.url.into());
            event
                .extra
                .insert("attachment.expires_at".into(), uploaded.expires_at.into());
            event
                .extra
                .insert("attachment.sha256".into(), uploaded.sha256.into());
            event
                .extra
                .insert("attachment.bundle_bytes".into(), uploaded.bytes.into());
            event.extra.insert(
                "attachment.image_count".into(),
                (uploaded.bundle.image_count as u64).into(),
            );
            event.extra.insert(
                "attachment.selected_raw_bytes".into(),
                uploaded.bundle.selected_raw_bytes.into(),
            );
            event.extra.insert(
                "attachment.selection".into(),
                "new_on_error_screenshots".into(),
            );
            if !uploaded.bundle.warnings.is_empty() {
                event.extra.insert(
                    "attachment.warnings".into(),
                    uploaded.bundle.warnings.join(",").into(),
                );
            }
            None
        }
        FailureAttachmentOutcome::Omitted {
            status,
            detail,
            selected_raw_bytes,
            bundle_bytes,
        } => {
            event
                .extra
                .insert("attachment.status".to_string(), status.into());
            event
                .extra
                .insert("attachment.detail".to_string(), detail.into());
            if let Some(size) = selected_raw_bytes {
                event
                    .extra
                    .insert("attachment.selected_raw_bytes".to_string(), size.into());
            }
            if let Some(size) = bundle_bytes {
                event
                    .extra
                    .insert("attachment.bundle_bytes".to_string(), (size as u64).into());
            }
            None
        }
    };

    let expected_event_id = event.event_id;
    let expected_event_id_text = expected_event_id.to_string();
    if let Some(logs) = &logs {
        capture_diagnostic_logs(
            logs,
            &expected_event_id_text,
            &report.run_id,
            report.maa_task_id,
            &task_name,
            observed_node,
            observed_stage,
            trace_id,
            span_id,
        );
    }
    let captured_event_id = if let Some(attachment) = attachment {
        sentry::with_scope(
            |scope| scope.add_attachment(attachment),
            || sentry::capture_event(event),
        )
    } else {
        sentry::capture_event(event)
    };
    let event_id = if captured_event_id.is_nil() {
        expected_event_id
    } else {
        captured_event_id
    };
    log::info!(
        "[telemetry] task failure event_id={} run_id={} task_id={} task={}",
        event_id,
        report.run_id,
        report.maa_task_id,
        task_name
    );
}

fn set_failure_extra(
    event: &mut sentry::protocol::Event<'_>,
    prefix: &str,
    failure: &FailureSignal,
) {
    event
        .extra
        .insert(format!("{prefix}.node"), failure.node.clone().into());
    event
        .extra
        .insert(format!("{prefix}.stage"), failure.stage.clone().into());
    event.extra.insert(
        format!("{prefix}.source_task_id"),
        failure.source_task_id.into(),
    );
    if let Some(node_id) = failure.node_id {
        event
            .extra
            .insert(format!("{prefix}.node_id"), node_id.into());
    }
    if let Some(duration_ms) = failure.duration_ms {
        event
            .extra
            .insert(format!("{prefix}.duration_ms"), duration_ms.into());
    }
}

fn set_log_evidence_data(event: &mut sentry::protocol::Event<'_>, logs: Option<&DiagnosticLogs>) {
    let Some(logs) = logs else {
        event
            .extra
            .insert("logs.status".to_string(), "not_available".into());
        return;
    };

    event.extra.insert(
        "logs.status".to_string(),
        if logs.entries.is_empty() {
            "no_evidence"
        } else {
            "captured"
        }
        .into(),
    );
    event
        .extra
        .insert("logs.count".to_string(), (logs.entries.len() as u64).into());
    event.extra.insert(
        "logs.selected_raw_bytes".to_string(),
        logs.selected_raw_bytes.into(),
    );
    event
        .extra
        .insert("logs.truncated".to_string(), logs.truncated.into());
    if !logs.warnings.is_empty() {
        event
            .extra
            .insert("logs.warnings".to_string(), logs.warnings.join(",").into());
    }
}

#[derive(Clone, Copy)]
struct DiagnosticLogContext<'a> {
    event_id: &'a str,
    run_id: &'a str,
    maa_task_id: i64,
    task_name: &'a str,
    failure_node: &'a str,
    failure_stage: &'a str,
    trace_id: Option<sentry::protocol::TraceId>,
    span_id: Option<sentry::protocol::SpanId>,
}

#[allow(clippy::too_many_arguments)]
fn capture_diagnostic_logs(
    logs: &DiagnosticLogs,
    event_id: &str,
    run_id: &str,
    maa_task_id: i64,
    task_name: &str,
    failure_node: &str,
    failure_stage: &str,
    trace_id: Option<sentry::protocol::TraceId>,
    span_id: Option<sentry::protocol::SpanId>,
) {
    let context = DiagnosticLogContext {
        event_id,
        run_id,
        maa_task_id,
        task_name,
        failure_node,
        failure_stage,
        trace_id,
        span_id,
    };
    for source in &logs.entries {
        for record in build_diagnostic_log_records(source, context) {
            sentry::Hub::current().capture_log(record);
        }
    }
}

fn scrub_json_value(value: &mut serde_json::Value) {
    match value {
        serde_json::Value::String(text) => {
            let scrubbed = crate::commands::redaction::redact_text(text);
            if scrubbed != *text {
                *text = scrubbed;
            }
        }
        serde_json::Value::Array(items) => {
            for item in items.iter_mut() {
                scrub_json_value(item);
            }
        }
        serde_json::Value::Object(map) => {
            for entry in map.values_mut() {
                scrub_json_value(entry);
            }
        }
        _ => {}
    }
}

/// 统一遥测事件出站脱敏：在发送至 Sentry 前擦除凭据、Token、Webhook/代理账密与本机用户名路径。
pub(super) fn scrub_event_before_send(
    mut event: sentry::protocol::Event<'static>,
) -> Option<sentry::protocol::Event<'static>> {
    if let Some(message) = event.message.as_mut() {
        *message = crate::commands::redaction::redact_text(message);
    }
    for value in event.extra.values_mut() {
        scrub_json_value(value);
    }
    for value in event.tags.values_mut() {
        *value = crate::commands::redaction::redact_text(value);
    }
    for breadcrumb in &mut event.breadcrumbs.values {
        if let Some(message) = breadcrumb.message.as_mut() {
            *message = crate::commands::redaction::redact_text(message);
        }
        for value in breadcrumb.data.values_mut() {
            scrub_json_value(value);
        }
    }
    for exception in &mut event.exception.values {
        if let Some(value) = exception.value.as_mut() {
            *value = crate::commands::redaction::redact_text(value);
        }
    }
    Some(event)
}

/// `Scope::apply_to_log` in `sentry-core` unconditionally overwrites `log.trace_id`
/// with the active scope's span or propagation context. Diagnostic logs are sent from
/// the detached failure worker after the task span has closed, so restore the run's
/// recorded `trace.id` attribute before queueing the log record.
/// Also scrubs `log.body` and string attribute values through the unified redactor.
pub(super) fn preserve_diagnostic_log_trace_id(
    mut log: sentry::protocol::Log,
) -> Option<sentry::protocol::Log> {
    if let Some(trace_id) = log
        .attributes
        .get("trace.id")
        .and_then(|attribute| attribute.0.as_str())
        .and_then(|value| value.parse::<sentry::protocol::TraceId>().ok())
    {
        log.trace_id = Some(trace_id);
    }
    log.body = crate::commands::redaction::redact_text(&log.body);
    for attribute in log.attributes.values_mut() {
        scrub_json_value(&mut attribute.0);
    }
    Some(log)
}

fn build_diagnostic_log_records(
    source: &task_diagnostics::DiagnosticLog,
    context: DiagnosticLogContext<'_>,
) -> Vec<sentry::protocol::Log> {
    let mut attributes = sentry::protocol::Map::new();
    let mut attributes_truncated = false;
    for (key, value) in [
        ("diagnostic.reason", "task_failure"),
        ("diagnostic.source", source.source.as_str()),
        ("diagnostic.kind", source.kind),
        ("sentry.event_id", context.event_id),
        ("run.id", context.run_id),
        ("task.name", context.task_name),
        ("failure.node", context.failure_node),
        ("failure.stage", context.failure_stage),
    ] {
        let bounded = bounded_log_attribute(value);
        attributes_truncated |= bounded != value;
        attributes.insert(key.to_string(), bounded.into());
    }
    attributes.insert("task.id".to_string(), context.maa_task_id.into());
    attributes.insert("log.raw_bytes".to_string(), source.raw_bytes.into());
    // Use the widest possible integers while sizing chunks. The real index/count
    // values below can only make the final serialized records smaller.
    attributes.insert("log.chunk_index".to_string(), u64::MAX.into());
    attributes.insert("log.chunk_count".to_string(), u64::MAX.into());
    if attributes_truncated {
        attributes.insert("diagnostic.attributes_truncated".to_string(), true.into());
    }
    if let Some(trace_id) = context.trace_id {
        attributes.insert("trace.id".to_string(), trace_id.to_string().into());
    }
    if let Some(span_id) = context.span_id {
        let span_id = span_id.to_string();
        attributes.insert("span.id".to_string(), span_id.clone().into());
        attributes.insert("parent_span_id".to_string(), span_id.into());
    }

    let timestamp = SystemTime::now();
    let chunks = serialized_log_chunks(&source.content, &attributes, context.trace_id, timestamp);
    let chunk_count = chunks.len() as u64;
    chunks
        .into_iter()
        .enumerate()
        .map(|(index, chunk)| {
            let mut chunk_attributes = attributes.clone();
            chunk_attributes.insert("log.chunk_index".to_string(), (index as u64).into());
            chunk_attributes.insert("log.chunk_count".to_string(), chunk_count.into());
            sentry::protocol::Log {
                level: diagnostic_log_level(chunk),
                body: chunk.to_string(),
                trace_id: context.trace_id,
                timestamp,
                severity_number: None,
                attributes: chunk_attributes,
            }
        })
        .collect()
}

pub(super) fn serialized_log_chunks<'a>(
    value: &'a str,
    attributes: &sentry::protocol::Map<String, sentry::protocol::LogAttribute>,
    trace_id: Option<sentry::protocol::TraceId>,
    timestamp: SystemTime,
) -> Vec<&'a str> {
    if value.is_empty() {
        return Vec::new();
    }

    let mut chunks = Vec::new();
    let mut start = 0;
    while start < value.len() {
        let mut candidate_end = value
            .len()
            .min(start.saturating_add(MAX_SERIALIZED_DIAGNOSTIC_LOG_BYTES));
        while candidate_end > start && !value.is_char_boundary(candidate_end) {
            candidate_end -= 1;
        }
        if candidate_end == start {
            candidate_end += value[start..]
                .chars()
                .next()
                .expect("start is before the string end")
                .len_utf8();
        }

        let mut boundaries: Vec<usize> = value[start..candidate_end]
            .char_indices()
            .skip(1)
            .map(|(offset, _)| start + offset)
            .collect();
        boundaries.push(candidate_end);

        let mut low = 0;
        let mut high = boundaries.len();
        let mut best = None;
        while low < high {
            let middle = low + (high - low) / 2;
            let end = boundaries[middle];
            if diagnostic_log_fits(&value[start..end], attributes, trace_id, timestamp) {
                best = Some(end);
                low = middle + 1;
            } else {
                high = middle;
            }
        }

        let end = best.expect("bounded diagnostic attributes leave room for one character");
        chunks.push(&value[start..end]);
        start = end;
    }
    chunks
}

pub(super) fn diagnostic_log_fits(
    body: &str,
    attributes: &sentry::protocol::Map<String, sentry::protocol::LogAttribute>,
    trace_id: Option<sentry::protocol::TraceId>,
    timestamp: SystemTime,
) -> bool {
    let record = sentry::protocol::Log {
        // Fatal is one of the longest serialized level names, so this is a safe
        // sizing proxy for the level inferred after splitting.
        level: sentry::protocol::LogLevel::Fatal,
        body: body.to_string(),
        trace_id,
        timestamp,
        severity_number: None,
        attributes: attributes.clone(),
    };
    serde_json::to_vec(&record)
        .is_ok_and(|serialized| serialized.len() <= MAX_SERIALIZED_DIAGNOSTIC_LOG_BYTES)
}

pub(super) fn bounded_log_attribute(value: &str) -> String {
    value
        .chars()
        .map(|character| {
            if character.is_control() {
                '\u{fffd}'
            } else {
                character
            }
        })
        .take(MAX_DIAGNOSTIC_LOG_ATTRIBUTE_CHARACTERS)
        .collect()
}

fn diagnostic_log_level(content: &str) -> sentry::protocol::LogLevel {
    let upper = content.to_ascii_uppercase();
    if upper.contains("[FTL]") || upper.contains("[FATAL]") {
        sentry::protocol::LogLevel::Fatal
    } else if upper.contains("[ERR]") || upper.contains("[ERROR]") {
        sentry::protocol::LogLevel::Error
    } else if upper.contains("[WRN]") || upper.contains("[WARN]") {
        sentry::protocol::LogLevel::Warn
    } else if upper.contains("[DBG]") || upper.contains("[DEBUG]") {
        sentry::protocol::LogLevel::Debug
    } else {
        sentry::protocol::LogLevel::Info
    }
}

fn should_sample_attachment(run_id: &str, maa_task_id: i64, sample_rate: f32) -> bool {
    let sample_rate = sample_rate.clamp(0.0, 1.0);
    if sample_rate <= 0.0 {
        return false;
    }
    if sample_rate >= 1.0 {
        return true;
    }

    let mut hasher = Sha256::new();
    hasher.update(b"mxu-failure-attachment-v1:");
    hasher.update(run_id.as_bytes());
    hasher.update(maa_task_id.to_le_bytes());
    let digest = hasher.finalize();
    let bucket = u64::from_le_bytes(digest[..8].try_into().expect("SHA-256 has 8 bytes"));
    let normalized = bucket as f64 / u64::MAX as f64;
    normalized < sample_rate as f64
}

fn tag_value(value: &str) -> String {
    value.chars().take(200).collect()
}

fn is_path_stop_char(character: char) -> bool {
    character.is_whitespace()
        || matches!(
            character,
            '"' | '\''
                | '`'
                | '<'
                | '>'
                | '|'
                | '('
                | ')'
                | '['
                | ']'
                | '{'
                | '}'
                | '，'
                | '。'
                | '；'
                | '：'
                | '！'
                | '？'
                | '（'
                | '）'
                | '【'
                | '】'
                | '「'
                | '」'
        )
}

fn sanitize_pretask_message(message: &str) -> String {
    let chars: Vec<char> = message
        .chars()
        .map(|character| {
            if character.is_control() {
                ' '
            } else {
                character
            }
        })
        .collect();
    let mut sanitized = String::with_capacity(message.len().min(256));
    let mut index = 0;
    while index < chars.len() {
        let is_drive_path = index + 2 < chars.len()
            && chars[index].is_ascii_alphabetic()
            && chars[index + 1] == ':'
            && matches!(chars[index + 2], '\\' | '/');
        let is_unc_path =
            index + 2 < chars.len() && chars[index] == '\\' && chars[index + 1] == '\\';
        if is_drive_path || is_unc_path {
            sanitized.push_str("<path>");
            index += 2;
            while index < chars.len() && !is_path_stop_char(chars[index]) {
                index += 1;
            }
            continue;
        }
        sanitized.push(chars[index]);
        index += 1;
    }
    let trimmed = sanitized.trim();
    let mut bounded: String = trimmed.chars().take(200).collect();
    if trimmed.chars().count() > 200 {
        bounded.push('…');
    }
    bounded
}

fn unix_time_ms(time: SystemTime) -> Option<u64> {
    time.duration_since(UNIX_EPOCH)
        .ok()
        .map(|duration| duration.as_millis() as u64)
}
