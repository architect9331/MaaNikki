pub mod automation_contract;
pub mod commands;
#[cfg(target_os = "macos")]
mod macos_window_capture;
#[cfg(target_os = "macos")]
pub mod macos_window_controller;
pub mod mouse_guard;
mod mxu_actions;
pub mod screenshot_service;
mod tray;
mod web_server;
pub mod ws_broadcast;

use commands::{AppConfigState, MaaState};
use std::sync::Arc;
use tauri::Manager;
use tauri_plugin_log::{RotationStrategy, Target, TargetKind, TimezoneStrategy};
use ws_broadcast::WsBroadcast;

fn restrict_login_handler<F>(
    handler: F,
) -> impl Fn(tauri::ipc::Invoke) -> bool + Send + Sync + 'static
where
    F: Fn(tauri::ipc::Invoke) -> bool + Send + Sync + 'static,
{
    move |invoke| {
        // Remote login content has access to one purpose-specific command.
        if matches!(
            invoke.message.webview_ref().label(),
            "pearpal-login" | "pearpal-keepalive"
        ) && invoke.message.command() != "pearpal_complete_login"
        {
            invoke.resolver.reject("登录窗口仅可提交美鸭梨登录信息。");
            return true;
        }
        handler(invoke)
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    // 必须在加载 MaaFramework / OpenCV 之前限制 OpenMP/BLAS 并行池并启用被动等待，避免唤醒风暴导致鼠标卡顿。
    #[cfg(windows)]
    for (key, value) in [
        ("OMP_NUM_THREADS", "2"),
        ("OMP_WAIT_POLICY", "PASSIVE"),
        ("OPENBLAS_NUM_THREADS", "2"),
        ("MKL_NUM_THREADS", "2"),
        ("NUMEXPR_NUM_THREADS", "2"),
    ] {
        if std::env::var_os(key).is_none() {
            std::env::set_var(key, value);
        }
    }

    // 日志目录：exe 目录/debug/logs（与前端日志同目录）
    let logs_dir = commands::utils::get_logs_dir();

    // 确保日志目录存在
    let _ = std::fs::create_dir_all(&logs_dir);

    // 自动迁移旧版注册表自启动到任务计划程序
    //TODO：26年2月写的，应该过几个月这自动迁移就能去除了，等旧版的都更上来
    #[cfg(windows)]
    commands::system::migrate_legacy_autostart();

    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_fs::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_http::init())
        .plugin(tauri_plugin_process::init())
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .plugin(tauri_plugin_autostart::init(
            tauri_plugin_autostart::MacosLauncher::LaunchAgent,
            Some(vec!["--autostart".into()]),
        ))
        .plugin(
            tauri_plugin_log::Builder::new()
                // 默认约 40KB + KeepOne 会整文件删除，不便排查；改为单文件更大且保留多份轮转档
                .max_file_size(1 * 1024 * 1024)
                .rotation_strategy(RotationStrategy::KeepSome(8))
                .targets({
                    #[allow(unused_mut)]
                    let mut targets = vec![Target::new(TargetKind::Folder {
                        path: logs_dir,
                        file_name: Some("mxu-tauri".into()),
                    })];
                    // debug 构建额外输出到标准流便于开发调试
                    #[cfg(debug_assertions)]
                    targets.push(Target::new(TargetKind::Stdout));
                    targets
                })
                .timezone_strategy(TimezoneStrategy::UseLocal)
                .level(log::LevelFilter::Debug)
                .level_for("hyper_util", log::LevelFilter::Warn)
                .level_for("hyper", log::LevelFilter::Warn)
                .level_for("reqwest", log::LevelFilter::Warn)
                .level_for("rustls", log::LevelFilter::Warn)
                .level_for("h2", log::LevelFilter::Warn)
                .level_for("want", log::LevelFilter::Warn)
                .level_for("mio", log::LevelFilter::Warn)
                .level_for("tao", log::LevelFilter::Warn)
                .level_for("wry", log::LevelFilter::Warn)
                .level_for("tokio_tungstenite", log::LevelFilter::Warn)
                .level_for("tungstenite", log::LevelFilter::Warn)
                .build(),
        )
        .setup(|app| {
            // 创建 MaaState 并注册为 Tauri 管理状态
            let maa_state = Arc::new(MaaState::default());

            // 创建 AppConfigState：加载 interface.json 和配置文件
            let app_config = Arc::new(AppConfigState::default());

            // 创建 WebSocket 广播器（容量 256，被 emit_callback_event/emit_agent_output 共用）
            let ws_broadcast = Arc::new(WsBroadcast::new(256));

            // 加载 interface.json（含 import 处理和翻译）
            match commands::utils::get_exe_directory() {
                Ok(exe_dir) => {
                    app_config.load_interface(&exe_dir);
                }
                Err(e) => {
                    log::warn!("AppConfigState: could not get exe dir: {}", e);
                }
            }

            // 加载配置文件
            match commands::utils::get_app_data_dir() {
                Ok(data_dir) => {
                    app_config.load_config(&data_dir);
                }
                Err(e) => {
                    log::warn!("AppConfigState: could not get data dir: {}", e);
                }
            }

            // 尽早初始化遥测与自动化报告契约，使启动/失败退出路径均能写出完整元数据
            commands::telemetry::init_at_startup(&app_config);
            commands::data_update::init_on_startup();
            {
                let cli = commands::system::init_cli();
                automation_contract::init_process_started_at(
                    chrono::Local::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, false),
                );
                automation_contract::configure_run_report(cli.run_report.clone());
                automation_contract::configure_cli_instance_name(cli.instance.clone());
                automation_contract::set_text_redactor(Arc::new(commands::redaction::redact_text));
                automation_contract::set_report_snapshot_provider(Arc::new(|| {
                    let root = commands::utils::get_app_data_dir().ok();
                    let adventure_report = root.as_deref().and_then(|dir| {
                        commands::adventure_report::load_active_adventure_report(dir)
                            .map_err(|err| log::warn!("读取冒险日报快照失败: {err}"))
                            .ok()
                            .flatten()
                    });
                    let giant_meteor = root.as_deref().and_then(|dir| {
                        commands::account_state::load_active_giant_meteor_observation(dir)
                            .map_err(|err| log::warn!("读取巨陨星观测快照失败: {err}"))
                            .ok()
                            .flatten()
                    });
                    automation_contract::ReportDataSnapshot {
                        adventure_report,
                        giant_meteor,
                        game_day: automation_contract::game_day_for_utc(chrono::Utc::now()),
                    }
                }));
            }

            // 先注册共享状态，再启动依赖这些状态的后台任务，避免启动竞态
            app.manage(ws_broadcast.clone());
            app.manage(app_config.clone());
            commands::resonance::start(app.handle());
            commands::pearpal::start_keepalive_worker(app.handle().clone());
            commands::data_update::start(
                app.handle().clone(),
                app_config.clone(),
                maa_state.clone(),
            );

            // 启动 HTTP Web 服务器（后台 tokio 任务，不阻塞 Tauri 启动）
            {
                let maa_clone = maa_state.clone();
                let cfg_clone = app_config.clone();
                let ws_clone = ws_broadcast.clone();
                let app_handle = app.handle().clone();

                let settings = app_config.config.lock().unwrap();
                let settings_obj = settings.get("settings");

                let web_server_enabled = settings_obj
                    .and_then(|s| s.get("webServerEnabled"))
                    .and_then(|v| v.as_bool())
                    .unwrap_or(true);

                let allow_lan_access = settings_obj
                    .and_then(|s| s.get("allowLanAccess"))
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false);

                let web_port = settings_obj
                    .and_then(|s| s.get("webServerPort"))
                    .and_then(|v| v.as_u64())
                    .and_then(|v| u16::try_from(v).ok())
                    .filter(|&p| p > 0)
                    .unwrap_or(web_server::DEFAULT_PORT);

                web_server::set_web_server_enabled(web_server_enabled);

                // --control-file 使用独立的最小权限 127.0.0.1:0 控制服务，
                // 完全不启用或干扰常规 WebUI（不修改 webServerEnabled / allowLanAccess）。
                let cli = commands::system::init_cli();
                let control_session = if let Some(control_path) = cli.control_file.clone() {
                    let (instance_id, instance_name) =
                        automation_contract::resolve_control_instance(
                            &settings,
                            cli.autostart,
                            cli.instance.as_deref(),
                        );
                    if instance_id.is_empty() || instance_name.is_empty() {
                        log::warn!(
                            "跳过启动控制服务：未能从当前配置解析出唯一实例（需 --autostart 与已存在的唯一实例）"
                        );
                        None
                    } else {
                        match automation_contract::ControlSession::new(
                            control_path,
                            instance_id,
                            instance_name,
                        ) {
                            Ok(session) => Some(Arc::new(session)),
                            Err(err) => {
                                log::error!("初始化控制文件会话失败: {err}");
                                None
                            }
                        }
                    }
                } else {
                    None
                };

                drop(settings);

                if web_server_enabled {
                    let maa_for_web = maa_clone.clone();
                    let app_for_web = app_handle.clone();
                    tauri::async_runtime::spawn(async move {
                        web_server::start_web_server(
                            cfg_clone,
                            maa_for_web,
                            app_for_web,
                            ws_clone,
                            web_port,
                            allow_lan_access,
                        )
                        .await;
                    });
                }

                if let Some(session) = control_session {
                    tauri::async_runtime::spawn(async move {
                        web_server::control::start_control_server(maa_clone, app_handle, session)
                            .await;
                    });
                }
            }

            // Windows 下移除系统标题栏（使用自定义标题栏）
            // macOS/Linux 保留完整的原生标题栏
            #[cfg(target_os = "windows")]
            {
                if let Some(window) = app.get_webview_window("main") {
                    let _ = window.set_decorations(false);
                }
            }

            // 启动时异步清理 cache/old 与超出滚动配额的旧日志/冗余产物，不阻塞应用启动
            if let Ok(data_dir) = commands::get_data_dir() {
                std::thread::spawn(move || {
                    let data_path = std::path::PathBuf::from(&data_dir);
                    let old_dir = data_path.join("cache").join("old");
                    if old_dir.exists() {
                        let (deleted, failed) = commands::cleanup_dir_contents(&old_dir);
                        if deleted > 0 || failed > 0 {
                            if failed == 0 {
                                log::info!("Cleaned up cache/old: {} items deleted", deleted);
                            } else {
                                log::warn!(
                                    "Cleaned up cache/old: {} deleted, {} failed",
                                    deleted,
                                    failed
                                );
                            }
                        }
                    }
                    let cleaned = commands::storage_budget::enforce_storage_budgets(&data_path);
                    if cleaned.deleted_files > 0 {
                        log::info!(
                            "Startup storage budget cleanup: {} files deleted, {} bytes freed",
                            cleaned.deleted_files,
                            cleaned.freed_bytes
                        );
                    }
                });
            }

            // 启动、手动初始化和安装运行库后的重试共用加载状态。
            if let Err(error) = commands::maa_library::load(&maa_state, None) {
                log::error!("MaaFramework startup initialization failed: {}", error);
            }

            app.manage(maa_state);

            // 初始化系统托盘
            if let Err(e) = tray::init_tray(app.handle()) {
                log::error!("Failed to initialize system tray: {}", e);
            }

            Ok(())
        })
        .invoke_handler(restrict_login_handler(tauri::generate_handler![
            commands::pearpal::pearpal_status,
            commands::pearpal::pearpal_open_login,
            commands::pearpal::pearpal_complete_login,
            commands::pearpal::pearpal_keepalive,
            commands::pearpal::pearpal_logout,
            commands::pearpal_map_resources::pearpal_map_resources,
            commands::resonance::resonance_status,
            commands::resonance::resonance_set_enabled,
            commands::resonance::resonance_sync,
            commands::resonance::pearpal_sync_notebook,
            commands::resonance::resonance_history,
            commands::resonance::resonance_export,
            commands::account_state::get_account_state,
            commands::account_state::get_account_state_if_changed,
            commands::account_state::set_redeem_code_status,
            commands::account_state::migrate_cn_account_to_region,
            commands::adventure_report::get_adventure_report,
            commands::task_stats::get_task_statistics,
            commands::user_routes::list_routes,
            commands::user_routes::save_user_route,
            commands::user_routes::read_user_route,
            commands::user_routes::delete_user_route,
            commands::user_routes::generate_gingerbread_routes,
            commands::user_routes::poll_cursor_lock_delta,
            commands::wardrobe_scoring::get_wardrobe_scoring,
            commands::wardrobe_scoring::save_wardrobe_scoring,
            commands::wardrobe_scoring::save_material_plan,
            commands::wardrobe_scoring::get_pending_renewal_reviews,
            commands::wardrobe_scoring::resolve_pending_renewal_review,
            commands::wardrobe_scoring::list_game_photos,
            commands::wardrobe_scoring::read_game_photo_base64,
            commands::infinite_heart::get_infinite_heart,
            commands::infinite_heart::save_infinite_heart_overrides,
            commands::outfit_collection::decode_outfit_share_code,
            commands::outfit_collection::get_outfit_collection,
            commands::outfit_collection::save_outfit_collection,
            commands::outfit_collection::get_outfit_item_dictionary,
            commands::redeem_codes::get_synced_redeem_codes,
            commands::data_update::get_data_update_status,
            commands::data_update::trigger_data_update_check,
            commands::data_update::get_suit_thumbs_status,
            commands::data_update::sync_suit_thumbs,
            commands::data_update::get_suit_thumbs_batch,
            // Maa 核心命令
            commands::maa_core::maa_init,
            commands::maa_core::maa_set_resource_dir,
            commands::maa_core::maa_get_version,
            commands::maa_core::maa_check_version,
            commands::maa_core::maa_find_adb_devices,
            commands::maa_core::maa_find_win32_windows,
            commands::maa_core::maa_find_wlroots_sockets,
            commands::maa_core::maa_find_gamescope_instances,
            commands::maa_core::maa_create_instance,
            commands::maa_core::maa_destroy_instance,
            commands::maa_core::maa_connect_controller,
            commands::maa_core::maa_disconnect_controller,
            commands::maa_core::maa_get_connection_status,
            commands::maa_core::maa_load_resource,
            commands::maa_core::maa_is_resource_loaded,
            commands::maa_core::maa_get_resource_hash,
            commands::maa_core::maa_destroy_resource,
            commands::maa_core::maa_run_task,
            commands::maa_core::maa_get_task_status,
            commands::maa_core::maa_stop_task,
            commands::maa_core::maa_override_pipeline,
            commands::maa_core::maa_is_running,
            commands::maa_core::maa_post_click,
            commands::maa_core::maa_post_screencap,
            commands::maa_core::maa_get_cached_image,
            commands::maa_core::maa_screenshot_subscribe,
            commands::maa_core::maa_screenshot_unsubscribe,
            // Agent 命令
            commands::maa_agent::maa_start_tasks,
            commands::maa_agent::maa_stop_agent,
            // 文件操作命令
            commands::file_ops::read_local_file,
            commands::file_ops::read_local_file_base64,
            commands::file_ops::local_file_exists,
            commands::file_ops::get_exe_dir,
            commands::file_ops::get_data_dir,
            commands::file_ops::clear_log_files,
            commands::file_ops::cleanup_expired_logs,
            commands::file_ops::get_storage_usage,
            commands::file_ops::clear_storage_cache,
            commands::file_ops::get_cwd,
            commands::file_ops::check_exe_path,
            commands::file_ops::set_executable,
            commands::file_ops::export_logs,
            // 状态查询命令
            commands::state::maa_get_instance_state,
            commands::state::maa_get_all_states,
            commands::state::log_to_stdout,
            commands::state::push_log,
            commands::state::get_all_logs,
            commands::state::clear_instance_logs,
            // 更新安装命令
            commands::update::extract_zip,
            commands::update::check_changes_json,
            commands::update::apply_incremental_update,
            commands::project_patch::apply_project_patch,
            commands::update::apply_full_update,
            commands::update::cleanup_extract_dir,
            commands::update::fallback_update,
            commands::update::move_file_to_old,
            commands::update::cleanup_update_artifacts,
            // 下载命令
            commands::download::get_github_release_by_version,
            commands::download::get_github_releases,
            commands::download::download_file,
            commands::download::cancel_download,
            // 系统相关命令
            commands::system::send_run_webhook,
            automation_contract::finalize_autostart_run,
            commands::system::is_elevated,
            commands::system::is_workstation_locked,
            commands::system::is_autostart,
            commands::system::get_start_instance,
            commands::system::has_quit_after_run_flag,
            commands::system::restart_as_admin,
            commands::system::maa_set_save_draw,
            commands::system::run_and_wait,
            commands::system::set_pre_action_stop,
            commands::system::run_action,
            commands::system::run_pretask,
            commands::system::is_process_running,
            commands::system::get_process_path_from_hwnd,
            commands::system::retry_load_maa_library,
            commands::system::check_vcredist_missing,
            commands::system::get_maa_library_failure,
            commands::system::autostart_enable,
            commands::system::autostart_disable,
            commands::system::autostart_is_enabled,
            commands::system::get_arch,
            commands::system::get_os,
            commands::system::get_system_info,
            commands::system::get_web_server_port,
            commands::system::get_web_server_token,
            commands::system::get_local_lan_ip,
            commands::system::get_webview2_dir,
            // 安全凭据存储命令（OS 原生 DPAPI / Keychain）
            commands::secret_store::secret_protect,
            commands::secret_store::secret_unprotect,
            commands::secret_store::secret_delete,
            // 托盘相关命令
            commands::tray::set_minimize_to_tray,
            commands::tray::update_tray_icon,
            commands::tray::update_tray_tooltip,
            // 配置同步命令（WebUI 实时同步）
            commands::app_config::notify_config_changed,
            commands::app_config::take_config_recovery_notice,
            // 匿名遥测命令
            commands::telemetry::telemetry_init,
            commands::telemetry::telemetry_set_enabled,
        ]))
        .on_window_event(|window, event| {
            if window.label() != "main" {
                return;
            }
            match event {
                // 窗口关闭请求：检查是否最小化到托盘
                tauri::WindowEvent::CloseRequested { api, .. } => {
                    if tray::handle_close_requested(window.app_handle()) {
                        api.prevent_close();
                    }
                }
                // 窗口销毁时清理所有 agent 子进程
                tauri::WindowEvent::Destroyed => {
                    if let Some(state) = window.try_state::<Arc<MaaState>>() {
                        state.cleanup_all_agent_children();
                    }
                }
                _ => {}
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building tauri application")
        .run(|app_handle, event| {
            // 退出前收尾遥测（结束 Session 与悬挂 Transaction 并 flush）并卸载鼠标守护线程
            if matches!(event, tauri::RunEvent::Exit) {
                mouse_guard::shutdown_server();
                if let Some(state) = app_handle.try_state::<Arc<MaaState>>() {
                    // 与控制器更新使用相同锁顺序，避免持锁等待框架回调或子进程退出。
                    let (instances, pool) = {
                        let mut instances =
                            state.instances.lock().unwrap_or_else(|e| e.into_inner());
                        let mut pool = state
                            .controller_pool
                            .lock()
                            .unwrap_or_else(|e| e.into_inner());
                        (std::mem::take(&mut *instances), std::mem::take(&mut *pool))
                    };
                    drop(instances);
                    drop(pool);
                }
                automation_contract::cleanup_control_file();
                commands::telemetry::on_app_exit();
            }
        });
}
