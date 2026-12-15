import { useEffect, useMemo, useState } from 'react';
import { Check, Loader2, Search, Sparkles, X } from 'lucide-react';
import clsx from 'clsx';
import { toast } from 'sonner';
import { primaryButton, secondaryButton } from '@/components/ui/FeaturePage';
import { generateGingerbreadRoutes, type GenerateGingerbreadResponse } from '@/services/routeStudioService';
import { loadMaterialCatalog, type MaterialKind } from './routeTerrain';

interface SelectableMaterial {
  name: string;
  kind: MaterialKind;
  count: number;
  legendary?: boolean;
}

interface SuitOption {
  id: string;
  name: string;
  badge: string;
  desc: string;
  kinds: readonly MaterialKind[];
  defaultRadius: number;
  radiusOptions: ReadonlyArray<readonly [number, string]>;
}

const SUIT_OPTIONS: readonly SuitOption[] = [
  {
    id: 'gingerbread',
    name: '姜饼人 · 幸福雪未融',
    badge: '15m 全品类',
    desc: '植物/昆虫/动物/鱼类全能随行光环，适合一站式扫图',
    kinds: ['plant', 'insect', 'animal', 'fish'],
    defaultRadius: 14.0,
    radiusOptions: [
      [13.5, '13.5 米（保守容差）'],
      [14.0, '14.0 米（推荐 3D 球面）'],
      [14.6, '14.6 米（贴近 15m 边界）'],
    ],
  },
  {
    id: 'firefly_elf_regrow',
    name: '森之涟 · 双倍催熟',
    badge: '植物 15m ×2',
    desc: '15m 瞬采植物，高密集群自动催熟再采，单日产量翻倍',
    kinds: ['plant'],
    defaultRadius: 13.8,
    radiusOptions: [
      [13.2, '13.2 米（保守）'],
      [13.8, '13.8 米（推荐 15m 圆柱）'],
      [14.5, '14.5 米（极限覆盖）'],
    ],
  },
  {
    id: 'firefly_elf',
    name: '森之涟 · 极速单采',
    badge: '植物 15m',
    desc: '不等待催熟动画，一路瞬采横扫植物高密区',
    kinds: ['plant'],
    defaultRadius: 13.8,
    radiusOptions: [
      [13.2, '13.2 米（保守）'],
      [13.8, '13.8 米（推荐 15m 圆柱）'],
      [14.5, '14.5 米（极限覆盖）'],
    ],
  },
  {
    id: 'godmother',
    name: '仙踪绮遇 · 洁净魔法',
    badge: '动物 26.5m',
    desc: '26.5m 大范围动物清洁，开启便捷模式可边走边瞬清',
    kinds: ['animal'],
    defaultRadius: 24.0,
    radiusOptions: [
      [22.0, '22.0 米（保守）'],
      [24.0, '24.0 米（推荐 26.5m 球面）'],
      [25.5, '25.5 米（贴近边界）'],
    ],
  },
  {
    id: 'bonebloom',
    name: '栖骨生花 · 璨花捕影',
    badge: '昆虫 40m 立方',
    desc: '40×40×40m 立方体瞬捕，无高度上限且昆虫不会受惊逃跑',
    kinds: ['insect'],
    defaultRadius: 18.5,
    radiusOptions: [
      [17.0, '±17.0 米（保守）'],
      [18.5, '±18.5 米（推荐 40m 立方）'],
      [19.5, '±19.5 米（极限边界）'],
    ],
  },
  {
    id: 'forest_light',
    name: '花影心期 · 初始网收',
    badge: '昆虫 80m 聚虫',
    desc: '80m 走廊后台聚虫成蝶影，满载或传送前自动用初始网收网',
    kinds: ['insect'],
    defaultRadius: 68.0,
    radiusOptions: [
      [60.0, '60.0 米（稳妥）'],
      [68.0, '68.0 米（推荐 80m 走廊）'],
      [75.0, '75.0 米（极限扫掠）'],
    ],
  },
  {
    id: 'forest_light_bonebloom',
    name: '花影 + 栖骨联动',
    badge: '80m 一网全收',
    desc: '80m 走廊聚虫搭配栖骨生花单次瞬收全部蝶影，效率天花板',
    kinds: ['insect'],
    defaultRadius: 68.0,
    radiusOptions: [
      [60.0, '60.0 米（稳妥）'],
      [68.0, '68.0 米（推荐 80m 走廊）'],
      [75.0, '75.0 米（极限扫掠）'],
    ],
  },
];

const LEGENDARY_SET = new Set([
  '曦光毛团',
  '天星之羽',
  '盛宴毛毡',
  '围兜毛球',
  '玫色天鹅绒',
  '夜色天鹅绒',
  '晴日蝶兰/雨滴蝶兰',
  '烛融花/烛荧花',
  '日光果/星光果',
  '纱裙鱼',
  '拉夫领鱼',
  '贵族卷毛',
  '鹿冠毛团',
  '涅拉羽',
  '裙撑萤',
  '萦花绒团',
  '嫩绿萦芽绒团',
  '淡红萦芽绒团',
  '鹅黄萦芽绒团',
]);

const MAP_OPTIONS = [
  ['', '全地图智能优选'],
  ['miraland', '奇迹大陆（心愿原野 / 伊赞之土 / 西西亚）'],
  ['wanxiang', '万相境'],
  ['danqing', '丹青屿'],
  ['firework', '花焰群岛'],
  ['serenity', '无忧岛'],
] as const;

const MIRALAND_REGIONS = [
  '',
  '花愿镇',
  '微风绿野',
  '小石树田村',
  '石树田无人区',
  '祈愿树林',
  '巨木之森',
  '蜗牛城',
  '埋骨地',
  '西西亚城',
  '茜尔梅斯',
  '茜尔梅斯·浊息之沼',
] as const;

export function RouteGeneratorModal({
  open,
  onClose,
  onGenerated,
}: {
  open: boolean;
  onClose: () => void;
  onGenerated: (res: GenerateGingerbreadResponse) => void;
}) {
  const [suitProfile, setSuitProfile] = useState<string>('gingerbread');
  const [mode, setMode] = useState<'target' | 'max-yield'>('target');
  const [materialsList, setMaterialsList] = useState<SelectableMaterial[]>([]);
  const [selectedMats, setSelectedMats] = useState<string[]>(['晴日蝶兰/雨滴蝶兰']);
  const [kindTab, setKindTab] = useState<'all' | 'legendary' | MaterialKind>('all');
  const [query, setQuery] = useState('');
  const [categorySweep, setCategorySweep] = useState<'all' | MaterialKind>('all');
  const [mapId, setMapId] = useState('');
  const [region, setRegion] = useState('');
  const [topK, setTopK] = useState(3);
  const [quota, setQuota] = useState(0);
  const [radius, setRadius] = useState(14.0);
  const [loading, setLoading] = useState(false);

  const activeSuit = useMemo(
    () => SUIT_OPTIONS.find((s) => s.id === suitProfile) ?? SUIT_OPTIONS[0],
    [suitProfile],
  );

  useEffect(() => {
    if (!open || materialsList.length > 0) return;
    loadMaterialCatalog()
      .then(({ catalogs, spawnersByMap }) => {
        const list: SelectableMaterial[] = [];
        for (const [cid, info] of Object.entries(catalogs)) {
          if (cid === '99' || !info.count) continue;
          list.push({
            name: info.name,
            kind: info.kind,
            count: info.count,
            legendary: LEGENDARY_SET.has(info.name),
          });
        }
        const fishCounts = new Map<string, number>();
        for (const pts of Object.values(spawnersByMap)) {
          for (const p of pts) {
            if (p.kind === 'fish' && p.cond) {
              const cleaned = p.cond.replace(/可能在该钓鱼点出现的鱼类[：:]/g, '');
              for (const sp of cleaned.split(/[、，,/]/)) {
                const name = sp.trim();
                if (name) fishCounts.set(name, (fishCounts.get(name) ?? 0) + 1);
              }
            }
          }
        }
        for (const [fName, cnt] of fishCounts.entries()) {
          list.push({
            name: fName,
            kind: 'fish',
            count: cnt,
            legendary: LEGENDARY_SET.has(fName),
          });
        }
        list.sort((a, b) => Number(Boolean(b.legendary)) - Number(Boolean(a.legendary)) || b.count - a.count);
        setMaterialsList(list);
      })
      .catch(() => {});
  }, [open, materialsList.length]);

  const handleSuitChange = (nextId: string) => {
    const nextSuit = SUIT_OPTIONS.find((s) => s.id === nextId) ?? SUIT_OPTIONS[0];
    setSuitProfile(nextSuit.id);
    setRadius(nextSuit.defaultRadius);
    if (nextSuit.kinds.length === 1) {
      setKindTab(nextSuit.kinds[0]);
      setCategorySweep(nextSuit.kinds[0]);
    } else {
      setKindTab('all');
      setCategorySweep('all');
    }
    if (materialsList.length > 0) {
      const allowedKinds = new Set<MaterialKind>(nextSuit.kinds);
      const validNames = new Set(materialsList.filter((m) => allowedKinds.has(m.kind)).map((m) => m.name));
      setSelectedMats((prev) => prev.filter((name) => validNames.has(name)));
    }
  };

  const filteredMats = useMemo(() => {
    const q = query.trim().toLowerCase();
    const allowedKinds = new Set<MaterialKind>(activeSuit.kinds);
    return materialsList.filter((m) => {
      if (!allowedKinds.has(m.kind)) return false;
      if (kindTab === 'legendary' && !m.legendary) return false;
      if (kindTab !== 'all' && kindTab !== 'legendary' && m.kind !== kindTab) return false;
      if (q && !m.name.toLowerCase().includes(q)) return false;
      return true;
    });
  }, [materialsList, activeSuit, kindTab, query]);

  if (!open) return null;

  const toggleMat = (name: string) => {
    setSelectedMats((prev) => (prev.includes(name) ? prev.filter((item) => item !== name) : [...prev, name]));
  };

  const handleGenerate = async () => {
    if (mode === 'target' && selectedMats.length === 0) {
      toast.error('请至少选择一种目标材料');
      return;
    }
    setLoading(true);
    try {
      const prefixBase = suitProfile === 'gingerbread' ? 'gb_custom' : `aoe_${suitProfile.slice(0, 6)}`;
      const res = await generateGingerbreadRoutes({
        suit_profile: suitProfile,
        mode,
        materials: mode === 'target' ? selectedMats : [],
        category: categorySweep,
        maps: mapId ? [mapId] : [],
        regions: mapId === 'miraland' && region ? [region] : [],
        top_k: topK,
        quota: quota > 0 ? quota : null,
        radius,
        prefix: `${prefixBase}_${Date.now().toString(36).slice(-4)}`,
      });
      if (!res.routes.length) {
        toast.error('所选区域内没有找到可覆盖目标材料的流转之柱路线，请放宽地图或区域限制');
        return;
      }
      toast.success(`已为「${activeSuit.name}」结合 3D 地形生成 ${res.routes.length} 条最优路线！`);
      if (res.mechanism_notes?.length) {
        toast.info(res.mechanism_notes.slice(0, 2).join(' '), { duration: 6000 });
      }
      onGenerated(res);
      onClose();
    } catch (error) {
      toast.error(String(error instanceof Error ? error.message : error));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs">
      <div className="flex max-h-[90vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-border bg-bg-secondary shadow-2xl">
        <div className="flex items-center justify-between border-b border-border px-5 py-3.5">
          <div className="flex items-center gap-2">
            <Sparkles className="h-5 w-5 text-accent" />
            <div>
              <h2 className="text-sm font-semibold text-text-primary">3D 地形智能路线生成器（多套装范围采集）</h2>
              <p className="text-xs text-text-muted">按所选套装的真实采集范围与冷却节奏，结合 3D 地形实时规划最优路线</p>
            </div>
          </div>
          <button onClick={onClose} className="rounded-lg p-1.5 text-text-muted hover:bg-bg-hover hover:text-text-primary">
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="min-h-0 flex-1 space-y-4 overflow-y-auto p-5 text-xs">
          {/* Suit Profile Selector */}
          <div className="space-y-1.5">
            <span className="block font-medium text-text-secondary">选择采集套装能力</span>
            <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-3">
              {SUIT_OPTIONS.map((suit) => {
                const selected = suit.id === suitProfile;
                return (
                  <button
                    key={suit.id}
                    type="button"
                    onClick={() => handleSuitChange(suit.id)}
                    className={clsx(
                      'rounded-xl border p-2 text-left transition-colors',
                      selected
                        ? 'border-accent bg-accent/10 text-text-primary'
                        : 'border-border bg-bg-primary text-text-secondary hover:bg-bg-hover',
                    )}
                  >
                    <div className="flex items-center justify-between gap-1">
                      <span className="truncate font-semibold">{suit.name}</span>
                    </div>
                    <div className="mt-0.5 text-[10px] font-medium text-accent">{suit.badge}</div>
                  </button>
                );
              })}
            </div>
            <p className="text-[11px] text-text-muted">{activeSuit.desc}</p>
          </div>

          {/* Generation Mode */}
          <div className="grid grid-cols-2 gap-2">
            <button
              type="button"
              onClick={() => setMode('target')}
              className={clsx(
                'rounded-xl border p-3 text-left transition-colors',
                mode === 'target' ? 'border-accent bg-accent/10 text-text-primary' : 'border-border bg-bg-primary text-text-secondary hover:bg-bg-hover',
              )}
            >
              <div className="font-semibold">指定材料按需速刷</div>
              <div className="mt-0.5 text-[11px] text-text-muted">选定 1 种或多种目标材料，自动寻找该套装收益最高的流转之柱路线</div>
            </button>
            <button
              type="button"
              onClick={() => setMode('max-yield')}
              className={clsx(
                'rounded-xl border p-3 text-left transition-colors',
                mode === 'max-yield' ? 'border-accent bg-accent/10 text-text-primary' : 'border-border bg-bg-primary text-text-secondary hover:bg-bg-hover',
              )}
            >
              <div className="font-semibold">区域高密大丰收</div>
              <div className="mt-0.5 text-[11px] text-text-muted">不限单一材料，按单位时间产量最大化横扫选定区域的可采集物</div>
            </button>
          </div>

          {mode === 'target' ? (
            <div className="space-y-2.5 rounded-xl border border-border bg-bg-primary p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap gap-1">
                  {([
                    ['all', '全部'],
                    ['legendary', '传奇/稀有'],
                    ['plant', '植物'],
                    ['insect', '昆虫'],
                    ['animal', '动物'],
                    ['fish', '鱼类'],
                  ] as const)
                    .filter(([id]) => id === 'all' || id === 'legendary' || activeSuit.kinds.includes(id))
                    .map(([id, label]) => (
                      <button
                        key={id}
                        type="button"
                        onClick={() => setKindTab(id)}
                        className={clsx(
                          'rounded-lg px-2.5 py-1 text-xs transition-colors',
                          kindTab === id ? 'bg-accent text-white font-medium' : 'bg-bg-secondary text-text-secondary hover:bg-bg-hover',
                        )}
                      >
                        {label}
                      </button>
                    ))}
                </div>
                <div className="relative w-48">
                  <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-text-muted" />
                  <input
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    placeholder="搜索材料名称…"
                    className="w-full rounded-lg border border-border bg-bg-secondary py-1 pl-7 pr-2 text-xs outline-none focus:border-accent"
                  />
                </div>
              </div>

              {selectedMats.length > 0 && (
                <div className="flex flex-wrap items-center gap-1.5 pt-1">
                  <span className="text-text-muted">已选 ({selectedMats.length})：</span>
                  {selectedMats.map((m) => (
                    <button
                      key={m}
                      type="button"
                      onClick={() => toggleMat(m)}
                      className="inline-flex items-center gap-1 rounded-full bg-accent/15 px-2.5 py-0.5 text-xs font-medium text-accent hover:bg-accent/25"
                    >
                      {m}
                      <X className="h-3 w-3" />
                    </button>
                  ))}
                  <button type="button" onClick={() => setSelectedMats([])} className="ml-auto text-[11px] text-text-muted hover:text-text-primary">
                    清空
                  </button>
                </div>
              )}

              <div className="grid max-h-48 grid-cols-3 gap-1.5 overflow-y-auto pt-1 sm:grid-cols-4">
                {filteredMats.map((m) => {
                  const active = selectedMats.includes(m.name);
                  return (
                    <button
                      key={m.name}
                      type="button"
                      onClick={() => toggleMat(m.name)}
                      className={clsx(
                        'flex items-center justify-between rounded-lg border px-2.5 py-1.5 text-left transition-colors',
                        active ? 'border-accent bg-accent/15 font-medium text-accent' : 'border-border bg-bg-secondary text-text-secondary hover:bg-bg-hover',
                      )}
                    >
                      <span className="truncate">{m.name}</span>
                      <span className="ml-1 shrink-0 text-[10px] text-text-muted">{active ? <Check className="h-3 w-3 text-accent" /> : m.count}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          ) : suitProfile === 'gingerbread' ? (
            <div className="space-y-2 rounded-xl border border-border bg-bg-primary p-3">
              <span className="block text-text-secondary">大丰收品类偏好</span>
              <div className="grid grid-cols-5 gap-1.5">
                {([
                  ['all', '全品类综合'],
                  ['plant', '仅植物零停顿'],
                  ['insect', '仅昆虫捕捉'],
                  ['animal', '仅动物清洁'],
                  ['fish', '仅鱼类垂钓'],
                ] as const).map(([id, label]) => (
                  <button
                    key={id}
                    type="button"
                    onClick={() => setCategorySweep(id)}
                    className={clsx(
                      'rounded-lg border px-2 py-2 text-center transition-colors',
                      categorySweep === id ? 'border-accent bg-accent/15 font-medium text-accent' : 'border-border bg-bg-secondary text-text-secondary hover:bg-bg-hover',
                    )}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>
          ) : null}

          {/* Map, Region, Quota, TopK, Aura Radius */}
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            <label className="block">
              <span className="mb-1 block text-text-secondary">限定地图</span>
              <select
                value={mapId}
                onChange={(e) => {
                  setMapId(e.target.value);
                  setRegion('');
                }}
                className="w-full rounded-lg border border-border bg-bg-primary px-2.5 py-1.5 text-xs outline-none focus:border-accent"
              >
                {MAP_OPTIONS.map(([id, label]) => (
                  <option key={id} value={id}>{label}</option>
                ))}
              </select>
            </label>

            {mapId === 'miraland' && (
              <label className="block">
                <span className="mb-1 block text-text-secondary">限定区域</span>
                <select
                  value={region}
                  onChange={(e) => setRegion(e.target.value)}
                  className="w-full rounded-lg border border-border bg-bg-primary px-2.5 py-1.5 text-xs outline-none focus:border-accent"
                >
                  {MIRALAND_REGIONS.map((r) => (
                    <option key={r} value={r}>{r || '全部区域自动优选'}</option>
                  ))}
                </select>
              </label>
            )}

            <label className="block">
              <span className="mb-1 block text-text-secondary">生成路线条数（1~10）</span>
              <input
                type="number"
                min={1}
                max={10}
                value={topK}
                onChange={(e) => setTopK(Math.max(1, Math.min(10, Number(e.target.value) || 1)))}
                className="w-full rounded-lg border border-border bg-bg-primary px-2.5 py-1.5 text-xs outline-none focus:border-accent"
              />
            </label>

            {mode === 'target' && (
              <label className="block">
                <span className="mb-1 block text-text-secondary">目标收集数量（0 为不限）</span>
                <input
                  type="number"
                  min={0}
                  max={500}
                  step={5}
                  value={quota}
                  onChange={(e) => setQuota(Math.max(0, Number(e.target.value) || 0))}
                  className="w-full rounded-lg border border-border bg-bg-primary px-2.5 py-1.5 text-xs outline-none focus:border-accent"
                />
              </label>
            )}

            <label className="block">
              <span className="mb-1 block text-text-secondary">套装有效采集半径</span>
              <select
                value={radius}
                onChange={(e) => setRadius(Number(e.target.value))}
                className="w-full rounded-lg border border-border bg-bg-primary px-2.5 py-1.5 text-xs outline-none focus:border-accent"
              >
                {activeSuit.radiusOptions.map(([val, label]) => (
                  <option key={val} value={val}>{label}</option>
                ))}
              </select>
            </label>
          </div>
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-border bg-bg-primary px-5 py-3">
          <button type="button" onClick={onClose} className={secondaryButton}>
            取消
          </button>
          <button type="button" onClick={() => void handleGenerate()} disabled={loading} className={primaryButton}>
            {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Sparkles className="h-3.5 w-3.5" />}
            {loading ? '正在结合 3D 地形规划…' : '立即生成并预览'}
          </button>
        </div>
      </div>
    </div>
  );
}
