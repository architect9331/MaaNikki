import type { TaskConfig } from '../types/maa';

// Bracket the submitted batch once. Never put recovery after closing the game.
export function addDailyGraphics(
  tasks: TaskConfig[], labels: string[], firstDaily: number, pipeline: string, restoreOnly = false,
) {
  const close = tasks.findIndex(task => task.entry === 'MaaNikki_CloseGame');
  if (firstDaily < 0 || (close >= 0 && close <= firstDaily)) return;
  const insert = (at: number, stage: 'Prepare' | 'Restore', label: string) => {
    const entry = 'MaaNikki_DailyGraphics' + stage;
    tasks.splice(at, 0, { entry, task_name: entry, selected_task_id: entry, pipeline_override: pipeline });
    labels.splice(at, 0, label);
  };
  if (restoreOnly) {
    insert(firstDaily, 'Restore', '恢复原画质');
    return;
  }
  insert(close < 0 ? tasks.length : close, 'Restore', '恢复原画质');
  insert(firstDaily, 'Prepare', '临时切换流畅画质');
}
