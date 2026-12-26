import { listPublicRedeemCodes, syncActivities, syncRedeemCodes } from '../feeds.js';
import { enqueue } from './delivery.js';
import { seconds } from './utils.js';

const REDEEM_TTL_SEC = 1800;
const MEM_REDEEM_TTL_SEC = 300;
const REDEEM_CACHE_URL = 'https://qqbot.maanikki.cn/__cache/v1/redeem-codes';
const REDEEM_HEADERS = {
  'Content-Type': 'application/json; charset=utf-8',
  'cache-control': `public, max-age=${REDEEM_TTL_SEC}, s-maxage=${REDEEM_TTL_SEC}, stale-while-revalidate=3600`,
  'access-control-allow-origin': '*',
};

let memNextFeedPoll = 0;
let memRedeemCodes = { payload: '', expiresAt: 0 };

export async function invalidateRedeemCodesCache() {
  memRedeemCodes = { payload: '', expiresAt: 0 };
  try {
    const cache = caches?.default;
    if (cache) await cache.delete(new Request(REDEEM_CACHE_URL, { method: 'GET' }));
  } catch {}
}

export async function handlePublicRedeemCodes(env, ctx) {
  const now = seconds();
  if (memRedeemCodes.payload && memRedeemCodes.expiresAt > now) {
    return new Response(memRedeemCodes.payload, { headers: REDEEM_HEADERS });
  }
  const cacheKey = new Request(REDEEM_CACHE_URL, { method: 'GET' });
  let edgeCache = null;
  try {
    edgeCache = caches?.default ?? null;
    if (edgeCache) {
      const hit = await edgeCache.match(cacheKey);
      if (hit) {
        const body = await hit.text();
        memRedeemCodes = { payload: body, expiresAt: now + MEM_REDEEM_TTL_SEC };
        return new Response(body, { headers: REDEEM_HEADERS });
      }
    }
  } catch {}
  const payload = JSON.stringify(await listPublicRedeemCodes(env));
  memRedeemCodes = { payload, expiresAt: seconds() + MEM_REDEEM_TTL_SEC };
  if (edgeCache) {
    const putPromise = edgeCache.put(cacheKey, new Response(payload, { headers: REDEEM_HEADERS })).catch(() => {});
    if (ctx?.waitUntil) ctx.waitUntil(putPromise);
    else await putPromise;
  }
  return new Response(payload, { headers: REDEEM_HEADERS });
}

export async function pollExternalFeeds(env) {
  const now = seconds();
  if (now < memNextFeedPoll) return;
  const nextPoll = await env.DB.prepare("SELECT expires_at FROM runtime_state WHERE key='next-feed-poll'").first().catch(() => null);
  if (nextPoll && nextPoll.expires_at > now) {
    memNextFeedPoll = nextPoll.expires_at;
    return;
  }

  const lease = crypto.randomUUID();
  const acquired = await env.DB.prepare(`INSERT INTO runtime_state(key,value,expires_at) VALUES('feed-poll-lock',?,?)
    ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at WHERE expires_at<?`)
    .bind(lease, now + 60, now).run();
  if (!acquired.meta.changes) return;

  let actStatus;
  let redeemStatus;
  try {
    try {
      actStatus = await syncActivities(env, enqueue);
    } catch (error) {
      actStatus = { error: String(error?.message || error).slice(0, 120) };
      console.warn(JSON.stringify({ event: 'activity_sync_failed', error: actStatus.error }));
    }
    try {
      redeemStatus = await syncRedeemCodes(env, enqueue);
    } catch (error) {
      redeemStatus = { error: String(error?.message || error).slice(0, 120) };
      console.warn(JSON.stringify({ event: 'redeem_sync_failed', error: redeemStatus.error }));
    }

    if (redeemStatus?.changed) await invalidateRedeemCodesCache();

    const deferSec = Number(redeemStatus?.deferSeconds || 0);
    const interval = deferSec > 0 ? deferSec : 600;
    const finishedAt = seconds();
    const nextAllowedAt = finishedAt + interval;
    const summary = JSON.stringify({ at: finishedAt, activity: actStatus, redeem: redeemStatus });
    await env.DB.batch([
      env.DB.prepare("INSERT INTO runtime_state(key,value,expires_at) VALUES('next-feed-poll','',?) ON CONFLICT(key) DO UPDATE SET expires_at=excluded.expires_at")
        .bind(nextAllowedAt),
      env.DB.prepare("INSERT INTO runtime_state(key,value,expires_at) VALUES('last-feed-sync',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at")
        .bind(summary, finishedAt + 7 * 86400),
    ]);
    memNextFeedPoll = nextAllowedAt;
  } finally {
    await env.DB.prepare("DELETE FROM runtime_state WHERE key='feed-poll-lock' AND value=?").bind(lease).run();
  }
}
