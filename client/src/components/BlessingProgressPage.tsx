import { useEffect, useMemo, useState } from 'react';
import { Image as ImageIcon, RefreshCw, Search } from 'lucide-react';
import { invoke } from '@tauri-apps/api/core';
import clsx from 'clsx';
import { toast } from 'sonner';
import { collectionShareImage } from '@/utils/collectionShareImage';
import { useAccountStateStore, type CollectionKey } from '@/stores/accountStateStore';
import { collectionSlots as slots, collectionKey as keyOf } from '@/utils/blessingProgress';
import { REALM_GOAL_LABELS } from '@/utils/nikkiOptions';
import { useWardrobePlanStore } from '@/services/scoring/wardrobePlanStore';
import { normalizePlanMode } from '@/services/scoring/dominance';
import {
  ALL_REGIONS,
  REGION_META,
  activeRegionOrder,
  blessingSourceRegion,
  isAllRegionsEnabled,
  normalizeRegionConfig,
  regionRank,
  type CollectionRegion,
  type RegionFilterConfig,
} from '@/services/collectionRegions';
import type { PlanMode } from '@/services/scoring/types';
import { useRealmForecast } from '@/services/useRealmForecast';
import { getPearpalLoginState, openPearpalLogin, refreshPearpalStatus, usePearpalStore } from '@/services/pearpalService';
import { isTauri } from '@/utils/paths';
import { BlessingForecastPanel } from './RealmForecastPanel';
import { CollectionRegionFilter } from './CollectionRegionFilter';
import { PearPalIcon } from './PearpalAccount';
import { ManualReadButton, ManualReadLogStrip } from './ManualReadControls';
import { Card, Segmented, Tile, Notices, secondaryButton, type Notice } from './ui/FeaturePage';
import { PlanLayout, PlanListPanel, PlanPanel, bulkButton, planCheckbox, planField } from './CollectionPlan';

const COLOR_FILL: Record<string, string> = {
  蓝: '#4f8fe0',
  绿: '#4cae6b',
  紫: '#9a6fdc',
  粉: '#ec7fae',
  黄: '#e6b53c',
  红: '#e0625c',
  白: '#d9dde3',
  彩: 'conic-gradient(#e0625c, #e6b53c, #4cae6b, #4f8fe0, #9a6fdc, #e0625c)',
};
const number = (value: number) => value.toLocaleString('zh-CN');
const wan = (value: number) =>
  value >= 10000 ? `${(value / 10000).toLocaleString('zh-CN', { maximumFractionDigits: 1 })} 万` : number(value);

function ColorDot({ color, collected, label }: { color: string; collected: boolean; label: string }) {
  return (
    <span
      role="img"
      aria-label={label}
      title={label}
      className={clsx(
        'inline-block h-3.5 w-3.5 shrink-0 rounded-full',
        collected ? 'ring-1 ring-black/10' : 'border border-dashed border-border-strong',
      )}
      style={collected ? { background: COLOR_FILL[color] ?? 'var(--color-accent)' } : undefined}
    />
  );
}

/** 祝福闪光 tab of 收集进度: the same 全收集 / 自选 plan, list, progress block and queue action. */
export function BlessingProgressPanel({ refreshToken }: { refreshToken: number }) {
  const { data, error, loading, refresh } = useAccountStateStore();
  const { payload, materials, load, updateMaterials } = useWardrobePlanStore();
  const wardrobeUpdatedAt = data?.wardrobe?.inventory?.updated_at ?? data?.wardrobe?.last_scan?.updated_at ?? '';
  useEffect(() => {
    if (data?.uid) void load(`${data.uid}:${data.updated_at ?? wardrobeUpdatedAt}:${refreshToken}`);
  }, [data?.uid, data?.updated_at, wardrobeUpdatedAt, refreshToken, load]);

  const planMode: PlanMode = normalizePlanMode(materials.blessing_plan?.mode);
  const isPower = planMode === 'power';
  const chosen = useMemo(() => new Set(materials.blessing_plan?.sets ?? []), [materials.blessing_plan]);
  const regionCfg = useMemo(() => normalizeRegionConfig(materials.blessing_regions), [materials.blessing_regions]);
  const enabledRegions = useMemo(() => new Set(regionCfg.enabled), [regionCfg.enabled]);
  const allRegionsOn = isAllRegionsEnabled(regionCfg);
  const regionOrder = activeRegionOrder(regionCfg);
  const [limit, setLimit] = useState(30);
  const savePlan = (mode: PlanMode, names: Set<string> = chosen) => {
    if (!payload) {
      toast.error('请先在「我的衣柜」读取一次衣柜以确认当前账号，再保存收集计划。');
      return;
    }
    updateMaterials((previous) => ({
      ...previous,
      blessing_plan: {
        mode,
        sets: [...names],
        ...(previous.blessing_plan?.rainbow_reserve ? { rainbow_reserve: previous.blessing_plan.rainbow_reserve } : {}),
      },
    }));
  };
  const saveRainbowReserve = (next: number) => {
    if (!payload) {
      toast.error('请先在「我的衣柜」读取一次衣柜以确认当前账号，再保存直彩预留数量。');
      return;
    }
    const clamped = Math.max(0, Math.min(scopeRainbowTotal || 999, Math.floor(Number.isFinite(next) ? next : 0)));
    updateMaterials((previous) => ({
      ...previous,
      blessing_plan: {
        mode: normalizePlanMode(previous.blessing_plan?.mode),
        sets: [...(previous.blessing_plan?.sets ?? chosen)],
        rainbow_reserve: clamped,
      },
    }));
  };
  const saveRegions = (next: RegionFilterConfig) => {
    if (!payload) {
      toast.error('请先在「我的衣柜」读取一次衣柜以确认当前账号，再保存地区设置。');
      return;
    }
    updateMaterials((previous) => ({ ...previous, blessing_regions: next }));
  };
  const toggleSets = (names: string[], on: boolean) => {
    const next = new Set(chosen);
    for (const name of names) {
      if (on) next.add(name);
      else next.delete(name);
    }
    savePlan('selected', next);
  };

  const [search, setSearch] = useState('');
  const [filter, setFilter] = useState('missing');
  const [listRegion, setListRegion] = useState<'all' | CollectionRegion>('all');
  const [syncingPearpal, setSyncingPearpal] = useState(false);
  const [migratingRegion, setMigratingRegion] = useState(false);
  const pearpalStatus = usePearpalStore((s) => s.status);
  const pearpalBusy = usePearpalStore((s) => s.busy);
  const pearpalState = getPearpalLoginState(pearpalStatus);
  const localRegion = data?.region || data?.account_key?.split(':')[0] || 'CN';
  const pearpalRegion = pearpalStatus.region || (pearpalStatus.server === 'global' ? undefined : 'CN');
  const canClaimLegacyCn = Boolean(
    isTauri() &&
      pearpalState === 'logged_in' &&
      pearpalStatus.uid &&
      data?.uid &&
      pearpalStatus.uid === data.uid &&
      localRegion === 'CN' &&
      pearpalRegion &&
      pearpalRegion !== 'CN',
  );
  const pearpalUidMismatch = Boolean(
    pearpalState === 'logged_in' &&
      pearpalStatus.uid &&
      data?.uid &&
      !canClaimLegacyCn &&
      (pearpalStatus.uid !== data.uid || (pearpalRegion && pearpalRegion !== localRegion)),
  );
  const [extraBling, setExtraBling] = useState(0);
  const [extraParticles, setExtraParticles] = useState(0);

  const {
    entries,
    blessing,
    chosenPreset,
    glowStandalone,
    glowQueued,
    glowComputing,
  } = useRealmForecast({ extraBling, extraParticles, refreshToken });

  const snapshot = data?.blessing;
  const { progress } = blessing;
  const { sets, target, uncertain, rewardPending, pearpalCheck } = progress;
  const resources = snapshot?.pursuit?.resources;
  const probability = data?.catalog?.probability;
  const rolls = data?.observations?.eureka_rolls;
  const {
    isFarmOnly,
    reserveBling: effectiveReserveBling,
    scopeOwned,
    rainbowReserve,
    scopeRainbowOwned,
    scopeRainbowTotal,
    scopeRainbowMissing,
    effectiveScopeTarget,
    effectiveRemaining,
    scopeSetsCount,
    completeSets,
    completeParts,
    rainbowOwned,
    rainbowTotal,
    scopeComplete,
    scopeNext,
    missingBySource,
    presets,
    history,
    needBling,
    spendableBling,
    affordableUpgrades,
    particleTotal,
  } = blessing;

  const enabledGoals = entries.filter((entry) => entry.enabled).map((entry) => entry.goal);
  const glowIdx = enabledGoals.indexOf('glow');
  const queueRank = glowIdx < 0 ? null : glowIdx + 1;
  const precedingNames = glowIdx > 0 ? enabledGoals.slice(0, glowIdx).map((g) => REALM_GOAL_LABELS[g]) : [];

  const migrateLegacyCnAccount = async () => {
    if (!isTauri() || migratingRegion || !data?.uid || !pearpalRegion || pearpalRegion === 'CN') return;
    setMigratingRegion(true);
    try {
      await invoke('migrate_cn_account_to_region', {
        uid: data.uid,
        targetRegion: pearpalRegion,
      });
      await refresh();
      toast.success(`已将本地历史存档迁移并切换至 ${pearpalRegion}:${data.uid}`);
    } catch (reason) {
      toast.error(String(reason));
    } finally {
      setMigratingRegion(false);
    }
  };

  const syncPearpal = async () => {
    if (!isTauri() || syncingPearpal) return;
    setSyncingPearpal(true);
    try {
      const synced = await invoke<{ uid?: string; region?: string; five_star_colors?: CollectionKey[] }>('pearpal_sync_notebook');
      await refresh();
      void refreshPearpalStatus({ silent: true });
      const latestData = useAccountStateStore.getState().data;
      const currentUid = latestData?.uid;
      const currentRegion = latestData?.region || latestData?.account_key?.split(':')[0] || 'CN';
      const syncedRegion = synced?.region || pearpalRegion || 'CN';
      if (synced?.uid && currentUid && synced.uid === currentUid && currentRegion === 'CN' && syncedRegion !== 'CN') {
        toast.info(
          `已同步国际服（${syncedRegion}）美鸭梨手账；如需将旧本地记录合并到该大区，请点击页面提示中的迁移按钮`,
        );
      } else if (
        synced?.uid &&
        currentUid &&
        (synced.uid !== currentUid || syncedRegion !== currentRegion)
      ) {
        toast.warning(
          `已同步美鸭梨账号（${syncedRegion}:${synced.uid}），但当前页面显示的是游戏账号 ${currentRegion}:${currentUid}；请切换美鸭梨账号以核对当前角色`,
        );
      } else {
        const unlockedCount = Array.isArray(synced?.five_star_colors) ? synced.five_star_colors.length : 0;
        toast.success(
          unlockedCount > 0
            ? `已同步美鸭梨手账祝福闪光图鉴（已解锁 ${unlockedCount} 色）并完成核对`
            : '已同步美鸭梨手账：当前角色暂未解锁五星祝福闪光图鉴',
        );
      }
    } catch (reason) {
      const msg = String(reason);
      if (/登录|过期/.test(msg)) {
        void refreshPearpalStatus({ silent: true });
        toast.error(msg, {
          action: {
            label: '去登录',
            onClick: () => void openPearpalLogin({ switchAccount: false }),
          },
        });
      } else {
        toast.error(msg);
      }
    } finally {
      setSyncingPearpal(false);
    }
  };

  const has = (name: string, slot: string, color: string) => progress.owned.has(keyOf({ name, slot, color }));
  const hasKind = (name: string, colors: string[], slot: string) => colors.some((color) => has(name, slot, color));
  const count = (name: string, colors: string[], slot?: string) =>
    (slot ? [slot] : slots).reduce((n, part) => n + colors.filter((color) => has(name, part, color)).length, 0);
  const inScope = (set: (typeof sets)[number]) => {
    if (planMode === 'selected') return chosen.has(set.name);
    if (allRegionsOn) return true;
    const reg = blessingSourceRegion(set.source);
    return reg !== null && enabledRegions.has(reg);
  };
  const effectiveFilter = isPower && filter === 'rainbow' ? 'missing' : filter;

  const regionCounts = useMemo(() => {
    const counts: Partial<Record<CollectionRegion, string>> = {};
    for (const reg of ALL_REGIONS) {
      const regSets = sets.filter((s) => blessingSourceRegion(s.source) === reg);
      if (!progress.known) {
        counts[reg] = `${regSets.length} 套`;
        continue;
      }
      const rem = regSets.reduce((sum, s) => {
        const owned = isPower
          ? slots.filter((slot) => hasKind(s.name, s.colors, slot)).length
          : count(s.name, s.colors);
        const total = isPower ? slots.length : s.colors.length * 3;
        return sum + Math.max(0, total - owned);
      }, 0);
      counts[reg] = rem > 0 ? `缺 ${rem} ${isPower ? '种' : '色'}` : '已齐';
    }
    return counts;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sets, progress, isPower]);

  const visible = sets.filter((s) => {
    if (planMode !== 'selected' && !inScope(s)) return false;
    const reg = blessingSourceRegion(s.source);
    if (listRegion !== 'all' && reg !== listRegion) return false;
    const owned = isPower
      ? slots.filter((slot) => hasKind(s.name, s.colors, slot)).length
      : count(s.name, s.colors);
    const total = isPower ? slots.length : s.colors.length * 3;
    const onlyRainbow =
      !isPower &&
      owned < total &&
      slots.every((slot) => s.colors.every((color) => color === '彩' || has(s.name, slot, color)));
    return (
      `${s.name} ${s.source}`.includes(search.trim()) &&
      (effectiveFilter === 'all' ||
        (effectiveFilter === 'complete' && owned === total) ||
        (effectiveFilter === 'missing' && owned < total) ||
        (effectiveFilter === 'rainbow' && onlyRainbow))
    );
  });
  const updated = snapshot?.record?.updated_at;
  const copyShareImage = async () => {
    try {
      const blob = await collectionShareImage({
        owned: progress.owned.size,
        target,
        percentage: progress.percentage ?? 0,
        completeSets,
        totalSets: sets.length,
        rainbowOwned,
        rainbowTotal,
      });
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]);
      toast.success('分享图已复制，可以直接粘贴');
    } catch {
      toast.error('复制分享图失败');
    }
  };

  const listed = [...visible].sort((a, b) => {
    const rankDiff =
      regionRank(blessingSourceRegion(a.source), regionOrder) -
      regionRank(blessingSourceRegion(b.source), regionOrder);
    if (rankDiff !== 0) return rankDiff;
    return (missingBySource.get(b.source ?? '') ?? 0) - (missingBySource.get(a.source ?? '') ?? 0);
  });
  const scopeLabel =
    planMode === 'all'
      ? `全收集 · ${number(scopeSetsCount)} 个套组`
      : isPower
        ? `战力 · ${number(scopeSetsCount * slots.length)} 个种类部件`
        : `自选 · ${number(scopeSetsCount)} 个套组`;

  const time = (value: string) => new Date(value).toLocaleString('zh-CN', { hour12: false });
  const notices: Notice[] = [];
  if (error) notices.push({ tone: 'error', text: `无法读取账号状态：${error}` });
  else if (!progress.known)
    notices.push({
      tone: 'info',
      text: loading ? (
        '正在读取本地记录…'
      ) : (
        <>
          尚无完整的五星收藏记录。把五星闪光加入幻境挑战并运行一次，会先自动整理；也可以点「美鸭梨核对」预览图鉴已解锁的颜色。
          {isTauri() && pearpalState !== 'logged_in' && (
            <button
              type="button"
              onClick={() => void openPearpalLogin({ switchAccount: false })}
              className="ml-1 inline-flex items-center font-medium text-accent underline-offset-2 hover:underline"
            >
              {pearpalState === 'expired' ? '重新登录美鸭梨' : '立即登录美鸭梨'}
            </button>
          )}
        </>
      ),
    });
  if (canClaimLegacyCn && pearpalRegion)
    notices.push({
      tone: 'warn',
      text: (
        <>
          检测到同 UID（{data?.uid}）的历史本地存档保存在旧国服目录（CN），而当前登录的美鸭梨角色为国际服（{pearpalRegion}）。如果你此前在国际服游玩时积累了本地扫描记录，可确认合并迁移（原文件会自动保留备份）；若不是同一角色请忽略。
          <button
            type="button"
            disabled={migratingRegion}
            onClick={() => void migrateLegacyCnAccount()}
            className="ml-1.5 font-medium underline underline-offset-2 hover:opacity-80 disabled:opacity-50"
          >
            {migratingRegion ? '迁移中…' : `迁移本地记录到 ${pearpalRegion}`}
          </button>
        </>
      ),
    });
  if (pearpalUidMismatch)
    notices.push({
      tone: 'warn',
      text: (
        <>
          当前登录的美鸭梨账号（{pearpalRegion ? `${pearpalRegion}:` : 'UID '}
          {pearpalStatus.uid}）与本页角色（{localRegion}:{data?.uid}）不一致。
          <button
            type="button"
            onClick={() => void openPearpalLogin({ switchAccount: true })}
            className="ml-1 font-medium underline underline-offset-2 hover:opacity-80"
          >
            切换美鸭梨账号
          </button>
        </>
      ),
    });
  if (!error && progress.known && !progress.localKnown && pearpalCheck.synced)
    notices.push({
      tone: 'info',
      text: '当前展示美鸭梨手账图鉴已解锁的颜色（不含胚子数量、噗灵与粒子存量）；首次运行全收集时仍需扫描游戏内仓库。',
    });
  if (progress.localKnown && pearpalCheck.synced)
    notices.push(
      pearpalCheck.pearpalOnlyCount > 0
        ? {
            tone: 'warn',
            text: `美鸭梨图鉴核对发现 ${pearpalCheck.pearpalOnlyCount} 个图鉴已解锁但本地记录未包含的颜色（可能为手动升级或曾分解旧收藏），下次运行全收集会自动核对相关部位。`,
          }
        : { tone: 'ok', text: `美鸭梨图鉴核对一致（图鉴已解锁 ${pearpalCheck.pearpalCount} 色，未发现遗漏）。` },
    );
  if (uncertain)
    notices.push({
      tone: 'warn',
      text: '存在未确认操作或收藏保护待复核，以下展示上次已确认的记录，下次全收集会自动核对。',
    });
  if (rewardPending)
    notices.push({ tone: 'warn', text: '上次刷取结果待核对，已收藏颜色保留，下次全收集会先处理仓库。' });
  const remaining = effectiveRemaining;
  const scopeRainbowTarget = Math.max(0, scopeRainbowTotal - rainbowReserve);
  const advice = !progress.known
    ? undefined
    : remaining <= 0
      ? {
          title: rainbowReserve > 0 && scopeRainbowMissing > 0 ? '已达预留目标' : '所选范围已收齐',
          detail:
            rainbowReserve > 0 && scopeRainbowMissing > 0
              ? `普通色已全齐，剩余最后 ${number(scopeRainbowMissing)} 个彩色已按直彩预留（${number(rainbowReserve)} 个）停手，留待手动直彩；体力可交给下一项。`
              : '可以把体力用在其他目标了。',
        }
      : needBling
      ? {
          warn: true,
          title: '刷噗灵',
          detail:
            effectiveReserveBling > 0
              ? `扣除保留噗灵（${wan(effectiveReserveBling)}）后不够升级已有胚子，全部体力刷噗灵。`
              : '噗灵不够升级已有胚子，全部体力刷噗灵。',
        }
      : scopeNext?.[1]
        ? {
            title: `刷「${scopeNext[0]}」`,
            detail: isFarmOnly
              ? '已结合仓库里的满级色与未升级胚子折算，刷这个副本期望新色最高。'
              : effectiveReserveBling > 0 && spendableBling != null && spendableBling < 72000
                ? `这里的胚子最可能出新色；噗灵扣除保留（${wan(effectiveReserveBling)}）后不足升级，刷出的胚子会先暂存。`
                : '这里的胚子最可能出新色。',
          }
        : { title: '所选范围已收齐', detail: '可以把体力用在其他目标了。' };

  return (
    <div className="space-y-4">
      <PlanPanel
        goal="glow"
        tone={error || uncertain || rewardPending ? 'warn' : progress.known ? 'ok' : 'idle'}
        basis={
          progress.localKnown && updated ? (
            <>
              闪光记录更新于 {time(updated)} · 已收集 <strong className="tabular-nums text-text-primary">{number(progress.owned.size)}</strong> /{' '}
              {number(target)} 色
            </>
          ) : pearpalCheck.updatedAt ? (
            <>
              按美鸭梨手账 {time(pearpalCheck.updatedAt)} 的图鉴显示 · 已收集{' '}
              <strong className="tabular-nums text-text-primary">{number(progress.owned.size)}</strong> / {number(target)} 色
            </>
          ) : updated ? (
            <>
              闪光记录更新于 {time(updated)} · 已收集 <strong className="tabular-nums text-text-primary">{number(progress.owned.size)}</strong> /{' '}
              {number(target)} 色
            </>
          ) : (
            '尚无收集记录'
          )
        }
        actions={
          <>
            {isTauri() && (
              pearpalState === 'logged_in' ? (
                <button
                  type="button"
                  onClick={() => void syncPearpal()}
                  disabled={syncingPearpal || loading}
                  className={secondaryButton}
                  title="从美鸭梨奇想手账获取图鉴已解锁颜色，核对本地记录有没有遗漏"
                >
                  <RefreshCw className={clsx('h-3.5 w-3.5', syncingPearpal && 'animate-spin')} />
                  美鸭梨核对
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => void openPearpalLogin({ switchAccount: false })}
                  disabled={pearpalBusy}
                  className={
                    pearpalState === 'expired'
                      ? clsx(secondaryButton, 'border-warning/40 text-warning hover:bg-warning/10')
                      : secondaryButton
                  }
                  title={
                    pearpalState === 'expired'
                      ? '美鸭梨登录已过期，重新登录后可核对图鉴'
                      : '登录美鸭梨账号后，可一键核对祝福闪光图鉴'
                  }
                >
                  <PearPalIcon className="h-3.5 w-3.5" />
                  {pearpalState === 'expired' ? '重新登录美鸭梨' : '登录美鸭梨'}
                </button>
              )
            )}
            {progress.known && (
              <button type="button" onClick={() => void copyShareImage()} className={secondaryButton} title="复制分享图（不含 UID）">
                <ImageIcon className="h-3.5 w-3.5" />
                分享图
              </button>
            )}
          </>
        }
        mode={planMode}
        onModeChange={(next) => {
          if (next === 'power' && filter === 'rainbow') setFilter('missing');
          savePlan(next);
        }}
        modeDetail={
          planMode === 'all' ? (
            '全部未收集的五星闪光颜色，按出新色概率跨套组挑选副本。'
          ) : isPower ? (
            '只收集每种套装头、手、脚各任意 1 个满级颜色，不追全异色；已满级的新异色仍会自动锁定，方便后续切回全收集。'
          ) : (
            <>只追勾选套组的缺色，收齐后交给顺序里的下一项，已选 {number(scopeSetsCount)} 个套组。</>
          )
        }
        scopeRow={
          !isPower
            ? {
                label: '直彩预留',
                content: (
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
                    <div className="inline-flex items-center gap-1">
                      <span className="text-xs text-text-secondary">最后</span>
                      <button
                        type="button"
                        aria-label="减少直彩预留数量"
                        disabled={rainbowReserve <= 0}
                        onClick={() => saveRainbowReserve(rainbowReserve - 1)}
                        className="flex h-6 w-6 items-center justify-center rounded-md border border-border bg-bg-primary text-xs font-medium text-text-secondary hover:border-accent hover:text-accent disabled:cursor-not-allowed disabled:opacity-40"
                      >
                        −
                      </button>
                      <input
                        type="number"
                        min={0}
                        max={scopeRainbowTotal || 99}
                        aria-label="预留彩色缺口数量"
                        value={rainbowReserve}
                        onChange={(e) => saveRainbowReserve(Number(e.target.value) || 0)}
                        className="w-12 rounded-md border border-border bg-bg-primary px-1.5 py-0.5 text-center text-xs tabular-nums outline-none focus:border-accent"
                      />
                      <button
                        type="button"
                        aria-label="增加直彩预留数量"
                        disabled={scopeRainbowTotal > 0 && rainbowReserve >= scopeRainbowTotal}
                        onClick={() => saveRainbowReserve(rainbowReserve + 1)}
                        className="flex h-6 w-6 items-center justify-center rounded-md border border-border bg-bg-primary text-xs font-medium text-text-secondary hover:border-accent hover:text-accent disabled:cursor-not-allowed disabled:opacity-40"
                      >
                        +
                      </button>
                      <span className="text-xs text-text-secondary">个彩色即停手</span>
                    </div>
                    <span className="min-w-44 flex-1 text-xs leading-5 text-text-secondary">
                      {rainbowReserve > 0
                        ? `普通色全齐且彩色刷到 ${number(scopeRainbowTarget)} / ${number(scopeRainbowTotal)}（留最后 ${number(rainbowReserve)} 个给满级直变彩色道具）即视为收齐并自动停手。`
                        : '适配 3.0 稀缺「满级闪光直变彩色」道具：留出最后几个高成本彩色手动补齐，设为 0 则追至全彩。'}
                    </span>
                  </div>
                ),
              }
            : undefined
        }
        regionRow={{
          label: '地区规划',
          content: (
            <CollectionRegionFilter
              value={materials.blessing_regions}
              mode={planMode}
              counts={regionCounts}
              onChange={saveRegions}
            />
          ),
        }}
        queueStatus={
          <>
            {isFarmOnly ? '只刷胚子' : '全流程托管'} ·{' '}
            {progress.known
              ? remaining > 0
                ? `还差 ${number(remaining)} ${isPower ? '种' : '色'}`
                : '所选范围已收齐'
              : '首次运行会先整理仓库'}
          </>
        }
        queueHint="顺序、执行方式、保留噗灵与爆仓分解都在「刷取设置」中调整。所选范围收齐前会一直刷闪光，建议把急需的材料排在前面。"
        advice={advice}
      />
      <Notices items={notices} />
      <ManualReadLogStrip modes={['bless_organize', 'bless_upgrade', 'bless_decompose']} />

      <PlanLayout
        list={
          <PlanListPanel
            title={planMode === 'all' ? '全收集包含的套组' : isPower ? '战力模式包含的套组（每部位 1 色）' : '想追全哪些套组'}
            mode={planMode}
            includedCount={scopeSetsCount}
            selectedCount={chosen.size}
            onClear={() => savePlan('selected', new Set())}
            filters={
              <>
                <label className="flex min-w-36 flex-1 items-center gap-1.5">
                  <Search className="h-3.5 w-3.5 text-text-muted" />
                  <input
                    className={clsx(planField, 'w-full')}
                    value={search}
                    onChange={(e) => {
                      setSearch(e.target.value);
                      setLimit(30);
                    }}
                    placeholder="搜索套组或副本"
                    aria-label="搜索套组或副本"
                  />
                </label>
                <select
                  aria-label="地区"
                  className={planField}
                  value={listRegion}
                  onChange={(e) => {
                    setListRegion(e.target.value as typeof listRegion);
                    setLimit(30);
                  }}
                >
                  <option value="all">全部地区</option>
                  {ALL_REGIONS.map((reg) => (
                    <option key={reg} value={reg}>{REGION_META[reg].label}（{REGION_META[reg].version}）</option>
                  ))}
                </select>
                <Segmented
                  label="筛选收集状态"
                  value={effectiveFilter}
                  onChange={(next) => {
                    setFilter(next);
                    setLimit(30);
                  }}
                  options={
                    isPower
                      ? [
                          ['missing', '未收齐'],
                          ['complete', '已收齐'],
                          ['all', '全部'],
                        ]
                      : [
                          ['missing', '未收齐'],
                          ['rainbow', '只缺彩色'],
                          ['complete', '已收齐'],
                          ['all', '全部'],
                        ]
                  }
                />
              </>
            }
            bulk={
              <>
                <span>把当前列表全部：</span>
                <button type="button" onClick={() => toggleSets(listed.map((s) => s.name), true)} className={bulkButton}>
                  勾选
                </button>
                <button type="button" onClick={() => toggleSets(listed.map((s) => s.name), false)} className={bulkButton}>
                  取消勾选
                </button>
              </>
            }
            empty={data && !listed.length ? '没有符合条件的套组' : undefined}
            more={{ shown: limit, total: listed.length, onMore: () => setLimit((value) => value + 30) }}
          >
            {listed.slice(0, limit).map((set) => {
              const owned = isPower
                ? slots.filter((slot) => hasKind(set.name, set.colors, slot)).length
                : count(set.name, set.colors);
              const total = isPower ? slots.length : set.colors.length * 3;
              const picked = planMode === 'selected' && chosen.has(set.name);
              return (
                <div key={set.name} className={clsx('flex items-center gap-2 px-4 py-2 text-xs', picked && 'bg-accent/5')}>
                  {planMode === 'selected' && (
                    <input
                      type="checkbox"
                      aria-label={`选择${set.name}`}
                      checked={picked}
                      className={planCheckbox}
                      onChange={(e) => toggleSets([set.name], e.target.checked)}
                    />
                  )}
                  <div className="w-28 min-w-0 shrink-0">
                    <p className="truncate font-medium text-text-primary" title={set.name}>
                      {set.name}
                    </p>
                    <p className="truncate text-[11px] text-text-muted">
                      {set.source}
                      {set.source === scopeNext?.[0] && !needBling && inScope(set) ? ' · 今日推荐' : ''}
                    </p>
                  </div>
                  <div className="flex min-w-0 flex-1 flex-wrap justify-around gap-x-2 gap-y-1">
                    {slots.map((slot) => (
                      <span key={slot} className="flex items-center gap-1" title={slot}>
                        {set.colors.map((color) => {
                          const collected = has(set.name, slot, color);
                          return (
                            <ColorDot
                              key={color}
                              color={color}
                              collected={collected}
                              label={`${set.name} · ${slot} · ${color}色：${collected ? '已收集' : progress.known ? '未收集' : '未记录'}`}
                            />
                          );
                        })}
                      </span>
                    ))}
                  </div>
                  <span className={clsx('w-12 shrink-0 text-right tabular-nums', owned === total ? 'text-success' : 'text-text-secondary')}>
                    {progress.known ? owned : '—'}/{total}
                  </span>
                </div>
              );
            })}
          </PlanListPanel>
        }
        summary={
          <>
            <Card title={planMode === 'all' ? '收集进度' : isPower ? '战力种类进度' : '所选套组的收集进度'} aside={<span className="text-xs text-text-secondary">{scopeLabel}</span>}>
              <div className="space-y-3 p-4">
                <p className="flex items-baseline gap-2">
                  <strong className="text-3xl font-semibold tabular-nums">{progress.known ? scopeOwned : '—'}</strong>
                  <span className="text-sm text-text-secondary tabular-nums">
                    / {effectiveScopeTarget || '—'} {isPower ? '种' : '色'}
                  </span>
                  {rainbowReserve > 0 && (
                    <span className="rounded bg-accent/10 px-1.5 py-0.5 text-[11px] font-medium text-accent">
                      预留 {rainbowReserve} 彩
                    </span>
                  )}
                  <span className="ml-auto text-lg font-semibold tabular-nums text-accent">
                    {progress.known && effectiveScopeTarget
                      ? Math.min(100, Math.round(((effectiveScopeTarget - remaining) / effectiveScopeTarget) * 100))
                      : '—'}
                    %
                  </span>
                </p>
                <div className="h-1.5 overflow-hidden rounded-full bg-border">
                  <div
                    className={clsx('h-full rounded-full transition-[width]', effectiveScopeTarget && remaining <= 0 ? 'bg-success' : 'bg-accent')}
                    style={{
                      width: `${effectiveScopeTarget ? Math.min(100, ((effectiveScopeTarget - remaining) / effectiveScopeTarget) * 100) : 0}%`,
                    }}
                  />
                </div>
                <div className="grid grid-cols-3 gap-2">
                  <Tile label="收齐套组" value={`${scopeComplete} / ${scopeSetsCount}`} />
                  <Tile label="收齐部位（全部）" value={`${completeParts} / ${sets.length * 3}`} />
                  <Tile
                    label={rainbowReserve > 0 ? '彩色（范围内）' : '彩色（全部）'}
                    value={rainbowReserve > 0 ? `${scopeRainbowOwned} / ${scopeRainbowTarget}` : `${rainbowOwned} / ${rainbowTotal}`}
                    detail={rainbowReserve > 0 ? `总计 ${scopeRainbowTotal}，预留 ${rainbowReserve}` : undefined}
                  />
                </div>
                {planMode === 'selected' && !scopeSetsCount && (
                  <p className="text-xs text-text-secondary">在左侧勾选想追全的套组，这里会显示所选范围的进度与推荐副本。</p>
                )}
              </div>
            </Card>
            <Card title="闪光资源" aside={<span className="text-xs text-text-secondary">运行幻境挑战时自动更新</span>}>
              <div className="grid grid-cols-2 gap-2 p-4 sm:grid-cols-3">
                <Tile
                  label="噗灵"
                  value={resources?.bling == null ? '待读取' : wan(resources.bling)}
                  detail={
                    resources?.bling == null
                      ? '下次升级时读取'
                      : effectiveReserveBling > 0
                        ? `够升级 ${affordableUpgrades} 次（保留 ${wan(effectiveReserveBling)}）`
                        : `够升级 ${affordableUpgrades} 次`
                  }
                  warn={needBling || (!isFarmOnly && spendableBling != null && spendableBling < 72000)}
                />
                <Tile
                  label="可用粒子（含重复折算）"
                  value={resources?.particles == null ? '待读取' : wan(particleTotal)}
                  detail={resources?.particles == null ? '下次分解时读取' : `够升满 ${Math.floor(particleTotal / 360)} 次`}
                />
                <Tile label="待升级胚子" value={resources ? number(resources.embryos ?? 0) : '—'} detail="有胚子时优先升级" />
                <Tile label="满级重复" value={resources ? `约 ${number(resources.duplicates ?? 0)}` : '—'} detail="每件折合 300 粒子" />
                <Tile
                  label="仓库"
                  value={resources?.capacity ? `${number(resources.capacity[0])} / ${number(resources.capacity[1])}` : '待读取'}
                  detail="满了会分解一批再刷本"
                  warn={!!resources?.capacity && resources.capacity[0] >= resources.capacity[1]}
                />
                <Tile
                  label="本账号彩色"
                  value={rolls?.total ? `${rolls.colors['彩'] ?? 0} 次` : '—'}
                  detail={
                    rolls?.total
                      ? `升满 ${number(rolls.total)} 次，按 ${((probability?.iridescent ?? 0.045) * 100).toFixed(1)}% 约应出 ${(rolls.total * (probability?.iridescent ?? 0.045)).toFixed(1)} 次`
                      : '全收集下次升满后开始统计'
                  }
                />
              </div>
            </Card>
            <Card title="仓库整理与清理" aside={<span className="text-xs text-text-secondary">不消耗活跃能量</span>}>
              <div className="space-y-2.5 p-4">
                <p className="text-xs leading-5 text-text-secondary">
                  无需进入副本即可单独整理锁定满级新色、升级仓库中已有的五星胚子，或清理低星素材与多余未锁定闪光。
                </p>
                <div className="flex flex-wrap gap-2">
                  <ManualReadButton targetMode="bless_organize" idleLabel="整理并锁定新色" compact />
                  <ManualReadButton targetMode="bless_upgrade" idleLabel="升级已有胚子" compact />
                  <ManualReadButton targetMode="bless_decompose" idleLabel="清理多余闪光" compact />
                </div>
              </div>
            </Card>
          </>
        }
      />

      {progress.known && blessing.status !== 'empty_selection' && (
        <BlessingForecastPanel
          standalone={glowStandalone}
          queued={glowQueued}
          busy={glowComputing}
          presets={presets}
          chosenPresetId={chosenPreset?.id ?? 'catalog'}
          history={history}
          reserveBling={effectiveReserveBling}
          extraBling={extraBling}
          extraParticles={extraParticles}
          onExtraBlingChange={setExtraBling}
          onExtraParticlesChange={setExtraParticles}
          queueRank={queueRank}
          precedingNames={precedingNames}
          done={blessing.status === 'done'}
          blockedByCapacity={Boolean((glowQueued ?? glowStandalone)?.blockedByCapacity)}
          isFarmOnly={isFarmOnly}
          powerMode={isPower}
        />
      )}
    </div>
  );
}
