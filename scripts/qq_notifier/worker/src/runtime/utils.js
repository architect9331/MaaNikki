import { createPrivateKey, timingSafeEqual } from 'node:crypto';

export const seconds = () => Math.floor(Date.now() / 1000);

export function equalSecret(actual, expected) {
  const left = Buffer.from(actual);
  const right = Buffer.from(expected);
  return left.length === right.length && timingSafeEqual(left, right);
}

export function matchBindingCode(candidate, expected) {
  if (!expected) return false;
  const raw = String(candidate ?? '').trim();
  if (!raw) return false;
  if (equalSecret(raw, expected)) return true;
  if ((raw.startsWith('<') && raw.endsWith('>')) || (raw.startsWith('「') && raw.endsWith('」'))) {
    const inner = raw.slice(1, -1).trim();
    if (inner && equalSecret(inner, expected)) return true;
  }
  return false;
}

export async function recordDiag(env, key, data) {
  const payload = JSON.stringify({ at: seconds(), ...data }).slice(0, 1500);
  await env.DB.prepare(
    'INSERT INTO runtime_state(key,value,expires_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at',
  ).bind(key, payload, seconds() + 3600).run().catch(() => {});
}

export async function readBody(request) {
  const reader = request.body?.getReader();
  if (!reader) throw Object.assign(new Error('Missing body'), { status: 400 });
  const chunks = [];
  let length = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    length += value.length;
    if (length > 4 * 1024 * 1024) {
      await reader.cancel();
      throw Object.assign(new Error('Payload too large'), { status: 413 });
    }
    chunks.push(value);
  }
  return Buffer.concat(chunks, length);
}

export function parseBody(body) {
  try {
    const value = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(body));
    if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error();
    return value;
  } catch { throw Object.assign(new Error('Invalid JSON'), { status: 400 }); }
}

export async function githubSignature(request, body, env) {
  if (!env.GITHUB_WEBHOOK_SECRET) return false;
  const hex = request.headers.get('x-hub-signature-256') ?? '';
  if (!/^sha256=[0-9a-f]{64}$/i.test(hex)) return false;
  const key = await crypto.subtle.importKey('raw', new TextEncoder().encode(env.GITHUB_WEBHOOK_SECRET), { name: 'HMAC', hash: 'SHA-256' }, false, ['verify']);
  return crypto.subtle.verify('HMAC', key, Buffer.from(hex.slice(7), 'hex'), body);
}

export function qqPrivateKey(env) {
  if (!env.QQ_APP_SECRET) {
    throw Object.assign(new Error('QQ_APP_SECRET is not configured'), { status: 500 });
  }
  const secret = Buffer.from(env.QQ_APP_SECRET);
  const seed = Buffer.alloc(32);
  for (let i = 0; i < seed.length; i++) seed[i] = secret[i % secret.length];
  return createPrivateKey({ key: Buffer.concat([Buffer.from('302e020100300506032b657004220420', 'hex'), seed]), format: 'der', type: 'pkcs8' });
}

export async function qqAccessToken(env) {
  const cached = await env.DB.prepare("SELECT value FROM runtime_state WHERE key='qq-token' AND expires_at>?").bind(seconds() + 60).first();
  if (cached) return cached.value;
  const response = await fetch('https://bots.qq.com/app/getAppAccessToken', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ appId: env.QQ_APP_ID, clientSecret: env.QQ_APP_SECRET }),
    signal: AbortSignal.timeout(8000),
  });
  const data = await response.json();
  if (!response.ok || typeof data.access_token !== 'string') throw Object.assign(new Error('QQ authorization failed'), { qqStatus: response.status, code: data.code });
  await env.DB.prepare("INSERT INTO runtime_state(key,value,expires_at) VALUES('qq-token',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at")
    .bind(data.access_token, seconds() + Number(data.expires_in)).run();
  return data.access_token;
}
