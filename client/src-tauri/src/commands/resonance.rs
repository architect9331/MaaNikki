//! Read-only CN and Global resonance history. Credentials remain inside the pearpal module.
//! API/catalog reference: dastrokes/gongeo.us-nikki-tracker (MIT).
use super::pearpal::{GameRegion, PearpalServer};
use chrono::{NaiveDateTime, Utc};
use futures_util::StreamExt;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, HashMap},
    path::PathBuf,
    sync::{Arc, Mutex, OnceLock, RwLock},
    time::{Duration, Instant},
};
use tauri::{Emitter, Manager, WebviewWindow};
use tokio::sync::watch;

const INTERVAL: i64 = 30 * 60;
const RESPONSE_LIMIT: usize = 8 * 1024 * 1024;
type Pull = (String, String);

fn tlog_api_for_region(region: GameRegion) -> &'static str {
    match region {
        GameRegion::Cn => "https://x6cn-clickhouse.nuanpaper.com/v1/tlog",
        GameRegion::Eu => "https://x6en-clickhouse.infoldgames.com/v1/tlog",
        GameRegion::Asia => "https://x6asia-clickhouse.infoldgames.com/v1/tlog",
        GameRegion::Na => "https://x6us-clickhouse.infoldgames.com/v1/tlog",
        GameRegion::Tw => "https://x6tw-clickhouse.infoldgames.com/v1/tlog",
    }
}

#[derive(Clone, Deserialize, Serialize, Default)]
struct Settings {
    enabled: bool,
    active_account: Option<String>,
}

#[derive(Clone, Deserialize, Serialize)]
struct Banner {
    id: String,
    name: String,
    kind: u8,
    #[serde(default)]
    outfits: Vec<String>,
    #[serde(default)]
    runs: Vec<Value>,
}

#[derive(Deserialize)]
struct Catalog {
    updated_at: String,
    banners: Vec<Banner>,
    items: BTreeMap<String, Value>,
    #[serde(default)]
    outfits: BTreeMap<String, Value>,
}

#[derive(Clone, Deserialize, Serialize, PartialEq, Eq)]
struct NotebookPull {
    card_pool_id: String,
    pool_cnt: u64,
    result: String,
    rarity: u8,
    times_from_last_five_stars: u64,
    times_from_last_four_stars: u64,
}

#[derive(Clone, Deserialize, Serialize, Default)]
struct Notebook {
    pulls: BTreeMap<String, BTreeMap<u64, NotebookPull>>,
    updated_at: Option<i64>,
}

#[derive(Clone, Deserialize, Serialize, Default)]
struct BannerHistory {
    pulls: Vec<Pull>,
    updated_at: i64,
    possible_gap: bool,
    // The oldest second in the first page of a successfully synchronized,
    // descending API window. Old/imported histories establish this on a full read.
    #[serde(default)]
    incremental_since: Option<i64>,
}

struct BannerFetch {
    pulls: Vec<Pull>,
    incremental_since: Option<i64>,
}

#[derive(Clone, Deserialize, Serialize)]
struct History {
    schema_version: u32,
    account_key: String,
    uid: String,
    region: String,
    last_success: Option<i64>,
    banners: BTreeMap<String, BannerHistory>,
    #[serde(default)]
    notebook: Notebook,
}

#[derive(Clone, Serialize)]
struct AccountSummary {
    key: String,
    uid: String,
    region: String,
    total: usize,
    notebook_total: usize,
    last_success: Option<i64>,
}

struct Inner {
    settings: Settings,
    accounts: Vec<AccountSummary>,
    generation: u64,
    requested: bool,
    busy: bool,
    phase: String,
    error: Option<String>,
    auth_paused: bool,
    failures: u32,
    next_sync: i64,
    banner: Option<String>,
    page: usize,
    completed: usize,
    last_added: usize,
    last_notebook_added: usize,
    last_progress_emit: Option<Instant>,
}

pub struct ResonanceState {
    inner: Mutex<Inner>,
    changed: watch::Sender<u64>,
    catalog: RwLock<(String, Arc<Catalog>)>,
}

fn load_catalog() -> Arc<Catalog> {
    if let Some(path) =
        super::data_update::resolve_overlay_file("resource/data/resonance_catalog.json")
    {
        if let Ok(raw) = std::fs::read_to_string(&path) {
            if let Ok(parsed) = serde_json::from_str::<Catalog>(raw.trim_start_matches('\u{feff}'))
            {
                if !parsed.banners.is_empty() && !parsed.items.is_empty() {
                    return Arc::new(parsed);
                }
            }
        }
    }
    Arc::new(
        serde_json::from_str(include_str!("../data/resonance_catalog.json"))
            .expect("embedded resonance catalog"),
    )
}

fn folder() -> Result<PathBuf, String> {
    Ok(super::utils::get_app_data_dir()?.join("config/resonance"))
}

fn save<T: Serialize>(path: PathBuf, value: &T) -> Result<(), String> {
    let raw = serde_json::to_vec(value).map_err(|_| "共鸣记录编码失败。")?;
    super::utils::write_atomic(&path, &raw).map_err(|_| "无法保存共鸣记录。".into())
}

fn valid_key(key: &str) -> bool {
    super::account_state::valid_account_key(key)
}

fn load_history(key: &str) -> Result<History, String> {
    let (expected_region, expected_uid) =
        super::account_state::parse_account_key(key).ok_or("共鸣记录账号无效。")?;
    let role = super::account_state::read_role(key)?;
    let history: History = serde_json::from_value(role["resonance"].clone())
        .map_err(|_| "无法读取账号的共鸣记录。")?;
    if history.schema_version != 2
        || history.account_key != key
        || history.uid != expected_uid
        || history.region != expected_region
    {
        return Err("共鸣记录版本或账号不匹配。".into());
    }
    Ok(history)
}

fn save_history(history: &History) -> Result<(), String> {
    let Some((expected_region, expected_uid)) =
        super::account_state::parse_account_key(&history.account_key)
    else {
        return Err("共鸣记录账号无效。".into());
    };
    if history.uid != expected_uid || history.region != expected_region {
        return Err("共鸣记录账号无效。".into());
    }
    super::account_state::update_role(&history.account_key, |role| {
        role["resonance"] = serde_json::to_value(history).map_err(|_| "共鸣记录编码失败。")?;
        Ok(())
    })
}

fn migrate_history(old: History, marker: &str) -> Result<(), String> {
    let key = format!("CN:{}", old.uid);
    if !valid_key(&key)
        || old.region != "CN"
        || !matches!(old.schema_version, 1 | 2)
        || old.schema_version == 2 && old.account_key != key
    {
        return Err("旧共鸣记录账号无效。".into());
    }
    super::account_state::update_role(&key, |role| {
        if role["migration"]["resonance"][marker] == true {
            return Ok(());
        }
        let mut history = if role["resonance"].is_object() {
            serde_json::from_value::<History>(role["resonance"].clone())
                .map_err(|_| "共鸣记录存档格式无效。")?
        } else {
            History {
                schema_version: 2,
                account_key: key.clone(),
                uid: old.uid.clone(),
                region: "CN".into(),
                last_success: None,
                banners: BTreeMap::new(),
                notebook: Notebook::default(),
            }
        };
        if history.schema_version != 2
            || history.account_key != key
            || history.uid != old.uid
            || history.region != "CN"
        {
            return Err("共鸣记录版本或账号不匹配。".into());
        }
        for (id, entry) in old.banners {
            let current = history.banners.entry(id).or_default();
            let updated_at = current.updated_at.max(entry.updated_at);
            merge(current, entry.pulls).map_err(|e| e.message)?;
            current.possible_gap |= entry.possible_gap;
            current.updated_at = updated_at;
        }
        let notebook_time = history.notebook.updated_at.max(old.notebook.updated_at);
        let old_pulls = old
            .notebook
            .pulls
            .into_values()
            .flat_map(|rows| rows.into_values())
            .collect();
        merge_notebook(&mut history.notebook, old_pulls).map_err(|e| e.message)?;
        history.notebook.updated_at = notebook_time;
        history.last_success = history.last_success.max(old.last_success);
        role["resonance"] = serde_json::to_value(history).map_err(|_| "共鸣记录编码失败。")?;
        role["migration"]["resonance"][marker] = json!(true);
        Ok(())
    })
}

fn account_histories(settings: &mut Settings) -> Result<Vec<AccountSummary>, String> {
    let root = super::utils::get_app_data_dir()?;
    if let Some(journal) = super::utils::read_json(&root.join("config/account_state.json"))?
    {
        if let Some(accounts) = journal["resonance"]["accounts"].as_object() {
            for (key, value) in accounts {
                let old: History =
                    serde_json::from_value(value.clone()).map_err(|_| "旧共鸣记录格式无效。")?;
                if old.schema_version != 2 || old.account_key != *key {
                    return Err("旧共鸣记录版本或账号不匹配。".into());
                }
                if super::account_state::read_role(key)?["migration"]["resonance"]["journal_v2"]
                    != true
                {
                    migrate_history(old, "journal_v2")?;
                }
            }
        }
    }
    if let Ok(entries) = std::fs::read_dir(folder()?) {
        for entry in entries.flatten() {
            let path = entry.path();
            let Some(stem) = path.file_stem().and_then(|s| s.to_str()) else {
                continue;
            };
            if path.extension().and_then(|s| s.to_str()) != Some("json") || stem.len() != 64 {
                continue;
            }
            let old: History = serde_json::from_value(
                super::utils::read_json(&path)?.ok_or("旧共鸣存档不存在。")?,
            )
            .map_err(|_| "旧共鸣存档格式无效。")?;
            if old.schema_version != 1 || old.account_key != stem {
                return Err("旧共鸣存档版本或账号不匹配。".into());
            }
            let key = format!("CN:{}", old.uid);
            if settings.active_account.as_deref() == Some(stem) {
                settings.active_account = Some(key.clone());
            }
            if super::account_state::read_role(&key)?["migration"]["resonance"][stem] != true {
                migrate_history(old, stem)?;
            }
        }
    }
    save(folder()?.join("settings.json"), settings)?;
    let mut accounts = Vec::new();
    for key in super::account_state::account_keys()? {
        if super::account_state::read_role(&key)?["resonance"].is_object() {
            accounts.push(summary(&load_history(&key)?));
        }
    }
    Ok(accounts)
}

fn summary(history: &History) -> AccountSummary {
    AccountSummary {
        key: history.account_key.clone(),
        uid: history.uid.clone(),
        region: history.region.clone(),
        total: history.banners.values().map(|b| b.pulls.len()).sum(),
        notebook_total: history.notebook.pulls.values().map(|p| p.len()).sum(),
        last_success: history.last_success,
    }
}

impl ResonanceState {
    fn current_catalog(&self) -> Arc<Catalog> {
        let overlay_version = super::data_update::active_overlay_version();
        if let Ok(guard) = self.catalog.read() {
            if guard.0 == overlay_version {
                return guard.1.clone();
            }
        }
        let reloaded = load_catalog();
        if let Ok(mut guard) = self.catalog.write() {
            *guard = (overlay_version, reloaded.clone());
        }
        reloaded
    }

    fn snapshot(&self) -> Value {
        let catalog = self.current_catalog();
        let inner = self.inner.lock().unwrap();
        json!({
            "enabled": inner.settings.enabled, "active_account": inner.settings.active_account,
            "accounts": inner.accounts, "busy": inner.busy, "phase": inner.phase,
            "error": inner.error, "auth_paused": inner.auth_paused,
            "next_sync": if inner.settings.enabled && !inner.auth_paused { Some(inner.next_sync) } else { None },
            "banner": inner.banner, "page": inner.page, "completed": inner.completed,
            "banner_count": catalog.banners.len(), "last_added": inner.last_added,
            "last_notebook_added": inner.last_notebook_added,
            "catalog_updated_at": catalog.updated_at, "interval_minutes": INTERVAL / 60,
        })
    }

    fn publish(&self, app: &tauri::AppHandle) {
        if let Ok(mut inner) = self.inner.lock() {
            inner.last_progress_emit = Some(Instant::now());
        }
        let _ = app.emit_to("main", "resonance-status", self.snapshot());
    }

    fn progress(&self, app: &tauri::AppHandle, banner: &Banner, page: usize, completed: usize) {
        let should_emit = {
            let mut inner = self.inner.lock().unwrap();
            let banner_changed = inner.banner.as_deref() != Some(banner.name.as_str());
            inner.banner = Some(banner.name.clone());
            inner.page = page;
            inner.completed = completed;
            let elapsed = inner
                .last_progress_emit
                .map_or(true, |last| last.elapsed() >= Duration::from_millis(1500));
            if elapsed || (banner_changed && inner.last_progress_emit.is_none()) {
                inner.last_progress_emit = Some(Instant::now());
                true
            } else {
                false
            }
        };
        if should_emit {
            let _ = app.emit_to("main", "resonance-status", self.snapshot());
        }
    }
}

pub fn start(app: &tauri::AppHandle) {
    let mut error = None;
    let mut settings = folder()
        .and_then(|f| {
            let path = f.join("settings.json");
            if !path.exists() {
                return Ok(Settings::default());
            }
            serde_json::from_slice(&std::fs::read(path).map_err(|_| "无法读取共鸣设置。")?)
                .map_err(|_| "共鸣设置文件损坏。".to_string())
        })
        .unwrap_or_else(|reason| {
            error = Some(reason);
            Settings::default()
        });
    let accounts = account_histories(&mut settings).unwrap_or_else(|reason| {
        error = Some(reason);
        Vec::new()
    });
    let next_sync = settings
        .active_account
        .as_ref()
        .and_then(|key| {
            accounts
                .iter()
                .find(|a| &a.key == key)
                .and_then(|a| a.last_success)
        })
        .map(|time| time + INTERVAL)
        .unwrap_or(0);
    let state = Arc::new(ResonanceState {
        inner: Mutex::new(Inner {
            settings,
            accounts,
            generation: 0,
            requested: false,
            busy: false,
            phase: "idle".into(),
            error,
            auth_paused: false,
            failures: 0,
            next_sync,
            banner: None,
            page: 0,
            completed: 0,
            last_added: 0,
            last_notebook_added: 0,
            last_progress_emit: None,
        }),
        changed: watch::channel(0).0,
        catalog: RwLock::new((
            super::data_update::active_overlay_version(),
            load_catalog(),
        )),
    });
    app.manage(state.clone());
    let watcher_app = app.clone();
    let watcher_state = state.clone();
    tauri::async_runtime::spawn(async move {
        let mut login_changes = super::pearpal::subscribe_login_changes();
        let mut overlay_updates = super::data_update::subscribe_overlay_updates();
        loop {
            tokio::select! {
                res = login_changes.changed() => {
                    if res.is_err() {
                        break;
                    }
                    handle_login_changed(&watcher_app, &watcher_state);
                }
                res = overlay_updates.changed() => {
                    if res.is_err() {
                        break;
                    }
                    let _ = watcher_state.current_catalog();
                    watcher_state
                        .changed
                        .send_modify(|version| *version = version.wrapping_add(1));
                    watcher_state.publish(&watcher_app);
                }
            }
        }
    });
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        worker(app, state).await;
    });
}

fn handle_login_changed(app: &tauri::AppHandle, state: &ResonanceState) {
    {
        let mut inner = state.inner.lock().unwrap();
        inner.generation += 1;
        inner.auth_paused = false;
        inner.error = None;
        inner.failures = 0;
        inner.next_sync = 0;
    }
    state
        .changed
        .send_modify(|version| *version = version.wrapping_add(1));
    state.publish(app);
}

fn desktop(window: &WebviewWindow) -> Result<(), String> {
    if window.label() != "main" {
        return Err("请在主窗口操作共鸣记录。".into());
    }
    Ok(())
}

#[tauri::command]
pub fn resonance_status(
    window: WebviewWindow,
    state: tauri::State<'_, Arc<ResonanceState>>,
) -> Result<Value, String> {
    desktop(&window)?;
    Ok(state.snapshot())
}

#[tauri::command]
pub fn resonance_set_enabled(
    app: tauri::AppHandle,
    window: WebviewWindow,
    state: tauri::State<'_, Arc<ResonanceState>>,
    enabled: bool,
) -> Result<Value, String> {
    desktop(&window)?;
    {
        let mut inner = state.inner.lock().unwrap();
        let mut settings = inner.settings.clone();
        settings.enabled = enabled;
        save(folder()?.join("settings.json"), &settings)?;
        inner.settings = settings;
        inner.generation += 1;
        inner.auth_paused = false;
        inner.error = None;
        inner.next_sync = 0;
        inner.requested = false;
    }
    state
        .changed
        .send_modify(|version| *version = version.wrapping_add(1));
    state.publish(&app);
    Ok(state.snapshot())
}

#[tauri::command]
pub fn resonance_sync(
    app: tauri::AppHandle,
    window: WebviewWindow,
    state: tauri::State<'_, Arc<ResonanceState>>,
) -> Result<Value, String> {
    desktop(&window)?;
    {
        let mut inner = state.inner.lock().unwrap();
        if inner.busy {
            return Ok(json!({"accepted": false}));
        }
        inner.requested = true;
        inner.auth_paused = false;
        inner.next_sync = 0;
    }
    state
        .changed
        .send_modify(|version| *version = version.wrapping_add(1));
    state.publish(&app);
    Ok(json!({"accepted": true}))
}

struct CachedSuitThumbIndex {
    path: PathBuf,
    stamp: super::utils::FileStamp,
    by_suit_id: HashMap<String, String>,
    by_name: HashMap<String, String>,
}

static SUIT_THUMB_INDEX_CACHE: OnceLock<Mutex<Option<CachedSuitThumbIndex>>> = OnceLock::new();

fn build_outfit_thumbs(catalog: &Catalog) -> BTreeMap<String, String> {
    let Ok(scoring_path) =
        super::data_update::resolve_data_file("resource/data/wardrobe_scoring.json")
    else {
        return BTreeMap::new();
    };
    let stamp = super::utils::file_stamp(&scoring_path);
    let cache = SUIT_THUMB_INDEX_CACHE.get_or_init(|| Mutex::new(None));
    let Ok(mut guard) = cache.lock() else {
        return BTreeMap::new();
    };
    let needs_reload = guard
        .as_ref()
        .is_none_or(|idx| idx.path != scoring_path || idx.stamp != stamp);
    if needs_reload {
        let mut by_suit_id = HashMap::new();
        let mut by_name = HashMap::new();
        if let Ok(Some(doc)) = super::utils::read_json(&scoring_path) {
            if let Some(suits) = doc["suits"].as_array() {
                for suit in suits {
                    let Some(thumb_key) = suit["id"].as_str() else {
                        continue;
                    };
                    if let Some(sid) = suit["suit_id"].as_u64() {
                        by_suit_id.insert(sid.to_string(), thumb_key.to_owned());
                    }
                    if let Some(name) = suit["name"].as_str() {
                        by_name
                            .entry(name.to_owned())
                            .or_insert_with(|| thumb_key.to_owned());
                    }
                    if let Some(variants) = suit["variants"].as_array() {
                        for variant in variants {
                            if let (Some(v_sid), Some(v_id)) =
                                (variant["suit_id"].as_u64(), variant["id"].as_str())
                            {
                                by_suit_id.insert(v_sid.to_string(), v_id.to_owned());
                            }
                        }
                    }
                }
            }
        }
        *guard = Some(CachedSuitThumbIndex {
            path: scoring_path,
            stamp,
            by_suit_id,
            by_name,
        });
    }
    let Some(idx) = guard.as_ref() else {
        return BTreeMap::new();
    };
    let mut out = BTreeMap::new();
    for (oid, outfit) in &catalog.outfits {
        let matched = idx.by_suit_id.get(oid).or_else(|| {
            outfit["name"]
                .as_str()
                .and_then(|name| idx.by_name.get(name))
        });
        if let Some(key) = matched {
            out.insert(oid.clone(), key.clone());
        }
    }
    out
}

#[tauri::command]
pub fn resonance_history(
    window: WebviewWindow,
    state: tauri::State<'_, Arc<ResonanceState>>,
    account_key: String,
) -> Result<Value, String> {
    desktop(&window)?;
    let catalog = state.current_catalog();
    let history = load_history(&account_key)?;
    let mut items: BTreeMap<&str, &Value> = BTreeMap::new();
    for banner in history.banners.values() {
        for (_, item) in &banner.pulls {
            if let Some(info) = catalog.items.get(item) {
                items.insert(item, info);
            }
        }
    }
    for banner in history.notebook.pulls.values() {
        for pull in banner.values() {
            if let Some(info) = catalog.items.get(&pull.result) {
                items.insert(&pull.result, info);
            }
        }
    }
    // Include all outfit parts so missing pieces have names too.
    for outfit in catalog.outfits.values() {
        if let Some(parts) = outfit["items"].as_array() {
            for part in parts.iter().filter_map(Value::as_str) {
                if let Some(info) = catalog.items.get(part) {
                    items.insert(part, info);
                }
            }
        }
    }
    let outfit_thumbs = build_outfit_thumbs(&catalog);
    Ok(json!({
        "history": history,
        "banners": catalog.banners,
        "items": items,
        "outfits": catalog.outfits,
        "outfit_thumbs": outfit_thumbs,
    }))
}

fn map_sync_error(app: &tauri::AppHandle, err: SyncError) -> String {
    log::warn!(
        "PearPal notebook sync failed (auth={}): {}",
        err.auth,
        err.message
    );
    let patch = json!({
        "authenticated": false,
        "error": err.message,
        "updated_at": Utc::now().timestamp(),
    });
    let merged = match err.pearpal_generation {
        Some(gen) => super::pearpal::merge_status_if_current(gen, patch),
        None => super::pearpal::merge_status(patch),
    };
    if err.auth && merged {
        let _ = app.emit_to("main", "pearpal-login-changed", false);
    }
    err.message
}

fn extract_role_identity(
    info: &Value,
    server: PearpalServer,
    known_uid: Option<&str>,
) -> Result<(String, GameRegion, u64), SyncError> {
    let role = &info["data"]["role"];
    let uid = match &role["uid"] {
        Value::String(uid) => uid.trim().to_string(),
        Value::Number(uid) => uid.to_string(),
        _ => String::new(),
    };
    if uid.is_empty() || uid == "0" {
        // When a PearPal session is half-expired, user/info/get may still return code 0
        // with an empty role object. If this logged-in session previously resolved a UID,
        // treat the sudden disappearance as expired auth so silent keep-alive can recover.
        if known_uid.is_some() {
            log::warn!(
                "PearPal user/info/get returned empty role UID for a previously bound session; treating as expired auth"
            );
            return Err(auth_error());
        }
        return Err(failure("美鸭梨尚未绑定游戏角色，请在美鸭梨完成绑定。"));
    }
    if uid.len() > 32 || !uid.bytes().all(|c| c.is_ascii_digit()) {
        return Err(failure("美鸭梨角色 UID 格式无效。"));
    }
    let zone_id = role["zone_id"]
        .as_u64()
        .or_else(|| role["zone_id"].as_str().and_then(|s| s.parse().ok()));
    let Some(zone_id) = zone_id else {
        return Err(failure("美鸭梨角色大区信息缺失，请重新登录。"));
    };
    if !server.allows_zone_id(zone_id) {
        return Err(failure(match server {
            PearpalServer::Cn => "请登录美鸭梨国服角色。",
            PearpalServer::Global => "当前国际服美鸭梨绑定角色大区暂不支持。",
        }));
    }
    let Some(region) = GameRegion::from_zone_id(zone_id) else {
        return Err(failure("当前美鸭梨绑定角色大区暂不支持。"));
    };
    Ok((uid, region, zone_id))
}

#[tauri::command]
pub async fn pearpal_sync_notebook(
    app: tauri::AppHandle,
    window: WebviewWindow,
    state: tauri::State<'_, Arc<ResonanceState>>,
) -> Result<Value, String> {
    desktop(&window)?;
    let client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(20))
        .build()
        .map_err(|_| "无法创建美鸭梨连接。".to_string())?;

    let mut attempt = 0;
    let (creds, uid, region, zone_id, notebook_response) = loop {
        let creds = super::pearpal::credentials_v2()?;
        let known_uid = super::pearpal::known_uid();

        let identity_result = async {
            let info = response_json(
                client
                    .post(format!(
                        "{}/v1/strategy/user/info/get",
                        creds.server.api_base()
                    ))
                    .json(&json!({
                        "client_id": creds.server.client_id(),
                        "token": creds.token,
                        "openid": creds.openid
                    })),
            )
            .await?;
            require_success(&info, "美鸭梨账号获取")?;
            extract_role_identity(&info, creds.server, known_uid.as_deref())
        }
        .await
        .map_err(|err| err.with_generation(creds.generation));

        let (uid, region, zone_id) = match identity_result {
            Ok(identity) => identity,
            Err(err) => {
                if err.auth && attempt == 0 && super::pearpal::try_silent_keepalive(&app).await {
                    attempt += 1;
                    continue;
                }
                return Err(map_sync_error(&app, err));
            }
        };

        match fetch_notebook_response(&client, creds.server, &creds.token, &creds.openid)
            .await
            .map_err(|err| err.with_generation(creds.generation))
        {
            Ok(response) => break (creds, uid, region, zone_id, response),
            Err(err) => {
                if err.auth && attempt == 0 && super::pearpal::try_silent_keepalive(&app).await {
                    attempt += 1;
                    continue;
                }
                return Err(map_sync_error(&app, err));
            }
        }
    };

    super::pearpal::merge_status_if_current(
        creds.generation,
        json!({
            "server": creds.server.as_str(),
            "uid": uid,
            "zone_id": zone_id,
            "region": region.as_str(),
            "authenticated": true,
            "error": "",
        }),
    );
    let account_key = format!("{}:{uid}", region.as_str());
    let role = super::account_state::read_role(&account_key)?;
    let mut history = if role["resonance"].is_object() {
        load_history(&account_key)?
    } else {
        History {
            schema_version: 2,
            account_key: account_key.clone(),
            uid,
            region: region.as_str().into(),
            last_success: None,
            banners: BTreeMap::new(),
            notebook: Notebook::default(),
        }
    };
    save_pearpal_notebook_observations(
        &client,
        creds.server,
        &account_key,
        &notebook_response,
        Some(&app),
        true,
    )
    .await
    .map_err(|e| map_sync_error(&app, e.with_generation(creds.generation)))?;
    let rows = parse_notebook_pulls(&notebook_response).ok();
    if let Some(rows) = rows {
        if merge_notebook(&mut history.notebook, rows).is_ok() {
            let _ = save_history(&history);
            {
                let mut inner = state.inner.lock().unwrap();
                inner
                    .accounts
                    .retain(|account| account.key != history.account_key);
                inner.accounts.push(summary(&history));
            }
            state.publish(&app);
        }
    }
    let updated_role = super::account_state::read_role(&account_key)?;
    Ok(updated_role["observations"]["pearpal_notebook"].clone())
}

#[tauri::command]
pub fn resonance_export(window: WebviewWindow, account_key: String) -> Result<String, String> {
    desktop(&window)?;
    let history = load_history(&account_key)?;
    let pulls: BTreeMap<_, _> = history
        .banners
        .iter()
        .map(|(id, b)| (id, b.pulls.iter().rev().collect::<Vec<_>>()))
        .collect();
    let pearpal: BTreeMap<_, _> = history.notebook.pulls.iter().map(|(id, rows)| {
        (id, rows.values().map(|row| json!({
            "card_pool_id": row.card_pool_id, "pool_cnt": row.pool_cnt, "result": row.result,
            "rarity": row.rarity.to_string(), "times_from_last_five_stars": row.times_from_last_five_stars,
            "times_from_last_four_stars": row.times_from_last_four_stars,
        })).collect::<Vec<_>>())
    }).collect();
    serde_json::to_string_pretty(&json!({
        "schema_version": 1, "source": "MaaNikki", "uid": history.uid,
        "region": history.region, "exported_at": Utc::now().to_rfc3339(), "pulls": pulls, "pearpal": pearpal,
    }))
    .map_err(|_| "共鸣记录导出失败。".into())
}

#[derive(Debug)]
struct SyncError {
    message: String,
    auth: bool,
    pearpal_generation: Option<u64>,
}
impl SyncError {
    fn with_generation(mut self, generation: u64) -> Self {
        if self.pearpal_generation.is_none() {
            self.pearpal_generation = Some(generation);
        }
        self
    }
}
impl From<String> for SyncError {
    fn from(message: String) -> Self {
        Self {
            message,
            auth: false,
            pearpal_generation: None,
        }
    }
}
fn failure(message: &str) -> SyncError {
    message.to_string().into()
}
fn auth_error() -> SyncError {
    SyncError {
        message: "美鸭梨登录已过期，请重新登录。".into(),
        auth: true,
        pearpal_generation: None,
    }
}

fn require_success(response: &Value, operation: &str) -> Result<(), SyncError> {
    let code = response["code"]
        .as_i64()
        .ok_or_else(|| failure("共鸣记录接口格式发生变化。"))?;
    if code == 0 {
        return Ok(());
    }
    if super::pearpal::is_auth_failure(response) {
        return Err(auth_error());
    }
    Err(failure(&format!(
        "{operation}失败（代码 {code}），稍后重试。"
    )))
}

// Do not propagate reqwest errors: verify URLs contain authentication query parameters.
async fn response_json(request: reqwest::RequestBuilder) -> Result<Value, SyncError> {
    response_value(request, false).await
}

async fn response_value(
    request: reqwest::RequestBuilder,
    compressed: bool,
) -> Result<Value, SyncError> {
    let response = request
        .send()
        .await
        .map_err(|_| failure("共鸣记录连接失败，稍后自动重试。"))?;
    if matches!(response.status().as_u16(), 401 | 403) {
        return Err(auth_error());
    }
    let response = response
        .error_for_status()
        .map_err(|_| failure("共鸣记录服务暂不可用。"))?;
    let mut stream = response.bytes_stream();
    let mut raw = Vec::new();
    while let Some(chunk) = stream.next().await {
        let chunk = chunk.map_err(|_| failure("共鸣记录下载中断。"))?;
        if raw.len() + chunk.len() > RESPONSE_LIMIT {
            return Err(failure("共鸣记录响应过大。"));
        }
        raw.extend_from_slice(&chunk);
    }
    if compressed
        && !matches!(
            raw.iter().find(|b| !b.is_ascii_whitespace()),
            Some(b'{') | Some(b'[')
        )
    {
        let length =
            snap::raw::decompress_len(&raw).map_err(|_| failure("美鸭梨手账压缩格式发生变化。"))?;
        if length > RESPONSE_LIMIT {
            return Err(failure("美鸭梨手账解压数据过大。"));
        }
        raw = snap::raw::Decoder::new()
            .decompress_vec(&raw)
            .map_err(|_| failure("美鸭梨手账解压失败。"))?;
    }
    serde_json::from_slice(&raw).map_err(|_| failure("共鸣记录接口格式发生变化。"))
}

fn normalize_color_name(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.contains('彩') {
        "彩".into()
    } else {
        trimmed.trim_end_matches('色').to_string()
    }
}

fn load_blessing_suit_rarities() -> BTreeMap<String, u64> {
    let mut rarities = BTreeMap::new();
    let Ok(path) = super::data_update::resolve_data_file("resource/data/blessing_catalog.json")
    else {
        return rarities;
    };
    let Ok(Some(catalog)) = super::utils::read_json(&path) else {
        return rarities;
    };
    if let Some(sets) = catalog["sets"].as_array() {
        for set in sets {
            if let (Some(name), Some(rarity)) = (set["name"].as_str(), set["rarity"].as_u64()) {
                rarities.insert(name.to_owned(), rarity);
            }
        }
    }
    rarities
}

async fn save_pearpal_notebook_observations(
    client: &reqwest::Client,
    server: PearpalServer,
    account_key: &str,
    notebook_response: &Value,
    app: Option<&tauri::AppHandle>,
    require_catalog: bool,
) -> Result<Value, SyncError> {
    let suit_res = match response_json(
        client
            .post(format!("{}/v1/strategy/main/suit/list", server.api_base()))
            .json(&json!({"client_id": server.client_id()})),
    )
    .await
    {
        Ok(res) => match require_success(&res, "美鸭梨祝福闪光图鉴目录获取") {
            Ok(()) => Some(res),
            Err(err) if require_catalog => return Err(err),
            Err(_) => None,
        },
        Err(err) if require_catalog => return Err(err),
        Err(_) => None,
    };

    let catalog_rarities = load_blessing_suit_rarities();
    let mut suits = BTreeMap::<String, (String, u64)>::new();
    let mut items = BTreeMap::<String, (String, String, u64)>::new();
    let mut colors = BTreeMap::<String, String>::new();

    if let Some(data) = suit_res.as_ref().and_then(|v| v.get("data")) {
        if let Some(list) = data["magic_ball_suit_list"].as_array() {
            for entry in list {
                let flag = entry["flag"]
                    .as_str()
                    .map(str::to_owned)
                    .or_else(|| entry["flag"].as_u64().map(|n| n.to_string()));
                let name = entry["name"]
                    .as_array()
                    .and_then(|arr| {
                        arr.iter()
                            .find(|n| n["lang"].as_str() == Some("zh-cn"))
                            .or_else(|| arr.first())
                    })
                    .and_then(|n| n["text"].as_str())
                    .map(str::to_owned);
                // Pear-Pal suit/list uses suit_level=2 for 5-star Eurekas and suit_level=1 for 4-star Eurekas.
                let raw_level = entry["suit_level"]
                    .as_u64()
                    .or_else(|| entry["suit_level"].as_str().and_then(|s| s.parse().ok()))
                    .unwrap_or(0);
                if let (Some(flag), Some(name)) = (flag, name) {
                    let rarity = catalog_rarities
                        .get(&name)
                        .copied()
                        .unwrap_or(match raw_level {
                            2 => 5,
                            1 => 4,
                            _ => 0,
                        });
                    suits.insert(flag, (name, rarity));
                }
            }
        }
        if let Some(list) = data["magic_ball_item_list"].as_array() {
            for entry in list {
                let flag = entry["flag"]
                    .as_str()
                    .map(str::to_owned)
                    .or_else(|| entry["flag"].as_u64().map(|n| n.to_string()));
                let suit_flag = entry["suit_flag"]
                    .as_str()
                    .map(str::to_owned)
                    .or_else(|| entry["suit_flag"].as_u64().map(|n| n.to_string()));
                let pos = entry["position_type"].as_u64().unwrap_or(0);
                let slot = match pos {
                    1 => Some("头部"),
                    2 => Some("手部"),
                    3 => Some("脚部"),
                    _ => None,
                };
                if let (Some(flag), Some(suit_flag), Some(slot)) = (flag, suit_flag, slot) {
                    if let Some((suit_name, rarity)) = suits.get(&suit_flag) {
                        items.insert(flag, (suit_name.clone(), slot.to_owned(), *rarity));
                    }
                }
            }
        }
        if let Some(list) = data["magic_ball_color_list"].as_array() {
            for entry in list {
                let flag = entry["flag"]
                    .as_str()
                    .map(str::to_owned)
                    .or_else(|| entry["flag"].as_u64().map(|n| n.to_string()));
                let color_text = entry["color_type"]
                    .as_str()
                    .or_else(|| {
                        entry["name"]
                            .as_array()
                            .and_then(|arr| arr.first())
                            .and_then(|n| n["text"].as_str())
                    })
                    .map(normalize_color_name);
                if let (Some(flag), Some(color)) = (flag, color_text) {
                    if !color.is_empty() {
                        colors.insert(flag, color);
                    }
                }
            }
        }
    }

    let catalog_ready = !items.is_empty() && !colors.is_empty();
    if require_catalog && !catalog_ready {
        return Err(failure("美鸭梨祝福闪光图鉴目录格式发生变化。"));
    }
    let self_info = &notebook_response["info_from_self"];
    if require_catalog
        && (!self_info.is_object()
            || (!self_info["magic_ball_list"].is_array()
                && !self_info["magic_ball_list"].is_null()))
    {
        return Err(failure("美鸭梨手账祝福闪光图鉴格式发生变化。"));
    }

    let mut five_star_colors = Vec::new();
    let mut four_star_colors = Vec::new();
    if catalog_ready {
        if let Some(ball_list) = self_info["magic_ball_list"].as_array() {
            for row in ball_list {
                let item_id = row["magic_ball_id"]
                    .as_str()
                    .map(str::to_owned)
                    .or_else(|| row["magic_ball_id"].as_u64().map(|n| n.to_string()));
                let color_id = row["magic_ball_color"]
                    .as_str()
                    .map(str::to_owned)
                    .or_else(|| row["magic_ball_color"].as_u64().map(|n| n.to_string()));
                if let (Some(item_id), Some(color_id)) = (item_id, color_id) {
                    if let (Some((suit_name, slot, rarity)), Some(color)) =
                        (items.get(&item_id), colors.get(&color_id))
                    {
                        let item = json!({
                            "name": suit_name,
                            "slot": slot,
                            "color": color,
                        });
                        if *rarity == 5 {
                            five_star_colors.push(item);
                        } else if *rarity == 4 {
                            four_star_colors.push(item);
                        }
                    }
                }
            }
        }
    }

    let gm = &notebook_response["info_from_gm"];
    let dispatch = gm["dispatch"]
        .as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(|d| {
                    let text = d["text"].as_str()?.trim();
                    if text.is_empty() {
                        return None;
                    }
                    Some(json!({
                        "reward_id": d["reward_id"],
                        "text": text,
                        "spend_time": d["spend_time"],
                        "start_time": d["start_time"],
                    }))
                })
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();

    let (region, uid) = super::account_state::parse_account_key(account_key).unwrap_or(("CN", ""));
    let updated_at = Utc::now().to_rfc3339();
    let summary_json = json!({
        "login_days": self_info["login_days"],
        "total_play_time": self_info["total_play_time"],
        "cloth_num": gm["cloth_num"],
        "achievement_num": gm["achievement_num"],
        "box_num": gm["box_num"],
        "designdrawing_num": gm["designdrawing_num"],
        "permanent_tower": gm["permanent_tower"],
        "periodic_tower": gm["periodic_tower"],
        "energy": gm["energy"],
        "daily_task": gm["daily_task"],
    });

    let mut saved_payload = Value::Null;
    super::account_state::update_role(account_key, |role| {
        let prev = role["observations"]["pearpal_notebook"].clone();
        let payload = if catalog_ready {
            json!({
                "schema_version": 2,
                "account_key": account_key,
                "region": region,
                "uid": uid,
                "updated_at": updated_at,
                "five_star_colors": five_star_colors,
                "four_star_colors": four_star_colors,
                "dispatch": dispatch,
                "summary": summary_json,
            })
        } else {
            let mut next = json!({
                "account_key": account_key,
                "region": region,
                "uid": uid,
                "updated_at": updated_at,
                "dispatch": dispatch,
                "summary": summary_json,
            });
            if let Some(obj) = next.as_object_mut() {
                if let Some(ver) = prev.get("schema_version") {
                    obj.insert("schema_version".into(), ver.clone());
                }
                if let Some(five) = prev.get("five_star_colors") {
                    obj.insert("five_star_colors".into(), five.clone());
                }
                if let Some(four) = prev.get("four_star_colors") {
                    obj.insert("four_star_colors".into(), four.clone());
                }
            }
            next
        };
        if let Some(obs) = role["observations"].as_object_mut() {
            obs.insert("pearpal_notebook".into(), payload.clone());
        }
        saved_payload = payload;
        Ok(())
    })
    .map_err(|e| failure(&e))?;

    if let Some(app) = app {
        let _ = app.emit("account-state-changed", ());
    }
    Ok(saved_payload)
}

async fn fetch_notebook_response(
    client: &reqwest::Client,
    server: PearpalServer,
    token: &str,
    openid: &str,
) -> Result<Value, SyncError> {
    let response = response_value(
        client
            .post(format!(
                "{}/v1/strategy/user/note/book/info",
                server.api_base()
            ))
            .json(&json!({
                "client_id": server.client_id(),
                "token": token,
                "openid": openid
            })),
        true,
    )
    .await?;
    if response.get("code").is_some() {
        require_success(&response, "美鸭梨手账获取")?;
    }
    Ok(response)
}

fn parse_notebook_pulls(response: &Value) -> Result<Vec<NotebookPull>, SyncError> {
    let empty = Vec::new();
    let gacha_val = &response["info_from_self"]["gacha_list"];
    let rows = if response["info_from_self"].is_object() && gacha_val.is_null() {
        &empty
    } else {
        gacha_val
            .as_array()
            .ok_or_else(|| failure("美鸭梨手账记录格式发生变化。"))?
    };
    let number = |value: &Value| {
        value
            .as_u64()
            .or_else(|| value.as_str().and_then(|s| s.parse().ok()))
            .ok_or_else(|| failure("美鸭梨手账抽数格式发生变化。"))
    };
    rows.iter()
        .map(|row| {
            let card_pool_id = row["card_pool_id"]
                .as_str()
                .filter(|s| !s.is_empty() && s.bytes().all(|c| c.is_ascii_digit()))
                .ok_or_else(|| failure("美鸭梨手账卡池编号无效。"))?
                .to_owned();
            let result = row["result"]
                .as_str()
                .filter(|s| !s.is_empty())
                .ok_or_else(|| failure("美鸭梨手账物品编号无效。"))?
                .to_owned();
            let rarity = u8::try_from(number(&row["rarity"])?)
                .map_err(|_| failure("美鸭梨手账星级无效。"))?;
            if !(1..=8).contains(&rarity) {
                return Err(failure("美鸭梨手账星级无效。"));
            }
            Ok(NotebookPull {
                card_pool_id,
                result,
                rarity,
                pool_cnt: number(&row["pool_cnt"])?,
                times_from_last_five_stars: number(&row["times_from_last_five_stars"])?,
                times_from_last_four_stars: number(&row["times_from_last_four_stars"])?,
            })
        })
        .collect()
}

async fn fetch_notebook(
    client: &reqwest::Client,
    server: PearpalServer,
    token: &str,
    openid: &str,
    account_key: Option<&str>,
    app: Option<&tauri::AppHandle>,
) -> Result<Vec<NotebookPull>, SyncError> {
    // This endpoint returns one compressed snapshot. Observed records are
    // grouped by pool with increasing pool_cnt; the sequence is an identity,
    // not a pagination cursor. Keep this independent of paged resonance history.
    let response = fetch_notebook_response(client, server, token, openid).await?;
    if let Some(account_key) = account_key {
        let _ = save_pearpal_notebook_observations(
            client,
            server,
            account_key,
            &response,
            app,
            false,
        )
        .await;
    }
    parse_notebook_pulls(&response)
}

fn merge_notebook(previous: &mut Notebook, fetched: Vec<NotebookPull>) -> Result<usize, SyncError> {
    let snapshot_rows = fetched.len();
    let mut additions = BTreeMap::<String, BTreeMap<u64, NotebookPull>>::new();
    for pull in fetched {
        let saved = previous
            .pulls
            .get(&pull.card_pool_id)
            .and_then(|rows| rows.get(&pull.pool_cnt))
            .or_else(|| {
                additions
                    .get(&pull.card_pool_id)
                    .and_then(|rows| rows.get(&pull.pool_cnt))
            });
        if let Some(saved) = saved {
            // The API's per-pool pull ordinal is the stable identity. Preserve
            // the previous snapshot on conflict instead of adding both drops.
            if saved != &pull {
                return Err(failure("美鸭梨手账同一抽数的记录发生冲突，已保留原记录。"));
            }
        } else {
            additions
                .entry(pull.card_pool_id.clone())
                .or_default()
                .insert(pull.pool_cnt, pull);
        }
    }
    // Validate the complete snapshot before mutating the archive. Repeated
    // snapshots allocate only new records instead of cloning all saved pulls;
    // conflicts, including duplicates within the response, leave it untouched.
    let added = additions.values().map(|rows| rows.len()).sum();
    for (pool, rows) in additions {
        previous.pulls.entry(pool).or_default().extend(rows);
    }
    previous.updated_at = Some(Utc::now().timestamp());
    log::debug!(
        "Resonance notebook: single snapshot, {} records, {} added",
        snapshot_rows,
        added
    );
    Ok(added)
}

fn timestamp(value: &str) -> Option<i64> {
    if let Ok(number) = value.parse::<i64>() {
        return Some(if number > 10_000_000_000 {
            number / 1000
        } else {
            number
        });
    }
    NaiveDateTime::parse_from_str(value, "%Y-%m-%d %H:%M:%S")
        .ok()
        .map(|time| time.and_utc().timestamp())
        .or_else(|| {
            chrono::DateTime::parse_from_rfc3339(value)
                .ok()
                .map(|time| time.timestamp())
        })
}

// A complete API window contains all occurrences of each (time, item) pair.
// Multiset union uses the larger count, preserving real repeated drops within a second.
// Full reads cover the entire API window. Incremental reads include every row at
// their boundary second; a partial older second is excluded before merging.
fn merge(previous: &mut BannerHistory, fetched: Vec<Pull>) -> Result<usize, SyncError> {
    let oldest = fetched.iter().filter_map(|p| timestamp(&p.0)).min();
    let newest_saved = previous.pulls.iter().filter_map(|p| timestamp(&p.0)).max();
    if let (Some(oldest), Some(newest)) = (oldest, newest_saved) {
        if oldest > newest {
            previous.possible_gap = true;
        }
    }
    let mut saved = BTreeMap::<Pull, usize>::new();
    for pull in &previous.pulls {
        *saved.entry(pull.clone()).or_default() += 1;
    }
    let mut seen = BTreeMap::<Pull, usize>::new();
    let before = previous.pulls.len();
    for pull in fetched {
        if timestamp(&pull.0).is_none() || pull.1.is_empty() {
            return Err(failure("共鸣记录时间或物品格式发生变化。"));
        }
        let count = seen.entry(pull.clone()).or_default();
        *count += 1;
        if *count > *saved.get(&pull).unwrap_or(&0) {
            previous.pulls.push(pull);
        }
    }
    previous
        .pulls
        .sort_by_key(|pull| timestamp(&pull.0).unwrap_or(0));
    previous.updated_at = Utc::now().timestamp();
    Ok(previous.pulls.len() - before)
}

fn notice(app: &tauri::AppHandle, message: &str) {
    let _ = app.emit_to("main", "resonance-notice", message);
    let visible = app
        .get_webview_window("main")
        .map(|window| {
            window.is_visible().unwrap_or(false) && !window.is_minimized().unwrap_or(true)
        })
        .unwrap_or(false);
    if !visible {
        let _ = notify_rust::Notification::new()
            .summary("共鸣记录")
            .body(message)
            .show();
    }
}

async fn worker(app: tauri::AppHandle, state: Arc<ResonanceState>) {
    let mut changes = state.changed.subscribe();
    loop {
        changes.borrow_and_update();
        let generation = {
            let mut inner = state.inner.lock().unwrap();
            if (inner.requested || (inner.settings.enabled && !inner.auth_paused))
                && Utc::now().timestamp() >= inner.next_sync
            {
                inner.requested = false;
                inner.busy = true;
                inner.phase = "syncing".into();
                inner.error = None;
                inner.banner = None;
                inner.completed = 0;
                inner.last_added = 0;
                inner.last_notebook_added = 0;
                Some(inner.generation)
            } else {
                None
            }
        };
        if let Some(mut generation) = generation {
            state.publish(&app);
            let mut outcome = tokio::select! {
                result = synchronize(&app, &state, generation) => Some(result),
                _ = async {
                    loop {
                        let changed = state.inner.lock().unwrap().generation != generation;
                        if changed { break; }
                        if changes.changed().await.is_err() { break; }
                    }
                } => None,
            };
            if matches!(outcome, Some(Err(ref error)) if error.auth)
                && state.inner.lock().unwrap().generation == generation
                && super::pearpal::try_silent_keepalive(&app).await
            {
                let retry_generation = state.inner.lock().unwrap().generation;
                generation = retry_generation;
                changes.borrow_and_update();
                outcome = tokio::select! {
                    result = synchronize(&app, &state, generation) => Some(result),
                    _ = async {
                        loop {
                            let changed = state.inner.lock().unwrap().generation != generation;
                            if changed { break; }
                            if changes.changed().await.is_err() { break; }
                        }
                    } => None,
                };
            }
            let mut message = None;
            let mut auth_expired_msg = None;
            {
                let mut inner = state.inner.lock().unwrap();
                inner.busy = false;
                inner.banner = None;
                inner.phase = "idle".into();
                if inner.generation == generation {
                    match outcome {
                        Some(Ok(added)) => {
                            inner.last_added = added;
                            inner.failures = 0;
                            inner.next_sync = Utc::now().timestamp() + INTERVAL;
                        }
                        Some(Err(error)) => {
                            inner.phase = if error.auth {
                                "login_required"
                            } else {
                                "error"
                            }
                            .into();
                            inner.error = Some(error.message.clone());
                            inner.auth_paused = error.auth;
                            inner.failures = inner.failures.saturating_add(1);
                            inner.next_sync = Utc::now().timestamp()
                                + (60_i64 * 2_i64.pow(inner.failures.min(6) - 1)).min(INTERVAL);
                            log::warn!(
                                "Resonance sync failed (auth={}, failures={}): {}",
                                error.auth,
                                inner.failures,
                                error.message
                            );
                            if error.auth {
                                auth_expired_msg =
                                    Some((error.pearpal_generation, error.message.clone()));
                                message = Some(error.message);
                            }
                        }
                        None => {}
                    }
                }
                if inner.generation == generation
                    && (inner.last_added > 0 || inner.last_notebook_added > 0)
                {
                    let mut parts = Vec::new();
                    if inner.last_added > 0 {
                        parts.push(format!("共鸣历史新增 {} 条", inner.last_added));
                    }
                    if inner.last_notebook_added > 0 {
                        parts.push(format!("手账新增 {} 条", inner.last_notebook_added));
                    }
                    let added = format!("{}。", parts.join("，"));
                    message = Some(match message {
                        Some(reason) => format!("{added}{reason}"),
                        None => added,
                    });
                }
            }
            if let Some((pearpal_gen, err_msg)) = auth_expired_msg {
                let patch = json!({
                    "authenticated": false,
                    "error": err_msg,
                    "updated_at": Utc::now().timestamp(),
                });
                let merged = match pearpal_gen {
                    Some(gen) => super::pearpal::merge_status_if_current(gen, patch),
                    None => super::pearpal::merge_status(patch),
                };
                if merged {
                    let _ = app.emit_to("main", "pearpal-login-changed", false);
                }
            }
            state.publish(&app);
            if let Some(message) = message {
                notice(&app, &message);
            }
            continue;
        }
        // Recheck wall time after resume rather than relying on a long monotonic sleep.
        tokio::select! {
            _ = tokio::time::sleep(Duration::from_secs(30)) => {},
            _ = changes.changed() => {},
        }
    }
}

async fn synchronize(
    app: &tauri::AppHandle,
    state: &ResonanceState,
    generation: u64,
) -> Result<usize, SyncError> {
    let creds = super::pearpal::credentials_v2().map_err(|message| SyncError {
        message,
        auth: true,
        pearpal_generation: None,
    })?;
    let client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(25))
        .build()
        .map_err(|_| failure("无法创建共鸣记录连接。"))?;
    let info = response_json(
        client
            .post(format!(
                "{}/v1/strategy/user/info/get",
                creds.server.api_base()
            ))
            .json(&json!({
                "client_id": creds.server.client_id(),
                "token": creds.token,
                "openid": creds.openid
            })),
    )
    .await
    .map_err(|err| err.with_generation(creds.generation))?;
    require_success(&info, "美鸭梨账号获取")
        .map_err(|err| err.with_generation(creds.generation))?;
    let known_uid = super::pearpal::known_uid();
    let (uid, region, zone_id) = extract_role_identity(&info, creds.server, known_uid.as_deref())
        .map_err(|err| err.with_generation(creds.generation))?;
    super::pearpal::merge_status_if_current(
        creds.generation,
        json!({
            "server": creds.server.as_str(),
            "uid": uid,
            "zone_id": zone_id,
            "region": region.as_str(),
        }),
    );
    let account_key = format!("{}:{uid}", region.as_str());
    let tlog_api = tlog_api_for_region(region);
    let role = super::account_state::read_role(&account_key)?;
    let mut history = if role["resonance"].is_object() {
        load_history(&account_key)?
    } else {
        History {
            schema_version: 2,
            account_key: account_key.clone(),
            uid,
            region: region.as_str().into(),
            last_success: None,
            banners: BTreeMap::new(),
            notebook: Notebook::default(),
        }
    };
    {
        let mut inner = state.inner.lock().unwrap();
        if inner.generation != generation {
            return Err(failure("同步已取消。"));
        }
        let mut settings = inner.settings.clone();
        settings.active_account = Some(account_key.clone());
        save(folder()?.join("settings.json"), &settings)?;
        inner.settings = settings;
    }
    let mut added = 0;
    let mut notebook_added = 0;
    let mut dirty = false;
    let mut last_commit = Instant::now();
    let mut errors: Vec<SyncError> = Vec::new();
    {
        let mut inner = state.inner.lock().unwrap();
        inner.banner = Some("美鸭梨手账".into());
        inner.page = 0;
    }
    state.publish(app);
    match fetch_notebook(
        &client,
        creds.server,
        &creds.token,
        &creds.openid,
        Some(&account_key),
        Some(app),
    )
    .await
    .and_then(|rows| merge_notebook(&mut history.notebook, rows))
    {
        Ok(count) => {
            notebook_added = count;
            if count > 0 {
                commit_history(app, state, generation, &history, added, notebook_added)?;
                last_commit = Instant::now();
            }
        }
        Err(error) => errors.push(error.with_generation(creds.generation)),
    }
    let authorization = async {
        let verification = response_json(client.get(format!("{tlog_api}/verify")).query(&[
            ("token", creds.token.as_str()),
            ("roleid", history.uid.as_str()),
            ("id", creds.openid.as_str()),
        ]))
        .await?;
        require_success(&verification, "共鸣记录授权")?;
        verification["data"]
            .as_str()
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .ok_or_else(|| failure("共鸣记录授权格式发生变化。"))
    }
    .await;
    let end_time = Utc::now().timestamp().to_string();
    let catalog = state.current_catalog();
    if let Ok(authority) = &authorization {
        for (completed, banner) in catalog.banners.iter().enumerate() {
            if completed > 0 {
                tokio::time::sleep(Duration::from_secs(1)).await;
            }
            let mut entry = history.banners.get(&banner.id).cloned().unwrap_or_default();
            let prev_since = entry.incremental_since;
            let prev_gap = entry.possible_gap;
            let fetched = fetch_banner(
                &client, tlog_api, authority, &end_time, banner, &entry, app, state, completed,
            )
            .await;
            match fetched {
                Ok(fetched) => {
                    let count = merge(&mut entry, fetched.pulls)?;
                    entry.incremental_since = fetched.incremental_since;
                    let changed = count > 0
                        || entry.incremental_since != prev_since
                        || entry.possible_gap != prev_gap;
                    history.banners.insert(banner.id.clone(), entry);
                    added += count;
                    if changed {
                        dirty = true;
                    }
                    if dirty && last_commit.elapsed() >= Duration::from_secs(15) {
                        commit_history(app, state, generation, &history, added, notebook_added)?;
                        dirty = false;
                        last_commit = Instant::now();
                    }
                }
                Err(error) => {
                    log::warn!("Resonance banner {}: {}", banner.id, error.message);
                    let auth = error.auth;
                    errors.push(error.with_generation(creds.generation));
                    if auth {
                        break;
                    }
                }
            }
            state.inner.lock().unwrap().completed = completed + 1;
        }
    } else if let Err(error) = authorization {
        errors.push(error.with_generation(creds.generation));
    }
    if !errors.is_empty() {
        if dirty {
            commit_history(app, state, generation, &history, added, notebook_added)?;
        }
        return Err(SyncError {
            auth: errors.iter().any(|e| e.auth),
            pearpal_generation: Some(creds.generation),
            message: format!(
                "{} 项同步未完成：{} 已保存成功获取的记录。",
                errors.len(),
                errors[0].message
            ),
        });
    }
    history.last_success = Some(Utc::now().timestamp());
    commit_history(app, state, generation, &history, added, notebook_added)?;
    Ok(added)
}

fn commit_history(
    app: &tauri::AppHandle,
    state: &ResonanceState,
    generation: u64,
    history: &History,
    added: usize,
    notebook_added: usize,
) -> Result<(), SyncError> {
    let mut inner = state.inner.lock().unwrap();
    if inner.generation != generation {
        return Err(failure("同步已取消。"));
    }
    save_history(history)?;
    inner.last_added = added;
    inner.last_notebook_added = notebook_added;
    inner
        .accounts
        .retain(|account| account.key != history.account_key);
    inner.accounts.push(summary(history));
    drop(inner);
    state.publish(app);
    Ok(())
}

async fn fetch_banner(
    client: &reqwest::Client,
    tlog_api: &str,
    authority: &str,
    end_time: &str,
    banner: &Banner,
    previous: &BannerHistory,
    app: &tauri::AppHandle,
    state: &ResonanceState,
    completed: usize,
) -> Result<BannerFetch, SyncError> {
    let mut pulls = Vec::new();
    // The previous first page provides a page-sized overlap without assuming a
    // fixed number of rows or a wall-clock lookback. A checkpoint is written
    // only after a successful full/closed incremental window, never from an
    // imported history or a partially fetched page sequence.
    let since = previous.incremental_since;
    let mut expected_boundary = BTreeMap::<Pull, usize>::new();
    if let Some(since) = since {
        for pull in &previous.pulls {
            if timestamp(&pull.0) == Some(since) {
                *expected_boundary.entry(pull.clone()).or_default() += 1;
            }
        }
    }
    let mut allow_incremental = !expected_boundary.is_empty();
    let mut seen_boundary = BTreeMap::<Pull, usize>::new();
    let mut descending = true;
    let mut last_time = None;
    let mut head_since = None;
    // Resource bound only; never commit an unfinished API window.
    for page in 1..=10_000 {
        state.progress(app, banner, page, completed);
        let response = response_json(
            client
                .get(format!("{tlog_api}/query"))
                .header("X-Authority", authority)
                .query(&[
                    ("page", page.to_string()),
                    ("args", banner.id.clone()),
                    ("name", "gacha".into()),
                    ("etime", end_time.into()),
                ]),
        )
        .await?;
        require_success(&response, "卡池记录获取")?;
        let rows = parse_page(&response["data"])?;
        let end = response["data"]["end"]
            .as_bool()
            .ok_or_else(|| failure("共鸣记录分页格式发生变化。"))?;
        let mut crossed_boundary = false;
        // Real API responses are observed newest-first, including page
        // boundaries and repeated timestamps. Keep checking each page and
        // its boundary; unexpected order finishes the full read and clears
        // the incremental checkpoint.
        for pull in &rows {
            let time = timestamp(&pull.0).ok_or_else(|| failure("共鸣记录时间格式发生变化。"))?;
            if last_time.is_some_and(|last| time > last) {
                if descending {
                    log::warn!(
                        "Resonance banner {}: non-descending API order; reading full history",
                        banner.id
                    );
                }
                descending = false;
                allow_incremental = false;
            }
            last_time = Some(time);
            if page == 1 {
                head_since = Some(head_since.map_or(time, |head: i64| head.min(time)));
            }
            if let Some(since) = since {
                crossed_boundary |= time < since;
                if time == since {
                    *seen_boundary.entry(pull.clone()).or_default() += 1;
                }
            }
        }
        if rows.is_empty() && !end {
            descending = false;
            allow_incremental = false;
        }
        pulls.extend(rows);
        if end {
            log::debug!(
                "Resonance banner {}: full window, {} pages, {} records",
                banner.id,
                page,
                pulls.len()
            );
            return Ok(BannerFetch {
                pulls,
                incremental_since: if descending { head_since } else { None },
            });
        }
        if allow_incremental && crossed_boundary {
            let overlap_complete = expected_boundary
                .iter()
                .all(|(pull, count)| seen_boundary.get(pull).unwrap_or(&0) >= count);
            if overlap_complete {
                if let Some(since) = since {
                    // The first strictly older second may be split across the
                    // next page. Exclude it entirely so multiset merging sees
                    // complete counts for every included second, including ten
                    // pulls with repeated items in the same second.
                    pulls.retain(|pull| timestamp(&pull.0).is_some_and(|time| time >= since));
                    log::debug!(
                        "Resonance banner {}: incremental window, {} pages, {} records",
                        banner.id,
                        page,
                        pulls.len()
                    );
                    return Ok(BannerFetch {
                        pulls,
                        incremental_since: head_since.map(|head| head.max(since)),
                    });
                }
            }
            // Retention or a changed response can remove the saved boundary.
            // Finish this same request sequence in full instead of committing
            // an unproven overlap or discarding the existing archive.
            log::warn!(
                "Resonance banner {}: saved overlap missing; reading full history",
                banner.id
            );
            allow_incremental = false;
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
    Err(failure("共鸣记录页数过多，本次保留原记录。"))
}

fn parse_page(data: &Value) -> Result<Vec<Pull>, SyncError> {
    let rows = data["datas"]
        .as_array()
        .ok_or_else(|| failure("共鸣记录内容格式发生变化。"))?;
    if rows.is_empty() {
        return Ok(Vec::new());
    }
    // The live API returns [time, GachaResult, GachaCostType]. Read the title
    // schema instead of deserializing a fixed pair, so metadata never becomes
    // a record or breaks history import when the service adds a column.
    let columns = data["title"]
        .as_array()
        .ok_or_else(|| failure("共鸣记录缺少列定义。"))?;
    let column = |name: &str| -> Result<usize, SyncError> {
        let positions: Vec<_> = columns
            .iter()
            .enumerate()
            .filter_map(|(index, value)| (value.as_str() == Some(name)).then_some(index))
            .collect();
        if positions.len() != 1 {
            return Err(failure("共鸣记录列定义发生变化。"));
        }
        Ok(positions[0])
    };
    let time = column("time")?;
    let item = column("GachaResult")?;
    rows.iter()
        .map(|row| {
            let row = row
                .as_array()
                .filter(|row| row.len() == columns.len())
                .ok_or_else(|| failure("共鸣记录行与列定义不一致。"))?;
            let time = row[time]
                .as_str()
                .filter(|value| timestamp(value).is_some())
                .ok_or_else(|| failure("共鸣记录时间格式发生变化。"))?;
            let item = row[item]
                .as_str()
                .filter(|value| !value.is_empty())
                .ok_or_else(|| failure("共鸣记录物品格式发生变化。"))?;
            Ok((time.to_owned(), item.to_owned()))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tlog_api_maps_all_five_regions() {
        assert_eq!(
            tlog_api_for_region(GameRegion::Cn),
            "https://x6cn-clickhouse.nuanpaper.com/v1/tlog"
        );
        assert_eq!(
            tlog_api_for_region(GameRegion::Eu),
            "https://x6en-clickhouse.infoldgames.com/v1/tlog"
        );
        assert_eq!(
            tlog_api_for_region(GameRegion::Asia),
            "https://x6asia-clickhouse.infoldgames.com/v1/tlog"
        );
        assert_eq!(
            tlog_api_for_region(GameRegion::Na),
            "https://x6us-clickhouse.infoldgames.com/v1/tlog"
        );
        assert_eq!(
            tlog_api_for_region(GameRegion::Tw),
            "https://x6tw-clickhouse.infoldgames.com/v1/tlog"
        );
    }

    #[test]
    fn extract_role_identity_validates_server_and_region_boundaries() {
        let cn = json!({"data": {"role": {"uid": "100123", "zone_id": 1}}});
        assert_eq!(
            extract_role_identity(&cn, PearpalServer::Cn, None).unwrap(),
            ("100123".to_string(), GameRegion::Cn, 1)
        );
        assert!(extract_role_identity(&cn, PearpalServer::Global, None).is_err());

        for (zone_id, expected) in [
            (2u64, GameRegion::Eu),
            (4u64, GameRegion::Asia),
            (6u64, GameRegion::Na),
            (8u64, GameRegion::Tw),
        ] {
            let global = json!({"data": {"role": {"uid": 400123456u64, "zone_id": zone_id}}});
            assert_eq!(
                extract_role_identity(&global, PearpalServer::Global, None).unwrap(),
                ("400123456".to_string(), expected, zone_id)
            );
            assert!(extract_role_identity(&global, PearpalServer::Cn, None).is_err());
        }

        // String zone_id is accepted too.
        let str_zone = json!({"data": {"role": {"uid": "400999", "zone_id": "4"}}});
        assert_eq!(
            extract_role_identity(&str_zone, PearpalServer::Global, None).unwrap(),
            ("400999".to_string(), GameRegion::Asia, 4)
        );

        // Unknown zone_id or bad UID must fail.
        let bad_zone = json!({"data": {"role": {"uid": "400999", "zone_id": 99}}});
        assert!(extract_role_identity(&bad_zone, PearpalServer::Global, None).is_err());

        // Previously known UID disappearing indicates expired auth.
        let empty = json!({"data": {"role": {"uid": ""}}});
        let err_known = extract_role_identity(&empty, PearpalServer::Global, Some("400999")).unwrap_err();
        assert!(err_known.auth);
        let err_unbound = extract_role_identity(&empty, PearpalServer::Global, None).unwrap_err();
        assert!(!err_unbound.auth);
    }
}
