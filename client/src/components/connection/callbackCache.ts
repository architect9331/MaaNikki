import { maaService } from '@/services/maaService';
import { loggers } from '@/utils/logger';

const log = loggers.maa;

// 回调结果类型
export type CallbackResult = 'succeeded' | 'failed';

// 控制器连接结果缓存
const ctrlCallbackCache = new Map<number, CallbackResult>();
// 资源加载结果缓存
const resCallbackCache = new Map<number, CallbackResult>();
// 任务执行结果缓存
const taskCallbackCache = new Map<number, CallbackResult>();

// 等待中的控制器连接结果订阅者
const ctrlResultWaiters = new Map<number, Set<(result: CallbackResult) => void>>();
// 等待中的资源加载结果订阅者
const resResultWaiters = new Map<number, Set<(result: CallbackResult) => void>>();
// 等待中的任务结果订阅者
const taskResultWaiters = new Map<number, Set<(result: CallbackResult) => void>>();

// 缓存清理超时时间（30秒）
const CACHE_CLEANUP_TIMEOUT = 30000;

function recordAndNotifyResult(
  cache: Map<number, CallbackResult>,
  waiterMap: Map<number, Set<(result: CallbackResult) => void>>,
  id: number,
  result: CallbackResult,
) {
  const waiters = waiterMap.get(id);
  if (waiters && waiters.size > 0) {
    waiterMap.delete(id);
    cache.delete(id);
    waiters.forEach((resolve) => resolve(result));
    return;
  }

  cache.set(id, result);
  setTimeout(() => cache.delete(id), CACHE_CLEANUP_TIMEOUT);
}

function waitForCachedCallbackResult(
  cache: Map<number, CallbackResult>,
  waiterMap: Map<number, Set<(result: CallbackResult) => void>>,
  id: number,
  timeoutMs: number,
): Promise<CallbackResult> {
  void startGlobalCallbackListener().catch(() => {});

  // 先检查缓存
  const cached = cache.get(id);
  if (cached) {
    cache.delete(id);
    return Promise.resolve(cached);
  }

  // 缓存中没有，挂入事件等待队列（零轮询）
  return new Promise((resolve) => {
    let settled = false;
    let timeoutId: ReturnType<typeof setTimeout> | null = null;

    const cleanup = () => {
      const waiters = waiterMap.get(id);
      if (waiters) {
        waiters.delete(handleResult);
        if (waiters.size === 0) {
          waiterMap.delete(id);
        }
      }
      if (timeoutId !== null) {
        clearTimeout(timeoutId);
        timeoutId = null;
      }
    };

    const handleResult = (result: CallbackResult) => {
      if (settled) return;
      settled = true;
      cleanup();
      cache.delete(id);
      resolve(result);
    };

    const waiters = waiterMap.get(id) || new Set<(result: CallbackResult) => void>();
    waiters.add(handleResult);
    waiterMap.set(id, waiters);

    timeoutId = setTimeout(() => {
      if (settled) return;
      settled = true;
      cleanup();
      log.warn(`等待回调结果超时: id=${id}, timeout=${timeoutMs}ms`);
      resolve('failed'); // 超时视为失败
    }, timeoutMs);
  });
}

// 全局监听器是否已启动
let globalListenerStarted = false;
let globalListenerPromise: Promise<void> | null = null;

// 记录每个实例是否已尝试过自动重连
export const autoReconnectAttempted = new Set<string>();

/**
 * 启动全局回调监听器（只启动一次）
 */
export function startGlobalCallbackListener(): Promise<void> {
  if (globalListenerStarted) {
    return Promise.resolve();
  }

  if (globalListenerPromise) {
    return globalListenerPromise;
  }

  globalListenerPromise = maaService
    .onCallback((message, details) => {
      // 缓存控制器连接结果并唤醒等待者
      if (details.ctrl_id !== undefined) {
        if (message === 'Controller.Action.Succeeded') {
          recordAndNotifyResult(ctrlCallbackCache, ctrlResultWaiters, details.ctrl_id, 'succeeded');
        } else if (message === 'Controller.Action.Failed') {
          recordAndNotifyResult(ctrlCallbackCache, ctrlResultWaiters, details.ctrl_id, 'failed');
        }
      }

      // 缓存资源加载结果并唤醒等待者
      if (details.res_id !== undefined) {
        if (message === 'Resource.Loading.Succeeded') {
          recordAndNotifyResult(resCallbackCache, resResultWaiters, details.res_id, 'succeeded');
        } else if (message === 'Resource.Loading.Failed') {
          recordAndNotifyResult(resCallbackCache, resResultWaiters, details.res_id, 'failed');
        }
      }

      // 缓存任务执行结果，并通知等待中的监视器
      if (details.task_id !== undefined) {
        let result: CallbackResult | null = null;

        if (message === 'Tasker.Task.Succeeded') {
          result = 'succeeded';
        } else if (message === 'Tasker.Task.Failed') {
          result = 'failed';
        }

        if (result) {
          taskCallbackCache.set(details.task_id, result);
          setTimeout(() => taskCallbackCache.delete(details.task_id!), CACHE_CLEANUP_TIMEOUT);

          const waiters = taskResultWaiters.get(details.task_id);
          if (waiters) {
            waiters.forEach((resolve) => resolve(result!));
            taskResultWaiters.delete(details.task_id);
          }
        }
      }
    })
    .then(() => {
      globalListenerStarted = true;
    })
    .catch((error) => {
      log.error('Failed to start global callback listener:', error);
      throw error;
    })
    .finally(() => {
      globalListenerPromise = null;
    });

  return globalListenerPromise;
}

/**
 * 等待控制器连接结果（先查缓存，没有则挂入事件等待队列）
 */
export function waitForCtrlResult(
  ctrlId: number,
  timeoutMs: number = 30000,
): Promise<CallbackResult> {
  return waitForCachedCallbackResult(ctrlCallbackCache, ctrlResultWaiters, ctrlId, timeoutMs);
}

/**
 * 等待资源加载结果（先查缓存，没有则挂入事件等待队列）
 */
export function waitForResResult(
  resId: number,
  timeoutMs: number = 30000,
): Promise<CallbackResult> {
  return waitForCachedCallbackResult(resCallbackCache, resResultWaiters, resId, timeoutMs);
}

export class TaskResultWaitAbortedError extends Error {
  constructor() {
    super('Task result wait aborted');
    this.name = 'TaskResultWaitAbortedError';
  }
}

export class TaskResultWaitTimeoutError extends Error {
  taskId: number;
  timeoutMs: number;

  constructor(taskId: number, timeoutMs: number) {
    super(`Task result wait timed out: task_id=${taskId}, timeout=${timeoutMs}ms`);
    this.name = 'TaskResultWaitTimeoutError';
    this.taskId = taskId;
    this.timeoutMs = timeoutMs;
  }
}

function createAbortError() {
  return new TaskResultWaitAbortedError();
}

function createTimeoutError(taskId: number, timeoutMs: number) {
  return new TaskResultWaitTimeoutError(taskId, timeoutMs);
}

/**
 * 等待任务执行结果（先查缓存，没有则等待回调）。
 * 超时会抛出 TaskResultWaitTimeoutError，便于调用方与真实失败区分。
 */
export async function waitForTaskResult(
  taskId: number,
  options?: {
    timeoutMs?: number;
    signal?: AbortSignal;
  },
): Promise<CallbackResult> {
  void startGlobalCallbackListener().catch(() => {});

  const cached = taskCallbackCache.get(taskId);
  if (cached) {
    taskCallbackCache.delete(taskId);
    return cached;
  }

  const { timeoutMs, signal } = options || {};

  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(createAbortError());
      return;
    }

    let timeoutId: ReturnType<typeof setTimeout> | null = null;

    const cleanup = () => {
      const waiters = taskResultWaiters.get(taskId);
      if (waiters) {
        waiters.delete(handleResult);
        if (waiters.size === 0) {
          taskResultWaiters.delete(taskId);
        }
      }

      if (timeoutId) {
        clearTimeout(timeoutId);
      }

      signal?.removeEventListener('abort', handleAbort);
    };

    const handleResult = (result: CallbackResult) => {
      cleanup();
      taskCallbackCache.delete(taskId);
      resolve(result);
    };

    const handleAbort = () => {
      cleanup();
      reject(createAbortError());
    };

    const waiters = taskResultWaiters.get(taskId) || new Set<(result: CallbackResult) => void>();
    waiters.add(handleResult);
    taskResultWaiters.set(taskId, waiters);

    if (timeoutMs !== undefined) {
      timeoutId = setTimeout(() => {
        cleanup();
        reject(createTimeoutError(taskId, timeoutMs));
      }, timeoutMs);
    }

    signal?.addEventListener('abort', handleAbort, { once: true });
  });
}
