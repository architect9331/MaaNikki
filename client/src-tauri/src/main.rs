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

const MIRRORCHYAN_API_BASES: [&str; 2] = [
    "https://mirrorchyan.com/api/resources",
    "https://mirrorchyan.net/api/resources",
];

fn env_non_empty(key: &str) -> Option<String> {
    std::env::var(key)
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
}

fn parse_github_owner_repo(github_url: &str) -> Option<(String, String)> {
    let (_, rest) = github_url.split_once("github.com/")?;
    let mut parts = rest.trim_end_matches(".git").split('/');
    let owner = parts.next()?.trim();
    let repo = parts.next()?.trim();
    if owner.is_empty() || repo.is_empty() {
        return None;
    }
    Some((owner.to_string(), repo.to_string()))
}

fn normalize_os_for_update() -> &'static str {
    match std::env::consts::OS {
        "windows" => "windows",
        "macos" => "darwin",
        other => other,
    }
}

fn normalize_arch_for_update() -> &'static str {
    match std::env::consts::ARCH {
        "x86_64" => "amd64",
        "aarch64" => "arm64",
        other => other,
    }
}

fn resolve_update_channel(
    cli: &mxu_lib::commands::system::Cli,
    config: Option<&serde_json::Value>,
) -> Result<mxu_lib::automation_contract::UpdateChannel, String> {
    if let Some(raw) = cli.update_channel.as_deref() {
        return mxu_lib::automation_contract::UpdateChannel::parse(raw);
    }
    let configured = config
        .and_then(|c| c.get("settings"))
        .and_then(|s| s.get("mirrorChyanSettings"))
        .and_then(|m| m.get("channel"))
        .and_then(serde_json::Value::as_str);
    match configured {
        Some(raw) => mxu_lib::automation_contract::UpdateChannel::parse(raw),
        None => Ok(mxu_lib::automation_contract::UpdateChannel::Stable),
    }
}

async fn check_github_headless(
    github_url: &str,
    current_version: &str,
    channel: mxu_lib::automation_contract::UpdateChannel,
    github_pat: Option<String>,
    proxy_url: Option<String>,
    target_version: Option<&str>,
) -> Result<mxu_lib::automation_contract::UpdateCheckResult, String> {
    use mxu_lib::automation_contract::{
        select_github_release_update, ReleaseAssetCandidate, ReleaseCandidate,
    };
    let (owner, repo) = parse_github_owner_repo(github_url)
        .ok_or_else(|| format!("无法解析 GitHub 仓库地址: {github_url}"))?;
    let releases = mxu_lib::commands::download::get_github_releases(
        owner,
        repo,
        github_pat,
        proxy_url,
    )
    .await?;
    let candidates: Vec<ReleaseCandidate> = releases
        .into_iter()
        .map(|release| ReleaseCandidate {
            tag_name: release.tag_name,
            body: release.body.unwrap_or_default(),
            prerelease: release.prerelease,
            draft: release.draft,
            assets: release
                .assets
                .into_iter()
                .map(|asset| ReleaseAssetCandidate {
                    name: asset.name,
                    download_url: asset.browser_download_url,
                    size: asset.size,
                    sha256: asset.digest,
                })
                .collect(),
        })
        .collect();
    select_github_release_update(
        &candidates,
        current_version,
        channel,
        normalize_os_for_update(),
        normalize_arch_for_update(),
        target_version,
    )
    .ok_or_else(|| "GitHub 未找到适合当前系统与架构的可安装更新包".to_string())
}

async fn check_mirrorchyan_headless(
    resource_id: &str,
    current_version: &str,
    channel: mxu_lib::automation_contract::UpdateChannel,
    cdk: Option<&str>,
    proxy_url: Option<&str>,
) -> Result<mxu_lib::automation_contract::UpdateCheckResult, String> {
    let mut last_err = String::from("MirrorChyan 所有线路均不可用");
    for base in MIRRORCHYAN_API_BASES {
        let url = mxu_lib::automation_contract::build_mirrorchyan_check_url(
            base,
            resource_id,
            current_version,
            channel,
            normalize_os_for_update(),
            normalize_arch_for_update(),
            cdk,
        );
        match mxu_lib::commands::download::fetch_mirrorchyan_json(&url, proxy_url).await {
            Ok(payload) => {
                match mxu_lib::automation_contract::parse_mirrorchyan_response(
                    &payload,
                    current_version,
                    channel,
                ) {
                    Ok(result) if result.error_code.is_none() => return Ok(result),
                    Ok(result) => {
                        last_err = format!(
                            "MirrorChyan 返回错误 code={:?}: {}",
                            result.error_code,
                            result.error_message.clone().unwrap_or_default()
                        );
                    }
                    Err(err) => last_err = err,
                }
            }
            Err(err) => last_err = err,
        }
    }
    Err(last_err)
}

async fn resolve_update_check(
    interface_json: &serde_json::Value,
    source: mxu_lib::automation_contract::UpdateSource,
    channel: mxu_lib::automation_contract::UpdateChannel,
    cdk: Option<String>,
    github_pat: Option<String>,
    proxy_url: Option<String>,
) -> Result<mxu_lib::automation_contract::UpdateCheckResult, String> {
    use mxu_lib::automation_contract::{is_debug_version, UpdateSource};
    let current_version = interface_json
        .get("version")
        .and_then(serde_json::Value::as_str)
        .filter(|v| !v.trim().is_empty())
        .ok_or_else(|| "interface.json 缺少有效的 version 字段".to_string())?;
    if is_debug_version(current_version) {
        return Err(format!("当前版本 {current_version} 为非正式调试版本，不支持自动更新"));
    }
    let rid = interface_json
        .get("mirrorchyan_rid")
        .and_then(serde_json::Value::as_str)
        .map(str::trim)
        .filter(|v| !v.is_empty());
    let github_url = interface_json
        .get("github")
        .and_then(serde_json::Value::as_str)
        .map(str::trim)
        .filter(|v| !v.is_empty());

    match source {
        UpdateSource::Github => {
            let repo_url = github_url
                .ok_or_else(|| "interface.json 缺少 github 仓库配置".to_string())?;
            check_github_headless(repo_url, current_version, channel, github_pat, proxy_url, None)
                .await
        }
        UpdateSource::Mirrorchyan => {
            let resource_id = rid
                .ok_or_else(|| "interface.json 缺少 mirrorchyan_rid 配置".to_string())?;
            check_mirrorchyan_headless(
                resource_id,
                current_version,
                channel,
                cdk.as_deref(),
                proxy_url.as_deref(),
            )
            .await
        }
        UpdateSource::Auto => {
            if let Some(resource_id) = rid {
                if let Ok(result) = check_mirrorchyan_headless(
                    resource_id,
                    current_version,
                    channel,
                    cdk.as_deref(),
                    proxy_url.as_deref(),
                )
                .await
                {
                    if !result.has_update || result.download_url.is_some() {
                        return Ok(result);
                    }
                    if let Some(repo_url) = github_url {
                        return check_github_headless(
                            repo_url,
                            current_version,
                            channel,
                            github_pat,
                            proxy_url,
                            Some(&result.latest_version),
                        )
                        .await;
                    }
                    return Ok(result);
                }
            }
            let repo_url = github_url
                .ok_or_else(|| "interface.json 未配置可用的更新源".to_string())?;
            check_github_headless(repo_url, current_version, channel, github_pat, proxy_url, None)
                .await
        }
    }
}

fn sanitize_archive_filename(raw: &str) -> String {
    let cleaned: String = raw
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '-' | '_') {
                ch
            } else {
                '_'
            }
        })
        .collect();
    if cleaned.is_empty() || cleaned == "." || cleaned == ".." {
        "cli_update_package.zip".to_string()
    } else {
        cleaned
    }
}

fn install_downloaded_update(
    archive_path: &std::path::Path,
    extract_dir: &std::path::Path,
    target_dir: &std::path::Path,
    target_version: &str,
    expected_type: Option<&str>,
) -> Result<String, String> {
    let _ = mxu_lib::commands::update::cleanup_dir_contents(extract_dir);
    std::fs::create_dir_all(extract_dir)
        .map_err(|err| format!("创建解压目录失败: {err}"))?;
    mxu_lib::commands::update::extract_zip(
        archive_path.to_string_lossy().into_owned(),
        extract_dir.to_string_lossy().into_owned(),
    )?;
    let changes = mxu_lib::commands::update::check_changes_json(
        extract_dir.to_string_lossy().into_owned(),
    )?;
    let is_incremental = expected_type == Some("incremental")
        || archive_path
            .file_name()
            .and_then(|name| name.to_str())
            .is_some_and(|name| name.to_ascii_lowercase().ends_with(".patch.zip"));
    let applied_type = if let Some(changes_json) = changes {
        if changes_json.maanikki_patch == Some(1) {
            mxu_lib::commands::project_patch::apply_patch_sync(
                extract_dir,
                target_dir,
                target_version,
            )?;
        } else if is_incremental {
            return Err("增量更新包缺少版本与文件校验清单".into());
        } else {
            mxu_lib::commands::update::apply_incremental_update(
                extract_dir.to_string_lossy().into_owned(),
                target_dir.to_string_lossy().into_owned(),
                changes_json.deleted,
                Some(changes_json.deleted_dir),
            )?;
        }
        "incremental"
    } else if is_incremental {
        return Err("增量更新包缺少 changes.json".into());
    } else {
        mxu_lib::commands::update::apply_full_update(
            extract_dir.to_string_lossy().into_owned(),
            target_dir.to_string_lossy().into_owned(),
        )?;
        "full"
    };
    let _ = mxu_lib::commands::update::cleanup_dir_contents(extract_dir);
    let _ = mxu_lib::commands::update::move_file_to_old(archive_path.to_string_lossy().into_owned());
    Ok(applied_type.to_string())
}

async fn apply_update_headless(
    exe_dir: &std::path::Path,
    data_dir: &std::path::Path,
    check: mxu_lib::automation_contract::UpdateCheckResult,
    channel: mxu_lib::automation_contract::UpdateChannel,
    proxy_url: Option<String>,
) -> mxu_lib::automation_contract::UpdateApplyResult {
    use mxu_lib::automation_contract::{UpdateApplyResult, UpdateApplyStatus};
    let previous = check.current_version.clone();
    if !check.has_update {
        return UpdateApplyResult {
            schema_version: 1,
            status: UpdateApplyStatus::UpToDate,
            current_version: previous.clone(),
            previous_version: previous,
            target_version: None,
            source: check.source,
            channel: channel.as_str().to_string(),
            update_type: None,
            restart_required: false,
            message: "当前已是最新版本".to_string(),
        };
    }

    let fail = |msg: String| UpdateApplyResult {
        schema_version: 1,
        status: UpdateApplyStatus::Failed,
        current_version: previous.clone(),
        previous_version: previous.clone(),
        target_version: Some(check.latest_version.clone()),
        source: check.source.clone(),
        channel: channel.as_str().to_string(),
        update_type: check.update_type.clone(),
        restart_required: false,
        message: mxu_lib::commands::redaction::redact_text(&msg),
    };

    let (Some(url), Some(sha256)) = (check.download_url.clone(), check.sha256.clone()) else {
        return fail("更新源未提供有效的 HTTPS 下载地址与 SHA-256 校验值".to_string());
    };
    let cache_dir = data_dir.join("cache");
    let extract_dir = cache_dir.join("cli_update_extract");
    let filename = sanitize_archive_filename(
        check.asset_name.as_deref().unwrap_or("cli_update_package.zip"),
    );
    let archive_path = cache_dir.join(filename);
    let downloaded = match mxu_lib::commands::download::download_verified_update_file(
        &url,
        &archive_path,
        &sha256,
        proxy_url.as_deref(),
    )
    .await
    {
        Ok(path) => path,
        Err(err) => return fail(err),
    };

    let install_result = install_downloaded_update(
        &downloaded,
        &extract_dir,
        exe_dir,
        &check.latest_version,
        check.update_type.as_deref(),
    );
    let applied_type = match install_result {
        Ok(kind) => kind,
        Err(err) => {
            let _ = mxu_lib::commands::update::cleanup_dir_contents(&extract_dir);
            if let Some(full) = check.full_package.as_ref() {
                if let Some(full_sha) = full.sha256.as_deref() {
                    let full_path = cache_dir.join(sanitize_archive_filename(&full.name));
                    if let Ok(downloaded_full) =
                        mxu_lib::commands::download::download_verified_update_file(
                            &full.download_url,
                            &full_path,
                            full_sha,
                            proxy_url.as_deref(),
                        )
                        .await
                    {
                        match install_downloaded_update(
                            &downloaded_full,
                            &extract_dir,
                            exe_dir,
                            &check.latest_version,
                            Some("full"),
                        ) {
                            Ok(kind) => kind,
                            Err(full_err) => {
                                let _ = mxu_lib::commands::update::cleanup_dir_contents(&extract_dir);
                                return fail(format!("增量更新失败（{err}），完整包回退也失败：{full_err}"));
                            }
                        }
                    } else {
                        return fail(format!("增量更新失败（{err}），且完整包下载或校验失败"));
                    }
                } else {
                    return fail(format!("增量更新失败（{err}），且完整包缺少 SHA-256 校验值"));
                }
            } else {
                return fail(err);
            }
        }
    };

    UpdateApplyResult {
        schema_version: 1,
        status: UpdateApplyStatus::Updated,
        current_version: check.latest_version.clone(),
        previous_version: previous,
        target_version: Some(check.latest_version),
        source: check.source,
        channel: channel.as_str().to_string(),
        update_type: Some(applied_type),
        restart_required: true,
        message: "更新已安装完成，请重新启动客户端".to_string(),
    }
}

fn maybe_run_update_cli(cli: &mxu_lib::commands::system::Cli) -> Option<i32> {
    if !cli.check_update && !cli.apply_update {
        return None;
    }
    let write_err = |msg: &str| {
        let safe = mxu_lib::commands::redaction::redact_text(msg);
        mxu_lib::commands::system::write_cli_stream(&format!("{safe}\n"), true);
    };
    let source = match mxu_lib::automation_contract::UpdateSource::parse(&cli.update_source) {
        Ok(value) => value,
        Err(err) => {
            write_err(&err);
            return Some(1);
        }
    };
    let exe_dir = match mxu_lib::commands::utils::get_exe_directory() {
        Ok(dir) => dir,
        Err(err) => {
            write_err(&err);
            return Some(1);
        }
    };
    let data_dir = match mxu_lib::commands::utils::get_app_data_dir() {
        Ok(dir) => dir,
        Err(err) => {
            write_err(&err);
            return Some(1);
        }
    };
    let interface_json = match mxu_lib::commands::app_config::read_interface_json(&exe_dir) {
        Ok(doc) => doc,
        Err(err) => {
            write_err(&err);
            return Some(1);
        }
    };
    let config_json = mxu_lib::commands::app_config::read_config_json(&exe_dir, &data_dir)
        .ok()
        .flatten();
    let channel = match resolve_update_channel(cli, config_json.as_ref()) {
        Ok(value) => value,
        Err(err) => {
            write_err(&err);
            return Some(1);
        }
    };
    let cdk = env_non_empty("MAANIKKI_MIRRORCHYAN_CDK");
    let github_pat = env_non_empty("MAANIKKI_GITHUB_PAT");
    let proxy_url = env_non_empty("MAANIKKI_UPDATE_PROXY");

    let runtime = match tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
    {
        Ok(rt) => rt,
        Err(err) => {
            write_err(&format!("创建异步运行时失败: {err}"));
            return Some(1);
        }
    };
    let check_result = runtime.block_on(resolve_update_check(
        &interface_json,
        source,
        channel,
        cdk,
        github_pat,
        proxy_url.clone(),
    ));
    let check = match check_result {
        Ok(value) => value,
        Err(err) => {
            if cli.apply_update {
                let current = interface_json
                    .get("version")
                    .and_then(serde_json::Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let failed = mxu_lib::automation_contract::UpdateApplyResult {
                    schema_version: 1,
                    status: mxu_lib::automation_contract::UpdateApplyStatus::Failed,
                    current_version: current.clone(),
                    previous_version: current,
                    target_version: None,
                    source: None,
                    channel: channel.as_str().to_string(),
                    update_type: None,
                    restart_required: false,
                    message: mxu_lib::commands::redaction::redact_text(&err),
                };
                if let Ok(json) = serde_json::to_string(&failed) {
                    mxu_lib::commands::system::write_cli_stream(&format!("{json}\n"), false);
                }
            } else {
                write_err(&err);
            }
            return Some(1);
        }
    };

    if cli.apply_update {
        let applied = runtime.block_on(apply_update_headless(
            &exe_dir,
            &data_dir,
            check,
            channel,
            proxy_url,
        ));
        let exit_code = applied.exit_code();
        match serde_json::to_string(&applied) {
            Ok(json) => {
                mxu_lib::commands::system::write_cli_stream(&format!("{json}\n"), false);
                return Some(exit_code);
            }
            Err(err) => {
                write_err(&format!("序列化更新结果失败: {err}"));
                return Some(1);
            }
        }
    }

    match serde_json::to_string(&check) {
        Ok(json) => {
            mxu_lib::commands::system::write_cli_stream(&format!("{json}\n"), false);
            Some(0)
        }
        Err(err) => {
            write_err(&format!("序列化检查结果失败: {err}"));
            Some(1)
        }
    }
}

fn main() {
    #[cfg(target_os = "windows")]
    if let Some(code) = mxu_lib::mouse_guard::maybe_run_cli() {
        std::process::exit(code);
    }

    let _cli = mxu_lib::commands::system::init_cli();
    if let Some(code) = maybe_run_update_cli(_cli) {
        std::process::exit(code);
    }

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
            check_update: false,
            apply_update: false,
            update_channel: None,
            update_source: "auto".to_string(),
        };
        let params = elevation_parameters(&cli).unwrap();
        assert_eq!(
            params,
            r#"--autostart "--instance=全套 日常" --quit-after-run "--run-report=D:\自动 代理\报告\run.json" --run-report-version=2 "--control-file=D:\自动 代理\控制\control.json""#
        );
    }
}
