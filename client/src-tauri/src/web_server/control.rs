//! 独立的最小权限本机回环控制服务器（仅在 `--control-file` 启用时运行）。
//!
//! 与完整 WebUI 彻底解耦：
//! - 始终绑定 `127.0.0.1:0` 动态回环端口，不干扰用户的 `webServerEnabled` / `allowLanAccess` 设置；
//! - 不托管前端页面，不注入 `SESSION_TOKEN`，不暴露配置/点击/截屏/启动等管理接口；
//! - 仅暴露受 `Host`、回环 IP 与一次性 256-bit `X-Stop-Token` 三重保护的最小观测与优雅停机接口。

use std::net::{IpAddr, SocketAddr};
use std::sync::Arc;
use std::time::{Duration, Instant};

use axum::{
    body::Body,
    extract::{ConnectInfo, State},
    http::{header, HeaderMap, Request, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};

use crate::automation_contract::{self, ControlSession, FinalizeRunRequest, RunOutcome};
use crate::commands::{
    maa_agent::stop_agent_sync_impl,
    maa_core::{disconnect_controller_impl, stop_task_impl},
    types::MaaState,
};

#[derive(Clone)]
struct ControlState {
    maa_state: Arc<MaaState>,
    app_handle: tauri::AppHandle,
    session: Arc<ControlSession>,
}

fn verify_control_request(
    session: &ControlSession,
    peer_ip: IpAddr,
    headers: &HeaderMap,
) -> Result<(), (StatusCode, Json<serde_json::Value>)> {
    if !peer_ip.is_loopback() {
        return Err((
            StatusCode::FORBIDDEN,
            Json(serde_json::json!({ "error": "loopback access only" })),
        ));
    }
    let provided = headers
        .get("x-stop-token")
        .and_then(|value| value.to_str().ok())
        .unwrap_or("");
    if !automation_contract::constant_time_eq(session.stop_token(), provided) {
        return Err((
            StatusCode::FORBIDDEN,
            Json(serde_json::json!({ "error": "invalid stop token" })),
        ));
    }
    Ok(())
}

async fn control_host_validation_middleware(
    State(expected_port): State<u16>,
    req: Request<Body>,
    next: Next,
) -> Response {
    let host = req.headers().get(header::HOST).and_then(|v| v.to_str().ok());
    if !host.is_some_and(|h| super::is_allowed_host_header(h, false, expected_port)) {
        return (
            StatusCode::FORBIDDEN,
            Json(serde_json::json!({ "error": "Forbidden Host header" })),
        )
            .into_response();
    }
    next.run(req).await
}

/// 启动独立极简本机回环控制服务（绑定 `127.0.0.1:0` 动态端口）。
pub async fn start_control_server(
    maa_state: Arc<MaaState>,
    app_handle: tauri::AppHandle,
    session: Arc<ControlSession>,
) {
    let listener = match tokio::net::TcpListener::bind("127.0.0.1:0").await {
        Ok(listener) => listener,
        Err(err) => {
            log::error!("Control server failed to bind 127.0.0.1:0: {err}");
            return;
        }
    };

    let actual_port = match listener.local_addr() {
        Ok(addr) => addr.port(),
        Err(err) => {
            log::error!("Control server failed to read local addr: {err}");
            return;
        }
    };

    if let Err(err) = session.publish(actual_port) {
        log::warn!("Skipping control server startup: {err}");
        return;
    }

    log::info!(
        "Control server listening on http://127.0.0.1:{} (control_file={})",
        actual_port,
        session.path().display()
    );

    let state = ControlState {
        maa_state,
        app_handle,
        session,
    };

    let app = Router::new()
        .route("/api/maa/state", get(handle_get_maa_state))
        .route("/api/logs", get(handle_get_all_logs))
        .route("/api/system/stop-and-quit", post(handle_stop_and_quit))
        .with_state(state)
        .layer(middleware::from_fn_with_state(
            actual_port,
            control_host_validation_middleware,
        ));

    if let Err(err) = axum::serve(
        listener,
        app.into_make_service_with_connect_info::<SocketAddr>(),
    )
    .await
    {
        log::error!("Control server error: {err}");
    }
}

async fn handle_get_maa_state(
    State(state): State<ControlState>,
    ConnectInfo(peer_addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
) -> impl IntoResponse {
    if let Err(response) = verify_control_request(&state.session, peer_addr.ip(), &headers) {
        return response.into_response();
    }
    match crate::commands::state::get_all_states_impl(&state.maa_state) {
        Ok(states) => Json(states).into_response(),
        Err(err) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": err })),
        )
            .into_response(),
    }
}

async fn handle_get_all_logs(
    State(state): State<ControlState>,
    ConnectInfo(peer_addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
) -> impl IntoResponse {
    if let Err(response) = verify_control_request(&state.session, peer_addr.ip(), &headers) {
        return response.into_response();
    }
    match state.maa_state.log_buffer.lock() {
        Ok(buffer) => Json(buffer.get_all().clone()).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response(),
    }
}

fn run_graceful_stop_blocking(
    maa_state: Arc<MaaState>,
    app_handle: tauri::AppHandle,
    session: Arc<ControlSession>,
) {
    let mut target_ids = Vec::new();
    if !session.instance_id().is_empty() {
        target_ids.push(session.instance_id().to_string());
    }
    if let Ok(instances) = maa_state.instances.lock() {
        for (id, inst) in instances.iter() {
            if inst.tasker.as_ref().is_some_and(|tasker| tasker.running())
                && !target_ids.contains(id)
            {
                target_ids.push(id.clone());
            }
        }
    }
    if let Ok(pretasks) = maa_state.active_pretasks.lock() {
        for (id, &count) in pretasks.iter() {
            if count > 0 && !target_ids.contains(id) {
                target_ids.push(id.clone());
            }
        }
    }

    if let Ok(mut pre_stop) = maa_state.pre_action_stop_requests.lock() {
        for id in &target_ids {
            pre_stop.insert(id.clone());
        }
    }

    for id in &target_ids {
        if let Err(err) = stop_task_impl(&maa_state, id) {
            log::warn!("stop-and-quit stop_task_impl({id}): {err}");
        }
    }

    // 有界等待 Tasker 与活跃 Pretask 子进程均收尾退出，避免遗留孤儿进程。
    let deadline = Instant::now() + Duration::from_secs(3);
    while Instant::now() < deadline {
        let tasker_running = maa_state.instances.lock().ok().is_some_and(|instances| {
            target_ids.iter().any(|id| {
                instances
                    .get(id)
                    .and_then(|inst| inst.tasker.as_ref())
                    .is_some_and(|tasker| tasker.running())
            })
        });
        let pretask_running = maa_state.active_pretasks.lock().ok().is_some_and(|map| {
            target_ids
                .iter()
                .any(|id| map.get(id).copied().unwrap_or(0) > 0)
        });
        if !tasker_running && !pretask_running {
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }

    for id in &target_ids {
        if let Err(err) = stop_agent_sync_impl(&maa_state, id, Duration::from_secs(2)) {
            log::warn!("stop-and-quit stop_agent_sync_impl({id}): {err}");
        }
        if let Err(err) = disconnect_controller_impl(&app_handle, &maa_state, id) {
            log::warn!("stop-and-quit disconnect_controller_impl({id}): {err}");
        }
    }

    crate::mouse_guard::shutdown_server();

    let instance_name =
        (!session.instance_name().is_empty()).then(|| session.instance_name().to_string());
    let _ = automation_contract::finalize_with_report(
        &app_handle,
        FinalizeRunRequest {
            outcome: RunOutcome::Cancelled,
            instance_name,
            started_at: None,
            message: "收到外部 stop-and-quit 停止请求".to_string(),
            failed_tasks: Vec::new(),
            diagnostics_dir: None,
            tasks: Vec::new(),
        },
    );
}

/// `POST /api/system/stop-and-quit`
/// 校验回环地址与 `X-Stop-Token` 后在 `spawn_blocking` 中同步回收任务/Agent/Pretask 并以 130 退出。
async fn handle_stop_and_quit(
    State(state): State<ControlState>,
    ConnectInfo(peer_addr): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
) -> impl IntoResponse {
    if let Err(response) = verify_control_request(&state.session, peer_addr.ip(), &headers) {
        return response.into_response();
    }

    if !automation_contract::try_begin_external_stop() {
        return (
            StatusCode::ACCEPTED,
            Json(serde_json::json!({ "ok": true })),
        )
            .into_response();
    }

    let session = state.session.clone();
    let maa_state = state.maa_state.clone();
    let app_handle = state.app_handle.clone();
    tokio::task::spawn_blocking(move || {
        run_graceful_stop_blocking(maa_state, app_handle, session);
    });

    (
        StatusCode::ACCEPTED,
        Json(serde_json::json!({ "ok": true })),
    )
        .into_response()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn control_guard_enforces_loopback_and_constant_time_token() {
        let loopback = IpAddr::V4(std::net::Ipv4Addr::LOCALHOST);
        let remote = IpAddr::V4(std::net::Ipv4Addr::new(192, 168, 1, 10));
        let session = ControlSession::from_token(
            std::path::PathBuf::from("control.json"),
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".to_string(),
            "inst-1".to_string(),
            "全套日常".to_string(),
        );
        let empty = HeaderMap::new();

        let (status, _) = verify_control_request(&session, remote, &empty).unwrap_err();
        assert_eq!(status, StatusCode::FORBIDDEN);

        let (status, _) = verify_control_request(&session, loopback, &empty).unwrap_err();
        assert_eq!(status, StatusCode::FORBIDDEN);

        let mut bad = HeaderMap::new();
        bad.insert("x-stop-token", "wrong".parse().unwrap());
        let (status, _) = verify_control_request(&session, loopback, &bad).unwrap_err();
        assert_eq!(status, StatusCode::FORBIDDEN);

        let mut good = HeaderMap::new();
        good.insert("x-stop-token", session.stop_token().parse().unwrap());
        assert!(verify_control_request(&session, loopback, &good).is_ok());

        // Host 校验仅允许回环与对应动态端口
        assert!(super::super::is_allowed_host_header("127.0.0.1:45678", false, 45678));
        assert!(super::super::is_allowed_host_header("localhost:45678", false, 45678));
        assert!(!super::super::is_allowed_host_header("evil.example:45678", false, 45678));
        assert!(!super::super::is_allowed_host_header("127.0.0.1:12701", false, 45678));
    }
}
