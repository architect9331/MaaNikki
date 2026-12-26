import { timingSafeEqual } from 'node:crypto';

const seconds = () => Math.floor(Date.now() / 1000);

const VERIFY_BASE_URL = 'https://qqbot.maanikki.cn';
const CALLBACK_URL = `${VERIFY_BASE_URL}/dev-verify/callback`;
const DEFAULT_MUTE_SECONDS = 29 * 86400; // 29 days (safely under QQ's 30-day cap)
const VERIFY_TIMEOUT_SECONDS = 5 * 60; // 5 minutes to complete verification before auto-kick
const CODE_TTL_SECONDS = VERIFY_TIMEOUT_SECONDS;
const KICK_PERMISSION_CODES = new Set([40103011, 40103012, 11253]);
const STATE_TTL_SECONDS = 300;
const VERIFY_CODE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
const VERIFY_CODE_LENGTH = 10;
const VERIFY_CODE_RE = /^[A-HJ-NP-Z2-9]{10}$/;
const START_RATE_LIMIT_MAX = 10;
const START_RATE_LIMIT_WINDOW_SEC = 600;
const OAUTH_STATE_COOKIE = 'dev_verify_state';
const MIN_ACCOUNT_AGE_DAYS = 30;
const RECENT_EVENT_WINDOW_DAYS = 180;
const DEV_EVENT_TYPES = new Set([
  'PushEvent',
  'PullRequestEvent',
  'PullRequestReviewEvent',
  'IssuesEvent',
  'IssueCommentEvent',
  'CreateEvent',
  'ReleaseEvent',
]);

function escapeHtml(value) {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function formatMuteExpireAt(durationSeconds) {
  const bj = new Date(Date.now() + durationSeconds * 1000 + 8 * 3600_000);
  const pad = n => String(n).padStart(2, '0');
  return `${bj.getUTCFullYear()}-${pad(bj.getUTCMonth() + 1)}-${pad(bj.getUTCDate())}T${pad(bj.getUTCHours())}:${pad(bj.getUTCMinutes())}:${pad(bj.getUTCSeconds())}+08:00`;
}

function randomHex(bytes = 24) {
  const buf = new Uint8Array(bytes);
  crypto.getRandomValues(buf);
  return Array.from(buf, b => b.toString(16).padStart(2, '0')).join('');
}

function normalizeVerifyCode(raw) {
  return String(raw ?? '').trim().toUpperCase().replace(/[^A-Z0-9]/g, '');
}

function randomVerificationCode() {
  const len = VERIFY_CODE_ALPHABET.length;
  const limit = Math.floor(256 / len) * len;
  let out = '';
  const buf = new Uint8Array(16);
  while (out.length < VERIFY_CODE_LENGTH) {
    crypto.getRandomValues(buf);
    for (let i = 0; i < buf.length && out.length < VERIFY_CODE_LENGTH; i++) {
      if (buf[i] < limit) {
        out += VERIFY_CODE_ALPHABET[buf[i] % len];
      }
    }
  }
  return out;
}

function equalSecret(actual, expected) {
  const left = Buffer.from(String(actual ?? ''), 'utf8');
  const right = Buffer.from(String(expected ?? ''), 'utf8');
  return left.length === right.length && timingSafeEqual(left, right);
}

function parseCookies(cookieHeader) {
  const map = new Map();
  for (const part of String(cookieHeader || '').split(';')) {
    const idx = part.indexOf('=');
    if (idx <= 0) continue;
    const key = part.slice(0, idx).trim();
    const val = part.slice(idx + 1).trim();
    if (key) map.set(key, val);
  }
  return map;
}

function makeStateCookie(state) {
  return `${OAUTH_STATE_COOKIE}=${state}; HttpOnly; Secure; SameSite=Lax; Path=/dev-verify; Max-Age=${STATE_TTL_SECONDS}`;
}

function clearStateCookie() {
  return `${OAUTH_STATE_COOKIE}=; HttpOnly; Secure; SameSite=Lax; Path=/dev-verify; Max-Age=0`;
}

async function checkStartRateLimit(env, request) {
  const ip = String(request.headers.get('cf-connecting-ip') || 'unknown').trim();
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(`dev-verify:${ip}`));
  const ipKey = Array.from(new Uint8Array(digest).slice(0, 12), b => b.toString(16).padStart(2, '0')).join('');
  const key = `dev-verify-rl:${ipKey}`;
  const now = seconds();
  try {
    const row = await env.DB.prepare('SELECT value, expires_at FROM runtime_state WHERE key=?').bind(key).first();
    let count = 0;
    let expiresAt = now + START_RATE_LIMIT_WINDOW_SEC;
    if (row && Number(row.expires_at) > now) {
      count = Number.parseInt(String(row.value || '0'), 10) || 0;
      expiresAt = Number(row.expires_at);
    }
    if (count >= START_RATE_LIMIT_MAX) return false;
    await env.DB.prepare(
      'INSERT INTO runtime_state(key,value,expires_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at',
    ).bind(key, String(count + 1), expiresAt).run();
    return true;
  } catch {
    return true;
  }
}

export async function checkGroupMuteCapability(env, qqAccessToken, groupId) {
  try {
    const token = await qqAccessToken(env);
    const res = await fetch(`https://api.sgroup.qq.com/v2/groups/${encodeURIComponent(groupId)}/restrict_chat_setting`, {
      method: 'GET',
      headers: { Authorization: `QQBot ${token}`, 'X-Union-Appid': env.QQ_APP_ID },
      signal: AbortSignal.timeout(8000),
    });
    const text = await res.text().catch(() => '');
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch {}
    if (res.ok) return { ok: true, status: res.status, data };
    return { ok: false, status: res.status, code: data.code ?? null, message: data.message || text.slice(0, 120) };
  } catch (error) {
    return { ok: false, status: null, code: null, message: String(error?.message || error).slice(0, 120) };
  }
}

export async function checkGroupKickCapability(env, qqAccessToken, groupId) {
  try {
    const token = await qqAccessToken(env);
    const res = await fetch(`https://api.sgroup.qq.com/v2/groups/${encodeURIComponent(groupId)}/batch_remove_members`, {
      method: 'POST',
      headers: {
        Authorization: `QQBot ${token}`,
        'X-Union-Appid': env.QQ_APP_ID,
        'content-type': 'application/json',
      },
      body: JSON.stringify({ member_openids: [] }),
      signal: AbortSignal.timeout(8000),
    });
    const text = await res.text().catch(() => '');
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch {}
    const code = data.code ?? data.err_code ?? null;
    if (res.ok) return { ok: true, status: res.status, code, message: data.message || '' };
    if (res.status === 401 || res.status === 403 || KICK_PERMISSION_CODES.has(code)) {
      return { ok: false, status: res.status, code, message: data.message || text.slice(0, 160) };
    }
    if (res.status === 400 || code === 50105002) {
      // Empty member_openids passes permission check and only fails empty-list handling
      return { ok: true, status: res.status, code, message: data.message || '' };
    }
    return { ok: false, status: res.status, code, message: data.message || text.slice(0, 160) };
  } catch (error) {
    return { ok: false, status: null, code: null, message: String(error?.message || error).slice(0, 160) };
  }
}

export async function removeGroupMember(env, qqAccessToken, groupId, memberOpenid) {
  try {
    const token = await qqAccessToken(env);
    const res = await fetch(`https://api.sgroup.qq.com/v2/groups/${encodeURIComponent(groupId)}/batch_remove_members`, {
      method: 'POST',
      headers: {
        Authorization: `QQBot ${token}`,
        'X-Union-Appid': env.QQ_APP_ID,
        'content-type': 'application/json',
      },
      body: JSON.stringify({ member_openids: [memberOpenid] }),
      signal: AbortSignal.timeout(8000),
    });
    const text = await res.text().catch(() => '');
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch {}
    const code = data.code ?? data.err_code ?? null;
    const message = data.message || text.slice(0, 160);
    if (res.ok) {
      const failedList = data.failed_members || data.fail_openids || data.failed_openids || [];
      if (Array.isArray(failedList) && failedList.length > 0) {
        const failedItem = failedList.find(item => item === memberOpenid || item?.member_openid === memberOpenid);
        if (failedItem) {
          const itemCode = typeof failedItem === 'object' ? (failedItem.code ?? failedItem.err_code ?? code) : code;
          const itemMsg = typeof failedItem === 'object' ? (failedItem.message || failedItem.reason || message) : message;
          return {
            ok: false,
            permissionDenied: KICK_PERMISSION_CODES.has(itemCode),
            retryable: false,
            status: res.status,
            code: itemCode,
            message: String(itemMsg || '移除失败').slice(0, 160),
          };
        }
      }
      return { ok: true, permissionDenied: false, retryable: false, status: res.status, code, message };
    }
    const permissionDenied = res.status === 403 || KICK_PERMISSION_CODES.has(code);
    const retryable = !permissionDenied && (res.status === 401 || res.status === 429 || res.status >= 500);
    return { ok: false, permissionDenied, retryable, status: res.status, code, message };
  } catch (error) {
    return {
      ok: false,
      permissionDenied: false,
      retryable: true,
      status: null,
      code: null,
      message: String(error?.message || error).slice(0, 160),
    };
  }
}

export async function setGroupMemberMute(env, qqAccessToken, groupId, memberOpenid, durationSeconds) {
  const call = async (op, expireAt) => {
    const token = await qqAccessToken(env);
    const res = await fetch(`https://api.sgroup.qq.com/v2/groups/${encodeURIComponent(groupId)}/restrict_chat_setting`, {
      method: 'POST',
      headers: {
        Authorization: `QQBot ${token}`,
        'X-Union-Appid': env.QQ_APP_ID,
        'content-type': 'application/json',
      },
      body: JSON.stringify({
        members: [
          {
            op,
            member_openid: memberOpenid,
            mute_expire_at: expireAt,
          },
        ],
      }),
      signal: AbortSignal.timeout(8000),
    });
    const text = await res.text().catch(() => '');
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch {}
    return {
      ok: res.ok,
      status: res.status,
      code: data.code ?? null,
      message: data.message || text.slice(0, 160),
    };
  };

  try {
    if (durationSeconds > 0) {
      const expireAt = formatMuteExpireAt(durationSeconds);
      const first = await call('add', expireAt);
      if (first.ok) return first;
      // Fallback to update if the member is already muted
      if (first.status === 400 && first.code !== 11703) {
        const second = await call('update', expireAt);
        if (second.ok) return second;
      }
      return first;
    }
    return await call('del', '');
  } catch (error) {
    return { ok: false, status: null, code: null, message: String(error?.message || error).slice(0, 160) };
  }
}

async function fetchGroupMutedMembersMap(env, qqAccessToken, groupId) {
  const cap = await checkGroupMuteCapability(env, qqAccessToken, groupId);
  if (!cap.ok) return { ok: false, map: new Map(), error: cap };
  const map = new Map();
  const list = Array.isArray(cap.data?.members) ? cap.data.members : [];
  for (const item of list) {
    if (!item?.member_openid) continue;
    map.set(String(item.member_openid), String(item.username || '').trim().slice(0, 60));
  }
  return { ok: true, map, error: null };
}

async function tryFetchMemberName(env, qqAccessToken, groupId, memberOpenid) {
  const muted = await fetchGroupMutedMembersMap(env, qqAccessToken, groupId);
  if (muted.ok) {
    const name = muted.map.get(String(memberOpenid));
    if (name) return name;
  }
  try {
    const token = await qqAccessToken(env);
    const res = await fetch(
      `https://api.sgroup.qq.com/v2/groups/${encodeURIComponent(groupId)}/members/${encodeURIComponent(memberOpenid)}`,
      {
        headers: { Authorization: `QQBot ${token}`, 'X-Union-Appid': env.QQ_APP_ID },
        signal: AbortSignal.timeout(3000),
      },
    );
    if (!res.ok) return '';
    const data = await res.json().catch(() => ({}));
    return String(data?.username || '').trim().slice(0, 60);
  } catch {
    return '';
  }
}

function formatBjTime(unixSec) {
  const bj = new Date(((unixSec || seconds()) * 1000) + 8 * 3600_000);
  const pad = n => String(n).padStart(2, '0');
  return `${pad(bj.getUTCHours())}:${pad(bj.getUTCMinutes())}:${pad(bj.getUTCSeconds())}`;
}

export async function sendProactiveGroupMessage(env, qqAccessToken, groupId, content, markdownContent = '') {
  try {
    const token = await qqAccessToken(env);
    const endpoint = `https://api.sgroup.qq.com/v2/groups/${encodeURIComponent(groupId)}/messages`;
    const headers = {
      Authorization: `QQBot ${token}`,
      'X-Union-Appid': env.QQ_APP_ID,
      'content-type': 'application/json',
    };
    if (markdownContent) {
      const mdRes = await fetch(endpoint, {
        method: 'POST',
        headers,
        body: JSON.stringify({
          msg_type: 2,
          markdown: { content: markdownContent },
          timestamp: seconds(),
        }),
        signal: AbortSignal.timeout(8000),
      });
      if (mdRes.ok) return { ok: true, mode: 'markdown' };
      const mdErr = await mdRes.text().catch(() => '');
      console.warn(JSON.stringify({ event: 'dev_verify_md_fallback', status: mdRes.status, detail: mdErr.slice(0, 200) }));
      await env.DB.prepare(
        "INSERT INTO runtime_state(key,value,expires_at) VALUES('last-qq-md-error',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at",
      ).bind(JSON.stringify({ at: seconds(), status: mdRes.status, detail: mdErr.slice(0, 240) }), seconds() + 3600).run().catch(() => {});
    }
    const res = await fetch(endpoint, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        msg_type: 0,
        content,
        timestamp: seconds(),
      }),
      signal: AbortSignal.timeout(8000),
    });
    const text = await res.text().catch(() => '');
    if (!res.ok) {
      console.warn(JSON.stringify({ event: 'dev_verify_qq_msg_failed', status: res.status, detail: text.slice(0, 200) }));
      return { ok: false, mode: 'text' };
    }
    return { ok: true, mode: 'text' };
  } catch (error) {
    console.warn(JSON.stringify({ event: 'dev_verify_qq_msg_error', error: String(error?.message || error).slice(0, 160) }));
    return { ok: false, mode: 'error' };
  }
}

async function issueVerificationCode(env, groupId, memberOpenid, memberName = '') {
  const now = seconds();
  const expiresAt = now + CODE_TTL_SECONDS;
  await env.DB.prepare("UPDATE dev_verifications SET status='expired' WHERE group_id=? AND member_openid=? AND status='pending'")
    .bind(groupId, memberOpenid).run().catch(() => {});

  for (let i = 0; i < 8; i++) {
    const code = randomVerificationCode();
    const res = await env.DB.prepare(
      `INSERT OR IGNORE INTO dev_verifications(code,group_id,member_openid,member_name,status,created,expires_at)
       VALUES(?,?,?,?,'pending',?,?)`,
    ).bind(code, groupId, memberOpenid, memberName || null, now, expiresAt).run();
    if (res?.meta?.changes) return code;
  }
  throw new Error('Failed to allocate unique verification code');
}

export async function handleDevGroupMemberJoin(env, { qqAccessToken }, groupId, memberOpenid, joinTs = 0) {
  if (!groupId || !memberOpenid) return;
  const dedupBucket = joinTs || Math.floor(seconds() / 30);
  const guard = await env.DB.prepare("INSERT OR IGNORE INTO runtime_state(key,value,expires_at) VALUES(?,'1',?)")
    .bind(`dev-join:${groupId}:${memberOpenid}:${dedupBucket}`, seconds() + 180).run().catch(() => null);
  if (!guard?.meta?.changes) return;

  const existing = await env.DB.prepare(
    "SELECT github_login, status FROM dev_verifications WHERE group_id=? AND member_openid=? AND status IN ('verified','manual') ORDER BY verified_at DESC LIMIT 1",
  ).bind(groupId, memberOpenid).first().catch(() => null);
  if (existing) {
    const who = existing.github_login ? `（GitHub: @${existing.github_login}）` : '';
    const mentionTag = `<qqbot-at-user id="${memberOpenid}" />`;
    await sendProactiveGroupMessage(
      env,
      qqAccessToken,
      groupId,
      `欢迎已验证开发者${who}回到 MaaPetit 开发群！`,
      `${mentionTag} 欢迎已验证开发者${who}回到 MaaPetit 开发群！`,
    );
    return;
  }

  const muteResult = await setGroupMemberMute(env, qqAccessToken, groupId, memberOpenid, DEFAULT_MUTE_SECONDS);
  if (!muteResult.ok) {
    console.warn(JSON.stringify({
      event: 'dev_verify_mute_failed',
      group: groupId,
      status: muteResult.status,
      code: muteResult.code,
      message: muteResult.message,
    }));
  }

  const memberName = await tryFetchMemberName(env, qqAccessToken, groupId, memberOpenid);
  const code = await issueVerificationCode(env, groupId, memberOpenid, memberName);
  const joinTimeLabel = formatBjTime(joinTs || seconds());
  const mentionTag = `<qqbot-at-user id="${memberOpenid}" />`;
  const plainGreeting = memberName
    ? `欢迎 ${memberName} 加入 MaaPetit 开发群！`
    : `欢迎 ${joinTimeLabel} 新入群的成员加入 MaaPetit 开发群！`;
  const verifyUrl = `${VERIFY_BASE_URL}/dev-verify?code=${code}`;
  const commonBody = [
    '为维护技术开发与代码贡献环境，新成员入群后将先进入禁言状态，请在 5 分钟内完成 GitHub 开发者身份验证，通过后自动解除禁言；超时未通过将自动移出本群。',
    '',
    '请点击下方专属验证链接登录 GitHub（或打开群公告验证页手动输入验证码）：',
    `验证链接：${verifyUrl}`,
    `专属验证码：${code}（5 分钟内有效，超时未通过将自动移出，请核对是发给你的这条消息）`,
    '',
    '※ 仅申请 GitHub 公开资料只读权限；日常使用问题请移步用户 1 群（1131051992）/ 2 群（1139251633）/ 3 群（1129074063）。',
  ];
  const plainPrompt = [plainGreeting, ...commonBody].join('\n');
  const mdPrompt = [`${mentionTag} 欢迎加入 MaaPetit 开发群！`, ...commonBody].join('\n');

  await sendProactiveGroupMessage(env, qqAccessToken, groupId, plainPrompt, mdPrompt);
}

export async function handleDevGroupMemberLeave(env, groupId, memberOpenid) {
  if (!groupId || !memberOpenid) return;
  await env.DB.prepare(
    "UPDATE dev_verifications SET status='left', reason='成员已离开本群' WHERE group_id=? AND member_openid=? AND status IN ('pending','rejected')",
  ).bind(groupId, memberOpenid).run().catch(() => {});
}

export async function sweepExpiredDevVerifications(env, { qqAccessToken }, { targetGroupId = null, force = false } = {}) {
  const now = seconds();
  const cutoff = now - VERIFY_TIMEOUT_SECONDS;
  const probe = await env.DB.prepare(
    `SELECT 1 AS ok
     FROM dev_verifications dv
     JOIN subscriptions s ON s.group_id = dv.group_id
     WHERE s.enabled = 1
       AND s.dev_verify = 1
       AND dv.status IN ('pending', 'rejected')
       AND dv.created <= ?
       AND (? IS NULL OR dv.group_id = ?)
     LIMIT 1`,
  ).bind(cutoff, targetGroupId, targetGroupId).first().catch(() => null);
  if (!probe) return { checked: 0, kicked: 0, skipped: 0, permissionError: null };

  const lease = crypto.randomUUID();
  if (!force) {
    const acquired = await env.DB.prepare(
      `INSERT INTO runtime_state(key,value,expires_at) VALUES('dev-kick-lock',?,?)
       ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at WHERE expires_at<?`,
    ).bind(lease, now + 60, now).run().catch(() => null);
    if (!acquired?.meta?.changes) return { checked: 0, kicked: 0, skipped: 0, permissionError: null };
  }

  let checked = 0;
  let kicked = 0;
  let skipped = 0;
  let permissionError = null;
  const kickedByGroup = new Map();
  const blockedGroups = new Set();
  const mutedMapByGroup = new Map();

  try {
    const rowsRes = await env.DB.prepare(
      `SELECT dv.code, dv.group_id, dv.member_openid, dv.member_name, dv.status, dv.created
       FROM dev_verifications dv
       JOIN subscriptions s ON s.group_id = dv.group_id
       WHERE s.enabled = 1
         AND s.dev_verify = 1
         AND dv.status IN ('pending', 'rejected')
         AND dv.created <= ?
         AND (? IS NULL OR dv.group_id = ?)
       ORDER BY dv.created ASC
       LIMIT 15`,
    ).bind(cutoff, targetGroupId, targetGroupId).all();

    const rows = rowsRes?.results || [];
    const seenMembers = new Set();

    for (const row of rows) {
      const memberKey = `${row.group_id}:${row.member_openid}`;
      if (seenMembers.has(memberKey)) {
        await env.DB.prepare(
          "UPDATE dev_verifications SET status='expired', reason='重复待验证记录已归并' WHERE code=? AND status IN ('pending','rejected')",
        ).bind(row.code).run().catch(() => {});
        continue;
      }
      seenMembers.add(memberKey);

      if (blockedGroups.has(row.group_id)) continue;

      // Safety 1: never kick anyone who has already verified or been manually unmuted in this group
      const alreadyVerified = await env.DB.prepare(
        "SELECT 1 AS ok FROM dev_verifications WHERE group_id=? AND member_openid=? AND status IN ('verified','manual') LIMIT 1",
      ).bind(row.group_id, row.member_openid).first().catch(() => null);
      if (alreadyVerified) {
        await env.DB.prepare(
          "UPDATE dev_verifications SET status='expired', reason='成员已通过其他验证记录' WHERE group_id=? AND member_openid=? AND status IN ('pending','rejected')",
        ).bind(row.group_id, row.member_openid).run().catch(() => {});
        continue;
      }

      // Safety 2: fetch live QQ mute list for this group; fail-safe if unavailable, and NEVER kick anyone
      // who is no longer muted (e.g., manually unmuted by the group owner/admin directly in QQ).
      if (!mutedMapByGroup.has(row.group_id)) {
        const liveMuted = await fetchGroupMutedMembersMap(env, qqAccessToken, row.group_id);
        mutedMapByGroup.set(row.group_id, liveMuted);
      }
      const liveMuted = mutedMapByGroup.get(row.group_id);
      if (!liveMuted?.ok) {
        blockedGroups.add(row.group_id);
        console.warn(JSON.stringify({
          event: 'dev_verify_mute_list_unavailable',
          group: row.group_id,
          status: liveMuted?.error?.status ?? null,
          code: liveMuted?.error?.code ?? null,
        }));
        continue;
      }
      if (!liveMuted.map.has(String(row.member_openid))) {
        skipped += 1;
        await env.DB.prepare(
          "UPDATE dev_verifications SET status='manual', reason='检测到已不在禁言列表（管理员手动解禁或已离群），跳过移出', verified_at=? WHERE group_id=? AND member_openid=? AND status IN ('pending','rejected')",
        ).bind(seconds(), row.group_id, row.member_openid).run().catch(() => {});
        console.log(JSON.stringify({ event: 'dev_verify_skip_unmuted', group: row.group_id, code: row.code }));
        continue;
      }

      if (!force) {
        const backoff = await env.DB.prepare('SELECT expires_at FROM runtime_state WHERE key=?')
          .bind(`dev-kick-perm-backoff:${row.group_id}`).first().catch(() => null);
        if (backoff && backoff.expires_at > now) {
          blockedGroups.add(row.group_id);
          continue;
        }
      }

      checked += 1;
      const res = await removeGroupMember(env, qqAccessToken, row.group_id, row.member_openid);
      if (res.ok) {
        await env.DB.prepare(
          "UPDATE dev_verifications SET status='kicked', reason='超过 5 分钟未完成开发者验证，已自动移出' WHERE group_id=? AND member_openid=? AND status IN ('pending','rejected')",
        ).bind(row.group_id, row.member_openid).run().catch(() => {});
        kicked += 1;
        const list = kickedByGroup.get(row.group_id) || [];
        list.push(row.member_name || row.code);
        kickedByGroup.set(row.group_id, list);
        console.log(JSON.stringify({ event: 'dev_verify_member_kicked', group: row.group_id, code: row.code }));
      } else if (res.permissionDenied) {
        blockedGroups.add(row.group_id);
        permissionError = { group: row.group_id, code: res.code, status: res.status, message: res.message };
        await env.DB.batch([
          env.DB.prepare(
            "INSERT INTO runtime_state(key,value,expires_at) VALUES('last-dev-kick-error',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at",
          ).bind(JSON.stringify({ at: seconds(), ...permissionError }), seconds() + 86400),
          env.DB.prepare(
            'INSERT INTO runtime_state(key,value,expires_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at',
          ).bind(`dev-kick-perm-backoff:${row.group_id}`, String(res.code ?? res.status ?? 'perm'), seconds() + 300),
        ]).catch(() => {});
        console.warn(JSON.stringify({ event: 'dev_verify_kick_permission_denied', ...permissionError }));
      } else if (res.retryable) {
        console.warn(JSON.stringify({
          event: 'dev_verify_kick_retryable',
          group: row.group_id,
          code: row.code,
          status: res.status,
          codeNum: res.code,
          message: res.message,
        }));
      } else {
        skipped += 1;
        const reason = `自动移出跳过（code=${res.code ?? res.status}：${res.message || '可能已退群或无权操作'}）`.slice(0, 180);
        await env.DB.prepare(
          "UPDATE dev_verifications SET status='kick_skipped', reason=? WHERE group_id=? AND member_openid=? AND status IN ('pending','rejected')",
        ).bind(reason, row.group_id, row.member_openid).run().catch(() => {});
        console.warn(JSON.stringify({
          event: 'dev_verify_kick_skipped',
          group: row.group_id,
          code: row.code,
          status: res.status,
          codeNum: res.code,
          message: res.message,
        }));
      }
    }

    for (const [groupId, items] of kickedByGroup.entries()) {
      const notice = `⏱️ 已有 ${items.length} 名新成员超过 5 分钟未完成开发者验证，已自动移出本群。`;
      await sendProactiveGroupMessage(env, qqAccessToken, groupId, notice);
    }

    return { checked, kicked, skipped, permissionError };
  } finally {
    if (!force) {
      await env.DB.prepare("DELETE FROM runtime_state WHERE key='dev-kick-lock' AND value=?").bind(lease).run().catch(() => {});
    }
  }
}

export async function manualUnmuteByCode(env, { qqAccessToken }, groupId, rawCode) {
  const code = normalizeVerifyCode(rawCode);
  if (!VERIFY_CODE_RE.test(code)) {
    return '验证码格式不正确，请输入 10 位验证码（用法：@机器人 手动解禁 验证码 绑定码）。';
  }
  const row = await env.DB.prepare('SELECT * FROM dev_verifications WHERE code=? AND group_id=?').bind(code, groupId).first();
  if (!row) return `未在本群找到验证码 ${code} 对应的入群记录。`;

  const unmute = await setGroupMemberMute(env, qqAccessToken, groupId, row.member_openid, 0);
  if (!unmute.ok) {
    return `解除禁言失败（code=${unmute.code ?? unmute.status}）：${unmute.message || '请确认机器人是本群管理员'}。`;
  }
  await env.DB.prepare(
    "UPDATE dev_verifications SET status='manual', reason='管理员手动解禁', verified_at=? WHERE code=?",
  ).bind(seconds(), code).run();
  const label = row.member_name ? `${row.member_name}（验证码 ${code}）` : `验证码 ${code} 对应成员`;
  return `已为 ${label} 手动解除禁言并标记为已通过。`;
}

async function githubApiGet(path, accessToken) {
  const res = await fetch(`https://api.github.com${path}`, {
    headers: {
      Authorization: `Bearer ${accessToken}`,
      Accept: 'application/vnd.github+json',
      'User-Agent': 'MaaPetit-Dev-Verify/1.0',
      'X-GitHub-Api-Version': '2022-11-28',
    },
    signal: AbortSignal.timeout(10000),
  });
  if (!res.ok) {
    const err = await res.text().catch(() => '');
    throw new Error(`GitHub API ${path} failed (${res.status}): ${err.slice(0, 120)}`);
  }
  return await res.json();
}

async function evaluateGithubDeveloper(accessToken) {
  const user = await githubApiGet('/user', accessToken);
  const githubId = String(user?.id ?? '');
  const login = String(user?.login ?? '').trim();
  if (!githubId || !login) throw new Error('未能读取 GitHub 账号基本信息');

  const createdMs = Date.parse(user.created_at || '');
  const accountAgeDays = Number.isFinite(createdMs)
    ? Math.max(0, Math.floor((Date.now() - createdMs) / 86400_000))
    : 0;
  const publicRepos = Number(user.public_repos || 0);

  let originalPublicRepos = 0;
  try {
    const repos = await githubApiGet(`/users/${encodeURIComponent(login)}/repos?per_page=30&sort=updated&type=owner`, accessToken);
    if (Array.isArray(repos)) {
      originalPublicRepos = repos.filter(r => r && !r.fork).length;
    }
  } catch {}

  let recentPublicDevEvents = 0;
  try {
    const events = await githubApiGet(`/users/${encodeURIComponent(login)}/events/public?per_page=15`, accessToken);
    if (Array.isArray(events)) {
      const cutoff = Date.now() - RECENT_EVENT_WINDOW_DAYS * 86400_000;
      recentPublicDevEvents = events.filter(ev => {
        if (!ev || !DEV_EVENT_TYPES.has(ev.type)) return false;
        const ts = Date.parse(ev.created_at || '');
        return Number.isFinite(ts) && ts >= cutoff;
      }).length;
    }
  } catch {}

  const meetsBaseActivity = originalPublicRepos >= 1 || publicRepos >= 2 || recentPublicDevEvents >= 1;
  const meetsBaseRule = accountAgeDays >= MIN_ACCOUNT_AGE_DAYS && meetsBaseActivity;

  let contributedToMaa = false;
  if (!meetsBaseRule) {
    for (const repo of ['architect9331/MaaPetit', 'architect9331/MaaNikki']) {
      try {
        const q = encodeURIComponent(`author:${login} repo:${repo}`);
        const search = await githubApiGet(`/search/issues?q=${q}&per_page=1`, accessToken);
        if (Number(search?.total_count || 0) > 0) {
          contributedToMaa = true;
          break;
        }
      } catch {}
    }
  }

  const passed = meetsBaseRule || contributedToMaa;
  const reasons = [];
  if (contributedToMaa) {
    reasons.push('曾在 MaaPetit / MaaNikki 仓库提交过 Issue 或 PR（自动豁免）');
  } else if (passed) {
    reasons.push(`账号注册 ${accountAgeDays} 天`);
    if (originalPublicRepos >= 1) reasons.push(`拥有 ${originalPublicRepos} 个非 Fork 公开仓库`);
    else if (publicRepos >= 2) reasons.push(`拥有 ${publicRepos} 个公开仓库`);
    if (recentPublicDevEvents >= 1) reasons.push(`近 ${RECENT_EVENT_WINDOW_DAYS} 天有 ${recentPublicDevEvents} 条公开开发活动`);
  } else {
    if (accountAgeDays < MIN_ACCOUNT_AGE_DAYS) {
      reasons.push(`GitHub 账号注册仅 ${accountAgeDays} 天（需满 ${MIN_ACCOUNT_AGE_DAYS} 天）`);
    }
    if (!meetsBaseActivity) {
      reasons.push('未检测到非 Fork 公开仓库、≥2 个公开仓库或近半年公开开发活动');
    }
  }

  return {
    githubId,
    login,
    accountAgeDays,
    publicRepos,
    originalPublicRepos,
    recentPublicDevEvents,
    contributedToMaa,
    passed,
    summary: reasons.join('；'),
  };
}

function renderPage({ title, badge, badgeTone = 'info', heading, bodyHtml, status = 200, headers = {} }) {
  const toneColors = {
    info: { bg: '#e8f1ff', fg: '#1d4ed8' },
    success: { bg: '#e6f7ee', fg: '#15803d' },
    warn: { bg: '#fef3c7', fg: '#b45309' },
    error: { bg: '#fee2e2', fg: '#b91c1c' },
  };
  const tone = toneColors[badgeTone] || toneColors.info;
  const html = `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>${escapeHtml(title)}</title>
  <style>
    :root { color-scheme: light dark; }
    * { box-sizing: border-box; }
    body {
      margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
      padding: 20px; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: #f4f7fb; color: #1f2937;
    }
    @media (prefers-color-scheme: dark) {
      body { background: #0f172a; color: #e5e7eb; }
      .card { background: #1e293b !important; border-color: #334155 !important; box-shadow: 0 12px 32px rgba(0,0,0,.35) !important; }
      .muted { color: #94a3b8 !important; }
      .box { background: #0f172a !important; border-color: #334155 !important; }
      input { background: #0f172a !important; color: #f8fafc !important; border-color: #475569 !important; }
    }
    .card {
      width: 100%; max-width: 460px; background: #ffffff; border: 1px solid #e2e8f0;
      border-radius: 16px; padding: 28px 24px; box-shadow: 0 10px 30px rgba(15, 23, 42, 0.08);
    }
    .badge {
      display: inline-block; font-size: 12px; font-weight: 600; padding: 4px 10px;
      border-radius: 999px; background: ${tone.bg}; color: ${tone.fg}; margin-bottom: 12px;
    }
    h1 { margin: 0 0 10px; font-size: 21px; line-height: 1.35; }
    p { margin: 0 0 12px; font-size: 14px; line-height: 1.65; }
    .muted { color: #64748b; font-size: 13px; }
    .box {
      background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 12px;
      padding: 12px 14px; margin: 14px 0; font-size: 13px; line-height: 1.7;
    }
    .box ul { margin: 6px 0 0; padding-left: 18px; }
    label { display: block; font-size: 13px; font-weight: 600; margin: 14px 0 6px; }
    input[type="text"] {
      width: 100%; padding: 12px 14px; font-size: 19px; letter-spacing: 3px; text-align: center;
      font-weight: 700; text-transform: uppercase; border: 1.5px solid #cbd5e1; border-radius: 10px; outline: none;
    }
    input[type="text"]:focus { border-color: #2563eb; box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.15); }
    button, .btn {
      display: inline-block; width: 100%; margin-top: 14px; padding: 12px 16px;
      border: 0; border-radius: 10px; background: #24292f; color: #ffffff;
      font-size: 15px; font-weight: 600; text-align: center; text-decoration: none; cursor: pointer;
    }
    button:hover, .btn:hover { opacity: 0.92; }
    .code-pill {
      display: inline-block; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-weight: 700; padding: 2px 8px; border-radius: 6px; background: rgba(37, 99, 235, 0.12);
    }
    .footer { margin-top: 18px; text-align: center; font-size: 12px; color: #94a3b8; }
  </style>
</head>
<body>
  <main class="card">
    <span class="badge">${escapeHtml(badge)}</span>
    <h1>${escapeHtml(heading)}</h1>
    ${bodyHtml}
    <div class="footer">MaaPetit 开发群（1136899996） · 日常使用交流请进用户 1 群 1131051992 / 2 群 1139251633 / 3 群 1129074063</div>
  </main>
</body>
</html>`;
  return new Response(html, {
    status,
    headers: {
      'content-type': 'text/html; charset=utf-8',
      'cache-control': 'no-store',
      'X-Frame-Options': 'DENY',
      'X-Content-Type-Options': 'nosniff',
      'Referrer-Policy': 'no-referrer',
      'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
      ...headers,
    },
  });
}

function renderIndexPage(prefillCode = '', errorMsg = '', status = 200) {
  const cleanCode = normalizeVerifyCode(prefillCode).slice(0, VERIFY_CODE_LENGTH);
  const errHtml = errorMsg
    ? `<div class="box" style="border-color:#fca5a5;color:#b91c1c;">${escapeHtml(errorMsg)}</div>`
    : '';
  return renderPage({
    title: 'MaaPetit 开发群 · GitHub 开发者验证',
    badge: '开发群入群验证',
    badgeTone: 'info',
    heading: 'GitHub 开发者身份验证',
    status,
    bodyHtml: `
      <p>输入机器人 <strong>Arc9332</strong> 在开发群内发送给你的 10 位入群验证码，并通过 GitHub 授权完成校验，通过后将自动解除禁言。<strong>入群后 5 分钟内未完成验证将自动移出开发群。</strong></p>
      ${errHtml}
      <form method="POST" action="/dev-verify/start">
        <label for="code">10 位入群验证码</label>
        <input id="code" name="code" type="text" autocomplete="off" spellcheck="false" pattern="[A-Za-z0-9]{10}" maxlength="10" placeholder="A2B3C4D5E6" value="${escapeHtml(cleanCode)}" required autofocus />
        <button type="submit">使用 GitHub 登录并验证</button>
      </form>
      <div class="box">
        <strong>通过条件（满足以下即可自动解禁）：</strong>
        <ul>
          <li>GitHub 账号注册满 <strong>${MIN_ACCOUNT_AGE_DAYS} 天</strong></li>
          <li>满足任一活跃度要求：拥有至少 <strong>1 个非 Fork 公开仓库</strong>（或公开仓库 ≥ 2），或近半年有公开提交 / PR / Issue 记录</li>
          <li>曾在 <strong>MaaPetit / MaaNikki</strong> 提过 Issue 或 PR 的贡献者直接豁免通过</li>
        </ul>
      </div>
      <p class="muted">隐私说明：仅申请 <code>read:user</code> 公开资料只读权限，不会读取私有仓库或申请任何写入权限；每个 GitHub 账号限验证 1 名群成员。</p>
    `,
  });
}

export async function handleDevVerifyRequest(request, env, { qqAccessToken }) {
  const url = new URL(request.url);
  const path = url.pathname.replace(/\/+$/, '') || '/';

  if (request.method === 'GET' && path === '/dev-verify') {
    return renderIndexPage(url.searchParams.get('code') || '');
  }

  if (path === '/dev-verify/start') {
    if (request.method !== 'POST') {
      return new Response('Method Not Allowed', {
        status: 405,
        headers: { Allow: 'POST', 'Cache-Control': 'no-store' },
      });
    }
    if (!await checkStartRateLimit(env, request)) {
      return renderPage({
        title: '请求过于频繁 · MaaPetit 开发群',
        badge: '频率限制',
        badgeTone: 'warn',
        heading: '验证请求过于频繁',
        bodyHtml: '<p>短时间内尝试次数过多，请稍等几分钟后再试。</p>',
        status: 429,
      });
    }
    const form = await request.formData().catch(() => null);
    const code = normalizeVerifyCode(form ? form.get('code') : '');
    if (!VERIFY_CODE_RE.test(code)) {
      return renderIndexPage(code, '请输入有效的 10 位入群验证码。', 400);
    }
    const row = await env.DB.prepare('SELECT * FROM dev_verifications WHERE code=?').bind(code).first();
    const isActivePending = Boolean(
      row && (row.status === 'pending' || row.status === 'rejected') && Number(row.expires_at) >= seconds(),
    );
    if (!isActivePending) {
      return renderIndexPage('', '验证码无效、已过期或已使用，请核对开发群内机器人发送的最新 10 位验证码，或联系群主处理。', 400);
    }

    const clientId = String(env.GITHUB_OAUTH_CLIENT_ID || '').trim();
    const clientSecret = String(env.GITHUB_OAUTH_CLIENT_SECRET || '').trim();
    if (!clientId || !clientSecret) {
      return renderPage({
        title: '服务未配置 · MaaPetit 开发群',
        badge: '配置缺失',
        badgeTone: 'error',
        heading: 'GitHub OAuth 尚未配置',
        bodyHtml: '<p>验证服务缺少 GitHub OAuth 凭据，请联系群主检查 Worker Secrets。</p>',
        status: 503,
      });
    }

    const state = randomHex(20);
    await env.DB.prepare(
      'INSERT INTO runtime_state(key,value,expires_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at',
    ).bind(`gh-oauth:${state}`, JSON.stringify({ code }), seconds() + STATE_TTL_SECONDS).run();

    const authUrl = new URL('https://github.com/login/oauth/authorize');
    authUrl.searchParams.set('client_id', clientId);
    authUrl.searchParams.set('redirect_uri', CALLBACK_URL);
    authUrl.searchParams.set('scope', 'read:user');
    authUrl.searchParams.set('state', state);
    return new Response(null, {
      status: 302,
      headers: {
        Location: authUrl.toString(),
        'Set-Cookie': makeStateCookie(state),
        'Cache-Control': 'no-store',
      },
    });
  }

  if (request.method === 'GET' && path === '/dev-verify/callback') {
    const clearCookieHeaders = { 'Set-Cookie': clearStateCookie() };
    const oauthError = url.searchParams.get('error');
    if (oauthError) {
      return renderPage({
        title: '授权已取消 · MaaPetit 开发群',
        badge: '授权取消',
        badgeTone: 'warn',
        heading: '未完成 GitHub 登录授权',
        bodyHtml: `
          <p>GitHub 返回：<code>${escapeHtml(oauthError)}</code>。如需重新验证，请返回验证首页重新输入验证码。</p>
          <a class="btn" href="/dev-verify">返回重新验证</a>
        `,
        headers: clearCookieHeaders,
      });
    }

    const oauthCode = String(url.searchParams.get('code') || '').trim();
    const state = String(url.searchParams.get('state') || '').trim();
    const cookies = parseCookies(request.headers.get('cookie'));
    const cookieState = String(cookies.get(OAUTH_STATE_COOKIE) || '').trim();
    if (!oauthCode || !/^[0-9a-f]{32,64}$/i.test(state) || !cookieState || !equalSecret(cookieState, state)) {
      return renderPage({
        title: '无效请求 · MaaPetit 开发群',
        badge: '参数异常',
        badgeTone: 'error',
        heading: '验证回调参数无效或会话不匹配',
        bodyHtml: '<p>请在同一浏览器中重新发起验证，不要跨浏览器或重复刷新回调链接。</p><a class="btn" href="/dev-verify">返回验证页</a>',
        status: 400,
        headers: clearCookieHeaders,
      });
    }

    const stateKey = `gh-oauth:${state}`;
    const stateRow = await env.DB.prepare('SELECT value, expires_at FROM runtime_state WHERE key=?').bind(stateKey).first();
    await env.DB.prepare('DELETE FROM runtime_state WHERE key=?').bind(stateKey).run().catch(() => {});
    if (!stateRow || stateRow.expires_at < seconds()) {
      return renderPage({
        title: '链接已过期 · MaaPetit 开发群',
        badge: '会话过期',
        badgeTone: 'warn',
        heading: '本次登录验证会话已过期',
        bodyHtml: '<p>授权会话有效期为 5 分钟，请返回重新输入 10 位验证码再次验证。</p><a class="btn" href="/dev-verify">重新验证</a>',
        status: 400,
        headers: clearCookieHeaders,
      });
    }

    let verifyCode = '';
    try { verifyCode = JSON.parse(stateRow.value)?.code || ''; } catch {}
    const row = verifyCode
      ? await env.DB.prepare('SELECT * FROM dev_verifications WHERE code=?').bind(verifyCode).first()
      : null;
    if (!row || ['expired', 'kicked', 'left', 'kick_skipped'].includes(row.status) || row.expires_at < seconds()) {
      return renderPage({
        title: '验证码失效 · MaaPetit 开发群',
        badge: '验证码失效',
        badgeTone: 'warn',
        heading: '入群验证码已失效',
        bodyHtml: '<p>该验证码已超过 5 分钟有效期或成员已移出开发群，请重新进群获取新验证码或联系群主处理。</p>',
        status: 400,
        headers: clearCookieHeaders,
      });
    }

    let accessToken = '';
    try {
      const tokenRes = await fetch('https://github.com/login/oauth/access_token', {
        method: 'POST',
        headers: {
          Accept: 'application/json',
          'content-type': 'application/json',
          'User-Agent': 'MaaPetit-Dev-Verify/1.0',
        },
        body: JSON.stringify({
          client_id: env.GITHUB_OAUTH_CLIENT_ID,
          client_secret: env.GITHUB_OAUTH_CLIENT_SECRET,
          code: oauthCode,
          redirect_uri: CALLBACK_URL,
        }),
        signal: AbortSignal.timeout(10000),
      });
      const tokenData = await tokenRes.json();
      accessToken = String(tokenData?.access_token || '').trim();
      if (!accessToken) {
        throw new Error(tokenData?.error_description || tokenData?.error || '未获取到 access_token');
      }
    } catch (error) {
      return renderPage({
        title: 'GitHub 授权失败 · MaaPetit 开发群',
        badge: '授权失败',
        badgeTone: 'error',
        heading: '无法完成 GitHub 授权换取令牌',
        bodyHtml: `<p>${escapeHtml(error?.message || '网络波动，请稍后重试。')}</p><a class="btn" href="/dev-verify?code=${escapeHtml(verifyCode)}">重试验证</a>`,
        status: 502,
        headers: clearCookieHeaders,
      });
    }

    let evalResult;
    try {
      evalResult = await evaluateGithubDeveloper(accessToken);
    } catch (error) {
      return renderPage({
        title: '读取资料失败 · MaaPetit 开发群',
        badge: '读取失败',
        badgeTone: 'error',
        heading: '读取 GitHub 资料时出错',
        bodyHtml: `<p>${escapeHtml(error?.message || '请稍后重试。')}</p><a class="btn" href="/dev-verify?code=${escapeHtml(verifyCode)}">重试验证</a>`,
        status: 502,
        headers: clearCookieHeaders,
      });
    }

    const dupGithub = await env.DB.prepare(
      "SELECT member_openid FROM dev_verifications WHERE group_id=? AND github_id=? AND status='verified' AND member_openid<>? LIMIT 1",
    ).bind(row.group_id, evalResult.githubId, row.member_openid).first();
    if (dupGithub) {
      await env.DB.prepare(
        "UPDATE dev_verifications SET status='rejected', github_id=?, github_login=?, reason=? WHERE code=?",
      ).bind(evalResult.githubId, evalResult.login, '该 GitHub 账号已绑定开发群内其他成员', verifyCode).run();
      return renderPage({
        title: '账号已被绑定 · MaaPetit 开发群',
        badge: '验证未通过',
        badgeTone: 'error',
        heading: '该 GitHub 账号已验证过其他群成员',
        bodyHtml: `
          <p>GitHub 账号 <strong>@${escapeHtml(evalResult.login)}</strong> 已在当前开发群绑定了其他成员。为防止代验证，每个 GitHub 账号仅限解封 1 名成员。</p>
          <p class="muted">如系本人换号，请联系群主并提供验证码 <span class="code-pill">${escapeHtml(verifyCode)}</span> 人工处理。</p>
        `,
        status: 403,
        headers: clearCookieHeaders,
      });
    }

    if (!evalResult.passed) {
      await env.DB.prepare(
        "UPDATE dev_verifications SET status='rejected', github_id=?, github_login=?, reason=? WHERE code=?",
      ).bind(evalResult.githubId, evalResult.login, evalResult.summary, verifyCode).run();
      return renderPage({
        title: '暂未满足开发者门槛 · MaaPetit 开发群',
        badge: '验证未通过',
        badgeTone: 'warn',
        heading: '暂未满足开发群自动解禁条件',
        bodyHtml: `
          <p>已检测到你的 GitHub 账号：<strong>@${escapeHtml(evalResult.login)}</strong></p>
          <div class="box">
            <strong>未通过原因：</strong>
            <p style="margin:6px 0 0;">${escapeHtml(evalResult.summary)}</p>
          </div>
          <p>如果你主要想咨询软件用法、反馈使用问题或日常闲聊，欢迎直接加入 <strong>用户 QQ 群：1131051992（1 群）/ 1139251633（2 群）/ 1129074063（3 群）</strong>。</p>
          <p class="muted">如果你是真实开发者（例如代码都在私有库/公司内网），请尽快在入群 5 分钟内将验证码 <span class="code-pill">${escapeHtml(verifyCode)}</span> 与你的 GitHub 账号发给群主人工解禁（超时未通过将自动移出）；若刚刚公开了仓库，也可以点击下方按钮立即重试。</p>
          <a class="btn" href="/dev-verify?code=${escapeHtml(verifyCode)}">重新检查</a>
        `,
        status: 403,
        headers: clearCookieHeaders,
      });
    }

    const unmute = await setGroupMemberMute(env, qqAccessToken, row.group_id, row.member_openid, 0);
    await env.DB.prepare(
      "UPDATE dev_verifications SET status='verified', github_id=?, github_login=?, reason=?, verified_at=? WHERE code=?",
    ).bind(evalResult.githubId, evalResult.login, evalResult.summary, seconds(), verifyCode).run();

    if (!unmute.ok) {
      console.warn(JSON.stringify({
        event: 'dev_verify_unmute_failed',
        group: row.group_id,
        status: unmute.status,
        code: unmute.code,
        message: unmute.message,
      }));
      return renderPage({
        title: '验证通过 · 等待管理员解禁',
        badge: 'GitHub 已通过',
        badgeTone: 'warn',
        heading: 'GitHub 开发者验证已通过',
        bodyHtml: `
          <p>GitHub 账号 <strong>@${escapeHtml(evalResult.login)}</strong> 校验通过（${escapeHtml(evalResult.summary)}）。</p>
          <div class="box">
            自动解除禁言时 QQ 接口返回异常（${escapeHtml(unmute.message || `HTTP ${unmute.status}`)}），通常是因为机器人尚未被设为群管理员。请将本页截图或验证码 <span class="code-pill">${escapeHtml(verifyCode)}</span> 发给群主即可秒解。
          </div>
        `,
        headers: clearCookieHeaders,
      });
    }

    const who = row.member_name ? `${row.member_name}（GitHub: @${evalResult.login}）` : `GitHub @${evalResult.login}`;
    const mentionTag = `<qqbot-at-user id="${row.member_openid}" />`;
    await sendProactiveGroupMessage(
      env,
      qqAccessToken,
      row.group_id,
      `✅ 新成员 ${who} 已通过 GitHub 开发者验证，禁言已自动解除，欢迎参与开发交流！`,
      `✅ ${mentionTag}（GitHub: @${evalResult.login}）已通过开发者验证，禁言已自动解除，欢迎参与开发交流！`,
    );

    return renderPage({
      title: '验证成功 · MaaPetit 开发群',
      badge: '验证通过 · 已自动解禁',
      badgeTone: 'success',
      heading: '欢迎加入 MaaPetit 开发群！',
      bodyHtml: `
        <p>GitHub 账号 <strong>@${escapeHtml(evalResult.login)}</strong> 已通过开发者身份校验，你的群禁言已自动解除，现在可以返回 QQ 正常发言了。</p>
        <div class="box">
          <strong>校验摘要：</strong>
          <p style="margin:6px 0 0;">${escapeHtml(evalResult.summary)}</p>
        </div>
      `,
      headers: clearCookieHeaders,
    });
  }

  return new Response('Not Found', { status: 404 });
}
