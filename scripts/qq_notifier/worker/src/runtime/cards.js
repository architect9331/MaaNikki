import { getProjectById } from '../projects.js';
import { seconds } from './utils.js';

const RELEASE_CARD_CACHE_TTL_SEC = 86400;
const MAX_RELEASE_CARD_BYTES = 8 * 1024 * 1024;
const GH_CARD_TTL_SEC = 7 * 86400;
const GH_CARD_CACHE_TTL_SEC = 86400;

export async function makeCardId(seed) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(String(seed)));
  const hex = Array.from(new Uint8Array(digest).slice(0, 12), b => b.toString(16).padStart(2, '0')).join('');
  return `gh_${hex}`;
}

export async function saveGitHubCardSpec(env, cardId, spec) {
  const payload = JSON.stringify(spec).slice(0, 16000);
  await env.DB.prepare(
    'INSERT INTO runtime_state(key,value,expires_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at',
  ).bind(`gh-card:${cardId}`, payload, seconds() + GH_CARD_TTL_SEC).run();
}

export async function renderOrFetchGitHubCard(env, ctx, cardId, inlineSpec = null) {
  if (!/^gh_[0-9a-f]{16,48}$/.test(cardId)) {
    return new Response('Not Found', { status: 404 });
  }
  const cacheUrl = `https://qqbot.maanikki.cn/__cache/v1/gh-card/${encodeURIComponent(cardId)}.png`;
  const cacheKey = new Request(cacheUrl, { method: 'GET' });
  let edgeCache = null;
  try {
    edgeCache = caches?.default ?? null;
    if (edgeCache) {
      const hit = await edgeCache.match(cacheKey);
      if (hit) return hit;
    }
  } catch {}

  let specPayload = inlineSpec ? JSON.stringify(inlineSpec) : null;
  if (!specPayload) {
    const row = await env.DB.prepare('SELECT value FROM runtime_state WHERE key=? AND expires_at>?')
      .bind(`gh-card:${cardId}`, seconds()).first().catch(() => null);
    if (!row?.value) return new Response('Card not found', { status: 404 });
    specPayload = row.value;
  }

  const rendererUrl = String(env.CARD_RENDERER_URL || 'https://diagnostics.maanikki.cn/qq-card-render').trim();
  const rendererToken = String(env.CARD_RENDERER_TOKEN || '').trim();
  if (!rendererUrl || !rendererToken) {
    return new Response('Card renderer unavailable', { status: 503 });
  }

  let fetched = null;
  try {
    const res = await fetch(rendererUrl, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${rendererToken}`,
        'Content-Type': 'application/json; charset=utf-8',
      },
      body: specPayload,
      signal: AbortSignal.timeout(9500),
    });
    if (res.ok) {
      const ct = String(res.headers.get('content-type') || '').toLowerCase();
      if (ct.startsWith('image/png')) {
        const buf = await res.arrayBuffer();
        if (buf.byteLength > 100 && buf.byteLength <= MAX_RELEASE_CARD_BYTES) {
          fetched = buf;
        }
      }
    } else {
      console.warn(JSON.stringify({ event: 'gh_card_render_http_error', status: res.status, cardId }));
    }
  } catch (error) {
    console.warn(JSON.stringify({ event: 'gh_card_render_failed', cardId, error: String(error?.message || error).slice(0, 120) }));
  }

  if (!fetched) return new Response('Card render failed', { status: 503 });

  const headers = {
    'Content-Type': 'image/png',
    'Cache-Control': `public, max-age=${GH_CARD_CACHE_TTL_SEC}, s-maxage=${GH_CARD_CACHE_TTL_SEC}`,
    'Access-Control-Allow-Origin': '*',
  };
  const response = new Response(fetched, { status: 200, headers });
  if (edgeCache) {
    const putPromise = edgeCache.put(cacheKey, response.clone()).catch(() => {});
    if (ctx?.waitUntil) ctx.waitUntil(putPromise);
    else await putPromise;
  }
  return response;
}

export async function syncToQqChannel(env, deliveryId, syncPayload, cardSpec) {
  const url = String(env.CHANNEL_SYNC_URL || '').trim();
  const token = String(env.CARD_RENDERER_TOKEN || '').trim();
  const fallbackShare = String(env.CHANNEL_SHARE_URL || 'https://pd.qq.com/s/0nekribfam').trim();
  if (!url || !token || !syncPayload) return { ok: false, shareUrl: fallbackShare };
  try {
    const res = await fetch(url, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json; charset=utf-8',
      },
      body: JSON.stringify({ deliveryId, sync: syncPayload, cardSpec }),
      signal: AbortSignal.timeout(18000),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data?.ok) {
      console.warn(JSON.stringify({ event: 'qq_channel_sync_failed', status: res.status, error: String(data?.error || '').slice(0, 160) }));
      return { ok: false, shareUrl: String(data?.shareUrl || fallbackShare) };
    }
    console.log(JSON.stringify({ event: 'qq_channel_synced', action: data.action || 'ok', ms: data.ms ?? null }));
    return { ok: true, shareUrl: String(data.shareUrl || fallbackShare) };
  } catch (error) {
    console.warn(JSON.stringify({ event: 'qq_channel_sync_error', error: String(error?.message || error).slice(0, 140) }));
    return { ok: false, shareUrl: fallbackShare };
  }
}

export async function handleReleaseCardProxy(request, env, ctx, projectId, tag) {
  const project = getProjectById(projectId, env);
  if (!project || !/^v\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/.test(tag)) {
    return new Response('Not Found', { status: 404 });
  }
  const cacheUrl = `https://qqbot.maanikki.cn/__cache/v1/release-card/${encodeURIComponent(project.id)}/${encodeURIComponent(tag)}.png`;
  const cacheKey = new Request(cacheUrl, { method: 'GET' });
  let edgeCache = null;
  try {
    edgeCache = caches?.default ?? null;
    if (edgeCache) {
      const hit = await edgeCache.match(cacheKey);
      if (hit) return hit;
    }
  } catch {}

  const candidates = [
    `${project.name}-${tag}-release-card.png`,
    'release-card.png',
  ];
  let fetched = null;
  for (const filename of candidates) {
    const upstream = `https://github.com/${project.repository}/releases/download/${encodeURIComponent(tag)}/${encodeURIComponent(filename)}`;
    try {
      const res = await fetch(upstream, {
        redirect: 'follow',
        headers: { 'User-Agent': 'MaaPetit-QQ-Notifier/1.0' },
        signal: AbortSignal.timeout(12000),
      });
      if (!res.ok) continue;
      const contentType = String(res.headers.get('content-type') || '').toLowerCase();
      if (!contentType.startsWith('image/') && contentType !== 'application/octet-stream') continue;
      const buf = await res.arrayBuffer();
      if (!buf.byteLength || buf.byteLength > MAX_RELEASE_CARD_BYTES) continue;
      fetched = buf;
      break;
    } catch {}
  }

  if (!fetched) return new Response('Release card not found', { status: 404 });

  const headers = {
    'Content-Type': 'image/png',
    'Cache-Control': `public, max-age=${RELEASE_CARD_CACHE_TTL_SEC}, s-maxage=${RELEASE_CARD_CACHE_TTL_SEC}`,
    'Access-Control-Allow-Origin': '*',
  };
  const response = new Response(fetched, { status: 200, headers });
  if (edgeCache) {
    const putPromise = edgeCache.put(cacheKey, response.clone()).catch(() => {});
    if (ctx?.waitUntil) ctx.waitUntil(putPromise);
    else await putPromise;
  }
  return response;
}
