import { createPublicKey, sign, verify } from 'node:crypto';
import {
  handleDevGroupMemberJoin,
  handleDevGroupMemberLeave,
} from '../dev_verify.js';
import { getProjectAssistantConfig } from '../knowledge.js';
import { handleLinkGuardMessage } from '../link_guard.js';
import { getProjectById } from '../projects.js';
import { canConsiderAutonomous, handleAutonomousMessage } from './assistant.js';
import { extractMessageInfo, getAssistantState, recordGroupMessage } from './context.js';
import { sendReply } from './delivery.js';
import {
  GITHUB_COMMANDS,
  handleAssistantMentionCommand,
  handleGitHubCommand,
} from './qq_commands.js';
import { parseBody, qqAccessToken, qqPrivateKey, readBody, recordDiag, seconds } from './utils.js';

export async function qqWebhook(request, env, ctx) {
  const body = await readBody(request);
  const payload = parseBody(body);
  const privateKey = qqPrivateKey(env);
  if (payload.op === 13) {
    const { plain_token: plainToken, event_ts: eventTs } = payload.d ?? {};
    if (
      typeof plainToken !== 'string'
      || typeof eventTs !== 'string'
      || !/^\d{10}$/.test(eventTs)
      || Math.abs(seconds() - Number(eventTs)) > 300
      || !/^[A-Za-z0-9+/=_-]{1,128}$/.test(plainToken)
    ) {
      return new Response('Invalid challenge', { status: 400 });
    }
    return Response.json({ plain_token: plainToken, signature: sign(null, Buffer.from(eventTs + plainToken), privateKey).toString('hex') });
  }
  const signature = request.headers.get('x-signature-ed25519') ?? '';
  const timestamp = request.headers.get('x-signature-timestamp') ?? '';
  if (
    !/^[0-9a-f]{128}$/i.test(signature)
    || !/^\d{10}$/.test(timestamp)
    || Math.abs(seconds() - Number(timestamp)) > 300
    || !verify(null, Buffer.concat([Buffer.from(timestamp), body]), createPublicKey(privateKey), Buffer.from(signature, 'hex'))
  ) {
    return new Response('Invalid signature', { status: 401 });
  }
  const event = payload.d ?? {};
  const group = event.group_openid;
  if (typeof group !== 'string' || !group) return Response.json({ op: 12 });
  if (payload.t === 'GROUP_DEL_ROBOT') {
    await env.DB.batch([
      env.DB.prepare('DELETE FROM notifications WHERE group_id=?').bind(group),
      env.DB.prepare('DELETE FROM subscriptions WHERE group_id=?').bind(group),
    ]);
  } else if (['GROUP_MSG_RECEIVE', 'GROUP_MSG_REJECT'].includes(payload.t)) {
    await env.DB.prepare('UPDATE subscriptions SET enabled=? WHERE group_id=?').bind(Number(payload.t === 'GROUP_MSG_RECEIVE'), group).run();
  } else if (['GROUP_MEMBER_REMOVE', 'GROUP_MEMBER_DEL'].includes(payload.t)) {
    if (event.member_openid) {
      ctx.waitUntil(handleDevGroupMemberLeave(env, group, String(event.member_openid)));
    }
    return Response.json({ op: 12 });
  } else if (['GROUP_ADD_ROBOT', 'GROUP_MEMBER_ADD'].includes(payload.t)) {
    const groupSub = await env.DB.prepare('SELECT project, dev_verify FROM subscriptions WHERE group_id=?').bind(group).first().catch(() => null);
    await recordDiag(env, 'last-qq-event', {
      t: payload.t,
      group,
      hasMember: Boolean(event.member_openid),
      devVerify: Boolean(groupSub?.dev_verify),
      project: groupSub?.project ?? null,
    });
    if (payload.t === 'GROUP_MEMBER_ADD' && groupSub?.dev_verify && event.member_openid) {
      ctx.waitUntil(handleDevGroupMemberJoin(env, { qqAccessToken }, group, String(event.member_openid), Number(event.timestamp || 0)));
      return Response.json({ op: 12 });
    }
    const groupProject = groupSub ? getProjectById(groupSub.project, env) : null;
    if (groupProject?.welcome) {
      const { welcomeText } = getProjectAssistantConfig(groupProject.id);
      if (welcomeText) {
        const state = await getAssistantState(env, group);
        const now = seconds();
        if (now - (state.last_welcome_at || 0) >= 300) {
          await env.DB.prepare('INSERT INTO group_assistant_state(group_id,last_welcome_at) VALUES(?,?) ON CONFLICT(group_id) DO UPDATE SET last_welcome_at=excluded.last_welcome_at')
            .bind(group, now).run().catch(() => {});
          ctx.waitUntil(sendReply(env, group, event.id || null, welcomeText));
        }
      }
    }
  } else if (payload.t === 'GROUP_AT_MESSAGE_CREATE' || payload.t === 'GROUP_MESSAGE_CREATE') {
    if (!event.id) return Response.json({ op: 12 });
    const groupSub = await env.DB.prepare('SELECT project, enabled, dev_verify, link_guard FROM subscriptions WHERE group_id=?').bind(group).first().catch(() => null);
    const groupProject = groupSub ? getProjectById(groupSub.project, env) : null;
    const isExplicitAt = payload.t === 'GROUP_AT_MESSAGE_CREATE';
    const info = extractMessageInfo(event, isExplicitAt, Boolean(groupProject?.strictAtMention));
    const [rawCmd, ...args] = info.cleanText.replace(/^\//, '').split(/\s+/);
    const command = rawCmd || '';
    const isGitHubCommand = info.mentioned && GITHUB_COMMANDS.includes(command);

    if (isGitHubCommand) {
      return handleGitHubCommand(env, ctx, { group, event, groupSub, groupProject, info, command, args });
    }

    if (groupSub?.link_guard) {
      ctx.waitUntil(handleLinkGuardMessage(env, { qqAccessToken }, group, event));
    }

    if (!groupProject?.assistant) return Response.json({ op: 12 });

    const dup = await env.DB.prepare('SELECT 1 AS found FROM group_messages WHERE group_id=? AND msg_id=? LIMIT 1').bind(group, String(event.id)).first().catch(() => null);
    if (dup) return Response.json({ op: 12 });
    const quoteInfo = await recordGroupMessage(env, group, event.id, info, 0);
    const assistantConfig = getProjectAssistantConfig(groupProject.id);
    if (info.mentioned) {
      await handleAssistantMentionCommand(env, ctx, { group, event, groupProject, assistantConfig, info, quoteInfo, command, args });
    } else if (groupProject.autonomous) {
      const state = await getAssistantState(env, group);
      if (canConsiderAutonomous(info.cleanText, info.imageUrls, state, info.senderId, info.hasOtherAtTag)) {
        ctx.waitUntil(handleAutonomousMessage(env, group, event.id, info, quoteInfo, groupProject));
      }
    }
  }
  return Response.json({ op: 12 });
}
