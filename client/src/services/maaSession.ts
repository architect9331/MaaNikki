// 统一 MAA 会话生命周期原语：
// 收敛日常任务（taskRunnerService）、衣柜读取（wardrobeService）、钓鱼（fishingService）、
// 路线录制/试跑（routeStudioService）与辅助功能（explorationService）共用的
// 初始化、窗口/设备连接、资源加载、Agent 环境变量构建与任务提交逻辑。

import { getInterfaceLangKey } from '@/i18n';
import {
  startGlobalCallbackListener,
  waitForCtrlResult,
  waitForResResult,
} from '@/components/connection/callbackCache';
import { useConfigStore } from '@/stores/configStore';
import { useRuntimeStore } from '@/stores/runtimeStore';
import {
  normalizeAgentConfigs,
  type ControllerItem,
  type ProjectInterface,
  type ResourceItem,
} from '@/types/interface';
import type { ControllerConfig, ControllerTelemetryInfo, TaskConfig, Win32Window } from '@/types/maa';
import {
  buildDesktopWindowControllerConfig,
  findGameWindowController,
  getDesktopWindowFilters,
} from '@/utils/controller';
import { loggers } from '@/utils/logger';
import { buildPiEnvVars } from '@/utils/piEnv';
import { computeResourcePaths } from '@/utils/resourcePath';
import { maaService } from './maaService';

const log = loggers.maa;

export interface DesktopWindowSessionContext {
  projectInterface: ProjectInterface;
  controller: ControllerItem;
  resource: ResourceItem;
  basePath: string;
}

/**
 * 校验并获取桌面游戏窗口会话所需的项目接口、游戏窗口控制器和默认资源。
 */
export function resolveDesktopWindowSessionContext(
  missingErrorMessage = '请先加载项目资源。',
): DesktopWindowSessionContext {
  const { projectInterface, basePath } = useConfigStore.getState();
  const controller = findGameWindowController(projectInterface?.controller);
  const resource = projectInterface?.resource[0];
  if (!projectInterface || !controller || !resource) {
    throw new Error(missingErrorMessage);
  }
  return {
    projectInterface,
    controller,
    resource,
    basePath,
  };
}

/**
 * 确保 MaaFramework 已初始化。
 * verifyVersion=true 时额外探测 getVersion() 以应对前端状态与后端不同步的场景。
 */
export async function ensureMaaInitialized(verifyVersion = false): Promise<void> {
  if (verifyVersion) {
    try {
      await maaService.getVersion();
      return;
    } catch {
      await maaService.init();
      return;
    }
  }

  if (!useRuntimeStore.getState().maaInitialized) {
    await maaService.init();
  }
}

export interface ConnectControllerOptions {
  instanceId: string;
  config: ControllerConfig;
  deviceName: string;
  targetType: 'device' | 'window';
  /** 连接超时毫秒数，默认 30000 */
  timeoutMs?: number;
  /** 失败重试次数（默认 1，即不重试） */
  maxAttempts?: number;
  /** 重试前钩子（可做取消检查、日志与延迟） */
  onBeforeRetry?: (attempt: number) => Promise<void>;
  /** 成功连接后是否同步更新 runtimeStore 的 instanceConnectionStatus（默认 false） */
  syncConnectionStatus?: boolean;
  /** 额外错误日志前缀 */
  logPrefix?: string;
}

/**
 * 统一控制器连接并等待回调完成。
 *
 * 连接结果只以 maa-callback 为准，由常驻的全局监听器接收并缓存：回调可能早于
 * connectController 返回，也可能晚于它，两种情况都能收到（提前到达的结果缓存 30 秒）。
 * 不要用 state-changed 的 connected 判定成功：它只表示连接命令已正常返回，
 * 此时连接可能尚未完成，也可能已经失败。
 */
export async function connectControllerWithWait(
  options: ConnectControllerOptions,
): Promise<boolean> {
  const {
    instanceId,
    config,
    deviceName,
    targetType,
    timeoutMs = 30000,
    maxAttempts = 1,
    onBeforeRetry,
    syncConnectionStatus = false,
    logPrefix,
  } = options;

  await startGlobalCallbackListener();

  let connected = false;
  for (let attempt = 0; attempt < maxAttempts && !connected; attempt++) {
    if (attempt > 0) {
      await onBeforeRetry?.(attempt);
    }

    const ctrlId = await maaService.connectController(instanceId, config);
    useRuntimeStore.getState().registerCtrlIdName(instanceId, ctrlId, deviceName, targetType);
    connected = (await waitForCtrlResult(ctrlId, timeoutMs)) === 'succeeded';
    if (!connected) {
      log.warn(`${logPrefix ? `${logPrefix}: ` : ''}连接未成功, ctrl_id: ${ctrlId}`);
    }
  }

  if (connected && syncConnectionStatus) {
    useRuntimeStore.getState().setInstanceConnectionStatus(instanceId, 'Connected');
  }

  return connected;
}

export interface LoadResourceSessionOptions {
  instanceId: string;
  resource: ResourceItem;
  controller?: ControllerItem;
  basePath?: string;
  /** 可选：用于注册日志展示名（若提供则自动 registerResBatch + registerResIdName） */
  resourceDisplayName?: string;
  /** 可选：已加载的资源路径序列化键，与本次一致时直接跳过重复加载 */
  cachedResourceKey?: string;
  /** 等待单个资源加载超时毫秒数，默认 60000 */
  timeoutMs?: number;
  /** 是否同步写入 runtimeStore.instanceResourceLoaded（默认 false） */
  syncResourceLoaded?: boolean;
}

export interface LoadResourceSessionResult {
  loaded: boolean;
  resourceKey: string;
  skipped: boolean;
}

/**
 * 统一计算资源路径、调用 maaService.loadResource 并等待所有资源加载完成。
 */
export async function loadResourceSession(
  options: LoadResourceSessionOptions,
): Promise<LoadResourceSessionResult> {
  const {
    instanceId,
    resource,
    controller,
    basePath = useConfigStore.getState().basePath,
    resourceDisplayName,
    cachedResourceKey,
    timeoutMs = 60000,
    syncResourceLoaded = false,
  } = options;

  const paths = computeResourcePaths(resource, controller, basePath);
  const resourceKey = JSON.stringify(paths);

  if (cachedResourceKey && cachedResourceKey === resourceKey) {
    return { loaded: true, resourceKey, skipped: true };
  }

  const resIds = await maaService.loadResource(instanceId, paths);
  if (resourceDisplayName) {
    const runtime = useRuntimeStore.getState();
    runtime.registerResBatch(resIds, instanceId);
    resIds.forEach((resId) => {
      runtime.registerResIdName(resId, resourceDisplayName, instanceId);
    });
  }

  const results = await Promise.all(resIds.map((resId) => waitForResResult(resId, timeoutMs)));
  const loaded = resIds.length > 0 && results.every((result) => result === 'succeeded');

  if (loaded && syncResourceLoaded) {
    useRuntimeStore.getState().setInstanceResourceLoaded(instanceId, true);
  }

  return { loaded, resourceKey, skipped: false };
}

export interface BuildSessionEnvOptions {
  projectInterface: ProjectInterface;
  controllerName?: string;
  resourceName?: string;
  includeTelemetryFlags?: boolean;
}

/**
 * 统一构造 PI v2.5.0 Agent 子进程环境变量。
 */
export function buildSessionPiEnvVars(
  options: BuildSessionEnvOptions,
): Record<string, string> {
  const configState = useConfigStore.getState();
  const runtimeState = useRuntimeStore.getState();
  const langKey = getInterfaceLangKey(configState.language);

  return buildPiEnvVars({
    projectInterface: options.projectInterface,
    controllerName: options.controllerName,
    resourceName: options.resourceName,
    language: configState.language,
    maaVersion: runtimeState.maaVersion,
    translations: configState.interfaceTranslations[langKey],
    ...(options.includeTelemetryFlags && {
      helpImproveBlessingStats: configState.helpImproveBlessingStats,
      helpImproveTaskStats: configState.helpImproveTaskStats,
    }),
  });
}

export interface PrepareDesktopWindowSessionOptions {
  instanceId: string;
  context: DesktopWindowSessionContext;
  /** 静默搜索窗口（不输出频繁日志，适用于定时轮询场景） */
  silentWindowSearch?: boolean;
  /** 实例是否已创建（若为 true 则跳过 createInstance） */
  instanceAlreadyCreated?: boolean;
  /** 已加载的资源缓存键，匹配时跳过重复 loadResource */
  cachedResourceKey?: string;
  /** 创建实例成功的回调，便于调用方在 finally 中准确决定是否 destroyInstance */
  onInstanceCreated?: () => void;
  /** 发现窗口之后的钩子（例如在真正启动前做状态切换和锁屏检测） */
  onWindowFound?: (window: Win32Window) => Promise<void> | void;
  /** 任意步骤间的取消/抢占检查钩子 */
  checkCancelled?: () => void;
  /** 未找到游戏窗口时是否返回 null 而非抛错（默认 false -> 抛错 '请先打开游戏。'） */
  returnNullWhenWindowMissing?: boolean;
  /** 各类错误提示文案自定义 */
  errors?: {
    windowMissing?: string;
    invalidControllerConfig?: string;
    connectFailed?: string;
    resourceFailed?: string;
  };
}

export interface PreparedDesktopWindowSession {
  window: Win32Window;
  resourceKey: string;
}

/**
 * 一站式准备桌面游戏窗口 MAA 会话：
 * 初始化 MAA -> 发现游戏窗口 -> 启动全局回调监听 -> 创建实例 -> 连接窗口 -> 加载资源。
 */
export async function prepareDesktopWindowSession(
  options: PrepareDesktopWindowSessionOptions,
): Promise<PreparedDesktopWindowSession | null> {
  const {
    instanceId,
    context,
    silentWindowSearch = false,
    instanceAlreadyCreated = false,
    cachedResourceKey,
    onInstanceCreated,
    onWindowFound,
    checkCancelled,
    returnNullWhenWindowMissing = false,
    errors,
  } = options;

  await ensureMaaInitialized();
  checkCancelled?.();

  const { classRegex, titleRegex } = getDesktopWindowFilters(context.controller);
  const windows = await maaService.findWin32Windows(classRegex, titleRegex, silentWindowSearch);
  checkCancelled?.();

  const targetWindow = windows[0];
  if (!targetWindow) {
    if (returnNullWhenWindowMissing) return null;
    throw new Error(errors?.windowMissing ?? '请先打开游戏。');
  }

  await onWindowFound?.(targetWindow);
  checkCancelled?.();

  await startGlobalCallbackListener();
  checkCancelled?.();

  if (!instanceAlreadyCreated) {
    await maaService.createInstance(instanceId);
    onInstanceCreated?.();
  }
  checkCancelled?.();

  const controllerConfig = buildDesktopWindowControllerConfig(
    context.controller,
    targetWindow.handle,
  );
  if (!controllerConfig) {
    throw new Error(errors?.invalidControllerConfig ?? '游戏窗口控制器配置无效。');
  }

  const connected = await connectControllerWithWait({
    instanceId,
    config: controllerConfig,
    deviceName: targetWindow.window_name || targetWindow.class_name,
    targetType: 'window',
  });
  if (!connected) {
    throw new Error(errors?.connectFailed ?? '连接游戏窗口失败。');
  }
  checkCancelled?.();

  const resourceResult = await loadResourceSession({
    instanceId,
    resource: context.resource,
    controller: context.controller,
    basePath: context.basePath,
    cachedResourceKey,
  });
  if (!resourceResult.loaded) {
    throw new Error(errors?.resourceFailed ?? '资源加载失败。');
  }
  checkCancelled?.();

  return {
    window: targetWindow,
    resourceKey: resourceResult.resourceKey,
  };
}

export interface StartSessionTasksOptions {
  instanceId: string;
  projectInterface: ProjectInterface;
  tasks: TaskConfig[];
  /** 每个任务对应的日志展示名称（按索引与 tasks 对齐，用于注册 entry 与 taskId 映射） */
  taskDisplayNames: string[];
  controllerName?: string;
  controllerType?: string;
  resourceName?: string;
  basePath?: string;
  includeTelemetryFlags?: boolean;
  logRedactSecrets?: string[];
  /** 在提交前执行（例如标记 submitted = true） */
  onBeforeSubmit?: () => void;
}

/**
 * 统一提交任务到 MAA Tasker（自动准备 Agent 配置、构建 PI 环境变量、启动回调监听并注册 taskId 映射）。
 */
export async function startSessionTasks(
  options: StartSessionTasksOptions,
): Promise<number[]> {
  const {
    instanceId,
    projectInterface,
    tasks,
    taskDisplayNames,
    controllerName,
    controllerType,
    resourceName,
    basePath = useConfigStore.getState().basePath,
    includeTelemetryFlags = false,
    logRedactSecrets,
    onBeforeSubmit,
  } = options;

  const runtime = useRuntimeStore.getState();
  tasks.forEach((task, index) => {
    const label = taskDisplayNames[index];
    if (label) {
      runtime.registerEntryTaskName(task.entry, label);
    }
  });

  const agentConfigs = normalizeAgentConfigs(projectInterface.agent);
  const piEnvs = agentConfigs?.length
    ? buildSessionPiEnvVars({
        projectInterface,
        controllerName,
        resourceName,
        includeTelemetryFlags,
      })
    : undefined;

  await startGlobalCallbackListener();
  onBeforeSubmit?.();

  const controllerInfo: ControllerTelemetryInfo | undefined =
    controllerName || controllerType
      ? { name: controllerName, type: controllerType }
      : undefined;

  const taskIds = await maaService.startTasks(
    instanceId,
    tasks,
    agentConfigs,
    basePath,
    useConfigStore.getState().tcpCompatMode,
    piEnvs,
    controllerInfo,
    logRedactSecrets,
  );

  taskIds.forEach((maaTaskId, index) => {
    const label = taskDisplayNames[index];
    if (label) {
      runtime.registerTaskIdName(maaTaskId, label, instanceId);
    }
  });

  return taskIds;
}
