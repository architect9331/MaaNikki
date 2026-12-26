import {
  memo,
  useRef,
  useEffect,
  useCallback,
  useState,
  useMemo,
  useLayoutEffect,
} from 'react';
import { useTranslation } from 'react-i18next';
import { Eraser, Copy, ChevronUp, ChevronDown, Archive, ArrowDown } from 'lucide-react';
import { toast } from 'sonner';
import clsx from 'clsx';
import { useConfigStore } from '@/stores/configStore';
import { useLogStore } from '@/stores/logStore';
import type { LogEntry, LogType } from '@/stores/types';
import { useShallow } from 'zustand/react/shallow';
import { ContextMenu, useContextMenu, type MenuItem } from './ContextMenu';
import { isTauri } from '@/utils/paths';
import { useExportLogs } from '@/utils/useExportLogs';
import { ExportLogsModal } from './settings/ExportLogsModal';
import { useIsMobile } from '@/hooks/useIsMobile';
import { getAllLogsFromBackend } from '@/utils/logStdout';
import { loadPersistedRuntimeLogs, mergeRuntimeLogs } from '@/utils/runtimeLogPersistence';

const DEFAULT_VISIBLE_LOG_LIMIT = 500;
const EXPANDED_LOG_LIMIT = 2000;
const BOTTOM_FOLLOW_THRESHOLD_PX = 24;
const VIRTUAL_OVERSCAN = 12;
const INITIAL_WINDOW_SIZE = 40;
const EMPTY_LOGS: LogEntry[] = [];

const timeFormatterCache = new Map<string, Intl.DateTimeFormat>();
const formattedTimeCacheByLocale = new Map<string, WeakMap<Date, string>>();

function getTimeFormatter(localeKey: string): Intl.DateTimeFormat {
  let formatter = timeFormatterCache.get(localeKey);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat(localeKey || undefined, {
      hour12: false,
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
    timeFormatterCache.set(localeKey, formatter);
  }
  return formatter;
}

function formatLogTime(date: Date, locale?: string): string {
  const localeKey = locale || '';
  let cache = formattedTimeCacheByLocale.get(localeKey);
  if (!cache) {
    cache = new WeakMap<Date, string>();
    formattedTimeCacheByLocale.set(localeKey, cache);
  }
  const cached = cache.get(date);
  if (cached !== undefined) return cached;

  const formatted = getTimeFormatter(localeKey).format(date);
  cache.set(date, formatted);
  return formatted;
}

function getLogColor(type: LogType): string {
  switch (type) {
    case 'success':
      return 'text-success';
    case 'warning':
      return 'text-warning';
    case 'error':
      return 'text-error';
    case 'agent':
      return 'text-text-secondary';
    case 'focus':
      return 'text-[var(--color-log-info)]';
    case 'info':
      return 'text-[var(--color-log-info)]';
    default:
      return 'text-text-secondary';
  }
}

function estimateRowHeight(log: LogEntry): number {
  if (log.kind === 'summary') return 42;
  if (log.kind === 'task_start') return 36;
  if (log.kind === 'task_end') return 22;
  const lineBreaks = log.message.includes('\n') ? log.message.split('\n').length : 1;
  const approxWrappedLines = Math.max(lineBreaks, Math.ceil(log.message.length / 48));
  return Math.max(24, approxWrappedLines * 20 + 4);
}

function findIndexAtOffset(offsets: Float64Array, targetOffset: number): number {
  const count = offsets.length - 1;
  if (count <= 0) return 0;
  let low = 0;
  let high = count - 1;
  while (low <= high) {
    const mid = (low + high) >>> 1;
    if (offsets[mid + 1] <= targetOffset) {
      low = mid + 1;
    } else if (offsets[mid] > targetOffset) {
      high = mid - 1;
    } else {
      return mid;
    }
  }
  return Math.min(low, count - 1);
}

interface LogRowProps {
  log: LogEntry;
  index: number;
  timeText: string;
  onMeasure: (id: string, height: number) => void;
}

const LogRow = memo(function LogRow({ log, index, timeText, onMeasure }: LogRowProps) {
  const rowRef = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const el = rowRef.current;
    if (!el) return;
    const height = el.getBoundingClientRect().height;
    if (height > 0) {
      onMeasure(log.id, height);
    }
  }, [log.id, log.message, log.html, log.kind, index, onMeasure]);

  if (log.kind === 'summary') {
    return (
      <div ref={rowRef} className="pt-2 pb-1">
        <div
          className={clsx(
            'flex items-center gap-2 rounded-lg border px-2.5 py-1.5 text-[11px] font-sans font-medium',
            log.type === 'warning'
              ? 'border-warning/35 bg-warning/10 text-warning'
              : 'border-success/30 bg-success/10 text-success',
          )}
        >
          <span className="tabular-nums opacity-75">{timeText}</span>
          <span className="min-w-0 flex-1 break-words">{log.message}</span>
        </div>
      </div>
    );
  }

  if (log.kind === 'task_start') {
    return (
      <div
        ref={rowRef}
        className={clsx(
          'flex items-center gap-2 px-1.5 py-1 text-[12px] font-sans font-semibold text-text-primary',
          index > 0 && 'pt-3.5 border-t border-border/50',
        )}
      >
        <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent" aria-hidden="true" />
        <span className="min-w-0 flex-1 truncate">{log.message}</span>
        <span className="shrink-0 font-mono text-[10px] font-normal tabular-nums text-text-muted">
          {timeText}
        </span>
      </div>
    );
  }

  if (log.kind === 'task_end') {
    return (
      <div
        ref={rowRef}
        className={clsx(
          'flex items-start gap-2.5 pl-4 pr-1.5 py-0.5 text-[11px]',
          log.type === 'error' ? 'text-error font-medium' : 'text-success/90',
        )}
      >
        <span className="w-[56px] shrink-0 tabular-nums text-[10px] text-text-muted">
          {timeText}
        </span>
        <span className="min-w-0 flex-1 break-words">{log.message}</span>
      </div>
    );
  }

  return (
    <div
      ref={rowRef}
      className={clsx(
        'flex items-start gap-2.5 rounded-md pl-4 pr-1.5 py-0.5',
        log.kind === 'detail' ? 'text-text-muted text-[11px]' : getLogColor(log.type),
      )}
    >
      <span className="text-text-muted w-[56px] flex-shrink-0 tabular-nums text-[10px] leading-5">
        {timeText}
      </span>
      {log.html ? (
        <span
          className="min-w-0 flex-1 break-words leading-5 focus-content"
          dangerouslySetInnerHTML={{ __html: log.html }}
        />
      ) : (
        <span className="min-w-0 flex-1 break-words whitespace-pre-wrap leading-5">
          {log.message}
        </span>
      )}
    </div>
  );
});

export function LogsPanel({ instanceId }: { instanceId?: string } = {}) {
  const { t, i18n } = useTranslation();
  const isMobile = useIsMobile();
  const logsContainerRef = useRef<HTMLDivElement>(null);
  const logsEndRef = useRef<HTMLDivElement>(null);
  const isFollowingTailRef = useRef(true);
  const measuredHeightsRef = useRef<Map<string, number>>(new Map());
  const scrollRafRef = useRef<number | null>(null);
  const measureRafRef = useRef<number | null>(null);
  const [visibleLogLimit, setVisibleLogLimit] = useState(DEFAULT_VISIBLE_LOG_LIMIT);
  const [isAtTop, setIsAtTop] = useState(false);
  // 用户向上翻看旧日志时停止自动跟随，并给出回到最新的入口
  const [isFollowingTail, setIsFollowingTail] = useState(true);
  const [isExpandingLogs, setIsExpandingLogs] = useState(false);
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(0);
  const [layoutVersion, setLayoutVersion] = useState(0);

  const {
    sidePanelExpanded,
    toggleSidePanelExpanded,
    selectedInstanceId,
    setMaxLogsPerInstance,
  } = useConfigStore(
    useShallow((state) => ({
      sidePanelExpanded: state.sidePanelExpanded,
      toggleSidePanelExpanded: state.toggleSidePanelExpanded,
      selectedInstanceId: state.activeInstanceId,
      setMaxLogsPerInstance: state.setMaxLogsPerInstance,
    })),
  );
  const { clearLogs, logViewMode, setLogViewMode } = useLogStore(
    useShallow((state) => ({
      clearLogs: state.clearLogs,
      logViewMode: state.logViewMode,
      setLogViewMode: state.setLogViewMode,
    })),
  );
  const activeInstanceId = instanceId ?? selectedInstanceId;
  // 直接订阅独立的 useLogStore，只订阅当前实例的日志与实时状态
  const logs = useLogStore((state) =>
    activeInstanceId ? state.instanceLogs[activeInstanceId] || EMPTY_LOGS : EMPTY_LOGS,
  );
  const liveStatus = useLogStore((state) =>
    activeInstanceId ? state.instanceLiveStatus[activeInstanceId] ?? null : null,
  );
  const { state: menuState, show: showMenu, hide: hideMenu } = useContextMenu();
  const { exportModal, handleExportLogs, closeExportModal, openExportedFile } = useExportLogs();

  // 获取当前实例的日志（精简模式下过滤中间过程 detail 行）
  const filteredLogs = useMemo(
    () => (logViewMode === 'concise' ? logs.filter((entry) => entry.kind !== 'detail') : logs),
    [logs, logViewMode],
  );
  const visibleLogs = useMemo(
    () => filteredLogs.slice(-visibleLogLimit),
    [filteredLogs, visibleLogLimit],
  );
  const canShowMoreLogs =
    visibleLogLimit === DEFAULT_VISIBLE_LOG_LIMIT &&
    visibleLogs.length === DEFAULT_VISIBLE_LOG_LIMIT;

  useEffect(() => {
    measuredHeightsRef.current.clear();
    setVisibleLogLimit(DEFAULT_VISIBLE_LOG_LIMIT);
    setIsAtTop(false);
    setScrollTop(0);
    isFollowingTailRef.current = true;
    setIsFollowingTail(true);
  }, [activeInstanceId]);

  useEffect(() => {
    if (logs.length === 0) {
      measuredHeightsRef.current.clear();
    } else if (measuredHeightsRef.current.size > EXPANDED_LOG_LIMIT + 500) {
      const activeIds = new Set(visibleLogs.map((item) => item.id));
      for (const id of measuredHeightsRef.current.keys()) {
        if (!activeIds.has(id)) measuredHeightsRef.current.delete(id);
      }
    }
  }, [logs.length, visibleLogs]);

  // 监听滚动容器高度变化（窗口缩放、折叠侧边栏等）
  useEffect(() => {
    const el = logsContainerRef.current;
    if (!el) return;
    const syncHeight = () => {
      const nextHeight = el.clientHeight;
      setViewportHeight((prev) => (prev === nextHeight ? prev : nextHeight));
    };
    syncHeight();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(syncHeight);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    return () => {
      if (scrollRafRef.current !== null) cancelAnimationFrame(scrollRafRef.current);
      if (measureRafRef.current !== null) cancelAnimationFrame(measureRafRef.current);
    };
  }, []);

  const handleMeasureRow = useCallback((id: string, height: number) => {
    const prev = measuredHeightsRef.current.get(id);
    if (prev !== undefined && Math.abs(prev - height) <= 0.5) return;
    measuredHeightsRef.current.set(id, height);
    if (measureRafRef.current === null) {
      measureRafRef.current = requestAnimationFrame(() => {
        measureRafRef.current = null;
        setLayoutVersion((v) => v + 1);
      });
    }
  }, []);

  // 前缀和布局数组：O(N) 极轻计算（N <= 2000 约 < 0.05ms），支持变高行与二分可见窗口定位
  const { offsets, totalHeight } = useMemo(() => {
    const count = visibleLogs.length;
    const arr = new Float64Array(count + 1);
    const heights = measuredHeightsRef.current;
    for (let i = 0; i < count; i += 1) {
      const entry = visibleLogs[i];
      arr[i + 1] = arr[i] + (heights.get(entry.id) ?? estimateRowHeight(entry));
    }
    return { offsets: arr, totalHeight: arr[count] };
    // layoutVersion 用于行高测量更新后重建偏移表
  }, [visibleLogs, layoutVersion]);

  const { startIndex, endIndex, topSpacerHeight, bottomSpacerHeight } = useMemo(() => {
    const count = visibleLogs.length;
    if (count === 0) {
      return { startIndex: 0, endIndex: 0, topSpacerHeight: 0, bottomSpacerHeight: 0 };
    }
    if (viewportHeight <= 0) {
      const start = isFollowingTailRef.current ? Math.max(0, count - INITIAL_WINDOW_SIZE) : 0;
      const end = isFollowingTailRef.current ? count : Math.min(count, INITIAL_WINDOW_SIZE);
      return {
        startIndex: start,
        endIndex: end,
        topSpacerHeight: offsets[start],
        bottomSpacerHeight: Math.max(0, totalHeight - offsets[end]),
      };
    }

    const effectiveScrollTop = isFollowingTailRef.current
      ? Math.max(0, totalHeight - viewportHeight)
      : Math.min(scrollTop, Math.max(0, totalHeight - viewportHeight));
    const firstVisible = findIndexAtOffset(offsets, effectiveScrollTop);
    const lastVisible = findIndexAtOffset(offsets, effectiveScrollTop + viewportHeight);
    const start = Math.max(0, firstVisible - VIRTUAL_OVERSCAN);
    const end = Math.min(count, lastVisible + VIRTUAL_OVERSCAN + 1);
    return {
      startIndex: start,
      endIndex: end,
      topSpacerHeight: offsets[start],
      bottomSpacerHeight: Math.max(0, totalHeight - offsets[end]),
    };
  }, [visibleLogs.length, viewportHeight, scrollTop, offsets, totalHeight]);

  const windowedLogs = useMemo(
    () => visibleLogs.slice(startIndex, endIndex),
    [visibleLogs, startIndex, endIndex],
  );

  useLayoutEffect(() => {
    if (!isFollowingTailRef.current) return;

    // scrollIntoView would also scroll the page holding this panel.
    const el = logsContainerRef.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
    const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight);
    setScrollTop((prev) => (Math.abs(prev - maxScroll) > 1 ? maxScroll : prev));
  }, [visibleLogs.length, totalHeight, visibleLogLimit, activeInstanceId, logViewMode]);

  const handleLogsScroll = useCallback(() => {
    const el = logsContainerRef.current;
    if (!el) return;

    const currentScrollTop = el.scrollTop;
    const top = currentScrollTop <= 4;
    const bottom =
      el.scrollHeight - currentScrollTop - el.clientHeight <= BOTTOM_FOLLOW_THRESHOLD_PX * 2;
    isFollowingTailRef.current = bottom;

    if (scrollRafRef.current === null) {
      scrollRafRef.current = requestAnimationFrame(() => {
        scrollRafRef.current = null;
        const container = logsContainerRef.current;
        if (!container) return;
        const nextTop = container.scrollTop;
        const nextIsAtTop = nextTop <= 4;
        const nextBottom =
          container.scrollHeight - nextTop - container.clientHeight <= BOTTOM_FOLLOW_THRESHOLD_PX * 2;
        isFollowingTailRef.current = nextBottom;
        setScrollTop(nextTop);
        setIsAtTop(nextIsAtTop);
        setIsFollowingTail(nextBottom);
      });
    } else if (top !== isAtTop || bottom !== isFollowingTail) {
      // 仅在状态位翻转时提前更新，其余滚动偏移合并到 rAF
      setIsAtTop(top);
      setIsFollowingTail(bottom);
    }
  }, [isAtTop, isFollowingTail]);

  const handleJumpToLatest = useCallback(() => {
    const el = logsContainerRef.current;
    if (!el) return;
    isFollowingTailRef.current = true;
    setIsFollowingTail(true);
    el.scrollTop = el.scrollHeight;
    setScrollTop(Math.max(0, el.scrollHeight - el.clientHeight));
  }, []);

  const handleClear = useCallback(() => {
    if (activeInstanceId) {
      clearLogs(activeInstanceId);
      isFollowingTailRef.current = true;
      setIsFollowingTail(true);
    }
  }, [activeInstanceId, clearLogs]);

  const handleCopyAll = useCallback(() => {
    const text = visibleLogs
      .map((log) => `[${formatLogTime(log.timestamp, i18n.language)}] ${log.message}`)
      .join('\n');
    navigator.clipboard.writeText(text).then(
      () => toast.success(t('logs.copied')),
      () => toast.error(t('logs.copyFailed')),
    );
  }, [visibleLogs, i18n.language, t]);

  const handleShowMoreLogs = useCallback(() => {
    if (isExpandingLogs) return;

    const targetLimit = EXPANDED_LOG_LIMIT;
    setIsExpandingLogs(true);

    void (async () => {
      try {
        const backendLogs = await getAllLogsFromBackend();
        const restoredBackendLogs: Record<string, LogEntry[]> = {};
        for (const [instanceId, entries] of Object.entries(backendLogs || {})) {
          restoredBackendLogs[instanceId] = entries.map((entry) => ({
            id: entry.id,
            timestamp: new Date(entry.timestamp),
            type: entry.type as LogType,
            message: entry.message,
            html: entry.html,
          }));
        }

        const logState = useLogStore.getState();
        const restoredPersistentLogs = loadPersistedRuntimeLogs(targetLimit);
        const mergedLogs = mergeRuntimeLogs(
          targetLimit,
          logState.instanceLogs,
          restoredBackendLogs,
          restoredPersistentLogs,
        );

        useLogStore.setState({ instanceLogs: mergedLogs });
        setMaxLogsPerInstance(targetLimit);
        setVisibleLogLimit(targetLimit);
      } catch {
        // Rehydration failed; keep the 500-line window and allow retry.
      } finally {
        setIsExpandingLogs(false);
      }
    })();
  }, [isExpandingLogs, setMaxLogsPerInstance]);

  // 右键菜单处理
  const handleContextMenu = useCallback(
    (e: React.MouseEvent) => {
      e.preventDefault();

      const menuItems: MenuItem[] = [
        {
          id: 'export-logs',
          label: t('debug.exportLogs'),
          icon: Archive,
          disabled: !isTauri(),
          onClick: handleExportLogs,
        },
        {
          id: 'copy',
          label: t('logs.copyAll'),
          icon: Copy,
          disabled: logs.length === 0,
          onClick: handleCopyAll,
        },
        {
          id: 'clear',
          label: t('logs.clear'),
          icon: Eraser,
          disabled: logs.length === 0,
          danger: true,
          onClick: handleClear,
        },
        { id: 'divider-1', label: '', divider: true },
        {
          id: 'toggle-panel',
          label: sidePanelExpanded ? t('logs.collapse') : t('logs.expand'),
          icon: sidePanelExpanded ? ChevronUp : ChevronDown,
          onClick: toggleSidePanelExpanded,
        },
      ];

      showMenu(e, instanceId ? menuItems.filter((item) => item.id !== 'toggle-panel' && item.id !== 'divider-1') : menuItems);
    },
    [
      t,
      instanceId,
      logs.length,
      sidePanelExpanded,
      handleExportLogs,
      handleCopyAll,
      handleClear,
      toggleSidePanelExpanded,
      showMenu,
    ],
  );

  return (
    <div
      id="logs-panel"
      className={clsx(
        'relative flex flex-col bg-bg-secondary rounded-lg ring-1 ring-inset ring-border overflow-hidden',
        // 3rem = TabBar h-12；若 TabBar 高度变更需同步更新
        instanceId ? 'h-full min-h-0' : isMobile ? 'h-[calc(100dvh-3rem)]' : 'flex-1 min-h-50',
      )}
    >
      {/* 标题栏（桌面端可点击展开/折叠上方面板，移动端仅显示标题） */}
      <div
        role={isMobile || instanceId ? undefined : 'button'}
        tabIndex={isMobile || instanceId ? undefined : 0}
        onClick={isMobile || instanceId ? undefined : toggleSidePanelExpanded}
        onKeyDown={
          isMobile || instanceId
            ? undefined
            : (e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault();
                  toggleSidePanelExpanded();
                }
              }
        }
        className={clsx(
          'flex items-center justify-between px-3 py-2 border-b border-border transition-colors shrink-0 rounded-t-lg',
          !isMobile && !instanceId &&
            'hover:bg-bg-hover cursor-pointer focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/50 outline-none',
        )}
      >
        <span className="text-sm font-medium text-text-primary">{t('logs.title')}</span>
        <div className="flex items-center gap-1.5">
          <div
            role="group"
            aria-label="日志显示模式"
            onClick={(e) => e.stopPropagation()}
            className="inline-flex items-center rounded-md border border-border bg-bg-primary p-0.5 text-[11px]"
          >
            <button
              type="button"
              onClick={() => setLogViewMode('concise')}
              title="精简模式：仅显示任务阶段、收益汇总与异常（导出日志始终包含完整后端记录）"
              className={clsx(
                'rounded px-1.5 py-0.5 transition-colors',
                logViewMode === 'concise'
                  ? 'bg-accent/15 font-medium text-accent'
                  : 'text-text-muted hover:text-text-primary',
              )}
            >
              精简
            </button>
            <button
              type="button"
              onClick={() => setLogViewMode('detailed')}
              title="详细模式：显示每步实时进度与连接/资源加载过程"
              className={clsx(
                'rounded px-1.5 py-0.5 transition-colors',
                logViewMode === 'detailed'
                  ? 'bg-accent/15 font-medium text-accent'
                  : 'text-text-muted hover:text-text-primary',
              )}
            >
              详细
            </button>
          </div>
          <button
            onClick={(e) => {
              e.stopPropagation();
              handleExportLogs();
            }}
            disabled={!isTauri() || (exportModal.show && exportModal.status === 'exporting')}
            className={clsx(
              'p-1 rounded-lg transition-colors',
              !isTauri()
                ? 'text-text-muted cursor-not-allowed'
                : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary',
            )}
            title={t('debug.exportLogs')}
            aria-label={t('debug.exportLogs')}
          >
            <Archive className="w-3.5 h-3.5" />
          </button>
          <button
            onClick={(e) => {
              e.stopPropagation();
              handleClear();
            }}
            disabled={logs.length === 0}
            className={clsx(
              'p-1 rounded-lg transition-colors',
              logs.length === 0
                ? 'text-text-muted cursor-not-allowed'
                : 'text-text-secondary hover:bg-bg-tertiary hover:text-text-primary',
            )}
            title={t('logs.clear')}
            aria-label={t('logs.clear')}
          >
            <Eraser className="w-3.5 h-3.5" />
          </button>
          {!isMobile && !instanceId && (
            <span
              className={clsx(
                'p-0.5 rounded-lg transition-colors',
                !sidePanelExpanded ? 'text-accent bg-accent-light' : 'text-text-muted',
              )}
            >
              <ChevronDown
                className={clsx(
                  'w-4 h-4 transition-transform duration-150 ease-out',
                  sidePanelExpanded && 'rotate-180',
                )}
              />
            </span>
          )}
        </div>
      </div>

      {/* 顶部固定实时进度条（高频中间步骤在此原地刷新，不刷屏历史区） */}
      {liveStatus && (
        <div
          className="flex items-center gap-2 border-b border-border/70 bg-accent/[0.06] px-3 py-1.5 text-[11px] text-text-primary shrink-0"
          title={liveStatus}
        >
          <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent animate-pulse" aria-hidden="true" />
          <span className="min-w-0 flex-1 truncate">{liveStatus}</span>
        </div>
      )}

      {/* 日志内容 */}
      <div
        ref={logsContainerRef}
        className="flex-1 min-h-0 overflow-y-auto px-2.5 py-2 font-mono text-[12px] leading-5 bg-bg-tertiary dark:bg-bg-secondary"
        onScroll={handleLogsScroll}
        onContextMenu={handleContextMenu}
      >
        {visibleLogs.length === 0 ? (
          <div className="h-full flex items-center justify-center text-text-muted">
            {t('logs.noLogs')}
          </div>
        ) : (
          <>
            {canShowMoreLogs && isAtTop && (
              <div className="flex justify-center py-3">
                <button
                  type="button"
                  onClick={handleShowMoreLogs}
                  disabled={isExpandingLogs}
                  className={clsx(
                    'px-4 py-2 rounded-full border border-border',
                    'bg-bg-secondary text-text-primary shadow-sm',
                    'hover:bg-bg-hover hover:border-accent/50 transition-colors',
                    isExpandingLogs && 'opacity-60 cursor-not-allowed',
                  )}
                >
                  {t('logs.showMoreLogs')}
                </button>
              </div>
            )}
            {topSpacerHeight > 0 && (
              <div style={{ height: topSpacerHeight }} aria-hidden="true" />
            )}
            {windowedLogs.map((log, offset) => (
              <LogRow
                key={log.id}
                log={log}
                index={startIndex + offset}
                timeText={formatLogTime(log.timestamp, i18n.language)}
                onMeasure={handleMeasureRow}
              />
            ))}
            {bottomSpacerHeight > 0 && (
              <div style={{ height: bottomSpacerHeight }} aria-hidden="true" />
            )}
            <div ref={logsEndRef} aria-hidden="true" />
          </>
        )}
      </div>

      {!isFollowingTail && visibleLogs.length > 0 && (
        <button
          type="button"
          onClick={handleJumpToLatest}
          className="absolute bottom-3 right-4 inline-flex items-center gap-1 rounded-full border border-border bg-bg-secondary px-3 py-1.5 text-xs text-text-primary shadow-md hover:bg-bg-hover hover:border-accent/50 transition-colors"
        >
          <ArrowDown className="w-3.5 h-3.5" />
          {t('logs.jumpToLatest')}
        </button>
      )}

      {/* 右键菜单 */}
      {menuState.isOpen && (
        <ContextMenu items={menuState.items} position={menuState.position} onClose={hideMenu} />
      )}

      {/* 导出日志 Modal */}
      <ExportLogsModal
        show={exportModal.show}
        status={exportModal.status === 'idle' ? 'exporting' : exportModal.status}
        zipPath={exportModal.zipPath}
        error={exportModal.error}
        onClose={closeExportModal}
        onOpen={openExportedFile}
      />
    </div>
  );
}
