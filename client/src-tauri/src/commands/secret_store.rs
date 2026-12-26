//! OS 原生凭据安全存储命令（Windows DPAPI / macOS Keychain）
//!
//! 替代前端静态硬编码 XOR 混淆存储（SEC-08），为 MirrorChyan CDK、GitHub PAT、
//! Webhook、代理账密及密码型任务选项提供系统级加密保护。

use base64::Engine;
use sha2::{Digest, Sha256};
use tauri::WebviewWindow;

const DPAPI_PREFIX: &str = "dpapi:v1:";
const KEYCHAIN_PREFIX: &str = "keychain:v1:";
const MAX_KEY_ID_LEN: usize = 256;
const MAX_SECRET_LEN: usize = 64 * 1024;

fn ensure_main_window(window: &WebviewWindow) -> Result<(), String> {
    if window.label() != "main" {
        return Err("仅主窗口可访问凭据安全存储".to_string());
    }
    Ok(())
}

fn validate_key_id(key_id: &str) -> Result<&str, String> {
    let trimmed = key_id.trim();
    if trimmed.is_empty() || trimmed.len() > MAX_KEY_ID_LEN {
        return Err("无效的凭据键名".to_string());
    }
    if trimmed.chars().any(|c| c.is_control()) {
        return Err("凭据键名包含非法控制字符".to_string());
    }
    Ok(trimmed)
}

fn entropy_for_key(key_id: &str) -> [u8; 32] {
    let mut hasher = Sha256::new();
    hasher.update(b"mxu-secret-store-v1:");
    hasher.update(key_id.as_bytes());
    hasher.finalize().into()
}

#[cfg(target_os = "macos")]
fn keychain_account(key_id: &str) -> String {
    let digest = entropy_for_key(key_id);
    digest.iter().map(|b| format!("{:02x}", b)).collect()
}

#[cfg(windows)]
mod dpapi {
    use std::ffi::c_void;

    #[repr(C)]
    pub(super) struct Blob {
        pub(super) size: u32,
        pub(super) data: *mut u8,
    }

    #[link(name = "Crypt32")]
    extern "system" {
        pub(super) fn CryptProtectData(
            input: *const Blob,
            description: *const u16,
            entropy: *const Blob,
            reserved: *const c_void,
            prompt: *const c_void,
            flags: u32,
            output: *mut Blob,
        ) -> i32;
        pub(super) fn CryptUnprotectData(
            input: *const Blob,
            description: *mut *mut u16,
            entropy: *const Blob,
            reserved: *const c_void,
            prompt: *const c_void,
            flags: u32,
            output: *mut Blob,
        ) -> i32;
    }

    #[link(name = "Kernel32")]
    extern "system" {
        pub(super) fn LocalFree(pointer: *mut c_void) -> *mut c_void;
    }

    pub(super) fn protect(plaintext: &[u8], entropy_bytes: &[u8]) -> Result<Vec<u8>, String> {
        let input = Blob {
            size: u32::try_from(plaintext.len()).map_err(|_| "凭据过长".to_string())?,
            data: plaintext.as_ptr() as *mut u8,
        };
        let entropy = Blob {
            size: u32::try_from(entropy_bytes.len()).map_err(|_| "熵值长度非法".to_string())?,
            data: entropy_bytes.as_ptr() as *mut u8,
        };
        let mut output = Blob {
            size: 0,
            data: std::ptr::null_mut(),
        };
        unsafe {
            // CRYPTPROTECT_UI_FORBIDDEN = 0x1
            if CryptProtectData(
                &input,
                std::ptr::null(),
                &entropy,
                std::ptr::null(),
                std::ptr::null(),
                1,
                &mut output,
            ) == 0
            {
                return Err("Windows DPAPI 加密失败".to_string());
            }
            let encrypted =
                std::slice::from_raw_parts(output.data, output.size as usize).to_vec();
            LocalFree(output.data.cast());
            Ok(encrypted)
        }
    }

    pub(super) fn unprotect(ciphertext: &[u8], entropy_bytes: &[u8]) -> Result<Vec<u8>, String> {
        let input = Blob {
            size: u32::try_from(ciphertext.len()).map_err(|_| "密文过长".to_string())?,
            data: ciphertext.as_ptr() as *mut u8,
        };
        let entropy = Blob {
            size: u32::try_from(entropy_bytes.len()).map_err(|_| "熵值长度非法".to_string())?,
            data: entropy_bytes.as_ptr() as *mut u8,
        };
        let mut output = Blob {
            size: 0,
            data: std::ptr::null_mut(),
        };
        unsafe {
            if CryptUnprotectData(
                &input,
                std::ptr::null_mut(),
                &entropy,
                std::ptr::null(),
                std::ptr::null(),
                1,
                &mut output,
            ) == 0
            {
                return Err("Windows DPAPI 解密失败".to_string());
            }
            let buffer = std::slice::from_raw_parts_mut(output.data, output.size as usize);
            let decrypted = buffer.to_vec();
            buffer.fill(0);
            LocalFree(output.data.cast());
            Ok(decrypted)
        }
    }
}

#[cfg(target_os = "macos")]
const KEYCHAIN_SERVICE: &str = "MaaNikki.secrets";

pub(crate) fn protect_value(key_id: &str, plaintext: &str) -> Result<String, String> {
    let key_id = validate_key_id(key_id)?;
    if plaintext.is_empty() {
        return Ok(String::new());
    }
    if plaintext.len() > MAX_SECRET_LEN {
        return Err("凭据长度超出安全限制".to_string());
    }

    #[cfg(windows)]
    {
        let entropy = entropy_for_key(key_id);
        let blob = dpapi::protect(plaintext.as_bytes(), &entropy)?;
        let encoded = base64::engine::general_purpose::STANDARD.encode(blob);
        return Ok(format!("{}{}", DPAPI_PREFIX, encoded));
    }

    #[cfg(target_os = "macos")]
    {
        let account = keychain_account(key_id);
        security_framework::passwords::set_generic_password(
            KEYCHAIN_SERVICE,
            &account,
            plaintext.as_bytes(),
        )
        .map_err(|_| "macOS 钥匙串写入失败".to_string())?;
        return Ok(format!("{}{}", KEYCHAIN_PREFIX, account));
    }

    #[cfg(not(any(windows, target_os = "macos")))]
    {
        let _ = key_id;
        Err("当前操作系统暂不支持原生安全凭据存储".to_string())
    }
}

pub(crate) fn unprotect_value(key_id: &str, stored: &str) -> Result<String, String> {
    let key_id = validate_key_id(key_id)?;
    if stored.is_empty() {
        return Ok(String::new());
    }

    #[cfg(windows)]
    if let Some(encoded) = stored.strip_prefix(DPAPI_PREFIX) {
        let blob = base64::engine::general_purpose::STANDARD
            .decode(encoded)
            .map_err(|_| "凭据密文 Base64 解码失败".to_string())?;
        let entropy = entropy_for_key(key_id);
        let mut decrypted = dpapi::unprotect(&blob, &entropy)?;
        let result = String::from_utf8(decrypted.clone())
            .map_err(|_| "解密后的凭据不是合法 UTF-8".to_string());
        decrypted.fill(0);
        return result;
    }

    #[cfg(target_os = "macos")]
    if let Some(account) = stored.strip_prefix(KEYCHAIN_PREFIX) {
        let expected = keychain_account(key_id);
        if account != expected {
            return Err("钥匙串凭据索引与键名不匹配".to_string());
        }
        let mut decrypted =
            security_framework::passwords::get_generic_password(KEYCHAIN_SERVICE, account)
                .map_err(|_| "macOS 钥匙串读取失败".to_string())?;
        let result = String::from_utf8(decrypted.clone())
            .map_err(|_| "钥匙串凭据不是合法 UTF-8".to_string());
        decrypted.fill(0);
        return result;
    }

    let _ = (DPAPI_PREFIX, KEYCHAIN_PREFIX);
    Err("不支持的凭据存储格式".to_string())
}

pub(crate) fn delete_value(key_id: &str) -> Result<(), String> {
    let key_id = validate_key_id(key_id)?;
    #[cfg(target_os = "macos")]
    {
        let account = keychain_account(key_id);
        let _ = security_framework::passwords::delete_generic_password(KEYCHAIN_SERVICE, &account);
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = key_id;
    }
    Ok(())
}

#[tauri::command]
pub fn secret_protect(
    window: WebviewWindow,
    key_id: String,
    plaintext: String,
) -> Result<String, String> {
    ensure_main_window(&window)?;
    protect_value(&key_id, &plaintext)
}

#[tauri::command]
pub fn secret_unprotect(
    window: WebviewWindow,
    key_id: String,
    stored: String,
) -> Result<String, String> {
    ensure_main_window(&window)?;
    unprotect_value(&key_id, &stored)
}

#[tauri::command]
pub fn secret_delete(window: WebviewWindow, key_id: String) -> Result<(), String> {
    ensure_main_window(&window)?;
    delete_value(&key_id)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(windows)]
    #[test]
    fn dpapi_roundtrip_and_domain_separation() {
        let protected = protect_value("cdk:MaaNikki", "super-secret-cdk-123").expect("protect");
        assert!(protected.starts_with(DPAPI_PREFIX));
        assert!(!protected.contains("super-secret-cdk-123"));
        let recovered = unprotect_value("cdk:MaaNikki", &protected).expect("unprotect");
        assert_eq!(recovered, "super-secret-cdk-123");
        // Wrong key_id must fail due to entropy separation
        assert!(unprotect_value("cdk:OtherProject", &protected).is_err());
    }

    #[test]
    fn rejects_invalid_key_id() {
        assert!(validate_key_id("").is_err());
        assert!(validate_key_id("bad\nkey").is_err());
    }
}
