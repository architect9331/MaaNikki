//! Agent 相关命令
//!
//! 提供 MaaFramework Agent 启动和管理功能

use log::{debug, error, info, warn};
use std::collections::HashMap;
use std::fs::OpenOptions;
use std::io::{BufRead, BufReader, BufWriter, Write};
use std::path::{Component, Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::thread;

use chrono::Local;
use tauri::{Emitter, Manager, State};

use maa_framework::agent_client::AgentClient;
use maa_framework::controller::Controller;
use maa_framework::resource::Resource;
use maa_framework::tasker::Tasker;

use super::app_config::AppConfigState;
use super::types::{AgentConfig, ControllerInfo, MaaState, TaskConfig};
use super::utils::{
    canonical_subpath, emit_callback_event, get_exe_directory, get_logs_dir, handle_task_callback,
    normalize_path,
};
use regex::Regex;
use std::sync::LazyLock;
use std::time::{Duration, Instant};

#[cfg(windows)]
fn assign_child_to_kill_job(child: &Child) {
    use std::ffi::c_void;
    use std::os::windows::io::AsRawHandle;

    const JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS: i32 = 9;
    const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: u32 = 0x0000_2000;

    #[repr(C)]
    #[derive(Default)]
    struct IoCounters {
        read_operation_count: u64,
        write_operation_count: u64,
        other_operation_count: u64,
        read_transfer_count: u64,
        write_transfer_count: u64,
        other_transfer_count: u64,
    }

    #[repr(C)]
    #[derive(Default)]
    struct JobObjectBasicLimitInformation {
        per_process_user_time_limit: i64,
        per_job_user_time_limit: i64,
        limit_flags: u32,
        minimum_working_set_size: usize,
        maximum_working_set_size: usize,
        active_process_limit: u32,
        affinity: usize,
        priority_class: u32,
        scheduling_class: u32,
    }

    #[repr(C)]
    #[derive(Default)]
    struct JobObjectExtendedLimitInformation {
        basic_limit_information: JobObjectBasicLimitInformation,
        io_info: IoCounters,
        process_memory_limit: usize,
        job_memory_limit: usize,
        peak_process_memory_used: usize,
        peak_job_memory_used: usize,
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn CreateJobObjectW(security_attrs: *mut c_void, name: *const u16) -> *mut c_void;
        fn SetInformationJobObject(
            job: *mut c_void,
            info_class: i32,
            info: *const c_void,
            info_len: u32,
        ) -> i32;
        fn AssignProcessToJobObject(job: *mut c_void, process: *mut c_void) -> i32;
        fn CloseHandle(handle: *mut c_void) -> i32;
    }

    static AGENT_JOB: OnceLock<usize> = OnceLock::new();
    let job = *AGENT_JOB.get_or_init(|| unsafe {
        let h = CreateJobObjectW(std::ptr::null_mut(), std::ptr::null());
        if h.is_null() {
            warn!("[agent] CreateJobObjectW failed");
            return 0;
        }
        let mut info = JobObjectExtendedLimitInformation::default();
        info.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if SetInformationJobObject(
            h,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            &info as *const _ as *const c_void,
            std::mem::size_of::<JobObjectExtendedLimitInformation>() as u32,
        ) == 0
        {
            warn!("[agent] SetInformationJobObject failed");
            CloseHandle(h);
            return 0;
        }
        h as usize
    });

    if job != 0 {
        unsafe {
            if AssignProcessToJobObject(job as *mut c_void, child.as_raw_handle() as *mut c_void)
                == 0
            {
                warn!(
                    "[agent] AssignProcessToJobObject failed for pid {}: {}",
                    child.id(),
                    std::io::Error::last_os_error()
                );
            }
        }
    }
}

/// Agent 输出批处理时间窗口：合并高频逐行日志，降低 Tauri IPC 与 WebSocket 广播频率
const AGENT_OUTPUT_BATCH_WINDOW: Duration = Duration::from_millis(36);
/// 单批最大行数阈值：达到后立即 flush，避免高频日志期间出现可见延迟或饥饿
const AGENT_OUTPUT_BATCH_MAX_LINES: usize = 48;

/// 带用户态缓冲的 Agent 日志文件写入器（延迟打开、批量/定时/错误 flush，避免逐行 syscall）
struct AgentLogWriter {
    path: PathBuf,
    writer: Option<BufWriter<std::fs::File>>,
    pending_lines: usize,
    last_flush: Instant,
}

impl AgentLogWriter {
    const BUFFER_CAPACITY: usize = 16 * 1024;
    const FLUSH_LINE_THRESHOLD: usize = 32;
    const FLUSH_INTERVAL: Duration = Duration::from_millis(500);

    fn new(path: PathBuf) -> Self {
        Self {
            path,
            writer: None,
            pending_lines: 0,
            last_flush: Instant::now(),
        }
    }

    fn write_line(&mut self, stream: &str, line: &str, force_flush: bool) {
        if self.writer.is_none() {
            self.writer = OpenOptions::new()
                .create(true)
                .append(true)
                .open(&self.path)
                .ok()
                .map(|file| BufWriter::with_capacity(Self::BUFFER_CAPACITY, file));
        }
        if let Some(writer) = self.writer.as_mut() {
            let timestamp = Local::now().format("%Y-%m-%d %H:%M:%S");
            let _ = writeln!(writer, "{} [{}] {}", timestamp, stream, line);
            self.pending_lines += 1;
            if force_flush
                || self.pending_lines >= Self::FLUSH_LINE_THRESHOLD
                || self.last_flush.elapsed() >= Self::FLUSH_INTERVAL
            {
                let _ = writer.flush();
                self.pending_lines = 0;
                self.last_flush = Instant::now();
            }
        }
    }

    fn flush(&mut self) {
        if let Some(writer) = self.writer.as_mut() {
            let _ = writer.flush();
            self.pending_lines = 0;
            self.last_flush = Instant::now();
        }
    }
}

impl Drop for AgentLogWriter {
    fn drop(&mut self) {
        self.flush();
    }
}

/// Agent 输出事件载荷
#[derive(Clone, serde::Serialize)]
pub struct AgentOutputEvent {
    pub instance_id: String,
    pub stream: String,
    pub line: String,
}

struct AgentOutputBatchState {
    lines: Vec<String>,
    first_stream: Option<String>,
    has_mixed_streams: bool,
    flush_deadline: Option<Instant>,
    closed: bool,
}

struct AgentOutputBatcherInner {
    app: tauri::AppHandle,
    instance_id: String,
    state: Mutex<AgentOutputBatchState>,
    notify: Condvar,
}

pub(crate) struct AgentOutputBatcher {
    inner: Arc<AgentOutputBatcherInner>,
}

impl AgentOutputBatcher {
    pub(crate) fn new(app: tauri::AppHandle, instance_id: String) -> Arc<Self> {
        let inner = Arc::new(AgentOutputBatcherInner {
            app,
            instance_id,
            state: Mutex::new(AgentOutputBatchState {
                lines: Vec::with_capacity(AGENT_OUTPUT_BATCH_MAX_LINES),
                first_stream: None,
                has_mixed_streams: false,
                flush_deadline: None,
                closed: false,
            }),
            notify: Condvar::new(),
        });
        let worker = Arc::clone(&inner);
        thread::spawn(move || Self::flush_loop(worker));
        Arc::new(Self { inner })
    }

    pub(crate) fn enqueue(&self, stream: &str, line: &str) {
        let mut state = self.inner.state.lock().unwrap_or_else(|e| e.into_inner());
        if state.closed {
            return;
        }
        let was_empty = state.flush_deadline.is_none();
        state.lines.push(line.to_string());
        match state.first_stream.as_ref() {
            None => state.first_stream = Some(stream.to_string()),
            Some(existing) if existing != stream => state.has_mixed_streams = true,
            _ => {}
        }
        let reached_batch_limit = state.lines.len() >= AGENT_OUTPUT_BATCH_MAX_LINES;
        if was_empty {
            state.flush_deadline = Some(Instant::now() + AGENT_OUTPUT_BATCH_WINDOW);
            self.inner.notify.notify_one();
        } else if reached_batch_limit {
            state.flush_deadline = Some(Instant::now());
            self.inner.notify.notify_one();
        }
    }

    fn flush_loop(inner: Arc<AgentOutputBatcherInner>) {
        loop {
            let payload = {
                let mut state = inner.state.lock().unwrap_or_else(|e| e.into_inner());
                loop {
                    if let Some(deadline) = state.flush_deadline {
                        let now = Instant::now();
                        if state.lines.len() < AGENT_OUTPUT_BATCH_MAX_LINES
                            && deadline > now
                            && !state.closed
                        {
                            let (guard, _) = inner
                                .notify
                                .wait_timeout(state, deadline.duration_since(now))
                                .unwrap_or_else(|e| e.into_inner());
                            state = guard;
                            continue;
                        }
                        state.flush_deadline = None;
                        if !state.lines.is_empty() {
                            let merged_line = state.lines.join("\n");
                            state.lines.clear();
                            let first_stream = state.first_stream.take();
                            let stream = if state.has_mixed_streams {
                                "mixed".to_string()
                            } else {
                                first_stream.unwrap_or_else(|| "stdout".to_string())
                            };
                            state.has_mixed_streams = false;
                            break Some((stream, merged_line));
                        }
                    }
                    if state.closed {
                        return;
                    }
                    state = inner
                        .notify
                        .wait(state)
                        .unwrap_or_else(|e| e.into_inner());
                }
            };

            if let Some((stream, merged_line)) = payload {
                emit_agent_output(&inner.app, &inner.instance_id, &stream, &merged_line);
            }
        }
    }
}

impl Drop for AgentOutputBatcher {
    fn drop(&mut self) {
        let mut state = self.inner.state.lock().unwrap_or_else(|e| e.into_inner());
        state.closed = true;
        self.inner.notify.notify_all();
    }
}

/// 发送 Agent 输出事件（Tauri WebView + WebSocket 浏览器客户端）
fn emit_agent_output(app: &tauri::AppHandle, instance_id: &str, stream: &str, line: &str) {
    let clean_line = strip_ansi_escapes(line);

    // 广播到所有 WebSocket 客户端
    if let Some(ws) = app.try_state::<Arc<crate::ws_broadcast::WsBroadcast>>() {
        ws.send(crate::ws_broadcast::WsEvent::AgentOutput {
            instance_id: instance_id.to_string(),
            stream: stream.to_string(),
            line: clean_line.clone(),
        });
    }

    // 发送到 Tauri WebView
    let event = AgentOutputEvent {
        instance_id: instance_id.to_string(),
        stream: stream.to_string(),
        line: clean_line,
    };
    if let Err(e) = app.emit("maa-agent-output", event) {
        log::error!("[agent_output] Failed to emit event: {}", e);
    }
}

/// 移除 ANSI 转义序列
static ANSI_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07?").unwrap());

fn strip_ansi_escapes(s: &str) -> String {
    if !s.as_bytes().contains(&0x1b) {
        return s.to_owned();
    }
    ANSI_RE.replace_all(s, "").into_owned()
}

/// 判断给定 child_exec 是否是“裸命令名”（仅包含单个普通组件且不含路径分隔符）。
///
/// 例如 `python` / `node` / `git` 返回 true，`./agent.py` / `subdir/tool` 返回 false。
fn is_bare_command(child_exec: &str, path: &Path) -> bool {
    // `python/`、`python\` 这类带分隔符输入应视为路径而非裸命令。
    if child_exec.contains('/') || child_exec.contains('\\') {
        return false;
    }

    let mut components = path.components();
    matches!(components.next(), Some(Component::Normal(_))) && components.next().is_none()
}

/// child_exec 的解析类别。
enum ChildExecKind {
    Empty,
    BareCommand,
    RelativePath,
    AbsoluteOrPrefixedPath,
}

/// 对 child_exec 做一次统一分类，供后续路径解析逻辑复用。
fn classify_child_exec(child_exec: &str) -> ChildExecKind {
    if child_exec.is_empty() {
        return ChildExecKind::Empty;
    }

    let path = Path::new(child_exec);
    let first = path.components().next();

    if is_bare_command(child_exec, path) {
        return ChildExecKind::BareCommand;
    }

    // 根目录路径（如 /usr/bin/python 或 \Windows\System32）不拼接 cwd。
    if matches!(first, Some(Component::RootDir)) {
        return ChildExecKind::AbsoluteOrPrefixedPath;
    }

    // Windows 盘符前缀（如 C:python.exe / C:\Python\python.exe）不拼接 cwd
    if matches!(first, Some(Component::Prefix(_))) {
        return ChildExecKind::AbsoluteOrPrefixedPath;
    }

    // 其余都视作相对路径（如 ./x、../x、subdir/x）。
    ChildExecKind::RelativePath
}

/// 解析 agent 可执行入口路径：
/// - 空字符串 child_exec -> 原样返回（不拼接 cwd、不做规范化）
/// - 裸命令名（如 `python` / `node`）-> 原样返回，由系统 PATH 解析
/// - 相对路径型 child_exec -> 先基于 cwd 拼接，再通过 `normalize_path` 规范化
/// - 绝对路径 / 带盘符前缀路径 -> 不拼接 cwd，但会通过 `normalize_path` 规范化
///
/// 供 Agent 启动与 pretask 执行共用，确保相对入口的解析行为一致：Windows 下相对
/// 可执行路径会相对“父进程当前目录”而非子进程 `current_dir` 解析，因此必须在拼好
/// 绝对路径后再交给 `Command`，否则会出现“系统找不到指定的路径 (os error 3)”。
pub(crate) fn resolve_child_exec_path(child_exec: &str, cwd: &str) -> PathBuf {
    unix_venv_python(resolve_child_exec_path_raw(child_exec, cwd))
}

/// interface.json names the embedded Windows interpreter (`python/python.exe`).
/// A Unix virtual environment keeps it at `python/bin/python3` instead, so map the
/// Windows path there when that interpreter exists.
#[cfg(not(windows))]
fn unix_venv_python(path: PathBuf) -> PathBuf {
    if path.file_name().is_some_and(|name| name.eq_ignore_ascii_case("python.exe")) {
        if let Some(dir) = path.parent() {
            for candidate in ["bin/python3", "bin/python"] {
                let unix = dir.join(candidate);
                if unix.is_file() {
                    return unix;
                }
            }
        }
    }
    path
}

#[cfg(windows)]
fn unix_venv_python(path: PathBuf) -> PathBuf {
    path
}

fn is_forbidden_exec_name(path: &Path) -> bool {
    let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
        return true;
    };
    matches!(
        name.to_ascii_lowercase().as_str(),
        "cmd"
            | "cmd.exe"
            | "powershell"
            | "powershell.exe"
            | "pwsh"
            | "pwsh.exe"
            | "wscript"
            | "wscript.exe"
            | "cscript"
            | "cscript.exe"
            | "mshta"
            | "mshta.exe"
            | "sh"
            | "bash"
            | "zsh"
            | "dash"
            | "csh"
            | "fish"
    )
}

/// 严格解析并约束可执行路径必须位于 `base_path` 规范目录内，禁止裸 shell 命令与目录穿越。
pub(crate) fn resolve_contained_exec_path(
    child_exec: &str,
    base_path: &Path,
) -> Result<PathBuf, String> {
    let trimmed = child_exec.trim();
    if trimmed.is_empty() || trimmed.chars().any(|c| c.is_control()) {
        return Err("可执行文件路径为空或包含非法字符".to_string());
    }
    if matches!(classify_child_exec(trimmed), ChildExecKind::BareCommand) {
        return Err(format!("禁止使用裸命令启动子进程: {}", trimmed));
    }
    let resolved = resolve_child_exec_path(trimmed, &base_path.to_string_lossy());
    if is_forbidden_exec_name(&resolved) {
        return Err(format!("禁止启动命令行解释器: {}", trimmed));
    }
    let canon = canonical_subpath(base_path, &resolved)?;
    if is_forbidden_exec_name(&canon) {
        return Err(format!("禁止启动命令行解释器: {}", canon.display()));
    }
    Ok(canon)
}

/// 从受信任的 `AppConfigState.project_interface["agent"]` 解析权威 Agent 配置。
fn authoritative_agent_configs(
    app_config: &AppConfigState,
) -> Result<Vec<AgentConfig>, String> {
    let guard = app_config
        .project_interface
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    let Some(pi) = guard.as_ref() else {
        return Err("interface.json 尚未加载，无法解析受信任的 Agent 配置".to_string());
    };
    let Some(agent_val) = pi.get("agent") else {
        return Ok(Vec::new());
    };
    match agent_val {
        serde_json::Value::Null => Ok(Vec::new()),
        serde_json::Value::Object(_) => {
            let cfg: AgentConfig = serde_json::from_value(agent_val.clone())
                .map_err(|e| format!("解析 interface.json agent 配置失败: {}", e))?;
            Ok(vec![cfg])
        }
        serde_json::Value::Array(items) => {
            let mut result = Vec::with_capacity(items.len());
            for item in items {
                let cfg: AgentConfig = serde_json::from_value(item.clone())
                    .map_err(|e| format!("解析 interface.json agent 列表项失败: {}", e))?;
                result.push(cfg);
            }
            Ok(result)
        }
        _ => Err("interface.json 中的 agent 字段格式无效".to_string()),
    }
}

/// 解析受信任的工作目录（始终以 AppConfigState.base_path 为准，忽略外部伪造路径）。
fn authoritative_base_path(app_config: &AppConfigState) -> Result<PathBuf, String> {
    let base = app_config
        .base_path
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    if !base.trim().is_empty() {
        Ok(PathBuf::from(base))
    } else {
        get_exe_directory()
    }
}

fn resolve_child_exec_path_raw(child_exec: &str, cwd: &str) -> PathBuf {
    match classify_child_exec(child_exec) {
        // 空字符串由上层提前校验；这里保守返回原值，避免误拼 cwd。
        ChildExecKind::Empty => PathBuf::from(child_exec),
        // 裸命令名（例如 python / node）直接走 PATH，不做路径规范化。
        ChildExecKind::BareCommand => PathBuf::from(child_exec),
        ChildExecKind::RelativePath => {
            let joined = Path::new(cwd).join(child_exec);
            normalize_path(&joined.to_string_lossy())
        }
        ChildExecKind::AbsoluteOrPrefixedPath => normalize_path(child_exec),
    }
}

/// Windows Application Control policy rejection (Smart App Control).
///
/// `CreateProcess` returns this when an executable is blocked as untrusted.
/// Typical message: "An Application Control policy has blocked this file."
#[cfg(windows)]
const WINDOWS_ERROR_APPLICATION_CONTROL_BLOCKED: i32 = 4551;

fn agent_spawn_hint_tag(error: &std::io::Error) -> Option<&'static str> {
    if error.kind() == std::io::ErrorKind::NotFound {
        return Some(" [[hint:spawn_file_not_found]]");
    }
    #[cfg(windows)]
    if error.raw_os_error() == Some(WINDOWS_ERROR_APPLICATION_CONTROL_BLOCKED) {
        return Some(" [[hint:spawn_app_control]]");
    }
    None
}

/// 启动单个 Agent 子进程并完成连接
async fn start_single_agent(
    app: tauri::AppHandle,
    agent: AgentConfig,
    agent_index: usize,
    instance_id: String,
    cwd: String,
    tcp_compat_mode: bool,
    resource: Resource,
    controller: Controller,
    tasker: Tasker,
    pi_envs: Arc<HashMap<String, String>>,
) -> Result<(AgentClient, std::process::Child), String> {
    info!("[agent#{}] Starting agent: {:?}", agent_index, agent);

    // 将整个启动过程移入 spawn_blocking，避免阻塞 async runtime 线程
    tauri::async_runtime::spawn_blocking(move || {
        let mut client = if tcp_compat_mode {
            debug!("[agent#{}] Creating TCP agent client...", agent_index);
            AgentClient::create_tcp(0).or_else(|e| {
                warn!(
                    "[agent#{}] TCP compat mode requested but failed: {}, falling back to default (IPC)",
                    agent_index, e
                );
                AgentClient::new(None)
            }).map_err(|e| e.to_string())?
        } else {
            debug!("[agent#{}] Creating default agent client...", agent_index);
            AgentClient::new(None).map_err(|e| e.to_string())?
        };

        if let Err(e) = client.bind(resource.clone()) {
            warn!("[agent#{}] Failed to bind resource: {}", agent_index, e);
            return Err(e.to_string());
        }

        let socket_id = client
            .identifier()
            .ok_or_else(|| format!("Failed to get identifier for agent #{}", agent_index))?;
        info!("[agent#{}] Agent socket_id: {}", agent_index, socket_id);

        // 启动子进程
        let mut args = agent.child_args.clone().unwrap_or_default();
        args.push(socket_id.clone());

        let child_exec = agent.child_exec.trim();
        if child_exec.is_empty() {
            return Err(format!(
                "Failed to spawn agent #{}: child_exec is empty",
                agent_index
            ));
        }

        let exec_path = resolve_contained_exec_path(child_exec, Path::new(&cwd))
            .map_err(|e| format!("Failed to validate agent #{} executable: {}", agent_index, e))?;

        info!(
            "[agent#{}] Spawning process: {:?} {:?} in {}",
            agent_index, exec_path, args, cwd
        );

        #[cfg(windows)]
        let mut cmd = {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x08000000;
            let mut c = Command::new(&exec_path);
            c.creation_flags(CREATE_NO_WINDOW);
            c
        };

        #[cfg(not(windows))]
        let mut cmd = Command::new(&exec_path);

        cmd.args(&args)
            .current_dir(&cwd)
            .env("PYTHONIOENCODING", "utf-8")
            .env("PYTHONUTF8", "1")
            .env("OMP_NUM_THREADS", "2")
            .env("OMP_WAIT_POLICY", "PASSIVE")
            .env("OPENBLAS_NUM_THREADS", "2")
            .env("MKL_NUM_THREADS", "2")
            .env("NUMEXPR_NUM_THREADS", "2")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

        if let Some(overlay_dir) = super::data_update::active_slot_dir() {
            cmd.env("PI_MAANIKKI_DATA_OVERLAY", overlay_dir);
        }

        // macOS keeps writable user data (config, logs, debug, cache) under
        // ~/Library/Application Support/MXU instead of inside the app bundle.
        #[cfg(target_os = "macos")]
        if let Ok(data_dir) = crate::commands::utils::get_app_data_dir() {
            cmd.env("MAANIKKI_DATA_DIR", &data_dir);
            cmd.env("MAANIKKI_CONFIG_DIR", data_dir.join("config"));
        }

        if let Some(guard_channel) = crate::mouse_guard::ensure_server_channel() {
            cmd.env("MAANIKKI_MOUSE_GUARD_CHANNEL", guard_channel);
        }

        // PI v2.5.0: 仅允许注入 PI_* 环境变量，避免覆盖宿主进程关键环境。
        let mut injected_count = 0usize;
        for (key, value) in pi_envs.iter() {
            if !key.starts_with("PI_") {
                warn!(
                    "[agent#{}] Skipping non-PI_ env key from pi_envs: {}",
                    agent_index, key
                );
                continue;
            }

            cmd.env(key, value);
            injected_count += 1;
        }
        if injected_count > 0 {
            info!(
                "[agent#{}] Injected {} PI_* env vars (requested: {})",
                agent_index,
                injected_count,
                pi_envs.len()
            );
        } else if !pi_envs.is_empty() {
            warn!(
                "[agent#{}] No PI_* env vars were injected ({} entries provided)",
                agent_index,
                pi_envs.len()
            );
        }

        let mut child = cmd.spawn().map_err(|e| {
            let mut msg = format!(
                "Failed to spawn agent #{}: {} (path: {:?})",
                agent_index, e, exec_path
            );
            if let Some(tag) = agent_spawn_hint_tag(&e) {
                msg.push_str(tag);
            }
            msg
        })?;

        #[cfg(windows)]
        assign_child_to_kill_job(&child);

        // agent 日志文件路径（延迟创建：仅在有实际输出时才打开文件，经 BufWriter 批量落盘）
        let pid = child.id();
        let log_filename = format!("mxu-agent-{}-{}.log", agent_index, pid);
        let log_writer = Arc::new(Mutex::new(AgentLogWriter::new(
            get_logs_dir().join(&log_filename),
        )));
        let output_batcher = AgentOutputBatcher::new(app.clone(), instance_id.clone());

        // 在单独线程中读取 stdout
        if let Some(stdout) = child.stdout.take() {
            let lw = log_writer.clone();
            let batcher = output_batcher.clone();
            thread::spawn(move || {
                let mut reader = BufReader::new(stdout);
                let mut buffer = Vec::new();
                loop {
                    buffer.clear();
                    match reader.read_until(b'\n', &mut buffer) {
                        Ok(0) => break,
                        Ok(_) => {
                            let line = String::from_utf8_lossy(&buffer);
                            let clean_line = line.trim_end();
                            if let Ok(mut guard) = lw.lock() {
                                guard.write_line("stdout", clean_line, false);
                            }
                            info!(target: "agent", "[agent#{}][stdout] {}", agent_index, clean_line);
                            batcher.enqueue("stdout", clean_line);
                        }
                        Err(_) => break,
                    }
                }
                if let Ok(mut guard) = lw.lock() {
                    guard.flush();
                }
            });
        }

        // Stderr thread
        if let Some(stderr) = child.stderr.take() {
            let lw = log_writer.clone();
            let batcher = output_batcher.clone();
            thread::spawn(move || {
                let mut reader = BufReader::new(stderr);
                let mut buffer = Vec::new();
                loop {
                    buffer.clear();
                    match reader.read_until(b'\n', &mut buffer) {
                        Ok(0) => break,
                        Ok(_) => {
                            let line = String::from_utf8_lossy(&buffer);
                            let clean_line = line.trim_end();
                            if let Ok(mut guard) = lw.lock() {
                                guard.write_line("stderr", clean_line, true);
                            }
                            warn!(target: "agent", "[agent#{}][stderr] {}", agent_index, clean_line);
                            batcher.enqueue("stderr", clean_line);
                        }
                        Err(_) => break,
                    }
                }
                if let Ok(mut guard) = lw.lock() {
                    guard.flush();
                }
            });
        }

        // 设置连接超时
        let timeout = agent.timeout.unwrap_or(-1);
        if let Err(e) = client.set_timeout(timeout) {
            warn!("Failed to set timeout for agent #{}: {}", agent_index, e);
        }

        info!("[agent#{}] Connecting to agent...", agent_index);

        if let Err(e) = client.connect() {
             error!("[agent#{}] Connection failed: {}", agent_index, e);
             let _ = child.kill();
             let _ = child.wait();
             return Err(e.to_string());
        }

        info!("[agent#{}] Connected successfully!", agent_index);

        // 注册 Agent sink
        if let Err(e) = client.register_sinks(resource, controller, tasker) {
            error!("[agent#{}] Failed to register sinks: {}", agent_index, e);
            let _ = child.kill();
            let _ = child.wait();
            return Err(e.to_string());
        }

        Ok((client, child))
    }).await.map_err(|e| e.to_string())?
}

/// 启动任务的核心实现（Tauri invoke 和 HTTP handler 共享）
pub async fn start_tasks_impl(
    app: tauri::AppHandle,
    maa_state: &Arc<MaaState>,
    app_config: &AppConfigState,
    instance_id: String,
    tasks: Vec<TaskConfig>,
    agent_configs: Option<Vec<AgentConfig>>,
    cwd: String,
    tcp_compat_mode: bool,
    pi_envs: Option<HashMap<String, String>>,
    reset_state: bool,
    controller_info: Option<ControllerInfo>,
) -> Result<Vec<i64>, String> {
    info!("start_tasks_impl called");

    let trusted_base_path = authoritative_base_path(app_config)?;
    let trusted_cwd = trusted_base_path.to_string_lossy().into_owned();
    if !cwd.trim().is_empty() && normalize_path(&cwd) != normalize_path(&trusted_cwd) {
        warn!(
            "[start_tasks] Ignoring caller-supplied cwd outside authoritative base_path; using trusted base_path"
        );
    }

    let caller_requested_agents = agent_configs.as_ref().is_some_and(|v| !v.is_empty());
    let agent_configs = if caller_requested_agents {
        let trusted_agents = authoritative_agent_configs(app_config)?;
        if trusted_agents.is_empty() {
            return Err("interface.json 未声明任何 Agent，拒绝启动未授权的 Agent 进程".to_string());
        }
        Some(trusted_agents)
    } else {
        None
    };

    let cwd = trusted_cwd;

    info!("instance_id: {}", instance_id);
    info!("tasks: {:?}", tasks);
    info!("authoritative agent_configs count: {}", agent_configs.as_ref().map_or(0, Vec::len));
    info!("tcp_compat_mode: {}", tcp_compat_mode);

    let reconnect_config = {
        let mut instances = maa_state.instances.lock().map_err(|e| e.to_string())?;
        if reset_state
            && instances
                .values()
                .any(|inst| inst.tasker.as_ref().is_some_and(|t| t.running()))
        {
            return Err("请先停止正在运行的任务组，再启动日常或辅助功能。".to_string());
        }
        instances.get_mut(&instance_id).and_then(|inst| {
            inst.start_generation = inst.start_generation.wrapping_add(1);
            if inst.controller_stopped {
                inst.controller_config.clone()
            } else {
                None
            }
        })
    };
    if let Some(cfg) = reconnect_config {
        info!(
            "[start_tasks] Refreshing stopped controller before starting tasks for instance {}",
            instance_id
        );
        let app_for_ctrl = app.clone();
        let conn_id = super::maa_core::connect_controller_impl(
            Arc::clone(maa_state),
            instance_id.clone(),
            cfg,
            Arc::new(move |msg, detail| emit_callback_event(&app_for_ctrl, msg, detail)),
        )
        .await?;
        let ctrl_to_wait = {
            let instances = maa_state.instances.lock().map_err(|e| e.to_string())?;
            instances
                .get(&instance_id)
                .and_then(|inst| inst.controller.clone())
        };
        if let Some(ctrl) = ctrl_to_wait {
            let connected = tokio::task::spawn_blocking(move || {
                if conn_id > 0 {
                    ctrl.wait(conn_id).succeeded() && ctrl.connected()
                } else {
                    ctrl.connected()
                }
            })
            .await
            .map_err(|e| e.to_string())?;
            if !connected {
                return Err("游戏截图控制器重连失败，请检查游戏窗口后重试".to_string());
            }
        }
    }

    let (resource, controller, tasker, start_generation, stale_clients, stale_children) = {
        debug!("[start_tasks] Acquiring instances lock...");
        let mut instances = maa_state.instances.lock().map_err(|e| e.to_string())?;
        debug!("[start_tasks] Instances lock acquired");
        if reset_state
            && instances
                .values()
                .any(|inst| inst.tasker.as_ref().is_some_and(|t| t.running()))
        {
            return Err("请先停止正在运行的任务组，再启动日常或辅助功能。".to_string());
        }
        let instance = instances
            .get_mut(&instance_id)
            .ok_or("Instance not found")?;
        debug!("[start_tasks] Instance found: {}", instance_id);

        let res = instance
            .resource
            .as_ref()
            .ok_or("Resource not loaded")?
            .clone();
        debug!("[start_tasks] Resource acquired");

        let ctrl = instance
            .controller
            .as_ref()
            .ok_or("Controller not connected")?
            .clone();
        debug!("[start_tasks] Controller acquired");

        instance.stop_in_progress = false;
        instance.stop_started_at = None;
        instance.start_generation = instance.start_generation.wrapping_add(1);
        let start_generation = instance.start_generation;
        let (stale_clients, stale_children) = if reset_state {
            (
                std::mem::take(&mut instance.agent_clients),
                std::mem::take(&mut instance.agent_children),
            )
        } else {
            (Vec::new(), Vec::new())
        };

        // 创建或获取 tasker（若已有 tasker 但未初始化则自动丢弃并重建）
        let needs_new_tasker = match instance.tasker.as_ref() {
            None => true,
            Some(t) => !t.inited(),
        };
        if needs_new_tasker {
            if instance.tasker.is_some() {
                warn!("[start_tasks] Existing tasker is not initialized, discarding and rebuilding...");
                instance.tasker = None;
            }

            debug!("[start_tasks] Creating new tasker...");
            let t = Tasker::new().map_err(|e| e.to_string())?;
            debug!("[start_tasks] Tasker created");

            // 添加回调 Sink，用于接收任务状态通知并更新后端 TaskRunState
            debug!("[start_tasks] Adding tasker sink...");
            let app_handle = app.clone();
            let weak_state = Arc::downgrade(maa_state);
            let inst_id_for_sink = instance_id.clone();
            t.add_sink(move |msg, detail| {
                let Some(state) = weak_state.upgrade() else {
                    return;
                };
                // 先更新后端 TaskRunState（单一真相来源）
                handle_task_callback(&state, &app_handle, &inst_id_for_sink, msg, detail);
                // 再转发原始回调到前端
                emit_callback_event(&app_handle, msg, detail);
            })
            .map_err(|e| e.to_string())?;
            debug!("[start_tasks] Tasker sink added");

            // 添加 Context Sink，用于接收 Node 级别的通知（包含 focus 消息）
            debug!("[start_tasks] Adding tasker context sink...");
            let app_handle = app.clone();
            let inst_id_for_ctx_sink = instance_id.clone();
            t.add_context_sink(move |msg, detail| {
                // 遥测：把失败节点挂到任务 Span 下，形成失败链路
                super::telemetry::on_node_event(&inst_id_for_ctx_sink, msg, detail);
                emit_callback_event(&app_handle, msg, detail);
            })
            .map_err(|e| e.to_string())?;
            debug!("[start_tasks] Tasker context sink added");

            debug!("[start_tasks] Binding resource and controller...");
            t.bind(&res, &ctrl).map_err(|e| e.to_string())?;
            debug!("[start_tasks] Resource and controller bound");

            instance.tasker = Some(t);
            debug!("[start_tasks] Tasker created and stored");
        } else {
            debug!("[start_tasks] Using existing initialized tasker");
            // 追加任务可能与前一批共用队列，运行中不能清理。
            if let Some(tasker) = &instance.tasker {
                if !tasker.running() && (reset_state || instance.task_ids.is_empty()) {
                    super::maa_core::clear_tasker_cache(tasker);
                }
            }
        }

        let t = instance.tasker.as_ref().unwrap().clone();
        (
            res,
            ctrl,
            t,
            start_generation,
            stale_clients,
            stale_children,
        )
    };
    debug!("[start_tasks] Resource, controller and tasker acquired, proceeding...");

    if !stale_clients.is_empty() || !stale_children.is_empty() {
        info!(
            "[start_tasks] Cleaning up {} leftover agent client(s) and {} child process(es) before start...",
            stale_clients.len(),
            stale_children.len()
        );
        for client in &stale_clients {
            let _ = client.disconnect();
        }
        drop(stale_clients);
        for mut child in stale_children {
            let _ = child.kill();
            let _ = child.wait();
        }
    }

    // 检查 Tasker 初始化状态
    if !tasker.inited() {
        error!("[start_tasks] Tasker not properly initialized");
        return Err("Tasker not properly initialized".to_string());
    }

    // 启动所有 Agent（如果配置了）
    debug!("[start_tasks] Checking agent configs...");
    let pi_envs = Arc::new(pi_envs.unwrap_or_default());
    if let Some(configs) = agent_configs {
        if configs.is_empty() {
            debug!("[start_tasks] Agent configs list is empty, skipping agent setup");
        } else {
            info!("[start_tasks] Starting {} agent(s)...", configs.len());

            // 用于收集所有成功启动的 agent，失败时需要回滚清理
            let mut new_clients: Vec<AgentClient> = Vec::new();
            let mut new_children: Vec<std::process::Child> = Vec::new();

            for (idx, config) in configs.iter().enumerate() {
                let cancelled = {
                    let instances = maa_state.instances.lock().map_err(|e| e.to_string())?;
                    !matches!(
                        instances.get(&instance_id),
                        Some(instance)
                            if instance.start_generation == start_generation
                                && !instance.stop_in_progress
                    )
                };
                if cancelled {
                    info!(
                        "[start_tasks] Start cancelled before agent #{} for instance {}, cleaning up...",
                        idx, instance_id
                    );
                    for client in &new_clients {
                        let _ = client.disconnect();
                    }
                    drop(new_clients);
                    for mut child in new_children {
                        let _ = child.kill();
                        let _ = child.wait();
                    }
                    return Err("MXU_PRE_ACTION_CANCELLED".to_string());
                }

                let res_clone = resource.clone();
                let ctrl_clone = controller.clone();
                let tasker_clone = tasker.clone();
                let app_handle = app.clone();
                let inst_id = instance_id.clone();
                let cwd_clone = cwd.clone();
                let pi_envs_clone = Arc::clone(&pi_envs);

                match start_single_agent(
                    app_handle,
                    config.clone(),
                    idx,
                    inst_id,
                    cwd_clone,
                    tcp_compat_mode,
                    res_clone,
                    ctrl_clone,
                    tasker_clone,
                    pi_envs_clone,
                )
                .await
                {
                    Ok((client, child)) => {
                        new_clients.push(client);
                        new_children.push(child);
                    }
                    Err(e) => {
                        error!(
                            "[start_tasks] Agent #{} failed to start: {}, cleaning up previously started agents...",
                            idx, e
                        );

                        // 回滚：清理已启动的 agent
                        for client in &new_clients {
                            let _ = client.disconnect();
                        }
                        for mut child in new_children {
                            let _ = child.kill();
                            let _ = child.wait();
                        }
                        return Err(format!("Agent start failed: {}", e));
                    }
                }
            }

            // 保存所有 agent 状态到 instance（若启动期间收到 stop/新启动请求则回滚）
            let cancelled = {
                let mut instances = maa_state.instances.lock().map_err(|e| e.to_string())?;
                match instances.get_mut(&instance_id) {
                    Some(instance)
                        if instance.start_generation == start_generation
                            && !instance.stop_in_progress =>
                    {
                        instance
                            .agent_clients
                            .extend(std::mem::take(&mut new_clients));
                        instance
                            .agent_children
                            .extend(std::mem::take(&mut new_children));
                        false
                    }
                    _ => true,
                }
            };
            if cancelled {
                info!(
                    "[start_tasks] Start cancelled during agent startup for instance {}, cleaning up new agent(s)...",
                    instance_id
                );
                for client in &new_clients {
                    let _ = client.disconnect();
                }
                drop(new_clients);
                for mut child in new_children {
                    let _ = child.kill();
                    let _ = child.wait();
                }
                return Err("MXU_PRE_ACTION_CANCELLED".to_string());
            }

            info!(
                "[start_tasks] All {} agent(s) started successfully",
                configs.len()
            );

            info!("[start_tasks] Tasks started with agent(s)");
        }
    } else {
        debug!("[start_tasks] No agent configs, skipping agent setup");
    };

    // 提交前再次确认未被取消，避免向已停止的实例创建遥测事务或提交任务
    {
        let instances = maa_state.instances.lock().map_err(|e| e.to_string())?;
        let valid = matches!(
            instances.get(&instance_id),
            Some(instance)
                if instance.start_generation == start_generation && !instance.stop_in_progress
        );
        if !valid {
            drop(instances);
            let _ = stop_agent_impl(maa_state, &instance_id);
            return Err("MXU_PRE_ACTION_CANCELLED".to_string());
        }
    }

    // 遥测：整批运行开始（仅首批；追加批次沿用已有 Transaction）
    // 必须在 post_task 之前，否则首个任务的开始回调会早于 Transaction 创建、丢掉它的 Span
    if reset_state {
        let task_names: Vec<String> = tasks
            .iter()
            .filter(|task| !super::task_stats::is_graphics_coordination(&task.entry))
            .map(|task| task.task_name.clone().unwrap_or_else(|| task.entry.clone()))
            .collect();
        super::telemetry::on_run_start(&instance_id, &task_names, controller_info.as_ref());
    }

    debug!("[start_tasks] Submitting {} tasks...", tasks.len());
    // (maa_task_id, selected_task_id) 配对列表，用于后续初始化 TaskRunState
    let mut task_id_pairs: Vec<(i64, Option<String>)> = Vec::new();
    let task_ids_ret;
    {
        // 初始化/追加后端 TaskRunState（单一真相来源）并缓存 task_ids
        debug!(
            "[start_tasks] Updating TaskRunState (reset_state={})...",
            reset_state
        );
        let mut instances = maa_state.instances.lock().map_err(|e| e.to_string())?;
        let instance = instances
            .get_mut(&instance_id)
            .ok_or("Instance not found")?;
        // 持锁提交，确保任务开始回调不会早于遥测元数据登记，且遵循 instances -> RUNS 锁顺序
        let mut telemetry_posting = super::telemetry::begin_posting(&instance_id);
        if reset_state {
            // 首批：重置任务运行状态
            instance.task_ids.clear();
            let state = &mut instance.task_run_state;
            state.statuses.clear();
            state.mappings.clear();
            state.pending_task_ids.clear();
            state.current_task_index = 0;
        }
        for (idx, task) in tasks.iter().enumerate() {
            debug!("[start_tasks] Preparing task {}: entry={}", idx, task.entry);

            info!(
                "[start_tasks] Calling post_task: entry={}, override_len={}",
                task.entry,
                task.pipeline_override.len()
            );
            match tasker.post_task(&task.entry, &task.pipeline_override) {
                Ok(job) => {
                    info!("[start_tasks] post_task returned task_id: {}", job.id);
                    task_id_pairs.push((job.id, task.selected_task_id.clone()));
                    // 立即登记，保证回调不会先于状态
                    let state = &mut instance.task_run_state;
                    state.pending_task_ids.push(job.id);
                    if let Some(sel_id) = &task.selected_task_id {
                        state.mappings.insert(job.id, sel_id.clone());
                        state.statuses.insert(sel_id.clone(), "pending".to_string());
                    }
                    let task_name_for_stats =
                        if super::task_stats::is_graphics_coordination(&task.entry) {
                            task.entry.clone()
                        } else {
                            task.task_name.clone().unwrap_or_else(|| task.entry.clone())
                        };
                    super::task_stats::register_posted_task(
                        &instance_id,
                        job.id,
                        &task_name_for_stats,
                    );
                    if let Some(posting) = telemetry_posting.as_mut() {
                        posting.register(
                            job.id,
                            super::telemetry::TaskMeta {
                                // 缺少 interface 任务名时退回 entry，保证 Span 有可读的名字
                                name: task_name_for_stats,
                                options: task.options.clone().unwrap_or_default(),
                            },
                        );
                    }
                    debug!(
                        "[start_tasks] Task {} submitted successfully, task_id: {}",
                        idx, job.id
                    );
                }
                Err(_e) => {
                    warn!("[start_tasks] Failed to post task: {}", task.entry);
                }
            }
        }
        let task_ids: Vec<i64> = task_id_pairs.iter().map(|(id, _)| *id).collect();
        task_ids_ret = task_ids.clone();
        debug!(
            "[start_tasks] All tasks submitted, total: {} task_ids",
            task_ids.len()
        );
        let state = &mut instance.task_run_state;
        if reset_state && task_ids.is_empty() {
            state.overall_status = Some("Failed".to_string());
            instance.task_ids.clear();
            drop(telemetry_posting);
            super::telemetry::on_run_cancelled(&instance_id);
        } else {
            state.overall_status = Some("Running".to_string());
            if reset_state {
                instance.task_ids = task_ids;
            } else {
                instance.task_ids.extend(task_ids);
            }
            drop(telemetry_posting);
        }
        debug!("[start_tasks] TaskRunState updated");
    }

    if reset_state && task_ids_ret.is_empty() {
        super::maa_core::schedule_release_idle_desktop_controller(&app, maa_state, &instance_id);
    }

    // 通知所有客户端：任务已启动，需刷新运行时状态
    super::utils::emit_state_changed(&app, &instance_id, "task-started");

    info!(
        "[start_tasks] start_tasks_impl completed successfully, returning {} task_ids",
        task_ids_ret.len()
    );

    Ok(task_ids_ret)
}

/// 启动任务（支持多个 Agent）— Tauri invoke 入口，委托给 start_tasks_impl
#[tauri::command]
pub async fn maa_start_tasks(
    app: tauri::AppHandle,
    state: State<'_, Arc<MaaState>>,
    app_config: State<'_, Arc<AppConfigState>>,
    instance_id: String,
    tasks: Vec<TaskConfig>,
    agent_configs: Option<Vec<AgentConfig>>,
    cwd: String,
    tcp_compat_mode: bool,
    pi_envs: Option<HashMap<String, String>>,
    reset_state: Option<bool>,
    controller_info: Option<ControllerInfo>,
) -> Result<Vec<i64>, String> {
    start_tasks_impl(
        app,
        &state,
        &app_config,
        instance_id,
        tasks,
        agent_configs,
        cwd,
        tcp_compat_mode,
        pi_envs,
        reset_state.unwrap_or(true),
        controller_info,
    )
    .await
}

/// 停止所有 Agent 的核心实现（Tauri invoke 和 HTTP handler 共享）
fn take_agent_handles(
    maa_state: &Arc<MaaState>,
    instance_id: &str,
) -> Result<(Vec<AgentClient>, Vec<std::process::Child>), String> {
    let mut instances = maa_state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get_mut(instance_id).ok_or("Instance not found")?;
    instance.start_generation = instance.start_generation.wrapping_add(1);

    Ok((
        std::mem::take(&mut instance.agent_clients),
        std::mem::take(&mut instance.agent_children),
    ))
}

fn reap_agent_children(children: Vec<std::process::Child>, per_child_timeout: std::time::Duration) {
    for (i, mut child) in children.into_iter().enumerate() {
        debug!("Waiting for agent process #{} to exit...", i);

        let start = std::time::Instant::now();
        let mut exited = false;

        while start.elapsed() < per_child_timeout {
            match child.try_wait() {
                Ok(Some(_)) => {
                    exited = true;
                    break;
                }
                Ok(None) => {
                    thread::sleep(std::time::Duration::from_millis(50));
                }
                Err(e) => {
                    error!("Error waiting for agent #{}: {}", i, e);
                    break;
                }
            }
        }

        if !exited {
            warn!("Agent process #{} did not exit in time, killing it...", i);
            let _ = child.kill();
            let _ = child.wait();
        } else {
            info!("Agent #{} child process exited", i);
        }
    }
}

pub fn stop_agent_impl(maa_state: &Arc<MaaState>, instance_id: &str) -> Result<(), String> {
    info!("stop_agent_impl called for instance: {}", instance_id);

    let (clients, children) = take_agent_handles(maa_state, instance_id)?;

    if clients.is_empty() && children.is_empty() {
        debug!("[stop_agent] No agents to stop");
        return Ok(());
    }

    info!(
        "[stop_agent] Stopping {} agent client(s) and {} child process(es)...",
        clients.len(),
        children.len()
    );

    // 同步断开所有 client：确保 custom 反注册在返回前完成，
    // 避免旧 agent 的反注册晚于新 agent 的注册，误删新 agent 的同名 custom 条目。
    for client in &clients {
        let _ = client.disconnect();
    }
    drop(clients); // Drop 同步执行 clear_custom_registration()

    // 子进程收尾放到后台：等待自然退出，超时强杀兜底，避免进程泄漏。
    thread::spawn(move || {
        reap_agent_children(children, std::time::Duration::from_secs(5));
    });

    Ok(())
}

/// 同步断开并等待/强杀回收指定实例的全部 Agent 子进程（供外部优雅停机退出前调用，避免孤儿进程）。
pub fn stop_agent_sync_impl(
    maa_state: &Arc<MaaState>,
    instance_id: &str,
    per_child_timeout: std::time::Duration,
) -> Result<(), String> {
    info!("stop_agent_sync_impl called for instance: {}", instance_id);

    let (clients, children) = take_agent_handles(maa_state, instance_id)?;

    if clients.is_empty() && children.is_empty() {
        return Ok(());
    }

    for client in &clients {
        let _ = client.disconnect();
    }
    drop(clients);

    reap_agent_children(children, per_child_timeout);
    Ok(())
}

/// 停止所有 Agent 并断开连接 — Tauri invoke 入口，委托给 stop_agent_impl
#[tauri::command]
pub async fn maa_stop_agent(
    app: tauri::AppHandle,
    state: State<'_, Arc<MaaState>>,
    instance_id: String,
) -> Result<(), String> {
    let state = Arc::clone(state.inner());
    tokio::task::spawn_blocking(move || -> Result<(), String> {
        stop_agent_impl(&state, &instance_id)?;
        super::maa_core::schedule_release_idle_desktop_controller(&app, &state, &instance_id);
        Ok(())
    })
    .await
    .map_err(|e| e.to_string())?
}

#[cfg(all(test, not(windows)))]
mod unix_venv_python_tests {
    use super::*;

    #[test]
    fn maps_windows_interpreter_to_venv_bin() {
        let root = std::env::temp_dir().join(format!("mxu-venv-{}", std::process::id()));
        std::fs::create_dir_all(root.join("python/bin")).unwrap();
        std::fs::write(root.join("python/bin/python3"), b"").unwrap();
        let cwd = root.to_string_lossy().to_string();
        assert_eq!(resolve_child_exec_path("./python/python.exe", &cwd), root.join("python/bin/python3"));
        // Other executables and bare commands are untouched.
        assert_eq!(resolve_child_exec_path("python3", &cwd), PathBuf::from("python3"));
        std::fs::remove_dir_all(&root).ok();
    }

    #[test]
    fn keeps_windows_path_without_venv() {
        let cwd = std::env::temp_dir().join("mxu-no-venv").to_string_lossy().to_string();
        let resolved = resolve_child_exec_path("./python/python.exe", &cwd);
        assert!(resolved.ends_with("python/python.exe"));
    }
}
