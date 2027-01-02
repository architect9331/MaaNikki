//! Isolated official login and silent browser session keep-alive.
//! Credentials stay in a Windows DPAPI file, or in the macOS Keychain with
//! `login.dat` holding only a marker.
use serde_json::{json, Value};
use std::path::PathBuf;
use std::sync::{
    atomic::{AtomicU64, Ordering},
    Mutex, OnceLock,
};
use std::time::Duration;
use tauri::{Emitter, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
use tokio::sync::{oneshot, watch, Mutex as AsyncMutex};

const KEEPALIVE_INTERVAL_SECS: i64 = 3 * 3600;
const KEEPALIVE_FAILURE_COOLDOWN_SECS: i64 = 10 * 60;
const KEEPALIVE_PERIODIC_RETRY_SECS: i64 = 30 * 60;
const KEEPALIVE_RECENT_SUCCESS_SECS: i64 = 20;
const KEEPALIVE_TIMEOUT_SECS: u64 = 25;
const KEEPALIVE_PAGE_DWELL_MS: u64 = 6000;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum PearpalServer {
    Cn,
    Global,
}

impl PearpalServer {
    pub(super) fn as_str(self) -> &'static str {
        match self {
            Self::Cn => "cn",
            Self::Global => "global",
        }
    }

    pub(super) fn parse(raw: &str) -> Option<Self> {
        match raw.trim() {
            "cn" => Some(Self::Cn),
            "global" => Some(Self::Global),
            _ => None,
        }
    }

    pub(super) fn from_host(host: &str) -> Option<Self> {
        match host {
            "myl.nuanpaper.com" => Some(Self::Cn),
            "pearpal.infoldgames.com" => Some(Self::Global),
            _ => None,
        }
    }

    pub(super) fn other(self) -> Self {
        match self {
            Self::Cn => Self::Global,
            Self::Global => Self::Cn,
        }
    }

    pub(super) fn web_host(self) -> &'static str {
        match self {
            Self::Cn => "myl.nuanpaper.com",
            Self::Global => "pearpal.infoldgames.com",
        }
    }

    fn cookie_domain(self) -> &'static str {
        match self {
            Self::Cn => ".nuanpaper.com",
            Self::Global => ".infoldgames.com",
        }
    }

    // The map page waits on its spawner list, which can take ~19 s from outside mainland China and
    // trips the page's own 15 s timeout, leaving it stuck at 99 %. The home page sets the same
    // momoToken/momoNid and loads quickly everywhere, so login uses it and keep-alive falls back to it.
    pub(super) fn home_url(self) -> &'static str {
        match self {
            Self::Cn => "https://myl.nuanpaper.com/home",
            Self::Global => "https://pearpal.infoldgames.com/home",
        }
    }

    pub(super) fn map_url(self) -> &'static str {
        match self {
            Self::Cn => "https://myl.nuanpaper.com/tools/map",
            Self::Global => "https://pearpal.infoldgames.com/tools/map",
        }
    }

    pub(super) fn api_base(self) -> &'static str {
        match self {
            Self::Cn => "https://myl-api.nuanpaper.com",
            Self::Global => "https://pearpal-api.infoldgames.com",
        }
    }

    pub(super) fn client_id(self) -> u64 {
        match self {
            Self::Cn => 1106,
            Self::Global => 1116,
        }
    }

    fn window_title(self) -> &'static str {
        match self {
            Self::Cn => "美鸭梨登录",
            Self::Global => "美鸭梨登录（国际服）",
        }
    }

    fn webview_dir_rel(self) -> &'static str {
        // Keep CN on the legacy path so existing users retain their browser keep-alive session.
        match self {
            Self::Cn => "cache/pearpal-webview",
            Self::Global => "cache/pearpal-webview-global",
        }
    }

    fn clear_flag_name(self) -> &'static str {
        match self {
            Self::Cn => "clear_cn.flag",
            Self::Global => "clear_global.flag",
        }
    }

    pub(super) fn allows_zone_id(self, zone_id: u64) -> bool {
        match self {
            Self::Cn => zone_id == 1,
            Self::Global => matches!(zone_id, 2 | 4 | 6 | 8),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum GameRegion {
    Cn,
    Eu,
    Asia,
    Na,
    Tw,
}

impl GameRegion {
    pub(super) fn from_zone_id(zone_id: u64) -> Option<Self> {
        match zone_id {
            1 => Some(Self::Cn),
            2 => Some(Self::Eu),
            4 => Some(Self::Asia),
            6 => Some(Self::Na),
            8 => Some(Self::Tw),
            _ => None,
        }
    }

    pub(super) fn as_str(self) -> &'static str {
        match self {
            Self::Cn => "CN",
            Self::Eu => "EU",
            Self::Asia => "ASIA",
            Self::Na => "NA",
            Self::Tw => "TW",
        }
    }
}

/// Decrypted credentials shared internally with read-only workers.
/// Intentionally does not implement `Debug` so tokens are never logged.
#[derive(Clone)]
pub(super) struct PearpalCredentials {
    pub(super) server: PearpalServer,
    pub(super) token: String,
    pub(super) openid: String,
    pub(super) generation: u64,
}

struct RoleInfo {
    uid: String,
    zone_id: Option<u64>,
    region: Option<GameRegion>,
}

static LOGIN_GENERATION: AtomicU64 = AtomicU64::new(0);
static LOGIN_WINDOW_SERVER: Mutex<Option<PearpalServer>> = Mutex::new(None);
static LOGIN_EVENTS: OnceLock<watch::Sender<u64>> = OnceLock::new();
static LOGIN_WRITE: Mutex<()> = Mutex::new(());
static KEEPALIVE_RUN: OnceLock<AsyncMutex<()>> = OnceLock::new();
static KEEPALIVE_WAIT: Mutex<Option<(u64, oneshot::Sender<Result<KeepAliveCapture, String>>)>> =
    Mutex::new(None);
static KEEPALIVE_TRACKER: Mutex<KeepAliveTracker> = Mutex::new(KeepAliveTracker {
    active: false,
    last_success_ts: 0,
    last_failure_ts: 0,
});

#[derive(Clone, Copy)]
struct KeepAliveTracker {
    active: bool,
    last_success_ts: i64,
    last_failure_ts: i64,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum KeepAliveReason {
    Periodic,
    OnAuthFailure,
    Manual,
}

#[derive(Clone, Copy)]
struct KeepAliveCapture {
    credentials_changed: bool,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum KeepAliveOutcome {
    Refreshed { credentials_changed: bool },
    Skipped,
    Cooldown,
    Failed,
}

fn keepalive_mutex() -> &'static AsyncMutex<()> {
    KEEPALIVE_RUN.get_or_init(|| AsyncMutex::new(()))
}

fn login_events_tx() -> &'static watch::Sender<u64> {
    LOGIN_EVENTS.get_or_init(|| watch::channel(0).0)
}

fn notify_login_changed() {
    login_events_tx().send_modify(|v| *v = v.wrapping_add(1));
}

pub(super) fn subscribe_login_changes() -> watch::Receiver<u64> {
    login_events_tx().subscribe()
}

fn directory() -> Result<PathBuf, String> {
    Ok(super::utils::get_app_data_dir()?.join("config/map-mask"))
}

fn webview_data_dir(server: PearpalServer) -> Result<PathBuf, String> {
    Ok(super::utils::get_app_data_dir()?.join(server.webview_dir_rel()))
}

fn clear_flag_path(server: PearpalServer) -> Result<PathBuf, String> {
    Ok(directory()?.join(server.clear_flag_name()))
}

fn is_safe_credential_byte(byte: u8) -> bool {
    byte.is_ascii_graphic() && !matches!(byte, b';' | b'&' | b'?' | b'#' | b'\\' | b'"' | b'\'')
}

fn parse_handover_token(raw: &str) -> Result<String, String> {
    if raw.len() > 8192 || raw.bytes().any(|b| b.is_ascii_control()) {
        return Err("登录信息格式无效。".into());
    }
    let trimmed = raw.trim();
    let candidate = if trimmed.starts_with('{') {
        let parsed: Value = serde_json::from_str(trimmed).map_err(|_| "登录信息格式无效。")?;
        parsed["token"]
            .as_str()
            .ok_or("登录信息格式无效。")?
            .to_owned()
    } else if trimmed.starts_with('"') {
        serde_json::from_str::<String>(trimmed).map_err(|_| "登录信息格式无效。")?
    } else {
        raw.to_owned()
    };
    if candidate.is_empty()
        || candidate.len() > 4096
        || !candidate.bytes().all(is_safe_credential_byte)
    {
        return Err("登录信息格式无效。".into());
    }
    Ok(candidate)
}

fn parse_handover_openid(raw: &str) -> Result<String, String> {
    if raw.len() > 1024 || raw.bytes().any(|b| b.is_ascii_control()) {
        return Err("登录信息格式无效。".into());
    }
    let trimmed = raw.trim();
    let nid: Value = if trimmed.starts_with('{') || trimmed.starts_with('"') {
        serde_json::from_str(trimmed).map_err(|_| "登录账号格式无效。")?
    } else {
        Value::String(raw.to_owned())
    };
    let nid = if nid.is_object() {
        nid.get("nid")
            .or_else(|| nid.get("openid"))
            .or_else(|| nid.get("value"))
            .cloned()
            .unwrap_or(Value::Null)
    } else {
        nid
    };
    let openid = match nid {
        Value::String(value) => value,
        Value::Number(value) => value.to_string(),
        _ => return Err("登录账号格式无效。".into()),
    };
    if openid.is_empty() || openid.len() > 128 || !openid.bytes().all(is_safe_credential_byte) {
        return Err("登录账号格式无效。".into());
    }
    Ok(openid)
}

fn parse_credentials_payload(value: &Value, generation: u64) -> Result<PearpalCredentials, String> {
    let server = match value.get("server").and_then(Value::as_str) {
        Some(raw) => PearpalServer::parse(raw).ok_or("美鸭梨服务器配置无效，请重新登录。")?,
        // Legacy login.dat predating multi-server support always belongs to CN.
        None => PearpalServer::Cn,
    };
    let token = value
        .get("token")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty() && s.len() <= 4096 && s.bytes().all(is_safe_credential_byte))
        .ok_or("请重新登录美鸭梨。")?
        .to_owned();
    let openid = value
        .get("openid")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty() && s.len() <= 128 && s.bytes().all(is_safe_credential_byte))
        .ok_or("请重新登录美鸭梨。")?
        .to_owned();
    Ok(PearpalCredentials {
        server,
        token,
        openid,
        generation,
    })
}

fn build_credential_script(
    server: PearpalServer,
    clear_session: bool,
    keepalive_require_fresh: Option<bool>,
) -> String {
    let host = server.web_host();
    let cookie_domain = server.cookie_domain();
    let is_keepalive = keepalive_require_fresh.is_some();
    let require_fresh = keepalive_require_fresh.unwrap_or(false);
    let poll_ms = if is_keepalive { 800 } else { 1000 };
    format!(
        r#"
(() => {{
  if (location.hostname !== '{host}' || window.top !== window) return;
  const clearCookies = () => {{
    const expired = 'expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/';
    for (const key of ['momoToken', 'momoNid']) {{
      document.cookie = key + '=; ' + expired;
      document.cookie = key + '=; ' + expired + '; domain={cookie_domain}';
    }}
  }};
  if ({clear_session} && !sessionStorage.getItem('__maanikki_switch_cleared')) {{
    sessionStorage.setItem('__maanikki_switch_cleared', '1');
    localStorage.removeItem('momoToken');
    localStorage.removeItem('momoNid');
    clearCookies();
  }}
  const readCookieMap = () => {{
    const map = Object.create(null);
    const raw = document.cookie || '';
    for (const part of raw.split(';')) {{
      const eq = part.indexOf('=');
      if (eq <= 0) continue;
      const name = part.slice(0, eq).trim();
      if (name !== 'momoToken' && name !== 'momoNid') continue;
      const val = part.slice(eq + 1).trim();
      if (!val) continue;
      try {{
        map[name] = decodeURIComponent(val);
      }} catch {{
        map[name] = val;
      }}
    }}
    return map;
  }};
  const collectCandidates = () => {{
    const out = [];
    const seen = new Set();
    const push = (t, n) => {{
      if (!t || !n) return;
      const key = t + '\0' + n;
      if (seen.has(key)) return;
      seen.add(key);
      out.push([t, n, key]);
    }};
    const lsToken = localStorage.getItem('momoToken');
    const lsNid = localStorage.getItem('momoNid');
    push(lsToken, lsNid);
    const ck = readCookieMap();
    push(ck.momoToken, ck.momoNid);
    return out;
  }};
  const isKeepalive = {is_keepalive};
  const requireFresh = {require_fresh};
  const dwellMs = {KEEPALIVE_PAGE_DWELL_MS};
  const initialKeys = new Set(collectCandidates().map((entry) => entry[2]));
  let loadCompleteAt = document.readyState === 'complete' ? Date.now() : 0;
  if (!loadCompleteAt) {{
    window.addEventListener('load', () => {{
      if (!loadCompleteAt) loadCompleteAt = Date.now();
    }}, {{ once: true }});
  }}
  let busy = false;
  const failedPairs = new Set();
  const timer = setInterval(async () => {{
    if (busy || !window.__TAURI_INTERNALS__) return;
    if (!loadCompleteAt && document.readyState === 'complete') {{
      loadCompleteAt = Date.now();
    }}
    const candidates = collectCandidates();
    if (!candidates.length) return;
    let chosen = null;
    for (const entry of candidates) {{
      if (failedPairs.has(entry[2])) continue;
      if (isKeepalive && !requireFresh && initialKeys.has(entry[2])) {{
        if (!loadCompleteAt || Date.now() - loadCompleteAt < dwellMs) continue;
      }}
      chosen = entry;
      break;
    }}
    if (!chosen) return;
    busy = true;
    try {{
      await window.__TAURI_INTERNALS__.invoke('pearpal_complete_login', {{
        momoToken: chosen[0],
        momoNid: chosen[1],
      }});
      clearInterval(timer);
    }} catch {{
      failedPairs.add(chosen[2]);
      busy = false;
    }}
  }}, {poll_ms});
}})();
"#
    )
}

fn desktop(window: &WebviewWindow) -> Result<(), String> {
    if window.label() != "main" {
        return Err("此操作仅可从主窗口发起。".into());
    }
    Ok(())
}

fn response_message_lowercase(response: &Value) -> String {
    response["info"]
        .as_str()
        .or_else(|| response["msg"].as_str())
        .or_else(|| response["message"].as_str())
        .unwrap_or("")
        .to_lowercase()
}

fn is_no_character_failure(response: &Value) -> bool {
    let Some(code) = response["code"].as_i64() else {
        return false;
    };
    if code == 0 {
        return false;
    }
    let text = response_message_lowercase(response);
    if text.is_empty() {
        return false;
    }
    let mentions_role = ["角色", "role", "character"]
        .iter()
        .any(|word| text.contains(word));
    let indicates_missing = [
        "无角色",
        "無角色",
        "没有角色",
        "沒有角色",
        "未找到",
        "不存在",
        "未绑定",
        "未綁定",
        "未创建",
        "未創建",
        "no ",
        "not found",
        "not exist",
        "cannot find",
        "empty",
        "missing",
        "unbound",
        "not bound",
    ]
    .iter()
    .any(|word| text.contains(word));
    mentions_role && indicates_missing
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum LoginCheckFailure {
    /// Expired or invalid token/session — stay on the login page so the user can re-authenticate.
    AuthExpired(String),
    /// Account has no game character bound on this server (e.g. Steam player registered a blank Infold email).
    NoCharacter(String),
    /// Valid account, but bound role belongs to the other server (CN vs Global).
    ServerMismatch(String),
    /// Other non-auth / unexpected response from PearPal API.
    Other(String),
}

impl LoginCheckFailure {
    fn message(&self) -> &str {
        match self {
            Self::AuthExpired(msg)
            | Self::NoCharacter(msg)
            | Self::ServerMismatch(msg)
            | Self::Other(msg) => msg,
        }
    }

    /// Definitive account/server mismatch where leaving the wrong account's browser session open
    /// hides the error banner behind the login window.
    fn should_reset_login_window(&self) -> bool {
        matches!(self, Self::NoCharacter(_) | Self::ServerMismatch(_))
    }
}

fn classify_map_user_info_failure(
    server: PearpalServer,
    response: &Value,
) -> Option<LoginCheckFailure> {
    if response["code"] == 0
        && response["data"]["star"].is_array()
        && response["data"]["dewdrop"].is_array()
    {
        return None;
    }
    if is_no_character_failure(response) {
        let message = match server {
            PearpalServer::Global => {
                "当前 Infold 账号下未检测到国际服角色。Steam 国际服（海外区）玩家请使用该 Steam 账号已绑定的 Infold 邮箱登录，切勿在登录页直接注册新账号；Steam 国服（国区）账号无法通过国际服登录。"
            }
            PearpalServer::Cn => {
                "当前账号下未检测到国服游戏角色，请确认登录的是正在游玩的国服账号。"
            }
        };
        return Some(LoginCheckFailure::NoCharacter(message.into()));
    }
    if is_auth_failure(response) {
        return Some(LoginCheckFailure::AuthExpired(
            "登录已过期，请在美鸭梨页面重新登录。".into(),
        ));
    }
    let message = match server {
        PearpalServer::Global => {
            "美鸭梨国际服账号状态校验失败，请确认当前 Infold 账号已绑定国际服角色后重试。"
        }
        PearpalServer::Cn => "美鸭梨账号状态校验失败，请确认该账号已创建游戏角色后重试。",
    };
    Some(LoginCheckFailure::Other(message.into()))
}

fn report_login_failure(
    app: &tauri::AppHandle,
    window: &WebviewWindow,
    server: PearpalServer,
    is_keepalive: bool,
    failure: &LoginCheckFailure,
) {
    if is_keepalive {
        return;
    }
    let _ = app.emit_to("main", "pearpal-login-error", failure.message());
    if failure.should_reset_login_window() {
        if let Ok(flag) = clear_flag_path(server) {
            let _ = super::utils::write_atomic(&flag, b"1");
        }
        if let Ok(mut guard) = LOGIN_WINDOW_SERVER.lock() {
            *guard = None;
        }
        let _ = window.close();
        if let Some(main) = app.get_webview_window("main") {
            let _ = main.show();
            let _ = main.set_focus();
        }
    }
}

/// Classify whether an official PearPal API JSON response explicitly indicates
/// an expired/invalid authentication state (as opposed to transient server/network issues).
pub(super) fn is_auth_failure(response: &Value) -> bool {
    let Some(code) = response["code"].as_i64() else {
        return false;
    };
    if code == 0 {
        return false;
    }
    if matches!(code, 401 | 1801) {
        return true;
    }
    if is_no_character_failure(response) {
        return false;
    }
    let text = response_message_lowercase(response);
    if text.is_empty() {
        return false;
    }
    let auth = [
        "token", "登录", "登陆", "登錄", "身份", "鉴权", "认证", "auth", "openid",
    ]
    .iter()
    .any(|word| text.contains(word));
    let invalid = [
        "过期",
        "過期",
        "无效",
        "無效",
        "失效",
        "失败",
        "失敗",
        "错误",
        "錯誤",
        "invalid",
        "expired",
        "unauthorized",
        "fail",
    ]
    .iter()
    .any(|word| text.contains(word));
    (auth && invalid)
        || text.contains("未登录")
        || text.contains("未登錄")
        || text.contains("请先登录")
        || text.contains("請先登錄")
        || text.contains("请重新登录")
        || text.contains("請重新登錄")
        || text.contains("not logged")
        || text.contains("need login")
        || text.contains("login required")
}

fn read_status_unlocked(folder: &std::path::Path) -> serde_json::Map<String, Value> {
    std::fs::read(folder.join("status.json"))
        .ok()
        .and_then(|raw| serde_json::from_slice::<Value>(&raw).ok())
        .and_then(|value| value.as_object().cloned())
        .unwrap_or_default()
}

pub(super) fn known_uid() -> Option<String> {
    let _guard = LOGIN_WRITE.lock().ok()?;
    let folder = directory().ok()?;
    if !folder.join("login.dat").is_file() {
        return None;
    }
    read_status_unlocked(&folder)
        .get("uid")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|uid| !uid.is_empty())
        .map(str::to_owned)
}

// Shared internally with the read-only resonance/map workers; never exposed through IPC.
pub(super) fn credentials_v2() -> Result<PearpalCredentials, String> {
    let _guard = LOGIN_WRITE.lock().map_err(|_| "无法读取美鸭梨登录信息。")?;
    let generation = LOGIN_GENERATION.load(Ordering::SeqCst);
    let raw = credentials_unlocked()?;
    parse_credentials_payload(&raw, generation)
}

fn credentials_unlocked() -> Result<Value, String> {
    let encrypted =
        std::fs::read(directory()?.join("login.dat")).map_err(|_| "请先登录美鸭梨。")?;
    let mut raw = unprotect(&encrypted)?;
    let result = serde_json::from_slice(&raw).map_err(|_| "请重新登录美鸭梨。".to_string());
    raw.fill(0);
    result
}

fn current_logged_server_unlocked(folder: &std::path::Path) -> Option<PearpalServer> {
    if folder.join("login.dat").is_file() {
        if let Ok(raw) = credentials_unlocked() {
            if let Ok(creds) = parse_credentials_payload(&raw, 0) {
                return Some(creds.server);
            }
        }
        let status = read_status_unlocked(folder);
        return status
            .get("server")
            .and_then(Value::as_str)
            .and_then(PearpalServer::parse)
            .or(Some(PearpalServer::Cn));
    }
    None
}

fn merge_status_inner(expected_generation: Option<u64>, patch: Value) -> bool {
    let Ok(_guard) = LOGIN_WRITE.lock() else {
        return false;
    };
    if let Some(expected) = expected_generation {
        if LOGIN_GENERATION.load(Ordering::SeqCst) != expected {
            return false;
        }
    }
    let Ok(folder) = directory() else {
        return false;
    };
    if !folder.join("login.dat").is_file() {
        return false;
    }
    let status_path = folder.join("status.json");
    let mut map = read_status_unlocked(&folder);
    if let Some(entries) = patch.as_object() {
        for (key, value) in entries {
            if key == "uid"
                && value.as_str().map_or(true, str::is_empty)
                && map
                    .get("uid")
                    .and_then(Value::as_str)
                    .is_some_and(|existing| !existing.is_empty())
            {
                continue;
            }
            if value.is_null() {
                map.remove(key);
            } else {
                map.insert(key.clone(), value.clone());
            }
        }
    }
    super::utils::write_atomic(&status_path, Value::Object(map).to_string()).is_ok()
}

pub(super) fn merge_status(patch: Value) -> bool {
    merge_status_inner(None, patch)
}

pub(super) fn merge_status_if_current(expected_generation: u64, patch: Value) -> bool {
    merge_status_inner(Some(expected_generation), patch)
}

async fn fetch_role_info(
    client: &reqwest::Client,
    server: PearpalServer,
    token: &str,
    openid: &str,
) -> Option<RoleInfo> {
    let info: Value = client
        .post(format!("{}/v1/strategy/user/info/get", server.api_base()))
        .timeout(Duration::from_secs(8))
        .json(&json!({
            "client_id": server.client_id(),
            "token": token,
            "openid": openid
        }))
        .send()
        .await
        .ok()?
        .error_for_status()
        .ok()?
        .json()
        .await
        .ok()?;
    if info["code"].as_i64() != Some(0) {
        return None;
    }
    let role = &info["data"]["role"];
    let uid = match &role["uid"] {
        Value::String(uid) => uid.trim().to_owned(),
        Value::Number(uid) => uid.to_string(),
        _ => return None,
    };
    if uid.is_empty() || uid == "0" || !uid.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let zone_id = role["zone_id"]
        .as_u64()
        .or_else(|| role["zone_id"].as_str().and_then(|s| s.parse().ok()));
    let region = zone_id.and_then(GameRegion::from_zone_id);
    Some(RoleInfo {
        uid,
        zone_id,
        region,
    })
}

fn cancel_keepalive_window(app: &tauri::AppHandle) -> bool {
    if let Ok(mut slot) = KEEPALIVE_WAIT.lock() {
        if let Some((_, tx)) = slot.take() {
            let _ = tx.send(Err("保活已取消。".into()));
        }
    }
    if let Some(window) = app.get_webview_window("pearpal-keepalive") {
        let _ = window.close();
        return true;
    }
    false
}

#[cfg(windows)]
mod dpapi {
    use std::ffi::c_void;

    #[repr(C)]
    pub(super) struct Blob {
        pub(super) size: u32,
        pub(super) data: *mut u8,
    }

    #[link(name = "Crypt32")]
    extern "system" {
        pub(super) fn CryptUnprotectData(
            input: *const Blob,
            description: *mut *mut u16,
            entropy: *const Blob,
            reserved: *const c_void,
            prompt: *const c_void,
            flags: u32,
            output: *mut Blob,
        ) -> i32;
        pub(super) fn CryptProtectData(
            input: *const Blob,
            description: *const u16,
            entropy: *const Blob,
            reserved: *const c_void,
            prompt: *const c_void,
            flags: u32,
            output: *mut Blob,
        ) -> i32;
    }

    #[link(name = "Kernel32")]
    extern "system" {
        pub(super) fn LocalFree(pointer: *mut c_void) -> *mut c_void;
    }
}

#[cfg(windows)]
fn unprotect(bytes: &[u8]) -> Result<Vec<u8>, String> {
    use dpapi::{Blob, CryptUnprotectData, LocalFree};
    let source = Blob {
        size: bytes.len() as u32,
        data: bytes.as_ptr() as *mut u8,
    };
    let mut output = Blob {
        size: 0,
        data: std::ptr::null_mut(),
    };
    unsafe {
        if CryptUnprotectData(
            &source,
            std::ptr::null_mut(),
            std::ptr::null(),
            std::ptr::null(),
            std::ptr::null(),
            1,
            &mut output,
        ) == 0
        {
            return Err("请重新登录美鸭梨。".into());
        }
        let buffer = std::slice::from_raw_parts_mut(output.data, output.size as usize);
        let decrypted = buffer.to_vec();
        buffer.fill(0);
        LocalFree(output.data.cast());
        Ok(decrypted)
    }
}

#[cfg(target_os = "macos")]
mod keychain {
    pub(super) const SERVICE: &str = "MaaNikki.pearpal";
    pub(super) const ACCOUNT: &str = "login";
    /// Written to `login.dat` so existing "is logged in" checks keep working.
    pub(super) const MARKER: &[u8] = b"maanikki-keychain-v1";
}

#[cfg(target_os = "macos")]
fn unprotect(bytes: &[u8]) -> Result<Vec<u8>, String> {
    if bytes != keychain::MARKER {
        return Err("请重新登录美鸭梨。".into());
    }
    security_framework::passwords::get_generic_password(keychain::SERVICE, keychain::ACCOUNT)
        .map_err(|_| "请重新登录美鸭梨。".into())
}

#[cfg(target_os = "macos")]
fn forget_protected() {
    let _ = security_framework::passwords::delete_generic_password(
        keychain::SERVICE,
        keychain::ACCOUNT,
    );
}

#[cfg(not(target_os = "macos"))]
fn forget_protected() {}

#[cfg(not(any(windows, target_os = "macos")))]
fn unprotect(_bytes: &[u8]) -> Result<Vec<u8>, String> {
    Err("美鸭梨登录支持 Windows 和 macOS。".into())
}

#[cfg(windows)]
fn protect(bytes: &[u8]) -> Result<Vec<u8>, String> {
    use dpapi::{Blob, CryptProtectData, LocalFree};
    let source = Blob {
        size: bytes.len() as u32,
        data: bytes.as_ptr() as *mut u8,
    };
    let mut output = Blob {
        size: 0,
        data: std::ptr::null_mut(),
    };
    unsafe {
        if CryptProtectData(
            &source,
            std::ptr::null(),
            std::ptr::null(),
            std::ptr::null(),
            std::ptr::null(),
            1,
            &mut output,
        ) == 0
        {
            return Err("Windows 无法保存美鸭梨登录信息。".into());
        }
        let encrypted = std::slice::from_raw_parts(output.data, output.size as usize).to_vec();
        LocalFree(output.data.cast());
        Ok(encrypted)
    }
}

#[cfg(target_os = "macos")]
fn protect(bytes: &[u8]) -> Result<Vec<u8>, String> {
    security_framework::passwords::set_generic_password(
        keychain::SERVICE,
        keychain::ACCOUNT,
        bytes,
    )
    .map_err(|_| "macOS 钥匙串无法保存美鸭梨登录信息。")?;
    Ok(keychain::MARKER.to_vec())
}

#[cfg(not(any(windows, target_os = "macos")))]
fn protect(_bytes: &[u8]) -> Result<Vec<u8>, String> {
    Err("美鸭梨登录支持 Windows 和 macOS。".into())
}

#[tauri::command]
pub fn pearpal_status(window: WebviewWindow) -> Result<Value, String> {
    desktop(&window)?;
    let folder = directory()?;
    let has_login = folder.join("login.dat").is_file();
    let mut status: Value = std::fs::read(folder.join("status.json"))
        .ok()
        .and_then(|raw| serde_json::from_slice(&raw).ok())
        .filter(|value: &Value| value.is_object())
        .unwrap_or_else(|| json!({}));
    status["has_login"] = json!(has_login);
    if has_login && status.get("server").and_then(Value::as_str).is_none() {
        status["server"] = json!(PearpalServer::Cn.as_str());
    }
    let keepalive_active = KEEPALIVE_TRACKER
        .lock()
        .map(|tracker| tracker.active)
        .unwrap_or(false);
    status["keepalive_active"] = json!(keepalive_active);
    Ok(status)
}

#[tauri::command]
pub async fn pearpal_open_login(
    app: tauri::AppHandle,
    window: WebviewWindow,
    switch_account: Option<bool>,
    server: Option<String>,
) -> Result<(), String> {
    desktop(&window)?;
    if !cfg!(any(windows, target_os = "macos")) {
        return Err("美鸭梨登录支持 Windows 和 macOS。".into());
    }
    let target_server = match server.as_deref() {
        Some(raw) => PearpalServer::parse(raw).ok_or("不支持的美鸭梨服务器。")?,
        None => {
            let folder = directory()?;
            let _guard = LOGIN_WRITE.lock().map_err(|_| "无法读取美鸭梨登录状态。")?;
            current_logged_server_unlocked(&folder).unwrap_or(PearpalServer::Cn)
        }
    };
    if target_server == PearpalServer::Global && !cfg!(windows) {
        return Err("国际服美鸭梨暂仅支持 Windows。".into());
    }

    let flag_path = clear_flag_path(target_server)?;
    let pending_clear = flag_path.is_file();
    let clear_session = switch_account.unwrap_or(false) || pending_clear;
    let login_url: tauri::Url = target_server.home_url().parse().unwrap();

    // Never compete with an active background keep-alive window.
    LOGIN_GENERATION.fetch_add(1, Ordering::SeqCst);
    if cancel_keepalive_window(&app) {
        tokio::time::sleep(Duration::from_millis(150)).await;
    }

    if let Some(login) = app.get_webview_window("pearpal-login") {
        let existing_server = LOGIN_WINDOW_SERVER.lock().ok().and_then(|guard| *guard);
        if existing_server == Some(target_server) {
            if clear_session {
                let _ = login.clear_all_browsing_data();
                let _ = std::fs::remove_file(&flag_path);
                tokio::time::sleep(Duration::from_millis(200)).await;
                let _ = login.navigate(login_url);
            }
            let _ = login.show();
            let _ = login.set_focus();
            return Ok(());
        }
        let _ = login.close();
        tokio::time::sleep(Duration::from_millis(200)).await;
    }

    let data = webview_data_dir(target_server)?;
    std::fs::create_dir_all(&data).map_err(|_| "无法创建美鸭梨登录目录。")?;
    let script = build_credential_script(target_server, clear_session, None);
    if clear_session {
        let login = WebviewWindowBuilder::new(
            &app,
            "pearpal-login",
            WebviewUrl::External("about:blank".parse().unwrap()),
        )
        .title(target_server.window_title())
        .inner_size(1100.0, 760.0)
        .min_inner_size(800.0, 600.0)
        .visible(false)
        .data_directory(data)
        .initialization_script(script)
        .on_navigation(|url| url.scheme() == "https" || url.as_str() == "about:blank")
        .build()
        .map_err(|_| "美鸭梨登录窗口创建失败。")?;
        if let Ok(mut guard) = LOGIN_WINDOW_SERVER.lock() {
            *guard = Some(target_server);
        }
        let _ = login.clear_all_browsing_data();
        let _ = std::fs::remove_file(&flag_path);
        tokio::time::sleep(Duration::from_millis(200)).await;
        login
            .navigate(login_url)
            .map_err(|_| "美鸭梨登录页面加载失败。")?;
        let _ = login.show();
        let _ = login.set_focus();
    } else {
        WebviewWindowBuilder::new(&app, "pearpal-login", WebviewUrl::External(login_url))
            .title(target_server.window_title())
            .inner_size(1100.0, 760.0)
            .min_inner_size(800.0, 600.0)
            .data_directory(data)
            .initialization_script(script)
            .on_navigation(|url| url.scheme() == "https")
            .build()
            .map_err(|_| "美鸭梨登录窗口创建失败。")?;
        if let Ok(mut guard) = LOGIN_WINDOW_SERVER.lock() {
            *guard = Some(target_server);
        }
    }
    Ok(())
}

#[tauri::command]
pub async fn pearpal_complete_login(
    app: tauri::AppHandle,
    window: WebviewWindow,
    momo_token: String,
    momo_nid: String,
) -> Result<(), String> {
    let is_keepalive = window.label() == "pearpal-keepalive";
    let result = complete_login(app, window, momo_token, momo_nid).await;
    if let Err(err) = &result {
        // The keep-alive page swallows the error and keeps polling, so this is the only trace of
        // why a renewal ran into its timeout.
        if is_keepalive {
            log::warn!("PearPal keep-alive credential handover rejected: {}", err);
        }
    }
    result
}

async fn complete_login(
    app: tauri::AppHandle,
    window: WebviewWindow,
    momo_token: String,
    momo_nid: String,
) -> Result<(), String> {
    let label = window.label().to_string();
    let is_keepalive = label == "pearpal-keepalive";
    let generation = LOGIN_GENERATION.load(Ordering::SeqCst);
    if !matches!(label.as_str(), "pearpal-login" | "pearpal-keepalive") {
        return Err("登录来源无效。".into());
    }
    let Some(server) = window
        .url()
        .ok()
        .and_then(|url| url.host_str().and_then(PearpalServer::from_host))
    else {
        return Err("登录来源无效。".into());
    };
    if server == PearpalServer::Global && !cfg!(windows) {
        return Err("国际服美鸭梨暂仅支持 Windows。".into());
    }
    let token = parse_handover_token(&momo_token)?;
    let openid = parse_handover_openid(&momo_nid)?;
    let account = json!({
        "server": server.as_str(),
        "token": token,
        "openid": openid
    });
    let client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(20))
        .build()
        .map_err(|_| "无法连接美鸭梨。")?;
    let response: Value = client
        .post(format!("{}/v1/strategy/map/user/info", server.api_base()))
        .json(&json!({
            "client_id": server.client_id(),
            "token": token,
            "openid": openid
        }))
        .send()
        .await
        .map_err(|_| "美鸭梨连接失败，请稍后重试。")?
        .error_for_status()
        .map_err(|_| "美鸭梨服务暂不可用。")?
        .json()
        .await
        .map_err(|_| "美鸭梨返回格式无效。")?;
    if let Some(failure) = classify_map_user_info_failure(server, &response) {
        report_login_failure(&app, &window, server, is_keepalive, &failure);
        return Err(failure.message().to_owned());
    }
    let role_info = fetch_role_info(&client, server, &token, &openid).await;
    if let Some(zone_id) = role_info.as_ref().and_then(|role| role.zone_id) {
        if !server.allows_zone_id(zone_id) {
            let failure = LoginCheckFailure::ServerMismatch(
                "美鸭梨绑定角色与所选服务器不匹配，请切换正确的服务器后重新登录。".into(),
            );
            report_login_failure(&app, &window, server, is_keepalive, &failure);
            return Err(failure.message().to_owned());
        }
    }
    let encrypted = protect(&serde_json::to_vec(&account).map_err(|_| "无法保存登录信息。")?)?;

    let (credentials_changed, recovered_from_expired) = {
        let _guard = LOGIN_WRITE.lock().map_err(|_| "无法保存登录信息。")?;
        if generation != LOGIN_GENERATION.load(Ordering::SeqCst)
            || app.get_webview_window(&label).is_none()
        {
            return Err("登录已取消。".into());
        }
        let folder = directory()?;
        if is_keepalive && !folder.join("login.dat").is_file() {
            return Err("已退出登录。".into());
        }
        let existing_status = read_status_unlocked(&folder);
        let was_expired = existing_status
            .get("authenticated")
            .and_then(Value::as_bool)
            == Some(false);
        let prev_creds = credentials_unlocked()
            .ok()
            .and_then(|raw| parse_credentials_payload(&raw, generation).ok());
        let server_changed = prev_creds
            .as_ref()
            .is_some_and(|prev| prev.server != server);
        let changed = prev_creds.as_ref().is_none_or(|prev| {
            prev.server != server || prev.token != token || prev.openid != openid
        });

        super::utils::write_atomic(&folder.join("login.dat"), &encrypted)
            .map_err(|_| "无法保存登录信息。")?;
        let _ = std::fs::remove_file(folder.join(server.clear_flag_name()));
        LOGIN_GENERATION.fetch_add(1, Ordering::SeqCst);

        let now = chrono::Utc::now().timestamp();
        let mut status = if is_keepalive && !server_changed {
            existing_status
        } else {
            serde_json::Map::new()
        };
        status.insert("server".into(), json!(server.as_str()));
        status.insert("authenticated".into(), json!(true));
        status.insert("error".into(), json!(""));
        status.remove("needs_keepalive");
        if let Some(count) = response["data"]["star"].as_array().map(Vec::len) {
            status.insert("star_collected".into(), json!(count));
        }
        if let Some(count) = response["data"]["dewdrop"].as_array().map(Vec::len) {
            status.insert("dewdrop_collected".into(), json!(count));
        }
        if let Some(count) = response["data"]["box"].as_array().map(Vec::len) {
            status.insert("box_collected".into(), json!(count));
        }
        status.insert("updated_at".into(), json!(now));
        status.insert("last_keepalive_at".into(), json!(now));
        if let Some(role) = role_info {
            status.insert("uid".into(), json!(role.uid));
            if let Some(zone_id) = role.zone_id {
                status.insert("zone_id".into(), json!(zone_id));
            }
            if let Some(region) = role.region {
                status.insert("region".into(), json!(region.as_str()));
            }
        } else if server == PearpalServer::Cn && !status.contains_key("region") {
            status.insert("region".into(), json!(GameRegion::Cn.as_str()));
        }
        let _ = super::utils::write_atomic(
            &folder.join("status.json"),
            Value::Object(status).to_string(),
        );
        (changed, was_expired)
    };

    if let Ok(mut tracker) = KEEPALIVE_TRACKER.lock() {
        tracker.last_success_ts = chrono::Utc::now().timestamp();
        tracker.last_failure_ts = 0;
    }

    if !is_keepalive {
        if let Ok(mut guard) = LOGIN_WINDOW_SERVER.lock() {
            *guard = None;
        }
    }
    let _ = window.close();

    if is_keepalive {
        if let Ok(mut slot) = KEEPALIVE_WAIT.lock() {
            if slot.as_ref().is_some_and(|(gen, _)| *gen == generation) {
                if let Some((_, tx)) = slot.take() {
                    let _ = tx.send(Ok(KeepAliveCapture {
                        credentials_changed,
                    }));
                }
            }
        }
        if recovered_from_expired || credentials_changed {
            notify_login_changed();
        }
        let _ = app.emit_to("main", "pearpal-status-updated", true);
    } else {
        notify_login_changed();
        let _ = app.emit_to("main", "pearpal-login-changed", true);
    }
    Ok(())
}

/// 应用退出前立即唤醒并取消后台美鸭梨保活等待，避免隐形保活窗口拖慢或阻塞退出。
pub fn abort_pearpal_for_shutdown() {
    LOGIN_GENERATION.fetch_add(1, Ordering::SeqCst);
    if let Ok(mut slot) = KEEPALIVE_WAIT.lock() {
        if let Some((_, tx)) = slot.take() {
            let _ = tx.send(Err("application shutting down".into()));
        }
    }
}

async fn run_keepalive(app: &tauri::AppHandle, reason: KeepAliveReason) -> KeepAliveOutcome {
    if !cfg!(any(windows, target_os = "macos")) || crate::app_shutdown::is_shutting_down() {
        return KeepAliveOutcome::Skipped;
    }
    let _run_guard = keepalive_mutex().lock().await;
    if crate::app_shutdown::is_shutting_down() {
        return KeepAliveOutcome::Skipped;
    }

    let Ok(folder) = directory() else {
        return KeepAliveOutcome::Skipped;
    };
    if !folder.join("login.dat").is_file() {
        return KeepAliveOutcome::Skipped;
    }
    if app.get_webview_window("pearpal-login").is_some() {
        return KeepAliveOutcome::Skipped;
    }

    let now = chrono::Utc::now().timestamp();
    let tracker = KEEPALIVE_TRACKER
        .lock()
        .map(|t| *t)
        .unwrap_or(KeepAliveTracker {
            active: false,
            last_success_ts: 0,
            last_failure_ts: 0,
        });

    match reason {
        KeepAliveReason::OnAuthFailure => {
            if tracker.last_success_ts > 0
                && now - tracker.last_success_ts <= KEEPALIVE_RECENT_SUCCESS_SECS
            {
                return KeepAliveOutcome::Refreshed {
                    credentials_changed: true,
                };
            }
            if tracker.last_failure_ts > 0
                && now - tracker.last_failure_ts < KEEPALIVE_FAILURE_COOLDOWN_SECS
            {
                return KeepAliveOutcome::Cooldown;
            }
        }
        KeepAliveReason::Periodic => {
            if tracker.last_failure_ts > 0
                && now - tracker.last_failure_ts < KEEPALIVE_PERIODIC_RETRY_SECS
            {
                return KeepAliveOutcome::Cooldown;
            }
            let status = read_status_unlocked(&folder);
            let last_alive = status
                .get("last_keepalive_at")
                .or_else(|| status.get("updated_at"))
                .and_then(Value::as_i64)
                .unwrap_or(0);
            if now - last_alive < KEEPALIVE_INTERVAL_SECS {
                return KeepAliveOutcome::Skipped;
            }
        }
        KeepAliveReason::Manual => {}
    }

    let Ok(creds) = credentials_v2() else {
        return KeepAliveOutcome::Skipped;
    };
    let server = creds.server;
    if server == PearpalServer::Global && !cfg!(windows) {
        return KeepAliveOutcome::Skipped;
    }

    let Ok(data) = webview_data_dir(server) else {
        return KeepAliveOutcome::Failed;
    };
    if std::fs::create_dir_all(&data).is_err() {
        return KeepAliveOutcome::Failed;
    }

    if let Ok(mut guard) = KEEPALIVE_TRACKER.lock() {
        guard.active = true;
    }
    let _ = app.emit_to("main", "pearpal-status-updated", false);

    let generation = LOGIN_GENERATION.load(Ordering::SeqCst);
    let (tx, rx) = oneshot::channel::<Result<KeepAliveCapture, String>>();
    if let Ok(mut slot) = KEEPALIVE_WAIT.lock() {
        *slot = Some((generation, tx));
    }

    let require_fresh = reason == KeepAliveReason::OnAuthFailure
        || read_status_unlocked(&folder)
            .get("authenticated")
            .and_then(Value::as_bool)
            == Some(false);

    let script = build_credential_script(server, false, Some(require_fresh));

    let map_url: tauri::Url = server.map_url().parse().unwrap();
    let home_url: tauri::Url = server.home_url().parse().unwrap();
    let built = WebviewWindowBuilder::new(app, "pearpal-keepalive", WebviewUrl::External(map_url))
        .title("美鸭梨会话保活")
        .on_page_load(|_, payload| {
            if matches!(payload.event(), tauri::webview::PageLoadEvent::Finished) {
                log::debug!("PearPal keep-alive page loaded: {}", payload.url());
            }
        })
        .inner_size(1024.0, 720.0)
        .visible(false)
        // WebKit suspends timers in hidden views; the keep-alive script polls with setInterval.
        .background_throttling(tauri::utils::config::BackgroundThrottlingPolicy::Disabled)
        .focused(false)
        .skip_taskbar(true)
        .data_directory(data)
        .initialization_script(script)
        .on_navigation(|url| url.scheme() == "https" || url.as_str() == "about:blank")
        .build();

    let outcome = match built {
        Ok(window) => {
            let mut rx = rx;
            let mut result =
                tokio::time::timeout(Duration::from_secs(KEEPALIVE_TIMEOUT_SECS), &mut rx).await;
            if result.is_err() && LOGIN_GENERATION.load(Ordering::SeqCst) == generation {
                // The map page did not hand over credentials in time (see home_url); give the
                // home page one more full window before giving up.
                log::info!("PearPal keep-alive: map page timed out, retrying on the home page");
                if window.navigate(home_url).is_ok() {
                    result =
                        tokio::time::timeout(Duration::from_secs(KEEPALIVE_TIMEOUT_SECS), &mut rx)
                            .await;
                }
            }
            match result {
                Ok(Ok(Ok(capture))) => KeepAliveOutcome::Refreshed {
                    credentials_changed: capture.credentials_changed,
                },
                Ok(Ok(Err(_))) | Ok(Err(_)) | Err(_) => KeepAliveOutcome::Failed,
            }
        }
        Err(err) => {
            log::warn!("PearPal keep-alive window creation failed: {}", err);
            KeepAliveOutcome::Failed
        }
    };

    // Guarantee cleanup of hidden window and waiter slot.
    if let Ok(mut slot) = KEEPALIVE_WAIT.lock() {
        if slot.as_ref().is_some_and(|(gen, _)| *gen == generation) {
            slot.take();
        }
    }
    if let Some(window) = app.get_webview_window("pearpal-keepalive") {
        let _ = window.close();
    }

    if let Ok(mut guard) = KEEPALIVE_TRACKER.lock() {
        guard.active = false;
        match outcome {
            KeepAliveOutcome::Refreshed { .. } => {
                guard.last_success_ts = chrono::Utc::now().timestamp();
                guard.last_failure_ts = 0;
            }
            KeepAliveOutcome::Failed => {
                guard.last_failure_ts = chrono::Utc::now().timestamp();
            }
            KeepAliveOutcome::Skipped | KeepAliveOutcome::Cooldown => {}
        }
    }

    let _ = app.emit_to("main", "pearpal-status-updated", false);
    outcome
}

/// Attempt a silent browser session renewal when an API call observes an explicit auth failure.
/// Returns `true` if valid credentials were confirmed or refreshed.
pub(super) async fn try_silent_keepalive(app: &tauri::AppHandle) -> bool {
    matches!(
        run_keepalive(app, KeepAliveReason::OnAuthFailure).await,
        KeepAliveOutcome::Refreshed { .. }
    )
}

#[tauri::command]
pub async fn pearpal_keepalive(
    app: tauri::AppHandle,
    window: WebviewWindow,
) -> Result<Value, String> {
    desktop(&window)?;
    if !cfg!(any(windows, target_os = "macos")) {
        return Err("美鸭梨会话保活仅支持 Windows 和 macOS。".into());
    }
    let folder = directory()?;
    if !folder.join("login.dat").is_file() {
        return Ok(json!({
            "ok": false,
            "refreshed": false,
            "authenticated": false,
            "message": "请先登录美鸭梨。",
        }));
    }
    match run_keepalive(&app, KeepAliveReason::Manual).await {
        KeepAliveOutcome::Refreshed {
            credentials_changed,
        } => Ok(json!({
            "ok": true,
            "refreshed": credentials_changed,
            "authenticated": true,
            "message": if credentials_changed {
                "美鸭梨浏览器会话已自动续期"
            } else {
                "美鸭梨浏览器会话保活成功"
            },
        })),
        KeepAliveOutcome::Skipped => Ok(json!({
            "ok": false,
            "refreshed": false,
            "authenticated": false,
            "message": "当前正在进行美鸭梨登录，请稍候。",
        })),
        KeepAliveOutcome::Cooldown | KeepAliveOutcome::Failed => Ok(json!({
            "ok": false,
            "refreshed": false,
            "authenticated": false,
            "message": "浏览器会话未能自动续期，请点击重新登录美鸭梨。",
        })),
    }
}

pub fn start_keepalive_worker(app: tauri::AppHandle) {
    if !cfg!(any(windows, target_os = "macos")) {
        return;
    }
    tauri::async_runtime::spawn(async move {
        // Delay initial check slightly so startup work settles first.
        tokio::time::sleep(Duration::from_secs(15)).await;
        loop {
            if let Ok(folder) = directory() {
                if folder.join("login.dat").is_file() {
                    let status = read_status_unlocked(&folder);
                    let needs_keepalive =
                        status.get("needs_keepalive").and_then(Value::as_bool) == Some(true);
                    let authenticated = status.get("authenticated").and_then(Value::as_bool);

                    if needs_keepalive {
                        let gen_before = LOGIN_GENERATION.load(Ordering::SeqCst);
                        match run_keepalive(&app, KeepAliveReason::OnAuthFailure).await {
                            KeepAliveOutcome::Refreshed { .. } => {
                                log::info!("PearPal keep-alive recovered session on agent request");
                            }
                            KeepAliveOutcome::Failed | KeepAliveOutcome::Cooldown => {
                                if merge_status_if_current(
                                    gen_before,
                                    json!({
                                        "authenticated": false,
                                        "needs_keepalive": Value::Null,
                                        "error": "美鸭梨登录已过期，请重新登录。",
                                        "updated_at": chrono::Utc::now().timestamp(),
                                    }),
                                ) {
                                    let _ = app.emit_to("main", "pearpal-login-changed", false);
                                }
                            }
                            KeepAliveOutcome::Skipped => {}
                        }
                    } else if authenticated != Some(false) {
                        let last_alive = status
                            .get("last_keepalive_at")
                            .or_else(|| status.get("updated_at"))
                            .and_then(Value::as_i64)
                            .unwrap_or(0);
                        let now = chrono::Utc::now().timestamp();
                        if now - last_alive >= KEEPALIVE_INTERVAL_SECS {
                            match run_keepalive(&app, KeepAliveReason::Periodic).await {
                                KeepAliveOutcome::Refreshed {
                                    credentials_changed,
                                } => {
                                    log::info!(
                                        "PearPal periodic browser keep-alive succeeded (token_changed={})",
                                        credentials_changed
                                    );
                                }
                                KeepAliveOutcome::Failed => {
                                    log::warn!("PearPal periodic browser keep-alive did not complete within timeout");
                                }
                                KeepAliveOutcome::Skipped | KeepAliveOutcome::Cooldown => {}
                            }
                        }
                    }
                }
            }
            tokio::time::sleep(Duration::from_secs(15)).await;
        }
    });
}

#[tauri::command]
pub async fn pearpal_logout(app: tauri::AppHandle, window: WebviewWindow) -> Result<(), String> {
    desktop(&window)?;
    LOGIN_GENERATION.fetch_add(1, Ordering::SeqCst);
    if cancel_keepalive_window(&app) {
        tokio::time::sleep(Duration::from_millis(150)).await;
    }
    if let Ok(mut tracker) = KEEPALIVE_TRACKER.lock() {
        tracker.active = false;
        tracker.last_success_ts = 0;
        tracker.last_failure_ts = 0;
    }
    let active_server = {
        let _guard = LOGIN_WRITE.lock().map_err(|_| "无法清理登录信息。")?;
        let folder = directory()?;
        let server = current_logged_server_unlocked(&folder).unwrap_or(PearpalServer::Cn);
        for name in ["login.dat", "status.json"] {
            let path = folder.join(name);
            if path.exists() {
                std::fs::remove_file(path).map_err(|_| "清理美鸭梨登录信息失败。")?;
            }
        }
        forget_protected();
        server
    };
    let _ = app.emit_to("main", "pearpal-login-changed", false);
    notify_login_changed();

    // Clear the other server's WebView cache on disk if present; if Windows WebView2 still holds a
    // file lock, leave a clear flag so the next login to that server wipes browsing data first.
    let other_server = active_server.other();
    if let Ok(other_dir) = webview_data_dir(other_server) {
        if other_dir.exists() && std::fs::remove_dir_all(&other_dir).is_err() {
            if let Ok(flag) = clear_flag_path(other_server) {
                let _ = super::utils::write_atomic(&flag, b"1");
            }
        }
    }

    let login = if let Some(login) = app.get_webview_window("pearpal-login") {
        login
    } else {
        WebviewWindowBuilder::new(
            &app,
            "pearpal-login",
            WebviewUrl::External("about:blank".parse().unwrap()),
        )
        .visible(false)
        .data_directory(webview_data_dir(active_server)?)
        .build()
        .map_err(|_| "网页登录信息清理失败，应用登录信息已清除。")?
    };
    let result = login
        .clear_all_browsing_data()
        .map_err(|_| "网页登录信息清理失败，应用登录信息已清除。".to_string());
    if result.is_err() {
        if let Ok(flag) = clear_flag_path(active_server) {
            let _ = super::utils::write_atomic(&flag, b"1");
        }
    } else if let Ok(flag) = clear_flag_path(active_server) {
        let _ = std::fs::remove_file(flag);
    }
    if let Ok(mut guard) = LOGIN_WINDOW_SERVER.lock() {
        *guard = None;
    }
    let _ = login.close();
    result?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn server_and_region_mappings_cover_cn_and_global() {
        assert_eq!(PearpalServer::parse("cn"), Some(PearpalServer::Cn));
        assert_eq!(PearpalServer::parse("global"), Some(PearpalServer::Global));
        assert_eq!(PearpalServer::parse("oversea"), None);
        assert_eq!(
            PearpalServer::from_host("myl.nuanpaper.com"),
            Some(PearpalServer::Cn)
        );
        assert_eq!(
            PearpalServer::from_host("pearpal.infoldgames.com"),
            Some(PearpalServer::Global)
        );
        assert_eq!(PearpalServer::from_host("evil.infoldgames.com"), None);

        assert_eq!(PearpalServer::Cn.client_id(), 1106);
        assert_eq!(PearpalServer::Global.client_id(), 1116);
        assert_eq!(PearpalServer::Cn.webview_dir_rel(), "cache/pearpal-webview");
        assert_eq!(
            PearpalServer::Global.webview_dir_rel(),
            "cache/pearpal-webview-global"
        );

        assert!(PearpalServer::Cn.allows_zone_id(1));
        assert!(!PearpalServer::Cn.allows_zone_id(4));
        for zid in [2, 4, 6, 8] {
            assert!(PearpalServer::Global.allows_zone_id(zid));
        }
        assert!(!PearpalServer::Global.allows_zone_id(1));

        assert_eq!(GameRegion::from_zone_id(1), Some(GameRegion::Cn));
        assert_eq!(GameRegion::from_zone_id(2), Some(GameRegion::Eu));
        assert_eq!(GameRegion::from_zone_id(4), Some(GameRegion::Asia));
        assert_eq!(GameRegion::from_zone_id(6), Some(GameRegion::Na));
        assert_eq!(GameRegion::from_zone_id(8), Some(GameRegion::Tw));
        assert_eq!(GameRegion::from_zone_id(99), None);
    }

    #[test]
    fn handover_parsers_handle_json_and_cookie_strings_and_reject_unsafe_chars() {
        assert_eq!(
            parse_handover_token(r#"{"token":"abc.123-_=+","time":1}"#).unwrap(),
            "abc.123-_=+"
        );
        assert_eq!(
            parse_handover_token("plain_token.v2").unwrap(),
            "plain_token.v2"
        );
        for bad in [
            "",
            r#"{"token":""}"#,
            "tok with space",
            "tok&roleid=1",
            "tok?foo=1",
            "tok;evil=1",
            "tok#frag",
            "tok\r\n",
            "中文token",
        ] {
            assert!(
                parse_handover_token(bad).is_err(),
                "expected err for {bad:?}"
            );
        }

        assert_eq!(
            parse_handover_openid(r#"{"nid":123456}"#).unwrap(),
            "123456"
        );
        assert_eq!(
            parse_handover_openid(r#"{"openid":"op_99"}"#).unwrap(),
            "op_99"
        );
        assert_eq!(parse_handover_openid("987654").unwrap(), "987654");
        for bad in ["", "123&x=1", "123;y=2", "123 456"] {
            assert!(
                parse_handover_openid(bad).is_err(),
                "expected err for {bad:?}"
            );
        }
    }

    #[test]
    fn parse_credentials_payload_defaults_legacy_cn_and_supports_global() {
        let legacy = json!({"token": "tok_cn", "openid": "1001"});
        let parsed_cn = parse_credentials_payload(&legacy, 7).unwrap();
        assert_eq!(parsed_cn.server, PearpalServer::Cn);
        assert_eq!(parsed_cn.generation, 7);

        let global = json!({"server": "global", "token": "tok_gl", "openid": "4002"});
        let parsed_gl = parse_credentials_payload(&global, 9).unwrap();
        assert_eq!(parsed_gl.server, PearpalServer::Global);
        assert_eq!(parsed_gl.token, "tok_gl");
        assert_eq!(parsed_gl.openid, "4002");

        let unknown = json!({"server": "jp", "token": "tok", "openid": "1"});
        assert!(parse_credentials_payload(&unknown, 1).is_err());
    }

    #[test]
    fn auth_failure_recognizes_global_1801_and_need_login() {
        assert!(is_auth_failure(
            &json!({"code": 1801, "info": "need login."})
        ));
        assert!(is_auth_failure(
            &json!({"code": 403, "info": "Need login."})
        ));
        assert!(!is_auth_failure(&json!({"code": 503, "info": "busy"})));
        assert!(!is_auth_failure(&json!({"code": 0, "info": "OK"})));
        assert!(!is_auth_failure(&json!({
            "code": 1001,
            "info": "當前帳號下無角色資訊，請重新登錄"
        })));
        assert!(!is_auth_failure(&json!({
            "code": 1001,
            "info": "当前账号下无角色信息，请重新登录"
        })));
    }

    #[test]
    fn classify_map_user_info_failure_distinguishes_no_role_auth_and_other() {
        let valid = json!({"code": 0, "data": {"star": [], "dewdrop": []}});
        assert_eq!(classify_map_user_info_failure(PearpalServer::Global, &valid), None);

        let no_role_tc = json!({"code": 1001, "info": "當前帳號下無角色資訊，請重新登錄"});
        let tc_failure =
            classify_map_user_info_failure(PearpalServer::Global, &no_role_tc).unwrap();
        assert!(matches!(tc_failure, LoginCheckFailure::NoCharacter(_)));
        assert!(tc_failure.should_reset_login_window());
        assert!(tc_failure.message().contains("Steam"));

        let no_role_en = json!({"code": 1002, "msg": "No relevant character information"});
        let en_failure =
            classify_map_user_info_failure(PearpalServer::Global, &no_role_en).unwrap();
        assert!(matches!(en_failure, LoginCheckFailure::NoCharacter(_)));

        let expired = json!({"code": 1801, "info": "need login."});
        let exp_failure =
            classify_map_user_info_failure(PearpalServer::Global, &expired).unwrap();
        assert!(matches!(exp_failure, LoginCheckFailure::AuthExpired(_)));
        assert!(!exp_failure.should_reset_login_window());

        let unknown = json!({"code": 500, "info": "internal error"});
        let other_failure =
            classify_map_user_info_failure(PearpalServer::Cn, &unknown).unwrap();
        assert!(matches!(other_failure, LoginCheckFailure::Other(_)));
        assert!(!other_failure.should_reset_login_window());

        // Must not false-positive on "无效" when "角色" also appears.
        let invalid_perm = json!({"code": 1003, "info": "角色权限无效"});
        assert!(!is_no_character_failure(&invalid_perm));
        assert!(matches!(
            classify_map_user_info_failure(PearpalServer::Global, &invalid_perm).unwrap(),
            LoginCheckFailure::Other(_)
        ));
    }

    #[test]
    fn credential_script_targets_exact_host_and_uses_dual_source_candidates() {
        let script = build_credential_script(PearpalServer::Global, true, Some(true));
        assert!(script.contains("location.hostname !== 'pearpal.infoldgames.com'"));
        assert!(script.contains("domain=.infoldgames.com"));
        assert!(script.contains("decodeURIComponent"));
        assert!(script.contains("failedPairs"));
    }
}
