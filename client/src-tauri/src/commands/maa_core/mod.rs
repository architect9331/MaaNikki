//! Maa 核心命令
//!
//! 提供 MaaFramework 初始化、版本检查、设备搜索、控制器、资源和任务管理。
//! 对外所有 `#[tauri::command]` 入口保留在 `mod.rs` 以确保 Tauri 宏路径与既有调用方 100% 兼容，
//! 业务逻辑按职责拆分至 `library`、`devices`、`controller`、`tasker` 四个子模块。

mod controller;
mod devices;
mod library;
mod tasker;

use std::sync::Arc;

use log::{info, trace};
use tauri::State;

use crate::commands::types::{
    AdbDevice, ConnectionStatus, ControllerConfig, GamescopeInstance, MaaState, TaskStatus,
    VersionCheckResult, Win32Window,
};
use crate::commands::utils::{emit_callback_event, emit_state_changed};

pub use controller::{
    connect_controller_impl, disconnect_controller_impl, get_cached_image_bytes_impl,
    get_cached_image_impl, is_desktop_window_controller, post_click_impl, post_screencap_impl,
    schedule_release_idle_desktop_controller,
};
pub use devices::{
    find_adb_devices_impl, find_gamescope_instances_impl, find_win32_windows_impl,
    find_wlroots_sockets_impl,
};
pub use tasker::{
    destroy_instance_impl, load_resource_impl, override_pipeline_impl, run_task_impl,
    stop_task_impl,
};
pub(super) use tasker::clear_tasker_cache;

// ============================================================================
// 初始化和版本命令
// ============================================================================

/// 初始化 MaaFramework
/// 始终严格从应用 `maafw` 目录加载，拒绝指向外部目录的 `lib_dir`。
#[tauri::command]
pub fn maa_init(state: State<Arc<MaaState>>, lib_dir: Option<String>) -> Result<String, String> {
    library::init_impl(&state, lib_dir)
}

/// 设置资源目录
#[tauri::command]
pub fn maa_set_resource_dir(
    state: State<Arc<MaaState>>,
    resource_dir: String,
) -> Result<(), String> {
    library::set_resource_dir_impl(&state, resource_dir)
}

/// 获取 MaaFramework 版本
#[tauri::command]
pub fn maa_get_version(state: State<Arc<MaaState>>) -> Result<String, String> {
    library::get_version_impl(&state)
}

/// 检查 MaaFramework 版本是否满足最小要求
#[tauri::command]
pub fn maa_check_version(state: State<Arc<MaaState>>) -> Result<VersionCheckResult, String> {
    library::check_version_impl(&state)
}

// ============================================================================
// 设备搜索命令
// ============================================================================

/// 查找 ADB 设备（结果会缓存到 MaaState）
#[tauri::command]
pub async fn maa_find_adb_devices(
    state: State<'_, Arc<MaaState>>,
) -> Result<Vec<AdbDevice>, String> {
    info!("maa_find_adb_devices called");
    find_adb_devices_impl(state.inner().clone()).await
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
    tasker::create_instance_impl(&state, instance_id)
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
        emit_state_changed(&app_clone, &instance_id, "connected");
    }
    result
}

/// 断开实例当前控制器连接（保留已加载资源与设备配置）
#[tauri::command]
pub fn maa_disconnect_controller(
    app: tauri::AppHandle,
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<(), String> {
    disconnect_controller_impl(&app, &state, &instance_id)
}

/// 获取连接状态（通过 MaaControllerConnected API 查询）
#[tauri::command]
pub fn maa_get_connection_status(
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<ConnectionStatus, String> {
    controller::get_connection_status_impl(&state, &instance_id)
}

// ============================================================================
// 资源命令
// ============================================================================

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

    emit_state_changed(&app, &instance_id, "resource-loading");

    Ok(res_ids)
}

/// 检查资源是否已加载（通过 MaaResourceLoaded API 查询）
#[tauri::command]
pub fn maa_is_resource_loaded(
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<bool, String> {
    tasker::is_resource_loaded_impl(&state, &instance_id)
}

/// 获取已加载资源的 hash 值（用于完整性校验）
#[tauri::command]
pub fn maa_get_resource_hash(
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<Option<String>, String> {
    tasker::get_resource_hash_impl(&state, &instance_id)
}

/// 销毁资源（用于切换资源时重新创建）
#[tauri::command]
pub fn maa_destroy_resource(
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<(), String> {
    tasker::destroy_resource_impl(&state, &instance_id)
}

// ============================================================================
// 任务命令
// ============================================================================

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
        emit_state_changed(&app_clone, &instance_id, "task-started");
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
    tasker::get_task_status_impl(&state, &instance_id, task_id)
}

/// 停止任务
#[tauri::command]
pub fn maa_stop_task(
    app: tauri::AppHandle,
    state: State<Arc<MaaState>>,
    instance_id: String,
) -> Result<(), String> {
    let result = stop_task_impl(&state, &instance_id);
    if result.is_ok() {
        emit_state_changed(&app, &instance_id, "task-stopped");
        schedule_release_idle_desktop_controller(&app, &state, &instance_id);
    }
    result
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
    tasker::is_running_impl(&state, &instance_id)
}

// ============================================================================
// 控制器输入与截图命令
// ============================================================================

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

/// 发起截图请求
#[tauri::command]
pub fn maa_post_screencap(state: State<Arc<MaaState>>, instance_id: String) -> Result<i64, String> {
    post_screencap_impl(&state, &instance_id)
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
    use super::controller::{
        check_controller_release_precondition, release_controller_handles_from_state,
        DesktopReleaseOutcome,
    };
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
            let stream =
                ScreenshotStream::new(WorkerToken::next(), Arc::new(Notify::new()), worker);
            runtime.screenshot_stream = Some(stream);
            state
                .instances
                .lock()
                .unwrap()
                .insert("inst-1".into(), runtime);

            // 1. 代数不匹配提前返回：不得误删 stream
            let outcome =
                release_controller_handles_from_state(&state, "inst-1", false, Some(6)).unwrap();
            assert!(matches!(outcome, DesktopReleaseOutcome::Aborted));
            assert!(state.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .is_some());
            assert!(!abort_handle.is_finished());

            // 2. 仅桌面释放但无桌面控制器配置：不得误删 stream
            let outcome =
                release_controller_handles_from_state(&state, "inst-1", true, Some(7)).unwrap();
            assert!(matches!(outcome, DesktopReleaseOutcome::NothingToRelease));
            assert!(state.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .is_some());
            assert!(!abort_handle.is_finished());

            // 3. controller 与 tasker 均为空（NothingToRelease）：不得误删 stream
            let outcome =
                release_controller_handles_from_state(&state, "inst-1", false, None).unwrap();
            assert!(matches!(outcome, DesktopReleaseOutcome::NothingToRelease));
            assert!(state.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .is_some());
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
        let outcome =
            check_controller_release_precondition(3, true, true, true, true, Some(3)).unwrap();
        assert!(matches!(outcome, Some(DesktopReleaseOutcome::StillRunning)));

        // 手动断开路径下任务仍在运行：返回 Err，不得进入释放分支
        let err =
            check_controller_release_precondition(3, true, true, true, false, None).unwrap_err();
        assert_eq!(err, "Task is currently running");

        // 条件全部满足（空闲且持有句柄）才允许进入实际释放分支（返回 Ok(None)）
        let proceed =
            check_controller_release_precondition(3, true, false, true, true, Some(3)).unwrap();
        assert!(proceed.is_none());
    }
}
