export type Unlisten = () => void;

export interface ListenerScope {
  isDisposed(): boolean;
  add(unlisten: Unlisten): boolean;
  dispose(): void;
}

/**
 * 为单个 React effect 或异步初始化过程管理一组可注销监听器。
 *
 * 约定：
 * - `add()` 在未关闭时登记注销函数并返回 `true`；已关闭时立即调用传入函数并返回 `false`。
 * - `dispose()` 幂等，逐个清理已登记注销函数；单个注销函数抛错不会阻止其余清理。
 */
export function createListenerScope(onError?: (err: unknown) => void): ListenerScope {
  let disposed = false;
  const unlisteners: Unlisten[] = [];

  const safeCall = (unlisten: Unlisten) => {
    try {
      unlisten();
    } catch (err) {
      onError?.(err);
    }
  };

  return {
    isDisposed: () => disposed,
    add(unlisten: Unlisten): boolean {
      if (disposed) {
        safeCall(unlisten);
        return false;
      }
      unlisteners.push(unlisten);
      return true;
    },
    dispose(): void {
      disposed = true;
      for (const unlisten of unlisteners.splice(0)) {
        safeCall(unlisten);
      }
    },
  };
}

export interface WindowSizeLike {
  width: number;
  height: number;
}

export interface WindowPositionLike {
  x: number;
  y: number;
}

export interface WindowGeometryHandle {
  isMaximized(): Promise<boolean>;
  isMinimized(): Promise<boolean>;
  onResized(handler: () => void): Promise<Unlisten>;
  onMoved(handler: () => void): Promise<Unlisten>;
}

export interface WindowGeometryListenerDeps {
  loadWindow: () => Promise<WindowGeometryHandle>;
  getWindowSize: () => Promise<WindowSizeLike | null>;
  getWindowPosition: () => Promise<WindowPositionLike | null>;
  isValidWindowSize: (width: number, height: number) => boolean;
  onSaveSize: (size: WindowSizeLike) => void;
  onSavePosition: (position: WindowPositionLike) => void;
  debounceMs?: number;
  onError?: (err: unknown) => void;
}

/**
 * 监听窗口大小与位置变化并在防抖后持久化。
 * 保证卸载竞态下不遗留监听、不泄漏定时器、不写入过期状态。
 */
export function setupWindowGeometryListeners(deps: WindowGeometryListenerDeps): () => void {
  const scope = createListenerScope(deps.onError);
  const debounceMs = deps.debounceMs ?? 500;
  let resizeTimeout: ReturnType<typeof setTimeout> | null = null;
  let moveTimeout: ReturnType<typeof setTimeout> | null = null;

  const clearTimers = () => {
    if (resizeTimeout !== null) {
      clearTimeout(resizeTimeout);
      resizeTimeout = null;
    }
    if (moveTimeout !== null) {
      clearTimeout(moveTimeout);
      moveTimeout = null;
    }
  };

  const cleanup = () => {
    try {
      scope.dispose();
    } finally {
      clearTimers();
    }
  };

  const setupListener = async () => {
    try {
      const currentWindow = await deps.loadWindow();
      if (scope.isDisposed()) return;

      const shouldSkipPersistence = async () => {
        if (scope.isDisposed()) return true;
        if (await currentWindow.isMaximized()) return true;
        if (scope.isDisposed()) return true;
        if (await currentWindow.isMinimized()) return true;
        return scope.isDisposed();
      };

      const unlistenResize = await currentWindow.onResized(() => {
        if (scope.isDisposed()) return;
        if (resizeTimeout !== null) {
          clearTimeout(resizeTimeout);
          resizeTimeout = null;
        }
        resizeTimeout = setTimeout(() => {
          resizeTimeout = null;
          if (scope.isDisposed()) return;
          void (async () => {
            try {
              // 最大化或最小化时不保存大小
              if (await shouldSkipPersistence()) return;

              const size = await deps.getWindowSize();
              if (scope.isDisposed()) return;
              if (size && deps.isValidWindowSize(size.width, size.height)) {
                deps.onSaveSize(size);
              }
            } catch (err) {
              deps.onError?.(err);
            }
          })();
        }, debounceMs);
      });
      if (!scope.add(unlistenResize)) return;

      const unlistenMove = await currentWindow.onMoved(() => {
        if (scope.isDisposed()) return;
        if (moveTimeout !== null) {
          clearTimeout(moveTimeout);
          moveTimeout = null;
        }
        moveTimeout = setTimeout(() => {
          moveTimeout = null;
          if (scope.isDisposed()) return;
          void (async () => {
            try {
              // 最大化或最小化时不保存位置（Windows 最小化会产生 -32000 坐标）
              if (await shouldSkipPersistence()) return;

              const position = await deps.getWindowPosition();
              if (scope.isDisposed()) return;
              if (position && position.x > -10000 && position.y > -10000) {
                deps.onSavePosition(position);
              }
            } catch (err) {
              deps.onError?.(err);
            }
          })();
        }, debounceMs);
      });
      if (!scope.add(unlistenMove)) return;
    } catch (err) {
      cleanup();
      deps.onError?.(err);
    }
  };

  void setupListener();

  return cleanup;
}

export type EventListenFn = (event: string, handler: () => void) => Promise<Unlisten>;

export interface TrayTaskListenerDeps {
  loadListen: () => Promise<EventListenFn>;
  onStartTasks: () => void;
  onStopTasks: () => void;
  onRegistered?: () => void;
  onError?: (err: unknown) => void;
}

/**
 * 监听托盘开始/停止任务事件。
 * 任一阶段卸载或注册失败都会清理本次已注册监听，避免残留或半初始化状态。
 */
export function setupTrayTaskListeners(deps: TrayTaskListenerDeps): () => void {
  const scope = createListenerScope(deps.onError);

  const setupTrayListeners = async () => {
    try {
      const listen = await deps.loadListen();
      if (scope.isDisposed()) return;

      const unlistenStart = await listen('tray-start-tasks', () => {
        if (scope.isDisposed()) return;
        deps.onStartTasks();
      });
      if (!scope.add(unlistenStart)) return;

      const unlistenStop = await listen('tray-stop-tasks', () => {
        if (scope.isDisposed()) return;
        deps.onStopTasks();
      });
      if (!scope.add(unlistenStop)) return;

      deps.onRegistered?.();
    } catch (err) {
      scope.dispose();
      deps.onError?.(err);
    }
  };

  void setupTrayListeners();

  return () => {
    scope.dispose();
  };
}

export interface WindowMaximizedHandle {
  isMaximized(): Promise<boolean>;
  onResized(handler: () => void): Promise<Unlisten>;
}

export interface WindowMaximizedListenerDeps {
  loadWindow: () => Promise<WindowMaximizedHandle>;
  onMaximizedChange: (maximized: boolean) => void;
  onError?: (err: unknown) => void;
}

/**
 * 查询并监听窗口最大化状态变化（TitleBar）。
 * 防止初始化或回调 await 期间组件卸载后继续写入状态或残留监听。
 */
export function setupWindowMaximizedListener(deps: WindowMaximizedListenerDeps): () => void {
  const scope = createListenerScope(deps.onError);

  const setup = async () => {
    try {
      const appWindow = await deps.loadWindow();
      if (scope.isDisposed()) return;

      // 获取初始状态
      const initialMaximized = await appWindow.isMaximized();
      if (scope.isDisposed()) return;
      deps.onMaximizedChange(initialMaximized);

      // 监听窗口状态变化
      const unlisten = await appWindow.onResized(() => {
        if (scope.isDisposed()) return;
        void (async () => {
          try {
            const maximized = await appWindow.isMaximized();
            if (scope.isDisposed()) return;
            deps.onMaximizedChange(maximized);
          } catch (err) {
            deps.onError?.(err);
          }
        })();
      });
      scope.add(unlisten);
    } catch (err) {
      scope.dispose();
      deps.onError?.(err);
    }
  };

  void setup();

  return () => {
    scope.dispose();
  };
}
