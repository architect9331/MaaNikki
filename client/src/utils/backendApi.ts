/**
 * 后端 HTTP API 工具
 *
 * 浏览器环境下（非 Tauri）通过此模块调用 axum HTTP 服务器 API。
 * Tauri 环境下直接使用 invoke，不经过此模块。
 *
 * 默认走 Vite proxy（`/api`），调用 setBackendPort 后切换为直连后端。
 */

const SESSION_TOKEN_STORAGE_KEY = 'mxu_web_token';

/** 后端实际端口（0 = 未设置，走相对路径/Vite proxy） */
let backendPort = 0;

/** 内存缓存的 WebUI 会话令牌 */
let cachedWebToken: string | null = null;
let tokenBootstrapped = false;

/** 已建立 HttpOnly Cookie 会话对应的 API 基址 */
let sessionCookieBase: string | null = null;
let sessionCookiePromise: Promise<void> | null = null;

function isBrowserWebMode(): boolean {
  return typeof window !== 'undefined' && !('__TAURI__' in window);
}

/**
 * 按优先级初始化 WebUI 会话令牌：
 * 1. `location.hash` 中的 `#token=...`（提取后立即通过 `history.replaceState` 剥离并存入 sessionStorage）
 * 2. `<meta name="mxu-session-token">`（仅本机回环模式由后端注入）
 * 3. `sessionStorage.getItem('mxu_web_token')`
 */
function bootstrapWebSessionToken(): string | null {
  if (tokenBootstrapped) return cachedWebToken;
  tokenBootstrapped = true;

  if (typeof window === 'undefined') {
    return null;
  }

  // 1. location.hash 中的 #token=...
  try {
    const rawHash = window.location.hash.replace(/^#/, '');
    if (rawHash) {
      const params = new URLSearchParams(rawHash);
      const hashToken = params.get('token')?.trim();
      if (hashToken) {
        cachedWebToken = hashToken;
        try {
          window.sessionStorage.setItem(SESSION_TOKEN_STORAGE_KEY, hashToken);
        } catch {
          // 隐私模式或存储受限时退回内存缓存
        }
        params.delete('token');
        const remaining = params.toString();
        const cleanUrl = `${window.location.pathname}${window.location.search}${remaining ? `#${remaining}` : ''}`;
        window.history.replaceState(null, '', cleanUrl);
        return cachedWebToken;
      }
    }
  } catch {
    // 忽略 hash 解析异常
  }

  // 2. <meta name="mxu-session-token">
  try {
    const meta = document.querySelector<HTMLMetaElement>('meta[name="mxu-session-token"]');
    const metaToken = meta?.content?.trim();
    if (metaToken) {
      cachedWebToken = metaToken;
      try {
        window.sessionStorage.setItem(SESSION_TOKEN_STORAGE_KEY, metaToken);
      } catch {
        // ignore
      }
      return cachedWebToken;
    }
  } catch {
    // ignore
  }

  // 3. sessionStorage
  try {
    const stored = window.sessionStorage.getItem(SESSION_TOKEN_STORAGE_KEY)?.trim();
    if (stored) {
      cachedWebToken = stored;
      return cachedWebToken;
    }
  } catch {
    // ignore
  }

  return null;
}

/** 获取当前 WebUI 会话令牌（未获取到返回 null） */
export function getWebSessionToken(): string | null {
  return bootstrapWebSessionToken();
}

/** 构造携带 Bearer 令牌的请求头 */
export function getWebAuthHeaders(): Record<string, string> {
  const token = getWebSessionToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/**
 * 调用 `POST /api/auth/session` 建立 `HttpOnly; SameSite=Strict` 会话 Cookie，
 * 供浏览器 `<img>`（背景图、套装缩略图、截图、本地静态资源）与 WebSocket 自动携带鉴权。
 */
export function ensureWebSession(): Promise<void> {
  if (!isBrowserWebMode()) return Promise.resolve();
  const token = getWebSessionToken();
  if (!token) return Promise.resolve();

  const base = getApiBase();
  if (sessionCookieBase === base && sessionCookiePromise) {
    return sessionCookiePromise;
  }

  sessionCookieBase = base;
  sessionCookiePromise = fetch(`${base}/auth/session`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${token}` },
    credentials: 'same-origin',
  })
    .then((resp) => {
      if (!resp.ok) {
        sessionCookieBase = null;
        sessionCookiePromise = null;
      }
    })
    .catch(() => {
      sessionCookieBase = null;
      sessionCookiePromise = null;
    });

  return sessionCookiePromise;
}

/** 设置后端直连端口（从 /api/interface 的 webServerPort 获取） */
export function setBackendPort(port: number): void {
  if (backendPort !== port) {
    backendPort = port;
    sessionCookieBase = null;
    sessionCookiePromise = null;
    void ensureWebSession();
  }
}

export function getApiBase(): string {
  // 已探测到后端直连端口：优先使用绝对 URL。
  if (backendPort > 0) {
    const protocol = window.location.protocol === 'https:' ? 'https:' : 'http:';
    const hostname = window.location.hostname || '127.0.0.1';
    return `${protocol}//${hostname}:${backendPort}/api`;
  }

  // 浏览器 dev 模式 / 远程访问：通过代理相对路径或直连
  if (window.location.host) {
    // dev 模式（Vite proxy）或后端已在同源反代下
    return '/api';
  }

  // Fallback：直连后端（file:// 或未设置 host）
  const protocol = window.location.protocol === 'https:' ? 'https:' : 'http:';
  const hostname = window.location.hostname || '127.0.0.1';
  const port = backendPort || 12701;
  return `${protocol}//${hostname}:${port}/api`;
}

// 模块初始化时在浏览器环境中立即引导令牌并建立 HttpOnly 会话 Cookie
if (isBrowserWebMode()) {
  bootstrapWebSessionToken();
  void ensureWebSession();
}

/** 安全解析 JSON 响应，204 / 空 body 时返回 undefined */
async function parseJsonSafe<T>(resp: Response): Promise<T> {
  if (resp.status === 204) return undefined as T;
  const text = await resp.text();
  if (!text) return undefined as T;
  return JSON.parse(text) as T;
}

/**
 * 向后端 HTTP API 发送 GET 请求
 */
export async function apiGet<T>(path: string): Promise<T> {
  void ensureWebSession();
  const url = `${getApiBase()}${path}`;
  const resp = await fetch(url, {
    headers: getWebAuthHeaders(),
    credentials: 'same-origin',
  });
  if (!resp.ok) {
    const text = await resp.text().catch(() => resp.statusText);
    throw new Error(`API GET ${path} failed (${resp.status}): ${text}`);
  }
  return parseJsonSafe<T>(resp);
}

/**
 * 向后端 HTTP API 发送 PUT 请求（含 JSON body）
 */
export async function apiPut<T>(path: string, body: unknown): Promise<T> {
  void ensureWebSession();
  const url = `${getApiBase()}${path}`;
  const resp = await fetch(url, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json', ...getWebAuthHeaders() },
    credentials: 'same-origin',
    body: JSON.stringify(body),
  });
  if (!resp.ok) {
    const text = await resp.text().catch(() => resp.statusText);
    throw new Error(`API PUT ${path} failed (${resp.status}): ${text}`);
  }
  return parseJsonSafe<T>(resp);
}

/**
 * 向后端 HTTP API 发送 POST 请求（含 JSON body）
 */
export async function apiPost<T>(path: string, body?: unknown): Promise<T> {
  void ensureWebSession();
  const url = `${getApiBase()}${path}`;
  const resp = await fetch(url, {
    method: 'POST',
    headers: body
      ? { 'Content-Type': 'application/json', ...getWebAuthHeaders() }
      : getWebAuthHeaders(),
    credentials: 'same-origin',
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) {
    const text = await resp.text().catch(() => resp.statusText);
    throw new Error(`API POST ${path} failed (${resp.status}): ${text}`);
  }
  return parseJsonSafe<T>(resp);
}

/**
 * 向后端 HTTP API 发送 DELETE 请求
 */
export async function apiDelete(path: string): Promise<void> {
  void ensureWebSession();
  const url = `${getApiBase()}${path}`;
  const resp = await fetch(url, {
    method: 'DELETE',
    headers: getWebAuthHeaders(),
    credentials: 'same-origin',
  });
  if (!resp.ok) {
    const text = await resp.text().catch(() => resp.statusText);
    throw new Error(`API DELETE ${path} failed (${resp.status}): ${text}`);
  }
}

