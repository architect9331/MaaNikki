//! 自动化契约叶子模块（CLI 退出码、实例枚举与统一退出收口）。
//!
//! 本模块刻意保持零反向内部依赖，不引用 `commands`、`web_server` 或 `mxu_actions`，
//! 以避免扩大现有模块依赖环。

use chrono::{DateTime, Duration, Local, SecondsFormat, Utc};
use ring::constant_time::verify_slices_are_equal;
use ring::rand::{SecureRandom, SystemRandom};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, OnceLock};

/// 跨仓冻结的标准运行结果类型与退出码映射。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RunOutcome {
    Succeeded,
    Partial,
    Failed,
    RestartRequired,
    Cancelled,
}

impl RunOutcome {
    /// 返回冻结的标准进程退出码（0 / 2 / 1 / 10 / 130）。
    pub const fn exit_code(self) -> i32 {
        match self {
            Self::Succeeded => 0,
            Self::Partial => 2,
            Self::Failed => 1,
            Self::RestartRequired => 10,
            Self::Cancelled => 130,
        }
    }

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Succeeded => "succeeded",
            Self::Partial => "partial",
            Self::Failed => "failed",
            Self::RestartRequired => "restart_required",
            Self::Cancelled => "cancelled",
        }
    }
}

/// 运行结果中的未完成子任务条目。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FailedTaskSummary {
    pub label: String,
    pub detail: String,
}

/// 单个子任务的公开终态（`RunReport v2`）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RunTaskStatus {
    Succeeded,
    Failed,
    Skipped,
    Cancelled,
}

/// 单个子任务的公开执行摘要与耗时（`RunReport v2`，绝不包含账号 UID 或凭据）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RunTaskSummary {
    pub label: String,
    pub status: RunTaskStatus,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub duration_secs: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub detail: Option<String>,
}

/// `RunReport v2` 公开运行统计指标（不含 UID / region / account_key 等私有账本标识）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RunMetrics {
    pub is_day_summary: bool,
    pub entry_count: u64,
    pub energy_spent: u64,
    pub energy_remaining: Option<u64>,
    pub zhaoxi_score: Option<u64>,
    pub xinghai_score: Option<u64>,
    pub realm_runs: u64,
    pub combat_runs: u64,
    pub bling_gained: u64,
    pub starlight_crystals_gained: u64,
    pub particles_gained: u64,
    pub realm_materials_gained: u64,
    pub combat_materials_gained: u64,
    pub open_world_pickups: u64,
}

/// 前端或停机端点提交的统一收口请求。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FinalizeRunRequest {
    pub outcome: RunOutcome,
    #[serde(default)]
    pub instance_name: Option<String>,
    #[serde(default)]
    pub started_at: Option<String>,
    pub message: String,
    #[serde(default)]
    pub failed_tasks: Vec<FailedTaskSummary>,
    #[serde(default)]
    pub diagnostics_dir: Option<String>,
    #[serde(default)]
    pub tasks: Vec<RunTaskSummary>,
}

static EXIT_STARTED: AtomicBool = AtomicBool::new(false);
static EXTERNAL_STOP_IN_PROGRESS: AtomicBool = AtomicBool::new(false);
static RUN_REPORT_PATH: OnceLock<Option<PathBuf>> = OnceLock::new();
static RUN_REPORT_VERSION: AtomicU32 = AtomicU32::new(1);
static CLI_INSTANCE_NAME: OnceLock<Option<String>> = OnceLock::new();
static PUBLISHED_CONTROL_FILE: OnceLock<(PathBuf, u32, String)> = OnceLock::new();
static PROCESS_STARTED_AT: OnceLock<String> = OnceLock::new();
static REPORT_SNAPSHOT_PROVIDER: OnceLock<Arc<dyn Fn() -> ReportDataSnapshot + Send + Sync>> =
    OnceLock::new();
static TEXT_REDACTOR: OnceLock<Arc<dyn Fn(&str) -> String + Send + Sync>> = OnceLock::new();

/// 运行结果报告契约（`--run-report`，默认 `schema_version: 1`，显式协商 `--run-report-version 2` 输出扩展字段）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RunReport {
    pub schema_version: u32,
    pub outcome: RunOutcome,
    pub exit_code: i32,
    pub instance_name: String,
    pub started_at: String,
    pub finished_at: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub duration_secs: Option<f64>,
    pub message: String,
    pub summary_lines: Vec<String>,
    pub highlights: Vec<String>,
    pub failed_tasks: Vec<FailedTaskSummary>,
    pub diagnostics_dir: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub metrics: Option<RunMetrics>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tasks: Option<Vec<RunTaskSummary>>,
}

/// 供纯叶子模块组装 `RunReport` 的外部只读数据快照（由组合根注入，避免反向依赖）。
#[derive(Debug, Clone, Default)]
pub struct ReportDataSnapshot {
    pub adventure_report: Option<Value>,
    pub giant_meteor: Option<Value>,
    pub game_day: String,
}

/// 控制发现文件契约（`--control-file`，schema_version: 1）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ControlInfo {
    pub schema_version: u32,
    pub pid: u32,
    pub webserver_port: u16,
    pub stop_token: String,
    pub instance_id: String,
    pub instance_name: String,
}

/// 单次 `--control-file` 运行时控制会话（持有私有令牌与路径，避免字段泄漏）。
#[derive(Debug, Clone)]
pub struct ControlSession {
    path: PathBuf,
    stop_token: String,
    instance_id: String,
    instance_name: String,
}

impl ControlSession {
    pub fn new(
        path: PathBuf,
        instance_id: String,
        instance_name: String,
    ) -> Result<Self, String> {
        let stop_token = generate_stop_token_hex()?;
        Ok(Self {
            path,
            stop_token,
            instance_id,
            instance_name,
        })
    }

    pub fn from_token(
        path: PathBuf,
        stop_token: String,
        instance_id: String,
        instance_name: String,
    ) -> Self {
        Self {
            path,
            stop_token,
            instance_id,
            instance_name,
        }
    }

    /// 绑定动态回环端口且确认目标实例后才发布控制文件，并在落盘成功后才登记归属清理信息。
    pub fn publish(&self, port: u16) -> Result<(), String> {
        if self.instance_id.is_empty() || self.instance_name.is_empty() {
            return Err("未能确定自动执行实例，跳过写入控制文件".to_string());
        }
        let info = self.build_info(port);
        write_control_info(&self.path, &info)?;
        let _ = PUBLISHED_CONTROL_FILE.set((self.path.clone(), info.pid, self.stop_token.clone()));
        Ok(())
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn stop_token(&self) -> &str {
        &self.stop_token
    }

    pub fn instance_id(&self) -> &str {
        &self.instance_id
    }

    pub fn instance_name(&self) -> &str {
        &self.instance_name
    }

    pub fn build_info(&self, webserver_port: u16) -> ControlInfo {
        ControlInfo {
            schema_version: 1,
            pid: std::process::id(),
            webserver_port,
            stop_token: self.stop_token.clone(),
            instance_id: self.instance_id.clone(),
            instance_name: self.instance_name.clone(),
        }
    }
}

/// 生成 32 字节（64 位小写 hex）一次性随机停机令牌（基于 `ring::rand::SystemRandom`）。
pub fn generate_stop_token_hex() -> Result<String, String> {
    random_hex(32)
}

/// 常量时间令牌比对（基于 `ring::constant_time::verify_slices_are_equal`，拒绝空字符串）。
pub fn constant_time_eq(expected: &str, actual: &str) -> bool {
    !expected.is_empty()
        && verify_slices_are_equal(expected.as_bytes(), actual.as_bytes()).is_ok()
}

/// 将 `ControlInfo v1` 原子写入控制文件（Unix 强制 `0o600` 权限，防符号链接与临时文件抢占）。
pub fn write_control_info(path: &Path, info: &ControlInfo) -> Result<(), String> {
    write_json_atomic_with_options(path, info, true)
}

fn cleanup_control_file_in(path: &Path, expected_pid: u32, expected_token: &str) {
    let meta = match std::fs::symlink_metadata(path) {
        Ok(meta) => meta,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return,
        Err(err) => {
            log::warn!("检查控制文件元数据失败 ({}): {err}", path.display());
            return;
        }
    };
    if meta.file_type().is_symlink() || !meta.is_file() {
        log::warn!("跳过清理非普通控制文件 ({})", path.display());
        return;
    }
    let Ok(raw) = std::fs::read_to_string(path) else {
        log::warn!("读取控制文件归属校验失败，跳过删除 ({})", path.display());
        return;
    };
    let Ok(info) = serde_json::from_str::<ControlInfo>(&raw) else {
        log::warn!("控制文件格式不匹配，跳过删除 ({})", path.display());
        return;
    };
    if info.pid != expected_pid || !constant_time_eq(expected_token, &info.stop_token) {
        log::warn!(
            "控制文件归属不匹配（file_pid={}, self_pid={}），拒绝删除 ({})",
            info.pid,
            expected_pid,
            path.display()
        );
        return;
    }
    if let Err(err) = std::fs::remove_file(path) {
        if err.kind() != std::io::ErrorKind::NotFound {
            log::warn!("清理控制文件失败 ({}): {err}", path.display());
        }
    }
}

/// 删除本进程已发布的控制文件（先校验非符号链接且 `pid` 与 `stop_token` 均匹配，避免误删他进程文件）。
pub fn cleanup_control_file() {
    let Some((path, expected_pid, expected_token)) = PUBLISHED_CONTROL_FILE.get() else {
        return;
    };
    cleanup_control_file_in(path, *expected_pid, expected_token);
}

/// 按与前端 `selectStartupInstance` 一致的语义解析控制文件所需的 `(instance_id, instance_name)`。
///
/// 仅在 `--autostart` 模式下生效 `--instance`；若配置尚未初始化（首次启动 `instances` 为空）
/// 或实例不存在/重名，返回空 `instance_id` 以便上层跳过发布无效控制文件。
pub fn resolve_control_instance(
    config: &Value,
    autostart: bool,
    cli_instance: Option<&str>,
) -> (String, String) {
    let instances = config.get("instances").and_then(Value::as_array);
    let effective_cli_instance = if autostart { cli_instance } else { None };
    if let Some(target_name) = effective_cli_instance {
        if let Some(list) = instances {
            let matches: Vec<&Value> = list
                .iter()
                .filter(|item| item.get("name").and_then(Value::as_str) == Some(target_name))
                .collect();
            if matches.len() == 1 {
                let id = matches[0]
                    .get("id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                return (id, target_name.to_string());
            }
        }
        return (String::new(), target_name.to_string());
    }

    if let Some(default_id) = config
        .get("settings")
        .and_then(|s| s.get("autoStartInstanceId"))
        .and_then(Value::as_str)
        .filter(|id| !id.is_empty())
    {
        let name = instances
            .and_then(|list| {
                list.iter()
                    .find(|item| item.get("id").and_then(Value::as_str) == Some(default_id))
                    .and_then(|item| item.get("name").and_then(Value::as_str))
            })
            .unwrap_or("")
            .to_string();
        return (default_id.to_string(), name);
    }

    (String::new(), String::new())
}

/// 单次退出闸门：保证并发或重复出口只执行一次收口与进程退出。
pub fn try_begin_exit() -> bool {
    !EXIT_STARTED.swap(true, Ordering::SeqCst)
}

/// 标记外部 `POST /api/system/stop-and-quit` 停机接管（幂等单次，防止重复停机任务与前端收口竞态）。
pub fn try_begin_external_stop() -> bool {
    !EXTERNAL_STOP_IN_PROGRESS.swap(true, Ordering::SeqCst)
}

/// 查询当前是否已由外部 `stop-and-quit` 接管收尾。
pub fn is_external_stop_in_progress() -> bool {
    EXTERNAL_STOP_IN_PROGRESS.load(Ordering::SeqCst)
}

/// 配置 `--run-report` 输出路径。
pub fn configure_run_report(path: Option<PathBuf>) {
    let _ = RUN_REPORT_PATH.set(path);
}

/// 校验并配置 `--run-report-version`（仅支持 `1` 或 `2`，默认 `1` 保证旧版插件零破坏）。
pub fn parse_run_report_version(version: u32) -> Result<u32, String> {
    match version {
        1 | 2 => Ok(version),
        other => Err(format!(
            "不支持的 --run-report-version: {other}（仅支持 1 或 2）"
        )),
    }
}

/// 设置全局 `--run-report` 输出 schema 版本（仅接受 `1` 或 `2`）。
pub fn configure_run_report_version(version: u32) -> Result<(), String> {
    let validated = parse_run_report_version(version)?;
    RUN_REPORT_VERSION.store(validated, Ordering::SeqCst);
    Ok(())
}

/// 获取当前配置的 `--run-report` 输出 schema 版本。
pub fn get_run_report_version() -> u32 {
    RUN_REPORT_VERSION.load(Ordering::SeqCst)
}

/// 记录命令行 `--instance` 名称，供启动早期失败写出报告时兜底填充 `instance_name`。
pub fn configure_cli_instance_name(name: Option<String>) {
    let _ = CLI_INSTANCE_NAME.set(name);
}

fn get_cli_instance_name() -> Option<&'static str> {
    CLI_INSTANCE_NAME
        .get()
        .and_then(Option::as_deref)
        .filter(|name| !name.trim().is_empty())
}

/// 获取已配置的 `--run-report` 输出路径。
pub fn get_run_report_path() -> Option<&'static Path> {
    RUN_REPORT_PATH.get().and_then(Option::as_deref)
}

/// 记录进程启动时间戳（RFC 3339），在前端未提供 `started_at` 时兜底使用。
pub fn init_process_started_at(timestamp: String) {
    let _ = PROCESS_STARTED_AT.set(timestamp);
}

/// 获取进程启动时间戳。
pub fn get_process_started_at() -> Option<&'static str> {
    PROCESS_STARTED_AT.get().map(String::as_str)
}

/// 注册 `RunReport` 快照读取器（由 `lib.rs` 注入 `adventure_report` / `account_state` 查询）。
pub fn set_report_snapshot_provider(provider: Arc<dyn Fn() -> ReportDataSnapshot + Send + Sync>) {
    let _ = REPORT_SNAPSHOT_PROVIDER.set(provider);
}

/// 注册报告文本脱敏器（由 `lib.rs` 注入 `commands::redaction::redact_text`，保持零反向依赖）。
pub fn set_text_redactor(redactor: Arc<dyn Fn(&str) -> String + Send + Sync>) {
    let _ = TEXT_REDACTOR.set(redactor);
}

fn redact_report_text(input: &str) -> String {
    match TEXT_REDACTOR.get() {
        Some(redactor) => redactor(input),
        None => input.to_string(),
    }
}

pub(crate) fn encode_hex(bytes: &[u8]) -> String {
    let mut encoded = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        use std::fmt::Write;
        let _ = write!(&mut encoded, "{byte:02x}");
    }
    encoded
}

pub(crate) fn random_hex(byte_len: usize) -> Result<String, String> {
    let mut raw = vec![0u8; byte_len];
    SystemRandom::new()
        .fill(&mut raw)
        .map_err(|_| "系统安全随机数生成失败".to_string())?;
    Ok(encode_hex(&raw))
}

/// 按游戏日规则（UTC+8 凌晨 04:00 切换）计算给定 UTC 时间对应的日期键（`YYYY-MM-DD`）。
pub fn game_day_for_utc(now_utc: DateTime<Utc>) -> String {
    (now_utc + Duration::hours(8 - 4))
        .format("%Y-%m-%d")
        .to_string()
}

fn validate_atomic_target(path: &Path) -> Result<String, String> {
    let file_name = path
        .file_name()
        .and_then(|name| name.to_str())
        .filter(|name| !name.is_empty() && *name != "." && *name != "..")
        .ok_or_else(|| format!("输出路径缺少有效文件名 ({})", path.display()))?
        .to_string();

    if let Ok(meta) = std::fs::symlink_metadata(path) {
        if meta.file_type().is_symlink() {
            return Err(format!("拒绝写入符号链接目标 ({})", path.display()));
        }
        if meta.is_dir() {
            return Err(format!("输出路径是目录，无法覆盖写入 ({})", path.display()));
        }
    }

    Ok(file_name)
}

fn rename_with_retry(tmp_path: &Path, target_path: &Path) -> Result<(), std::io::Error> {
    let mut last_err = None;
    for attempt in 0..5u64 {
        if let Ok(meta) = std::fs::symlink_metadata(target_path) {
            if meta.file_type().is_symlink() {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::InvalidInput,
                    "refusing to replace symlink target",
                ));
            }
        }
        match std::fs::rename(tmp_path, target_path) {
            Ok(()) => return Ok(()),
            Err(err) => {
                let retryable = cfg!(windows)
                    && (err.kind() == std::io::ErrorKind::PermissionDenied
                        || matches!(err.raw_os_error(), Some(5) | Some(32)));
                last_err = Some(err);
                if !retryable || attempt == 4 {
                    break;
                }
                std::thread::sleep(std::time::Duration::from_millis(25 * (attempt + 1)));
            }
        }
    }
    Err(last_err.expect("at least one rename attempt"))
}

/// 原子写入 JSON：拒绝符号链接/目录/空文件名，使用 `PID + 随机后缀` 与 `create_new(true)` 创建同目录临时文件，
/// `sync_all` 后原子重命名替换（Windows 下对瞬态共享锁冲突做有限退避重试）。
pub(crate) fn write_json_atomic_with_options(
    path: &Path,
    value: &impl Serialize,
    owner_only: bool,
) -> Result<(), String> {
    use std::io::Write;

    let file_name = validate_atomic_target(path)?;

    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            if let Ok(meta) = std::fs::symlink_metadata(parent) {
                if meta.file_type().is_symlink() {
                    return Err(format!("拒绝写入符号链接父目录 ({})", parent.display()));
                }
            }
            std::fs::create_dir_all(parent)
                .map_err(|err| format!("创建输出目录失败 ({}): {err}", parent.display()))?;
        }
    }

    let bytes = serde_json::to_vec_pretty(value)
        .map_err(|err| format!("序列化 JSON 失败 ({}): {err}", path.display()))?;
    let suffix = random_hex(8)?;
    let tmp_name = format!(".{file_name}.{}.{suffix}.tmp", std::process::id());
    let tmp_path = path.with_file_name(tmp_name);

    let write_res = (|| -> Result<(), std::io::Error> {
        let mut opts = std::fs::OpenOptions::new();
        opts.write(true).create_new(true);
        #[cfg(unix)]
        if owner_only {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        #[cfg(not(unix))]
        let _ = owner_only;

        let mut file = opts.open(&tmp_path)?;
        file.write_all(&bytes)?;
        file.sync_all()?;
        drop(file);
        rename_with_retry(&tmp_path, path)?;
        Ok(())
    })();

    if let Err(err) = write_res {
        let _ = std::fs::remove_file(&tmp_path);
        return Err(format!("原子写入 JSON 失败 ({}): {err}", path.display()));
    }

    Ok(())
}

/// 以防符号链接、随机临时文件 + `create_new(true)` + `sync_all` + `rename` 原子写入 JSON。
pub fn write_json_atomic(path: &Path, value: &impl Serialize) -> Result<(), String> {
    write_json_atomic_with_options(path, value, false)
}

fn format_with_commas(value: u64) -> String {
    let digits = value.to_string();
    let mut out = String::with_capacity(digits.len() + digits.len() / 3);
    for (idx, ch) in digits.chars().enumerate() {
        if idx > 0 && (digits.len() - idx).is_multiple_of(3) {
            out.push(',');
        }
        out.push(ch);
    }
    out
}

#[derive(Default)]
struct DayMetrics {
    entry_count: u64,
    energy_spent: u64,
    energy_remaining: Option<u64>,
    realm_runs: u64,
    combat_runs: u64,
    bling_gained: u64,
    starlight_crystals_gained: u64,
    particles_gained: u64,
    realm_materials_gained: u64,
    combat_materials_gained: u64,
    open_world_pickups: u64,
    zhaoxi_score: Option<u64>,
    xinghai_score: Option<u64>,
}

impl DayMetrics {
    fn to_run_metrics(&self, is_day_summary: bool) -> RunMetrics {
        RunMetrics {
            is_day_summary,
            entry_count: self.entry_count,
            energy_spent: self.energy_spent,
            energy_remaining: self.energy_remaining,
            zhaoxi_score: self.zhaoxi_score,
            xinghai_score: self.xinghai_score,
            realm_runs: self.realm_runs,
            combat_runs: self.combat_runs,
            bling_gained: self.bling_gained,
            starlight_crystals_gained: self.starlight_crystals_gained,
            particles_gained: self.particles_gained,
            realm_materials_gained: self.realm_materials_gained,
            combat_materials_gained: self.combat_materials_gained,
            open_world_pickups: self.open_world_pickups,
        }
    }

    fn format_lines(&self, prefix: &str) -> Vec<String> {
        let mut lines = Vec::new();
        let mut score_parts = Vec::new();
        if let Some(score) = self.zhaoxi_score {
            score_parts.push(format!("朝夕心愿 {score}/500"));
        }
        if let Some(score) = self.xinghai_score {
            score_parts.push(format!("星海日常 {score}/500"));
        }
        if !score_parts.is_empty() {
            lines.push(format!("{prefix}{}", score_parts.join(" · ")));
        }

        let mut yield_parts = Vec::new();
        if self.energy_spent > 0 || self.realm_runs > 0 {
            if self.realm_runs > 0 {
                yield_parts.push(format!(
                    "消耗活跃能量 {}（幻境 {} 次）",
                    format_with_commas(self.energy_spent),
                    self.realm_runs
                ));
            } else {
                yield_parts.push(format!(
                    "消耗活跃能量 {}",
                    format_with_commas(self.energy_spent)
                ));
            }
        }
        if self.bling_gained > 0 {
            yield_parts.push(format!("噗灵 +{}", format_with_commas(self.bling_gained)));
        }
        if self.starlight_crystals_gained > 0 {
            yield_parts.push(format!(
                "星光结晶 +{}",
                format_with_commas(self.starlight_crystals_gained)
            ));
        }
        if self.particles_gained > 0 {
            yield_parts.push(format!(
                "闪光粒子 +{}",
                format_with_commas(self.particles_gained)
            ));
        }
        if !yield_parts.is_empty() {
            let mut joined = String::new();
            for part in yield_parts {
                if !joined.is_empty() {
                    if !joined.ends_with('）') {
                        joined.push(' ');
                    }
                    joined.push_str("· ");
                }
                joined.push_str(&part);
            }
            lines.push(format!("{prefix}{joined}"));
        }
        lines
    }
}

fn collect_entry_metrics<'a>(entries: &[&'a Value]) -> (DayMetrics, Vec<&'a str>) {
    let mut metrics = DayMetrics {
        entry_count: entries.len() as u64,
        ..DayMetrics::default()
    };
    let mut titles = Vec::new();

    for entry in entries {
        let cat = entry.get("category").and_then(Value::as_str);
        metrics.energy_spent += entry
            .get("energy_spent")
            .and_then(Value::as_u64)
            .unwrap_or(0);
        let runs = entry.get("runs").and_then(Value::as_u64).unwrap_or(0);
        if cat == Some("realm") {
            metrics.realm_runs += runs;
        } else if cat == Some("combat") {
            metrics.combat_runs += runs;
        }
        if let Some(items) = entry.get("items").and_then(Value::as_object) {
            for (name, raw_qty) in items {
                let Some(qty) = raw_qty.as_u64() else {
                    continue;
                };
                if qty == 0 {
                    continue;
                }
                match name.as_str() {
                    "噗灵" => metrics.bling_gained += qty,
                    "星光结晶" => metrics.starlight_crystals_gained += qty,
                    "闪光粒子" => metrics.particles_gained += qty,
                    _ => {}
                }
                if cat == Some("open_world") {
                    metrics.open_world_pickups += qty;
                } else if cat == Some("realm") && name != "噗灵" {
                    metrics.realm_materials_gained += qty;
                } else if cat == Some("combat") && name != "噗灵" {
                    metrics.combat_materials_gained += qty;
                }
            }
        }
        if let Some(meta) = entry.get("meta").and_then(Value::as_object) {
            if let Some(remaining) = meta.get("energy_remaining").and_then(Value::as_u64) {
                metrics.energy_remaining = Some(remaining);
            }
            if let Some(score) = meta.get("score").and_then(Value::as_u64) {
                match entry.get("task").and_then(Value::as_str) {
                    Some("zhaoxi") => {
                        metrics.zhaoxi_score =
                            Some(metrics.zhaoxi_score.map_or(score, |v| v.max(score)));
                    }
                    Some("xinghai") => {
                        metrics.xinghai_score =
                            Some(metrics.xinghai_score.map_or(score, |v| v.max(score)));
                    }
                    _ => {}
                }
            }
        }
        if let Some(title) = entry
            .get("title")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|title| !title.is_empty())
        {
            if !titles.contains(&title) && titles.len() < 4 {
                titles.push(title);
            }
        }
    }

    (metrics, titles)
}

fn summarize_entries(entries: &[&Value]) -> (Vec<String>, RunMetrics) {
    let (metrics, titles) = collect_entry_metrics(entries);
    let mut lines = metrics.format_lines("");
    if lines.is_empty() {
        lines = if titles.is_empty() {
            vec![format!("本轮记录 {} 条", entries.len())]
        } else {
            vec![format!("本轮记录 {} 条：{}", entries.len(), titles.join("、"))]
        };
    }
    (lines, metrics.to_run_metrics(false))
}

fn summarize_day_fallback(day_doc: &Value) -> (Vec<String>, Option<RunMetrics>) {
    let Some(summary) = day_doc.get("summary").and_then(Value::as_object) else {
        return (Vec::new(), None);
    };
    let entry_count = summary
        .get("entry_count")
        .and_then(Value::as_u64)
        .unwrap_or_else(|| {
            day_doc
                .get("entries")
                .and_then(Value::as_array)
                .map_or(0, |items| items.len() as u64)
        });
    let metrics = DayMetrics {
        entry_count,
        energy_spent: summary
            .get("energy_spent")
            .and_then(Value::as_u64)
            .unwrap_or(0),
        energy_remaining: summary.get("energy_remaining").and_then(Value::as_u64),
        realm_runs: summary
            .get("realm_runs")
            .and_then(Value::as_u64)
            .unwrap_or(0),
        combat_runs: summary
            .get("combat_runs")
            .and_then(Value::as_u64)
            .unwrap_or(0),
        bling_gained: summary
            .get("bling_gained")
            .and_then(Value::as_u64)
            .unwrap_or(0),
        starlight_crystals_gained: summary
            .get("starlight_crystals_gained")
            .and_then(Value::as_u64)
            .unwrap_or(0),
        particles_gained: summary
            .get("particles_gained")
            .and_then(Value::as_u64)
            .unwrap_or(0),
        realm_materials_gained: summary
            .get("realm_materials_gained")
            .and_then(Value::as_u64)
            .unwrap_or(0),
        combat_materials_gained: summary
            .get("combat_materials_gained")
            .and_then(Value::as_u64)
            .unwrap_or(0),
        open_world_pickups: summary
            .get("open_world_pickups")
            .and_then(Value::as_u64)
            .unwrap_or(0),
        zhaoxi_score: summary.get("zhaoxi_score").and_then(Value::as_u64),
        xinghai_score: summary.get("xinghai_score").and_then(Value::as_u64),
    };
    (
        metrics.format_lines("（当日汇总）"),
        Some(metrics.to_run_metrics(true)),
    )
}

/// 按 `entry.at >= started_at` 过滤本轮新增条目生成 `(summary_lines, metrics)`；为空时回退当日汇总并标注。
pub fn summarize_adventure_day_with_metrics(
    adventure_report: Option<&Value>,
    game_day: &str,
    started_at: &str,
) -> (Vec<String>, Option<RunMetrics>) {
    let Some(day_doc) = adventure_report
        .and_then(|report| report.get("days"))
        .and_then(|days| days.get(game_day))
    else {
        return (Vec::new(), None);
    };

    let started_dt = DateTime::parse_from_rfc3339(started_at).ok();
    let filtered: Vec<&Value> = match (
        started_dt,
        day_doc.get("entries").and_then(Value::as_array),
    ) {
        (Some(start), Some(entries)) => entries
            .iter()
            .filter(|entry| {
                entry
                    .get("at")
                    .and_then(Value::as_str)
                    .and_then(|raw| DateTime::parse_from_rfc3339(raw).ok())
                    .is_some_and(|at| at >= start)
            })
            .collect(),
        _ => Vec::new(),
    };

    if !filtered.is_empty() {
        let (lines, metrics) = summarize_entries(&filtered);
        (lines, Some(metrics))
    } else {
        summarize_day_fallback(day_doc)
    }
}

/// 按 `entry.at >= started_at` 过滤本轮新增条目生成 `summary_lines`；为空时回退当日汇总并标注。
pub fn summarize_adventure_day(
    adventure_report: Option<&Value>,
    game_day: &str,
    started_at: &str,
) -> Vec<String> {
    summarize_adventure_day_with_metrics(adventure_report, game_day, started_at).0
}

/// 提取当日已确认发现的 `giant_meteor` 观测写入 `highlights`。
pub fn extract_highlights(giant_meteor: Option<&Value>, game_day: &str) -> Vec<String> {
    let Some(obs) = giant_meteor.and_then(Value::as_object) else {
        return Vec::new();
    };
    let is_today = obs.get("game_day").and_then(Value::as_str) == Some(game_day);
    let is_found = obs.get("outcome").and_then(Value::as_str) == Some("found");
    let has_valid_checked_at = obs
        .get("checked_at")
        .and_then(Value::as_str)
        .is_some_and(|raw| DateTime::parse_from_rfc3339(raw).is_ok());
    if is_today && is_found && has_valid_checked_at {
        vec!["giant_meteor_found".to_string()]
    } else {
        Vec::new()
    }
}

fn sanitize_duration_secs(raw: Option<f64>) -> Option<f64> {
    raw.filter(|value| value.is_finite() && *value >= 0.0)
        .map(|value| (value * 100.0).round() / 100.0)
}

fn compute_duration_secs(started_at: &str, finished_at: &str) -> f64 {
    if let (Ok(start_dt), Ok(end_dt)) = (
        DateTime::parse_from_rfc3339(started_at),
        DateTime::parse_from_rfc3339(finished_at),
    ) {
        let millis = end_dt.signed_duration_since(start_dt).num_milliseconds();
        return (millis.max(0) as f64) / 1000.0;
    }
    0.0
}

/// 纯函数构建指定版本（`1` 或 `2`）的 `RunReport`，支持注入文本脱敏器。
///
/// 满足跨仓冻结不变量：`instance_name` 恒为非空字符串，`finished_at` 不早于 `started_at`。
/// 当 `schema_version == 1` 时，不序列化任何 v2 扩展字段，保证旧版插件 100% 兼容。
pub fn build_run_report_versioned_with_redactor(
    request: &FinalizeRunRequest,
    mut finished_at: String,
    snapshot: &ReportDataSnapshot,
    schema_version: u32,
    redact: impl Fn(&str) -> String,
) -> RunReport {
    let effective_version = if schema_version == 2 { 2 } else { 1 };
    let started_at = request
        .started_at
        .clone()
        .filter(|value| !value.trim().is_empty())
        .unwrap_or_else(|| finished_at.clone());
    if let (Ok(start_dt), Ok(end_dt)) = (
        DateTime::parse_from_rfc3339(&started_at),
        DateTime::parse_from_rfc3339(&finished_at),
    ) {
        if end_dt < start_dt {
            finished_at = started_at.clone();
        }
    }
    let instance_name = request
        .instance_name
        .as_deref()
        .filter(|name| !name.trim().is_empty())
        .unwrap_or("unknown")
        .to_string();
    let (summary_lines, metrics) = summarize_adventure_day_with_metrics(
        snapshot.adventure_report.as_ref(),
        &snapshot.game_day,
        &started_at,
    );
    let highlights = extract_highlights(snapshot.giant_meteor.as_ref(), &snapshot.game_day);
    let failed_tasks = request
        .failed_tasks
        .iter()
        .map(|task| FailedTaskSummary {
            label: redact(&task.label),
            detail: redact(&task.detail),
        })
        .collect();

    let (duration_secs, report_metrics, report_tasks) = if effective_version == 2 {
        let tasks = request
            .tasks
            .iter()
            .map(|task| RunTaskSummary {
                label: redact(&task.label),
                status: task.status,
                duration_secs: sanitize_duration_secs(task.duration_secs),
                detail: task
                    .detail
                    .as_deref()
                    .map(|text| redact(text))
                    .filter(|text| !text.trim().is_empty()),
            })
            .collect();
        (
            Some(compute_duration_secs(&started_at, &finished_at)),
            metrics,
            Some(tasks),
        )
    } else {
        (None, None, None)
    };

    RunReport {
        schema_version: effective_version,
        outcome: request.outcome,
        exit_code: request.outcome.exit_code(),
        instance_name,
        started_at,
        finished_at,
        duration_secs,
        message: redact(&request.message),
        summary_lines,
        highlights,
        failed_tasks,
        diagnostics_dir: request.diagnostics_dir.clone(),
        metrics: report_metrics,
        tasks: report_tasks,
    }
}

/// 纯函数构建 `RunReport v1` 结构，支持注入文本脱敏器。
pub fn build_run_report_with_redactor(
    request: &FinalizeRunRequest,
    finished_at: String,
    snapshot: &ReportDataSnapshot,
    redact: impl Fn(&str) -> String,
) -> RunReport {
    build_run_report_versioned_with_redactor(request, finished_at, snapshot, 1, redact)
}

/// 纯函数构建 `RunReport v1` 结构（不做额外文本替换）。
pub fn build_run_report(
    request: &FinalizeRunRequest,
    finished_at: String,
    snapshot: &ReportDataSnapshot,
) -> RunReport {
    build_run_report_with_redactor(request, finished_at, snapshot, |text| text.to_string())
}


fn write_report_if_configured(request: &FinalizeRunRequest) -> Result<Option<PathBuf>, String> {
    let Some(path) = get_run_report_path() else {
        return Ok(None);
    };

    let mut effective_request = request.clone();
    if effective_request.started_at.is_none() {
        effective_request.started_at = get_process_started_at().map(str::to_string);
    }
    if effective_request
        .instance_name
        .as_deref()
        .is_none_or(|name| name.trim().is_empty())
    {
        effective_request.instance_name = get_cli_instance_name().map(str::to_string);
    }

    let snapshot = REPORT_SNAPSHOT_PROVIDER
        .get()
        .map(|provider| provider())
        .unwrap_or_else(|| ReportDataSnapshot {
            adventure_report: None,
            giant_meteor: None,
            game_day: game_day_for_utc(Utc::now()),
        });
    let finished_at = Local::now().to_rfc3339_opts(SecondsFormat::Secs, false);
    let report = build_run_report_versioned_with_redactor(
        &effective_request,
        finished_at,
        &snapshot,
        get_run_report_version(),
        redact_report_text,
    );
    write_json_atomic(path, &report)?;
    Ok(Some(path.to_path_buf()))
}

/// 从已解析的配置 JSON 提取实例名数组并序列化为 UTF-8 JSON 字符串。
///
/// 保留原始顺序与重名条目，以便外部调用方识别重名风险。
pub fn list_instances_json(config: &Value) -> Result<String, String> {
    let instances = config
        .get("instances")
        .and_then(Value::as_array)
        .ok_or_else(|| "配置缺少有效的 instances 数组".to_string())?;

    let mut names = Vec::with_capacity(instances.len());
    for (index, item) in instances.iter().enumerate() {
        let name = item
            .get("name")
            .and_then(Value::as_str)
            .ok_or_else(|| format!("配置中第 {} 个实例缺少有效的 name 字符串", index + 1))?;
        names.push(name);
    }

    serde_json::to_string(&names).map_err(|err| format!("序列化实例列表失败: {err}"))
}

/// 统一落盘可选 `--run-report` 并以标准退出码退出应用（幂等单次）。
pub fn finalize_with_report(
    app: &tauri::AppHandle,
    request: FinalizeRunRequest,
) -> Result<i32, String> {
    let exit_code = request.outcome.exit_code();
    if !try_begin_exit() {
        log::debug!(
            "finalize_autostart_run ignored duplicate call for outcome={}",
            request.outcome.as_str()
        );
        return Ok(exit_code);
    }

    match write_report_if_configured(&request) {
        Ok(Some(path)) => log::info!("run report written to {}", path.display()),
        Ok(None) => {}
        Err(err) => log::error!("failed to write run report: {err}"),
    }
    cleanup_control_file();

    log::info!(
        "finalize_autostart_run: outcome={} exit_code={} instance={:?} failed_tasks={} message={}",
        request.outcome.as_str(),
        exit_code,
        request.instance_name,
        request.failed_tasks.len(),
        request.message
    );
    crate::app_shutdown::begin_app_shutdown(app.clone(), exit_code);
    Ok(exit_code)
}

/// 统一结束 `--quit-after-run` 自动执行会话并按标准退出码退出应用。
#[tauri::command]
pub fn finalize_autostart_run(
    app: tauri::AppHandle,
    request: FinalizeRunRequest,
) -> Result<i32, String> {
    if is_external_stop_in_progress() {
        log::info!(
            "finalize_autostart_run deferred to external stop-and-quit (ignored frontend outcome={})",
            request.outcome.as_str()
        );
        return Ok(RunOutcome::Cancelled.exit_code());
    }
    finalize_with_report(&app, request)
}

mod update;
pub use update::*;

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn run_outcome_maps_to_frozen_exit_codes() {
        let cases = [
            (RunOutcome::Succeeded, 0, "succeeded"),
            (RunOutcome::Partial, 2, "partial"),
            (RunOutcome::Failed, 1, "failed"),
            (RunOutcome::RestartRequired, 10, "restart_required"),
            (RunOutcome::Cancelled, 130, "cancelled"),
        ];

        for (outcome, expected_code, expected_name) in cases {
            assert_eq!(outcome.exit_code(), expected_code);
            assert_eq!(outcome.as_str(), expected_name);
            let serialized = serde_json::to_string(&outcome).unwrap();
            assert_eq!(serialized, format!("\"{expected_name}\""));
            let roundtrip: RunOutcome = serde_json::from_str(&serialized).unwrap();
            assert_eq!(roundtrip, outcome);
        }
    }

    #[test]
    fn list_instances_json_preserves_order_unicode_and_duplicates() {
        let config = json!({
            "version": "1.0",
            "instances": [
                { "id": "a", "name": "全套日常" },
                { "id": "b", "name": "活动" },
                { "id": "c", "name": "全套日常" }
            ],
            "settings": {}
        });

        let output = list_instances_json(&config).unwrap();
        assert_eq!(output, r#"["全套日常","活动","全套日常"]"#);
    }

    #[test]
    fn list_instances_json_handles_empty_and_rejects_invalid_shape() {
        assert_eq!(list_instances_json(&json!({ "instances": [] })).unwrap(), "[]");
        assert!(list_instances_json(&json!({ "instances": "oops" })).is_err());
        assert!(list_instances_json(&json!({})).is_err());
        assert!(list_instances_json(&json!({ "instances": [{ "id": "missing-name" }] })).is_err());
    }

    #[test]
    fn game_day_for_utc_uses_four_am_utc_plus_eight_cutoff() {
        let before_reset = DateTime::parse_from_rfc3339("2026-12-25T19:59:59Z")
            .unwrap()
            .with_timezone(&Utc);
        let at_reset = DateTime::parse_from_rfc3339("2026-12-25T20:00:00Z")
            .unwrap()
            .with_timezone(&Utc);
        assert_eq!(game_day_for_utc(before_reset), "2026-12-25");
        assert_eq!(game_day_for_utc(at_reset), "2026-12-26");
    }

    #[test]
    fn build_run_report_filters_entries_since_started_at_and_extracts_giant_meteor() {
        let snapshot = ReportDataSnapshot {
            game_day: "2026-12-26".to_string(),
            adventure_report: Some(json!({
                "schema_version": 1,
                "days": {
                    "2026-12-26": {
                        "summary": {
                            "energy_spent": 999,
                            "realm_runs": 99,
                            "bling_gained": 999999,
                            "zhaoxi_score": 500,
                            "xinghai_score": 500
                        },
                        "entries": [
                            {
                                "at": "2026-12-26T04:10:00+08:00",
                                "category": "realm",
                                "task": "realm",
                                "energy_spent": 200,
                                "runs": 10,
                                "items": { "噗灵": 100000 }
                            },
                            {
                                "at": "2026-12-26T08:05:00+08:00",
                                "category": "daily",
                                "task": "zhaoxi",
                                "title": "朝夕心愿",
                                "meta": { "score": 500 }
                            },
                            {
                                "at": "2026-12-26T08:12:00+08:00",
                                "category": "realm",
                                "task": "realm",
                                "title": "幻境挑战",
                                "energy_spent": 350,
                                "runs": 22,
                                "items": { "噗灵": 340000 }
                            }
                        ]
                    }
                }
            })),
            giant_meteor: Some(json!({
                "game_day": "2026-12-26",
                "outcome": "found",
                "checked_at": "2026-12-26T08:15:00+08:00"
            })),
        };
        let request = FinalizeRunRequest {
            outcome: RunOutcome::Partial,
            instance_name: Some("全套日常".to_string()),
            started_at: Some("2026-12-26T08:00:00+08:00".to_string()),
            message: "主流程已完成，1 个子任务未完成".to_string(),
            failed_tasks: vec![FailedTaskSummary {
                label: "美鸭梨挖掘".to_string(),
                detail: "挖掘位冷却中".to_string(),
            }],
            diagnostics_dir: Some("debug/on_error/case1".to_string()),
            tasks: vec![],
        };

        let report = build_run_report(&request, "2026-12-26T08:18:12+08:00".to_string(), &snapshot);
        assert_eq!(report.schema_version, 1);
        assert_eq!(report.outcome, RunOutcome::Partial);
        assert_eq!(report.exit_code, 2);
        assert!(report.duration_secs.is_none());
        assert!(report.metrics.is_none());
        assert!(report.tasks.is_none());
        let serialized = serde_json::to_value(&report).unwrap();
        assert!(serialized.get("duration_secs").is_none());
        assert!(serialized.get("metrics").is_none());
        assert!(serialized.get("tasks").is_none());
        assert_eq!(
            report.summary_lines,
            vec![
                "朝夕心愿 500/500".to_string(),
                "消耗活跃能量 350（幻境 22 次）· 噗灵 +340,000".to_string(),
            ]
        );
        assert_eq!(report.highlights, vec!["giant_meteor_found".to_string()]);
        assert_eq!(report.diagnostics_dir.as_deref(), Some("debug/on_error/case1"));
    }

    #[test]
    fn build_run_report_falls_back_to_annotated_day_summary_when_no_new_entries() {
        let snapshot = ReportDataSnapshot {
            game_day: "2026-12-26".to_string(),
            adventure_report: Some(json!({
                "schema_version": 1,
                "days": {
                    "2026-12-26": {
                        "summary": {
                            "energy_spent": 120,
                            "realm_runs": 3,
                            "bling_gained": 50000,
                            "zhaoxi_score": 500,
                            "xinghai_score": 500
                        },
                        "entries": [
                            {
                                "at": "2026-12-26T05:00:00+08:00",
                                "category": "realm",
                                "energy_spent": 120,
                                "runs": 3,
                                "items": { "噗灵": 50000 }
                            }
                        ]
                    }
                }
            })),
            giant_meteor: Some(json!({
                "game_day": "2026-12-25",
                "outcome": "found",
                "checked_at": "2026-12-25T10:00:00+08:00"
            })),
        };
        let request = FinalizeRunRequest {
            outcome: RunOutcome::Succeeded,
            instance_name: Some("全套日常".to_string()),
            started_at: Some("2026-12-26T09:00:00+08:00".to_string()),
            message: "任务执行完成".to_string(),
            failed_tasks: vec![],
            diagnostics_dir: None,
            tasks: vec![],
        };

        let report = build_run_report(&request, "2026-12-26T09:05:00+08:00".to_string(), &snapshot);
        assert_eq!(
            report.summary_lines,
            vec![
                "（当日汇总）朝夕心愿 500/500 · 星海日常 500/500".to_string(),
                "（当日汇总）消耗活跃能量 120（幻境 3 次）· 噗灵 +50,000".to_string(),
            ]
        );
        assert!(report.highlights.is_empty());
    }

    #[test]
    fn write_json_atomic_creates_parent_dirs_and_leaves_no_tmp_file() {
        let dir = std::env::temp_dir().join(format!(
            "maanikki-automation-contract-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        let target = dir.join("nested").join("run-report.json");
        let payload = json!({ "schema_version": 1, "ok": true });

        write_json_atomic(&target, &payload).unwrap();
        let read_back: Value =
            serde_json::from_str(&std::fs::read_to_string(&target).unwrap()).unwrap();
        assert_eq!(read_back, payload);
        let leftovers: Vec<_> = std::fs::read_dir(target.parent().unwrap())
            .unwrap()
            .filter_map(Result::ok)
            .filter(|e| e.file_name().to_string_lossy().ends_with(".tmp"))
            .collect();
        assert!(leftovers.is_empty());

        assert!(write_json_atomic(dir.as_path(), &payload).is_err());
        assert!(write_json_atomic(Path::new(""), &payload).is_err());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn build_run_report_with_redactor_sanitizes_message_and_failed_details() {
        let snapshot = ReportDataSnapshot {
            game_day: "2026-12-26".to_string(),
            adventure_report: None,
            giant_meteor: None,
        };
        let request = FinalizeRunRequest {
            outcome: RunOutcome::Partial,
            instance_name: Some("全套日常".to_string()),
            started_at: Some("2026-12-26T09:00:00+08:00".to_string()),
            message: "failed token=secret123".to_string(),
            failed_tasks: vec![FailedTaskSummary {
                label: "任务A".to_string(),
                detail: "path C:\\Users\\Alice\\foo token=secret456".to_string(),
            }],
            diagnostics_dir: None,
            tasks: vec![],
        };
        let report = build_run_report_with_redactor(
            &request,
            "2026-12-26T09:01:00+08:00".to_string(),
            &snapshot,
            |s| s.replace("secret123", "<redacted>").replace("secret456", "<redacted>"),
        );
        assert!(!report.message.contains("secret123"));
        assert!(!report.failed_tasks[0].detail.contains("secret456"));
    }

    #[test]
    fn build_run_report_guarantees_non_empty_instance_name_and_monotonic_timestamps() {
        let snapshot = ReportDataSnapshot {
            game_day: "2026-12-26".to_string(),
            adventure_report: None,
            giant_meteor: None,
        };
        let request = FinalizeRunRequest {
            outcome: RunOutcome::Failed,
            instance_name: Some("   ".to_string()),
            started_at: Some("2026-12-26T09:00:05+08:00".to_string()),
            message: "启动失败".to_string(),
            failed_tasks: vec![],
            diagnostics_dir: None,
            tasks: vec![],
        };

        let report = build_run_report(&request, "2026-12-26T09:00:01+08:00".to_string(), &snapshot);
        assert_eq!(report.instance_name, "unknown");
        assert_eq!(report.started_at, "2026-12-26T09:00:05+08:00");
        assert_eq!(report.finished_at, "2026-12-26T09:00:05+08:00");
    }

    #[test]
    fn generate_stop_token_hex_produces_unique_64_lowercase_hex_chars() {
        let token_a = generate_stop_token_hex().unwrap();
        let token_b = generate_stop_token_hex().unwrap();
        assert_eq!(token_a.len(), 64);
        assert_eq!(token_b.len(), 64);
        assert!(token_a
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)));
        assert_ne!(token_a, token_b);
    }

    #[test]
    fn constant_time_eq_checks_exact_value_and_rejects_empty() {
        assert!(constant_time_eq("abcdef0123", "abcdef0123"));
        assert!(!constant_time_eq("abcdef0123", "abcdef0124"));
        assert!(!constant_time_eq("abcdef0123", "abcdef012"));
        assert!(!constant_time_eq("", ""));
    }

    #[test]
    fn resolve_control_instance_respects_autostart_and_handles_edge_cases() {
        let config = json!({
            "instances": [
                { "id": "id-1", "name": "全套日常" },
                { "id": "id-2", "name": "重名" },
                { "id": "id-3", "name": "重名" },
                { "id": "id-4", "name": "活动" }
            ],
            "settings": { "autoStartInstanceId": "id-1" }
        });
        assert_eq!(
            resolve_control_instance(&config, true, Some("全套日常")),
            ("id-1".to_string(), "全套日常".to_string())
        );
        assert_eq!(
            resolve_control_instance(&config, true, Some("重名")),
            (String::new(), "重名".to_string())
        );
        assert_eq!(
            resolve_control_instance(&config, true, Some("不存在")),
            (String::new(), "不存在".to_string())
        );
        assert_eq!(
            resolve_control_instance(&config, true, None),
            ("id-1".to_string(), "全套日常".to_string())
        );
        assert_eq!(
            resolve_control_instance(&config, false, Some("活动")),
            ("id-1".to_string(), "全套日常".to_string())
        );
    }

    #[test]
    fn write_and_cleanup_control_info_verify_pid_and_token_ownership() {
        let dir = std::env::temp_dir().join(format!(
            "maanikki-control-info-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        let path = dir.join("ctrl").join("control.json");
        let token = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
        let session = ControlSession::from_token(
            path.clone(),
            token.to_string(),
            "r4zjq9d".to_string(),
            "全套日常".to_string(),
        );
        let info = session.build_info(12701);
        write_control_info(&path, &info).unwrap();

        let read_back: ControlInfo =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(read_back.schema_version, 1);
        assert_eq!(read_back.webserver_port, 12701);
        assert_eq!(read_back.instance_id, "r4zjq9d");
        assert_eq!(read_back.instance_name, "全套日常");

        // PID 或 token 不匹配时拒绝误删
        cleanup_control_file_in(&path, info.pid.wrapping_add(1), token);
        assert!(path.is_file());
        cleanup_control_file_in(
            &path,
            info.pid,
            "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
        );
        assert!(path.is_file());

        // PID 与 token 同时匹配时才删除
        cleanup_control_file_in(&path, info.pid, token);
        assert!(!path.exists());

        // 非 ControlInfo 格式的外部文件拒绝删除
        std::fs::write(&path, "foreign-content").unwrap();
        cleanup_control_file_in(&path, info.pid, token);
        assert!(path.is_file());

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn external_stop_gate_is_single_shot() {
        assert!(!is_external_stop_in_progress());
        assert!(try_begin_external_stop());
        assert!(is_external_stop_in_progress());
        assert!(!try_begin_external_stop());
    }

    #[test]
    fn run_report_v2_emits_metrics_duration_and_redacted_tasks() {
        let snapshot = ReportDataSnapshot {
            game_day: "2026-12-26".to_string(),
            adventure_report: Some(json!({
                "schema_version": 1,
                "days": {
                    "2026-12-26": {
                        "summary": {
                            "energy_spent": 999,
                            "energy_remaining": 40,
                            "realm_runs": 99,
                            "bling_gained": 999999,
                            "zhaoxi_score": 500
                        },
                        "entries": [
                            {
                                "at": "2026-12-26T08:05:00+08:00",
                                "category": "daily",
                                "task": "zhaoxi",
                                "title": "朝夕心愿",
                                "meta": { "score": 500 }
                            },
                            {
                                "at": "2026-12-26T08:12:00+08:00",
                                "category": "realm",
                                "task": "double_jihua",
                                "title": "幻境挑战",
                                "energy_spent": 200,
                                "runs": 20,
                                "items": { "噗灵": 340000, "纯真丝线": 15 },
                                "meta": { "energy_remaining": 120 }
                            }
                        ]
                    }
                }
            })),
            giant_meteor: None,
        };
        let request = FinalizeRunRequest {
            outcome: RunOutcome::Partial,
            instance_name: Some("全套日常".to_string()),
            started_at: Some("2026-12-26T08:00:00+08:00".to_string()),
            message: "token=abc".to_string(),
            failed_tasks: vec![FailedTaskSummary {
                label: "美鸭梨挖掘".to_string(),
                detail: "secret=xyz".to_string(),
            }],
            diagnostics_dir: None,
            tasks: vec![
                RunTaskSummary {
                    label: "朝夕心愿".to_string(),
                    status: RunTaskStatus::Succeeded,
                    duration_secs: Some(42.567),
                    detail: None,
                },
                RunTaskSummary {
                    label: "美鸭梨挖掘".to_string(),
                    status: RunTaskStatus::Failed,
                    duration_secs: Some(-1.0),
                    detail: Some("secret=xyz".to_string()),
                },
            ],
        };
        let report = build_run_report_versioned_with_redactor(
            &request,
            "2026-12-26T08:18:12+08:00".to_string(),
            &snapshot,
            2,
            |s| s.replace("abc", "<r>").replace("xyz", "<r>"),
        );
        assert_eq!(report.schema_version, 2);
        assert_eq!(report.duration_secs, Some(1092.0));
        let metrics = report.metrics.expect("metrics present");
        assert!(!metrics.is_day_summary);
        assert_eq!(metrics.entry_count, 2);
        assert_eq!(metrics.energy_spent, 200);
        assert_eq!(metrics.energy_remaining, Some(120));
        assert_eq!(metrics.zhaoxi_score, Some(500));
        assert_eq!(metrics.realm_runs, 20);
        assert_eq!(metrics.bling_gained, 340000);
        assert_eq!(metrics.realm_materials_gained, 15);
        let tasks = report.tasks.expect("tasks present");
        assert_eq!(tasks.len(), 2);
        assert_eq!(tasks[0].duration_secs, Some(42.57));
        assert_eq!(tasks[1].duration_secs, None);
        assert_eq!(tasks[1].detail.as_deref(), Some("secret=<r>"));
        assert!(parse_run_report_version(1).is_ok());
        assert!(parse_run_report_version(2).is_ok());
        assert!(parse_run_report_version(3).is_err());
    }

}
