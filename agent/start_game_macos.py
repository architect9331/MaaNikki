"""macOS 「启动游戏」前置任务：启动 App Store 版无限暖暖并等到游戏窗口出现。

Windows 版在这个进程里自己连接窗口、走完登录和进入游戏。macOS 的游戏截图需要客户端里的
窗口控制器（裁掉标题栏、换算键码），这个独立进程用不了，所以这里只负责把游戏开起来；
pretask 声明的 entry（MaaNikki_StartGame）会在客户端连上窗口后继续处理登录和进入游戏。

点窗口的关闭按钮或菜单「退出」后，游戏窗口会消失，但进程常常还留着；这时再打开只会激活这个
没有窗口的残留进程。所以启动前发现「有进程、没窗口」时，先结束残留进程。
"""
from __future__ import annotations

import re
import subprocess
import time

import macos_window as mw

WINDOW_SETTLE_SECONDS = 3.0
LINGER_EXIT_SECONDS = 10.0


# Same filter as the nikki_macos controller's title_regex in interface.json.
CLIENT_TITLE_RE = re.compile(r"^\s*(Infinity\s*Nikki|无限暖暖|無限暖暖)\s*$")


def _game_window():
    for pid in mw.running_pids():
        window_id = mw.main_window_id(pid)
        if window_id:
            return pid, window_id
    return None


def _client_can_find_window() -> bool:
    """Whether the client's title search would find the game window now.

    The window exists a second or two before the game gives it its title, and
    the client connects by title right after this pretask exits.
    """
    try:
        from maa.toolkit import Toolkit
        windows = Toolkit.find_desktop_windows()
    except Exception:
        return True  # Cannot check here; keep the old size-only wait.
    return any(w.class_name == mw.GAME_BUNDLE_ID and CLIENT_TITLE_RE.match(w.window_name)
               for w in windows)


def _clear_lingering(log) -> None:
    """End game processes that have no window left (the game's quit does not exit)."""
    lingering = [pid for pid in mw.running_pids() if not mw.main_window_id(pid)]
    if not lingering:
        return
    log(f"发现没有窗口的无限暖暖残留进程 {lingering}，先结束它再启动。")
    for pid in lingering:
        mw.terminate(pid)
    deadline = time.monotonic() + LINGER_EXIT_SECONDS
    while time.monotonic() < deadline and any(mw.process_alive(p) for p in lingering):
        time.sleep(.5)
    for pid in lingering:
        if mw.process_alive(pid):
            mw.terminate(pid, force=True)
    deadline = time.monotonic() + LINGER_EXIT_SECONDS
    while time.monotonic() < deadline and any(mw.process_alive(p) for p in lingering):
        time.sleep(.5)
    if any(mw.process_alive(p) for p in lingering):
        raise RuntimeError("无法结束没有窗口的无限暖暖残留进程，请在「强制退出」里手动结束后重试。")


def start(timeout: float, record: dict, save_record, log=print) -> None:
    found = _game_window()
    if found:
        pid, window_id = found
        record.update(success=True, already_running=True, game_pid=pid, game_window=window_id)
        mw.activate(pid)
        return
    _clear_lingering(log)
    record.update(stage="launch")
    save_record(record)
    try:
        result = subprocess.run(["open", "-b", mw.GAME_BUNDLE_ID], capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("启动无限暖暖命令超时，请检查系统状态。") from exc
    if result.returncode != 0:
        raise RuntimeError(f"无法打开无限暖暖：{(result.stderr or result.stdout).strip() or result.returncode}")
    record.update(stage="wait_window")
    save_record(record)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = _game_window()
        if found and _client_can_find_window():
            pid, window_id = found
            # Let the window finish its first layout before the client connects to it.
            time.sleep(WINDOW_SETTLE_SECONDS)
            mw.activate(pid)
            record.update(success=True, stage="window_ready", game_pid=pid, game_window=window_id)
            return
        time.sleep(1)
    raise RuntimeError("等待无限暖暖窗口超时，请检查游戏是否正常启动。")
