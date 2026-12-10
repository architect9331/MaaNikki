import { clean, findReleaseCardAsset, shouldIgnorePushEvent } from './format.js';

function formatBeijingTime(isoValue) {
  const ts = isoValue ? Date.parse(isoValue) : Date.now();
  const ms = Number.isFinite(ts) ? ts : Date.now();
  const bj = new Date(ms + 8 * 3600_000);
  const mm = String(bj.getUTCMonth() + 1).padStart(2, '0');
  const dd = String(bj.getUTCDate()).padStart(2, '0');
  const hh = String(bj.getUTCHours()).padStart(2, '0');
  const mi = String(bj.getUTCMinutes()).padStart(2, '0');
  return `${mm}-${dd} ${hh}:${mi}`;
}

export function isBotSender(payload) {
  const type = String(payload?.sender?.type || '').toLowerCase();
  const login = String(payload?.sender?.login || '').trim();
  return type === 'bot' || /\[bot\]$/i.test(login);
}

function formatAssociation(assoc, isItemAuthor = false) {
  const a = String(assoc || '').toUpperCase();
  if (a === 'OWNER') return '仓库主';
  if (a === 'MEMBER' || a === 'COLLABORATOR') return '维护者';
  if (isItemAuthor) return '作者';
  if (a === 'CONTRIBUTOR') return '贡献者';
  if (a === 'FIRST_TIME_CONTRIBUTOR') return '首次贡献';
  return '';
}

function cleanInlineMarkdown(text) {
  return String(text ?? '')
    .replaceAll('\0', '')
    .replace(/!\[[^\]]*\]\([^)]+\)/g, '')
    .replace(/<img\b[^>]*>/gi, '')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/<br\s*\/?>/gi, ' ')
    .replace(/<\/?(?:details|summary|p|div|span|b|strong|i|em|code|sub|sup|a|kbd|table|thead|tbody|tr|th|td)\b[^>]*>/gi, ' ')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/__([^_]+)__/g, '$1')
    .replace(/~~([^~]+)~~/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\s+/g, ' ')
    .trim();
}

export function parseMarkdownBlocks(rawBody, maxBlocks = 14) {
  let body = String(rawBody ?? '').replace(/\r\n?/g, '\n');
  // Strip HTML comments (GitHub issue templates are full of them).
  body = body.replace(/<!--[\s\S]*?-->/g, '');

  const mdImgs = body.match(/!\[[^\]]*\]\([^)]+\)/g) || [];
  const htmlImgs = body.match(/<img\b[^>]*>/gi) || [];
  const imageCount = mdImgs.length + htmlImgs.length;

  const lines = body.split('\n');
  const blocks = [];
  let truncated = false;
  let inCode = false;
  let codeLines = [];
  let paraBuf = [];
  let quoteBuf = [];

  const pushBlock = (block) => {
    if (blocks.length >= maxBlocks) {
      truncated = true;
      return false;
    }
    blocks.push(block);
    return true;
  };

  const flushPara = () => {
    if (!paraBuf.length) return;
    const text = cleanInlineMarkdown(paraBuf.join(' '));
    paraBuf = [];
    if (text) pushBlock({ type: 'paragraph', text: text.slice(0, 420) });
  };

  const flushQuote = () => {
    if (!quoteBuf.length) return;
    const text = cleanInlineMarkdown(quoteBuf.join(' '));
    quoteBuf = [];
    if (!text) return;
    // Merge adjacent quote blocks (e.g. multi-paragraph GitHub Quote Reply) so long quotes never starve the actual reply.
    const prev = blocks[blocks.length - 1];
    if (prev && prev.type === 'quote') {
      if (prev.text.length < 220) {
        prev.text = `${prev.text} ${text}`.slice(0, 220);
      }
      return;
    }
    pushBlock({ type: 'quote', text: text.slice(0, 220) });
  };

  for (const rawLine of lines) {
    if (truncated) break;
    const trimmed = rawLine.trim();

    if (/^(?:```|~~~)/.test(trimmed)) {
      if (!inCode) {
        flushPara();
        flushQuote();
        inCode = true;
        codeLines = [];
      } else {
        inCode = false;
        const snippet = codeLines.slice(0, 6).join('\n').trim();
        if (snippet) pushBlock({ type: 'code', text: snippet.slice(0, 500) });
        codeLines = [];
      }
      continue;
    }

    if (inCode) {
      if (codeLines.length < 6) codeLines.push(rawLine.slice(0, 140));
      continue;
    }

    if (!trimmed || /^[-*_]{3,}$/.test(trimmed)) {
      flushPara();
      flushQuote();
      continue;
    }

    // Markdown table separator rows like |---|---|
    if (/^\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?$/.test(trimmed)) {
      continue;
    }

    const headingMatch = trimmed.match(/^#{1,6}\s+(.+)$/);
    if (headingMatch) {
      flushPara();
      flushQuote();
      const text = cleanInlineMarkdown(headingMatch[1]);
      if (text) pushBlock({ type: 'heading', text: text.slice(0, 120) });
      continue;
    }

    const quoteMatch = trimmed.match(/^>\s?(.*)$/);
    if (quoteMatch) {
      flushPara();
      const inner = quoteMatch[1].trim();
      if (inner) quoteBuf.push(inner);
      continue;
    }
    flushQuote();

    const checkMatch = trimmed.match(/^[-*+]\s+\[([ xX])\]\s+(.+)$/);
    if (checkMatch) {
      flushPara();
      const text = cleanInlineMarkdown(checkMatch[2]);
      if (text) pushBlock({ type: 'checkbox', checked: checkMatch[1].toLowerCase() === 'x', text: text.slice(0, 260) });
      continue;
    }

    const bulletMatch = trimmed.match(/^(?:[-*+]\s+|\d+[.)]\s+)(.+)$/);
    if (bulletMatch) {
      flushPara();
      const text = cleanInlineMarkdown(bulletMatch[1]);
      if (text) pushBlock({ type: 'bullet', text: text.slice(0, 280) });
      continue;
    }

    // Compact markdown table row into readable bullet.
    if (trimmed.startsWith('|') && trimmed.endsWith('|') && trimmed.split('|').length >= 4) {
      flushPara();
      const cells = trimmed.slice(1, -1).split('|').map(c => cleanInlineMarkdown(c)).filter(Boolean);
      if (cells.length) pushBlock({ type: 'bullet', text: cells.join(' · ').slice(0, 260) });
      continue;
    }

    const cleanedLine = cleanInlineMarkdown(trimmed);
    if (cleanedLine) paraBuf.push(cleanedLine);
  }

  if (inCode && codeLines.length) {
    const snippet = codeLines.slice(0, 6).join('\n').trim();
    if (snippet) pushBlock({ type: 'code', text: snippet.slice(0, 500) });
  }
  flushQuote();
  flushPara();

  return { blocks, imageCount, truncated };
}

function parseDiffHunk(diffHunk, maxCodeLines = 5) {
  const raw = String(diffHunk ?? '').replace(/\r\n?/g, '\n').trim();
  if (!raw) return [];
  const all = raw.split('\n');
  const out = [];
  if (all[0]?.startsWith('@@')) {
    out.push({ type: 'hunk', text: all[0].slice(0, 120) });
  }
  const rest = all[0]?.startsWith('@@') ? all.slice(1) : all;
  const tail = rest.slice(-maxCodeLines);
  for (const line of tail) {
    const type = line.startsWith('+') ? 'add' : (line.startsWith('-') ? 'del' : 'ctx');
    out.push({ type, text: line.slice(0, 130) });
  }
  return out;
}

function stripProtocol(url) {
  return String(url || '').replace(/^https?:\/\//i, '');
}

function extractLabels(rawLabels) {
  if (!Array.isArray(rawLabels)) return [];
  return rawLabels
    .map(l => ({ name: clean(l?.name, 36, true), color: String(l?.color || '').replace(/[^0-9a-fA-F]/g, '').slice(0, 6) }))
    .filter(l => l.name)
    .slice(0, 8);
}

function blocksToPlainExcerpt(blocks, maxChars = 220) {
  const list = Array.isArray(blocks) ? blocks : [];
  const nonQuotes = list.filter(b => b?.type !== 'quote' && String(b?.text || '').trim());
  const source = nonQuotes.length ? nonQuotes : list;
  const parts = [];
  let len = 0;
  for (const b of source) {
    const t = String(b?.text || '').trim();
    if (!t) continue;
    const piece = b.type === 'bullet' || b.type === 'checkbox' ? `• ${t}` : t;
    if (parts.length && len + piece.length + 1 > maxChars) break;
    parts.push(piece);
    len += piece.length + 1;
  }
  const joined = parts.join('\n');
  return joined.length > maxChars ? `${joined.slice(0, maxChars - 1).trimEnd()}…` : joined;
}

function makeMediaPart({ publicOrigin, cardId, captionLines, fallbackLines, everyoneText = null }) {
  const origin = String(publicOrigin || 'https://qqbot.maanikki.cn').replace(/\/+$/, '');
  const part = {
    type: 'media',
    imageUrl: `${origin}/v1/gh-card/${encodeURIComponent(cardId)}.png`,
    content: captionLines.filter(Boolean).join('\n').slice(0, 600),
    fallbackText: fallbackLines.filter(Boolean).join('\n').slice(0, 1400),
  };
  if (everyoneText) part.everyoneText = everyoneText;
  return part;
}

export function buildGitHubCardNotification(type, payload, env, project, publicOrigin, cardId) {
  const showLinks = env.SHOW_LINKS === 'true';
  const repo = project?.activeRepository || project?.repository || env.REPOSITORY;
  const appName = project?.devOnlyRepo
    ? (String(repo || '').split('/')[1] || project?.name || 'MaaNikki')
    : (project?.name || 'MaaNikki');
  const brand = `${project?.name || 'GitHub'} Dev Bot`;
  const actor = clean(payload?.sender?.login ?? 'GitHub', 40, true);
  const action = String(payload?.action || '');
  const baseDevOnly = Boolean(project?.devOnlyRepo);

  // ---- 1. Issues (opened / closed / reopened)
  if (type === 'issues') {
    if (!['opened', 'closed', 'reopened'].includes(action)) return null;
    const issue = payload.issue ?? {};
    const num = issue.number ?? '';
    const title = clean(issue.title, 180, true) || '(无标题)';
    const url = String(issue.html_url || '');
    const isClosed = action === 'closed';
    const notPlanned = isClosed && issue.state_reason === 'not_planned';
    const badgeState = isClosed ? (notPlanned ? '不予计划' : '已关闭') : (action === 'reopened' ? '重新打开' : '新建');
    const tone = isClosed ? (notPlanned ? 'slate' : 'purple') : 'green';
    const verb = { opened: '新建', closed: '关闭', reopened: '重新打开' }[action];
    const parsed = parseMarkdownBlocks(issue.body, isClosed ? 5 : 14);
    if (!parsed.blocks.length && !parsed.imageCount) {
      parsed.blocks.push({ type: 'paragraph', text: isClosed ? '该 Issue 已关闭。' : '（未填写正文描述）' });
    }
    const spec = {
      kind: 'issue',
      project: appName,
      repo,
      brand,
      badge: `Issue #${num} · ${badgeState}`,
      tone,
      timestamp: formatBeijingTime(issue.updated_at || issue.created_at),
      title,
      actionLabel: `@${actor} ${verb}了 Issue`,
      actorRole: formatAssociation(issue.author_association, false),
      labels: extractLabels(issue.labels),
      blocks: parsed.blocks,
      maxBodyLines: isClosed ? 8 : 20,
      imageCount: parsed.imageCount,
      truncated: parsed.truncated,
      footerPath: stripProtocol(url) || `github.com/${repo}/issues/${num}`,
    };
    const captionLines = [
      `【${appName} · Issue #${num}】@${actor} ${verb}：${title.slice(0, 80)}`,
      showLinks && url ? url : '',
    ];
    const excerpt = blocksToPlainExcerpt(parsed.blocks, 220);
    const fallbackLines = [
      `【GitHub · ${repo}】`,
      `@${actor} ${verb} Issue #${num}：${title}`,
      excerpt,
      showLinks && url ? url : '',
    ];
    return {
      spec,
      parts: [makeMediaPart({ publicOrigin, cardId, captionLines, fallbackLines })],
      devOnly: baseDevOnly,
    };
  }

  // ---- 2. Pull Request (opened / closed / reopened / ready_for_review)
  if (type === 'pull_request') {
    if (!['opened', 'closed', 'reopened', 'ready_for_review'].includes(action)) return null;
    const pr = payload.pull_request ?? {};
    const num = pr.number ?? '';
    const title = clean(pr.title, 180, true) || '(无标题)';
    const url = String(pr.html_url || '');
    const merged = action === 'closed' && Boolean(pr.merged);
    const isDraft = action === 'opened' && Boolean(pr.draft);
    const badgeState = merged ? '已合并'
      : action === 'closed' ? '已关闭'
      : isDraft ? '草稿'
      : action === 'ready_for_review' ? '请求评审'
      : action === 'reopened' ? '重新打开'
      : '新建';
    const tone = merged ? 'purple'
      : action === 'closed' ? 'red'
      : isDraft ? 'slate'
      : action === 'ready_for_review' ? 'blue'
      : 'green';
    const verb = merged ? '合并'
      : isDraft ? '新建草稿'
      : { opened: '新建', closed: '关闭', reopened: '重新打开', ready_for_review: '请求评审' }[action];
    const parsed = parseMarkdownBlocks(pr.body, action === 'closed' ? 6 : 14);
    if (!parsed.blocks.length && !parsed.imageCount) {
      parsed.blocks.push({ type: 'paragraph', text: merged ? '该 Pull Request 已合并到目标分支。' : '（未填写 PR 说明）' });
    }
    const stats = (typeof pr.additions === 'number' && typeof pr.deletions === 'number')
      ? {
        additions: pr.additions,
        deletions: pr.deletions,
        changedFiles: typeof pr.changed_files === 'number' ? pr.changed_files : 0,
        commits: typeof pr.commits === 'number' ? pr.commits : 0,
      }
      : null;
    const spec = {
      kind: 'pr',
      project: appName,
      repo,
      brand,
      badge: `PR #${num} · ${badgeState}`,
      tone,
      timestamp: formatBeijingTime(pr.updated_at || pr.created_at),
      title,
      actionLabel: `@${actor} ${verb}了 Pull Request`,
      actorRole: formatAssociation(pr.author_association, false),
      branch: {
        head: clean(pr.head?.ref, 48, true),
        base: clean(pr.base?.ref, 48, true),
      },
      stats,
      labels: extractLabels(pr.labels),
      blocks: parsed.blocks,
      maxBodyLines: action === 'closed' ? 9 : 20,
      imageCount: parsed.imageCount,
      truncated: parsed.truncated,
      footerPath: stripProtocol(url) || `github.com/${repo}/pull/${num}`,
    };
    const statBrief = stats ? ` (+${stats.additions}/-${stats.deletions})` : '';
    const captionLines = [
      `【${appName} · PR #${num}】@${actor} ${verb}${statBrief}：${title.slice(0, 76)}`,
      showLinks && url ? url : '',
    ];
    const excerpt = blocksToPlainExcerpt(parsed.blocks, 220);
    const fallbackLines = [
      `【GitHub · ${repo}】`,
      `@${actor} ${verb} PR #${num}${statBrief}：${title}`,
      excerpt,
      showLinks && url ? url : '',
    ];
    return {
      spec,
      parts: [makeMediaPart({ publicOrigin, cardId, captionLines, fallbackLines })],
      devOnly: baseDevOnly,
    };
  }

  // ---- 3. Issue & PR Conversation Comments (created, dev groups only)
  if (type === 'issue_comment') {
    if (action !== 'created' || isBotSender(payload)) return null;
    const issue = payload.issue ?? {};
    const comment = payload.comment ?? {};
    const isPr = Boolean(issue.pull_request);
    const num = issue.number ?? '';
    const parentTitle = clean(issue.title, 160, true) || '(无标题)';
    const url = String(comment.html_url || issue.html_url || '');
    const parsed = parseMarkdownBlocks(comment.body, 14);
    if (!parsed.blocks.length && !parsed.imageCount) return null;
    const parentTone = issue.state === 'closed' ? 'purple' : 'green';
    const isAuthor = Boolean(issue.user?.login && comment.user?.login && issue.user.login === comment.user.login);
    const spec = {
      kind: 'comment',
      project: appName,
      repo,
      brand,
      badge: `${isPr ? 'PR' : 'Issue'} #${num} · ${isPr ? '新评论' : '新回复'}`,
      tone: 'blue',
      timestamp: formatBeijingTime(comment.created_at),
      parent: {
        badge: `${isPr ? 'PR' : 'Issue'} #${num}`,
        tone: parentTone,
        title: parentTitle,
      },
      actionLabel: `@${actor} ${isPr ? '评论了 PR' : '回复了 Issue'}`,
      actorRole: formatAssociation(comment.author_association, isAuthor),
      blocks: parsed.blocks,
      maxBodyLines: 20,
      imageCount: parsed.imageCount,
      truncated: parsed.truncated,
      footerPath: stripProtocol(url) || `github.com/${repo}/issues/${num}`,
    };
    const excerpt = blocksToPlainExcerpt(parsed.blocks, 140);
    const captionLines = [
      `【${appName} · ${isPr ? 'PR' : 'Issue'} #${num} ${isPr ? '评论' : '回复'}】@${actor}：${parentTitle.slice(0, 68)}`,
      showLinks && url ? url : '',
    ];
    const fallbackLines = [
      `【GitHub · ${repo}】`,
      `@${actor} ${isPr ? '评论了 PR' : '回复了 Issue'} #${num}（${parentTitle}）`,
      excerpt || (parsed.imageCount ? `[附带 ${parsed.imageCount} 张图片]` : ''),
      showLinks && url ? url : '',
    ];
    return {
      spec,
      parts: [makeMediaPart({ publicOrigin, cardId, captionLines, fallbackLines })],
      devOnly: true,
    };
  }

  // ---- 4. PR Review Summary (submitted, dev groups only)
  if (type === 'pull_request_review') {
    if (action !== 'submitted' || isBotSender(payload)) return null;
    const pr = payload.pull_request ?? {};
    const review = payload.review ?? {};
    const state = String(review.state || '').toLowerCase();
    const hasBody = Boolean(String(review.body || '').trim());
    if (state === 'commented' && !hasBody) return null; // inline comments fire pull_request_review_comment
    if (!['approved', 'changes_requested', 'commented'].includes(state)) return null;

    const num = pr.number ?? '';
    const parentTitle = clean(pr.title, 160, true) || '(无标题)';
    const url = String(review.html_url || pr.html_url || '');
    const metaByState = {
      approved: { badge: '批准合并', tone: 'green', verb: '批准了 PR', emptyMsg: '已审阅通过，建议合并。' },
      changes_requested: { badge: '请求修改', tone: 'red', verb: '请求修改 PR', emptyMsg: '评审提出了修改意见，请查看详情。' },
      commented: { badge: '评审意见', tone: 'blue', verb: '提交了评审意见', emptyMsg: '' },
    }[state];
    const parsed = parseMarkdownBlocks(review.body, 14);
    if (!parsed.blocks.length && !parsed.imageCount && metaByState.emptyMsg) {
      parsed.blocks.push({ type: 'paragraph', text: metaByState.emptyMsg });
    }
    const isAuthor = Boolean(pr.user?.login && review.user?.login && pr.user.login === review.user.login);
    const spec = {
      kind: 'review',
      project: appName,
      repo,
      brand,
      badge: `PR #${num} · ${metaByState.badge}`,
      tone: metaByState.tone,
      timestamp: formatBeijingTime(review.submitted_at),
      parent: {
        badge: `PR #${num}`,
        tone: pr.merged ? 'purple' : (pr.state === 'closed' ? 'red' : 'green'),
        title: parentTitle,
      },
      actionLabel: `@${actor} ${metaByState.verb}`,
      actorRole: formatAssociation(review.author_association, isAuthor),
      blocks: parsed.blocks,
      maxBodyLines: 18,
      imageCount: parsed.imageCount,
      truncated: parsed.truncated,
      footerPath: stripProtocol(url) || `github.com/${repo}/pull/${num}`,
    };
    const excerpt = blocksToPlainExcerpt(parsed.blocks, 160);
    const captionLines = [
      `【${appName} · PR #${num} 评审】@${actor} ${metaByState.verb}：${parentTitle.slice(0, 68)}`,
      showLinks && url ? url : '',
    ];
    const fallbackLines = [
      `【GitHub · ${repo}】`,
      `@${actor} ${metaByState.verb} #${num}（${parentTitle}）`,
      excerpt,
      showLinks && url ? url : '',
    ];
    return {
      spec,
      parts: [makeMediaPart({ publicOrigin, cardId, captionLines, fallbackLines })],
      devOnly: true,
    };
  }

  // ---- 5. PR Inline Code Review Comment (created, dev groups only)
  if (type === 'pull_request_review_comment') {
    if (action !== 'created' || isBotSender(payload)) return null;
    const pr = payload.pull_request ?? {};
    const comment = payload.comment ?? {};
    const num = pr.number ?? '';
    const parentTitle = clean(pr.title, 160, true) || '(无标题)';
    const url = String(comment.html_url || pr.html_url || '');
    const filePath = clean(comment.path, 120, true);
    const lineNo = comment.line || comment.original_line || null;
    const parsed = parseMarkdownBlocks(comment.body, 10);
    if (!parsed.blocks.length && !parsed.imageCount) return null;
    const isAuthor = Boolean(pr.user?.login && comment.user?.login && pr.user.login === comment.user.login);
    const spec = {
      kind: 'review_comment',
      project: appName,
      repo,
      brand,
      badge: `PR #${num} · 代码批注`,
      tone: 'teal',
      timestamp: formatBeijingTime(comment.created_at),
      parent: {
        badge: `PR #${num}`,
        tone: pr.merged ? 'purple' : (pr.state === 'closed' ? 'red' : 'green'),
        title: parentTitle,
      },
      actionLabel: `@${actor} 添加了代码行内批注`,
      actorRole: formatAssociation(comment.author_association, isAuthor),
      fileRef: filePath ? { path: filePath, line: lineNo } : null,
      diffLines: parseDiffHunk(comment.diff_hunk, 5),
      blocks: parsed.blocks,
      maxBodyLines: 14,
      imageCount: parsed.imageCount,
      truncated: parsed.truncated,
      footerPath: stripProtocol(url) || `github.com/${repo}/pull/${num}`,
    };
    const excerpt = blocksToPlainExcerpt(parsed.blocks, 140);
    const fileBrief = filePath ? (lineNo ? `${filePath}:L${lineNo}` : filePath) : `PR #${num}`;
    const captionLines = [
      `【${appName} · PR #${num} 代码批注】@${actor} 批注 ${fileBrief}`,
      showLinks && url ? url : '',
    ];
    const fallbackLines = [
      `【GitHub · ${repo}】`,
      `@${actor} 在 PR #${num} 批注了 ${fileBrief}（${parentTitle}）`,
      excerpt,
      showLinks && url ? url : '',
    ];
    return {
      spec,
      parts: [makeMediaPart({ publicOrigin, cardId, captionLines, fallbackLines })],
      devOnly: true,
    };
  }

  // ---- 6. Push (default branch commits only; ignore branch lifecycle & PR merge duplicates)
  if (type === 'push') {
    if (shouldIgnorePushEvent(payload)) return null;
    const rawRef = String(payload.ref ?? '');
    const branch = clean(rawRef.replace(/^refs\/heads\//, ''), 60, true) || 'main';
    const rawCommits = Array.isArray(payload.commits) ? payload.commits : [];

    const url = String(payload.compare || payload.repository?.html_url || '');
    const addedSet = new Set();
    const modSet = new Set();
    const remSet = new Set();
    for (const c of rawCommits) {
      for (const f of c.added || []) addedSet.add(f);
      for (const f of c.modified || []) modSet.add(f);
      for (const f of c.removed || []) remSet.add(f);
    }
    const commits = rawCommits.slice(0, 8).map(c => ({
      sha: String(c.id || '').slice(0, 7),
      message: clean(String(c.message || '').split('\n')[0], 140, true),
      author: clean(c.author?.username || c.author?.name || '', 30, true),
    }));
    const forcedTag = payload.forced ? '（强推）' : '';
    const title = `推送 ${rawCommits.length} 条提交到 ${branch}${forcedTag}`;
    const spec = {
      kind: 'push',
      project: appName,
      repo,
      brand,
      badge: `Push · ${branch}`,
      tone: 'blue',
      timestamp: formatBeijingTime(payload.head_commit?.timestamp),
      title,
      actionLabel: `@${actor} 推送了代码`,
      branch: { head: branch },
      commits,
      extraCommits: Math.max(0, rawCommits.length - commits.length),
      fileSummary: (addedSet.size || modSet.size || remSet.size)
        ? { added: addedSet.size, modified: modSet.size, removed: remSet.size }
        : null,
      footerPath: stripProtocol(url) || `github.com/${repo}`,
    };
    const captionLines = [
      `【${appName} · Push】@${actor} ${title}`,
      showLinks && url ? url : '',
    ];
    const fallbackLines = [
      `【GitHub · ${repo}】`,
      `@${actor} ${title}`,
      ...commits.slice(0, 5).map(c => `${c.sha} ${c.message}`),
      rawCommits.length > 5 ? `另有 ${rawCommits.length - 5} 条提交` : '',
      showLinks && url ? url : '',
    ];
    return {
      spec,
      parts: [makeMediaPart({ publicOrigin, cardId, captionLines, fallbackLines })],
      devOnly: baseDevOnly,
    };
  }

  // ---- 7. Workflow Run (failure / timed_out / action_required / startup_failure)
  if (type === 'workflow_run') {
    if (action !== 'completed') return null;
    const run = payload.workflow_run ?? {};
    const resultMap = {
      failure: { label: '失败', tone: 'red' },
      timed_out: { label: '超时', tone: 'red' },
      action_required: { label: '待审批', tone: 'amber' },
      startup_failure: { label: '启动失败', tone: 'red' },
    };
    const resMeta = resultMap[run.conclusion];
    if (!resMeta) return null;
    const wfName = clean(run.name || 'Workflow', 120, true);
    const branch = clean(run.head_branch || '', 50, true);
    const url = String(run.html_url || '');
    const headCommit = run.head_commit
      ? [{
        sha: String(run.head_sha || run.head_commit.id || '').slice(0, 7),
        message: clean(String(run.head_commit.message || '').split('\n')[0], 140, true),
        author: clean(run.head_commit.author?.name || actor, 30, true),
      }]
      : [];
    const spec = {
      kind: 'workflow',
      project: appName,
      repo,
      brand,
      badge: `CI · ${resMeta.label}`,
      tone: resMeta.tone,
      timestamp: formatBeijingTime(run.updated_at || run.created_at),
      title: `工作流 ${wfName} #${run.run_number ?? ''}`,
      actionLabel: `触发者 @${actor} · 事件 ${clean(run.event || 'push', 24, true)}`,
      branch: branch ? { head: branch } : null,
      commits: headCommit,
      blocks: headCommit.length ? [] : [{ type: 'paragraph', text: `运行结果：${resMeta.label}，请点击链接查看完整日志。` }],
      footerPath: stripProtocol(url) || `github.com/${repo}/actions`,
    };
    const captionLines = [
      `【${appName} · CI ${resMeta.label}】${wfName}（${branch || 'default'} · #${run.run_number ?? ''}）`,
      showLinks && url ? url : '',
    ];
    const fallbackLines = [
      `【GitHub · ${repo}】`,
      `工作流 ${wfName}：${resMeta.label}`,
      `分支：${branch} · #${run.run_number ?? ''}`,
      showLinks && url ? url : '',
    ];
    return {
      spec,
      parts: [makeMediaPart({ publicOrigin, cardId, captionLines, fallbackLines })],
      devOnly: baseDevOnly,
    };
  }

  // ---- 8. Release without prebuilt release-card.png asset (fallback dynamic Release Card!)
  if (type === 'release') {
    if (action !== 'published' || payload.release?.draft) return null;
    if (findReleaseCardAsset(payload)) return null; // caller uses prebuilt release-card.png proxy
    const rel = payload.release ?? {};
    const tag = clean(rel.tag_name || '新版本', 50, true);
    const relTitle = clean(rel.name || `${appName} ${tag}`, 140, true);
    const url = String(rel.html_url || '');
    const parsed = parseMarkdownBlocks(rel.body, 16);
    if (!parsed.blocks.length) {
      parsed.blocks.push({ type: 'paragraph', text: '新版本已发布，打开软件检查更新即可升级。' });
    }
    const spec = {
      kind: 'release',
      project: appName,
      repo,
      brand: `${appName} Release`,
      badge: `版本发布 · ${tag}`,
      tone: 'teal',
      timestamp: formatBeijingTime(rel.published_at || rel.created_at),
      title: relTitle,
      actionLabel: `@${actor} 发布了新版本`,
      blocks: parsed.blocks,
      maxBodyLines: 22,
      imageCount: parsed.imageCount,
      truncated: parsed.truncated,
      footerPath: stripProtocol(url) || `github.com/${repo}/releases`,
    };
    const captionLines = [
      `【${appName} 更新 · ${tag}】`,
      `主要更新见下图，打开 ${appName} 检查更新即可升级。`,
      showLinks && url ? url : '',
    ];
    const excerpt = blocksToPlainExcerpt(parsed.blocks, 600);
    const fallbackLines = [
      `【${appName} 更新 · ${tag}】`,
      excerpt || '新版本已发布。',
      `更新方式：打开 ${appName}，检查更新。`,
      showLinks && url ? url : '',
    ];
    return {
      spec,
      parts: [makeMediaPart({
        publicOrigin,
        cardId,
        captionLines,
        fallbackLines,
        everyoneText: `${appName} ${tag} 新版本已发布，更新亮点见上图，打开 ${appName} 检查更新即可升级。`,
      })],
      devOnly: baseDevOnly,
    };
  }

  return null;
}
