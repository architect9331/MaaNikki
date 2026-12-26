/** 凭据存储加解密工具：优先使用 OS 原生 DPAPI / Keychain，保留旧版 XOR + Base64 兼容与降级。 */

import { isTauri } from './paths.ts';

export const DPAPI_SECRET_PREFIX = 'dpapi:v1:';
export const KEYCHAIN_SECRET_PREFIX = 'keychain:v1:';

const MAX_SECRET_CACHE_ENTRIES = 512;
const nativeProtectCache = new Map<string, string>();
const nativeUnprotectCache = new Map<string, string>();

function setBoundedCache(cache: Map<string, string>, key: string, value: string): void {
  if (cache.size >= MAX_SECRET_CACHE_ENTRIES && !cache.has(key)) {
    const oldest = cache.keys().next().value;
    if (oldest !== undefined) cache.delete(oldest);
  }
  cache.set(key, value);
}

function clearKeyIdFromCaches(keyId: string): void {
  const prefix = `${keyId}\0`;
  for (const k of nativeProtectCache.keys()) {
    if (k.startsWith(prefix)) nativeProtectCache.delete(k);
  }
  for (const k of nativeUnprotectCache.keys()) {
    if (k.startsWith(prefix)) nativeUnprotectCache.delete(k);
  }
}

export function isNativeProtectedSecret(value: string | undefined | null): boolean {
  if (!value) return false;
  return value.startsWith(DPAPI_SECRET_PREFIX) || value.startsWith(KEYCHAIN_SECRET_PREFIX);
}

export async function protectSecretNative(keyId: string, plaintext: string): Promise<string> {
  if (!plaintext) return '';
  if (isNativeProtectedSecret(plaintext)) return plaintext;

  const cacheKey = `${keyId}\0${plaintext}`;
  const cached = nativeProtectCache.get(cacheKey);
  if (cached) return cached;

  if (!isTauri()) return plaintext;

  try {
    const { invoke } = await import('@tauri-apps/api/core');
    const stored = await invoke<string>('secret_protect', { keyId, plaintext });
    if (stored && isNativeProtectedSecret(stored)) {
      setBoundedCache(nativeProtectCache, cacheKey, stored);
      setBoundedCache(nativeUnprotectCache, `${keyId}\0${stored}`, plaintext);
      return stored;
    }
  } catch {
    // 非主窗口或不支持原生凭据存储的系统（如 Linux）平稳降级，不崩溃
  }
  return plaintext;
}

export async function unprotectSecretNative(
  keyId: string,
  stored: string,
  legacyXorKey?: string,
): Promise<{ plaintext: string; migrated: boolean }> {
  if (!stored) return { plaintext: '', migrated: false };

  if (isNativeProtectedSecret(stored)) {
    const cacheKey = `${keyId}\0${stored}`;
    const cached = nativeUnprotectCache.get(cacheKey);
    if (cached !== undefined) {
      return { plaintext: cached, migrated: false };
    }
    if (!isTauri()) {
      return { plaintext: '', migrated: false };
    }
    try {
      const { invoke } = await import('@tauri-apps/api/core');
      const plaintext = await invoke<string>('secret_unprotect', { keyId, stored });
      setBoundedCache(nativeUnprotectCache, cacheKey, plaintext);
      if (plaintext) {
        setBoundedCache(nativeProtectCache, `${keyId}\0${plaintext}`, stored);
      }
      return { plaintext, migrated: false };
    } catch {
      return { plaintext: '', migrated: false };
    }
  }

  if (legacyXorKey) {
    const plaintext = decryptSecret(stored, legacyXorKey);
    return { plaintext, migrated: plaintext.length > 0 };
  }

  return { plaintext: stored, migrated: true };
}

export async function deleteSecretNative(keyId: string): Promise<void> {
  clearKeyIdFromCaches(keyId);
  if (!isTauri()) return;
  try {
    const { invoke } = await import('@tauri-apps/api/core');
    await invoke('secret_delete', { keyId });
  } catch {
    // 忽略删除失败
  }
}

function xorTransform(data: Uint8Array, key: Uint8Array): Uint8Array {
  const out = new Uint8Array(data.length);
  for (let i = 0; i < data.length; i++) {
    out[i] = data[i] ^ key[i % key.length];
  }
  return out;
}

export function encryptSecret(plaintext: string, keyMaterial: string): string {
  if (!plaintext) return '';
  const key = new TextEncoder().encode(keyMaterial);
  const bytes = new TextEncoder().encode(plaintext);
  const xored = xorTransform(bytes, key);
  return btoa(String.fromCharCode(...xored));
}

export function decryptSecret(encrypted: string, keyMaterial: string): string {
  if (!encrypted || isNativeProtectedSecret(encrypted)) return '';
  try {
    const key = new TextEncoder().encode(keyMaterial);
    const binary = atob(encrypted);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) {
      bytes[i] = binary.charCodeAt(i);
    }
    const decoded = xorTransform(bytes, key);
    return new TextDecoder().decode(decoded);
  } catch {
    return '';
  }
}

export function buildInputSecretKey(
  projectName: string | undefined,
  optionKey: string,
  inputName: string,
): string {
  const base = projectName ? `MXU-INPUT-${projectName}` : 'MXU-INPUT';
  return `${base}-${optionKey}-${inputName}`;
}
