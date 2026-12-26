import {
  checkGroupKickCapability,
  checkGroupMuteCapability,
  manualUnmuteByCode,
  sweepExpiredDevVerifications,
} from '../dev_verify.js';
import { formatActivitiesReply, formatRedeemCodesReply } from '../feeds.js';
import { checkGroupBotState } from '../link_guard.js';
import { getDefaultProject, getProjectById, getProjects, resolveProjectSelector } from '../projects.js';
import { handleAssistantTurn, sendAndRecordBotReply } from './assistant.js';
import {
  DEFAULT_CONTEXT_LIMIT,
  MAX_CONTEXT_LIMIT,
  MIN_CONTEXT_LIMIT,
  clampContextLimit,
  getAssistantState,
  setGroupContextLimit,
  setGroupMute,
} from './context.js';
import { dispatch, enqueue, sendReply } from './delivery.js';
import { matchBindingCode, qqAccessToken, recordDiag, seconds } from './utils.js';

const BIND_FAIL_LIMIT = 5;
const BIND_FAIL_WINDOW_SEC = 15 * 60;
const ASSISTANT_CTRL_LIMIT = 6;
const ASSISTANT_CTRL_WINDOW_SEC = 5 * 60;

function isAdminAuthorized(env, event) {
  const allowlist = new Set(
    String(env.ADMIN_OPENIDS || '')
      .split(',')
      .map(s => s.trim())
      .filter(Boolean),
  );
  const senderOpenid = String(event?.author?.member_openid ?? event?.author?.id ?? '').trim();
  const memberRole = String(event?.author?.member_role ?? '').trim().toLowerCase();
  if (allowlist.size > 0 && senderOpenid && allowlist.has(senderOpenid)) {
    return { allowed: true, explicit: true };
  }
  if (memberRole === 'owner' || memberRole === 'admin') {
    return { allowed: true, explicit: true };
  }
  if (memberRole) {
    return { allowed: false, explicit: true };
  }
  if (allowlist.size > 0) {
    return { allowed: false, explicit: true };
  }
  // QQ Bot API may omit member_role when no ADMIN_OPENIDS allowlist is set; fall back cleanly.
  return { allowed: true, explicit: false };
}

async function isGroupBindLocked(env, group) {
  const now = seconds();
  const row = await env.DB.prepare('SELECT value, expires_at FROM runtime_state WHERE key=?')
    .bind(`bind-fail:${group}`).first().catch(() => null);
  if (!row || Number(row.expires_at) <= now) return false;
  return (Number.parseInt(String(row.value || '0'), 10) || 0) >= BIND_FAIL_LIMIT;
}

async function recordGroupBindFailure(env, group) {
  const now = seconds();
  const key = `bind-fail:${group}`;
  const row = await env.DB.prepare('SELECT value, expires_at FROM runtime_state WHERE key=?')
    .bind(key).first().catch(() => null);
  let count = 0;
  let expiresAt = now + BIND_FAIL_WINDOW_SEC;
  if (row && Number(row.expires_at) > now) {
    count = Number.parseInt(String(row.value || '0'), 10) || 0;
    expiresAt = Number(row.expires_at);
  }
  await env.DB.prepare(
    'INSERT INTO runtime_state(key,value,expires_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at',
  ).bind(key, String(count + 1), expiresAt).run().catch(() => {});
}

async function clearGroupBindFailures(env, group) {
  await env.DB.prepare('DELETE FROM runtime_state WHERE key=?')
    .bind(`bind-fail:${group}`).run().catch(() => {});
}

async function checkGroupAssistantControlRateLimit(env, group) {
  const now = seconds();
  const key = `asst-ctrl-rl:${group}`;
  const row = await env.DB.prepare('SELECT value, expires_at FROM runtime_state WHERE key=?')
    .bind(key).first().catch(() => null);
  let count = 0;
  let expiresAt = now + ASSISTANT_CTRL_WINDOW_SEC;
  if (row && Number(row.expires_at) > now) {
    count = Number.parseInt(String(row.value || '0'), 10) || 0;
    expiresAt = Number(row.expires_at);
  }
  if (count >= ASSISTANT_CTRL_LIMIT) return false;
  await env.DB.prepare(
    'INSERT INTO runtime_state(key,value,expires_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at',
  ).bind(key, String(count + 1), expiresAt).run().catch(() => {});
  return true;
}

export const GITHUB_COMMANDS = [
  '绑定GitHub',
  '取消GitHub',
  'GitHub状态',
  'GitHub帮助',
  '开启开发群验证',
  '关闭开发群验证',
  '手动解禁',
  '清理未验证',
  '开启禁发外链',
  '关闭禁发外链',
];

export async function handleGitHubCommand(env, ctx, { group, event, groupSub, groupProject, info, command, args }) {
  const cmdGuard = await env.DB.prepare("INSERT OR IGNORE INTO runtime_state(key,value,expires_at) VALUES(?,'1',?)")
    .bind(`qq-cmd:${event.id}`, seconds() + 300).run();
  if (!cmdGuard.meta.changes) return Response.json({ op: 12 });

  const projectListText = getProjects(env).map(p => p.id).join('、');
  let response;
  let branch = command;
  const changes = [];
  let enqueueProjectId = groupProject?.id || getDefaultProject(env).id;

  const isAdminProtectedCmd = ![
    'GitHub状态',
    'GitHub帮助',
  ].includes(command);
  if (isAdminProtectedCmd) {
    const auth = isAdminAuthorized(env, event);
    if (!auth.allowed) {
      await recordDiag(env, 'last-qq-cmd', { group, command, argCount: args.length, branch: 'admin_denied' });
      ctx.waitUntil(sendReply(env, group, event.id, '该管理指令仅限群主/管理员操作。'));
      return Response.json({ op: 12 });
    }
    if (await isGroupBindLocked(env, group)) {
      await recordDiag(env, 'last-qq-cmd', { group, command, argCount: args.length, branch: 'bind_locked' });
      ctx.waitUntil(sendReply(env, group, event.id, '绑定码验证失败次数过多，请 15 分钟后再试。'));
      return Response.json({ op: 12 });
    }
  }

  if (command === '绑定GitHub') {
    const alsoEnableDevVerify = info.cleanText.includes('开启开发群验证');
    const firstLineArgs = info.cleanText.split(/\r?\n/)[0].replace(/^\//, '').trim().split(/\s+/).slice(1);
    const effArgs = alsoEnableDevVerify ? firstLineArgs : args;
    let targetProject = null;
    let code = '';
    if (effArgs.length === 1) {
      targetProject = getDefaultProject(env);
      code = effArgs[0];
    } else if (effArgs.length >= 2) {
      const firstMatch = resolveProjectSelector(effArgs[0], env);
      const lastMatch = resolveProjectSelector(effArgs[effArgs.length - 1], env);
      if (firstMatch) {
        targetProject = firstMatch;
        code = effArgs.slice(1).join(' ');
      } else if (lastMatch) {
        targetProject = lastMatch;
        code = effArgs.slice(0, -1).join(' ');
      }
    }
    if (!targetProject) {
      branch = 'bind_unknown_project';
      response = `未识别的项目名称，可选项目：${projectListText}。\n用法：@机器人 绑定GitHub maapetit 绑定码`;
    } else if (!matchBindingCode(code, env.BINDING_CODE)) {
      await recordGroupBindFailure(env, group);
      branch = 'bind_bad_code';
      response = '绑定码不正确，请联系机器人管理员。';
    } else {
      await clearGroupBindFailures(env, group);
      enqueueProjectId = targetProject.id;
      const devVerifyVal = alsoEnableDevVerify ? 1 : Number(groupSub?.dev_verify || 0);
      if (alsoEnableDevVerify) {
        branch = 'bind_and_dev_verify_ok';
        await env.DB.prepare(`INSERT INTO subscriptions(group_id,enabled,project,dev_verify) VALUES(?,1,?,1)
          ON CONFLICT(group_id) DO UPDATE SET enabled=1,project=excluded.project,dev_verify=1`)
          .bind(group, targetProject.id).run();
        ctx.waitUntil((async () => {
          const [muteCap, kickCap] = await Promise.all([
            checkGroupMuteCapability(env, qqAccessToken, group),
            checkGroupKickCapability(env, qqAccessToken, group),
          ]);
          const kickNote = kickCap.ok
            ? '已确认移除成员权限正常（超 5 分钟未验证将自动移出）。'
            : `移除成员权限未开启（code=${kickCap.code ?? kickCap.status}：${kickCap.message || '请在群机器人设置中开启「移除群成员」权限'}），暂仅自动禁言。`;
          const msg = muteCap.ok
            ? `已订阅 ${targetProject.repository} 通知，并开启开发群 GitHub 开发者验证（已确认群管理员禁言权限）。${kickNote}`
            : `已订阅 ${targetProject.repository} 通知并开启开发群验证，但当前检测到禁言权限异常（${muteCap.message || muteCap.code || '未知错误'}），请把机器人设为群管理员。${kickNote}`;
          await recordDiag(env, 'last-qq-cmd', { group, command, argCount: args.length, branch, capOk: muteCap.ok, kickCapOk: kickCap.ok });
          await sendReply(env, group, event.id, msg);
        })());
        return Response.json({ op: 12 });
      }
      changes.push(env.DB.prepare(`INSERT INTO subscriptions(group_id,enabled,project,dev_verify) VALUES(?,1,?,?)
        ON CONFLICT(group_id) DO UPDATE SET enabled=1,project=excluded.project,dev_verify=excluded.dev_verify`)
        .bind(group, targetProject.id, devVerifyVal));
      branch = 'bind_ok';
      response = targetProject.feeds
        ? `已订阅 ${targetProject.repository} 的提交、Issue、PR、版本发布、工作流异常以及无限暖暖活动/兑换码推送。请在机器人资料中开启主动消息。`
        : `已订阅 ${targetProject.repository} 的提交、Issue、PR、版本发布和工作流异常。请在机器人资料中开启主动消息。`;
    }
  } else if (command === '取消GitHub') {
    if (!matchBindingCode(args.join(' '), env.BINDING_CODE)) {
      await recordGroupBindFailure(env, group);
      branch = 'unbind_bad_code';
      response = '绑定码不正确，请联系机器人管理员。';
    } else {
      await clearGroupBindFailures(env, group);
      branch = 'unbind_ok';
      await env.DB.batch([
        env.DB.prepare('DELETE FROM notifications WHERE group_id=?').bind(group),
        env.DB.prepare('DELETE FROM subscriptions WHERE group_id=?').bind(group),
      ]);
      ctx.waitUntil(sendReply(env, group, event.id, '本群已取消 GitHub 通知。'));
      await recordDiag(env, 'last-qq-cmd', { group, command, argCount: args.length, branch });
      return Response.json({ op: 12 });
    }
  }
  else if (command === '开启开发群验证') {
    let targetProject = groupProject || getProjectById('maapetit', env) || getDefaultProject(env);
    let code = args.join(' ');
    if (args.length >= 2) {
      const maybeProj = resolveProjectSelector(args[0], env);
      if (maybeProj) {
        targetProject = maybeProj;
        code = args.slice(1).join(' ');
      }
    }
    if (!matchBindingCode(code, env.BINDING_CODE)) {
      await recordGroupBindFailure(env, group);
      branch = 'dev_verify_bad_code';
      response = '绑定码不正确，请联系机器人管理员。';
    } else {
      await clearGroupBindFailures(env, group);
      branch = 'dev_verify_on';
      await env.DB.prepare(`INSERT INTO subscriptions(group_id,enabled,project,dev_verify) VALUES(?,1,?,1)
        ON CONFLICT(group_id) DO UPDATE SET enabled=1,dev_verify=1`).bind(group, targetProject.id).run();
      ctx.waitUntil((async () => {
        const [muteCap, kickCap] = await Promise.all([
          checkGroupMuteCapability(env, qqAccessToken, group),
          checkGroupKickCapability(env, qqAccessToken, group),
        ]);
        const kickNote = kickCap.ok
          ? '超时 5 分钟未验证将自动移出本群。'
          : `当前未开启机器人「移除群成员」权限（code=${kickCap.code ?? kickCap.status}：${kickCap.message || '请群主在群机器人设置中打开移除群成员权限'}），开启后将自动移出超 5 分钟未验证成员。`;
        const msg = muteCap.ok
          ? `本群已绑定 ${targetProject.repository} 并开启开发群 GitHub 开发者验证（已确认机器人具备群管理员禁言权限）。新成员入群后将先自动禁言并下发 10 位验证码，通过验证后自动解禁；${kickNote}`
          : `本群已绑定 ${targetProject.repository} 并开启开发群 GitHub 开发者验证，但当前检测到禁言权限异常（${muteCap.message || muteCap.code || '未知错误'}）。请先在群设置中把机器人设为管理员，否则无法自动禁言/解禁。${kickNote}`;
        await recordDiag(env, 'last-qq-cmd', { group, command, argCount: args.length, branch, capOk: muteCap.ok, kickCapOk: kickCap.ok });
        await sendReply(env, group, event.id, msg);
      })());
      return Response.json({ op: 12 });
    }
  } else if (command === '关闭开发群验证') {
    if (!matchBindingCode(args.join(' '), env.BINDING_CODE)) {
      await recordGroupBindFailure(env, group);
      branch = 'dev_verify_off_bad_code';
      response = '绑定码不正确，请联系机器人管理员。';
    } else {
      await clearGroupBindFailures(env, group);
      branch = 'dev_verify_off';
      await env.DB.prepare('UPDATE subscriptions SET dev_verify=0 WHERE group_id=?').bind(group).run();
      response = '本群已关闭开发群 GitHub 开发者验证。';
    }
  } else if (command === '手动解禁') {
    if (args.length < 2 || !matchBindingCode(args.slice(1).join(' '), env.BINDING_CODE)) {
      await recordGroupBindFailure(env, group);
      branch = 'unmute_bad_code';
      response = '用法：@机器人 手动解禁 10位验证码 绑定码';
    } else {
      await clearGroupBindFailures(env, group);
      branch = 'unmute_ok';
      const targetCode = args[0];
      ctx.waitUntil((async () => {
        const msg = await manualUnmuteByCode(env, { qqAccessToken }, group, targetCode);
        await recordDiag(env, 'last-qq-cmd', { group, command, argCount: args.length, branch });
        await sendReply(env, group, event.id, msg);
      })());
      return Response.json({ op: 12 });
    }
  } else if (command === '清理未验证') {
    if (!matchBindingCode(args.join(' '), env.BINDING_CODE)) {
      await recordGroupBindFailure(env, group);
      branch = 'sweep_bad_code';
      response = '用法：@机器人 清理未验证 绑定码';
    } else if (!groupSub?.dev_verify) {
      await clearGroupBindFailures(env, group);
      branch = 'sweep_not_enabled';
      response = '本群未开启开发群验证，无需清理。';
    } else {
      await clearGroupBindFailures(env, group);
      branch = 'sweep_ok';
      ctx.waitUntil((async () => {
        const res = await sweepExpiredDevVerifications(env, { qqAccessToken }, { targetGroupId: group, force: true });
        let msg;
        if (res.permissionError) {
          msg = `无法执行移出（code=${res.permissionError.code ?? res.permissionError.status}）：${res.permissionError.message || '请群主在群机器人设置中开启「移除群成员」权限'}。`;
        } else if (res.checked === 0) {
          msg = '当前没有超过 5 分钟未完成验证的成员。';
        } else {
          msg = `已检查 ${res.checked} 名超时未验证成员：成功移出 ${res.kicked} 人${res.skipped ? `，跳过 ${res.skipped} 人（可能已退群或无权移出）` : ''}。`;
        }
        await recordDiag(env, 'last-qq-cmd', { group, command, argCount: args.length, branch, res });
        await sendReply(env, group, event.id, msg);
      })());
      return Response.json({ op: 12 });
    }
  } else if (command === '开启禁发外链') {
    if (!matchBindingCode(args.join(' '), env.BINDING_CODE)) {
      await recordGroupBindFailure(env, group);
      branch = 'link_guard_on_bad_code';
      response = '用法：@机器人 开启禁发外链 绑定码';
    } else {
      await clearGroupBindFailures(env, group);
      branch = 'link_guard_on';
      const targetProject = groupProject || getProjectById('maapetit', env) || getDefaultProject(env);
      await env.DB.prepare(`INSERT INTO subscriptions(group_id,enabled,project,dev_verify,link_guard) VALUES(?,1,?,0,1)
        ON CONFLICT(group_id) DO UPDATE SET link_guard=1`).bind(group, targetProject.id).run();
      ctx.waitUntil((async () => {
        const state = await checkGroupBotState(env, qqAccessToken, group);
        const isAdmin = state.ok && (state.memberRole === 'admin' || state.memberRole === 'owner');
        const isAllMsg = state.ok && state.recvMsgSetting === 'all';
        const warns = [];
        if (!isAdmin) warns.push('机器人目前还不是本群管理员，请在群设置中将其设为管理员（否则无法撤回与禁言）');
        if (!isAllMsg) warns.push('机器人未开启全量消息接收，请在群机器人设置中开启接收全部群消息');
        const msg = warns.length
          ? `本群已开启非白名单外链自动撤回与禁言（每次禁言 1 分钟；群主/管理员自动豁免），但检测到以下配置待完善：\n- ${warns.join('\n- ')}`
          : '本群已开启非白名单外链自动撤回与禁言（每次禁言 1 分钟；群主/管理员自动豁免），机器人管理员与全量消息权限均已就绪。';
        await recordDiag(env, 'last-qq-cmd', { group, command, argCount: args.length, branch, isAdmin, isAllMsg });
        await sendReply(env, group, event.id, msg);
      })());
      return Response.json({ op: 12 });
    }
  } else if (command === '关闭禁发外链') {
    if (!matchBindingCode(args.join(' '), env.BINDING_CODE)) {
      await recordGroupBindFailure(env, group);
      branch = 'link_guard_off_bad_code';
      response = '用法：@机器人 关闭禁发外链 绑定码';
    } else {
      await clearGroupBindFailures(env, group);
      branch = 'link_guard_off';
      await env.DB.prepare('UPDATE subscriptions SET link_guard=0 WHERE group_id=?').bind(group).run();
      response = '本群已关闭非白名单外链自动撤回与禁言。';
    }
  }
  else if (command === 'GitHub状态') {
    if (!groupSub) {
      branch = 'status_unbound';
      response = `当前群未绑定任何项目。\n可选项目：${projectListText}\n绑定方式：@机器人 绑定GitHub maapetit 绑定码`;
    } else {
      branch = 'status_bound';
      const counts = await env.DB.prepare('SELECT SUM(sent=0 AND attempts<12) AS pending,SUM(sent=0 AND attempts>=12) AS failed FROM notifications WHERE group_id=?').bind(group).first();
      const repoLabel = groupProject?.repository || groupSub.project;
      response = `${repoLabel}\n通知状态：${groupSub.enabled ? '接收中' : '已暂停，请开启主动消息后重新绑定'}\n开发群验证：${groupSub.dev_verify ? '已开启（5 分钟未验证自动移出）' : '未开启'}\n禁发外链：${groupSub.link_guard ? '已开启（白名单放行，触发禁言 1 分钟）' : '未开启'}\n待发送：${counts.pending ?? 0} 条；发送失败：${counts.failed ?? 0} 条`;
    }
  } else {
    branch = 'help';
    response = `GitHub 通知指令：\n绑定GitHub [项目名] 绑定码\nGitHub状态\n取消GitHub 绑定码\n开启开发群验证 绑定码\n关闭开发群验证 绑定码\n手动解禁 10位验证码 绑定码\n清理未验证 绑定码\n开启禁发外链 绑定码\n关闭禁发外链 绑定码\n可选项目：${projectListText}\n请先 @机器人，再发送指令。`;
  }
  await recordDiag(env, 'last-qq-cmd', { group, command, argCount: args.length, branch });
  if (changes.length) {
    await enqueue(env, `qq:${event.id}`, 'reply', [response], group, event.id, changes, enqueueProjectId);
    ctx.waitUntil(dispatch(env));
  } else ctx.waitUntil(sendReply(env, group, event.id, response));
  return Response.json({ op: 12 });
}

export async function handleAssistantMentionCommand(env, ctx, { group, event, groupProject, assistantConfig, info, quoteInfo, command, args }) {
  const lowerCmd = command.toLowerCase();
  if (['帮助', 'help', '菜单', '功能', '指令'].includes(lowerCmd) && args.length === 0) {
    ctx.waitUntil(sendAndRecordBotReply(env, group, event.id, assistantConfig.helpText, info.senderId, false));
  } else if (groupProject.welcome && assistantConfig.welcomeText && ['迎新', '新手', '新人', '上手', '教程'].includes(lowerCmd) && args.length === 0) {
    ctx.waitUntil(sendAndRecordBotReply(env, group, event.id, assistantConfig.welcomeText, info.senderId, false));
  } else if (groupProject.feeds && ['活动', '当前活动', '活动日历', '日历', '版本活动'].includes(lowerCmd) && args.length === 0) {
    ctx.waitUntil(formatActivitiesReply(env).then(reply => sendAndRecordBotReply(env, group, event.id, reply, info.senderId, false)));
  } else if (groupProject.feeds && ['兑换码', '礼包码', '福利码', '最新兑换码'].includes(lowerCmd) && args.length === 0) {
    ctx.waitUntil(formatRedeemCodesReply(env).then(reply => sendAndRecordBotReply(env, group, event.id, reply, info.senderId, false)));
  } else if (groupProject.autonomous && ['安静', '闭嘴', '潜水', '静音'].includes(lowerCmd)) {
    const auth = isAdminAuthorized(env, event);
    if (!auth.allowed) {
      ctx.waitUntil(sendReply(env, group, event.id, '静音控制指令仅限群主/管理员使用。'));
    } else if (!await checkGroupAssistantControlRateLimit(env, group)) {
      ctx.waitUntil(sendReply(env, group, event.id, '操作过于频繁，请稍后再试。'));
    } else {
      const mins = Math.min(1440, Math.max(1, Number.parseInt(args[0] || '60', 10) || 60));
      await setGroupMute(env, group, mins);
      ctx.waitUntil(sendAndRecordBotReply(env, group, event.id, `好的，未来 ${mins} 分钟内我只响应 @ 消息，暂停自动接话（发送「@我 说话」可随时恢复）。`, info.senderId, false));
    }
  } else if (groupProject.autonomous && ['说话', '活跃', '解除静音', '恢复'].includes(lowerCmd) && args.length === 0) {
    const auth = isAdminAuthorized(env, event);
    if (!auth.allowed) {
      ctx.waitUntil(sendReply(env, group, event.id, '解除静音指令仅限群主/管理员使用。'));
    } else if (!await checkGroupAssistantControlRateLimit(env, group)) {
      ctx.waitUntil(sendReply(env, group, event.id, '操作过于频繁，请稍后再试。'));
    } else {
      await setGroupMute(env, group, 0);
      ctx.waitUntil(sendAndRecordBotReply(env, group, event.id, '已恢复自动接话模式。', info.senderId, false));
    }
  } else if (['上下文', 'context'].includes(lowerCmd) && (args.length === 0 || (args.length === 1 && /^\d+$/.test(args[0])))) {
    if (args.length === 0) {
      const state = await getAssistantState(env, group);
      const current = clampContextLimit(state.context_limit, DEFAULT_CONTEXT_LIMIT);
      ctx.waitUntil(sendReply(env, group, event.id, `本群当前默认读取最近 ${current} 条上下文（支持 ${MIN_CONTEXT_LIMIT}～${MAX_CONTEXT_LIMIT} 条；提问时也可直接说「最近50条」「最近2小时」临时扩大，发送「@我 上下文 30」可修改默认值）。`));
    } else {
      const auth = isAdminAuthorized(env, event);
      if (!auth.allowed) {
        ctx.waitUntil(sendReply(env, group, event.id, '修改默认上下文条数仅限群主/管理员使用。'));
      } else if (!await checkGroupAssistantControlRateLimit(env, group)) {
        ctx.waitUntil(sendReply(env, group, event.id, '操作过于频繁，请稍后再试。'));
      } else {
        const updated = await setGroupContextLimit(env, group, args[0]);
        ctx.waitUntil(sendReply(env, group, event.id, `已将本群默认上下文条数设为 ${updated} 条（范围 ${MIN_CONTEXT_LIMIT}～${MAX_CONTEXT_LIMIT} 条；单次提问仍可直接说「最近80条」「最近2小时」临时扩大）。`));
      }
    }
  } else if (['重置', '清空', '清空上下文', 'reset', 'clear'].includes(lowerCmd) && args.length === 0) {
    const auth = isAdminAuthorized(env, event);
    if (!auth.allowed) {
      ctx.waitUntil(sendReply(env, group, event.id, '清空上下文指令仅限群主/管理员使用。'));
    } else if (!await checkGroupAssistantControlRateLimit(env, group)) {
      ctx.waitUntil(sendReply(env, group, event.id, '操作过于频繁，请稍后再试。'));
    } else {
      await env.DB.prepare('DELETE FROM group_messages WHERE group_id=?').bind(group).run().catch(() => {});
      ctx.waitUntil(sendReply(env, group, event.id, '已清空本群的近期对话上下文记忆。'));
    }
  } else {
    ctx.waitUntil(handleAssistantTurn(env, group, event.id, info, quoteInfo, 'explicit', groupProject));
  }
}
