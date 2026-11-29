//! UID-scoped journals shared with Python AccountState.
use super::data_update::{active_overlay_version, resolve_data_file};
use super::utils::{get_app_data_dir, write_atomic};
use serde_json::{json, Value};
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};

pub(super) type FileStamp = (bool, u64, u128);

static ACCOUNT_STATE_REV: AtomicU64 = AtomicU64::new(1);
static ACCOUNT_STATE_CACHE: OnceLock<Mutex<Option<CachedAccountState>>> = OnceLock::new();

struct CachedAccountState {
    rev: u64,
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

pub(super) fn file_stamp(path: &Path) -> FileStamp {
    match std::fs::metadata(path) {
        Ok(meta) if meta.is_file() => {
            let mtime = meta
                .modified()
                .ok()
                .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            (true, meta.len(), mtime)
        }
        _ => (false, 0, 0),
    }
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

pub(super) fn valid_account_key(key: &str) -> bool {
    key.strip_prefix("CN:").is_some_and(|uid| {
        !uid.is_empty() && uid.len() <= 32 && uid.bytes().all(|c| c.is_ascii_digit())
    })
}

fn account_path(key: &str) -> Result<PathBuf, String> {
    if !valid_account_key(key) {
        return Err("账号 UID 无效。".into());
    }
    Ok(get_app_data_dir()?
        .join("config/accounts/CN")
        .join(format!("{}.json", &key[3..])))
}

pub(super) fn read_json(path: &Path) -> Result<Option<Value>, String> {
    if !path.is_file() {
        return Ok(None);
    }
    if std::fs::metadata(path).map_err(|e| e.to_string())?.len() > 64 * 1024 * 1024 {
        return Err("账号状态文件超过 64 MiB。".into());
    }
    let text = std::fs::read_to_string(path).map_err(|e| e.to_string())?;
    serde_json::from_str(text.trim_start_matches('\u{feff}'))
        .map(Some)
        .map_err(|_| format!("账号 JSON 格式无效：{}", path.display()))
}

pub(super) fn read_role(key: &str) -> Result<Value, String> {
    let path = account_path(key)?;
    let value = read_json(&path)?.unwrap_or_else(|| {
        json!({
            "schema_version": 3, "scope": "game_account", "region": "CN", "uid": &key[3..],
            "tasks": {}, "blessing": {}, "observations": {},
        })
    });
    if value["schema_version"] != 3
        || value["uid"] != key[3..]
        || value["region"] != "CN"
        || !value["tasks"].is_object()
        || !value["blessing"].is_object()
        || !value["observations"].is_object()
        || value.get("migration").is_some_and(|v| !v.is_object())
    {
        return Err("UID 账号存档格式无效。".into());
    }
    Ok(value)
}

pub(super) fn update_role(
    key: &str,
    change: impl FnOnce(&mut Value) -> Result<(), String>,
) -> Result<(), String> {
    let directory = get_app_data_dir()?.join("config/accounts");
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
    let mut journal = read_role(key)?;
    change(&mut journal)?;
    journal["updated_at"] = json!(chrono::Utc::now().to_rfc3339());
    let raw = serde_json::to_vec_pretty(&journal).map_err(|_| "账号数据编码失败。")?;
    if raw.len() > 64 * 1024 * 1024 {
        return Err("账号状态 JSON 超过 64 MiB。".into());
    }
    let path = account_path(key)?;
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

pub(super) fn account_keys() -> Result<Vec<String>, String> {
    let directory = get_app_data_dir()?.join("config/accounts/CN");
    let mut keys = Vec::new();
    if !directory.exists() {
        return Ok(keys);
    }
    for entry in std::fs::read_dir(directory).map_err(|_| "无法读取账号目录。")? {
        let path = entry.map_err(|_| "无法读取账号文件。")?.path();
        if path.extension().and_then(|v| v.to_str()) != Some("json") {
            continue;
        }
        if let Some(uid) = path.file_stem().and_then(|v| v.to_str()) {
            let key = format!("CN:{uid}");
            if valid_account_key(&key) {
                keys.push(key);
            }
        }
    }
    keys.sort();
    Ok(keys)
}

fn build_signature(
    rev: u64,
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
    let index_stamp = file_stamp(&index_path);
    let legacy_inv_stamp = file_stamp(&legacy_inv_path);
    let legacy_scan_stamp = file_stamp(&legacy_scan_path);
    let catalog_stamp = file_stamp(&catalog_path);
    let rotation_stamp = file_stamp(&rotation_path);

    let cache = ACCOUNT_STATE_CACHE.get_or_init(|| Mutex::new(None));
    if let Ok(guard) = cache.lock() {
        if let Some(entry) = guard.as_ref() {
            if entry.rev == rev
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
        "account_key": key, "uid": account.as_ref().and_then(|v| v["uid"].as_str()),
        "updated_at": updated_at,
        "plan_revision": plan_rev,
        "tasks": tasks, "observations": observations, "blessing": summary, "wardrobe": wardrobe,
        "infinite_heart": infinite_heart,
        "catalog": read_json(&catalog_path)?,
        "rotation": read_json(&rotation_path)?,
    });
    let signature = build_signature(
        rev,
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
