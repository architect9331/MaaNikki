//! Web 服务器
//!
//! 基于 axum 提供 HTTP API，供浏览器客户端（本机/局域网/公网）访问。
//! 与 Tauri invoke IPC 并列，实现同一套后端状态的双通道访问。

mod control;

#[cfg(not(debug_assertions))]
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU16, Ordering};
use std::sync::{Arc, OnceLock};

use axum::{
    body::Body,
    extract::{
        ws::{Message, WebSocket, WebSocketUpgrade},
        Query, State,
    },
    http::{header, HeaderMap, HeaderValue, Method, Request, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use ring::rand::{SecureRandom, SystemRandom};
#[cfg(not(debug_assertions))]
use rust_embed::RustEmbed;
#[cfg(debug_assertions)]
use tower_http::cors::{AllowOrigin, CorsLayer};

use crate::automation_contract::ControlSession;
use crate::commands::{
    app_config::AppConfigState,
    maa_agent::{start_tasks_impl, stop_agent_impl},
    maa_core::{
        connect_controller_impl, destroy_instance_impl, disconnect_controller_impl,
        find_adb_devices_impl, find_gamescope_instances_impl, find_win32_windows_impl,
        find_wlroots_sockets_impl, get_cached_image_bytes_impl, load_resource_impl,
        override_pipeline_impl, post_click_impl, post_screencap_impl, run_task_impl,
        schedule_release_idle_desktop_controller, stop_task_impl,
    },
    types::{AgentConfig, ControllerConfig, ControllerInfo, MaaState, TaskConfig},
    utils::{emit_callback_event, emit_config_changed, emit_state_changed},
};
use crate::ws_broadcast::WsBroadcast;

/// Web 服务器默认监听端口
pub const DEFAULT_PORT: u16 = 12701;
/// 端口搜索范围上限
const MAX_PORT_ATTEMPTS: u16 = 10;

/// 背景图片最大允许大小（20 MiB）
const MAX_BACKGROUND_IMAGE_BYTES: u64 = 20 * 1024 * 1024;

/// HTTP 通道禁止注入的危险 MXU 自定义动作
const FORBIDDEN_HTTP_PIPELINE_ACTIONS: &[&str] = &[
    "MXU_LAUNCH_ACTION",
    "MXU_POWER_ACTION",
    "MXU_KILLPROC_ACTION",
    "MXU_WEBHOOK_ACTION",
];

/// 会话级 CSPRNG 鉴权令牌（进程生命周期内唯一，32 字节随机十六进制）
static SESSION_TOKEN: OnceLock<String> = OnceLock::new();

fn generate_session_token() -> String {
    let rng = SystemRandom::new();
    let mut bytes = [0u8; 32];
    rng.fill(&mut bytes)
        .expect("CSPRNG failed to generate web session token");
    let mut hex = String::with_capacity(64);
    for byte in bytes {
        use std::fmt::Write as _;
        let _ = write!(hex, "{:02x}", byte);
    }
    hex
}

/// 获取当前进程的 Web 服务器会话鉴权令牌（供 Tauri 主窗口 IPC 与本机 index.html 引导使用）
pub fn get_session_token() -> String {
    SESSION_TOKEN.get_or_init(generate_session_token).clone()
}

/// 常量时间校验会话令牌
fn verify_token(candidate: &str) -> bool {
    let expected = SESSION_TOKEN.get_or_init(generate_session_token).as_bytes();
    let cand = candidate.as_bytes();
    if expected.len() != cand.len() {
        return false;
    }
    let mut diff: u8 = 0;
    for (&a, &b) in expected.iter().zip(cand.iter()) {
        diff |= a ^ b;
    }
    std::hint::black_box(diff) == 0
}

fn extract_header_token(headers: &HeaderMap) -> Option<&str> {
    if let Some(auth) = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
    {
        if let Some((scheme, rest)) = auth.trim().split_once(char::is_whitespace) {
            if scheme.eq_ignore_ascii_case("bearer") {
                let tok = rest.trim();
                if !tok.is_empty() {
                    return Some(tok);
                }
            }
        }
    }
    if let Some(tok) = headers
        .get("x-mxu-token")
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        return Some(tok);
    }
    None
}

fn extract_session_cookie_token(headers: &HeaderMap) -> Option<&str> {
    for val in headers.get_all(header::COOKIE) {
        let Ok(raw) = val.to_str() else {
            continue;
        };
        for pair in raw.split(';') {
            let trimmed = pair.trim();
            if let Some(tok) = trimmed.strip_prefix("mxu_session=") {
                let tok = tok.trim();
                if !tok.is_empty() {
                    return Some(tok);
                }
            }
        }
    }
    None
}

fn has_valid_header_token(headers: &HeaderMap) -> bool {
    extract_header_token(headers).is_some_and(verify_token)
}

fn has_valid_header_or_cookie_token(headers: &HeaderMap) -> bool {
    has_valid_header_token(headers) || extract_session_cookie_token(headers).is_some_and(verify_token)
}

/// 解析 Host 请求头为 `(host, Option<port>)`，拒绝控制字符、userinfo 或路径分隔符。
fn parse_host_header(raw: &str) -> Option<(&str, Option<u16>)> {
    let trimmed = raw.trim();
    if trimmed.is_empty()
        || trimmed.chars().any(|c| c.is_whitespace() || c.is_control())
        || trimmed.contains('@')
        || trimmed.contains('/')
        || trimmed.contains('\\')
    {
        return None;
    }
    if trimmed.starts_with('[') {
        let end = trimmed.find(']')?;
        let host = &trimmed[..=end];
        let rest = &trimmed[end + 1..];
        if rest.is_empty() {
            return Some((host, None));
        }
        let port = rest.strip_prefix(':')?.parse::<u16>().ok()?;
        return Some((host, Some(port)));
    }
    if let Some((host, port_str)) = trimmed.rsplit_once(':') {
        if host.contains(':') || host.is_empty() {
            return None;
        }
        let port = port_str.parse::<u16>().ok()?;
        return Some((host, Some(port)));
    }
    Some((trimmed, None))
}

fn is_valid_rfc1123_hostname(host: &str) -> bool {
    if host.is_empty() || host.len() > 253 {
        return false;
    }
    host.split('.').all(|label| {
        !label.is_empty()
            && label.len() <= 63
            && !label.starts_with('-')
            && !label.ends_with('-')
            && label
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-')
    })
}

/// Anti-DNS-Rebinding Host 头校验：
/// - 仅本机模式只允许 `localhost(:port)?`、`127.0.0.1(:port)?`、`[::1](:port)?`；
/// - 局域网模式额外允许合法 IPv4/IPv6/主机名且端口匹配当前监听端口。
fn is_allowed_host_header(raw_host: &str, allow_lan: bool, expected_port: u16) -> bool {
    let Some((host, port_opt)) = parse_host_header(raw_host) else {
        return false;
    };

    let port_matches = |p: u16| -> bool {
        if expected_port == 0 || p == expected_port {
            return true;
        }
        #[cfg(debug_assertions)]
        if p == 1420 {
            return true;
        }
        false
    };

    let host_lower = host.to_ascii_lowercase();
    if matches!(host_lower.as_str(), "localhost" | "127.0.0.1" | "[::1]") {
        return port_opt.map_or(true, port_matches);
    }

    if !allow_lan {
        return false;
    }

    let valid_host = host.parse::<std::net::Ipv4Addr>().is_ok()
        || host
            .strip_prefix('[')
            .and_then(|s| s.strip_suffix(']'))
            .and_then(|s| s.parse::<std::net::Ipv6Addr>().ok())
            .is_some()
        || is_valid_rfc1123_hostname(host);

    if !valid_host {
        return false;
    }

    if expected_port == 0 {
        return true;
    }
    match port_opt {
        Some(p) => port_matches(p),
        None => expected_port == 80 || expected_port == 443,
    }
}

async fn host_validation_middleware(
    State(allow_lan): State<bool>,
    req: Request<Body>,
    next: Next,
) -> Response {
    let host = req.headers().get(header::HOST).and_then(|v| v.to_str().ok());
    let expected_port = get_actual_port();
    if !host.is_some_and(|h| is_allowed_host_header(h, allow_lan, expected_port)) {
        return (
            StatusCode::FORBIDDEN,
            Json(serde_json::json!({ "error": "Forbidden Host header" })),
        )
            .into_response();
    }
    next.run(req).await
}

/// 允许使用 `mxu_session` HttpOnly Cookie 鉴权的 GET 媒体/图片端点（供 `<img>` 与只读文件代理使用）。
fn is_cookie_auth_allowed_get(path: &str) -> bool {
    path == "/local-file"
        || path == "/background-image"
        || (path.starts_with("/suit-thumbs/")
            && path != "/suit-thumbs/status"
            && path != "/suit-thumbs/sync")
        || (path.starts_with("/maa/instances/") && path.ends_with("/screenshot"))
}

async fn api_auth_middleware(req: Request<Body>, next: Next) -> Response {
    let method = req.method().clone();
    let raw_path = req.uri().path();
    let path = raw_path.strip_prefix("/api").unwrap_or(raw_path);

    // 放行心跳、会话建立端点（内部自行校验令牌）和 WebSocket 升级端点（内部校验令牌与 Origin）
    if (method == Method::GET && (path == "/heartbeat" || path == "/ws"))
        || (method == Method::POST && path == "/auth/session")
    {
        return next.run(req).await;
    }

    if method == Method::OPTIONS {
        return StatusCode::METHOD_NOT_ALLOWED.into_response();
    }

    let authorized = if method == Method::GET && is_cookie_auth_allowed_get(path) {
        has_valid_header_or_cookie_token(req.headers())
    } else {
        has_valid_header_token(req.headers())
    };

    if !authorized {
        return (
            StatusCode::UNAUTHORIZED,
            Json(serde_json::json!({ "error": "Unauthorized" })),
        )
            .into_response();
    }

    next.run(req).await
}

/// 仅在非局域网（本机回环）模式下向 `index.html` 注入会话令牌 `<meta>`；
/// 局域网模式下绝不注入令牌，用户须通过桌面端复制的 `#token=` 配对链接访问。
fn prepare_index_html(raw: &[u8], allow_lan_access: bool) -> Vec<u8> {
    if allow_lan_access {
        return raw.to_vec();
    }
    let html = String::from_utf8_lossy(raw);
    let meta = format!(
        "<meta name=\"mxu-session-token\" content=\"{}\">",
        get_session_token()
    );
    let lower = html.to_ascii_lowercase();
    if let Some(pos) = lower.find("</head>") {
        let mut out = String::with_capacity(html.len() + meta.len());
        out.push_str(&html[..pos]);
        out.push_str(&meta);
        out.push_str(&html[pos..]);
        out.into_bytes()
    } else {
        let mut out = String::with_capacity(html.len() + meta.len());
        out.push_str(&meta);
        out.push_str(&html);
        out.into_bytes()
    }
}

fn index_html_response(raw: &[u8], allow_lan_access: bool) -> Response {
    (
        StatusCode::OK,
        [
            (header::CONTENT_TYPE, "text/html; charset=utf-8"),
            (header::CACHE_CONTROL, "no-store"),
        ],
        prepare_index_html(raw, allow_lan_access),
    )
        .into_response()
}

/// 递归检查 JSON 节点中是否引用了危险 MXU 自定义动作。
fn json_contains_forbidden_action(val: &serde_json::Value) -> Option<&'static str> {
    match val {
        serde_json::Value::String(s) => {
            let trimmed = s.trim();
            FORBIDDEN_HTTP_PIPELINE_ACTIONS
                .iter()
                .copied()
                .find(|forbidden| trimmed.eq_ignore_ascii_case(forbidden))
        }
        serde_json::Value::Array(items) => items.iter().find_map(json_contains_forbidden_action),
        serde_json::Value::Object(map) => {
            for (k, v) in map {
                if let Some(hit) = FORBIDDEN_HTTP_PIPELINE_ACTIONS
                    .iter()
                    .copied()
                    .find(|forbidden| k.trim().eq_ignore_ascii_case(forbidden))
                {
                    return Some(hit);
                }
                if let Some(hit) = json_contains_forbidden_action(v) {
                    return Some(hit);
                }
            }
            None
        }
        _ => None,
    }
}

/// 校验通过 HTTP 传入的 `pipeline_override`，禁止注入高危 MXU 自定义动作。
fn validate_http_pipeline_override(raw: &str) -> Result<(), String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Ok(());
    }
    let parsed: serde_json::Value =
        serde_json::from_str(trimmed).map_err(|_| "pipeline_override 必须为合法 JSON".to_string())?;
    if let Some(action) = json_contains_forbidden_action(&parsed) {
        return Err(format!("HTTP 接口禁止在 pipeline_override 中使用 {}", action));
    }
    Ok(())
}

/// 对 `GET /api/config` 返回的配置剥离/脱敏桌面端专属凭据字段。
fn sanitize_config_for_http_read(config: &mut serde_json::Value) {
    if let Some(settings) = config.get_mut("settings").and_then(|v| v.as_object_mut()) {
        if settings.contains_key("runResultWebhook") {
            settings.insert(
                "runResultWebhook".to_string(),
                serde_json::Value::String(String::new()),
            );
        }
        if let Some(mc) = settings
            .get_mut("mirrorChyan")
            .and_then(|v| v.as_object_mut())
        {
            mc.remove("cdkEncrypted");
            mc.remove("githubPat");
        }
        if let Some(proxy) = settings.get_mut("proxy").and_then(|v| v.as_object_mut()) {
            if let Some(raw_url) = proxy.get("url").and_then(|v| v.as_str()).map(String::from) {
                if !raw_url.is_empty() {
                    proxy.insert(
                        "url".to_string(),
                        serde_json::Value::String(
                            crate::commands::redaction::redact_proxy_url(&raw_url),
                        ),
                    );
                }
            }
        }
    }

    fn clear_encrypted_values(value: &mut serde_json::Value) {
        match value {
            serde_json::Value::Object(map) => {
                for (k, v) in map.iter_mut() {
                    if k == "encryptedValues" {
                        *v = serde_json::Value::Object(serde_json::Map::new());
                    } else {
                        clear_encrypted_values(v);
                    }
                }
            }
            serde_json::Value::Array(items) => {
                for item in items.iter_mut() {
                    clear_encrypted_values(item);
                }
            }
            _ => {}
        }
    }
    clear_encrypted_values(config);
}

/// HTTP `PUT/POST /api/config` 写入时保留桌面端专属配置和加密凭据，防止远程客户端篡改或抹除。
fn merge_http_config_preserving_desktop_fields(
    existing: &serde_json::Value,
    mut incoming: serde_json::Value,
) -> serde_json::Value {
    const PROTECTED_SETTINGS_KEYS: &[&str] = &[
        "backgroundImage",
        "webServerEnabled",
        "allowLanAccess",
        "webServerPort",
        "proxy",
        "runResultWebhook",
    ];

    if let Some(in_settings) = incoming.get_mut("settings").and_then(|v| v.as_object_mut()) {
        let ex_settings = existing.get("settings").and_then(|v| v.as_object());
        for key in PROTECTED_SETTINGS_KEYS {
            if let Some(ex_val) = ex_settings.and_then(|m| m.get(*key)) {
                in_settings.insert((*key).to_string(), ex_val.clone());
            } else {
                in_settings.remove(*key);
            }
        }

        // 保留 settings.mirrorChyan 中的敏感凭据字段
        let ex_mc = ex_settings
            .and_then(|m| m.get("mirrorChyan"))
            .and_then(|v| v.as_object());
        if let Some(in_mc) = in_settings
            .get_mut("mirrorChyan")
            .and_then(|v| v.as_object_mut())
        {
            for secret_key in ["cdkEncrypted", "githubPat"] {
                if let Some(ex_val) = ex_mc.and_then(|m| m.get(secret_key)) {
                    in_mc.insert(secret_key.to_string(), ex_val.clone());
                } else {
                    in_mc.remove(secret_key);
                }
            }
        } else if let Some(ex_mc_val) = ex_settings.and_then(|m| m.get("mirrorChyan")) {
            in_settings.insert("mirrorChyan".to_string(), ex_mc_val.clone());
        }
    }

    // 保留各实例任务选项中的 encryptedValues
    let mut existing_encrypted: std::collections::HashMap<(String, String, String), serde_json::Value> =
        std::collections::HashMap::new();
    if let Some(instances) = existing.get("instances").and_then(|v| v.as_array()) {
        for inst in instances {
            let Some(inst_id) = inst.get("id").and_then(|v| v.as_str()) else {
                continue;
            };
            if let Some(tasks) = inst.get("tasks").and_then(|v| v.as_array()) {
                for task in tasks {
                    let Some(task_id) = task.get("id").and_then(|v| v.as_str()) else {
                        continue;
                    };
                    if let Some(opts) = task.get("optionValues").and_then(|v| v.as_object()) {
                        for (opt_key, opt_val) in opts {
                            if let Some(enc) = opt_val.get("encryptedValues") {
                                existing_encrypted.insert(
                                    (inst_id.to_string(), task_id.to_string(), opt_key.clone()),
                                    enc.clone(),
                                );
                            }
                        }
                    }
                }
            }
        }
    }

    if let Some(instances) = incoming.get_mut("instances").and_then(|v| v.as_array_mut()) {
        for inst in instances {
            let inst_id = inst
                .get("id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            if let Some(tasks) = inst.get_mut("tasks").and_then(|v| v.as_array_mut()) {
                for task in tasks {
                    let task_id = task
                        .get("id")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                    if let Some(opts) = task.get_mut("optionValues").and_then(|v| v.as_object_mut())
                    {
                        for (opt_key, opt_val) in opts.iter_mut() {
                            if let Some(opt_obj) = opt_val.as_object_mut() {
                                let lookup =
                                    (inst_id.clone(), task_id.clone(), opt_key.clone());
                                if let Some(saved) = existing_encrypted.get(&lookup) {
                                    opt_obj.insert("encryptedValues".to_string(), saved.clone());
                                } else {
                                    opt_obj.remove("encryptedValues");
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    incoming
}

/// 校验背景图片二进制魔数是否匹配合法图片格式（PNG / JPEG / GIF / WEBP / BMP）。
fn is_valid_image_magic_bytes(data: &[u8]) -> bool {
    if data.len() >= 8 && &data[..8] == b"\x89PNG\r\n\x1a\n" {
        return true;
    }
    if data.len() >= 3 && data[0] == 0xFF && data[1] == 0xD8 && data[2] == 0xFF {
        return true;
    }
    if data.len() >= 6 && (&data[..6] == b"GIF87a" || &data[..6] == b"GIF89a") {
        return true;
    }
    if data.len() >= 12 && &data[..4] == b"RIFF" && &data[8..12] == b"WEBP" {
        return true;
    }
    if data.len() >= 2 && &data[..2] == b"BM" {
        return true;
    }
    false
}

/// 全局存储 Web 服务器是否已启用（由配置控制）
static WEB_SERVER_ENABLED: AtomicBool = AtomicBool::new(true);

/// 全局存储 Web 服务器实际监听端口（供前端查询）
static ACTUAL_PORT: AtomicU16 = AtomicU16::new(0);

/// 获取 Web 服务器是否已启用
pub fn is_web_server_enabled() -> bool {
    WEB_SERVER_ENABLED.load(Ordering::Relaxed)
}

/// 设置 Web 服务器启用状态
pub fn set_web_server_enabled(value: bool) {
    WEB_SERVER_ENABLED.store(value, Ordering::Relaxed);
}

/// 获取 Web 服务器实际监听端口（0 表示尚未启动或启动失败）
pub fn get_actual_port() -> u16 {
    ACTUAL_PORT.load(Ordering::Relaxed)
}

/// 探测本机局域网 IP（UDP 连接不发送数据，仅通过路由表推导本地地址）
static LOCAL_LAN_IP: OnceLock<Option<String>> = OnceLock::new();

fn detect_local_ip() -> Option<String> {
    let socket = std::net::UdpSocket::bind("0.0.0.0:0").ok()?;
    socket.connect("223.5.5.5:80").ok()?;
    let addr = socket.local_addr().ok()?;
    Some(addr.ip().to_string())
}

pub fn get_local_ip() -> Option<&'static str> {
    LOCAL_LAN_IP.get_or_init(detect_local_ip).as_deref()
}

/// 编译时嵌入的前端构建产物（../dist 目录）
/// release 构建时由 beforeBuildCommand (`pnpm build`) 生成
#[cfg(not(debug_assertions))]
#[derive(RustEmbed)]
#[folder = "../dist"]
struct FrontendAssets;

/// dev 构建中，Vite dev server 的地址（与 tauri.conf.json devUrl 保持一致）
#[cfg(debug_assertions)]
const VITE_DEV_URL: &str = "http://localhost:1420";

#[cfg(debug_assertions)]
fn vite_proxy_client() -> &'static reqwest::Client {
    static CLIENT: OnceLock<reqwest::Client> = OnceLock::new();
    CLIENT.get_or_init(|| {
        reqwest::Client::builder()
            .timeout(std::time::Duration::from_secs(10))
            .build()
            .expect("failed to build vite proxy client")
    })
}

/// dev 模式专用：将前端静态资源请求反向代理到 Vite dev server，
/// 从而获得实时 HMR 而无需重新编译 Rust。
#[cfg(debug_assertions)]
async fn serve_vite_proxy(allow_lan_access: bool, uri: axum::http::Uri) -> Response {
    let path = uri.path_and_query().map(|pq| pq.as_str()).unwrap_or("/");
    let url = format!("{}{}", VITE_DEV_URL, path);

    match vite_proxy_client().get(&url).send().await {
        Ok(resp) => {
            let status = axum::http::StatusCode::from_u16(resp.status().as_u16())
                .unwrap_or(axum::http::StatusCode::OK);
            let content_type = resp
                .headers()
                .get(reqwest::header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok())
                .unwrap_or("application/octet-stream")
                .to_string();
            let body = resp.bytes().await.unwrap_or_default().to_vec();
            if status == StatusCode::OK
                && content_type.to_ascii_lowercase().starts_with("text/html")
            {
                return index_html_response(&body, allow_lan_access);
            }
            (status, [(header::CONTENT_TYPE, content_type)], body).into_response()
        }
        Err(_) => {
            // Vite dev server 尚未就绪时返回自动刷新页面
            (
                StatusCode::SERVICE_UNAVAILABLE,
                [(header::CONTENT_TYPE, "text/html; charset=utf-8")],
                b"<html><body><p>Waiting for Vite dev server...</p>\
                  <script>setTimeout(()=>location.reload(),2000)</script></body></html>"
                    .to_vec(),
            )
                .into_response()
        }
    }
}

fn mime_from_extension(ext: &str) -> &'static str {
    match ext {
        "html" | "htm" => "text/html; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "js" | "mjs" => "application/javascript; charset=utf-8",
        "json" | "jsonc" => "application/json; charset=utf-8",
        "txt" => "text/plain; charset=utf-8",
        "md" => "text/markdown; charset=utf-8",
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "svg" => "image/svg+xml",
        "ico" => "image/x-icon",
        "bmp" => "image/bmp",
        "woff" => "font/woff",
        "woff2" => "font/woff2",
        "ttf" => "font/ttf",
        "wasm" => "application/wasm",
        _ => "application/octet-stream",
    }
}

#[cfg(not(debug_assertions))]
fn guess_mime(path: &str) -> &'static str {
    mime_from_extension(path.rsplit('.').next().unwrap_or(""))
}

/// 从内嵌资源提供前端文件，支持 SPA 路由回退（未匹配路径返回 index.html）
#[cfg(not(debug_assertions))]
async fn serve_embedded(allow_lan_access: bool, uri: axum::http::Uri) -> Response {
    let path = uri.path().trim_start_matches('/');
    let path = if path.is_empty() { "index.html" } else { path };

    if path == "index.html" {
        if let Some(file) = FrontendAssets::get("index.html") {
            return index_html_response(&file.data, allow_lan_access);
        }
        return StatusCode::NOT_FOUND.into_response();
    }

    if let Some(file) = FrontendAssets::get(path) {
        return (
            StatusCode::OK,
            [(header::CONTENT_TYPE, guess_mime(path))],
            file.data.into_owned(),
        )
            .into_response();
    }

    // SPA fallback: 非文件路径一律返回 index.html，由前端路由接管
    if let Some(file) = FrontendAssets::get("index.html") {
        return index_html_response(&file.data, allow_lan_access);
    }

    StatusCode::NOT_FOUND.into_response()
}

#[cfg(not(debug_assertions))]
#[derive(Clone)]
struct ExternalDistState {
    dist_dir: PathBuf,
    allow_lan_access: bool,
}

/// 从外部 `dist/` 目录提供前端资源，统一对 `index.html` 施加 `Cache-Control: no-store` 与本机令牌注入。
#[cfg(not(debug_assertions))]
async fn serve_external_dist(dist_state: ExternalDistState, uri: axum::http::Uri) -> Response {
    let rel = uri.path().trim_start_matches('/');
    let index_path = dist_state.dist_dir.join("index.html");

    if rel.is_empty() || rel == "index.html" {
        return match std::fs::read(&index_path) {
            Ok(bytes) => index_html_response(&bytes, dist_state.allow_lan_access),
            Err(_) => StatusCode::NOT_FOUND.into_response(),
        };
    }

    if !rel.contains('\0') && !rel.contains('\\') {
        if let Ok(canon) =
            crate::commands::utils::canonical_subpath(&dist_state.dist_dir, std::path::Path::new(rel))
        {
            if canon.is_file() {
                if let Ok(bytes) = std::fs::read(&canon) {
                    let ext = canon.extension().and_then(|e| e.to_str()).unwrap_or("");
                    return (
                        StatusCode::OK,
                        [(header::CONTENT_TYPE, mime_from_extension(ext))],
                        bytes,
                    )
                        .into_response();
                }
            }
        }
    }

    // SPA fallback
    match std::fs::read(&index_path) {
        Ok(bytes) => index_html_response(&bytes, dist_state.allow_lan_access),
        Err(_) => StatusCode::NOT_FOUND.into_response(),
    }
}

/// axum 应用共享状态
#[derive(Clone)]
struct WebState {
    app_config: Arc<AppConfigState>,
    maa_state: Arc<MaaState>,
    app_handle: tauri::AppHandle,
    ws_broadcast: Arc<WsBroadcast>,
    control_session: Option<Arc<ControlSession>>,
}

/// 启动 Web 服务器（在独立的 tokio 任务中运行，不阻塞 Tauri 启动）
///
/// `allow_lan_access` 为 true 时绑定 0.0.0.0（局域网可访问），否则绑定 127.0.0.1（仅本机）。
/// 传入 `control_session` 时强制仅绑定 127.0.0.1，并在绑定端口后原子写入控制文件。
pub async fn start_web_server(
    app_config: Arc<AppConfigState>,
    maa_state: Arc<MaaState>,
    app_handle: tauri::AppHandle,
    ws_broadcast: Arc<WsBroadcast>,
    port: u16,
    allow_lan_access: bool,
    control_session: Option<Arc<ControlSession>>,
) {
    let allow_lan_access = allow_lan_access && control_session.is_none();
    let state = WebState {
        app_config,
        maa_state,
        app_handle,
        ws_broadcast,
        control_session: control_session.clone(),
    };

    // 启动前即初始化会话令牌
    let _ = get_session_token();

    // API 路由
    let api_routes = Router::new()
        // 会话认证（换取 HttpOnly SameSite=Strict Cookie，供 <img> 与 WS 使用）
        .route("/auth/session", post(handle_create_session))
        // 配置 & 接口
        .route("/interface", get(handle_get_interface))
        .route("/account-state", get(handle_get_account_state))
        .route("/adventure-report", get(handle_get_adventure_report))
        .route(
            "/pearpal/map-resources",
            get(handle_get_pearpal_map_resources),
        )
        .route(
            "/wardrobe-scoring",
            get(handle_get_wardrobe_scoring).put(handle_save_wardrobe_scoring),
        )
        .route(
            "/infinite-heart",
            get(handle_get_infinite_heart).put(handle_save_infinite_heart_overrides),
        )
        .route("/suit-thumbs/status", get(handle_get_suit_thumbs_status))
        .route(
            "/suit-thumbs/sync",
            axum::routing::post(handle_sync_suit_thumbs),
        )
        .route("/suit-thumbs/:key", get(handle_get_suit_thumb))
        .route(
            "/config",
            get(handle_get_config)
                .put(handle_put_config)
                .post(handle_put_config),
        )
        .route("/background-image", get(handle_get_background_image))
        // WebSocket 实时推送
        .route("/ws", get(handle_ws_upgrade))
        // Maa 状态查询
        .route("/maa/state", get(handle_get_maa_state))
        .route("/maa/initialized", get(handle_get_maa_initialized))
        // Maa 设备扫描
        .route("/maa/devices", get(handle_get_adb_devices))
        .route("/maa/windows", get(handle_get_win32_windows))
        .route("/maa/wlroots-sockets", get(handle_get_wlroots_sockets))
        .route(
            "/maa/gamescope-instances",
            get(handle_get_gamescope_instances),
        )
        // Maa 实例管理
        .route(
            "/maa/instances/:id",
            axum::routing::put(handle_create_instance).delete(handle_destroy_instance),
        )
        // Maa 实例操作（通过 instance_id 路径参数）
        .route(
            "/maa/instances/:id/connect",
            axum::routing::post(handle_connect_controller),
        )
        .route(
            "/maa/instances/:id/disconnect",
            axum::routing::post(handle_disconnect_controller),
        )
        .route(
            "/maa/instances/:id/resource/load",
            axum::routing::post(handle_load_resource),
        )
        .route(
            "/maa/instances/:id/tasks/run",
            axum::routing::post(handle_run_task),
        )
        .route(
            "/maa/instances/:id/tasks/start",
            axum::routing::post(handle_start_tasks),
        )
        .route(
            "/maa/instances/:id/tasks/stop",
            axum::routing::post(handle_stop_task),
        )
        .route(
            "/maa/instances/:id/tasks/:task_id/pipeline",
            axum::routing::post(handle_override_pipeline),
        )
        .route(
            "/maa/instances/:id/agent/stop",
            axum::routing::post(handle_stop_agent),
        )
        .route(
            "/maa/instances/:id/click",
            axum::routing::post(handle_post_click),
        )
        .route("/maa/instances/:id/screenshot", get(handle_get_screenshot))
        .route(
            "/maa/instances/:id/screenshot/subscribe",
            axum::routing::post(handle_screenshot_subscribe),
        )
        .route(
            "/maa/instances/:id/screenshot/unsubscribe",
            axum::routing::post(handle_screenshot_unsubscribe),
        )
        // 运行日志（跨刷新持久化）
        .route("/logs", get(handle_get_all_logs))
        .route(
            "/logs/:id",
            axum::routing::post(handle_push_log).delete(handle_clear_instance_logs),
        )
        // 心跳
        .route("/heartbeat", get(handle_heartbeat))
        // 系统信息
        .route("/system/is-elevated", get(handle_is_elevated))
        .route(
            "/system/restart-as-admin",
            axum::routing::post(handle_restart_as_admin),
        )
        // 本地文件代理（浏览器通过此端点访问 exe 目录下的公开资源文件）
        .route("/local-file", get(handle_serve_local_file))
        .layer(middleware::from_fn(api_auth_middleware))
        // 仅此端点使用独立的回环地址和 X-Stop-Token 校验，仍受外层 Host 校验保护。
        .route("/system/stop-and-quit", post(control::handle_stop_and_quit))
        .with_state(state);

    // 主路由：API + 静态前端页面
    let mut app: Router = Router::new().nest("/api", api_routes);

    // dev 构建：反向代理到 Vite dev server，实现实时 HMR
    #[cfg(debug_assertions)]
    {
        log::info!(
            "Web server [dev]: proxying frontend to Vite dev server at {}",
            VITE_DEV_URL
        );
        app = app.fallback(move |uri: axum::http::Uri| serve_vite_proxy(allow_lan_access, uri));
    }

    // release 构建：优先从 exe 同目录的 dist/ 提供前端页面（方便热更新前端），
    // 否则使用编译时内嵌的前端资源
    #[cfg(not(debug_assertions))]
    {
        let exe_dir = std::env::current_exe()
            .ok()
            .and_then(|p| p.parent().map(|d| d.to_path_buf()));

        let has_external_dist = exe_dir
            .as_ref()
            .map(|dir| dir.join("dist").exists())
            .unwrap_or(false);

        if has_external_dist {
            let dist_dir = exe_dir.unwrap().join("dist");
            log::info!("Web server: serving static files from {:?}", dist_dir);
            let dist_state = ExternalDistState {
                dist_dir,
                allow_lan_access,
            };
            app = app.fallback(move |uri: axum::http::Uri| {
                serve_external_dist(dist_state.clone(), uri)
            });
        } else {
            log::info!("Web server: serving embedded frontend assets");
            app = app.fallback(move |uri: axum::http::Uri| serve_embedded(allow_lan_access, uri));
        }
    }

    // Anti-DNS-Rebinding Host 头校验覆盖全部路由
    let app = app.layer(middleware::from_fn_with_state(
        allow_lan_access,
        host_validation_middleware,
    ));

    // dev 构建仅允许 Vite dev server (localhost:1420 / 127.0.0.1:1420) 跨域访问；
    // release 构建不启用任何宽松 CORS，由浏览器同源策略（SOP）拦截全部跨站读写。
    #[cfg(debug_assertions)]
    let app = {
        let cors = CorsLayer::new()
            .allow_origin(AllowOrigin::list([
                HeaderValue::from_static("http://localhost:1420"),
                HeaderValue::from_static("http://127.0.0.1:1420"),
            ]))
            .allow_methods([Method::GET, Method::POST, Method::PUT, Method::DELETE])
            .allow_headers([
                header::CONTENT_TYPE,
                header::AUTHORIZATION,
                header::HeaderName::from_static("x-mxu-token"),
            ])
            .allow_credentials(true);
        app.layer(cors)
    };

    let bind_host = if allow_lan_access {
        "0.0.0.0"
    } else {
        "127.0.0.1"
    };

    // 端口绑定策略：
    // 1. 先对默认端口重试几次（处理开发热重载时旧进程尚未退出的瞬态冲突）
    // 2. 若仍失败，尝试后续端口（port+1, port+2, ...）
    let listener = {
        let mut result = None;

        // Phase 1: 重试默认端口（最多 3 次，间隔 1s）
        for attempt in 0..3 {
            let addr = format!("{}:{}", bind_host, port);
            match tokio::net::TcpListener::bind(&addr).await {
                Ok(l) => {
                    result = Some((l, port));
                    break;
                }
                Err(e) => {
                    log::warn!(
                        "Web server bind attempt {}/3 on port {}: {}, retrying in 1s...",
                        attempt + 1,
                        port,
                        e
                    );
                    tokio::time::sleep(std::time::Duration::from_secs(1)).await;
                }
            }
        }

        // Phase 2: 默认端口不可用，尝试递增端口
        if result.is_none() {
            for offset in 1..MAX_PORT_ATTEMPTS {
                let Some(try_port) = port.checked_add(offset) else {
                    break;
                };
                let addr = format!("{}:{}", bind_host, try_port);
                match tokio::net::TcpListener::bind(&addr).await {
                    Ok(l) => {
                        result = Some((l, try_port));
                        break;
                    }
                    Err(e) => {
                        log::warn!("Web server port {} unavailable: {}", try_port, e);
                    }
                }
            }
        }

        result
    };

    match listener {
        Some((listener, actual_port)) => {
            ACTUAL_PORT.store(actual_port, Ordering::Relaxed);
            if actual_port != port {
                log::info!(
                    "Web server listening on http://{}:{} (fallback from default port {})",
                    bind_host,
                    actual_port,
                    port
                );
            } else {
                log::info!(
                    "Web server listening on http://{}:{}",
                    bind_host,
                    actual_port
                );
            }
            if let Some(session) = control_session.as_deref() {
                if let Err(err) = session.publish(actual_port) {
                    log::error!("写入控制文件失败: {err}");
                }
            }
            if let Err(e) = axum::serve(
                listener,
                app.into_make_service_with_connect_info::<std::net::SocketAddr>(),
            )
            .await
            {
                log::error!("Web server error: {}", e);
            }
        }
        None => {
            log::error!(
                "Web server failed to bind on any port in range {}-{}",
                port,
                port.saturating_add(MAX_PORT_ATTEMPTS - 1)
            );
        }
    }
}

// ============================================================================
// 会话认证处理
// ============================================================================

/// POST /api/auth/session
/// 校验 `Authorization: Bearer <token>` 或 `X-MXU-Token: <token>`，下发 `HttpOnly; SameSite=Strict` 会话 Cookie。
async fn handle_create_session(headers: HeaderMap) -> Response {
    let Some(token) = extract_header_token(&headers) else {
        return (
            StatusCode::UNAUTHORIZED,
            Json(serde_json::json!({ "error": "Unauthorized" })),
        )
            .into_response();
    };
    if !verify_token(token) {
        return (
            StatusCode::UNAUTHORIZED,
            Json(serde_json::json!({ "error": "Unauthorized" })),
        )
            .into_response();
    }

    let cookie = format!(
        "mxu_session={}; HttpOnly; SameSite=Strict; Path=/api",
        get_session_token()
    );
    let mut resp = (StatusCode::OK, Json(serde_json::json!({ "ok": true }))).into_response();
    if let Ok(val) = HeaderValue::from_str(&cookie) {
        resp.headers_mut().insert(header::SET_COOKIE, val);
    }
    resp.headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    resp
}

// ============================================================================
// WebSocket 处理
// ============================================================================

#[derive(serde::Deserialize, Default)]
struct WsAuthQuery {
    token: Option<String>,
}

/// GET /api/ws
/// WebSocket 升级入口；要求严格 Origin 校验与有效会话令牌（Cookie / `?token=` / Bearer 头）。
async fn handle_ws_upgrade(
    ws: WebSocketUpgrade,
    State(state): State<WebState>,
    Query(query): Query<WsAuthQuery>,
    headers: HeaderMap,
) -> Response {
    if !is_valid_ws_origin(&headers) {
        return StatusCode::FORBIDDEN.into_response();
    }

    let token_ok = has_valid_header_or_cookie_token(&headers)
        || query.token.as_deref().is_some_and(verify_token);
    if !token_ok {
        return StatusCode::UNAUTHORIZED.into_response();
    }

    ws.on_upgrade(move |socket| handle_ws_connection(socket, state))
        .into_response()
}

fn is_valid_ws_origin(headers: &HeaderMap) -> bool {
    let Some(origin) = headers.get(header::ORIGIN).and_then(|v| v.to_str().ok()) else {
        // 非浏览器客户端通常不带 Origin，但仍须通过上方令牌校验
        return true;
    };
    let Some(host) = headers.get(header::HOST).and_then(|v| v.to_str().ok()) else {
        return false;
    };
    let Some(authority) = origin
        .parse::<axum::http::Uri>()
        .ok()
        .and_then(|uri| uri.authority().map(|a| a.as_str().to_string()))
    else {
        return false;
    };
    if authority.eq_ignore_ascii_case(host) {
        return true;
    }
    #[cfg(debug_assertions)]
    if authority.eq_ignore_ascii_case("localhost:1420")
        || authority.eq_ignore_ascii_case("127.0.0.1:1420")
    {
        return true;
    }
    false
}

/// 每个 WebSocket 连接的处理循环
///
/// - 将 broadcast channel 中的事件序列化为 JSON 文本帧后发送
/// - 每 30 秒发送一次 Ping 保活
/// - 客户端断开或发送 Close 帧后退出
async fn handle_ws_connection(mut socket: WebSocket, state: WebState) {
    let mut rx = state.ws_broadcast.subscribe();
    let mut ping_interval = tokio::time::interval(std::time::Duration::from_secs(30));
    // 跳过第一次立即触发
    ping_interval.tick().await;

    loop {
        tokio::select! {
            // 从 broadcast channel 收到事件后转发给客户端
            result = rx.recv() => {
                match result {
                    Ok(event) => {
                        match serde_json::to_string(&event) {
                            Ok(json) => {
                                if socket.send(Message::Text(json.into())).await.is_err() {
                                    break; // 客户端已断开
                                }
                            }
                            Err(e) => {
                                log::warn!("WS: failed to serialize event: {}", e);
                            }
                        }
                    }
                    Err(tokio::sync::broadcast::error::RecvError::Lagged(n)) => {
                        // 消费过慢，跳过了 n 条消息
                        log::warn!("WS client lagged, skipped {} events", n);
                    }
                    Err(tokio::sync::broadcast::error::RecvError::Closed) => {
                        break; // 广播器已关闭（应用退出）
                    }
                }
            }
            // 发送心跳 Ping
            _ = ping_interval.tick() => {
                if socket.send(Message::Ping(vec![].into())).await.is_err() {
                    break;
                }
            }
            // 接收客户端消息（主要用于检测断开）
            msg = socket.recv() => {
                match msg {
                    Some(Ok(Message::Close(_))) | None => break,
                    Some(Ok(Message::Pong(_))) => {} // 忽略 Pong
                    Some(Ok(_)) => {}                // 忽略其他客户端消息
                    Some(Err(_)) => break,
                }
            }
        }
    }
}

// ============================================================================
// API Handlers
// ============================================================================

/// GET /api/interface
/// 返回已处理的 interface.json 内容、翻译文件及路径信息
async fn handle_get_interface(State(state): State<WebState>) -> impl IntoResponse {
    let (pi, translations, base_path, data_path) = match (
        state.app_config.project_interface.lock(),
        state.app_config.translations.lock(),
        state.app_config.base_path.lock(),
        state.app_config.data_path.lock(),
    ) {
        (Ok(pi), Ok(translations), Ok(base_path), Ok(data_path)) => (
            pi.clone(),
            translations.clone(),
            base_path.clone(),
            data_path.clone(),
        ),
        _ => {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(serde_json::json!({ "error": "读取 interface 状态失败" })),
            )
                .into_response();
        }
    };

    match pi {
        Some(interface) => Json(serde_json::json!({
            "interface": interface,
            "translations": translations,
            "basePath": base_path,
            "dataPath": data_path,
            "webServerPort": get_actual_port(),
            "backendOS": std::env::consts::OS,
            "backendArch": std::env::consts::ARCH,
        }))
        .into_response(),
        None => (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(serde_json::json!({ "error": "interface.json 尚未加载" })),
        )
            .into_response(),
    }
}

/// GET /api/config
/// 返回当前 MXU 配置（对桌面端专属凭据字段进行脱敏）
async fn handle_get_config(State(state): State<WebState>) -> impl IntoResponse {
    let mut config = match state.app_config.config.lock() {
        Ok(config) => config.clone(),
        Err(_) => {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(serde_json::json!({ "error": "读取配置状态失败" })),
            )
                .into_response();
        }
    };
    sanitize_config_for_http_read(&mut config);
    Json(config).into_response()
}

/// PUT/POST /api/config
/// 更新配置：保留服务端桌面专属字段后写入内存 + 持久化到磁盘 + 广播 ConfigChanged 给所有 WS 客户端
async fn handle_put_config(
    State(state): State<WebState>,
    Json(new_config): Json<serde_json::Value>,
) -> impl IntoResponse {
    let existing = match state.app_config.config.lock() {
        Ok(config) => config.clone(),
        Err(_) => {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(serde_json::json!({ "error": "读取配置状态失败" })),
            )
                .into_response();
        }
    };
    let merged = merge_http_config_preserving_desktop_fields(&existing, new_config);
    match state.app_config.save_config(merged) {
        Ok(()) => {
            // 通知所有客户端（WS 浏览器 + Tauri 桌面端）配置已变更
            emit_config_changed(&state.app_handle);
            (StatusCode::OK, Json(serde_json::json!({ "ok": true }))).into_response()
        }
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// GET /api/maa/state
/// 返回所有 Maa 实例状态快照（与 maa_get_all_states invoke 命令返回格式相同）
async fn handle_get_maa_state(State(state): State<WebState>) -> impl IntoResponse {
    match crate::commands::state::get_all_states_impl(&state.maa_state) {
        Ok(states) => Json(states).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// GET /api/maa/initialized
/// 返回 Maa 库初始化状态及版本号
async fn handle_get_maa_initialized(State(state): State<WebState>) -> impl IntoResponse {
    let version = match crate::commands::maa_library::initialized_version(&state.maa_state) {
        Ok(version) => version,
        Err(error) => {
            log::error!(
                "Failed to read MaaFramework initialization state: {}",
                error
            );
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(serde_json::json!({ "error": "读取 Maa 初始化状态失败" })),
            )
                .into_response();
        }
    };
    let initialized = version.is_some();

    Json(serde_json::json!({
        "initialized": initialized,
        "version": version,
    }))
    .into_response()
}

// ============================================================================
// Phase 2: Maa 操作端点
// ============================================================================

/// GET /api/maa/devices
/// 扫描并返回 ADB 设备列表（会更新 MaaState 缓存）
async fn handle_get_adb_devices(State(state): State<WebState>) -> impl IntoResponse {
    match find_adb_devices_impl(state.maa_state).await {
        Ok(devices) => Json(serde_json::to_value(&devices).unwrap_or_default()).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// GET /api/maa/windows
/// 扫描并返回 Win32 窗口列表（可选 class_regex / window_regex 过滤参数）
async fn handle_get_win32_windows(
    State(state): State<WebState>,
    axum::extract::Query(params): axum::extract::Query<std::collections::HashMap<String, String>>,
) -> impl IntoResponse {
    let class_regex = params.get("class_regex").cloned();
    let window_regex = params.get("window_regex").cloned();

    match find_win32_windows_impl(state.maa_state, class_regex, window_regex).await {
        Ok(windows) => Json(serde_json::to_value(&windows).unwrap_or_default()).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// GET /api/maa/wlroots-sockets
/// 扫描并返回 WlRoots socket 列表（会更新 MaaState 缓存）
async fn handle_get_wlroots_sockets(State(state): State<WebState>) -> impl IntoResponse {
    match find_wlroots_sockets_impl(state.maa_state).await {
        Ok(sockets) => Json(serde_json::to_value(&sockets).unwrap_or_default()).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// GET /api/maa/gamescope-instances
/// 扫描并返回 gamescope 实例列表（会更新 MaaState 缓存）
async fn handle_get_gamescope_instances(State(state): State<WebState>) -> impl IntoResponse {
    match find_gamescope_instances_impl(state.maa_state).await {
        Ok(instances) => Json(serde_json::to_value(&instances).unwrap_or_default()).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// PUT /api/maa/instances/:id
/// 创建实例（幂等）
async fn handle_create_instance(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
) -> impl IntoResponse {
    ensure_instance_exists(&state.maa_state, &instance_id);
    Json(serde_json::json!({ "ok": true })).into_response()
}

/// DELETE /api/maa/instances/:id
/// 销毁实例
async fn handle_destroy_instance(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
) -> impl IntoResponse {
    match destroy_instance_impl(&state.maa_state, &instance_id) {
        Ok(()) => Json(serde_json::json!({ "ok": true })).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// 确保指定实例存在，不存在则自动创建
fn ensure_instance_exists(maa_state: &Arc<MaaState>, instance_id: &str) {
    if let Ok(mut instances) = maa_state.instances.lock() {
        instances
            .entry(instance_id.to_string())
            .or_insert_with(crate::commands::types::InstanceRuntime::default);
    }
}

/// POST /api/maa/instances/:id/connect
/// 连接控制器；自动创建不存在的实例
async fn handle_connect_controller(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
    Json(config): Json<ControllerConfig>,
) -> impl IntoResponse {
    ensure_instance_exists(&state.maa_state, &instance_id);

    let app_handle = state.app_handle.clone();
    let on_event = Arc::new(move |msg: &str, detail: &str| {
        emit_callback_event(&app_handle, msg, detail);
    });

    match connect_controller_impl(state.maa_state, instance_id.clone(), config, on_event).await {
        Ok(conn_id) => {
            emit_state_changed(&state.app_handle, &instance_id, "connected");
            Json(serde_json::json!({ "connId": conn_id })).into_response()
        }
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// POST /api/maa/instances/:id/resource/load
/// 加载资源（异步，通过 WebSocket 回调通知完成状态）
/// Body: `{ "paths": ["/path/to/resource"] }`
async fn handle_load_resource(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
    Json(body): Json<serde_json::Value>,
) -> impl IntoResponse {
    ensure_instance_exists(&state.maa_state, &instance_id);

    let paths: Vec<String> = match body.get("paths").and_then(|v| v.as_array()) {
        Some(arr) => arr
            .iter()
            .filter_map(|v| v.as_str().map(String::from))
            .collect(),
        None => {
            return (
                StatusCode::BAD_REQUEST,
                Json(serde_json::json!({ "error": "missing 'paths' array" })),
            )
                .into_response();
        }
    };

    let app_handle = state.app_handle.clone();
    let on_event: Arc<dyn Fn(&str, &str) + Send + Sync + 'static> =
        Arc::new(move |msg: &str, detail: &str| {
            emit_callback_event(&app_handle, msg, detail);
        });

    match load_resource_impl(
        &state.maa_state,
        &instance_id,
        &paths,
        on_event,
        Some(&state.app_handle),
    ) {
        Ok(res_ids) => {
            emit_state_changed(&state.app_handle, &instance_id, "resource-loading");
            Json(serde_json::json!({ "resIds": res_ids })).into_response()
        }
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// POST /api/maa/instances/:id/tasks/run
/// 运行一批任务（不启动 agent，适用于已连接的实例）
/// Body: `[{"entry": "TaskName", "pipelineOverride": "{}", "selected_task_id": "..." }]`
async fn handle_run_task(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
    Json(tasks): Json<Vec<TaskConfig>>,
) -> impl IntoResponse {
    for task in &tasks {
        if let Err(err) = validate_http_pipeline_override(&task.pipeline_override) {
            return (StatusCode::FORBIDDEN, Json(serde_json::json!({ "error": err })))
                .into_response();
        }
    }

    let mut task_ids = Vec::new();
    let maa = state.maa_state;

    for task in &tasks {
        match run_task_impl(
            &state.app_handle,
            &maa,
            &instance_id,
            &task.entry,
            &task.pipeline_override,
            task.selected_task_id.as_deref(),
        ) {
            Ok(id) => task_ids.push(id),
            Err(e) => {
                return (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    Json(serde_json::json!({ "error": e })),
                )
                    .into_response();
            }
        }
    }

    emit_state_changed(&state.app_handle, &instance_id, "task-started");

    Json(serde_json::json!({ "taskIds": task_ids })).into_response()
}

/// POST /api/maa/instances/:id/tasks/start 请求体
#[derive(serde::Deserialize)]
struct StartTasksRequest {
    tasks: Vec<TaskConfig>,
    #[serde(default)]
    agent_configs: Option<Vec<AgentConfig>>,
    #[serde(default)]
    cwd: Option<String>,
    #[serde(default)]
    tcp_compat_mode: Option<bool>,
    #[serde(default)]
    pi_envs: Option<std::collections::HashMap<String, String>>,
    #[serde(default)]
    reset_state: Option<bool>,
    /// 当前 controller 描述，仅用于遥测埋点
    #[serde(default)]
    controller_info: Option<ControllerInfo>,
}

/// POST /api/maa/instances/:id/tasks/start
/// 启动任务（支持 Agent），与 Tauri invoke `maa_start_tasks` 使用同一套实现
async fn handle_start_tasks(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
    Json(body): Json<StartTasksRequest>,
) -> impl IntoResponse {
    for task in &body.tasks {
        if let Err(err) = validate_http_pipeline_override(&task.pipeline_override) {
            return (StatusCode::FORBIDDEN, Json(serde_json::json!({ "error": err })))
                .into_response();
        }
    }

    ensure_instance_exists(&state.maa_state, &instance_id);

    let cwd = match body.cwd {
        Some(cwd) => cwd,
        None => match state.app_config.base_path.lock() {
            Ok(base_path) => base_path.clone(),
            Err(_) => {
                return (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    Json(serde_json::json!({ "error": "读取基础路径失败" })),
                )
                    .into_response();
            }
        },
    };

    match start_tasks_impl(
        state.app_handle,
        &state.maa_state,
        &state.app_config,
        instance_id,
        body.tasks,
        body.agent_configs,
        cwd,
        body.tcp_compat_mode.unwrap_or(false),
        body.pi_envs,
        body.reset_state.unwrap_or(true),
        body.controller_info,
    )
    .await
    {
        Ok(task_ids) => Json(serde_json::json!({ "taskIds": task_ids })).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// POST /api/maa/instances/:id/tasks/stop
/// 停止当前实例的任务
async fn handle_stop_task(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
) -> impl IntoResponse {
    match stop_task_impl(&state.maa_state, &instance_id) {
        Ok(()) => {
            emit_state_changed(&state.app_handle, &instance_id, "task-stopped");
            schedule_release_idle_desktop_controller(
                &state.app_handle,
                &state.maa_state,
                &instance_id,
            );
            Json(serde_json::json!({ "ok": true })).into_response()
        }
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// POST /api/maa/instances/:id/tasks/:task_id/pipeline 请求体
#[derive(serde::Deserialize)]
#[serde(rename_all = "camelCase")]
struct OverridePipelineRequest {
    pipeline_override: String,
}

/// POST /api/maa/instances/:id/tasks/:task_id/pipeline
/// 覆盖已提交任务的 Pipeline 配置，与 Tauri invoke `maa_override_pipeline` 使用同一套实现
async fn handle_override_pipeline(
    State(state): State<WebState>,
    axum::extract::Path((instance_id, task_id)): axum::extract::Path<(String, i64)>,
    Json(body): Json<OverridePipelineRequest>,
) -> impl IntoResponse {
    if let Err(err) = validate_http_pipeline_override(&body.pipeline_override) {
        return (StatusCode::FORBIDDEN, Json(serde_json::json!({ "error": err }))).into_response();
    }

    match override_pipeline_impl(
        &state.maa_state,
        &instance_id,
        task_id,
        &body.pipeline_override,
    ) {
        Ok(success) => Json(serde_json::json!({ "success": success })).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// POST /api/maa/instances/:id/agent/stop
async fn handle_disconnect_controller(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
) -> impl IntoResponse {
    match disconnect_controller_impl(&state.app_handle, &state.maa_state, &instance_id) {
        Ok(()) => Json(serde_json::json!({ "ok": true })).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// 停止 Agent 并断开连接，与 Tauri invoke `maa_stop_agent` 使用同一套实现
async fn handle_stop_agent(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
) -> impl IntoResponse {
    match stop_agent_impl(&state.maa_state, &instance_id) {
        Ok(()) => {
            schedule_release_idle_desktop_controller(
                &state.app_handle,
                &state.maa_state,
                &instance_id,
            );
            Json(serde_json::json!({ "ok": true })).into_response()
        }
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// POST /api/maa/instances/:id/click
///
/// Body: `{ "x": 100, "y": 200 }`
#[derive(serde::Deserialize)]
struct PostClickRequest {
    x: i32,
    y: i32,
}

async fn handle_post_click(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
    body: Result<Json<PostClickRequest>, axum::extract::rejection::JsonRejection>,
) -> impl IntoResponse {
    let body = match body {
        Ok(Json(b)) => b,
        Err(err) => {
            return (
                StatusCode::BAD_REQUEST,
                Json(serde_json::json!({ "error": err.body_text() })),
            )
                .into_response();
        }
    };

    match post_click_impl(&state.maa_state, &instance_id, body.x, body.y) {
        Ok(id) => (StatusCode::OK, Json(serde_json::json!({ "clickId": id }))).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": e })),
        )
            .into_response(),
    }
}

/// GET /api/maa/instances/:id/screenshot
///
/// 返回该实例的最新缓存截图（PNG 二进制）。
///
/// 若后端截图循环已运行（订阅者存在），缓存通常立即可用。
/// 若缓存为空（从未截图），则回退到一次性触发 post_screencap 并等待（最多 10 秒），
/// 保持对未订阅场景的兼容性。
async fn handle_get_screenshot(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
) -> impl IntoResponse {
    // 优先返回缓存，无缓存时触发一次兜底截图并等待（最多 10 秒）
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
    let mut fallback_triggered = false;

    loop {
        let maa_state = Arc::clone(&state.maa_state);
        let inst_id = instance_id.clone();
        let cached = tokio::task::spawn_blocking(move || {
            get_cached_image_bytes_impl(&maa_state, &inst_id)
        })
        .await;

        if let Ok(Ok(bytes)) = cached {
            if !bytes.is_empty() {
                return (StatusCode::OK, [(header::CONTENT_TYPE, "image/png")], bytes)
                    .into_response();
            }
        }

        if std::time::Instant::now() > deadline {
            return (
                StatusCode::GATEWAY_TIMEOUT,
                Json(serde_json::json!({ "error": "截图超时" })),
            )
                .into_response();
        }

        // 缓存为空时兜底触发一次截图（兼容无订阅者场景）
        if !fallback_triggered {
            fallback_triggered = true;
            let _ = post_screencap_impl(&state.maa_state, &instance_id);
        }

        tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    }
}

fn map_subscribe_http_response(
    result: Result<(), crate::screenshot_service::SubscribeError>,
) -> (StatusCode, Json<serde_json::Value>) {
    use crate::screenshot_service::SubscribeError;

    match result {
        Ok(()) => (StatusCode::OK, Json(serde_json::json!({ "ok": true }))),
        Err(SubscribeError::InstanceNotFound) => (
            StatusCode::NOT_FOUND,
            Json(serde_json::json!({ "error": "Instance not found" })),
        ),
        Err(SubscribeError::ControllerNotAvailable) => (
            StatusCode::CONFLICT,
            Json(serde_json::json!({ "error": "Controller not available" })),
        ),
        Err(SubscribeError::LockPoisoned | SubscribeError::NoTokioRuntime) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": "Failed to subscribe screenshot" })),
        ),
    }
}

/// POST /api/maa/instances/:id/screenshot/subscribe
/// Body: `{ "subscriber_id": "...", "interval_ms": 200 }`
///
/// 注册截图订阅者。后端统一截图循环将按所有订阅者中最快的间隔驱动截图，
/// 确保同一实例的 post_screencap 全局只有一份在运行。
///
/// 调用前提与状态码说明：
/// - 调用方应等待实例与控制器就绪后再订阅，并在控制器断连重连后重新订阅。
/// - 实例不存在返回 `404 Not Found`；控制器不可用返回 `409 Conflict`；成功返回 `200 OK` (`{ "ok": true }`)。
async fn handle_screenshot_subscribe(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
    Json(body): Json<serde_json::Value>,
) -> impl IntoResponse {
    let subscriber_id = match body.get("subscriber_id").and_then(|v| v.as_str()) {
        Some(id) => id.to_string(),
        None => {
            return (
                StatusCode::BAD_REQUEST,
                Json(serde_json::json!({ "error": "missing subscriber_id" })),
            )
                .into_response();
        }
    };
    let interval_ms = body
        .get("interval_ms")
        .and_then(|v| v.as_u64())
        .unwrap_or(1000);

    let result = crate::screenshot_service::screenshot_subscribe(
        state.maa_state.clone(),
        instance_id,
        subscriber_id,
        interval_ms,
    );
    map_subscribe_http_response(result).into_response()
}

/// POST /api/maa/instances/:id/screenshot/unsubscribe
/// Body: `{ "subscriber_id": "..." }`
///
/// 取消截图订阅（幂等）。若该实例无剩余订阅者，截图流将被同步移除并中止 worker。
async fn handle_screenshot_unsubscribe(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
    Json(body): Json<serde_json::Value>,
) -> impl IntoResponse {
    let subscriber_id = match body.get("subscriber_id").and_then(|v| v.as_str()) {
        Some(id) => id.to_string(),
        None => {
            return (
                StatusCode::BAD_REQUEST,
                Json(serde_json::json!({ "error": "missing subscriber_id" })),
            )
                .into_response();
        }
    };
    match crate::screenshot_service::screenshot_unsubscribe(
        &state.maa_state,
        &instance_id,
        &subscriber_id,
    ) {
        Ok(()) => Json(serde_json::json!({ "ok": true })).into_response(),
        Err(_) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(serde_json::json!({ "error": "Failed to unsubscribe screenshot" })),
        )
            .into_response(),
    }
}

/// GET /api/background-image
/// 读取配置中的背景图路径（校验常规图片扩展名、20 MiB 大小上限与文件魔数）并返回图片二进制数据
async fn handle_get_background_image(State(state): State<WebState>) -> impl IntoResponse {
    let config = match state.app_config.config.lock() {
        Ok(config) => config.clone(),
        Err(_) => {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(serde_json::json!({ "error": "读取背景图配置失败" })),
            )
                .into_response();
        }
    };

    let image_path = config
        .get("settings")
        .and_then(|s| s.get("backgroundImage"))
        .and_then(|p| p.as_str())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string());

    let Some(path) = image_path else {
        return (StatusCode::NOT_FOUND, "未设置背景图片").into_response();
    };

    let Ok(canon) = std::fs::canonicalize(&path) else {
        return (StatusCode::NOT_FOUND, "背景图不存在").into_response();
    };
    let Ok(meta) = std::fs::metadata(&canon) else {
        return (StatusCode::NOT_FOUND, "背景图不可读取").into_response();
    };
    if !meta.is_file() {
        return (StatusCode::FORBIDDEN, "背景图路径不是常规文件").into_response();
    }
    if meta.len() > MAX_BACKGROUND_IMAGE_BYTES {
        return (StatusCode::PAYLOAD_TOO_LARGE, "背景图超过 20 MiB 上限").into_response();
    }

    let ext = canon
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| e.to_ascii_lowercase())
        .unwrap_or_default();
    if !matches!(ext.as_str(), "png" | "jpg" | "jpeg" | "webp" | "gif" | "bmp") {
        return (StatusCode::FORBIDDEN, "不支持的背景图文件类型").into_response();
    }

    match std::fs::read(&canon) {
        Ok(data) => {
            if !is_valid_image_magic_bytes(&data) {
                return (StatusCode::FORBIDDEN, "背景图文件内容校验失败").into_response();
            }
            let content_type = mime_from_extension(&ext);
            (StatusCode::OK, [(header::CONTENT_TYPE, content_type)], data).into_response()
        }
        Err(_) => (StatusCode::NOT_FOUND, "背景图读取失败").into_response(),
    }
}

/// GET /api/local-file?path=relative/path
/// 代理 exe 目录下的公开静态资源文件（图标、描述、翻译等），供浏览器客户端使用。
/// 拒绝敏感目录与二进制可执行文件，强制符号链接收敛与 16 MiB 上限。
async fn handle_serve_local_file(
    axum::extract::Query(params): axum::extract::Query<std::collections::HashMap<String, String>>,
) -> impl IntoResponse {
    use crate::commands::file_ops::resolve_public_web_file_path;

    let file_path = match params.get("path") {
        Some(p) if !p.is_empty() => p.as_str(),
        _ => return (StatusCode::BAD_REQUEST, "缺少 path 参数").into_response(),
    };

    let resolved = match resolve_public_web_file_path(file_path) {
        Ok(p) => p,
        Err(e) => return (StatusCode::FORBIDDEN, e).into_response(),
    };

    match std::fs::read(&resolved) {
        Ok(data) => {
            let ext = resolved
                .extension()
                .and_then(|e| e.to_str())
                .map(|e| e.to_ascii_lowercase())
                .unwrap_or_default();
            let content_type = mime_from_extension(&ext);
            (StatusCode::OK, [(header::CONTENT_TYPE, content_type)], data).into_response()
        }
        Err(_) => (StatusCode::NOT_FOUND, "文件不存在").into_response(),
    }
}

/// GET /api/logs — 获取所有实例的运行日志
async fn handle_get_all_logs(State(state): State<WebState>) -> impl IntoResponse {
    match state.maa_state.log_buffer.lock() {
        Ok(buffer) => Json(buffer.get_all().clone()).into_response(),
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()).into_response(),
    }
}

/// POST /api/logs/:id — 推送一条运行日志
async fn handle_push_log(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
    Json(entry): Json<crate::commands::types::LogEntryDto>,
) -> impl IntoResponse {
    match state.maa_state.log_buffer.lock() {
        Ok(mut buffer) => {
            buffer.push(&instance_id, entry);
            StatusCode::NO_CONTENT.into_response()
        }
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()).into_response(),
    }
}

/// DELETE /api/logs/:id — 清空指定实例的运行日志
async fn handle_clear_instance_logs(
    State(state): State<WebState>,
    axum::extract::Path(instance_id): axum::extract::Path<String>,
) -> impl IntoResponse {
    match state.maa_state.log_buffer.lock() {
        Ok(mut buffer) => {
            buffer.clear_instance(&instance_id);
            StatusCode::NO_CONTENT.into_response()
        }
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, e.to_string()).into_response(),
    }
}

/// GET /api/heartbeat
/// 轻量心跳端点，供 Web 客户端检测后端是否存活
async fn handle_heartbeat() -> impl IntoResponse {
    Json(serde_json::json!({ "ok": true })).into_response()
}

/// GET /api/system/is-elevated
/// 返回当前进程是否以管理员权限运行
async fn handle_is_elevated() -> impl IntoResponse {
    Json(serde_json::json!({
        "elevated": crate::commands::system::is_elevated(),
    }))
    .into_response()
}

/// POST /api/system/restart-as-admin
/// 管理员重启仅限桌面端 IPC，HTTP 接口始终拒绝。
async fn handle_restart_as_admin() -> impl IntoResponse {
    (
        StatusCode::FORBIDDEN,
        Json(serde_json::json!({ "error": "仅桌面端支持以管理员权限重启" })),
    )
}

async fn handle_get_account_state() -> Result<Json<serde_json::Value>, (StatusCode, String)> {
    crate::commands::account_state::get_account_state()
        .await
        .map(Json)
        .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e))
}

#[derive(serde::Deserialize)]
struct AdventureReportQuery {
    #[serde(rename = "accountKey")]
    account_key: Option<String>,
}

async fn handle_get_adventure_report(
    Query(query): Query<AdventureReportQuery>,
) -> Result<Json<serde_json::Value>, (StatusCode, String)> {
    crate::commands::adventure_report::get_adventure_report(query.account_key)
        .await
        .map(Json)
        .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e))
}

#[derive(serde::Deserialize)]
struct MapResourcesQuery {
    #[serde(rename = "forceRefresh")]
    force_refresh: Option<bool>,
}

async fn handle_get_pearpal_map_resources(
    Query(query): Query<MapResourcesQuery>,
) -> Result<Json<serde_json::Value>, (StatusCode, String)> {
    crate::commands::pearpal_map_resources::get_map_resources_impl(
        None,
        query.force_refresh.unwrap_or(false),
    )
    .await
    .map(Json)
    .map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, e))
}

async fn handle_get_wardrobe_scoring() -> Result<Json<serde_json::Value>, (StatusCode, String)> {
    crate::commands::wardrobe_scoring::get_wardrobe_scoring()
        .await
        .map(Json)
        .map_err(|error| (StatusCode::INTERNAL_SERVER_ERROR, error))
}

async fn handle_save_wardrobe_scoring(
    Json(body): Json<serde_json::Value>,
) -> Result<Json<serde_json::Value>, (StatusCode, String)> {
    let key = body["account_key"].as_str().unwrap_or("").to_owned();
    crate::commands::wardrobe_scoring::save_wardrobe_scoring(key, body["settings"].clone())
        .await
        .map(|()| Json(serde_json::json!({"ok": true})))
        .map_err(|error| (StatusCode::BAD_REQUEST, error))
}

async fn handle_get_infinite_heart() -> Result<Json<serde_json::Value>, (StatusCode, String)> {
    crate::commands::infinite_heart::get_infinite_heart()
        .await
        .map(Json)
        .map_err(|error| (StatusCode::INTERNAL_SERVER_ERROR, error))
}

async fn handle_save_infinite_heart_overrides(
    Json(body): Json<serde_json::Value>,
) -> Result<Json<serde_json::Value>, (StatusCode, String)> {
    let key = body["account_key"].as_str().unwrap_or("").to_owned();
    crate::commands::infinite_heart::save_infinite_heart_overrides(key, body["overrides"].clone())
        .await
        .map(|()| Json(serde_json::json!({"ok": true})))
        .map_err(|error| (StatusCode::BAD_REQUEST, error))
}

async fn handle_get_suit_thumbs_status() -> Json<crate::commands::data_update::SuitThumbsStatus> {
    Json(crate::commands::data_update::get_suit_thumbs_status())
}

async fn handle_sync_suit_thumbs(
    State(state): State<WebState>,
) -> Result<Json<crate::commands::data_update::SuitThumbsStatus>, (StatusCode, String)> {
    crate::commands::data_update::sync_suit_thumbs_impl(&state.app_handle, &state.app_config)
        .await
        .map(Json)
        .map_err(|error| (StatusCode::INTERNAL_SERVER_ERROR, error))
}

async fn handle_get_suit_thumb(
    axum::extract::Path(key): axum::extract::Path<String>,
) -> impl IntoResponse {
    match tokio::task::spawn_blocking(move || {
        crate::commands::data_update::read_suit_thumb_webp(&key)
    })
    .await
    {
        Ok(Ok(Some(bytes))) => (
            StatusCode::OK,
            [
                (header::CONTENT_TYPE, "image/webp"),
                (header::CACHE_CONTROL, "public, max-age=86400"),
            ],
            bytes,
        )
            .into_response(),
        Ok(Ok(None)) => (StatusCode::NOT_FOUND, "not found").into_response(),
        Ok(Err(err)) => (StatusCode::BAD_REQUEST, err).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, err.to_string()).into_response(),
    }
}

#[cfg(test)]
mod screenshot_http_tests {
    use super::*;
    use crate::screenshot_service::SubscribeError;

    #[test]
    fn subscribe_http_response_maps_success_and_error_statuses() {
        let (status, Json(body)) = map_subscribe_http_response(Ok(()));
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, serde_json::json!({ "ok": true }));

        let (status, Json(body)) =
            map_subscribe_http_response(Err(SubscribeError::InstanceNotFound));
        assert_eq!(status, StatusCode::NOT_FOUND);
        assert_eq!(body, serde_json::json!({ "error": "Instance not found" }));

        let (status, Json(body)) =
            map_subscribe_http_response(Err(SubscribeError::ControllerNotAvailable));
        assert_eq!(status, StatusCode::CONFLICT);
        assert_eq!(
            body,
            serde_json::json!({ "error": "Controller not available" })
        );

        let (status, Json(body)) = map_subscribe_http_response(Err(SubscribeError::LockPoisoned));
        assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
        assert_eq!(
            body,
            serde_json::json!({ "error": "Failed to subscribe screenshot" })
        );

        let (status, Json(body)) =
            map_subscribe_http_response(Err(SubscribeError::NoTokioRuntime));
        assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
        assert_eq!(
            body,
            serde_json::json!({ "error": "Failed to subscribe screenshot" })
        );
    }
}

#[cfg(test)]
mod security_tests {
    use super::*;

    #[test]
    fn session_token_is_64_hex_and_verifies_constant_time() {
        let tok = get_session_token();
        assert_eq!(tok.len(), 64);
        assert!(tok.chars().all(|c| c.is_ascii_hexdigit()));
        assert!(verify_token(&tok));
        assert!(!verify_token("wrong"));
        assert!(!verify_token(&"0".repeat(64)));
    }

    #[test]
    fn host_header_blocks_dns_rebinding_and_allows_expected_hosts() {
        assert!(is_allowed_host_header("localhost:12701", false, 12701));
        assert!(is_allowed_host_header("127.0.0.1:12701", false, 12701));
        assert!(is_allowed_host_header("[::1]:12701", false, 12701));
        assert!(is_allowed_host_header("localhost", false, 12701));
        assert!(!is_allowed_host_header("evil.com:12701", false, 12701));
        assert!(!is_allowed_host_header("192.168.1.50:12701", false, 12701));
        assert!(!is_allowed_host_header("localhost:9999", false, 12701));
        assert!(!is_allowed_host_header("user@localhost:12701", false, 12701));

        // LAN mode allows valid IPv4/IPv6/hostname matching the listening port
        assert!(is_allowed_host_header("192.168.1.50:12701", true, 12701));
        assert!(is_allowed_host_header("[fe80::1]:12701", true, 12701));
        assert!(is_allowed_host_header("my-pc.local:12701", true, 12701));
        assert!(!is_allowed_host_header("192.168.1.50:9999", true, 12701));
        assert!(!is_allowed_host_header("evil.com", true, 12701));
    }

    #[test]
    fn index_html_injects_token_only_when_lan_disabled() {
        let html = b"<html><head><title>MXU</title></head><body></body></html>";
        let loopback = String::from_utf8(prepare_index_html(html, false)).unwrap();
        assert!(loopback.contains("mxu-session-token"));
        assert!(loopback.contains(&get_session_token()));

        let lan = String::from_utf8(prepare_index_html(html, true)).unwrap();
        assert!(!lan.contains("mxu-session-token"));
        assert!(!lan.contains(&get_session_token()));
    }

    #[test]
    fn http_pipeline_override_blocks_dangerous_mxu_actions() {
        assert!(validate_http_pipeline_override("").is_ok());
        assert!(validate_http_pipeline_override(r#"{"Node":{"custom_action":"MXU_SLEEP_ACTION"}}"#).is_ok());
        assert!(validate_http_pipeline_override(r#"{"Node":{"custom_action":"MXU_LAUNCH_ACTION"}}"#).is_err());
        assert!(validate_http_pipeline_override(r#"{"Node":{"custom_action":"MXU_POWER_ACTION"}}"#).is_err());
        assert!(validate_http_pipeline_override(r#"{"Node":{"custom_action":"MXU_KILLPROC_ACTION"}}"#).is_err());
        assert!(validate_http_pipeline_override(r#"{"Node":{"custom_action":"MXU_WEBHOOK_ACTION"}}"#).is_err());
        // Unicode-escaped JSON string is decoded by serde_json and still caught
        assert!(validate_http_pipeline_override(r#"{"Node":{"custom_action":"\u004dXU_LAUNCH_ACTION"}}"#).is_err());
        assert!(validate_http_pipeline_override("not-json").is_err());
    }

    #[test]
    fn http_config_redacts_on_read_and_preserves_desktop_fields_on_write() {
        let existing = serde_json::json!({
            "version": "1.0",
            "settings": {
                "theme": "dark",
                "backgroundImage": "C:\\Users\\Alice\\bg.png",
                "webServerEnabled": true,
                "allowLanAccess": false,
                "webServerPort": 12701,
                "runResultWebhook": "https://push.example.com/secret",
                "proxy": { "enabled": true, "url": "http://alice:pass@127.0.0.1:7890" },
                "mirrorChyan": {
                    "cdkEncrypted": "dpapi:v1:secret",
                    "githubPat": "ghp_1234567890abcdefghij123456"
                }
            },
            "instances": [{
                "id": "inst-1",
                "tasks": [{
                    "id": "task-1",
                    "optionValues": {
                        "opt": { "encryptedValues": { "pwd": "dpapi:v1:inner" } }
                    }
                }]
            }]
        });

        let mut for_read = existing.clone();
        sanitize_config_for_http_read(&mut for_read);
        let read_str = for_read.to_string();
        assert!(!read_str.contains("dpapi:v1:secret"));
        assert!(!read_str.contains("dpapi:v1:inner"));
        assert!(!read_str.contains("ghp_1234567890"));
        assert!(!read_str.contains("push.example.com/secret"));
        assert!(!read_str.contains("alice:pass@"));

        // Incoming HTTP write tries to overwrite protected desktop fields and wipe secrets
        let incoming = serde_json::json!({
            "version": "1.0",
            "settings": {
                "theme": "light",
                "backgroundImage": "C:\\Windows\\System32\\config\\SAM",
                "webServerEnabled": false,
                "allowLanAccess": true,
                "webServerPort": 80,
                "runResultWebhook": "http://127.0.0.1/evil",
                "proxy": { "enabled": false, "url": "" },
                "mirrorChyan": { "cdkEncrypted": "tampered", "githubPat": "tampered" }
            },
            "instances": [{
                "id": "inst-1",
                "tasks": [{
                    "id": "task-1",
                    "optionValues": {
                        "opt": { "encryptedValues": {} }
                    }
                }]
            }]
        });

        let merged = merge_http_config_preserving_desktop_fields(&existing, incoming);
        assert_eq!(merged["settings"]["theme"], "light");
        assert_eq!(merged["settings"]["backgroundImage"], "C:\\Users\\Alice\\bg.png");
        assert_eq!(merged["settings"]["allowLanAccess"], false);
        assert_eq!(merged["settings"]["webServerPort"], 12701);
        assert_eq!(merged["settings"]["runResultWebhook"], "https://push.example.com/secret");
        assert_eq!(merged["settings"]["mirrorChyan"]["cdkEncrypted"], "dpapi:v1:secret");
        assert_eq!(merged["settings"]["mirrorChyan"]["githubPat"], "ghp_1234567890abcdefghij123456");
        assert_eq!(
            merged["instances"][0]["tasks"][0]["optionValues"]["opt"]["encryptedValues"]["pwd"],
            "dpapi:v1:inner"
        );
    }

    #[test]
    fn image_magic_bytes_accept_valid_images_and_reject_text() {
        assert!(is_valid_image_magic_bytes(b"\x89PNG\r\n\x1a\nrest"));
        assert!(is_valid_image_magic_bytes(b"\xFF\xD8\xFF\xE0rest"));
        assert!(is_valid_image_magic_bytes(b"GIF89arest"));
        assert!(is_valid_image_magic_bytes(b"RIFF1234WEBPrest"));
        assert!(is_valid_image_magic_bytes(b"BMrest"));
        assert!(!is_valid_image_magic_bytes(b"<html>not an image</html>"));
        assert!(!is_valid_image_magic_bytes(b"MZ\x90\x00"));
    }

    #[test]
    fn cookie_auth_routes_restricted_to_asset_gets() {
        assert!(is_cookie_auth_allowed_get("/local-file"));
        assert!(is_cookie_auth_allowed_get("/background-image"));
        assert!(is_cookie_auth_allowed_get("/suit-thumbs/abc123"));
        assert!(is_cookie_auth_allowed_get("/maa/instances/default/screenshot"));
        assert!(!is_cookie_auth_allowed_get("/suit-thumbs/status"));
        assert!(!is_cookie_auth_allowed_get("/suit-thumbs/sync"));
        assert!(!is_cookie_auth_allowed_get("/config"));
        assert!(!is_cookie_auth_allowed_get("/interface"));
        assert!(!is_cookie_auth_allowed_get("/maa/state"));
    }
}
