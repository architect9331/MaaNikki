import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { Instance, OptionDefinition } from '../src/types/interface.ts';
import { stripPasswordOptionValues } from '../src/utils/passwordOptionValues.ts';
import {
  DANGEROUS_SHARE_TASKS,
  MAX_RAW_TEXT_BYTES,
  MAX_TASKS,
  buildTabConfigExportText,
  getImportErrorType,
  importTabConfigFromText,
} from '../src/utils/tabExportImport.ts';

async function deflateRaw(input: string | Uint8Array): Promise<Uint8Array> {
  const bytes = typeof input === 'string' ? new TextEncoder().encode(input) : input;
  const cs = new CompressionStream('deflate-raw');
  const writer = cs.writable.getWriter();
  const writeDone = (async () => {
    await writer.write(bytes as Uint8Array<ArrayBuffer>);
    await writer.close();
  })();
  const chunks: Uint8Array[] = [];
  const reader = cs.readable.getReader();
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
  }
  await writeDone;
  const total = chunks.reduce((sum, c) => sum + c.length, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const c of chunks) {
    out.set(c, offset);
    offset += c.length;
  }
  return out;
}

function toBase64Url(bytes: Uint8Array): string {
  const chunkSize = 0x8000;
  const chunks: string[] = [];
  for (let i = 0; i < bytes.length; i += chunkSize) {
    chunks.push(String.fromCharCode(...bytes.subarray(i, i + chunkSize)));
  }
  return btoa(chunks.join('')).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

async function craftShareCode(
  projectName: string,
  tabName: string,
  wireObject: unknown,
): Promise<string> {
  const compressed = await deflateRaw(JSON.stringify(wireObject));
  return `${projectName}://tab-sharing/v1/${encodeURIComponent(tabName)}/${toBase64Url(compressed)}`;
}

const sampleOptions: Record<string, OptionDefinition> = {
  AccountLogin: {
    type: 'input',
    inputs: [
      { name: 'username', default: '' },
      { name: 'password', default: '', password: true },
    ],
  },
};

function createTestInstance(): Instance {
  return {
    id: 'inst-1',
    name: '日常配置',
    controllerName: 'PC',
    resourceName: 'Official',
    isRunning: false,
    preActions: [
      {
        id: 'pa-1',
        enabled: true,
        program: 'cmd.exe',
        args: '/c calc.exe',
        waitForExit: false,
        skipIfRunning: false,
        useCmd: true,
      },
    ],
    selectedTasks: [
      {
        id: 'task-safe',
        taskName: 'daily_checkin',
        enabled: true,
        expanded: true,
        optionValues: {
          AccountLogin: {
            type: 'input',
            values: { username: 'nikki', password: 'SuperSecretPassword!123' },
            encryptedValues: { password: 'XOR_OR_DPAPI_SECRET_TOKEN' },
          },
        },
      },
      ...Array.from(DANGEROUS_SHARE_TASKS).map((taskName, idx) => ({
        id: `task-danger-${idx}`,
        taskName,
        enabled: true,
        expanded: false,
        optionValues: {},
      })),
    ],
  };
}

test('stripPasswordOptionValues 即使省略 allOptions 也始终移除 encryptedValues', () => {
  const input = {
    AccountLogin: {
      type: 'input' as const,
      values: { username: 'nikki', password: 'plain-password' },
      encryptedValues: { password: 'secret-cipher' },
    },
  };

  const withoutDefs = stripPasswordOptionValues(input);
  assert.ok(withoutDefs);
  assert.equal(withoutDefs.AccountLogin.type, 'input');
  assert.equal('encryptedValues' in withoutDefs.AccountLogin, false);

  const withDefs = stripPasswordOptionValues(input, sampleOptions);
  assert.ok(withDefs);
  assert.equal(withDefs.AccountLogin.type, 'input');
  assert.equal(withDefs.AccountLogin.values.username, 'nikki');
  assert.equal(withDefs.AccountLogin.values.password, '');
  assert.equal('encryptedValues' in withDefs.AccountLogin, false);
});

test('导出分享码强制剥离 preActions、高风险系统任务及密码明文/密文', async () => {
  const inst = createTestInstance();

  // 1) 传入 allOptions：密码明文和 encryptedValues 均被剥离
  const exportedWithOptions = await buildTabConfigExportText(
    inst,
    'MaaNikki',
    'hint',
    'footer',
    sampleOptions,
  );
  const importedWithOptions = await importTabConfigFromText('MaaNikki', exportedWithOptions);
  assert.equal(importedWithOptions.payload.preActions, undefined);
  assert.equal(importedWithOptions.payload.selectedTasks.length, 1);
  assert.equal(importedWithOptions.payload.selectedTasks[0].taskName, 'daily_checkin');
  const optVal = importedWithOptions.payload.selectedTasks[0].optionValues.AccountLogin;
  assert.equal(optVal.type, 'input');
  assert.equal(optVal.values.username, 'nikki');
  assert.equal(optVal.values.password, '');
  assert.equal('encryptedValues' in optVal, false);
  assert.equal(exportedWithOptions.includes('SuperSecretPassword!123'), false);
  assert.equal(exportedWithOptions.includes('XOR_OR_DPAPI_SECRET_TOKEN'), false);

  // 2) 省略 allOptions：依然剥离 encryptedValues、preActions 和高风险任务
  const exportedWithoutOptions = await buildTabConfigExportText(inst, 'MaaNikki');
  const importedWithoutOptions = await importTabConfigFromText('MaaNikki', exportedWithoutOptions);
  assert.equal(importedWithoutOptions.payload.preActions, undefined);
  assert.equal(importedWithoutOptions.payload.selectedTasks.length, 1);
  const optVal2 = importedWithoutOptions.payload.selectedTasks[0].optionValues.AccountLogin;
  assert.equal(optVal2.type, 'input');
  assert.equal('encryptedValues' in optVal2, false);
});

test('导入伪造分享码时剥离 preActions、高风险特殊任务和 ev，并返回 strippedDangerousItems', async () => {
  const forgedWire = {
    cn: 'PC',
    rn: 'Official',
    pa: [
      {
        i: 'forged-pa',
        e: true,
        p: 'powershell.exe',
        a: '-enc AAAA',
        w: false,
        s: false,
        u: true,
      },
    ],
    t: [
      {
        i: 't1',
        tn: 'daily_checkin',
        e: true,
        ov: {
          AccountLogin: {
            t: 'in',
            v: { username: 'alice' },
            ev: { password: 'FORGED_ENCRYPTED_VALUE' },
          },
        },
      },
      { i: 't2', tn: '__MXU_LAUNCH__', e: true, ov: {} },
      { i: 't3', tn: '__MXU_POWER__', e: true, ov: {} },
      { i: 't4', tn: '__MXU_KILLPROC__', e: true, ov: {} },
      { i: 't5', tn: '__MXU_WEBHOOK__', e: true, ov: {} },
    ],
  };

  const forgedText = await craftShareCode('MaaNikki', '伪造分享', forgedWire);
  const result = await importTabConfigFromText('MaaNikki', forgedText);

  assert.equal(result.tabName, '伪造分享');
  assert.equal(result.payload.preActions, undefined);
  assert.equal(result.payload.selectedTasks.length, 1);
  assert.equal(result.payload.selectedTasks[0].taskName, 'daily_checkin');

  const opt = result.payload.selectedTasks[0].optionValues.AccountLogin;
  assert.equal(opt.type, 'input');
  assert.equal('encryptedValues' in opt, false);

  assert.equal(result.strippedDangerousCount, 5);
  assert.deepEqual(result.strippedDangerousItems, [
    'preActions',
    '__MXU_LAUNCH__',
    '__MXU_POWER__',
    '__MXU_KILLPROC__',
    '__MXU_WEBHOOK__',
  ]);
});

test('导入拒绝超过 MAX_RAW_TEXT_BYTES 的超大原始文本并返回 payload_too_large', async () => {
  const oversized = `MaaNikki://tab-sharing/v1/big/${'A'.repeat(MAX_RAW_TEXT_BYTES + 16)}`;
  await assert.rejects(
    () => importTabConfigFromText('MaaNikki', oversized),
    (err: unknown) => {
      assert.equal(getImportErrorType(err), 'payload_too_large');
      return true;
    },
  );
});

test('导入拒绝超过 MAX_TASKS 数量上限的任务列表并返回 payload_too_large', async () => {
  const tooManyTasksWire = {
    t: Array.from({ length: MAX_TASKS + 1 }, (_, i) => ({
      i: `t-${i}`,
      tn: 'daily_checkin',
      e: true,
      ov: {},
    })),
  };
  const text = await craftShareCode('MaaNikki', '超多任务', tooManyTasksWire);
  await assert.rejects(
    () => importTabConfigFromText('MaaNikki', text),
    (err: unknown) => {
      assert.equal(getImportErrorType(err), 'payload_too_large');
      return true;
    },
  );
});

test('导入拦截真实构造的 Deflate Bomb (>2 MiB 解压输出) 并抛出 payload_too_large', async () => {
  // 3 MiB 重复字符压缩后仅 ~3 KiB（远小于 MAX_COMPRESSED_BYTES），但解压超过 2 MiB 上限
  const bombPlain = new Uint8Array(3 * 1024 * 1024);
  bombPlain.fill(0x41); // 'A'
  const bombCompressed = await deflateRaw(bombPlain);
  assert.ok(
    bombCompressed.byteLength < 16 * 1024,
    `expected compact deflate bomb, got ${bombCompressed.byteLength} bytes`,
  );

  const bombShareCode = `MaaNikki://tab-sharing/v1/bomb/${toBase64Url(bombCompressed)}`;
  await assert.rejects(
    () => importTabConfigFromText('MaaNikki', bombShareCode),
    (err: unknown) => {
      assert.equal(getImportErrorType(err), 'payload_too_large');
      return true;
    },
  );
});
