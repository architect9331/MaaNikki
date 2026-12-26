//! Maa 核心命令
//!
//! 提供 MaaFramework 初始化、版本检查、设备搜索、控制器、资源和任务管理

use log::{debug, info, trace, warn};
use std::collections::HashMap;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use regex::Regex;

use tauri::State;

use maa_framework::controller::{AdbControllerBuilder, Controller};
use maa_framework::resource::Resource;
use maa_framework::tasker::Tasker;
#[cfg(target_os = "macos")]
use maa_framework::toolkit::MacOSPermission;
use maa_framework::toolkit::Toolkit;
use maa_framework::MaaStatus;

use super::types::{
    AdbDevice, ConnectionStatus, ControllerConfig, GamescopeInstance, MaaState, TaskStatus,
    VersionCheckResult, Win32Window,
};
use super::utils::{emit_callback_event, get_maafw_dir, handle_task_callback, normalize_path};

/// MaaFramework 最小支持版本
const MIN_MAAFW_VERSION: &str = "5.12.1";

/// Linux 控制器所需的最小 MaaFramework 版本（libei 输入 / gamescope 发现 / Portal 辅助）
#[cfg(target_os = "linux")]
const MIN_LINUX_MAAFW_VERSION: &str = "5.13.0-beta.3";

#[cfg(any(target_os = "macos", test))]
const MIN_MACOS_MAAFW_VERSION: &str = "5.10.0-beta.1";

#[cfg(any(target_os = "macos", test))]
const MIN_MACOS_VERSION_MAJOR: u64 = 14;

/// ControllerPool 复用时的合成 conn_id（负数，避免与 MaaFramework 正数 ID 冲突）
static SYNTHETIC_CONN_ID: AtomicI64 = AtomicI64::new(-1);

fn next_synthetic_conn_id() -> i64 {
    SYNTHETIC_CONN_ID.fetch_sub(1, Ordering::Relaxed)
}

#[cfg(any(target_os = "macos", test))]
fn macos_window_id(handle: u64) -> Result<u32, String> {
    u32::try_from(handle)
        .map_err(|_| format!("Invalid macOS window handle '{handle}': value exceeds u32::MAX"))
}

#[cfg(any(target_os = "macos", test))]
fn macos_system_version_supported(current: &str) -> Result<bool, String> {
    let normalized = current.trim();
    if normalized.is_empty() {
        return Err("macOS version is empty".to_string());
    }

    let mut components = normalized.split('.');
    let major_component = components
        .next()
        .ok_or_else(|| format!("macOS version has no components: '{normalized}'"))?;
    let major = major_component.parse::<u64>().map_err(|e| {
        format!("invalid macOS major version '{major_component}' in '{normalized}': {e}")
    })?;

    for component in components {
        if component.is_empty() {
            return Err(format!("empty macOS version component in '{normalized}'"));
        }
        component.parse::<u64>().map_err(|e| {
            format!("invalid macOS version component '{component}' in '{normalized}': {e}")
        })?;
    }

    Ok(major >= MIN_MACOS_VERSION_MAJOR)
}

#[cfg(target_os = "macos")]
fn current_macos_system_version() -> Result<String, String> {
    const OS_PRODUCT_VERSION: &[u8] = b"kern.osproductversion\0";
    let mut buffer = [0_u8; 32];
    let mut size = buffer.len();

    // SAFETY: OS_PRODUCT_VERSION is NUL-terminated, buffer is valid for `size` bytes,
    // and this is a read-only sysctl call with no new value supplied.
    let result = unsafe {
        libc::sysctlbyname(
            OS_PRODUCT_VERSION.as_ptr().cast(),
            buffer.as_mut_ptr().cast(),
            &mut size,
            std::ptr::null_mut(),
            0,
        )
    };
    if result != 0 {
        return Err(std::io::Error::last_os_error().to_string());
    }
    if size == 0 || size > buffer.len() {
        return Err(format!("invalid kern.osproductversion size: {size}"));
    }

    let end = buffer[..size]
        .iter()
        .position(|byte| *byte == 0)
        .unwrap_or(size);
    if end == 0 {
        return Err("kern.osproductversion returned an empty value".to_string());
    }

    std::str::from_utf8(&buffer[..end])
        .map(str::to_owned)
        .map_err(|e| format!("invalid kern.osproductversion value: {e}"))
}

#[cfg(target_os = "macos")]
fn ensure_macos_system_version() -> Result<(), String> {
    let current = current_macos_system_version().map_err(|e| {
        format!(
            "MACOS_VERSION_REQUIRED: current=unknown, minimum={MIN_MACOS_VERSION_MAJOR}.0, error={e}"
        )
    })?;

    match macos_system_version_supported(&current) {
        Ok(true) => Ok(()),
        Ok(false) => Err(format!(
            "MACOS_VERSION_REQUIRED: current={current}, minimum={MIN_MACOS_VERSION_MAJOR}.0"
        )),
        Err(e) => {
            warn!("Failed to parse macOS system version '{current}': {e}");
            Err(format!(
                "MACOS_VERSION_DETECTION_FAILED: current={current}, error={e}"
            ))
        }
    }
}

#[cfg(any(target_os = "macos", test))]
fn macos_maafw_version_supported(current: &str) -> bool {
    let Ok(current) = semver::Version::parse(current.trim().trim_start_matches('v')) else {
        return false;
    };
    let Ok(minimum) = semver::Version::parse(MIN_MACOS_MAAFW_VERSION) else {
        return false;
    };

    current >= minimum
}

#[cfg(target_os = "macos")]
fn catch_macos_maafw_ffi<T>(
    api: &str,
    call: impl FnOnce() -> T + std::panic::UnwindSafe,
) -> Result<T, String> {
    std::panic::catch_unwind(call).map_err(|_| {
        format!(
            "MACOS_MAAFW_VERSION_REQUIRED: {api} unavailable, minimum=v{MIN_MACOS_MAAFW_VERSION}"
        )
    })
}

#[cfg(target_os = "macos")]
fn ensure_macos_maafw_version() -> Result<(), String> {
    let current = catch_macos_maafw_ffi("MaaVersion", || maa_framework::maa_version().to_string())?;

    if macos_maafw_version_supported(&current) {
        Ok(())
    } else {
        Err(format!(
            "MACOS_MAAFW_VERSION_REQUIRED: current={current}, minimum=v{MIN_MACOS_MAAFW_VERSION}"
        ))
    }
}

#[cfg(target_os = "linux")]
fn linux_maafw_version_supported(current: &str) -> bool {
    let Ok(current) = semver::Version::parse(current.trim().trim_start_matches('v')) else {
        return false;
    };
    let Ok(minimum) = semver::Version::parse(MIN_LINUX_MAAFW_VERSION) else {
        return false;
    };

    current >= minimum
}

#[cfg(target_os = "linux")]
fn ensure_linux_maafw_version() -> Result<(), String> {
    let current = maa_framework::maa_version().to_string();
    if linux_maafw_version_supported(&current) {
        Ok(())
    } else {
        Err(format!(
            "LINUX_MAAFW_VERSION_REQUIRED: current={current}, minimum=v{MIN_LINUX_MAAFW_VERSION}"
        ))
    }
}

#[cfg(not(target_os = "linux"))]
fn ensure_linux_maafw_version() -> Result<(), String> {
    Ok(())
}

#[cfg(target_os = "macos")]
fn check_macos_permission(
    permission: MacOSPermission,
    name: &str,
    action: &str,
) -> Result<bool, String> {
    catch_macos_maafw_ffi("MaaToolkitMacOSCheckPermission", || {
        Toolkit::macos_check_permission(permission)
    })?
    .map_err(|e| format!("MACOS_PERMISSIONS_REQUIRED: failed to {action} {name}: {e}"))
}

#[cfg(target_os = "macos")]
fn ensure_macos_requirements(require_accessibility: bool) -> Result<(), String> {
    ensure_macos_system_version()?;
    ensure_macos_maafw_version()?;

    let permissions = [
        (MacOSPermission::ScreenCapture, "ScreenCapture", true),
        (
            MacOSPermission::Accessibility,
            "Accessibility",
            require_accessibility,
        ),
    ];
    let mut missing = Vec::new();

    for (permission, name, required) in permissions {
        if !required {
            continue;
        }

        let granted = check_macos_permission(permission, name, "check")?;

        if granted {
            continue;
        }

        let request_error = catch_macos_maafw_ffi("MaaToolkitMacOSRequestPermission", || {
            Toolkit::macos_request_permission(permission)
        })
        .and_then(|result| result.map_err(|e| e.to_string()))
        .err();
        if let Some(e) = &request_error {
            warn!("Failed to request macOS {name} permission: {e}");
        }

        let granted = check_macos_permission(permission, name, "recheck")?;
        if !granted {
            if let Some(e) = request_error {
                if e.starts_with("MACOS_MAAFW_VERSION_REQUIRED") {
                    return Err(e);
                }
            }
            missing.push(name);
        }
    }

    if missing.is_empty() {
        Ok(())
    } else {
        Err(format!("MACOS_PERMISSIONS_REQUIRED: {}", missing.join(",")))
    }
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
        let wrapper =
            crate::macos_window_controller::MacWindowController::new(inner, window_id, input_method);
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
    state: &super::types::MaaState,
    instance_id: &str,
    controller: maa_framework::controller::Controller,
    new_config: super::types::ControllerConfig,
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

// ============================================================================
// 初始化和版本命令
// ============================================================================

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

/// 校验资源路径经规范化后必须位于应用 exe 目录或应用数据目录之内。
fn validate_resource_path(raw_path: &str) -> Result<std::path::PathBuf, String> {
    let trimmed = raw_path.trim();
    if trimmed.is_empty() || trimmed.chars().any(|c| c.is_control()) {
        return Err("无效的资源路径".to_string());
    }

    let exe_dir = super::utils::get_exe_directory()?;
    let data_dir = super::utils::get_app_data_dir()?;

    let candidate = std::path::Path::new(trimmed);
    let candidate_path = if candidate.is_absolute() {
        candidate.to_path_buf()
    } else {
        exe_dir.join(candidate)
    };

    let canon_target = std::fs::canonicalize(&candidate_path)
        .map_err(|e| format!("无法解析资源路径 [{}]: {}", trimmed, e))?;

    let mut allowed = false;
    for root in [&exe_dir, &data_dir] {
        if let Ok(canon_root) = std::fs::canonicalize(root) {
            if canon_target.starts_with(&canon_root) {
                allowed = true;
                break;
            }
        }
    }

    if !allowed {
        return Err(format!("资源路径超出允许的应用目录范围: {}", trimmed));
    }

    Ok(canon_target)
}

/// 初始化 MaaFramework
/// 始终严格从应用 `maafw` 目录加载，拒绝指向外部目录的 `lib_dir`。
#[tauri::command]
pub fn maa_init(state: State<Arc<MaaState>>, lib_dir: Option<String>) -> Result<String, String> {
    info!("maa_init called");

    let trusted_maafw_dir = get_maafw_dir()?;
    if let Some(dir) = lib_dir.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        let candidate = std::path::Path::new(dir);
        let allowed = match (
            std::fs::canonicalize(&trusted_maafw_dir),
            std::fs::canonicalize(candidate),
        ) {
            (Ok(canon_root), Ok(canon_dir)) => canon_dir.starts_with(&canon_root),
            _ => normalize_path(dir).starts_with(normalize_path(&trusted_maafw_dir.to_string_lossy())),
        };
        if !allowed {
            warn!("maa_init: rejected untrusted lib_dir outside maafw directory");
            return Err("lib_dir 超出应用 maafw 目录，已拒绝加载".to_string());
        }
    }

    // 始终从受信任的 get_maafw_dir() 加载
    let version = super::maa_library::load(&state, None)?;

    // 初始化 Toolkit
    // 初始化 Toolkit 配置，user_path 指向应用数据目录
    let data_dir = crate::commands::utils::get_app_data_dir()
        .unwrap_or_else(|_| std::path::PathBuf::from("."));
    let user_path_str = data_dir.to_string_lossy();
    // 确保数据目录存在
    let _ = std::fs::create_dir_all(&data_dir);

    if let Err(e) = Toolkit::init_option(&user_path_str, "{}") {
        warn!("Failed to init toolkit option: {}", e);
    }

    // 客户端仅消费回调详情，不读取识别结果中的原图或标注图。
    if let Err(e) = maa_framework::set_reco_image_cache_limit(0) {
        warn!("Failed to disable recognition image cache: {e}");
    }

    info!("maa_init success, version: {}", version);

    Ok(version)
}

/// 设置资源目录
#[tauri::command]
pub fn maa_set_resource_dir(
    state: State<Arc<MaaState>>,
    resource_dir: String,
) -> Result<(), String> {
    let validated = validate_resource_path(&resource_dir)?;
    info!(
        "maa_set_resource_dir called, resource_dir: {:?}",
        validated
    );
    *state.resource_dir.lock().map_err(|e| e.to_string())? = Some(validated);
    info!("maa_set_resource_dir success");
    Ok(())
}

/// 获取 MaaFramework 版本
#[tauri::command]
pub fn maa_get_version(state: State<Arc<MaaState>>) -> Result<String, String> {
    super::maa_library::version(&state)
}

/// 检查 MaaFramework 版本是否满足最小要求
#[tauri::command]
pub fn maa_check_version(state: State<Arc<MaaState>>) -> Result<VersionCheckResult, String> {
    debug!("maa_check_version called");

    let current_str = super::maa_library::version(&state)?;

    // 去掉版本号前缀 'v'（如 "v5.12.1" -> "5.12.1"）
    let current_clean = current_str.trim_start_matches('v');
    let min_clean = MIN_MAAFW_VERSION.trim_start_matches('v');

    // 解析最小版本（这个应该总是成功的）
    let minimum = semver::Version::parse(min_clean)
        .map_err(|e| format!("Failed to parse minimum version '{}': {}", min_clean, e))?;

    // 尝试解析当前版本，如果解析失败（如 "DEBUG_VERSION"），视为不兼容
    let is_compatible = semver::Version::parse(current_clean).is_ok_and(|v| v >= minimum);

    Ok(VersionCheckResult {
        current: current_str,
        minimum: format!("v{}", MIN_MAAFW_VERSION),
        is_compatible,
    })
}

// ============================================================================
// 设备搜索命令
// ============================================================================

/// 查找 ADB 设备（结果会缓存到 MaaState）
/// 查找 ADB 设备的内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub async fn find_adb_devices_impl(state: Arc<MaaState>) -> Result<Vec<AdbDevice>, String> {
    super::maa_library::ensure_loaded(&state)?;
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

#[tauri::command]
pub async fn maa_find_adb_devices(
    state: State<'_, Arc<MaaState>>,
) -> Result<Vec<AdbDevice>, String> {
    info!("maa_find_adb_devices called");
    find_adb_devices_impl(state.inner().clone()).await
}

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
    super::maa_library::ensure_loaded(&state)?;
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
    super::maa_library::ensure_loaded(&state)?;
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

/// 查找 Win32 窗口（结果会缓存到 MaaState）
#[tauri::command]
pub async fn maa_find_win32_windows(
    state: State<'_, Arc<MaaState>>,
    class_regex: Option<String>,
    window_regex: Option<String>,
) -> Result<Vec<Win32Window>, String> {
    trace!(
        "maa_find_win32_windows called, class_regex: {:?}, window_regex: {:?}",
        class_regex,
        window_regex
    );
    find_win32_windows_impl(state.inner().clone(), class_regex, window_regex).await
}

/// 查找 WlRoots 可用的 Wayland socket（结果会缓存到 MaaState）
#[tauri::command]
pub async fn maa_find_wlroots_sockets(
    state: State<'_, Arc<MaaState>>,
) -> Result<Vec<String>, String> {
    info!("maa_find_wlroots_sockets called");
    find_wlroots_sockets_impl(state.inner().clone()).await
}

/// 查找 gamescope 实例（同一 display 上的 PipeWire 截图节点 + libei EIS socket）
/// 内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub async fn find_gamescope_instances_impl(
    state: Arc<MaaState>,
) -> Result<Vec<GamescopeInstance>, String> {
    super::maa_library::ensure_loaded(&state)?;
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

/// 查找 gamescope 实例
#[tauri::command]
pub async fn maa_find_gamescope_instances(
    state: State<'_, Arc<MaaState>>,
) -> Result<Vec<GamescopeInstance>, String> {
    info!("maa_find_gamescope_instances called");
    find_gamescope_instances_impl(state.inner().clone()).await
}

// ============================================================================
// 实例管理命令
// ============================================================================

/// 创建实例（幂等操作，实例已存在时直接返回成功）
#[tauri::command]
pub fn maa_create_instance(state: State<Arc<MaaState>>, instance_id: String) -> Result<(), String> {
    info!("maa_create_instance called, instance_id: {}", instance_id);

    let mut instances = state.instances.lock().map_err(|e| e.to_string())?;

    if instances.contains_key(&instance_id) {
        debug!("maa_create_instance: instance already exists, returning success");
        return Ok(());
    }

    instances.insert(
        instance_id.clone(),
        super::types::InstanceRuntime::default(),
    );
    info!("maa_create_instance success, instance_id: {}", instance_id);
    Ok(())
}

/// 销毁实例的内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub fn destroy_instance_impl(state: &Arc<MaaState>, instance_id: &str) -> Result<(), String> {
    info!("destroy_instance_impl called, instance_id: {}", instance_id);

    let (removed_instance, evicted) = {
        let mut instances = state.instances.lock().map_err(|e| e.to_string())?;
        let mut pool = state.controller_pool.lock().map_err(|e| e.to_string())?;
        let mut removed = instances.remove(instance_id);
        if let Some(instance) = removed.as_mut() {
            // 同 ID 重建前同步使旧截图流失效。
            drop(instance.screenshot_stream.take());
        }
        let evicted: Vec<_> = pool.extract_if(|(id, _), _| id == instance_id).collect();
        super::task_stats::clear_instance(instance_id);
        (removed, evicted)
    };

    // 在锁外释放剩余实例句柄（Tasker / Controller / Resource / Agent）
    drop(removed_instance);
    drop(evicted);

    // 确保临时辅助实例在销毁时收尾遥测运行状态，避免残留导致后续任务被判定为并发实例
    super::telemetry::on_run_cancelled(instance_id);

    if let Ok(mut log_buffer) = state.log_buffer.lock() {
        log_buffer.clear_instance(instance_id);
    }

    Ok(())
}

/// 销毁实例
#[tauri::command]
pub fn maa_destroy_instance(
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<(), String> {
    info!("maa_destroy_instance called, instance_id: {}", instance_id);
    destroy_instance_impl(&state, &instance_id)
}

// ============================================================================
// 控制器命令
// ============================================================================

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
    super::maa_library::ensure_loaded(&state_arc)?;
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

/// 连接控制器（异步，通过回调通知完成状态）
/// 返回连接请求 ID，前端通过监听 maa-callback 事件获取完成状态
#[tauri::command]
pub async fn maa_connect_controller(
    app: tauri::AppHandle,
    state: State<'_, Arc<MaaState>>,
    instance_id: String,
    config: ControllerConfig,
) -> Result<i64, String> {
    info!(
        "maa_connect_controller called, instance_id: {}",
        instance_id
    );

    let app_clone = app.clone();
    let result = connect_controller_impl(
        state.inner().clone(),
        instance_id.clone(),
        config,
        Arc::new(move |msg, detail| emit_callback_event(&app, msg, detail)),
    )
    .await;
    if result.is_ok() {
        super::utils::emit_state_changed(&app_clone, &instance_id, "connected");
    }
    result
}

/// 获取连接状态（通过 MaaControllerConnected API 查询）
#[tauri::command]
pub fn maa_get_connection_status(
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<ConnectionStatus, String> {
    let instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get(&instance_id).ok_or("Instance not found")?;

    if instance.controller.as_ref().is_some_and(|c| c.connected()) {
        Ok(ConnectionStatus::Connected)
    } else {
        Ok(ConnectionStatus::Disconnected)
    }
}

// ============================================================================
// 资源命令
// ============================================================================

/// 加载资源的内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub fn load_resource_impl(
    state: &MaaState,
    instance_id: &str,
    paths: &[String],
    on_event: Arc<dyn Fn(&str, &str) + Send + Sync + 'static>,
    app: Option<&tauri::AppHandle>,
) -> Result<Vec<i64>, String> {
    info!(
        "load_resource_impl called, instance: {}, paths: {:?}",
        instance_id, paths
    );

    super::maa_library::ensure_loaded(state)?;

    let mut instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get_mut(instance_id).ok_or("Instance not found")?;

    // 创建或获取资源
    if instance.resource.is_none() {
        let res = Resource::new().map_err(|e| e.to_string())?;

        // 注册回调
        let on_event_clone = on_event.clone();
        res.add_sink(move |msg, detail| {
            on_event_clone(msg, detail);
        })
        .map_err(|e| e.to_string())?;

        // 注册 MXU Custom Actions
        if let Some(app_handle) = app {
            if let Err(e) =
                crate::mxu_actions::register_all_mxu_actions(&res, app_handle, instance_id)
            {
                warn!("Failed to register MXU custom actions: {}", e);
            }
        }

        instance.resource = Some(res);
    }

    let mut validated_paths = Vec::with_capacity(paths.len());
    for path in paths {
        validated_paths.push(validate_resource_path(path)?);
    }

    let resource = instance.resource.as_ref().unwrap();
    let mut res_ids = Vec::new();

    for canon_path in validated_paths {
        let normalized = canon_path.to_string_lossy().to_string();
        match resource.post_bundle(&normalized) {
            Ok(job) => {
                info!("Posted resource bundle: {} -> id: {}", normalized, job.id);
                res_ids.push(job.id);
            }
            Err(e) => {
                warn!("Failed to post resource bundle {}: {}", normalized, e);
            }
        }
    }

    Ok(res_ids)
}

/// 加载资源（异步，通过回调通知完成状态）
/// 返回资源加载请求 ID 列表，前端通过监听 maa-callback 事件获取完成状态
#[tauri::command]
pub fn maa_load_resource(
    app: tauri::AppHandle,
    state: State<Arc<MaaState>>,
    instance_id: String,
    paths: Vec<String>,
) -> Result<Vec<i64>, String> {
    let res_ids = load_resource_impl(
        &state,
        &instance_id,
        &paths,
        Arc::new({
            let app = app.clone();
            move |msg, detail| emit_callback_event(&app, msg, detail)
        }),
        Some(&app),
    )?;

    super::utils::emit_state_changed(&app, &instance_id, "resource-loading");

    Ok(res_ids)
}

/// 检查资源是否已加载（通过 MaaResourceLoaded API 查询）
#[tauri::command]
pub fn maa_is_resource_loaded(
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<bool, String> {
    let instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get(&instance_id).ok_or("Instance not found")?;

    Ok(instance.resource.as_ref().is_some_and(|r| r.loaded()))
}

/// 获取已加载资源的 hash 值（用于完整性校验）
#[tauri::command]
pub fn maa_get_resource_hash(
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<Option<String>, String> {
    let instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get(&instance_id).ok_or("Instance not found")?;

    match instance.resource.as_ref() {
        Some(r) => match r.hash() {
            Ok(h) => Ok(Some(h)),
            Err(e) => {
                warn!("Failed to get resource hash for {}: {}", instance_id, e);
                Ok(None)
            }
        },
        None => Ok(None),
    }
}

/// 销毁资源（用于切换资源时重新创建）
#[tauri::command]
pub fn maa_destroy_resource(
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<(), String> {
    let mut instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances
        .get_mut(&instance_id)
        .ok_or("Instance not found")?;

    // 销毁旧的资源
    instance.resource = None;
    instance.tasker = None;

    Ok(())
}

// ============================================================================
// 任务命令
// ============================================================================

/// 运行任务（异步，通过回调通知完成状态）
/// 运行单个任务的内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub fn run_task_impl(
    app: &tauri::AppHandle,
    state: &Arc<MaaState>,
    instance_id: &str,
    entry: &str,
    pipeline_override: &str,
    selected_task_id: Option<&str>,
) -> Result<i64, String> {
    let mut instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get_mut(instance_id).ok_or("Instance not found")?;
    instance.start_generation = instance.start_generation.wrapping_add(1);

    let resource = instance.resource.as_ref().ok_or("Resource not loaded")?;
    let controller = instance
        .controller
        .as_ref()
        .ok_or("Controller not connected")?;

    // 创建或获取 tasker
    let needs_new_tasker = match instance.tasker.as_ref() {
        None => true,
        Some(t) => !t.inited(),
    };
    if needs_new_tasker {
        if instance.tasker.is_some() {
            warn!("[run_task] Existing tasker is not initialized, discarding and rebuilding...");
            instance.tasker = None;
        }

        let tasker = Tasker::new().map_err(|e| e.to_string())?;

        let app_for_sink = app.clone();
        let weak_state = Arc::downgrade(state);
        let instance_id_for_sink = instance_id.to_string();
        tasker
            .add_sink(move |msg, detail| {
                let Some(state) = weak_state.upgrade() else {
                    return;
                };
                handle_task_callback(&state, &app_for_sink, &instance_id_for_sink, msg, detail);
                emit_callback_event(&app_for_sink, msg, detail);
            })
            .map_err(|e| e.to_string())?;

        let app_for_context_sink = app.clone();
        let instance_id_for_context_sink = instance_id.to_string();
        tasker
            .add_context_sink(move |msg, detail| {
                // 遥测：把失败节点挂到任务 Span 下，形成失败链路
                super::telemetry::on_node_event(&instance_id_for_context_sink, msg, detail);
                emit_callback_event(&app_for_context_sink, msg, detail);
            })
            .map_err(|e| e.to_string())?;

        tasker
            .bind(resource, controller)
            .map_err(|e| e.to_string())?;

        instance.tasker = Some(tasker);
    }

    let tasker = instance.tasker.as_ref().unwrap();

    if !tasker.inited() {
        return Err("Tasker not initialized even after rebuild".to_string());
    }

    if !needs_new_tasker && !tasker.running() && instance.task_ids.is_empty() {
        clear_tasker_cache(tasker);
    }

    let job = tasker
        .post_task(entry, pipeline_override)
        .map_err(|e| e.to_string())?;
    let task_id = job.id;

    if !instance.task_ids.contains(&task_id) {
        instance.task_ids.push(task_id);
    }

    if let Some(selected_task_id) = selected_task_id {
        let task_run_state = &mut instance.task_run_state;
        if !task_run_state.pending_task_ids.contains(&task_id) {
            task_run_state.pending_task_ids.push(task_id);
        }
        task_run_state
            .mappings
            .insert(task_id, selected_task_id.to_string());
        task_run_state
            .statuses
            .insert(selected_task_id.to_string(), "pending".to_string());
        task_run_state.overall_status = Some("Running".to_string());
    }

    Ok(task_id)
}

/// 运行单个任务
/// 返回任务 ID，前端通过监听 maa-callback 事件获取完成状态
#[tauri::command]
pub fn maa_run_task(
    app: tauri::AppHandle,
    state: State<Arc<MaaState>>,
    instance_id: String,
    entry: String,
    pipeline_override: String,
    selected_task_id: Option<String>,
) -> Result<i64, String> {
    info!("maa_run_task called, entry: {}", entry);
    let app_clone = app.clone();
    let result = run_task_impl(
        &app,
        &state,
        &instance_id,
        &entry,
        &pipeline_override,
        selected_task_id.as_deref(),
    );
    if result.is_ok() {
        super::utils::emit_state_changed(&app_clone, &instance_id, "task-started");
    }
    result
}

/// 获取任务状态
#[tauri::command]
pub fn maa_get_task_status(
    state: State<Arc<MaaState>>,
    instance_id: String,
    task_id: i64,
) -> Result<TaskStatus, String> {
    let instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get(&instance_id).ok_or("Instance not found")?;
    let tasker = instance.tasker.as_ref().ok_or("Tasker not created")?;

    if let Some((_, succeeded)) = instance
        .recent_results
        .iter()
        .rev()
        .find(|(id, _)| *id == task_id)
    {
        return Ok(if *succeeded {
            TaskStatus::Succeeded
        } else {
            TaskStatus::Failed
        });
    }
    let run = &instance.task_run_state;
    match run
        .mappings
        .get(&task_id)
        .and_then(|id| run.statuses.get(id))
        .map(String::as_str)
    {
        Some("succeeded") => return Ok(TaskStatus::Succeeded),
        Some("failed") => return Ok(TaskStatus::Failed),
        _ => {}
    }

    let status = tasker
        .get_task_detail(task_id)
        .map_err(|e| e.to_string())?
        .map(|d| d.status)
        .unwrap_or(MaaStatus::INVALID);

    let result = match status {
        MaaStatus::PENDING => TaskStatus::Pending,
        MaaStatus::RUNNING => TaskStatus::Running,
        MaaStatus::SUCCEEDED => TaskStatus::Succeeded,
        _ => TaskStatus::Failed,
    };

    Ok(result)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum DesktopReleaseOutcome {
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
fn check_controller_release_precondition(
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

pub(super) fn clear_tasker_cache(tasker: &Tasker) {
    if let Err(e) = tasker.clear_cache() {
        warn!("Failed to clear tasker cache: {e}");
    }
}

fn release_controller_handles_from_state(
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
        super::utils::emit_state_changed(app, instance_id, "disconnected");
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

#[tauri::command]
pub fn maa_disconnect_controller(
    app: tauri::AppHandle,
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<(), String> {
    disconnect_controller_impl(&app, &state, &instance_id)
}

/// 停止任务
/// 停止任务的内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub fn stop_task_impl(state: &MaaState, instance_id: &str) -> Result<(), String> {
    let mut instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get_mut(instance_id).ok_or("Instance not found")?;
    instance.start_generation = instance.start_generation.wrapping_add(1);
    super::task_stats::clear_instance(instance_id);
    let Some(tasker) = instance.tasker.as_ref() else {
        instance.stop_in_progress = true;
        instance.stop_started_at = Some(Instant::now());
        super::telemetry::on_run_cancelled(instance_id);
        return Ok(());
    };

    if instance.stop_in_progress {
        if !tasker.running() {
            instance.stop_in_progress = false;
            instance.stop_started_at = None;
            super::telemetry::on_run_cancelled(instance_id);
            return Ok(());
        }
        let elapsed = instance
            .stop_started_at
            .map(|t| t.elapsed())
            .unwrap_or(Duration::from_secs(0));
        if elapsed < Duration::from_millis(500) {
            return Ok(());
        }
    }

    instance.stop_in_progress = true;
    instance.stop_started_at = Some(Instant::now());
    instance.task_ids.clear();

    // 将剩余 pending 任务标记为 failed，更新整体状态
    {
        let state = &mut instance.task_run_state;
        for status in state.statuses.values_mut() {
            if status == "pending" || status == "running" {
                *status = "failed".to_string();
            }
        }
        state.overall_status = Some("Failed".to_string());
    }

    // 遥测：用户取消，以 cancelled 结束当前运行的 Transaction（幂等，仅首次生效）
    super::telemetry::on_run_cancelled(instance_id);

    instance.controller_stopped = true;
    let evicted = instance.controller_config.as_ref().and_then(|config| {
        state
            .controller_pool
            .lock()
            .ok()?
            .remove(&(instance_id.to_string(), config.clone()))
    });
    let stop_result = tasker.post_stop().map(|_| ()).map_err(|e| e.to_string());
    drop(instances);
    drop(evicted);

    stop_result
}

#[tauri::command]
pub fn maa_stop_task(
    app: tauri::AppHandle,
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<(), String> {
    let result = stop_task_impl(&state, &instance_id);
    if result.is_ok() {
        super::utils::emit_state_changed(&app, &instance_id, "task-stopped");
        schedule_release_idle_desktop_controller(&app, &state, &instance_id);
    }
    result
}

/// 覆盖已提交任务的 Pipeline 配置（用于运行中修改尚未执行的任务选项）
/// 内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub fn override_pipeline_impl(
    state: &Arc<MaaState>,
    instance_id: &str,
    task_id: i64,
    pipeline_override: &str,
) -> Result<bool, String> {
    let instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get(instance_id).ok_or("Instance not found")?;
    let tasker = instance.tasker.as_ref().ok_or("Tasker not created")?;

    tasker
        .override_pipeline(task_id, pipeline_override)
        .map_err(|e| e.to_string())
}

/// 覆盖已提交任务的 Pipeline 配置（用于运行中修改尚未执行的任务选项）
#[tauri::command]
pub fn maa_override_pipeline(
    state: State<Arc<MaaState>>,
    instance_id: String,
    task_id: i64,
    pipeline_override: String,
) -> Result<bool, String> {
    override_pipeline_impl(&state, &instance_id, task_id, &pipeline_override)
}

/// 检查是否正在运行
#[tauri::command]
pub fn maa_is_running(state: State<Arc<MaaState>>, instance_id: String) -> Result<bool, String> {
    let instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get(&instance_id).ok_or("Instance not found")?;

    Ok(instance.tasker.as_ref().is_some_and(|t| t.running()))
}

// ============================================================================
// 控制器输入命令
// ============================================================================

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

/// 发起点击请求
#[tauri::command]
pub fn maa_post_click(
    state: State<Arc<MaaState>>,
    instance_id: String,
    x: i32,
    y: i32,
) -> Result<i64, String> {
    post_click_impl(&state, &instance_id, x, y)
}

// ============================================================================
// 截图命令
// ============================================================================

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

/// 发起截图请求
#[tauri::command]
pub fn maa_post_screencap(state: State<Arc<MaaState>>, instance_id: String) -> Result<i64, String> {
    post_screencap_impl(&state, &instance_id)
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

/// 获取缓存的截图（返回 base64 编码的 PNG 图像）
#[tauri::command]
pub async fn maa_get_cached_image(
    state: State<'_, Arc<MaaState>>,
    instance_id: String,
) -> Result<String, String> {
    let state = Arc::clone(state.inner());
    tokio::task::spawn_blocking(move || get_cached_image_impl(&state, &instance_id))
        .await
        .map_err(|e| e.to_string())?
}

/// 订阅实例的实时截图（后端统一驱动截图循环）
///
/// 多个客户端可同时订阅同一实例，后端按最快订阅者的帧率驱动唯一一份截图循环。
/// 前端通过 `maa_get_cached_image` 获取最新缓存截图，无需自行调用 `maa_post_screencap`。
///
/// 调用前提与行为变更说明：
/// - 调用方应等待实例已创建且控制器就绪（`controller.is_some()`）后再订阅；
///   实例不存在或控制器不可用时将返回错误，不再静默创建后台任务。
/// - 控制器释放/断连后旧订阅会自动清除，不会在重连后自动恢复；调用方需在重连后重新订阅。
///
/// 必须为 async command：确保在 tokio 上下文中运行，以便获取 Handle 用于 spawn 截图循环。
#[tauri::command]
pub async fn maa_screenshot_subscribe(
    state: State<'_, Arc<MaaState>>,
    instance_id: String,
    subscriber_id: String,
    interval_ms: u64,
) -> Result<(), String> {
    crate::screenshot_service::screenshot_subscribe(
        state.inner().clone(),
        instance_id,
        subscriber_id,
        interval_ms,
    )
    .map_err(|e| e.to_string())
}

/// 取消实例的实时截图订阅（幂等，不存在的实例或订阅者不报错）
#[tauri::command]
pub async fn maa_screenshot_unsubscribe(
    state: State<'_, Arc<MaaState>>,
    instance_id: String,
    subscriber_id: String,
) -> Result<(), String> {
    crate::screenshot_service::screenshot_unsubscribe(&state, &instance_id, &subscriber_id)
        .map_err(|e| e.to_string())
}

#[cfg(test)]
mod screenshot_release_tests {
    use super::*;
    use crate::commands::types::InstanceRuntime;
    use crate::screenshot_service::{ScreenshotStream, WorkerToken};
    use tokio::sync::Notify;

    fn build_rt() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .unwrap()
    }

    #[test]
    fn release_early_returns_preserve_existing_screenshot_stream() {
        let rt = build_rt();
        rt.block_on(async {
            let state = Arc::new(MaaState::default());
            let mut runtime = InstanceRuntime::default();
            runtime.start_generation = 7;
            let worker = tokio::spawn(std::future::pending::<()>());
            let abort_handle = worker.abort_handle();
            let stream = ScreenshotStream::new(WorkerToken::next(), Arc::new(Notify::new()), worker);
            runtime.screenshot_stream = Some(stream);
            state.instances.lock().unwrap().insert("inst-1".into(), runtime);

            // 1. 代数不匹配提前返回：不得误删 stream
            let outcome = release_controller_handles_from_state(&state, "inst-1", false, Some(6)).unwrap();
            assert!(matches!(outcome, DesktopReleaseOutcome::Aborted));
            assert!(state.instances.lock().unwrap()["inst-1"].screenshot_stream.is_some());
            assert!(!abort_handle.is_finished());

            // 2. 仅桌面释放但无桌面控制器配置：不得误删 stream
            let outcome = release_controller_handles_from_state(&state, "inst-1", true, Some(7)).unwrap();
            assert!(matches!(outcome, DesktopReleaseOutcome::NothingToRelease));
            assert!(state.instances.lock().unwrap()["inst-1"].screenshot_stream.is_some());
            assert!(!abort_handle.is_finished());

            // 3. controller 与 tasker 均为空（NothingToRelease）：不得误删 stream
            let outcome = release_controller_handles_from_state(&state, "inst-1", false, None).unwrap();
            assert!(matches!(outcome, DesktopReleaseOutcome::NothingToRelease));
            assert!(state.instances.lock().unwrap()["inst-1"].screenshot_stream.is_some());
            assert!(!abort_handle.is_finished());

            // 4. 销毁实例时同步使 stream 失效并中止 worker
            destroy_instance_impl(&state, "inst-1").unwrap();
            tokio::task::yield_now().await;
            assert!(abort_handle.is_finished());
        });
    }

    #[test]
    fn release_precondition_blocks_still_running_and_preserves_stream_on_early_exit() {
        // 延迟释放路径下任务仍在运行：返回 StillRunning，不得进入释放分支
        let outcome = check_controller_release_precondition(3, true, true, true, true, Some(3)).unwrap();
        assert!(matches!(outcome, Some(DesktopReleaseOutcome::StillRunning)));

        // 手动断开路径下任务仍在运行：返回 Err，不得进入释放分支
        let err = check_controller_release_precondition(3, true, true, true, false, None).unwrap_err();
        assert_eq!(err, "Task is currently running");

        // 条件全部满足（空闲且持有句柄）才允许进入实际释放分支（返回 Ok(None)）
        let proceed = check_controller_release_precondition(3, true, false, true, true, Some(3)).unwrap();
        assert!(proceed.is_none());
    }
}
