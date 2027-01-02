// Prevents additional console window on Windows in release, DO NOT REMOVE!!
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

#[cfg(target_os = "windows")]
mod webview2;

#[cfg(target_os = "windows")]
fn quote_windows_argument(argument: &str) -> String {
    let mut encoded = String::from("\"");
    let mut backslashes = 0;
    for character in argument.chars() {
        if character == '\\' {
            backslashes += 1;
            continue;
        }
        let escaped = if character == '"' {
            backslashes * 2 + 1
        } else {
            backslashes
        };
        encoded.extend(std::iter::repeat_n('\\', escaped));
        encoded.push(character);
        backslashes = 0;
    }
    encoded.extend(std::iter::repeat_n('\\', backslashes * 2));
    encoded.push('"');
    encoded
}

#[cfg(target_os = "windows")]
fn elevation_parameters(cli: &mxu_lib::commands::system::Cli) -> Option<String> {
    let mut arguments = Vec::new();
    if cli.autostart {
        arguments.push("--autostart".to_string());
    }
    if let Some(instance) = &cli.instance {
        arguments.push(quote_windows_argument(&format!("--instance={instance}")));
    }
    if cli.quit_after_run {
        arguments.push("--quit-after-run".to_string());
    }
    if let Some(run_report) = &cli.run_report {
        arguments.push(quote_windows_argument(&format!(
            "--run-report={}",
            run_report.to_string_lossy()
        )));
    }
    if cli.run_report_version != 1 {
        arguments.push(format!("--run-report-version={}", cli.run_report_version));
    }
    if let Some(control_file) = &cli.control_file {
        arguments.push(quote_windows_argument(&format!(
            "--control-file={}",
            control_file.to_string_lossy()
        )));
    }
    (!arguments.is_empty()).then(|| arguments.join(" "))
}

fn main() {
    #[cfg(target_os = "windows")]
    if let Some(code) = mxu_lib::mouse_guard::maybe_run_cli() {
        std::process::exit(code);
    }

    let _cli = mxu_lib::commands::system::init_cli();

    #[cfg(target_os = "windows")]
    {
        // 设置 WebView2 数据目录为程序所在目录下的 webview_data 文件夹
        // 这样可以避免用户名包含特殊字符（如中文）导致 WebView2 无法创建数据目录的问题
        if let Ok(exe_path) = std::env::current_exe() {
            if let Some(exe_dir) = exe_path.parent() {
                let webview_data_dir = exe_dir.join("cache").join("webview_data");
                // 确保目录存在
                let _ = std::fs::create_dir_all(&webview_data_dir);
                std::env::set_var("WEBVIEW2_USER_DATA_FOLDER", &webview_data_dir);

                // 检测已缓存的 WebView2 固定版本运行时
                // 验证目录包含关键文件以确保运行时完整可用
                if let Ok(webview2_runtime_dir) = webview2::get_webview2_runtime_dir() {
                    if webview2_runtime_dir.is_dir()
                        && webview2_runtime_dir.join("msedgewebview2.exe").exists()
                    {
                        std::env::set_var(
                            "WEBVIEW2_BROWSER_EXECUTABLE_FOLDER",
                            &webview2_runtime_dir,
                        );
                    }
                }
            }
        }

        // 已有本地运行时时跳过检测，否则检测系统安装或自动下载
        if std::env::var_os("WEBVIEW2_BROWSER_EXECUTABLE_FOLDER").is_none()
            && !webview2::ensure_webview2()
        {
            std::process::exit(1);
        }

        // 启动时自动请求管理员权限：如果当前不是管理员，则自提权重启并退出当前进程
        // 说明：用户在 UAC 对话框中取消时，ShellExecuteEx 会返回 Err，此时继续以普通权限启动。
        // 调试模式下不请求管理员权限，方便开发调试
        if !cfg!(debug_assertions) && !mxu_lib::commands::system::is_elevated() {
            let exe_path = match std::env::current_exe() {
                Ok(p) => p,
                Err(_) => {
                    // 获取路径失败就按普通权限继续
                    mxu_lib::run();
                    return;
                }
            };

            use winsafe::co::{SEE_MASK, SW};
            use winsafe::{ShellExecuteEx, SHELLEXECUTEINFO};

            let parameters = elevation_parameters(_cli);
            let result = ShellExecuteEx(&SHELLEXECUTEINFO {
                file: &exe_path.to_string_lossy(),
                verb: Option::from("runas"),
                parameters: parameters.as_deref(),
                show: SW::SHOWNORMAL,
                mask: SEE_MASK::NOASYNC | SEE_MASK::FLAG_NO_UI,
                ..Default::default()
            });

            if result.is_ok() {
                // 新的管理员进程已启动，退出当前普通权限进程
                std::process::exit(0);
            }
        }
    }

    mxu_lib::run()
}

#[cfg(all(test, target_os = "windows"))]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn elevation_parameters_quotes_run_report_with_spaces_and_unicode() {
        let cli = mxu_lib::commands::system::Cli {
            autostart: true,
            help: false,
            instance: Some("全套 日常".to_string()),
            quit_after_run: true,
            list_instances: false,
            run_report: Some(PathBuf::from(r"D:\自动 代理\报告\run.json")),
            run_report_version: 2,
            control_file: Some(PathBuf::from(r"D:\自动 代理\控制\control.json")),
        };
        let params = elevation_parameters(&cli).unwrap();
        assert_eq!(
            params,
            r#"--autostart "--instance=全套 日常" --quit-after-run "--run-report=D:\自动 代理\报告\run.json" --run-report-version=2 "--control-file=D:\自动 代理\控制\control.json""#
        );
    }
}
