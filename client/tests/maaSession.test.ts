import assert from 'node:assert/strict';
import { after, test } from 'node:test';
import './srcLoader.ts';

const realLocalStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
// i18n 初始化会读取浏览器的 localStorage
Object.defineProperty(globalThis, 'localStorage', {
  configurable: true,
  value: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
});

// 回调缓存的 30 秒清理定时器不应拖住测试进程退出
const realSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = ((handler: (...args: unknown[]) => void, ms?: number, ...args: unknown[]) => {
  const timer = realSetTimeout(handler, ms, ...args);
  if ((ms ?? 0) >= 30_000) timer.unref();
  return timer;
}) as typeof setTimeout;

const { maaService } = await import('../src/services/maaService.ts');
const { connectControllerWithWait } = await import('../src/services/maaSession.ts');

// 所有测试文件共用一个进程（--test-isolation=none），结束后还原替换过的全局对象
const { onCallback, connectController } = maaService;
after(() => {
  Object.assign(maaService, { onCallback, connectController });
  globalThis.setTimeout = realSetTimeout;
  if (realLocalStorage) Object.defineProperty(globalThis, 'localStorage', realLocalStorage);
  else Reflect.deleteProperty(globalThis, 'localStorage');
});

type CallbackHandler = Parameters<typeof maaService.onCallback>[0];

// 与 Tauri 的 listen 一致：注册要经过一次异步往返才生效，生效前的回调收不到
const handlers = new Set<CallbackHandler>();
maaService.onCallback = async (handler) => {
  for (let i = 0; i < 5; i++) await Promise.resolve();
  handlers.add(handler);
  return () => handlers.delete(handler);
};

function emit(message: string, ctrlId: number) {
  for (const handler of [...handlers]) handler(message, { ctrl_id: ctrlId });
}

function connect(overrides: Partial<Parameters<typeof connectControllerWithWait>[0]> = {}) {
  return connectControllerWithWait({
    instanceId: 'test-instance',
    config: {} as Parameters<typeof maaService.connectController>[1],
    deviceName: 'test-window',
    targetType: 'window',
    timeoutMs: 50,
    ...overrides,
  });
}

test('connectControllerWithWait: 回调早于 connectController 返回时不丢失', async () => {
  maaService.connectController = async () => {
    emit('Controller.Action.Succeeded', 1);
    return 1;
  };
  assert.equal(await connect(), true);
});

test('connectControllerWithWait: 回调在 connectController 返回后的任意微任务到达都不丢失', async () => {
  for (let turns = 0; turns < 12; turns++) {
    const ctrlId = 100 + turns;
    maaService.connectController = async () => {
      void (async () => {
        for (let i = 0; i < turns; i++) await Promise.resolve();
        emit('Controller.Action.Succeeded', ctrlId);
      })();
      return ctrlId;
    };
    assert.equal(await connect(), true, `延迟 ${turns} 个微任务`);
  }
});

test('connectControllerWithWait: 其他 ctrl_id 的成功不算数，没有结果时超时失败', async () => {
  maaService.connectController = async () => {
    emit('Controller.Action.Succeeded', 999);
    return 200;
  };
  assert.equal(await connect(), false);
});

test('connectControllerWithWait: 首次失败立即重试，不等待超时', async () => {
  let nextId = 300;
  const retries: number[] = [];
  maaService.connectController = async () => {
    const ctrlId = nextId++;
    setTimeout(
      () => emit(`Controller.Action.${ctrlId === 300 ? 'Failed' : 'Succeeded'}`, ctrlId),
      1,
    );
    return ctrlId;
  };
  const startedAt = Date.now();
  const connected = await connect({
    timeoutMs: 10_000,
    maxAttempts: 3,
    onBeforeRetry: async (attempt) => {
      retries.push(attempt);
    },
  });
  assert.equal(connected, true);
  assert.deepEqual(retries, [1]);
  assert.ok(Date.now() - startedAt < 5_000);
});
