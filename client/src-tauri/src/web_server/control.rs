//! 外部调度器使用独立的停机令牌，不能借此访问常规 Web API。

use super::WebState;
use crate::automation_contract::{self, ControlSession, FinalizeRunRequest, RunOutcome};
use crate::commands::{
    maa_agent::stop_agent_impl,
    maa_core::{disconnect_controller_impl, stop_task_impl},
};
use axum::{
    extract::State,
    http::{HeaderMap, StatusCode},
    response::IntoResponse,
    Json,
};

fn verify_stop_and_quit_request(
    control_session: Option<&ControlSession>,
    peer_ip: std::net::IpAddr,
    headers: &HeaderMap,
) -> Result<(), (StatusCode, Json<serde_json::Value>)> {
    let Some(session) = control_session else {
        return Err((
            StatusCode::NOT_FOUND,
            Json(serde_json::json!({ "error": "stop-and-quit endpoint is disabled" })),
        ));
    };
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

/// POST /api/system/stop-and-quit
/// 仅启用 `--control-file` 时开放；校验回环来源与 `X-Stop-Token` 后异步优雅停机并以 130 退出。
pub(super) async fn handle_stop_and_quit(
    State(state): State<WebState>,
    axum::extract::ConnectInfo(peer_addr): axum::extract::ConnectInfo<std::net::SocketAddr>,
    headers: HeaderMap,
) -> impl IntoResponse {
    if let Err(response) =
        verify_stop_and_quit_request(state.control_session.as_deref(), peer_addr.ip(), &headers)
    {
        return response.into_response();
    }

    if !automation_contract::try_begin_external_stop() {
        return (
            StatusCode::ACCEPTED,
            Json(serde_json::json!({ "ok": true })),
        )
            .into_response();
    }

    let session = state.control_session.clone().expect("verified above");
    let maa_state = state.maa_state.clone();
    let app_handle = state.app_handle.clone();
    tokio::spawn(async move {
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
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        while std::time::Instant::now() < deadline {
            let any_running = maa_state.instances.lock().ok().is_some_and(|instances| {
                target_ids.iter().any(|id| {
                    instances
                        .get(id)
                        .and_then(|inst| inst.tasker.as_ref())
                        .is_some_and(|tasker| tasker.running())
                })
            });
            if !any_running {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        }
        for id in &target_ids {
            if let Err(err) = stop_agent_impl(&maa_state, id) {
                log::warn!("stop-and-quit stop_agent_impl({id}): {err}");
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
            },
        );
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
    fn stop_and_quit_guard_enforces_enabled_loopback_and_token() {
        let loopback = std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST);
        let remote = std::net::IpAddr::V4(std::net::Ipv4Addr::new(192, 168, 1, 10));
        let headers = HeaderMap::new();

        let (status, _) = verify_stop_and_quit_request(None, loopback, &headers).unwrap_err();
        assert_eq!(status, StatusCode::NOT_FOUND);

        let session = ControlSession::from_token(
            std::path::PathBuf::from("control.json"),
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".to_string(),
            "inst-1".to_string(),
            "全套日常".to_string(),
        );
        let (status, _) =
            verify_stop_and_quit_request(Some(&session), remote, &headers).unwrap_err();
        assert_eq!(status, StatusCode::FORBIDDEN);

        let (status, _) =
            verify_stop_and_quit_request(Some(&session), loopback, &headers).unwrap_err();
        assert_eq!(status, StatusCode::FORBIDDEN);

        let mut bad_headers = HeaderMap::new();
        bad_headers.insert("x-stop-token", "wrong".parse().unwrap());
        let (status, _) =
            verify_stop_and_quit_request(Some(&session), loopback, &bad_headers).unwrap_err();
        assert_eq!(status, StatusCode::FORBIDDEN);

        let mut good_headers = HeaderMap::new();
        good_headers.insert("x-stop-token", session.stop_token().parse().unwrap());
        assert!(verify_stop_and_quit_request(Some(&session), loopback, &good_headers).is_ok());
    }
}
