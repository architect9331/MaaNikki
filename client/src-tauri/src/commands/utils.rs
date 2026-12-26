//! 辅助函数
//!
//! 提供路径处理和其他通用工具函数

use super::types::{MaaCallbackEvent, MaaState, StateChangedEvent};
use crate::ws_broadcast::{WsBroadcast, WsEvent};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use tauri::{AppHandle, Emitter, Manager};

fn details_have_focus(parsed: &serde_json::Value, message: &str) -> bool {
    match parsed.get("focus") {
        Some(serde_json::Value::Object(map)) => map.get(message).is_some_and(|v| !v.is_null()),
        Some(v) if !v.is_null() => true,
        _ => false,
    }
}

/// 过滤前端与 WebSocket 均未消费的高频节点与非连接控制器动作回调，降低 IPC 负载
fn should_emit_callback_to_clients(message: &str, details: &str) -> bool {
    if message.starts_with("Node.") {
        if !details.contains("\"focus\"") {
            return false;
        }
        return serde_json::from_str::<serde_json::Value>(details)
            .map(|v| details_have_focus(&v, message))
            .unwrap_or(false);
    }

    if message.starts_with("Controller.Action.") {
        let Ok(parsed) = serde_json::from_str::<serde_json::Value>(details) else {
            return true;
        };
        if details_have_focus(&parsed, message) {
            return true;
        }
        return match parsed.get("action").and_then(|v| v.as_str()) {
            Some(action) => action.eq_ignore_ascii_case("connect"),
            None => true,
        };
    }

    true
}

/// 发送回调事件到前端（Tauri WebView + WebSocket 浏览器客户端）
pub fn emit_callback_event<S: Into<String>>(app: &AppHandle, message: S, details: S) {
    let message = message.into();
    let details = details.into();

    if !should_emit_callback_to_clients(&message, &details) {
        return;
    }

    // 广播到所有 WebSocket 客户端
    if let Some(ws) = app.try_state::<Arc<WsBroadcast>>() {
        ws.send(WsEvent::MaaCallback {
            message: message.clone(),
            details: details.clone(),
        });
    }

    // 发送到 Tauri WebView
    let event = MaaCallbackEvent { message, details };
    if let Err(e) = app.emit("maa-callback", event) {
        log::error!("Failed to emit maa-callback: {}", e);
    }
}

/// 发送实例状态变更事件（双通道：WS 浏览器客户端 + Tauri WebView）
///
/// Tauri 端和 WebUI 端都会收到此事件，用于刷新 `isRunning`、连接状态等运行时信息。
pub fn emit_state_changed(app: &AppHandle, instance_id: &str, kind: &str) {
    // 广播到所有 WebSocket 客户端
    if let Some(ws) = app.try_state::<Arc<WsBroadcast>>() {
        ws.send(WsEvent::StateChanged {
            instance_id: instance_id.to_string(),
            kind: kind.to_string(),
        });
    }

    // 发送到 Tauri WebView
    let event = StateChangedEvent {
        instance_id: instance_id.to_string(),
        kind: kind.to_string(),
    };
    if let Err(e) = app.emit("state-changed", event) {
        log::error!("Failed to emit state-changed: {}", e);
    }
}

/// 处理 MaaFramework 任务回调，在 Rust 侧更新 TaskRunState（单一真相来源）
///
/// 应在 tasker sink 中调用，在 `emit_callback_event` 之前处理任务状态变更。
/// 负责跟踪 Tasker.Task.Starting / Succeeded / Failed，并在所有任务完成后
/// 更新 `overall_status` 并发射 `tasks-completed` 事件。
pub fn handle_task_callback(
    maa_state: &Arc<MaaState>,
    app: &AppHandle,
    instance_id: &str,
    message: &str,
    details: &str,
) {
    let is_started = message == "Tasker.Task.Starting";
    let is_succeeded = message == "Tasker.Task.Succeeded";
    let is_failed = message == "Tasker.Task.Failed";

    if !is_started && !is_succeeded && !is_failed {
        return;
    }

    // 解析 task_id 与内部停止伪任务标识（MaaTaskerPostStop）
    let parsed_details = match serde_json::from_str::<serde_json::Value>(details) {
        Ok(v) => v,
        Err(_) => return,
    };
    let task_id: i64 = match parsed_details.get("task_id").and_then(|id| id.as_i64()) {
        Some(id) => id,
        None => return,
    };
    if parsed_details.get("entry").and_then(|e| e.as_str()) == Some("MaaTaskerPostStop") {
        // MaaFramework 调用 post_stop 时会派发内部伪任务 MaaTaskerPostStop，并直接清空后续排队任务而不逐个触发 Task.Failed。
        // 1. 忽略其 Starting，避免递增 EVIDENCE_EPOCH 打断刚失败任务的截图与诊断日志冻结，也避免产生空名 Span；
        // 2. 在非用户手动取消的内部 post_stop 收尾时，将队列中尚未执行的剩余任务一并收尾，结束整轮状态与遥测。
        if is_started {
            return;
        }
        let aborted_remaining = {
            let mut instances = match maa_state.instances.lock() {
                Ok(g) => g,
                Err(_) => return,
            };
            let instance = match instances.get_mut(instance_id) {
                Some(i) => i,
                None => return,
            };
            if instance.stop_in_progress
                || instance.task_run_state.overall_status.as_deref() != Some("Running")
            {
                false
            } else {
                let state = &mut instance.task_run_state;
                for status in state.statuses.values_mut() {
                    if status == "pending" || status == "running" {
                        *status = "failed".to_string();
                    }
                }
                state.overall_status = Some("Failed".to_string());
                instance.task_ids.clear();
                super::task_stats::clear_instance(instance_id);
                true
            }
        };
        if aborted_remaining {
            super::telemetry::on_run_finished(instance_id);
            emit_state_changed(app, instance_id, "task-progress");
            emit_state_changed(app, instance_id, "tasks-completed");
            if let Err(e) = super::maa_agent::stop_agent_impl(maa_state, instance_id) {
                log::warn!(
                    "[handle_task_callback] Failed to stop agents after post_stop abort: {}",
                    e
                );
            }
            super::maa_core::schedule_release_idle_desktop_controller(app, maa_state, instance_id);
        }
        return;
    }

    let all_done = {
        let mut instances = match maa_state.instances.lock() {
            Ok(g) => g,
            Err(_) => return,
        };
        let instance = match instances.get_mut(instance_id) {
            Some(i) => i,
            None => return,
        };
        let state = &mut instance.task_run_state;

        if is_started {
            // 任务开始：定位该任务在队列中的索引，更新当前索引和状态
            if let Some(idx) = state.pending_task_ids.iter().position(|&id| id == task_id) {
                state.current_task_index = idx;
            }
            if let Some(selected_id) = state.mappings.get(&task_id).cloned() {
                state.statuses.insert(selected_id, "running".to_string());
            }
            false // 未完成
        } else {
            // 仅保留轻量终态，框架清缓存后仍能查询最近的任务结果。
            if instance.recent_results.len() >= 200 {
                instance.recent_results.pop_front();
            }
            instance.recent_results.push_back((task_id, is_succeeded));
            let status_str = if is_succeeded { "succeeded" } else { "failed" };
            if let Some(selected_id) = state.mappings.get(&task_id).cloned() {
                state.statuses.insert(selected_id, status_str.to_string());
            }

            // 检查所有已入队任务是否均已完成
            let all_completed = state.pending_task_ids.iter().all(|id| {
                state
                    .mappings
                    .get(id)
                    .and_then(|sel_id| state.statuses.get(sel_id))
                    .map(|s| s == "succeeded" || s == "failed")
                    .unwrap_or(false)
            });

            if all_completed {
                let has_failed = state.statuses.values().any(|s| s == "failed");
                state.overall_status =
                    Some(if has_failed { "Failed" } else { "Succeeded" }.to_string());
                instance.task_ids.clear();
            }

            all_completed
        }
    }; // 锁在此处释放

    // 遥测埋点与任务运行统计（锁外调用）
    if is_started {
        super::task_stats::on_task_start(instance_id, task_id);
        super::telemetry::on_task_start(instance_id, task_id);
    } else {
        super::task_stats::on_task_finished(app, instance_id, task_id, is_succeeded);
        super::telemetry::on_task_finished(instance_id, task_id, is_succeeded);
        let _ = app.emit("adventure-report-changed", ());
    }
    if all_done {
        super::telemetry::on_run_finished(instance_id);
    }

    // 通知前端刷新状态
    emit_state_changed(app, instance_id, "task-progress");
    if all_done {
        emit_state_changed(app, instance_id, "tasks-completed");

        // 实例内全部任务结束后清理旧 agent，避免 agent 进程跨轮累积
        if let Err(e) = super::maa_agent::stop_agent_impl(maa_state, instance_id) {
            log::warn!(
                "[handle_task_callback] Failed to stop agents after tasks completed: {}",
                e
            );
        }
        super::maa_core::schedule_release_idle_desktop_controller(app, maa_state, instance_id);
    }
}

/// 发送配置变更事件（双通道：WS 浏览器客户端 + Tauri WebView）
///
/// 各客户端收到后应重新拉取配置并 `importConfig`（需配合 `consumeSelfSave` 跳过自身触发）。
pub fn emit_config_changed(app: &AppHandle) {
    // 广播到所有 WebSocket 客户端
    if let Some(ws) = app.try_state::<Arc<WsBroadcast>>() {
        ws.send(WsEvent::ConfigChanged);
    }

    // 发送到 Tauri WebView
    if let Err(e) = app.emit("config-changed-external", ()) {
        log::error!("Failed to emit config-changed-external: {}", e);
    }
}

/// 获取应用数据目录
/// - macOS: ~/Library/Application Support/MXU/
/// - Windows/Linux: exe 所在目录（保持便携式部署）
pub fn get_app_data_dir() -> Result<PathBuf, String> {
    #[cfg(target_os = "macos")]
    {
        let home = std::env::var("HOME").map_err(|_| "无法获取 HOME 环境变量".to_string())?;
        let path = PathBuf::from(home)
            .join("Library")
            .join("Application Support")
            .join("MXU");
        Ok(path)
    }

    #[cfg(not(target_os = "macos"))]
    {
        // Windows/Linux 保持便携式，使用 exe 所在目录
        get_exe_directory()
    }
}

/// 规范化路径：移除冗余的 `.`、处理 `..`、统一分隔符
/// 使用 Path::components() 解析，不需要路径实际存在
pub fn normalize_path(path: &str) -> PathBuf {
    use std::path::{Component, Path};

    let path = Path::new(path);
    let mut components = Vec::new();

    for component in path.components() {
        match component {
            // 跳过当前目录标记 "."
            Component::CurDir => {}
            // 处理父目录 ".."：如果栈顶是普通目录则弹出，否则保留
            Component::ParentDir => {
                if matches!(components.last(), Some(Component::Normal(_))) {
                    components.pop();
                } else {
                    components.push(component);
                }
            }
            // 保留其他组件（Prefix、RootDir、Normal）
            _ => components.push(component),
        }
    }

    // 重建路径
    components.into_iter().collect()
}

/// 获取日志目录（应用数据目录下的 debug 子目录）
pub fn get_logs_dir() -> PathBuf {
    get_app_data_dir()
        .unwrap_or_else(|_| {
            // 回退到 exe 目录
            let exe_path = std::env::current_exe().unwrap_or_default();
            exe_path
                .parent()
                .unwrap_or(std::path::Path::new("."))
                .to_path_buf()
        })
        .join("debug")
}

/// 获取 exe 所在目录路径（内部使用）
pub fn get_exe_directory() -> Result<PathBuf, String> {
    #[cfg(debug_assertions)]
    {
        // Lets a debug build run against a separate home, such as sample data for screenshots.
        if let Some(home) = std::env::var_os("MAANIKKI_DEV_HOME") {
            return Ok(PathBuf::from(home));
        }
        Ok(PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../.."))
    }
    #[cfg(not(debug_assertions))]
    {
        let exe_path = std::env::current_exe().map_err(|e| format!("获取 exe 路径失败: {}", e))?;
        exe_path
            .parent()
            .map(|p| p.to_path_buf())
            .ok_or_else(|| "无法获取 exe 所在目录".to_string())
    }
}

/// 获取可执行文件所在目录下的 maafw 子目录
pub fn get_maafw_dir() -> Result<PathBuf, String> {
    Ok(get_exe_directory()?.join("maafw"))
}

/// 构建 User-Agent 字符串
pub fn build_user_agent() -> String {
    let version = env!("CARGO_PKG_VERSION");
    let os = std::env::consts::OS;
    let arch = std::env::consts::ARCH;
    let tauri_version = tauri::VERSION;
    format!("MXU/{} ({}; {}) Tauri/{}", version, os, arch, tauri_version)
}

pub(super) type FileStamp = (bool, u64, u128);

/// 返回文件存在性、字节数与修改时间戳，用于本地缓存失效判定。
pub(super) fn file_stamp(path: &std::path::Path) -> FileStamp {
    match std::fs::metadata(path) {
        Ok(meta) if meta.is_file() => {
            let mtime = meta
                .modified()
                .ok()
                .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            (true, meta.len(), mtime)
        }
        _ => (false, 0, 0),
    }
}

/// 读取受大小限制（64 MiB）的 UTF-8 JSON 文件，不存在时返回 `Ok(None)`。
pub(super) fn read_json(path: &std::path::Path) -> Result<Option<serde_json::Value>, String> {
    if !path.is_file() {
        return Ok(None);
    }
    if std::fs::metadata(path).map_err(|e| e.to_string())?.len() > 64 * 1024 * 1024 {
        return Err("JSON 文件超过 64 MiB。".into());
    }
    let text = std::fs::read_to_string(path).map_err(|e| e.to_string())?;
    serde_json::from_str(text.trim_start_matches('\u{feff}'))
        .map(Some)
        .map_err(|_| format!("JSON 格式无效：{}", path.display()))
}

/// 原子写入文件：先写入同目录 `.tmp` 临时文件并落盘 (`sync_all`)，再原子重命名覆盖目标文件。
pub fn write_atomic(path: &std::path::Path, bytes: impl AsRef<[u8]>) -> Result<(), std::io::Error> {
    use std::io::Write;

    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent)?;
        }
    }
    let tmp_name = match path.file_name().and_then(|n| n.to_str()) {
        Some(name) => format!("{name}.tmp"),
        None => "write.tmp".to_string(),
    };
    let tmp_path = path.with_file_name(tmp_name);
    let write_res = (|| -> Result<(), std::io::Error> {
        let mut file = std::fs::File::create(&tmp_path)?;
        file.write_all(bytes.as_ref())?;
        file.sync_all()?;
        drop(file);
        std::fs::rename(&tmp_path, path)?;
        Ok(())
    })();
    if write_res.is_err() {
        let _ = std::fs::remove_file(&tmp_path);
    }
    write_res
}

/// 判断 IPv4 地址是否属于禁止 Webhook 访问的本机/未指定/链路本地/云元数据段。
fn is_blocked_webhook_ipv4(v4: Ipv4Addr) -> bool {
    v4.is_loopback()
        || v4.is_unspecified()
        || v4.is_link_local()
        || v4.is_broadcast()
        || v4.is_multicast()
        || v4.octets()[0] == 0
}

/// 判断 IPv6 地址是否属于禁止 Webhook 访问的本机/未指定/链路本地/云元数据段。
fn is_blocked_webhook_ipv6(v6: Ipv6Addr) -> bool {
    if let Some(mapped) = v6.to_ipv4_mapped() {
        return is_blocked_webhook_ipv4(mapped);
    }
    let segments = v6.segments();
    // fe80::/10 链路本地地址
    let is_unicast_link_local = (segments[0] & 0xffc0) == 0xfe80;
    // AWS EC2 IPv6 IMDS (fd00:ec2::254)
    let is_aws_imds_v6 = segments == [0xfd00, 0x0ec2, 0, 0, 0, 0, 0, 0x0254];
    v6.is_loopback()
        || v6.is_unspecified()
        || v6.is_multicast()
        || is_unicast_link_local
        || is_aws_imds_v6
}

/// 校验 Webhook URL 的协议与目标地址，防止 SSRF 访问本机回环、链路本地或云元数据服务。
pub fn is_safe_webhook_url(raw: &str) -> Result<reqwest::Url, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("推送地址不能为空".to_string());
    }
    let url = reqwest::Url::parse(trimmed).map_err(|_| "推送地址格式无效".to_string())?;
    if !matches!(url.scheme(), "http" | "https") {
        return Err("推送地址仅支持 http:// 或 https://".to_string());
    }
    let Some(raw_host) = url.host_str() else {
        return Err("推送地址缺少有效主机名".to_string());
    };
    let host_unbracketed = raw_host
        .strip_prefix('[')
        .and_then(|s| s.strip_suffix(']'))
        .unwrap_or(raw_host);
    let host_lower = host_unbracketed.trim_end_matches('.').to_ascii_lowercase();
    if host_lower.is_empty()
        || host_lower == "localhost"
        || host_lower.ends_with(".localhost")
        || host_lower == "ip6-localhost"
        || host_lower == "ip6-loopback"
        || host_lower == "metadata.google.internal"
        || host_lower == "metadata.goog"
    {
        return Err("推送地址不允许指向本机或元数据服务".to_string());
    }
    if let Ok(ip) = host_unbracketed.parse::<IpAddr>() {
        let blocked = match ip {
            IpAddr::V4(v4) => is_blocked_webhook_ipv4(v4),
            IpAddr::V6(v6) => is_blocked_webhook_ipv6(v6),
        };
        if blocked {
            return Err("推送地址不允许指向回环、链路本地或未指定地址".to_string());
        }
    }
    Ok(url)
}

/// 校验 `candidate` 经符号链接解析后的规范路径严格位于规范 `root` 目录之内。
pub fn canonical_subpath(root: &Path, candidate: &Path) -> Result<PathBuf, String> {
    let canon_root = std::fs::canonicalize(root)
        .map_err(|e| format!("无法解析根目录 [{}]: {}", root.display(), e))?;
    let joined = if candidate.is_absolute() {
        candidate.to_path_buf()
    } else {
        root.join(candidate)
    };
    let canon_target = std::fs::canonicalize(&joined)
        .map_err(|e| format!("无法解析目标路径 [{}]: {}", joined.display(), e))?;
    if !canon_target.starts_with(&canon_root) {
        return Err(format!("路径超出允许目录范围: {}", candidate.display()));
    }
    Ok(canon_target)
}

/// 构建启动程序的 Command
///
/// - 始终直接以 `Command::new(program)` 启动，严禁通过 `cmd.exe /c` 间接调用以避免命令注入。
/// - 子进程的 stdout/stderr 设为 null，避免继承父进程的标准流。
pub fn build_launch_command(
    program: &str,
    args: &[String],
    use_cmd: bool,
) -> std::process::Command {
    use std::process::Stdio;

    if use_cmd {
        log::warn!("build_launch_command: use_cmd=true is ignored for security; launching directly");
    }

    let mut cmd = std::process::Command::new(program);
    if !args.is_empty() {
        cmd.args(args);
    }

    // 不继承父进程的标准流
    cmd.stdout(Stdio::null()).stderr(Stdio::null());

    #[cfg(target_os = "windows")]
    if use_cmd {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    cmd
}

#[cfg(test)]
mod security_tests {
    use super::*;

    #[test]
    fn webhook_url_allows_public_http_and_https() {
        assert!(is_safe_webhook_url("https://hooks.example.com/notify?token=abc").is_ok());
        assert!(is_safe_webhook_url("http://93.184.216.34:8080/hook").is_ok());
    }

    #[test]
    fn webhook_url_blocks_schemes_loopback_and_metadata() {
        for bad in [
            "",
            "file:///etc/passwd",
            "ftp://example.com/a",
            "http://localhost/api/config",
            "http://sub.localhost:12701/api",
            "http://127.0.0.1:12701/api/config",
            "http://127.1.2.3/test",
            "http://2130706433/test",
            "http://0.0.0.0/test",
            "http://[::1]:12701/api",
            "http://[::ffff:127.0.0.1]/api",
            "http://169.254.169.254/latest/meta-data/",
            "http://[fe80::1]/test",
            "http://[fd00:ec2::254]/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
        ] {
            assert!(
                is_safe_webhook_url(bad).is_err(),
                "expected webhook url to be rejected: {bad}"
            );
        }
    }

    #[test]
    fn canonical_subpath_enforces_containment() {
        let base = std::env::temp_dir().join(format!("mxu-subpath-{}", std::process::id()));
        let nested = base.join("inner");
        std::fs::create_dir_all(&nested).unwrap();
        let file = nested.join("ok.txt");
        std::fs::write(&file, b"ok").unwrap();

        assert!(canonical_subpath(&base, Path::new("inner/ok.txt")).is_ok());
        assert!(canonical_subpath(&base, &file).is_ok());
        assert!(canonical_subpath(&nested, &base).is_err());

        std::fs::remove_dir_all(&base).ok();
    }

    #[test]
    fn build_launch_command_never_uses_cmd_exe() {
        let cmd = build_launch_command("C:\\Games\\Launcher.exe", &["--foo".to_string()], true);
        assert_eq!(cmd.get_program(), "C:\\Games\\Launcher.exe");
    }
}
