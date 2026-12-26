import { create } from 'zustand';
import { toast } from 'sonner';
import { useConfigStore } from '@/stores/configStore';
import type { SelectedTask } from '@/types/interface';
import { generateTaskPipelineOverride } from '@/utils/pipelineOverride';
import { isTauri } from '@/utils/paths';
import { focusWindow } from '@/utils/windowUtils';
import { waitForTaskResult } from '@/components/connection/callbackCache';
import { maaService } from './maaService';
import {
  prepareDesktopWindowSession,
  resolveDesktopWindowSessionContext,
  startSessionTasks,
} from './maaSession';
import { dailyWindowReserved, reserveDailyWindow } from './explorationService';
import { stopInstanceTasks } from './taskStopService';
import { wardrobeBusy } from './wardrobeService';

const INSTANCE_ID = 'maanikki-fishing';
type Status = 'idle' | 'starting' | 'fishing' | 'stopping';
export const useFishingStore = create<{ status: Status }>(() => ({ status: 'idle' }));

let pending: Promise<void> | null = null;
let cancellation: AbortController | null = null;

export function fishingBusy() {
  return pending !== null;
}

export function stopFishing() {
  if (!pending) return;
  useFishingStore.setState({ status: 'stopping' });
  cancellation?.abort();
}

/**
 * One fishing session at the current spot. It takes the window like a daily run,
 * so the assist features pause and resume by themselves afterwards.
 */
export function startFishing(): Promise<void> {
  if (pending) return pending;
  const abort = new AbortController();
  cancellation = abort;
  useFishingStore.setState({ status: 'starting' });
  pending = run(abort.signal).finally(() => {
    pending = null;
    cancellation = null;
    useFishingStore.setState({ status: 'idle' });
  });
  return pending;
}

async function run(signal: AbortSignal) {
  let release: (() => void) | undefined;
  let created = false;
  let submitted = false;
  const check = () => { if (signal.aborted) throw new Error('钓鱼已停止'); };
  try {
    if (!isTauri()) throw new Error('请在桌面客户端钓鱼。');
    const configState = useConfigStore.getState();
    const busy = '请等待当前任务结束后再钓鱼。';
    if (wardrobeBusy() || dailyWindowReserved() || configState.instances.some((instance) => instance.isRunning)) throw new Error(busy);
    const sessionCtx = resolveDesktopWindowSessionContext('请先加载项目资源。');
    const { projectInterface: pi, controller, resource } = sessionCtx;
    if (await maaService.isWorkstationLocked()) throw new Error('请解锁桌面后再钓鱼。');
    check();
    release = await reserveDailyWindow();
    check();
    const backend = await maaService.getAllStates();
    if (!backend) throw new Error('无法读取任务状态。');
    if (Object.values(backend.instances).some((item) => item.isRunning)) throw new Error(busy);
    await prepareDesktopWindowSession({
      instanceId: INSTANCE_ID,
      context: sessionCtx,
      checkCancelled: check,
      onInstanceCreated: () => {
        created = true;
      },
      errors: {
        resourceFailed: '钓鱼资源加载失败。',
      },
    });
    const task: SelectedTask = { id: INSTANCE_ID, taskName: 'current_fishing', enabled: true, expanded: false, optionValues: {} };
    const definition = { ...pi, task: [...pi.task, { name: 'current_fishing', label: '当前位置钓鱼', entry: 'MaaNikki_Fishing' }] };
    const ids = await startSessionTasks({
      instanceId: INSTANCE_ID,
      projectInterface: pi,
      tasks: [{
        entry: 'MaaNikki_Fishing',
        task_name: 'current_fishing',
        selected_task_id: INSTANCE_ID,
        pipeline_override: generateTaskPipelineOverride(task, definition, controller.name, resource.name, configState.globalOptionValues),
      }],
      taskDisplayNames: ['当前位置钓鱼'],
      controllerName: controller.name,
      controllerType: controller.type,
      resourceName: resource.name,
      basePath: sessionCtx.basePath,
      onBeforeSubmit: () => {
        submitted = true;
      },
    });
    if (ids.length !== 1) throw new Error('钓鱼任务提交失败。');
    useFishingStore.setState({ status: 'fishing' });
    const outcome = await waitForTaskResult(ids[0], { signal });
    check();
    if (outcome !== 'succeeded') throw new Error('钓鱼未完成，请查看日志。');
    toast.success('钓鱼完成');
  } catch (error) {
    if (!signal.aborted) toast.error(String(error instanceof Error ? error.message : error));
  } finally {
    try {
      if (submitted && !await stopInstanceTasks(INSTANCE_ID)) toast.error('钓鱼尚未停止，请稍后再试。');
      if (created) await maaService.destroyInstance(INSTANCE_ID);
    } catch (error) {
      toast.error(String(error instanceof Error ? error.message : error));
    }
    release?.();
    if (submitted) await focusWindow().catch(() => {});
  }
}
