import { create } from 'zustand';
import { subscribeWithSelector } from 'zustand/middleware';
import { DEFAULT_MAX_LOGS_PER_INSTANCE } from '@/types/config';
import { clearLogsOnBackend, logToStdout, pushLogToBackend } from '@/utils/logStdout';
import { scheduleRuntimeLogPersistence } from '@/utils/runtimeLogPersistence';
import { generateId } from './helpers';
import type { LogEntry, LogState, LogViewMode } from './types';

const LOG_IPC_BATCH_MS = 50;
const LOG_PERSIST_THROTTLE_MS = 1000;

interface PendingBackendLogItem {
  instanceId: string;
  entry: {
    id: string;
    timestamp: string;
    type: LogEntry['type'];
    message: string;
    html?: string;
  };
}

let pendingLogStateEntries: Array<{ instanceId: string; entry: LogEntry }> = [];
let logStateFlushScheduled = false;

let pendingStdoutLines: string[] = [];
let pendingBackendLogs: PendingBackendLogItem[] = [];
let logIpcFlushTimer: ReturnType<typeof setTimeout> | null = null;
let lastLogPersistScheduledAt = 0;

function flushLogIpcBatch() {
  logIpcFlushTimer = null;

  if (pendingStdoutLines.length > 0) {
    const lines = pendingStdoutLines;
    pendingStdoutLines = [];
    logToStdout(lines.join('\n'));
  }

  if (pendingBackendLogs.length > 0) {
    const batch = pendingBackendLogs;
    pendingBackendLogs = [];
    for (const item of batch) {
      pushLogToBackend(item.instanceId, item.entry);
    }
  }
}

function scheduleLogIpcFlush() {
  if (logIpcFlushTimer !== null) return;
  logIpcFlushTimer = setTimeout(flushLogIpcBatch, LOG_IPC_BATCH_MS);
  if (typeof logIpcFlushTimer === 'object' && logIpcFlushTimer !== null && 'unref' in logIpcFlushTimer) {
    (logIpcFlushTimer as { unref?: () => void }).unref?.();
  }
}

function forwardLogToStdout(message: string) {
  const plain = message.replace(/<[^>]*>/g, '').trim();
  if (!plain) return;
  pendingStdoutLines.push(plain);
  scheduleLogIpcFlush();
}

function enqueueBackendLog(instanceId: string, entry: PendingBackendLogItem['entry']) {
  pendingBackendLogs.push({ instanceId, entry });
  scheduleLogIpcFlush();
}

function dropPendingLogsForInstance(instanceId: string) {
  if (pendingLogStateEntries.length > 0) {
    pendingLogStateEntries = pendingLogStateEntries.filter(
      (item) => item.instanceId !== instanceId,
    );
  }
  if (pendingBackendLogs.length > 0) {
    pendingBackendLogs = pendingBackendLogs.filter((item) => item.instanceId !== instanceId);
  }
}

let logLimitProvider: () => number = () => DEFAULT_MAX_LOGS_PER_INSTANCE;

/** 注册日志容量上限读取器（由 configStore 注入，避免 logStore 反向依赖 configStore） */
export function registerLogLimitProvider(provider: () => number): void {
  logLimitProvider = provider;
}

function getNormalizedLogLimit(): number {
  const rawLimit = logLimitProvider();
  const safeLimit = Number.isFinite(rawLimit) ? rawLimit : DEFAULT_MAX_LOGS_PER_INSTANCE;
  return Math.min(10000, Math.max(100, Math.floor(safeLimit)));
}

/** 触发一次防抖的运行时日志持久化 */
export function scheduleCurrentLogPersistence(): void {
  scheduleRuntimeLogPersistence(() => ({
    instanceLogs: useLogStore.getState().instanceLogs,
    maxLogsPerInstance: getNormalizedLogLimit(),
  }));
}

function readInitialLogViewMode(): LogViewMode {
  try {
    return typeof window !== 'undefined' &&
      window.localStorage.getItem('maanikki:log-view-mode') === 'detailed'
      ? 'detailed'
      : 'concise';
  } catch {
    return 'concise';
  }
}

export const useLogStore = create<LogState>()(
  subscribeWithSelector((set) => ({
    instanceLogs: {},
    instanceLiveStatus: {},
    logViewMode: readInitialLogViewMode(),

    setInstanceLiveStatus: (instanceId, status) =>
      set((state) => {
        if ((state.instanceLiveStatus[instanceId] ?? null) === status) return state;
        return {
          instanceLiveStatus: {
            ...state.instanceLiveStatus,
            [instanceId]: status,
          },
        };
      }),

    setLogViewMode: (mode) => {
      try {
        if (typeof window !== 'undefined') {
          window.localStorage.setItem('maanikki:log-view-mode', mode);
        }
      } catch {
        // Ignore storage errors.
      }
      set({ logViewMode: mode });
    },

    addLog: (instanceId, log) => {
      const now = new Date();
      const newLog: LogEntry = {
        id: generateId(),
        timestamp: now,
        ...log,
      };

      // 避免把后端刚推送过来的 agent 输出再回传给后端 stdout 形成回声风暴；
      // 其他前端日志在 50ms 窗口内合并为单次多行 log_to_stdout IPC。
      if (newLog.type !== 'agent') {
        forwardLogToStdout(log.message);
      }

      enqueueBackendLog(instanceId, {
        id: newLog.id,
        timestamp: now.toISOString(),
        type: newLog.type,
        message: newLog.message,
        html: newLog.html,
      });

      pendingLogStateEntries.push({ instanceId, entry: newLog });
      if (!logStateFlushScheduled) {
        logStateFlushScheduled = true;
        queueMicrotask(() => {
          logStateFlushScheduled = false;
          if (pendingLogStateEntries.length === 0) return;
          const batch = pendingLogStateEntries;
          pendingLogStateEntries = [];

          set((state) => {
            const limit = getNormalizedLogLimit();

            const grouped = new Map<string, LogEntry[]>();
            for (const item of batch) {
              const bucket = grouped.get(item.instanceId);
              if (bucket) {
                bucket.push(item.entry);
              } else {
                grouped.set(item.instanceId, [item.entry]);
              }
            }

            const nextLogs = { ...state.instanceLogs };
            for (const [id, incoming] of grouped) {
              const existing = nextLogs[id] || [];
              if (incoming.length >= limit) {
                nextLogs[id] = incoming.slice(-limit);
              } else {
                const keepExisting = limit - incoming.length;
                const trimmed =
                  existing.length > keepExisting
                    ? existing.slice(existing.length - keepExisting)
                    : existing.slice();
                trimmed.push(...incoming);
                nextLogs[id] = trimmed;
              }
            }

            return {
              instanceLogs: nextLogs,
            };
          });

          const nowMs = Date.now();
          if (nowMs - lastLogPersistScheduledAt >= LOG_PERSIST_THROTTLE_MS) {
            lastLogPersistScheduledAt = nowMs;
            scheduleCurrentLogPersistence();
          }
        });
      }
    },

    clearLogs: (instanceId) => {
      dropPendingLogsForInstance(instanceId);
      clearLogsOnBackend(instanceId);
      set((state) => {
        const nextLogs = {
          ...state.instanceLogs,
          [instanceId]: [],
        };
        lastLogPersistScheduledAt = Date.now();
        scheduleCurrentLogPersistence();
        return {
          instanceLogs: nextLogs,
          instanceLiveStatus: {
            ...state.instanceLiveStatus,
            [instanceId]: null,
          },
        };
      });
    },
  })),
);
