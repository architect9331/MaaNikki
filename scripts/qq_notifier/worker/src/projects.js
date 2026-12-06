export function getProjects(env) {
  const maanikkiRepo = String(env.REPOSITORY || 'architect9331/MaaNikki').trim();
  const maapetitRepo = String(env.MAAPETIT_REPOSITORY || 'architect9331/MaaPetit').trim();
  return [
    {
      id: 'maanikki',
      name: 'MaaNikki',
      repository: maanikkiRepo,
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
  return getProjects(env).find(p => p.repository.toLowerCase() === target) ?? null;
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
