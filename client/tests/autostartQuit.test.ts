import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  AutostartQuitController,
  RUN_EXIT_CODES,
  classifyRunCompletion,
  finalizeRunWithWebhook,
  formatLocalIsoTimestamp,
  type FinalizeRunRequest,
} from '../src/utils/autostartQuit.ts';

test('RUN_EXIT_CODES matches frozen contract', () => {
  assert.deepEqual(RUN_EXIT_CODES, {
    succeeded: 0,
    partial: 2,
    failed: 1,
    restart_required: 10,
    cancelled: 130,
  });
});

test('classifyRunCompletion maps normal, partial, failed, and cancelled runs', () => {
  const succeeded = classifyRunCompletion({
    instanceName: '全套日常',
    succeeded: ['朝夕心愿', '星海拾光'],
    failed: [],
    instanceTaskStatus: 'Succeeded',
    stopRequested: false,
    webhookUrl: 'https://example.invalid/{title}/{content}',
    hasObservedResult: true,
  });
  assert.equal(succeeded.outcome, 'succeeded');
  assert.equal(succeeded.webhookPayload?.title, 'MaaNikki：任务已完成');

  const partial = classifyRunCompletion({
    instanceName: '全套日常',
    succeeded: ['朝夕心愿'],
    failed: [{ label: '美鸭梨挖掘', detail: '挖掘位冷却中' }],
    instanceTaskStatus: 'Failed',
    stopRequested: false,
    webhookUrl: 'https://example.invalid/{title}/{content}',
    hasObservedResult: true,
  });
  assert.equal(partial.outcome, 'partial');
  assert.deepEqual(partial.failedTasks, [{ label: '美鸭梨挖掘', detail: '挖掘位冷却中' }]);
  assert.equal(partial.webhookPayload?.title, 'MaaNikki：1 个任务未完成');

  const failedWithoutTasks = classifyRunCompletion({
    instanceName: '全套日常',
    succeeded: [],
    failed: [],
    instanceTaskStatus: 'Failed',
    stopRequested: false,
    webhookUrl: 'https://example.invalid/{title}/{content}',
    hasObservedResult: false,
  });
  assert.equal(failedWithoutTasks.outcome, 'failed');
  assert.equal(failedWithoutTasks.webhookPayload, null);

  const staleRunningWithoutTasks = classifyRunCompletion({
    instanceName: '全套日常',
    succeeded: [],
    failed: [],
    instanceTaskStatus: 'Running',
    stopRequested: false,
    webhookUrl: 'https://example.invalid/{title}/{content}',
    hasObservedResult: false,
  });
  assert.equal(staleRunningWithoutTasks.outcome, 'failed');
  assert.equal(staleRunningWithoutTasks.webhookPayload, null);

  const succeededEmptyWithBackendStatus = classifyRunCompletion({
    instanceName: '全套日常',
    succeeded: [],
    failed: [],
    instanceTaskStatus: 'Succeeded',
    stopRequested: false,
    webhookUrl: 'https://example.invalid/{title}/{content}',
    hasObservedResult: false,
  });
  assert.equal(succeededEmptyWithBackendStatus.outcome, 'succeeded');

  const cancelled = classifyRunCompletion({
    instanceName: '全套日常',
    succeeded: ['朝夕心愿'],
    failed: [],
    instanceTaskStatus: 'Failed',
    stopRequested: true,
    webhookUrl: 'https://example.invalid/{title}/{content}',
    hasObservedResult: true,
  });
  assert.equal(cancelled.outcome, 'cancelled');
  assert.equal(cancelled.webhookPayload, null);
});

test('finalizeRunWithWebhook waits for webhook before exiting and ignores webhook failure', async () => {
  const order: string[] = [];
  let releaseWebhook!: () => void;
  const webhookPromise = new Promise<void>((resolve) => {
    releaseWebhook = resolve;
  });

  const done = finalizeRunWithWebhook({
    shouldSendWebhook: true,
    sendWebhook: async () => {
      order.push('webhook:start');
      await webhookPromise;
      order.push('webhook:done');
    },
    finalize: async () => {
      order.push('finalize');
    },
  });

  await Promise.resolve();
  assert.deepEqual(order, ['webhook:start']);
  releaseWebhook();
  await done;
  assert.deepEqual(order, ['webhook:start', 'webhook:done', 'finalize']);

  const errors: unknown[] = [];
  const afterError: string[] = [];
  await finalizeRunWithWebhook({
    shouldSendWebhook: true,
    sendWebhook: async () => {
      afterError.push('webhook:fail');
      throw new Error('network down');
    },
    onWebhookError: (err) => errors.push(err),
    finalize: async () => {
      afterError.push('finalize');
    },
  });
  assert.equal(errors.length, 1);
  assert.deepEqual(afterError, ['webhook:fail', 'finalize']);
});

test('AutostartQuitController is single-shot and forwards exact payload fields', async () => {
  const controller = new AutostartQuitController();
  const captured: FinalizeRunRequest[] = [];

  assert.equal(
    await controller.finalize({ outcome: 'failed', message: 'not armed' }, async (req) => {
      captured.push(req);
    }),
    false,
  );
  assert.equal(captured.length, 0);

  controller.arm({
    instanceId: 'inst-1',
    instanceName: '全套日常',
    startedAt: '2026-12-26T04:00:00+08:00',
  });
  assert.equal(controller.hasRunObserved(), false);
  controller.markRunObserved();
  assert.equal(controller.hasRunObserved(), true);

  assert.equal(
    await controller.finalize(
      {
        outcome: 'restart_required',
        message: '检测到待安装更新',
        tasks: [{ label: '朝夕心愿', status: 'succeeded', duration_secs: 12.5 }],
      },
      async (req) => {
        captured.push(req);
      },
    ),
    true,
  );
  assert.equal(
    await controller.finalize(
      {
        outcome: 'failed',
        message: 'duplicate call',
      },
      async (req) => {
        captured.push(req);
      },
    ),
    false,
  );

  assert.deepEqual(captured, [
    {
      outcome: 'restart_required',
      instance_name: '全套日常',
      started_at: '2026-12-26T04:00:00+08:00',
      message: '检测到待安装更新',
      failed_tasks: [],
      diagnostics_dir: null,
      tasks: [{ label: '朝夕心愿', status: 'succeeded', duration_secs: 12.5 }],
    },
  ]);

  assert.match(
    formatLocalIsoTimestamp(new Date('2026-12-26T04:00:00Z')),
    /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$/,
  );
});
