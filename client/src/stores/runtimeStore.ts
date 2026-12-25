import { create } from 'zustand';
import { subscribeWithSelector } from 'zustand/middleware';
import type { ConnectionStatus, TaskStatus } from '@/types/maa';
import { loggers } from '@/utils/logger';
import { useLogStore } from './logStore';
import type { RuntimeState, TaskRunStatus } from './types';

/** 低于该速度（字节/秒）视为慢速下载 */
const SLOW_DOWNLOAD_SPEED_BPS = 1024 * 1024;

/** 慢速需要持续这么久才认定为「确实慢」，避免下载刚开始时误报 */
export const SLOW_DOWNLOAD_DURATION_MS = 5000;

// 依赖反转回调注册点，避免 runtimeStore 反向依赖 maaService 或 configStore
type SaveDrawHandler = (enabled: boolean) => Promise<unknown>;
type HideAddTaskPanelHandler = () => void;
type SyncInstancesRunningPlan = {
  preservedActiveRunningIds: Set<string>;
  commit: () => void;
};
type SyncInstancesRunningHandler = (
  backendRunningByInstanceId: Record<string, boolean>,
  options: { skipRunning: boolean; preserveRunningIds: Set<string> },
) => Set<string> | SyncInstancesRunningPlan;

let saveDrawHandler: SaveDrawHandler | null = null;
let hideAddTaskPanelHandler: HideAddTaskPanelHandler | null = null;
let syncInstancesRunningHandler: SyncInstancesRunningHandler | null = null;

/** 注册 saveDraw 同步处理器（由 maaService 注册，打破 store <-> maaService 循环依赖） */
export function registerSaveDrawHandler(handler: SaveDrawHandler): void {
  saveDrawHandler = handler;
}

/** 注册收起添加任务面板时的联动清理器（由 configStore 注册清理 newTaskNames） */
export function registerHideAddTaskPanelHandler(handler: HideAddTaskPanelHandler): void {
  hideAddTaskPanelHandler = handler;
}

/** 注册后端运行态恢复时同步 configStore.instances[].isRunning 的处理器 */
export function registerSyncInstancesRunningHandler(handler: SyncInstancesRunningHandler): void {
  syncInstancesRunningHandler = handler;
}

// 连接复用会产生负 ID，普通对象的数字键顺序不能代表注册时间。
const MAX_CALLBACK_IDS = 200;

function createCallbackIndex() {
  const owners = new Map<number, string | undefined>();
  return {
    register(ids: number[], instanceId?: string) {
      const evicted: number[] = [];
      for (const id of ids) {
        owners.delete(id);
        owners.set(id, instanceId);
        if (owners.size > MAX_CALLBACK_IDS) {
          const oldest = owners.keys().next().value!;
          owners.delete(oldest);
          evicted.push(oldest);
        }
      }
      return evicted;
    },
    remove(instanceId: string) {
      const removed: number[] = [];
      for (const [id, owner] of owners) {
        if (owner !== instanceId) continue;
        owners.delete(id);
        removed.push(id);
      }
      return removed;
    },
    byInstance() {
      const groups: Record<string, number[]> = {};
      for (const [id, owner] of owners) {
        if (owner !== undefined) (groups[owner] ??= []).push(id);
      }
      return groups;
    },
  };
}

const ctrlIds = createCallbackIndex();
const taskIds = createCallbackIndex();
const resIdsByName = createCallbackIndex();
const resIdsByBatch = createCallbackIndex();

function withoutIds<T>(items: Record<number, T>, ids: number[]) {
  if (!ids.length) return items;
  const next = { ...items };
  for (const id of ids) delete next[id];
  return next;
}

export const useRuntimeStore = create<RuntimeState>()(
  subscribeWithSelector((set, get) => ({
    // 当前页面
    currentPage: 'main',
    setCurrentPage: (page) => set({ currentPage: page }),

    settingsTargetSection: null,
    setSettingsTargetSection: (section) => set({ settingsTargetSection: section }),

    // 调试选项（不落盘，每次启动默认关闭）
    saveDraw: false,
    setSaveDraw: async (enabled) => {
      set({ saveDraw: enabled });
      if (!saveDrawHandler) return;
      try {
        await saveDrawHandler(enabled);
      } catch (err) {
        loggers.app.error('设置保存调试图像失败:', err);
      }
    },

    // v2.3.0: 跳过预设选择的实例（不持久化，每次启动重置）
    skippedPresetInstanceIds: new Set<string>(),
    skipPreset: (instanceId) =>
      set((state) => ({
        skippedPresetInstanceIds: new Set([...state.skippedPresetInstanceIds, instanceId]),
        showAddTaskPanel: true,
      })),

    // 全局 UI 状态
    showAddTaskPanel: false,
    setShowAddTaskPanel: (show) => {
      set({ showAddTaskPanel: show });
      if (!show) {
        hideAddTaskPanelHandler?.();
      }
    },

    // 最近添加的任务 ID
    lastAddedTaskId: null,
    clearLastAddedTaskId: () => set({ lastAddedTaskId: null }),

    // 正在播放入场动画的任务 ID 列表
    animatingTaskIds: [],
    removeAnimatingTaskId: (taskId) =>
      set((state) => ({
        animatingTaskIds: state.animatingTaskIds.filter((id) => id !== taskId),
      })),

    // 标签页动画状态
    animatingTabIds: [],
    closingTabIds: [],
    removeAnimatingTabId: (tabId) =>
      set((state) => ({
        animatingTabIds: state.animatingTabIds.filter((id) => id !== tabId),
      })),

    // 全局快捷键注册失败信息（不落盘，仅本次运行）
    globalHotkeyError: null,
    setGlobalHotkeyError: (err) => set({ globalHotkeyError: err }),

    // 后端真实 OS/架构（运行时从后端获取，不持久化）
    backendOS: '',
    backendArch: '',
    setBackendOS: (os, arch) => set({ backendOS: os, backendArch: arch }),

    // 是否为开机自启动模式
    isAutoStartMode: false,
    setIsAutoStartMode: (mode) => set({ isAutoStartMode: mode }),

    // MaaFramework 状态
    maaInitialized: false,
    maaVersion: null,
    setMaaInitialized: (initialized, version) =>
      set({
        maaInitialized: initialized,
        maaVersion: version || null,
      }),

    // 实例运行时状态
    instanceConnectionStatus: {},
    instanceResourceLoaded: {},
    instanceCurrentTaskId: {},
    instanceTaskStatus: {},

    setInstanceConnectionStatus: (instanceId, status) => {
      const previousStatus = get().instanceConnectionStatus[instanceId];
      if (previousStatus === 'Connected' && status === 'Disconnected') {
        get().clearControllerRuntimeState(instanceId);
      }

      set((state) => ({
        instanceConnectionStatus: {
          ...state.instanceConnectionStatus,
          [instanceId]: status,
        },
      }));
    },

    setInstanceResourceLoaded: (instanceId, loaded) =>
      set((state) => ({
        instanceResourceLoaded: {
          ...state.instanceResourceLoaded,
          [instanceId]: loaded,
        },
      })),

    setInstanceCurrentTaskId: (instanceId, taskId) =>
      set((state) => ({
        instanceCurrentTaskId: {
          ...state.instanceCurrentTaskId,
          [instanceId]: taskId,
        },
      })),

    setInstanceTaskStatus: (instanceId, status) =>
      set((state) => ({
        instanceTaskStatus: {
          ...state.instanceTaskStatus,
          [instanceId]: status,
        },
      })),

    // 设备列表缓存
    cachedAdbDevices: [],
    cachedWin32Windows: [],
    cachedWlrootsSockets: [],
    cachedGamescopeInstances: [],
    setCachedAdbDevices: (devices) => set({ cachedAdbDevices: devices }),
    setCachedWin32Windows: (windows) => set({ cachedWin32Windows: windows }),
    setCachedWlrootsSockets: (sockets) => set({ cachedWlrootsSockets: sockets }),
    setCachedGamescopeInstances: (instances) => set({ cachedGamescopeInstances: instances }),

    restoreBackendStates: (states, options) => {
      const skipRunning = options?.skipRunningState ?? false;
      const preserveRunningIds = new Set(options?.preserveRunningInstanceIds ?? []);
      if (typeof document !== 'undefined') {
        const startingId = document.documentElement.dataset.maanikkiStartingInstance;
        if (startingId) preserveRunningIds.add(startingId);
      }

      const backendRunningByInstanceId: Record<string, boolean> = {};
      for (const [instanceId, state] of Object.entries(states.instances)) {
        backendRunningByInstanceId[instanceId] = state.isRunning;
      }

      const syncResult = syncInstancesRunningHandler?.(backendRunningByInstanceId, {
        skipRunning,
        preserveRunningIds,
      });
      const preservedActiveRunningIds =
        syncResult instanceof Set
          ? syncResult
          : (syncResult?.preservedActiveRunningIds ?? new Set<string>());
      const commitInstancesRunning = syncResult instanceof Set ? undefined : syncResult?.commit;

      set((currentState) => {
        const connectionStatus: Record<string, ConnectionStatus> = {};
        const resourceLoaded: Record<string, boolean> = {};
        const taskStatus: Record<string, TaskStatus | null> = {};
        const instanceTaskRunStatus: Record<string, Record<string, TaskRunStatus>> = {};
        const maaTaskIdMapping: Record<string, Record<number, string>> = {};
        const instancePendingTaskIds: Record<string, number[]> = {};
        const instanceCurrentTaskIndex: Record<string, number> = {};

        for (const [instanceId, state] of Object.entries(states.instances)) {
          connectionStatus[instanceId] = state.connected ? 'Connected' : 'Disconnected';
          resourceLoaded[instanceId] = state.resourceLoaded;

          const trs = state.taskRunState;
          if (trs) {
            const statuses: Record<string, TaskRunStatus> = {};
            for (const [k, v] of Object.entries(trs.statuses)) {
              statuses[k] = v as TaskRunStatus;
            }
            instanceTaskRunStatus[instanceId] = statuses;

            const mappings: Record<number, string> = {};
            for (const [k, v] of Object.entries(trs.mappings)) {
              mappings[Number(k)] = v;
            }
            maaTaskIdMapping[instanceId] = mappings;

            instancePendingTaskIds[instanceId] = trs.pendingTaskIds ?? [];
            instanceCurrentTaskIndex[instanceId] = trs.currentTaskIndex ?? 0;

            const preserveTaskRunning = preservedActiveRunningIds.has(instanceId);
            if (skipRunning || preserveTaskRunning) {
              const existing = currentState.instanceTaskStatus[instanceId];
              if (existing) {
                taskStatus[instanceId] = existing;
              }
            } else if (state.isRunning) {
              taskStatus[instanceId] = 'Running';
            } else if (trs.overallStatus === 'Succeeded') {
              taskStatus[instanceId] = 'Succeeded';
            } else if (trs.overallStatus === 'Failed') {
              taskStatus[instanceId] = 'Failed';
            }
          }
        }

        return {
          instanceConnectionStatus: connectionStatus,
          instanceResourceLoaded: resourceLoaded,
          instanceTaskStatus: taskStatus,
          instanceTaskRunStatus,
          maaTaskIdMapping,
          instancePendingTaskIds,
          instanceCurrentTaskIndex,
          cachedAdbDevices: states.cachedAdbDevices,
          cachedWin32Windows: states.cachedWin32Windows,
          cachedWlrootsSockets: states.cachedWlrootsSockets,
          cachedGamescopeInstances: states.cachedGamescopeInstances,
        };
      });

      // 先落盘 runtimeStore（含 instanceTaskStatus），再提交 configStore.instances[].isRunning，
      // 避免同步订阅 isRunning 的监听方读到旧的 instanceTaskStatus。
      commitInstancesRunning?.();
    },

    // 更新检查状态
    updateInfo: null,
    updateCheckLoading: false,
    showUpdateDialog: false,
    setUpdateInfo: (info) => set({ updateInfo: info }),
    setUpdateCheckLoading: (loading) => set({ updateCheckLoading: loading }),
    setShowUpdateDialog: (show) => set({ showUpdateDialog: show }),

    // 下载状态
    downloadStatus: 'idle',
    downloadProgress: null,
    downloadSavePath: null,
    slowDownloadSince: null,
    setDownloadStatus: (status) => set({ downloadStatus: status, slowDownloadSince: null }),
    setDownloadProgress: (progress) =>
      set((state) => ({
        downloadProgress: progress,
        slowDownloadSince:
          progress && progress.downloadedSize > 0 && progress.speed < SLOW_DOWNLOAD_SPEED_BPS
            ? (state.slowDownloadSince ?? Date.now())
            : null,
      })),
    setDownloadSavePath: (path) => set({ downloadSavePath: path }),
    resetDownloadState: () =>
      set({
        downloadStatus: 'idle',
        downloadProgress: null,
        downloadSavePath: null,
        slowDownloadSince: null,
      }),

    // 安装状态
    showInstallConfirmModal: false,
    installStatus: 'idle',
    installError: null,
    justUpdatedInfo: null,
    setShowInstallConfirmModal: (show) =>
      set({
        showInstallConfirmModal: show,
        ...(show && { showUpdateDialog: false }),
      }),
    setInstallStatus: (status) => set({ installStatus: status }),
    setInstallError: (error) => set({ installError: error }),
    setJustUpdatedInfo: (info) => set({ justUpdatedInfo: info }),
    autoInstallPending: false,
    setAutoInstallPending: (pending) => set({ autoInstallPending: pending }),
    resetInstallState: () =>
      set({
        installStatus: 'idle',
        installError: null,
        autoInstallPending: false,
      }),

    // 任务运行状态（只读缓存，由 restoreBackendStates 填充）
    instanceTaskRunStatus: {},
    maaTaskIdMapping: {},
    instancePendingTaskIds: {},
    instanceCurrentTaskIndex: {},

    findMaaTaskIdBySelectedTaskId: (instanceId, selectedTaskId) => {
      const mapping = get().maaTaskIdMapping[instanceId];
      if (!mapping) return null;
      for (const [maaTaskIdStr, taskId] of Object.entries(mapping)) {
        if (taskId === selectedTaskId) {
          return Number(maaTaskIdStr);
        }
      }
      return null;
    },

    clearTaskRunStatus: (instanceId) => {
      set((state) => ({
        instanceTaskRunStatus: Object.fromEntries(
          Object.entries(state.instanceTaskRunStatus).filter(([id]) => id !== instanceId),
        ),
        maaTaskIdMapping: Object.fromEntries(
          Object.entries(state.maaTaskIdMapping).filter(([id]) => id !== instanceId),
        ),
        instancePendingTaskIds: Object.fromEntries(
          Object.entries(state.instancePendingTaskIds).filter(([id]) => id !== instanceId),
        ),
        instanceCurrentTaskIndex: Object.fromEntries(
          Object.entries(state.instanceCurrentTaskIndex).filter(([id]) => id !== instanceId),
        ),
      }));
    },

    clearControllerRuntimeState: (instanceId) => {
      useLogStore.getState().clearLogs(instanceId);
      get().clearTaskRunStatus(instanceId);
      get().clearCallbackIds(instanceId);

      set((state) => {
        const { [instanceId]: _removedConnectionStatus, ...restConnectionStatus } =
          state.instanceConnectionStatus;
        const { [instanceId]: _removedResourceLoaded, ...restResourceLoaded } =
          state.instanceResourceLoaded;
        const { [instanceId]: _removedCurrentTaskId, ...restCurrentTaskId } =
          state.instanceCurrentTaskId;
        const { [instanceId]: _removedTaskStatus, ...restTaskStatus } = state.instanceTaskStatus;

        return {
          instanceConnectionStatus: restConnectionStatus,
          instanceResourceLoaded: restResourceLoaded,
          instanceCurrentTaskId: restCurrentTaskId,
          instanceTaskStatus: restTaskStatus,
          scheduleExecutions: Object.fromEntries(
            Object.entries(state.scheduleExecutions).filter(([id]) => id !== instanceId),
          ),
        };
      });
    },

    // 定时执行状态
    scheduleExecutions: {},

    setScheduleExecution: (instanceId, info) =>
      set((state) => ({
        scheduleExecutions: info
          ? { ...state.scheduleExecutions, [instanceId]: info }
          : Object.fromEntries(
              Object.entries(state.scheduleExecutions).filter(([id]) => id !== instanceId),
            ),
      })),

    clearScheduleExecution: (instanceId) =>
      set((state) => ({
        scheduleExecutions: Object.fromEntries(
          Object.entries(state.scheduleExecutions).filter(([id]) => id !== instanceId),
        ),
      })),

    // 回调 ID 与名称的映射
    ctrlIdToName: {},
    ctrlIdToType: {},
    instanceCtrlIds: {},
    resIdToName: {},
    resBatchInfo: {},
    taskIdToName: {},
    entryToTaskName: {},

    clearCallbackIds: (instanceId) =>
      set((state) => {
        const controllers = ctrlIds.remove(instanceId);
        const tasks = taskIds.remove(instanceId);
        const resources = resIdsByName.remove(instanceId);
        const batches = resIdsByBatch.remove(instanceId);
        if (!controllers.length && !tasks.length && !resources.length && !batches.length) return state;
        return {
          ctrlIdToName: withoutIds(state.ctrlIdToName, controllers),
          ctrlIdToType: withoutIds(state.ctrlIdToType, controllers),
          instanceCtrlIds: ctrlIds.byInstance(),
          taskIdToName: withoutIds(state.taskIdToName, tasks),
          resIdToName: withoutIds(state.resIdToName, resources),
          resBatchInfo: withoutIds(state.resBatchInfo, batches),
        };
      }),

    registerCtrlIdName: (instanceId, ctrlId, name, type) =>
      set((state) => {
        const expired = ctrlIds.register([ctrlId], instanceId);
        return {
          ctrlIdToName: { ...withoutIds(state.ctrlIdToName, expired), [ctrlId]: name },
          ctrlIdToType: { ...withoutIds(state.ctrlIdToType, expired), [ctrlId]: type },
          instanceCtrlIds: ctrlIds.byInstance(),
        };
      }),

    registerResIdName: (resId, name, instanceId) =>
      set((state) => {
        const expired = resIdsByName.register([resId], instanceId);
        return { resIdToName: { ...withoutIds(state.resIdToName, expired), [resId]: name } };
      }),

    registerResBatch: (resIds, instanceId) =>
      set((state) => {
        const recent = resIds.slice(-MAX_CALLBACK_IDS);
        const expired = resIdsByBatch.register(recent, instanceId);
        const newBatchInfo = { ...withoutIds(state.resBatchInfo, expired) };
        recent.forEach((resId, index) => {
          newBatchInfo[resId] = {
            isFirst: index === 0 && recent.length === resIds.length,
            isLast: index === recent.length - 1,
          };
        });
        return { resBatchInfo: newBatchInfo };
      }),

    registerTaskIdName: (taskId, name, instanceId) =>
      set((state) => {
        const expired = taskIds.register([taskId], instanceId);
        return { taskIdToName: { ...withoutIds(state.taskIdToName, expired), [taskId]: name } };
      }),

    registerEntryTaskName: (entry, name) =>
      set((state) => ({
        entryToTaskName: { ...state.entryToTaskName, [entry]: name },
      })),

    getCtrlName: (ctrlId) => get().ctrlIdToName[ctrlId],
    getCtrlType: (ctrlId) => get().ctrlIdToType[ctrlId],
    getResName: (resId) => get().resIdToName[resId],
    getResBatchInfo: (resId) => get().resBatchInfo[resId],
  })),
);
