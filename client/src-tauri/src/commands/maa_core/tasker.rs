//! 实例生命周期、Resource 加载管理与 Tasker 任务调度。

use std::sync::Arc;
use std::time::{Duration, Instant};

use log::{debug, info, warn};
use maa_framework::resource::Resource;
use maa_framework::tasker::Tasker;
use maa_framework::MaaStatus;

use crate::commands::maa_library;
use crate::commands::task_stats;
use crate::commands::telemetry;
use crate::commands::types::{InstanceRuntime, MaaState, TaskStatus};
use crate::commands::utils::{emit_callback_event, handle_task_callback};

use super::library::validate_resource_path;

/// 创建实例（幂等操作，实例已存在时直接返回成功）
pub(super) fn create_instance_impl(state: &MaaState, instance_id: String) -> Result<(), String> {
    info!("maa_create_instance called, instance_id: {}", instance_id);

    let mut instances = state.instances.lock().map_err(|e| e.to_string())?;

    if instances.contains_key(&instance_id) {
        debug!("maa_create_instance: instance already exists, returning success");
        return Ok(());
    }

    instances.insert(instance_id.clone(), InstanceRuntime::default());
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
        task_stats::clear_instance(instance_id);
        (removed, evicted)
    };

    // 在锁外释放剩余实例句柄（Tasker / Controller / Resource / Agent）
    drop(removed_instance);
    drop(evicted);

    // 确保临时辅助实例在销毁时收尾遥测运行状态，避免残留导致后续任务被判定为并发实例
    telemetry::on_run_cancelled(instance_id);

    if let Ok(mut log_buffer) = state.log_buffer.lock() {
        log_buffer.clear_instance(instance_id);
    }

    Ok(())
}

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

    maa_library::ensure_loaded(state)?;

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

/// 检查资源是否已加载（通过 MaaResourceLoaded API 查询）
pub(super) fn is_resource_loaded_impl(
    state: &MaaState,
    instance_id: &str,
) -> Result<bool, String> {
    let instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get(instance_id).ok_or("Instance not found")?;

    Ok(instance.resource.as_ref().is_some_and(|r| r.loaded()))
}

/// 获取已加载资源的 hash 值（用于完整性校验）
pub(super) fn get_resource_hash_impl(
    state: &MaaState,
    instance_id: &str,
) -> Result<Option<String>, String> {
    let instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get(instance_id).ok_or("Instance not found")?;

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
pub(super) fn destroy_resource_impl(state: &MaaState, instance_id: &str) -> Result<(), String> {
    let mut instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get_mut(instance_id).ok_or("Instance not found")?;

    // 销毁旧的资源
    instance.resource = None;
    instance.tasker = None;

    Ok(())
}

pub(in crate::commands) fn clear_tasker_cache(tasker: &Tasker) {
    if let Err(e) = tasker.clear_cache() {
        warn!("Failed to clear tasker cache: {e}");
    }
}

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
                telemetry::on_node_event(&instance_id_for_context_sink, msg, detail);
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

/// 获取任务状态
pub(super) fn get_task_status_impl(
    state: &MaaState,
    instance_id: &str,
    task_id: i64,
) -> Result<TaskStatus, String> {
    let instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get(instance_id).ok_or("Instance not found")?;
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

/// 停止任务的内部实现（可从 Tauri 命令和 HTTP 处理器共享调用）
pub fn stop_task_impl(state: &MaaState, instance_id: &str) -> Result<(), String> {
    let mut instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get_mut(instance_id).ok_or("Instance not found")?;
    instance.start_generation = instance.start_generation.wrapping_add(1);
    task_stats::clear_instance(instance_id);
    let Some(tasker) = instance.tasker.as_ref() else {
        instance.stop_in_progress = true;
        instance.stop_started_at = Some(Instant::now());
        telemetry::on_run_cancelled(instance_id);
        return Ok(());
    };

    if instance.stop_in_progress {
        if !tasker.running() {
            instance.stop_in_progress = false;
            instance.stop_started_at = None;
            telemetry::on_run_cancelled(instance_id);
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
    telemetry::on_run_cancelled(instance_id);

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

/// 检查是否正在运行
pub(super) fn is_running_impl(state: &MaaState, instance_id: &str) -> Result<bool, String> {
    let instances = state.instances.lock().map_err(|e| e.to_string())?;
    let instance = instances.get(instance_id).ok_or("Instance not found")?;

    Ok(instance.tasker.as_ref().is_some_and(|t| t.running()))
}
