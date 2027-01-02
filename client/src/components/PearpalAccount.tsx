import { useEffect, useRef, useState } from 'react';
import {
  ArrowRight,
  BookOpen,
  Compass,
  Gem,
  Loader2,
  LogIn,
  LogOut,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  X,
} from 'lucide-react';
import clsx from 'clsx';
import {
  getPearpalLoginState,
  keepalivePearpal,
  logoutPearpal,
  openPearpalLogin,
  pearpalRegionLabel,
  pearpalServerLabel,
  pearpalStatusLabel,
  refreshPearpalStatus,
  usePearpalStore,
  type PearpalServer,
  type PearpalStatus,
} from '@/services/pearpalService';
import { useResonanceViewStore } from '@/services/resonanceService';
import { useAppStore } from '@/stores/appStore';
import { openCollectionHub } from '@/stores/collectionHubStore';
import { isTauri } from '@/utils/paths';
import { FeatureTile } from './FeatureTile';
import { ModalPortal, useModalFocusTrap } from './ui/Modal';
import { Card, Segmented, primaryButton, secondaryButton } from './ui/FeaturePage';
import { Tooltip } from './ui/Tooltip';

function useIsWindowsBackend(): boolean {
  const backendOS = useAppStore((s) => s.backendOS);
  return backendOS ? backendOS === 'windows' : navigator.userAgent.toLowerCase().includes('win');
}

function activeServerOf(status: PearpalStatus): PearpalServer {
  return status.server === 'global' ? 'global' : 'cn';
}

const GLOBAL_STEAM_LOGIN_HINT =
  '国际服美鸭梨官网仅支持 Infold 邮箱或 Apple / Google / Facebook 登录（无 Steam 按钮），登录后按绑定角色自动识别亚服 / 欧服 / 美服 / 港澳台大区（仅 Windows）。Steam 国际服（海外区）玩家请使用该 Steam 账号已绑定的 Infold 邮箱登录；如尚未绑定，请先在 Steam 版游戏内账号中心绑定未注册过的邮箱并设置密码，切勿在登录页直接注册新账号。Steam 国服（国区）属于国服且不可绑定叠纸账号/邮箱，暂不支持通过内置浏览器直接登录。';

export function PearPalIcon({ className }: { className?: string }) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
    >
      <path d="M12 6.5c.3-1.4 1-2.5 2.1-3.3" />
      <path d="M12 5.2c-1.1-1.3-2.6-1.7-3.9-1.1.6 1.3 2 2 3.4 1.6" />
      <path d="M12 6.5c2.2 0 3.3 1.5 3.9 3.6.5 1.7 2.1 3.3 2.1 6.1a6 6 0 0 1-12 0c0-2.8 1.6-4.4 2.1-6.1C8.7 8 9.8 6.5 12 6.5Z" />
      <rect x="9.2" y="13.5" width="5.6" height="4.2" rx="1.1" />
      <path d="M11.6 15.6h.8" />
    </svg>
  );
}

function formatKeepaliveTime(timestamp: number | undefined): string | null {
  if (!timestamp || !Number.isFinite(timestamp)) return null;
  const date = new Date(timestamp * 1000);
  if (Number.isNaN(date.getTime())) return null;
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

function collectedSummary(status: PearpalStatus): string | null {
  if (
    status.star_collected == null &&
    status.dewdrop_collected == null &&
    status.box_collected == null
  ) {
    return null;
  }
  return `奇想星 ${status.star_collected ?? '—'} · 灵感露珠 ${status.dewdrop_collected ?? '—'} · 宝箱 ${status.box_collected ?? '—'}`;
}

export function PearpalStatusPill({ className }: { className?: string }) {
  const status = usePearpalStore((s) => s.status);
  const busy = usePearpalStore((s) => s.busy);
  const loginError = usePearpalStore((s) => s.loginError);
  const openModal = usePearpalStore((s) => s.openModal);
  const isWindows = useIsWindowsBackend();

  if (!isTauri()) return null;

  const state = getPearpalLoginState(status);
  const serverLabel = pearpalServerLabel(status.server);
  const regionLabel = pearpalRegionLabel(status.region);
  const progress = collectedSummary(status);
  const errorText = loginError || (status.has_login ? status.error : '') || '';

  const tooltip = (
    <div className="space-y-1">
      <p className="font-medium">
        美鸭梨账号 · {pearpalStatusLabel(status)}
        {status.has_login ? `（${regionLabel || serverLabel}${status.uid ? ` · UID ${status.uid}` : ''}）` : ''}
      </p>
      {state === 'logged_in' && progress && (
        <p className="text-text-secondary tabular-nums">{progress}</p>
      )}
      {state === 'expired' && errorText && (
        <p className="text-warning">{errorText}</p>
      )}
      <p className="text-text-muted">
        {state === 'logged_in'
          ? '点击查看账号详情、切换服务器/账号或退出登录'
          : state === 'expired'
            ? '点击立即重新登录美鸭梨'
            : '点击打开美鸭梨账号设置并登录，登录后全应用同步生效'}
      </p>
    </div>
  );

  const handleClick = () => {
    if (state === 'logged_in' || (state === 'logged_out' && isWindows)) openModal();
    else void openPearpalLogin({ switchAccount: false });
  };

  return (
    <Tooltip side="bottom" content={tooltip}>
      <button
        type="button"
        disabled={busy}
        onClick={handleClick}
        className={clsx(
          'inline-flex shrink-0 items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors disabled:opacity-50',
          state === 'logged_in' &&
            'border-border bg-bg-primary text-text-secondary hover:bg-bg-hover hover:text-text-primary',
          state === 'expired' &&
            'border-warning/40 bg-warning/10 text-warning hover:bg-warning/15',
          state === 'logged_out' &&
            'border-accent/40 bg-accent/10 text-accent hover:bg-accent/15',
          className,
        )}
      >
        {busy ? (
          <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" aria-hidden="true" />
        ) : state === 'logged_out' ? (
          <PearPalIcon className="h-3.5 w-3.5 shrink-0" />
        ) : (
          <span
            aria-hidden="true"
            className={clsx(
              'h-2 w-2 shrink-0 rounded-full',
              state === 'logged_in' ? 'bg-success' : 'bg-warning',
            )}
          />
        )}
        <span>
          {busy
            ? '登录中…'
            : state === 'logged_in'
              ? status.server === 'global'
                ? '美鸭梨 · 国际服'
                : '美鸭梨已登录'
              : state === 'expired'
                ? '美鸭梨已过期'
                : '登录美鸭梨'}
        </span>
      </button>
    </Tooltip>
  );
}

export function PearpalAccountTile({
  compact = false,
  pill = false,
  className,
}: {
  compact?: boolean;
  pill?: boolean;
  className?: string;
}) {
  const status = usePearpalStore((s) => s.status);
  const busy = usePearpalStore((s) => s.busy);
  const loginError = usePearpalStore((s) => s.loginError);
  const openModal = usePearpalStore((s) => s.openModal);

  if (!isTauri()) return null;

  const state = getPearpalLoginState(status);
  const serverLabel = pearpalServerLabel(status.server);
  const regionLabel = pearpalRegionLabel(status.region);
  const progress = collectedSummary(status);
  const errorText = loginError || (status.has_login ? status.error : '') || '';
  const statusTone = state === 'logged_in' ? 'ok' : state === 'expired' ? 'warn' : 'idle';
  const tileStatus = busy
    ? '处理中…'
    : state === 'logged_in'
      ? status.server === 'global'
        ? '国际服'
        : '已登录'
      : state === 'expired'
        ? '已过期'
        : '未登录';

  const tooltip = (
    <div className="space-y-1">
      <p className="font-medium">
        美鸭梨账号 · {pearpalStatusLabel(status)}
        {status.has_login ? `（${regionLabel || serverLabel}${status.uid ? ` · UID ${status.uid}` : ''}）` : ''}
      </p>
      {state === 'logged_in' && (
        <p className="text-text-secondary tabular-nums">
          {progress || `已登录${serverLabel}美鸭梨，支持地图标记、共鸣记录与闪光图鉴核对。`}
        </p>
      )}
      {state === 'expired' && (
        <p className="text-warning">{errorText || '登录状态已过期，请重新登录。'}</p>
      )}
      {state === 'logged_out' && (
        <p className="text-text-secondary">
          登录后可用于地图标记、共鸣记录、大地图可挖抽数与祝福闪光图鉴核对。
        </p>
      )}
      <p className="text-text-muted">点击登录或管理美鸭梨账号</p>
    </div>
  );

  if (pill && !compact) {
    return (
      <Tooltip side="bottom" content={tooltip}>
        <button
          type="button"
          onClick={openModal}
          aria-label={`美鸭梨账号：${tileStatus}`}
          className={clsx(
            'flex min-w-0 items-center gap-1.5 rounded-lg border bg-bg-secondary px-2.5 py-1.5 text-left text-xs transition-colors hover:bg-bg-hover focus-visible:outline-2 focus-visible:outline-accent',
            state === 'expired' ? 'border-warning/45' : 'border-border',
            className,
          )}
        >
          {busy ? (
            <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-accent" aria-hidden="true" />
          ) : (
            <PearPalIcon
              className={clsx(
                'h-3.5 w-3.5 shrink-0',
                state === 'logged_in'
                  ? 'text-accent-secondary'
                  : state === 'expired'
                    ? 'text-warning'
                    : 'text-text-muted',
              )}
            />
          )}
          <span className="truncate font-medium text-text-primary">美鸭梨</span>
          <span
            className={clsx(
              'ml-auto inline-flex shrink-0 items-center gap-1 text-[11px]',
              state === 'logged_in'
                ? 'text-success'
                : state === 'expired'
                  ? 'text-warning'
                  : 'text-text-muted',
            )}
          >
            {!busy && (
              <span
                aria-hidden="true"
                className={clsx(
                  'h-1.5 w-1.5 rounded-full',
                  state === 'logged_in'
                    ? 'bg-success'
                    : state === 'expired'
                      ? 'bg-warning'
                      : 'bg-text-muted/50',
                )}
              />
            )}
            {tileStatus}
          </span>
        </button>
      </Tooltip>
    );
  }

  return (
    <FeatureTile
      icon={PearPalIcon}
      title="美鸭梨账号"
      compact={compact}
      busy={busy}
      warn={state === 'expired'}
      statusTone={statusTone}
      status={state === 'logged_out' && !busy ? '未登录 · 去登录' : tileStatus}
      className={clsx(!compact && state === 'expired' && 'border-warning/40', className)}
      tooltip={tooltip}
      onClick={openModal}
    />
  );
}

export function PearpalAccountModal() {
  const modalOpen = usePearpalStore((s) => s.modalOpen);
  const closeModal = usePearpalStore((s) => s.closeModal);
  const status = usePearpalStore((s) => s.status);
  const preferredServer = usePearpalStore((s) => s.preferredServer);
  const setPreferredServer = usePearpalStore((s) => s.setPreferredServer);
  const busy = usePearpalStore((s) => s.busy);
  const refreshing = usePearpalStore((s) => s.refreshing);
  const keepaliveBusy = usePearpalStore((s) => s.keepaliveBusy);
  const loginError = usePearpalStore((s) => s.loginError);
  const isWindows = useIsWindowsBackend();
  const [selectedServer, setSelectedServer] = useState<PearpalServer>(
    status.has_login ? activeServerOf(status) : preferredServer,
  );
  const panelRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!modalOpen) return;
    if (!isWindows) {
      setSelectedServer('cn');
      return;
    }
    setSelectedServer(status.has_login ? activeServerOf(status) : preferredServer);
  }, [modalOpen, status.has_login, status.server, preferredServer, isWindows]);

  useModalFocusTrap({ active: modalOpen && isTauri(), containerRef: panelRef, onEscape: closeModal });

  if (!modalOpen || !isTauri()) return null;

  const state = getPearpalLoginState(status);
  const currentServer = activeServerOf(status);
  const switchingServer = status.has_login && selectedServer !== currentServer;
  const serverLabel = pearpalServerLabel(currentServer);
  const regionLabel = pearpalRegionLabel(status.region);
  const progress = collectedSummary(status);
  const keepaliveTime = formatKeepaliveTime(status.last_keepalive_at);
  const keepaliveRunning = keepaliveBusy || Boolean(status.keepalive_active);
  const errorText = loginError || (status.has_login ? status.error : '') || '';
  const handleSelectServer = (next: PearpalServer) => {
    setSelectedServer(next);
    if (!status.has_login) setPreferredServer(next);
  };

  const jumpTo = (action: () => void) => {
    closeModal();
    action();
  };

  return (
    <ModalPortal>
      <div
        className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4 backdrop-blur-sm"
        onMouseDown={(event) => {
          if (event.target === event.currentTarget) closeModal();
        }}
      >
        <div
          ref={panelRef}
          role="dialog"
          aria-modal="true"
          aria-labelledby="pearpal-account-modal-title"
          className="relative w-full max-w-md overflow-hidden rounded-xl border border-border bg-bg-secondary text-text-primary shadow-xl"
        >
          <div className="flex items-center gap-2.5 border-b border-border px-5 py-3.5">
            <PearPalIcon className="h-5 w-5 text-accent" />
            <h2 id="pearpal-account-modal-title" className="text-base font-semibold">
              美鸭梨账号
            </h2>
            <span
              className={clsx(
                'inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium',
                state === 'logged_in' && 'bg-success/15 text-success',
                state === 'expired' && 'bg-warning/15 text-warning',
                state === 'logged_out' && 'bg-bg-tertiary text-text-secondary',
              )}
            >
              <span
                aria-hidden="true"
                className={clsx(
                  'h-1.5 w-1.5 rounded-full',
                  state === 'logged_in'
                    ? 'bg-success'
                    : state === 'expired'
                      ? 'bg-warning'
                      : 'bg-text-muted',
                )}
              />
              {state === 'logged_in' ? '已登录' : state === 'expired' ? '登录已过期' : '尚未登录'}
            </span>
            <button
              type="button"
              onClick={closeModal}
              aria-label="关闭"
              className="ml-auto rounded-lg p-1.5 text-text-secondary hover:bg-bg-hover"
            >
              <X className="h-4 w-4" />
            </button>
          </div>

          <div className="space-y-3 px-5 py-4">
            {isWindows && (
              <div className="flex items-center justify-between gap-3 rounded-lg border border-border bg-bg-primary/70 px-3.5 py-2 text-xs">
                <span className="font-medium text-text-secondary">服务器</span>
                <Segmented
                  label="选择美鸭梨服务器"
                  value={selectedServer}
                  onChange={handleSelectServer}
                  options={[
                    ['cn', '国服'],
                    ['global', '国际服'],
                  ] as const}
                />
              </div>
            )}

            <div className="space-y-2 rounded-lg border border-border bg-bg-primary/70 px-4 py-3 text-xs">
              {state === 'logged_in' ? (
                <>
                  <div className="flex items-center justify-between gap-3">
                    <span className="text-text-secondary">登录状态</span>
                    <span className="font-medium text-success">
                      已连接美鸭梨{serverLabel}
                      {regionLabel && status.region !== 'CN' ? ` · ${regionLabel}` : ''}
                    </span>
                  </div>
                  <div className="flex items-center justify-between gap-3">
                    <span className="text-text-secondary">绑定角色</span>
                    <span className="tabular-nums text-text-primary">
                      {status.uid ? `UID ${status.uid}` : '同步手账或共鸣后自动识别'}
                    </span>
                  </div>
                  {progress && (
                    <div className="flex items-center justify-between gap-3">
                      <span className="text-text-secondary">大地图收集</span>
                      <span className="tabular-nums text-text-primary">{progress}</span>
                    </div>
                  )}
                  <div className="flex items-center justify-between gap-3">
                    <span className="text-text-secondary">会话保活</span>
                    <span className="tabular-nums text-text-primary">
                      {keepaliveRunning
                        ? '正在后台保活…'
                        : keepaliveTime
                          ? `已开启 · 最近 ${keepaliveTime}`
                          : '已开启（每 3 小时自动保活）'}
                    </span>
                  </div>
                  {switchingServer && (
                    <div className="space-y-1.5 rounded-md border border-accent/30 bg-accent/8 px-2.5 py-1.5 leading-5 text-text-secondary">
                      <p>
                        已选择切换至<strong className="font-medium text-text-primary">{pearpalServerLabel(selectedServer)}</strong>，点击下方按钮将打开对应官方登录页，浏览器会话与点位缓存会独立隔离。
                      </p>
                      {selectedServer === 'global' && (
                        <p className="text-[11px] leading-4 text-text-muted">
                          {GLOBAL_STEAM_LOGIN_HINT}
                        </p>
                      )}
                    </div>
                  )}
                </>
              ) : (
                <div className="space-y-1.5">
                  <p className="leading-5 text-text-secondary">
                    登录正在游玩的<strong className="font-medium text-text-primary">美鸭梨{isWindows ? `${pearpalServerLabel(selectedServer)}账号` : '国服账号'}</strong>
                    后，可全局启用大地图/小地图未收集标记、共鸣历史与大地图可挖抽数核算、祝福闪光图鉴核对及大世界探索纪念。
                  </p>
                  {isWindows && (
                    <p className="text-[11px] leading-4 text-text-muted">
                      {selectedServer === 'global'
                        ? GLOBAL_STEAM_LOGIN_HINT
                        : '国际服 / Steam 国际服（海外区）玩家请先在上方切换至「国际服」（Steam 直登建号需先在游戏内账号中心绑定未注册过的邮箱并设置密码，再用该邮箱登录）；Steam 国服（国区）仅支持 Steam 账号且不可绑定叠纸账号/邮箱，暂不支持通过内置浏览器直接登录。'}
                    </p>
                  )}
                </div>
              )}
              <p className="flex items-center gap-1.5 pt-0.5 text-[11px] text-text-muted">
                <ShieldCheck className="h-3.5 w-3.5 shrink-0 text-accent-secondary" />
                <span>登录凭据通过 Windows 系统加密仅保存在本地，不上传第三方服务器。</span>
              </p>
            </div>

            {errorText && (
              <p
                role="status"
                className="rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-xs leading-5 text-warning"
              >
                {errorText}
              </p>
            )}

            <div className="space-y-1.5">
              <p className="text-[11px] font-medium text-text-muted">关联功能入口</p>
              <div className="grid grid-cols-2 gap-2">
                <button
                  type="button"
                  onClick={() => jumpTo(() => useAppStore.getState().setCurrentPage('exploration'))}
                  className="flex items-center gap-2 rounded-lg border border-border bg-bg-primary/60 px-3 py-2 text-left text-xs text-text-primary transition-colors hover:bg-bg-hover"
                >
                  <Compass className="h-3.5 w-3.5 shrink-0 text-accent-secondary" />
                  <span className="min-w-0 flex-1 truncate">地图标记</span>
                  <ArrowRight className="h-3 w-3 shrink-0 text-text-muted" />
                </button>
                <button
                  type="button"
                  onClick={() =>
                    jumpTo(() => {
                      useResonanceViewStore.getState().setView('outfits');
                      useAppStore.getState().setCurrentPage('resonance');
                    })
                  }
                  className="flex items-center gap-2 rounded-lg border border-border bg-bg-primary/60 px-3 py-2 text-left text-xs text-text-primary transition-colors hover:bg-bg-hover"
                >
                  <BookOpen className="h-3.5 w-3.5 shrink-0 text-accent-secondary" />
                  <span className="min-w-0 flex-1 truncate">共鸣记录</span>
                  <ArrowRight className="h-3 w-3 shrink-0 text-text-muted" />
                </button>
                <button
                  type="button"
                  onClick={() =>
                    jumpTo(() => {
                      useResonanceViewStore.getState().setView('map_resources');
                      useAppStore.getState().setCurrentPage('resonance');
                    })
                  }
                  className="flex items-center gap-2 rounded-lg border border-border bg-bg-primary/60 px-3 py-2 text-left text-xs text-text-primary transition-colors hover:bg-bg-hover"
                >
                  <Gem className="h-3.5 w-3.5 shrink-0 text-accent-secondary" />
                  <span className="min-w-0 flex-1 truncate">大地图资源</span>
                  <ArrowRight className="h-3 w-3 shrink-0 text-text-muted" />
                </button>
                <button
                  type="button"
                  onClick={() => jumpTo(() => openCollectionHub('blessing'))}
                  className="flex items-center gap-2 rounded-lg border border-border bg-bg-primary/60 px-3 py-2 text-left text-xs text-text-primary transition-colors hover:bg-bg-hover"
                >
                  <Sparkles className="h-3.5 w-3.5 shrink-0 text-accent-secondary" />
                  <span className="min-w-0 flex-1 truncate">祝福闪光核对</span>
                  <ArrowRight className="h-3 w-3 shrink-0 text-text-muted" />
                </button>
              </div>
            </div>
          </div>

          <div className="flex items-center gap-2 border-t border-border px-5 py-3.5">
            {status.has_login ? (
              <button
                type="button"
                onClick={() => void keepalivePearpal()}
                disabled={keepaliveRunning || busy}
                title="后台静默刷新美鸭梨浏览器会话并校验登录状态"
                className={clsx(secondaryButton, 'mr-auto')}
              >
                <RefreshCw className={clsx('h-3.5 w-3.5', keepaliveRunning && 'animate-spin')} />
                {keepaliveRunning ? '保活中…' : '立即保活'}
              </button>
            ) : (
              <button
                type="button"
                onClick={() => void refreshPearpalStatus()}
                disabled={refreshing || busy}
                title="刷新美鸭梨登录状态"
                aria-label="刷新美鸭梨登录状态"
                className="mr-auto rounded-lg p-2 text-text-secondary hover:bg-bg-hover disabled:opacity-50"
              >
                <RefreshCw className={clsx('h-4 w-4', refreshing && 'animate-spin')} />
              </button>
            )}
            {status.has_login && (
              <button
                type="button"
                disabled={busy}
                onClick={() => void logoutPearpal()}
                className={secondaryButton}
              >
                <LogOut className="h-3.5 w-3.5" />
                退出登录
              </button>
            )}
            <button
              type="button"
              disabled={busy}
              onClick={() =>
                void openPearpalLogin({
                  switchAccount: state === 'logged_in' && !switchingServer,
                  server: isWindows ? selectedServer : 'cn',
                })
              }
              className={primaryButton}
            >
              {busy ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <LogIn className="h-3.5 w-3.5" />
              )}
              {switchingServer
                ? `登录${pearpalServerLabel(selectedServer)}`
                : state === 'logged_in'
                  ? '切换账号'
                  : state === 'expired'
                    ? '重新登录'
                    : isWindows && selectedServer === 'global'
                      ? '登录国际服美鸭梨'
                      : '登录美鸭梨'}
            </button>
          </div>
        </div>
      </div>
    </ModalPortal>
  );
}

export function PearpalAccountCard({ variant = 'feature' }: { variant?: 'feature' | 'settings' }) {
  const status = usePearpalStore((s) => s.status);
  const preferredServer = usePearpalStore((s) => s.preferredServer);
  const setPreferredServer = usePearpalStore((s) => s.setPreferredServer);
  const busy = usePearpalStore((s) => s.busy);
  const keepaliveBusy = usePearpalStore((s) => s.keepaliveBusy);
  const loginError = usePearpalStore((s) => s.loginError);
  const isWindows = useIsWindowsBackend();
  const [selectedServer, setSelectedServer] = useState<PearpalServer>(
    status.has_login ? activeServerOf(status) : preferredServer,
  );

  useEffect(() => {
    if (!isWindows) {
      setSelectedServer('cn');
      return;
    }
    setSelectedServer(status.has_login ? activeServerOf(status) : preferredServer);
  }, [status.has_login, status.server, preferredServer, isWindows]);

  if (!isTauri()) return null;

  const state = getPearpalLoginState(status);
  const currentServer = activeServerOf(status);
  const switchingServer = status.has_login && selectedServer !== currentServer;
  const serverLabel = pearpalServerLabel(currentServer);
  const regionLabel = pearpalRegionLabel(status.region);
  const progress = collectedSummary(status);
  const keepaliveTime = formatKeepaliveTime(status.last_keepalive_at);
  const keepaliveRunning = keepaliveBusy || Boolean(status.keepalive_active);
  const errorText = loginError || (status.has_login ? status.error : '') || '';
  const handleSelectServer = (next: PearpalServer) => {
    setSelectedServer(next);
    if (!status.has_login) setPreferredServer(next);
  };

  return (
    <Card
      icon={PearPalIcon}
      title="美鸭梨账号"
      aside={
        <span className="inline-flex items-center gap-1.5 text-xs text-text-secondary">
          <span
            aria-hidden="true"
            className={clsx(
              'h-2 w-2 rounded-full',
              state === 'logged_in'
                ? 'bg-success'
                : state === 'expired'
                  ? 'bg-warning'
                  : 'bg-text-muted',
            )}
          />
          <span
            className={clsx(
              state === 'logged_in' && 'text-success',
              state === 'expired' && 'text-warning',
            )}
          >
            {state === 'logged_in'
              ? `已登录（${regionLabel || serverLabel}）`
              : state === 'expired'
                ? '登录已过期'
                : '尚未登录'}
          </span>
          {status.uid && state === 'logged_in' && (
            <span className="tabular-nums text-text-muted">· UID {status.uid}</span>
          )}
        </span>
      }
    >
      <div className="space-y-3 px-4 py-3">
        {isWindows && (
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-medium text-text-secondary">美鸭梨服务器</span>
            <Segmented
              label="选择美鸭梨服务器"
              value={selectedServer}
              onChange={handleSelectServer}
              options={[
                ['cn', '国服'],
                ['global', '国际服'],
              ] as const}
            />
          </div>
        )}
        <p className="text-xs leading-5 text-text-secondary">
          {variant === 'settings'
            ? `一次登录即可在全软件共用${isWindows ? '（支持国服与国际服 Infold 账号）' : ''}：支持辅助功能地图标记（奇想星、灵感露珠与宝箱）、共鸣记录与大地图可挖抽数核算、祝福闪光图鉴核对及大世界探索纪念；登录凭据经系统加密仅保存在本地。`
            : `登录正在游玩的${isWindows ? '国服或国际服' : '国服'}美鸭梨账号后可使用地图标记：打开大地图自动校准并点击标点查看教程，返回场景后跟随小地图（支持奇迹大陆、万相境和 16:9 游戏窗口），同时用于共鸣记录与手账图鉴核对。`}
        </p>
        {isWindows && (state !== 'logged_in' || switchingServer) && (
          selectedServer === 'global' ? (
            <p className="rounded-md border border-border bg-bg-primary/60 px-3 py-2 text-[11px] leading-4 text-text-secondary">
              {GLOBAL_STEAM_LOGIN_HINT}
            </p>
          ) : (
            <p className="text-[11px] leading-4 text-text-muted">
              国际服 / Steam 国际服（海外区）玩家请先在右上角切换至「国际服」（Steam 直登建号需先在游戏内账号中心绑定未注册过的邮箱并设置密码，再用该邮箱登录）；Steam 国服（国区）仅支持 Steam 账号且不可绑定叠纸账号/邮箱，暂不支持通过内置浏览器直接登录。
            </p>
          )
        )}
        {state === 'logged_in' && progress && (
          <p className="text-xs tabular-nums text-text-secondary">
            已收集 {progress}
            {keepaliveTime ? ` · 最近保活 ${keepaliveTime}` : ''}
          </p>
        )}
        {errorText && (
          <p role="status" className="text-xs text-warning">
            {errorText}
          </p>
        )}
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className={state === 'logged_in' && !switchingServer ? secondaryButton : primaryButton}
            disabled={busy}
            onClick={() =>
              void openPearpalLogin({
                switchAccount: state === 'logged_in' && !switchingServer,
                server: isWindows ? selectedServer : 'cn',
              })
            }
          >
            {switchingServer
              ? `切换至${pearpalServerLabel(selectedServer)}登录`
              : state === 'logged_in'
                ? '切换账号'
                : state === 'expired'
                  ? '重新登录'
                  : isWindows && selectedServer === 'global'
                    ? '登录国际服美鸭梨'
                    : '登录美鸭梨'}
          </button>
          {status.has_login && (
            <button
              type="button"
              className={secondaryButton}
              disabled={busy || keepaliveRunning}
              onClick={() => void keepalivePearpal()}
            >
              <RefreshCw className={clsx('h-3.5 w-3.5', keepaliveRunning && 'animate-spin')} />
              {keepaliveRunning ? '保活中…' : '立即保活'}
            </button>
          )}
          {state === 'logged_in' && (
            <button
              type="button"
              className={secondaryButton}
              onClick={() => {
                useResonanceViewStore.getState().setView('map_resources');
                useAppStore.getState().setCurrentPage('resonance');
              }}
            >
              查看可挖抽数
            </button>
          )}
          {status.has_login && (
            <button
              type="button"
              className={secondaryButton}
              disabled={busy}
              onClick={() => void logoutPearpal()}
            >
              退出登录
            </button>
          )}
        </div>
      </div>
    </Card>
  );
}
