import { useEffect } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { maaService } from '@/services/maaService';
import { useConfigStore } from '@/stores/configStore';
import { useRuntimeStore } from '@/stores/runtimeStore';
import { loggers } from '@/utils/logger';
import { isTauri } from '@/utils/paths';
import {
  autostartQuitController,
  classifyRunCompletion,
  finalizeRunWithWebhook,
  type FailedTaskSummary,
  type RunTaskSummary,
} from '@/utils/autostartQuit';

const log = loggers.app;

interface RunResult {
  succeeded: string[];
  failed: FailedTaskSummary[];
  tasks: RunTaskSummary[];
  taskStartedAt: Record<number, number>;
}

const failureDetailKeys = ['error', 'message', 'reason', 'detail'] as const;

function extractFailureDetail(details: Partial<Record<typeof failureDetailKeys[number], unknown>>): string {
  for (const key of failureDetailKeys) {
    const value = details[key];
    if (typeof value === 'string' && value.trim()) {
      return value.trim();
    }
  }
  return '';
}

export function runResultUrl(template: string, title: string, content: string): string {
  return template.replace(/\{title\}/g, encodeURIComponent(title)).replace(/\{content\}/g, encodeURIComponent(content));
}

/** Push one summary when a run ends. A stopped run was the user's own decision, so it stays silent. */
export function useRunResultNotifier(): void {
  useEffect(() => {
    if (!isTauri()) return;
    const results = new Map<string, RunResult>();
    let cancelled = false;
    let unlisten: (() => void) | undefined;

    void maaService.onCallback((message, details) => {
      if (
        message !== 'Tasker.Task.Starting' &&
        message !== 'Tasker.Task.Succeeded' &&
        message !== 'Tasker.Task.Failed'
      ) {
        return;
      }
      if (details.task_id === undefined || details.entry === 'MaaTaskerPostStop') return;
      const configState = useConfigStore.getState();
      const runtimeState = useRuntimeStore.getState();
      for (const [instanceId, mapping] of Object.entries(runtimeState.maaTaskIdMapping)) {
        const selectedId = mapping[details.task_id];
        if (!selectedId) continue;
        const task = configState.instances.find((item) => item.id === instanceId)?.selectedTasks.find((item) => item.id === selectedId);
        if (!task) continue;
        const label = runtimeState.taskIdToName[details.task_id] ?? task.customName ?? task.taskName;
        const result = results.get(instanceId) ?? {
          succeeded: [],
          failed: [],
          tasks: [],
          taskStartedAt: {},
        };
        if (message === 'Tasker.Task.Starting') {
          result.taskStartedAt[details.task_id] = Date.now();
        } else {
          const startedAt = result.taskStartedAt[details.task_id];
          const durationSecs =
            startedAt !== undefined
              ? Math.max(0, Math.round(((Date.now() - startedAt) / 1000) * 100) / 100)
              : null;
          delete result.taskStartedAt[details.task_id];
          if (message === 'Tasker.Task.Succeeded') {
            result.succeeded.push(label);
            result.tasks.push({
              label,
              status: 'succeeded',
              duration_secs: durationSecs,
            });
          } else {
            const detail = extractFailureDetail(details);
            result.failed.push({ label, detail });
            result.tasks.push({
              label,
              status: 'failed',
              duration_secs: durationSecs,
              ...(detail ? { detail } : {}),
            });
          }
        }
        results.set(instanceId, result);
      }
    }).then((stop) => {
      if (cancelled) stop();
      else unlisten = stop;
    });

    const unsubscribe = useConfigStore.subscribe((state) => state.instances, (instances, previous) => {
      for (const instance of instances) {
        const prevInstance = previous.find((item) => item.id === instance.id);
        if (!prevInstance?.isRunning && instance.isRunning) {
          autostartQuitController.clearStopRequested(instance.id);
          if (autostartQuitController.getTargetInstanceId() === instance.id) {
            autostartQuitController.markRunObserved();
          }
        }
      }

      for (const instance of previous) {
        if (!instance.isRunning || instances.find((item) => item.id === instance.id)?.isRunning) continue;
        const result = results.get(instance.id);
        results.delete(instance.id);
        const { runResultWebhook } = useConfigStore.getState();
        const { instanceTaskStatus } = useRuntimeStore.getState();
        const url = runResultWebhook.trim();
        const isQuitTarget =
          autostartQuitController.isArmed() &&
          autostartQuitController.getTargetInstanceId() === instance.id;
        const decision = classifyRunCompletion({
          instanceName: instance.name,
          succeeded: result?.succeeded ?? [],
          failed: result?.failed ?? [],
          instanceTaskStatus: instanceTaskStatus[instance.id],
          stopRequested: autostartQuitController.isStopRequested(instance.id),
          webhookUrl: url,
          hasObservedResult: Boolean(result && (result.succeeded.length > 0 || result.failed.length > 0)),
        });
        autostartQuitController.clearStopRequested(instance.id);

        if (!decision.webhookPayload && !isQuitTarget) continue;

        void finalizeRunWithWebhook({
          shouldSendWebhook: Boolean(decision.webhookPayload && url),
          sendWebhook: async () => {
            if (!decision.webhookPayload) return;
            await invoke('send_run_webhook', {
              url: runResultUrl(url, decision.webhookPayload.title, decision.webhookPayload.content),
            });
          },
          onWebhookError: (error) => log.warn('运行结果推送失败:', error),
          finalize: isQuitTarget
            ? () =>
                autostartQuitController.finalize(
                  {
                    outcome: decision.outcome,
                    message: decision.message,
                    instanceName: instance.name,
                    failedTasks: decision.failedTasks,
                    tasks: result?.tasks ?? [],
                  },
                  (request) => invoke('finalize_autostart_run', { request }),
                )
            : undefined,
        });
      }
    });

    return () => {
      cancelled = true;
      unlisten?.();
      unsubscribe();
    };
  }, []);
}
