// 应用状态兼容聚合 Facade
// 底层按变更频率与领域职责拆分为三个高内聚独立 Store：
// - configStore.ts: 持久化配置、实例/任务 CRUD、布局与偏好设置
// - runtimeStore.ts: MAA 连接/任务运行态、设备缓存、回调映射、更新下载/安装态与瞬态 UI
// - logStore.ts: 高频易失日志缓冲区与实时状态（避免日志刷屏拖累配置/界面订阅者）
//
// 新代码推荐按需直接订阅 useConfigStore / useRuntimeStore / useLogStore，
// 既有代码通过 useAppStore 访问全部状态和动作保持 100% 向后兼容。

import { create } from 'zustand';
import { subscribeWithSelector } from 'zustand/middleware';
import { flushConfig, flushSaveConfig, useConfigStore } from './configStore';
import { useLogStore } from './logStore';
import { SLOW_DOWNLOAD_DURATION_MS, useRuntimeStore } from './runtimeStore';
import type { AppState } from './types';

export { flushConfig, flushSaveConfig, SLOW_DOWNLOAD_DURATION_MS };
export { useConfigStore } from './configStore';
export { useLogStore } from './logStore';
export { useRuntimeStore } from './runtimeStore';

// 重新导出类型供外部使用（保持既有导出面 100% 兼容）
export type {
  AppState,
  ConfigState,
  DownloadProgress,
  DownloadStatus,
  InstallStatus,
  JustUpdatedInfo,
  Language,
  LogEntry,
  LogKind,
  LogState,
  LogType,
  LogViewMode,
  PageView,
  RuntimeState,
  ScheduleExecutionInfo,
  TaskRunStatus,
  Theme,
  UpdateInfo,
} from './types';

const configKeys = new Set(Object.keys(useConfigStore.getState()));
const runtimeKeys = new Set(Object.keys(useRuntimeStore.getState()));
const logKeys = new Set(Object.keys(useLogStore.getState()));

function buildMergedState(): AppState {
  return {
    ...useConfigStore.getState(),
    ...useRuntimeStore.getState(),
    ...useLogStore.getState(),
  };
}

export const useAppStore = create<AppState>()(subscribeWithSelector(() => buildMergedState()));

const rawSetAppState = useAppStore.setState;

// 将三个子 Store 的状态变更同步镜像到兼容聚合 Facade
useConfigStore.subscribe((nextConfig) => {
  rawSetAppState(nextConfig, false);
});

useRuntimeStore.subscribe((nextRuntime) => {
  rawSetAppState(nextRuntime, false);
});

useLogStore.subscribe((nextLog) => {
  rawSetAppState(nextLog, false);
});

// 拦截直接调用 useAppStore.setState(...)，按字段所属领域路由写回对应子 Store，
// 确保子 Store 始终为单一真相来源（Single Source of Truth）。
useAppStore.setState = ((partial, replace) => {
  const nextPartial =
    typeof partial === 'function' ? partial(useAppStore.getState()) : partial;
  if (!nextPartial || typeof nextPartial !== 'object') {
    return;
  }

  const configPatch: Record<string, unknown> = {};
  const runtimePatch: Record<string, unknown> = {};
  const logPatch: Record<string, unknown> = {};
  let hasConfig = false;
  let hasRuntime = false;
  let hasLog = false;

  for (const [key, value] of Object.entries(nextPartial)) {
    if (logKeys.has(key)) {
      logPatch[key] = value;
      hasLog = true;
    } else if (runtimeKeys.has(key)) {
      runtimePatch[key] = value;
      hasRuntime = true;
    } else if (configKeys.has(key)) {
      configPatch[key] = value;
      hasConfig = true;
    }
  }

  if (hasConfig) useConfigStore.setState(configPatch as never, Boolean(replace) as never);
  if (hasRuntime) useRuntimeStore.setState(runtimePatch as never, Boolean(replace) as never);
  if (hasLog) useLogStore.setState(logPatch as never, Boolean(replace) as never);
}) as typeof useAppStore.setState;
