import type { LogEntry } from '@/stores/types';
import { DEFAULT_MAX_LOGS_PER_INSTANCE } from '@/types/config';

const RUNTIME_LOG_STORAGE_KEY = 'mxu.runtime-logs.v1';
const STORAGE_VERSION = 1;
const STORAGE_WRITE_DEBOUNCE_MS = 250;

type LogSnapshot = {
  instanceLogs: Record<string, readonly LogEntry[]>;
  maxLogsPerInstance: number;
};
type ReadLogs = () => LogSnapshot;

let pendingRead: ReadLogs | null = null;
let pendingPersistedLogsTimeout: number | null = null;
let pendingPersistedLogsIdleCallback: number | null = null;

interface PersistedLogEntry {
  id: string;
  timestamp: string;
  type: LogEntry['type'];
  message: string;
  html?: string;
}

interface PersistedRuntimeLogs {
  version: number;
  savedAt: string;
  logs: Record<string, PersistedLogEntry[]>;
}

function canUseLocalStorage(): boolean {
  return typeof window !== 'undefined' && typeof window.localStorage !== 'undefined';
}

function clearPendingPersistedLogsWrite(): void {
  if (pendingPersistedLogsTimeout !== null) {
    window.clearTimeout(pendingPersistedLogsTimeout);
    pendingPersistedLogsTimeout = null;
  }

  if (
    pendingPersistedLogsIdleCallback !== null &&
    typeof window !== 'undefined' &&
    'cancelIdleCallback' in window
  ) {
    window.cancelIdleCallback(pendingPersistedLogsIdleCallback);
    pendingPersistedLogsIdleCallback = null;
  }
}

function flushPersistedLogsWrite(): void {
  const read = pendingRead;
  pendingRead = null;
  pendingPersistedLogsTimeout = null;
  pendingPersistedLogsIdleCallback = null;
  if (!read || !canUseLocalStorage()) return;

  try {
    const { instanceLogs, maxLogsPerInstance } = read();
    const logs = sanitizeRuntimeLogs(instanceLogs, maxLogsPerInstance);
    if (!Object.keys(logs).length) {
      clearPersistedRuntimeLogs();
      return;
    }
    // 仅处理持久化副本，实时日志和后端缓存仍可展示原图。Date 会自动序列化为 ISO。
    for (const entries of Object.values(logs)) {
      for (const entry of entries) {
        if (/data:image\//i.test(entry.message)) {
          entry.message = entry.message.replace(/data:image\/[^\s"'<>)]*/gi, '[图片]');
        }
        if (entry.html && /data:image\//i.test(entry.html)) delete entry.html;
      }
    }
    window.localStorage.setItem(RUNTIME_LOG_STORAGE_KEY, JSON.stringify({
      version: STORAGE_VERSION,
      savedAt: new Date().toISOString(),
      logs,
    }));
  } catch {
    clearPersistedRuntimeLogs();
  }
}

export function scheduleRuntimeLogPersistence(read: ReadLogs): void {
  if (!canUseLocalStorage()) return;
  pendingRead = read;
  clearPendingPersistedLogsWrite();
  pendingPersistedLogsTimeout = window.setTimeout(() => {
    pendingPersistedLogsTimeout = null;
    if ('requestIdleCallback' in window) {
      pendingPersistedLogsIdleCallback = window.requestIdleCallback(flushPersistedLogsWrite, {
        timeout: STORAGE_WRITE_DEBOUNCE_MS,
      });
    } else {
      flushPersistedLogsWrite();
    }
  }, STORAGE_WRITE_DEBOUNCE_MS);
}

function normalizeLimit(limit: number): number {
  if (!Number.isFinite(limit)) return DEFAULT_MAX_LOGS_PER_INSTANCE;
  return Math.min(10000, Math.max(100, Math.floor(limit)));
}

function sanitizeLogEntries(
  entries: readonly (LogEntry | PersistedLogEntry)[],
  limit: number,
): LogEntry[] {
  const deduped = new Map<string, LogEntry>();

  for (const entry of entries) {
    const timestamp = entry.timestamp instanceof Date ? entry.timestamp : new Date(entry.timestamp);
    if (Number.isNaN(timestamp.getTime())) continue;

    // 合并时不要让持久化的图片占位文本覆盖仍在内存中的原始日志。
    const previous = deduped.get(entry.id);
    if (previous && (/data:image\//i.test(previous.message) || /data:image\//i.test(previous.html ?? ''))) {
      continue;
    }

    deduped.set(entry.id, {
      id: entry.id,
      timestamp,
      type: entry.type,
      message: entry.message,
      html: entry.html,
    });
  }

  return [...deduped.values()]
    .sort((a, b) => a.timestamp.getTime() - b.timestamp.getTime())
    .slice(-limit);
}

function sanitizeRuntimeLogs(
  logs: Record<string, readonly (LogEntry | PersistedLogEntry)[]>,
  maxLogsPerInstance: number,
): Record<string, LogEntry[]> {
  const limit = normalizeLimit(maxLogsPerInstance);
  return Object.fromEntries(
    Object.entries(logs)
      .map(([instanceId, entries]) => [instanceId, sanitizeLogEntries(entries, limit)] as const)
      .filter(([, entries]) => entries.length > 0),
  );
}

export function loadPersistedRuntimeLogs(maxLogsPerInstance: number): Record<string, LogEntry[]> {
  if (!canUseLocalStorage()) return {};

  try {
    const raw = window.localStorage.getItem(RUNTIME_LOG_STORAGE_KEY);
    if (!raw) return {};

    const parsed = JSON.parse(raw) as PersistedRuntimeLogs;
    if (parsed.version !== STORAGE_VERSION || !parsed.logs || typeof parsed.logs !== 'object') {
      clearPersistedRuntimeLogs();
      return {};
    }

    const sanitized = sanitizeRuntimeLogs(parsed.logs, maxLogsPerInstance);
    if (Object.keys(sanitized).length === 0) {
      clearPersistedRuntimeLogs();
      return {};
    }

    return sanitized;
  } catch {
    clearPersistedRuntimeLogs();
    return {};
  }
}

export function persistRuntimeLogs(
  logs: Record<string, readonly LogEntry[]>,
  maxLogsPerInstance: number,
): void {
  scheduleRuntimeLogPersistence(() => ({ instanceLogs: logs, maxLogsPerInstance }));
}

export function clearPersistedRuntimeLogs(
  instanceId?: string,
  maxLogsPerInstance: number = DEFAULT_MAX_LOGS_PER_INSTANCE,
): void {
  if (!canUseLocalStorage()) return;

  if (!instanceId) {
    clearPendingPersistedLogsWrite();
    pendingRead = null;
    try {
      window.localStorage.removeItem(RUNTIME_LOG_STORAGE_KEY);
    } catch {
      // Best-effort cleanup; ignore storage removal failures for consistency.
      return;
    }
    return;
  }

  const existing = pendingRead?.().instanceLogs ?? loadPersistedRuntimeLogs(maxLogsPerInstance);
  if (!(instanceId in existing)) return;

  const { [instanceId]: _, ...rest } = existing;
  if (Object.keys(rest).length === 0) {
    clearPersistedRuntimeLogs();
    return;
  }

  persistRuntimeLogs(rest, maxLogsPerInstance);
}

export function mergeRuntimeLogs(
  maxLogsPerInstance: number,
  ...sources: Array<Record<string, readonly LogEntry[]>>
): Record<string, LogEntry[]> {
  const merged = new Map<string, LogEntry[]>();

  for (const source of sources) {
    for (const [instanceId, entries] of Object.entries(source)) {
      const current = merged.get(instanceId) ?? [];
      merged.set(instanceId, [...current, ...entries]);
    }
  }

  return sanitizeRuntimeLogs(Object.fromEntries(merged.entries()), maxLogsPerInstance);
}
