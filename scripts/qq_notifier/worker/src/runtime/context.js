import { seconds } from './utils.js';

export const DEFAULT_CONTEXT_LIMIT = 14;
export const MIN_CONTEXT_LIMIT = 5;
export const MAX_CONTEXT_LIMIT = 100;
export const MAX_CONTEXT_CHARS = 12000;

export const NON_IMAGE_EXT_RE = /\.(?:zip|rar|7z|tar|gz|bz2|xz|log|txt|md|csv|json|xml|pdf|docx?|xlsx?|pptx?|mp4|mov|mkv|avi|webm|mp3|wav|ogg|m4a|amr|silk|exe|msi|dll|apk|ipa|patch)$/i;
export const IMAGE_EXT_RE = /\.(?:png|jpe?g|webp|gif|bmp)(?:\?|$)/i;
export const PURE_FACE_RE = /^(?:\[表情\]|\s)+$/;
export const FILE_PLACEHOLDER_RE = /^(?:\[文件(?:\/非文本消息|:[^\]]+)?\]|\s)+$/;
export const HISTORY_IMAGE_REF_RE = /(?:看看上面|帮[他她]看|帮看|楼上|上面(?:那张|的)?图|上面的?(?:截图|报错|问题)|这张图|图里|截图里|看图|这个界面|这个页面)/;

function normalizeMediaUrl(rawUrl) {
  let u = String(rawUrl ?? '').trim();
  if (!u) return '';
  if (u.startsWith('//')) return `https:${u}`;
  if (!/^https?:\/\//i.test(u)) return `https://${u.replace(/^\/+/, '')}`;
  return u;
}

function formatAttachmentFileLabel(att) {
  const name = String(att?.filename ?? att?.file_name ?? att?.name ?? '').trim();
  if (name) return `[文件: ${name.slice(0, 80)}]`;
  return '[文件]';
}

function isNonImageAttachment(att) {
  const filename = String(att?.filename ?? att?.file_name ?? att?.name ?? '').trim();
  const ct = String(att?.content_type ?? '').trim().toLowerCase();
  if (ct === 'file' || ct.startsWith('application/') || ct.startsWith('text/') || ct.startsWith('video/') || ct.startsWith('audio/')) {
    return true;
  }
  if (filename && NON_IMAGE_EXT_RE.test(filename)) return true;
  return false;
}

function isImageAttachment(att, rawUrl) {
  if (!rawUrl || isNonImageAttachment(att)) return false;
  const filename = String(att?.filename ?? att?.file_name ?? att?.name ?? '').trim();
  const ct = String(att?.content_type ?? '').trim().toLowerCase();
  return ct.startsWith('image/')
    || (filename && IMAGE_EXT_RE.test(filename))
    || IMAGE_EXT_RE.test(rawUrl)
    || rawUrl.includes('multimedia.nt.qq.com.cn');
}

export function formatBjTime(epochSec) {
  const sec = Number(epochSec || 0);
  if (!Number.isFinite(sec) || sec <= 0) return '';
  const d = new Date((sec + 8 * 3600) * 1000);
  const hh = String(d.getUTCHours()).padStart(2, '0');
  const mm = String(d.getUTCMinutes()).padStart(2, '0');
  return `${hh}:${mm}`;
}

export function formatRelativeAge(ageSec) {
  const s = Math.max(1, Math.floor(Number(ageSec || 0)));
  if (s < 60) return `${s} 秒前`;
  return `${Math.max(1, Math.round(s / 60))} 分钟前`;
}

export function extractMessageInfo(event, isExplicitAt, strictAtMention = false) {
  const raw = String(event.content ?? '').replace(/<faceType=[^>]+>/g, '[表情]');
  const hasBotAtTag = /<@!?(?:\d+|7165D8ED90FF2AE58C3E181A57B5CF42)>/i.test(raw);
  const hasOtherAtTag = !hasBotAtTag && !isExplicitAt && /<@!?[0-9A-Za-z_]+>/.test(raw);
  let cleanText = raw.replace(/<@!?[0-9A-Za-z_]+>/g, '').replace(/^[“"'「『\s]+|[”"'」』\s]+$/g, '').trim();
  const prefixMatch = strictAtMention
    ? cleanText.match(/^@Arc9332(?:[，,：:\s]+|$)/i)
    : (cleanText.match(/^@(?:Arc9332|MaaNikki|机器人|小助手)\s*/i)
      || cleanText.match(/^(?:Arc9332|MaaNikki|机器人|小助手)(?:[，,：:\s]+|$)/i));
  if (prefixMatch) cleanText = cleanText.slice(prefixMatch[0].length).replace(/^[“"'「『\s]+|[”"'」』\s]+$/g, '').trim();
  const mentioned = Boolean(isExplicitAt || hasBotAtTag || prefixMatch);
  const isPureFace = Boolean(cleanText && PURE_FACE_RE.test(cleanText));
  const senderId = String(event.author?.member_openid ?? event.author?.id ?? 'unknown');
  const rawName = String(event.author?.username ?? event.author?.nick ?? '').trim();
  const senderName = rawName || `群友${senderId.slice(-4)}`;
  const ext = Array.isArray(event.message_scene?.ext) ? event.message_scene.ext : [];
  let msgIdx = '';
  let refMsgIdx = '';
  for (const item of ext) {
    if (typeof item === 'string' && item.startsWith('msg_idx=')) msgIdx = item.slice(8);
    else if (typeof item === 'string' && item.startsWith('ref_msg_idx=')) refMsgIdx = item.slice(12);
  }

  const imageUrls = [];
  const seenImgUrls = new Set();
  const fileLabels = [];
  const seenFileLabels = new Set();
  const inlineQuoteParts = [];

  const collectAttachments = (atts, targetFiles, collectImages) => {
    if (!Array.isArray(atts)) return;
    for (const att of atts) {
      if (!att || typeof att !== 'object') continue;
      const rawUrl = String(att.url ?? '').trim();
      if (collectImages && !isPureFace && isImageAttachment(att, rawUrl)) {
        const u = normalizeMediaUrl(rawUrl);
        if (u && !seenImgUrls.has(u)) {
          seenImgUrls.add(u);
          imageUrls.push(u);
        }
        continue;
      }
      if (!isPureFace) {
        const filename = String(att.filename ?? att.file_name ?? att.name ?? '').trim();
        const ct = String(att.content_type ?? '').trim().toLowerCase();
        if (isNonImageAttachment(att) || filename || (ct && !ct.startsWith('image/'))) {
          const label = formatAttachmentFileLabel(att);
          if (!targetFiles.includes(label)) targetFiles.push(label);
        }
      }
    }
  };

  const pushOwnFiles = (files) => {
    for (const label of files) {
      if (!seenFileLabels.has(label)) {
        seenFileLabels.add(label);
        fileLabels.push(label);
      }
    }
  };

  const ownFilesTmp = [];
  collectAttachments(event.attachments, ownFilesTmp, true);
  pushOwnFiles(ownFilesTmp);

  const inspectQuoteNode = (node) => {
    if (!node || typeof node !== 'object') return;
    const text = String(node.content ?? '').replace(/<faceType=[^>]+>/g, '[表情]').replace(/<@!?[0-9A-Za-z_]+>/g, '').trim();
    if (text && !inlineQuoteParts.includes(text.slice(0, 160))) inlineQuoteParts.push(text.slice(0, 160));
    const qFiles = [];
    collectAttachments(node.attachments, qFiles, false);
    const directName = String(node.filename ?? node.file_name ?? '').trim();
    if (directName) {
      const lbl = `[文件: ${directName.slice(0, 80)}]`;
      if (!qFiles.includes(lbl)) qFiles.push(lbl);
    }
    for (const f of qFiles) {
      if (!inlineQuoteParts.includes(f)) inlineQuoteParts.push(f);
    }
  };

  if (event.reply && typeof event.reply === 'object') inspectQuoteNode(event.reply);

  const walkElements = (elements, depth = 0) => {
    if (!Array.isArray(elements) || depth > 3) return;
    for (const elem of elements) {
      if (!elem || typeof elem !== 'object') continue;
      const msgType = elem.message_type !== undefined && elem.message_type !== null ? Number(elem.message_type) : null;
      if (msgType === 103) {
        inspectQuoteNode(elem);
        continue;
      }
      const elemFiles = [];
      collectAttachments(elem.attachments, elemFiles, true);
      const directName = String(elem.filename ?? elem.file_name ?? '').trim();
      if (!isPureFace && directName) {
        const lbl = `[文件: ${directName.slice(0, 80)}]`;
        if (!elemFiles.includes(lbl)) elemFiles.push(lbl);
      }
      pushOwnFiles(elemFiles);
      if (Array.isArray(elem.msg_elements)) walkElements(elem.msg_elements, depth + 1);
    }
  };
  walkElements(event.msg_elements, 0);

  const inlineQuoteText = inlineQuoteParts.join(' ').trim().slice(0, 200);
  return { cleanText, mentioned, hasOtherAtTag, senderId, senderName, msgIdx, refMsgIdx, imageUrls, fileLabels, inlineQuoteText };
}

export async function traceQuoteChain(env, group, startRefIdx, maxDepth = 5, inlineQuoteText = '') {
  if (!startRefIdx) {
    if (inlineQuoteText) {
      return { directQuoteText: inlineQuoteText.slice(0, 160), quoteChainText: inlineQuoteText.slice(0, 260), quoteImages: [] };
    }
    return { directQuoteText: '', quoteChainText: '', quoteImages: [] };
  }
  const visited = new Set();
  const nodes = [];
  let legacyRoot = '';
  let currentIdx = String(startRefIdx);
  for (let depth = 0; depth < maxDepth && currentIdx && !visited.has(currentIdx); depth++) {
    visited.add(currentIdx);
    const row = await env.DB.prepare(
      'SELECT msg_idx, ref_msg_idx, sender_name, content, quote_text, image_urls FROM group_messages WHERE group_id=? AND msg_idx=? ORDER BY id DESC LIMIT 1',
    ).bind(group, currentIdx).first().catch(() => null);
    if (!row) break;
    const rawContent = String(row.content || '').trim();
    const isSticker = Boolean(rawContent && PURE_FACE_RE.test(rawContent));
    let imgs = [];
    if (row.image_urls && !isSticker) {
      try {
        const parsed = JSON.parse(row.image_urls);
        if (Array.isArray(parsed)) imgs = parsed.filter(u => typeof u === 'string' && u);
      } catch {}
    }
    let displayContent = rawContent.slice(0, 200);
    if (!displayContent) {
      if (depth === 0 && inlineQuoteText) displayContent = inlineQuoteText.slice(0, 200);
      else displayContent = imgs.length ? '[图片]' : '[文件/非文本消息]';
    }
    nodes.push({
      who: row.sender_name || '群友',
      content: displayContent,
      imgs,
    });
    if (row.ref_msg_idx) {
      currentIdx = String(row.ref_msg_idx);
    } else {
      if (row.quote_text) legacyRoot = String(row.quote_text).slice(0, 160);
      break;
    }
  }
  if (!nodes.length) {
    if (inlineQuoteText) {
      return { directQuoteText: inlineQuoteText.slice(0, 160), quoteChainText: inlineQuoteText.slice(0, 260), quoteImages: [] };
    }
    return { directQuoteText: '', quoteChainText: '', quoteImages: [] };
  }

  const directQuoteText = `${nodes[0].who}: ${nodes[0].content.slice(0, 160)}`;
  const quoteImages = [];
  const seenImgs = new Set();
  for (const node of nodes) {
    for (const u of node.imgs) {
      if (!seenImgs.has(u) && quoteImages.length < 2) {
        seenImgs.add(u);
        quoteImages.push({ url: u, who: node.who, content: node.content.slice(0, 80) });
      }
    }
  }

  const ordered = nodes.slice().reverse();
  const lines = [];
  if (legacyRoot) lines.push(`[更早引用] ${legacyRoot}`);
  for (let i = 0; i < ordered.length; i++) {
    const n = ordered[i];
    const imgTag = n.imgs.length ? ' [含图片]' : '';
    const prefix = lines.length ? '↳ ' : '';
    lines.push(`${prefix}${n.who}: ${n.content}${imgTag}`);
  }
  const quoteChainText = lines.length > 1 ? `\n${lines.join('\n')}` : directQuoteText;
  return { directQuoteText, quoteChainText, quoteImages };
}

export async function recordGroupMessage(env, group, msgId, info, isBot = 0) {
  const now = seconds();
  const traced = await traceQuoteChain(env, group, info.refMsgIdx, 5, info.inlineQuoteText || '');
  const fileSuffix = Array.isArray(info.fileLabels) && info.fileLabels.length ? info.fileLabels.join(' ') : '';
  const storedContent = [info.cleanText, fileSuffix].filter(Boolean).join(' ').trim()
    || (info.imageUrls?.length ? '[图片]' : '[文件/非文本消息]');
  await env.DB.prepare(`INSERT INTO group_messages(group_id,msg_id,msg_idx,ref_msg_idx,sender_id,sender_name,role,is_bot,mentioned,content,quote_text,image_urls,created)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)`).bind(
    group,
    String(msgId || crypto.randomUUID()),
    info.msgIdx || null,
    info.refMsgIdx || null,
    info.senderId,
    info.senderName,
    isBot ? 'assistant' : 'user',
    isBot ? 1 : 0,
    info.mentioned ? 1 : 0,
    storedContent,
    traced.directQuoteText || null,
    info.imageUrls?.length ? JSON.stringify(info.imageUrls) : null,
    now,
  ).run().catch(() => {});
  return { quoteText: traced.quoteChainText, quoteImages: traced.quoteImages };
}

export function clampContextLimit(value, fallback = DEFAULT_CONTEXT_LIMIT) {
  const n = Number.parseInt(String(value ?? ''), 10);
  if (!Number.isFinite(n)) return fallback;
  return Math.min(MAX_CONTEXT_LIMIT, Math.max(MIN_CONTEXT_LIMIT, n));
}

export async function getAssistantState(env, group) {
  const row = await env.DB.prepare('SELECT * FROM group_assistant_state WHERE group_id=?').bind(group).first().catch(() => null);
  return row || {
    group_id: group,
    muted_until: 0,
    last_welcome_at: 0,
    last_auto_reply_at: 0,
    last_reply_at: 0,
    last_reply_sender: '',
    auto_reply_times: '[]',
    context_limit: DEFAULT_CONTEXT_LIMIT,
  };
}

export function parseContextRequest(text, defaultLimit = DEFAULT_CONTEXT_LIMIT) {
  const t = String(text ?? '').trim();
  const baseLimit = clampContextLimit(defaultLimit, DEFAULT_CONTEXT_LIMIT);
  const now = seconds();
  if (!t) return { limit: baseLimit, sinceSec: 0, explicit: false, label: `最近 ${baseLimit} 条` };

  const halfHour = /(?:最近|过去|前|这)?半个?小时/.test(t);
  if (halfHour) return { limit: MAX_CONTEXT_LIMIT, sinceSec: now - 1800, explicit: true, label: '最近半小时' };

  const hoursMatch = t.match(/(?:最近|过去|前|这)\s*(\d{1,2})\s*个?小时/);
  if (hoursMatch) {
    const hours = Math.min(72, Math.max(1, Number.parseInt(hoursMatch[1], 10) || 1));
    return { limit: MAX_CONTEXT_LIMIT, sinceSec: now - hours * 3600, explicit: true, label: `最近 ${hours} 小时` };
  }

  const minsMatch = t.match(/(?:最近|过去|前|这)\s*(\d{1,3})\s*分钟/);
  if (minsMatch) {
    const mins = Math.min(360, Math.max(5, Number.parseInt(minsMatch[1], 10) || 30));
    return { limit: MAX_CONTEXT_LIMIT, sinceSec: now - mins * 60, explicit: true, label: `最近 ${mins} 分钟` };
  }

  if (/今天(?:的)?(?:聊天|消息|记录|讨论|反馈|内容|都聊了|说了|大家)|(?:总结|汇总|看看|梳理)一下?今天/.test(t)) {
    const bjNowMs = Date.now() + 8 * 3600_000;
    const bjDayStartSec = Math.floor((bjNowMs - (bjNowMs % 86400_000) - 8 * 3600_000) / 1000);
    return { limit: MAX_CONTEXT_LIMIT, sinceSec: bjDayStartSec, explicit: true, label: '今天聊天记录' };
  }

  const countMatch = t.match(/(?:最近|往前|往上|前|上|多?看|读|翻|拉|取)\s*(\d{1,3})\s*(?:条|句|楼)/i)
    || t.match(/(?:上下文|context)\s*[:：]?\s*(\d{1,3})(?!\s*(?:小时|分钟|天|次|竿|级|星))/i);
  if (countMatch) {
    const limit = clampContextLimit(countMatch[1], baseLimit);
    return { limit, sinceSec: 0, explicit: true, label: `最近 ${limit} 条` };
  }

  if (/(?:多看点|多翻点|往前多看|往上多翻|看多一点|全部上下文|完整上下文|所有聊天记录|全部记录)/.test(t)) {
    const limit = Math.max(baseLimit, 60);
    return { limit, sinceSec: 0, explicit: true, label: `最近 ${limit} 条` };
  }

  return { limit: baseLimit, sinceSec: 0, explicit: false, label: `最近 ${baseLimit} 条` };
}

export async function fetchGroupHistory(env, group, limit, sinceSec = 0) {
  const safeLimit = clampContextLimit(limit, DEFAULT_CONTEXT_LIMIT);
  const query = sinceSec > 0
    ? env.DB.prepare('SELECT id,sender_id,sender_name,is_bot,content,quote_text,image_urls,created FROM group_messages WHERE group_id=? AND created>=? ORDER BY created DESC LIMIT ?')
      .bind(group, sinceSec, safeLimit + 1)
    : env.DB.prepare('SELECT id,sender_id,sender_name,is_bot,content,quote_text,image_urls,created FROM group_messages WHERE group_id=? ORDER BY created DESC LIMIT ?')
      .bind(group, safeLimit + 1);
  const rows = await query.all().catch(() => ({ results: [] }));
  const rawResults = rows.results || [];
  const hasMore = rawResults.length > safeLimit;
  const history = rawResults.slice(0, safeLimit).reverse();
  const formatted = history.map(r => {
    const ts = formatBjTime(r.created);
    const tsPrefix = ts ? `[${ts}] ` : '';
    const who = r.is_bot ? '[机器人]' : `[${r.sender_name || '群友'}]`;
    const q = r.quote_text ? ` (引用 ${r.quote_text})` : '';
    const rawContent = String(r.content || '').trim();
    const isSticker = Boolean(rawContent && PURE_FACE_RE.test(rawContent));
    const hasRealImg = Boolean(r.image_urls && !isSticker);
    const body = rawContent || (hasRealImg ? '[图片]' : '[文件/非文本消息]');
    const img = hasRealImg && body !== '[图片]' ? ' [含图片]' : '';
    return `${tsPrefix}${who}${q}: ${body}${img}`;
  });
  const trimmedLines = [];
  let totalChars = 0;
  for (let i = formatted.length - 1; i >= 0; i--) {
    const line = formatted[i];
    if (trimmedLines.length && totalChars + line.length + 1 > MAX_CONTEXT_CHARS) break;
    trimmedLines.push(line);
    totalChars += line.length + 1;
  }
  trimmedLines.reverse();
  return { history, contextLines: trimmedLines, hasMore };
}

export async function setGroupMute(env, group, minutes) {
  const mutedUntil = minutes > 0 ? seconds() + minutes * 60 : 0;
  await env.DB.prepare(`INSERT INTO group_assistant_state(group_id,muted_until) VALUES(?,?)
    ON CONFLICT(group_id) DO UPDATE SET muted_until=excluded.muted_until`).bind(group, mutedUntil).run().catch(() => {});
}

export async function setGroupContextLimit(env, group, limit) {
  const clamped = clampContextLimit(limit, DEFAULT_CONTEXT_LIMIT);
  await env.DB.prepare(`INSERT INTO group_assistant_state(group_id,context_limit) VALUES(?,?)
    ON CONFLICT(group_id) DO UPDATE SET context_limit=excluded.context_limit`).bind(group, clamped).run().catch(() => {});
  return clamped;
}
