//! Pear-Pal notebook snapshot fetching, Eureka catalog parsing, and HTTP response decoding.
use super::super::{
    account_state, data_update,
    pearpal::{self, PearpalServer},
    utils,
};
use chrono::Utc;
use futures_util::StreamExt;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use tauri::Emitter;

const RESPONSE_LIMIT: usize = 8 * 1024 * 1024;

#[derive(Clone, Deserialize, Serialize, PartialEq, Eq)]
pub(super) struct NotebookPull {
    pub(super) card_pool_id: String,
    pub(super) pool_cnt: u64,
    pub(super) result: String,
    pub(super) rarity: u8,
    pub(super) times_from_last_five_stars: u64,
    pub(super) times_from_last_four_stars: u64,
}

#[derive(Clone, Deserialize, Serialize, Default)]
pub(super) struct Notebook {
    pub(super) pulls: BTreeMap<String, BTreeMap<u64, NotebookPull>>,
    pub(super) updated_at: Option<i64>,
}

#[derive(Debug)]
pub(super) struct SyncError {
    pub(super) message: String,
    pub(super) auth: bool,
    pub(super) pearpal_generation: Option<u64>,
}

impl SyncError {
    pub(super) fn with_generation(mut self, generation: u64) -> Self {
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

pub(super) fn failure(message: &str) -> SyncError {
    message.to_string().into()
}

pub(super) fn auth_error() -> SyncError {
    SyncError {
        message: "美鸭梨登录已过期，请重新登录。".into(),
        auth: true,
        pearpal_generation: None,
    }
}

pub(super) fn require_success(response: &Value, operation: &str) -> Result<(), SyncError> {
    let code = response["code"]
        .as_i64()
        .ok_or_else(|| failure("共鸣记录接口格式发生变化。"))?;
    if code == 0 {
        return Ok(());
    }
    if pearpal::is_auth_failure(response) {
        return Err(auth_error());
    }
    Err(failure(&format!(
        "{operation}失败（代码 {code}），稍后重试。"
    )))
}

// Do not propagate reqwest errors: verify URLs contain authentication query parameters.
pub(super) async fn response_json(request: reqwest::RequestBuilder) -> Result<Value, SyncError> {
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
    let Ok(path) = data_update::resolve_data_file("resource/data/blessing_catalog.json") else {
        return rarities;
    };
    let Ok(Some(catalog)) = utils::read_json(&path) else {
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

pub(super) async fn save_pearpal_notebook_observations(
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

    let (region, uid) = account_state::parse_account_key(account_key).unwrap_or(("CN", ""));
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
    account_state::update_role(account_key, |role| {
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

pub(super) async fn fetch_notebook_response(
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

pub(super) fn parse_notebook_pulls(response: &Value) -> Result<Vec<NotebookPull>, SyncError> {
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

pub(super) async fn fetch_notebook(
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

pub(super) fn merge_notebook(
    previous: &mut Notebook,
    fetched: Vec<NotebookPull>,
) -> Result<usize, SyncError> {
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
