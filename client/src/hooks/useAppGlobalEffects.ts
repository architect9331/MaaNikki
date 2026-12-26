import { useCallback, useEffect, useRef, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { useShallow } from 'zustand/react/shallow';
import { startGlobalCallbackListener } from '@/components/connection/callbackCache';
import { getInterfaceLangKey } from '@/i18n';
import {
  consumeSelfSave,
  loadConfig,
  maaService,
  resolveI18nText,
  stopInstanceTasksAndExitApp,
} from '@/services';
import { loadIconAsDataUrl } from '@/services/contentResolver';
import { monitorExploration } from '@/services/explorationService';
import { monitorPearpal } from '@/services/pearpalService';
import { monitorResonance } from '@/services/resonanceService';
import * as wsService from '@/services/wsService';
import { useAccountStateStore } from '@/stores/accountStateStore';
import { useConfigStore } from '@/stores/configStore';
import { useRuntimeStore } from '@/stores/runtimeStore';
import { applyTheme } from '@/themes';
import type { MxuConfig } from '@/types/config';
import { apiGet, getApiBase } from '@/utils/backendApi';
import { subscribeBackendEvent } from '@/utils/backendEvent';
import { loggers } from '@/utils/logger';
import { cleanupExpiredLogs } from '@/utils/logRetention';
import {
  createListenerScope,
  setupTrayTaskListeners,
  setupWindowGeometryListeners,
} from '@/utils/tauriListenerLifecycle';
import { useMaaAgentLogger, useMaaCallbackLogger } from '@/utils/useMaaCallbackLogger';
import { useRunResultNotifier } from '@/utils/useRunResultNotifier';
import {
  focusWindow,
  getWindowPosition,
  getWindowSize,
  isTauri,
  isValidWindowSize,
  setWindowTitle,
} from '@/utils/windowUtils';
import type { LoadingState } from './useAppBootstrap';

const log = loggers.app;

let _globalShortcutModule: typeof import('@tauri-apps/plugin-global-shortcut') | null = null;
async function getGlobalShortcut() {
  if (!_globalShortcutModule) {
    _globalShortcutModule = await import('@tauri-apps/plugin-global-shortcut');
  }
  return _globalShortcutModule;
}

function getKeyCombo(e: KeyboardEvent): string {
  const parts: string[] = [];
  if (e.ctrlKey || e.metaKey) parts.push('Ctrl');
  if (e.altKey) parts.push('Alt');
  if (e.shiftKey) parts.push('Shift');

  let key = e.key;
  if (key === 'Control' || key === 'Shift' || key === 'Alt' || key === 'Meta') {
    return parts.join('+');
  }
  if (/^f\d+$/i.test(key)) {
    key = key.toUpperCase();
  } else if (key.length === 1) {
    key = key.toUpperCase();
  }

  parts.push(key);
  return parts.join('+');
}

/**
 * 挂载应用级全局副作用：
 * - 后台服务监控、运行回调/Agent 日志与结果通知
 * - config-changed / state-changed 后端事件同步
 * - 窗口标题/图标/几何监听、系统主题变化、背景图加载
 * - 应用内快捷键、全局快捷键、托盘事件、自停止请求监听
 */
export function useAppGlobalEffects(loadingState: LoadingState) {
  const [backgroundImageDataUrl, setBackgroundImageDataUrl] = useState<string | undefined>(
    undefined,
  );
  const blobUrlRef = useRef<string | undefined>(undefined);

  const {
    logRetentionDays,
    projectInterface,
    interfaceTranslations,
    language,
    basePath,
    theme,
    devMode,
    hotkeys,
    backgroundImage,
    setWindowSize: setWindowSizeStore,
    setWindowPosition: setWindowPositionStore,
  } = useConfigStore(
    useShallow((state) => ({
      logRetentionDays: state.logRetentionDays,
      projectInterface: state.projectInterface,
      interfaceTranslations: state.interfaceTranslations,
      language: state.language,
      basePath: state.basePath,
      theme: state.theme,
      devMode: state.devMode,
      hotkeys: state.hotkeys,
      backgroundImage: state.backgroundImage,
      setWindowSize: state.setWindowSize,
      setWindowPosition: state.setWindowPosition,
    })),
  );

  // 启用 MAA 回调日志、Agent 日志与运行结果通知
  useMaaCallbackLogger();
  useRunResultNotifier();
  useMaaAgentLogger();

  useEffect(() => {
    void startGlobalCallbackListener().catch(() => {});
  }, []);

  // 后台监控服务
  useEffect(() => monitorExploration(), []);
  useEffect(() => monitorResonance(), []);
  useEffect(() => monitorPearpal(), []);

  useEffect(() => {
    const refresh = () =>
      void useAccountStateStore.getState().refresh({ silent: true }).catch(() => {});
    const onVisibility = () => {
      if (document.visibilityState === 'visible') refresh();
    };
    refresh();
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') refresh();
    }, 30000);
    window.addEventListener('focus', refresh);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('focus', refresh);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, []);

  useEffect(() => {
    if (loadingState !== 'success' || !isTauri()) return;
    void cleanupExpiredLogs();
    const timer = window.setInterval(() => {
      void cleanupExpiredLogs();
    }, 60 * 60 * 1000);
    return () => window.clearInterval(timer);
  }, [loadingState, logRetentionDays]);

  // 转换背景图片为 Blob URL
  useEffect(() => {
    if (!backgroundImage) {
      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current);
        blobUrlRef.current = undefined;
      }
      setBackgroundImageDataUrl(undefined);
      return;
    }

    let cancelled = false;
    const loadBackgroundImage = async () => {
      try {
        let fileData: Uint8Array;
        let ext: string;

        if (isTauri()) {
          const { readFile } = await import('@tauri-apps/plugin-fs');
          fileData = await readFile(backgroundImage);
          ext = backgroundImage.split('.').pop()?.toLowerCase() || 'png';
        } else {
          const resp = await fetch(`${getApiBase()}/background-image`);
          if (!resp.ok) {
            setBackgroundImageDataUrl(undefined);
            return;
          }
          const buffer = await resp.arrayBuffer();
          fileData = new Uint8Array(buffer);
          const ct = resp.headers.get('content-type') || 'image/png';
          ext = ct.split('/').pop()?.split(';')[0] || 'png';
        }

        if (cancelled) return;

        const mimeMap: Record<string, string> = {
          png: 'image/png',
          jpg: 'image/jpeg',
          jpeg: 'image/jpeg',
          webp: 'image/webp',
          gif: 'image/gif',
        };
        const mimeType = mimeMap[ext] || 'image/png';

        const arrayBuffer = new ArrayBuffer(fileData.byteLength);
        new Uint8Array(arrayBuffer).set(fileData);
        const blob = new Blob([arrayBuffer], { type: mimeType });
        const blobUrl = URL.createObjectURL(blob);

        if (blobUrlRef.current) URL.revokeObjectURL(blobUrlRef.current);
        blobUrlRef.current = blobUrl;
        setBackgroundImageDataUrl(blobUrl);
      } catch (err) {
        if (!cancelled) {
          log.warn('Failed to load background image:', err);
          setBackgroundImageDataUrl(undefined);
        }
      }
    };

    void loadBackgroundImage();
    return () => {
      cancelled = true;
      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current);
        blobUrlRef.current = undefined;
      }
    };
  }, [backgroundImage]);

  // 窗口标题与托盘 tooltip
  useEffect(() => {
    if (!projectInterface) return;
    const langKey = getInterfaceLangKey(language);
    const translations = interfaceTranslations[langKey];

    const title = projectInterface.title
      ? resolveI18nText(projectInterface.title, translations)
      : projectInterface.version
        ? `${projectInterface.name} ${projectInterface.version}`
        : projectInterface.name;

    setWindowTitle(title);

    if (isTauri()) {
      invoke('update_tray_tooltip', { tooltip: projectInterface.name }).catch((err) => {
        log.warn('设置托盘 tooltip 失败:', err);
      });
    }
  }, [projectInterface, language, interfaceTranslations]);

  // 窗口图标与托盘图标
  useEffect(() => {
    if (!projectInterface?.icon) return;
    const langKey = getInterfaceLangKey(language);
    const translations = interfaceTranslations[langKey];
    const iconPath = resolveI18nText(projectInterface.icon, translations);
    if (!iconPath) return;

    if (isTauri()) {
      const fullIconPath = `${basePath}/${iconPath}`;
      void (async () => {
        try {
          const { getCurrentWindow } = await import('@tauri-apps/api/window');
          await getCurrentWindow().setIcon(fullIconPath);
          log.info('窗口图标已设置:', fullIconPath);
        } catch (err) {
          log.warn('设置窗口图标失败:', err);
        }
        try {
          await invoke('update_tray_icon', { iconPath: fullIconPath });
        } catch (err) {
          log.warn('设置托盘图标失败:', err);
        }
      })();
    } else {
      void loadIconAsDataUrl(projectInterface.icon, basePath, translations).then((url) => {
        if (!url) return;
        let link = document.querySelector<HTMLLinkElement>("link[rel~='icon']");
        if (!link) {
          link = document.createElement('link');
          link.rel = 'icon';
          document.head.appendChild(link);
        }
        link.href = url;
      });
    }
  }, [projectInterface, language, interfaceTranslations, basePath]);

  // 后端状态快照刷新（序号去重防乱序覆盖）
  const backendStatesSeqRef = useRef(0);
  const pendingRunningSyncRef = useRef(false);
  const refreshBackendStates = useCallback(async (syncRunning: boolean): Promise<boolean> => {
    if (syncRunning) pendingRunningSyncRef.current = true;
    const seq = ++backendStatesSeqRef.current;
    const startingBefore =
      typeof document !== 'undefined'
        ? document.documentElement.dataset.maanikkiStartingInstance
        : undefined;
    const backendStates = await maaService.getAllStates();
    if (seq !== backendStatesSeqRef.current || !backendStates) return false;
    const startingAfter =
      typeof document !== 'undefined'
        ? document.documentElement.dataset.maanikkiStartingInstance
        : undefined;
    const preserveRunningInstanceIds = [startingBefore, startingAfter].filter(
      (id): id is string => Boolean(id),
    );
    useRuntimeStore.getState().restoreBackendStates(backendStates, {
      skipRunningState: !pendingRunningSyncRef.current,
      preserveRunningInstanceIds,
    });
    pendingRunningSyncRef.current = false;
    return true;
  }, []);

  // 监听外部配置变更（跨端同步）
  useEffect(() => {
    const handleConfigChanged = async () => {
      if (consumeSelfSave()) {
        log.debug('跳过本客户端自身触发的 config-changed');
        return;
      }
      log.info('收到 config-changed（来自其他客户端），重新拉取配置...');
      try {
        const configState = useConfigStore.getState();
        if (isTauri()) {
          const config = await loadConfig(configState.dataPath, configState.projectInterface?.name);
          if (config) {
            configState.importConfig(config);
            log.info('配置已从磁盘重新同步');
          }
        } else {
          const config = await apiGet<MxuConfig>('/config');
          if (config) {
            configState.importConfig(config);
            log.info('配置已从后端重新同步');
          }
        }
        await refreshBackendStates(true);
      } catch (err) {
        log.warn('重新拉取配置失败:', err);
      }
    };

    return subscribeBackendEvent(
      'config-changed-external',
      () => void handleConfigChanged(),
      () => wsService.onConfigChanged(handleConfigChanged),
      (err) => log.warn('注册 config-changed 监听失败:', err),
    );
  }, [refreshBackendStates]);

  // 监听后端状态变更（任务进度、连接与资源状态）
  useEffect(() => {
    let debounceTimer: ReturnType<typeof setTimeout> | null = null;
    let pendingTaskKind = false;

    const isTaskKind = (kind: string) =>
      kind === 'task-started' ||
      kind === 'task-stopped' ||
      kind === 'task-progress' ||
      kind === 'tasks-completed';

    const handleStateChanged = (instanceId: string, kind: string) => {
      if (isTaskKind(kind)) pendingTaskKind = true;
      if (kind === 'tasks-completed') {
        const cfg = useConfigStore.getState();
        cfg.clearAllTaskRunOnce(instanceId);
        if (cfg.instances.some((item) => item.id === instanceId)) {
          void focusWindow();
        }
      }
      if (debounceTimer) clearTimeout(debounceTimer);
      const shouldSyncRunning = pendingTaskKind;
      debounceTimer = setTimeout(async () => {
        pendingTaskKind = false;
        try {
          const applied = await refreshBackendStates(shouldSyncRunning);
          if (applied) {
            log.debug('收到 state-changed，已刷新运行时状态, kind:', kind);
          }
        } catch (err) {
          log.warn('state-changed 后刷新状态失败:', err);
        }
      }, 300);
    };

    const unsubscribe = subscribeBackendEvent<{ instance_id: string; kind: string }>(
      'state-changed',
      (payload) => handleStateChanged(payload.instance_id, payload.kind),
      () => wsService.onStateChanged(handleStateChanged),
      (err) => log.warn('注册 state-changed 监听失败:', err),
    );

    return () => {
      if (debounceTimer) clearTimeout(debounceTimer);
      unsubscribe();
    };
  }, [refreshBackendStates]);

  // 系统主题切换同步
  useEffect(() => {
    const mediaQuery = window.matchMedia('(prefers-color-scheme: dark)');
    const handleSystemThemeChange = (e: MediaQueryListEvent) => {
      if (theme === 'system') {
        const mode = e.matches ? 'dark' : 'light';
        applyTheme(mode, useConfigStore.getState().accentColor);
      }
    };
    mediaQuery.addEventListener('change', handleSystemThemeChange);
    return () => mediaQuery.removeEventListener('change', handleSystemThemeChange);
  }, [theme]);

  // 窗口大小与位置监听
  useEffect(() => {
    if (!isTauri()) return;
    return setupWindowGeometryListeners({
      loadWindow: async () => {
        const { getCurrentWindow } = await import('@tauri-apps/api/window');
        return getCurrentWindow();
      },
      getWindowSize,
      getWindowPosition,
      isValidWindowSize,
      onSaveSize: setWindowSizeStore,
      onSavePosition: setWindowPositionStore,
      onError: (err) => log.warn('监听窗口大小/位置变化失败:', err),
    });
  }, [setWindowSizeStore, setWindowPositionStore]);

  // 屏蔽浏览器默认右键菜单
  useEffect(() => {
    const handleContextMenu = (e: MouseEvent) => {
      const target = e.target as HTMLElement;
      if (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable) {
        return;
      }
      e.preventDefault();
    };
    document.addEventListener('contextmenu', handleContextMenu);
    return () => document.removeEventListener('contextmenu', handleContextMenu);
  }, []);

  // 应用内快捷键与浏览器默认快捷键屏蔽
  useEffect(() => {
    const shouldIgnoreHotkey = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement | null;
      if (!el) return false;
      const tag = el.tagName?.toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select') return true;
      if (el.isContentEditable) return true;
      return el.getAttribute?.('role') === 'textbox';
    };

    const handleKeyDown = (e: KeyboardEvent) => {
      const isCtrlOrMeta = e.ctrlKey || e.metaKey;

      if (e.key === 'F5' && import.meta.env.PROD && !devMode) {
        e.preventDefault();
        return;
      }

      if (isCtrlOrMeta) {
        if (e.key.toLowerCase() === 'r' && import.meta.env.PROD && !devMode) {
          e.preventDefault();
          return;
        }
        const blockedKeys = ['f', 's', 'u', 'p', 'g', 'j', 'h', 'd', 'n', 't', 'w'];
        if (blockedKeys.includes(e.key.toLowerCase())) {
          e.preventDefault();
          return;
        }
        if (e.shiftKey && ['i', 't', 'n'].includes(e.key.toLowerCase())) {
          e.preventDefault();
          return;
        }
      }

      if (e.repeat || shouldIgnoreHotkey(e)) return;
      const combo = getKeyCombo(e);
      if (!combo) return;

      const currentHotkeys = useConfigStore.getState().hotkeys;
      if (currentHotkeys?.globalEnabled) return;

      const startKey = currentHotkeys?.startTasks || 'F10';
      const stopKey = currentHotkeys?.stopTasks || 'F11';

      if (combo === startKey) {
        e.preventDefault();
        document.dispatchEvent(
          new CustomEvent('mxu-start-tasks', { detail: { source: 'hotkey', combo } }),
        );
        return;
      }

      if (combo === stopKey) {
        e.preventDefault();
        document.dispatchEvent(
          new CustomEvent('mxu-stop-tasks', { detail: { source: 'hotkey', combo } }),
        );
        return;
      }

      if (e.key === 'F12' && import.meta.env.PROD) {
        e.preventDefault();
      }
    };

    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [devMode]);

  // 全局快捷键（窗口失焦时生效）
  useEffect(() => {
    const { setGlobalHotkeyError } = useRuntimeStore.getState();
    if (!hotkeys?.globalEnabled) {
      setGlobalHotkeyError(null);
      return;
    }
    if (!isTauri()) return;

    const startKey = hotkeys.startTasks || 'F10';
    const stopKey = hotkeys.stopTasks || 'F11';
    const toTauriKey = (k: string) => k.replace(/^Ctrl\+/i, 'CommandOrControl+');

    const GLOBAL_HOTKEY_THROTTLE_MS = 1000;
    let lastStartTime = 0;

    const registerKeys = async () => {
      let registeringKey = startKey;
      try {
        const { register } = await getGlobalShortcut();
        await register(toTauriKey(startKey), (event) => {
          if (event.state !== 'Pressed') return;
          const capture = document.documentElement.dataset.maanikkiKeyCapture;
          if (capture === 'active' || Number(capture) > Date.now()) return;
          const now = Date.now();
          if (now - lastStartTime < GLOBAL_HOTKEY_THROTTLE_MS) return;
          lastStartTime = now;
          document.dispatchEvent(
            new CustomEvent('mxu-start-tasks', {
              detail: { source: 'global-hotkey', combo: startKey },
            }),
          );
        });
        registeringKey = stopKey;
        if (stopKey !== startKey) {
          await register(toTauriKey(stopKey), (event) => {
            if (event.state !== 'Pressed') return;
            const capture = document.documentElement.dataset.maanikkiKeyCapture;
            if (capture === 'active' || Number(capture) > Date.now()) return;
            document.dispatchEvent(
              new CustomEvent('mxu-stop-tasks', {
                detail: { source: 'global-hotkey', combo: stopKey },
              }),
            );
          });
        }
        log.info('全局快捷键已注册:', startKey, stopKey);
        setGlobalHotkeyError(null);
      } catch (err) {
        log.error('注册全局快捷键失败:', err);
        const message = err instanceof Error ? err.message : String(err);
        let conflict = /already registered/i.test(message);
        if (!conflict) {
          conflict = await getGlobalShortcut()
            .then(({ isRegistered }) => isRegistered(toTauriKey(registeringKey)))
            .catch(() => false);
        }
        setGlobalHotkeyError({ combo: registeringKey, conflict, message });
      }
    };

    void registerKeys();
    return () => {
      getGlobalShortcut()
        .then(({ unregisterAll }) => unregisterAll())
        .catch(() => {});
    };
  }, [hotkeys?.globalEnabled, hotkeys?.startTasks, hotkeys?.stopTasks]);

  // 托盘开始/停止事件
  useEffect(() => {
    if (!isTauri()) return;
    return setupTrayTaskListeners({
      loadListen: async () => {
        const { listen } = await import('@tauri-apps/api/event');
        return listen;
      },
      onStartTasks: () => {
        log.info('收到托盘开始任务事件');
        document.dispatchEvent(
          new CustomEvent('mxu-start-tasks', { detail: { source: 'tray' } }),
        );
      },
      onStopTasks: () => {
        log.info('收到托盘停止任务事件');
        document.dispatchEvent(new CustomEvent('mxu-stop-tasks', { detail: { source: 'tray' } }));
      },
      onRegistered: () => log.info('托盘事件监听已注册'),
      onError: (err) => log.warn('注册托盘事件监听失败:', err),
    });
  }, []);

  // 自停止请求监听
  useEffect(() => {
    if (!isTauri()) return;
    const scope = createListenerScope((err) => {
      log.warn('清理停止自身事件监听失败:', err);
    });

    const setupSelfStopListener = async () => {
      try {
        const unlisten = await maaService.onSelfStopRequested(async ({ instanceId }) => {
          if (scope.isDisposed()) return;
          log.info(`[self-stop#${instanceId}] 收到停止自身请求`);
          try {
            const stopped = await stopInstanceTasksAndExitApp(instanceId);
            if (!stopped) {
              log.warn(`[self-stop#${instanceId}] 停止超时，取消退出应用`);
            }
          } catch (error) {
            log.error(`[self-stop#${instanceId}] 停止自身流程失败:`, error);
          }
        });
        scope.add(unlisten);
      } catch (error) {
        scope.dispose();
        log.warn('注册停止自身事件监听失败:', error);
      }
    };

    void setupSelfStopListener();
    return () => scope.dispose();
  }, []);

  return { backgroundImageDataUrl };
}
