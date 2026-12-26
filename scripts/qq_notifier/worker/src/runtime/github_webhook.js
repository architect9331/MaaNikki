import { findReleaseCardAsset, formatEvent, formatReleaseParts } from '../format.js';
import {
  attachChannelLinkToParts,
  buildChannelSyncPayload,
  buildGitHubCardNotification,
  shouldNotifyQqGroup,
} from '../github_cards.js';
import { getProjectByRepo } from '../projects.js';
import {
  makeCardId,
  renderOrFetchGitHubCard,
  saveGitHubCardSpec,
  syncToQqChannel,
} from './cards.js';
import { dispatch, enqueue } from './delivery.js';
import { githubSignature, parseBody, readBody } from './utils.js';

export async function githubWebhook(request, env, ctx) {
  const body = await readBody(request);
  if (!await githubSignature(request, body, env)) return new Response('Invalid signature', { status: 401 });
  const payload = parseBody(body);
  const type = request.headers.get('x-github-event');
  if (type === 'ping') return Response.json({ ok: true });
  const project = getProjectByRepo(payload.repository?.full_name, env);
  if (!project) return new Response('Repository not allowed', { status: 403 });
  const delivery = request.headers.get('x-github-delivery');
  if (!delivery || delivery.length > 100) return new Response('Invalid delivery ID', { status: 400 });
  let key = `delivery:${delivery}`;
  let parts;
  let devOnly = Boolean(project.devOnlyRepo);
  let cardJob = null;
  const publicOrigin = new URL(request.url).origin;
  const canRenderCard = Boolean(env.CARD_RENDERER_TOKEN);
  const hasChannelSync = Boolean(env.CHANNEL_SYNC_URL && env.CARD_RENDERER_TOKEN && project.id === 'maapetit');

  if (type === 'release') {
    if (!Number.isSafeInteger(payload.release?.id) || payload.release.id <= 0) return new Response('Invalid release ID', { status: 400 });
    key = `release:${payload.release.id}`;
    if (findReleaseCardAsset(payload) || !canRenderCard) {
      parts = formatReleaseParts(payload, env, project, publicOrigin);
    } else {
      const cardId = await makeCardId(key);
      const card = buildGitHubCardNotification('release', payload, env, project, publicOrigin, cardId);
      if (card) {
        parts = card.parts;
        devOnly = card.devOnly;
        cardJob = { cardId, spec: card.spec };
      } else {
        parts = formatReleaseParts(payload, env, project, publicOrigin);
      }
    }
    if (!parts || !parts.length) return Response.json({ ok: true });
    const channelSync = hasChannelSync ? buildChannelSyncPayload('release', payload, env, project, cardJob?.spec || null) : null;
    if (cardJob) {
      await saveGitHubCardSpec(env, cardJob.cardId, cardJob.spec);
    }
    await enqueue(env, key, type, parts, null, null, [], project.id, devOnly);
    ctx.waitUntil((async () => {
      if (channelSync) {
        await syncToQqChannel(env, key, channelSync, cardJob?.spec || null).catch(() => {});
      }
      if (cardJob) {
        await renderOrFetchGitHubCard(env, ctx, cardJob.cardId, cardJob.spec).catch(() => {});
      }
      await dispatch(env);
    })());
    return Response.json({ ok: true });
  }

  if (canRenderCard) {
    const cardId = await makeCardId(key);
    const card = buildGitHubCardNotification(type, payload, env, project, publicOrigin, cardId);
    if (!card) return Response.json({ ok: true });
    parts = card.parts;
    devOnly = card.devOnly;
    cardJob = { cardId, spec: card.spec };
  } else {
    const message = formatEvent(type, payload, env, project);
    if (!message) return Response.json({ ok: true });
    parts = [message];
  }

  const channelSync = hasChannelSync ? buildChannelSyncPayload(type, payload, env, project, cardJob?.spec || null) : null;
  const notifyGroup = shouldNotifyQqGroup(type, payload, project, hasChannelSync);
  if (!notifyGroup && !channelSync) return Response.json({ ok: true });

  if (channelSync && !notifyGroup) {
    ctx.waitUntil(syncToQqChannel(env, key, channelSync, cardJob?.spec || null).catch(() => {}));
    return Response.json({ ok: true });
  }

  if (channelSync && notifyGroup) {
    if (cardJob) {
      await saveGitHubCardSpec(env, cardJob.cardId, cardJob.spec);
    }
    ctx.waitUntil((async () => {
      const syncRes = await syncToQqChannel(env, key, channelSync, cardJob?.spec || null);
      const label = type === 'workflow_run' ? '频道动态' : '频道讨论';
      const linkedParts = attachChannelLinkToParts(parts, syncRes.shareUrl, label);
      await enqueue(env, key, type, linkedParts, null, null, [], project.id, devOnly);
      if (cardJob) {
        await renderOrFetchGitHubCard(env, ctx, cardJob.cardId, cardJob.spec).catch(() => {});
      }
      await dispatch(env);
    })());
    return Response.json({ ok: true });
  }

  if (cardJob) {
    await saveGitHubCardSpec(env, cardJob.cardId, cardJob.spec);
  }
  await enqueue(env, key, type, parts, null, null, [], project.id, devOnly);
  ctx.waitUntil((async () => {
    if (cardJob) {
      await renderOrFetchGitHubCard(env, ctx, cardJob.cardId, cardJob.spec).catch(() => {});
    }
    await dispatch(env);
  })());
  return Response.json({ ok: true });
}
