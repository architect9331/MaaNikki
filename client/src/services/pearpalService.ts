import { create } from 'zustand';
import { invoke } from '@tauri-apps/api/core';
import { listen, type UnlistenFn } from '@tauri-apps/api/event';
import { toast } from 'sonner';
import { isTauri } from '@/utils/paths';
import { refreshResonance } from './resonanceService';
import { useAccountStateStore } from '@/stores/accountStateStore';

export type PearpalServer = 'cn' | 'global';

export interface PearpalStatus {
  has_login: boolean;
  server?: PearpalServer;
  authenticated?: boolean;
  uid?: string;
  zone_id?: number;
  region?: string;
  star_collected?: number;
  dewdrop_collected?: number;
  box_collected?: number;
  remaining?: number;
  updated_at?: number;
  last_keepalive_at?: number;
  keepalive_active?: boolean;
  error?: string;
}

export function pearpalServerLabel(server?: PearpalServer | string): string {
  return server === 'global' ? '国际服' : '国服';
}

export function pearpalRegionLabel(region?: string): string {
  switch (region) {
    case 'CN': return '国服';
    case 'ASIA': return '亚服 (ASIA)';
    case 'EU': return '欧服 (EU)';
    case 'NA': return '美服 (NA)';
    case 'TW': return '港澳台 (TW)';
    default: return '';
  }
}

export interface PearpalKeepaliveResult {
  ok: boolean;
  refreshed: boolean;
  authenticated: boolean;
  message: string;
}

export type PearpalLoginState = 'logged_in' | 'expired' | 'logged_out';

export function getPearpalLoginState(status: PearpalStatus): PearpalLoginState {
  if (!status.has_login) return 'logged_out';
  if (status.authenticated === false || Boolean(status.error)) return 'expired';
  return 'logged_in';
}

export function pearpalStatusLabel(status: PearpalStatus): string {
  const state = getPearpalLoginState(status);
  if (state === 'logged_in') return '已登录';
  if (state === 'expired') return '登录已过期';
  return '未登录';
}

export const usePearpalStore = create<{
  status: PearpalStatus;
  preferredServer: PearpalServer;
  ready: boolean;
  busy: boolean;
  refreshing: boolean;
  keepaliveBusy: boolean;
  loginError: string;
  modalOpen: boolean;
  setPreferredServer: (server: PearpalServer) => void;
  openModal: () => void;
  closeModal: () => void;
  clearError: () => void;
}>((set) => ({
  status: { has_login: false },
  preferredServer: 'cn',
  ready: false,
  busy: false,
  refreshing: false,
  keepaliveBusy: false,
  loginError: '',
  modalOpen: false,
  setPreferredServer: (server) => set({ preferredServer: server }),
  openModal: () => set({ modalOpen: true }),
  closeModal: () => set({ modalOpen: false }),
  clearError: () => set({ loginError: '' }),
}));

let pendingRefresh: Promise<PearpalStatus | null> | null = null;

export async function refreshPearpalStatus(
  options?: { silent?: boolean },
): Promise<PearpalStatus | null> {
  if (!isTauri()) return null;
  if (pendingRefresh) return pendingRefresh;
  const silent = options?.silent === true;
  if (!silent && !usePearpalStore.getState().refreshing) {
    usePearpalStore.setState({ refreshing: true });
  }
  pendingRefresh = invoke<PearpalStatus>('pearpal_status')
    .then((raw) => {
      const next: PearpalStatus = {
        ...raw,
        has_login: Boolean(raw?.has_login),
      };
      const state = getPearpalLoginState(next);
      usePearpalStore.setState((prev) => ({
        status: next,
        preferredServer:
          next.has_login && (next.server === 'cn' || next.server === 'global')
            ? next.server
            : prev.preferredServer,
        ready: true,
        loginError: state === 'logged_in' ? '' : prev.loginError,
      }));
      return next;
    })
    .catch((error: unknown) => {
      usePearpalStore.setState((prev) => ({
        ready: true,
        loginError: silent ? prev.loginError : String(error),
      }));
      return null;
    })
    .finally(() => {
      pendingRefresh = null;
      if (usePearpalStore.getState().refreshing) {
        usePearpalStore.setState({ refreshing: false });
      }
    });
  return pendingRefresh;
}

export async function openPearpalLogin(options?: {
  switchAccount?: boolean;
  server?: PearpalServer;
}): Promise<void> {
  if (!isTauri() || usePearpalStore.getState().busy) return;
  const { status, preferredServer } = usePearpalStore.getState();
  const targetServer =
    options?.server ??
    (status.has_login && (status.server === 'cn' || status.server === 'global')
      ? status.server
      : preferredServer);
  usePearpalStore.setState({ busy: true, loginError: '', preferredServer: targetServer });
  try {
    await invoke('pearpal_open_login', {
      switchAccount: Boolean(options?.switchAccount),
      server: targetServer,
    });
  } catch (error) {
    const message = String(error);
    usePearpalStore.setState({ loginError: message });
    toast.error(message);
  } finally {
    await refreshPearpalStatus({ silent: true });
    usePearpalStore.setState({ busy: false });
  }
}

export async function keepalivePearpal(): Promise<PearpalKeepaliveResult | null> {
  if (!isTauri() || usePearpalStore.getState().busy || usePearpalStore.getState().keepaliveBusy) {
    return null;
  }
  usePearpalStore.setState({ keepaliveBusy: true, loginError: '' });
  try {
    const result = await invoke<PearpalKeepaliveResult>('pearpal_keepalive');
    await refreshPearpalStatus({ silent: true });
    if (result.ok) {
      await Promise.all([
        refreshResonance(),
        useAccountStateStore.getState().refresh({ silent: true }).catch(() => {}),
      ]);
      toast.success(result.message || '美鸭梨浏览器会话保活成功', { id: 'pearpal-keepalive' });
    } else {
      toast.warning(result.message || '浏览器会话未能自动续期，请重新登录美鸭梨。', {
        id: 'pearpal-keepalive',
      });
    }
    return result;
  } catch (error) {
    const message = String(error);
    toast.error(message, { id: 'pearpal-keepalive' });
    return null;
  } finally {
    usePearpalStore.setState({ keepaliveBusy: false });
  }
}

export async function logoutPearpal(): Promise<void> {
  if (!isTauri() || usePearpalStore.getState().busy) return;
  usePearpalStore.setState({ busy: true, loginError: '' });
  try {
    await invoke('pearpal_logout');
    await Promise.all([
      refreshPearpalStatus({ silent: true }),
      refreshResonance(),
      useAccountStateStore.getState().refresh({ silent: true }).catch(() => {}),
    ]);
    toast.success('已退出美鸭梨账号', { id: 'pearpal-logout' });
  } catch (error) {
    const message = String(error);
    usePearpalStore.setState({ loginError: message });
    toast.error(message);
  } finally {
    usePearpalStore.setState({ busy: false });
  }
}

export function monitorPearpal(): () => void {
  if (!isTauri()) return () => {};
  let disposed = false;
  const unlisten: UnlistenFn[] = [];

  const syncAfterChange = (loggedIn: boolean) => {
    if (disposed) return;
    if (loggedIn) {
      usePearpalStore.setState({ loginError: '' });
      toast.success('美鸭梨账号登录成功', { id: 'pearpal-login-changed' });
    }
    void refreshPearpalStatus({ silent: true });
    void refreshResonance();
    void useAccountStateStore.getState().refresh({ silent: true }).catch(() => {});
  };

  void (async () => {
    for (const subscription of [
      listen<boolean>('pearpal-login-changed', ({ payload }) => {
        syncAfterChange(Boolean(payload));
      }),
      listen<boolean>('pearpal-status-updated', ({ payload }) => {
        if (disposed) return;
        void refreshPearpalStatus({ silent: true });
        if (payload) {
          usePearpalStore.setState({ loginError: '' });
          void refreshResonance();
          void useAccountStateStore.getState().refresh({ silent: true }).catch(() => {});
        }
      }),
      listen<string>('pearpal-login-error', ({ payload }) => {
        if (!disposed) {
          usePearpalStore.setState({ loginError: payload });
          if (payload) {
            toast.error(payload, { id: 'pearpal-login-error' });
          }
          void refreshPearpalStatus({ silent: true });
        }
      }),
    ]) {
      try {
        const cleanup = await subscription;
        if (disposed) cleanup();
        else unlisten.push(cleanup);
      } catch {
        /* Status polling still works if event subscription is unavailable. */
      }
    }
    if (!disposed) {
      await refreshPearpalStatus({ silent: true });
    }
  })();

  const refresh = () => {
    if (!disposed) void refreshPearpalStatus({ silent: true });
  };
  const onVisibility = () => {
    if (document.visibilityState === 'visible') refresh();
  };
  const timer = window.setInterval(() => {
    if (document.visibilityState === 'visible') refresh();
  }, 15000);

  window.addEventListener('focus', refresh);
  document.addEventListener('visibilitychange', onVisibility);

  return () => {
    disposed = true;
    unlisten.forEach((cleanup) => cleanup());
    window.clearInterval(timer);
    window.removeEventListener('focus', refresh);
    document.removeEventListener('visibilitychange', onVisibility);
  };
}
