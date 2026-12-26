import { sanitizeUrls } from '../format.js';
import { qqAccessToken, recordDiag, seconds } from './utils.js';

const fatalGroupCodes = new Set([40034101, 40034105, 40054003, 40054002]);

export async function enqueue(env, key, kind, parts, groupId = null, replyMsgId = null, changes = [], projectId = 'maanikki', devOnly = false) {
  const now = seconds();
  const encoded = JSON.stringify(parts);
  const devOnlyInt = devOnly ? 1 : 0;
  await env.DB.batch([
    ...changes,
    env.DB.prepare('INSERT OR IGNORE INTO events(id,kind,parts,created,project) VALUES(?,?,?,?,?)').bind(key, kind, encoded, now, projectId),
    env.DB.prepare(`INSERT OR IGNORE INTO notifications(id,event_id,group_id,parts,created,due,reply_msg_id)
      SELECT e.id || ':' || s.group_id,e.id,s.group_id,e.parts,?,?,? FROM events e CROSS JOIN subscriptions s
      WHERE e.id=? AND e.enqueued=0 AND s.enabled=1 AND s.project=e.project AND (? IS NULL OR s.group_id=?)
        AND (? IS NOT NULL OR s.dev_verify=1 OR (? = 0 AND (
          e.kind NOT IN ('push','issues','pull_request','workflow_run','issue_comment','pull_request_review','pull_request_review_comment')
          OR NOT EXISTS (SELECT 1 FROM subscriptions sd WHERE sd.project=e.project AND sd.enabled=1 AND sd.dev_verify=1)
        )))`)
      .bind(now, now, replyMsgId, key, groupId, groupId, groupId, devOnlyInt),
    env.DB.prepare('UPDATE events SET enqueued=1 WHERE id=?').bind(key),
  ]);
}

async function sendEveryonePing(endpoint, headers, timestamp, bodyText) {
  const safeBody = sanitizeUrls(String(bodyText || '').trim());
  const tagged = `<qqbot-at-everyone /> ${safeBody}`.trim();
  // Prefer Markdown (msg_type 2) where <qqbot-at-everyone /> is officially supported, then plain text (msg_type 0).
  const attempts = [
    { msg_type: 2, markdown: { content: tagged }, timestamp },
    { msg_type: 0, content: tagged, timestamp },
  ];
  for (const payload of attempts) {
    try {
      const res = await fetch(endpoint, {
        method: 'POST',
        headers,
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(8000),
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok && data.id) return { ok: true, msgType: payload.msg_type };
      console.warn(JSON.stringify({ event: 'qq_everyone_ping_failed', msgType: payload.msg_type, status: res.status, code: data.code ?? null }));
    } catch (error) {
      console.warn(JSON.stringify({ event: 'qq_everyone_ping_error', msgType: payload.msg_type, error: String(error?.message || error).slice(0, 120) }));
    }
  }
  return { ok: false };
}

async function sendNotificationPart(env, token, row, part) {
  const endpoint = `https://api.sgroup.qq.com/v2/groups/${encodeURIComponent(row.group_id)}/messages`;
  const headers = { Authorization: `QQBot ${token}`, 'X-Union-Appid': env.QQ_APP_ID, 'content-type': 'application/json' };
  const replyMeta = row.reply_msg_id ? { msg_id: row.reply_msg_id, msg_seq: row.next_part + 1 } : {};
  const shouldMentionEveryone = row.event_kind === 'release' && Number(row.sub_dev_verify || 0) === 0 && row.next_part === 0;

  if (part && typeof part === 'object' && part.type === 'media' && part.imageUrl) {
    try {
      const uploadRes = await fetch(`https://api.sgroup.qq.com/v2/groups/${encodeURIComponent(row.group_id)}/files`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ file_type: 1, url: part.imageUrl, srv_send_msg: false }),
        signal: AbortSignal.timeout(12000),
      });
      const uploadData = await uploadRes.json().catch(() => ({}));
      if (uploadRes.status === 401 || fatalGroupCodes.has(uploadData.code)) {
        throw Object.assign(new Error('QQ media upload failed'), { qqStatus: uploadRes.status, code: uploadData.code });
      }
      if (uploadRes.ok && uploadData.file_info) {
        const postMedia = async (contentText) => fetch(endpoint, {
          method: 'POST',
          headers,
          body: JSON.stringify({
            msg_type: 7,
            content: contentText || ' ',
            media: { file_info: uploadData.file_info },
            timestamp: row.created,
            ...replyMeta,
          }),
          signal: AbortSignal.timeout(8000),
        });
        let mediaRes = await postMedia(part.content);
        let mediaData = await mediaRes.json().catch(() => ({}));
        if (!mediaRes.ok && part.content) {
          const safeCaption = sanitizeUrls(part.content);
          if (safeCaption !== part.content) {
            mediaRes = await postMedia(safeCaption);
            mediaData = await mediaRes.json().catch(() => ({}));
          }
        }
        if (mediaRes.ok && mediaData.id) {
          if (shouldMentionEveryone) {
            const pingText = part.everyoneText || String(part.content || '').split('\n')[0] || '新版本已发布，更新内容见上图。';
            await sendEveryonePing(endpoint, headers, row.created, pingText);
          }
          return { mode: 'media', mentionedEveryone: shouldMentionEveryone };
        }
        if (mediaRes.status === 401 || fatalGroupCodes.has(mediaData.code)) {
          throw Object.assign(new Error('QQ media delivery failed'), { qqStatus: mediaRes.status, code: mediaData.code });
        }
        console.warn(JSON.stringify({ event: 'qq_media_fallback_to_text', stage: 'send', status: mediaRes.status, code: mediaData.code ?? null }));
      } else {
        console.warn(JSON.stringify({ event: 'qq_media_fallback_to_text', stage: 'upload', status: uploadRes.status, code: uploadData.code ?? null }));
      }
    } catch (error) {
      if (error.qqStatus === 401 || fatalGroupCodes.has(error.code)) throw error;
      console.warn(JSON.stringify({ event: 'qq_media_fallback_to_text', stage: 'exception', error: String(error?.message || error).slice(0, 120) }));
    }
  }

  const textContent = typeof part === 'string' ? part : String(part?.fallbackText || part?.content || '');
  if (shouldMentionEveryone) {
    const taggedText = `<qqbot-at-everyone />\n${textContent}`;
    const taggedAttempts = [
      { msg_type: 2, markdown: { content: `<qqbot-at-everyone />\n${sanitizeUrls(textContent)}` }, timestamp: row.created, ...replyMeta },
      { msg_type: 0, content: taggedText, timestamp: row.created, ...replyMeta },
    ];
    for (const payload of taggedAttempts) {
      try {
        const res = await fetch(endpoint, {
          method: 'POST',
          headers,
          body: JSON.stringify(payload),
          signal: AbortSignal.timeout(8000),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.id) return { mode: payload.msg_type === 2 ? 'markdown' : 'text', mentionedEveryone: true };
        if (res.status === 401 || fatalGroupCodes.has(data.code)) {
          throw Object.assign(new Error('QQ delivery failed'), { qqStatus: res.status, code: data.code });
        }
        console.warn(JSON.stringify({ event: 'qq_release_everyone_fallback', msgType: payload.msg_type, status: res.status, code: data.code ?? null }));
      } catch (error) {
        if (error.qqStatus === 401 || fatalGroupCodes.has(error.code)) throw error;
        console.warn(JSON.stringify({ event: 'qq_release_everyone_error', msgType: payload.msg_type, error: String(error?.message || error).slice(0, 120) }));
      }
    }
  }

  const postPlainText = async (bodyText) => fetch(endpoint, {
    method: 'POST',
    headers,
    body: JSON.stringify({
      msg_type: 0,
      content: bodyText,
      timestamp: row.created,
      ...replyMeta,
    }),
    signal: AbortSignal.timeout(8000),
  });
  let response = await postPlainText(textContent);
  let data = await response.json().catch(() => ({}));
  if (!response.ok && response.status !== 401 && !fatalGroupCodes.has(data.code)) {
    const safeFallback = sanitizeUrls(textContent);
    if (safeFallback !== textContent) {
      response = await postPlainText(safeFallback);
      data = await response.json().catch(() => ({}));
    }
  }
  if (!response.ok || !data.id) throw Object.assign(new Error('QQ delivery failed'), { qqStatus: response.status, code: data.code });
  return { mode: 'text', mentionedEveryone: false };
}

export async function dispatch(env) {
  if (env.DELIVERY_ENABLED !== 'true') return;
  const hasDue = await env.DB.prepare(
    'SELECT 1 AS ok FROM notifications n JOIN subscriptions s ON s.group_id=n.group_id WHERE n.sent=0 AND n.attempts<12 AND n.due<=? AND s.enabled=1 LIMIT 1',
  ).bind(seconds()).first();
  if (!hasDue) return;
  const started = Date.now();
  const lease = crypto.randomUUID();
  const acquired = await env.DB.prepare(`INSERT INTO runtime_state(key,value,expires_at) VALUES('delivery-lock',?,?)
    ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at WHERE expires_at<?`)
    .bind(lease, seconds() + 90, seconds()).run();
  if (!acquired.meta.changes) return;
  try {
    for (let i = 0; i < 6 && Date.now() - started < 12000; i++) {
      const row = await env.DB.prepare(`SELECT n.*, s.dev_verify AS sub_dev_verify, e.kind AS event_kind
        FROM notifications n
        JOIN subscriptions s ON s.group_id=n.group_id
        LEFT JOIN events e ON e.id=n.event_id
        WHERE n.sent=0 AND n.attempts<12 AND n.due<=? AND s.enabled=1 ORDER BY n.created,n.id LIMIT 1`).bind(seconds()).first();
      if (!row) break;
      const rate = await env.DB.prepare("SELECT expires_at FROM runtime_state WHERE key='next-send'").first();
      const wait = Math.max(0, (rate?.expires_at ?? 0) * 1000 - Date.now());
      if (Date.now() - started + wait > 12000) break;
      if (wait) await new Promise(resolve => setTimeout(resolve, wait));
      const parts = JSON.parse(row.parts);
      try {
        const token = await qqAccessToken(env);
        const sentRes = await sendNotificationPart(env, token, row, parts[row.next_part]);
        await env.DB.prepare('UPDATE notifications SET next_part=?,sent=?,attempts=0,due=? WHERE id=?')
          .bind(row.next_part + 1, Number(row.next_part + 1 >= parts.length), seconds(), row.id).run();
        console.log(JSON.stringify({ event: 'notification_delivered', mode: sentRes.mode, part: row.next_part + 1, total: parts.length }));
      } catch (error) {
        console.warn(JSON.stringify({ event: 'qq_delivery_failed', type: error.name, status: error.qqStatus ?? null, code: error.code ?? null }));
        const changes = [env.DB.prepare('UPDATE notifications SET attempts=attempts+1,due=? WHERE id=?').bind(seconds() + Math.min(3600, 30 * 2 ** row.attempts), row.id)];
        if (fatalGroupCodes.has(error.code)) changes.push(env.DB.prepare('UPDATE subscriptions SET enabled=0 WHERE group_id=?').bind(row.group_id));
        if (error.qqStatus === 401) changes.push(env.DB.prepare("DELETE FROM runtime_state WHERE key='qq-token'"));
        await env.DB.batch(changes);
      }
      await env.DB.prepare("INSERT INTO runtime_state(key,value,expires_at) VALUES('next-send','',?) ON CONFLICT(key) DO UPDATE SET expires_at=excluded.expires_at").bind(seconds() + 4).run();
    }
  } finally {
    await env.DB.prepare("DELETE FROM runtime_state WHERE key='delivery-lock' AND value=?").bind(lease).run();
  }
}

export async function sendReply(env, group, messageId, content, msgSeq = 1) {
  const token = await qqAccessToken(env);
  const post = async (text, seq) => fetch(`https://api.sgroup.qq.com/v2/groups/${encodeURIComponent(group)}/messages`, {
    method: 'POST',
    headers: { Authorization: `QQBot ${token}`, 'X-Union-Appid': env.QQ_APP_ID, 'content-type': 'application/json' },
    body: JSON.stringify({ msg_type: 0, content: text, ...(messageId ? { msg_id: messageId, msg_seq: seq } : {}) }),
    signal: AbortSignal.timeout(8000),
  });
  let response = await post(content, msgSeq);
  if (!response.ok) {
    const safeText = sanitizeUrls(content);
    if (safeText !== content) response = await post(safeText, msgSeq + 1);
  }
  if (!response.ok) {
    const errText = await response.text().catch(() => '');
    console.warn(JSON.stringify({ event: 'qq_reply_failed', status: response.status, detail: errText.slice(0, 200) }));
    await recordDiag(env, 'last-qq-reply-error', { group, status: response.status, detail: errText.slice(0, 300) });
    return false;
  }
  return true;
}
