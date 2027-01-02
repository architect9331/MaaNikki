//! 系统相关命令
//!
//! 提供权限检查、系统信息查询、全局选项设置等功能

use super::app_config::AppConfigState;
use super::types::MaaState;
use super::types::SystemInfo;
use super::types::WebView2DirInfo;
use clap::Parser;
use log::{info, warn};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::sync::OnceLock;
use std::time::Duration;
use tauri::State;
use tokio::time::sleep;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// 标记是否检测到可能缺少 VC++ 运行库
static VCREDIST_MISSING: AtomicBool = AtomicBool::new(false);

/// 设置 VC++ 运行库缺失标记 (供内部调用)
pub fn set_vcredist_missing(missing: bool) {
    VCREDIST_MISSING.store(missing, Ordering::SeqCst);
}

static CLI: OnceLock<Cli> = OnceLock::new();

#[derive(Parser)]
#[command(
    disable_help_flag = true,
    disable_version_flag = true,
    disable_help_subcommand = true,
    ignore_errors = true
)]
pub struct Cli {
    #[arg(long)]
    pub autostart: bool,
    #[arg(short = 'h', long)]
    pub help: bool,
    #[arg(short = 'i', long = "instance")]
    pub instance: Option<String>,
    #[arg(short = 'q', long = "quit-after-run")]
    pub quit_after_run: bool,
    #[arg(long = "list-instances")]
    pub list_instances: bool,
    #[arg(long = "run-report")]
    pub run_report: Option<std::path::PathBuf>,
    #[arg(long = "run-report-version", default_value_t = 1)]
    pub run_report_version: u32,
    #[arg(long = "control-file")]
    pub control_file: Option<std::path::PathBuf>,
    #[arg(long = "check-update")]
    pub check_update: bool,
    #[arg(long = "apply-update")]
    pub apply_update: bool,
    #[arg(long = "update-channel")]
    pub update_channel: Option<String>,
    #[arg(long = "update-source", default_value = "auto")]
    pub update_source: String,
}

#[cfg(windows)]
fn has_valid_std_handle(to_stderr: bool) -> bool {
    const STD_OUTPUT_HANDLE: u32 = (-11i32) as u32;
    const STD_ERROR_HANDLE: u32 = (-12i32) as u32;
    const INVALID_HANDLE_VALUE: isize = -1;
    const FILE_TYPE_UNKNOWN: u32 = 0;

    #[link(name = "kernel32")]
    extern "system" {
        fn GetStdHandle(n_std_handle: u32) -> isize;
        fn GetFileType(h_file: isize) -> u32;
    }

    let handle_id = if to_stderr {
        STD_ERROR_HANDLE
    } else {
        STD_OUTPUT_HANDLE
    };
    unsafe {
        let handle = GetStdHandle(handle_id);
        handle != 0 && handle != INVALID_HANDLE_VALUE && GetFileType(handle) != FILE_TYPE_UNKNOWN
    }
}

pub fn write_cli_stream(text: &str, to_stderr: bool) {
    // Windows GUI 子系统在被父进程重定向管道（如 stdout=PIPE）时已拥有有效标准句柄；
    // 仅在交互终端未重定向时才 AttachConsole，避免覆盖管道句柄导致外部调用收不到输出。
    #[cfg(windows)]
    let attached = if has_valid_std_handle(to_stderr) {
        false
    } else {
        winsafe::AttachConsole(winsafe::PidParent::Parent).is_ok()
    };

    use std::io::Write;
    if to_stderr {
        let _ = std::io::stderr().write_all(text.as_bytes());
        let _ = std::io::stderr().flush();
    } else {
        let _ = std::io::stdout().write_all(text.as_bytes());
        let _ = std::io::stdout().flush();
    }

    #[cfg(windows)]
    if attached {
        let _ = winsafe::FreeConsole();
    }
}

fn run_list_instances_cli() -> Result<String, String> {
    let exe_dir = super::utils::get_exe_directory()?;
    let data_dir = super::utils::get_app_data_dir()?;
    let config = super::app_config::read_config_json(&exe_dir, &data_dir)?
        .unwrap_or_else(|| serde_json::json!({ "instances": [] }));
    crate::automation_contract::list_instances_json(&config)
}

pub fn init_cli() -> &'static Cli {
    CLI.get_or_init(|| {
        let cli = Cli::parse();
        if cli.help {
            write_cli_stream(&get_cli_help_text(), false);
            std::process::exit(0);
        }
        if cli.list_instances {
            match run_list_instances_cli() {
                Ok(json) => {
                    write_cli_stream(&format!("{json}\n"), false);
                    std::process::exit(0);
                }
                Err(err) => {
                    write_cli_stream(&format!("{err}\n"), true);
                    std::process::exit(crate::automation_contract::RunOutcome::Failed.exit_code());
                }
            }
        }
        if let Err(err) =
            crate::automation_contract::parse_run_report_version(cli.run_report_version)
        {
            write_cli_stream(&format!("{err}\n"), true);
            std::process::exit(crate::automation_contract::RunOutcome::Failed.exit_code());
        }
        cli
    })
}

fn get_cli_help_text() -> String {
    let exe_name = std::env::current_exe()
        .ok()
        .and_then(|path| {
            path.file_name()
                .map(|name| name.to_string_lossy().into_owned())
        })
        .filter(|name| !name.is_empty())
        .unwrap_or_else(|| "mxu".to_string());

    format!(
        "\
MXU 命令行参数

用法:
  {exe_name} [参数]

参数:
  -h, --help
      显示本帮助并退出

  --list-instances
      向 stdout 输出已配置的实例名称 JSON 数组并退出（不启动 GUI）

  --autostart
      以开机自启动模式运行，并触发自动执行逻辑
      通常由 MXU 创建的系统自启动任务自动传入

  -i, --instance <实例名>
      指定自动执行时使用的实例名
      仅在 --autostart 模式下生效
      也支持 -i=<实例名> 与 --instance=<实例名> 写法

  -q, --quit-after-run
      当本次启动触发自动执行后，按标准退出码自动退出

  --run-report <路径>
      在 --quit-after-run（或外部停机）退出收口前，向指定路径原子写入 RunReport UTF-8 JSON
      默认输出 schema_version: 1；配合 --run-report-version 2 输出扩展统计与子任务耗时
      仅在退出收口路径落盘；自动创建父目录；跨 04:00（UTC+8）换日按结束时刻所在游戏日汇总

  --run-report-version <1|2>
      协商 --run-report 输出的 schema 版本（默认 1 以兼容旧版调用方）

  --check-update
      无界面检查更新，向 stdout 输出 UpdateCheckResult v1 JSON（成功退出 0，失败退出 1）

  --apply-update
      无界面检查、下载（强制 HTTPS 白名单与 SHA-256 校验）并应用更新，输出 UpdateApplyResult v1 JSON
      退出码：0 已最新 / 10 已安装待重启 (restart_required) / 1 失败

  --update-source <auto|github|mirrorchyan>
      无头更新检查/下载来源（默认 auto）；凭据请通过环境变量传入：
      MAANIKKI_MIRRORCHYAN_CDK / MAANIKKI_GITHUB_PAT / MAANIKKI_UPDATE_PROXY

  --update-channel <stable|beta>
      无头更新频道（省略时读取本机设置，默认 stable）

  --control-file <路径>
      启动独立的极简 127.0.0.1 动态端口控制服务（不启用或影响常规 WebUI 设置），
      端口绑定且确认目标实例后原子写入 ControlInfo v1（含 pid、webserver_port、stop_token），
      退出时仅在 PID 与令牌匹配时自动清理；仅暴露受 Host、回环与 X-Stop-Token 保护的
      POST /api/system/stop-and-quit 及只读 /api/maa/state、/api/logs（建议放在用户私有目录）

退出码:
  0    全部任务成功完成 (succeeded)
  2    主流程跑完，但含至少一个未完成子任务 (partial)
  1    实例无效/重名、配置异常、启动或预任务失败 (failed)
  10   存在待安装更新或需重启客户端 (restart_required)
  130  收到主动停止请求 (cancelled)
  （注：未识别的未知命令行参数会被忽略）

示例:
  {exe_name} --list-instances
  {exe_name} --autostart --instance \"日常任务\"
  {exe_name} --autostart -i \"日常任务\" --quit-after-run --run-report \"report.json\" --control-file \"control.json\"
"
    )
}

/// 获取宿主机架构（macOS 上优先识别真实硬件架构，避免 Rosetta 误判）
fn detect_host_arch() -> String {
    #[cfg(target_os = "macos")]
    {
        use std::ffi::CString;
        use std::ptr;

        unsafe {
            let name = CString::new("hw.optional.arm64").expect("valid sysctl name");
            let mut value: libc::c_int = 0;
            let mut size = std::mem::size_of::<libc::c_int>() as libc::size_t;

            if libc::sysctlbyname(
                name.as_ptr(),
                &mut value as *mut _ as *mut libc::c_void,
                &mut size,
                ptr::null_mut(),
                0,
            ) == 0
            {
                return if value == 1 {
                    "arm64".to_string()
                } else {
                    "x86_64".to_string()
                };
            }
        }
    }

    std::env::consts::ARCH.to_string()
}

/// 检查当前进程是否以管理员权限运行
#[tauri::command]
pub fn is_elevated() -> bool {
    #[cfg(windows)]
    {
        use winsafe::co::{TOKEN, TOKEN_INFORMATION_CLASS};
        use winsafe::{TokenInfo, HPROCESS};

        if let Ok(token_handle) = HPROCESS::GetCurrentProcess().OpenProcessToken(TOKEN::QUERY) {
            let result = token_handle.GetTokenInformation(TOKEN_INFORMATION_CLASS::Elevation);
            if let Ok(TokenInfo::Elevation(elevation)) = result {
                elevation.TokenIsElevated()
            } else {
                false
            }
        } else {
            false
        }
    }

    #[cfg(not(windows))]
    {
        // 非 Windows 平台：检查是否为 root
        unsafe { libc::geteuid() == 0 }
    }
}

/// 检查当前 Windows 工作站是否处于锁屏状态（仅 Windows 生效，其他平台恒为 false）
///
/// 原理：锁屏时输入桌面会切换到 Winlogon 安全桌面，普通用户进程无法打开该桌面，
/// `OpenInputDesktop` 返回 Err；未锁屏时可正常打开 "Default" 输入桌面。
#[tauri::command]
pub fn is_workstation_locked() -> bool {
    #[cfg(windows)]
    {
        use winsafe::co::DESKTOP_RIGHTS;
        use winsafe::HDESK;

        match HDESK::OpenInputDesktop(None, false, DESKTOP_RIGHTS::READOBJECTS) {
            Ok(_) => false,
            Err(_) => true,
        }
    }

    #[cfg(not(windows))]
    {
        false
    }
}

/// 以管理员权限重启应用
#[tauri::command]
pub fn restart_as_admin(app_handle: tauri::AppHandle) -> Result<(), String> {
    #[cfg(windows)]
    {
        use winsafe::co::{SEE_MASK, SW};
        use winsafe::{ShellExecuteEx, SHELLEXECUTEINFO};

        let exe_path = std::env::current_exe().map_err(|e| format!("获取程序路径失败: {}", e))?;

        let exe_path_str = exe_path.to_string_lossy().to_string();

        info!("restart_as_admin: restarting with admin privileges");

        let result = ShellExecuteEx(&SHELLEXECUTEINFO {
            file: &exe_path_str,
            verb: Option::from("runas"),
            show: SW::SHOWNORMAL,
            mask: SEE_MASK::NOASYNC | SEE_MASK::FLAG_NO_UI,
            ..Default::default()
        });

        // ShellExecuteEx 返回 Result：Ok 表示成功，Err 表示失败
        if let Err(e) = result {
            Err(format!("以管理员身份启动失败: 错误码 {}", e.raw()))
        } else {
            info!("restart_as_admin: new process started, exiting current");
            // 退出当前进程（走统一退出协调器清理托盘与后台资源）
            crate::app_shutdown::begin_app_shutdown(app_handle, 0);
            Ok(())
        }
    }

    #[cfg(not(windows))]
    {
        let _ = app_handle;
        Err("此功能仅在 Windows 上可用".to_string())
    }
}

/// 设置全局选项 - 保存调试图像
#[tauri::command]
pub fn maa_set_save_draw(state: State<'_, Arc<MaaState>>, enabled: bool) -> Result<bool, String> {
    super::maa_library::ensure_loaded(&state)?;
    maa_framework::set_save_draw(enabled)
        .map(|_| {
            info!("保存调试图像: {}", if enabled { "启用" } else { "禁用" });
            true
        })
        .map_err(|e| format!("设置保存调试图像失败: {}", e))
}

/// 校验 `run_and_wait` 的目标路径：仅允许位于 `cache_dir` 规范目录内且文件名严格匹配 VC++ 运行库安装包。
fn validate_vcredist_installer_path(file_path: &str, cache_dir: &Path) -> Result<PathBuf, String> {
    let trimmed = file_path.trim();
    if trimmed.is_empty() || trimmed.chars().any(|c| c.is_control()) {
        return Err("无效的安装程序路径".to_string());
    }
    let path = Path::new(trimmed);
    let sym_meta =
        std::fs::symlink_metadata(path).map_err(|e| format!("无法访问安装程序: {}", e))?;
    if sym_meta.file_type().is_symlink() || !sym_meta.is_file() {
        return Err("安装程序必须为常规文件且不允许为符号链接".to_string());
    }
    let canon = super::utils::canonical_subpath(cache_dir, path)?;
    let file_name = canon
        .file_name()
        .and_then(|n| n.to_str())
        .map(|s| s.to_ascii_lowercase())
        .ok_or_else(|| "无法识别安装程序文件名".to_string())?;
    if !matches!(
        file_name.as_str(),
        "vc_redist.x64.exe" | "vc_redist.x86.exe" | "vc_redist.arm64.exe"
    ) {
        return Err(format!("拒绝执行非白名单安装程序: {}", file_name));
    }
    Ok(canon)
}

/// 运行程序并等待其退出（仅限缓存目录内的 VC++ 运行库安装包）
#[tauri::command]
pub async fn run_and_wait(file_path: String) -> Result<i32, String> {
    info!(
        "run_and_wait: {}",
        super::redaction::redact_text(&file_path)
    );

    let cache_dir = super::utils::get_app_data_dir()?.join("cache");
    let validated_path = validate_vcredist_installer_path(&file_path, &cache_dir)?;

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        use std::process::Command;
        let status = Command::new(&validated_path)
            .creation_flags(CREATE_NO_WINDOW)
            .status()
            .map_err(|e| format!("Failed to run file: {}", e))?;

        let exit_code = status.code().unwrap_or(-1);
        info!("run_and_wait finished with exit code: {}", exit_code);
        Ok(exit_code)
    }

    #[cfg(not(windows))]
    {
        let _ = validated_path;
        Err("run_and_wait is only supported on Windows".to_string())
    }
}

/// 检查指定程序是否正在运行（通过完整路径比较，避免同名程序误判）
/// 公共工具函数，可被其他模块调用
pub fn check_process_running(program: &str) -> bool {
    use std::path::PathBuf;

    let resolved_path = PathBuf::from(program);

    // 尝试规范化路径用于精确比较
    let canonical_target = resolved_path
        .canonicalize()
        .unwrap_or_else(|_| resolved_path.clone());

    // 提取文件名用于 Windows 下的初步筛选
    #[cfg(windows)]
    let file_name = match resolved_path.file_name() {
        Some(name) => name.to_string_lossy().to_string(),
        None => {
            warn!(
                "check_process_running: cannot extract filename from '{}'",
                program
            );
            return false;
        }
    };

    #[cfg(windows)]
    {
        use winsafe::co::{PROCESS, PROCESS_NAME, TH32CS};
        use winsafe::{HPROCESS, HPROCESSLIST};

        let file_name_lower = file_name.to_lowercase();
        let target_lower = canonical_target.to_string_lossy().to_lowercase();

        let mut snapshot = match HPROCESSLIST::CreateToolhelp32Snapshot(TH32CS::SNAPPROCESS, None) {
            Ok(h) => h,
            Err(e) => {
                log::error!(
                    "check_process_running: CreateToolhelp32Snapshot failed: {}",
                    e
                );
                return false;
            }
        };
        for process_result in snapshot.iter_processes() {
            if let Ok(entry) = process_result {
                if entry.szExeFile().to_lowercase() == file_name_lower {
                    if let Ok(process) = HPROCESS::OpenProcess(
                        PROCESS::QUERY_LIMITED_INFORMATION,
                        false,
                        entry.th32ProcessID,
                    ) {
                        if let Ok(running_path) =
                            process.QueryFullProcessImageName(PROCESS_NAME::WIN32)
                        {
                            let running_canonical = PathBuf::from(&running_path)
                                .canonicalize()
                                .map(|p| p.to_string_lossy().to_lowercase())
                                .unwrap_or_else(|_| running_path.to_lowercase());

                            if running_canonical == target_lower {
                                info!(
                                    "check_process_running: '{}' -> true (matched: {})",
                                    program, running_path
                                );
                                return true;
                            }
                        }
                    }
                }
            } else {
                break;
            }
        }

        info!("check_process_running: '{}' -> false", program);
        false
    }

    #[cfg(target_os = "linux")]
    {
        // 遍历 /proc/<pid>/exe 读取真实可执行路径进行比较
        if let Ok(proc_dir) = std::fs::read_dir("/proc") {
            for entry in proc_dir.flatten() {
                let name = entry.file_name();
                let name_str = name.to_string_lossy();
                if !name_str.chars().all(|c| c.is_ascii_digit()) {
                    continue;
                }

                let exe_link = entry.path().join("exe");
                if let Ok(resolved) = std::fs::read_link(&exe_link) {
                    let canonical = resolved.canonicalize().unwrap_or(resolved);
                    if canonical == canonical_target {
                        info!(
                            "check_process_running: '{}' -> true (pid: {})",
                            program, name_str
                        );
                        return true;
                    }
                }
            }
        }

        info!("check_process_running: '{}' -> false", program);
        false
    }

    #[cfg(target_os = "macos")]
    {
        // macOS 没有 /proc，通过 libproc API 获取每个进程的可执行路径进行比较
        extern "C" {
            fn proc_listallpids(buffer: *mut i32, buffersize: i32) -> i32;
            fn proc_pidpath(pid: i32, buffer: *mut u8, buffersize: u32) -> i32;
        }

        unsafe {
            // proc_listallpids 返回填入的 PID 数量。
            // 从合理初始容量开始，若缓冲区不足则扩容重试，避免多余的探测调用。
            let mut capacity = 1024usize;
            let num_pids;
            let mut pids;
            loop {
                pids = vec![0i32; capacity];
                let buf_size = (capacity * std::mem::size_of::<i32>()) as i32;
                let actual = proc_listallpids(pids.as_mut_ptr(), buf_size);
                if actual <= 0 {
                    info!(
                        "check_process_running: '{}' -> false (list failed)",
                        program
                    );
                    return false;
                }
                if actual as usize >= capacity {
                    // 缓冲区已满，可能被截断，扩容后重试
                    capacity *= 2;
                    continue;
                }
                num_pids = actual as usize;
                break;
            }

            // PROC_PIDPATHINFO_MAXSIZE = 4096
            let mut path_buf = [0u8; 4096];

            for &pid in &pids[..num_pids] {
                if pid == 0 {
                    continue;
                }

                let ret = proc_pidpath(pid, path_buf.as_mut_ptr(), path_buf.len() as u32);
                if ret <= 0 {
                    continue;
                }

                if let Ok(path_str) = std::str::from_utf8(&path_buf[..ret as usize]) {
                    let pid_path = PathBuf::from(path_str);
                    let canonical = pid_path.canonicalize().unwrap_or(pid_path);
                    if canonical == canonical_target {
                        info!(
                            "check_process_running: '{}' -> true (pid: {})",
                            program, pid
                        );
                        return true;
                    }
                }
            }
        }

        info!("check_process_running: '{}' -> false", program);
        false
    }
}

/// Tauri 命令：检查指定程序是否正在运行
/// program: 程序的绝对路径
#[tauri::command]
pub fn is_process_running(program: String) -> bool {
    check_process_running(&program)
}

/// 根据窗口句柄获取对应进程的可执行文件路径
#[tauri::command]
pub fn get_process_path_from_hwnd(hwnd: u64) -> Result<String, String> {
    #[cfg(windows)]
    {
        use winsafe::co::{PROCESS, PROCESS_NAME};
        use winsafe::{HPROCESS, HWND};

        if hwnd == 0 {
            return Err("Invalid window handle (null)".to_string());
        }

        let hwnd = unsafe { HWND::from_ptr(hwnd as *mut _) };
        let (_, pid) = hwnd.GetWindowThreadProcessId();

        if pid == 0 {
            return Err("PID is 0".to_string());
        }

        let process = HPROCESS::OpenProcess(PROCESS::QUERY_LIMITED_INFORMATION, false, pid)
            .map_err(|e| format!("OpenProcess failed: {}", e))?;

        let path = process
            .QueryFullProcessImageName(PROCESS_NAME::WIN32)
            .map_err(|e| format!("QueryFullProcessImageName failed: {}", e))?;

        info!(
            "get_process_path_from_hwnd: hwnd={} pid={} path={}",
            hwnd, pid, path
        );
        Ok(path)
    }

    #[cfg(not(windows))]
    {
        let _ = hwnd;
        Err("This command is only available on Windows".to_string())
    }
}

/// Run pre-action (launch program and optionally wait for exit)
/// program: 程序路径
/// args: 附加参数（空格分隔）
/// cwd: 工作目录（可选，默认为程序所在目录）
/// wait_for_exit: 是否等待进程退出
#[tauri::command]
pub fn set_pre_action_stop(
    state: State<Arc<MaaState>>,
    instance_id: String,
    stop: bool,
) -> Result<(), String> {
    let mut requests = state
        .pre_action_stop_requests
        .lock()
        .map_err(|e| e.to_string())?;
    if stop {
        requests.insert(instance_id);
    } else {
        requests.remove(&instance_id);
    }
    Ok(())
}

#[tauri::command]
pub async fn run_action(
    state: State<'_, Arc<MaaState>>,
    instance_id: String,
    program: String,
    args: String,
    cwd: Option<String>,
    wait_for_exit: bool,
    use_cmd: Option<bool>,
) -> Result<i32, String> {
    let requested_use_cmd = use_cmd.unwrap_or(false);
    if requested_use_cmd {
        warn!("run_action: use_cmd=true is disabled for security; launching directly");
    }

    let trimmed_program = program.trim();
    if trimmed_program.is_empty() || trimmed_program.chars().any(|c| c.is_control()) {
        return Err("程序路径无效".to_string());
    }

    let redacted_program = super::redaction::redact_text(trimmed_program);
    let redacted_args = super::redaction::redact_text(&args);
    info!(
        "run_action: instance_id={}, program={}, args={}, wait={}",
        instance_id, redacted_program, redacted_args, wait_for_exit
    );

    // 使用 shell 语义解析参数至数组（支持引号）
    let args_vec: Vec<String> = if args.trim().is_empty() {
        vec![]
    } else {
        shell_words::split(&args).map_err(|e| format!("Failed to parse args: {}", e))?
    };

    // 严禁通过 cmd.exe /c 启动，始终直接创建目标进程
    let mut cmd = super::utils::build_launch_command(trimmed_program, &args_vec, false);

    // 设置工作目录
    if let Some(ref dir) = cwd {
        cmd.current_dir(dir);
    } else {
        // 默认使用程序所在目录作为工作目录
        if let Some(parent) = std::path::Path::new(trimmed_program).parent() {
            if parent.exists() {
                cmd.current_dir(parent);
            }
        }
    }

    if wait_for_exit {
        let mut child = cmd
            .spawn()
            .map_err(|e| format!("Failed to run action: {} - {}", redacted_program, e))?;

        loop {
            if let Some(status) = child
                .try_wait()
                .map_err(|e| format!("Failed to wait action: {} - {}", redacted_program, e))?
            {
                let exit_code = status.code().unwrap_or(-1);
                info!("run_action finished with exit code: {}", exit_code);
                return Ok(exit_code);
            }

            let stop_requested = {
                let requests = state
                    .pre_action_stop_requests
                    .lock()
                    .map_err(|e| e.to_string())?;
                requests.contains(&instance_id)
            };

            if stop_requested {
                info!("run_action wait cancelled by stop request: {}", instance_id);
                // 停止只中断等待，不强制终止前置程序；交给后台线程 wait 以避免子进程泄漏。
                std::thread::spawn(move || {
                    let _ = child.wait();
                });
                return Err("MXU_PRE_ACTION_CANCELLED".to_string());
            }

            sleep(Duration::from_millis(100)).await;
        }
    } else {
        // 不等待，启动后交给后台线程 wait 回收，避免 Unix 产生僵尸进程
        let mut child = cmd
            .spawn()
            .map_err(|e| format!("Failed to spawn action: {} - {}", redacted_program, e))?;
        std::thread::spawn(move || {
            let _ = child.wait();
        });

        info!("run_action spawned (not waiting)");
        Ok(0) // 不等待时返回 0
    }
}

#[derive(serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub struct PretaskResult {
    pub exit_code: i32,
    pub message: Option<String>,
}

fn extract_pretask_error_message(stderr_text: &str) -> Option<String> {
    stderr_text
        .lines()
        .rev()
        .map(str::trim)
        .find(|line| !line.is_empty())
        .map(|line| {
            let mut out: String = line.chars().take(400).collect();
            if line.chars().count() > 400 {
                out.push('…');
            }
            out
        })
}

/// 校验 pretask 的 program、args 与 cwd 必须与 `project_interface["pretask"]` 声明及 `base_path` 一致。
fn validate_pretask_request(
    project_interface: Option<&serde_json::Value>,
    base_path: &Path,
    program: &str,
    args: &[String],
    cwd: Option<&str>,
) -> Result<(PathBuf, PathBuf), String> {
    let canon_base =
        std::fs::canonicalize(base_path).map_err(|e| format!("无法解析应用基础目录: {}", e))?;

    if let Some(dir) = cwd.map(str::trim).filter(|s| !s.is_empty()) {
        let canon_cwd =
            std::fs::canonicalize(dir).map_err(|_| "pretask 工作目录无效".to_string())?;
        if canon_cwd != canon_base {
            return Err("pretask 工作目录必须与应用基础目录一致".to_string());
        }
    }

    let Some(pi) = project_interface else {
        return Err("interface.json 尚未加载，拒绝执行未声明的预任务".to_string());
    };
    let declared_items: Vec<&serde_json::Value> = match pi.get("pretask") {
        Some(serde_json::Value::Array(arr)) => arr.iter().collect(),
        Some(v) if v.is_object() => vec![v],
        _ => Vec::new(),
    };

    let trimmed_program = program.trim();
    let requested_exec =
        super::maa_agent::resolve_contained_exec_path(trimmed_program, &canon_base)?;

    let matched = declared_items.iter().any(|item| {
        let Some(declared_exec) = item.get("exec").and_then(|v| v.as_str()) else {
            return false;
        };
        let Ok(canon_declared) =
            super::maa_agent::resolve_contained_exec_path(declared_exec, &canon_base)
        else {
            return false;
        };
        if canon_declared != requested_exec {
            return false;
        }
        let declared_args: Vec<String> = item
            .get("args")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|v| v.as_str().map(String::from))
                    .collect()
            })
            .unwrap_or_default();
        if !args.starts_with(&declared_args) {
            return false;
        }
        if args.len() > declared_args.len() + 1 {
            return false;
        }
        if let Some(extra) = args.get(declared_args.len()) {
            // 附加参数必须是序列化后的 JSON 选项对象
            if !serde_json::from_str::<serde_json::Value>(extra)
                .map(|v| v.is_object())
                .unwrap_or(false)
            {
                return false;
            }
        }
        true
    });

    if !matched {
        return Err("拒绝执行未在 interface.json pretask 中声明的程序或参数".to_string());
    }

    Ok((requested_exec, canon_base))
}

/// 执行 PI v2.7.0 pretask（预任务）外部程序，在连接 Controller 前调用。
///
/// 与 `run_action` 不同：`args` 直接以数组形式传入，不做 shell 分词，从而完整保留
/// 由 option 序列化得到的单行紧凑 JSON 参数（含引号、花括号）。始终等待进程退出，
/// 并复用 `pre_action_stop_requests` 支持前置阶段的取消。
#[tauri::command]
pub async fn run_pretask(
    state: State<'_, Arc<MaaState>>,
    app_config: State<'_, Arc<AppConfigState>>,
    instance_id: String,
    program: String,
    args: Vec<String>,
    cwd: Option<String>,
    cancel_on_stop: Option<bool>,
) -> Result<PretaskResult, String> {
    let redacted_program = super::redaction::redact_text(&program);
    let redacted_args: Vec<String> = args
        .iter()
        .map(|a| super::redaction::redact_text(a))
        .collect();
    let redacted_cwd = cwd.as_deref().map(super::redaction::redact_text);
    info!(
        "run_pretask: instance_id={}, program={}, args={:?}, cwd={:?}",
        instance_id, redacted_program, redacted_args, redacted_cwd
    );

    let base_path = {
        let base = app_config
            .base_path
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        if !base.trim().is_empty() {
            PathBuf::from(base)
        } else {
            super::utils::get_exe_directory()?
        }
    };

    let (resolved_program_path, trusted_cwd) = {
        let pi_guard = app_config
            .project_interface
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        validate_pretask_request(
            pi_guard.as_ref(),
            &base_path,
            &program,
            &args,
            cwd.as_deref(),
        )?
    };
    let resolved_program = resolved_program_path.to_string_lossy().into_owned();

    let pretask_telemetry = super::telemetry::begin_pretask(&instance_id, &program, &args);

    let mut cmd = super::utils::build_launch_command(&resolved_program, &args, false);
    cmd.env("PYTHONIOENCODING", "utf-8");
    cmd.env("PYTHONUTF8", "1");
    #[cfg(target_os = "macos")]
    if let Ok(data_dir) = crate::commands::utils::get_app_data_dir() {
        cmd.env("MAANIKKI_DATA_DIR", &data_dir);
        cmd.env("MAANIKKI_CONFIG_DIR", data_dir.join("config"));
    }
    if let Some(guard_channel) = crate::mouse_guard::ensure_server_channel() {
        cmd.env("MAANIKKI_MOUSE_GUARD_CHANNEL", guard_channel);
    }
    cmd.stderr(std::process::Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW: hide the helper console.
    }

    // 始终使用受信任的规范基础目录作为工作目录
    cmd.current_dir(&trusted_cwd);

    struct PretaskActiveGuard {
        state: Arc<MaaState>,
        instance_id: String,
    }
    impl Drop for PretaskActiveGuard {
        fn drop(&mut self) {
            if let Ok(mut map) = self.state.active_pretasks.lock() {
                if let Some(count) = map.get_mut(&self.instance_id) {
                    *count = count.saturating_sub(1);
                    if *count == 0 {
                        map.remove(&self.instance_id);
                    }
                }
            }
        }
    }
    {
        if let Ok(mut map) = state.active_pretasks.lock() {
            *map.entry(instance_id.clone()).or_insert(0) += 1;
        }
    }
    let _pretask_guard = PretaskActiveGuard {
        state: Arc::clone(state.inner()),
        instance_id: instance_id.clone(),
    };

    let pre_stop_requested = crate::automation_contract::is_external_stop_in_progress()
        || (cancel_on_stop.unwrap_or(true)
            && state
                .pre_action_stop_requests
                .lock()
                .map(|requests| requests.contains(&instance_id))
                .unwrap_or(false));
    if pre_stop_requested {
        info!(
            "run_pretask cancelled before spawn due to stop request: {}",
            instance_id
        );
        return Err("MXU_PRE_ACTION_CANCELLED".to_string());
    }

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("Failed to run pretask: {} - {}", redacted_program, e))?;

    let stderr_reader = child.stderr.take().map(|mut pipe| {
        std::thread::spawn(move || {
            use std::io::Read;
            let mut buf = Vec::new();
            let mut chunk = [0u8; 1024];
            while let Ok(n) = pipe.read(&mut chunk) {
                if n == 0 {
                    break;
                }
                if buf.len() < 8192 {
                    let take = n.min(8192 - buf.len());
                    buf.extend_from_slice(&chunk[..take]);
                }
            }
            String::from_utf8_lossy(&buf).into_owned()
        })
    });

    loop {
        if let Some(status) = child
            .try_wait()
            .map_err(|e| format!("Failed to wait pretask: {} - {}", program, e))?
        {
            let exit_code = status.code().unwrap_or(-1);
            let stderr_text = stderr_reader
                .and_then(|handle| handle.join().ok())
                .unwrap_or_default();
            let message = if exit_code != 0 {
                extract_pretask_error_message(&stderr_text)
            } else {
                None
            };
            if exit_code != 0 {
                log::warn!(
                    "run_pretask finished with exit code {}: {:?}",
                    exit_code,
                    message
                );
                if let Some(ctx) = pretask_telemetry {
                    super::telemetry::on_pretask_failed(ctx, exit_code, message.as_deref());
                }
            } else {
                info!("run_pretask finished with exit code: {}", exit_code);
            }
            return Ok(PretaskResult { exit_code, message });
        }

        let stop_requested = {
            let requests = state
                .pre_action_stop_requests
                .lock()
                .map_err(|e| e.to_string())?;
            requests.contains(&instance_id)
        };

        if stop_requested {
            info!(
                "run_pretask wait cancelled by stop request: {}",
                instance_id
            );
            let external_stop = crate::automation_contract::is_external_stop_in_progress();
            if cancel_on_stop.unwrap_or(false) || external_stop {
                // Only stop the helper owned by this prerequisite (or on external stop-and-quit to prevent orphan helper).
                let _ = child.kill();
                let _ = child.wait();
            } else {
                std::thread::spawn(move || {
                    let _ = child.wait();
                });
            }
            return Err("MXU_PRE_ACTION_CANCELLED".to_string());
        }

        sleep(Duration::from_millis(100)).await;
    }
}

/// 重新尝试加载 MaaFramework 库
#[tauri::command]
pub async fn retry_load_maa_library(state: State<'_, Arc<MaaState>>) -> Result<String, String> {
    info!("retry_load_maa_library");
    super::maa_library::load(&state, None)
}

#[tauri::command]
pub fn get_maa_library_failure(
    state: State<'_, Arc<MaaState>>,
) -> Result<Option<super::library_diagnostics::FailureNotice>, String> {
    super::maa_library::failure_notice(&state)
}

/// 检查是否检测到 VC++ 运行库缺失（检查后自动清除标记）
#[tauri::command]
pub fn check_vcredist_missing() -> bool {
    let missing = VCREDIST_MISSING.swap(false, Ordering::SeqCst);
    if missing {
        info!("VC++ runtime missing detected, notifying frontend");
    }
    missing
}

/// 检查本次启动是否来自开机自启动（通过 --autostart 参数判断）
#[tauri::command]
pub fn is_autostart() -> bool {
    init_cli().autostart
}

/// 获取命令行 -i/--instance 参数指定的启动实例名称
#[tauri::command]
pub fn get_start_instance() -> Option<String> {
    init_cli().instance.clone()
}

/// 检查命令行是否包含 -q/--quit-after-run 参数（任务完成后关闭自身）
#[tauri::command]
pub fn has_quit_after_run_flag() -> bool {
    init_cli().quit_after_run
}

/// 自动迁移旧版注册表自启动到任务计划程序
#[cfg(windows)]
pub fn migrate_legacy_autostart() {
    if has_legacy_registry_autostart() && create_schtask_autostart(None).is_ok() {
        remove_legacy_registry_autostart();
    }
    // 兼容迁移：老版本已创建的计划任务可能缺少交互式运行或启动延迟，自动重建为新配置
    if schtask_autostart_needs_refresh() {
        if let Err(err) = create_schtask_autostart(None) {
            warn!("重建自启动计划任务失败: {}", err);
        }
    }
}

/// 严格校验计划任务后缀（仅允许 `^[A-Za-z0-9_-]{1,64}$`），防止任务名注入或路径穿越。
fn validate_autostart_task_name(suffix: Option<&str>) -> Result<String, String> {
    match suffix {
        None => Ok("MXU".to_string()),
        Some(raw) => {
            if raw.is_empty() || raw.len() > 64 {
                return Err("自启动任务后缀长度必须为 1-64 个字符".to_string());
            }
            if !raw
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
            {
                return Err("自启动任务后缀仅允许字母、数字、下划线和连字符".to_string());
            }
            Ok(format!("MXU-{}", raw))
        }
    }
}

/// 判断可执行文件是否位于受系统 ACL 保护的安装目录（如 `Program Files`），
/// 用于避免便携式用户可写目录创建 `/rl highest` 计划任务导致本地静默提权（LPE）。
fn is_path_under_protected_dirs(exe_path: &Path, protected_roots: &[PathBuf]) -> bool {
    let normalized_exe = super::utils::normalize_path(&exe_path.to_string_lossy());
    let exe_lower = normalized_exe.to_string_lossy().to_ascii_lowercase();
    let canon_exe = std::fs::canonicalize(exe_path).ok();

    for root in protected_roots {
        if root.as_os_str().is_empty() {
            continue;
        }
        if let (Some(c_exe), Ok(c_root)) = (&canon_exe, std::fs::canonicalize(root)) {
            if c_exe.starts_with(&c_root) {
                return true;
            }
        }
        let norm_root = super::utils::normalize_path(&root.to_string_lossy());
        let mut root_lower = norm_root.to_string_lossy().to_ascii_lowercase();
        if !root_lower.ends_with('\\') && !root_lower.ends_with('/') {
            root_lower.push(std::path::MAIN_SEPARATOR);
        }
        if exe_lower.starts_with(&root_lower) {
            return true;
        }
    }
    false
}

#[cfg(windows)]
fn is_protected_install_dir(exe_path: &Path) -> bool {
    let mut roots = Vec::new();
    for var in ["PROGRAMFILES", "PROGRAMFILES(X86)", "ProgramW6432"] {
        if let Some(val) = std::env::var_os(var) {
            if !val.is_empty() {
                roots.push(PathBuf::from(val));
            }
        }
    }
    is_path_under_protected_dirs(exe_path, &roots)
}

#[cfg(windows)]
fn create_schtask_autostart(suffix: Option<String>) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    let exe_path = std::env::current_exe().map_err(|e| format!("获取程序路径失败: {}", e))?;
    let exe = exe_path.to_string_lossy();
    let task_name = validate_autostart_task_name(suffix.as_deref())?;
    let run_level = if is_protected_install_dir(&exe_path) {
        "highest"
    } else {
        info!(
            "create_schtask_autostart: executable resides in a portable/user-writable directory; using /rl limited instead of /rl highest to prevent local privilege escalation"
        );
        "limited"
    };
    let output = std::process::Command::new("schtasks")
        .args([
            "/create",
            "/tn",
            &task_name,
            "/tr",
            &format!("\"{}\" --autostart", exe),
            "/sc",
            "onlogon",
            // 登录后延迟 30 秒再启动，降低桌面会话尚未完全就绪时的白屏/卡死概率
            "/delay",
            "0000:30",
            // 强制交互式运行，确保进程绑定到用户桌面会话，避免登录早期会话未就绪导致 WebView 白屏
            "/it",
            "/rl",
            run_level,
            "/f",
        ])
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .map_err(|e| format!("执行 schtasks 失败: {}", e))?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        return Err(format!("创建计划任务失败: {}", stderr));
    }
    Ok(())
}

/// 判断现有 MXU 自启动计划任务是否需要刷新参数
#[cfg(windows)]
fn schtask_autostart_needs_refresh() -> bool {
    use regex::Regex;

    use std::os::windows::process::CommandExt;
    let output = match std::process::Command::new("schtasks")
        .args(["/query", "/tn", "MXU", "/xml"])
        .creation_flags(CREATE_NO_WINDOW)
        .output()
    {
        Ok(o) if o.status.success() => o,
        _ => return false, // 不存在任务或查询失败，不做迁移
    };

    let xml = String::from_utf8_lossy(&output.stdout);
    let tag_equals = |tag: &str, expected: &str| -> bool {
        let pattern = format!(
            r"(?is)<\s*{}\s*>\s*{}\s*<\s*/\s*{}\s*>",
            regex::escape(tag),
            regex::escape(expected),
            regex::escape(tag)
        );
        Regex::new(&pattern)
            .map(|re| re.is_match(&xml))
            .unwrap_or(false)
    };

    // 尊重用户手动禁用：禁用状态下不自动重建
    let enabled = tag_equals("Enabled", "true");
    if !enabled {
        return false;
    }

    let has_interactive = tag_equals("LogonType", "InteractiveToken");
    let has_delay_30s = tag_equals("Delay", "PT30S");
    !(has_interactive && has_delay_30s)
}

/// 清理旧版注册表自启动条目（tauri-plugin-autostart 遗留）
#[cfg(windows)]
fn remove_legacy_registry_autostart() {
    use winsafe::co::{KEY, REG_OPTION};
    use winsafe::HKEY;

    let key_result = HKEY::CURRENT_USER.RegOpenKeyEx(
        Some(r"Software\Microsoft\Windows\CurrentVersion\Run"),
        REG_OPTION::NoValue,
        KEY::SET_VALUE | KEY::QUERY_VALUE,
    );

    if let Ok(key) = key_result {
        for name in &["mxu", "MXU"] {
            let _ = key.RegDeleteValue(Some(name));
        }
    }
}

/// 检查旧版注册表中是否存在自启动条目
#[cfg(windows)]
fn has_legacy_registry_autostart() -> bool {
    use winsafe::co::{KEY, REG_OPTION};
    use winsafe::HKEY;

    let key_result = HKEY::CURRENT_USER.RegOpenKeyEx(
        Some(r"Software\Microsoft\Windows\CurrentVersion\Run"),
        REG_OPTION::NoValue,
        KEY::QUERY_VALUE,
    );
    if let Ok(key) = key_result {
        ["mxu", "MXU"]
            .iter()
            .any(|name| key.RegQueryValueEx(Some(name)).is_ok())
    } else {
        false
    }
}

/// 通过 Windows 任务计划程序启用开机自启动
#[tauri::command]
pub fn autostart_enable(suffix: Option<String>) -> Result<(), String> {
    let _ = validate_autostart_task_name(suffix.as_deref())?;
    #[cfg(windows)]
    {
        create_schtask_autostart(suffix)?;
        remove_legacy_registry_autostart();
        Ok(())
    }
    #[cfg(not(windows))]
    {
        Err("此功能仅在 Windows 上可用".to_string())
    }
}

/// 通过 Windows 任务计划程序禁用开机自启动
#[tauri::command]
pub fn autostart_disable(suffix: Option<String>) -> Result<(), String> {
    let task_name = validate_autostart_task_name(suffix.as_deref())?;
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let _ = std::process::Command::new("schtasks")
            .args(["/delete", "/tn", &task_name, "/f"])
            .creation_flags(CREATE_NO_WINDOW)
            .output()
            .map_err(|e| format!("执行 schtasks 失败: {}", e))?;
        // 清理旧版注册表条目
        remove_legacy_registry_autostart();
        Ok(())
    }
    #[cfg(not(windows))]
    {
        let _ = task_name;
        Err("此功能仅在 Windows 上可用".to_string())
    }
}

/// 查询是否存在自启动（任务计划程序或旧版注册表）
#[tauri::command]
pub fn autostart_is_enabled(suffix: Option<String>) -> bool {
    let Ok(task_name) = validate_autostart_task_name(suffix.as_deref()) else {
        return false;
    };
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let schtask = std::process::Command::new("schtasks")
            .args(["/query", "/tn", &task_name])
            .creation_flags(CREATE_NO_WINDOW)
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false);
        schtask || has_legacy_registry_autostart()
    }
    #[cfg(not(windows))]
    {
        let _ = task_name;
        false
    }
}

/// 获取系统架构
#[tauri::command]
pub fn get_arch() -> String {
    detect_host_arch()
}

/// 获取操作系统类型
#[tauri::command]
pub fn get_os() -> String {
    std::env::consts::OS.to_string()
}

/// 获取系统信息
#[tauri::command]
pub fn get_system_info() -> SystemInfo {
    // 获取操作系统名称
    let os = std::env::consts::OS.to_string();

    // 获取操作系统版本
    let info = os_info::get();
    let os_version = format!("{} {}", info.os_type(), info.version());

    // 获取系统架构
    let arch = detect_host_arch();

    // 获取 Tauri 框架版本（来自 Tauri 常量）
    let tauri_version = tauri::VERSION.to_string();

    SystemInfo {
        os,
        os_version,
        arch,
        tauri_version,
    }
}

/// 获取 Web 服务器实际监听端口
///
/// 若服务器尚未完成绑定，最多等待 5 秒后返回（0 表示超时未启动或用户手动禁用）。
#[tauri::command]
pub async fn get_web_server_port() -> u16 {
    if !crate::web_server::is_web_server_enabled() {
        return 0;
    }
    let port = crate::web_server::get_actual_port();
    if port != 0 {
        return port;
    }
    for _ in 0..50 {
        tokio::time::sleep(Duration::from_millis(100)).await;
        let port = crate::web_server::get_actual_port();
        if port != 0 {
            return port;
        }
    }
    0
}

/// 获取 Web 服务器会话鉴权令牌（仅限主桌面窗口调用，防止登录子窗口或 WebView 越权读取）
#[tauri::command]
pub fn get_web_server_token(window: tauri::WebviewWindow) -> Result<String, String> {
    if window.label() != "main" {
        return Err("仅主窗口可获取 Web 服务鉴权令牌".to_string());
    }
    Ok(crate::web_server::get_session_token())
}

/// 获取本机局域网 IP（用于 Web UI 显示可访问的地址）
#[tauri::command]
pub fn get_local_lan_ip() -> Option<String> {
    crate::web_server::get_local_ip().map(|s| s.to_string())
}

/// 获取当前使用的 WebView2 目录
#[tauri::command]
pub fn get_webview2_dir() -> WebView2DirInfo {
    if let Ok(folder) = std::env::var("WEBVIEW2_BROWSER_EXECUTABLE_FOLDER") {
        WebView2DirInfo {
            path: folder,
            system: false,
        }
    } else {
        // 没有设置自定义目录，使用系统 WebView2
        WebView2DirInfo {
            path: String::new(),
            system: true,
        }
    }
}

/// 运行结束后推送结果。地址通常含用户的推送密钥，不写入日志和错误信息。
#[tauri::command]
pub async fn send_run_webhook(url: String) -> Result<(), String> {
    if crate::automation_contract::is_external_stop_in_progress() {
        return Ok(());
    }
    let validated_url = super::utils::is_safe_webhook_url(&url)?;
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(15))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|error| error.without_url().to_string())?;
    let response = client
        .get(validated_url)
        .send()
        .await
        .map_err(|error| error.without_url().to_string())?;
    if !response.status().is_success() {
        return Err(format!("推送服务返回 {}", response.status().as_u16()));
    }
    Ok(())
}

#[cfg(test)]
mod security_tests {
    use super::*;

    #[test]
    fn autostart_suffix_validation() {
        assert_eq!(validate_autostart_task_name(None).unwrap(), "MXU");
        assert_eq!(
            validate_autostart_task_name(Some("MaaNikki_01-beta")).unwrap(),
            "MXU-MaaNikki_01-beta"
        );
        for bad in [
            "",
            "../evil",
            "a\\b",
            "a/b",
            "name with space",
            "name\"quote",
            &"a".repeat(65),
        ] {
            assert!(
                validate_autostart_task_name(Some(bad)).is_err(),
                "expected invalid suffix to fail: {bad}"
            );
        }
    }

    #[test]
    fn vcredist_installer_validation() {
        let base = std::env::temp_dir().join(format!("mxu-vcredist-test-{}", std::process::id()));
        let cache = base.join("cache");
        std::fs::create_dir_all(&cache).unwrap();

        let good = cache.join("vc_redist.x64.exe");
        let bad_name = cache.join("calc.exe");
        let outside = base.join("vc_redist.x64.exe");
        std::fs::write(&good, b"MZ").unwrap();
        std::fs::write(&bad_name, b"MZ").unwrap();
        std::fs::write(&outside, b"MZ").unwrap();

        assert!(validate_vcredist_installer_path(&good.to_string_lossy(), &cache).is_ok());
        assert!(validate_vcredist_installer_path(&bad_name.to_string_lossy(), &cache).is_err());
        assert!(validate_vcredist_installer_path(&outside.to_string_lossy(), &cache).is_err());

        std::fs::remove_dir_all(&base).ok();
    }

    #[test]
    fn protected_install_dir_distinguishes_portable_and_program_files() {
        let protected = vec![
            PathBuf::from(r"C:\Program Files"),
            PathBuf::from(r"C:\Program Files (x86)"),
        ];
        assert!(is_path_under_protected_dirs(
            Path::new(r"C:\Program Files\MaaNikki\MaaNikki.exe"),
            &protected
        ));
        assert!(!is_path_under_protected_dirs(
            Path::new(r"D:\Portable\MaaNikki\MaaNikki.exe"),
            &protected
        ));
    }

    #[test]
    fn pretask_request_validation_enforces_declared_exec_and_args() {
        let base = std::env::temp_dir().join(format!("mxu-pretask-test-{}", std::process::id()));
        std::fs::create_dir_all(base.join("python")).unwrap();
        let py = base.join("python").join("python.exe");
        std::fs::write(&py, b"").unwrap();
        let pi = serde_json::json!({
            "pretask": [{
                "name": "start_game",
                "exec": "./python/python.exe",
                "args": ["./agent/start_game.py"]
            }]
        });

        assert!(validate_pretask_request(
            Some(&pi),
            &base,
            "./python/python.exe",
            &[
                "./agent/start_game.py".to_string(),
                r#"{"mode":"Launcher"}"#.to_string()
            ],
            Some(&base.to_string_lossy()),
        )
        .is_ok());

        // Reject arbitrary python -c invocation
        assert!(validate_pretask_request(
            Some(&pi),
            &base,
            "./python/python.exe",
            &["-c".to_string(), "import os".to_string()],
            Some(&base.to_string_lossy()),
        )
        .is_err());

        // Reject undeclared executable
        assert!(validate_pretask_request(
            Some(&pi),
            &base,
            "cmd.exe",
            &["/c".to_string(), "calc".to_string()],
            None,
        )
        .is_err());

        std::fs::remove_dir_all(&base).ok();
    }
}

#[cfg(test)]
mod cli_tests {
    use super::*;

    #[test]
    fn cli_parses_list_instances_and_autostart_forms() {
        let list_cli = Cli::try_parse_from(["MaaNikki.exe", "--list-instances"]).unwrap();
        assert!(list_cli.list_instances);
        assert!(!list_cli.autostart);

        let spaced = Cli::try_parse_from([
            "MaaNikki.exe",
            "--autostart",
            "--instance",
            "全套日常",
            "--quit-after-run",
            "--control-file",
            r"D:\tmp\control.json",
            "--run-report",
            r"D:\tmp\report.json",
        ])
        .unwrap();
        assert!(spaced.autostart);
        assert_eq!(spaced.instance.as_deref(), Some("全套日常"));
        assert!(spaced.quit_after_run);
        assert_eq!(
            spaced.control_file.as_deref(),
            Some(std::path::Path::new(r"D:\tmp\control.json"))
        );
        assert_eq!(
            spaced.run_report.as_deref(),
            Some(std::path::Path::new(r"D:\tmp\report.json"))
        );

        let equals = Cli::try_parse_from([
            "MaaNikki.exe",
            "--autostart",
            "--instance=全套 日常",
            "-q",
            r"--control-file=D:\自动 代理\control.json",
            r"--run-report=D:\自动 代理\report.json",
            "--run-report-version=2",
        ])
        .unwrap();
        assert!(equals.autostart);
        assert_eq!(equals.instance.as_deref(), Some("全套 日常"));
        assert!(equals.quit_after_run);
        assert_eq!(equals.run_report_version, 2);
        assert_eq!(
            equals.control_file.as_deref(),
            Some(std::path::Path::new(r"D:\自动 代理\control.json"))
        );
        assert_eq!(
            equals.run_report.as_deref(),
            Some(std::path::Path::new(r"D:\自动 代理\report.json"))
        );

        let update_cli = Cli::try_parse_from([
            "MaaNikki.exe",
            "--check-update",
            "--update-source",
            "github",
            "--update-channel",
            "beta",
        ])
        .unwrap();
        assert!(update_cli.check_update);
        assert!(!update_cli.apply_update);
        assert_eq!(update_cli.update_source, "github");
        assert_eq!(update_cli.update_channel.as_deref(), Some("beta"));
    }
}
