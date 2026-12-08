export function getProjects(env) {
  const maanikkiRepo = String(env.REPOSITORY || 'architect9331/MaaNikki').trim();
  const maapetitRepo = String(env.MAAPETIT_REPOSITORY || 'architect9331/MaaPetit').trim();
  const maapetitWebsiteRepo = String(env.MAAPETIT_WEBSITE_REPOSITORY || 'architect9331/MaaPetit-website').trim();
  return [
    {
      id: 'maanikki',
      name: 'MaaNikki',
      repository: maanikkiRepo,
      devOnlyRepositories: [],
      aliases: ['maanikki', 'nikki', '无限暖暖', maanikkiRepo.toLowerCase()],
      assistant: true,
      autonomous: true,
      welcome: true,
      feeds: true,
      strictAtMention: false,
    },
    {
      id: 'maapetit',
      name: 'MaaPetit',
      repository: maapetitRepo,
      devOnlyRepositories: [maapetitWebsiteRepo].filter(Boolean),
      aliases: ['maapetit', 'petit', '星布谷地', maapetitRepo.toLowerCase()],
      assistant: false,
      autonomous: false,
      welcome: false,
      feeds: false,
      strictAtMention: true,
    },
  ];
}

export function getDefaultProject(env) {
  return getProjects(env)[0];
}

export function getProjectById(id, env) {
  const target = String(id ?? '').trim().toLowerCase();
  if (!target) return null;
  return getProjects(env).find(p => p.id === target) ?? null;
}

export function getProjectByRepo(fullName, env) {
  const target = String(fullName ?? '').trim().toLowerCase();
  if (!target) return null;
  for (const p of getProjects(env)) {
    if (p.repository.toLowerCase() === target) {
      return { ...p, activeRepository: p.repository, devOnlyRepo: false };
    }
    const extra = (p.devOnlyRepositories || []).find(r => r.toLowerCase() === target);
    if (extra) {
      return { ...p, activeRepository: extra, devOnlyRepo: true };
    }
  }
  return null;
}

export function resolveProjectSelector(token, env) {
  const target = String(token ?? '').trim().toLowerCase();
  if (!target) return null;
  return getProjects(env).find(p =>
    p.id === target ||
    p.name.toLowerCase() === target ||
    p.repository.toLowerCase() === target ||
    p.aliases.includes(target),
  ) ?? null;
}
