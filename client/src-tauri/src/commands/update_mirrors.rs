//! Shared update mirror configuration, URL/redirect validation, and Ed25519 signature verification.
use std::collections::HashMap;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};
use std::sync::{LazyLock, Mutex};

use base64::engine::general_purpose::{STANDARD as BASE64_STANDARD, STANDARD_NO_PAD as BASE64_STANDARD_NO_PAD};
use base64::Engine as _;
use ring::signature::{UnparsedPublicKey, ED25519};
use serde::Deserialize;

use super::types::GitHubRelease;

#[derive(Deserialize)]
pub struct MirrorConfig {
    pub repository: String,
    pub github_proxies: Vec<String>,
    pub sourceforge_project: Option<String>,
}

pub static CONFIG: LazyLock<MirrorConfig> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../../build/update-mirrors.json"))
        .expect("invalid update mirror configuration")
});

const OFFICIAL_GITHUB_HOSTS: &[&str] = &[
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
];

const VCREDIST_ALLOWED_URLS: &[&str] = &[
    "https://aka.ms/vs/17/release/vc_redist.x64.exe",
    "https://aka.ms/vs/17/release/vc_redist.x86.exe",
    "https://aka.ms/vs/17/release/vc_redist.arm64.exe",
];

const VCREDIST_ALLOWED_HOSTS: &[&str] = &["aka.ms", "download.visualstudio.microsoft.com"];

const MAX_REDIRECT_HOPS: usize = 5;

#[derive(Clone, Debug)]
pub struct AssetIntegrity {
    pub size: u64,
    pub sha256: String,
    pub verified: bool,
}

static INTEGRITY: LazyLock<Mutex<HashMap<String, AssetIntegrity>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

pub fn remember(releases: &[GitHubRelease]) {
    remember_with_trust(releases, true);
}

pub fn remember_with_trust(releases: &[GitHubRelease], verified: bool) {
    let mut cache = INTEGRITY.lock().unwrap_or_else(|e| e.into_inner());
    for release in releases.iter().filter(|release| !release.draft) {
        for asset in &release.assets {
            if let Some(hash) = asset
                .digest
                .as_deref()
                .and_then(|s| s.strip_prefix("sha256:"))
            {
                if hash.len() == 64 && hash.bytes().all(|b| b.is_ascii_hexdigit()) {
                    if !verified
                        && cache
                            .get(&asset.browser_download_url)
                            .is_some_and(|existing| existing.verified)
                    {
                        continue;
                    }
                    cache.insert(
                        asset.browser_download_url.clone(),
                        AssetIntegrity {
                            size: asset.size,
                            sha256: hash.to_ascii_lowercase(),
                            verified,
                        },
                    );
                }
            }
        }
    }
}

pub fn remember_verified_asset(url: String, size: u64, sha256: &str) {
    if sha256.len() != 64 || !sha256.bytes().all(|b| b.is_ascii_hexdigit()) {
        return;
    }
    let mut cache = INTEGRITY.lock().unwrap_or_else(|e| e.into_inner());
    cache.insert(
        url,
        AssetIntegrity {
            size,
            sha256: sha256.to_ascii_lowercase(),
            verified: true,
        },
    );
}

pub fn integrity(url: &str) -> Option<AssetIntegrity> {
    INTEGRITY
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .get(url)
        .cloned()
}

fn decode_hex_bytes<const N: usize>(hex_str: &str) -> Result<[u8; N], String> {
    let trimmed = hex_str.trim();
    if trimmed.len() != N * 2 {
        return Err(format!(
            "十六进制长度无效：预期 {} 字符，实际 {} 字符",
            N * 2,
            trimmed.len()
        ));
    }
    let mut out = [0u8; N];
    let bytes = trimmed.as_bytes();
    for i in 0..N {
        let hi = hex_nibble(bytes[i * 2])?;
        let lo = hex_nibble(bytes[i * 2 + 1])?;
        out[i] = (hi << 4) | lo;
    }
    Ok(out)
}

fn hex_nibble(b: u8) -> Result<u8, String> {
    match b {
        b'0'..=b'9' => Ok(b - b'0'),
        b'a'..=b'f' => Ok(b - b'a' + 10),
        b'A'..=b'F' => Ok(b - b'A' + 10),
        _ => Err("包含非法十六进制字符".into()),
    }
}

/// 返回编译期嵌入的 32 字节 Ed25519 发布公钥（通过环境变量 `MAANIKKI_RELEASE_PUBKEY_HEX` 注入）。
pub fn configured_release_pubkey() -> Option<[u8; 32]> {
    let hex_str = option_env!("MAANIKKI_RELEASE_PUBKEY_HEX")?;
    let trimmed = hex_str.trim();
    if trimmed.is_empty() {
        return None;
    }
    decode_hex_bytes::<32>(trimmed).ok()
}

/// 解析 Ed25519 签名：支持原始 64 字节、128 字符十六进制、或 Base64 编码的 64 字节签名。
pub fn parse_ed25519_sig(raw: &[u8]) -> Result<[u8; 64], String> {
    if raw.len() == 64 {
        let mut sig = [0u8; 64];
        sig.copy_from_slice(raw);
        return Ok(sig);
    }

    let text = std::str::from_utf8(raw)
        .map_err(|_| format!("Ed25519 签名格式无效（长度 {} 字节）", raw.len()))?
        .trim();

    if text.len() == 128 && text.bytes().all(|b| b.is_ascii_hexdigit()) {
        return decode_hex_bytes::<64>(text);
    }

    let compact: String = text.chars().filter(|c| !c.is_ascii_whitespace()).collect();
    if let Ok(decoded) = BASE64_STANDARD
        .decode(&compact)
        .or_else(|_| BASE64_STANDARD_NO_PAD.decode(&compact))
    {
        if decoded.len() == 64 {
            let mut sig = [0u8; 64];
            sig.copy_from_slice(&decoded);
            return Ok(sig);
        }
    }

    Err("Ed25519 签名解码失败：既不是 64 字节原始签名，也不是有效的 Hex/Base64 编码".into())
}

/// 使用 `ring` 校验 Ed25519 签名。
pub fn verify_ed25519_signature(
    payload: &[u8],
    signature_raw: &[u8],
    pubkey_bytes: &[u8; 32],
) -> Result<(), String> {
    let sig = parse_ed25519_sig(signature_raw)?;
    let verifier = UnparsedPublicKey::new(&ED25519, pubkey_bytes);
    verifier
        .verify(payload, &sig)
        .map_err(|_| "Ed25519 签名验证失败".to_string())
}

/// 解析标准 `SHA256SUMS.txt` 内容（每行 `<64-hex>  <filename>` 或 `<64-hex> *<filename>`）。
pub fn parse_sha256sums(text: &str) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for line in text.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let Some((hash, rest)) = trimmed.split_once(char::is_whitespace) else {
            continue;
        };
        if hash.len() != 64 || !hash.bytes().all(|b| b.is_ascii_hexdigit()) {
            continue;
        }
        let filename = rest.trim_start().trim_start_matches('*').trim();
        if filename.is_empty()
            || filename.contains('/')
            || filename.contains('\\')
            || filename == "."
            || filename == ".."
            || filename.contains("..")
        {
            continue;
        }
        map.insert(filename.to_string(), hash.to_ascii_lowercase());
    }
    map
}

fn is_forbidden_ipv4(ip: Ipv4Addr) -> bool {
    let octets = ip.octets();
    ip.is_loopback()
        || ip.is_private()
        || ip.is_link_local()
        || ip.is_broadcast()
        || ip.is_documentation()
        || ip.is_unspecified()
        || ip.is_multicast()
        // 0.0.0.0/8 ("this network")
        || octets[0] == 0
        // 100.64.0.0/10 (CGNAT / Shared Address Space)
        || (octets[0] == 100 && (octets[1] & 0b1100_0000) == 64)
        // 198.18.0.0/15 (benchmarking)
        || (octets[0] == 198 && (octets[1] & 0b1111_1110) == 18)
        // 240.0.0.0/4 (reserved)
        || octets[0] >= 240
}

fn is_forbidden_ipv6(ip: Ipv6Addr) -> bool {
    if let Some(mapped) = ip.to_ipv4_mapped() {
        return is_forbidden_ipv4(mapped);
    }
    let segs = ip.segments();
    ip.is_loopback()
        || ip.is_unspecified()
        || ip.is_multicast()
        // fc00::/7 (Unique Local Address)
        || (segs[0] & 0xfe00) == 0xfc00
        // fe80::/10 (Link-Local)
        || (segs[0] & 0xffc0) == 0xfe80
        // fec0::/10 (deprecated Site-Local)
        || (segs[0] & 0xffc0) == 0xfec0
}

/// 校验任意远程目标 URL 是否满足基本安全约束：
/// - 必须为 `https://`
/// - 禁止内嵌 userinfo (`user:pass@`)
/// - 禁止回环、内网、链路本地与保留 IP/主机名
pub fn validate_safe_https_target(parsed: &reqwest::Url) -> Result<(), String> {
    if parsed.scheme() != "https" {
        return Err(format!("仅允许 HTTPS 协议，已拒绝: {}", parsed.scheme()));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err("不允许在下载地址中内嵌凭据信息".into());
    }
    let raw_host = parsed
        .host_str()
        .ok_or_else(|| "下载地址缺少有效主机名".to_string())?;
    let host = raw_host.trim_end_matches('.').to_ascii_lowercase();
    if host.is_empty()
        || host == "localhost"
        || host.ends_with(".localhost")
        || host.ends_with(".local")
        || host.ends_with(".internal")
    {
        return Err(format!("不允许访问本地或内网主机: {}", raw_host));
    }
    let ip_candidate = host.trim_start_matches('[').trim_end_matches(']');
    if let Ok(ip) = ip_candidate.parse::<IpAddr>() {
        let forbidden = match ip {
            IpAddr::V4(v4) => is_forbidden_ipv4(v4),
            IpAddr::V6(v6) => is_forbidden_ipv6(v6),
        };
        if forbidden {
            return Err(format!("不允许访问回环或私有网段地址: {}", raw_host));
        }
    }
    Ok(())
}

/// 判断是否为明确允许的 Microsoft VCRedist 官方下载地址。
pub fn is_vcredist_url(url: &str) -> bool {
    VCREDIST_ALLOWED_URLS
        .iter()
        .any(|allowed| url.eq_ignore_ascii_case(allowed))
}

fn is_mirrorchyan_host(host: &str) -> bool {
    host == "mirrorchyan.com"
        || host == "mirrorchyan.net"
        || host.ends_with(".mirrorchyan.com")
        || host.ends_with(".mirrorchyan.net")
}

fn is_configured_proxy_host(host: &str) -> bool {
    CONFIG.github_proxies.iter().any(|base| {
        reqwest::Url::parse(base)
            .ok()
            .and_then(|u| u.host_str().map(|h| h.trim_end_matches('.').to_ascii_lowercase()))
            .is_some_and(|proxy_host| proxy_host == host)
    })
}

/// 严格校验下载 URL：必须为 HTTPS、无 userinfo、非私有/回环地址，且主机名在显式白名单内。
pub fn validate_download_url(url: &str, allow_vcredist: bool) -> Result<reqwest::Url, String> {
    let parsed = reqwest::Url::parse(url).map_err(|e| format!("下载地址无效: {e}"))?;
    validate_safe_https_target(&parsed)?;

    let host = parsed
        .host_str()
        .unwrap_or_default()
        .trim_end_matches('.')
        .to_ascii_lowercase();

    let allowed = OFFICIAL_GITHUB_HOSTS.contains(&host.as_str())
        || is_mirrorchyan_host(&host)
        || is_configured_proxy_host(&host)
        || (CONFIG.sourceforge_project.is_some() && host == "downloads.sourceforge.net")
        || (allow_vcredist && VCREDIST_ALLOWED_HOSTS.contains(&host.as_str()));

    if !allowed {
        return Err(format!("下载地址主机不在允许白名单内: {}", host));
    }
    Ok(parsed)
}

/// 自定义安全重定向策略：最多 5 跳，每一跳都必须满足 HTTPS + 非回环/内网/链路本地 + 无 userinfo。
pub fn https_safe_redirect_policy() -> reqwest::redirect::Policy {
    reqwest::redirect::Policy::custom(|attempt| {
        if attempt.previous().len() >= MAX_REDIRECT_HOPS {
            return attempt.error("重定向次数超过安全上限");
        }
        if let Err(reason) = validate_safe_https_target(attempt.url()) {
            return attempt.error(reason);
        }
        attempt.follow()
    })
}

pub fn metadata_mirrors(api_url: &str) -> Vec<String> {
    let mut urls: Vec<_> = CONFIG
        .github_proxies
        .iter()
        .map(|base| format!("{}/{api_url}", base.trim_end_matches('/')))
        .collect();
    if let Some(project) = &CONFIG.sourceforge_project {
        urls.push(format!(
            "https://downloads.sourceforge.net/project/{project}/releases.json"
        ));
    }
    urls
}

/// Only published assets of this repository may be sent to public mirrors.
pub fn release_asset(url: &str) -> Option<(String, String)> {
    let parsed = reqwest::Url::parse(url).ok()?;
    if parsed.scheme() != "https"
        || parsed.host_str() != Some("github.com")
        || parsed.query().is_some()
        || parsed.fragment().is_some()
    {
        return None;
    }
    let prefix = format!("/{}/releases/download/", CONFIG.repository);
    let tail = parsed.path().strip_prefix(&prefix)?;
    let (tag, filename) = tail.split_once('/')?;
    if !tag.starts_with('v')
        || !filename.starts_with("MaaNikki-")
        || filename.contains('/')
        || ![tag, filename].iter().all(|s| {
            s.bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-._".contains(&b))
        })
    {
        return None;
    }
    Some((tag.into(), filename.into()))
}

pub fn download_mirrors(url: &str) -> Vec<String> {
    let Some((tag, filename)) = release_asset(url) else {
        return Vec::new();
    };
    let mut urls: Vec<_> = CONFIG
        .github_proxies
        .iter()
        .map(|base| format!("{}/{url}", base.trim_end_matches('/')))
        .collect();
    if let Some(project) = &CONFIG.sourceforge_project {
        urls.push(format!(
            "https://downloads.sourceforge.net/project/{project}/{tag}/{filename}"
        ));
    }
    urls
}

#[cfg(test)]
mod tests {
    use super::*;
    use ring::signature::{Ed25519KeyPair, KeyPair};

    fn test_keypair() -> (Ed25519KeyPair, [u8; 32]) {
        let seed = [42u8; 32];
        let kp = Ed25519KeyPair::from_seed_unchecked(&seed).expect("valid seed");
        let pubkey: [u8; 32] = kp.public_key().as_ref().try_into().unwrap();
        (kp, pubkey)
    }

    #[test]
    fn ed25519_verifies_raw_hex_and_base64_and_rejects_tampered() {
        let (kp, pubkey) = test_keypair();
        let payload = b"0123456789abcdef  MaaNikki-v1.0.0-win-x86_64.zip\n";
        let sig = kp.sign(payload);

        // Raw 64-byte signature
        assert!(verify_ed25519_signature(payload, sig.as_ref(), &pubkey).is_ok());

        // Hex-encoded signature
        let sig_hex: String = sig.as_ref().iter().map(|b| format!("{:02x}", b)).collect();
        assert!(verify_ed25519_signature(payload, sig_hex.as_bytes(), &pubkey).is_ok());

        // Base64-encoded signature with trailing newline
        let sig_b64 = format!("{}\n", BASE64_STANDARD.encode(sig.as_ref()));
        assert!(verify_ed25519_signature(payload, sig_b64.as_bytes(), &pubkey).is_ok());

        // Tampered payload fails
        let tampered = b"0123456789abcdef  MaaNikki-v1.0.0-win-x86_64.zip!";
        assert!(verify_ed25519_signature(tampered, sig.as_ref(), &pubkey).is_err());

        // Tampered signature fails
        let mut bad_sig = sig.as_ref().to_vec();
        bad_sig[0] ^= 0xff;
        assert!(verify_ed25519_signature(payload, &bad_sig, &pubkey).is_err());

        // Wrong public key fails
        let wrong_pubkey = [1u8; 32];
        assert!(verify_ed25519_signature(payload, sig.as_ref(), &wrong_pubkey).is_err());
    }

    #[test]
    fn validate_download_url_enforces_https_allowlist_and_blocks_private_hosts() {
        // Allowed official GitHub / MirrorChyan / configured proxy hosts
        assert!(validate_download_url("https://github.com/architect9331/MaaNikki/releases/download/v1.0.0/a.zip", false).is_ok());
        assert!(validate_download_url("https://objects.githubusercontent.com/some/blob", false).is_ok());
        assert!(validate_download_url("https://mirrorchyan.com/download/pkg.zip", false).is_ok());
        assert!(validate_download_url("https://cdn.mirrorchyan.net/pkg.zip", false).is_ok());
        assert!(validate_download_url("https://gh-proxy.org/https://github.com/a/b", false).is_ok());

        // VCRedist hosts only allowed when allow_vcredist == true
        assert!(validate_download_url("https://aka.ms/vs/17/release/vc_redist.x64.exe", false).is_err());
        assert!(validate_download_url("https://aka.ms/vs/17/release/vc_redist.x64.exe", true).is_ok());
        assert!(validate_download_url("https://download.visualstudio.microsoft.com/vc_redist.x64.exe", true).is_ok());

        // Non-HTTPS rejected
        assert!(validate_download_url("http://github.com/a/b", false).is_err());
        assert!(validate_download_url("file:///C:/Windows/System32/calc.exe", false).is_err());

        // Embedded userinfo rejected
        assert!(validate_download_url("https://user:pass@github.com/a/b", false).is_err());

        // Loopback, private, link-local, and unknown hosts rejected
        assert!(validate_download_url("https://127.0.0.1/a.zip", false).is_err());
        assert!(validate_download_url("https://[::1]/a.zip", false).is_err());
        assert!(validate_download_url("https://169.254.169.254/latest/meta-data", false).is_err());
        assert!(validate_download_url("https://10.0.0.1/a.zip", false).is_err());
        assert!(validate_download_url("https://localhost/a.zip", false).is_err());
        assert!(validate_download_url("https://evil.example.com/a.zip", false).is_err());
        assert!(validate_download_url("https://notmirrorchyan.com/a.zip", false).is_err());
    }

    #[test]
    fn parse_sha256sums_parses_valid_and_ignores_invalid_entries() {
        let valid_hash_a = "a".repeat(64);
        let valid_hash_b = "B".repeat(64);
        let text = format!(
            "# comment\n\
             {valid_hash_a}  MaaNikki-v1.0.0-win-x86_64.zip\n\
             {valid_hash_b} *MaaNikki-v1.0.0-source.zip\n\
             short  bad.zip\n\
             {valid_hash_a}  ../escape.zip\n\
             {valid_hash_a}  dir/nested.zip\n"
        );
        let parsed = parse_sha256sums(&text);
        assert_eq!(parsed.len(), 2);
        assert_eq!(
            parsed.get("MaaNikki-v1.0.0-win-x86_64.zip").map(String::as_str),
            Some(valid_hash_a.as_str())
        );
        assert_eq!(
            parsed.get("MaaNikki-v1.0.0-source.zip").map(String::as_str),
            Some("b".repeat(64).as_str())
        );
    }
}
