//! 统一敏感信息脱敏工具
//!
//! 在本地日志写入、Sentry 事件/日志上报、以及用户导出诊断包之前，
//! 剥离个人路径用户名、代理/Webhook 凭据、鉴权头、Token、CDK 与已知敏感字段。

use regex::Regex;
use serde_json::Value;
use std::sync::OnceLock;

const REDACTED: &str = "<redacted>";

struct RedactionPatterns {
    url_userinfo: Regex,
    query_secret: Regex,
    auth_header: Regex,
    cookie_header: Regex,
    github_pat: Regex,
    json_secret_kv: Regex,
    kv_secret: Regex,
    win_user_path: Regex,
    unix_user_path: Regex,
}

fn patterns() -> &'static RedactionPatterns {
    static PATTERNS: OnceLock<RedactionPatterns> = OnceLock::new();
    PATTERNS.get_or_init(|| RedactionPatterns {
        url_userinfo: Regex::new(r"(?i)\b((?:https?|socks5h?|socks4a?)://)([^:@/\s]+):([^@/\s]+)@")
            .expect("valid url_userinfo regex"),
        query_secret: Regex::new(
            r"(?i)([?&](?:cdk|token|access_token|refresh_token|api_key|apikey|key|secret|sign|sig|signature|password|passwd|pwd|auth|momoToken|momoNid|cookie|session)=)([^&\s\x22'\r\n]+)",
        )
        .expect("valid query_secret regex"),
        auth_header: Regex::new(
            r"(?i)(Authorization\s*[:=]\s*(?:Bearer|Basic|Token)\s+)([^\s,\x22'\r\n]+)",
        )
        .expect("valid auth_header regex"),
        cookie_header: Regex::new(r"(?i)((?:Set-)?Cookie\s*[:=]\s*)([^\r\n]+)")
            .expect("valid cookie_header regex"),
        github_pat: Regex::new(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")
            .expect("valid github_pat regex"),
        json_secret_kv: Regex::new(
            r#"(?i)("(?:token|momoToken|momoNid|openid|cdk|cdkEncrypted|githubPat|password|passwd|secret|runResultWebhook|webhookUrl|access_token|refresh_token|authorization|cookie)"\s*:\s*")([^"]*)(")"#,
        )
        .expect("valid json_secret_kv regex"),
        kv_secret: Regex::new(
            r"(?i)\b((?:momoToken|momoNid|githubPat|cdkEncrypted|runResultWebhook|x-mxu-token)\s*[:=]\s*)([^\s,;\x22'\r\n]+)",
        )
        .expect("valid kv_secret regex"),
        win_user_path: Regex::new(r"(?i)([A-Z]:\\Users\\)([^\\/\s\x22'\r\n]+)")
            .expect("valid win_user_path regex"),
        unix_user_path: Regex::new(r"((?:/Users/|/home/))([^/\s\x22'\r\n]+)")
            .expect("valid unix_user_path regex"),
    })
}

/// 脱敏任意日志/遥测/错误文本中的凭据、Token、Webhook/代理账密与本机用户名路径。
pub fn redact_text(input: &str) -> String {
    if input.is_empty() {
        return String::new();
    }
    let p = patterns();
    let s = p.url_userinfo.replace_all(input, "${1}<redacted>@");
    let s = p.query_secret.replace_all(&s, "${1}<redacted>");
    let s = p.auth_header.replace_all(&s, "${1}<redacted>");
    let s = p.cookie_header.replace_all(&s, "${1}<redacted>");
    let s = p.github_pat.replace_all(&s, REDACTED);
    let s = p.json_secret_kv.replace_all(&s, "${1}<redacted>${3}");
    let s = p.kv_secret.replace_all(&s, "${1}<redacted>");
    let s = p.win_user_path.replace_all(&s, "${1}<user>");
    let s = p.unix_user_path.replace_all(&s, "${1}<user>");
    s.into_owned()
}

/// 仅保留 URL 的 scheme + host(+port) 用于安全日志打印，绝不输出路径、Query 或 userinfo。
pub fn redact_url_for_log(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return "<empty>".to_string();
    }
    match reqwest::Url::parse(trimmed) {
        Ok(url) => {
            let host = url.host_str().unwrap_or("<no-host>");
            match url.port() {
                Some(port) => format!("{}://{}:{}/<redacted>", url.scheme(), host, port),
                None => format!("{}://{}/<redacted>", url.scheme(), host),
            }
        }
        Err(_) => "<invalid-url>".to_string(),
    }
}

/// 脱敏代理 URL 中的 `user:pass@` 凭据（保留协议、主机与端口便于排查网络问题）。
pub fn redact_proxy_url(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return "<empty>".to_string();
    }
    match reqwest::Url::parse(trimmed) {
        Ok(mut url) => {
            if !url.username().is_empty() || url.password().is_some() {
                let _ = url.set_username("redacted");
                let _ = url.set_password(None);
            }
            url.to_string()
        }
        Err(_) => redact_text(trimmed),
    }
}

/// 递归脱敏导出配置 JSON 中的所有凭据与隐私字段（用于日志导出包）。
pub fn redact_config_json(value: &mut Value) {
    match value {
        Value::Object(map) => {
            for (k, v) in map.iter_mut() {
                let lower = k.to_ascii_lowercase();
                if matches!(
                    lower.as_str(),
                    "cdk"
                        | "cdkencrypted"
                        | "githubpat"
                        | "runresultwebhook"
                        | "webhookurl"
                        | "encryptedvalues"
                        | "momotoken"
                        | "momonid"
                        | "token"
                        | "password"
                        | "secret"
                        | "uid"
                ) {
                    if lower == "encryptedvalues" {
                        *v = Value::Object(serde_json::Map::new());
                    } else {
                        *v = Value::String(REDACTED.to_string());
                    }
                    continue;
                }
                if lower == "url" {
                    if let Some(raw) = v.as_str() {
                        if raw.contains('@') || raw.contains("token=") || raw.contains("key=") {
                            *v = Value::String(redact_proxy_url(raw));
                            continue;
                        }
                    }
                }
                if matches!(lower.as_str(), "backgroundimage" | "adbpath" | "program") {
                    if let Some(raw) = v.as_str() {
                        *v = Value::String(redact_text(raw));
                        continue;
                    }
                }
                redact_config_json(v);
            }
        }
        Value::Array(items) => {
            for item in items.iter_mut() {
                redact_config_json(item);
            }
        }
        Value::String(text) => {
            let cleaned = redact_text(text);
            if cleaned != *text {
                *text = cleaned;
            }
        }
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn redacts_proxy_webhook_pat_and_user_paths() {
        let sample = concat!(
            "proxy http://alice:s3cr3t@127.0.0.1:7890 ",
            "webhook https://sctapi.ftqq.com/send?token=abc123&k=1 ",
            "Authorization: Bearer tok_xyz ",
            "pat ghp_1234567890abcdefghij123456 ",
            "path C:\\Users\\Alice\\AppData\\Local\\MaaNikki /Users/Bob/app"
        );
        let out = redact_text(sample);
        assert!(!out.contains("s3cr3t"));
        assert!(!out.contains("abc123"));
        assert!(!out.contains("tok_xyz"));
        assert!(!out.contains("ghp_1234567890"));
        assert!(!out.contains("Alice"));
        assert!(!out.contains("Bob"));
        assert!(out.contains("C:\\Users\\<user>\\"));
        assert!(out.contains("/Users/<user>/"));
    }

    #[test]
    fn redacts_url_for_log_strips_path_and_query() {
        let out = redact_url_for_log("https://user:pass@api.example.com:8443/secret-key/push?token=1");
        assert_eq!(out, "https://api.example.com:8443/<redacted>");
    }

    #[test]
    fn redacts_config_json_secrets() {
        let mut cfg = json!({
            "settings": {
                "mirrorChyan": {
                    "cdkEncrypted": "dpapi:v1:AAAA",
                    "githubPat": "ghp_1234567890abcdefghij123456"
                },
                "runResultWebhook": "https://push.example.com/secret",
                "proxy": { "url": "http://u:p@127.0.0.1:7890" },
                "backgroundImage": "C:\\Users\\Alice\\Pictures\\bg.png"
            },
            "instances": [{
                "tasks": [{
                    "optionValues": {
                        "opt": { "encryptedValues": { "pwd": "dpapi:v1:BBBB" } }
                    }
                }]
            }]
        });
        redact_config_json(&mut cfg);
        let serialized = cfg.to_string();
        assert!(!serialized.contains("dpapi:v1"));
        assert!(!serialized.contains("ghp_"));
        assert!(!serialized.contains("push.example.com"));
        assert!(!serialized.contains("u:p@"));
        assert!(!serialized.contains("Alice"));
    }
}
