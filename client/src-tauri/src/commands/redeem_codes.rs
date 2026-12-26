//! Sync and list currently available CN and Global redeem codes for the task options UI.
use super::data_update::resolve_data_file;
use chrono::{FixedOffset, NaiveDate, NaiveDateTime, TimeZone, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;
use std::time::Duration;

const BILIWIKI_REDEEM_URL: &str = "https://wiki.biligame.com/wxnn/api.php?action=parse&page=%E5%85%91%E6%8D%A2%E7%A0%81%E5%90%88%E9%9B%86&prop=wikitext&format=json";
const QQBOT_REDEEM_URL: &str = "https://qqbot.maanikki.cn/v1/redeem-codes";
const CRIMSONWITCH_REDEEM_URL: &str = "https://www.crimsonwitch.com/codes/Infinity_Nikki";
const BROWSER_USER_AGENT: &str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SyncedRedeemCode {
    pub code: String,
    pub reward: String,
    pub expires_at: Option<String>,
    pub source: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SyncedRedeemCodesResponse {
    pub codes: Vec<SyncedRedeemCode>,
    pub synced_at: String,
    pub online: bool,
    pub server: String,
    pub warnings: Vec<String>,
}

fn normalize_server(server: Option<&str>) -> &'static str {
    match server.unwrap_or("").trim().to_ascii_lowercase().as_str() {
        "global" | "国际服" | "intl" | "overseas" => "global",
        _ => "cn",
    }
}

fn next_f_push_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"self\.__next_f\.push\(\[1,("(?:\\.|[^"\\])*")\]\)"#).unwrap())
}

fn tz_cn() -> FixedOffset {
    FixedOffset::east_opt(8 * 3600).expect("valid +08:00 offset")
}

fn subobject_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\{\{#subobject:[^|}]*\|([^}]+)\}\}").unwrap())
}

fn expiry_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?:[T\s/-]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?(.*)$",
        )
        .unwrap()
    })
}

/// Parse expiry text or unix timestamp into `(unix_seconds, display_date_str)` in UTC+8.
fn parse_expiry_value(val: &Value) -> Option<(i64, String)> {
    let tz = tz_cn();
    if let Some(num) = val.as_f64() {
        let secs = num as i64;
        if let Some(dt) = chrono::DateTime::from_timestamp(secs, 0) {
            let local = dt.with_timezone(&tz);
            return Some((secs, local.format("%Y-%m-%d").to_string()));
        }
        return None;
    }
    let raw = val.as_str()?.trim();
    if raw.is_empty() {
        return None;
    }
    if let Ok(dt) = chrono::DateTime::parse_from_rfc3339(raw) {
        let local = dt.with_timezone(&tz);
        return Some((dt.timestamp(), local.format("%Y-%m-%d").to_string()));
    }
    if let Some(caps) = expiry_re().captures(raw) {
        let y: i32 = caps.get(1)?.as_str().parse().ok()?;
        let mo: u32 = caps.get(2)?.as_str().parse().ok()?;
        let d: u32 = caps.get(3)?.as_str().parse().ok()?;
        let date = NaiveDate::from_ymd_opt(y, mo, d)?;
        let (hh, mm, ss) = if let Some(hm) = caps.get(4) {
            let h: u32 = hm.as_str().parse().ok()?;
            let m: u32 = caps.get(5)?.as_str().parse().ok()?;
            let s: u32 = caps
                .get(6)
                .and_then(|v| v.as_str().parse().ok())
                .unwrap_or(0);
            (h, m, s)
        } else {
            (23, 59, 59)
        };
        let naive: NaiveDateTime = date.and_hms_opt(hh, mm, ss)?;
        let dt = tz.from_local_datetime(&naive).single()?;
        return Some((dt.timestamp(), format!("{:04}-{:02}-{:02}", y, mo, d)));
    }
    None
}

async fn fetch_biliwiki(
    client: &reqwest::Client,
    now_ts: i64,
) -> Result<(Vec<SyncedRedeemCode>, HashSet<String>), String> {
    let resp = client
        .get(BILIWIKI_REDEEM_URL)
        .send()
        .await
        .map_err(|e| format!("百科源请求失败：{}", e))?;
    if !resp.status().is_success() {
        return Err(format!("百科源返回状态 {}", resp.status().as_u16()));
    }
    let root: Value = resp
        .json()
        .await
        .map_err(|e| format!("百科源解析失败：{}", e))?;
    let wikitext = root
        .pointer("/parse/wikitext/*")
        .and_then(Value::as_str)
        .unwrap_or("");

    let mut active: Vec<SyncedRedeemCode> = Vec::new();
    let mut expired: HashSet<String> = HashSet::new();

    for caps in subobject_re().captures_iter(wikitext) {
        let body = caps.get(1).map(|m| m.as_str()).unwrap_or("");
        let mut fields: HashMap<&str, &str> = HashMap::new();
        for part in body.split('|') {
            if let Some((k, v)) = part.split_once('=') {
                fields.insert(k.trim(), v.trim());
            }
        }
        if fields.get("平台").copied() != Some("国服") {
            continue;
        }
        let code = fields.get("兑换码").copied().unwrap_or("").trim();
        if code.is_empty() || code.chars().any(char::is_whitespace) {
            continue;
        }
        let reward = fields
            .get("奖励")
            .or_else(|| fields.get("内容"))
            .copied()
            .unwrap_or("")
            .trim()
            .to_string();
        let exp_raw = fields.get("期限").copied().unwrap_or("");
        let parsed_exp = parse_expiry_value(&Value::String(exp_raw.to_string()));
        if let Some((exp_ts, disp)) = parsed_exp {
            if exp_ts <= now_ts {
                expired.insert(code.to_lowercase());
            } else {
                active.push(SyncedRedeemCode {
                    code: code.to_string(),
                    reward,
                    expires_at: Some(disp),
                    source: "百科".to_string(),
                });
            }
        } else {
            active.push(SyncedRedeemCode {
                code: code.to_string(),
                reward,
                expires_at: None,
                source: "百科".to_string(),
            });
        }
    }
    Ok((active, expired))
}

async fn fetch_qqbot(
    client: &reqwest::Client,
    now_ts: i64,
) -> Result<(Vec<SyncedRedeemCode>, HashSet<String>), String> {
    let resp = client
        .get(QQBOT_REDEEM_URL)
        .send()
        .await
        .map_err(|e| format!("实时源请求失败：{}", e))?;
    if !resp.status().is_success() {
        return Err(format!("实时源返回状态 {}", resp.status().as_u16()));
    }
    let root: Value = resp
        .json()
        .await
        .map_err(|e| format!("实时源解析失败：{}", e))?;
    let mut active: Vec<SyncedRedeemCode> = Vec::new();
    let mut expired: HashSet<String> = HashSet::new();

    if let Some(arr) = root.get("codes").and_then(Value::as_array) {
        for item in arr {
            let Some(obj) = item.as_object() else {
                continue;
            };
            let code = obj.get("code").and_then(Value::as_str).unwrap_or("").trim();
            if code.is_empty() || code.chars().any(char::is_whitespace) {
                continue;
            }
            let reward = obj
                .get("reward")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            let parsed_exp = obj.get("expires_at").and_then(parse_expiry_value);
            if let Some((exp_ts, disp)) = parsed_exp {
                if exp_ts <= now_ts {
                    expired.insert(code.to_lowercase());
                    continue;
                }
                active.push(SyncedRedeemCode {
                    code: code.to_string(),
                    reward,
                    expires_at: Some(disp),
                    source: "实时".to_string(),
                });
            } else {
                if let Some(pub_ts) = obj.get("published_at").and_then(Value::as_f64) {
                    if pub_ts > 0.0 && (now_ts as f64 - pub_ts) > 30.0 * 86400.0 {
                        continue;
                    }
                }
                active.push(SyncedRedeemCode {
                    code: code.to_string(),
                    reward,
                    expires_at: None,
                    source: "实时".to_string(),
                });
            }
        }
    }
    Ok((active, expired))
}

fn translate_global_item_name(raw: &str) -> &str {
    match raw.trim().to_ascii_lowercase().as_str() {
        "diamond" | "diamonds" => "钻石",
        "bling" | "blings" => "噗灵",
        "shiny bubbles" | "shiny bubble" => "闪亮泡泡",
        "threads of purity" | "thread of purity" => "纯真丝线",
        "energy crystal" | "energy crystals" => "能量结晶",
        "revelation crystal" | "revelation crystals" => "启示水晶",
        "resonite crystal" | "resonite crystals" => "共鸣水晶",
        "flavorful moments" => "浓情食光",
        _ => raw.trim(),
    }
}

fn format_crimsonwitch_rewards(val: Option<&Value>) -> String {
    let Some(arr) = val.and_then(Value::as_array) else {
        return String::new();
    };
    let mut parts: Vec<String> = Vec::new();
    for entry in arr {
        let Some(obj) = entry.as_object() else {
            continue;
        };
        let item = obj.get("item").and_then(Value::as_str).unwrap_or("").trim();
        if item.is_empty() {
            continue;
        }
        let label = translate_global_item_name(item);
        if let Some(qty) = obj.get("qty").and_then(Value::as_i64) {
            if qty > 0 {
                parts.push(format!("{}*{}", label, qty));
                continue;
            }
        }
        parts.push(label.to_string());
    }
    parts.join("+")
}

fn is_cn_only_region_lock(val: Option<&Value>) -> bool {
    let Some(arr) = val.and_then(Value::as_array) else {
        return false;
    };
    let cleaned: Vec<String> = arr
        .iter()
        .filter_map(Value::as_str)
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .collect();
    !cleaned.is_empty()
        && cleaned
            .iter()
            .all(|r| matches!(r.as_str(), "cn" | "china" | "zh-cn" | "mainland"))
}

fn extract_crimsonwitch_codes(html: &str) -> Result<Vec<Value>, String> {
    let mut decoded = String::new();
    for caps in next_f_push_re().captures_iter(html) {
        if let Some(lit) = caps.get(1) {
            if let Ok(chunk) = serde_json::from_str::<String>(lit.as_str()) {
                decoded.push_str(&chunk);
            }
        }
    }
    let marker = r#""initialCodes":["#;
    let Some(idx) = decoded.find(marker) else {
        return Err("国际服源页面未包含兑换码数据块".to_string());
    };
    let arr_slice = &decoded[idx + marker.len() - 1..];
    let Some(Ok(Value::Array(items))) = serde_json::Deserializer::from_str(arr_slice)
        .into_iter::<Value>()
        .next()
    else {
        return Err("国际服源兑换码数据解析失败".to_string());
    };
    Ok(items)
}

async fn fetch_crimsonwitch(
    client: &reqwest::Client,
    now_ts: i64,
) -> Result<(Vec<SyncedRedeemCode>, HashSet<String>), String> {
    let resp = client
        .get(CRIMSONWITCH_REDEEM_URL)
        .header(reqwest::header::USER_AGENT, BROWSER_USER_AGENT)
        .header(reqwest::header::ACCEPT, "text/html,application/xhtml+xml")
        .send()
        .await
        .map_err(|e| format!("国际服源请求失败：{}", e))?;
    if !resp.status().is_success() {
        return Err(format!("国际服源返回状态 {}", resp.status().as_u16()));
    }
    let html = resp
        .text()
        .await
        .map_err(|e| format!("国际服源读取失败：{}", e))?;
    let items = extract_crimsonwitch_codes(&html)?;

    let mut active: Vec<SyncedRedeemCode> = Vec::new();
    let mut expired: HashSet<String> = HashSet::new();

    for item in items {
        let Some(obj) = item.as_object() else {
            continue;
        };
        if is_cn_only_region_lock(obj.get("region_locked")) {
            continue;
        }
        let mut codes_in_item: Vec<String> = Vec::new();
        let primary = obj.get("code").and_then(Value::as_str).unwrap_or("").trim();
        if !primary.is_empty() && !primary.chars().any(char::is_whitespace) {
            codes_in_item.push(primary.to_string());
        }
        if let Some(variants) = obj.get("code_variants").and_then(Value::as_array) {
            for var in variants {
                let v = var.as_str().unwrap_or("").trim();
                if !v.is_empty() && !v.chars().any(char::is_whitespace) {
                    codes_in_item.push(v.to_string());
                }
            }
        }
        if codes_in_item.is_empty() {
            continue;
        }
        if let Some((start_ts, _)) = obj.get("start_date").and_then(parse_expiry_value) {
            if start_ts > now_ts {
                continue;
            }
        }
        let reward = format_crimsonwitch_rewards(obj.get("rewards"));
        let parsed_exp = obj.get("expires").and_then(parse_expiry_value);
        if let Some((exp_ts, disp)) = parsed_exp {
            if exp_ts <= now_ts {
                for code in codes_in_item {
                    expired.insert(code.to_lowercase());
                }
            } else {
                for code in codes_in_item {
                    active.push(SyncedRedeemCode {
                        code,
                        reward: reward.clone(),
                        expires_at: Some(disp.clone()),
                        source: "CrimsonWitch".to_string(),
                    });
                }
            }
        } else {
            for code in codes_in_item {
                active.push(SyncedRedeemCode {
                    code,
                    reward: reward.clone(),
                    expires_at: None,
                    source: "CrimsonWitch".to_string(),
                });
            }
        }
    }
    Ok((active, expired))
}

fn load_local_catalog(now_ts: i64, server: &str) -> (Vec<SyncedRedeemCode>, HashSet<String>) {
    let mut active: Vec<SyncedRedeemCode> = Vec::new();
    let mut expired: HashSet<String> = HashSet::new();
    let Ok(path) = resolve_data_file("resource/data/redeem_codes.json") else {
        return (active, expired);
    };
    let Ok(raw) = std::fs::read_to_string(&path) else {
        return (active, expired);
    };
    let cleaned = raw.trim_start_matches('\u{feff}');
    let Ok(root) = serde_json::from_str::<Value>(cleaned) else {
        return (active, expired);
    };
    let field = if server == "global" {
        "global_codes"
    } else {
        "codes"
    };
    if let Some(arr) = root.get(field).and_then(Value::as_array) {
        for item in arr {
            let Some(obj) = item.as_object() else {
                continue;
            };
            let code = obj.get("code").and_then(Value::as_str).unwrap_or("").trim();
            if code.is_empty() || code.chars().any(char::is_whitespace) {
                continue;
            }
            let reward = obj
                .get("reward")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            let parsed_exp = obj.get("expires_at").and_then(parse_expiry_value);
            if let Some((exp_ts, disp)) = parsed_exp {
                if exp_ts <= now_ts {
                    expired.insert(code.to_lowercase());
                    continue;
                }
                active.push(SyncedRedeemCode {
                    code: code.to_string(),
                    reward,
                    expires_at: Some(disp),
                    source: "内置".to_string(),
                });
            } else {
                active.push(SyncedRedeemCode {
                    code: code.to_string(),
                    reward,
                    expires_at: None,
                    source: "内置".to_string(),
                });
            }
        }
    }
    (active, expired)
}

#[tauri::command]
pub async fn get_synced_redeem_codes(
    online: bool,
    server: Option<String>,
) -> Result<SyncedRedeemCodesResponse, String> {
    let server_key = normalize_server(server.as_deref());
    let now = Utc::now();
    let now_ts = now.timestamp();
    let mut warnings: Vec<String> = Vec::new();
    let mut known_expired: HashSet<String> = HashSet::new();
    let mut raw_list: Vec<SyncedRedeemCode> = Vec::new();

    if online {
        let timeout_secs = if server_key == "global" { 8 } else { 5 };
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(timeout_secs))
            .user_agent("MaaNikki/1.0")
            .build()
            .map_err(|e| format!("初始化网络请求失败：{}", e))?;

        if server_key == "global" {
            match fetch_crimsonwitch(&client, now_ts).await {
                Ok((active, exp)) => {
                    known_expired.extend(exp);
                    raw_list.extend(active);
                }
                Err(err) => warnings.push(err),
            }
        } else {
            let (wiki_res, qqbot_res) = tokio::join!(
                fetch_biliwiki(&client, now_ts),
                fetch_qqbot(&client, now_ts),
            );

            match wiki_res {
                Ok((active, exp)) => {
                    known_expired.extend(exp);
                    raw_list.extend(active);
                }
                Err(err) => warnings.push(err),
            }
            match qqbot_res {
                Ok((active, exp)) => {
                    known_expired.extend(exp);
                    raw_list.extend(active);
                }
                Err(err) => warnings.push(err),
            }
        }
    }

    let server_owned = server_key.to_string();
    let (local_active, local_exp) =
        tauri::async_runtime::spawn_blocking(move || load_local_catalog(now_ts, &server_owned))
            .await
            .map_err(|e| e.to_string())?;
    known_expired.extend(local_exp);
    raw_list.extend(local_active);

    let mut merged: Vec<SyncedRedeemCode> = Vec::new();
    let mut index_by_key: HashMap<String, usize> = HashMap::new();
    for item in raw_list {
        let key = item.code.to_lowercase();
        if known_expired.contains(&key) {
            continue;
        }
        if let Some(&idx) = index_by_key.get(&key) {
            if merged[idx].reward.is_empty() && !item.reward.is_empty() {
                merged[idx].reward = item.reward;
            }
            if merged[idx].expires_at.is_none() && item.expires_at.is_some() {
                merged[idx].expires_at = item.expires_at;
            }
        } else {
            index_by_key.insert(key, merged.len());
            merged.push(item);
        }
    }

    Ok(SyncedRedeemCodesResponse {
        codes: merged,
        synced_at: now.with_timezone(&tz_cn()).format("%H:%M:%S").to_string(),
        online,
        server: server_key.to_string(),
        warnings,
    })
}
