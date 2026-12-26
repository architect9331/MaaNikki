import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  CheckSquare,
  Square,
  ChevronsUpDown,
  ChevronsDownUp,
  Plus,
  Play,
  StopCircle,
  Loader2,
  AlertCircle,
  X,
} from 'lucide-react';
import clsx from 'clsx';
import { useShallow } from 'zustand/react/shallow';
import { useTaskRunner } from '@/hooks/useTaskRunner';
import { useConfigStore } from '@/stores/configStore';
import { isTaskCompatible } from '@/stores/helpers';
import { useRuntimeStore } from '@/stores/runtimeStore';
import { isTaskAvailable } from '@/utils/developerTasks';
import { isTaskSelectedForRun } from '@/utils/taskRunFilter';
import { PreflightDialog } from './PreflightDialog';
import { SchedulePanel } from './SchedulePanel';
import { PermissionModal } from './toolbar/PermissionModal';
import { ScheduleButton } from './toolbar/ScheduleButton';

interface ToolbarProps {
  showAddPanel: boolean;
  onToggleAddPanel: () => void;
  className?: string;
}

export function Toolbar({ showAddPanel, onToggleAddPanel, className }: ToolbarProps) {
  const { t } = useTranslation();
  const [showSchedulePanel, setShowSchedulePanel] = useState(false);

  const {
    instance,
    activeInstanceId,
    selectAllTasks,
    collapseAllTasks,
    projectInterface,
    selectedController,
    selectedResource,
    devMode,
    setRightPanelCollapsed,
  } = useConfigStore(
    useShallow((state) => ({
      instance: state.instances.find((i) => i.id === state.activeInstanceId) || null,
      activeInstanceId: state.activeInstanceId,
      selectAllTasks: state.selectAllTasks,
      collapseAllTasks: state.collapseAllTasks,
      projectInterface: state.projectInterface,
      selectedController: state.selectedController,
      selectedResource: state.selectedResource,
      devMode: state.devMode,
      setRightPanelCollapsed: state.setRightPanelCollapsed,
    })),
  );

  const { scheduleExecutions, taskRunStatuses } = useRuntimeStore(
    useShallow((state) => ({
      scheduleExecutions: state.scheduleExecutions,
      taskRunStatuses: activeInstanceId ? state.instanceTaskRunStatus[activeInstanceId] : undefined,
    })),
  );

  const tasks = (instance?.selectedTasks || []).filter((task) =>
    isTaskAvailable(projectInterface?.task.find((def) => def.name === task.taskName), devMode),
  );
  const anyExpanded = tasks.some((item) => item.expanded);
  const instanceId = instance?.id || '';

  const currentControllerName =
    selectedController[instanceId] ||
    instance?.controllerName ||
    projectInterface?.controller[0]?.name;
  const currentResourceName =
    selectedResource[instanceId] || instance?.resourceName || projectInterface?.resource[0]?.name;
  const currentController = projectInterface?.controller.find(
    (c) => c.name === currentControllerName,
  );

  const allEnabled = useMemo(() => {
    if (tasks.length === 0) return false;
    const compatibleTasks = tasks.filter((item) => {
      const taskDef = projectInterface?.task.find((td) => td.name === item.taskName);
      return isTaskCompatible(taskDef, currentControllerName, currentResourceName);
    });
    return compatibleTasks.length > 0 && compatibleTasks.every((item) => item.enabled);
  }, [tasks, projectInterface, currentControllerName, currentResourceName]);

  const canRun = tasks.some(isTaskSelectedForRun);

  const {
    isStarting,
    isStopping,
    autoConnectPhase,
    startError,
    preActionControlledInstanceId,
    clearStartError,
    preflight,
    confirmPreflight,
    cancelPreflight,
    showPermissionModal,
    isRestartingAsAdmin,
    restartError,
    handleRestartAsAdmin,
    closePermissionModal,
    handleStartStop,
  } = useTaskRunner({
    instance,
    currentController,
    canRun,
  });

  const isPreActionControlledInstance =
    Boolean(instanceId) && preActionControlledInstanceId === instanceId;
  const isStartStopRunning = Boolean(instance?.isRunning) || isPreActionControlledInstance;
  const isDisabled = (tasks.length === 0 || !canRun) && !isStartStopRunning;

  const handleSelectAll = () => {
    if (!instance) return;
    selectAllTasks(instance.id, !allEnabled);
  };

  const handleCollapseAll = () => {
    if (!instance) return;
    collapseAllTasks(instance.id, !anyExpanded);
  };

  const getStartButtonText = () => {
    if (isStarting) {
      switch (autoConnectPhase) {
        case 'searching':
          return t('taskList.autoConnect.searching');
        case 'connecting':
          return t('taskList.autoConnect.connecting');
        case 'loading_resource':
          return t('taskList.autoConnect.loadingResource');
        default:
          return t('taskList.startingTasks');
      }
    }
    return t('taskList.startTasks');
  };

  const selectedCount = tasks.filter(isTaskSelectedForRun).length;
  const runStatuses = Object.values(taskRunStatuses || {}).filter((s) => s !== 'idle');
  const finishedCount = runStatuses.filter((s) => s === 'succeeded' || s === 'failed').length;
  const failedCount = runStatuses.filter((s) => s === 'failed').length;
  const statusLine: { text: string; tone: 'muted' | 'accent' | 'warning' } =
    isPreActionControlledInstance && !instance?.isRunning
      ? { text: t('taskList.statusPreAction'), tone: 'accent' }
      : instance?.isRunning
        ? {
            text: t('taskList.statusRunning', { done: finishedCount, total: runStatuses.length }),
            tone: 'accent',
          }
        : tasks.length === 0
          ? { text: t('taskList.statusNoTasks'), tone: 'muted' }
          : selectedCount === 0
            ? { text: t('taskList.statusNoneSelected'), tone: 'muted' }
            : failedCount > 0
              ? { text: t('taskList.statusLastFailed', { count: failedCount }), tone: 'warning' }
              : { text: t('taskList.statusSelected', { count: selectedCount }), tone: 'muted' };

  const visibleStartError =
    startError && startError.instanceId === instanceId && !isStartStopRunning ? startError : null;

  const handleViewLogs = () => {
    setRightPanelCollapsed(false);
    setTimeout(
      () => document.getElementById('logs-panel')?.scrollIntoView({ behavior: 'smooth' }),
      50,
    );
  };

  return (
    <div className={clsx('bg-bg-secondary border-t border-border', className)}>
      {visibleStartError && (
        <div
          role="alert"
          className="flex items-start gap-2 px-3 py-2 border-b border-error/20 bg-error/10 text-xs text-error"
        >
          <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
          <div className="min-w-0 flex-1 leading-5">
            <p className="break-words font-medium">{visibleStartError.message}</p>
            <p className="text-text-secondary">{t('taskList.startFailedHint')}</p>
          </div>
          <button
            type="button"
            onClick={handleViewLogs}
            className="shrink-0 rounded-lg px-2 py-1 font-medium hover:bg-error/10"
          >
            {t('taskList.viewLogs')}
          </button>
          <button
            type="button"
            onClick={clearStartError}
            aria-label={t('common.close')}
            title={t('common.close')}
            className="shrink-0 rounded-lg p-1 hover:bg-error/10"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      <div className="flex items-center justify-between gap-2 px-3 py-2">
        <div className="flex shrink-0 items-center gap-1">
          <button
            onClick={handleSelectAll}
            disabled={tasks.length === 0}
            className={clsx(
              'flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-sm transition-colors',
              tasks.length === 0
                ? 'text-text-muted cursor-not-allowed'
                : 'text-text-secondary hover:bg-bg-hover hover:text-text-primary',
            )}
            title={allEnabled ? t('taskList.deselectAll') : t('taskList.selectAll')}
          >
            {allEnabled ? <CheckSquare className="w-4 h-4" /> : <Square className="w-4 h-4" />}
            <span className="hidden sm:inline">
              {allEnabled ? t('taskList.deselectAll') : t('taskList.selectAll')}
            </span>
          </button>

          <button
            onClick={handleCollapseAll}
            disabled={tasks.length === 0}
            className={clsx(
              'flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-sm transition-colors',
              tasks.length === 0
                ? 'text-text-muted cursor-not-allowed'
                : 'text-text-secondary hover:bg-bg-hover hover:text-text-primary',
            )}
            title={anyExpanded ? t('taskList.collapseAll') : t('taskList.expandAll')}
          >
            {anyExpanded ? (
              <ChevronsDownUp className="w-4 h-4" />
            ) : (
              <ChevronsUpDown className="w-4 h-4" />
            )}
            <span className="hidden sm:inline">
              {anyExpanded ? t('taskList.collapseAll') : t('taskList.expandAll')}
            </span>
          </button>

          <button
            id="add-task-button"
            onClick={onToggleAddPanel}
            className={clsx(
              'flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-sm transition-colors',
              showAddPanel
                ? 'bg-accent/10 text-accent'
                : 'text-text-secondary hover:bg-bg-hover hover:text-text-primary',
            )}
            title={t('taskList.addTask')}
          >
            <Plus className="w-4 h-4" />
            <span className="hidden sm:inline">{t('taskList.addTask')}</span>
          </button>
        </div>

        <span
          role="status"
          title={statusLine.text}
          className={clsx(
            'min-w-0 flex-1 truncate text-right text-xs tabular-nums',
            statusLine.tone === 'accent'
              ? 'text-accent'
              : statusLine.tone === 'warning'
                ? 'text-warning'
                : 'text-text-muted',
          )}
        >
          {statusLine.text}
        </span>

        <div className="flex shrink-0 items-center gap-2 relative">
          <ScheduleButton
            enabledCount={instance?.schedulePolicies?.filter((p) => p.enabled).length || 0}
            scheduleExecution={instance ? scheduleExecutions[instance.id] : null}
            showPanel={showSchedulePanel}
            onToggle={() => setShowSchedulePanel(!showSchedulePanel)}
          />

          {showSchedulePanel && instance && (
            <SchedulePanel instanceId={instance.id} onClose={() => setShowSchedulePanel(false)} />
          )}

          {preflight && (
            <PreflightDialog
              issues={preflight}
              onCancel={cancelPreflight}
              onContinue={confirmPreflight}
            />
          )}

          <PermissionModal
            isOpen={showPermissionModal}
            isRestarting={isRestartingAsAdmin}
            failed={restartError}
            onCancel={closePermissionModal}
            onRestart={handleRestartAsAdmin}
          />

          <button
            data-role="start-stop-button"
            onClick={() => void handleStartStop()}
            disabled={isDisabled || isStopping || (isStarting && !isStartStopRunning)}
            className={clsx(
              'flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-medium transition-colors',
              isStopping
                ? 'bg-warning text-white'
                : isStartStopRunning
                  ? 'bg-error hover:bg-error/90 text-white'
                  : isStarting
                    ? 'bg-success text-white'
                    : isDisabled
                      ? 'bg-bg-active text-text-tertiary cursor-not-allowed'
                      : 'bg-accent hover:bg-accent-hover text-on-accent',
            )}
            aria-busy={isStarting || isStopping}
            title={isDisabled ? statusLine.text : undefined}
          >
            {isStopping ? (
              <>
                <Loader2 className="w-4 h-4 animate-spin" />
                <span>{t('taskList.stoppingTasks')}</span>
              </>
            ) : isStartStopRunning ? (
              <>
                <StopCircle className="w-4 h-4" />
                <span>{t('taskList.stopTasks')}</span>
              </>
            ) : isStarting ? (
              <>
                <Loader2 className="w-4 h-4 animate-spin" />
                <span>{getStartButtonText()}</span>
              </>
            ) : (
              <>
                <Play className="w-4 h-4" />
                <span>{t('taskList.startTasks')}</span>
              </>
            )}
          </button>
        </div>
      </div>
    </div>
  );
}
