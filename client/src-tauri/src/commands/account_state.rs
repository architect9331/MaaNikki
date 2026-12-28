//! UID-scoped journals shared with Python AccountState.
use super::data_update::{active_overlay_version, resolve_data_file};
use super::utils::{file_stamp, get_app_data_dir, read_json, write_atomic, FileStamp};
use serde_json::{json, Value};
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use tauri::{Emitter, WebviewWindow};

static ACCOUNT_STATE_REV: AtomicU64 = AtomicU64::new(1);
static ACCOUNT_STATE_CACHE: OnceLock<Mutex<Option<CachedAccountState>>> = OnceLock::new();

struct CachedAccountState {
    rev: u64,
    overlay_version: String,
    index_stamp: FileStamp,
    role_path: PathBuf,
    role_stamp: FileStamp,
    legacy_inv_stamp: FileStamp,
    legacy_scan_stamp: FileStamp,
    catalog_stamp: FileStamp,
    rotation_stamp: FileStamp,
    signature: String,
    value: Value,
}

pub(super) fn account_state_revision() -> u64 {
    ACCOUNT_STATE_REV.load(Ordering::Acquire)
}

pub(super) fn bump_account_state_revision() {
    ACCOUNT_STATE_REV.fetch_add(1, Ordering::AcqRel);
}

fn plan_revision(key: Option<&str>, source: Option<&Value>) -> String {
    let mut hasher = DefaultHasher::new();
    key.hash(&mut hasher);
    active_overlay_version().hash(&mut hasher);
    if let Some(src) = source {
        src["wardrobe"]["inventory"]["updated_at"]
            .as_str()
            .hash(&mut hasher);
        src["wardrobe"]["last_scan"]["updated_at"]
            .as_str()
            .hash(&mut hasher);
        src["wardrobe"]["renewal_scan"]["updated_at"]
            .as_str()
            .hash(&mut hasher);
        src["wardrobe"]["scoring"]["updated_at"]
            .as_str()
            .hash(&mut hasher);
        src["blessing"]["inventory"]["record"]["updated_at"]
            .as_str()
            .hash(&mut hasher);
        src["blessing"]["last_scan"]["record"]["updated_at"]
            .as_str()
            .hash(&mut hasher);
        if let Some(materials) = src.get("materials") {
            if let Ok(raw) = serde_json::to_vec(materials) {
                raw.hash(&mut hasher);
            }
        }
    }
    format!("{:016x}", hasher.finish())
}

pub(super) const VALID_REGIONS: [&str; 5] = ["CN", "EU", "ASIA", "NA", "TW"];

pub(super) fn parse_account_key(key: &str) -> Option<(&str, &str)> {
    let (region, uid) = key.split_once(':')?;
    if !VALID_REGIONS.contains(&region) {
        return None;
    }
    if uid.is_empty() || uid.len() > 32 || !uid.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    Some((region, uid))
}

pub(super) fn valid_account_key(key: &str) -> bool {
    parse_account_key(key).is_some()
}

pub(super) fn account_path_in(app_data_dir: &Path, key: &str) -> Result<PathBuf, String> {
    let (region, uid) = parse_account_key(key).ok_or_else(|| "账号 UID 无效。".to_string())?;
    Ok(app_data_dir
        .join("config/accounts")
        .join(region)
        .join(format!("{uid}.json")))
}

pub(super) fn account_path(key: &str) -> Result<PathBuf, String> {
    account_path_in(&get_app_data_dir()?, key)
}

fn read_role_in(app_data_dir: &Path, key: &str) -> Result<Value, String> {
    let (region, uid) = parse_account_key(key).ok_or_else(|| "账号 UID 无效。".to_string())?;
    let path = account_path_in(app_data_dir, key)?;
    let value = read_json(&path)?.unwrap_or_else(|| {
        json!({
            "schema_version": 3, "scope": "game_account", "region": region, "uid": uid,
            "tasks": {}, "blessing": {}, "observations": {},
        })
    });
    if value["schema_version"] != 3
        || value["uid"] != uid
        || value["region"] != region
        || !value["tasks"].is_object()
        || !value["blessing"].is_object()
        || !value["observations"].is_object()
        || value.get("migration").is_some_and(|v| !v.is_object())
    {
        return Err("UID 账号存档格式无效。".into());
    }
    Ok(value)
}

pub(super) fn read_role(key: &str) -> Result<Value, String> {
    read_role_in(&get_app_data_dir()?, key)
}

fn update_role_in(
    app_data_dir: &Path,
    key: &str,
    change: impl FnOnce(&mut Value) -> Result<(), String>,
) -> Result<(), String> {
    if !valid_account_key(key) {
        return Err("账号 UID 无效。".into());
    }
    let directory = app_data_dir.join("config/accounts");
    std::fs::create_dir_all(&directory).map_err(|_| "无法创建账号数据目录。")?;
    // Same OS lock file as Python; it covers Python's first-byte lock too.
    let lock = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(directory.join("store.lock"))
        .map_err(|_| "无法打开账号数据锁。")?;
    lock.lock().map_err(|_| "无法锁定账号数据。")?;
    let mut journal = read_role_in(app_data_dir, key)?;
    change(&mut journal)?;
    journal["updated_at"] = json!(chrono::Utc::now().to_rfc3339());
    let raw = serde_json::to_vec_pretty(&journal).map_err(|_| "账号数据编码失败。")?;
    if raw.len() > 64 * 1024 * 1024 {
        return Err("账号状态 JSON 超过 64 MiB。".into());
    }
    let path = account_path_in(app_data_dir, key)?;
    write_atomic(&path, &raw).map_err(|_| "无法保存账号数据。")?;
    let index_path = directory.join("index.json");
    let mut index = read_json(&index_path)?.unwrap_or_else(|| json!({"schema_version": 1}));
    if index["active_game_account"]
        .as_str()
        .filter(|k| valid_account_key(k))
        .is_none()
    {
        index["active_game_account"] = json!(key);
        index["updated_at"] = json!(chrono::Utc::now().to_rfc3339());
        if let Ok(index_raw) = serde_json::to_vec_pretty(&index) {
            let _ = write_atomic(&index_path, &index_raw);
        }
    }
    bump_account_state_revision();
    Ok(())
}

pub(super) fn update_role(
    key: &str,
    change: impl FnOnce(&mut Value) -> Result<(), String>,
) -> Result<(), String> {
    update_role_in(&get_app_data_dir()?, key, change)
}

fn account_keys_in(app_data_dir: &Path) -> Result<Vec<String>, String> {
    let accounts_root = app_data_dir.join("config/accounts");
    let mut keys = Vec::new();
    for region in VALID_REGIONS {
        let directory = accounts_root.join(region);
        if !directory.exists() {
            continue;
        }
        for entry in std::fs::read_dir(directory).map_err(|_| "无法读取账号目录。")? {
            let path = entry.map_err(|_| "无法读取账号文件。")?.path();
            if path.extension().and_then(|v| v.to_str()) != Some("json") {
                continue;
            }
            if let Some(uid) = path.file_stem().and_then(|v| v.to_str()) {
                let key = format!("{region}:{uid}");
                if valid_account_key(&key) {
                    keys.push(key);
                }
            }
        }
    }
    keys.sort();
    Ok(keys)
}

pub(super) fn account_keys() -> Result<Vec<String>, String> {
    account_keys_in(&get_app_data_dir()?)
}

fn build_signature(
    rev: u64,
    overlay_version: &str,
    index_stamp: &FileStamp,
    role_path: &Path,
    role_stamp: &FileStamp,
    legacy_inv_stamp: &FileStamp,
    legacy_scan_stamp: &FileStamp,
    catalog_stamp: &FileStamp,
    rotation_stamp: &FileStamp,
) -> String {
    let mut hasher = DefaultHasher::new();
    rev.hash(&mut hasher);
    overlay_version.hash(&mut hasher);
    index_stamp.hash(&mut hasher);
    role_path.hash(&mut hasher);
    role_stamp.hash(&mut hasher);
    legacy_inv_stamp.hash(&mut hasher);
    legacy_scan_stamp.hash(&mut hasher);
    catalog_stamp.hash(&mut hasher);
    rotation_stamp.hash(&mut hasher);
    format!("v1:{:016x}", hasher.finish())
}

fn read_account_state_cached(
    known_signature: Option<&str>,
) -> Result<(String, Option<Value>), String> {
    let root = get_app_data_dir()?;
    let index_path = root.join("config/accounts/index.json");
    let legacy_inv_path = root.join("config/blessing/inventory.json");
    let legacy_scan_path = root.join("config/blessing/last_scan.json");
    let catalog_path = resolve_data_file("resource/data/blessing_catalog.json")?;
    let rotation_path = resolve_data_file("resource/data/xinghai_rotation.json")?;

    let rev = account_state_revision();
    let overlay_version = active_overlay_version();
    let index_stamp = file_stamp(&index_path);
    let legacy_inv_stamp = file_stamp(&legacy_inv_path);
    let legacy_scan_stamp = file_stamp(&legacy_scan_path);
    let catalog_stamp = file_stamp(&catalog_path);
    let rotation_stamp = file_stamp(&rotation_path);

    let cache = ACCOUNT_STATE_CACHE.get_or_init(|| Mutex::new(None));
    if let Ok(guard) = cache.lock() {
        if let Some(entry) = guard.as_ref() {
            if entry.rev == rev
                && entry.overlay_version == overlay_version
                && entry.index_stamp == index_stamp
                && entry.legacy_inv_stamp == legacy_inv_stamp
                && entry.legacy_scan_stamp == legacy_scan_stamp
                && entry.catalog_stamp == catalog_stamp
                && entry.rotation_stamp == rotation_stamp
                && file_stamp(&entry.role_path) == entry.role_stamp
            {
                if known_signature == Some(entry.signature.as_str()) {
                    return Ok((entry.signature.clone(), None));
                }
                return Ok((entry.signature.clone(), Some(entry.value.clone())));
            }
        }
    }

    let index = read_json(&index_path)?.unwrap_or(json!({}));
    let key = index["active_game_account"]
        .as_str()
        .filter(|key| valid_account_key(key));
    let role_path = match key {
        Some(k) => account_path(k)?,
        None => root.join("config/account_state.json"),
    };
    if key.is_some() && !role_path.is_file() {
        return Err("当前 UID 的账号存档缺失，请恢复对应 JSON。".into());
    }
    let role_stamp = file_stamp(&role_path);

    let account = key.map(read_role).transpose()?;
    let legacy = if account.is_none() {
        read_json(&role_path)?
    } else {
        None
    };
    let source = account.as_ref().or(legacy.as_ref());
    let plan_rev = plan_revision(key, source);
    let tasks = source.map(|v| v["tasks"].clone()).unwrap_or(json!({}));
    let observations = source
        .and_then(|v| v.get("observations"))
        .cloned()
        .unwrap_or(json!({}));
    let blessing = match source.and_then(|v| v.get("blessing")) {
        Some(value) => value.clone(),
        None => json!({
            "inventory": read_json(&legacy_inv_path)?,
            "last_scan": read_json(&legacy_scan_path)?,
        }),
    };
    let latest = ["inventory", "last_scan"]
        .iter()
        .filter_map(|name| blessing.get(name).filter(|v| v.is_object()))
        .max_by_key(|v| v["record"]["updated_at"].as_str().unwrap_or(""));
    let summary = latest.map(|value| {
        let mut record = value.clone();
        let mut part_embryos = serde_json::Map::new();
        let mut unlocked_max = Vec::new();
        if let Some(slots) = record
            .get("organization")
            .and_then(|o| o.get("slots"))
            .and_then(Value::as_object)
        {
            for (slot, rows) in slots {
                if let Some(rows) = rows.as_array() {
                    for row in rows {
                        if row["rarity"].as_u64() != Some(5)
                            || row["collectible"].as_bool() != Some(true)
                        {
                            continue;
                        }
                        let Some(name) = row["name"].as_str() else {
                            continue;
                        };
                        let maximum = row["maximum"].as_bool() == Some(true);
                        let locked = row["locked"].as_bool() == Some(true);
                        if !maximum && !locked {
                            let count = row["count"].as_u64().unwrap_or(1).max(1);
                            let key = format!("{name}/{slot}");
                            let prev = part_embryos.get(&key).and_then(Value::as_u64).unwrap_or(0);
                            part_embryos.insert(key, json!(prev + count));
                        } else if maximum && !locked {
                            if let Some(color) = row["color"].as_str() {
                                unlocked_max.push(json!({
                                    "name": name,
                                    "slot": slot,
                                    "color": color,
                                }));
                            }
                        }
                    }
                }
            }
        }
        if let Some(object) = record.as_object_mut() {
            object.insert("part_embryos".into(), Value::Object(part_embryos));
            object.insert("unlocked_max_colors".into(), Value::Array(unlocked_max));
            for key in ["organization", "excluded_items", "unresolved", "items"] {
                object.remove(key);
            }
        }
        record
    });
    let mut wardrobe = source
        .and_then(|v| v.get("wardrobe"))
        .cloned()
        .unwrap_or(json!({}));
    for name in ["inventory", "last_scan"] {
        if let Some(parts) = wardrobe
            .get_mut(name)
            .and_then(|v| v.get_mut("parts"))
            .and_then(Value::as_object_mut)
        {
            for part in parts.values_mut() {
                if let Some(object) = part.as_object_mut() {
                    object.remove("items");
                }
            }
        }
    }
    // Keep account-state polling lightweight by stripping inline card thumbnails from pending_review;
    // the full payload (with images & candidates) is fetched on demand when opening the review modal.
    if let Some(pending) = wardrobe
        .get_mut("renewal_scan")
        .and_then(|v| v.get_mut("pending_review"))
        .and_then(Value::as_array_mut)
    {
        for entry in pending.iter_mut() {
            if let Some(object) = entry.as_object_mut() {
                object.remove("image");
                object.remove("candidates");
            }
        }
    }
    let infinite_heart = source
        .and_then(|v| v.get("infinite_heart"))
        .cloned()
        .unwrap_or(Value::Null);
    let updated_at = source
        .and_then(|v| v.get("updated_at"))
        .cloned()
        .unwrap_or(Value::Null);
    let value = json!({
        "account_key": key,
        "region": account.as_ref().and_then(|v| v["region"].as_str()),
        "uid": account.as_ref().and_then(|v| v["uid"].as_str()),
        "updated_at": updated_at,
        "plan_revision": plan_rev,
        "tasks": tasks, "observations": observations, "blessing": summary, "wardrobe": wardrobe,
        "infinite_heart": infinite_heart,
        "catalog": read_json(&catalog_path)?,
        "rotation": read_json(&rotation_path)?,
    });
    let signature = build_signature(
        rev,
        &overlay_version,
        &index_stamp,
        &role_path,
        &role_stamp,
        &legacy_inv_stamp,
        &legacy_scan_stamp,
        &catalog_stamp,
        &rotation_stamp,
    );
    if let Ok(mut guard) = cache.lock() {
        *guard = Some(CachedAccountState {
            rev,
            overlay_version,
            index_stamp,
            role_path,
            role_stamp,
            legacy_inv_stamp,
            legacy_scan_stamp,
            catalog_stamp,
            rotation_stamp,
            signature: signature.clone(),
            value: value.clone(),
        });
    }
    if known_signature == Some(signature.as_str()) {
        return Ok((signature, None));
    }
    Ok((signature, Some(value)))
}

fn read_account_state() -> Result<Value, String> {
    let (_, value) = read_account_state_cached(None)?;
    Ok(value.unwrap_or(Value::Null))
}

/// 读取当前激活账号（或旧版 `account_state.json`）中的 `giant_meteor` 观测记录。
pub(crate) fn load_active_giant_meteor_observation(root: &Path) -> Result<Option<Value>, String> {
    let index_path = root.join("config/accounts/index.json");
    let index = read_json(&index_path)?.unwrap_or(json!({}));
    let doc = match index["active_game_account"]
        .as_str()
        .filter(|key| valid_account_key(key))
    {
        Some(key) => read_json(&account_path_in(root, key)?)?,
        None => read_json(&root.join("config/account_state.json"))?,
    };
    Ok(doc
        .and_then(|value| value.get("observations").cloned())
        .and_then(|obs| obs.get("giant_meteor").cloned()))
}

#[tauri::command]
pub async fn get_account_state() -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(read_account_state)
        .await
        .map_err(|error| error.to_string())?
}

#[tauri::command]
pub async fn get_account_state_if_changed(
    known_signature: Option<String>,
) -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let (signature, data) = read_account_state_cached(known_signature.as_deref())?;
        Ok(match data {
            Some(value) => json!({ "changed": true, "signature": signature, "data": value }),
            None => json!({ "changed": false, "signature": signature }),
        })
    })
    .await
    .map_err(|error| error.to_string())?
}

fn merge_object_missing(target: &mut Value, source: &Value, skip_keys: &[&str]) {
    let Some(src_obj) = source.as_object() else {
        return;
    };
    if !target.is_object() {
        *target = json!({});
    }
    let Some(dst_obj) = target.as_object_mut() else {
        return;
    };
    for (key, value) in src_obj {
        if skip_keys.contains(&key.as_str()) || value.is_null() {
            continue;
        }
        if dst_obj.get(key).is_none_or(Value::is_null) {
            dst_obj.insert(key.clone(), value.clone());
        }
    }
}

fn migrate_cn_account_to_region_in(
    app_data_dir: &Path,
    uid: &str,
    target_region: &str,
) -> Result<Value, String> {
    if !matches!(target_region, "EU" | "ASIA" | "NA" | "TW") {
        return Err("仅支持迁移至国际服大区（EU / ASIA / NA / TW）。".into());
    }
    let target_key = format!("{target_region}:{uid}");
    if !valid_account_key(&target_key) {
        return Err("账号 UID 无效。".into());
    }
    let cn_key = format!("CN:{uid}");
    let cn_path = account_path_in(app_data_dir, &cn_key)?;
    let target_path = account_path_in(app_data_dir, &target_key)?;

    let directory = app_data_dir.join("config/accounts");
    std::fs::create_dir_all(&directory).map_err(|_| "无法创建账号数据目录。")?;
    let lock = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(directory.join("store.lock"))
        .map_err(|_| "无法打开账号数据锁。")?;
    lock.lock().map_err(|_| "无法锁定账号数据。")?;

    if !cn_path.is_file() {
        return Err("未找到可迁移的本地 CN 历史存档。".into());
    }
    let cn_role = read_role_in(app_data_dir, &cn_key)?;
    let mut target_role = read_role_in(app_data_dir, &target_key)?;

    merge_object_missing(&mut target_role["tasks"], &cn_role["tasks"], &[]);
    merge_object_missing(&mut target_role["blessing"], &cn_role["blessing"], &[]);
    // Never copy CN Pear-Pal notebook data into a Global role archive.
    merge_object_missing(
        &mut target_role["observations"],
        &cn_role["observations"],
        &["pearpal_notebook"],
    );
    for section in ["wardrobe", "infinite_heart", "materials"] {
        if let Some(src_val) = cn_role.get(section) {
            if !src_val.is_null() && target_role.get(section).is_none_or(Value::is_null) {
                target_role[section] = src_val.clone();
            }
        }
    }

    let now = chrono::Utc::now().to_rfc3339();
    if !target_role["migration"].is_object() {
        target_role["migration"] = json!({});
    }
    target_role["migration"]["claimed_from_cn"] = json!({
        "from": cn_key,
        "at": now,
    });
    target_role["updated_at"] = json!(now);

    let raw = serde_json::to_vec_pretty(&target_role).map_err(|_| "账号数据编码失败。")?;
    if raw.len() > 64 * 1024 * 1024 {
        return Err("账号状态 JSON 超过 64 MiB。".into());
    }
    write_atomic(&target_path, &raw).map_err(|_| "无法保存目标大区账号数据。")?;

    // Archive the legacy CN file as a backup only when it has no CN resonance history;
    // otherwise keep it intact so CN resonance records remain readable.
    let kept_cn_file = cn_role.get("resonance").is_some_and(Value::is_object);
    if !kept_cn_file {
        let backup_path = cn_path.with_extension(format!("migrated-to-{target_region}.bak"));
        if backup_path.exists() {
            let _ = std::fs::remove_file(&backup_path);
        }
        let _ = std::fs::rename(&cn_path, &backup_path);
    }

    let index_path = directory.join("index.json");
    let mut index = read_json(&index_path)?.unwrap_or_else(|| json!({"schema_version": 1}));
    index["active_game_account"] = json!(target_key);
    if index["legacy_game_account"].as_str() == Some(cn_key.as_str()) {
        index["legacy_game_account"] = json!(target_key);
    }
    index["updated_at"] = json!(now);
    let index_raw = serde_json::to_vec_pretty(&index).map_err(|_| "账号索引编码失败。")?;
    write_atomic(&index_path, &index_raw).map_err(|_| "无法更新账号索引。")?;

    bump_account_state_revision();
    Ok(json!({
        "account_key": target_key,
        "region": target_region,
        "uid": uid,
        "kept_cn_file": kept_cn_file,
    }))
}

fn set_redeem_code_status_in(
    app_data_dir: &Path,
    code: &str,
    status: &str,
) -> Result<Value, String> {
    let clean_code = code.trim();
    if clean_code.is_empty()
        || clean_code.len() > 40
        || clean_code.chars().any(char::is_whitespace)
    {
        return Err("兑换码格式无效。".into());
    }
    if !matches!(status, "pending" | "already_used" | "redeemed" | "expired") {
        return Err("不支持的兑换码状态。".into());
    }

    let index_path = app_data_dir.join("config/accounts/index.json");
    let index = read_json(&index_path)?.unwrap_or_else(|| json!({}));
    let key = index["active_game_account"]
        .as_str()
        .filter(|k| valid_account_key(k))
        .ok_or_else(|| "尚未识别到当前角色 UID，请先运行一次任务后再切换兑换码状态。".to_string())?
        .to_string();

    let target_lower = clean_code.to_lowercase();
    let status_owned = status.to_string();
    let code_owned = clean_code.to_string();

    update_role_in(app_data_dir, &key, move |role| {
        if !role["tasks"].is_object() {
            role["tasks"] = json!({});
        }
        if !role["tasks"]["redeem_codes"].is_object() {
            role["tasks"]["redeem_codes"] = json!({ "items": {} });
        }
        if !role["tasks"]["redeem_codes"]["items"].is_object() {
            role["tasks"]["redeem_codes"]["items"] = json!({});
        }
        let items = role["tasks"]["redeem_codes"]["items"]
            .as_object_mut()
            .ok_or_else(|| "账号兑换码记录格式无效。".to_string())?;
        let existing_keys: Vec<String> = items
            .keys()
            .filter(|k| k.to_lowercase() == target_lower)
            .cloned()
            .collect();
        for old_key in existing_keys {
            items.remove(&old_key);
        }
        if status_owned != "pending" {
            items.insert(
                code_owned,
                json!({
                    "outcome": status_owned,
                    "confirmed_at": chrono::Utc::now().to_rfc3339(),
                    "detail": "手动标记",
                }),
            );
        }
        Ok(())
    })?;

    Ok(json!({
        "account_key": key,
        "code": clean_code,
        "status": status,
    }))
}

#[tauri::command]
pub async fn set_redeem_code_status(
    app: tauri::AppHandle,
    window: WebviewWindow,
    code: String,
    status: String,
) -> Result<Value, String> {
    if window.label() != "main" {
        return Err("请在主窗口修改兑换码状态。".into());
    }
    let result = tauri::async_runtime::spawn_blocking(move || {
        set_redeem_code_status_in(&get_app_data_dir()?, code.trim(), status.trim())
    })
    .await
    .map_err(|error| error.to_string())??;
    let _ = app.emit("account-state-changed", ());
    Ok(result)
}

#[tauri::command]
pub async fn migrate_cn_account_to_region(
    app: tauri::AppHandle,
    window: WebviewWindow,
    uid: String,
    target_region: String,
) -> Result<Value, String> {
    if window.label() != "main" {
        return Err("请在主窗口执行账号迁移。".into());
    }
    let result = tauri::async_runtime::spawn_blocking(move || {
        migrate_cn_account_to_region_in(&get_app_data_dir()?, uid.trim(), target_region.trim())
    })
    .await
    .map_err(|error| error.to_string())??;
    let _ = app.emit("account-state-changed", ());
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    static TEST_DIR_SEQ: AtomicU64 = AtomicU64::new(0);

    struct TestDir(PathBuf);

    impl TestDir {
        fn new(label: &str) -> Self {
            let seq = TEST_DIR_SEQ.fetch_add(1, Ordering::Relaxed);
            let dir = std::env::temp_dir().join(format!(
                "maanikki-account-state-{label}-{}-{seq}",
                std::process::id()
            ));
            let _ = std::fs::remove_dir_all(&dir);
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }

        fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for TestDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn parse_account_key_accepts_known_regions_and_rejects_invalid() {
        for region in VALID_REGIONS {
            let key = format!("{region}:400123456");
            assert_eq!(parse_account_key(&key), Some((region, "400123456")));
            assert!(valid_account_key(&key));
        }
        for bad in [
            "",
            "CN:",
            "cn:123456",
            "GLOBAL:123456",
            "JP:123456",
            "CN:123abc",
            "CN:../123",
            "CN:123:456",
            "ASIA:123456789012345678901234567890123",
        ] {
            assert_eq!(parse_account_key(bad), None, "expected None for {bad:?}");
            assert!(!valid_account_key(bad));
        }
    }

    #[test]
    fn account_path_and_role_support_multiple_regions_and_reject_region_mismatch() {
        let root = TestDir::new("regions");
        let cn_path = account_path_in(root.path(), "CN:100001").unwrap();
        let asia_path = account_path_in(root.path(), "ASIA:400002").unwrap();
        assert_eq!(cn_path, root.path().join("config/accounts/CN/100001.json"));
        assert_eq!(
            asia_path,
            root.path().join("config/accounts/ASIA/400002.json")
        );

        let blank_asia = read_role_in(root.path(), "ASIA:400002").unwrap();
        assert_eq!(blank_asia["region"], "ASIA");
        assert_eq!(blank_asia["uid"], "400002");

        std::fs::create_dir_all(asia_path.parent().unwrap()).unwrap();
        std::fs::write(&asia_path, serde_json::to_vec(&blank_asia).unwrap()).unwrap();
        let loaded = read_role_in(root.path(), "ASIA:400002").unwrap();
        assert_eq!(loaded["region"], "ASIA");

        // Mismatched region inside file must be rejected.
        let mut wrong = blank_asia.clone();
        wrong["region"] = json!("CN");
        std::fs::write(&asia_path, serde_json::to_vec(&wrong).unwrap()).unwrap();
        assert!(read_role_in(root.path(), "ASIA:400002").is_err());
    }

    #[test]
    fn account_keys_in_enumerates_all_regions_sorted() {
        let root = TestDir::new("keys");
        for (rel, content) in [
            ("config/accounts/CN/100001.json", "{}"),
            ("config/accounts/ASIA/400002.json", "{}"),
            ("config/accounts/EU/200003.json", "{}"),
            ("config/accounts/NA/600004.json", "{}"),
            ("config/accounts/TW/800005.json", "{}"),
            ("config/accounts/ASIA/not_a_uid.json", "{}"),
            ("config/accounts/CN/100001.txt", "{}"),
            ("config/accounts/UNKNOWN/999999.json", "{}"),
        ] {
            let path = root.path().join(rel);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(&path, content).unwrap();
        }
        let keys = account_keys_in(root.path()).unwrap();
        assert_eq!(
            keys,
            vec![
                "ASIA:400002",
                "CN:100001",
                "EU:200003",
                "NA:600004",
                "TW:800005"
            ]
        );
    }

    #[test]
    fn update_role_in_creates_region_dir_and_preserves_existing_active_account() {
        let root = TestDir::new("update");
        assert!(update_role_in(root.path(), "BAD:123", |_| Ok(())).is_err());
        assert!(!root.path().join("config/accounts/store.lock").exists());

        update_role_in(root.path(), "ASIA:400002", |role| {
            role["observations"]["marker"] = json!("ok");
            Ok(())
        })
        .unwrap();
        let saved = read_role_in(root.path(), "ASIA:400002").unwrap();
        assert_eq!(saved["region"], "ASIA");
        assert_eq!(saved["observations"]["marker"], "ok");

        let index = read_json(&root.path().join("config/accounts/index.json"))
            .unwrap()
            .unwrap();
        assert_eq!(index["active_game_account"], "ASIA:400002");

        // Updating another region must not overwrite an already-valid active_game_account.
        update_role_in(root.path(), "NA:600004", |role| {
            role["observations"]["marker"] = json!("na");
            Ok(())
        })
        .unwrap();
        let index_after = read_json(&root.path().join("config/accounts/index.json"))
            .unwrap()
            .unwrap();
        assert_eq!(index_after["active_game_account"], "ASIA:400002");
    }

    #[test]
    fn migrate_cn_account_merges_local_sections_and_protects_pearpal_and_resonance() {
        let root = TestDir::new("migrate-cn");
        update_role_in(root.path(), "CN:400555", |role| {
            role["tasks"]["crown"] = json!({"period": "2026-12-16", "stars": 24});
            role["blessing"]["inventory"] = json!({"catalog_version": 5});
            role["wardrobe"] = json!({"inventory": {"scanned_count": 42}});
            role["observations"]["eureka_rolls"] = json!({"total": 10});
            role["observations"]["pearpal_notebook"] = json!({"uid": "400555", "region": "CN"});
            Ok(())
        })
        .unwrap();
        update_role_in(root.path(), "ASIA:400555", |role| {
            role["observations"]["pearpal_notebook"] = json!({
                "uid": "400555",
                "region": "ASIA",
                "five_star_colors": [{"name": "A", "slot": "头部", "color": "红"}]
            });
            Ok(())
        })
        .unwrap();

        let res = migrate_cn_account_to_region_in(root.path(), "400555", "ASIA").unwrap();
        assert_eq!(res["account_key"], "ASIA:400555");
        assert_eq!(res["kept_cn_file"], false);

        // Old pure-local CN archive was archived to .bak so it no longer duplicates.
        assert!(!account_path_in(root.path(), "CN:400555").unwrap().exists());
        assert!(account_path_in(root.path(), "CN:400555")
            .unwrap()
            .with_extension("migrated-to-ASIA.bak")
            .is_file());

        let asia = read_role_in(root.path(), "ASIA:400555").unwrap();
        assert_eq!(asia["tasks"]["crown"]["stars"], 24);
        assert_eq!(asia["blessing"]["inventory"]["catalog_version"], 5);
        assert_eq!(asia["wardrobe"]["inventory"]["scanned_count"], 42);
        assert_eq!(asia["observations"]["eureka_rolls"]["total"], 10);
        // Existing ASIA pearpal_notebook must be preserved, never overwritten by CN.
        assert_eq!(asia["observations"]["pearpal_notebook"]["region"], "ASIA");
        assert_eq!(asia["migration"]["claimed_from_cn"]["from"], "CN:400555");

        let index = read_json(&root.path().join("config/accounts/index.json"))
            .unwrap()
            .unwrap();
        assert_eq!(index["active_game_account"], "ASIA:400555");

        // Reject invalid target regions (including CN).
        assert!(migrate_cn_account_to_region_in(root.path(), "400555", "CN").is_err());
        assert!(migrate_cn_account_to_region_in(root.path(), "400555", "JP").is_err());
    }

    #[test]
    fn migrate_cn_account_keeps_cn_file_when_cn_resonance_exists() {
        let root = TestDir::new("migrate-cn-keep");
        update_role_in(root.path(), "CN:400777", |role| {
            role["tasks"]["crown"] = json!({"period": "2026-12-16", "stars": 18});
            role["resonance"] = json!({"schema_version": 2, "account_key": "CN:400777", "uid": "400777", "region": "CN", "banners": {}});
            Ok(())
        })
        .unwrap();

        let res = migrate_cn_account_to_region_in(root.path(), "400777", "NA").unwrap();
        assert_eq!(res["kept_cn_file"], true);
        assert!(account_path_in(root.path(), "CN:400777").unwrap().is_file());

        let na = read_role_in(root.path(), "NA:400777").unwrap();
        assert_eq!(na["tasks"]["crown"]["stars"], 18);
        // CN resonance history must never be copied into NA.
        assert!(na.get("resonance").is_none());
    }
}
