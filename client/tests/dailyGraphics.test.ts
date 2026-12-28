import assert from 'node:assert/strict';
import test from 'node:test';
import { addDailyGraphics } from '../src/utils/dailyGraphics.ts';

const prepare = 'MaaNikki_DailyGraphicsPrepare';
const restore = 'MaaNikki_DailyGraphicsRestore';
const close = 'MaaNikki_CloseGame';

test('daily graphics wraps a batch exactly once and before shutdown', () => {
  for (const shutdown of [[], [close]]) {
    const labels = ['start', 'dig', 'home', ...shutdown];
    const tasks = labels.map(entry => ({ entry, pipeline_override: 'original' }));
    addDailyGraphics(tasks, labels, 1, 'global');
    assert.deepEqual(tasks.map(t => t.entry), ['start', prepare, 'dig', 'home', restore, ...shutdown]);
    assert.deepEqual(labels, ['start', '临时切换流畅画质', 'dig', 'home', '恢复原画质', ...shutdown]);
    assert.deepEqual(tasks.filter(t => t.pipeline_override === 'global').map(t => t.entry), [prepare, restore]);
  }
});

test('no graphics tasks for unrelated or already closing batches', () => {
  for (const index of [-1, 1]) {
    const labels = [close, 'home'];
    const tasks = labels.map(entry => ({ entry, pipeline_override: 'original' }));
    addDailyGraphics(tasks, labels, index, 'global');
    assert.deepEqual(tasks.map(t => t.entry), [close, 'home']);
  }
});

test('disabled graphics restores a pending backup before the first daily with a queue ID', () => {
  const labels = ['start', 'home', close];
  const tasks = labels.map(entry => ({ entry, pipeline_override: 'original', selected_task_id: entry }));
  addDailyGraphics(tasks, labels, 1, 'global', true);
  assert.deepEqual(tasks.map(t => t.selected_task_id), ['start', restore, 'home', close]);
  assert.deepEqual(labels, ['start', '恢复原画质', 'home', close]);
});
