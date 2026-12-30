import i18n, { getInterfaceLangKey, setLanguage as setI18nLanguage } from '@/i18n';
import {
  cacheBackendAppearance,
  cacheBackendLayout,
  getBackendAppearance,
  getBackendLayout,
  loadWebUIAppearance,
  loadWebUILayout,
  patchWebUIAppearance,
  patchWebUILayout,
} from '@/services/appearanceStorage';
import { saveConfig } from '@/services/configService';
import { isTelemetryBlockedByBuild, setTelemetryEnabled } from '@/services/telemetryService';
import {
  type AccentColor,
  applyTheme,
  clearCustomAccents,
  type CustomAccent,
  registerCustomAccent,
  resolveThemeMode,
  unregisterCustomAccent,
} from '@/themes';
import type {
  LegacyActionConfig,
  MxuConfig,
  RecentlyClosedInstance,
  SavedTask,
} from '@/types/config';
import {
  clampAddTaskPanelHeight,
  DEFAULT_MAX_LOGS_PER_INSTANCE,
  defaultAddTaskPanelHeight,
  defaultMirrorChyanSettings,
  defaultWindowSize,
  normalizeAddTaskPanelHeight,
} from '@/types/config';
import { normalizeExplorationSettings } from '@/types/exploration';
import type {
  ActionConfig,
  Instance,
  OptionDefinition,
  OptionValue,
  ProjectInterface,
  SchedulePolicy,
  SelectedTask,
} from '@/types/interface';
import {
  buildPretaskDef,
  getPretaskItem,
  getPretaskItems,
  isPretaskName,
  pretaskName,
  resolveCompatTaskDef,
} from '@/types/pretasks';
import { getMxuSpecialTask, isMxuSpecialTask, MXU_SPECIAL_TASKS } from '@/types/specialTasks';
import { decryptCdk, encryptCdk } from '@/utils/cdkCrypto';
import { isTaskAvailable } from '@/utils/developerTasks';
import { loggers } from '@/utils/logger';
import { migrateNikkiOptionValues, retireGlowPrepTask } from '@/utils/nikkiOptions';
import {
  decryptPasswordOptionValues,
  encryptPasswordOptionValues,
} from '@/utils/passwordOptionValues';
import { isTauri } from '@/utils/paths';
import { cacheTaskEnabledForController } from '@/utils/taskControllerCache';
import { invoke } from '@tauri-apps/api/core';
import { create } from 'zustand';
import { subscribeWithSelector } from 'zustand/middleware';
import { shallow } from 'zustand/shallow';
import {
  convertPresetOptionValue,
  generateId,
  getCurrentControllerAndResource,
  initializeAllOptionValues,
  initializeNestedOptionsForChange,
  isControllerAllowed,
  isResourceAllowed,
  isTaskCompatible,
  mapInstance,
  mapInstanceTasks,
  mapTask,
  moveItem,
  sanitizeOptionValues,
} from './helpers';
import { registerLogLimitProvider, scheduleCurrentLogPersistence } from './logStore';
import {
  registerHideAddTaskPanelHandler,
  registerSyncInstancesRunningHandler,
  useRuntimeStore,
} from './runtimeStore';
import type { ConfigState } from './types';

/** 将“最小化到托盘”设置同步到 Tauri 后端；非 Tauri 环境（WebUI）无托盘，直接跳过 */
async function syncMinimizeToTray(enabled: boolean): Promise<void> {
  if (!isTauri()) return;
  await invoke('set_minimize_to_tray', { enabled });
}

function normalizeSchedulePolicies(inst: {
  schedulePolicies?: SchedulePolicy[];
}): SchedulePolicy[] | undefined {
  if (!inst.schedulePolicies) return undefined;
  return inst.schedulePolicies.map((policy) => ({
    id: policy.id,
    name: policy.name,
    enabled: policy.enabled,
    weekdays: policy.weekdays,
    times: Array.isArray(policy.times) ? policy.times : [],
  }));
}

function migratePreActions(inst: {
  preActions?: ActionConfig[];
  preAction?: LegacyActionConfig;
}): ActionConfig[] | undefined {
  if (inst.preActions && inst.preActions.length > 0) {
    return inst.preActions.map((a) => (a.id ? a : { ...a, id: generateId() }));
  }
  if (inst.preAction) {
    return [{ ...inst.preAction, id: generateId() }];
  }
  return undefined;
}

function legacyFishingOptions(
  instances: { tasks: { taskName: string; optionValues?: Record<string, OptionValue> }[] }[],
) {
  const values =
    instances.flatMap((instance) => instance.tasks).find((task) => task.taskName === 'fishing')
      ?.optionValues ?? {};
  return Object.fromEntries(Object.entries(values).filter(([key]) => key.startsWith('Fishing')));
}

function cleanOptionValues(
  optionValues: Record<string, OptionValue>,
  pi: ProjectInterface | null,
): Record<string, OptionValue> {
  if (!pi?.option) return {};
  return sanitizeOptionValues(migrateNikkiOptionValues(optionValues), pi.option, (message) =>
    loggers.config.warn(message),
  );
}

function restoreOptionValuesFromConfig(
  optionValues: Record<string, OptionValue>,
  pi: ProjectInterface | null,
  projectName?: string,
): Record<string, OptionValue> {
  const cleaned = cleanOptionValues(optionValues, pi);
  if (!pi?.option) return cleaned;
  return decryptPasswordOptionValues(cleaned, pi.option, projectName);
}

function persistOptionValues(
  optionValues: Record<string, OptionValue>,
  pi: ProjectInterface | null,
  projectName?: string,
): Record<string, OptionValue> {
  if (!pi?.option) return optionValues;
  return encryptPasswordOptionValues(optionValues, pi.option, projectName);
}

function updateSelectedName(
  selectedNames: Record<string, string>,
  instanceId: string,
  name: string | undefined,
): Record<string, string> {
  const updatedNames = { ...selectedNames };
  if (name === undefined) {
    delete updatedNames[instanceId];
  } else {
    updatedNames[instanceId] = name;
  }
  return updatedNames;
}

function isTaskControllerCompatible(
  taskDef: { controller?: string[] } | undefined,
  controllerName: string | undefined,
): boolean {
  return isControllerAllowed(taskDef, controllerName, 'allow');
}

function resolveTaskEnabledForController(
  task: SelectedTask,
  taskDef: { controller?: string[] } | undefined,
  previousControllerName: string | undefined,
  controllerName: string,
  enabledByController: Record<string, boolean>,
): boolean {
  if (!isTaskControllerCompatible(taskDef, controllerName)) return false;

  if (Object.prototype.hasOwnProperty.call(enabledByController, controllerName)) {
    return enabledByController[controllerName];
  }

  if (isTaskControllerCompatible(taskDef, previousControllerName)) {
    return task.enabled;
  }

  const cachedEntries = Object.entries(enabledByController);
  for (let index = cachedEntries.length - 1; index >= 0; index -= 1) {
    const [cachedControllerName, enabled] = cachedEntries[index];
    if (isTaskControllerCompatible(taskDef, cachedControllerName)) return enabled;
  }

  return task.enabled;
}

const MAX_RECENTLY_CLOSED = 30;

const RETIRED_ACCENTS = new Set<string>([
  'emerald',
  'lava',
  'titanium',
  'celadon',
  'danxia',
  'deepsea',
  'cambrian',
  'pearl',
]);

export const useConfigStore = create<ConfigState>()(
  subscribeWithSelector((set, get) => ({
    configPersistenceReady: false,
    setConfigPersistenceReady: (ready) => set({ configPersistenceReady: ready }),

    // 主题和语言
    theme: 'light',
    accentColor: 'rosegold',
    language: 'system',
    backgroundImage: undefined,
    backgroundOpacity: 50,
    confirmBeforeDelete: false,
    maxLogsPerInstance: DEFAULT_MAX_LOGS_PER_INSTANCE,
    autoClearLogsOnLaunch: true,
    logRetentionDays: 30,
    lastLogCleanupAt: 0,
    helpImproveSoftware: true,
    helpImproveRouteTelemetry: true,
    helpImproveBlessingStats: true,
    helpImproveTaskStats: true,
    customAccents: [],
    setTheme: (theme) => {
      set({ theme });
      const mode = resolveThemeMode(theme);
      applyTheme(mode, get().accentColor);
      if (!isTauri()) patchWebUIAppearance({ theme });
    },
    setAccentColor: (accent) => {
      set({ accentColor: accent });
      const { theme } = get();
      const mode = resolveThemeMode(theme);
      applyTheme(mode, accent);
      if (!isTauri()) patchWebUIAppearance({ accentColor: accent });
    },
    setLanguage: (lang) => {
      set({ language: lang });
      setI18nLanguage(lang);
      if (!isTauri()) patchWebUIAppearance({ language: lang });
    },
    setBackgroundImage: (path) => {
      set({ backgroundImage: path });
      if (!isTauri()) patchWebUIAppearance({ backgroundImage: path });
    },
    setBackgroundOpacity: (opacity) => {
      const clamped = Math.max(0, Math.min(100, opacity));
      set({ backgroundOpacity: clamped });
      if (!isTauri()) patchWebUIAppearance({ backgroundOpacity: clamped });
    },
    setConfirmBeforeDelete: (enabled) => set({ confirmBeforeDelete: enabled }),
    setMaxLogsPerInstance: (value) => {
      set({
        maxLogsPerInstance: Math.max(100, Math.min(10000, Math.floor(value))),
      });
      scheduleCurrentLogPersistence();
    },
    setAutoClearLogsOnLaunch: (enabled) => set({ autoClearLogsOnLaunch: enabled }),
    setLogRetentionDays: (days) => {
      if ([0, 7, 30, 90].includes(days)) set({ logRetentionDays: days, lastLogCleanupAt: 0 });
    },
    setLastLogCleanupAt: (timestamp) => set({ lastLogCleanupAt: timestamp }),
    setHelpImproveSoftware: (enabled) => {
      const blocked = isTelemetryBlockedByBuild(get().projectInterface);
      const next = blocked ? false : enabled;
      const routeNext = blocked ? false : get().helpImproveRouteTelemetry;
      set({ helpImproveSoftware: next });
      void setTelemetryEnabled(next, routeNext);
    },
    setHelpImproveRouteTelemetry: (enabled) => {
      const blocked = isTelemetryBlockedByBuild(get().projectInterface);
      const next = blocked ? false : enabled;
      const diagNext = blocked ? false : get().helpImproveSoftware;
      set({ helpImproveRouteTelemetry: next });
      void setTelemetryEnabled(diagNext, next);
    },
    setHelpImproveBlessingStats: (enabled) => {
      const blocked = isTelemetryBlockedByBuild(get().projectInterface);
      set({ helpImproveBlessingStats: blocked ? false : enabled });
    },
    setHelpImproveTaskStats: (enabled) => {
      const blocked = isTelemetryBlockedByBuild(get().projectInterface);
      set({ helpImproveTaskStats: blocked ? false : enabled });
    },
    addCustomAccent: (accent) => {
      set((state) => ({ customAccents: [...state.customAccents, accent] }));
      registerCustomAccent(accent);
      const { theme, accentColor } = get();
      if (accentColor === accent.name) {
        applyTheme(resolveThemeMode(theme), accent.name);
      }
      if (!isTauri()) patchWebUIAppearance({ customAccents: get().customAccents });
    },
    updateCustomAccent: (id, accent) => {
      const oldAccent = get().customAccents.find((a) => a.id === id);
      set((state) => ({
        customAccents: state.customAccents.map((a) => (a.id === id ? accent : a)),
      }));
      if (oldAccent) unregisterCustomAccent(oldAccent.name);
      registerCustomAccent(accent);
      const { theme, accentColor } = get();
      if (accentColor === accent.name) {
        applyTheme(resolveThemeMode(theme), accent.name);
      }
      if (!isTauri()) patchWebUIAppearance({ customAccents: get().customAccents });
    },
    removeCustomAccent: (id) => {
      const accent = get().customAccents.find((a) => a.id === id);
      if (!accent) return;
      unregisterCustomAccent(accent.name);
      set((state) => ({ customAccents: state.customAccents.filter((a) => a.id !== id) }));
      const { theme, accentColor } = get();
      if (accentColor === accent.name) {
        const defaultAccent: AccentColor = 'rosegold';
        set({ accentColor: defaultAccent });
        applyTheme(resolveThemeMode(theme), defaultAccent);
        if (!isTauri()) patchWebUIAppearance({ accentColor: defaultAccent });
      }
      if (!isTauri()) patchWebUIAppearance({ customAccents: get().customAccents });
    },
    reorderCustomAccents: (oldIndex, newIndex) => {
      set((state) => ({ customAccents: moveItem(state.customAccents, oldIndex, newIndex) }));
      if (!isTauri()) patchWebUIAppearance({ customAccents: get().customAccents });
    },

    hotkeys: { startTasks: 'F10', stopTasks: 'F11' },
    setHotkeys: (hotkeys) => set({ hotkeys }),

    // Interface 数据
    projectInterface: null,
    interfaceTranslations: {},
    basePath: '.',
    dataPath: '.',
    setProjectInterface: (pi) =>
      set((state) => ({
        projectInterface: pi,
        globalOptionValues:
          pi?.global_option && pi.option
            ? initializeAllOptionValues(pi.global_option, pi.option, {
                ...state.globalOptionValues,
              })
            : state.globalOptionValues,
      })),
    setInterfaceTranslations: (lang, translations) =>
      set((state) => ({
        interfaceTranslations: { ...state.interfaceTranslations, [lang]: translations },
      })),
    setBasePath: (path) => set({ basePath: path }),
    setDataPath: (path) => set({ dataPath: path }),

    // 多开实例
    instances: [],
    activeInstanceId: null,
    nextInstanceNumber: 1,

    createInstance: (name, exactName) => {
      const id = generateId();
      const instanceNumber = get().nextInstanceNumber;
      const pi = get().projectInterface;

      const defaultTasks: SelectedTask[] = [];
      if (pi) {
        const defaultControllerName = pi.controller[0]?.name;
        const definitions = [
          ...getPretaskItems(pi).filter((item) => item.default_check).map(buildPretaskDef),
          ...pi.task,
        ];
        definitions.forEach((task) => {
          if (!isPretaskName(task.name) && !task.default_check) return;
          const isControllerCompatible = isControllerAllowed(task, defaultControllerName, 'deny');
          const optionValues =
            task.option && pi.option ? initializeAllOptionValues(task.option, pi.option) : {};
          defaultTasks.push({
            id: generateId(),
            taskName: task.name,
            enabled: isControllerCompatible,
            optionValues,
            expanded: true,
          });
        });
      }

      const defaultControllerNameValue = pi?.controller[0]?.name;
      const defaultResourceNameValue = pi?.resource[0]?.name;

      const newInstance: Instance = {
        id,
        name:
          exactName && name
            ? name
            : name
              ? `${name} ${instanceNumber}`
              : `Config ${instanceNumber}`,
        controllerName: defaultControllerNameValue,
        resourceName: defaultResourceNameValue,
        selectedTasks: defaultTasks,
        isRunning: false,
      };

      const newTaskIds = defaultTasks.map((t) => t.id);

      set((state) => {
        const newSelectedController = { ...state.selectedController };
        const newSelectedResource = { ...state.selectedResource };
        if (defaultControllerNameValue) newSelectedController[id] = defaultControllerNameValue;
        if (defaultResourceNameValue) newSelectedResource[id] = defaultResourceNameValue;

        return {
          instances: [...state.instances, newInstance],
          activeInstanceId: id,
          nextInstanceNumber: state.nextInstanceNumber + 1,
          selectedController: newSelectedController,
          selectedResource: newSelectedResource,
        };
      });

      const hasPresets = (get().projectInterface?.preset?.length ?? 0) > 0;
      useRuntimeStore.setState((rt) => ({
        showAddTaskPanel: !hasPresets,
        animatingTaskIds: [...rt.animatingTaskIds, ...newTaskIds],
        animatingTabIds: [...rt.animatingTabIds, id],
      }));

      return id;
    },

    removeInstance: (id) => {
      useRuntimeStore.getState().clearControllerRuntimeState(id);

      set((state) => {
        const instanceToClose = state.instances.find((i) => i.id === id);
        const newInstances = state.instances.filter((i) => i.id !== id);
        let newActiveId = state.activeInstanceId;

        if (state.activeInstanceId === id) {
          newActiveId = newInstances.length > 0 ? newInstances[0].id : null;
        }

        let newRecentlyClosed = state.recentlyClosed;
        if (instanceToClose) {
          const closedRecord: RecentlyClosedInstance = {
            id: instanceToClose.id,
            name: instanceToClose.name,
            closedAt: Date.now(),
            controllerId: instanceToClose.controllerId,
            resourceId: instanceToClose.resourceId,
            controllerName: instanceToClose.controllerName,
            resourceName: instanceToClose.resourceName,
            savedDevice: instanceToClose.savedDevice,
            tasks: instanceToClose.selectedTasks.map((t) => ({
              id: t.id,
              taskName: t.taskName,
              customName: t.customName,
              enabled: t.enabled,
              enabledByController: cacheTaskEnabledForController(
                t.enabledByController,
                instanceToClose.controllerName,
                t.enabled,
              ),
              optionValues: t.optionValues,
              expanded: t.expanded,
              collapsedOptions: t.collapsedOptions,
            })),
            schedulePolicies: instanceToClose.schedulePolicies,
            preActions: instanceToClose.preActions,
          };
          newRecentlyClosed = [closedRecord, ...state.recentlyClosed].slice(0, MAX_RECENTLY_CLOSED);
        }

        const autoStartUpdate: Partial<ConfigState> = {};
        if (state.autoStartInstanceId === id) {
          autoStartUpdate.autoStartInstanceId = undefined;
          autoStartUpdate.autoRunOnLaunch = false;
          autoStartUpdate.autoStartRemovedInstanceName = instanceToClose?.name;
        }

        return {
          instances: newInstances,
          activeInstanceId: newActiveId,
          recentlyClosed: newRecentlyClosed,
          ...autoStartUpdate,
        };
      });
    },

    setActiveInstance: (id) => set({ activeInstanceId: id }),

    updateInstance: (id, updates) =>
      set((state) => ({
        instances: mapInstance(state.instances, id, (i) => ({ ...i, ...updates })),
        ...(Object.prototype.hasOwnProperty.call(updates, 'controllerName') && {
          selectedController: updateSelectedName(
            state.selectedController,
            id,
            updates.controllerName,
          ),
        }),
        ...(Object.prototype.hasOwnProperty.call(updates, 'resourceName') && {
          selectedResource: updateSelectedName(state.selectedResource, id, updates.resourceName),
        }),
      })),

    renameInstance: (id, newName) =>
      set((state) => ({
        instances: mapInstance(state.instances, id, (i) => ({ ...i, name: newName })),
      })),

    reorderInstances: (oldIndex, newIndex) =>
      set((state) => ({ instances: moveItem(state.instances, oldIndex, newIndex) })),

    startTabCloseAnimation: (tabId) => {
      if (get().instances.length <= 1) return;
      useRuntimeStore.setState((rt) => ({
        closingTabIds: [...rt.closingTabIds, tabId],
      }));
      setTimeout(() => {
        useRuntimeStore.setState((rt) => ({
          closingTabIds: rt.closingTabIds.filter((id) => id !== tabId),
        }));
        get().removeInstance(tabId);
      }, 120);
    },

    getActiveInstance: () => {
      const state = get();
      return state.instances.find((i) => i.id === state.activeInstanceId) || null;
    },

    // 任务操作
    addTaskToInstance: (instanceId, task, options) => {
      const pi = get().projectInterface;
      if (!pi) return;

      const optionValues =
        task.option && pi.option ? initializeAllOptionValues(task.option, pi.option) : {};
      const shouldExpand = !!(task.option && task.option.length > 0) || !!task.description;

      const newTask: SelectedTask = {
        id: generateId(),
        taskName: task.name,
        enabled: true,
        optionValues,
        expanded: shouldExpand,
      };

      set((state) => ({
        instances: mapInstanceTasks(state.instances, instanceId, (tasks) =>
          options?.prepend ? [newTask, ...tasks] : [...tasks, newTask],
        ),
      }));

      useRuntimeStore.setState((rt) => ({
        lastAddedTaskId: newTask.id,
        animatingTaskIds: [...rt.animatingTaskIds, newTask.id],
      }));
    },

    applyPreset: (instanceId, presetName) => {
      const pi = get().projectInterface;
      if (!pi?.preset) return;

      const preset = pi.preset.find((p) => p.name === presetName);
      if (!preset) return;

      const newTasks: SelectedTask[] = [];

      for (const presetTask of preset.task) {
        const prerequisite = getPretaskItems(pi).find(
          (item) => item.name === presetTask.name || pretaskName(item) === presetTask.name,
        );
        const taskDef =
          pi.task.find((t) => t.name === presetTask.name) ||
          (prerequisite ? buildPretaskDef(prerequisite) : undefined);
        if (!taskDef) {
          loggers.task.warn(
            `[applyPreset] Task "${presetTask.name}" referenced in preset "${presetName}" not found in project interface and will be skipped.`,
          );
          continue;
        }

        const optionValues =
          taskDef.option && pi.option ? initializeAllOptionValues(taskDef.option, pi.option) : {};

        if (presetTask.option && pi.option) {
          for (const [optionKey, presetValue] of Object.entries(presetTask.option)) {
            const converted = convertPresetOptionValue(optionKey, presetValue, pi.option);
            if (converted) optionValues[optionKey] = converted;
          }
        }

        newTasks.push({
          id: generateId(),
          taskName: taskDef.name,
          enabled: presetTask.enabled !== false,
          optionValues,
          expanded: true,
        });
      }

      set((state) => ({
        instances: mapInstanceTasks(state.instances, instanceId, () => newTasks),
      }));
    },

    addMxuSpecialTask: (instanceId, taskName, initialValues, taskOptions) => {
      const specialTask = getMxuSpecialTask(taskName);
      if (!specialTask) {
        loggers.task.warn(`未找到特殊任务定义: ${taskName}`);
        return '';
      }

      const optionValues: Record<string, OptionValue> = {};
      for (const [optionKey, optionDef] of Object.entries(specialTask.optionDefs) as [
        string,
        OptionDefinition,
      ][]) {
        if (optionDef.type === 'input') {
          const values: Record<string, string> = {};
          for (const input of optionDef.inputs || []) {
            values[input.name] = initialValues?.[input.name] ?? input.default ?? '';
          }
          optionValues[optionKey] = { type: 'input', values };
        } else if (optionDef.type === 'switch') {
          const overridden = taskOptions?.switchOverrides?.[optionKey];
          if (overridden !== undefined) {
            optionValues[optionKey] = { type: 'switch', value: overridden };
          } else {
            const defaultCase = optionDef.default_case;
            const isOn = defaultCase === 'Yes' || defaultCase === optionDef.cases[0]?.name;
            optionValues[optionKey] = { type: 'switch', value: isOn };
          }
        } else if (optionDef.type === 'checkbox') {
          const defaultCases = optionDef.default_case || [];
          optionValues[optionKey] = { type: 'checkbox', caseNames: [...defaultCases] };
        } else if (optionDef.type === 'select') {
          const caseName =
            (optionDef.default_case as string | undefined) || optionDef.cases?.[0]?.name || '';
          optionValues[optionKey] = { type: 'select', caseName };
        } else if (optionDef.type === 'hotkey') {
          const values: Record<string, string> = {};
          for (const input of optionDef.hotkeys || []) {
            values[input.name] = initialValues?.[input.name] ?? input.default ?? '';
          }
          optionValues[optionKey] = { type: 'hotkey', values };
        }
      }

      const newTask: SelectedTask = {
        id: generateId(),
        taskName,
        customName: taskOptions?.customName,
        enabled: taskOptions?.enabled ?? true,
        optionValues,
        expanded: taskOptions?.expanded ?? true,
      };

      set((state) => ({
        instances: mapInstanceTasks(state.instances, instanceId, (tasks) => [...tasks, newTask]),
      }));

      useRuntimeStore.setState((rt) => ({
        lastAddedTaskId: newTask.id,
        animatingTaskIds: [...rt.animatingTaskIds, newTask.id],
      }));

      return newTask.id;
    },

    removeTaskFromInstance: (instanceId, taskId) =>
      set((state) => ({
        instances: mapInstanceTasks(state.instances, instanceId, (tasks) =>
          tasks.filter((t) => t.id !== taskId),
        ),
      })),

    reorderTasks: (instanceId, oldIndex, newIndex) =>
      set((state) => ({
        instances: mapInstanceTasks(state.instances, instanceId, (tasks) =>
          moveItem(tasks, oldIndex, newIndex),
        ),
      })),

    toggleTaskEnabled: (instanceId, taskId) =>
      set((state) => ({
        instances: mapTask(state.instances, instanceId, taskId, (t) => {
          if (t.runOnce) return { ...t, enabled: false, runOnce: false };
          return { ...t, enabled: !t.enabled, runOnce: false };
        }),
      })),

    setTaskRunOnce: (instanceId, taskId, runOnce) =>
      set((state) => ({
        instances: mapTask(state.instances, instanceId, taskId, (t) =>
          runOnce ? { ...t, enabled: false, runOnce: true } : { ...t, runOnce: false },
        ),
      })),

    clearAllTaskRunOnce: (instanceId) =>
      set((state) => ({
        instances: mapInstanceTasks(state.instances, instanceId, (tasks) =>
          tasks.map((t) => (t.runOnce ? { ...t, runOnce: false } : t)),
        ),
      })),

    toggleTaskExpanded: (instanceId, taskId) =>
      set((state) => ({
        instances: mapTask(state.instances, instanceId, taskId, (t) => ({
          ...t,
          expanded: !t.expanded,
        })),
      })),

    toggleOptionCollapsed: (instanceId, taskId, optionKey) =>
      set((state) => ({
        instances: mapTask(state.instances, instanceId, taskId, (t) => ({
          ...t,
          collapsedOptions: {
            ...(t.collapsedOptions ?? {}),
            [optionKey]: !t.collapsedOptions?.[optionKey],
          },
        })),
      })),

    setTaskOptionValue: (instanceId, taskId, optionKey, value) => {
      const pi = get().projectInterface;
      set((state) => ({
        instances: mapTask(state.instances, instanceId, taskId, (t) => {
          const newOptionValues = { ...t.optionValues, [optionKey]: value };
          initializeNestedOptionsForChange(optionKey, value, pi?.option, newOptionValues);
          return { ...t, optionValues: newOptionValues };
        }),
      }));
    },

    globalOptionValues: {},
    setGlobalOptionValue: (optionKey, value) => {
      const pi = get().projectInterface;
      set((state) => {
        const newValues = { ...state.globalOptionValues, [optionKey]: value };
        initializeNestedOptionsForChange(optionKey, value, pi?.option, newValues);
        return { globalOptionValues: newValues };
      });
    },

    selectAllTasks: (instanceId, enabled) =>
      set((state) => {
        const { controllerName, resourceName } = getCurrentControllerAndResource(state, instanceId);
        return {
          instances: mapInstanceTasks(state.instances, instanceId, (tasks) =>
            tasks.map((t) => {
              if (!enabled) return { ...t, enabled: false, runOnce: false };
              const taskDef = resolveCompatTaskDef(state.projectInterface, t.taskName);
              if (
                !isTaskAvailable(taskDef, state.devMode) ||
                !isTaskCompatible(taskDef, controllerName, resourceName)
              ) {
                return { ...t, enabled: false, runOnce: false };
              }
              return { ...t, enabled: true, runOnce: false };
            }),
          ),
        };
      }),

    collapseAllTasks: (instanceId, expanded) =>
      set((state) => ({
        instances: mapInstanceTasks(state.instances, instanceId, (tasks) =>
          tasks.map((t) => ({ ...t, expanded })),
        ),
      })),

    renameTask: (instanceId, taskId, newName) =>
      set((state) => ({
        instances: mapTask(state.instances, instanceId, taskId, (t) => ({
          ...t,
          customName: newName || undefined,
        })),
      })),

    duplicateTask: (instanceId, taskId) => {
      const state = get();
      const instance = state.instances.find((i) => i.id === instanceId);
      if (!instance) return;
      const taskIndex = instance.selectedTasks.findIndex((t) => t.id === taskId);
      if (taskIndex === -1) return;

      const originalTask = instance.selectedTasks[taskIndex];
      const copySuffix = i18n.t('common.copySuffix');
      let newCustomName: string;
      if (originalTask.customName) {
        newCustomName = `${originalTask.customName}${copySuffix}`;
      } else {
        const taskDef = state.projectInterface?.task.find((t) => t.name === originalTask.taskName);
        const langKey = getInterfaceLangKey(state.language);
        const originalLabel =
          state.resolveI18nText(taskDef?.label, langKey) || taskDef?.name || originalTask.taskName;
        newCustomName = `${originalLabel}${copySuffix}`;
      }

      const newTask: SelectedTask = {
        ...originalTask,
        id: generateId(),
        customName: newCustomName,
        runOnce: false,
        enabledByController: originalTask.enabledByController
          ? { ...originalTask.enabledByController }
          : undefined,
        optionValues: { ...originalTask.optionValues },
      };

      const tasks = [...instance.selectedTasks];
      tasks.splice(taskIndex + 1, 0, newTask);
      set({ instances: mapInstanceTasks(state.instances, instanceId, () => tasks) });
    },

    moveTaskUp: (instanceId, taskId) =>
      set((state) => ({
        instances: mapInstanceTasks(state.instances, instanceId, (tasks) => {
          const taskIndex = tasks.findIndex((t) => t.id === taskId);
          return moveItem(tasks, taskIndex, taskIndex - 1);
        }),
      })),

    moveTaskDown: (instanceId, taskId) =>
      set((state) => ({
        instances: mapInstanceTasks(state.instances, instanceId, (tasks) => {
          const taskIndex = tasks.findIndex((t) => t.id === taskId);
          return moveItem(tasks, taskIndex, taskIndex + 1);
        }),
      })),

    moveTaskToTop: (instanceId, taskId) =>
      set((state) => ({
        instances: mapInstanceTasks(state.instances, instanceId, (tasks) =>
          moveItem(tasks, tasks.findIndex((t) => t.id === taskId), 0),
        ),
      })),

    moveTaskToBottom: (instanceId, taskId) =>
      set((state) => ({
        instances: mapInstanceTasks(state.instances, instanceId, (tasks) =>
          moveItem(tasks, tasks.findIndex((t) => t.id === taskId), tasks.length - 1),
        ),
      })),

    duplicateInstance: (instanceId) => {
      const state = get();
      const sourceInstance = state.instances.find((i) => i.id === instanceId);
      if (!sourceInstance) return '';

      const newId = generateId();
      const instanceNumber = state.nextInstanceNumber;
      const newInstance: Instance = {
        ...sourceInstance,
        id: newId,
        name: `${sourceInstance.name}${i18n.t('common.copySuffix')}`,
        selectedTasks: sourceInstance.selectedTasks.map((t) => ({
          ...t,
          id: generateId(),
          enabledByController: t.enabledByController ? { ...t.enabledByController } : undefined,
          optionValues: { ...t.optionValues },
        })),
        isRunning: false,
        preActions: sourceInstance.preActions?.map((a) => ({ ...a, id: generateId() })),
      };

      const newSelectedController = { ...state.selectedController };
      const newSelectedResource = { ...state.selectedResource };
      const sourceControllerName =
        state.selectedController[instanceId] || sourceInstance.controllerName;
      const sourceResourceName = state.selectedResource[instanceId] || sourceInstance.resourceName;
      if (sourceControllerName) newSelectedController[newId] = sourceControllerName;
      if (sourceResourceName) newSelectedResource[newId] = sourceResourceName;

      set({
        instances: [...state.instances, newInstance],
        activeInstanceId: newId,
        nextInstanceNumber: instanceNumber + 1,
        selectedController: newSelectedController,
        selectedResource: newSelectedResource,
      });

      return newId;
    },

    presetInitialized: false,
    nikkiPresetVersion: 0,
    setPresetInitialized: (value) => set({ presetInitialized: value }),

    newTaskNames: [],
    removeNewTaskName: (name) =>
      set((state) => ({
        newTaskNames: state.newTaskNames.filter((n) => n !== name),
      })),

    resolveI18nText: (text, lang) => {
      if (!text) return '';
      if (!text.startsWith('$')) return text;
      const key = text.slice(1);
      const translations = get().interfaceTranslations[lang];
      return translations?.[key] || key;
    },

    importConfig: (config) => {
      const pi = get().projectInterface;
      const oldExploration = [...config.instances]
        .sort(
          (a, b) =>
            Number(b.id === config.lastActiveInstanceId) -
            Number(a.id === config.lastActiveInstanceId),
        )
        .flatMap((instance) => instance.tasks)
        .find((task) => task.taskName === 'exploration');
      const explorationSettings = normalizeExplorationSettings(
        config.settings.exploration,
        oldExploration?.optionValues,
      );

      const prevRunningByInstance = new Map<string, boolean>();
      const prevExpandedByTask = new Map<string, boolean>();
      const prevCollapsedByTask = new Map<string, Record<string, boolean> | undefined>();
      for (const inst of get().instances) {
        prevRunningByInstance.set(inst.id, inst.isRunning);
        for (const t of inst.selectedTasks) {
          prevExpandedByTask.set(t.id, t.expanded);
          prevCollapsedByTask.set(t.id, t.collapsedOptions);
        }
      }

      const snapshotTaskNames = new Set(config.interfaceTaskSnapshot || []);
      const savedNewTaskNames = new Set(config.newTaskNames || []);
      const detectedNewTaskNames: string[] = [];
      if (pi) {
        pi.task.forEach((task) => {
          if (!snapshotTaskNames.has(task.name) || savedNewTaskNames.has(task.name)) {
            detectedNewTaskNames.push(task.name);
          }
        });
      }

      const validTaskNames = new Set([
        ...(pi?.task.map((t) => t.name) || []),
        ...Object.keys(MXU_SPECIAL_TASKS),
        ...getPretaskItems(pi).map((item) => pretaskName(item)),
      ]);

      const instances: Instance[] = config.instances
        .filter(
          (inst) =>
            !(
              pi?.name === 'MaaNikki' &&
              inst.name === '开荒辅助' &&
              inst.tasks.some((task) => task.taskName === 'exploration') &&
              inst.tasks.every((task) => task.taskName === 'exploration' || !task.enabled) &&
              !inst.schedulePolicies?.length &&
              !inst.preActions?.length &&
              !inst.preAction
            ),
        )
        .map((savedInst) => {
          const inst = { ...savedInst, tasks: retireGlowPrepTask(savedInst.tasks) };
          const invalidTasks = inst.tasks.filter(
            (t) => t.taskName !== 'exploration' && !validTaskNames.has(t.taskName),
          );
          if (invalidTasks.length > 0) {
            loggers.config.warn(
              `实例 "${inst.name}" 中有 ${invalidTasks.length} 个无效任务被移除:`,
              invalidTasks.map((t) => t.taskName),
            );
          }

          const savedTasks: SelectedTask[] = inst.tasks
            .filter((t) => validTaskNames.has(t.taskName))
            .map((t) => {
              if (isMxuSpecialTask(t.taskName)) {
                return {
                  id: t.id,
                  taskName: t.taskName,
                  customName: t.customName,
                  enabled: t.enabled,
                  enabledByController: t.enabledByController,
                  optionValues: t.optionValues,
                  expanded: prevExpandedByTask.get(t.id) ?? t.expanded ?? false,
                  collapsedOptions: prevCollapsedByTask.get(t.id) ?? t.collapsedOptions,
                };
              }

              if (isPretaskName(t.taskName)) {
                const pretaskItem = getPretaskItem(pi, t.taskName);
                const cleanedValues = restoreOptionValuesFromConfig(
                  t.optionValues,
                  pi,
                  get().projectInterface?.name,
                );
                const defaultValues =
                  pretaskItem?.option && pi?.option
                    ? initializeAllOptionValues(pretaskItem.option, pi.option)
                    : {};
                return {
                  id: t.id,
                  taskName: t.taskName,
                  customName: t.customName,
                  enabled: t.enabled,
                  enabledByController: t.enabledByController,
                  optionValues: { ...defaultValues, ...cleanedValues },
                  expanded: prevExpandedByTask.get(t.id) ?? t.expanded ?? false,
                  collapsedOptions: prevCollapsedByTask.get(t.id) ?? t.collapsedOptions,
                };
              }

              const taskDef = pi?.task.find((td) => td.name === t.taskName);
              const cleanedValues = restoreOptionValuesFromConfig(
                t.optionValues,
                pi,
                get().projectInterface?.name,
              );
              const defaultValues =
                taskDef?.option && pi?.option
                  ? initializeAllOptionValues(taskDef.option, pi.option)
                  : {};
              return {
                id: t.id,
                taskName: t.taskName,
                customName: t.customName,
                enabled: t.enabled,
                enabledByController: t.enabledByController,
                optionValues: { ...defaultValues, ...cleanedValues },
                expanded: prevExpandedByTask.get(t.id) ?? t.expanded ?? false,
                collapsedOptions: prevCollapsedByTask.get(t.id) ?? t.collapsedOptions,
              };
            });

          if (
            pi?.task.some((task) => task.name === 'starlight_crystals') &&
            !snapshotTaskNames.has('starlight_crystals') &&
            !savedTasks.some((task) => task.taskName === 'starlight_crystals')
          ) {
            const xinghaiIndex = savedTasks.findIndex((task) => task.taskName === 'xinghai');
            if (xinghaiIndex >= 0) {
              const source = savedTasks[xinghaiIndex];
              const crystalOption = source.optionValues.XinghaiForceCrystal;
              const wasSelected = crystalOption?.type === 'switch' ? crystalOption.value : true;
              savedTasks.splice(xinghaiIndex, 0, {
                id: generateId(),
                taskName: 'starlight_crystals',
                enabled: source.enabled && wasSelected,
                enabledByController:
                  source.enabledByController &&
                  Object.fromEntries(
                    Object.entries(source.enabledByController).map(([name, enabled]) => [
                      name,
                      enabled && wasSelected,
                    ]),
                  ),
                optionValues: {},
                expanded: false,
              });
            }
          }

          return {
            id: inst.id,
            name: inst.name,
            controllerId: inst.controllerId,
            resourceId: inst.resourceId,
            controllerName: inst.controllerName,
            resourceName: inst.resourceName,
            savedDevice: inst.savedDevice,
            selectedTasks: savedTasks,
            isRunning: prevRunningByInstance.get(inst.id) ?? false,
            schedulePolicies: normalizeSchedulePolicies(inst),
            preActions: migratePreActions(inst),
          };
        });

      const validControllerNames = new Set(pi?.controller.map((c) => c.name) || []);
      const validResourceNames = new Set(pi?.resource.map((r) => r.name) || []);

      const selectedController: Record<string, string> = {};
      const selectedResource: Record<string, string> = {};
      instances.forEach((inst) => {
        if (inst.controllerName) {
          if (validControllerNames.has(inst.controllerName)) {
            selectedController[inst.id] = inst.controllerName;
          } else {
            loggers.config.warn(
              `实例 "${inst.name}" 的控制器 "${inst.controllerName}" 在当前 interface 中不存在，已重置`,
            );
            inst.controllerName = '';
          }
        }
        if (inst.resourceName) {
          if (validResourceNames.has(inst.resourceName)) {
            selectedResource[inst.id] = inst.resourceName;
          } else {
            loggers.config.warn(
              `实例 "${inst.name}" 的资源 "${inst.resourceName}" 在当前 interface 中不存在，已重置`,
            );
            inst.resourceName = '';
          }
        }
      });

      let maxNumber = 0;
      instances.forEach((inst) => {
        const match = inst.name.match(/^(?:配置|Config|設定|설정)\s*(\d+)$/i);
        if (match) maxNumber = Math.max(maxNumber, parseInt(match[1], 10));
      });

      const savedAccent = config.settings.accentColor as AccentColor | undefined;
      const configAccentColor: AccentColor =
        !savedAccent || RETIRED_ACCENTS.has(savedAccent) ? 'rosegold' : savedAccent;

      const isWebUI = !isTauri();
      if (isWebUI) {
        cacheBackendAppearance(config.settings, config.customAccents);
        cacheBackendLayout(config.settings);
      }

      const localAppearance = isWebUI ? loadWebUIAppearance() : null;
      const localLayout = isWebUI ? loadWebUILayout() : null;
      const effectiveTheme = localAppearance?.theme ?? config.settings.theme;
      const effectiveAccentColor = localAppearance?.accentColor ?? configAccentColor;
      const effectiveLanguage = localAppearance?.language ?? config.settings.language;
      const effectiveBgImage = localAppearance
        ? localAppearance.backgroundImage
        : config.settings.backgroundImage;
      const effectiveBgOpacity =
        localAppearance?.backgroundOpacity ?? config.settings.backgroundOpacity ?? 50;
      const effectiveCustomAccents = localAppearance?.customAccents ?? config.customAccents ?? [];

      clearCustomAccents();
      effectiveCustomAccents.forEach((accent: CustomAccent) => {
        registerCustomAccent(accent);
      });

      const savedActiveId = config.lastActiveInstanceId;
      const activeInstanceId =
        savedActiveId && instances.some((i) => i.id === savedActiveId)
          ? savedActiveId
          : instances.length > 0
            ? instances[0].id
            : null;

      set({
        instances,
        activeInstanceId,
        explorationSettings,
        explorationEnabled: config.settings.explorationEnabled ?? false,
        theme: effectiveTheme,
        accentColor: effectiveAccentColor,
        language: effectiveLanguage,
        backgroundImage: effectiveBgImage,
        backgroundOpacity: effectiveBgOpacity,
        confirmBeforeDelete: config.settings.confirmBeforeDelete ?? false,
        maxLogsPerInstance: config.settings.maxLogsPerInstance ?? DEFAULT_MAX_LOGS_PER_INSTANCE,
        autoClearLogsOnLaunch: config.settings.autoClearLogsOnLaunch ?? true,
        logRetentionDays: [0, 7, 30, 90].includes(config.settings.logRetentionDays ?? 30)
          ? (config.settings.logRetentionDays ?? 30)
          : 30,
        lastLogCleanupAt: config.settings.lastLogCleanupAt ?? 0,
        helpImproveSoftware: isTelemetryBlockedByBuild(get().projectInterface)
          ? false
          : (config.settings.helpImproveSoftware ?? true),
        helpImproveRouteTelemetry: isTelemetryBlockedByBuild(get().projectInterface)
          ? false
          : (config.settings.helpImproveRouteTelemetry ?? true),
        helpImproveBlessingStats: isTelemetryBlockedByBuild(get().projectInterface)
          ? false
          : (config.settings.helpImproveBlessingStats ??
            (config.globalOptionValues?.CollectionStats?.type === 'switch'
              ? config.globalOptionValues.CollectionStats.value
              : true)),
        helpImproveTaskStats: isTelemetryBlockedByBuild(get().projectInterface)
          ? false
          : (config.settings.helpImproveTaskStats ?? true),
        customAccents: effectiveCustomAccents,
        selectedController,
        selectedResource,
        nextInstanceNumber: maxNumber + 1,
        windowSize: localLayout?.windowSize ?? config.settings.windowSize ?? defaultWindowSize,
        windowPosition: localLayout ? localLayout.windowPosition : config.settings.windowPosition,
        mirrorChyanSettings: (() => {
          const saved = config.settings.mirrorChyan || defaultMirrorChyanSettings;
          const piName = get().projectInterface?.name;
          if (saved.cdk) {
            return { ...saved, cdkEncrypted: encryptCdk(saved.cdk, piName) };
          }
          if (saved.cdkEncrypted) {
            return { ...saved, cdk: decryptCdk(saved.cdkEncrypted, piName) };
          }
          return saved;
        })(),
        proxySettings: config.settings.proxy,
        showOptionPreview:
          localLayout?.showOptionPreview ?? config.settings.showOptionPreview ?? true,
        sidePanelExpanded:
          localLayout?.sidePanelExpanded ?? config.settings.sidePanelExpanded ?? true,
        rightPanelWidth: localLayout?.rightPanelWidth ?? config.settings.rightPanelWidth ?? 320,
        rightPanelCollapsed:
          localLayout?.rightPanelCollapsed ?? config.settings.rightPanelCollapsed ?? false,
        addTaskPanelHeight: normalizeAddTaskPanelHeight(
          localLayout?.addTaskPanelHeight ?? config.settings.addTaskPanelHeight,
        ),
        connectionPanelExpanded:
          localLayout?.connectionPanelExpanded ?? config.settings.connectionPanelExpanded ?? true,
        welcomeShownHash: config.settings.welcomeShownHash ?? '',
        devMode: config.settings.devMode ?? false,
        tcpCompatMode: config.settings.tcpCompatMode ?? false,
        allowLanAccess: config.settings.allowLanAccess ?? false,
        webServerEnabled: config.settings.webServerEnabled ?? true,
        webServerPort: config.settings.webServerPort ?? 12701,
        autoStartInstanceId: config.settings.autoStartInstanceId,
        autoRunOnLaunch: config.settings.autoRunOnLaunch ?? false,
        autoStartRemovedInstanceName: config.settings.autoStartRemovedInstanceName,
        minimizeToTray: config.settings.minimizeToTray ?? false,
        onboardingCompleted: config.settings.onboardingCompleted ?? false,
        setupVersion: config.settings.setupVersion ?? 0,
        preflightAcks: config.settings.preflightAcks ?? [],
        runResultWebhook: config.settings.runResultWebhook ?? '',
        preActionConnectDelaySec: config.settings.preActionConnectDelaySec ?? 5,
        hotkeys: config.settings.hotkeys ?? {
          startTasks: 'F10',
          stopTasks: 'F11',
          globalEnabled: false,
        },
        recentlyClosed: (config.recentlyClosed || []).map((rc) => ({
          ...rc,
          tasks: rc.tasks.map((t) =>
            isMxuSpecialTask(t.taskName)
              ? t
              : {
                  ...t,
                  optionValues: restoreOptionValuesFromConfig(t.optionValues, pi, pi?.name),
                },
          ),
        })),
        newTaskNames: detectedNewTaskNames,
        presetInitialized: config.presetInitialized ?? false,
        nikkiPresetVersion: config.nikkiPresetVersion ?? 0,
        globalOptionValues: (() => {
          const globalKeys = pi?.global_option;
          const projectName = pi?.name;
          if (!globalKeys || globalKeys.length === 0 || !pi?.option) {
            return restoreOptionValuesFromConfig(
              { ...legacyFishingOptions(config.instances), ...config.globalOptionValues },
              pi,
              projectName,
            );
          }
          const defaults = initializeAllOptionValues(globalKeys, pi.option);
          return {
            ...defaults,
            ...restoreOptionValuesFromConfig(
              { ...legacyFishingOptions(config.instances), ...config.globalOptionValues },
              pi,
              projectName,
            ),
          };
        })(),
      });

      useRuntimeStore.setState({ showAddTaskPanel: detectedNewTaskNames.length > 0 });

      const mode = resolveThemeMode(effectiveTheme);
      applyTheme(mode, effectiveAccentColor);
      setI18nLanguage(effectiveLanguage);

      const minimizeToTray = config.settings.minimizeToTray ?? false;
      if (minimizeToTray) {
        syncMinimizeToTray(minimizeToTray).catch((err) => {
          loggers.app.error('同步托盘设置失败:', err);
        });
      }
    },

    // 选中的控制器和资源
    selectedController: {},
    selectedResource: {},

    setSelectedController: (instanceId, controllerName) =>
      set((state) => {
        const pi = state.projectInterface;
        const updatedInstances = mapInstance(state.instances, instanceId, (instance) => {
          const previousControllerName =
            state.selectedController[instanceId] ||
            instance.controllerName ||
            pi?.controller[0]?.name;

          const updatedTasks = instance.selectedTasks.map((task) => {
            const taskDef = resolveCompatTaskDef(pi, task.taskName);
            const enabledByController =
              cacheTaskEnabledForController(
                task.enabledByController,
                previousControllerName,
                task.enabled,
              ) ?? {};

            const enabled = resolveTaskEnabledForController(
              task,
              taskDef,
              previousControllerName,
              controllerName,
              enabledByController,
            );

            return {
              ...task,
              enabled,
              enabledByController: cacheTaskEnabledForController(
                enabledByController,
                controllerName,
                enabled,
              ),
            };
          });

          return { ...instance, controllerName, selectedTasks: updatedTasks };
        });

        return {
          selectedController: { ...state.selectedController, [instanceId]: controllerName },
          instances: updatedInstances,
        };
      }),

    setSelectedResource: (instanceId, resourceName) =>
      set((state) => {
        const pi = state.projectInterface;
        const updatedInstances = mapInstance(state.instances, instanceId, (instance) => {
          const updatedTasks = instance.selectedTasks.map((task) => {
            const taskDef = pi?.task.find((t) => t.name === task.taskName);
            if (!isResourceAllowed(taskDef, resourceName, 'deny')) {
              return { ...task, enabled: false };
            }
            return task;
          });
          return { ...instance, resourceName, selectedTasks: updatedTasks };
        });

        return {
          selectedResource: { ...state.selectedResource, [instanceId]: resourceName },
          instances: updatedInstances,
        };
      }),

    setInstanceSavedDevice: (instanceId, savedDevice) =>
      set((state) => ({
        instances: mapInstance(state.instances, instanceId, (i) => ({ ...i, savedDevice })),
      })),

    addPreAction: (instanceId, action, dedup) => {
      let added = true;
      set((state) => {
        if (dedup) {
          const inst = state.instances.find((i) => i.id === instanceId);
          if (
            inst?.preActions?.some(
              (a) => a[dedup.field].toLowerCase() === dedup.value.toLowerCase(),
            )
          ) {
            added = false;
            return state;
          }
        }
        return {
          instances: mapInstance(state.instances, instanceId, (i) => ({
            ...i,
            preActions: [...(i.preActions || []), action],
          })),
        };
      });
      return added;
    },

    updatePreAction: (instanceId, actionId, updates) =>
      set((state) => ({
        instances: mapInstance(state.instances, instanceId, (i) => ({
          ...i,
          preActions: i.preActions?.map((a) => (a.id === actionId ? { ...a, ...updates } : a)),
        })),
      })),

    removePreAction: (instanceId, actionId) =>
      set((state) => ({
        instances: mapInstance(state.instances, instanceId, (i) => {
          const filtered = i.preActions?.filter((a) => a.id !== actionId);
          return { ...i, preActions: filtered?.length ? filtered : undefined };
        }),
      })),

    reorderPreActions: (instanceId, oldIndex, newIndex) =>
      set((state) => ({
        instances: mapInstance(state.instances, instanceId, (i) => {
          if (!i.preActions) return i;
          const items = moveItem(i.preActions, oldIndex, newIndex);
          return items === i.preActions ? i : { ...i, preActions: items };
        }),
      })),

    renamePreAction: (instanceId, actionId, name) =>
      set((state) => ({
        instances: mapInstance(state.instances, instanceId, (i) => ({
          ...i,
          preActions: i.preActions?.map((a) =>
            a.id === actionId ? { ...a, customName: name || undefined } : a,
          ),
        })),
      })),

    duplicatePreAction: (instanceId, actionId) =>
      set((state) => ({
        instances: mapInstance(state.instances, instanceId, (i) => {
          if (!i.preActions) return i;
          const idx = i.preActions.findIndex((a) => a.id === actionId);
          if (idx === -1) return i;
          const copy: ActionConfig = { ...i.preActions[idx], id: generateId() };
          const items = [...i.preActions];
          items.splice(idx + 1, 0, copy);
          return { ...i, preActions: items };
        }),
      })),

    // 布局与窗口配置
    sidePanelExpanded: true,
    toggleSidePanelExpanded: () => {
      set((state) => ({ sidePanelExpanded: !state.sidePanelExpanded }));
      if (!isTauri()) patchWebUILayout({ sidePanelExpanded: get().sidePanelExpanded });
    },

    rightPanelWidth: 320,
    rightPanelCollapsed: false,
    setRightPanelWidth: (width) => {
      set({ rightPanelWidth: width });
      if (!isTauri()) patchWebUILayout({ rightPanelWidth: width });
    },
    setRightPanelCollapsed: (collapsed) => {
      set({ rightPanelCollapsed: collapsed });
      if (!isTauri()) patchWebUILayout({ rightPanelCollapsed: collapsed });
    },

    addTaskPanelHeight: defaultAddTaskPanelHeight,
    setAddTaskPanelHeight: (height) => {
      const clamped = clampAddTaskPanelHeight(height);
      set({ addTaskPanelHeight: clamped });
      if (!isTauri()) patchWebUILayout({ addTaskPanelHeight: clamped });
    },

    connectionPanelExpanded: true,
    setConnectionPanelExpanded: (expanded) => {
      set({ connectionPanelExpanded: expanded });
      if (!isTauri()) patchWebUILayout({ connectionPanelExpanded: expanded });
    },

    windowSize: defaultWindowSize,
    setWindowSize: (size) => {
      set({ windowSize: size });
      if (!isTauri()) patchWebUILayout({ windowSize: size });
    },

    windowPosition: undefined,
    setWindowPosition: (position) => {
      set({ windowPosition: position });
      if (!isTauri()) patchWebUILayout({ windowPosition: position });
    },

    mirrorChyanSettings: defaultMirrorChyanSettings,
    setMirrorChyanCdk: (cdk) =>
      set((state) => ({ mirrorChyanSettings: { ...state.mirrorChyanSettings, cdk } })),
    setMirrorChyanChannel: (channel) =>
      set((state) => ({ mirrorChyanSettings: { ...state.mirrorChyanSettings, channel } })),

    proxySettings: undefined,
    setProxySettings: (settings) => set({ proxySettings: settings }),

    showOptionPreview: true,
    setShowOptionPreview: (show) => {
      set({ showOptionPreview: show });
      if (!isTauri()) patchWebUILayout({ showOptionPreview: show });
    },

    welcomeShownHash: '',
    setWelcomeShownHash: (hash) => set({ welcomeShownHash: hash }),

    devMode: false,
    setDevMode: (devMode) => set({ devMode }),

    tcpCompatMode: false,
    explorationEnabled: false,
    setExplorationEnabledPreference: (enabled) => set({ explorationEnabled: enabled }),
    explorationSettings: normalizeExplorationSettings(),
    setExplorationFeature: (key, enabled) =>
      set((state) => ({
        explorationSettings: { ...state.explorationSettings, [key]: enabled },
      })),
    setTcpCompatMode: (enabled) => set({ tcpCompatMode: enabled }),

    allowLanAccess: false,
    setAllowLanAccess: (enabled) => set({ allowLanAccess: enabled }),

    webServerEnabled: true,
    setWebServerEnabled: (enabled) => set({ webServerEnabled: enabled }),

    webServerPort: 12701,
    setWebServerPort: (port) => set({ webServerPort: port }),

    autoStartInstanceId: undefined,
    setAutoStartInstanceId: (id) =>
      set({ autoStartInstanceId: id, autoStartRemovedInstanceName: undefined }),
    autoStartRemovedInstanceName: undefined,

    autoRunOnLaunch: false,
    setAutoRunOnLaunch: (enabled) => set({ autoRunOnLaunch: enabled }),

    minimizeToTray: false,
    setMinimizeToTray: async (enabled) => {
      set({ minimizeToTray: enabled });
      try {
        await syncMinimizeToTray(enabled);
      } catch (err) {
        loggers.app.error('设置托盘选项失败:', err);
      }
    },

    onboardingCompleted: false,
    setOnboardingCompleted: (completed) => set({ onboardingCompleted: completed }),

    setupVersion: 0,
    setSetupVersion: (version) => set({ setupVersion: version }),
    preflightAcks: [],
    acknowledgePreflight: (id) =>
      set((state) => ({
        preflightAcks: state.preflightAcks.includes(id)
          ? state.preflightAcks
          : [...state.preflightAcks, id],
      })),

    runResultWebhook: '',
    setRunResultWebhook: (url) => set({ runResultWebhook: url }),

    preActionConnectDelaySec: 5,

    recentlyClosed: [],
    reopenRecentlyClosed: (id) => {
      const state = get();
      const closedInstance = state.recentlyClosed.find((i) => i.id === id);
      if (!closedInstance) return null;

      const pi = state.projectInterface;
      const newId = generateId();
      const newInstance: Instance = {
        id: newId,
        name: closedInstance.name,
        controllerId: closedInstance.controllerId,
        resourceId: closedInstance.resourceId,
        controllerName: closedInstance.controllerName,
        resourceName: closedInstance.resourceName,
        savedDevice: closedInstance.savedDevice,
        selectedTasks: closedInstance.tasks.map((t) => ({
          id: generateId(),
          taskName: t.taskName,
          customName: t.customName,
          enabled: t.enabled,
          enabledByController: t.enabledByController ? { ...t.enabledByController } : undefined,
          optionValues: restoreOptionValuesFromConfig(t.optionValues, pi, pi?.name),
          expanded: t.expanded ?? false,
          collapsedOptions: t.collapsedOptions ? { ...t.collapsedOptions } : undefined,
        })),
        isRunning: false,
        schedulePolicies: normalizeSchedulePolicies(closedInstance),
        preActions: migratePreActions(closedInstance),
      };

      const newSelectedController = { ...state.selectedController };
      const newSelectedResource = { ...state.selectedResource };
      if (closedInstance.controllerName) newSelectedController[newId] = closedInstance.controllerName;
      if (closedInstance.resourceName) newSelectedResource[newId] = closedInstance.resourceName;

      set({
        instances: [...state.instances, newInstance],
        activeInstanceId: newId,
        recentlyClosed: state.recentlyClosed.filter((i) => i.id !== id),
        selectedController: newSelectedController,
        selectedResource: newSelectedResource,
      });

      return newId;
    },

    removeFromRecentlyClosed: (id) =>
      set((state) => ({
        recentlyClosed: state.recentlyClosed.filter((i) => i.id !== id),
      })),

    clearRecentlyClosed: () => set({ recentlyClosed: [] }),
  })),
);

// 向底层 store 注册单向协作回调（保持 configStore -> runtimeStore -> logStore 严格 DAG）
registerLogLimitProvider(() => useConfigStore.getState().maxLogsPerInstance);

registerHideAddTaskPanelHandler(() => {
  if (useConfigStore.getState().newTaskNames.length > 0) {
    useConfigStore.setState({ newTaskNames: [] });
  }
});

registerSyncInstancesRunningHandler((backendRunningByInstanceId, { skipRunning, preserveRunningIds }) => {
  const preservedActiveRunningIds = new Set<string>();
  const currentInstances = useConfigStore.getState().instances;
  let instancesChanged = false;

  const mappedInstances = currentInstances.map((instance) => {
    if (Object.prototype.hasOwnProperty.call(backendRunningByInstanceId, instance.id)) {
      const preserveRunning = preserveRunningIds.has(instance.id) && instance.isRunning;
      if (preserveRunning) preservedActiveRunningIds.add(instance.id);
      const isRunning =
        skipRunning || preserveRunning
          ? instance.isRunning
          : backendRunningByInstanceId[instance.id];
      if (isRunning !== instance.isRunning) {
        instancesChanged = true;
        return { ...instance, isRunning };
      }
    }
    return instance;
  });

  return {
    preservedActiveRunningIds,
    commit: () => {
      if (instancesChanged) {
        useConfigStore.setState({ instances: mappedInstances });
      }
    },
  };
});

const _isWebUI = !isTauri();

function canPersistConfig(
  state: ConfigState,
): state is ConfigState & { projectInterface: ProjectInterface } {
  return Boolean(
    state.configPersistenceReady &&
      state.projectInterface?.name &&
      state.dataPath &&
      state.dataPath !== '.',
  );
}

function generateConfig(): MxuConfig {
  const state = useConfigStore.getState();
  const pi = state.projectInterface;
  const projectName = pi?.name;
  const persistTasks = (tasks: SavedTask[]): SavedTask[] =>
    tasks.map((t) => ({
      ...t,
      optionValues: persistOptionValues(t.optionValues, pi, projectName),
    }));
  return {
    version: '1.0',
    instances: state.instances.map((inst) => ({
      id: inst.id,
      name: inst.name,
      controllerId: inst.controllerId,
      resourceId: inst.resourceId,
      controllerName: inst.controllerName,
      resourceName: inst.resourceName,
      savedDevice: inst.savedDevice,
      tasks: persistTasks(
        inst.selectedTasks.map((t) => ({
          id: t.id,
          taskName: t.taskName,
          customName: t.customName,
          enabled: t.enabled,
          enabledByController: cacheTaskEnabledForController(
            t.enabledByController,
            inst.controllerName,
            t.enabled,
          ),
          optionValues: t.optionValues,
          expanded: t.expanded,
          collapsedOptions: t.collapsedOptions,
        })),
      ),
      schedulePolicies: inst.schedulePolicies,
      preActions: inst.preActions,
    })),
    ...(() => {
      const ba = _isWebUI ? getBackendAppearance() : undefined;
      const bl = _isWebUI ? getBackendLayout() : undefined;
      return {
        settings: {
          theme: ba?.theme ?? state.theme,
          accentColor: ba?.accentColor ?? state.accentColor,
          language: ba?.language ?? state.language,
          backgroundImage: ba?.backgroundImage ?? state.backgroundImage,
          backgroundOpacity: ba?.backgroundOpacity ?? state.backgroundOpacity,
          confirmBeforeDelete: state.confirmBeforeDelete,
          maxLogsPerInstance: state.maxLogsPerInstance,
          autoClearLogsOnLaunch: state.autoClearLogsOnLaunch,
          logRetentionDays: state.logRetentionDays,
          lastLogCleanupAt: state.lastLogCleanupAt,
          helpImproveSoftware: state.helpImproveSoftware,
          helpImproveRouteTelemetry: state.helpImproveRouteTelemetry,
          helpImproveBlessingStats: state.helpImproveBlessingStats,
          helpImproveTaskStats: state.helpImproveTaskStats,
          windowSize: bl?.windowSize ?? state.windowSize,
          windowPosition: bl?.windowPosition ?? state.windowPosition,
          showOptionPreview: bl?.showOptionPreview ?? state.showOptionPreview,
          sidePanelExpanded: bl?.sidePanelExpanded ?? state.sidePanelExpanded,
          rightPanelWidth: bl?.rightPanelWidth ?? state.rightPanelWidth,
          rightPanelCollapsed: bl?.rightPanelCollapsed ?? state.rightPanelCollapsed,
          addTaskPanelHeight: bl?.addTaskPanelHeight ?? state.addTaskPanelHeight,
          connectionPanelExpanded: bl?.connectionPanelExpanded ?? state.connectionPanelExpanded,
          screenshotPanelExpanded: bl?.screenshotPanelExpanded,
          screenshotFrameRate: bl?.screenshotFrameRate,
          mirrorChyan: {
            ...state.mirrorChyanSettings,
            cdk: '',
            cdkEncrypted: encryptCdk(state.mirrorChyanSettings.cdk, state.projectInterface?.name),
          },
          proxy: state.proxySettings,
          welcomeShownHash: state.welcomeShownHash,
          devMode: state.devMode,
          tcpCompatMode: state.tcpCompatMode,
          explorationEnabled: state.explorationEnabled,
          exploration: state.explorationSettings,
          allowLanAccess: state.allowLanAccess,
          webServerEnabled: state.webServerEnabled,
          webServerPort: state.webServerPort,
          autoStartInstanceId: state.autoStartInstanceId,
          autoRunOnLaunch: state.autoRunOnLaunch,
          autoStartRemovedInstanceName: state.autoStartRemovedInstanceName,
          minimizeToTray: state.minimizeToTray,
          onboardingCompleted: state.onboardingCompleted,
          setupVersion: state.setupVersion,
          preflightAcks: state.preflightAcks,
          runResultWebhook: state.runResultWebhook,
          preActionConnectDelaySec: state.preActionConnectDelaySec,
          hotkeys: state.hotkeys,
        },
        customAccents: ba?.customAccents ?? state.customAccents,
      };
    })(),
    globalOptionValues: persistOptionValues(state.globalOptionValues, pi, projectName),
    recentlyClosed: state.recentlyClosed.map((rc) => ({
      ...rc,
      tasks: persistTasks(rc.tasks),
    })),
    interfaceTaskSnapshot: state.projectInterface?.task.map((t) => t.name) || [],
    newTaskNames: state.newTaskNames,
    lastActiveInstanceId: state.activeInstanceId || undefined,
    presetInitialized: state.presetInitialized || undefined,
    nikkiPresetVersion: state.nikkiPresetVersion || undefined,
  };
}

let saveTimeout: ReturnType<typeof setTimeout> | null = null;

function debouncedSaveConfig() {
  if (saveTimeout) clearTimeout(saveTimeout);
  saveTimeout = setTimeout(() => {
    const state = useConfigStore.getState();
    if (!canPersistConfig(state)) return;
    const config = generateConfig();
    saveConfig(state.dataPath, config, state.projectInterface.name);
  }, 500);
}

// 仅订阅配置域变更，运行态/日志高频更新完全不会触发配置保存检查
useConfigStore.subscribe(
  (state) => ({
    instances: state.instances,
    activeInstanceId: state.activeInstanceId,
    globalOptionValues: state.globalOptionValues,
    ...(!_isWebUI && {
      theme: state.theme,
      accentColor: state.accentColor,
      language: state.language,
      backgroundImage: state.backgroundImage,
      backgroundOpacity: state.backgroundOpacity,
      customAccents: state.customAccents,
      windowSize: state.windowSize,
      windowPosition: state.windowPosition,
      showOptionPreview: state.showOptionPreview,
      sidePanelExpanded: state.sidePanelExpanded,
      rightPanelWidth: state.rightPanelWidth,
      rightPanelCollapsed: state.rightPanelCollapsed,
      addTaskPanelHeight: state.addTaskPanelHeight,
      connectionPanelExpanded: state.connectionPanelExpanded,
    }),
    confirmBeforeDelete: state.confirmBeforeDelete,
    maxLogsPerInstance: state.maxLogsPerInstance,
    autoClearLogsOnLaunch: state.autoClearLogsOnLaunch,
    logRetentionDays: state.logRetentionDays,
    lastLogCleanupAt: state.lastLogCleanupAt,
    helpImproveSoftware: state.helpImproveSoftware,
    helpImproveRouteTelemetry: state.helpImproveRouteTelemetry,
    helpImproveBlessingStats: state.helpImproveBlessingStats,
    helpImproveTaskStats: state.helpImproveTaskStats,
    mirrorChyanSettings: state.mirrorChyanSettings,
    proxySettings: state.proxySettings,
    welcomeShownHash: state.welcomeShownHash,
    devMode: state.devMode,
    tcpCompatMode: state.tcpCompatMode,
    explorationEnabled: state.explorationEnabled,
    explorationSettings: state.explorationSettings,
    allowLanAccess: state.allowLanAccess,
    webServerEnabled: state.webServerEnabled,
    webServerPort: state.webServerPort,
    autoStartInstanceId: state.autoStartInstanceId,
    autoRunOnLaunch: state.autoRunOnLaunch,
    autoStartRemovedInstanceName: state.autoStartRemovedInstanceName,
    minimizeToTray: state.minimizeToTray,
    onboardingCompleted: state.onboardingCompleted,
    setupVersion: state.setupVersion,
    preflightAcks: state.preflightAcks,
    runResultWebhook: state.runResultWebhook,
    hotkeys: state.hotkeys,
    recentlyClosed: state.recentlyClosed,
    newTaskNames: state.newTaskNames,
    presetInitialized: state.presetInitialized,
    nikkiPresetVersion: state.nikkiPresetVersion,
  }),
  () => {
    debouncedSaveConfig();
  },
  { equalityFn: shallow },
);

/**
 * 立即将当前状态序列化为 MxuConfig（不触发防抖保存）。
 * 供 beforeunload 等需要同步获取快照的场景使用。
 */
export function flushConfig(): MxuConfig | null {
  const state = useConfigStore.getState();
  if (!state.configPersistenceReady) return null;
  if (!state.projectInterface?.name) return null;
  return generateConfig();
}

/**
 * 取消待执行的防抖保存并立即执行一次保存。
 * 供 beforeunload 等需要确保最新状态落盘的场景使用。
 */
export function flushSaveConfig(): void {
  if (saveTimeout) {
    clearTimeout(saveTimeout);
    saveTimeout = null;
  }
  const state = useConfigStore.getState();
  if (!canPersistConfig(state)) return;
  const config = generateConfig();
  void saveConfig(state.dataPath, config, state.projectInterface.name);
}

/**
 * 若当前存在尚未落盘的防抖配置变更，在窗口关闭前立即刷盘并设超时上限（无待保存变更时零开销立即返回）。
 */
export async function flushPendingSaveConfig(timeoutMs = 400): Promise<void> {
  if (!saveTimeout) return;
  clearTimeout(saveTimeout);
  saveTimeout = null;
  const state = useConfigStore.getState();
  if (!canPersistConfig(state)) return;
  const config = generateConfig();
  await Promise.race([
    saveConfig(state.dataPath, config, state.projectInterface.name).catch(() => false),
    new Promise<void>((resolve) => setTimeout(resolve, timeoutMs)),
  ]);
}
