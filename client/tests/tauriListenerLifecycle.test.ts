import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  createListenerScope,
  setupTrayTaskListeners,
  setupWindowGeometryListeners,
  setupWindowMaximizedListener,
  type Unlisten,
} from '../src/utils/tauriListenerLifecycle.ts';

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flushMicrotasks(turns = 12) {
  for (let i = 0; i < turns; i++) {
    await Promise.resolve();
  }
}

test('ListenerScope: 正常注册后卸载，每个注销函数恰好调用一次，重复 cleanup 不重复调用', () => {
  const scope = createListenerScope();
  let callsA = 0;
  let callsB = 0;

  assert.equal(scope.isDisposed(), false);
  assert.equal(scope.add(() => { callsA += 1; }), true);
  assert.equal(scope.add(() => { callsB += 1; }), true);

  scope.dispose();
  assert.equal(scope.isDisposed(), true);
  assert.equal(callsA, 1);
  assert.equal(callsB, 1);

  // 重复 dispose 幂等且不抛错
  scope.dispose();
  assert.equal(callsA, 1);
  assert.equal(callsB, 1);
});

test('ListenerScope: 卸载后注册才完成时立即调用刚返回的注销函数', () => {
  const scope = createListenerScope();
  let lateCalls = 0;

  scope.dispose();
  const kept = scope.add(() => { lateCalls += 1; });

  assert.equal(kept, false);
  assert.equal(lateCalls, 1);
});

test('ListenerScope: 单个注销函数抛错不阻止其他已注册监听被清理', () => {
  const errors: unknown[] = [];
  const scope = createListenerScope((err) => errors.push(err));
  let secondCalled = 0;

  scope.add(() => {
    throw new Error('cleanup boom');
  });
  scope.add(() => {
    secondCalled += 1;
  });

  assert.doesNotThrow(() => scope.dispose());
  assert.equal(secondCalled, 1);
  assert.equal(errors.length, 1);
});

test('setupTrayTaskListeners: 正常注册并响应托盘事件，卸载后全部注销且旧回调不再生效', async () => {
  const handlers = new Map<string, () => void>();
  let unlistenStartCalls = 0;
  let unlistenStopCalls = 0;
  let startCount = 0;
  let stopCount = 0;
  let registeredCount = 0;

  const cleanup = setupTrayTaskListeners({
    loadListen: async () => async (event, handler) => {
      handlers.set(event, handler);
      if (event === 'tray-start-tasks') {
        return () => { unlistenStartCalls += 1; };
      }
      return () => { unlistenStopCalls += 1; };
    },
    onStartTasks: () => { startCount += 1; },
    onStopTasks: () => { stopCount += 1; },
    onRegistered: () => { registeredCount += 1; },
  });

  await flushMicrotasks();
  assert.equal(registeredCount, 1);

  handlers.get('tray-start-tasks')?.();
  handlers.get('tray-stop-tasks')?.();
  assert.equal(startCount, 1);
  assert.equal(stopCount, 1);

  cleanup();
  cleanup();
  assert.equal(unlistenStartCalls, 1);
  assert.equal(unlistenStopCalls, 1);

  // 已排队的旧事件不会再触发业务处理
  handlers.get('tray-start-tasks')?.();
  handlers.get('tray-stop-tasks')?.();
  assert.equal(startCount, 1);
  assert.equal(stopCount, 1);
});

test('setupTrayTaskListeners: 串行注册第一个监听期间卸载，不继续注册后续监听', async () => {
  const firstDeferred = deferred<Unlisten>();
  const listenEvents: string[] = [];
  let unlistenFirstCalls = 0;
  let startCount = 0;
  let capturedHandler: (() => void) | undefined;

  const cleanup = setupTrayTaskListeners({
    loadListen: async () => (event, handler) => {
      listenEvents.push(event);
      capturedHandler = handler;
      return firstDeferred.promise;
    },
    onStartTasks: () => { startCount += 1; },
    onStopTasks: () => {},
  });

  await flushMicrotasks();
  assert.deepEqual(listenEvents, ['tray-start-tasks']);

  cleanup();
  firstDeferred.resolve(() => { unlistenFirstCalls += 1; });
  await flushMicrotasks();

  assert.equal(unlistenFirstCalls, 1);
  assert.deepEqual(listenEvents, ['tray-start-tasks']);

  capturedHandler?.();
  assert.equal(startCount, 0);
});

test('setupTrayTaskListeners: 第一个注册成功、第二个尚未完成时卸载，第一个立即注销且第二个完成后立即注销', async () => {
  const secondDeferred = deferred<Unlisten>();
  let unlistenStartCalls = 0;
  let unlistenStopCalls = 0;
  const listenEvents: string[] = [];

  const cleanup = setupTrayTaskListeners({
    loadListen: async () => (event) => {
      listenEvents.push(event);
      if (event === 'tray-start-tasks') {
        return Promise.resolve(() => { unlistenStartCalls += 1; });
      }
      return secondDeferred.promise;
    },
    onStartTasks: () => {},
    onStopTasks: () => {},
  });

  await flushMicrotasks();
  assert.deepEqual(listenEvents, ['tray-start-tasks', 'tray-stop-tasks']);
  assert.equal(unlistenStartCalls, 0);

  cleanup();
  assert.equal(unlistenStartCalls, 1);
  assert.equal(unlistenStopCalls, 0);

  secondDeferred.resolve(() => { unlistenStopCalls += 1; });
  await flushMicrotasks();
  assert.equal(unlistenStopCalls, 1);
});

test('setupTrayTaskListeners: 第二个注册失败时清理已注册的第一个监听并回调 onError', async () => {
  let unlistenStartCalls = 0;
  const errors: unknown[] = [];

  const cleanup = setupTrayTaskListeners({
    loadListen: async () => (event) => {
      if (event === 'tray-start-tasks') {
        return Promise.resolve(() => { unlistenStartCalls += 1; });
      }
      return Promise.reject(new Error('stop listen failed'));
    },
    onStartTasks: () => {},
    onStopTasks: () => {},
    onError: (err) => errors.push(err),
  });

  await flushMicrotasks();
  assert.equal(unlistenStartCalls, 1);
  assert.equal(errors.length, 1);

  // 后续卸载不会重复注销
  cleanup();
  assert.equal(unlistenStartCalls, 1);
});

test('setupTrayTaskListeners: effect 重建后旧监听被清除，新监听生效且事件只处理一次', async () => {
  const activeHandlers = new Set<{ event: string; handler: () => void }>();
  let startCount = 0;

  const listen = async (event: string, handler: () => void): Promise<Unlisten> => {
    const entry = { event, handler };
    activeHandlers.add(entry);
    return () => {
      activeHandlers.delete(entry);
    };
  };

  const cleanup1 = setupTrayTaskListeners({
    loadListen: async () => listen,
    onStartTasks: () => { startCount += 1; },
    onStopTasks: () => {},
  });
  await flushMicrotasks();
  assert.equal(activeHandlers.size, 2);

  // 模拟 effect 重建
  cleanup1();
  const cleanup2 = setupTrayTaskListeners({
    loadListen: async () => listen,
    onStartTasks: () => { startCount += 1; },
    onStopTasks: () => {},
  });
  await flushMicrotasks();
  assert.equal(activeHandlers.size, 2);

  for (const entry of activeHandlers) {
    if (entry.event === 'tray-start-tasks') entry.handler();
  }
  assert.equal(startCount, 1);

  cleanup2();
  assert.equal(activeHandlers.size, 0);
});

test('setupTrayTaskListeners: 首次注册尚未完成时 effect 重建，旧监听迟到后立即注销且新监听生效', async () => {
  const firstStartDeferred = deferred<Unlisten>();
  const activeHandlers = new Set<{ event: string; handler: () => void }>();
  let staleUnlistenCalls = 0;
  let startCount = 0;
  let callIndex = 0;

  const listen = async (event: string, handler: () => void): Promise<Unlisten> => {
    callIndex += 1;
    if (callIndex === 1) {
      return firstStartDeferred.promise;
    }
    const entry = { event, handler };
    activeHandlers.add(entry);
    return () => {
      activeHandlers.delete(entry);
    };
  };

  const cleanup1 = setupTrayTaskListeners({
    loadListen: async () => listen,
    onStartTasks: () => { startCount += 1; },
    onStopTasks: () => {},
  });
  await flushMicrotasks();

  // 首次注册仍挂起时重建 effect（模拟 React StrictMode 或快速重挂）
  cleanup1();
  const cleanup2 = setupTrayTaskListeners({
    loadListen: async () => listen,
    onStartTasks: () => { startCount += 1; },
    onStopTasks: () => {},
  });
  await flushMicrotasks();

  firstStartDeferred.resolve(() => { staleUnlistenCalls += 1; });
  await flushMicrotasks();

  assert.equal(staleUnlistenCalls, 1);
  assert.equal(activeHandlers.size, 2);
  for (const entry of activeHandlers) {
    if (entry.event === 'tray-start-tasks') entry.handler();
  }
  assert.equal(startCount, 1);

  cleanup2();
  assert.equal(activeHandlers.size, 0);
});

test('setupWindowGeometryListeners: 防抖等待期间卸载会清除定时器且不写入 store', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  try {
    let resizeHandler: (() => void) | undefined;
    let moveHandler: (() => void) | undefined;
    let unlistenResizeCalls = 0;
    let unlistenMoveCalls = 0;
    let savedSizes = 0;
    let savedPositions = 0;

    const cleanup = setupWindowGeometryListeners({
      loadWindow: async () => ({
        isMaximized: async () => false,
        isMinimized: async () => false,
        onResized: async (cb) => {
          resizeHandler = cb;
          return () => { unlistenResizeCalls += 1; };
        },
        onMoved: async (cb) => {
          moveHandler = cb;
          return () => { unlistenMoveCalls += 1; };
        },
      }),
      getWindowSize: async () => ({ width: 1280, height: 720 }),
      getWindowPosition: async () => ({ x: 100, y: 200 }),
      isValidWindowSize: (w, h) => w >= 800 && h >= 500,
      onSaveSize: () => { savedSizes += 1; },
      onSavePosition: () => { savedPositions += 1; },
      debounceMs: 500,
    });

    await flushMicrotasks();
    resizeHandler?.();
    moveHandler?.();

    // 防抖未到期前卸载
    t.mock.timers.tick(250);
    cleanup();
    assert.equal(unlistenResizeCalls, 1);
    assert.equal(unlistenMoveCalls, 1);

    t.mock.timers.tick(500);
    await flushMicrotasks();
    assert.equal(savedSizes, 0);
    assert.equal(savedPositions, 0);
  } finally {
    t.mock.timers.reset();
  }
});

test('setupWindowGeometryListeners: 防抖回调 await 期间卸载不再写入 size 或 position', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  try {
    // 子场景 1：卸载发生在 isMinimized await 期间
    let resizeHandler: (() => void) | undefined;
    let moveHandler: (() => void) | undefined;
    const minDeferred = deferred<boolean>();
    let getWindowSizeCalled = 0;
    let getWindowPositionCalled = 0;
    let savedSizes = 0;
    let savedPositions = 0;

    const cleanup1 = setupWindowGeometryListeners({
      loadWindow: async () => ({
        isMaximized: async () => false,
        isMinimized: () => minDeferred.promise,
        onResized: async (cb) => {
          resizeHandler = cb;
          return () => {};
        },
        onMoved: async (cb) => {
          moveHandler = cb;
          return () => {};
        },
      }),
      getWindowSize: async () => {
        getWindowSizeCalled += 1;
        return { width: 1280, height: 800 };
      },
      getWindowPosition: async () => {
        getWindowPositionCalled += 1;
        return { x: 120, y: 150 };
      },
      isValidWindowSize: (w, h) => w >= 800 && h >= 500,
      onSaveSize: () => { savedSizes += 1; },
      onSavePosition: () => { savedPositions += 1; },
      debounceMs: 500,
    });

    await flushMicrotasks();
    resizeHandler?.();
    moveHandler?.();
    t.mock.timers.tick(500);
    await flushMicrotasks();

    cleanup1();
    minDeferred.resolve(false);
    await flushMicrotasks();

    assert.equal(getWindowSizeCalled, 0);
    assert.equal(getWindowPositionCalled, 0);
    assert.equal(savedSizes, 0);
    assert.equal(savedPositions, 0);

    // 子场景 2：卸载发生在 getWindowSize / getWindowPosition await 期间
    let resizeHandler2: (() => void) | undefined;
    let moveHandler2: (() => void) | undefined;
    const sizeDeferred = deferred<{ width: number; height: number } | null>();
    const posDeferred = deferred<{ x: number; y: number } | null>();
    let sizeQueryCount = 0;
    let posQueryCount = 0;

    const cleanup2 = setupWindowGeometryListeners({
      loadWindow: async () => ({
        isMaximized: async () => false,
        isMinimized: async () => false,
        onResized: async (cb) => {
          resizeHandler2 = cb;
          return () => {};
        },
        onMoved: async (cb) => {
          moveHandler2 = cb;
          return () => {};
        },
      }),
      getWindowSize: () => {
        sizeQueryCount += 1;
        return sizeDeferred.promise;
      },
      getWindowPosition: () => {
        posQueryCount += 1;
        return posDeferred.promise;
      },
      isValidWindowSize: (w, h) => w >= 800 && h >= 500,
      onSaveSize: () => { savedSizes += 1; },
      onSavePosition: () => { savedPositions += 1; },
      debounceMs: 500,
    });

    await flushMicrotasks();
    resizeHandler2?.();
    moveHandler2?.();
    t.mock.timers.tick(500);
    await flushMicrotasks();

    // 确认已进入 getWindowSize / getWindowPosition 的 await
    assert.equal(sizeQueryCount, 1);
    assert.equal(posQueryCount, 1);

    cleanup2();
    sizeDeferred.resolve({ width: 1280, height: 800 });
    posDeferred.resolve({ x: 120, y: 150 });
    await flushMicrotasks();

    assert.equal(savedSizes, 0);
    assert.equal(savedPositions, 0);
  } finally {
    t.mock.timers.reset();
  }
});

test('setupWindowGeometryListeners: 正常保存有效尺寸和坐标，忽略最小化/非法尺寸/异常坐标并捕获 IPC 错误', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  try {
    let resizeHandler: (() => void) | undefined;
    let moveHandler: (() => void) | undefined;
    let minimized = false;
    let maximized = false;
    let shouldFailIpc = false;
    let currentSize = { width: 1280, height: 720 };
    let currentPos = { x: 120, y: 140 };
    const savedSizes: Array<{ width: number; height: number }> = [];
    const savedPositions: Array<{ x: number; y: number }> = [];
    const errors: unknown[] = [];

    const cleanup = setupWindowGeometryListeners({
      loadWindow: async () => ({
        isMaximized: async () => {
          if (shouldFailIpc) throw new Error('window closed');
          return maximized;
        },
        isMinimized: async () => minimized,
        onResized: async (cb) => {
          resizeHandler = cb;
          return () => {};
        },
        onMoved: async (cb) => {
          moveHandler = cb;
          return () => {};
        },
      }),
      getWindowSize: async () => currentSize,
      getWindowPosition: async () => currentPos,
      isValidWindowSize: (w, h) => w >= 800 && h >= 500,
      onSaveSize: (size) => savedSizes.push(size),
      onSavePosition: (pos) => savedPositions.push(pos),
      debounceMs: 500,
      onError: (err) => errors.push(err),
    });

    await flushMicrotasks();

    // 正常保存
    resizeHandler?.();
    moveHandler?.();
    t.mock.timers.tick(500);
    await flushMicrotasks();
    assert.deepEqual(savedSizes, [{ width: 1280, height: 720 }]);
    assert.deepEqual(savedPositions, [{ x: 120, y: 140 }]);

    // 最大化/最小化时不保存
    minimized = true;
    resizeHandler?.();
    moveHandler?.();
    t.mock.timers.tick(500);
    await flushMicrotasks();
    assert.equal(savedSizes.length, 1);
    assert.equal(savedPositions.length, 1);

    minimized = false;
    maximized = true;
    resizeHandler?.();
    moveHandler?.();
    t.mock.timers.tick(500);
    await flushMicrotasks();
    assert.equal(savedSizes.length, 1);
    assert.equal(savedPositions.length, 1);

    // 非法尺寸与 Windows 最小化异常坐标 (-32000) 不保存
    maximized = false;
    currentSize = { width: 200, height: 100 };
    currentPos = { x: -32000, y: -32000 };
    resizeHandler?.();
    moveHandler?.();
    t.mock.timers.tick(500);
    await flushMicrotasks();
    assert.equal(savedSizes.length, 1);
    assert.equal(savedPositions.length, 1);

    // 窗口关闭期间 IPC 失败被捕获
    shouldFailIpc = true;
    resizeHandler?.();
    t.mock.timers.tick(500);
    await flushMicrotasks();
    assert.equal(errors.length, 1);

    cleanup();
  } finally {
    t.mock.timers.reset();
  }
});

test('setupWindowGeometryListeners: onMoved 注册失败时清理已注册的 onResized', async () => {
  let unlistenResizeCalls = 0;
  const errors: unknown[] = [];

  setupWindowGeometryListeners({
    loadWindow: async () => ({
      isMaximized: async () => false,
      isMinimized: async () => false,
      onResized: async () => () => { unlistenResizeCalls += 1; },
      onMoved: async () => { throw new Error('onMoved failed'); },
    }),
    getWindowSize: async () => null,
    getWindowPosition: async () => null,
    isValidWindowSize: () => true,
    onSaveSize: () => {},
    onSavePosition: () => {},
    onError: (err) => errors.push(err),
  });

  await flushMicrotasks();
  assert.equal(unlistenResizeCalls, 1);
  assert.equal(errors.length, 1);
});

test('setupWindowMaximizedListener: 初始查询或回调 await 期间卸载不再更新 state，迟到注销函数立即执行', async () => {
  const initialDeferred = deferred<boolean>();
  let onResizedCalled = 0;
  const states: boolean[] = [];

  const cleanupInitial = setupWindowMaximizedListener({
    loadWindow: async () => ({
      isMaximized: () => initialDeferred.promise,
      onResized: async () => {
        onResizedCalled += 1;
        return () => {};
      },
    }),
    onMaximizedChange: (v) => states.push(v),
  });

  await flushMicrotasks();
  cleanupInitial();
  initialDeferred.resolve(true);
  await flushMicrotasks();

  assert.deepEqual(states, []);
  assert.equal(onResizedCalled, 0);

  // 回调 await 期间卸载
  let resizeHandler: (() => void) | undefined;
  const callbackDeferred = deferred<boolean>();
  let unlistenCalls = 0;
  let callCount = 0;

  const cleanupCallback = setupWindowMaximizedListener({
    loadWindow: async () => ({
      isMaximized: () => {
        callCount += 1;
        return callCount === 1 ? Promise.resolve(false) : callbackDeferred.promise;
      },
      onResized: async (cb) => {
        resizeHandler = cb;
        return () => { unlistenCalls += 1; };
      },
    }),
    onMaximizedChange: (v) => states.push(v),
  });

  await flushMicrotasks();
  assert.deepEqual(states, [false]);

  resizeHandler?.();
  await flushMicrotasks();
  cleanupCallback();
  assert.equal(unlistenCalls, 1);

  callbackDeferred.resolve(true);
  await flushMicrotasks();
  assert.deepEqual(states, [false]);

  // 子场景 3：onResized 注册挂起时卸载，迟到返回的注销函数应立即调用
  const lateResizeDeferred = deferred<Unlisten>();
  let lateUnlistenCalls = 0;

  const cleanupLate = setupWindowMaximizedListener({
    loadWindow: async () => ({
      isMaximized: async () => true,
      onResized: () => lateResizeDeferred.promise,
    }),
    onMaximizedChange: (v) => states.push(v),
  });

  await flushMicrotasks();
  assert.deepEqual(states, [false, true]);

  cleanupLate();
  lateResizeDeferred.resolve(() => { lateUnlistenCalls += 1; });
  await flushMicrotasks();
  assert.equal(lateUnlistenCalls, 1);
});
