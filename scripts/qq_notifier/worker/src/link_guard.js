import { inflateRawSync, inflateSync } from 'node:zlib';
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

// Technical XML/XMP namespace hosts embedded inside blank Word/Excel/PPT/PDF/HTML files (never user links)
const DOC_METADATA_IGNORED_HOSTS = new Set([
  'schemas.openxmlformats.org',
  'schemas.microsoft.com',
  'www.w3.org',
  'w3.org',
  'purl.org',
  'ns.adobe.com',
  'xml.org',
  'oasis-open.org',
]);

const FIRST_MUTE_SECONDS = 10 * 60; // 10 minutes
const REPEAT_MUTE_SECONDS = 24 * 3600; // 1 day
const STRIKE_WINDOW_SECONDS = 24 * 3600; // 24 hours

const MAX_DOC_BYTES = 4 * 1024 * 1024; // 4 MB download cap
const MAX_UNCOMPRESSED_BYTES = 6 * 1024 * 1024; // 6 MB zip-bomb cap
const MAX_DOCS_PER_MSG = 3;
const MAX_ZIP_ENTRIES = 80;
const MAX_PDF_STREAMS = 60;

const TEXT_DOC_EXTS = new Set(['.txt', '.md', '.markdown', '.csv', '.rtf']);
const HTML_DOC_EXTS = new Set(['.html', '.htm']);
const OFFICE_DOC_EXTS = new Set(['.docx', '.xlsx', '.pptx']);
const PDF_DOC_EXTS = new Set(['.pdf']);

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

function getFileExt(filename) {
  const clean = String(filename || '').trim().toLowerCase();
  const idx = clean.lastIndexOf('.');
  return idx >= 0 ? clean.slice(idx) : '';
}

function isInspectableDocFilename(filename) {
  const ext = getFileExt(filename);
  return TEXT_DOC_EXTS.has(ext) || HTML_DOC_EXTS.has(ext) || OFFICE_DOC_EXTS.has(ext) || PDF_DOC_EXTS.has(ext);
}

function decodeXmlEntities(text) {
  return String(text || '')
    .replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'")
    .replace(/&#(\d+);/g, (_, n) => String.fromCodePoint(Number(n) || 32))
    .replace(/&#x([0-9a-f]+);/gi, (_, h) => String.fromCodePoint(parseInt(h, 16) || 32));
}

export function isWhitelistedHost(host) {
  const h = normalizeHost(host);
  if (!h) return false;
  return LINK_GUARD_WHITELIST.some(allowed => h === allowed || h.endsWith(`.${allowed}`));
}

export function extractDisallowedLinks(rawText, { ignoreDocMetadata = false } = {}) {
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
    if (ignoreDocMetadata && DOC_METADATA_IGNORED_HOSTS.has(host)) return;
    if (!seen.has(host)) {
      seen.add(host);
      disallowed.push(host);
    }
  };

  // 1. Explicit http:// or https:// URLs
  const schemeRe = /\bhttps?:\/\/([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)(?::\d{1,5})?(?:[/?#][^\s"'<>)]*)?/gi;
  let m;
  while ((m = schemeRe.exec(cleaned)) !== null) {
    recordHost(m[1]);
  }

  // 2. Bare domain links (without scheme), ignoring emails and filenames
  const bareRe = /(^|[\s,，。；;！!？?（(【\[「『:："'<>])((?:www\.)?[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)(\/[^\s"'<>)]*)?/gi;
  while ((m = bareRe.exec(cleaned)) !== null) {
    const prefix = m[1] || '';
    const host = normalizeHost(m[2]);
    const pathPart = m[3] || '';
    if (!host) continue;
    const matchStart = m.index + prefix.length;
    if (matchStart >= 3 && cleaned.slice(matchStart - 3, matchStart) === '://') continue;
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

function decodeTextBuffer(buf) {
  if (!buf || !buf.length) return '';
  if (buf.length >= 2 && buf[0] === 0xff && buf[1] === 0xfe) {
    return new TextDecoder('utf-16le', { fatal: false }).decode(buf.subarray(2));
  }
  if (buf.length >= 2 && buf[0] === 0xfe && buf[1] === 0xff) {
    return new TextDecoder('utf-16be', { fatal: false }).decode(buf.subarray(2));
  }
  return new TextDecoder('utf-8', { fatal: false }).decode(buf);
}

// Lightweight ZIP central-directory parser (for .docx / .xlsx / .pptx) with strict size & entry caps
function extractZipXmlEntries(buf) {
  const entries = [];
  if (!buf || buf.length < 22) return entries;

  // Locate End of Central Directory record (PK\x05\x06) searching backwards up to 64KB
  const minPos = Math.max(0, buf.length - 65557);
  let eocdOffset = -1;
  for (let i = buf.length - 22; i >= minPos; i--) {
    if (buf[i] === 0x50 && buf[i + 1] === 0x4b && buf[i + 2] === 0x05 && buf[i + 3] === 0x06) {
      eocdOffset = i;
      break;
    }
  }
  if (eocdOffset < 0) return entries;

  const totalEntries = buf.readUInt16LE(eocdOffset + 10);
  const cdOffset = buf.readUInt32LE(eocdOffset + 16);
  let pos = cdOffset;
  let totalUncompressed = 0;

  for (let i = 0; i < totalEntries && entries.length < MAX_ZIP_ENTRIES; i++) {
    if (pos + 46 > buf.length) break;
    if (buf[pos] !== 0x50 || buf[pos + 1] !== 0x4b || buf[pos + 2] !== 0x01 || buf[pos + 3] !== 0x02) break;

    const method = buf.readUInt16LE(pos + 10);
    const compSize = buf.readUInt32LE(pos + 20);
    const uncompSize = buf.readUInt32LE(pos + 24);
    const nameLen = buf.readUInt16LE(pos + 28);
    const extraLen = buf.readUInt16LE(pos + 30);
    const commentLen = buf.readUInt16LE(pos + 32);
    const localHeaderOffset = buf.readUInt32LE(pos + 42);
    const name = buf.subarray(pos + 46, pos + 46 + nameLen).toString('utf8');
    pos += 46 + nameLen + extraLen + commentLen;

    const lower = name.toLowerCase();
    const isRels = lower.endsWith('.rels');
    const isContentXml =
      /^word\/(?:document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml$/i.test(lower)
      || /^xl\/(?:sharedstrings|comments\d*|worksheets\/sheet\d+)\.xml$/i.test(lower)
      || /^ppt\/(?:slides\/slide\d+|notesSlides\/notesSlide\d+)\.xml$/i.test(lower);
    if (!isRels && !isContentXml) continue;
    if (uncompSize > 2 * 1024 * 1024 || totalUncompressed + uncompSize > MAX_UNCOMPRESSED_BYTES) continue;
    if (localHeaderOffset + 30 > buf.length) continue;
    if (buf[localHeaderOffset] !== 0x50 || buf[localHeaderOffset + 1] !== 0x4b || buf[localHeaderOffset + 2] !== 0x03 || buf[localHeaderOffset + 3] !== 0x04) continue;

    const lNameLen = buf.readUInt16LE(localHeaderOffset + 26);
    const lExtraLen = buf.readUInt16LE(localHeaderOffset + 28);
    const dataStart = localHeaderOffset + 30 + lNameLen + lExtraLen;
    if (dataStart + compSize > buf.length) continue;

    const compressed = buf.subarray(dataStart, dataStart + compSize);
    let content = null;
    try {
      if (method === 0) content = compressed;
      else if (method === 8) content = inflateRawSync(compressed, { maxOutputLength: 2 * 1024 * 1024 });
    } catch {
      continue;
    }
    if (!content) continue;
    totalUncompressed += content.length;
    entries.push({ name: lower, isRels, text: content.toString('utf8') });
  }
  return entries;
}

function scanOfficeBuffer(buf) {
  const hosts = [];
  const seen = new Set();
  const addAll = (list) => {
    for (const h of list) {
      if (!seen.has(h)) { seen.add(h); hosts.push(h); }
    }
  };

  for (const entry of extractZipXmlEntries(buf)) {
    if (entry.isRels) {
      // Only check external hyperlink targets, never internal schema Type URIs
      const relRe = /<Relationship\b[^>]*>/gi;
      let rm;
      while ((rm = relRe.exec(entry.text)) !== null) {
        const tag = rm[0];
        if (!/TargetMode\s*=\s*["']External["']/i.test(tag)) continue;
        const targetMatch = tag.match(/\bTarget\s*=\s*["']([^"']+)["']/i);
        if (targetMatch) {
          addAll(extractDisallowedLinks(decodeXmlEntities(targetMatch[1]), { ignoreDocMetadata: true }));
        }
      }
    } else {
      // Strip all XML tags (including xmlns schema URIs) so only visible document text is scanned
      const visibleText = decodeXmlEntities(entry.text.replace(/<[^>]+>/g, ' '));
      addAll(extractDisallowedLinks(visibleText, { ignoreDocMetadata: true }));
    }
  }
  return hosts;
}

function unescapePdfString(raw) {
  return String(raw || '')
    .replace(/\\([()\\])/g, '$1')
    .replace(/\\n/g, '\n')
    .replace(/\\r/g, '\r')
    .replace(/\\t/g, '\t');
}

function scanPdfBuffer(buf) {
  const hosts = [];
  const seen = new Set();
  const addAll = (list) => {
    for (const h of list) {
      if (!seen.has(h)) { seen.add(h); hosts.push(h); }
    }
  };

  const latin1 = buf.toString('latin1');
  // Strip XMP metadata packets (they contain Adobe/W3C namespace URLs)
  const stripped = latin1.replace(/<\?xpacket\b[\s\S]*?<\?xpacket\s+end[\s\S]*?\?>/gi, ' ');

  // 1. Explicit PDF link annotations: /URI (https://...) and hex /URI <...>
  const uriParenRe = /\/URI\s*\(((?:\\.|[^)\\]){4,500})\)/g;
  let m;
  while ((m = uriParenRe.exec(stripped)) !== null) {
    addAll(extractDisallowedLinks(unescapePdfString(m[1]), { ignoreDocMetadata: true }));
  }
  const uriHexRe = /\/URI\s*<([0-9a-fA-F\s]{8,1000})>/g;
  while ((m = uriHexRe.exec(stripped)) !== null) {
    const hex = m[1].replace(/\s+/g, '');
    if (hex.length % 2 === 0) {
      try {
        const decoded = Buffer.from(hex, 'hex').toString('utf8');
        addAll(extractDisallowedLinks(decoded, { ignoreDocMetadata: true }));
      } catch {}
    }
  }

  // 2. Inflate FlateDecode streams to scan compressed PDF page text & embedded URLs
  let streamCount = 0;
  let totalUncomp = 0;
  const streamRe = /stream\r?\n/g;
  while ((m = streamRe.exec(latin1)) !== null && streamCount < MAX_PDF_STREAMS && totalUncomp < MAX_UNCOMPRESSED_BYTES) {
    const start = m.index + m[0].length;
    const end = latin1.indexOf('endstream', start);
    if (end < 0 || end - start > 1024 * 1024) continue;
    const dictWindow = latin1.slice(Math.max(0, m.index - 260), m.index);
    if (!/\/FlateDecode\b/.test(dictWindow)) continue;
    streamCount += 1;

    let rawEnd = end;
    while (rawEnd > start && (buf[rawEnd - 1] === 0x0a || buf[rawEnd - 1] === 0x0d)) rawEnd -= 1;
    const slice = buf.subarray(start, rawEnd);
    let out = null;
    try {
      out = inflateSync(slice, { maxOutputLength: 1024 * 1024 });
    } catch {
      try { out = inflateRawSync(slice, { maxOutputLength: 1024 * 1024 }); } catch {}
    }
    if (!out) continue;
    totalUncomp += out.length;
    const text = out.toString('latin1');
    // Extract literal strings from PDF text operators: (text) Tj or [(a)(b)] TJ
    const parts = [];
    const strRe = /\(((?:\\.|[^)\\]){1,400})\)/g;
    let sm;
    while ((sm = strRe.exec(text)) !== null) {
      parts.push(unescapePdfString(sm[1]));
    }
    if (parts.length) {
      // Join both space-separated and concatenated (handles split glyph chunks in TJ arrays)
      addAll(extractDisallowedLinks(parts.join(' '), { ignoreDocMetadata: true }));
      addAll(extractDisallowedLinks(parts.join(''), { ignoreDocMetadata: true }));
    }
    addAll(extractDisallowedLinks(text, { ignoreDocMetadata: true }));
  }

  return hosts;
}

export function scanDocumentBuffer(filename, buf) {
  const ext = getFileExt(filename);
  if (!buf || !buf.length) return [];
  if (OFFICE_DOC_EXTS.has(ext)) return scanOfficeBuffer(buf);
  if (PDF_DOC_EXTS.has(ext)) return scanPdfBuffer(buf);
  const text = decodeTextBuffer(buf);
  if (HTML_DOC_EXTS.has(ext)) {
    const hosts = new Set();
    const hrefRe = /\bhref\s*=\s*["']([^"']+)["']/gi;
    let hm;
    while ((hm = hrefRe.exec(text)) !== null) {
      for (const h of extractDisallowedLinks(decodeXmlEntities(hm[1]), { ignoreDocMetadata: true })) hosts.add(h);
    }
    const visible = decodeXmlEntities(text.replace(/<script[\s\S]*?<\/script>/gi, ' ').replace(/<style[\s\S]*?<\/style>/gi, ' ').replace(/<[^>]+>/g, ' '));
    for (const h of extractDisallowedLinks(visible, { ignoreDocMetadata: true })) hosts.add(h);
    return [...hosts];
  }
  if (TEXT_DOC_EXTS.has(ext)) {
    return extractDisallowedLinks(text, { ignoreDocMetadata: true });
  }
  return [];
}

function normalizeDownloadUrl(rawUrl) {
  let u = String(rawUrl || '').trim();
  if (!u) return '';
  if (u.startsWith('//')) u = `https:${u}`;
  else if (!/^https?:\/\//i.test(u)) u = `https://${u.replace(/^\/+/, '')}`;
  return u;
}

export function collectMessageArtifacts(event) {
  const plainTexts = [];
  const cardTexts = [];
  const docs = [];
  let visited = 0;

  const inspectArk = (ark) => {
    if (!ark || typeof ark !== 'object') return;
    if (ark.prompt) cardTexts.push(String(ark.prompt));
    const fields = ark.fields;
    if (fields && typeof fields === 'object') {
      // Only scan navigation/text fields, never preview/icon/avatar CDN fields
      for (const key of ['jump_url', 'url', 'link', 'title', 'desc']) {
        if (fields[key]) cardTexts.push(String(fields[key]));
      }
    }
  };

  const inspectAttachments = (atts) => {
    if (!Array.isArray(atts)) return;
    for (const att of atts) {
      if (!att || docs.length >= MAX_DOCS_PER_MSG) break;
      const filename = String(att.filename || '').trim();
      const url = normalizeDownloadUrl(att.url);
      const size = Number(att.size || 0);
      if (!filename || !url) continue;
      if (!isInspectableDocFilename(filename)) continue;
      if (size > MAX_DOC_BYTES) continue;
      docs.push({ filename, url, size });
    }
  };

  const walk = (node, depth = 0, isNested = false) => {
    if (!node || typeof node !== 'object' || depth > 4 || visited >= 60) return;
    visited += 1;
    if (node.content) {
      if (isNested) cardTexts.push(String(node.content));
      else plainTexts.push(String(node.content));
    }
    if (node.ark_data) inspectArk(node.ark_data);
    if (node.attachments) inspectAttachments(node.attachments);
    if (Array.isArray(node.msg_elements)) {
      for (const child of node.msg_elements) {
        walk(child, depth + 1, true);
      }
    }
  };

  walk(event, 0, false);
  return { plainTexts, cardTexts, docs };
}

async function fetchAttachmentBuffer(url) {
  const res = await fetch(url, { signal: AbortSignal.timeout(8000) });
  if (!res.ok) return null;
  const contentLen = Number(res.headers.get('content-length') || 0);
  if (contentLen > MAX_DOC_BYTES) return null;
  const reader = res.body?.getReader();
  if (!reader) return Buffer.from(await res.arrayBuffer());
  const chunks = [];
  let total = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.length;
    if (total > MAX_DOC_BYTES) {
      await reader.cancel().catch(() => {});
      return null;
    }
    chunks.push(value);
  }
  return Buffer.concat(chunks, total);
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
  const memberRole = String(event?.author?.member_role || '').toLowerCase();
  if (!groupId || !messageId || !senderOpenid) return false;
  if (memberRole === 'admin' || memberRole === 'owner' || event?.author?.bot) return false;

  const { plainTexts, cardTexts, docs } = collectMessageArtifacts(event);
  let violationKind = '';
  let blockedHosts = [];
  let offendingDocName = '';

  const textHosts = extractDisallowedLinks(plainTexts.join('\n'));
  if (textHosts.length) {
    violationKind = 'text';
    blockedHosts = textHosts;
  }

  if (!blockedHosts.length && cardTexts.length) {
    const cardHosts = extractDisallowedLinks(cardTexts.join('\n'));
    if (cardHosts.length) {
      violationKind = 'card';
      blockedHosts = cardHosts;
    }
  }

  if (!blockedHosts.length && docs.length) {
    for (const doc of docs) {
      try {
        const buf = await fetchAttachmentBuffer(doc.url);
        if (!buf) continue;
        const docHosts = scanDocumentBuffer(doc.filename, buf);
        if (docHosts.length) {
          violationKind = 'doc';
          blockedHosts = docHosts;
          offendingDocName = doc.filename.slice(0, 48);
          break;
        }
      } catch (error) {
        console.warn(JSON.stringify({
          event: 'link_guard_doc_scan_failed',
          group: groupId,
          filename: doc.filename.slice(0, 48),
          error: String(error?.message || error).slice(0, 120),
        }));
      }
    }
  }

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
      JSON.stringify({ at: now, group: groupId, kind: violationKind, host: blockedHosts[0], status: recall.status, code: recall.code, message: recall.message }),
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
  const targetDesc = violationKind === 'doc'
    ? `含非白名单外链的文档${offendingDocName ? `（${offendingDocName}）` : ''}`
    : violationKind === 'card'
      ? '含非白名单外链的分享卡片/转发消息'
      : '非白名单外链';
  const detailLines = isRepeat
    ? [
      `已撤回${targetDesc}，因 24 小时内再次触发外链拦截，${muteNote}。`,
      '如需分享官网/手册、GitHub、Mirror酱、B站或米游社以外的内容，请使用纯文字或联系管理员。',
    ]
    : [
      `已撤回${targetDesc}，${muteNote}（24 小时内再犯将禁言 1 天）。`,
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
    kind: violationKind,
    host: blockedHosts[0],
    strike: nextCount,
    muted: mute.ok,
    muteSeconds,
  }));
  return true;
}
