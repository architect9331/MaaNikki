import { sendProactiveGroupMessage, setGroupMemberMute } from './dev_verify.js';

const seconds = () => Math.floor(Date.now() / 1000);

export const LINK_GUARD_WHITELIST = [
  'maapetit.com',
  'maanikki.cn',
  'github.com',
  'githubusercontent.com',
  'mirrorchyan.com',
  'bilibili.com',
  'b23.tv',
  'miyoushe.com',
  'mihoyo.com',
  'hoyolab.com',
];

const FIRST_MUTE_SECONDS = 10 * 60; // 10 minutes
const REPEAT_MUTE_SECONDS = 24 * 3600; // 1 day
const STRIKE_WINDOW_SECONDS = 24 * 3600; // 24 hours

// Common bare web TLDs that won't collide with ordinary software/code filenames (.py/.js/.md/.exe/.zip/.json/.png)
const UNAMBIGUOUS_TLDS = new Set([
  'com', 'cn', 'net', 'org', 'tv', 'top', 'xyz', 'vip', 'app', 'dev', 'site',
  'shop', 'store', 'club', 'info', 'biz', 'pro', 'link', 'live', 'fun', 'icu',
  'work', 'tech', 'online', 'cloud', 'wang', 'xin', 'hk', 'tw', 'mo', 'uk', 'jp', 'de',
]);
// Short 2-letter TLDs that only count as bare links when paired with www., a path, or a subdomain
const CONTEXTUAL_TLDS = new Set(['me', 'io', 'cc', 'co', 'la', 'ly', 'gg', 'to', 'im', 'ai']);

function normalizeHost(rawHost) {
  return String(rawHost || '').trim().toLowerCase().replace(/\.+$/, '');
}

export function isWhitelistedHost(host) {
  const h = normalizeHost(host);
  if (!h) return false;
  return LINK_GUARD_WHITELIST.some(allowed => h === allowed || h.endsWith(`.${allowed}`));
}

export function extractDisallowedLinks(rawText) {
  const cleaned = String(rawText ?? '')
    .replace(/<@!?[0-9A-Za-z_]+>/g, ' ')
    .replace(/<faceType=[^>]+>/g, ' ')
    .replace(/<qqbot-[^>]+>/g, ' ');

  const disallowed = [];
  const seen = new Set();

  const recordHost = (rawHost) => {
    const host = normalizeHost(rawHost);
    if (!host || !host.includes('.') || /^\d+(?:\.\d+)+$/.test(host)) return;
    if (isWhitelistedHost(host)) return;
    if (!seen.has(host)) {
      seen.add(host);
      disallowed.push(host);
    }
  };

  // 1. Explicit http:// or https:// URLs
  const schemeRe = /\bhttps?:\/\/([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)(?::\d{1,5})?(?:[/?#][^\s]*)?/gi;
  let m;
  while ((m = schemeRe.exec(cleaned)) !== null) {
    recordHost(m[1]);
  }

  // 2. Bare domain links (without scheme), ignoring emails and filenames
  const bareRe = /(^|[\s,，。；;！!？?（(【\[「『:：])((?:www\.)?[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)(\/[^\s]*)?/gi;
  while ((m = bareRe.exec(cleaned)) !== null) {
    const prefix = m[1] || '';
    const host = normalizeHost(m[2]);
    const pathPart = m[3] || '';
    if (!host) continue;
    // Skip if already part of an explicit scheme URL (preceded by ://)
    const matchStart = m.index + prefix.length;
    if (matchStart >= 3 && cleaned.slice(matchStart - 3, matchStart) === '://') continue;
    // Skip email addresses (preceded by @)
    if (matchStart >= 1 && cleaned[matchStart - 1] === '@') continue;

    const labels = host.split('.');
    const tld = labels[labels.length - 1];
    if (labels.length < 2) continue;

    const isWww = labels[0] === 'www' && labels.length >= 3;
    const isUnambiguous = UNAMBIGUOUS_TLDS.has(tld);
    const isContextual = CONTEXTUAL_TLDS.has(tld) && (isWww || Boolean(pathPart) || labels.length >= 3);
    if (!isWww && !isUnambiguous && !isContextual) continue;

    recordHost(host);
  }

  return disallowed;
}

export async function checkGroupBotState(env, qqAccessToken, groupId) {
  try {
    const token = await qqAccessToken(env);
    const res = await fetch(`https://api.sgroup.qq.com/v2/groups/${encodeURIComponent(groupId)}/bot_state`, {
      method: 'GET',
      headers: { Authorization: `QQBot ${token}`, 'X-Union-Appid': env.QQ_APP_ID },
      signal: AbortSignal.timeout(8000),
    });
    const text = await res.text().catch(() => '');
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch {}
    if (!res.ok) {
      return { ok: false, status: res.status, code: data.code ?? null, message: data.message || text.slice(0, 120) };
    }
    return {
      ok: true,
      status: res.status,
      memberRole: String(data.member_role || ''),
      recvMsgSetting: String(data.recv_msg_setting || ''),
      allowProactiveMsg: Boolean(data.allow_proactive_msg),
    };
  } catch (error) {
    return { ok: false, status: null, code: null, message: String(error?.message || error).slice(0, 120) };
  }
}

export async function recallGroupMessage(env, qqAccessToken, groupId, messageId) {
  try {
    const token = await qqAccessToken(env);
    const res = await fetch(
      `https://api.sgroup.qq.com/v2/groups/${encodeURIComponent(groupId)}/messages/${encodeURIComponent(messageId)}`,
      {
        method: 'DELETE',
        headers: { Authorization: `QQBot ${token}`, 'X-Union-Appid': env.QQ_APP_ID },
        signal: AbortSignal.timeout(8000),
      },
    );
    const text = await res.text().catch(() => '');
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch {}
    const code = data.code ?? data.err_code ?? null;
    return {
      ok: res.ok,
      status: res.status,
      code,
      message: data.message || text.slice(0, 160),
    };
  } catch (error) {
    return { ok: false, status: null, code: null, message: String(error?.message || error).slice(0, 160) };
  }
}

export async function handleLinkGuardMessage(env, { qqAccessToken }, groupId, event) {
  const messageId = String(event?.id || '').trim();
  const senderOpenid = String(event?.author?.member_openid ?? event?.author?.id ?? '').trim();
  if (!groupId || !messageId || !senderOpenid) return false;

  const blockedHosts = extractDisallowedLinks(event?.content || '');
  if (!blockedHosts.length) return false;

  const now = seconds();
  const dedup = await env.DB.prepare("INSERT OR IGNORE INTO runtime_state(key,value,expires_at) VALUES(?,'1',?)")
    .bind(`link-guard-msg:${messageId}`, now + 300).run().catch(() => null);
  if (!dedup?.meta?.changes) return false;

  // Step 1: Recall message first.
  // QQ returns 40062003 if sender is group owner/admin (exempt!) or bot lacks admin permission.
  const recall = await recallGroupMessage(env, qqAccessToken, groupId, messageId);
  if (!recall.ok) {
    await env.DB.prepare(
      "INSERT INTO runtime_state(key,value,expires_at) VALUES('last-link-guard-skip',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at",
    ).bind(
      JSON.stringify({ at: now, group: groupId, host: blockedHosts[0], status: recall.status, code: recall.code, message: recall.message }),
      now + 86400,
    ).run().catch(() => {});
    return false;
  }

  // Step 2: Compute 24h strike count & mute duration (10 min first offense, 1 day repeat)
  const strikeKey = `link-strike:${groupId}:${senderOpenid}`;
  const prevRow = await env.DB.prepare('SELECT value, expires_at FROM runtime_state WHERE key=?').bind(strikeKey).first().catch(() => null);
  const prevCount = prevRow && prevRow.expires_at > now ? Number.parseInt(prevRow.value, 10) || 0 : 0;
  const nextCount = prevCount + 1;
  const isRepeat = nextCount >= 2;
  const muteSeconds = isRepeat ? REPEAT_MUTE_SECONDS : FIRST_MUTE_SECONDS;

  await env.DB.prepare(
    'INSERT INTO runtime_state(key,value,expires_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at',
  ).bind(strikeKey, String(nextCount), now + STRIKE_WINDOW_SECONDS).run().catch(() => {});

  // Step 3: Mute sender
  const mute = await setGroupMemberMute(env, qqAccessToken, groupId, senderOpenid, muteSeconds);
  if (!mute.ok) {
    console.warn(JSON.stringify({
      event: 'link_guard_mute_failed',
      group: groupId,
      status: mute.status,
      code: mute.code,
      message: mute.message,
    }));
  }

  // Step 4: Send concise group notice
  const mentionTag = `<qqbot-at-user id="${senderOpenid}" />`;
  const durationLabel = isRepeat ? '1 天' : '10 分钟';
  const muteNote = mute.ok ? `并禁言 ${durationLabel}` : '（请勿发送非白名单外链）';
  const detailLines = isRepeat
    ? [
      `已撤回非白名单外链，因 24 小时内再次触发外链拦截，${muteNote}。`,
      '如需分享官网/手册、GitHub、Mirror酱、B站或米游社以外的内容，请使用纯文字或联系管理员。',
    ]
    : [
      `已撤回非白名单外链，${muteNote}（24 小时内再犯将禁言 1 天）。`,
      '当前允许直接发送：官网手册、GitHub、Mirror酱、B站、米游社等常用站点；其他内容请使用纯文字或联系管理员。',
    ];

  await sendProactiveGroupMessage(
    env,
    qqAccessToken,
    groupId,
    `🛡️ ${detailLines.join('\n')}`,
    `🛡️ ${mentionTag} ${detailLines.join('\n')}`,
  );

  console.log(JSON.stringify({
    event: 'link_guard_triggered',
    group: groupId,
    host: blockedHosts[0],
    strike: nextCount,
    muted: mute.ok,
    muteSeconds,
  }));
  return true;
}
