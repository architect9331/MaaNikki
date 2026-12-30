//! 统一应用退出协调器：避免主线程 FFI 析构死锁、托盘幽灵图标及后台隐藏窗口阻塞退出。
//!
//! 根因背景：
//! 1. 任务运行中（或切窗暂停在自定义动作内）直接关闭窗口时，若未先 `tasker.post_stop()`
//!    就强杀 Python 子进程或同步执行 `AgentClient::disconnect()`，MaaFramework C++ 线程
//!    会卡在无限超时的 IPC `send_and_recv` 内，进而把主界面线程永久死锁在关闭阶段。
//! 2. `TRAY_ICON` 保存在全局 `static` 中，进程退出时不会自动触发 `Drop`（`NIM_DELETE`），
//!    且美鸭梨后台隐形保活窗口（`pearpal-keepalive`）若恰在运行也会阻止窗口全部关闭后的退出。

use std::process::Child;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    mpsc, Arc, Mutex,
};
use std::time::{Duration, Instant};

use tauri::Manager;
use tauri_plugin_global_shortcut::GlobalShortcutExt;

use crate::commands::MaaState;

static SHUTTING_DOWN: AtomicBool = AtomicBool::new(false);
static CLEANUP_STARTED: AtomicBool = AtomicBool::new(false);
static WATCHDOG_STARTED: AtomicBool = AtomicBool::new(false);

const TASKER_STOP_WAIT_TIMEOUT: Duration = Duration::from_millis(1200);
const FFI_TEARDOWN_NORMAL_TIMEOUT: Duration = Duration::from_millis(1000);
const FFI_TEARDOWN_WEDGED_TIMEOUT: Duration = Duration::from_millis(400);
const POST_EXIT_GRACE_TIMEOUT: Duration = Duration::from_millis(1200);
const HARD_EXIT_WATCHDOG_TIMEOUT: Duration = Duration::from_millis(4500);

pub fn is_shutting_down() -> bool {
    SHUTTING_DOWN.load(Ordering::SeqCst)
}

/// 当常规退出被底层 C++ 动态库锁或 WebView 卸载卡住时的内核级兜底终止。
/// Windows 下所有 Agent 子进程均绑定在 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 作业对象上，
/// 宿主进程内核终止时会由操作系统原子回收全部子进程。
pub fn force_terminate_process(exit_code: i32) -> ! {
    #[cfg(windows)]
    {
        extern "system" {
            fn GetCurrentProcess() -> *mut std::ffi::c_void;
            fn TerminateProcess(hProcess: *mut std::ffi::c_void, uExitCode: u32) -> i32;
        }
        unsafe {
            let _ = TerminateProcess(GetCurrentProcess(), exit_code as u32);
        }
    }

    #[cfg(unix)]
    unsafe {
        libc::_exit(exit_code as libc::c_int);
    }

    #[allow(unreachable_code)]
    std::process::exit(exit_code)
}

/// 启动单次幂等的硬退出看门狗线程，防止任何退出路径永久僵死在后台。
pub fn ensure_exit_watchdog(exit_code: i32) {
    if WATCHDOG_STARTED
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return;
    }

    let _ = std::thread::Builder::new()
        .name("app-exit-watchdog".into())
        .spawn(move || {
            std::thread::sleep(HARD_EXIT_WATCHDOG_TIMEOUT);
            log::warn!(
                "[shutdown] Exit watchdog elapsed ({:?}), forcing immediate process termination",
                HARD_EXIT_WATCHDOG_TIMEOUT
            );
            force_terminate_process(exit_code);
        });
}

fn kill_and_reap_children(children: Vec<Child>) {
    for mut child in children {
        let _ = child.kill();
        let _ = child.wait();
    }
}
fn shutdown_maa_state(state: &Arc<MaaState>) {
    let mut all_ids = Vec::new();
    let mut running_ids = Vec::new();

    if let Ok(mut instances) = state.instances.lock() {
        for (id, inst) in instances.iter_mut() {
            // 先停掉后台截图订阅，避免退出期间继续派发 screencap FFI 调用
            drop(inst.screenshot_stream.take());
            inst.start_generation = inst.start_generation.wrapping_add(1);
            all_ids.push(id.clone());
            if inst.tasker.as_ref().is_some_and(|t| t.running()) {
                running_ids.push(id.clone());
            }
        }
    }

    if let Ok(mut pre_stop) = state.pre_action_stop_requests.lock() {
        for id in &all_ids {
            pre_stop.insert(id.clone());
        }
        if let Ok(pretasks) = state.active_pretasks.lock() {
            for id in pretasks.keys() {
                pre_stop.insert(id.clone());
            }
        }
    }

    // 关键顺序：必须在杀死 Python Agent 子进程前向运行中的 Tasker 发送 post_stop()，
    // 让 Python 自定义动作在 ~60ms 内观测到 tasker.stopping 并正常返回 IPC 响应。
    for id in &running_ids {
        if let Err(err) = crate::commands::maa_core::stop_task_impl(state, id) {
            log::warn!("[shutdown] stop_task_impl({id}) failed: {err}");
        }
    }

    if !running_ids.is_empty()
        || state
            .active_pretasks
            .lock()
            .ok()
            .is_some_and(|m| m.values().any(|&c| c > 0))
    {
        let deadline = Instant::now() + TASKER_STOP_WAIT_TIMEOUT;
        while Instant::now() < deadline {
            let tasker_busy = state.instances.lock().ok().is_some_and(|instances| {
                instances
                    .values()
                    .any(|inst| inst.tasker.as_ref().is_some_and(|t| t.running()))
            });
            let pretask_busy = state
                .active_pretasks
                .lock()
                .ok()
                .is_some_and(|m| m.values().any(|&c| c > 0));
            if !tasker_busy && !pretask_busy {
                break;
            }
            std::thread::sleep(Duration::from_millis(30));
        }
    }

    // 与控制器更新保持完全一致的加锁顺序 (instances -> controller_pool)
    let (still_running, all_children, mut instances, pool) = {
        let mut instances_guard = state.instances.lock().unwrap_or_else(|e| e.into_inner());
        let mut pool_guard = state
            .controller_pool
            .lock()
            .unwrap_or_else(|e| e.into_inner());

        let wedged = instances_guard
            .values()
            .any(|inst| inst.tasker.as_ref().is_some_and(|t| t.running()));
        let mut children = Vec::new();
        for inst in instances_guard.values_mut() {
            children.extend(inst.agent_children.drain(..));
        }
        (
            wedged,
            children,
            std::mem::take(&mut *instances_guard),
            std::mem::take(&mut *pool_guard),
        )
    };

    if instances.is_empty() && pool.is_empty() && all_children.is_empty() {
        return;
    }

    if still_running {
        // Tasker 超时仍未退出（例如子进程已无响应）：立即回收全部子进程，
        // 并将可能阻塞在 MaaAgentClientDisconnect 的 FFI 析构放到独立线程限时等待。
        log::warn!(
            "[shutdown] Tasker still running after {:?}; killing agent children before bounded FFI drop",
            TASKER_STOP_WAIT_TIMEOUT
        );
        kill_and_reap_children(all_children);
        let (done_tx, done_rx) = mpsc::channel();
        let _ = std::thread::Builder::new()
            .name("maa-ffi-teardown".into())
            .spawn(move || {
                drop(instances);
                drop(pool);
                let _ = done_tx.send(());
            });
        if done_rx.recv_timeout(FFI_TEARDOWN_WEDGED_TIMEOUT).is_err() {
            log::warn!(
                "[shutdown] Wedged MaaFramework FFI drop timed out after {:?}; continuing exit",
                FFI_TEARDOWN_WEDGED_TIMEOUT
            );
        }
        return;
    }

    let shared_children = Arc::new(Mutex::new(all_children));
    let children_for_worker = Arc::clone(&shared_children);
    let (done_tx, done_rx) = mpsc::channel();
    let spawned = std::thread::Builder::new()
        .name("maa-ffi-teardown".into())
        .spawn(move || {
            for inst in instances.values_mut() {
                for client in &inst.agent_clients {
                    let _ = client.disconnect();
                }
                inst.agent_clients.clear();
            }
            if let Ok(mut guard) = children_for_worker.lock() {
                kill_and_reap_children(std::mem::take(&mut *guard));
            }
            drop(instances);
            drop(pool);
            let _ = done_tx.send(());
        });

    match spawned {
        Ok(_) => {
            if done_rx.recv_timeout(FFI_TEARDOWN_NORMAL_TIMEOUT).is_err() {
                log::warn!(
                    "[shutdown] MaaFramework FFI teardown timed out after {:?}; reaping remaining children",
                    FFI_TEARDOWN_NORMAL_TIMEOUT
                );
                if let Ok(mut guard) = shared_children.lock() {
                    kill_and_reap_children(std::mem::take(&mut *guard));
                }
            }
        }
        Err(err) => {
            log::warn!("[shutdown] Failed to spawn maa-ffi-teardown thread: {err}");
            if let Ok(mut guard) = shared_children.lock() {
                kill_and_reap_children(std::mem::take(&mut *guard));
            }
        }
    }
}

/// 执行单次幂等的退出收尾（可在后台退出线程或 `RunEvent::Exit` 中安全调用）。
pub fn run_final_cleanup(app_handle: &tauri::AppHandle) {
    SHUTTING_DOWN.store(true, Ordering::SeqCst);
    if CLEANUP_STARTED
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return;
    }

    crate::commands::pearpal::abort_pearpal_for_shutdown();
    crate::mouse_guard::shutdown_server();

    if let Some(state) = app_handle.try_state::<Arc<MaaState>>() {
        shutdown_maa_state(state.inner());
    }

    crate::automation_contract::cleanup_control_file();
    crate::commands::telemetry::on_app_exit();
}

/// 启动统一异步退出流程：
/// 1. 立即启动硬退出看门狗并在主线程隐藏窗口、移除托盘图标、关闭隐形保活窗口；
/// 2. 在独立后台线程优雅停止运行中任务、回收子进程、落盘遥测，不阻塞主界面消息泵；
/// 3. 调用 `app_handle.exit(exit_code)`，若底层事件循环超时未退则由兜底逻辑终止进程。
pub fn begin_app_shutdown(app_handle: tauri::AppHandle, exit_code: i32) {
    ensure_exit_watchdog(exit_code);
    if SHUTTING_DOWN
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return;
    }

    crate::commands::pearpal::abort_pearpal_for_shutdown();

    let worker_handle = app_handle.clone();
    let spawn_result = std::thread::Builder::new()
        .name("app-shutdown".into())
        .spawn(move || {
            // 留出极短退栈窗口，避免在 Win32 CloseRequested / 托盘菜单模态回调栈内重入窗口操作
            std::thread::sleep(Duration::from_millis(20));

            let ui_handle = worker_handle.clone();
            let _ = worker_handle.run_on_main_thread(move || {
                crate::tray::destroy_tray();
                let _ = ui_handle.global_shortcut().unregister_all();
                for (label, win) in ui_handle.webview_windows() {
                    if label == "main" {
                        let _ = win.hide();
                    } else {
                        let _ = win.close();
                    }
                }
            });

            run_final_cleanup(&worker_handle);
            worker_handle.exit(exit_code);

            std::thread::sleep(POST_EXIT_GRACE_TIMEOUT);
            log::warn!(
                "[shutdown] Process still alive {:?} after app_handle.exit({exit_code}), forcing termination",
                POST_EXIT_GRACE_TIMEOUT
            );
            force_terminate_process(exit_code);
        });

    if let Err(err) = spawn_result {
        log::error!("[shutdown] Failed to spawn app-shutdown thread: {err}");
        crate::tray::destroy_tray();
        run_final_cleanup(&app_handle);
        force_terminate_process(exit_code);
    }
}
