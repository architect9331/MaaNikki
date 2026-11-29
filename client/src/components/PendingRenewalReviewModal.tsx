import { useEffect, useMemo, useState } from 'react';
import { AlertCircle, Check, Loader2, Search, X } from 'lucide-react';
import clsx from 'clsx';
import { toast } from 'sonner';
import {
  getPendingRenewalReviews,
  resolvePendingRenewalReview,
  type PendingRenewalCandidate,
  type PendingRenewalReviewItem,
} from '@/services/scoring/api';
import { ATTRIBUTES, type ScoringCatalog } from '@/services/scoring/types';
import { useWardrobePlanStore } from '@/services/scoring/wardrobePlanStore';
import { useAccountStateStore } from '@/stores/accountStateStore';
import { isTauri } from '@/utils/paths';

const QUALITY_LABELS: Record<number, string> = {
  6: '星冕',
  5: '5★',
  4: '4★',
  3: '3★',
};

const QUALITY_STYLES: Record<number, string> = {
  6: 'bg-fuchsia-500/15 text-fuchsia-500',
  5: 'bg-amber-500/15 text-amber-500',
  4: 'bg-violet-500/15 text-violet-500',
  3: 'bg-sky-500/15 text-sky-500',
};

interface CatalogGroupOption {
  group: string;
  name: string;
  quality: number;
  major: number | null;
}

function buildPartCatalogGroups(catalog: ScoringCatalog | undefined, part: string): CatalogGroupOption[] {
  if (!catalog?.game_items) return [];
  const byGroup = new Map<string, CatalogGroupOption>();
  const entries = Object.entries(catalog.game_items).sort(([aid, a], [bid, b]) => {
    const aBase = aid === a.group ? 0 : 1;
    const bBase = bid === b.group ? 0 : 1;
    if (aBase !== bBase) return aBase - bBase;
    return Number(aid) - Number(bid);
  });
  for (const [, item] of entries) {
    if (item.part !== part || !item.group || byGroup.has(item.group)) continue;
    const scoreMeta = catalog.items?.[item.score_id];
    const major = typeof scoreMeta?.major === 'number' && scoreMeta.major >= 0 && scoreMeta.major < 5
      ? scoreMeta.major
      : null;
    byGroup.set(item.group, {
      group: item.group,
      name: item.name,
      quality: item.quality,
      major,
    });
  }
  return Array.from(byGroup.values());
}

export function PendingRenewalReviewButton({
  count,
  onClick,
}: {
  count: number;
  onClick: () => void;
}) {
  if (!isTauri() || count <= 0) return null;
  return (
    <button
      type="button"
      onClick={onClick}
      className="inline-flex items-center gap-1.5 rounded-lg border border-warning/50 bg-warning/10 px-2.5 py-1.5 text-xs font-medium text-warning transition-colors hover:bg-warning/20"
      title="部分服装因生僻字或截图模糊未能自动匹配，点此对照截图快速确认录入"
    >
      <AlertCircle className="h-3.5 w-3.5 shrink-0" />
      待确认 {count} 件
    </button>
  );
}

export function PendingRenewalReviewModal({
  open,
  onClose,
  onResolved,
}: {
  open: boolean;
  onClose: () => void;
  onResolved?: () => void;
}) {
  const payload = useWardrobePlanStore((state) => state.payload);
  const refreshAccount = useAccountStateStore((state) => state.refresh);
  const [accountKey, setAccountKey] = useState('');
  const [items, setItems] = useState<PendingRenewalReviewItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [saveAlias, setSaveAlias] = useState(true);
  const [queries, setQueries] = useState<Record<string, string>>({});

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setLoading(true);
    void getPendingRenewalReviews()
      .then((res) => {
        if (cancelled) return;
        setAccountKey(res.account_key);
        setItems(res.pending_review ?? []);
      })
      .catch((error) => {
        if (cancelled) return;
        toast.error(String(error instanceof Error ? error.message : error));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  const ownedGroups = useMemo(() => {
    const owned = new Set<string>();
    const gameItems = payload?.catalog?.game_items;
    const parts = payload?.snapshot?.parts;
    if (!gameItems || !parts) return owned;
    for (const partState of Object.values(parts)) {
      for (const row of partState?.items ?? []) {
        for (const iid of row.item_ids ?? []) {
          const meta = gameItems[String(iid)];
          if (meta?.group) owned.add(meta.group);
        }
      }
    }
    return owned;
  }, [payload]);

  const partOptionsCache = useMemo(() => {
    const cache = new Map<string, CatalogGroupOption[]>();
    for (const item of items) {
      if (!cache.has(item.part)) {
        cache.set(item.part, buildPartCatalogGroups(payload?.catalog, item.part));
      }
    }
    return cache;
  }, [items, payload?.catalog]);

  if (!open) return null;

  async function handleAction(
    item: PendingRenewalReviewItem,
    action: 'confirm' | 'dismiss',
    groupId?: string,
  ) {
    if (!accountKey || busyId) return;
    setBusyId(item.id);
    try {
      const res = await resolvePendingRenewalReview({
        accountKey,
        reviewId: item.id,
        action,
        groupId,
        saveAlias,
      });
      const remaining = res.pending_review ?? [];
      setItems(remaining);
      if (action === 'confirm' && res.confirmed_name) {
        const lvLabel = item.renewed || item.level >= 11 ? '已焕新' : `Lv.${item.level}`;
        toast.success(`已录入「${res.confirmed_name}」（${lvLabel}）`);
      } else if (action === 'dismiss') {
        toast.success(`已忽略「${item.ocr_name || item.part_name}」`);
      }
      await refreshAccount({ silent: true }).catch(() => {});
      onResolved?.();
      if (remaining.length === 0) onClose();
    } catch (error) {
      toast.error(String(error instanceof Error ? error.message : error));
    } finally {
      setBusyId(null);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4 backdrop-blur-[2px]"
      role="dialog"
      aria-modal="true"
      aria-label="确认未匹配服装"
      onClick={(event) => {
        if (event.target === event.currentTarget && !busyId) onClose();
      }}
    >
      <div className="flex max-h-[85vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl border border-border bg-bg-primary shadow-2xl">
        <header className="flex items-start justify-between gap-3 border-b border-border px-5 py-4">
          <div className="space-y-1">
            <h2 className="flex items-center gap-2 text-base font-semibold text-text-primary">
              <AlertCircle className="h-4 w-4 text-warning" />
              待确认服装
              <span className="rounded-full bg-warning/15 px-2 py-0.5 text-xs font-medium tabular-nums text-warning">
                {items.length} 件
              </span>
            </h2>
            <p className="text-xs leading-5 text-text-secondary">
              以下卡片在自动高倍复读与字形匹配后仍未唯一对应，请对照截图点选对应服装即可立即写入衣柜与焕新等级。
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={Boolean(busyId)}
            aria-label="关闭"
            className="rounded-lg p-1.5 text-text-muted hover:bg-bg-hover hover:text-text-primary disabled:opacity-40"
          >
            <X className="h-4 w-4" />
          </button>
        </header>

        <div className="flex items-center justify-between gap-3 border-b border-border bg-bg-secondary/60 px-5 py-2.5 text-xs text-text-secondary">
          <label className="inline-flex cursor-pointer items-center gap-2 select-none">
            <input
              type="checkbox"
              checked={saveAlias}
              onChange={(event) => setSaveAlias(event.target.checked)}
              className="h-3.5 w-3.5 accent-accent"
            />
            记住本次确认对照（后续焕新读取遇到相同识别偏差时自动匹配，无需再次确认）
          </label>
        </div>

        <div className="flex-1 space-y-3 overflow-y-auto p-5">
          {loading ? (
            <div className="flex items-center justify-center gap-2 py-12 text-xs text-text-secondary">
              <Loader2 className="h-4 w-4 animate-spin text-accent" />
              正在加载待确认卡片…
            </div>
          ) : items.length === 0 ? (
            <div className="py-12 text-center text-xs text-text-secondary">
              当前没有待确认的未匹配卡片。
            </div>
          ) : (
            items.map((item) => {
              const query = (queries[item.id] ?? '').trim();
              const isBusy = busyId === item.id;
              const styleName = typeof item.style === 'number' ? ATTRIBUTES[item.style] : null;
              const lvLabel = item.renewed || item.level >= 11 ? '已焕新' : `Lv.${item.level}`;
              const searchMatches: PendingRenewalCandidate[] = query
                ? (partOptionsCache.get(item.part) ?? [])
                    .filter((opt) => opt.name.toLowerCase().includes(query.toLowerCase()))
                    .slice(0, 12)
                    .map((opt) => ({
                      group: opt.group,
                      name: opt.name,
                      quality: opt.quality,
                      major: opt.major,
                    }))
                : item.candidates;

              return (
                <article
                  key={item.id}
                  className="flex flex-col gap-4 rounded-xl border border-border bg-bg-secondary p-4 sm:flex-row"
                >
                  <div className="flex shrink-0 flex-row items-center gap-3 sm:w-36 sm:flex-col sm:items-stretch">
                    {item.image ? (
                      <img
                        src={item.image}
                        alt={item.ocr_name || item.part_name}
                        className="h-40 w-28 rounded-lg border border-border bg-bg-tertiary object-contain sm:h-48 sm:w-36"
                      />
                    ) : (
                      <div className="flex h-36 w-28 items-center justify-center rounded-lg border border-dashed border-border bg-bg-tertiary text-[11px] text-text-muted sm:w-36">
                        无卡片截图
                      </div>
                    )}
                    <div className="space-y-1 text-xs">
                      <div className="flex flex-wrap items-center gap-1">
                        <span className="rounded bg-bg-tertiary px-1.5 py-0.5 text-[11px] font-medium text-text-primary">
                          {item.part_name}
                        </span>
                        <span className="rounded bg-accent/15 px-1.5 py-0.5 text-[11px] font-medium tabular-nums text-accent">
                          {lvLabel}
                        </span>
                        {styleName && (
                          <span className="rounded bg-bg-tertiary px-1.5 py-0.5 text-[11px] text-text-secondary">
                            {styleName}
                          </span>
                        )}
                      </div>
                      <p className="break-all text-[11px] text-text-muted">
                        识别文字：<span className="text-text-secondary">{item.ocr_name || '（空）'}</span>
                      </p>
                    </div>
                  </div>

                  <div className="flex min-w-0 flex-1 flex-col gap-2.5">
                    <div className="relative">
                      <Search className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-text-muted" />
                      <input
                        type="text"
                        value={queries[item.id] ?? ''}
                        onChange={(event) =>
                          setQueries((prev) => ({ ...prev, [item.id]: event.target.value }))
                        }
                        placeholder={`搜索「${item.part_name}」全部图鉴名称，或直接点选下方候选…`}
                        className="w-full rounded-lg border border-border bg-bg-primary py-1.5 pr-3 pl-8 text-xs outline-none focus:border-accent"
                      />
                    </div>

                    <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                      {searchMatches.length > 0 ? (
                        searchMatches.map((cand) => {
                          const candStyle = typeof cand.major === 'number' ? ATTRIBUTES[cand.major] : null;
                          const alreadyOwned = ownedGroups.has(cand.group);
                          return (
                            <button
                              key={cand.group}
                              type="button"
                              disabled={Boolean(busyId)}
                              onClick={() => void handleAction(item, 'confirm', cand.group)}
                              className="group flex items-center justify-between gap-2 rounded-lg border border-border bg-bg-primary px-3 py-2 text-left transition-colors hover:border-accent hover:bg-accent/5 disabled:opacity-45"
                            >
                              <div className="min-w-0">
                                <div className="flex items-center gap-1.5">
                                  <span className="truncate text-xs font-medium text-text-primary group-hover:text-accent">
                                    {cand.name}
                                  </span>
                                  <span
                                    className={clsx(
                                      'shrink-0 rounded px-1 py-0.25 text-[10px] font-medium',
                                      QUALITY_STYLES[cand.quality] ?? 'bg-bg-tertiary text-text-muted',
                                    )}
                                  >
                                    {QUALITY_LABELS[cand.quality] ?? `${cand.quality}★`}
                                  </span>
                                </div>
                                <div className="mt-0.5 flex items-center gap-1.5 text-[10px] text-text-muted">
                                  {candStyle && <span>{candStyle}</span>}
                                  {alreadyOwned && <span className="text-text-secondary">· 已在衣柜</span>}
                                </div>
                              </div>
                              {isBusy ? (
                                <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-accent" />
                              ) : (
                                <Check className="h-3.5 w-3.5 shrink-0 text-text-muted opacity-0 transition-opacity group-hover:text-accent group-hover:opacity-100" />
                              )}
                            </button>
                          );
                        })
                      ) : (
                        <p className="col-span-full py-3 text-center text-xs text-text-muted">
                          {query ? '未找到匹配名称的服装，请调整关键词或忽略。' : '暂无推荐候选，请在上方输入关键字搜索。'}
                        </p>
                      )}
                    </div>

                    <div className="mt-auto flex items-center justify-end pt-1">
                      <button
                        type="button"
                        disabled={Boolean(busyId)}
                        onClick={() => void handleAction(item, 'dismiss')}
                        className="rounded-lg border border-border px-2.5 py-1 text-xs text-text-secondary transition-colors hover:border-text-muted hover:bg-bg-hover hover:text-text-primary disabled:opacity-40"
                      >
                        不是这些 / 忽略
                      </button>
                    </div>
                  </div>
                </article>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}
