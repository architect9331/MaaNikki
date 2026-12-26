//! 主机硬件信息采集与匿名机器 ID 生成。

use std::sync::OnceLock;

use sha2::{Digest, Sha256};

/// 匿名机器 ID（计算一次后复用，同时作为 Sentry user.id）。
static MACHINE_ID: OnceLock<String> = OnceLock::new();

/// 主机硬件摘要。
pub(super) struct HardwareInfo {
    pub(super) cpu: String,
    pub(super) cpu_cores: u32,
    pub(super) memory_total_mb: u64,
    pub(super) gpu: String,
    pub(super) os: String,
}

/// 匿名机器 ID，首次调用时计算并缓存。
pub(super) fn machine_id() -> &'static str {
    MACHINE_ID.get_or_init(hashed_machine_id)
}

/// 计算稳定的匿名机器 ID：machine-uid 原值加盐后 sha256，物理机固定、重启不变。
fn hashed_machine_id() -> String {
    let raw = machine_uid::get().unwrap_or_else(|_| "unknown-machine".to_string());
    let mut hasher = Sha256::new();
    hasher.update(b"mxu-telemetry-v1:");
    hasher.update(raw.as_bytes());
    let digest = hasher.finalize();
    let mut out = String::with_capacity(digest.len() * 2);
    for byte in digest {
        out.push_str(&format!("{byte:02x}"));
    }
    out
}

/// 采集主机硬件摘要（CPU / 内存 / GPU / OS）。
pub(super) fn collect_hardware() -> &'static HardwareInfo {
    static HARDWARE: OnceLock<HardwareInfo> = OnceLock::new();
    HARDWARE.get_or_init(|| {
        let sys = sysinfo::System::new_with_specifics(
            sysinfo::RefreshKind::new()
                .with_cpu(sysinfo::CpuRefreshKind::new())
                .with_memory(sysinfo::MemoryRefreshKind::new().with_ram()),
        );

        let cpu = sys
            .cpus()
            .first()
            .map(|c| c.brand().trim().to_string())
            .unwrap_or_default();
        let cpu_cores = sys.cpus().len() as u32;
        // sysinfo 返回字节
        let memory_total_mb = sys.total_memory() / 1024 / 1024;
        let os = format!(
            "{} {}",
            sysinfo::System::name().unwrap_or_default(),
            sysinfo::System::os_version().unwrap_or_default()
        )
        .trim()
        .to_string();
        let gpu = collect_gpu();

        HardwareInfo {
            cpu,
            cpu_cores,
            memory_total_mb,
            gpu,
            os,
        }
    })
}

/// Windows：从注册表读取主显卡名称（DriverDesc）；其他平台暂不采集。
#[cfg(windows)]
fn collect_gpu() -> String {
    use winsafe::co::{KEY, REG_OPTION};
    use winsafe::{RegistryValue, HKEY};

    let path =
        r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\0000";
    let key =
        match HKEY::LOCAL_MACHINE.RegOpenKeyEx(Some(path), REG_OPTION::NoValue, KEY::QUERY_VALUE) {
            Ok(key) => key,
            Err(_) => return String::new(),
        };

    match key.RegQueryValueEx(Some("DriverDesc")) {
        Ok(RegistryValue::Sz(name)) | Ok(RegistryValue::ExpandSz(name)) => name.trim().to_string(),
        _ => String::new(),
    }
}

/// 非 Windows 平台：暂不采集 GPU。
#[cfg(not(windows))]
fn collect_gpu() -> String {
    String::new()
}
