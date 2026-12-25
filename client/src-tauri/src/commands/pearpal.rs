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

const HOST: &str = "myl.nuanpaper.com";
const MAP_URL: &str = "https://myl.nuanpaper.com/tools/map";
// The map page waits on its spawner list, which can take ~19 s from outside mainland China and
// trips the page's own 15 s timeout, leaving it stuck at 99 %. The home page sets the same
// momoToken/momoNid and loads quickly everywhere, so login uses it and keep-alive falls back to it.
const HOME_URL: &str = "https://myl.nuanpaper.com/home";
const KEEPALIVE_INTERVAL_SECS: i64 = 3 * 3600;
const KEEPALIVE_FAILURE_COOLDOWN_SECS: i64 = 10 * 60;
const KEEPALIVE_PERIODIC_RETRY_SECS: i64 = 30 * 60;
const KEEPALIVE_RECENT_SUCCESS_SECS: i64 = 20;
const KEEPALIVE_TIMEOUT_SECS: u64 = 25;
const KEEPALIVE_PAGE_DWELL_MS: u64 = 6000;

static LOGIN_GENERATION: AtomicU64 = AtomicU64::new(0);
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

fn webview_data_dir() -> Result<PathBuf, String> {
    Ok(super::utils::get_app_data_dir()?.join("cache/pearpal-webview"))
}

fn desktop(window: &WebviewWindow) -> Result<(), String> {
    if window.label() != "main" {
        return Err("此操作仅可从主窗口发起。".into());
    }
    Ok(())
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
    if code == 401 {
        return true;
    }
    let text = response["info"]
        .as_str()
        .or_else(|| response["msg"].as_str())
        .or_else(|| response["message"].as_str())
        .unwrap_or("")
        .to_lowercase();
    if text.is_empty() {
        return false;
    }
    let auth = [
        "token", "登录", "登陆", "身份", "鉴权", "认证", "auth", "openid",
    ]
    .iter()
    .any(|word| text.contains(word));
    let invalid = [
        "过期",
        "无效",
        "失效",
        "失败",
        "错误",
        "invalid",
        "expired",
        "unauthorized",
        "fail",
    ]
    .iter()
    .any(|word| text.contains(word));
    (auth && invalid)
        || text.contains("未登录")
        || text.contains("请先登录")
        || text.contains("请重新登录")
        || text.contains("not logged")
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
pub(super) fn credentials() -> Result<Value, String> {
    let _guard = LOGIN_WRITE.lock().map_err(|_| "无法读取美鸭梨登录信息。")?;
    credentials_unlocked()
}

fn credentials_unlocked() -> Result<Value, String> {
    let encrypted =
        std::fs::read(directory()?.join("login.dat")).map_err(|_| "请先登录美鸭梨。")?;
    let mut raw = unprotect(&encrypted)?;
    let result = serde_json::from_slice(&raw).map_err(|_| "请重新登录美鸭梨。".to_string());
    raw.fill(0);
    result
}

pub(super) fn merge_status(patch: Value) -> bool {
    let Ok(_guard) = LOGIN_WRITE.lock() else {
        return false;
    };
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

async fn fetch_role_uid(client: &reqwest::Client, token: &str, openid: &str) -> Option<String> {
    let info: Value = client
        .post("https://myl-api.nuanpaper.com/v1/strategy/user/info/get")
        .timeout(Duration::from_secs(8))
        .json(&json!({ "client_id": 1106, "token": token, "openid": openid }))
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
    let uid = match &info["data"]["role"]["uid"] {
        Value::String(uid) => uid.clone(),
        Value::Number(uid) => uid.to_string(),
        _ => return None,
    };
    if !uid.is_empty() && uid.bytes().all(|c| c.is_ascii_digit()) {
        Some(uid)
    } else {
        None
    }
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
    security_framework::passwords::set_generic_password(keychain::SERVICE, keychain::ACCOUNT, bytes)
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
    let mut status: Value = std::fs::read(folder.join("status.json"))
        .ok()
        .and_then(|raw| serde_json::from_slice(&raw).ok())
        .filter(|value: &Value| value.is_object())
        .unwrap_or_else(|| json!({}));
    status["has_login"] = json!(folder.join("login.dat").is_file());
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
) -> Result<(), String> {
    desktop(&window)?;
    if !cfg!(any(windows, target_os = "macos")) {
        return Err("美鸭梨登录支持 Windows 和 macOS。".into());
    }
    let clear_session = switch_account.unwrap_or(false);
    let login_url: tauri::Url = HOME_URL.parse().unwrap();

    // Never compete with an active background keep-alive window.
    LOGIN_GENERATION.fetch_add(1, Ordering::SeqCst);
    if cancel_keepalive_window(&app) {
        tokio::time::sleep(Duration::from_millis(150)).await;
    }

    if let Some(login) = app.get_webview_window("pearpal-login") {
        if clear_session {
            let _ = login.clear_all_browsing_data();
            tokio::time::sleep(Duration::from_millis(200)).await;
            let _ = login.navigate(login_url);
        }
        let _ = login.show();
        let _ = login.set_focus();
        return Ok(());
    }
    let data = webview_data_dir()?;
    std::fs::create_dir_all(&data).map_err(|_| "无法创建美鸭梨登录目录。")?;
    let script = format!(
        r#"
(() => {{
  if (location.hostname !== 'myl.nuanpaper.com' || window.top !== window) return;
  if ({clear_session} && !sessionStorage.getItem('__maanikki_switch_cleared')) {{
    sessionStorage.setItem('__maanikki_switch_cleared', '1');
    localStorage.removeItem('momoToken');
    localStorage.removeItem('momoNid');
  }}
  let busy = false;
  let lastFailed = '';
  const timer = setInterval(async () => {{
    if (busy || !window.__TAURI_INTERNALS__) return;
    const momoToken = localStorage.getItem('momoToken');
    const momoNid = localStorage.getItem('momoNid');
    if (!momoToken || !momoNid) return;
    const pair = momoToken + '\0' + momoNid;
    if (pair === lastFailed) return;
    busy = true;
    try {{
      await window.__TAURI_INTERNALS__.invoke('pearpal_complete_login', {{ momoToken, momoNid }});
      clearInterval(timer);
    }} catch {{
      lastFailed = pair;
      busy = false;
    }}
  }}, 1000);
}})();
"#
    );
    if clear_session {
        let login = WebviewWindowBuilder::new(
            &app,
            "pearpal-login",
            WebviewUrl::External("about:blank".parse().unwrap()),
        )
        .title("美鸭梨登录")
        .inner_size(1100.0, 760.0)
        .min_inner_size(800.0, 600.0)
        .visible(false)
        .data_directory(data)
        .initialization_script(script)
        .on_navigation(|url| url.scheme() == "https" || url.as_str() == "about:blank")
        .build()
        .map_err(|_| "美鸭梨登录窗口创建失败。")?;
        let _ = login.clear_all_browsing_data();
        tokio::time::sleep(Duration::from_millis(200)).await;
        login
            .navigate(login_url)
            .map_err(|_| "美鸭梨登录页面加载失败。")?;
        let _ = login.show();
        let _ = login.set_focus();
    } else {
        WebviewWindowBuilder::new(&app, "pearpal-login", WebviewUrl::External(login_url))
            .title("美鸭梨登录")
            .inner_size(1100.0, 760.0)
            .min_inner_size(800.0, 600.0)
            .data_directory(data)
            .initialization_script(script)
            .on_navigation(|url| url.scheme() == "https")
            .build()
            .map_err(|_| "美鸭梨登录窗口创建失败。")?;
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
    if !matches!(label.as_str(), "pearpal-login" | "pearpal-keepalive")
        || window
            .url()
            .ok()
            .and_then(|url| url.host_str().map(str::to_owned))
            .as_deref()
            != Some(HOST)
    {
        return Err("登录来源无效。".into());
    }
    if momo_token.len() > 8192 || momo_nid.len() > 1024 {
        return Err("登录信息格式无效。".into());
    }
    let token: Value = serde_json::from_str(&momo_token).map_err(|_| "登录信息格式无效。")?;
    let token = token["token"]
        .as_str()
        .filter(|value| !value.is_empty() && value.len() <= 4096 && value.is_ascii())
        .ok_or("登录信息格式无效。")?;
    let nid: Value = serde_json::from_str(&momo_nid).unwrap_or(Value::String(momo_nid));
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
    if openid.is_empty() || openid.len() > 128 || !openid.is_ascii() {
        return Err("登录账号格式无效。".into());
    }
    let account = json!({ "token": token, "openid": openid });
    let client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(20))
        .build()
        .map_err(|_| "无法连接美鸭梨。")?;
    let response: Value = client
        .post("https://myl-api.nuanpaper.com/v1/strategy/map/user/info")
        .json(&json!({ "client_id": 1106, "token": token, "openid": openid }))
        .send()
        .await
        .map_err(|_| "美鸭梨连接失败，请稍后重试。")?
        .error_for_status()
        .map_err(|_| "美鸭梨服务暂不可用。")?
        .json()
        .await
        .map_err(|_| "美鸭梨返回格式无效。")?;
    if response["code"] != 0
        || !response["data"]["star"].is_array()
        || !response["data"]["dewdrop"].is_array()
    {
        if !is_keepalive {
            let _ = app.emit_to(
                "main",
                "pearpal-login-error",
                "登录已过期，请在美鸭梨页面重新登录。",
            );
        }
        return Err("登录已过期，请在美鸭梨页面重新登录。".into());
    }
    let role_uid = fetch_role_uid(&client, token, &openid).await;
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
        let prev_creds = credentials_unlocked().ok();
        let changed = prev_creds.as_ref().is_none_or(|prev| {
            prev["token"].as_str() != Some(token)
                || prev["openid"].as_str() != Some(openid.as_str())
        });

        super::utils::write_atomic(&folder.join("login.dat"), &encrypted)
            .map_err(|_| "无法保存登录信息。")?;

        let now = chrono::Utc::now().timestamp();
        let mut status = if is_keepalive {
            existing_status
        } else {
            serde_json::Map::new()
        };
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
        if let Some(uid) = role_uid {
            status.insert("uid".into(), json!(uid));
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

async fn run_keepalive(app: &tauri::AppHandle, reason: KeepAliveReason) -> KeepAliveOutcome {
    if !cfg!(any(windows, target_os = "macos")) {
        return KeepAliveOutcome::Skipped;
    }
    let _run_guard = keepalive_mutex().lock().await;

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

    let Ok(data) = webview_data_dir() else {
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

    let script = format!(
        r#"
(() => {{
  if (location.hostname !== 'myl.nuanpaper.com' || window.top !== window) return;
  const requireFresh = {require_fresh};
  const dwellMs = {KEEPALIVE_PAGE_DWELL_MS};
  const initialPair = (localStorage.getItem('momoToken') || '') + '\0' + (localStorage.getItem('momoNid') || '');
  let loadCompleteAt = document.readyState === 'complete' ? Date.now() : 0;
  if (!loadCompleteAt) {{
    window.addEventListener('load', () => {{
      if (!loadCompleteAt) loadCompleteAt = Date.now();
    }}, {{ once: true }});
  }}
  let busy = false;
  let lastFailed = '';
  const timer = setInterval(async () => {{
    if (busy || !window.__TAURI_INTERNALS__) return;
    if (!loadCompleteAt && document.readyState === 'complete') {{
      loadCompleteAt = Date.now();
    }}
    const momoToken = localStorage.getItem('momoToken');
    const momoNid = localStorage.getItem('momoNid');
    if (!momoToken || !momoNid) return;
    const pair = momoToken + '\0' + momoNid;
    if (pair === lastFailed) return;
    if (!requireFresh && pair === initialPair) {{
      if (!loadCompleteAt || Date.now() - loadCompleteAt < dwellMs) return;
    }}
    busy = true;
    try {{
      await window.__TAURI_INTERNALS__.invoke('pearpal_complete_login', {{ momoToken, momoNid }});
      clearInterval(timer);
    }} catch {{
      lastFailed = pair;
      busy = false;
    }}
  }}, 800);
}})();
"#
    );

    let map_url: tauri::Url = MAP_URL.parse().unwrap();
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
                // The map page did not hand over credentials in time (see HOME_URL); give the
                // home page one more full window before giving up.
                log::info!("PearPal keep-alive: map page timed out, retrying on the home page");
                if window.navigate(HOME_URL.parse().unwrap()).is_ok() {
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
                        match run_keepalive(&app, KeepAliveReason::OnAuthFailure).await {
                            KeepAliveOutcome::Refreshed { .. } => {
                                log::info!("PearPal keep-alive recovered session on agent request");
                            }
                            KeepAliveOutcome::Failed | KeepAliveOutcome::Cooldown => {
                                if merge_status(json!({
                                    "authenticated": false,
                                    "needs_keepalive": Value::Null,
                                    "error": "美鸭梨登录已过期，请重新登录。",
                                    "updated_at": chrono::Utc::now().timestamp(),
                                })) {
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
    {
        let _guard = LOGIN_WRITE.lock().map_err(|_| "无法清理登录信息。")?;
        for name in ["login.dat", "status.json"] {
            let path = directory()?.join(name);
            if path.exists() {
                std::fs::remove_file(path).map_err(|_| "清理美鸭梨登录信息失败。")?;
            }
        }
        forget_protected();
    }
    let _ = app.emit_to("main", "pearpal-login-changed", false);
    notify_login_changed();
    let login = if let Some(login) = app.get_webview_window("pearpal-login") {
        login
    } else {
        WebviewWindowBuilder::new(
            &app,
            "pearpal-login",
            WebviewUrl::External("about:blank".parse().unwrap()),
        )
        .visible(false)
        .data_directory(webview_data_dir()?)
        .build()
        .map_err(|_| "网页登录信息清理失败，应用登录信息已清除。")?
    };
    let result = login
        .clear_all_browsing_data()
        .map_err(|_| "网页登录信息清理失败，应用登录信息已清除。".to_string());
    let _ = login.close();
    result?;
    Ok(())
}
