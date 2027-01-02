//! 托管更新公开 CLI 契约叶子模块（--check-update / --apply-update，schema_version: 1）。

use serde::{Deserialize, Serialize};
use serde_json::Value;

use super::RunOutcome;

// ============================================================================
// 托管更新公开 CLI 契约（--check-update / --apply-update，schema_version: 1）
// ============================================================================

/// 更新来源选项。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UpdateSource {
    Auto,
    Github,
    Mirrorchyan,
}

impl UpdateSource {
    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "auto" => Ok(Self::Auto),
            "github" => Ok(Self::Github),
            "mirrorchyan" => Ok(Self::Mirrorchyan),
            other => Err(format!(
                "不支持的更新来源: {other}（支持 auto / github / mirrorchyan）"
            )),
        }
    }

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Auto => "auto",
            Self::Github => "github",
            Self::Mirrorchyan => "mirrorchyan",
        }
    }
}

/// 更新频道选项。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UpdateChannel {
    Stable,
    Beta,
}

impl UpdateChannel {
    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "stable" => Ok(Self::Stable),
            "beta" => Ok(Self::Beta),
            other => Err(format!(
                "不支持的更新频道: {other}（支持 stable / beta）"
            )),
        }
    }

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Stable => "stable",
            Self::Beta => "beta",
        }
    }
}

/// `--check-update` 结果状态。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UpdateCheckStatus {
    UpToDate,
    UpdateAvailable,
}

/// `--apply-update` 结果状态。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UpdateApplyStatus {
    UpToDate,
    Updated,
    Failed,
}

/// 完整更新包回退元数据（用于增量补丁失败时自动切换全量包）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UpdatePackageAsset {
    pub name: String,
    pub size: u64,
    pub sha256: Option<String>,
    pub download_url: String,
}

/// `--check-update` 公开 JSON 输出（`schema_version: 1`，不含任何凭据）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UpdateCheckResult {
    pub schema_version: u32,
    pub status: UpdateCheckStatus,
    pub current_version: String,
    pub latest_version: String,
    pub has_update: bool,
    pub source: Option<String>,
    pub channel: String,
    pub update_type: Option<String>,
    pub asset_name: Option<String>,
    pub asset_size: Option<u64>,
    pub sha256: Option<String>,
    pub download_url: Option<String>,
    pub release_note: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error_code: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error_message: Option<String>,
    #[serde(skip)]
    pub full_package: Option<UpdatePackageAsset>,
}

/// `--apply-update` 公开 JSON 输出（`schema_version: 1`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UpdateApplyResult {
    pub schema_version: u32,
    pub status: UpdateApplyStatus,
    pub current_version: String,
    pub previous_version: String,
    pub target_version: Option<String>,
    pub source: Option<String>,
    pub channel: String,
    pub update_type: Option<String>,
    pub restart_required: bool,
    pub message: String,
}

impl UpdateApplyResult {
    pub const fn exit_code(&self) -> i32 {
        match self.status {
            UpdateApplyStatus::UpToDate => RunOutcome::Succeeded.exit_code(),
            UpdateApplyStatus::Updated => {
                if self.restart_required {
                    RunOutcome::RestartRequired.exit_code()
                } else {
                    RunOutcome::Succeeded.exit_code()
                }
            }
            UpdateApplyStatus::Failed => RunOutcome::Failed.exit_code(),
        }
    }
}

/// 去除前导 `v` / `V`。
pub fn normalize_version_tag(version: &str) -> &str {
    let trimmed = version.trim();
    trimmed
        .strip_prefix('v')
        .or_else(|| trimmed.strip_prefix('V'))
        .unwrap_or(trimmed)
}

/// 判断是否为合法 semver 版本号。
pub fn is_valid_update_version(version: &str) -> bool {
    semver::Version::parse(normalize_version_tag(version)).is_ok()
}

/// 判断是否为预发布版本。
pub fn is_prerelease_version(version: &str) -> bool {
    semver::Version::parse(normalize_version_tag(version))
        .is_ok_and(|parsed| !parsed.pre.is_empty())
}

/// 与 `client/src/utils/version.ts::isDebugVersion` 一致的非正式版本判断。
pub fn is_debug_version(version: &str) -> bool {
    if version == "DEBUG_VERSION" {
        return true;
    }
    let Ok(parsed) = semver::Version::parse(normalize_version_tag(version)) else {
        return false;
    };
    if parsed.pre.is_empty() {
        return false;
    }
    let pre = parsed.pre.as_str();
    let updateable = pre
        .split('.')
        .any(|tag| matches!(tag, "beta" | "rc"));
    !updateable
}

/// 语义化版本比较（与 `version.ts::compareVersions` 口径一致）。
pub fn compare_versions(v1: &str, v2: &str) -> std::cmp::Ordering {
    let n1 = normalize_version_tag(v1);
    let n2 = normalize_version_tag(v2);
    match (semver::Version::parse(n1), semver::Version::parse(n2)) {
        (Ok(a), Ok(b)) => a.cmp(&b),
        _ => n1.cmp(n2),
    }
}

fn valid_sha256_hex(raw: Option<&str>) -> Option<String> {
    let cleaned = raw?.trim();
    let stripped = cleaned
        .strip_prefix("sha256:")
        .or_else(|| cleaned.strip_prefix("SHA256:"))
        .unwrap_or(cleaned);
    if stripped.len() == 64 && stripped.bytes().all(|b| b.is_ascii_hexdigit()) {
        Some(stripped.to_ascii_lowercase())
    } else {
        None
    }
}

fn is_https_without_userinfo(url: &str) -> bool {
    let Some(rest) = url.strip_prefix("https://") else {
        return false;
    };
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    !authority.is_empty() && !authority.contains('@')
}

/// 构造不含日志污染的 MirrorChyan 检查 URL（注意：含 CDK 时严禁写入日志）。
pub fn build_mirrorchyan_check_url(
    base_url: &str,
    resource_id: &str,
    current_version: &str,
    channel: UpdateChannel,
    os_name: &str,
    arch_name: &str,
    cdk: Option<&str>,
) -> String {
    let version_tag = format!("v{}", normalize_version_tag(current_version));
    let mut url = format!(
        "{}/{}/latest?current_version={}&user_agent=MaaNikki&channel={}&os={}&arch={}",
        base_url.trim_end_matches('/'),
        urlencoding::encode(resource_id),
        urlencoding::encode(&version_tag),
        channel.as_str(),
        urlencoding::encode(os_name),
        urlencoding::encode(arch_name),
    );
    if let Some(secret) = cdk.map(str::trim).filter(|s| !s.is_empty()) {
        url.push_str("&cdk=");
        url.push_str(&urlencoding::encode(secret));
    }
    url
}

/// 严格解析 MirrorChyan 检查响应，校验 HTTPS 与 64 位 SHA-256，不泄露请求 URL 或 CDK。
pub fn parse_mirrorchyan_response(
    payload: &Value,
    current_version: &str,
    channel: UpdateChannel,
) -> Result<UpdateCheckResult, String> {
    let code = payload
        .get("code")
        .and_then(Value::as_i64)
        .ok_or_else(|| "MirrorChyan 响应缺少有效 code 字段".to_string())?;
    let msg = payload
        .get("msg")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();

    let data = payload.get("data").and_then(Value::as_object);
    if code != 0 {
        let version_name = data
            .and_then(|d| d.get("version_name"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let has_update = !version_name.is_empty()
            && compare_versions(version_name, current_version).is_gt();
        return Ok(UpdateCheckResult {
            schema_version: 1,
            status: if has_update {
                UpdateCheckStatus::UpdateAvailable
            } else {
                UpdateCheckStatus::UpToDate
            },
            current_version: current_version.to_string(),
            latest_version: if version_name.is_empty() {
                current_version.to_string()
            } else {
                version_name.to_string()
            },
            has_update,
            source: has_update.then(|| "mirrorchyan".to_string()),
            channel: channel.as_str().to_string(),
            update_type: data
                .and_then(|d| d.get("update_type"))
                .and_then(Value::as_str)
                .map(str::to_string),
            asset_name: None,
            asset_size: data.and_then(|d| d.get("filesize")).and_then(Value::as_u64),
            sha256: None,
            download_url: None,
            release_note: data
                .and_then(|d| d.get("release_note"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
            error_code: Some(code),
            error_message: Some(msg),
            full_package: None,
        });
    }

    let data = data.ok_or_else(|| "MirrorChyan 响应缺少 data 对象".to_string())?;
    let version_name = data
        .get("version_name")
        .and_then(Value::as_str)
        .filter(|v| !v.trim().is_empty())
        .ok_or_else(|| "MirrorChyan 响应缺少 version_name".to_string())?;
    let has_update = compare_versions(version_name, current_version).is_gt();
    let raw_url = data.get("url").and_then(Value::as_str);
    let sha256 = valid_sha256_hex(data.get("sha256").and_then(Value::as_str));
    let usable_url = raw_url
        .filter(|url| is_https_without_userinfo(url) && sha256.is_some())
        .map(str::to_string);
    let asset_name = usable_url.as_deref().and_then(|url| {
        url.split(['?', '#'])
            .next()
            .and_then(|path| path.rsplit('/').next())
            .filter(|name| name.contains('.'))
            .map(str::to_string)
    });

    Ok(UpdateCheckResult {
        schema_version: 1,
        status: if has_update {
            UpdateCheckStatus::UpdateAvailable
        } else {
            UpdateCheckStatus::UpToDate
        },
        current_version: current_version.to_string(),
        latest_version: if has_update {
            version_name.to_string()
        } else {
            current_version.to_string()
        },
        has_update,
        source: usable_url.as_ref().map(|_| "mirrorchyan".to_string()),
        channel: data
            .get("channel")
            .and_then(Value::as_str)
            .unwrap_or(channel.as_str())
            .to_string(),
        update_type: data
            .get("update_type")
            .and_then(Value::as_str)
            .map(str::to_string),
        asset_name,
        asset_size: data.get("filesize").and_then(Value::as_u64),
        sha256: usable_url.as_ref().and(sha256),
        download_url: if has_update { usable_url } else { None },
        release_note: data
            .get("release_note")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        error_code: None,
        error_message: None,
        full_package: None,
    })
}

/// 纯数据描述单个 GitHub Release 资产（供无头更新契约筛选）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ReleaseAssetCandidate {
    pub name: String,
    pub download_url: String,
    pub size: u64,
    pub sha256: Option<String>,
}

/// 纯数据描述单个 GitHub Release。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ReleaseCandidate {
    pub tag_name: String,
    pub body: String,
    pub prerelease: bool,
    pub draft: bool,
    pub assets: Vec<ReleaseAssetCandidate>,
}

fn os_aliases(os_name: &str) -> &'static [&'static str] {
    match os_name {
        "windows" => &["win", "windows", "win32", "win64"],
        "macos" | "darwin" => &["macos", "mac", "darwin", "osx"],
        "linux" => &["linux"],
        _ => &[],
    }
}

fn arch_aliases(arch_name: &str) -> &'static [&'static str] {
    match arch_name {
        "x86_64" | "x64" | "amd64" => &["x86_64", "x64", "amd64", "x86-64"],
        "aarch64" | "arm64" => &["aarch64", "arm64"],
        _ => &[],
    }
}

fn pick_release_asset<'a>(
    assets: &'a [ReleaseAssetCandidate],
    os_name: &str,
    arch_name: &str,
) -> Option<&'a ReleaseAssetCandidate> {
    let os_list = os_aliases(os_name);
    let arch_list = arch_aliases(arch_name);
    let candidates: Vec<&ReleaseAssetCandidate> = assets
        .iter()
        .filter(|asset| {
            let lower = asset.name.to_ascii_lowercase();
            let valid_ext = lower.ends_with(".zip")
                || lower.ends_with(".tar.gz")
                || lower.ends_with(".dmg")
                || lower.ends_with(".exe");
            let excluded = lower.contains("source")
                || lower.contains("symbols")
                || lower.contains("pdb")
                || lower.ends_with(".patch.zip");
            valid_ext
                && !excluded
                && os_list.iter().any(|alias| lower.contains(alias))
                && arch_list.iter().any(|alias| lower.contains(alias))
        })
        .collect();
    if candidates.is_empty() {
        return None;
    }
    if candidates.len() == 1 {
        return Some(candidates[0]);
    }
    candidates
        .iter()
        .copied()
        .find(|asset| asset.name.to_ascii_lowercase().contains("-mxu"))
        .or_else(|| candidates.into_iter().max_by_key(|asset| asset.size))
}

/// 与 `updateService.ts::checkGitHubUpdate` 一致的纯资产筛选逻辑（支持增量补丁优先）。
pub fn select_github_release_update(
    releases: &[ReleaseCandidate],
    current_version: &str,
    channel: UpdateChannel,
    os_name: &str,
    arch_name: &str,
    target_version: Option<&str>,
) -> Option<UpdateCheckResult> {
    let mut candidates: Vec<&ReleaseCandidate> = releases
        .iter()
        .filter(|release| {
            !release.draft
                && is_valid_update_version(&release.tag_name)
                && !is_debug_version(&release.tag_name)
                && match target_version {
                    Some(target) => compare_versions(&release.tag_name, target).is_eq(),
                    None => {
                        channel != UpdateChannel::Stable
                            || !is_prerelease_version(&release.tag_name)
                    }
                }
        })
        .collect();
    candidates.sort_by(|a, b| compare_versions(&b.tag_name, &a.tag_name));

    let base_version = normalize_version_tag(current_version);
    for release in candidates {
        let Some(full_asset) = pick_release_asset(&release.assets, os_name, arch_name) else {
            continue;
        };
        if !is_https_without_userinfo(&full_asset.download_url) {
            continue;
        }
        let has_update = compare_versions(&release.tag_name, current_version).is_gt();
        let version = normalize_version_tag(&release.tag_name);
        let patch_name = format!("MaaNikki-v{version}-from-v{base_version}.patch.zip");
        let full_name = format!("MaaNikki-v{version}-win-x86_64.zip");
        let patch_asset = if has_update && full_asset.name == full_name {
            release.assets.iter().find(|item| {
                item.name == patch_name
                    && item.size > 0
                    && item.size < full_asset.size
                    && is_https_without_userinfo(&item.download_url)
            })
        } else {
            None
        };
        let selected = patch_asset.unwrap_or(full_asset);
        let full_package = patch_asset.map(|_| UpdatePackageAsset {
            name: full_asset.name.clone(),
            size: full_asset.size,
            sha256: valid_sha256_hex(full_asset.sha256.as_deref()),
            download_url: full_asset.download_url.clone(),
        });

        return Some(UpdateCheckResult {
            schema_version: 1,
            status: if has_update {
                UpdateCheckStatus::UpdateAvailable
            } else {
                UpdateCheckStatus::UpToDate
            },
            current_version: current_version.to_string(),
            latest_version: if has_update {
                release.tag_name.clone()
            } else {
                current_version.to_string()
            },
            has_update,
            source: Some("github".to_string()),
            channel: if release.prerelease { "beta" } else { "stable" }.to_string(),
            update_type: Some(if patch_asset.is_some() {
                "incremental"
            } else {
                "full"
            }
            .to_string()),
            asset_name: Some(selected.name.clone()),
            asset_size: Some(selected.size),
            sha256: valid_sha256_hex(selected.sha256.as_deref()),
            download_url: has_update.then(|| selected.download_url.clone()),
            release_note: release.body.clone(),
            error_code: None,
            error_message: None,
            full_package,
        });
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn update_contract_parses_mirrorchyan_and_selects_github_patch() {
        let valid_hash = "a".repeat(64);
        let url = build_mirrorchyan_check_url(
            "https://mirrorchyan.com/api/resources",
            "MaaNikki",
            "0.10.2",
            UpdateChannel::Stable,
            "windows",
            "amd64",
            Some("my-secret-cdk"),
        );
        assert!(url.contains("current_version=v0.10.2"));
        assert!(url.contains("cdk=my-secret-cdk"));

        let ok_resp = json!({
            "code": 0,
            "msg": "ok",
            "data": {
                "version_name": "v0.10.3",
                "url": "https://mirrorchyan.com/dl/MaaNikki-v0.10.3-win-x86_64.zip",
                "sha256": format!("sha256:{valid_hash}"),
                "update_type": "incremental",
                "filesize": 1234,
                "release_note": "notes"
            }
        });
        let parsed = parse_mirrorchyan_response(&ok_resp, "0.10.2", UpdateChannel::Stable).unwrap();
        assert!(parsed.has_update);
        assert_eq!(parsed.status, UpdateCheckStatus::UpdateAvailable);
        assert_eq!(parsed.sha256.as_deref(), Some(valid_hash.as_str()));
        assert_eq!(parsed.source.as_deref(), Some("mirrorchyan"));

        let bad_resp = json!({
            "code": 0,
            "msg": "ok",
            "data": {
                "version_name": "v0.10.3",
                "url": "http://mirrorchyan.com/insecure.zip",
                "sha256": "bad"
            }
        });
        let fallback = parse_mirrorchyan_response(&bad_resp, "0.10.2", UpdateChannel::Stable).unwrap();
        assert!(fallback.has_update);
        assert!(fallback.download_url.is_none());
        assert!(fallback.sha256.is_none());

        let releases = vec![
            ReleaseCandidate {
                tag_name: "v0.10.4-beta.1".to_string(),
                body: "beta".to_string(),
                prerelease: true,
                draft: false,
                assets: vec![ReleaseAssetCandidate {
                    name: "MaaNikki-v0.10.4-beta.1-win-x86_64.zip".to_string(),
                    download_url: "https://github.com/architect9331/MaaNikki/releases/download/v0.10.4-beta.1/MaaNikki-v0.10.4-beta.1-win-x86_64.zip".to_string(),
                    size: 1000,
                    sha256: Some(format!("sha256:{valid_hash}")),
                }],
            },
            ReleaseCandidate {
                tag_name: "v0.10.3".to_string(),
                body: "stable".to_string(),
                prerelease: false,
                draft: false,
                assets: vec![
                    ReleaseAssetCandidate {
                        name: "MaaNikki-v0.10.3-win-x86_64.zip".to_string(),
                        download_url: "https://github.com/architect9331/MaaNikki/releases/download/v0.10.3/MaaNikki-v0.10.3-win-x86_64.zip".to_string(),
                        size: 5000,
                        sha256: Some(format!("sha256:{valid_hash}")),
                    },
                    ReleaseAssetCandidate {
                        name: "MaaNikki-v0.10.3-from-v0.10.2.patch.zip".to_string(),
                        download_url: "https://github.com/architect9331/MaaNikki/releases/download/v0.10.3/MaaNikki-v0.10.3-from-v0.10.2.patch.zip".to_string(),
                        size: 500,
                        sha256: Some(format!("sha256:{valid_hash}")),
                    },
                ],
            },
        ];
        let stable = select_github_release_update(
            &releases,
            "0.10.2",
            UpdateChannel::Stable,
            "windows",
            "amd64",
            None,
        )
        .unwrap();
        assert_eq!(stable.latest_version, "v0.10.3");
        assert_eq!(stable.update_type.as_deref(), Some("incremental"));
        assert!(stable.full_package.is_some());

        let beta = select_github_release_update(
            &releases,
            "0.10.2",
            UpdateChannel::Beta,
            "windows",
            "amd64",
            None,
        )
        .unwrap();
        assert_eq!(beta.latest_version, "v0.10.4-beta.1");
        assert_eq!(beta.update_type.as_deref(), Some("full"));

        let apply_ok = UpdateApplyResult {
            schema_version: 1,
            status: UpdateApplyStatus::Updated,
            current_version: "0.10.3".to_string(),
            previous_version: "0.10.2".to_string(),
            target_version: Some("v0.10.3".to_string()),
            source: Some("github".to_string()),
            channel: "stable".to_string(),
            update_type: Some("incremental".to_string()),
            restart_required: true,
            message: "ok".to_string(),
        };
        assert_eq!(apply_ok.exit_code(), 10);
        assert!(is_debug_version("0.10.2-ci.1"));
        assert!(!is_debug_version("0.10.2-beta.1"));
    }
}
