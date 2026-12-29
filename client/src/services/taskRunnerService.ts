// 任务运行编排服务（与 UI 解耦）
// 统一承载手动启动、定时触发、快捷键触发、托盘触发与任务卡片单步运行的
// 设备发现/连接、前置动作、资源加载、Tasker 提交、停止控制与全局事件监听。

import { addDailyGraphics } from '@/utils/dailyGraphics';
import { create } from 'zustand';
import i18n, { getInterfaceLangKey } from '@/i18n';
import { useConfigStore } from '@/stores/configStore';
import { isControllerAllowed, isResourceAllowed, isTaskCompatible } from '@/stores/helpers';
import { useLogStore } from '@/stores/logStore';
import { useRuntimeStore } from '@/stores/runtimeStore';
import type {
  ControllerItem,
  Instance,
  PretaskItem,
  SavedDeviceInfo,
  TaskItem,
} from '@/types/interface';
import { normalizeAgentConfigs } from '@/types/interface';
import type { ControllerConfig, GamescopeInstance, TaskConfig } from '@/types/maa';
import {
  buildPretaskArgs,
  buildPretaskDef,
  getPretaskItem,
  isPretaskName,
  resolveCompatTaskDef,
} from '@/types/pretasks';
import { getMxuSpecialTask } from '@/types/specialTasks';
import {
  formatCheckboxCountViolation,
  validateInstanceCheckboxCounts,
} from '@/utils/checkboxOptionValidation';
import {
  buildDesktopWindowControllerConfig,
  buildLinuxControllerConfig,
  findMatchingAdbDevice,
  getDesktopWindowFilters,
  getLinuxDeviceName,
  getLinuxDiscoveryNeeds,
  isDesktopWindowControllerType,
} from '@/utils/controller';
import { isTaskAvailable } from '@/utils/developerTasks';
import { loggers, generateTaskPipelineOverride, requiresUnlockedWorkstation } from '@/utils';
import { collectPasswordPlaintextsFromRunnableTasks } from '@/utils/passwordOptionValues';
import { getConfigDir, isTauri, joinPath } from '@/utils/paths';
import { resolveStartTaskTarget } from '@/utils/startTaskTarget';
import { filterTasksForRun } from '@/utils/taskRunFilter';
import { resolveI18nText } from './contentResolver';
import { reserveDailyWindow } from './explorationService';
import { fishingBusy } from './fishingService';
import { maaService, TaskStartRejectedError } from './maaService';
import {
  connectControllerWithWait,
  ensureMaaInitialized,
  loadResourceSession,
  startSessionTasks,
} from './maaSession';
import { scheduleService } from './scheduleService';
import {
  taskStartService,
  type AutoConnectPhase,
  type TaskStartOptions,
} from './taskStartService';
import { stopInstanceTasks } from './taskStopService';
import { buildTaskOptionSummary } from './telemetryService';
import { autostartQuitController } from '@/utils/autostartQuit';
import { isUpdateInstalledPendingRestart } from './updateService';
import { wardrobeBusy } from './wardrobeService';

const log = loggers.task;
const PRE_ACTION_CANCELLED_ERROR = 'MXU_PRE_ACTION_CANCELLED';

export interface TaskRunnerUiState {
  isStarting: boolean;
  isStopping: boolean;
  autoConnectPhase: AutoConnectPhase;
  startError: { instanceId: string; message: string } | null;
  preActionControlledInstanceId: string | null;
}

export const useTaskRunnerStore = create<TaskRunnerUiState>(() => ({
  isStarting: false,
  isStopping: false,
  autoConnectPhase: 'idle',
  startError: null,
  preActionControlledInstanceId: null,
}));

// 跨所有启动入口共享的启动/停止并发锁与前置动作取消状态
let activeStartInFlight = false;
let launchFeedbackInFlight = false;
let hotkeyStarting = false;
let preActionControlledInstanceId: string | null = null;
let preActionStopRequested = false;
let lastStartCancelled = false;

export function clearTaskStartError(): void {
  useTaskRunnerStore.setState({ startError: null });
}

export function getPreActionControlledInstanceId(): string | null {
  return preActionControlledInstanceId;
}

export function isTaskStartInFlight(): boolean {
  return activeStartInFlight || launchFeedbackInFlight;
}

async function beginPreActionControl(targetInstanceId: string): Promise<void> {
  await maaService.setPreActionStop(targetInstanceId, false);
  preActionControlledInstanceId = targetInstanceId;
  preActionStopRequested = false;
  useTaskRunnerStore.setState({ preActionControlledInstanceId: targetInstanceId });
}

async function endPreActionControl(targetInstanceId: string): Promise<void> {
  if (preActionControlledInstanceId === targetInstanceId) {
    preActionControlledInstanceId = null;
    preActionStopRequested = false;
    useTaskRunnerStore.setState((state) =>
      state.preActionControlledInstanceId === targetInstanceId
        ? { preActionControlledInstanceId: null }
        : state,
    );
  }
  try {
    await maaService.setPreActionStop(targetInstanceId, false);
  } catch (err) {
    log.warn('清理前置程序停止标记失败:', err);
  }
}

function throwIfPreActionStopped(targetInstanceId: string): void {
  if (preActionControlledInstanceId === targetInstanceId && preActionStopRequested) {
    throw new Error(PRE_ACTION_CANCELLED_ERROR);
  }
}

async function waitWithStopCheck(totalMs: number, targetInstanceId: string): Promise<void> {
  const intervalMs = 100;
  let elapsed = 0;
  while (elapsed < totalMs) {
    throwIfPreActionStopped(targetInstanceId);
    const sleepMs = Math.min(intervalMs, totalMs - elapsed);
    await new Promise((resolve) => setTimeout(resolve, sleepMs));
    elapsed += sleepMs;
  }
  throwIfPreActionStopped(targetInstanceId);
}

/**
 * 发现 Linux 控制器所需的全部设备并构建运行时配置。
 * savedDevice 存在时按保存值精确匹配，否则自动选择第一个。
 */
async function discoverLinuxControllerConfig(
  controller: ControllerItem,
  savedDevice: SavedDeviceInfo | undefined,
  labels: { portal: string; linux: string },
): Promise<{ config: ControllerConfig; deviceName: string } | null> {
  const needs = getLinuxDiscoveryNeeds(controller);

  let wlrPath: string | undefined;
  let gamescopeInstance: GamescopeInstance | undefined;

  if (needs.needWlrSocket) {
    const sockets = await maaService.findWlrootsSockets();
    const matched = savedDevice?.wlrSocketPath
      ? sockets.find((s) => s === savedDevice.wlrSocketPath)
      : sockets[0];
    if (!matched) {
      log.warn(
        `未找到 WlRoots socket${savedDevice?.wlrSocketPath ? ` (${savedDevice.wlrSocketPath})` : ''}`,
      );
      return null;
    }
    wlrPath = matched;
  }
  if (needs.needGamescopeNode || needs.needEisSocket) {
    const instances = await maaService.findGamescopeInstances();
    const eligible = instances.filter((inst) => {
      if (needs.needGamescopeNode && inst.pipewire_node_id === 0) return false;
      if (needs.needEisSocket && !inst.eis_socket_path) return false;
      return true;
    });
    const matched =
      savedDevice?.gamescopeDisplayNo !== undefined
        ? eligible.find((i) => i.display_no === savedDevice.gamescopeDisplayNo)
        : eligible[0];
    if (!matched) {
      log.warn(
        `未找到 gamescope 实例${savedDevice?.gamescopeDisplayNo !== undefined ? ` (gamescope-${savedDevice.gamescopeDisplayNo})` : ''}`,
      );
      return null;
    }
    gamescopeInstance = matched;
  }

  const config = buildLinuxControllerConfig(controller, {
    wlrSocketPath: wlrPath,
    pwNodeId: gamescopeInstance?.pipewire_node_id,
    eisSocketPath: gamescopeInstance?.eis_socket_path || undefined,
    uinputScreenWidth: savedDevice?.uinputScreenWidth,
    uinputScreenHeight: savedDevice?.uinputScreenHeight,
  });

  const deviceName = getLinuxDeviceName(
    controller,
    {
      wlrSocketPath: wlrPath,
      gamescopeDisplayNo: gamescopeInstance?.display_no,
    },
    labels,
  );

  return { config, deviceName };
}

async function resolveControllerConfigForStart(params: {
  targetInstance: Instance;
  controller: ControllerItem;
  savedDevice: SavedDeviceInfo | undefined;
  canUseSavedDevice: boolean;
}): Promise<
  | { ok: true; config: ControllerConfig; deviceName: string; targetType: 'device' | 'window' }
  | { ok: false; reason: string }
> {
  const { targetInstance, controller, savedDevice, canUseSavedDevice } = params;
  const targetId = targetInstance.id;
  const controllerType = controller.type;
  const t = i18n.t.bind(i18n);
  const addLog = useLogStore.getState().addLog;

  let config: ControllerConfig | null = null;
  let deviceName = '';
  let targetType: 'device' | 'window' = 'device';

  if (canUseSavedDevice && savedDevice) {
    log.info(`实例 ${targetInstance.name}: 自动连接已保存的设备...`);

    if (controllerType === 'Adb' && savedDevice.adbDeviceName) {
      const devices = await maaService.findAdbDevices();
      const matchedDevice = findMatchingAdbDevice(devices, savedDevice);
      if (!matchedDevice) {
        return {
          ok: false,
          reason: t('taskList.autoConnect.deviceNotFound', { name: savedDevice.adbDeviceName }),
        };
      }
      config = {
        type: 'Adb',
        adb_path: matchedDevice.adb_path,
        address: matchedDevice.address,
        screencap_methods: matchedDevice.screencap_methods,
        input_methods: matchedDevice.input_methods,
        config: matchedDevice.config,
        display_short_side: controller.display_short_side,
      };
      deviceName = matchedDevice.name || matchedDevice.address;
      targetType = 'device';
    } else if (isDesktopWindowControllerType(controllerType) && savedDevice.windowName) {
      const { classRegex, titleRegex } = getDesktopWindowFilters(controller);
      const windows = await maaService.findWin32Windows(classRegex, titleRegex);
      const matchedWindow =
        windows.find((w) => w.window_name === savedDevice.windowName) ||
        (windows.length === 1 ? windows[0] : undefined);
      if (!matchedWindow) {
        return {
          ok: false,
          reason: t('taskList.autoConnect.windowNotFound', { name: savedDevice.windowName }),
        };
      }
      config = buildDesktopWindowControllerConfig(controller, matchedWindow.handle);
      deviceName = matchedWindow.window_name || matchedWindow.class_name;
      targetType = 'window';
    } else if (controllerType === 'WlRoots' && savedDevice.wlrSocketPath) {
      const sockets = await maaService.findWlrootsSockets();
      if (!sockets.includes(savedDevice.wlrSocketPath)) {
        return {
          ok: false,
          reason: t('taskList.autoConnect.deviceNotFound', { name: savedDevice.wlrSocketPath }),
        };
      }
      config = {
        type: 'WlRoots',
        wlr_socket_path: savedDevice.wlrSocketPath,
        use_win32_vk_code: controller.wlroots?.use_win32_vk_code ?? false,
      };
      deviceName = savedDevice.wlrSocketPath;
      targetType = 'device';
    } else if (controllerType === 'PlayCover' && savedDevice.playcoverAddress) {
      config = {
        type: 'PlayCover',
        address: savedDevice.playcoverAddress,
        display_short_side: controller.display_short_side,
      };
      deviceName = savedDevice.playcoverAddress;
      targetType = 'device';
    } else if (controllerType === 'Linux') {
      const found = await discoverLinuxControllerConfig(controller, savedDevice, {
        portal: t('controller.portal'),
        linux: t('controller.linux'),
      });
      if (!found) {
        return { ok: false, reason: t('taskList.autoConnect.noDeviceFound') };
      }
      config = found.config;
      deviceName = found.deviceName;
      targetType = 'device';
    }
  } else {
    log.info(`实例 ${targetInstance.name}: 自动搜索设备并连接...`);

    if (controllerType === 'Adb') {
      const devices = await maaService.findAdbDevices();
      if (devices.length === 0) {
        return { ok: false, reason: t('taskList.autoConnect.noDeviceFound') };
      }
      const firstDevice = devices[0];
      log.info(`实例 ${targetInstance.name}: 自动选择设备: ${firstDevice.name}`);
      addLog(targetId, {
        type: 'info',
        message: t('taskList.autoConnect.autoSelectedDevice', {
          name: firstDevice.name || firstDevice.address,
        }),
      });
      config = {
        type: 'Adb',
        adb_path: firstDevice.adb_path,
        address: firstDevice.address,
        screencap_methods: firstDevice.screencap_methods,
        input_methods: firstDevice.input_methods,
        config: firstDevice.config,
        display_short_side: controller.display_short_side,
      };
      deviceName = firstDevice.name || firstDevice.address;
      targetType = 'device';
    } else if (isDesktopWindowControllerType(controllerType)) {
      const { classRegex, titleRegex } = getDesktopWindowFilters(controller);
      const windows = await maaService.findWin32Windows(classRegex, titleRegex);
      if (windows.length === 0) {
        return { ok: false, reason: t('taskList.autoConnect.noWindowFound') };
      }
      const firstWindow = windows[0];
      log.info(`实例 ${targetInstance.name}: 自动选择窗口: ${firstWindow.window_name}`);
      addLog(targetId, {
        type: 'info',
        message: t('taskList.autoConnect.autoSelectedWindow', {
          name: firstWindow.window_name || firstWindow.class_name,
        }),
      });
      config = buildDesktopWindowControllerConfig(controller, firstWindow.handle);
      deviceName = firstWindow.window_name || firstWindow.class_name;
      targetType = 'window';
    } else if (controllerType === 'WlRoots') {
      const sockets = await maaService.findWlrootsSockets();
      if (sockets.length === 0) {
        return { ok: false, reason: t('taskList.autoConnect.noDeviceFound') };
      }
      const firstSocket = sockets[0];
      log.info(`实例 ${targetInstance.name}: 自动选择 WlRoots socket: ${firstSocket}`);
      addLog(targetId, {
        type: 'info',
        message: t('taskList.autoConnect.autoSelectedDevice', { name: firstSocket }),
      });
      config = {
        type: 'WlRoots',
        wlr_socket_path: firstSocket,
        use_win32_vk_code: controller.wlroots?.use_win32_vk_code ?? false,
      };
      deviceName = firstSocket;
      targetType = 'device';
    } else if (controllerType === 'PlayCover') {
      return { ok: false, reason: t('taskList.autoConnect.needConfig') };
    } else if (controllerType === 'Linux') {
      const found = await discoverLinuxControllerConfig(controller, undefined, {
        portal: t('controller.portal'),
        linux: t('controller.linux'),
      });
      if (!found) {
        return { ok: false, reason: t('taskList.autoConnect.noDeviceFound') };
      }
      config = found.config;
      deviceName = found.deviceName;
      targetType = 'device';
      log.info(`实例 ${targetInstance.name}: 自动选择 Linux 设备: ${found.deviceName}`);
      addLog(targetId, {
        type: 'info',
        message: t('taskList.autoConnect.autoSelectedDevice', { name: found.deviceName }),
      });
    }
  }

  if (!config) {
    return { ok: false, reason: t('taskList.autoConnect.needConfig') };
  }

  return { ok: true, config, deviceName, targetType };
}

async function runInstancePreActions(params: {
  targetInstance: Instance;
  controller: ControllerItem;
  savedDevice: SavedDeviceInfo | undefined;
  basePath: string;
}): Promise<{ needsReconnect: boolean; shouldDelayAfterConnected: boolean }> {
  const { targetInstance, controller, savedDevice, basePath } = params;
  const targetId = targetInstance.id;
  const t = i18n.t.bind(i18n);
  const addLog = useLogStore.getState().addLog;

  const allPreActions = (targetInstance.preActions ?? []).filter(
    (a) => a.enabled && a.program.trim(),
  );
  if (allPreActions.length === 0) {
    return { needsReconnect: false, shouldDelayAfterConnected: false };
  }

  let needsReconnect = false;
  let shouldDelayAfterConnected = false;
  let preActionControlStarted = false;

  preActionControlStarted = true;
  await beginPreActionControl(targetId);

  try {
    for (const preAction of allPreActions) {
      const programPath = preAction.program.trim();
      const processName = programPath.split(/[/\\]/).pop() || programPath;

      if (preAction.skipIfRunning && (await maaService.isProcessRunning(programPath))) {
        log.info(`实例 ${targetInstance.name}: 前置程序已在运行，跳过执行:`, processName);
        addLog(targetId, {
          type: 'info',
          message: t('action.preActionSkipped', { name: processName }),
        });
        continue;
      }

      log.info(`实例 ${targetInstance.name}: 执行前置动作:`, programPath);
      addLog(targetId, {
        type: 'info',
        message: t('action.preActionStartingNamed', { name: processName }),
      });

      throwIfPreActionStopped(targetId);
      const exitCode = await maaService.runAction(
        targetId,
        programPath,
        preAction.args,
        basePath,
        preAction.waitForExit ?? true,
        preAction.useCmd ?? false,
      );
      throwIfPreActionStopped(targetId);

      if (exitCode !== 0) {
        log.warn(`实例 ${targetInstance.name}: 前置动作退出码非零:`, exitCode);
        addLog(targetId, {
          type: 'warning',
          message: t('action.preActionExitCode', { code: exitCode }),
        });
      } else {
        addLog(targetId, {
          type: 'success',
          message: t('action.preActionCompletedNamed', { name: processName }),
        });
      }
    }

    const controllerType = controller.type;
    const isWindowType = isDesktopWindowControllerType(controllerType);
    log.info(`实例 ${targetInstance.name}: 等待${isWindowType ? '窗口' : '设备'}就绪...`);
    if (isWindowType) {
      addLog(targetId, {
        type: 'info',
        message: savedDevice?.windowName
          ? t('action.waitingForWindowNamed', { name: savedDevice.windowName })
          : t('action.waitingForAnyWindow'),
      });
    } else {
      addLog(targetId, {
        type: 'info',
        message: savedDevice?.adbDeviceName
          ? t('action.waitingForDeviceNamed', { name: savedDevice.adbDeviceName })
          : t('action.waitingForAnyDevice'),
      });
    }

    let deviceFound = false;
    let attempts = 0;
    const maxAttempts = 300;

    while (!deviceFound && attempts < maxAttempts) {
      throwIfPreActionStopped(targetId);
      try {
        if (controllerType === 'Adb') {
          const devices = await maaService.findAdbDevices();
          deviceFound = savedDevice?.adbDeviceName
            ? !!findMatchingAdbDevice(devices, savedDevice)
            : devices.length > 0;
        } else if (isDesktopWindowControllerType(controllerType)) {
          const { classRegex, titleRegex } = getDesktopWindowFilters(controller);
          const windows = await maaService.findWin32Windows(classRegex, titleRegex);
          deviceFound = savedDevice?.windowName
            ? windows.some((w) => w.window_name === savedDevice.windowName) || windows.length === 1
            : windows.length > 0;
        } else if (controllerType === 'WlRoots') {
          const sockets = await maaService.findWlrootsSockets();
          deviceFound = savedDevice?.wlrSocketPath
            ? sockets.includes(savedDevice.wlrSocketPath)
            : sockets.length > 0;
        } else {
          deviceFound = true;
        }
      } catch (searchErr) {
        log.warn(
          `实例 ${targetInstance.name}: ${isWindowType ? '窗口' : '设备'}搜索出错:`,
          searchErr,
        );
      }

      if (!deviceFound) {
        attempts++;
        await waitWithStopCheck(1000, targetId);
      }
    }

    if (deviceFound) {
      log.info(`实例 ${targetInstance.name}: ${isWindowType ? '窗口' : '设备'}已就绪`);
      addLog(targetId, {
        type: 'success',
        message: isWindowType ? t('action.windowReady') : t('action.deviceReady'),
      });

      if (
        !savedDevice?.windowName &&
        !savedDevice?.adbDeviceName &&
        !savedDevice?.wlrSocketPath &&
        !savedDevice?.playcoverAddress
      ) {
        try {
          if (controllerType === 'Adb') {
            const devices = await maaService.findAdbDevices();
            if (devices.length > 0) {
              addLog(targetId, {
                type: 'info',
                message: t('taskList.autoConnect.autoSelectedDevice', {
                  name: devices[0].name || devices[0].address,
                }),
              });
            }
          } else if (isDesktopWindowControllerType(controllerType)) {
            const { classRegex, titleRegex } = getDesktopWindowFilters(controller);
            const windows = await maaService.findWin32Windows(classRegex, titleRegex);
            if (windows.length > 0) {
              addLog(targetId, {
                type: 'info',
                message: t('taskList.autoConnect.autoSelectedWindow', {
                  name: windows[0].window_name || windows[0].class_name,
                }),
              });
            }
          } else if (controllerType === 'WlRoots') {
            const sockets = await maaService.findWlrootsSockets();
            if (sockets.length > 0) {
              addLog(targetId, {
                type: 'info',
                message: t('taskList.autoConnect.autoSelectedDevice', { name: sockets[0] }),
              });
            }
          }
        } catch {
          // 忽略二次搜索错误
        }
      }

      needsReconnect = true;
      const settleSec = useConfigStore.getState().preActionConnectDelaySec ?? 5;
      if (settleSec > 0) {
        log.info(
          `实例 ${targetInstance.name}: ${isWindowType ? '窗口' : '设备'}已就绪，等待 ${settleSec} 秒稳定后连接...`,
        );
        await waitWithStopCheck(settleSec * 1000, targetId);
      }
      shouldDelayAfterConnected = true;
    } else {
      log.warn(`实例 ${targetInstance.name}: 等待${isWindowType ? '窗口' : '设备'}超时`);
      addLog(targetId, {
        type: 'warning',
        message: isWindowType ? t('action.windowWaitTimeout') : t('action.deviceWaitTimeout'),
      });
    }
  } catch (err) {
    if ((err instanceof Error ? err.message : String(err)) === PRE_ACTION_CANCELLED_ERROR) {
      throw err;
    }
    log.error(`实例 ${targetInstance.name}: 前置动作执行失败:`, err);
    addLog(targetId, {
      type: 'error',
      message: t('action.preActionFailed', { error: String(err) }),
    });
  } finally {
    if (preActionControlStarted) {
      await endPreActionControl(targetId);
    }
  }

  return { needsReconnect, shouldDelayAfterConnected };
}

/**
 * 统一任务启动入口 - 供手动启动、定时启动、快捷键启动、托盘启动与任务卡片单步运行共用。
 */
export async function startTasksForInstance(
  targetInstance: Instance,
  options?: TaskStartOptions,
): Promise<boolean> {
  const { schedulePolicyName, onPhaseChange, startFromTaskId, singleTaskId } = options || {};
  const targetId = targetInstance.id;
  const targetTasks = targetInstance.selectedTasks || [];
  lastStartCancelled = false;

  const t = i18n.t.bind(i18n);
  const configState = useConfigStore.getState();
  const runtimeState = useRuntimeStore.getState();
  const addLog = useLogStore.getState().addLog;
  const {
    projectInterface,
    basePath,
    selectedController,
    selectedResource,
    interfaceTranslations,
    language,
    updateInstance,
    collapseAllTasks,
  } = configState;
  const {
    instanceConnectionStatus,
    instanceResourceLoaded,
    setInstanceConnectionStatus,
    setInstanceResourceLoaded,
    setInstanceTaskStatus,
    setInstanceCurrentTaskId,
    setScheduleExecution,
    clearScheduleExecution,
    setShowAddTaskPanel,
  } = runtimeState;

  const langKey = getInterfaceLangKey(language);
  const translations = interfaceTranslations[langKey];

  const failStart = (reason: string): false => {
    const message = `${t('taskList.autoConnect.startFailed')}: ${reason}`;
    log.warn(`实例 ${targetInstance.name}: ${message}`);
    addLog(targetId, { type: 'error', message });
    onPhaseChange?.('idle');
    return false;
  };

  if (isUpdateInstalledPendingRestart()) {
    return failStart('软件更新已安装完成，请先重启客户端后再运行任务。');
  }
  if (wardrobeBusy()) return failStart('衣柜正在读取，请先停止衣柜读取。');
  if (fishingBusy()) return failStart('正在钓鱼，请先停止钓鱼。');

  const candidates = filterTasksForRun(targetTasks, { startFromTaskId, singleTaskId });
  const currentDevMode = useConfigStore.getState().devMode;
  const tasksToRun = candidates.filter((task) =>
    isTaskAvailable(projectInterface?.task.find((def) => def.name === task.taskName), currentDevMode),
  );
  if (tasksToRun.length === 0) {
    if (singleTaskId || startFromTaskId) return failStart(t('taskList.autoConnect.taskNotFound'));
    return failStart(t('dashboard.noEnabledTasks'));
  }

  const latestTarget = useConfigStore.getState().instances.find((i) => i.id === targetId);
  if (
    activeStartInFlight ||
    latestTarget?.isRunning ||
    targetInstance.isRunning ||
    preActionControlledInstanceId === targetId
  ) {
    return failStart(t('taskList.autoConnect.alreadyRunning'));
  }

  activeStartInFlight = true;
  try {
    const controllerName =
      selectedController[targetId] ||
      targetInstance.controllerName ||
      projectInterface?.controller[0]?.name;
    const resourceName =
      selectedResource[targetId] ||
      targetInstance.resourceName ||
      projectInterface?.resource[0]?.name;

    const compatibleTasks = tasksToRun.filter((task) => {
      const taskDef = resolveCompatTaskDef(projectInterface, task.taskName);
      return isTaskCompatible(taskDef, controllerName, resourceName);
    });

    const compatibleTaskIds = new Set(compatibleTasks.map((task) => task.id));
    const skippedTasks = tasksToRun.filter((task) => !compatibleTaskIds.has(task.id));
    if (skippedTasks.length > 0) {
      log.warn(
        `实例 ${targetInstance.name}: ${t('taskList.tasksSkippedDueToIncompatibility', { count: skippedTasks.length })}`,
      );
      addLog(targetId, {
        type: 'warning',
        message: t('taskList.tasksSkippedDueToIncompatibility', { count: skippedTasks.length }),
      });
      skippedTasks.forEach((task) => {
        const taskDef = resolveCompatTaskDef(projectInterface, task.taskName);
        const taskLabel = taskDef?.label
          ? resolveI18nText(taskDef.label, translations)
          : task.taskName;
        if (!isControllerAllowed(taskDef, controllerName, 'allow')) {
          log.warn(`  - ${t('taskList.taskSkippedController', { taskName: taskLabel })}`);
        }
        if (!isResourceAllowed(taskDef, resourceName, 'allow')) {
          log.warn(`  - ${t('taskList.taskSkippedResource', { taskName: taskLabel })}`);
        }
      });
    }

    if (compatibleTasks.length === 0) {
      return failStart(t('taskList.noCompatibleTasks'));
    }

    const checkboxViolations = validateInstanceCheckboxCounts(
      compatibleTasks,
      projectInterface,
      controllerName,
      resourceName,
      useConfigStore.getState().globalOptionValues,
    );
    if (checkboxViolations.length > 0) {
      for (const violation of checkboxViolations) {
        const message = formatCheckboxCountViolation(
          violation,
          compatibleTasks,
          projectInterface,
          translations,
          t,
        );
        log.warn(`实例 ${targetInstance.name}: ${message}`);
        addLog(targetId, { type: 'error', message });
      }
      return false;
    }

    const controller = projectInterface?.controller.find((c) => c.name === controllerName);
    const resource = projectInterface?.resource.find((r) => r.name === resourceName);
    const savedDevice = targetInstance.savedDevice;

    const hasSavedDevice = Boolean(
      savedDevice &&
        (savedDevice.adbDeviceName ||
          savedDevice.windowName ||
          savedDevice.wlrSocketPath ||
          savedDevice.playcoverAddress),
    );
    if (!controller || !projectInterface) {
      return failStart(t('errors.controllerNotFound'));
    }

    if (
      requiresUnlockedWorkstation(controller.type) &&
      (await maaService.isWorkstationLocked())
    ) {
      return failStart(t('taskList.autoConnect.workstationLocked'));
    }

    const canUseSavedDevice = hasSavedDevice && Boolean(savedDevice);
    let isTargetConnected = instanceConnectionStatus[targetId] === 'Connected';
    const isTargetResourceLoaded = instanceResourceLoaded[targetId] || false;

    const canStartTask =
      (isTargetConnected && isTargetResourceLoaded) ||
      (hasSavedDevice && resource) ||
      (controller && resource);
    if (!canStartTask) {
      return failStart(t('taskList.autoConnect.needConfig'));
    }

    let releaseExploration: (() => void) | undefined;
    let backendStartAttempted = false;
    try {
      if (wardrobeBusy()) throw new Error('衣柜正在读取，请先停止衣柜读取。');
      if (fishingBusy()) throw new Error('正在钓鱼，请先停止钓鱼。');
      releaseExploration = await reserveDailyWindow();
      let needsReconnect = false;
      let shouldDelayAfterConnected = false;

      // v2.7.0: 连接 Controller 前执行 pretask
      const enabledPretasks = compatibleTasks
        .filter((task) => isPretaskName(task.taskName))
        .map((task) => ({ task, item: getPretaskItem(projectInterface, task.taskName) }))
        .filter((p): p is { task: (typeof compatibleTasks)[0]; item: PretaskItem } => !!p.item);

      if (enabledPretasks.length > 0) {
        await beginPreActionControl(targetId);
        let requiredPretask = false;
        try {
          for (const { task, item } of enabledPretasks) {
            requiredPretask = item.required === true;
            const args = buildPretaskArgs(
              item,
              task.optionValues ?? {},
              projectInterface,
              controllerName,
              resourceName,
            );
            const displayName = resolveI18nText(item.label, translations) || item.name || item.exec;

            log.info(`实例 ${targetInstance.name}: 执行预任务:`, item.exec, args);
            addLog(targetId, {
              type: 'info',
              message: t('action.pretaskStarting', { name: displayName }),
            });

            throwIfPreActionStopped(targetId);
            const { exitCode, message: pretaskMessage } = await maaService.runPretask(
              targetId,
              item.exec,
              args,
              basePath,
              item.cancel_on_stop,
            );
            throwIfPreActionStopped(targetId);

            if (exitCode !== 0) {
              const detail = pretaskMessage?.trim();
              log.warn(`实例 ${targetInstance.name}: 预任务退出码非零:`, exitCode, detail);
              addLog(targetId, {
                type: 'warning',
                message: detail || t('action.pretaskExitCode', { code: exitCode }),
              });
              if (requiredPretask) {
                throw new Error(
                  `${displayName}: ${detail || t('action.pretaskExitCode', { code: exitCode })}`,
                );
              }
            } else {
              addLog(targetId, {
                type: 'success',
                message: t('action.pretaskCompleted', { name: displayName }),
              });
            }
            if (item.entry) needsReconnect = true;
          }
        } catch (err) {
          if ((err instanceof Error ? err.message : String(err)) === PRE_ACTION_CANCELLED_ERROR) {
            throw err;
          }
          log.error(`实例 ${targetInstance.name}: 预任务执行失败:`, err);
          addLog(targetId, {
            type: 'error',
            message: t('action.pretaskFailed', { error: String(err) }),
          });
          if (requiredPretask) throw err;
        } finally {
          await endPreActionControl(targetId);
        }
      }

      // 执行前置程序并等待设备/窗口就绪
      const preActionResult = await runInstancePreActions({
        targetInstance,
        controller,
        savedDevice,
        basePath,
      });
      if (preActionResult.needsReconnect) needsReconnect = true;
      if (preActionResult.shouldDelayAfterConnected) shouldDelayAfterConnected = true;

      if (needsReconnect && isTargetConnected) {
        log.info(`实例 ${targetInstance.name}: 前置程序已重启应用，重置连接状态以重新连接`);
        setInstanceConnectionStatus(targetId, 'Disconnected');
      }

      if (isTargetConnected && !needsReconnect) {
        const backendState = await maaService.getInstanceState(targetId);
        if (!backendState || backendState.connectionStatus !== 'Connected') {
          log.warn(
            `实例 ${targetInstance.name}: 后端${backendState ? '连接已断开' : '实例不存在'}，但前端缓存为已连接，强制重新连接`,
          );
          setInstanceConnectionStatus(targetId, 'Disconnected');
          isTargetConnected = false;
        }
      }

      // 复用 maaSession 原语进行初始化、创建实例与连接控制器
      if (!isTargetConnected || needsReconnect) {
        await ensureMaaInitialized(true);
        await maaService.createInstance(targetId).catch((err) => {
          log.warn('创建实例失败（可能已存在）:', err);
        });

        onPhaseChange?.('searching');
        const resolved = await resolveControllerConfigForStart({
          targetInstance,
          controller,
          savedDevice,
          canUseSavedDevice,
        });
        if (!resolved.ok) {
          return failStart(resolved.reason);
        }

        onPhaseChange?.('connecting');
        const connectResult = await connectControllerWithWait({
          instanceId: targetId,
          config: resolved.config,
          deviceName: resolved.deviceName,
          targetType: resolved.targetType,
          maxAttempts: 3,
          syncConnectionStatus: true,
          logPrefix: `实例 ${targetInstance.name}`,
          onBeforeRetry: async (retry) => {
            throwIfPreActionStopped(targetId);
            log.info(`实例 ${targetInstance.name}: 连接失败，第 ${retry} 次重试...`);
            addLog(targetId, {
              type: 'info',
              message: t('taskList.autoConnect.retryConnect', { attempt: retry }),
            });
            await waitWithStopCheck(2000, targetId);
          },
        });

        if (!connectResult) {
          return failStart(t('taskList.autoConnect.connectFailed'));
        }

        if (
          (controller.type === 'Win32' || controller.type === 'Gamepad') &&
          'handle' in resolved.config &&
          typeof resolved.config.handle === 'number'
        ) {
          const currentInst = useConfigStore.getState().instances.find((i) => i.id === targetId);
          if (!currentInst?.savedDevice?.connectedProgramPath) {
            void maaService
              .getProcessPathFromHwnd(resolved.config.handle)
              .then((programPath) => {
                if (!programPath) return;
                const latest = useConfigStore.getState().instances.find((i) => i.id === targetId);
                useConfigStore.getState().setInstanceSavedDevice(targetId, {
                  ...latest?.savedDevice,
                  connectedProgramPath: programPath,
                });
              })
              .catch(() => {});
          }
        }

        if (shouldDelayAfterConnected) {
          const delaySec = useConfigStore.getState().preActionConnectDelaySec ?? 5;
          if (delaySec > 0) {
            log.info(`实例 ${targetInstance.name}: 连接成功，等待 ${delaySec} 秒后继续...`);
            addLog(targetId, {
              type: 'info',
              message: t('action.preActionConnectDelay', { seconds: delaySec }),
            });
            await waitWithStopCheck(delaySec * 1000, targetId);
          }
        }
      }

      // 复用 maaSession.loadResourceSession 加载资源
      const backendState = await maaService.getInstanceState(targetId);
      const cachedResourceLoaded = useRuntimeStore.getState().instanceResourceLoaded[targetId];
      if (backendState && !backendState.resourceLoaded && cachedResourceLoaded) {
        log.warn(
          `实例 ${targetInstance.name}: 后端资源未加载，但前端缓存为已加载，重置缓存并强制重载`,
        );
        setInstanceResourceLoaded(targetId, false);
      }
      const isResourceReallyLoaded = backendState
        ? backendState.resourceLoaded
        : (cachedResourceLoaded ?? false);

      if (!isResourceReallyLoaded && resource) {
        log.info(`实例 ${targetInstance.name}: 加载资源...`);
        onPhaseChange?.('loading_resource');

        const resDisplayName = resolveI18nText(resource.label, translations) || resource.name;
        const { loaded } = await loadResourceSession({
          instanceId: targetId,
          resource,
          controller,
          basePath,
          resourceDisplayName: resDisplayName,
          syncResourceLoaded: true,
        });

        if (!loaded) {
          return failStart(t('taskList.autoConnect.resourceFailed'));
        }
      }

      onPhaseChange?.('idle');

      interface RunnableTask {
        taskName: string;
        selectedTask: (typeof compatibleTasks)[0];
        taskDef: NonNullable<ReturnType<typeof getMxuSpecialTask>>['taskDef'] | TaskItem;
        specialTask: ReturnType<typeof getMxuSpecialTask>;
      }
      const runnableTasks: RunnableTask[] = [];
      const orderedTasks = [
        ...compatibleTasks.filter((task) => getPretaskItem(projectInterface, task.taskName)?.entry),
        ...compatibleTasks.filter(
          (task) => !getPretaskItem(projectInterface, task.taskName)?.entry,
        ),
      ];
      for (const selectedTask of orderedTasks) {
        const pretask = getPretaskItem(projectInterface, selectedTask.taskName);
        if (isPretaskName(selectedTask.taskName) && !pretask?.entry) continue;
        const specialTask = getMxuSpecialTask(selectedTask.taskName);
        const taskDef =
          specialTask?.taskDef ||
          (pretask ? buildPretaskDef(pretask) : undefined) ||
          projectInterface.task.find((item) => item.name === selectedTask.taskName);
        if (!taskDef) {
          log.warn(`跳过任务 ${selectedTask.taskName}: 未找到任务定义`);
          continue;
        }
        runnableTasks.push({
          taskName: selectedTask.taskName,
          selectedTask,
          taskDef,
          specialTask,
        });
      }

      if (runnableTasks.length === 0) {
        return failStart(t('taskList.autoConnect.noRunnableTasks'));
      }

      log.info(`实例 ${targetInstance.name}: 开始执行任务, 数量: ${runnableTasks.length}`);

      const globalOptionValues = useConfigStore.getState().globalOptionValues;
      const taskDisplayNames: string[] = [];
      const taskConfigs: TaskConfig[] = runnableTasks.map(
        ({ selectedTask, taskDef, specialTask }) => {
          const taskDisplayName =
            selectedTask.customName ||
            (specialTask && taskDef.label
              ? t(taskDef.label)
              : resolveI18nText(taskDef.label, translations)) ||
            selectedTask.taskName;
          taskDisplayNames.push(taskDisplayName);

          return {
            entry: taskDef.entry,
            pipeline_override: generateTaskPipelineOverride(
              selectedTask,
              projectInterface,
              controllerName,
              resourceName,
              globalOptionValues,
            ),
            selected_task_id: selectedTask.id,
            task_name: taskDef.name,
            options: buildTaskOptionSummary(
              selectedTask,
              taskDef.option,
              specialTask?.optionDefs ?? projectInterface.option,
            ),
          };
        },
      );

      const graphics = globalOptionValues.DailySmoothGraphics;
      const smooth = graphics?.type === 'switch' && graphics.value;
      if (projectInterface.global_option?.includes('DailySmoothGraphics')) {
        const firstDaily = runnableTasks.findIndex(({ taskDef }) =>
          taskDef.group?.some(group => group === 'daily' || group === 'periodic'));
        if (firstDaily >= 0 && (smooth || await pendingGraphicsRestore())) {
          const pipeline = generateTaskPipelineOverride(
            runnableTasks[firstDaily].selectedTask, projectInterface, controllerName,
            resourceName, globalOptionValues, true,
          );
          addDailyGraphics(taskConfigs, taskDisplayNames, firstDaily, pipeline, !smooth);
        }
      }

      setInstanceTaskStatus(targetId, 'Running');
      updateInstance(targetId, { isRunning: true });
      setShowAddTaskPanel(false);

      if (schedulePolicyName) {
        setScheduleExecution(targetId, {
          policyName: schedulePolicyName,
          startTime: Date.now(),
        });
      }

      const startedTaskIds = await startSessionTasks({
        instanceId: targetId,
        projectInterface,
        tasks: taskConfigs,
        taskDisplayNames,
        controllerName,
        controllerType: controller.type,
        resourceName,
        basePath,
        includeTelemetryFlags: true,
        logRedactSecrets: collectPasswordPlaintextsFromRunnableTasks(
          runnableTasks,
          globalOptionValues,
          projectInterface.option ?? {},
        ),
        onBeforeSubmit: () => {
          backendStartAttempted = true;
        },
      });

      setInstanceTaskStatus(targetId, 'Running');
      updateInstance(targetId, { isRunning: true });
      log.info(`实例 ${targetInstance.name}: 任务已提交, task_ids:`, startedTaskIds);

      collapseAllTasks(targetId, false);
      return true;
    } catch (err) {
      log.error(`实例 ${targetInstance.name}: 任务启动异常:`, err);

      const errMsg = err instanceof Error ? err.message : String(err);
      const cancelled =
        errMsg === PRE_ACTION_CANCELLED_ERROR || errMsg.includes(PRE_ACTION_CANCELLED_ERROR);
      if (!cancelled) {
        const localizedErrMsg = errMsg
          .replace(
            ' [[hint:spawn_file_not_found]]',
            ` ${t('taskList.autoConnect.agentSpawnHintFileNotFound')}`,
          )
          .replace(
            ' [[hint:spawn_app_control]]',
            ` ${t('taskList.autoConnect.agentSpawnHintAppControl')}`,
          );
        addLog(targetId, {
          type: 'error',
          message: `${t('taskList.autoConnect.startFailed')}: ${localizedErrMsg}`,
        });
      }

      const rejectedBeforeSubmit =
        err instanceof TaskStartRejectedError ||
        !backendStartAttempted ||
        errMsg.includes('请先停止正在运行的任务组');
      const backendStillRunning = await maaService.isRunning(targetId).catch(() => false);

      const failedAgentConfigs = normalizeAgentConfigs(projectInterface.agent);
      if (
        failedAgentConfigs &&
        failedAgentConfigs.length > 0 &&
        !rejectedBeforeSubmit &&
        !backendStillRunning
      ) {
        if (!cancelled) {
          for (let i = 0; i < failedAgentConfigs.length; i++) {
            const agentCfg = failedAgentConfigs[i];
            const args = agentCfg.child_args?.join(' ') ?? '';
            const cmd = args ? `${agentCfg.child_exec} ${args}` : agentCfg.child_exec;
            addLog(targetId, {
              type: 'warning',
              message: t('taskList.autoConnect.agentStartParams', {
                index: i + 1,
                cmd,
                cwd: basePath,
              }),
            });
          }
        }
        try {
          await maaService.stopAgent(targetId);
        } catch {
          // 忽略停止 agent 的错误
        }
      }

      if (backendStillRunning) {
        setInstanceTaskStatus(targetId, 'Running');
        updateInstance(targetId, { isRunning: true });
      } else {
        setInstanceTaskStatus(targetId, cancelled ? null : 'Failed');
        setInstanceCurrentTaskId(targetId, null);
        clearScheduleExecution(targetId);
        updateInstance(targetId, { isRunning: false });
      }
      if (cancelled) {
        lastStartCancelled = true;
        useTaskRunnerStore.setState({ isStopping: false });
      }

      return false;
    } finally {
      releaseExploration?.();
    }
  } finally {
    activeStartInFlight = false;
  }
}

/**
 * 带界面反馈的启动：更新启动阶段并在失败时展示最后一条错误日志。
 * 工具栏开始按钮和任务卡片的「单独运行 / 从此处运行」共用。
 */
export async function launchTasksWithFeedback(
  target: Instance,
  options?: TaskStartOptions,
): Promise<boolean> {
  if (launchFeedbackInFlight || activeStartInFlight) return false;
  launchFeedbackInFlight = true;
  const startedAt = Date.now();
  useTaskRunnerStore.setState({ isStarting: true, startError: null });
  let message: string | null = null;
  try {
    const success = await startTasksForInstance(target, {
      ...options,
      onPhaseChange: (phase) => {
        useTaskRunnerStore.setState({ autoConnectPhase: phase });
        options?.onPhaseChange?.(phase);
      },
    });
    if (success || lastStartCancelled) return success;
  } catch (err) {
    log.error('任务启动异常:', err);
    message = err instanceof Error ? err.message : String(err);
  } finally {
    launchFeedbackInFlight = false;
    useTaskRunnerStore.setState({ isStarting: false, autoConnectPhase: 'idle' });
  }

  const logged = (useLogStore.getState().instanceLogs[target.id] || [])
    .filter((entry) => entry.type === 'error' && entry.timestamp.getTime() >= startedAt)
    .pop()?.message;

  useTaskRunnerStore.setState({
    startError: {
      instanceId: target.id,
      message: logged || message || i18n.t('taskList.autoConnect.startFailed'),
    },
  });
  return false;
}

/**
 * 停止指定实例的任务或前置动作。
 */
export async function stopTasksForInstance(targetInstanceId: string): Promise<boolean> {
  if (useTaskRunnerStore.getState().isStopping) return false;
  useTaskRunnerStore.setState({ isStopping: true });
  let keepStoppingForPreAction = false;
  try {
    if (preActionControlledInstanceId === targetInstanceId) {
      preActionStopRequested = true;
      autostartQuitController.markStopRequested(targetInstanceId);
      try {
        await maaService.setPreActionStop(targetInstanceId, true);
        keepStoppingForPreAction = true;
      } catch (err) {
        preActionStopRequested = false;
        autostartQuitController.clearStopRequested(targetInstanceId);
        log.error('发送前置程序停止请求失败:', err);
        throw err;
      }
      return false;
    }
    const stopped = await stopInstanceTasks(targetInstanceId);
    if (!stopped) {
      log.warn('等待任务停止超时，保留运行状态以避免 UI 与实际不一致');
    }
    return stopped;
  } finally {
    if (!keepStoppingForPreAction) {
      useTaskRunnerStore.setState({ isStopping: false });
    }
  }
}

/**
 * 检查控制器是否需要管理员权限且当前未提权。
 */
export async function checkControllerPermissionRequired(
  controller?: ControllerItem,
): Promise<boolean> {
  if (!controller?.permission_required) return false;
  const isElevated = await maaService.isElevated();
  if (isElevated) {
    log.info('当前已是管理员权限');
    return false;
  }
  log.info('控制器需要管理员权限，但当前不是管理员');
  return true;
}

/**
 * 在应用根部挂载一次全局任务运行编排监听：
 * - taskStartService（供任务卡片「单独运行 / 从此处运行」调用）
 * - scheduleService（Tauri 定时执行引擎）
 * - document 事件 `mxu-start-tasks` / `mxu-stop-tasks`（快捷键、托盘、开机自启动）
 *
 * 与 UI 页面解耦：无论用户处于主页、设置页还是衣柜/路线/祝福等任意子页面，均保持活跃，
 * 彻底消除各页面挂载隐藏 `<Toolbar />` 的 hack。
 */
export function mountTaskRunnerListeners(): () => void {
  taskStartService.setHandler((instance, options) => launchTasksWithFeedback(instance, options));

  if (isTauri()) {
    scheduleService.setTriggerCallback(async (inst, policyName, slotLabel) => {
      useLogStore.getState().addLog(inst.id, {
        type: 'info',
        message: i18n.t('logs.messages.scheduleStarting', {
          policy: policyName,
          time: slotLabel,
        }),
      });

      const started = await startTasksForInstance(inst, {
        schedulePolicyName: policyName,
      });

      if (started) {
        log.info(`定时任务启动成功: 实例 "${inst.name}"`);
      } else {
        log.warn(`定时任务启动失败或跳过: 实例 "${inst.name}"`);
      }
      return started;
    });
    scheduleService.start();
  }

  const handleStartTasks = async (evt: Event) => {
    const detail = (evt as CustomEvent | undefined)?.detail as
      | {
          source?: string;
          combo?: string;
          instanceId?: string;
          onSettled?: (started: boolean) => void;
        }
      | undefined;
    const isHotkey = detail?.source === 'hotkey' || detail?.source === 'global-hotkey';
    let settled = false;
    const notifySettled = (started: boolean) => {
      if (settled) return;
      settled = true;
      detail?.onSettled?.(started);
    };

    if (hotkeyStarting || launchFeedbackInFlight || activeStartInFlight) {
      notifySettled(false);
      return;
    }

    const configState = useConfigStore.getState();
    const target = resolveStartTaskTarget(
      configState.instances,
      detail?.instanceId,
      configState.getActiveInstance(),
    );
    if (target.kind === 'missing') {
      log.error('自动执行：目标实例已不存在，跳过启动（不回退到当前实例）', target.instanceId);
      notifySettled(false);
      return;
    }
    if (target.kind === 'none') {
      notifySettled(false);
      return;
    }

    const currentInstance = target.instance;
    if (
      target.kind === 'requested' &&
      configState.getActiveInstance()?.id !== currentInstance.id
    ) {
      configState.setActiveInstance(currentInstance.id);
      log.info('自动执行：切换到指定实例', currentInstance.name);
    }

    const combo = detail?.combo || '';
    const addLog = useLogStore.getState().addLog;
    if (isHotkey) {
      addLog(currentInstance.id, {
        type: 'info',
        message: i18n.t('logs.messages.hotkeyDetected', {
          combo,
          action: i18n.t('logs.messages.hotkeyActionStart'),
        }),
      });
    }

    hotkeyStarting = true;
    try {
      const success = await startTasksForInstance(currentInstance, {
        onPhaseChange: (phase) => useTaskRunnerStore.setState({ autoConnectPhase: phase }),
      });
      if (isHotkey && success) {
        addLog(currentInstance.id, {
          type: 'success',
          message: i18n.t('logs.messages.hotkeyStartSuccess'),
        });
      }
      notifySettled(success);
    } finally {
      hotkeyStarting = false;
      useTaskRunnerStore.setState({ autoConnectPhase: 'idle' });
      notifySettled(false);
    }
  };

  const handleStopTasks = async (evt: Event) => {
    const configState = useConfigStore.getState();
    const runningInstance =
      configState.instances.find((i) => i.isRunning) ||
      (preActionControlledInstanceId
        ? configState.instances.find((i) => i.id === preActionControlledInstanceId)
        : undefined);
    if (!runningInstance) return;
    if (useTaskRunnerStore.getState().isStopping) return;

    const detail = (evt as CustomEvent | undefined)?.detail as
      | { source?: string; combo?: string }
      | undefined;
    const combo = detail?.combo || '';
    const addLog = useLogStore.getState().addLog;
    addLog(runningInstance.id, {
      type: 'info',
      message: i18n.t('logs.messages.hotkeyDetected', {
        combo,
        action: i18n.t('logs.messages.hotkeyActionStop'),
      }),
    });

    try {
      const stopped = await stopTasksForInstance(runningInstance.id);
      if (stopped) {
        addLog(runningInstance.id, {
          type: 'success',
          message: i18n.t('logs.messages.hotkeyStopSuccess'),
        });
      } else {
        addLog(runningInstance.id, {
          type: 'warning',
          message: i18n.t('logs.messages.hotkeyStopPending'),
        });
      }
    } catch (err) {
      log.error('停止任务失败:', err);
      addLog(runningInstance.id, {
        type: 'error',
        message: i18n.t('logs.messages.hotkeyStopFailed'),
      });
    }
  };

  document.addEventListener('mxu-start-tasks', handleStartTasks);
  document.addEventListener('mxu-stop-tasks', handleStopTasks);

  return () => {
    taskStartService.setHandler(null);
    if (isTauri()) {
      scheduleService.stop();
      scheduleService.setTriggerCallback(null);
    }
    document.removeEventListener('mxu-start-tasks', handleStartTasks);
    document.removeEventListener('mxu-stop-tasks', handleStopTasks);
  };
}

// Only the agent can verify the in-game UID. Avoid posting recovery for empty directories.
async function pendingGraphicsRestore(): Promise<boolean> {
  if (!isTauri()) return false;
  try {
    const { exists, readDir } = await import('@tauri-apps/plugin-fs');
    const root = joinPath(await getConfigDir(), 'daily_graphics');
    if (!await exists(root)) return false;
    const scan = async (dir: string, depth: number): Promise<boolean> => {
      if (!depth) return exists(joinPath(dir, 'restore.json'));
      for (const item of await readDir(dir)) {
        if (item.isDirectory && !item.isSymlink && await scan(joinPath(dir, item.name), depth - 1)) {
          return true;
        }
      }
      return false;
    };
    return await scan(root, 3); // platform / region / UID
  } catch {
    // A restricted filesystem scope must not strand a pending backup.
    return true;
  }
}
