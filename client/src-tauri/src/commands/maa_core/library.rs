//! MaaFramework 动态库初始化、版本兼容性检查与平台权限校验。

use log::{debug, info, warn};

#[cfg(target_os = "macos")]
use maa_framework::toolkit::MacOSPermission;
use maa_framework::toolkit::Toolkit;

use crate::commands::maa_library;
use crate::commands::types::{MaaState, VersionCheckResult};
use crate::commands::utils::{get_app_data_dir, get_exe_directory, get_maafw_dir, normalize_path};

/// MaaFramework 最小支持版本
const MIN_MAAFW_VERSION: &str = "5.12.1";

/// Linux 控制器所需的最小 MaaFramework 版本（libei 输入 / gamescope 发现 / Portal 辅助）
#[cfg(target_os = "linux")]
const MIN_LINUX_MAAFW_VERSION: &str = "5.13.0-beta.3";

#[cfg(any(target_os = "macos", test))]
const MIN_MACOS_MAAFW_VERSION: &str = "5.10.0-beta.1";

#[cfg(any(target_os = "macos", test))]
const MIN_MACOS_VERSION_MAJOR: u64 = 14;

#[cfg(any(target_os = "macos", test))]
pub(super) fn macos_window_id(handle: u64) -> Result<u32, String> {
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
pub(super) fn catch_macos_maafw_ffi<T>(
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
pub(super) fn ensure_linux_maafw_version() -> Result<(), String> {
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
pub(super) fn ensure_linux_maafw_version() -> Result<(), String> {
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
pub(super) fn ensure_macos_requirements(require_accessibility: bool) -> Result<(), String> {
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

/// 校验资源路径经规范化后必须位于应用 exe 目录或应用数据目录之内。
pub(super) fn validate_resource_path(raw_path: &str) -> Result<std::path::PathBuf, String> {
    let trimmed = raw_path.trim();
    if trimmed.is_empty() || trimmed.chars().any(|c| c.is_control()) {
        return Err("无效的资源路径".to_string());
    }

    let exe_dir = get_exe_directory()?;
    let data_dir = get_app_data_dir()?;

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

/// 初始化 MaaFramework：始终严格从应用 `maafw` 目录加载，拒绝指向外部目录的 `lib_dir`。
pub(super) fn init_impl(state: &MaaState, lib_dir: Option<String>) -> Result<String, String> {
    info!("maa_init called");

    let trusted_maafw_dir = get_maafw_dir()?;
    if let Some(dir) = lib_dir.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        let candidate = std::path::Path::new(dir);
        let allowed = match (
            std::fs::canonicalize(&trusted_maafw_dir),
            std::fs::canonicalize(candidate),
        ) {
            (Ok(canon_root), Ok(canon_dir)) => canon_dir.starts_with(&canon_root),
            _ => normalize_path(dir)
                .starts_with(normalize_path(&trusted_maafw_dir.to_string_lossy())),
        };
        if !allowed {
            warn!("maa_init: rejected untrusted lib_dir outside maafw directory");
            return Err("lib_dir 超出应用 maafw 目录，已拒绝加载".to_string());
        }
    }

    // 始终从受信任的 get_maafw_dir() 加载
    let version = maa_library::load(state, None)?;

    // 初始化 Toolkit 配置，user_path 指向应用数据目录
    let data_dir = get_app_data_dir().unwrap_or_else(|_| std::path::PathBuf::from("."));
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
pub(super) fn set_resource_dir_impl(state: &MaaState, resource_dir: String) -> Result<(), String> {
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
pub(super) fn get_version_impl(state: &MaaState) -> Result<String, String> {
    maa_library::version(state)
}

/// 检查 MaaFramework 版本是否满足最小要求
pub(super) fn check_version_impl(state: &MaaState) -> Result<VersionCheckResult, String> {
    debug!("maa_check_version called");

    let current_str = maa_library::version(state)?;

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
