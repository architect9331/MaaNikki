"""macOS 「关闭游戏」：请求无限暖暖退出，并清理退出后残留的进程。

流程和 Windows 版一致：先把 MaaNikki 置前并倒计时（期间可停止），再请求游戏正常退出。
不同之处：游戏在 macOS 上退出后窗口会消失，但进程常常留着不走，下次就打不开新窗口。
窗口消失说明游戏已经走完自己的退出流程，这时残留的进程直接强制结束；窗口一直不关时，
只有开启「正常退出超时后强制结束」才会强制结束。
"""
from __future__ import annotations

import ctypes
import os
import signal
import time

import macos_window as mw
from game_close import COUNTDOWN_SECONDS, GRACE_SECONDS, CloseResult

LINGER_SECONDS = 8.0
QUIT_REQUEST_SECONDS = 5.0
FORCE_WAIT_SECONDS = 10.0
# In-game, the quit request can stop the engine (the window turns black and only ~9 of the
# usual 70+ threads remain) while the main thread keeps waiting for a quit reply that never
# comes, so the process and its black window stay forever. That few threads held this long
# means the game has already finished its own exit, like a window that closed.
ENGINE_STOPPED_THREADS = 16
ENGINE_STOPPED_SECONDS = 3.0
_PROC_PIDTASKINFO = 4
_TASKINFO_SIZE = 96
_TASKINFO_THREADNUM_OFFSET = 84


def bound_game_pid(controller) -> int | None:
    """Owner pid of the window the client connected to, else the running game."""
    try:
        info = controller.info
    except Exception:
        info = None
    window_id = info.get("window_id") if isinstance(info, dict) else None
    if type(window_id) is int and window_id > 0:
        owner = mw.window_info(window_id)
        if owner:
            return owner["pid"]
    pids = mw.running_pids()
    return pids[0] if len(pids) == 1 else None


def thread_count(pid: int) -> int | None:
    """Number of threads in a process (proc_taskinfo.pti_threadnum), None when unknown."""
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    except OSError:
        return None
    buffer = ctypes.create_string_buffer(_TASKINFO_SIZE)
    if libproc.proc_pidinfo(int(pid), _PROC_PIDTASKINFO, ctypes.c_uint64(0), buffer,
                            _TASKINFO_SIZE) != _TASKINFO_SIZE:
        return None
    return int.from_bytes(buffer.raw[_TASKINFO_THREADNUM_OFFSET:_TASKINFO_THREADNUM_OFFSET + 4],
                          "little")


def _few_threads(pid) -> bool:
    count = thread_count(pid)
    return count is not None and count <= ENGINE_STOPPED_THREADS


def _engine_stopped(pid, stopped) -> bool:
    """True when the process stays alive with a visible window and only a handful of threads."""
    deadline = time.monotonic() + ENGINE_STOPPED_SECONDS
    while time.monotonic() < deadline:
        if (not mw.process_alive(pid) or mw.main_window_id(pid) is None
                or not _few_threads(pid) or stopped()):
            return False
        time.sleep(.25)
    return mw.process_alive(pid) and mw.main_window_id(pid) is not None and _few_threads(pid)


def _end_stuck_process(pid, details, log):
    log("游戏已结束运行，但卡在退出确认上（macOS 版的已知现象），正在结束残留进程。")
    details["stuck_after_exit"] = True
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return CloseResult("closed", "游戏已正常退出。", details)
    if _wait(lambda: not mw.process_alive(pid), FORCE_WAIT_SECONDS, lambda: False):
        return CloseResult("closed", "游戏已退出，残留进程已结束。", details)
    mw.terminate(pid, force=True)
    if _wait(lambda: not mw.process_alive(pid), FORCE_WAIT_SECONDS, lambda: False):
        return CloseResult("closed", "游戏已退出，残留进程已结束。", details)
    return CloseResult("error", "强制结束后游戏进程仍未退出，请在「强制退出」里手动结束。", details)


def _wait(predicate, seconds, stopped):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        if stopped():
            return False
        time.sleep(.25)
    return predicate()


def close_connected_game(pid, *, force_on_timeout=False, stopped=lambda: False,
                         on_countdown=None, bring_forward=None, on_window_gone=None,
                         log=lambda text: None):
    if pid is None:
        return CloseResult("already_stopped", "未找到正在运行的无限暖暖，无需关闭。", {})
    details = {"pid": pid, "bundle_id": mw.GAME_BUNDLE_ID}
    if bring_forward is not None:
        try:
            bring_forward()
        except Exception as error:  # Raising the window must never block closing.
            details["bring_forward_error"] = f"{type(error).__name__}: {error}"
    for remaining in range(int(COUNTDOWN_SECONDS), 0, -1):
        if not mw.process_alive(pid):
            return CloseResult("exited_during_countdown", "游戏在倒计时期间已自行退出，无需关闭。", details)
        if stopped():
            return CloseResult("cancelled", "任务已停止，未发送关闭请求。", details)
        if on_countdown is not None:
            on_countdown(remaining)
        time.sleep(1)
    if stopped():
        return CloseResult("cancelled", "任务已停止，未发送关闭请求。", details)

    had_window = mw.main_window_id(pid) is not None
    details["close_requested"] = mw.terminate(pid)
    gone = lambda: not mw.process_alive(pid) or mw.main_window_id(pid) is None  # noqa: E731
    window_gone = _wait(gone, QUIT_REQUEST_SECONDS, stopped)
    if not window_gone and not stopped() and _engine_stopped(pid, stopped):
        return _end_stuck_process(pid, details, log)
    window_gone = gone()
    if not window_gone and not stopped():
        # The game can ignore the terminate request; ⌘Q quits it like the menu does.
        log("游戏没有响应退出请求，改为按 ⌘Q 退出。")
        details["command_q"] = mw.send_command_q(pid)
        # The engine can take longer than the first check to wind down after the quit
        # request, so keep watching for the stuck state across the full grace window.
        deadline = time.monotonic() + GRACE_SECONDS
        while not stopped():
            remaining = max(0.0, deadline - time.monotonic())
            _wait(lambda: gone() or _few_threads(pid), remaining, stopped)
            window_gone = gone()
            if window_gone or stopped():
                break
            if _few_threads(pid):
                if _engine_stopped(pid, stopped):
                    return _end_stuck_process(pid, details, log)
                window_gone = gone()
                if window_gone or stopped():
                    break
            if time.monotonic() >= deadline:
                break
    if not mw.process_alive(pid):
        return CloseResult("closed", "游戏已正常退出。", details)
    if stopped():
        return CloseResult("cancelled", "任务已停止；已请求游戏退出，未强制结束。", details)
    if window_gone:
        if had_window and on_window_gone is not None:
            on_window_gone()
        if _wait(lambda: not mw.process_alive(pid), LINGER_SECONDS, stopped):
            return CloseResult("closed", "游戏已正常退出。", details)
        if stopped():
            return CloseResult("cancelled", "任务已停止；已请求游戏退出，未强制结束。", details)
        # Known macOS behaviour: the window closes but the process stays behind.
        log("游戏窗口已关闭但进程未退出（macOS 版的已知现象），正在结束残留进程。")
        details["lingering_killed"] = True
    elif not force_on_timeout:
        return CloseResult("timeout", f"已请求关闭，但 {int(GRACE_SECONDS)} 秒内游戏窗口仍未关闭；"
                           "未开启强制结束，请手动处理。", details)
    else:
        log("正常退出超时，按设置强制结束游戏进程。")
    mw.terminate(pid, force=True)
    if _wait(lambda: not mw.process_alive(pid), FORCE_WAIT_SECONDS, lambda: False):
        if details.get("lingering_killed"):
            return CloseResult("closed", "游戏已退出，残留进程已结束。", details)
        return CloseResult("forced_exit", "游戏进程已强制结束。", details)
    return CloseResult("error", "强制结束后游戏进程仍未退出，请在「强制退出」里手动结束。", details)


def bring_maannikki_forward() -> str:
    """Activate the client (this agent's parent process) so the countdown can be stopped."""
    try:
        return "activated" if mw.activate(os.getppid()) else "activate_failed"
    except OSError:
        return "not_found"
