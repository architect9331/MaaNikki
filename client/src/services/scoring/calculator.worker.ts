import { calculate } from './optimizer';
import type { CalculationRequest, ScoringCatalog } from './types';

type WorkerMessage =
  | { type: 'initCatalog'; catalog: ScoringCatalog }
  | {
      type: 'calculate';
      requestId: number;
      payload: Omit<CalculationRequest, 'catalog'> & { catalog?: ScoringCatalog };
    }
  | CalculationRequest;

let cachedCatalog: ScoringCatalog | null = null;

self.onmessage = (event: MessageEvent<WorkerMessage>) => {
  const data = event.data;

  if ('type' in data) {
    if (data.type === 'initCatalog') {
      cachedCatalog = data.catalog;
      return;
    }

    if (data.type === 'calculate') {
      const { requestId, payload } = data;
      try {
        if (payload.catalog) {
          cachedCatalog = payload.catalog;
        }
        const catalog = payload.catalog ?? cachedCatalog;
        if (!catalog) {
          self.postMessage({ requestId, error: '计分资料尚未初始化，请重试。' });
          return;
        }
        const result = calculate({ ...payload, catalog }, (stage) =>
          self.postMessage({ requestId, stage }),
        );
        self.postMessage({ requestId, result });
      } catch (error) {
        self.postMessage({
          requestId,
          error: error instanceof Error ? error.message : String(error),
        });
      }
      return;
    }
  }

  // 向后兼容旧协议（直接传入完整 CalculationRequest）
  try {
    cachedCatalog = data.catalog;
    const result = calculate(data, (stage) => self.postMessage({ stage }));
    self.postMessage({ result });
  } catch (error) {
    self.postMessage({ error: error instanceof Error ? error.message : String(error) });
  }
};
