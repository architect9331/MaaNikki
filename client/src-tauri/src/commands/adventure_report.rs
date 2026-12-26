//! UID-scoped local adventure daily report reader.
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use super::account_state::{account_keys, parse_account_key, valid_account_key, VALID_REGIONS};
use super::utils::{get_app_data_dir, read_json};

fn report_file_path(root: &Path, key: &str) -> Result<PathBuf, String> {
    if key == "default" {
        return Ok(root.join("config/adventure_reports/default.json"));
    }
    if let Some((region, uid)) = parse_account_key(key) {
        return Ok(root
            .join("config/adventure_reports")
            .join(region)
            .join(format!("{uid}.json")));
    }
    Err("无效的冒险日报账号标识。".into())
}

fn empty_report(key: &str) -> Value {
    let (region, uid) = parse_account_key(key)
        .map(|(r, u)| (Value::from(r), Value::from(u)))
        .unwrap_or((Value::Null, Value::Null));
    json!({
        "schema_version": 1,
        "scope": "adventure_report",
        "account_key": key,
        "region": region,
        "uid": uid,
        "updated_at": Value::Null,
        "days": {},
    })
}

fn read_report_file(path: &Path, key: &str) -> Result<Value, String> {
    let Some(doc) = read_json(path)? else {
        return Ok(empty_report(key));
    };
    if doc["schema_version"] != 1 || !doc["days"].is_object() {
        return Ok(empty_report(key));
    }
    Ok(doc)
}

fn active_account_key(root: &Path) -> Option<String> {
    let index_path = root.join("config/accounts/index.json");
    let index = read_json(&index_path).ok().flatten()?;
    index["active_game_account"]
        .as_str()
        .filter(|key| valid_account_key(key))
        .map(str::to_string)
}

fn collect_report_keys_with_accounts(root: &Path, existing_accounts: &[String]) -> Vec<String> {
    let mut keys = BTreeSet::new();
    let reports_root = root.join("config/adventure_reports");
    for region in VALID_REGIONS {
        let dir = reports_root.join(region);
        if let Ok(entries) = std::fs::read_dir(dir) {
            for entry in entries.flatten() {
                let path = entry.path();
                if path.extension().and_then(|v| v.to_str()) != Some("json") {
                    continue;
                }
                if let Some(uid) = path.file_stem().and_then(|v| v.to_str()) {
                    let key = format!("{region}:{uid}");
                    if valid_account_key(&key) {
                        keys.insert(key);
                    }
                }
            }
        }
    }
    for key in existing_accounts {
        if valid_account_key(key) {
            keys.insert(key.clone());
        }
    }
    let mut list: Vec<String> = keys.into_iter().collect();
    if reports_root.join("default.json").is_file() {
        list.push("default".to_string());
    }
    list
}

fn collect_report_keys(root: &Path) -> Vec<String> {
    let existing_accounts = account_keys().unwrap_or_default();
    collect_report_keys_with_accounts(root, &existing_accounts)
}

fn account_label(key: &str) -> String {
    match parse_account_key(key) {
        Some(("CN", uid)) => format!("UID {uid}"),
        Some((region, uid)) => format!("[{region}] UID {uid}"),
        None => "未绑定 UID 记录".to_string(),
    }
}

fn build_adventure_report_response(account_key: Option<String>) -> Result<Value, String> {
    let root = get_app_data_dir()?;
    let active_key = active_account_key(&root);
    let mut keys = collect_report_keys(&root);
    if let Some(ref active) = active_key {
        if !keys.iter().any(|item| item == active) {
            keys.insert(0, active.clone());
        }
    }

    let requested = account_key
        .as_deref()
        .map(str::trim)
        .filter(|k| !k.is_empty() && (*k == "default" || valid_account_key(k)))
        .map(str::to_string);

    let selected_key = requested
        .or_else(|| active_key.clone())
        .or_else(|| keys.first().cloned())
        .unwrap_or_else(|| "default".to_string());

    let mut accounts = Vec::new();
    for key in &keys {
        let path = report_file_path(&root, key)?;
        let report = read_report_file(&path, key)?;
        let days_count = report["days"]
            .as_object()
            .map(|days| days.len())
            .unwrap_or(0);
        let parsed = parse_account_key(key);
        let label = account_label(key);
        accounts.push(json!({
            "key": key,
            "region": parsed.map(|(r, _)| r),
            "uid": parsed.map(|(_, u)| u),
            "label": label,
            "days_count": days_count,
            "updated_at": report["updated_at"],
        }));
    }

    let selected_path = report_file_path(&root, &selected_key)?;
    let selected_report = read_report_file(&selected_path, &selected_key)?;

    Ok(json!({
        "active_account_key": active_key,
        "selected_key": selected_key,
        "accounts": accounts,
        "report": selected_report,
    }))
}

/// 读取当前激活账号（或 `default` 回退）的冒险日报 JSON，供运行报告收口复用。
pub(crate) fn load_active_adventure_report(root: &Path) -> Result<Option<Value>, String> {
    let key = active_account_key(root).or_else(|| {
        root.join("config/adventure_reports/default.json")
            .is_file()
            .then(|| "default".to_string())
    });
    let Some(selected_key) = key else {
        return Ok(None);
    };
    let path = report_file_path(root, &selected_key)?;
    read_report_file(&path, &selected_key).map(Some)
}

#[tauri::command]
pub async fn get_adventure_report(account_key: Option<String>) -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(move || build_adventure_report_response(account_key))
        .await
        .map_err(|error| error.to_string())?
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    static TEST_DIR_SEQ: AtomicU64 = AtomicU64::new(0);

    struct TestDir(PathBuf);

    impl TestDir {
        fn new(label: &str) -> Self {
            let seq = TEST_DIR_SEQ.fetch_add(1, Ordering::Relaxed);
            let dir = std::env::temp_dir().join(format!(
                "maanikki-adventure-report-{label}-{}-{seq}",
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
    fn report_paths_and_labels_support_all_regions() {
        let root = TestDir::new("paths");
        assert_eq!(
            report_file_path(root.path(), "CN:10001").unwrap(),
            root.path().join("config/adventure_reports/CN/10001.json")
        );
        assert_eq!(
            report_file_path(root.path(), "ASIA:40002").unwrap(),
            root.path().join("config/adventure_reports/ASIA/40002.json")
        );
        assert_eq!(
            report_file_path(root.path(), "default").unwrap(),
            root.path().join("config/adventure_reports/default.json")
        );
        assert!(report_file_path(root.path(), "BAD:123").is_err());

        assert_eq!(account_label("CN:10001"), "UID 10001");
        assert_eq!(account_label("ASIA:40002"), "[ASIA] UID 40002");
        assert_eq!(account_label("default"), "未绑定 UID 记录");

        let empty = empty_report("EU:20003");
        assert_eq!(empty["region"], "EU");
        assert_eq!(empty["uid"], "20003");
    }

    #[test]
    fn collect_report_keys_merges_regions_and_default() {
        let root = TestDir::new("collect");
        for rel in [
            "config/adventure_reports/CN/10001.json",
            "config/adventure_reports/NA/60004.json",
            "config/adventure_reports/default.json",
        ] {
            let path = root.path().join(rel);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(&path, "{}").unwrap();
        }
        let keys = collect_report_keys_with_accounts(root.path(), &["ASIA:40002".to_string()]);
        assert_eq!(keys, vec!["ASIA:40002", "CN:10001", "NA:60004", "default"]);
    }
}
