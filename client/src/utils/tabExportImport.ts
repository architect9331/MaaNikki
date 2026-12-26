import type { SavedTask } from '@/types/config';
import type { ActionConfig, Instance, OptionDefinition, OptionValue } from '@/types/interface';
import { stripPasswordOptionValues } from './passwordOptionValues.ts';
import { isTauri } from './paths.ts';
import { cacheTaskEnabledForController } from './taskControllerCache.ts';

const PROTOCOL_SEGMENT = 'tab-sharing';
const CURRENT_VERSION = 'v1';

/** 分享码中禁止导入/导出的高风险系统操作任务（防止社区分享码 RCE / 关机 / 杀进程 / SSRF） */
export const DANGEROUS_SHARE_TASKS = new Set<string>([
  '__MXU_LAUNCH__',
  '__MXU_POWER__',
  '__MXU_KILLPROC__',
  '__MXU_WEBHOOK__',
]);

/** 反 DoS / 防 Deflate Bomb 上限 */
export const MAX_RAW_TEXT_BYTES = 256 * 1024; // 256 KiB
export const MAX_COMPRESSED_BYTES = 128 * 1024; // 128 KiB
export const MAX_DECOMPRESSED_BYTES = 2 * 1024 * 1024; // 2 MiB
export const MAX_TASKS = 200;

export interface TabExportPayload {
  controllerName?: string;
  resourceName?: string;
  selectedTasks: SavedTask[];
  preActions?: ActionConfig[];
}

export interface TabImportResult {
  tabName: string;
  payload: TabExportPayload;
  strippedDangerousCount: number;
  strippedDangerousItems: string[];
}

export type ImportError =
  | 'invalid_format'
  | 'project_mismatch'
  | 'unsupported_version'
  | 'payload_too_large';

// ── v1 短 key 内部序列化结构 ─────────────────────────────────────────────────
// 仅在 wire 格式中使用，不对外暴露

type WireOptionValue =
  | { t: 's'; c: string } // select:   caseName
  | { t: 'cb'; c: string[] } // checkbox: caseNames
  | { t: 'sw'; v: boolean } // switch:   value
  | { t: 'in'; v: Record<string, string>; ev?: Record<string, string> } // input: values（导出永不携带 ev，导入永不还原 ev）
  | { t: 'hk'; v: Record<string, string> };

interface WireTask {
  i: string; // id
  tn: string; // taskName
  cn?: string; // customName
  e: boolean; // enabled
  ec?: Record<string, boolean>; // enabledByController
  ov: Record<string, WireOptionValue>; // optionValues
}

interface WireAction {
  i: string; // id
  cn?: string; // customName
  e: boolean; // enabled
  p: string; // program
  a: string; // args
  w: boolean; // waitForExit
  s: boolean; // skipIfRunning
  u: boolean; // useCmd
}

interface WirePayload {
  cn?: string; // controllerName
  rn?: string; // resourceName
  t: WireTask[]; // selectedTasks
  pa?: WireAction[]; // preActions（导出永不写入，导入强制剥离）
}

// ── 字段校验辅助函数 ─────────────────────────────────────────────────────────

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function validateStringRecord(value: unknown): Record<string, string> {
  if (!isPlainRecord(value)) throw createImportError('invalid_format');
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(value)) {
    if (typeof v !== 'string') throw createImportError('invalid_format');
    out[k] = v;
  }
  return out;
}

function validateBooleanRecord(value: unknown): Record<string, boolean> {
  if (!isPlainRecord(value)) throw createImportError('invalid_format');
  const out: Record<string, boolean> = {};
  for (const [k, v] of Object.entries(value)) {
    if (typeof v !== 'boolean') throw createImportError('invalid_format');
    out[k] = v;
  }
  return out;
}

// ── 序列化：业务结构 → 短 key wire 格式 ─────────────────────────────────────

function encodeOptionValue(v: OptionValue): WireOptionValue {
  switch (v.type) {
    case 'select':
      return { t: 's', c: v.caseName };
    case 'checkbox':
      return { t: 'cb', c: v.caseNames };
    case 'switch':
      return { t: 'sw', v: v.value };
    case 'input':
      // 分享码永不序列化 encryptedValues (ev)
      return { t: 'in', v: v.values };
    case 'hotkey':
      return { t: 'hk', v: v.values };
    default:
      throw new Error('invalid_format');
  }
}

function encodeTask(task: SavedTask): WireTask {
  const wire: WireTask = {
    i: task.id,
    tn: task.taskName,
    e: task.enabled,
    ov: Object.fromEntries(
      Object.entries(task.optionValues).map(([k, v]) => [k, encodeOptionValue(v)]),
    ),
  };
  if (task.customName !== undefined) wire.cn = task.customName;
  if (task.enabledByController !== undefined) wire.ec = task.enabledByController;
  return wire;
}

function encodePayload(payload: TabExportPayload): WirePayload {
  // 导出分享码时强制剔除高风险系统任务与 preActions
  const safeTasks = payload.selectedTasks.filter((t) => !DANGEROUS_SHARE_TASKS.has(t.taskName));
  const wire: WirePayload = {
    t: safeTasks.map(encodeTask),
  };
  if (payload.controllerName !== undefined) wire.cn = payload.controllerName;
  if (payload.resourceName !== undefined) wire.rn = payload.resourceName;
  return wire;
}

// ── 反序列化：短 key wire 格式 → 业务结构 ───────────────────────────────────

function decodeOptionValue(raw: unknown): OptionValue {
  if (!isPlainRecord(raw) || typeof raw.t !== 'string') {
    throw createImportError('invalid_format');
  }
  switch (raw.t) {
    case 's':
      if (typeof raw.c !== 'string') throw createImportError('invalid_format');
      return { type: 'select', caseName: raw.c };
    case 'cb':
      if (!Array.isArray(raw.c) || !raw.c.every((item) => typeof item === 'string')) {
        throw createImportError('invalid_format');
      }
      return { type: 'checkbox', caseNames: raw.c };
    case 'sw':
      if (typeof raw.v !== 'boolean') throw createImportError('invalid_format');
      return { type: 'switch', value: raw.v };
    case 'in':
      // 永不从分享码恢复 encryptedValues (w.ev)
      return {
        type: 'input',
        values: validateStringRecord(raw.v),
      };
    case 'hk':
      return { type: 'hotkey', values: validateStringRecord(raw.v) };
    default:
      throw createImportError('invalid_format');
  }
}

function decodeTask(raw: unknown): SavedTask {
  if (!isPlainRecord(raw)) throw createImportError('invalid_format');
  if (typeof raw.i !== 'string' || typeof raw.tn !== 'string' || typeof raw.e !== 'boolean') {
    throw createImportError('invalid_format');
  }
  if (raw.cn !== undefined && typeof raw.cn !== 'string') {
    throw createImportError('invalid_format');
  }
  if (!isPlainRecord(raw.ov)) {
    throw createImportError('invalid_format');
  }
  const optionValues: Record<string, OptionValue> = {};
  for (const [k, v] of Object.entries(raw.ov)) {
    optionValues[k] = decodeOptionValue(v);
  }
  return {
    id: raw.i,
    taskName: raw.tn,
    customName: raw.cn,
    enabled: raw.e,
    enabledByController: raw.ec !== undefined ? validateBooleanRecord(raw.ec) : undefined,
    optionValues,
  };
}

interface DecodedPayloadResult {
  payload: TabExportPayload;
  strippedDangerousItems: string[];
}

function decodePayload(wire: unknown): DecodedPayloadResult {
  if (!isPlainRecord(wire) || !Array.isArray(wire.t)) {
    throw createImportError('invalid_format');
  }
  if (wire.cn !== undefined && typeof wire.cn !== 'string') {
    throw createImportError('invalid_format');
  }
  if (wire.rn !== undefined && typeof wire.rn !== 'string') {
    throw createImportError('invalid_format');
  }
  if (wire.t.length > MAX_TASKS) {
    throw createImportError('payload_too_large');
  }

  const strippedDangerousItems: string[] = [];

  if (Array.isArray(wire.pa) && wire.pa.length > 0) {
    for (let i = 0; i < wire.pa.length; i++) {
      strippedDangerousItems.push('preActions');
    }
  } else if (wire.pa !== undefined && !Array.isArray(wire.pa)) {
    throw createImportError('invalid_format');
  }

  const selectedTasks: SavedTask[] = [];
  for (const rawTask of wire.t) {
    if (isPlainRecord(rawTask) && typeof rawTask.tn === 'string' && DANGEROUS_SHARE_TASKS.has(rawTask.tn)) {
      strippedDangerousItems.push(rawTask.tn);
      continue;
    }
    selectedTasks.push(decodeTask(rawTask));
  }

  return {
    payload: {
      controllerName: wire.cn,
      resourceName: wire.rn,
      selectedTasks,
      // 分享码永不恢复 preActions
      preActions: undefined,
    },
    strippedDangerousItems,
  };
}

// ── deflate helpers ──────────────────────────────────────────────────────────

async function compress(str: string): Promise<Uint8Array> {
  const encoded = new TextEncoder().encode(str);
  const cs = new CompressionStream('deflate-raw');
  const writer = cs.writable.getWriter();
  const writeDone = (async () => {
    try {
      await writer.write(encoded);
      await writer.close();
    } catch {
      // ignore stream abort
    }
  })();
  const chunks: Uint8Array[] = [];
  const reader = cs.readable.getReader();
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  await writeDone;
  const total = chunks.reduce((sum, c) => sum + c.length, 0);
  const result = new Uint8Array(total);
  let offset = 0;
  for (const c of chunks) {
    result.set(c, offset);
    offset += c.length;
  }
  return result;
}

async function decompress(bytes: Uint8Array): Promise<string> {
  if (bytes.byteLength > MAX_COMPRESSED_BYTES) {
    throw createImportError('payload_too_large');
  }
  const ds = new DecompressionStream('deflate-raw');
  const writer = ds.writable.getWriter();
  const writeDone = (async () => {
    try {
      await writer.write(bytes as Uint8Array<ArrayBuffer>);
      await writer.close();
    } catch {
      // Reader 提前 cancel（例如命中 Deflate Bomb 限制）或流损坏时吞掉写入侧拒绝，避免未捕获异常
    }
  })();

  const chunks: Uint8Array[] = [];
  let total = 0;
  const reader = ds.readable.getReader();
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_DECOMPRESSED_BYTES) {
        await reader.cancel().catch(() => {});
        await writeDone;
        throw createImportError('payload_too_large');
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  await writeDone;

  const result = new Uint8Array(total);
  let offset = 0;
  for (const c of chunks) {
    result.set(c, offset);
    offset += c.length;
  }
  return new TextDecoder().decode(result);
}

function toBase64Url(bytes: Uint8Array): string {
  const chunkSize = 0x8000;
  const chunks: string[] = [];
  for (let i = 0; i < bytes.length; i += chunkSize) {
    chunks.push(String.fromCharCode(...bytes.subarray(i, i + chunkSize)));
  }
  return btoa(chunks.join('')).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function fromBase64Url(str: string): Uint8Array {
  const padded = str.replace(/-/g, '+').replace(/_/g, '/');
  const padding = (4 - (padded.length % 4)) % 4;
  const base64 = padded + '='.repeat(padding);
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

// ── 公开 API ──────────────────────────────────────────────────────────────────

/**
 * 将当前 Tab 的配置序列化并写入剪贴板。
 * 格式（三行）：
 *   {hint}          ← 开头说明（调用方传入，本地化）
 *   {projectName}://tab-sharing/v1/{tabName}/{base64url(deflate(JSON))}
 *   {footer}        ← 结尾签名（调用方传入，本地化）
 */
export async function buildTabConfigExportText(
  instance: Instance,
  projectName: string,
  hint?: string,
  footer?: string,
  allOptions?: Record<string, OptionDefinition>,
): Promise<string> {
  const payload: TabExportPayload = {
    controllerName: instance.controllerName,
    resourceName: instance.resourceName,
    selectedTasks: instance.selectedTasks
      .filter((t) => !DANGEROUS_SHARE_TASKS.has(t.taskName))
      .map((t) => ({
        id: t.id,
        taskName: t.taskName,
        customName: t.customName,
        enabled: t.enabled,
        enabledByController: cacheTaskEnabledForController(
          t.enabledByController,
          instance.controllerName,
          t.enabled,
        ),
        // 导出分享码时绝不携带任何密码明文或 encryptedValues
        optionValues: stripPasswordOptionValues(t.optionValues, allOptions) ?? {},
      })),
    // 导出分享码时剥离可执行的前置程序
    preActions: undefined,
  };

  const wire = encodePayload(payload);
  const jsonStr = JSON.stringify(wire);
  const compressed = await compress(jsonStr);
  const base64 = toBase64Url(compressed);
  const tabNameEncoded = encodeURIComponent(instance.name);

  const dataLine = `${projectName}://${PROTOCOL_SEGMENT}/${CURRENT_VERSION}/${tabNameEncoded}/${base64}`;
  const hintLine = hint ?? `[MXU] ${projectName} · ${instance.name}`;
  return footer ? `${hintLine}\n${dataLine}\n${footer}` : `${hintLine}\n${dataLine}`;
}

export async function exportTabConfig(
  instance: Instance,
  projectName: string,
  hint?: string,
  footer?: string,
  allOptions?: Record<string, OptionDefinition>,
): Promise<void> {
  const lines = await buildTabConfigExportText(instance, projectName, hint, footer, allOptions);
  await navigator.clipboard.writeText(lines);
}

function sanitizeFileName(name: string): string {
  return (
    name
      .replace(/[<>:"/\\|?*\x00-\x1f]/g, '_')
      .replace(/\s+/g, ' ')
      .trim() || 'config'
  );
}

function downloadTextFile(fileName: string, content: string): void {
  const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = fileName;
  link.click();
  URL.revokeObjectURL(url);
}

export async function exportTabConfigToFile(
  instance: Instance,
  projectName: string,
  hint: string,
  footer: string,
  allOptions?: Record<string, OptionDefinition>,
): Promise<boolean> {
  const content = await buildTabConfigExportText(instance, projectName, hint, footer, allOptions);
  const fileName = `${sanitizeFileName(projectName)}-${sanitizeFileName(instance.name)}.txt`;

  if (isTauri()) {
    const { save } = await import('@tauri-apps/plugin-dialog');
    const selected = await save({
      defaultPath: fileName,
      filters: [{ name: 'Text', extensions: ['txt'] }],
    });
    if (!selected) return false;

    const { writeTextFile } = await import('@tauri-apps/plugin-fs');
    await writeTextFile(selected, content);
    return true;
  }

  downloadTextFile(fileName, content);
  return true;
}

/**
 * 从剪贴板或文本解析 Tab 配置导入数据。
 * 返回解析后的 tabName + payload 及已剥离的高风险项信息，或抛出带有 ImportError 类型的错误。
 */
export async function importTabConfigFromText(
  projectName: string,
  rawText: string,
): Promise<TabImportResult> {
  if (new TextEncoder().encode(rawText).byteLength > MAX_RAW_TEXT_BYTES) {
    throw createImportError('payload_too_large');
  }

  const raw = rawText.trim();

  const escapedSegment = PROTOCOL_SEGMENT.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const dataLineRegex = new RegExp(`(.+://${escapedSegment}/.+)`, 'm');
  const dataLineMatch = raw.match(dataLineRegex);
  const text = dataLineMatch ? dataLineMatch[1].trim() : raw;

  const protocolPrefix = `${projectName}://${PROTOCOL_SEGMENT}/`;
  if (!text.startsWith(protocolPrefix)) {
    const mismatchRegex = new RegExp(`^.+://${escapedSegment}/`);
    if (mismatchRegex.test(text)) {
      throw createImportError('project_mismatch');
    }
    throw createImportError('invalid_format');
  }

  const rest = text.slice(protocolPrefix.length);
  // rest = "v1/{tabName}/{base64url}"
  const parts = rest.split('/');
  if (parts.length < 3) {
    throw createImportError('invalid_format');
  }

  const version = parts[0];
  if (version !== CURRENT_VERSION) {
    throw createImportError('unsupported_version');
  }

  let tabName: string;
  try {
    tabName = decodeURIComponent(parts[1]);
  } catch {
    throw createImportError('invalid_format');
  }
  const base64Data = parts.slice(2).join('/');

  let decoded: DecodedPayloadResult;
  try {
    const compressed = fromBase64Url(base64Data);
    const jsonStr = await decompress(compressed);
    const wire: unknown = JSON.parse(jsonStr);
    decoded = decodePayload(wire);
  } catch (err) {
    if (getImportErrorType(err)) {
      throw err;
    }
    throw createImportError('invalid_format');
  }

  if (!decoded.payload || !Array.isArray(decoded.payload.selectedTasks)) {
    throw createImportError('invalid_format');
  }

  return {
    tabName,
    payload: decoded.payload,
    strippedDangerousCount: decoded.strippedDangerousItems.length,
    strippedDangerousItems: decoded.strippedDangerousItems,
  };
}

export async function importTabConfigFromClipboard(projectName: string): Promise<TabImportResult> {
  const rawText = await navigator.clipboard.readText();
  return importTabConfigFromText(projectName, rawText);
}

function readTextFileFromBrowser(): Promise<string | null> {
  return new Promise((resolve, reject) => {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.txt,text/plain';
    input.onchange = () => {
      const file = input.files?.[0];
      if (!file) {
        resolve(null);
        return;
      }
      if (file.size > MAX_RAW_TEXT_BYTES) {
        reject(createImportError('payload_too_large'));
        return;
      }
      file.text().then(resolve, reject);
    };
    input.click();
  });
}

export async function importTabConfigFromFile(
  projectName: string,
): Promise<TabImportResult | null> {
  let content: string | null = null;

  if (isTauri()) {
    const { open } = await import('@tauri-apps/plugin-dialog');
    const selected = await open({
      multiple: false,
      filters: [{ name: 'Text', extensions: ['txt'] }],
    });
    if (!selected || Array.isArray(selected)) return null;

    const { readTextFile, stat } = await import('@tauri-apps/plugin-fs');
    try {
      const info = await stat(selected);
      if (info.size > MAX_RAW_TEXT_BYTES) {
        throw createImportError('payload_too_large');
      }
    } catch (err) {
      if (getImportErrorType(err)) throw err;
      // stat 失败时回退到读文本后的字节长度校验
    }
    content = await readTextFile(selected);
  } else {
    content = await readTextFileFromBrowser();
  }

  if (content === null) return null;
  if (new TextEncoder().encode(content).byteLength > MAX_RAW_TEXT_BYTES) {
    throw createImportError('payload_too_large');
  }
  return importTabConfigFromText(projectName, content);
}

function createImportError(type: ImportError): Error {
  const err = new Error(type);
  (err as Error & { importErrorType: ImportError }).importErrorType = type;
  return err;
}

export function getImportErrorType(err: unknown): ImportError | undefined {
  if (err instanceof Error && 'importErrorType' in err) {
    return (err as Error & { importErrorType: ImportError }).importErrorType;
  }
  return undefined;
}

export function exportWithToast(
  instance: Instance,
  projectName: string,
  hint: string,
  footer: string,
  messages: { success: string; failed: string },
  allOptions?: Record<string, OptionDefinition>,
): void {
  exportTabConfig(instance, projectName, hint, footer, allOptions).then(
    () => {
      void import('sonner').then(({ toast }) => toast.success(messages.success));
    },
    () => {
      void import('sonner').then(({ toast }) => toast.error(messages.failed));
    },
  );
}

export function exportFileWithToast(
  instance: Instance,
  projectName: string,
  hint: string,
  footer: string,
  messages: { success: string; failed: string },
  allOptions?: Record<string, OptionDefinition>,
): void {
  exportTabConfigToFile(instance, projectName, hint, footer, allOptions).then(
    (saved) => {
      if (saved) {
        void import('sonner').then(({ toast }) => toast.success(messages.success));
      }
    },
    () => {
      void import('sonner').then(({ toast }) => toast.error(messages.failed));
    },
  );
}
