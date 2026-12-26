//! 多平台设备发现（ADB / Win32 / macOS / WlRoots / Gamescope）。

use std::collections::HashMap;
use std::sync::{Arc, Mutex, OnceLock};

use log::{debug, info, trace};
use regex::Regex;

use maa_framework::toolkit::Toolkit;

use crate::commands::maa_library;
use crate::commands::types::{AdbDevice, GamescopeInstance, MaaState, Win32Window};

#[cfg(target_os = "macos")]
use super::library::{catch_macos_maafw_ffi, ensure_macos_requirements};
use super::library::ensure_linux_maafw_version;

static COMPILED_REGEX_CACHE: OnceLock<Mutex<HashMap<String, Option<Regex>>>> = OnceLock::new();
static LAST_WIN32_FIND_LOG: OnceLock<Mutex<Option<(Option<String>, Option<String>, usize)>>> =
    OnceLock::new();

fn compile_cached_regex(pattern: Option<&str>) -> Option<Regex> {
    let raw = pattern?;
    let cache = COMPILED_REGEX_CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Ok(mut guard) = cache.lock() {
        if let Some(existing) = guard.get(raw) {
            return existing.clone();
        }
        let compiled = Regex::new(raw).ok();
        if guard.len() >= 64 {
            guard.clear();
        }
        guard.insert(raw.to_string(), compiled.clone());
        return compiled;
    }
    Regex::new(raw).ok()
}

/// 查找 ADB 设备的内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub async fn find_adb_devices_impl(state: Arc<MaaState>) -> Result<Vec<AdbDevice>, String> {
    maa_library::ensure_loaded(&state)?;
    tokio::task::spawn_blocking(move || {
        let devices = Toolkit::find_adb_devices().map_err(|e| e.to_string())?;

        let result_devices: Vec<AdbDevice> = devices
            .into_iter()
            .map(|d| AdbDevice {
                name: d.name,
                adb_path: d.adb_path.to_string_lossy().to_string(),
                address: d.address,
                screencap_methods: d.screencap_methods,
                input_methods: d.input_methods,
                config: d.config.to_string(),
            })
            .collect();

        if let Ok(mut cached) = state.cached_adb_devices.lock() {
            *cached = result_devices.clone();
        }

        info!("find_adb_devices_impl: {} device(s)", result_devices.len());
        Ok(result_devices)
    })
    .await
    .map_err(|e| e.to_string())?
}

#[cfg(target_os = "windows")]
fn enumerate_win32_windows(
    class_re: Option<&Regex>,
    window_re: Option<&Regex>,
) -> Result<Vec<Win32Window>, String> {
    let mut result_windows = Vec::new();
    winsafe::EnumWindows(|hwnd| {
        let Ok(class_name) = hwnd.GetClassName() else {
            return true;
        };
        if let Some(re) = class_re {
            if !re.is_match(&class_name) {
                return true;
            }
        }
        let Ok(window_name) = hwnd.GetWindowText() else {
            return true;
        };
        if let Some(re) = window_re {
            if !re.is_match(&window_name) {
                return true;
            }
        }
        result_windows.push(Win32Window {
            handle: hwnd.ptr() as usize as u64,
            class_name,
            window_name,
        });
        true
    })
    .map_err(|e| e.to_string())?;
    Ok(result_windows)
}

/// 查找桌面窗口的内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub async fn find_win32_windows_impl(
    state: Arc<MaaState>,
    class_regex: Option<String>,
    window_regex: Option<String>,
) -> Result<Vec<Win32Window>, String> {
    #[cfg(not(target_os = "windows"))]
    maa_library::ensure_loaded(&state)?;
    tokio::task::spawn_blocking(move || {
        let class_re = compile_cached_regex(class_regex.as_deref());
        let window_re = compile_cached_regex(window_regex.as_deref());

        #[cfg(target_os = "windows")]
        let result_windows = enumerate_win32_windows(class_re.as_ref(), window_re.as_ref())?;

        #[cfg(not(target_os = "windows"))]
        let result_windows = {
            #[cfg(target_os = "macos")]
            ensure_macos_requirements(false)?;

            #[cfg(target_os = "macos")]
            let windows = catch_macos_maafw_ffi("MaaToolkitDesktopWindowFindAll", || {
                Toolkit::find_desktop_windows()
            })?
            .map_err(|e| e.to_string())?;
            #[cfg(not(target_os = "macos"))]
            let windows = Toolkit::find_desktop_windows().map_err(|e| e.to_string())?;

            let mut collected = Vec::new();
            for w in windows {
                if let Some(re) = &class_re {
                    if !re.is_match(&w.class_name) {
                        continue;
                    }
                }
                if let Some(re) = &window_re {
                    if !re.is_match(&w.window_name) {
                        continue;
                    }
                }
                collected.push(Win32Window {
                    handle: w.hwnd as u64,
                    class_name: w.class_name,
                    window_name: w.window_name,
                });
            }
            collected
        };

        if let Ok(mut cached) = state.cached_win32_windows.lock() {
            *cached = result_windows.clone();
        }

        let sig = (class_regex, window_regex, result_windows.len());
        let mut changed = true;
        if let Ok(mut prev) = LAST_WIN32_FIND_LOG.get_or_init(|| Mutex::new(None)).lock() {
            if prev.as_ref() == Some(&sig) {
                changed = false;
            } else {
                *prev = Some(sig);
            }
        }
        if changed {
            debug!(
                "find_win32_windows_impl: {} window(s)",
                result_windows.len()
            );
        } else {
            trace!(
                "find_win32_windows_impl: {} window(s)",
                result_windows.len()
            );
        }
        Ok(result_windows)
    })
    .await
    .map_err(|e| e.to_string())?
}

/// 查找 WlRoots 可用的 Wayland socket（结果会缓存到 MaaState）
/// 内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub async fn find_wlroots_sockets_impl(state: Arc<MaaState>) -> Result<Vec<String>, String> {
    maa_library::ensure_loaded(&state)?;
    tokio::task::spawn_blocking(move || {
        // Linux 平台上，Toolkit::find_desktop_windows 返回项中的 window_name
        // 即为可用的 wayland socket 名称。
        let windows = Toolkit::find_desktop_windows().map_err(|e| e.to_string())?;

        let mut result_sockets = Vec::new();
        for w in windows {
            let socket = w.window_name.trim();
            if !socket.is_empty() {
                result_sockets.push(socket.to_string());
            }
        }

        if let Ok(mut cached) = state.cached_wlroots_sockets.lock() {
            *cached = result_sockets.clone();
        }

        info!(
            "find_wlroots_sockets_impl: {} wlroots socket(s)",
            result_sockets.len()
        );
        Ok(result_sockets)
    })
    .await
    .map_err(|e| e.to_string())?
}

/// 查找 gamescope 实例（同一 display 上的 PipeWire 截图节点 + libei EIS socket）
/// 内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub async fn find_gamescope_instances_impl(
    state: Arc<MaaState>,
) -> Result<Vec<GamescopeInstance>, String> {
    maa_library::ensure_loaded(&state)?;
    tokio::task::spawn_blocking(move || {
        ensure_linux_maafw_version()?;
        let instances = Toolkit::find_gamescope_instances().map_err(|e| e.to_string())?;

        let result_instances: Vec<GamescopeInstance> = instances
            .into_iter()
            .map(|i| GamescopeInstance {
                display_no: i.display_no,
                pipewire_node_id: i.pipewire_node_id,
                eis_socket_path: i.eis_socket_path,
            })
            .collect();

        if let Ok(mut cached) = state.cached_gamescope_instances.lock() {
            *cached = result_instances.clone();
        }

        info!(
            "find_gamescope_instances_impl: {} instance(s)",
            result_instances.len()
        );
        Ok(result_instances)
    })
    .await
    .map_err(|e| e.to_string())?
}
