import { useCallback, useEffect, useRef, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import type { BadPathType } from '@/components';
import { getInterfaceLangKey } from '@/i18n';
import {
  autoLoadInterface,
  checkAndPrepareDownload,
  consumeConfigRecoveryNotice,
  loadConfig,
  loadConfigFromStorage,
  maaService,
  markSelfSave,
  proxySettingsForUpdateDownload,
  type ConfigRecoveryNotice,
} from '@/services';
import { loadWebUIAppearance, loadWebUILayout } from '@/services/appearanceStorage';
import { clearIconDataUrlCache } from '@/services/contentResolver';
import {
  explorationOwnsWindow,
  initializeExploration,
  useExplorationStore,
} from '@/services/explorationService';
import { initTelemetry, isTelemetryBlockedByBuild } from '@/services/telemetryService';
import {
  clearPendingUpdateInfo,
  consumeUpdateCompleteInfo,
  downloadUpdate,
  getPendingUpdateInfo,
  getUpdateSavePath,
  isUpdateInstalledPendingRestart,
  savePendingUpdateInfo,
} from '@/services/updateService';
import * as wsService from '@/services/wsService';
import { flushConfig, flushSaveConfig, useConfigStore } from '@/stores/configStore';
import { useLogStore } from '@/stores/logStore';
import { useRuntimeStore } from '@/stores/runtimeStore';
import type { DownloadProgress, LogEntry, LogType } from '@/stores/types';
import { applyTheme, clearCustomAccents, registerCustomAccent, resolveThemeMode } from '@/themes';
import { defaultConfig, defaultWindowSize, isValidMxuConfig } from '@/types/config';
import { getApiBase, getWebAuthHeaders, setBackendPort } from '@/utils/backendApi';
import {
  autostartQuitController,
  formatLocalIsoTimestamp,
  type FinalizeParams,
} from '@/utils/autostartQuit';
import { loggers } from '@/utils/logger';
import { getAllLogsFromBackend, type LogEntryDto } from '@/utils/logStdout';
import {
  clearPersistedRuntimeLogs,
  loadPersistedRuntimeLogs,
  mergeRuntimeLogs,
  persistRuntimeLogs,
} from '@/utils/runtimeLogPersistence';
import { selectStartupInstance } from '@/utils/startupInstance';
import { getCurrentAppVersion, isDebugVersion, normalizeVersion } from '@/utils/version';
import {
  focusWindow,
  isTauri,
  isValidWindowSize,
  setWindowPosition,
  setWindowSize,
  showWindow,
} from '@/utils/windowUtils';

const log = loggers.app;

function finishAutostart(params: FinalizeParams) {
  return autostartQuitController.finalize(params, (request) =>
    invoke('finalize_autostart_run', { request }),
  );
}

// 路径检查和配置加载可能早于实例选择，此时只能从命令行确认是否应退出。
async function finishBootstrapFailure(message: string): Promise<boolean> {
  if (!isTauri()) return false;
  try {
    if (!autostartQuitController.isArmed()) {
      if (!(await invoke<boolean>('is_autostart'))) return false;
      if (!(await invoke<boolean>('has_quit_after_run_flag'))) return false;
      autostartQuitController.arm({
        instanceId: null,
        instanceName: await invoke<string | null>('get_start_instance'),
        startedAt: formatLocalIsoTimestamp(),
      });
    }
    return await finishAutostart({ outcome: 'failed', message });
  } catch (err) {
    log.warn('自动执行失败收口异常:', err);
    return false;
  }
}

export type LoadingState = 'loading' | 'success' | 'error';

/** 执行首次启动预设创建及 MaaNikki 历史预设升级迁移（v1..v9） */
function runPresetInitializationAndMigrations(defaultInstanceName: string): void {
  const storeState = useConfigStore.getState();
  const currentInstances = storeState.instances;
  const pi = storeState.projectInterface;
  const presets = pi?.preset;

  if (presets && presets.length > 0 && !storeState.presetInitialized) {
    const langKey = getInterfaceLangKey(storeState.language);
    let firstInstanceId: string | null = null;
    for (const preset of presets) {
      const label = storeState.resolveI18nText(preset.label, langKey) || preset.name;
      const instanceId = storeState.createInstance(label, true);
      storeState.applyPreset(instanceId, preset.name);
      if (!firstInstanceId) firstInstanceId = instanceId;
    }
    if (firstInstanceId) storeState.setActiveInstance(firstInstanceId);
    storeState.setPresetInitialized(true);
  } else if (currentInstances.length === 0) {
    storeState.createInstance(defaultInstanceName);
  }

  // Upgrade the default pages once, retaining saved task choices
  // and any additional pages the user created.
  if (
    pi?.name === 'MaaNikki' &&
    presets?.some((preset) => preset.name === 'Daily') &&
    useConfigStore.getState().nikkiPresetVersion < 1
  ) {
    const defaultIds: string[] = [];
    for (const preset of presets) {
      const state = useConfigStore.getState();
      const label =
        state.resolveI18nText(preset.label, getInterfaceLangKey(state.language)) || preset.name;
      const existing = state.instances.find(
        (instance) =>
          instance.name === label || (preset.name === 'Daily' && instance.name === '日常'),
      );
      const id = existing?.id ?? state.createInstance(label, true);
      if (!existing) state.applyPreset(id, preset.name);
      else if (existing.name !== label) state.renameInstance(id, label);
      defaultIds.push(id);
    }
    useConfigStore.setState((state) => ({
      instances: [
        ...defaultIds.flatMap((id) =>
          state.instances
            .filter((instance) => instance.id === id)
            .map((instance) => {
              if (instance.id !== defaultIds[0]) return instance;
              const tasks = [...instance.selectedTasks];
              const crystalIndex = tasks.findIndex(
                (task) => task.taskName === 'starlight_crystals',
              );
              if (crystalIndex < 0 || !tasks.some((task) => task.taskName === 'xinghai')) {
                return instance;
              }
              const [crystal] = tasks.splice(crystalIndex, 1);
              tasks.splice(
                tasks.findIndex((task) => task.taskName === 'xinghai'),
                0,
                crystal,
              );
              return { ...instance, selectedTasks: tasks };
            }),
        ),
        ...state.instances.filter((instance) => !defaultIds.includes(instance.id)),
      ],
      nikkiPresetVersion: 1,
    }));
  }

  // Add mail once to the saved daily page, preserving user task choices.
  const mailboxTask = pi?.name === 'MaaNikki' && pi.task.find((task) => task.name === 'mailbox');
  if (mailboxTask && useConfigStore.getState().nikkiPresetVersion < 2) {
    for (const instance of useConfigStore.getState().instances) {
      if (instance.name !== '全套日常' && instance.name !== '日常') continue;
      const monthlyIndex = instance.selectedTasks.findIndex(
        (task) => task.taskName === 'monthly_pass',
      );
      if (monthlyIndex < 0 || instance.selectedTasks.some((task) => task.taskName === 'mailbox')) {
        continue;
      }
      useConfigStore.getState().addTaskToInstance(instance.id, mailboxTask);
      useConfigStore
        .getState()
        .reorderTasks(instance.id, instance.selectedTasks.length, monthlyIndex + 1);
    }
    useConfigStore.setState({ nikkiPresetVersion: 2 });
  }

  // Organization now runs inside the realm task: retire default warehouse-only pages.
  if (pi?.name === 'MaaNikki' && useConfigStore.getState().nikkiPresetVersion < 6) {
    for (const instance of useConfigStore.getState().instances) {
      const state = useConfigStore.getState();
      if (
        state.instances.length > 1 &&
        ['全收集初始化', '初始化表', '祝福闪光全收集'].includes(instance.name) &&
        instance.selectedTasks.every((task) => task.taskName === '__MXU_PRETASK__start_game') &&
        !instance.schedulePolicies?.length
      ) {
        state.removeInstance(instance.id);
      }
    }
    useConfigStore.setState({ nikkiPresetVersion: 6 });
  }

  // Statistics moved into General -> Help Improve Software: keep an earlier opt-out.
  if (pi?.name === 'MaaNikki' && useConfigStore.getState().nikkiPresetVersion < 8) {
    const state = useConfigStore.getState();
    const globalSaved = state.globalOptionValues?.CollectionStats;
    const optedOut =
      (globalSaved?.type === 'switch' && !globalSaved.value) ||
      state.instances.some((instance) =>
        instance.selectedTasks.some((task) => {
          const saved = task.optionValues.CollectionStats;
          return saved?.type === 'switch' && !saved.value;
        }),
      );
    if (optedOut) state.setHelpImproveBlessingStats(false);
    useConfigStore.setState({ nikkiPresetVersion: 8 });
  }

  // Add redeem codes once to the saved daily page right after mailbox.
  const redeemTask =
    pi?.name === 'MaaNikki' && pi.task.find((task) => task.name === 'redeem_codes');
  if (redeemTask && useConfigStore.getState().nikkiPresetVersion < 9) {
    for (const instance of useConfigStore.getState().instances) {
      if (instance.name !== '全套日常' && instance.name !== '日常') continue;
      if (instance.selectedTasks.some((task) => task.taskName === 'redeem_codes')) continue;
      const anchorIndex = instance.selectedTasks.findIndex((task) => task.taskName === 'mailbox');
      const fallbackIndex = instance.selectedTasks.findIndex(
        (task) => task.taskName === 'monthly_pass',
      );
      const insertAfter = anchorIndex >= 0 ? anchorIndex : fallbackIndex;
      if (insertAfter < 0) continue;
      const tailIndex = instance.selectedTasks.length;
      useConfigStore.getState().addTaskToInstance(instance.id, redeemTask);
      useConfigStore.getState().reorderTasks(instance.id, tailIndex, insertAfter + 1);
    }
    useConfigStore.setState({ nikkiPresetVersion: 9 });
  }
}

/**
 * 应用启动引导与自动更新协调 Hook：
 * - 加载 interface.json、用户配置与运行日志/后端状态
 * - 初始化遥测、主题/窗口几何、自启动参数与预设迁移
 * - 管理后台更新检查、自动下载、自动安装与 beforeunload 刷盘
 */
export function useAppBootstrap() {
  const { t } = useTranslation();
  const [loadingState, setLoadingState] = useState<LoadingState>('loading');
  const [errorMessage, setErrorMessage] = useState<string>('');
  const [versionWarning, setVersionWarning] = useState<{ current: string; minimum: string } | null>(
    null,
  );
  const [showVCRedistModal, setShowVCRedistModal] = useState(false);
  const [showBadPathModal, setShowBadPathModal] = useState(false);
  const [badPathType, setBadPathType] = useState<BadPathType>('root');

  const downloadStatus = useRuntimeStore((s) => s.downloadStatus);
  const showInstallConfirmModal = useRuntimeStore((s) => s.showInstallConfirmModal);
  const currentPage = useRuntimeStore((s) => s.currentPage);
  const updateInfo = useRuntimeStore((s) => s.updateInfo);

  const initialized = useRef(false);
  const downloadStartedRef = useRef(false);
  const updateCheckRunningRef = useRef(false);
  const lastAutoUpdateCheckRef = useRef(Date.now());
  const pendingAutoTasksRef = useRef(false);
  const autoRunTargetInstanceIdRef = useRef<string | null>(null);
  const autoTaskLaunchPendingRef = useRef(false);

  const tryAutoInstallUpdate = useCallback(() => {
    if (autostartQuitController.isArmed()) return;
    const runtime = useRuntimeStore.getState();
    const config = useConfigStore.getState();
    if (runtime.downloadStatus !== 'completed') return;
    if (runtime.installStatus !== 'idle') return;
    if (runtime.autoInstallPending) return;
    if (autoTaskLaunchPendingRef.current) return;
    if (config.instances.some((i) => i.isRunning)) return;
    const exploration = useExplorationStore.getState();
    if (
      exploration.enabled ||
      explorationOwnsWindow() ||
      !['off', 'error'].includes(exploration.status)
    ) {
      return;
    }

    log.info('自动安装更新：条件满足，弹出安装');
    runtime.setAutoInstallPending(true);
    runtime.setShowInstallConfirmModal(true);
  }, []);

  // 监听任务结束或下载完成后自动安装更新
  useEffect(() => {
    const unsubConfig = useConfigStore.subscribe(
      (state) => state.instances.some((i) => i.isRunning),
      (nowRunning, wasRunning) => {
        if (wasRunning && !nowRunning) {
          tryAutoInstallUpdate();
        }
      },
    );
    const unsubRuntime = useRuntimeStore.subscribe(
      (state) => state.downloadStatus,
      (status, prevStatus) => {
        if (prevStatus !== 'completed' && status === 'completed') {
          tryAutoInstallUpdate();
        }
      },
    );
    const unsubExploration = useExplorationStore.subscribe((state, prev) => {
      if (
        state.status !== prev.status &&
        !state.enabled &&
        ['off', 'error'].includes(state.status)
      ) {
        tryAutoInstallUpdate();
      }
    });

    return () => {
      unsubConfig();
      unsubRuntime();
      unsubExploration();
    };
  }, [tryAutoInstallUpdate]);

  const startAutoDownload = useCallback(
    async (updateResult: NonNullable<Awaited<ReturnType<typeof checkAndPrepareDownload>>>) => {
      if (!updateResult.downloadUrl || downloadStartedRef.current) return;
      const runtime = useRuntimeStore.getState();

      downloadStartedRef.current = true;
      runtime.setDownloadStatus('downloading');
      runtime.setDownloadProgress({
        downloadedSize: 0,
        totalSize: updateResult.fileSize || 0,
        speed: 0,
        progress: 0,
      });

      try {
        const savePath = await getUpdateSavePath(updateResult.filename);
        runtime.setDownloadSavePath(savePath);

        const configState = useConfigStore.getState();
        const proxyForDownload = proxySettingsForUpdateDownload(
          updateResult.downloadSource,
          configState.proxySettings,
          configState.mirrorChyanSettings.cdk,
        );

        const result = await downloadUpdate({
          url: updateResult.downloadUrl,
          savePath,
          totalSize: updateResult.fileSize,
          sha256: updateResult.sha256,
          proxySettings: proxyForDownload,
          onProgress: (progress: DownloadProgress) => {
            useRuntimeStore.getState().setDownloadProgress(progress);
          },
        });

        if (result.success) {
          const rt = useRuntimeStore.getState();
          rt.setDownloadSavePath(result.actualSavePath);
          rt.setDownloadStatus('completed');
          log.info('更新下载完成');

          savePendingUpdateInfo({
            versionName: updateResult.versionName,
            releaseNote: updateResult.releaseNote,
            channel: updateResult.channel,
            downloadSavePath: result.actualSavePath,
            fileSize: updateResult.fileSize,
            updateType: updateResult.updateType,
            downloadSource: updateResult.downloadSource,
            fullPackage: updateResult.fullPackage,
            timestamp: Date.now(),
          });

          tryAutoInstallUpdate();
        } else {
          useRuntimeStore.getState().setDownloadStatus('failed');
          downloadStartedRef.current = false;
          log.warn('更新下载失败');
        }
      } catch (error) {
        log.error('更新下载出错:', error);
        useRuntimeStore.getState().setDownloadStatus('failed');
        downloadStartedRef.current = false;
      }
    },
    [tryAutoInstallUpdate],
  );

  const checkAutomaticUpdate = useCallback(
    async (background = false) => {
      const config = useConfigStore.getState();
      const runtime = useRuntimeStore.getState();
      const project = config.projectInterface;
      if (!project?.version || !(project.mirrorchyan_rid || project.github)) return;
      if (import.meta.env.DEV || isDebugVersion(project.version)) return;
      if (updateCheckRunningRef.current || downloadStartedRef.current) return;
      if (['downloading', 'completed'].includes(runtime.downloadStatus)) return;
      if (runtime.installStatus !== 'idle' || runtime.autoInstallPending) return;

      updateCheckRunningRef.current = true;
      lastAutoUpdateCheckRef.current = Date.now();
      try {
        const result = await checkAndPrepareDownload({
          resourceId: project.mirrorchyan_rid || '',
          currentVersion: project.version,
          cdk: config.mirrorChyanSettings.cdk || undefined,
          channel: config.mirrorChyanSettings.channel,
          userAgent: 'MaaNikki',
          githubUrl: project.github,
          githubPat: config.mirrorChyanSettings.githubPat || undefined,
          proxyUrl: config.proxySettings?.url,
          projectName: project.name,
        });
        const current = useRuntimeStore.getState();
        if (
          downloadStartedRef.current ||
          ['downloading', 'completed'].includes(current.downloadStatus) ||
          current.installStatus !== 'idle' ||
          current.autoInstallPending
        ) {
          return;
        }
        if (!result) return;
        current.setUpdateInfo(result);
        if (result.hasUpdate) {
          log.info(`发现新版本: ${result.versionName}`);
          if (!background) current.setShowUpdateDialog(true);
          if (result.downloadUrl) void startAutoDownload(result);
        } else if (result.errorCode) {
          log.warn(`更新检查返回错误: code=${result.errorCode}`);
          if (!background) current.setShowUpdateDialog(true);
        }
      } catch (error) {
        log.warn('自动检查更新失败:', error);
      } finally {
        updateCheckRunningRef.current = false;
      }
    },
    [startAutoDownload],
  );

  // 定期自动检查更新（每 6 小时）
  useEffect(() => {
    if (loadingState !== 'success') return;
    const interval = 6 * 60 * 60 * 1000;
    const checkIfDue = () => {
      const elapsed = Date.now() - lastAutoUpdateCheckRef.current;
      if (elapsed < 0) lastAutoUpdateCheckRef.current = Date.now();
      else if (elapsed >= interval) void checkAutomaticUpdate(true);
    };
    const timer = window.setInterval(checkIfDue, 60 * 1000);
    window.addEventListener('focus', checkIfDue);
    window.addEventListener('online', checkIfDue);
    document.addEventListener('visibilitychange', checkIfDue);
    checkIfDue();
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('focus', checkIfDue);
      window.removeEventListener('online', checkIfDue);
      document.removeEventListener('visibilitychange', checkIfDue);
    };
  }, [loadingState, checkAutomaticUpdate]);

  const checkVCRedistMissing = useCallback(async () => {
    if (!isTauri()) return;
    try {
      const missing = await invoke<boolean>('check_vcredist_missing');
      if (missing) {
        log.warn('检测到 VC++ 运行库缺失');
        setShowVCRedistModal(true);
      }
    } catch (err) {
      log.warn('检查 VC++ 运行库缺失失败:', err);
    }
  }, []);

  const loadInterface = useCallback(async () => {
    const configStore = useConfigStore.getState();
    const runtimeStore = useRuntimeStore.getState();

    configStore.setConfigPersistenceReady(false);
    setLoadingState('loading');
    setErrorMessage('');

    try {
      log.info('加载 interface.json...');
      const result = await autoLoadInterface();
      configStore.setProjectInterface(result.interface);
      clearIconDataUrlCache();
      configStore.setBasePath(result.basePath);
      configStore.setDataPath(result.dataPath);
      if (result.backendOS) runtimeStore.setBackendOS(result.backendOS, result.backendArch ?? '');

      for (const [lang, trans] of Object.entries(result.translations)) {
        configStore.setInterfaceTranslations(lang, trans);
      }

      const projectName = result.interface.name;
      let config = await loadConfig(result.dataPath, projectName);
      if (!isValidMxuConfig(config)) {
        log.error('配置结构异常，回退到默认配置');
        config = defaultConfig;
      }

      const tsRecovery = consumeConfigRecoveryNotice();
      let backendRecovery: ConfigRecoveryNotice | null = null;
      if (isTauri()) {
        try {
          backendRecovery = await invoke<ConfigRecoveryNotice | null>(
            'take_config_recovery_notice',
          );
        } catch (err) {
          log.debug('获取后端配置自愈通知失败:', err);
        }
      }
      const recovery = tsRecovery ?? backendRecovery;
      if (recovery?.kind === 'restored') {
        toast.warning(t('config.recoveredFromBackup', { time: recovery.backupTime ?? '' }));
      } else if (recovery?.kind === 'reset') {
        toast.error(t('config.recoveryFailed'));
      }

      if (config.instances.length === 0) {
        const storageConfig = loadConfigFromStorage(projectName);
        if (storageConfig && storageConfig.instances.length > 0) {
          config = storageConfig;
        }
      }

      if (config.instances.length > 0) {
        configStore.importConfig(config);
      }
      initializeExploration(config.settings.explorationEnabled ?? false);

      const sentryCfg = result.interface.telemetry?.sentry;
      if (sentryCfg?.dsn && !isTelemetryBlockedByBuild(result.interface)) {
        const mxuVersion = getCurrentAppVersion() !== 'unknown' ? getCurrentAppVersion() : '0.0.0';
        const appName = result.interface.name;
        const appVersion = result.interface.version ?? '0.0.0';
        const channel = config.settings.mirrorChyan?.channel ?? 'production';
        void initTelemetry({
          dsn: sentryCfg.dsn,
          enabled: config.settings.helpImproveSoftware ?? true,
          routeTelemetryEnabled: config.settings.helpImproveRouteTelemetry ?? true,
          release: `MXU@${mxuVersion}+${appName}@${appVersion}`,
          environment: sentryCfg.environment ?? channel,
          tracing: sentryCfg.tracing ?? true,
          tracesSampleRate: sentryCfg.traces_sample_rate ?? 1.0,
          nodeTraceSampleRate: sentryCfg.node_trace_sample_rate ?? 1.0,
          failureAttachmentsSampleRate: sentryCfg.failure_attachments_sample_rate ?? 1.0,
          failureUploadEndpoint: sentryCfg.failure_upload_endpoint ?? '',
          appName,
          appVersion,
          mxuVersion,
        });
      }

      if (config.settings.windowSize) {
        const { width, height } = config.settings.windowSize;
        if (isValidWindowSize(width, height)) {
          await setWindowSize(width, height);
        } else {
          log.warn('保存的窗口大小无效，已回退默认值:', { width, height });
          configStore.setWindowSize(defaultWindowSize);
          await setWindowSize(defaultWindowSize.width, defaultWindowSize.height);
        }
      }
      if (config.settings.windowPosition && isTauri()) {
        const { x, y } = config.settings.windowPosition;
        try {
          const { getCurrentWindow, availableMonitors } = await import('@tauri-apps/api/window');
          const monitors = await availableMonitors();
          const isOnScreen = monitors.some((m) => {
            const mx = m.position.x;
            const my = m.position.y;
            const mw = m.size.width;
            const mh = m.size.height;
            return x >= mx - 100 && x < mx + mw && y >= my - 50 && y < my + mh;
          });
          if (isOnScreen) {
            await setWindowPosition(x, y);
          } else {
            await getCurrentWindow().center();
            configStore.setWindowPosition(undefined);
          }
        } catch (err) {
          log.warn('检查窗口位置失败，居中显示:', err);
          try {
            const { getCurrentWindow } = await import('@tauri-apps/api/window');
            await getCurrentWindow().center();
          } catch {
            // 浏览器环境忽略
          }
        }
      }

      let isAutoStart = false;
      if (isTauri()) {
        try {
          isAutoStart = await invoke<boolean>('is_autostart');
          if (isAutoStart) {
            useRuntimeStore.getState().setIsAutoStartMode(true);
          }
        } catch (err) {
          log.warn('检查开机自启动状态失败:', err);
        }
      }

      if (!isAutoStart) {
        showWindow();
      } else if (isTauri()) {
        try {
          const { getCurrentWindow } = await import('@tauri-apps/api/window');
          await getCurrentWindow().hide();
          log.info('自启动模式：启动时保持主窗口隐藏');
        } catch (err) {
          log.warn('自启动时隐藏主窗口失败:', err);
        }
      }

      try {
        const backendStates = await maaService.getAllStates();
        if (backendStates) {
          useRuntimeStore.getState().restoreBackendStates(backendStates);
          log.info('已恢复后端状态:', Object.keys(backendStates.instances).length, '个实例');
        }
      } catch (err) {
        log.warn('恢复后端状态失败:', err);
      }

      try {
        const backendLogs: Record<string, LogEntryDto[]> = await getAllLogsFromBackend().catch(
          (error) => {
            log.warn('读取运行日志缓冲区失败:', error);
            return {};
          },
        );
        const cfgState = useConfigStore.getState();
        const logState = useLogStore.getState();
        const restoredBackendLogs: Record<string, LogEntry[]> = {};
        for (const [instanceId, entries] of Object.entries(backendLogs || {})) {
          restoredBackendLogs[instanceId] = entries.map((e) => ({
            id: e.id,
            timestamp: new Date(e.timestamp),
            type: e.type as LogType,
            message: e.message,
            html: e.html,
          }));
        }

        if (cfgState.autoClearLogsOnLaunch) {
          for (const instanceId of new Set([
            ...Object.keys(backendLogs || {}),
            ...Object.keys(logState.instanceLogs),
          ])) {
            logState.clearLogs(instanceId);
          }
          clearPersistedRuntimeLogs();
          log.info('已清空前端日志展示');
        } else {
          const restoredPersistentLogs = loadPersistedRuntimeLogs(cfgState.maxLogsPerInstance);
          const mergedLogs = mergeRuntimeLogs(
            cfgState.maxLogsPerInstance,
            logState.instanceLogs,
            restoredBackendLogs,
            restoredPersistentLogs,
          );
          if (Object.keys(mergedLogs).length > 0) {
            useLogStore.setState({ instanceLogs: mergedLogs });
            persistRuntimeLogs(mergedLogs, cfgState.maxLogsPerInstance);
            log.info('Restored runtime logs', Object.keys(mergedLogs).length, 'instances');
          }
        }
      } catch (err) {
        log.warn('恢复运行日志失败:', err);
      }

      try {
        await maaService.init();
        const versionCheck = await maaService.checkVersion();
        if (!versionCheck.is_compatible) {
          log.warn(
            'MaaFramework 版本过低:',
            versionCheck.current,
            '< 最低要求:',
            versionCheck.minimum,
          );
          setVersionWarning({
            current: versionCheck.current,
            minimum: versionCheck.minimum,
          });
        }
      } catch (err) {
        log.warn('版本检查失败:', err);
        if (isTauri()) {
          try {
            const failure = await invoke<{ message: string; recovery: string } | null>(
              'get_maa_library_failure',
            );
            if (failure && failure.recovery !== 'install_vcredist') {
              toast.error(failure.message, {
                id: 'maafw-load-failure',
                duration: Infinity,
                action:
                  failure.recovery === 'download_full_package'
                    ? {
                        label: t('framework.downloadFullPackage', '下载完整包'),
                        onClick: () => {
                          void import('@tauri-apps/plugin-opener')
                            .then(({ openUrl }) =>
                              openUrl(
                                'https://github.com/architect9331/MaaNikki/releases/latest',
                              ),
                            )
                            .catch((error) => log.warn('打开下载页面失败:', error));
                        },
                      }
                    : {
                        label: t('common.retry', '重试'),
                        onClick: () => {
                          void maaService
                            .init()
                            .then(() => toast.success(t('framework.loaded', '框架加载成功')))
                            .catch((error) => toast.error(String(error)));
                        },
                      },
              });
            }
          } catch (error) {
            log.warn('读取框架加载诊断失败:', error);
          }
        }
      }

      log.info('加载完成, 项目:', result.interface.name);
      setLoadingState('success');
      useConfigStore.getState().setConfigPersistenceReady(true);

      if (!isTauri() && result.webServerPort) {
        setBackendPort(result.webServerPort);
        wsService.setServerPort(result.webServerPort);
        wsService.connect();
      } else if (!isTauri()) {
        wsService.connect();
      }

      void checkVCRedistMissing();

      setTimeout(() => {
        runPresetInitializationAndMigrations(t('instance.defaultName'));
      }, 0);

      let autoStartTasksPending = false;
      let isAutoRunOnLaunchMode = false;
      if (isTauri()) {
        try {
          if (isAutoStart) {
            useRuntimeStore.getState().setIsAutoStartMode(true);
          }

          let cliInstanceName: string | null = null;
          if (isAutoStart) {
            cliInstanceName = await invoke<string | null>('get_start_instance');
          }

          const { autoStartInstanceId, autoRunOnLaunch, instances } = useConfigStore.getState();
          const startupSelection = selectStartupInstance(
            instances,
            cliInstanceName,
            autoStartInstanceId,
          );
          const shouldAutoRun = isAutoStart || autoRunOnLaunch;
          const shouldQuit = shouldAutoRun && (await invoke<boolean>('has_quit_after_run_flag'));
          const targetInstance =
            startupSelection.kind === 'cli' || startupSelection.kind === 'config'
              ? instances.find((i) => i.id === startupSelection.instanceId)
              : undefined;
          if (shouldQuit) {
            autostartQuitController.arm({
              instanceId: targetInstance?.id ?? null,
              instanceName: targetInstance?.name ?? cliInstanceName,
              startedAt: formatLocalIsoTimestamp(),
            });
          }
          if (startupSelection.kind === 'invalid') {
            const reason =
              startupSelection.reason === 'ambiguous'
                ? `存在多个名为「${startupSelection.name}」的实例，无法确定目标`
                : `未找到名为「${startupSelection.name}」的实例`;
            const message = `命令行 --instance 参数：${reason}，跳过自动执行（不回退到默认实例）`;
            log.error(message);
            if (shouldQuit) {
              await finishAutostart({ outcome: 'failed', message });
              return;
            }
            void showWindow();
            void focusWindow();
            toast.error(message);
          } else if (shouldAutoRun && targetInstance) {
            const source = isAutoStart ? '开机自启动' : '手动启动';
            log.info(`${source}：激活配置并启动任务:`, targetInstance.name);
            if (!isAutoStart) isAutoRunOnLaunchMode = true;
            useConfigStore.getState().setActiveInstance(targetInstance.id);
            autoStartTasksPending = true;
            autoRunTargetInstanceIdRef.current = targetInstance.id;
          } else if (shouldAutoRun && (shouldQuit || startupSelection.kind !== 'none')) {
            const message = startupSelection.kind === 'none'
              ? '未指定 --instance 且未配置默认自动执行实例'
              : '自动执行：目标实例不存在，跳过自动执行';
            log.warn(message);
            if (shouldQuit) {
              await finishAutostart({ outcome: 'failed', message });
              return;
            }
          }
        } catch (err) {
          log.warn('检查开机自启动状态失败:', err);
        }
      }

      const dispatchPendingAutoStartTasks = () => {
        if (!autoStartTasksPending) return;
        autoStartTasksPending = false;
        autoTaskLaunchPendingRef.current = true;
        setTimeout(() => {
          document.dispatchEvent(
            new CustomEvent('mxu-start-tasks', {
              detail: {
                source: 'autostart',
                instanceId: autoRunTargetInstanceIdRef.current ?? undefined,
                onSettled: (started: boolean) => {
                  autoTaskLaunchPendingRef.current = false;
                  if (!started && autostartQuitController.isArmed() &&
                      !autostartQuitController.hasRunObserved()) {
                    const id = autostartQuitController.getTargetInstanceId();
                    if (id && autostartQuitController.isStopRequested(id)) {
                      void finishAutostart({ outcome: 'cancelled', message: '任务已在启动阶段被主动停止' });
                    } else if (isUpdateInstalledPendingRestart()) {
                      void finishAutostart({ outcome: 'restart_required', message: '软件更新已安装完成，需重启客户端后再运行任务' });
                    } else {
                      void finishAutostart({ outcome: 'failed', message: '自动执行启动失败或前置任务失败' });
                    }
                    return;
                  }
                  tryAutoInstallUpdate();
                },
              },
            }),
          );
        }, 500);
      };

      const isAutoStartModeNow = useRuntimeStore.getState().isAutoStartMode;
      const updateCompleteInfo = consumeUpdateCompleteInfo();
      if (updateCompleteInfo) {
        const currentVersionNow = result.interface.version || '';

        const showUpdateCompletedUI = () => {
          focusWindow();
          const rt = useRuntimeStore.getState();
          rt.setJustUpdatedInfo({
            previousVersion: updateCompleteInfo.previousVersion,
            newVersion: updateCompleteInfo.newVersion,
            releaseNote: updateCompleteInfo.releaseNote,
            channel: updateCompleteInfo.channel,
          });
          rt.setShowInstallConfirmModal(true);
        };

        if (updateCompleteInfo.requireVersionCheck) {
          log.info(
            `检测到待验证版本更新: 目标=${updateCompleteInfo.newVersion}, 当前=${currentVersionNow}`,
          );
          if (
            normalizeVersion(currentVersionNow).toLowerCase() ===
            normalizeVersion(updateCompleteInfo.newVersion).toLowerCase()
          ) {
            log.info('版本已更新到目标版本');
            if (isAutoStartModeNow) {
              log.info('自启动模式，跳过更新完成弹窗');
            } else {
              showUpdateCompletedUI();
              if (isAutoRunOnLaunchMode) dispatchPendingAutoStartTasks();
              return;
            }
          } else {
            log.info('版本未更新，继续正常流程');
          }
        } else {
          log.info('检测到刚更新完成:', updateCompleteInfo.newVersion);
          clearPendingUpdateInfo();
          if (isAutoStartModeNow) {
            log.info('自启动模式，跳过更新完成弹窗');
          } else {
            showUpdateCompletedUI();
            if (isAutoRunOnLaunchMode) dispatchPendingAutoStartTasks();
            return;
          }
        }
      }

      if (!isDebugVersion(result.interface.version)) {
        const pendingUpdate = await getPendingUpdateInfo(result.interface.version);
        if (pendingUpdate) {
          log.info('检测到待安装更新:', pendingUpdate.versionName);
          if (autoStartTasksPending && autostartQuitController.isArmed()) {
            await finishAutostart({
              outcome: 'restart_required',
              message: `检测到待安装更新 ${pendingUpdate.versionName}，需重启客户端后继续`,
            });
            return;
          }
          const rt = useRuntimeStore.getState();
          rt.setUpdateInfo({
            hasUpdate: true,
            versionName: pendingUpdate.versionName,
            releaseNote: pendingUpdate.releaseNote,
            channel: pendingUpdate.channel,
            fileSize: pendingUpdate.fileSize,
            updateType: pendingUpdate.updateType,
            downloadSource: pendingUpdate.downloadSource,
            fullPackage: pendingUpdate.fullPackage,
          });
          rt.setDownloadSavePath(pendingUpdate.downloadSavePath);
          rt.setInstallStatus('installing');
          rt.setDownloadStatus('completed');
          rt.setShowInstallConfirmModal(true);
          if (autoStartTasksPending) {
            autoStartTasksPending = false;
            pendingAutoTasksRef.current = true;
          }
          return;
        }
      }

      await checkAutomaticUpdate();
      dispatchPendingAutoStartTasks();
    } catch (err) {
      log.error('加载 interface.json 失败:', err);
      const message = err instanceof Error ? err.message : '加载失败';
      setErrorMessage(message);
      setLoadingState('error');
      useConfigStore.getState().setConfigPersistenceReady(false);
      if (await finishBootstrapFailure(message)) return;
      showWindow();
    }
  }, [checkAutomaticUpdate, checkVCRedistMissing, t, tryAutoInstallUpdate]);

  // 首次初始化入口
  useEffect(() => {
    if (initialized.current) return;
    initialized.current = true;

    if (!isTauri()) {
      const localAppearance = loadWebUIAppearance();
      if (localAppearance) {
        clearCustomAccents();
        localAppearance.customAccents?.forEach((a) => registerCustomAccent(a));
        useConfigStore.setState({
          theme: localAppearance.theme,
          accentColor: localAppearance.accentColor,
          language: localAppearance.language,
          backgroundImage: localAppearance.backgroundImage,
          backgroundOpacity: localAppearance.backgroundOpacity,
          customAccents: localAppearance.customAccents || [],
        });
      }
      const localLayout = loadWebUILayout();
      if (localLayout) {
        useConfigStore.setState({
          sidePanelExpanded: localLayout.sidePanelExpanded,
          rightPanelWidth: localLayout.rightPanelWidth,
          rightPanelCollapsed: localLayout.rightPanelCollapsed,
          addTaskPanelHeight: localLayout.addTaskPanelHeight,
          connectionPanelExpanded: localLayout.connectionPanelExpanded,
          showOptionPreview: localLayout.showOptionPreview,
          ...(localLayout.windowSize && { windowSize: localLayout.windowSize }),
          ...(localLayout.windowPosition && { windowPosition: localLayout.windowPosition }),
        });
      }
    }
    const { theme: initialTheme, accentColor: initialAccent } = useConfigStore.getState();
    applyTheme(resolveThemeMode(initialTheme), initialAccent);

    const initApp = async () => {
      if (isTauri()) {
        try {
          const pathIssue = await invoke<string | null>('check_exe_path');
          if (pathIssue) {
            log.warn('检测到程序路径问题:', pathIssue);
            if (await finishBootstrapFailure(`检测到程序路径问题: ${pathIssue}`)) return;
            setBadPathType(pathIssue as BadPathType);
            setShowBadPathModal(true);
            showWindow();
            return;
          }
        } catch (err) {
          log.warn('检查程序路径失败:', err);
        }
      }
      await loadInterface();
    };

    void initApp();
  }, [loadInterface]);

  // beforeunload 刷盘
  useEffect(() => {
    const handleBeforeUnload = () => {
      if (isTauri()) {
        // Tauri 环境：取消防抖、立即同步触发保存
        flushSaveConfig();
      } else {
        // 浏览器环境：使用携带鉴权头的 keepalive fetch（替代无法附加 Authorization 头的 sendBeacon）
        const config = flushConfig();
        if (!config) return;
        const payload = JSON.stringify(config);
        const url = `${getApiBase()}/config`;
        markSelfSave();
        void fetch(url, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json', ...getWebAuthHeaders() },
          body: payload,
          keepalive: true,
        }).catch(() => {
          // 页面即将关闭，此处无法可靠恢复，静默忽略即可
        });
      }
    };
    window.addEventListener('beforeunload', handleBeforeUnload);
    return () => window.removeEventListener('beforeunload', handleBeforeUnload);
  }, []);

  // 回到主界面时根据更新状态弹出相应提示
  useEffect(() => {
    if (autostartQuitController.isArmed()) return;
    if (currentPage === 'main') {
      const rt = useRuntimeStore.getState();
      if (downloadStatus === 'completed') {
        rt.setShowInstallConfirmModal(true);
      } else if (
        updateInfo?.hasUpdate ||
        updateInfo?.errorCode ||
        downloadStatus === 'downloading'
      ) {
        rt.setShowUpdateDialog(true);
      }
    }
  }, [currentPage, updateInfo?.hasUpdate, updateInfo?.errorCode, downloadStatus]);

  useEffect(() => {
    if (autostartQuitController.isArmed()) return;
    if (downloadStatus === 'completed') {
      useRuntimeStore.getState().setShowInstallConfirmModal(true);
    }
  }, [downloadStatus]);

  useEffect(() => {
    if (
      pendingAutoTasksRef.current &&
      (downloadStatus === 'failed' || downloadStatus === 'idle')
    ) {
      pendingAutoTasksRef.current = false;
      log.info('下载失败或取消，分发挂起的自动任务');
      setTimeout(() => {
        document.dispatchEvent(
          new CustomEvent('mxu-start-tasks', {
            detail: {
              source: 'autostart',
              instanceId: autoRunTargetInstanceIdRef.current ?? undefined,
            },
          }),
        );
      }, 500);
    }
  }, [downloadStatus]);

  useEffect(() => {
    if (pendingAutoTasksRef.current && !showInstallConfirmModal) {
      pendingAutoTasksRef.current = false;
      log.info('弹窗关闭，分发挂起的自动任务');
      setTimeout(() => {
        document.dispatchEvent(
          new CustomEvent('mxu-start-tasks', {
            detail: {
              source: 'autostart',
              instanceId: autoRunTargetInstanceIdRef.current ?? undefined,
            },
          }),
        );
      }, 500);
    }
  }, [showInstallConfirmModal]);

  return {
    loadingState,
    errorMessage,
    versionWarning,
    setVersionWarning,
    showVCRedistModal,
    setShowVCRedistModal,
    showBadPathModal,
    badPathType,
    reloadInterface: loadInterface,
  };
}
