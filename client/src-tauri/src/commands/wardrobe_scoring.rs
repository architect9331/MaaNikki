//! Score settings share the same UID journal and lock as wardrobe scanning.
use super::{
    account_state::{
        account_path, account_state_revision, read_role, update_role, valid_account_key,
    },
    data_update::{active_overlay_version, resolve_data_file, resolve_overlay_file},
    utils::{file_stamp, get_app_data_dir, read_json, FileStamp},
};
use serde_json::{json, Value};
use std::path::PathBuf;
use std::sync::{Arc, OnceLock, RwLock};

struct StaticCatalogs {
    overlay_version: String,
    scoring_path: PathBuf,
    scoring_stamp: FileStamp,
    crafting_path: PathBuf,
    crafting_stamp: FileStamp,
    sources_path: Option<PathBuf>,
    sources_stamp: FileStamp,
    catalog: Value,
    crafting_catalog: Value,
    item_sources: Value,
}

struct CachedAccountScoring {
    rev: u64,
    index_stamp: FileStamp,
    role_path: PathBuf,
    role_stamp: FileStamp,
    account_key: String,
    uid: Value,
    snapshot: Value,
    blessing: Option<Value>,
    settings: Option<Value>,
    materials: Option<Value>,
}

static STATIC_CATALOG_CACHE: OnceLock<RwLock<Option<Arc<StaticCatalogs>>>> = OnceLock::new();
static ACCOUNT_SCORING_CACHE: OnceLock<RwLock<Option<Arc<CachedAccountScoring>>>> = OnceLock::new();

fn active_key() -> Result<String, String> {
    let index = read_json(&get_app_data_dir()?.join("config/accounts/index.json"))?
        .ok_or("请先读取衣柜，确认游戏账号。")?;
    index["active_game_account"]
        .as_str()
        .filter(|key| valid_account_key(key))
        .map(str::to_owned)
        .ok_or("请先读取衣柜，确认游戏账号。".into())
}

fn load_static_catalogs() -> Result<Arc<StaticCatalogs>, String> {
    let overlay_version = active_overlay_version();
    let scoring_path = resolve_data_file("resource/data/wardrobe_scoring.json")?;
    let crafting_path = resolve_data_file("resource/data/crafting_catalog.json")?;
    let sources_path = resolve_overlay_file("resource/data/item_sources.json");
    let scoring_stamp = file_stamp(&scoring_path);
    let crafting_stamp = file_stamp(&crafting_path);
    let sources_stamp = sources_path
        .as_deref()
        .map(file_stamp)
        .unwrap_or((false, 0, 0));

    let cache = STATIC_CATALOG_CACHE.get_or_init(|| RwLock::new(None));
    if let Ok(guard) = cache.read() {
        if let Some(entry) = guard.as_ref() {
            if entry.overlay_version == overlay_version
                && entry.scoring_path == scoring_path
                && entry.scoring_stamp == scoring_stamp
                && entry.crafting_path == crafting_path
                && entry.crafting_stamp == crafting_stamp
                && entry.sources_path == sources_path
                && entry.sources_stamp == sources_stamp
            {
                return Ok(Arc::clone(entry));
            }
        }
    }

    let catalog = read_json(&scoring_path)?.ok_or("缺少搭配计分资料，请更新资源。")?;
    if catalog["schema_version"] != 1 {
        return Err("搭配计分资料版本不支持。".into());
    }
    let crafting_catalog = read_json(&crafting_path)?.unwrap_or(Value::Null);
    let item_sources = match &sources_path {
        Some(path) => read_json(path)?.unwrap_or(Value::Null),
        None => Value::Null,
    };

    let entry = Arc::new(StaticCatalogs {
        overlay_version,
        scoring_path,
        scoring_stamp,
        crafting_path,
        crafting_stamp,
        sources_path,
        sources_stamp,
        catalog,
        crafting_catalog,
        item_sources,
    });
    if let Ok(mut guard) = cache.write() {
        *guard = Some(Arc::clone(&entry));
    }
    Ok(entry)
}

fn load_account_scoring() -> Result<Arc<CachedAccountScoring>, String> {
    let app_data = get_app_data_dir()?;
    let index_path = app_data.join("config/accounts/index.json");
    let rev = account_state_revision();
    let index_stamp = file_stamp(&index_path);

    let cache = ACCOUNT_SCORING_CACHE.get_or_init(|| RwLock::new(None));
    if let Ok(guard) = cache.read() {
        if let Some(entry) = guard.as_ref() {
            if entry.rev == rev
                && entry.index_stamp == index_stamp
                && file_stamp(&entry.role_path) == entry.role_stamp
            {
                return Ok(Arc::clone(entry));
            }
        }
    }

    let key = active_key()?;
    let role_path = account_path(&key)?;
    let role_stamp = file_stamp(&role_path);
    let role = read_role(&key)?;
    let wardrobe = &role["wardrobe"];
    let mut snapshot = wardrobe
        .get("inventory")
        .filter(|value| value["complete"] == true)
        .or_else(|| wardrobe.get("last_scan"))
        .cloned()
        .unwrap_or(Value::Null);
    if let Some(parts) = snapshot.get_mut("parts").and_then(Value::as_object_mut) {
        for part in parts.values_mut() {
            if let Some(object) = part.as_object_mut() {
                object.remove("head_images");
            }
        }
    }
    let blessing = blessing_profile(&role["blessing"]);

    let entry = Arc::new(CachedAccountScoring {
        rev,
        index_stamp,
        role_path,
        role_stamp,
        account_key: key,
        uid: role["uid"].clone(),
        snapshot,
        blessing,
        settings: wardrobe.get("scoring").cloned(),
        materials: role.get("materials").cloned(),
    });
    if let Ok(mut guard) = cache.write() {
        *guard = Some(Arc::clone(&entry));
    }
    Ok(entry)
}

fn load() -> Result<Value, String> {
    let account = load_account_scoring()?;
    let static_catalogs = load_static_catalogs()?;

    let mut result = serde_json::Map::with_capacity(9);
    result.insert(
        "account_key".into(),
        Value::String(account.account_key.clone()),
    );
    result.insert("uid".into(), account.uid.clone());
    result.insert("snapshot".into(), account.snapshot.clone());
    result.insert(
        "blessing".into(),
        account.blessing.clone().unwrap_or(Value::Null),
    );
    result.insert(
        "settings".into(),
        account.settings.clone().unwrap_or(Value::Null),
    );
    result.insert("catalog".into(), static_catalogs.catalog.clone());
    result.insert(
        "materials".into(),
        account.materials.clone().unwrap_or(Value::Null),
    );
    result.insert(
        "crafting_catalog".into(),
        static_catalogs.crafting_catalog.clone(),
    );
    result.insert("item_sources".into(), static_catalogs.item_sources.clone());
    Ok(Value::Object(result))
}

/// Pursuit snapshots do not read lock states, so their own lock list is empty even
/// though they are the newest. Locks come from the last snapshot that read them, plus
/// the pieces a later pursuit confirmed locked, which are always five-star full level.
fn blessing_profile(blessing: &Value) -> Option<Value> {
    let updated_at = |value: &&Value| {
        value["record"]["updated_at"]
            .as_str()
            .unwrap_or("")
            .to_owned()
    };
    let snapshots: Vec<&Value> = ["inventory", "last_scan"]
        .iter()
        .filter_map(|name| blessing.get(name).filter(|value| value.is_object()))
        .collect();
    let latest = snapshots.iter().copied().max_by_key(updated_at)?;
    let read = snapshots
        .iter()
        .copied()
        .filter(|value| {
            value["locks"]["groups"]
                .as_array()
                .is_some_and(|groups| !groups.is_empty())
        })
        .max_by_key(updated_at);
    let mut locks = read.map_or_else(|| latest["locks"].clone(), |value| value["locks"].clone());
    let newer = read.is_none_or(|value| updated_at(&value) < updated_at(&latest));
    if newer && latest["pursuit"]["existing_colors_checked"] == true {
        let confirmed = latest["pursuit"]["parts"].as_array().into_iter().flatten().flat_map(|part| {
            part["locked_colors"].as_array().into_iter().flatten().map(|color| {
                json!({"name": part["name"], "slot": part["slot"], "color": color, "level": 10, "locked_count": 1})
            })
        });
        let confirmed: Vec<Value> = confirmed.collect();
        match locks.get_mut("groups").and_then(Value::as_array_mut) {
            Some(groups) => groups.extend(confirmed),
            None => locks = json!({"groups": confirmed}),
        }
    }
    Some(json!({"locks": locks, "items": latest["items"]}))
}

fn nonnegative(value: &Value) -> bool {
    value
        .as_f64()
        .is_some_and(|number| number.is_finite() && number >= 0.0)
}

fn validate(settings: &Value) -> Result<(), String> {
    if settings["schema_version"] != 1 {
        return Err("搭配设置版本无效。".into());
    }
    for (name, length) in [("flat", 5), ("stat", 6), ("part", 6)] {
        if !settings["heart"][name]
            .as_array()
            .is_some_and(|values| values.len() == length && values.iter().all(nonnegative))
        {
            return Err("无限之心加成应为非负数。".into());
        }
    }
    if !nonnegative(&settings["heart"]["display"]) {
        return Err("展示加成应为非负数。".into());
    }
    let levels = settings["levels"].as_object().ok_or("缺少衣服养成设置。")?;
    if levels.len() > 12000
        || levels.iter().any(|(key, value)| {
            key.is_empty()
                || key.len() > 20
                || !key.bytes().all(|byte| byte.is_ascii_digit())
                || !value.as_u64().is_some_and(|level| level <= 11)
        })
    {
        return Err("衣服等级应为 0～10 级或焕新。".into());
    }
    let thresholds = settings["rank_thresholds"]
        .as_object()
        .ok_or("缺少关卡分数设置。")?;
    if thresholds.len() > 1000
        || thresholds.values().any(|entry| {
            !entry.as_object().is_some_and(|values| {
                values.len() <= 16
                    && values
                        .iter()
                        .all(|(key, value)| key.parse::<u32>().is_ok() && nonnegative(value))
            })
        })
    {
        return Err("关卡目标分数应为非负数。".into());
    }
    Ok(())
}

#[tauri::command]
pub async fn get_wardrobe_scoring() -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(load)
        .await
        .map_err(|error| error.to_string())?
}

#[tauri::command]
pub async fn save_wardrobe_scoring(account_key: String, mut settings: Value) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        validate(&settings)?;
        if !valid_account_key(&account_key) {
            return Err("账号 UID 无效。".into());
        }
        settings["updated_at"] = json!(chrono::Utc::now().to_rfc3339());
        update_role(&account_key, |role| {
            if active_key()? != account_key {
                return Err("账号已切换，请刷新搭配计算页面。".into());
            }
            if !role["wardrobe"].is_object() {
                return Err("请先读取当前账号的衣柜。".into());
            }
            role["wardrobe"]["scoring"] = settings;
            Ok(())
        })
    })
    .await
    .map_err(|error| error.to_string())?
}

#[tauri::command]
pub async fn save_material_plan(account_key: String, mut materials: Value) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        if !valid_account_key(&account_key) {
            return Err("账号 UID 无效。".into());
        }
        if !materials.is_object() {
            return Err("材料规划数据格式无效。".into());
        }
        materials["updated_at"] = json!(chrono::Utc::now().to_rfc3339());
        update_role(&account_key, |role| {
            if active_key()? != account_key {
                return Err("账号已切换，请刷新页面。".into());
            }
            role["materials"] = materials;
            Ok(())
        })
    })
    .await
    .map_err(|error| error.to_string())?
}

fn clean_ocr_key(raw: &str) -> String {
    raw.chars()
        .filter(|ch| ch.is_alphanumeric() || *ch == '_' || ('\u{4e00}'..='\u{9fff}').contains(ch))
        .collect()
}

struct GroupCatalogRecord {
    part: String,
    base_gid: i64,
    name: String,
    quality: i64,
    reward_gid: Option<i64>,
    reward_name: Option<String>,
    reward_quality: Option<i64>,
}

fn resolve_catalog_group(catalog: &Value, group_id: &str) -> Option<GroupCatalogRecord> {
    let game_items = catalog.get("game_items")?.as_object()?;
    let mut matches: Vec<(i64, &Value)> = game_items
        .iter()
        .filter_map(|(gid_str, meta)| {
            if meta.get("group").and_then(Value::as_str) != Some(group_id) {
                return None;
            }
            let gid = gid_str.parse::<i64>().ok()?;
            Some((gid, meta))
        })
        .collect();
    if matches.is_empty() {
        return None;
    }
    matches.sort_by_key(|(gid, meta)| {
        let is_not_base = meta.get("group").and_then(Value::as_str) != Some(&gid.to_string());
        (is_not_base, *gid)
    });
    let (base_gid, first) = matches[0];
    let part = first.get("part").and_then(Value::as_str)?.to_owned();
    let name = first
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let quality = first.get("quality").and_then(Value::as_i64).unwrap_or(3);
    let mut reward_gid = None;
    let mut reward_name = None;
    let mut reward_quality = None;
    for (gid, meta) in &matches {
        if meta.get("glow_reward").and_then(Value::as_bool) == Some(true) {
            reward_gid = Some(*gid);
            reward_name = meta.get("name").and_then(Value::as_str).map(str::to_owned);
            reward_quality = Some(
                meta.get("quality")
                    .and_then(Value::as_i64)
                    .unwrap_or(quality),
            );
            break;
        }
    }
    Some(GroupCatalogRecord {
        part,
        base_gid,
        name,
        quality,
        reward_gid,
        reward_name,
        reward_quality,
    })
}

fn merge_confirmed_item_into_snapshot(
    snapshot: &mut Value,
    rec: &GroupCatalogRecord,
    part_name: &str,
    is_renewed: bool,
    now: &str,
) {
    let Some(snap_obj) = snapshot.as_object_mut() else {
        return;
    };
    let parts = snap_obj
        .entry("parts")
        .or_insert_with(|| json!({}));
    let Some(parts_obj) = parts.as_object_mut() else {
        return;
    };
    let pstate = parts_obj.entry(rec.part.clone()).or_insert_with(|| {
        json!({
            "name": part_name,
            "items": [],
            "scanned_count": 0,
            "reused_count": 0,
            "ambiguous_count": 0,
            "unconfirmed_count": 0,
            "complete": false,
        })
    });
    let Some(pstate_obj) = pstate.as_object_mut() else {
        return;
    };
    let items = pstate_obj
        .entry("items")
        .or_insert_with(|| json!([]))
        .as_array_mut();
    let Some(items_arr) = items else {
        return;
    };
    let has_gid = |arr: &Vec<Value>, target: i64| -> bool {
        arr.iter().any(|row| {
            row.get("item_ids")
                .and_then(Value::as_array)
                .is_some_and(|ids| ids.iter().any(|id| id.as_i64() == Some(target)))
        })
    };
    if !has_gid(items_arr, rec.base_gid) {
        items_arr.push(json!({
            "class_id": -1,
            "item_ids": [rec.base_gid],
            "names": [rec.name],
            "qualities": [rec.quality],
            "source": "rejuvenate_manual",
        }));
    }
    if is_renewed {
        if let Some(rgid) = rec.reward_gid {
            if !has_gid(items_arr, rgid) {
                items_arr.push(json!({
                    "class_id": -1,
                    "item_ids": [rgid],
                    "names": [rec.reward_name.as_deref().unwrap_or(&rec.name)],
                    "qualities": [rec.reward_quality.unwrap_or(rec.quality)],
                    "source": "rejuvenate_renewed",
                }));
            }
        }
    }
    let part_len = items_arr.len() as u64;
    pstate_obj.insert("scanned_count".into(), json!(part_len));
    let total_scanned: u64 = parts_obj
        .values()
        .filter_map(|p| p.get("scanned_count").and_then(Value::as_u64))
        .sum();
    snap_obj.insert("scanned_count".into(), json!(total_scanned));
    snap_obj.insert("updated_at".into(), json!(now));
}

#[tauri::command]
pub async fn get_pending_renewal_reviews() -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(|| {
        let key = active_key()?;
        let role = read_role(&key)?;
        let pending = role
            .get("wardrobe")
            .and_then(|w| w.get("renewal_scan"))
            .and_then(|r| r.get("pending_review"))
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        Ok(json!({
            "account_key": key,
            "uid": role["uid"],
            "pending_review": pending,
        }))
    })
    .await
    .map_err(|error| error.to_string())?
}

#[tauri::command]
pub async fn resolve_pending_renewal_review(
    account_key: String,
    review_id: String,
    action: String,
    group_id: Option<String>,
    save_alias: Option<bool>,
) -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(move || {
        if !valid_account_key(&account_key) {
            return Err("账号 UID 无效。".into());
        }
        if action != "confirm" && action != "dismiss" {
            return Err("无效的确认操作类型。".into());
        }
        let static_catalogs = load_static_catalogs()?;
        let catalog = &static_catalogs.catalog;
        let now = chrono::Utc::now().to_rfc3339();
        let mut remaining_out = Vec::<Value>::new();
        let mut confirmed_name: Option<String> = None;

        update_role(&account_key, |role| {
            if active_key()? != account_key {
                return Err("账号已切换，请刷新页面。".into());
            }
            let wardrobe = role
                .as_object_mut()
                .ok_or("账号数据格式无效。")?
                .entry("wardrobe")
                .or_insert_with(|| json!({}));
            let pending_list = wardrobe
                .get("renewal_scan")
                .and_then(|r| r.get("pending_review"))
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            let target = pending_list
                .iter()
                .find(|entry| entry.get("id").and_then(Value::as_str) == Some(review_id.as_str()))
                .cloned()
                .ok_or("该待确认记录已处理或不存在，请刷新后重试。")?;

            if action == "confirm" {
                let gid = group_id
                    .as_deref()
                    .map(str::trim)
                    .filter(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
                    .ok_or("请选择对应的服装条目。")?;
                let rec = resolve_catalog_group(catalog, gid)
                    .ok_or("所选服装不在当前图鉴资料中。")?;
                let level = target
                    .get("level")
                    .and_then(Value::as_u64)
                    .map(|v| v.min(11))
                    .unwrap_or(0);
                let is_renewed = level == 11
                    || target
                        .get("renewed")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                let part_name = catalog
                    .get("part_names")
                    .and_then(|m| m.get(&rec.part))
                    .and_then(Value::as_str)
                    .or_else(|| target.get("part_name").and_then(Value::as_str))
                    .unwrap_or(&rec.part);
                confirmed_name = Some(rec.name.clone());

                // 1) Update wardrobe.scoring.levels
                let scoring_val = wardrobe
                    .as_object_mut()
                    .ok_or("衣柜数据格式无效。")?
                    .entry("scoring")
                    .or_insert_with(|| {
                        json!({
                            "schema_version": 1,
                            "heart": { "flat": [0, 0, 0, 0, 0], "stat": [0, 0, 0, 0, 0, 0], "part": [0, 0, 0, 0, 0, 0], "display": 0 },
                            "levels": {},
                            "rank_thresholds": {},
                        })
                    });
                if let Some(sobj) = scoring_val.as_object_mut() {
                    let levels = sobj
                        .entry("levels")
                        .or_insert_with(|| json!({}))
                        .as_object_mut()
                        .ok_or("衣服等级数据格式无效。")?;
                    levels.insert(gid.to_owned(), json!(level));
                    sobj.insert("updated_at".into(), json!(now));
                }

                // 2) Merge into wardrobe.inventory and wardrobe.last_scan
                for snap_key in ["inventory", "last_scan"] {
                    if let Some(snap) = wardrobe.get_mut(snap_key) {
                        if snap.is_object() {
                            merge_confirmed_item_into_snapshot(
                                snap, &rec, part_name, is_renewed, &now,
                            );
                        }
                    }
                }

                // 3) Remember confirmed OCR alias so future scans match automatically
                if save_alias.unwrap_or(true) {
                    let ocr_raw = target
                        .get("ocr_name")
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let clean_ocr = clean_ocr_key(ocr_raw);
                    if !clean_ocr.is_empty() {
                        let aliases = wardrobe
                            .as_object_mut()
                            .ok_or("衣柜数据格式无效。")?
                            .entry("renewal_confirmed_aliases")
                            .or_insert_with(|| json!({}));
                        if let Some(aobj) = aliases.as_object_mut() {
                            if aobj.len() >= 500 {
                                if let Some(first_k) = aobj.keys().next().cloned() {
                                    aobj.remove(&first_k);
                                }
                            }
                            aobj.insert(format!("{}:{}", rec.part, clean_ocr), json!(gid));
                        }
                    }
                }
            }

            // 4) Remove handled item from pending_review and refresh unmatched_count
            let remaining: Vec<Value> = pending_list
                .into_iter()
                .filter(|entry| entry.get("id").and_then(Value::as_str) != Some(review_id.as_str()))
                .collect();
            let rem_len = remaining.len();
            remaining_out = remaining.clone();
            if let Some(rscan) = wardrobe.get_mut("renewal_scan").and_then(Value::as_object_mut) {
                rscan.insert("pending_review".into(), Value::Array(remaining));
                rscan.insert("unmatched_count".into(), json!(rem_len));
                rscan.insert("updated_at".into(), json!(now));
            }

            // 5) Reset material consumption baselines when a new item was confirmed
            if action == "confirm" {
                let wb_snap = wardrobe
                    .get("inventory")
                    .filter(|v| v["complete"] == true)
                    .or_else(|| wardrobe.get("last_scan"));
                let wb_key = wb_snap.map(|s| {
                    format!(
                        "{}:{}",
                        s.get("updated_at").and_then(Value::as_str).unwrap_or(""),
                        s.get("scanned_count").and_then(Value::as_u64).unwrap_or(0)
                    )
                });
                if let Some(wb_key) = wb_key {
                    let mats = role
                        .as_object_mut()
                        .ok_or("账号数据格式无效。")?
                        .entry("materials")
                        .or_insert_with(|| json!({}));
                    if let Some(mobj) = mats.as_object_mut() {
                        mobj.insert("wardrobe_baseline_key".into(), json!(wb_key));
                        mobj.insert("crafted_consumed".into(), json!({}));
                        mobj.insert(
                            "renewal_baseline_key".into(),
                            json!(format!("{wb_key}|{now}")),
                        );
                        mobj.insert("renewal_consumed".into(), json!({}));
                    }
                }
            }
            Ok(())
        })?;

        Ok(json!({
            "pending_review": remaining_out,
            "confirmed_name": confirmed_name,
        }))
    })
    .await
    .map_err(|error| error.to_string())?
}

fn find_x6game_dirs() -> Vec<std::path::PathBuf> {
    let mut candidates = Vec::new();
    if let Ok(local_app_data) = std::env::var("LOCALAPPDATA") {
        let base = std::path::PathBuf::from(local_app_data);
        for launcher_dir in ["InfinityNikki Launcher", "InfinityNikkiGlobal Launcher"] {
            let ini_path = base.join(launcher_dir).join("config.ini");
            if let Ok(content) = std::fs::read_to_string(&ini_path) {
                for line in content.lines() {
                    if let Some(rest) = line.trim().strip_prefix("gameDir=") {
                        let dir = std::path::PathBuf::from(rest.trim().trim_matches('"'));
                        candidates.push(dir.clone());
                        candidates.push(dir.join("X6Game"));
                        candidates.push(dir.join("InfinityNikki/X6Game"));
                        candidates.push(dir.join("InfinityNikkiGlobal/X6Game"));
                    }
                }
            }
        }
    }
    let mut valid = Vec::new();
    for dir in candidates {
        if dir.join("Saved/GamePlayPhotos").is_dir() || dir.join("ScreenShot").is_dir() {
            if !valid.contains(&dir) {
                valid.push(dir);
            }
        }
    }
    valid
}

#[tauri::command]
pub async fn list_game_photos() -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(|| {
        let mut photos = Vec::new();
        for x6 in find_x6game_dirs() {
            let gp = x6.join("Saved/GamePlayPhotos");
            if let Ok(uids) = std::fs::read_dir(&gp) {
                for uid_entry in uids.flatten() {
                    let uid_name = uid_entry.file_name().to_string_lossy().to_string();
                    let hq = uid_entry.path().join("NikkiPhotos_HighQuality");
                    if let Ok(files) = std::fs::read_dir(&hq) {
                        for file in files.flatten() {
                            let path = file.path();
                            let ext = path
                                .extension()
                                .and_then(|e| e.to_str())
                                .unwrap_or("")
                                .to_ascii_lowercase();
                            if !matches!(ext.as_str(), "jpg" | "jpeg" | "png") {
                                continue;
                            }
                            let modified = file
                                .metadata()
                                .ok()
                                .and_then(|m| m.modified().ok())
                                .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                                .map(|d| d.as_secs())
                                .unwrap_or(0);
                            photos.push(json!({
                                "path": path.to_string_lossy(),
                                "filename": file.file_name().to_string_lossy(),
                                "uid": uid_name,
                                "source": "高清相册",
                                "modified": modified,
                            }));
                        }
                    }
                }
            }
            let ss = x6.join("ScreenShot");
            if let Ok(files) = std::fs::read_dir(&ss) {
                for file in files.flatten() {
                    let path = file.path();
                    let ext = path
                        .extension()
                        .and_then(|e| e.to_str())
                        .unwrap_or("")
                        .to_ascii_lowercase();
                    if !matches!(ext.as_str(), "jpg" | "jpeg" | "png") {
                        continue;
                    }
                    let modified = file
                        .metadata()
                        .ok()
                        .and_then(|m| m.modified().ok())
                        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                        .map(|d| d.as_secs())
                        .unwrap_or(0);
                    photos.push(json!({
                        "path": path.to_string_lossy(),
                        "filename": file.file_name().to_string_lossy(),
                        "uid": "",
                        "source": "游戏截图",
                        "modified": modified,
                    }));
                }
            }
        }
        photos.sort_by_key(|item| std::cmp::Reverse(item["modified"].as_u64().unwrap_or(0)));
        photos.truncate(30);
        Ok(json!({ "photos": photos }))
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
pub async fn read_game_photo_base64(path: String) -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(move || {
        use base64::Engine;
        let target = std::fs::canonicalize(&path).map_err(|_| "无法读取所选游戏照片。")?;
        let ext = target
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        if !matches!(ext.as_str(), "jpg" | "jpeg" | "png") {
            return Err("仅支持读取 JPG 或 PNG 格式照片。".into());
        }
        let allowed = find_x6game_dirs()
            .into_iter()
            .any(|x6| std::fs::canonicalize(&x6).is_ok_and(|root| target.starts_with(root)));
        if !allowed {
            return Err("该路径不在已识别的游戏相册目录中。".into());
        }
        let bytes = std::fs::read(&target).map_err(|_| "读取照片文件失败。")?;
        let mime = if ext == "png" {
            "image/png"
        } else {
            "image/jpeg"
        };
        Ok(format!(
            "data:{};base64,{}",
            mime,
            base64::engine::general_purpose::STANDARD.encode(bytes)
        ))
    })
    .await
    .map_err(|e| e.to_string())?
}
