import {
  handleDevVerifyRequest,
  sweepExpiredDevVerifications,
} from './dev_verify.js';
import { getProjects } from './projects.js';
import {
  handleReleaseCardProxy,
  renderOrFetchGitHubCard,
} from './runtime/cards.js';
import { dispatch } from './runtime/delivery.js';
import {
  handlePublicRedeemCodes,
  pollExternalFeeds,
} from './runtime/feeds_cache.js';
import { githubWebhook } from './runtime/github_webhook.js';
import { qqWebhook } from './runtime/qq_webhook.js';
import { status } from './runtime/status.js';
import { equalSecret, qqAccessToken, seconds } from './runtime/utils.js';

export default {
  async fetch(request, env, ctx) {
    try {
      const url = new URL(request.url);
      if (request.method === 'GET' && url.pathname === '/health') {
        return Response.json({ ok: true, service: 'maanikki-qq-notifier', assistant: true, feeds: true, dev_verify: true, projects: getProjects(env).map(p => p.id) });
      }
      if (url.pathname === '/dev-verify' || url.pathname.startsWith('/dev-verify/')) {
        return await handleDevVerifyRequest(request, env, { qqAccessToken });
      }
      if (request.method === 'GET' && url.pathname === '/v1/redeem-codes') {
        return await handlePublicRedeemCodes(env, ctx);
      }
      const cardMatch = request.method === 'GET' && url.pathname.match(/^\/v1\/release-card\/([a-z0-9_-]+)\/(v[0-9A-Za-z._-]+)\.png$/);
      if (cardMatch) {
        return await handleReleaseCardProxy(request, env, ctx, cardMatch[1], cardMatch[2]);
      }
      const ghCardMatch = request.method === 'GET' && url.pathname.match(/^\/v1\/gh-card\/(gh_[0-9a-f]{16,48})\.png$/);
      if (ghCardMatch) {
        return await renderOrFetchGitHubCard(env, ctx, ghCardMatch[1]);
      }
      if (request.method === 'GET' && url.pathname === '/admin/status') {
        return env.ADMIN_TOKEN && equalSecret(request.headers.get('authorization') || '', `Bearer ${env.ADMIN_TOKEN}`)
          ? await status(env) : new Response('Unauthorized', { status: 401 });
      }
      if (request.method === 'POST' && url.pathname === '/github/webhook') return await githubWebhook(request, env, ctx);
      if (request.method === 'POST' && url.pathname === '/qq/webhook') return await qqWebhook(request, env, ctx);
      return new Response('Not Found', { status: 404 });
    } catch (error) {
      console.error(JSON.stringify({ event: 'request_failed', type: error.name, status: error.status ?? 500 }));
      return new Response(error.status ? error.message : 'Internal error', { status: error.status ?? 500 });
    }
  },
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(pollExternalFeeds(env).then(() => dispatch(env)));
    ctx.waitUntil(sweepExpiredDevVerifications(env, { qqAccessToken }));
    if (Math.floor(controller.scheduledTime / 60000) % 1440 === 0) {
      ctx.waitUntil(env.DB.batch([
        env.DB.prepare('DELETE FROM notifications WHERE sent=1 AND created<?').bind(seconds() - 30 * 86400),
        env.DB.prepare("DELETE FROM events WHERE kind NOT IN ('release','legacy_release','activity','redeem') AND created<? AND id NOT IN (SELECT event_id FROM notifications)").bind(seconds() - 7 * 86400),
        env.DB.prepare('DELETE FROM group_messages WHERE created<?').bind(seconds() - 7 * 86400),
        env.DB.prepare("DELETE FROM runtime_state WHERE (key LIKE 'qq-cmd:%' OR key LIKE 'gh-oauth:%' OR key LIKE 'dev-join:%' OR key LIKE 'dev-kick-perm-backoff:%' OR key LIKE 'link-guard-msg:%' OR key LIKE 'link-strike:%' OR key LIKE 'gh-card:%' OR key LIKE 'dev-verify-rl:%' OR key LIKE 'bind-fail:%' OR key LIKE 'asst-ctrl-rl:%') AND expires_at<?").bind(seconds()),
        env.DB.prepare("DELETE FROM dev_verifications WHERE status NOT IN ('verified','manual') AND expires_at<?").bind(seconds() - 7 * 86400),
      ]));
    }
  },
};
