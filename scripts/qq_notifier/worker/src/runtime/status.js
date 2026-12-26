import { getProjects } from '../projects.js';
import { qqAccessToken } from './utils.js';

export async function status(env) {
  const groups = await env.DB.prepare('SELECT count(*) AS count FROM subscriptions WHERE enabled=1').first();
  const counts = await env.DB.prepare('SELECT SUM(sent=0 AND attempts<12) AS pending,SUM(sent=0 AND attempts>=12) AS failed,SUM(sent=1) AS sent FROM notifications').first();
  const subRows = await env.DB.prepare('SELECT project, count(*) AS count FROM subscriptions WHERE enabled=1 GROUP BY project').all().catch(() => ({ results: [] }));
  const notifRows = await env.DB.prepare(`SELECT e.project AS project,
    SUM(n.sent=0 AND n.attempts<12) AS pending,
    SUM(n.sent=0 AND n.attempts>=12) AS failed,
    SUM(n.sent=1) AS sent
    FROM notifications n JOIN events e ON e.id=n.event_id GROUP BY e.project`).all().catch(() => ({ results: [] }));
  const msgCount = await env.DB.prepare('SELECT count(*) AS count FROM group_messages').first().catch(() => ({ count: 0 }));
  const codeCount = await env.DB.prepare('SELECT count(*) AS count FROM redeem_codes').first().catch(() => ({ count: 0 }));
  const devVerifyGroups = await env.DB.prepare('SELECT count(*) AS count FROM subscriptions WHERE enabled=1 AND dev_verify=1').first().catch(() => ({ count: 0 }));
  const linkGuardGroups = await env.DB.prepare('SELECT count(*) AS count FROM subscriptions WHERE enabled=1 AND link_guard=1').first().catch(() => ({ count: 0 }));
  const lastLinkGuardSkip = await env.DB.prepare("SELECT value FROM runtime_state WHERE key='last-link-guard-skip'").first().catch(() => null);
  const linkGuardRecent = await env.DB.prepare("SELECT value FROM runtime_state WHERE key='link-guard-recent'").first().catch(() => null);
  const devVerifyStats = await env.DB.prepare(`SELECT
    SUM(status='pending') AS pending,
    SUM(status IN ('verified','manual')) AS verified,
    SUM(status='rejected') AS rejected,
    SUM(status='kicked') AS kicked
    FROM dev_verifications`).first().catch(() => null);
  const lastKickErr = await env.DB.prepare("SELECT value FROM runtime_state WHERE key='last-dev-kick-error'").first().catch(() => null);
  const actCache = await env.DB.prepare("SELECT value FROM runtime_state WHERE key='sra-activity-cache'").first().catch(() => null);
  const lastSync = await env.DB.prepare("SELECT value FROM runtime_state WHERE key='last-feed-sync'").first().catch(() => null);

  let qq;
  try {
    const token = await qqAccessToken(env);
    const response = await fetch('https://api.sgroup.qq.com/users/@me', { headers: { Authorization: `QQBot ${token}`, 'X-Union-Appid': env.QQ_APP_ID }, signal: AbortSignal.timeout(8000) });
    const data = await response.json();
    qq = { ok: response.ok && !!data.id, status: response.status, code: data.code ?? null };
  } catch (error) { qq = { ok: false, status: error.qqStatus ?? null, code: error.code ?? null }; }

  let parsedCache = null;
  let parsedSync = null;
  try { if (actCache?.value) parsedCache = JSON.parse(actCache.value); } catch {}
  try { if (lastSync?.value) parsedSync = JSON.parse(lastSync.value); } catch {}

  const subByProject = new Map((subRows.results || []).map(r => [r.project, Number(r.count || 0)]));
  const notifByProject = new Map((notifRows.results || []).map(r => [r.project, r]));
  const projectSummary = getProjects(env).map(p => {
    const n = notifByProject.get(p.id);
    return {
      id: p.id,
      name: p.name,
      repository: p.repository,
      assistant: p.assistant,
      autonomous: Boolean(p.autonomous),
      feeds: p.feeds,
      groups: subByProject.get(p.id) ?? 0,
      pending: Number(n?.pending ?? 0),
      failed: Number(n?.failed ?? 0),
      sent: Number(n?.sent ?? 0),
    };
  });

  return Response.json({
    delivery_enabled: env.DELIVERY_ENABLED === 'true',
    groups: groups.count,
    pending: counts.pending ?? 0,
    failed: counts.failed ?? 0,
    sent: counts.sent ?? 0,
    projects: projectSummary,
    context_messages: msgCount?.count ?? 0,
    dev_verify: {
      oauth_configured: Boolean(env.GITHUB_OAUTH_CLIENT_ID && env.GITHUB_OAUTH_CLIENT_SECRET),
      groups: devVerifyGroups?.count ?? 0,
      pending: Number(devVerifyStats?.pending ?? 0),
      verified: Number(devVerifyStats?.verified ?? 0),
      rejected: Number(devVerifyStats?.rejected ?? 0),
      kicked: Number(devVerifyStats?.kicked ?? 0),
      last_kick_error: (() => { try { return lastKickErr?.value ? JSON.parse(lastKickErr.value) : null; } catch { return null; } })(),
    },
    link_guard: {
      groups: linkGuardGroups?.count ?? 0,
      last_skip: (() => { try { return lastLinkGuardSkip?.value ? JSON.parse(lastLinkGuardSkip.value) : null; } catch { return null; } })(),
      recent: (() => { try { return linkGuardRecent?.value ? JSON.parse(linkGuardRecent.value) : []; } catch { return []; } })(),
    },
    feeds: {
      version: parsedCache?.version ?? null,
      activities: Array.isArray(parsedCache?.activities) ? parsedCache.activities.length : 0,
      redeem_codes: codeCount?.count ?? 0,
      last_sync: parsedSync,
    },
    qq,
  }, { headers: { 'cache-control': 'no-store' } });
}
