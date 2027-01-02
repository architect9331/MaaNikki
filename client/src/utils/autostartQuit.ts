/**
 * `--quit-after-run` 自动化收口契约与退出协调器。
 *
 * 本模块仅使用标准 TypeScript/JavaScript 原语，不依赖 `@/` 或 Tauri 运行时，
 * 以便直接在 Node 测试环境中验证所有 5 类退出路径及 webhook 串行顺序。
 */

export type RunOutcome =
  | 'succeeded'
  | 'partial'
  | 'failed'
  | 'restart_required'
  | 'cancelled';

export const RUN_EXIT_CODES: Record<RunOutcome, number> = {
  succeeded: 0,
  partial: 2,
  failed: 1,
  restart_required: 10,
  cancelled: 130,
};

export type RunTaskStatus = 'succeeded' | 'failed' | 'skipped' | 'cancelled';

export interface RunTaskSummary {
  label: string;
  status: RunTaskStatus;
  duration_secs?: number | null;
  detail?: string | null;
}

export interface FailedTaskSummary {
  label: string;
  detail: string;
}

export interface FinalizeRunRequest {
  outcome: RunOutcome;
  instance_name: string | null;
  started_at: string | null;
  message: string;
  failed_tasks: FailedTaskSummary[];
  diagnostics_dir: string | null;
  tasks?: RunTaskSummary[];
}

export interface RunCompletionInput {
  instanceName: string;
  succeeded: readonly string[];
  failed: readonly FailedTaskSummary[];
  /** `null` 表示停止流程已清理状态；`'Failed'` / `'Succeeded'` 来自后端状态快照 */
  instanceTaskStatus: string | null | undefined;
  stopRequested: boolean;
  webhookUrl: string;
  hasObservedResult: boolean;
}

export interface RunCompletionDecision {
  outcome: RunOutcome;
  message: string;
  failedTasks: FailedTaskSummary[];
  webhookPayload: { title: string; content: string } | null;
}

/** 将给定时间戳格式化为带本地时区偏移的 RFC 3339 字符串（秒精度）。 */
export function formatLocalIsoTimestamp(date: Date = new Date()): string {
  const pad = (value: number) => String(Math.trunc(Math.abs(value))).padStart(2, '0');
  const offsetMinutes = -date.getTimezoneOffset();
  const sign = offsetMinutes >= 0 ? '+' : '-';
  const hours = Math.floor(Math.abs(offsetMinutes) / 60);
  const minutes = Math.abs(offsetMinutes) % 60;
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}${sign}${pad(hours)}:${pad(minutes)}`;
}

/** 根据任务回调汇总与停止标记计算最终 outcome 与可选 webhook 摘要。 */
export function classifyRunCompletion(input: RunCompletionInput): RunCompletionDecision {
  const failedTasks = input.failed.map((task) => ({ label: task.label, detail: task.detail }));

  if (input.stopRequested || input.instanceTaskStatus === null) {
    return {
      outcome: 'cancelled',
      message: '任务已主动停止',
      failedTasks,
      webhookPayload: null,
    };
  }

  let outcome: RunOutcome = 'succeeded';
  let message = '任务执行完成';

  if (failedTasks.length > 0) {
    outcome = 'partial';
    message = `主流程已完成，${failedTasks.length} 个子任务未完成`;
  } else if (input.instanceTaskStatus === 'Failed') {
    if (input.succeeded.length > 0) {
      outcome = 'partial';
      message = '主流程已完成，但存在未完成任务';
    } else {
      outcome = 'failed';
      message = '任务执行失败';
    }
  } else if (input.succeeded.length === 0 && input.instanceTaskStatus !== 'Succeeded') {
    outcome = 'failed';
    message = '任务未正常完成或启动中断';
  }

  const shouldNotify = Boolean(input.webhookUrl.trim()) && input.hasObservedResult;
  const webhookPayload = shouldNotify
    ? {
        title: failedTasks.length
          ? `MaaNikki：${failedTasks.length} 个任务未完成`
          : 'MaaNikki：任务已完成',
        content: [
          `配置：${input.instanceName}`,
          `完成 ${input.succeeded.length} 个`,
          ...(failedTasks.length
            ? [`未完成：${failedTasks.map((task) => task.label).join('、')}`]
            : []),
        ].join('\n'),
      }
    : null;

  return { outcome, message, failedTasks, webhookPayload };
}

export interface FinalizeWithWebhookDeps {
  shouldSendWebhook: boolean;
  sendWebhook: () => Promise<void>;
  onWebhookError?: (error: unknown) => void;
  finalize?: () => Promise<unknown>;
}

/** 串行保证可选 webhook 先完成（失败仅记录告警），随后才触发进程收口退出。 */
export async function finalizeRunWithWebhook(deps: FinalizeWithWebhookDeps): Promise<void> {
  if (deps.shouldSendWebhook) {
    try {
      await deps.sendWebhook();
    } catch (error) {
      deps.onWebhookError?.(error);
    }
  }
  if (deps.finalize) {
    await deps.finalize();
  }
}

export interface FinalizeParams {
  outcome: RunOutcome;
  message: string;
  instanceName?: string | null;
  failedTasks?: FailedTaskSummary[];
  diagnosticsDir?: string | null;
  tasks?: RunTaskSummary[];
}

/** 管理单次 `--quit-after-run` 自动执行会话的退出状态，避免重复退出或竞态。 */
export class AutostartQuitController {
  private armed = false;
  private finalized = false;
  private targetInstanceId: string | null = null;
  private targetInstanceName: string | null = null;
  private startedAt: string | null = null;
  private runObserved = false;
  private readonly stopRequestedIds = new Set<string>();

  arm(params: { instanceId: string | null; instanceName: string | null; startedAt: string }): void {
    this.armed = true;
    this.finalized = false;
    this.targetInstanceId = params.instanceId;
    this.targetInstanceName = params.instanceName;
    this.startedAt = params.startedAt;
    this.runObserved = false;
  }

  reset(): void {
    this.armed = false;
    this.finalized = false;
    this.targetInstanceId = null;
    this.targetInstanceName = null;
    this.startedAt = null;
    this.runObserved = false;
    this.stopRequestedIds.clear();
  }

  isArmed(): boolean {
    return this.armed;
  }

  isFinalized(): boolean {
    return this.finalized;
  }

  getTargetInstanceId(): string | null {
    return this.targetInstanceId;
  }

  getTargetInstanceName(): string | null {
    return this.targetInstanceName;
  }

  getStartedAt(): string | null {
    return this.startedAt;
  }

  markRunObserved(): void {
    this.runObserved = true;
  }

  hasRunObserved(): boolean {
    return this.runObserved;
  }

  markStopRequested(instanceId: string): void {
    this.stopRequestedIds.add(instanceId);
  }

  clearStopRequested(instanceId: string): void {
    this.stopRequestedIds.delete(instanceId);
  }

  isStopRequested(instanceId: string): boolean {
    return this.stopRequestedIds.has(instanceId);
  }

  async finalize(
    params: FinalizeParams,
    invokeFinalize: (request: FinalizeRunRequest) => Promise<unknown>,
  ): Promise<boolean> {
    if (!this.armed || this.finalized) {
      return false;
    }
    this.finalized = true;
    const request: FinalizeRunRequest = {
      outcome: params.outcome,
      instance_name: params.instanceName ?? this.targetInstanceName,
      started_at: this.startedAt,
      message: params.message,
      failed_tasks: params.failedTasks ?? [],
      diagnostics_dir: params.diagnosticsDir ?? null,
      ...(params.tasks ? { tasks: params.tasks } : {}),
    };
    await invokeFinalize(request);
    return true;
  }
}

export const autostartQuitController = new AutostartQuitController();
