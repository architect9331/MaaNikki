import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { useShallow } from 'zustand/react/shallow';
import { maaService } from '@/services/maaService';
import {
  checkControllerPermissionRequired,
  clearTaskStartError,
  getPreActionControlledInstanceId,
  isTaskStartInFlight,
  launchTasksWithFeedback,
  mountTaskRunnerListeners,
  stopTasksForInstance,
  useTaskRunnerStore,
} from '@/services/taskRunnerService';
import { useConfigStore } from '@/stores/configStore';
import type { ControllerItem, Instance } from '@/types/interface';
import { loggers } from '@/utils/logger';
import { preflightIssues, type PreflightIssue } from '@/utils/preflight';

const log = loggers.task;

/**
 * 在应用根组件调用一次：挂载全局任务运行器（定时调度、托盘/快捷键事件、任务卡片运行入口）。
 */
export function useTaskRunnerRoot(): void {
  useEffect(() => mountTaskRunnerListeners(), []);
}

export interface UseTaskRunnerParams {
  instance: Instance | null;
  currentController?: ControllerItem;
  canRun: boolean;
}

/**
 * 供 Toolbar 等 UI 视图使用的薄封装 hook：
 * 订阅 taskRunnerService 状态，并管理运行前检查与管理员提权弹窗的本地交互态。
 */
export function useTaskRunner({ instance, currentController, canRun }: UseTaskRunnerParams) {
  const { t } = useTranslation();
  const {
    isStarting,
    isStopping,
    autoConnectPhase,
    startError,
    preActionControlledInstanceId,
  } = useTaskRunnerStore(
    useShallow((state) => ({
      isStarting: state.isStarting,
      isStopping: state.isStopping,
      autoConnectPhase: state.autoConnectPhase,
      startError: state.startError,
      preActionControlledInstanceId: state.preActionControlledInstanceId,
    })),
  );

  const [showPermissionModal, setShowPermissionModal] = useState(false);
  const [preflight, setPreflight] = useState<PreflightIssue[] | null>(null);
  const [isRestartingAsAdmin, setIsRestartingAsAdmin] = useState(false);
  const [restartError, setRestartError] = useState(false);

  const handleRestartAsAdmin = useCallback(async () => {
    setIsRestartingAsAdmin(true);
    setRestartError(false);
    try {
      await maaService.restartAsAdmin();
    } catch (err) {
      log.error('以管理员身份重启失败:', err);
      setIsRestartingAsAdmin(false);
      setRestartError(true);
    }
  }, []);

  const handleStartStop = useCallback(
    async (skipPreflight = false) => {
      if (!instance) return;

      const latestInstance =
        useConfigStore.getState().instances.find((i) => i.id === instance.id) ?? instance;
      const preActionControlling = getPreActionControlledInstanceId() === latestInstance.id;
      const runningNow = Boolean(latestInstance.isRunning) || preActionControlling;

      if (runningNow) {
        try {
          const stopped = await stopTasksForInstance(latestInstance.id);
          if (!stopped && !preActionControlling) toast.warning(t('taskList.stopPending'));
        } catch (err) {
          log.error('停止任务失败:', err);
          toast.error(t('taskList.stopFailed'));
        }
        return;
      }

      if (!canRun) {
        log.warn('无法运行任务：没有启用的任务');
        return;
      }

      if (isTaskStartInFlight()) return;

      try {
        if (!skipPreflight) {
          const issues = await preflightIssues(latestInstance);
          if (issues.length) {
            setPreflight(issues);
            return;
          }
        }

        const needsElevation = await checkControllerPermissionRequired(currentController);
        if (needsElevation) {
          setShowPermissionModal(true);
          return;
        }

        await launchTasksWithFeedback(latestInstance);
      } catch (err) {
        log.error('启动前检查异常:', err);
      }
    },
    [instance, canRun, currentController, t],
  );

  const confirmPreflight = useCallback(() => {
    if (!preflight) return;
    const acknowledgePreflight = useConfigStore.getState().acknowledgePreflight;
    for (const issue of preflight) {
      if (issue.once) acknowledgePreflight(issue.id);
    }
    setPreflight(null);
    void handleStartStop(true);
  }, [preflight, handleStartStop]);

  const cancelPreflight = useCallback(() => setPreflight(null), []);
  const closePermissionModal = useCallback(() => {
    setShowPermissionModal(false);
    setRestartError(false);
  }, []);

  return {
    isStarting,
    isStopping,
    autoConnectPhase,
    startError,
    preActionControlledInstanceId,
    clearStartError: clearTaskStartError,
    preflight,
    confirmPreflight,
    cancelPreflight,
    showPermissionModal,
    isRestartingAsAdmin,
    restartError,
    handleRestartAsAdmin,
    closePermissionModal,
    handleStartStop,
  };
}
