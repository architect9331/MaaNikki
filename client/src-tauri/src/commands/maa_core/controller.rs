//! 控制器创建、连接、连接池复用、空闲桌面释放与截图/点击操作。

use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use log::{debug, info, warn};
use maa_framework::controller::{AdbControllerBuilder, Controller};

use crate::commands::maa_library;
use crate::commands::types::{ConnectionStatus, ControllerConfig, MaaState};
use crate::commands::utils::{emit_state_changed, get_maafw_dir};

#[cfg(target_os = "macos")]
use super::library::{catch_macos_maafw_ffi, ensure_macos_requirements, macos_window_id};
use super::library::ensure_linux_maafw_version;
use super::tasker::clear_tasker_cache;

/// 校验 ADB 可执行文件路径，防止经由 `adb_path` 启动任意脚本或非 ADB 程序。
fn validate_adb_path(adb_path: &str) -> Result<(), String> {
    let trimmed = adb_path.trim();
    if trimmed.is_empty() || trimmed.chars().any(|c| c.is_control()) {
        return Err("无效的 ADB 路径：不能为空或包含控制字符".to_string());
    }
    if trimmed.contains('|') || trimmed.contains('&') || trimmed.contains(';') {
        return Err("无效的 ADB 路径：包含非法字符".to_string());
    }
    let file_name = std::path::Path::new(trimmed)
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or_else(|| "无效的 ADB 路径：无法提取文件名".to_string())?;
    let lower = file_name.to_ascii_lowercase();
    if lower.starts_with('-') {
        return Err("无效的 ADB 可执行文件名".to_string());
    }
    const FORBIDDEN_EXTS: &[&str] = &[
        ".bat", ".cmd", ".ps1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".sh", ".bash",
        ".zsh", ".py", ".com", ".msi", ".scr", ".hta", ".lnk",
    ];
    if FORBIDDEN_EXTS.iter().any(|ext| lower.ends_with(ext)) {
        return Err(format!("拒绝执行脚本/非 ADB 文件: {}", file_name));
    }
    if !lower.contains("adb") {
        return Err(format!("ADB 路径文件名必须指向 ADB 可执行文件: {}", file_name));
    }
    #[cfg(windows)]
    if lower != "adb" && !lower.ends_with(".exe") {
        return Err(format!(
            "Windows 平台 ADB 路径必须为 .exe 可执行文件: {}",
            file_name
        ));
    }
    Ok(())
}

/// ControllerPool 复用时的合成 conn_id（负数，避免与 MaaFramework 正数 ID 冲突）
static SYNTHETIC_CONN_ID: AtomicI64 = AtomicI64::new(-1);

fn next_synthetic_conn_id() -> i64 {
    SYNTHETIC_CONN_ID.fetch_sub(1, Ordering::Relaxed)
}

fn create_macos_controller(
    handle: u64,
    screencap_method: u64,
    input_method: u64,
) -> Result<Controller, String> {
    #[cfg(target_os = "macos")]
    {
        let window_id = macos_window_id(handle)?;
        ensure_macos_requirements(input_method != 0)?;
        let inner = catch_macos_maafw_ffi("MaaMacOSControllerCreate", || {
            Controller::new_macos(window_id, screencap_method, input_method)
        })?
        .map_err(|e| e.to_string())?;
        // Crop the game view out of window screenshots, map coordinates back, translate
        // Windows VK codes and add relative mouse moves (see macos_window_controller.rs).
        let wrapper = crate::macos_window_controller::MacWindowController::new(
            inner,
            window_id,
            screencap_method,
            input_method,
        );
        Controller::new_custom(wrapper).map_err(|e| e.to_string())
    }

    #[cfg(not(target_os = "macos"))]
    {
        let _ = (handle, screencap_method, input_method);
        Err("MACOS_UNSUPPORTED_PLATFORM".to_string())
    }
}

/// 构建 Linux 控制器配置（`Controller::new_linux` 所需）
#[allow(clippy::too_many_arguments)]
fn build_linux_controller_config(
    screencap_method: u64,
    input_method: u64,
    wlr_socket_path: Option<&str>,
    pw_socket_fd: Option<i32>,
    pw_node_id: Option<u32>,
    uinput_path: Option<&str>,
    uinput_screen_width: Option<i32>,
    uinput_screen_height: Option<i32>,
    eis_socket_path: Option<&str>,
    use_win32_vk_code: Option<bool>,
) -> maa_framework::common::LinuxControllerConfig {
    maa_framework::common::LinuxControllerConfig {
        screencap_method,
        input_method,
        wlr_socket_path: wlr_socket_path.map(str::to_owned),
        pw_socket_fd,
        pw_node_id,
        uinput_screen_width,
        uinput_screen_height,
        uinput_path: uinput_path.map(str::to_owned),
        eis_socket_path: eis_socket_path.map(str::to_owned),
        use_win32_vk_code,
    }
}

/// 更新实例的 Controller 并清理不再使用的旧 Pool 条目。
///
/// 若该实例当前存在有效截图订阅流，保持其继续有效：worker 每次截图都在 `instances` 锁内
/// 读取当前 `instance.controller`，不会持有或操作已被替换的旧控制器句柄。
fn update_instance_controller(
    state: &MaaState,
    instance_id: &str,
    controller: Controller,
    new_config: ControllerConfig,
    cache_controller: bool,
) -> Result<(), String> {
    // 与销毁共用 instances -> controller_pool 锁顺序，实例不存在时绝不发布新句柄。
    let (old_tasker, old_controller, evicted) = {
        let mut instances = state.instances.lock().map_err(|e| e.to_string())?;
        let instance = instances.get_mut(instance_id).ok_or("Instance not found")?;
        let mut pool = state.controller_pool.lock().map_err(|e| e.to_string())?;
        let evicted: Vec<_> = pool.extract_if(|(id, _), _| id == instance_id).collect();
        if cache_controller {
            pool.insert(
                (instance_id.to_string(), new_config.clone()),
                controller.clone(),
            );
        }
        instance.start_generation = instance.start_generation.wrapping_add(1);
        let old_tasker = instance.tasker.take();
        let old_controller = instance.controller.replace(controller);
        instance.controller_config = Some(new_config);
        instance.controller_stopped = false;
        (old_tasker, old_controller, evicted)
    };

    drop(old_tasker);
    drop(old_controller);
    drop(evicted);

    Ok(())
}

/// Try configured window captures in order, publishing one connection result.
fn connect_win32_ordered(
    state: &MaaState,
    instance_id: &str,
    config: ControllerConfig,
    on_event: &Arc<dyn Fn(&str, &str) + Send + Sync + 'static>,
) -> Result<i64, String> {
    let ControllerConfig::Win32 {
        handle,
        screencap_method,
        screencap_fallbacks,
        mouse_method,
        keyboard_method,
        display_short_side,
    } = &config
    else {
        return Err("Ordered screenshot fallback requires a Win32 controller".to_string());
    };
    let mut methods = vec![*screencap_method];
    for method in screencap_fallbacks {
        if *method != 0 && !methods.contains(method) {
            methods.push(*method);
        }
    }
    let conn_id = next_synthetic_conn_id();
    let mut details = serde_json::json!({"ctrl_id": conn_id, "action": "Connect"});
    on_event("Controller.Action.Starting", &details.to_string());
    let mut last_controller = None;
    let mut selected_method = None;
    let mut failures = Vec::new();
    for method in methods {
        use maa_framework::common::{Win32InputMethod, Win32ScreencapMethod};
        let name = if method == Win32ScreencapMethod::FRAME_POOL.bits() {
            "FramePool"
        } else if method == Win32ScreencapMethod::DXGI_DESKTOP_DUP_WINDOW.bits() {
            "DXGI_DesktopDup_Window"
        } else if method == Win32ScreencapMethod::SCREEN_DC.bits() {
            "ScreenDC"
        } else {
            "custom"
        };
        info!("Trying Win32 screenshot method {name} ({method})");
        // Native bitmask selection chooses the fastest candidate. Separate
        // controllers preserve the configured preference instead.
        let controller = match Controller::new_win32(
            *handle as *mut std::ffi::c_void,
            Win32ScreencapMethod::from_bits_truncate(method).bits(),
            Win32InputMethod::from_bits_truncate(*mouse_method).bits(),
            Win32InputMethod::from_bits_truncate(*keyboard_method).bits(),
        ) {
            Ok(controller) => controller,
            Err(error) => {
                failures.push(format!("{name}: {error}"));
                continue;
            }
        };
        controller
            .set_screenshot_target_short_side(display_short_side.unwrap_or(720))
            .map_err(|e| e.to_string())?;
        let connected = match controller.post_connection() {
            Ok(id) => controller.wait(id).succeeded() && controller.connected(),
            Err(error) => {
                warn!("Win32 {name} connection could not start: {error}");
                false
            }
        };
        last_controller = Some(controller);
        if connected {
            selected_method = Some(method);
            details["screencap_method"] = name.into();
            details["screencap_fallback"] = (method != *screencap_method).into();
            info!("Win32 screenshot method selected: {name} ({method})");
            break;
        }
        warn!("Win32 screenshot method {name} failed to connect");
        failures.push(format!("{name}: connection failed"));
    }
    if selected_method.is_none() {
        warn!(
            "All Win32 screenshot methods failed: {}",
            failures.join("; ")
        );
        details["error"] =
            "游戏截图初始化失败，已尝试全部截图方式。请检查游戏窗口和系统截图功能。".into();
    }
    let Some(controller) = last_controller else {
        on_event("Controller.Action.Failed", &details.to_string());
        return Err(details["error"]
            .as_str()
            .unwrap_or("无法创建游戏截图控制器")
            .to_string());
    };
    // Internal connection failures are hidden until the fallback chain ends.
    // Register the normal sink only after all connection work has completed.
    let sink = on_event.clone();
    controller
        .add_sink(move |message, detail| sink(message, detail))
        .map_err(|e| e.to_string())?;
    update_instance_controller(
        state,
        instance_id,
        controller,
        config,
        selected_method.is_some(),
    )?;
    on_event(
        if selected_method.is_some() {
            "Controller.Action.Succeeded"
        } else {
            "Controller.Action.Failed"
        },
        &details.to_string(),
    );
    Ok(conn_id)
}

/// 连接控制器的内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）。
/// `on_event(message, details)` 用于向客户端推送 Maa 回调事件。
pub async fn connect_controller_impl(
    state_arc: Arc<MaaState>,
    instance_id: String,
    config: ControllerConfig,
    on_event: Arc<dyn Fn(&str, &str) + Send + Sync + 'static>,
) -> Result<i64, String> {
    maa_library::ensure_loaded(&state_arc)?;
    tokio::task::spawn_blocking(move || {
        let pool_key = (instance_id.clone(), config.clone());
        // ControllerPool: 检查该实例是否有可复用的已连接控制器
        let pooled = {
            let mut pool = state_arc
                .controller_pool
                .lock()
                .map_err(|e| e.to_string())?;
            if pool.get(&pool_key).is_some_and(|c| !c.connected()) {
                let stale = pool.remove(&pool_key);
                drop(pool);
                drop(stale);
                None
            } else {
                pool.get(&pool_key).cloned()
            }
        };

        if let Some(pooled_ctrl) = pooled {
            info!(
                "ControllerPool hit: reusing connected controller for instance {} ({:?})",
                instance_id, config
            );

            let conn_id = next_synthetic_conn_id();

            update_instance_controller(&state_arc, &instance_id, pooled_ctrl, config, true)?;

            // 发送合成回调事件，前端无感知
            let details = format!(r#"{{"ctrl_id":{},"action":"Connect"}}"#, conn_id);
            on_event("Controller.Action.Starting", &details);
            on_event("Controller.Action.Succeeded", &details);

            return Ok(conn_id);
        }

        info!(
            "ControllerPool miss: creating new controller for {:?}",
            config
        );
        if matches!(&config, ControllerConfig::Win32 { screencap_fallbacks, .. }
            if !screencap_fallbacks.is_empty())
        {
            return connect_win32_ordered(&state_arc, &instance_id, config, &on_event);
        }

        let controller = match &config {
            ControllerConfig::Adb {
                adb_path,
                address,
                screencap_methods,
                input_methods,
                config,
                ..
            } => {
                validate_adb_path(adb_path)?;
                let screencap = screencap_methods.parse::<u64>().map_err(|e| {
                    format!("Invalid screencap_methods '{}': {}", screencap_methods, e)
                })?;
                let input = input_methods
                    .parse::<u64>()
                    .map_err(|e| format!("Invalid input_methods '{}': {}", input_methods, e))?;
                let agent_path = get_maafw_dir()
                    .map(|p| p.join("MaaAgentBinary").to_string_lossy().to_string())
                    .unwrap_or_else(|_| "./MaaAgentBinary".to_string());

                AdbControllerBuilder::new(adb_path, address)
                    .screencap_methods(
                        maa_framework::common::AdbScreencapMethod::from_bits_truncate(screencap)
                            .bits(),
                    )
                    .input_methods(
                        maa_framework::common::AdbInputMethod::from_bits_truncate(input).bits(),
                    )
                    .config(config)
                    .agent_path(&agent_path)
                    .build()
                    .map_err(|e| e.to_string())?
            }
            ControllerConfig::Win32 {
                handle,
                screencap_method,
                mouse_method,
                keyboard_method,
                ..
            } => {
                let hwnd = *handle as *mut std::ffi::c_void;
                Controller::new_win32(
                    hwnd,
                    maa_framework::common::Win32ScreencapMethod::from_bits_truncate(
                        *screencap_method,
                    )
                    .bits(),
                    maa_framework::common::Win32InputMethod::from_bits_truncate(*mouse_method)
                        .bits(),
                    maa_framework::common::Win32InputMethod::from_bits_truncate(*keyboard_method)
                        .bits(),
                )
                .map_err(|e| e.to_string())?
            }
            ControllerConfig::MacOS {
                handle,
                screencap_method,
                input_method,
                ..
            } => create_macos_controller(*handle, *screencap_method, *input_method)?,
            ControllerConfig::WlRoots {
                wlr_socket_path,
                use_win32_vk_code,
                ..
            } => {
                // 迁移：WlRoots 已废弃，内部改用 Linux 控制器（Wlr 截图 + Wlr 输入）
                ensure_linux_maafw_version()?;
                let linux_config = build_linux_controller_config(
                    maa_framework::common::LinuxScreencapMethod::WLR.bits(),
                    maa_framework::common::LinuxInputMethod::WLR.bits(),
                    Some(wlr_socket_path.as_str()),
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    Some(*use_win32_vk_code),
                );
                Controller::new_linux(&linux_config).map_err(|e| e.to_string())?
            }
            ControllerConfig::PlayCover { address, uuid, .. } => {
                let uuid_str = uuid.as_deref().unwrap_or("");
                Controller::new_playcover(address, uuid_str).map_err(|e| e.to_string())?
            }
            ControllerConfig::Gamepad {
                handle,
                gamepad_type,
                screencap_method,
                ..
            } => {
                let hwnd = *handle as *mut std::ffi::c_void;
                let gp_type = match gamepad_type.as_deref() {
                    Some("DualShock4") | Some("DS4") => {
                        maa_framework::common::GamepadType::DualShock4
                    }
                    _ => maa_framework::common::GamepadType::Xbox360,
                };
                let screencap = screencap_method
                    .map(|v| maa_framework::common::Win32ScreencapMethod::from_bits_truncate(v))
                    .unwrap_or(maa_framework::common::Win32ScreencapMethod::DXGI_DESKTOP_DUP);

                Controller::new_gamepad(hwnd, gp_type, screencap).map_err(|e| e.to_string())?
            }
            ControllerConfig::Linux {
                screencap_method,
                input_method,
                pipewire_source,
                wlr_socket_path,
                pw_socket_fd,
                pw_node_id,
                uinput_path,
                uinput_screen_width,
                uinput_screen_height,
                eis_socket_path,
                use_win32_vk_code,
                ..
            } => {
                ensure_linux_maafw_version()?;
                let mut pw_fd = *pw_socket_fd;
                let mut pw_node = *pw_node_id;

                // Portal 截图：在后端打开 ScreenCast 门户，FD 不离开后端进程
                if pipewire_source.as_deref() == Some("Portal") {
                    let token = {
                        let guard = state_arc
                            .portal_restore_token
                            .lock()
                            .map_err(|e| e.to_string())?;
                        guard.clone()
                    };

                    let helper =
                        maa_framework::toolkit::PortalHelper::new().map_err(|e| e.to_string())?;

                    if let Some(t) = token.as_deref() {
                        if !t.is_empty() {
                            helper.set_restore_token(t).map_err(|e| e.to_string())?;
                        }
                    }
                    helper.set_persist(true);
                    helper.open_stream().map_err(|e| e.to_string())?;

                    pw_fd = Some(helper.get_pipewire_fd());
                    pw_node = Some(helper.get_pipewire_node_id());

                    let new_token = helper.get_restore_token();
                    if !new_token.is_empty() {
                        if let Ok(mut guard) = state_arc.portal_restore_token.lock() {
                            *guard = Some(new_token);
                        }
                    }
                }

                let linux_config = build_linux_controller_config(
                    *screencap_method,
                    *input_method,
                    wlr_socket_path.as_deref(),
                    pw_fd,
                    pw_node,
                    uinput_path.as_deref(),
                    *uinput_screen_width,
                    *uinput_screen_height,
                    eis_socket_path.as_deref(),
                    *use_win32_vk_code,
                );
                Controller::new_linux(&linux_config).map_err(|e| e.to_string())?
            }
        };

        // 注册回调（使用 on_event 抽象，Tauri 命令传入 emit_callback_event，HTTP 处理器传入无操作或 WebSocket 推送）
        let on_event_clone = on_event.clone();
        controller
            .add_sink(move |msg, detail| {
                on_event_clone(msg, detail);
            })
            .map_err(|e| e.to_string())?;

        let display_short_side = match &config {
            ControllerConfig::Adb {
                display_short_side, ..
            }
            | ControllerConfig::Win32 {
                display_short_side, ..
            }
            | ControllerConfig::MacOS {
                display_short_side, ..
            }
            | ControllerConfig::WlRoots {
                display_short_side, ..
            }
            | ControllerConfig::Gamepad {
                display_short_side, ..
            }
            | ControllerConfig::PlayCover {
                display_short_side, ..
            }
            | ControllerConfig::Linux {
                display_short_side, ..
            } => display_short_side.unwrap_or(720),
        };

        if let Err(e) = controller.set_screenshot_target_short_side(display_short_side) {
            warn!(
                "Failed to set screenshot target short side to {}: {}",
                display_short_side, e
            );
        }

        // 发起连接
        let conn_id = controller.post_connection().map_err(|e| e.to_string())?;

        update_instance_controller(&state_arc, &instance_id, controller, config, true)?;

        Ok(conn_id)
    })
    .await
    .map_err(|e| e.to_string())?
}

/// 获取连接状态（通过 MaaControllerConnected API 查询）
pub(super) fn get_connection_status_impl(
    state: &MaaState,
    instance_id: &str,
) -> Result<ConnectionStatus, String> {
    let instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get(instance_id).ok_or("Instance not found")?;

    if instance.controller.as_ref().is_some_and(|c| c.connected()) {
        Ok(ConnectionStatus::Connected)
    } else {
        Ok(ConnectionStatus::Disconnected)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum DesktopReleaseOutcome {
    Released,
    StillRunning,
    NothingToRelease,
    Aborted,
}

/// 判断是否为桌面窗口控制器（Win32 / MacOS / Gamepad）
pub fn is_desktop_window_controller(config: &ControllerConfig) -> bool {
    matches!(
        config,
        ControllerConfig::Win32 { .. }
            | ControllerConfig::MacOS { .. }
            | ControllerConfig::Gamepad { .. }
    )
}

/// 判定控制器释放前置条件。仅当返回 `Ok(None)` 时才允许实际释放控制器与截图流；
/// 返回 `Ok(Some(outcome))` 或 `Err(_)` 时必须提前退出且不得误删已有有效截图流。
pub(super) fn check_controller_release_precondition(
    start_generation: u64,
    is_desktop: bool,
    is_task_running: bool,
    has_controller_or_tasker: bool,
    only_if_desktop: bool,
    expected_generation: Option<u64>,
) -> Result<Option<DesktopReleaseOutcome>, String> {
    if let Some(expected_gen) = expected_generation {
        if start_generation != expected_gen {
            return Ok(Some(DesktopReleaseOutcome::Aborted));
        }
    }

    if only_if_desktop && !is_desktop {
        return Ok(Some(DesktopReleaseOutcome::NothingToRelease));
    }

    if is_task_running {
        return if expected_generation.is_some() {
            Ok(Some(DesktopReleaseOutcome::StillRunning))
        } else {
            Err("Task is currently running".to_string())
        };
    }

    if !has_controller_or_tasker {
        return Ok(Some(DesktopReleaseOutcome::NothingToRelease));
    }

    Ok(None)
}

pub(super) fn release_controller_handles_from_state(
    state: &Arc<MaaState>,
    instance_id: &str,
    only_if_desktop: bool,
    expected_generation: Option<u64>,
) -> Result<DesktopReleaseOutcome, String> {
    let (dropped_tasker, dropped_controller, pooled_controllers) = {
        let mut instances = state.instances.lock().map_err(|e| e.to_string())?;
        let Some(instance) = instances.get_mut(instance_id) else {
            return if expected_generation.is_some() {
                Ok(DesktopReleaseOutcome::Aborted)
            } else {
                Err("Instance not found".to_string())
            };
        };

        let is_desktop = instance
            .controller_config
            .as_ref()
            .is_some_and(is_desktop_window_controller);
        let is_task_running = instance.tasker.as_ref().is_some_and(|t| t.running());
        let has_handles = instance.controller.is_some() || instance.tasker.is_some();

        // 完成回调仍在框架工作线程内。等其退出且没有新一轮提交后再清缓存，
        // 非桌面实例也要清理，但保留其控制器连接。
        if expected_generation == Some(instance.start_generation) {
            if is_task_running {
                return Ok(DesktopReleaseOutcome::StillRunning);
            }
            if instance.task_ids.is_empty() {
                if let Some(tasker) = &instance.tasker {
                    clear_tasker_cache(tasker);
                }
            }
        }

        if let Some(early_outcome) = check_controller_release_precondition(
            instance.start_generation,
            is_desktop,
            is_task_running,
            has_handles,
            only_if_desktop,
            expected_generation,
        )? {
            return Ok(early_outcome);
        }

        if expected_generation.is_none() {
            // 手动断开时递增代数，中止仍在等待中的延迟释放任务
            instance.start_generation = instance.start_generation.wrapping_add(1);
        }

        // 仅在实际释放控制器句柄的分支中同步使截图流失效；重连后由客户端重新订阅
        drop(instance.screenshot_stream.take());

        let dropped_tasker = instance.tasker.take();
        let dropped_controller = instance.controller.take();
        instance.controller_stopped = true;
        instance.stop_in_progress = false;
        instance.stop_started_at = None;
        let mut pool = state
            .controller_pool
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let pooled_controllers: Vec<_> = pool.extract_if(|(id, _), _| id == instance_id).collect();
        (dropped_tasker, dropped_controller, pooled_controllers)
    };

    // 在锁外释放 Tasker 与 Controller，防止回调线程等待产生死锁
    drop(dropped_tasker);
    drop(dropped_controller);
    drop(pooled_controllers);

    info!(
        "[ControllerRelease] Released {} controller for instance {}",
        if only_if_desktop {
            "idle desktop"
        } else {
            "instance"
        },
        instance_id
    );

    Ok(DesktopReleaseOutcome::Released)
}

fn try_release_controller_handles(
    app: &tauri::AppHandle,
    state: &Arc<MaaState>,
    instance_id: &str,
    only_if_desktop: bool,
    expected_generation: Option<u64>,
) -> Result<DesktopReleaseOutcome, String> {
    let outcome = release_controller_handles_from_state(
        state,
        instance_id,
        only_if_desktop,
        expected_generation,
    )?;
    if matches!(outcome, DesktopReleaseOutcome::Released) {
        emit_state_changed(app, instance_id, "disconnected");
    }
    Ok(outcome)
}

/// 异步清理空闲 Tasker 缓存，并释放桌面窗口控制器，保留已加载资源供下次启动自动重连
pub fn schedule_release_idle_desktop_controller(
    app: &tauri::AppHandle,
    state: &Arc<MaaState>,
    instance_id: &str,
) {
    let target_gen = {
        let Ok(instances) = state.instances.lock() else {
            return;
        };
        let Some(instance) = instances.get(instance_id) else {
            return;
        };
        if instance.controller.is_none() && instance.tasker.is_none() {
            return;
        }
        instance.start_generation
    };

    let app_clone = app.clone();
    let state_clone = Arc::clone(state);
    let instance_id_owned = instance_id.to_string();
    let _ = std::thread::Builder::new()
        .name(format!("release-ctrl-{}", instance_id))
        .spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(5);
            let mut wait_ms = 10u64;
            loop {
                match try_release_controller_handles(
                    &app_clone,
                    &state_clone,
                    &instance_id_owned,
                    true,
                    Some(target_gen),
                ) {
                    Ok(DesktopReleaseOutcome::StillRunning) => {
                        if Instant::now() >= deadline {
                            debug!(
                                "[ControllerRelease] Timed out waiting for tasker stop on instance {}",
                                instance_id_owned
                            );
                            break;
                        }
                        std::thread::sleep(Duration::from_millis(wait_ms));
                        wait_ms = (wait_ms * 2).min(50);
                    }
                    Ok(_) | Err(_) => break,
                }
            }
        });
}

/// 断开实例当前控制器连接（保留已加载资源与设备配置）
pub fn disconnect_controller_impl(
    app: &tauri::AppHandle,
    state: &Arc<MaaState>,
    instance_id: &str,
) -> Result<(), String> {
    try_release_controller_handles(app, state, instance_id, false, None).map(|_| ())
}

/// 发起点击请求（内部实现）
pub fn post_click_impl(state: &MaaState, instance_id: &str, x: i32, y: i32) -> Result<i64, String> {
    let controller = {
        let instances = state.instances.lock().map_err(|e| e.to_string())?;
        let instance = instances.get(instance_id).ok_or("Instance not found")?;
        instance
            .controller
            .as_ref()
            .ok_or("Controller not connected")?
            .clone()
    };
    controller.post_click(x, y).map_err(|e| e.to_string())
}

/// 发起截图请求（内部实现）
pub fn post_screencap_impl(state: &MaaState, instance_id: &str) -> Result<i64, String> {
    let controller = {
        let instances = state.instances.lock().map_err(|e| e.to_string())?;
        let instance = instances.get(instance_id).ok_or("Instance not found")?;
        instance
            .controller
            .as_ref()
            .ok_or("Controller not connected")?
            .clone()
    };
    controller.post_screencap().map_err(|e| e.to_string())
}

/// 获取缓存的截图原始 PNG 字节（内部实现，锁外执行 FFI 取图，免 Base64 编码）
pub fn get_cached_image_bytes_impl(
    state: &MaaState,
    instance_id: &str,
) -> Result<Vec<u8>, String> {
    let controller = {
        let instances = state.instances.lock().map_err(|e| e.to_string())?;
        let instance = instances.get(instance_id).ok_or("Instance not found")?;
        instance
            .controller
            .as_ref()
            .ok_or("Controller not connected")?
            .clone()
    };

    let buffer = controller.cached_image().map_err(|e| e.to_string())?;
    let data = buffer
        .to_vec()
        .ok_or_else(|| "Failed to convert image buffer".to_string())?;

    if data.is_empty() {
        return Err("No image data available".to_string());
    }

    Ok(data)
}

/// 获取缓存的截图（内部实现，返回 base64 编码的 PNG 图像）
pub fn get_cached_image_impl(state: &MaaState, instance_id: &str) -> Result<String, String> {
    let data = get_cached_image_bytes_impl(state, instance_id)?;

    use base64::{engine::general_purpose::STANDARD, Engine as _};
    const PREFIX: &str = "data:image/png;base64,";
    let mut out = String::with_capacity(PREFIX.len() + ((data.len() + 2) / 3) * 4);
    out.push_str(PREFIX);
    STANDARD.encode_string(&data, &mut out);
    Ok(out)
}
