import { create } from 'zustand';
import { subscribeWithSelector } from 'zustand/middleware';
import { DEFAULT_MAX_LOGS_PER_INSTANCE } from '@/types/config';
import { clearLogsOnBackend, logToStdout, pushLogToBackend } from '@/utils/logStdout';
import { scheduleRuntimeLogPersistence } from '@/utils/runtimeLogPersistence';
import { generateId } from './helpers';
import type { LogEntry, LogState, LogViewMode } from './types';

function forwardLogToStdout(message: string) {
  const plain = message.replace(/<[^>]*>/g, '').trim();
  if (!plain) return;
  logToStdout(plain);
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

    addLog: (instanceId, log) =>
      set((state) => {
        const logs = state.instanceLogs[instanceId] || [];
        const now = new Date();
        const newLog: LogEntry = {
          id: generateId(),
          timestamp: now,
          ...log,
        };

        forwardLogToStdout(log.message);

        pushLogToBackend(instanceId, {
          id: newLog.id,
          timestamp: now.toISOString(),
          type: newLog.type,
          message: newLog.message,
          html: newLog.html,
        });

        const limit = getNormalizedLogLimit();
        const updatedLogs = logs.slice(1 - limit);
        updatedLogs.push(newLog);
        const nextLogs = {
          ...state.instanceLogs,
          [instanceId]: updatedLogs,
        };
        scheduleRuntimeLogPersistence(() => ({
          instanceLogs: useLogStore.getState().instanceLogs,
          maxLogsPerInstance: getNormalizedLogLimit(),
        }));
        return {
          instanceLogs: nextLogs,
        };
      }),

    clearLogs: (instanceId) => {
      clearLogsOnBackend(instanceId);
      set((state) => {
        const nextLogs = {
          ...state.instanceLogs,
          [instanceId]: [],
        };
        scheduleRuntimeLogPersistence(() => ({
          instanceLogs: useLogStore.getState().instanceLogs,
          maxLogsPerInstance: getNormalizedLogLimit(),
        }));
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
