import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { ChevronLeft, ScrollText } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Toaster } from 'sonner';
import { useShallow } from 'zustand/react/shallow';
import {
  AddTaskPanel,
  ConnectionPanel,
  LogsPanel,
  TabBar,
  TaskList,
  TitleBar,
  Toolbar,
} from '@/components';
import { AccountStatusActions } from '@/components/AccountStatusActions';
import { BackgroundOverlay } from '@/components/BackgroundOverlay';
import { CollectionHubPage } from '@/components/CollectionHubPage';
import { ExplorationPage } from '@/components/ExplorationPage';
import { GiantMeteorStage } from '@/components/GiantMeteorEasterEgg';
import { MaterialMapPage } from '@/components/materials/MaterialMapPage';
import { OutfitCollectionPage } from '@/components/OutfitCollectionPage';
import { PearpalAccountModal } from '@/components/PearpalAccount';
import { ResonancePage } from '@/components/ResonancePage';
import { RouteEditorPage } from '@/components/routes/RouteEditorPage';
import { TaskStatsPage } from '@/components/TaskStatsPage';
import { WardrobePage } from '@/components/WardrobePage';
import { useAppBootstrap } from '@/hooks/useAppBootstrap';
import { useAppGlobalEffects } from '@/hooks/useAppGlobalEffects';
import { useIsMobile } from '@/hooks/useIsMobile';
import { useTaskRunnerRoot } from '@/hooks/useTaskRunner';
import { getInterfaceLangKey } from '@/i18n';
import { resolveI18nText } from '@/services';
import { useConfigStore } from '@/stores/configStore';
import { useRuntimeStore } from '@/stores/runtimeStore';
import { resolveThemeMode } from '@/themes';
import { MIN_LEFT_PANEL_WIDTH } from '@/utils/windowUtils';
import { LoadingScreen } from './components/app';
import { ConnectionLostOverlay } from './components/app/ConnectionLostOverlay';
import { WebUIBetaBanner } from './components/app/WebUIBetaBanner';

/** Keep in step with SETUP_VERSION in FirstRunSetup, which stays lazily loaded. */
const SETUP_VERSION = 1;
const PAGE_TRANSITION_DURATION = 120;

const LazySettingsPage = lazy(async () => {
  const module = await import('@/components/SettingsPage');
  return { default: module.SettingsPage };
});

const LazyAutoWelcomeDialog = lazy(async () => {
  const module = await import('@/components/WelcomeDialog');
  return { default: module.AutoWelcomeDialog };
});

const LazyInstallConfirmModal = lazy(async () => {
  const module = await import('@/components/InstallConfirmModal');
  return { default: module.InstallConfirmModal };
});

const LazyVCRedistModal = lazy(async () => {
  const module = await import('@/components/VCRedistModal');
  return { default: module.VCRedistModal };
});

const LazyFirstRunSetup = lazy(async () => {
  const module = await import('@/components/FirstRunSetup');
  return { default: module.FirstRunSetup };
});

const LazyOnboardingOverlay = lazy(async () => {
  const module = await import('@/components/OnboardingOverlay');
  return { default: module.OnboardingOverlay };
});

const LazyBadPathModal = lazy(async () => {
  const module = await import('@/components/BadPathModal');
  return { default: module.BadPathModal };
});

const LazyVersionWarningModal = lazy(async () => {
  const module = await import('./components/app/VersionWarningModal');
  return { default: module.VersionWarningModal };
});

function App() {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const [isSettingsExiting, setIsSettingsExiting] = useState(false);

  // 在应用根部挂载一次任务运行器（托盘/定时/快捷键/任务卡片运行），彻底取代各页隐藏 Toolbar
  useTaskRunnerRoot();

  const {
    loadingState,
    errorMessage,
    versionWarning,
    setVersionWarning,
    showVCRedistModal,
    setShowVCRedistModal,
    showBadPathModal,
    badPathType,
    reloadInterface,
  } = useAppBootstrap();

  const { backgroundImageDataUrl } = useAppGlobalEffects(loadingState);

  const {
    theme,
    projectInterface,
    interfaceTranslations,
    language,
    sidePanelExpanded,
    rightPanelWidth,
    rightPanelCollapsed,
    onboardingCompleted,
    setupVersion,
    backgroundOpacity,
  } = useConfigStore(
    useShallow((state) => ({
      theme: state.theme,
      projectInterface: state.projectInterface,
      interfaceTranslations: state.interfaceTranslations,
      language: state.language,
      sidePanelExpanded: state.sidePanelExpanded,
      rightPanelWidth: state.rightPanelWidth,
      rightPanelCollapsed: state.rightPanelCollapsed,
      onboardingCompleted: state.onboardingCompleted,
      setupVersion: state.setupVersion,
      backgroundOpacity: state.backgroundOpacity,
    })),
  );

  const {
    currentPage,
    setCurrentPage,
    showInstallConfirmModal,
    showAddTaskPanel,
    setShowAddTaskPanel,
  } = useRuntimeStore(
    useShallow((state) => ({
      currentPage: state.currentPage,
      setCurrentPage: state.setCurrentPage,
      showInstallConfirmModal: state.showInstallConfirmModal,
      showAddTaskPanel: state.showAddTaskPanel,
      setShowAddTaskPanel: state.setShowAddTaskPanel,
    })),
  );

  const closeSettingsWithAnimation = useCallback(() => {
    setIsSettingsExiting(true);
    setTimeout(() => {
      setCurrentPage('main');
      setIsSettingsExiting(false);
    }, PAGE_TRANSITION_DURATION);
  }, [setCurrentPage]);

  const isResizingRef = useRef(false);

  useEffect(() => {
    const handleMouseMove = (e: MouseEvent) => {
      if (!isResizingRef.current) return;
      const newWidth = document.body.clientWidth - e.clientX;
      const store = useConfigStore.getState();

      if (newWidth < 160) {
        store.setRightPanelCollapsed(true);
      } else {
        const maxWidth = Math.min(800, document.body.clientWidth - MIN_LEFT_PANEL_WIDTH - 4);
        store.setRightPanelCollapsed(false);
        store.setRightPanelWidth(Math.max(320, Math.min(maxWidth, newWidth)));
      }
    };

    const handleMouseUp = () => {
      if (isResizingRef.current) {
        isResizingRef.current = false;
        document.body.style.cursor = '';
        document.body.style.userSelect = '';
      }
    };

    document.addEventListener('mousemove', handleMouseMove);
    document.addEventListener('mouseup', handleMouseUp);
    return () => {
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
    };
  }, []);

  const handleResizeStart = useCallback((e: React.MouseEvent) => {
    e.preventDefault();
    isResizingRef.current = true;
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
  }, []);

  useEffect(() => {
    const onExternalResizeStart = () => {
      isResizingRef.current = true;
      document.body.style.cursor = 'col-resize';
      document.body.style.userSelect = 'none';
    };
    document.addEventListener('mxu-resize-start', onExternalResizeStart as EventListener);
    return () =>
      document.removeEventListener('mxu-resize-start', onExternalResizeStart as EventListener);
  }, []);

  const toaster = (
    <>
      <Toaster
        theme={resolveThemeMode(theme)}
        position="bottom-center"
        toastOptions={{
          className: '!bg-bg-secondary !text-text-primary !border-border',
        }}
      />
      <PearpalAccountModal />
      <GiantMeteorStage />
    </>
  );

  const returnToMain = useCallback(() => {
    useRuntimeStore.getState().setCurrentPage('main');
  }, []);

  // 全屏子页面统一外壳（任务运行器已挂载在根部，无需隐藏 Toolbar）
  const subPageElement = (() => {
    switch (currentPage) {
      case 'wardrobe':
        return <WardrobePage onClose={returnToMain} />;
      case 'outfits':
        return <OutfitCollectionPage onClose={returnToMain} />;
      case 'routes':
        return <RouteEditorPage onClose={returnToMain} />;
      case 'materials':
        return <MaterialMapPage onClose={returnToMain} />;
      case 'resonance':
        return <ResonancePage onClose={returnToMain} />;
      case 'exploration':
        return <ExplorationPage onClose={returnToMain} />;
      case 'blessing':
        return <CollectionHubPage onClose={returnToMain} />;
      case 'statistics':
        return <TaskStatsPage onClose={returnToMain} />;
      default:
        return null;
    }
  })();

  if (subPageElement) {
    return (
      <div className="h-full flex flex-col bg-bg-primary relative">
        <TitleBar />
        <WebUIBetaBanner />
        <ConnectionLostOverlay />
        {subPageElement}
        {toaster}
      </div>
    );
  }

  // 设置页面
  if (currentPage === 'settings') {
    return (
      <div
        className={`h-full flex flex-col bg-bg-primary relative ${backgroundImageDataUrl ? 'has-background-image' : ''}`}
      >
        <BackgroundOverlay imageDataUrl={backgroundImageDataUrl} opacity={backgroundOpacity} />
        <div className="relative z-10 h-full flex flex-col">
          <ConnectionLostOverlay />
          <TitleBar />
          <WebUIBetaBanner />
          {showInstallConfirmModal && (
            <Suspense fallback={null}>
              <LazyInstallConfirmModal />
            </Suspense>
          )}
          <div
            key="settings-page"
            className={`flex-1 min-h-0 flex flex-col ${isSettingsExiting ? 'page-slide-right-exit' : 'page-slide-right-enter'}`}
          >
            <Suspense fallback={null}>
              <LazySettingsPage onClose={closeSettingsWithAnimation} />
            </Suspense>
          </div>
        </div>
        {toaster}
      </div>
    );
  }

  const getDisplayTitle = () => {
    if (!projectInterface) return { title: 'MXU', subtitle: 'MaaFramework 下一代通用 GUI' };
    const langKey = getInterfaceLangKey(language);
    const translations = interfaceTranslations[langKey];
    const title = projectInterface.title
      ? resolveI18nText(projectInterface.title, translations)
      : projectInterface.version
        ? `${projectInterface.name} ${projectInterface.version}`
        : projectInterface.name;
    const subtitle = projectInterface.description
      ? resolveI18nText(projectInterface.description, translations)
      : 'MaaFramework 下一代通用 GUI';
    return { title, subtitle };
  };

  if (loadingState !== 'success' || !projectInterface) {
    const { title: displayTitle, subtitle: displaySubtitle } = getDisplayTitle();
    return (
      <LoadingScreen
        loadingState={loadingState}
        errorMessage={errorMessage}
        showBadPathModal={showBadPathModal}
        badPathType={badPathType}
        displayTitle={displayTitle}
        displaySubtitle={displaySubtitle}
        onRetry={reloadInterface}
      />
    );
  }

  return (
    <div
      className={`h-full flex flex-col bg-bg-primary relative ${backgroundImageDataUrl ? 'has-background-image' : ''}`}
    >
      <BackgroundOverlay imageDataUrl={backgroundImageDataUrl} opacity={backgroundOpacity} />
      <div className="relative z-10 h-full flex flex-col">
        <ConnectionLostOverlay />
        <TitleBar />
        <WebUIBetaBanner />

        {projectInterface.welcome && (
          <Suspense
            fallback={<div className="fixed inset-0 z-50 pointer-events-none" aria-hidden />}
          >
            <LazyAutoWelcomeDialog />
          </Suspense>
        )}

        {setupVersion < SETUP_VERSION && (
          <Suspense
            fallback={<div className="fixed inset-0 z-50 pointer-events-none" aria-hidden />}
          >
            <LazyFirstRunSetup />
          </Suspense>
        )}

        {setupVersion >= SETUP_VERSION && !onboardingCompleted && !rightPanelCollapsed && (
          <Suspense fallback={null}>
            <LazyOnboardingOverlay />
          </Suspense>
        )}

        {showInstallConfirmModal && (
          <Suspense fallback={null}>
            <LazyInstallConfirmModal />
          </Suspense>
        )}

        {showVCRedistModal && (
          <Suspense fallback={null}>
            <LazyVCRedistModal
              show={showVCRedistModal}
              onClose={() => setShowVCRedistModal(false)}
            />
          </Suspense>
        )}

        {showBadPathModal && (
          <Suspense fallback={null}>
            <LazyBadPathModal show={showBadPathModal} type={badPathType} />
          </Suspense>
        )}

        {versionWarning && (
          <Suspense fallback={null}>
            <LazyVersionWarningModal
              current={versionWarning.current}
              minimum={versionWarning.minimum}
              onClose={() => setVersionWarning(null)}
            />
          </Suspense>
        )}

        <TabBar />

        {isMobile ? (
          <div key="main-view-mobile" className="flex-1 flex flex-col min-h-0 overflow-hidden">
            <div className="flex-1 overflow-y-auto">
              <div className="p-2 space-y-2">
                <AccountStatusActions />
                <ConnectionPanel />
              </div>
              <TaskList />
              <div
                className="grid transition-[grid-template-rows] duration-150 ease-out"
                style={{ gridTemplateRows: showAddTaskPanel ? '1fr' : '0fr' }}
              >
                <div className="overflow-hidden min-h-0">
                  <AddTaskPanel />
                </div>
              </div>
              <Toolbar
                showAddPanel={showAddTaskPanel}
                onToggleAddPanel={() => setShowAddTaskPanel(!showAddTaskPanel)}
              />
              <div className="p-2">
                <LogsPanel />
              </div>
            </div>
            <button
              type="button"
              onClick={() =>
                document.getElementById('logs-panel')?.scrollIntoView({ behavior: 'smooth' })
              }
              className="fixed bottom-4 right-4 z-50 p-3 rounded-full bg-accent text-on-accent shadow-lg active:bg-accent-hover transition-colors"
              aria-label={t('logs.scrollToLogs')}
              title={t('logs.scrollToLogs')}
            >
              <ScrollText className="w-5 h-5" />
            </button>
          </div>
        ) : (
          <div key="main-view" className="flex-1 flex overflow-hidden">
            <div
              className="flex-1 flex flex-col border-r border-border"
              style={{ minWidth: MIN_LEFT_PANEL_WIDTH }}
            >
              <TaskList />
              <div
                className="grid transition-[grid-template-rows] duration-150 ease-out"
                style={{ gridTemplateRows: showAddTaskPanel ? '1fr' : '0fr' }}
              >
                <div className="overflow-hidden min-h-0">
                  <AddTaskPanel />
                </div>
              </div>
              <Toolbar
                showAddPanel={showAddTaskPanel}
                onToggleAddPanel={() => setShowAddTaskPanel(!showAddTaskPanel)}
              />
            </div>

            <div
              role="separator"
              aria-orientation="vertical"
              tabIndex={0}
              className={`${rightPanelCollapsed ? 'w-5' : 'w-1'} hover:bg-accent/50 focus-visible:bg-accent/50 outline-none cursor-col-resize flex items-center justify-center group shrink-0 transition-all select-none bg-transparent`}
              onMouseDown={handleResizeStart}
              onKeyDown={(e) => {
                const store = useConfigStore.getState();
                if (e.key === 'Enter') {
                  e.preventDefault();
                  store.setRightPanelCollapsed(!store.rightPanelCollapsed);
                } else if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
                  e.preventDefault();
                  if (store.rightPanelCollapsed) {
                    if (e.key === 'ArrowLeft') store.setRightPanelCollapsed(false);
                    return;
                  }
                  const maxWidth = Math.min(
                    800,
                    document.body.clientWidth - MIN_LEFT_PANEL_WIDTH - 4,
                  );
                  const next = store.rightPanelWidth + (e.key === 'ArrowLeft' ? 24 : -24);
                  store.setRightPanelWidth(Math.max(320, Math.min(maxWidth, next)));
                }
              }}
              title={t('common.resizeOrCollapse', '拖动调整宽度，向右拖动到底可折叠')}
            >
              {rightPanelCollapsed ? (
                <button
                  type="button"
                  onClick={() => useConfigStore.getState().setRightPanelCollapsed(false)}
                  title={t('common.expandSidePanel')}
                  aria-label={t('common.expandSidePanel')}
                  className="flex h-12 w-full items-center justify-center rounded-l-lg bg-bg-secondary text-text-secondary hover:text-accent cursor-pointer"
                >
                  <ChevronLeft className="w-4 h-4" />
                </button>
              ) : (
                <div className="w-[2px] h-8 rounded-full transition-colors bg-border group-hover:bg-accent" />
              )}
            </div>

            {!rightPanelCollapsed && (
              <div
                className={`flex flex-col p-3 bg-bg-primary overflow-x-hidden border-l border-transparent ${sidePanelExpanded ? 'gap-3 overflow-y-auto' : 'overflow-hidden'}`}
                style={{
                  width: rightPanelWidth,
                  minWidth: 240,
                  flexShrink: 1,
                }}
              >
                <div className={sidePanelExpanded ? '' : 'mb-3'}>
                  <AccountStatusActions />
                </div>
                <div
                  className="grid transition-[grid-template-rows] duration-150 ease-out"
                  style={{ gridTemplateRows: sidePanelExpanded ? '1fr' : '0fr' }}
                >
                  <div className="overflow-hidden min-h-0 flex flex-col gap-3">
                    <ConnectionPanel />
                  </div>
                </div>
                <LogsPanel />
              </div>
            )}
          </div>
        )}
      </div>
      {toaster}
    </div>
  );
}

export default App;
