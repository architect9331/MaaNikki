import assert from 'node:assert/strict';
import fs from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

const SRC_DIR = path.resolve(import.meta.dirname, '..', 'src');

// 注册测试专用加载钩子：
// 1. 解析 `@/` 路径别名与无扩展名 `.ts`/`.tsx` 导入
// 2. 在裸 Node 测试环境下为 Vite 的 `import.meta.env` 提供安全默认值
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith('@/')) {
      const base = path.resolve(SRC_DIR, specifier.slice(2));
      const candidates = [base, `${base}.ts`, `${base}.tsx`, path.join(base, 'index.ts')];
      for (const candidate of candidates) {
        if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
          return { url: pathToFileURL(candidate).href, shortCircuit: true };
        }
      }
    }
    if ((specifier.startsWith('./') || specifier.startsWith('../')) && context.parentURL) {
      const parentDir = path.dirname(fileURLToPath(context.parentURL));
      const base = path.resolve(parentDir, specifier);
      const candidates = [base, `${base}.ts`, `${base}.tsx`, path.join(base, 'index.ts')];
      for (const candidate of candidates) {
        if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
          return { url: pathToFileURL(candidate).href, shortCircuit: true };
        }
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    const result = nextLoad(url, context);
    if (url.startsWith('file:') && url.includes('/src/') && result.source != null) {
      const text =
        typeof result.source === 'string'
          ? result.source
          : Buffer.from(result.source as Uint8Array).toString('utf8');
      if (text.includes('import.meta.env')) {
        return {
          ...result,
          source: text.replaceAll('import.meta.env', '({ DEV: false, PROD: true })'),
        };
      }
    }
    return result;
  },
});

const { useLogStore, registerLogLimitProvider } = await import('../src/stores/logStore.ts');
const {
  useRuntimeStore,
  registerSaveDrawHandler,
  registerHideAddTaskPanelHandler,
  registerSyncInstancesRunningHandler,
} = await import('../src/stores/runtimeStore.ts');

test('logStore: addLog 隔离更新、单 tick 合并且遵循注入的容量上限', async () => {
  registerLogLimitProvider(() => 100);
  useLogStore.setState({ instanceLogs: {}, instanceLiveStatus: {} });

  let logTriggered = 0;
  const unsubLog = useLogStore.subscribe(() => {
    logTriggered += 1;
  });
  let runtimeTriggered = 0;
  const unsubRuntime = useRuntimeStore.subscribe(() => {
    runtimeTriggered += 1;
  });

  try {
    for (let i = 0; i < 120; i++) {
      useLogStore.getState().addLog('inst-1', { type: 'info', message: `line-${i}` });
    }

    // queueMicrotask 单 tick 合并：同步循环结束后在微任务中一次性提交
    await Promise.resolve();

    const logs = useLogStore.getState().instanceLogs['inst-1'];
    assert.equal(logs.length, 100);
    assert.equal(logs[0].message, 'line-20');
    assert.equal(logs[99].message, 'line-119');
    assert.equal(logTriggered, 1);
    // 高频日志写入绝对不触发 runtimeStore 订阅者
    assert.equal(runtimeTriggered, 0);
  } finally {
    unsubLog();
    unsubRuntime();
  }
});

test('runtimeStore: setSaveDraw 通过依赖反转回调通知后端，不依赖 maaService', async () => {
  const calls: boolean[] = [];
  registerSaveDrawHandler(async (enabled) => {
    calls.push(enabled);
    return true;
  });

  useRuntimeStore.getState().setSaveDraw(true);
  useRuntimeStore.getState().setSaveDraw(false);
  await Promise.resolve();

  assert.deepEqual(calls, [true, false]);
  assert.equal(useRuntimeStore.getState().saveDraw, false);
});

test('runtimeStore: setShowAddTaskPanel(false) 触发收起联动清理回调', () => {
  let cleared = 0;
  registerHideAddTaskPanelHandler(() => {
    cleared += 1;
  });

  useRuntimeStore.getState().setShowAddTaskPanel(true);
  assert.equal(cleared, 0);
  useRuntimeStore.getState().setShowAddTaskPanel(false);
  assert.equal(cleared, 1);
});

test('runtimeStore: clearControllerRuntimeState 清理运行态与回调映射并联动清空 logStore', () => {
  useLogStore.getState().addLog('inst-clean', { type: 'info', message: 'hello' });
  useRuntimeStore.getState().registerCtrlIdName('inst-clean', 42, 'GameWindow', 'window');
  useRuntimeStore.getState().setInstanceConnectionStatus('inst-clean', 'Connected');
  useRuntimeStore.getState().setInstanceResourceLoaded('inst-clean', true);

  useRuntimeStore.getState().clearControllerRuntimeState('inst-clean');

  assert.equal(useLogStore.getState().instanceLogs['inst-clean'].length, 0);
  assert.equal(useRuntimeStore.getState().getCtrlName(42), undefined);
  assert.equal(useRuntimeStore.getState().instanceConnectionStatus['inst-clean'], undefined);
  assert.equal(useRuntimeStore.getState().instanceResourceLoaded['inst-clean'], undefined);
});

test('runtimeStore: restoreBackendStates 同步连接/任务状态并回调同步实例运行态', () => {
  let syncedRunning: Record<string, boolean> | null = null;
  registerSyncInstancesRunningHandler((runningMap) => {
    syncedRunning = runningMap;
    return new Set();
  });

  useRuntimeStore.getState().restoreBackendStates({
    instances: {
      'inst-a': {
        connected: true,
        resourceLoaded: true,
        taskerInited: true,
        isRunning: true,
        taskRunState: {
          statuses: { 'task-1': 'running' },
          mappings: { '9001': 'task-1' },
          pendingTaskIds: [9001],
          currentTaskIndex: 0,
          overallStatus: null,
        },
      },
    },
    cachedAdbDevices: [],
    cachedWin32Windows: [],
    cachedWlrootsSockets: [],
    cachedGamescopeInstances: [],
  });

  assert.deepEqual(syncedRunning, { 'inst-a': true });
  assert.equal(useRuntimeStore.getState().instanceConnectionStatus['inst-a'], 'Connected');
  assert.equal(useRuntimeStore.getState().instanceResourceLoaded['inst-a'], true);
  assert.equal(useRuntimeStore.getState().instanceTaskStatus['inst-a'], 'Running');
  assert.equal(useRuntimeStore.getState().findMaaTaskIdBySelectedTaskId('inst-a', 'task-1'), 9001);
});

test('runtimeStore: restoreBackendStates 先更新 instanceTaskStatus 再执行 commit 同步 isRunning', () => {
  let statusAtCommit: string | null | undefined;
  registerSyncInstancesRunningHandler(() => ({
    preservedActiveRunningIds: new Set(),
    commit: () => {
      statusAtCommit = useRuntimeStore.getState().instanceTaskStatus['inst-a'];
    },
  }));

  useRuntimeStore.getState().restoreBackendStates({
    instances: {
      'inst-a': {
        connected: true,
        resourceLoaded: true,
        taskerInited: true,
        isRunning: false,
        taskRunState: {
          statuses: { 'task-1': 'failed' },
          mappings: { '9001': 'task-1' },
          pendingTaskIds: [9001],
          currentTaskIndex: 0,
          overallStatus: 'Failed',
        },
      },
    },
    cachedAdbDevices: [],
    cachedWin32Windows: [],
    cachedWlrootsSockets: [],
    cachedGamescopeInstances: [],
  });

  assert.equal(statusAtCommit, 'Failed');
});
