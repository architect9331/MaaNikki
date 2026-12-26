"""Prepare the official launcher and game before submitting the daily queue."""
from __future__ import annotations

import configparser
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from threading import Timer


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from runtime_threads import configure_worker_threads

configure_worker_threads(2)
from file_io import write_json
from client_config import logs_dir, mxu_config

REPORT = logs_dir(ROOT) / "startup" / (datetime.now().strftime("%Y%m%d-%H%M%S-%f")+"-launch.json")

for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if callable(_reconfigure):
        try:
            _reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

PROGRAMS = ("InfinityNikki.exe", "X6Game.exe", "X6Game-Win64-Shipping.exe")
DIRECT_LAUNCH_ARG = "-SkipLauncherTokenCheck"
DIRECT_LAUNCH_WINDOW_TIMEOUT = 120.0
DIRECT_RESTART_SELF_RELAUNCH_WAIT = 12.0
DIRECT_LAUNCH_RESOLUTIONS: dict[str, tuple[int, int]] = {
    "1280x720": (1280, 720),
    "1600x900": (1600, 900),
    "1920x1080": (1920, 1080),
    "2560x1440": (2560, 1440),
}
LAUNCHER_INSTALL_NAMES = (
    "InfinityNikki Launcher",
    "InfinityNikkiBili Launcher",
    "InfinityNikkiGlobal Launcher",
)


@dataclass(frozen=True)
class LaunchTargets:
    launcher: Path | None = None
    direct_exe: Path | None = None


class _LauncherFallbackRequested(RuntimeError):
    def __init__(self, reason: str, hwnd: int | None, remaining: float):
        super().__init__(reason)
        self.reason = reason
        self.hwnd = hwnd
        self.remaining = remaining


def resolve_start_game_mode(options=None) -> str:
    """Read StartGameMode ('launcher' | 'skip_launcher'), defaulting to 'launcher'."""
    if not isinstance(options, dict):
        return "launcher"
    raw = options.get("StartGameMode")
    if isinstance(raw, dict):
        raw = raw.get("caseName")
    if isinstance(raw, str) and raw.strip().lower() in {"skiplauncher", "skip_launcher"}:
        return "skip_launcher"
    return "launcher"


def resolve_launcher_fallback(options=None) -> bool:
    """Read StartGameFallback (bool), defaulting to True."""
    if not isinstance(options, dict):
        return True
    raw = options.get("StartGameFallback")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, dict):
        if isinstance(raw.get("value"), bool):
            return raw["value"]
        raw = raw.get("caseName")
    if isinstance(raw, str):
        return raw.strip().lower() not in {"no", "false", "0", "off"}
    return True


def resolve_start_game_resolution(options=None) -> tuple[int, int] | None:
    """Read StartGameResolution as a validated 16:9 (width, height) pair, or None for default."""
    if not isinstance(options, dict):
        return None
    raw = options.get("StartGameResolution")
    if isinstance(raw, dict):
        raw = raw.get("caseName")
    if isinstance(raw, str):
        return DIRECT_LAUNCH_RESOLUTIONS.get(raw.strip().lower())
    return None


def resolve_focus_lost_mode(options=None) -> str:
    """Read the user's configured FocusLostBehavior ('pause' | 'return' | 'background')."""
    mapping = {"Pause": "pause", "Return": "return", "Background": "background"}
    sources = [options] if isinstance(options, dict) else []
    try:
        cfg = mxu_config(ROOT) or {}
        if isinstance(cfg.get("globalOptionValues"), dict):
            sources.append(cfg["globalOptionValues"])
    except Exception:
        pass
    for src in sources:
        opt = src.get("FocusLostBehavior")
        if isinstance(opt, str):
            if opt in mapping:
                return mapping[opt]
            if opt in {"pause", "return", "background"}:
                return opt
        elif isinstance(opt, dict):
            case_name = opt.get("caseName")
            if case_name in mapping:
                return mapping[case_name]
    return "pause"


def resolve_task_hud_mode(options=None) -> str:
    """Read the user's configured TaskHudMode ('adaptive' | 'always' | 'reason_only')."""
    mapping = {"Adaptive": "adaptive", "Always": "always", "ReasonOnly": "reason_only"}
    sources = [options] if isinstance(options, dict) else []
    try:
        cfg = mxu_config(ROOT) or {}
        if isinstance(cfg.get("globalOptionValues"), dict):
            sources.append(cfg["globalOptionValues"])
    except Exception:
        pass
    for src in sources:
        opt = src.get("TaskHudMode")
        if isinstance(opt, str):
            if opt in mapping:
                return mapping[opt]
            if opt in {"adaptive", "always", "reason_only"}:
                return opt
        elif isinstance(opt, dict):
            case_name = opt.get("caseName")
            if case_name in mapping:
                return mapping[case_name]
    return "adaptive"


def ensure_unminimized(hwnd) -> bool:
    """Ensure a window is not minimized without stealing foreground focus."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    if not user32.IsWindow(hwnd):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        time.sleep(0.15)
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE fallback
            time.sleep(0.15)
    return bool(user32.IsWindow(hwnd) and not user32.IsIconic(hwnd))


def save_record(record):
    try:
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        write_json(REPORT, record)
    except (OSError, ValueError):
        pass


@contextmanager
def startup_step(record, stage):
    """Bound native initialization, including cleanup that can block on a stuck job."""
    record.update(success=False, stage=stage)
    save_record(record)

    def timed_out():
        record.update(success=False, reason=f"启动初始化超时（{stage}），本轮停止。")
        save_record(record)
        try:
            print(record["reason"], file=sys.stderr, flush=True)
        except Exception:
            pass
        # This is the owned prerequisite process, with no daily tasks queued.
        # Native destructors can block on the same job; leave the game untouched.
        os._exit(1)

    timer = Timer(30, timed_out)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def focus_window(hwnd):
    """Activate once at startup, then verify without repeatedly stealing focus."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    if not user32.IsWindow(hwnd):
        return False
    if user32.GetForegroundWindow() == hwnd and not user32.IsIconic(hwnd):
        return True

    current_thread = kernel32.GetCurrentThreadId()

    def activate():
        foreground_thread = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
        target_thread = user32.GetWindowThreadProcessId(hwnd, None)
        attached = []
        try:
            # The helper is launched in the background. Share the foreground input
            # queue during activation so Windows can grant it foreground access.
            for thread in dict.fromkeys((foreground_thread, target_thread)):
                if thread and thread != current_thread and user32.AttachThreadInput(current_thread, thread, True):
                    attached.append(thread)
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE; preserve maximized windows.
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            for thread in reversed(attached):
                user32.AttachThreadInput(current_thread, thread, False)

    activate()
    deadline, stable_since, last_attempt = time.monotonic()+3, None, time.monotonic()
    while time.monotonic() < deadline:
        if not user32.IsWindow(hwnd):
            return False
        now = time.monotonic()
        if user32.GetForegroundWindow() == hwnd and not user32.IsIconic(hwnd):
            stable_since = now if stable_since is None else stable_since
            if now-stable_since >= .15:
                return True
        else:
            stable_since = None
            if now-last_attempt >= .5:
                activate()
                last_attempt = now
        time.sleep(.05)
    return False


def game_window():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetClientRect.restype = wintypes.BOOL
    found = []

    @callback_type
    def visit(hwnd, _):
        title = ctypes.create_unicode_buffer(257)
        class_name = ctypes.create_unicode_buffer(257)
        if (user32.IsWindowVisible(hwnd)
                and user32.GetClassNameW(hwnd, class_name, len(class_name))
                and class_name.value == "UnrealWindow"
                and user32.GetWindowTextW(hwnd, title, len(title))
                and re.fullmatch(r"\s*(Infinity\s*Nikki|无限暖暖|無限暖暖)\s*", title.value)):
            rect = wintypes.RECT()
            if user32.IsIconic(hwnd):
                # Minimized Unreal windows may report an empty client area.
                found.append(int(hwnd))
            elif user32.GetClientRect(hwnd, ctypes.byref(rect)):
                width, height = rect.right-rect.left, rect.bottom-rect.top
                if width >= 640 and height >= 360:
                    found.append(int(hwnd))
        return True

    if not user32.EnumWindows(visit, 0):
        raise OSError("无法枚举游戏窗口。")
    return found[0] if found else None


_TH32CS_SNAPPROCESS = 0x00000002
_PROGRAM_NAMES = frozenset(name.lower() for name in PROGRAMS)


class _ProcessEntry32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def running_game_pids() -> set[int] | None:
    """Return PIDs of running Infinity Nikki bootstrapper/client processes, or None on error."""
    if os.name != "nt":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    invalid_handle = wintypes.HANDLE(-1).value
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == invalid_handle:
        return None
    pids: set[int] = set()
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                exe_name = entry.szExeFile.lower()
                if exe_name in _PROGRAM_NAMES:
                    pids.add(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)
    return pids


def _find_direct_exe_under(folder: Path) -> Path | None:
    """Locate InfinityNikki.exe under a launcher root or game install directory."""
    if not folder or not folder.is_dir():
        return None
    direct_candidates = [
        folder / "InfinityNikki.exe",
        folder / "InfinityNikki" / "InfinityNikki.exe",
        folder / "InfinityNikkiGlobal" / "InfinityNikki.exe",
        folder / "InfinityNikkiBili" / "InfinityNikki.exe",
    ]
    for candidate in direct_candidates:
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            pass
    try:
        for child in folder.iterdir():
            if not child.is_dir():
                continue
            candidate = child / "InfinityNikki.exe"
            if candidate.is_file() and (child / "X6Game").is_dir():
                return candidate.resolve()
    except OSError:
        pass
    return None


def _iter_official_installs():
    """Yield (launcher_exe | None, game_dir | None) from official registry and config.ini."""
    import winreg

    local_app_data = Path(os.environ.get("LOCALAPPDATA", ""))
    for launcher_name in LAUNCHER_INSTALL_NAMES:
        reg_launcher = None
        reg_key = rf"Software\{launcher_name}"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_key) as key:
                folder = Path(winreg.QueryValueEx(key, "")[0])
                candidate = folder / "launcher.exe"
                if candidate.is_file():
                    reg_launcher = candidate.resolve()
        except OSError:
            pass

        cfg_game_dir = None
        cfg_launcher = None
        config_path = local_app_data / launcher_name / "config.ini"
        if config_path.is_file():
            config = configparser.ConfigParser(interpolation=None)
            try:
                config.read(config_path, encoding="utf-8-sig")
            except configparser.Error:
                config = None
            if config is not None:
                directory = config.get("Download", "gameDir", fallback="").strip().strip('"')
                if directory:
                    folder = Path(directory)
                    if folder.is_dir():
                        cfg_game_dir = folder.resolve()
                    for base in (folder, folder.parent):
                        candidate = base / "launcher.exe"
                        if candidate.is_file():
                            cfg_launcher = candidate.resolve()
                            break

        launcher = reg_launcher or cfg_launcher
        if launcher is not None or cfg_game_dir is not None:
            yield launcher, cfg_game_dir


def _find_steam_direct_exe() -> Path | None:
    """Fallback discovery for Steam installs when no official launcher is registered."""
    import winreg

    steam_roots = []
    for key_path, value_name in (
        (r"Software\Valve\Steam", "SteamPath"),
        (r"Software\Valve\Steam", "SteamExe"),
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                raw = winreg.QueryValueEx(key, value_name)[0]
                if raw:
                    p = Path(raw)
                    root = p.parent if p.suffix.lower() == ".exe" else p
                    if root.is_dir():
                        steam_roots.append(root.resolve())
        except OSError:
            pass

    libraries = []
    seen = set()

    def add_lib(path: Path):
        try:
            resolved = path.resolve()
            key = str(resolved).lower()
            if key not in seen and resolved.is_dir():
                seen.add(key)
                libraries.append(resolved)
        except OSError:
            pass

    for root in steam_roots:
        add_lib(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            try:
                text = vdf.read_text(encoding="utf-8", errors="ignore")
                for match in re.finditer(r'"path"\s+"([^"]+)"', text):
                    add_lib(Path(match.group(1).replace("\\\\", "\\")))
            except OSError:
                pass

    for lib in libraries:
        for game_folder in ("Infinity Nikki", "InfinityNikki", "InfinityNikkiGlobal"):
            found = _find_direct_exe_under(lib / "steamapps" / "common" / game_folder)
            if found is not None:
                return found
    return None


def resolve_launch_targets(value) -> LaunchTargets:
    """Resolve both official launcher.exe and direct InfinityNikki.exe for one install."""
    if value:
        path = Path(os.path.expandvars(value.strip().strip('"'))).expanduser()
        if not path.is_file():
            raise ValueError("找不到填写的启动程序，请重新选择 launcher.exe 或 InfinityNikki.exe，或留空自动查找。")
        resolved = path.resolve()
        low_name = resolved.name.lower()
        if low_name == "launcher.exe":
            direct = None
            for inst_launcher, inst_game_dir in _iter_official_installs():
                if inst_launcher is not None and inst_launcher == resolved and inst_game_dir is not None:
                    direct = _find_direct_exe_under(inst_game_dir)
                    if direct is not None:
                        break
            if direct is None:
                direct = _find_direct_exe_under(resolved.parent)
            return LaunchTargets(launcher=resolved, direct_exe=direct)

        if low_name in {name.lower() for name in PROGRAMS}:
            direct = resolved if low_name == "infinitynikki.exe" else None
            launcher = None
            for folder in resolved.parents:
                if direct is None:
                    cand_direct = folder / "InfinityNikki.exe"
                    if cand_direct.is_file():
                        direct = cand_direct.resolve()
                if launcher is None:
                    cand_launcher = folder / "launcher.exe"
                    if cand_launcher.is_file():
                        launcher = cand_launcher.resolve()
                if direct is not None and launcher is not None:
                    break
            if launcher is None:
                for inst_launcher, inst_game_dir in _iter_official_installs():
                    if inst_launcher is not None and inst_game_dir is not None:
                        try:
                            if resolved.is_relative_to(inst_game_dir):
                                launcher = inst_launcher
                                break
                        except ValueError:
                            pass
            return LaunchTargets(launcher=launcher, direct_exe=direct)

        raise ValueError("请选择官方启动器 launcher.exe 或游戏引导程序 InfinityNikki.exe。")

    first_launcher = None
    first_direct = None
    for inst_launcher, inst_game_dir in _iter_official_installs():
        direct = _find_direct_exe_under(inst_game_dir) if inst_game_dir is not None else None
        if direct is None and inst_launcher is not None:
            direct = _find_direct_exe_under(inst_launcher.parent)
        if inst_launcher is not None and direct is not None:
            return LaunchTargets(launcher=inst_launcher, direct_exe=direct)
        if first_launcher is None and inst_launcher is not None:
            first_launcher = inst_launcher
        if first_direct is None and direct is not None:
            first_direct = direct

    if first_launcher is not None or first_direct is not None:
        return LaunchTargets(launcher=first_launcher, direct_exe=first_direct)

    steam_direct = _find_steam_direct_exe()
    if steam_direct is not None:
        return LaunchTargets(launcher=None, direct_exe=steam_direct)

    raise ValueError("未找到官方启动器或游戏程序，请在启动游戏任务中选择 launcher.exe 或 InfinityNikki.exe。")


def resolve_program(value):
    """Accept the official launcher, including migration from old client paths."""
    targets = resolve_launch_targets(value)
    if targets.launcher is not None:
        return targets.launcher
    raise ValueError("未找到官方启动器，请在启动游戏任务中选择 launcher.exe。")


LAUNCHER_MODAL_ROI_REL = (0.32, 0.20, 0.38, 0.60)
LAUNCHER_CLICK_COOLDOWN = {
    "start": 8.0,
    "update": 8.0,
    "launcher_update_prompt": 5.0,
    "launcher_update_restart": 5.0,
}
LAUNCHER_RESTART_EXIT_GRACE = 12.0
MAX_LAUNCHER_RESTARTS = 3
MAX_LAUNCHER_CONNECT_RETRIES = 6

_LAUNCHER_MODAL_PUNCT_RE = re.compile(r"[\s,，。.:：!！?？;；\-—_()（）\[\]【】]+")
_LAUNCHER_MODAL_ERROR_RE = re.compile(r"(失败|失敗|错误|錯誤|异常|異常|无法|無法|failed|error)")
_LAUNCHER_RESTART_CONTEXT_RE = re.compile(
    r"(版本升级成功|版本升級成功|升级成功|升級成功|更新成功|更新完成|"
    r"即将重启|即將重啟|即将重新启动|即將重新啟動|重启客户端|重啟客戶端|重启启动器|重啟啟動器|"
    r"upgradesuccess|updatesuccess|updatecomplete|restartclient|restartlauncher|abouttorestart|willrestart)"
)
_LAUNCHER_RESTART_BUTTON_RE = re.compile(
    r"^(确定|確定|确认|確認|立即重启|立即重啟|重启|重啟|ok|confirm|restart|restartnow)$"
)
_LAUNCHER_PROMPT_CONTEXT_RE = re.compile(
    r"(有新版本|发现新版本|發現新版本|检测到新版本|檢測到新版本|版本更新说明|版本更新說明|当前版本|當前版本|"
    r"软件更新|軟體更新|启动器更新|啟動器更新|客户端更新|客戶端更新|"
    r"newversion|updateavailable|softwareupdate|launcherupdate)"
)
_LAUNCHER_PROMPT_BUTTON_RE = re.compile(
    r"^(立即更新|立即升级|立即升級|马上更新|馬上更新|现在更新|現在更新|开始更新|開始更新|updatenow)$"
)
_LAUNCHER_UPDATE_HEADER_RE = re.compile(
    r"(软件更新|軟體更新|启动器更新|啟動器更新|客户端更新|客戶端更新|softwareupdate|launcherupdate)"
)
_LAUNCHER_UPDATING_ACTIVE_RE = re.compile(
    r"(正在更新|更新中|正在下载|正在下載|下载中|下載中|正在安装|正在安裝|安装中|安裝中|"
    r"正在解压|正在解壓|解压中|解壓中|正在校验|正在校驗|updating|downloading|installing|extracting)"
)
_LAUNCHER_UPDATING_CUE_RE = re.compile(r"(请稍候|請稍候|请稍等|請稍等|pleasewait)")
_LAUNCHER_PERCENT_RE = re.compile(r"^\d{1,3}%$")


def _normalize_modal_text(text: str) -> str:
    return _LAUNCHER_MODAL_PUNCT_RE.sub("", text).lower()


def classify_launcher_modal(items, *, min_score: float = 0.6):
    """Classify center launcher self-update modals from OCR results.

    Returns ``(state, box)`` for:
    - ``("launcher_update_restart", confirm_box)``: upgrade succeeded / restart prompt
    - ``("launcher_update_prompt", update_box)``: new launcher version prompt
    - ``("launcher_updating", None)``: launcher self-update in progress (wait only)
    or ``None`` when no launcher self-update modal is present.
    """
    parsed = []
    for item in items or ():
        if isinstance(item, tuple):
            text, box, score = item
        else:
            text = getattr(item, "text", "")
            box = getattr(item, "box", None)
            score = getattr(item, "score", 1.0)
        if not text or not box or len(box) < 4:
            continue
        if score is not None and float(score) < min_score:
            continue
        compact = _normalize_modal_text(str(text))
        if not compact:
            continue
        box_tuple = tuple(int(v) for v in box[:4])
        cy = box_tuple[1] + box_tuple[3] / 2.0
        cx = box_tuple[0] + box_tuple[2] / 2.0
        parsed.append((compact, box_tuple, cx, cy))

    if not parsed:
        return None

    has_error = any(_LAUNCHER_MODAL_ERROR_RE.search(c) for c, _, _, _ in parsed)

    # Priority 1: Upgrade succeeded / restart required modal ("版本升级成功,即将重启客户端" + "确定").
    restart_ctx = [cy for c, _, _, cy in parsed if _LAUNCHER_RESTART_CONTEXT_RE.search(c)]
    if restart_ctx and not has_error:
        min_ctx_cy = min(restart_ctx)
        confirm_btns = [
            (cy, cx, box)
            for c, box, cx, cy in parsed
            if _LAUNCHER_RESTART_BUTTON_RE.fullmatch(c) and cy > min_ctx_cy
        ]
        if confirm_btns:
            return "launcher_update_restart", max(confirm_btns)[2]
        # Never fall through to click Start Game behind a restart-pending modal.
        return "launcher_updating", None

    # Priority 2: New launcher version modal ("有新版本" + "立即更新", never clicking "退出").
    prompt_ctx = [cy for c, _, _, cy in parsed if _LAUNCHER_PROMPT_CONTEXT_RE.search(c)]
    if prompt_ctx:
        min_ctx_cy = min(prompt_ctx)
        update_btns = [
            (cy, cx, box)
            for c, box, cx, cy in parsed
            if _LAUNCHER_PROMPT_BUTTON_RE.fullmatch(c) and cy > min_ctx_cy
        ]
        if update_btns:
            return "launcher_update_prompt", max(update_btns)[2]

    # Priority 3: Self-update progress modal ("软件更新" + "正在更新中，请稍候" + "%").
    if not has_error:
        has_header = any(_LAUNCHER_UPDATE_HEADER_RE.search(c) for c, _, _, _ in parsed)
        has_active = any(_LAUNCHER_UPDATING_ACTIVE_RE.search(c) for c, _, _, _ in parsed)
        has_cue = any(_LAUNCHER_UPDATING_CUE_RE.search(c) for c, _, _, _ in parsed)
        has_percent = any(_LAUNCHER_PERCENT_RE.fullmatch(c) for c, _, _, _ in parsed)
        if (has_active and (has_header or has_cue or has_percent)) or (has_header and (has_cue or has_percent)):
            return "launcher_updating", None

    return None


class LauncherWindows:
    def __init__(self, folder):
        self.folder = folder.resolve()
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.user32.EnumWindows.argtypes = [self.callback_type, wintypes.LPARAM]
        self.user32.EnumWindows.restype = wintypes.BOOL
        self.user32.IsWindow.argtypes = [wintypes.HWND]
        self.user32.IsWindow.restype = wintypes.BOOL
        self.user32.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user32.IsWindowVisible.restype = wintypes.BOOL
        self.user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        self.user32.GetClientRect.restype = wintypes.BOOL
        self.user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user32.SetForegroundWindow.restype = wintypes.BOOL
        self.user32.IsIconic.argtypes = [wintypes.HWND]
        self.user32.IsIconic.restype = wintypes.BOOL
        self.kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel32.OpenProcess.restype = wintypes.HANDLE
        self.kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel32.CloseHandle.restype = wintypes.BOOL

    def find(self):
        found = []

        @self.callback_type
        def visit(hwnd, _):
            rect = wintypes.RECT()
            if not (self.user32.IsWindowVisible(hwnd) and self.user32.GetClientRect(hwnd, ctypes.byref(rect))):
                return True
            width, height = rect.right-rect.left, rect.bottom-rect.top
            if width < 640 or height < 360:
                return True
            pid = wintypes.DWORD()
            self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            process = self.kernel32.OpenProcess(0x1000, False, pid.value)
            if process:
                try:
                    name, length = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
                    if self.kernel32.QueryFullProcessImageNameW(process, 0, name, ctypes.byref(length)):
                        path = Path(name.value)
                        if (path.name.lower() in {"xstarter.exe", "launcher.exe"}
                                and path.is_relative_to(self.folder)):
                            found.append((width*height, int(hwnd)))
                finally:
                    self.kernel32.CloseHandle(process)
            return True

        if not self.user32.EnumWindows(visit, 0):
            raise OSError("无法查找官方启动器窗口。")
        return max(found)[1] if found else None

    def foreground(self, hwnd):
        return self.user32.GetForegroundWindow() == hwnd and not self.user32.IsIconic(hwnd)

    def focus(self, hwnd):
        if not focus_window(hwnd):
            raise RuntimeError("未能自动将官方启动器切到前台，请检查窗口状态和权限后重试。")


class LauncherRuntime:
    """A separate Maa session because the game controller does not exist yet."""

    def __init__(self, windows, hwnd):
        from maa.controller import Win32Controller
        from maa.define import MaaWin32InputMethodEnum, MaaWin32ScreencapMethodEnum
        from maa.resource import Resource
        from maa.tasker import Tasker
        self.windows, self.hwnd = windows, hwnd
        self.image = None
        self.resource = Resource()
        # DirectML OCR can initialize in a corrupted state during launcher startup and
        # emit "_ _" for every detected box; CPU inference is fast and deterministic.
        self.resource.use_cpu()
        if not self.resource.post_bundle(ROOT / "resource").wait().succeeded:
            raise RuntimeError("无法加载启动器识别所需的项目资源。")
        self.controller = Win32Controller(
            hwnd, MaaWin32ScreencapMethodEnum.PrintWindow,
            MaaWin32InputMethodEnum.Seize, MaaWin32InputMethodEnum.Seize)
        self.controller.set_screenshot_target_long_side(1280)
        if not self.controller.post_connection().wait().succeeded:
            raise RuntimeError("无法连接官方启动器窗口。")
        self.tasker = Tasker()
        if not self.tasker.bind(self.resource, self.controller):
            raise RuntimeError("无法建立官方启动器识别会话。")

    def close(self):
        tasker = getattr(self, "tasker", None)
        if tasker is not None:
            try:
                tasker.post_stop().wait()
            except Exception:
                pass
        self.tasker = None
        self.controller = None
        self.resource = None

    def _detect_modal(self, width: int, height: int):
        from maa.pipeline import JOCR
        rx, ry, rw, rh = LAUNCHER_MODAL_ROI_REL
        modal_roi = (int(width * rx), int(height * ry), int(width * rw), int(height * rh))
        job = self.tasker.post_recognition("OCR", JOCR(roi=modal_roi, threshold=.5), self.image)
        detail = job.wait().get()
        if not detail or not detail.nodes:
            return None
        recognition = detail.nodes[-1].recognition
        if not recognition or not recognition.all_results:
            return None
        return classify_launcher_modal(recognition.all_results)

    def button(self, *, require_foreground=True):
        from maa.pipeline import JOCR
        if require_foreground and not self.windows.foreground(self.hwnd):
            return None
        if not require_foreground and (
            not self.windows.user32.IsWindow(self.hwnd) or self.windows.user32.IsIconic(self.hwnd)
        ):
            return None
        captured = self.controller.post_screencap().wait()
        if not captured.succeeded:
            return None
        self.image = captured.get()
        if self.image is None or (require_foreground and not self.windows.foreground(self.hwnd)):
            return None
        height, width = self.image.shape[:2]
        # Check center self-update modals first because Start/Update Game remains
        # visible in the lower-right corner behind modal overlays.
        modal = self._detect_modal(width, height)
        if modal is not None:
            return modal
        # Only the lower-right game button area, excluding top-bar launcher updates.
        roi = (width//2, height*3//4, width-width//2, height-height*3//4)
        job = self.tasker.post_recognition("OCR", JOCR(
            roi=roi, expected=[r"^\s*(启动(游戏)?|啟動(遊戲)?|开始游戏|更新(游戏)?|游戏更新|更新遊戲|遊戲更新|运行中|運行中|[Ss][Tt][Aa][Rr][Tt]( [Gg][Aa][Mm][Ee])?|[Uu][Pp][Dd][Aa][Tt][Ee]( [Gg][Aa][Mm][Ee])?|[Rr][Uu][Nn][Nn][Ii][Nn][Gg])\s*$"],
            threshold=.6), self.image)
        detail = job.wait().get()
        if not detail or not detail.nodes:
            return None
        recognition = detail.nodes[-1].recognition
        if not recognition or not recognition.hit or recognition.best_result is None:
            return None
        text = re.sub(r"\s+", "", recognition.best_result.text).lower()
        state = ("update" if "更新" in text or "update" in text
                 else "running" if "运行" in text or "運行" in text or "running" in text
                 else "start")
        return state, recognition.box

    def _background_click(self, box) -> bool:
        if self.image is None or not self.windows.user32.IsWindow(self.hwnd) or self.windows.user32.IsIconic(self.hwnd):
            return False
        cap_h, cap_w = self.image.shape[:2]
        if cap_w <= 0 or cap_h <= 0:
            return False
        u32 = self.windows.user32
        u32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        u32.ClientToScreen.restype = wintypes.BOOL
        u32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
        ]
        u32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
        rect = wintypes.RECT()
        if not u32.GetClientRect(self.hwnd, ctypes.byref(rect)):
            return False
        cw, ch = rect.right - rect.left, rect.bottom - rect.top
        if cw <= 0 or ch <= 0:
            return False
        cx = max(0, min(cw - 1, round((box[0] + box[2] / 2) * cw / cap_w)))
        cy = max(0, min(ch - 1, round((box[1] + box[3] / 2) * ch / cap_h)))
        pt = wintypes.POINT(cx, cy)
        if not u32.ClientToScreen(self.hwnd, ctypes.byref(pt)):
            return False
        lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
        res_out = ctypes.c_size_t(0)
        u32.SendMessageTimeoutW(self.hwnd, 0x0006, 1, 0, 0x0002, 500, ctypes.byref(res_out))

        from mouse_guard import guarded_borrowed_cursor

        sx, sy = int(pt.x), int(pt.y)
        with guarded_borrowed_cursor(
            sx,
            sy,
            enabled=True,
            ready=lambda: bool(u32.IsWindow(self.hwnd) and not u32.IsIconic(self.hwnd)),
            lease_ms=450,
            clip_rect=(sx, sy, sx + 1, sy + 1),
        ) as lease:
            if not lease:
                return False
            time.sleep(0.01)
            u32.SendMessageTimeoutW(self.hwnd, 0x0200, 0, lparam, 0x0002, 500, ctypes.byref(res_out))
            time.sleep(0.02)
            ok = u32.SendMessageTimeoutW(self.hwnd, 0x0201, 0x0001, lparam, 0x0002, 500, ctypes.byref(res_out)) != 0
            time.sleep(0.05)
            u32.SendMessageTimeoutW(self.hwnd, 0x0202, 0, lparam, 0x0002, 500, ctypes.byref(res_out))
            return ok

    def action(self, state, box, *, background=False):
        from maa.pipeline import JClick
        if not box:
            return False
        if background and not self.windows.foreground(self.hwnd):
            return self._background_click(box)
        if not self.windows.foreground(self.hwnd):
            return False
        point = (box[0]+box[2]//2, box[1]+box[3]//2, 1, 1)
        # Use a window-bound Maa click, and guard focus again after mouse movement.
        if not self.controller.post_touch_move(point[0], point[1]).wait().succeeded:
            return False
        time.sleep(.15)
        if not self.windows.foreground(self.hwnd):
            return False
        current = self.button()
        if not current or current[0] != state or not current[1]:
            return False
        box = current[1]
        point = (box[0]+box[2]//2, box[1]+box[3]//2, 1, 1)
        if not self.windows.foreground(self.hwnd):
            return False
        return self.tasker.post_action("Click", JClick(target=point)).wait().succeeded


def launch_game(program, timeout, record, *, background=False):
    os.environ["MAAFW_BINARY_PATH"] = str(ROOT / "maafw")
    from maa.library import Library
    from maa.tasker import Tasker
    Library.open(ROOT / "maafw")
    Tasker.set_log_dir(str(logs_dir(ROOT) / "startup/framework"))
    Tasker.set_save_on_error(False)
    windows = LauncherWindows(program.parent)
    hwnd = windows.find()
    if not hwnd:
        os.startfile(str(program), cwd=str(program.parent))
    record["stage"] = "wait_launcher"
    save_record(record)
    runtime, remaining = None, float(timeout)
    last_image = None
    last_tick = time.monotonic()
    clicks = {key: 0 for key in LAUNCHER_CLICK_COOLDOWN}
    attempt_clicks = {key: 0 for key in LAUNCHER_CLICK_COOLDOWN}
    last_click = {key: -float("inf") for key in LAUNCHER_CLICK_COOLDOWN}
    paused = False
    restarting_from_hwnd = None
    restart_clicked_at = None
    restart_window_disappeared = False
    saw_launcher_updating = False
    updating_window_disappeared = False
    launcher_restarts = 0
    connect_hwnd = None
    connect_failures = 0

    def drop_runtime():
        nonlocal runtime, last_image
        if runtime is not None:
            if runtime.image is not None:
                last_image = runtime.image
            runtime.close()
            runtime = None

    def set_stage(stage: str):
        if record.get("stage") != stage:
            record["stage"] = stage
            save_record(record)

    def reset_attempt_budgets():
        for key in attempt_clicks:
            attempt_clicks[key] = 0
            last_click[key] = -float("inf")

    def consume_elapsed(active: bool):
        nonlocal remaining, last_tick, paused
        now = time.monotonic()
        # Do not consume the active timeout or click when paused outside the active state.
        if not paused and active:
            remaining -= now - last_tick
        last_tick = now
        return now

    try:
        while remaining > 0:
            game_hwnd = game_window()
            if game_hwnd:
                record.update(success=True, stage="game_window", clicks=clicks,
                              launcher_restarts=launcher_restarts,
                              game_hwnd=game_hwnd, game_class="UnrealWindow",
                              remaining_seconds=max(0, remaining))
                save_record(record)
                return
            hwnd = windows.find()
            if runtime is not None and (
                not hwnd or hwnd != runtime.hwnd or not windows.user32.IsWindow(runtime.hwnd)
            ):
                # Old launcher window closed or switched (e.g. self-update restart);
                # drop the session immediately so even a recycled HWND reattaches cleanly.
                drop_runtime()
            if restarting_from_hwnd is not None and (
                not hwnd or not windows.user32.IsWindow(restarting_from_hwnd)
            ):
                restart_window_disappeared = True
                set_stage("launcher_restarting")
            elif saw_launcher_updating and not hwnd:
                updating_window_disappeared = True
                set_stage("launcher_restarting")
            if hwnd and runtime is None:
                ready_win = ensure_unminimized(hwnd) if background else focus_window(hwnd)
                if not ready_win:
                    if not windows.user32.IsWindow(hwnd):
                        drop_runtime()
                        consume_elapsed(True)
                        time.sleep(.25)
                        continue
                    raise RuntimeError("未能准备官方启动器窗口，请检查窗口最小化状态和权限后重试。")
                if connect_hwnd != hwnd:
                    connect_hwnd = hwnd
                    connect_failures = 0
                try:
                    with startup_step(record, "connect_launcher"):
                        runtime = LauncherRuntime(windows, hwnd)
                    connect_failures = 0
                except RuntimeError:
                    if not windows.user32.IsWindow(hwnd):
                        drop_runtime()
                        consume_elapsed(True)
                        time.sleep(.25)
                        continue
                    connect_failures += 1
                    if connect_failures < MAX_LAUNCHER_CONNECT_RETRIES:
                        drop_runtime()
                        consume_elapsed(True)
                        time.sleep(.5)
                        continue
                    raise
                if restarting_from_hwnd is not None and (
                    restart_window_disappeared or hwnd != restarting_from_hwnd
                ):
                    launcher_restarts += 1
                    record["launcher_restarts"] = launcher_restarts
                    restarting_from_hwnd = None
                    restart_clicked_at = None
                    restart_window_disappeared = False
                    saw_launcher_updating = False
                    updating_window_disappeared = False
                    reset_attempt_budgets()
                elif updating_window_disappeared:
                    # Launcher closed and relaunched on its own while updating.
                    launcher_restarts += 1
                    record["launcher_restarts"] = launcher_restarts
                    saw_launcher_updating = False
                    updating_window_disappeared = False
                    reset_attempt_budgets()
                record["stage"] = (
                    "launcher_restarting" if restarting_from_hwnd is not None else "launcher_button"
                )
                save_record(record)
            active_ok = (
                bool(hwnd and windows.user32.IsWindow(hwnd) and not windows.user32.IsIconic(hwnd))
                if background
                else bool(hwnd and windows.foreground(hwnd))
            )
            now = consume_elapsed(not hwnd or active_ok)
            paused = bool(hwnd and not active_ok)
            if runtime and hwnd and active_ok:
                button = runtime.button(require_foreground=not background)
                if runtime.image is not None:
                    last_image = runtime.image
                if button:
                    state, box = button
                    record["button"] = state
                    if state == "launcher_updating":
                        saw_launcher_updating = True
                        set_stage("launcher_updating")
                    elif state == "launcher_update_restart":
                        if launcher_restarts >= MAX_LAUNCHER_RESTARTS:
                            raise RuntimeError("官方启动器多次更新重启后仍未恢复正常，请手动检查启动器。")
                        saw_launcher_updating = True
                        set_stage("launcher_restarting")
                    elif state == "launcher_update_prompt":
                        saw_launcher_updating = True
                        set_stage("launcher_updating")
                    elif restarting_from_hwnd == hwnd and not restart_window_disappeared:
                        # After clicking 确定, the modal may disappear slightly before the old
                        # launcher process exits. Suppress clicks on the underlying Start/Update
                        # button during this short grace window so it can finish restarting.
                        if restart_clicked_at is not None and now - restart_clicked_at < LAUNCHER_RESTART_EXIT_GRACE:
                            set_stage("launcher_restarting")
                            time.sleep(.25)
                            continue
                        restarting_from_hwnd = None
                        restart_clicked_at = None
                        saw_launcher_updating = False
                        updating_window_disappeared = False
                        reset_attempt_budgets()
                        set_stage("updating" if state == "update" else "wait_game")
                    else:
                        set_stage("updating" if state == "update" else "wait_game")

                    # Clickable states are debounced; progress/running states are never clicked.
                    cooldown = LAUNCHER_CLICK_COOLDOWN.get(state)
                    if cooldown is not None and now - last_click[state] >= cooldown:
                        if attempt_clicks[state] < 3:
                            use_bg = background and attempt_clicks[state] == 0
                            if not use_bg and not windows.foreground(hwnd):
                                focus_window(hwnd)
                            clicked = runtime.action(state, box, background=use_bg)
                            if clicked or (
                                state == "launcher_update_restart"
                                and not windows.user32.IsWindow(hwnd)
                            ):
                                clicks[state] += 1
                                attempt_clicks[state] += 1
                                last_click[state] = now
                                if state == "launcher_update_restart":
                                    restarting_from_hwnd = hwnd
                                    restart_clicked_at = now
                                    restart_window_disappeared = not windows.user32.IsWindow(hwnd)
                                    set_stage("launcher_restarting")
            time.sleep(.25)
    finally:
        drop_runtime()
    record["clicks"] = clicks
    record["launcher_restarts"] = launcher_restarts
    if last_image is not None:
        from diagnostics import save_image
        folder = logs_dir(ROOT) / "startup"
        folder.mkdir(parents=True, exist_ok=True)
        name = datetime.now().strftime("%Y%m%d-%H%M%S-%f")+"-launcher.png"
        save_image(folder / name, last_image, full_frame=False)
        record["screenshot"] = "logs/startup/"+name
    if restarting_from_hwnd is not None:
        raise RuntimeError("等待官方启动器更新重启超时，请检查启动器状态；记录见 logs/startup。")
    raise RuntimeError("等待官方启动器更新或启动游戏超时，请检查启动器提示；记录见 logs/startup。")


def _connect_game_controller(hwnd, background: bool):
    from maa.controller import Win32Controller
    from maa.define import MaaWin32InputMethodEnum, MaaWin32ScreencapMethodEnum
    if background:
        try:
            ctypes.WinDLL("combase").RoInitialize(1)
        except Exception:
            pass
        methods = (
            ("FramePool", MaaWin32ScreencapMethodEnum.FramePool),
            ("PrintWindow", MaaWin32ScreencapMethodEnum.PrintWindow),
            ("ScreenDC", MaaWin32ScreencapMethodEnum.ScreenDC),
        )
    else:
        methods = (("ScreenDC", MaaWin32ScreencapMethodEnum.ScreenDC),)
    for name, method in methods:
        ctrl = Win32Controller(
            hwnd, method,
            MaaWin32InputMethodEnum.Seize, MaaWin32InputMethodEnum.Seize,
        )
        ctrl.set_screenshot_target_short_side(720)
        if ctrl.post_connection().wait().succeeded:
            return ctrl, name
    raise RuntimeError("无法连接进入游戏所需的窗口。")


def _warn_if_launch_resolution_exceeds_work_area(
    hwnd: int,
    resolution: tuple[int, int] | None,
    *,
    auto_adjust_enabled: bool,
) -> None:
    """Log an actionable hint if a requested windowed size exceeds the monitor work area."""
    if resolution is None or auto_adjust_enabled or not hwnd:
        return
    try:
        from tall_window import _monitor_info, _per_monitor_dpi, _user32

        u32 = _user32()
        with _per_monitor_dpi(u32):
            mi = _monitor_info(u32, int(hwnd))
        if mi is None:
            return
        work_w = int(mi.rcWork.right - mi.rcWork.left)
        work_h = int(mi.rcWork.bottom - mi.rcWork.top)
        req_w, req_h = int(resolution[0]), int(resolution[1])
        if work_w > 0 and work_h > 0 and (req_w >= work_w or req_h >= work_h):
            from message_log import write_message

            msg = (
                f"当前启动窗口分辨率 {req_w}×{req_h} 接近或超出显示器可用区域（{work_w}×{work_h}），"
                "且未开启「自动调整游戏分辨率」；若后续出现窗口被任务栏遮挡或尺寸不符，"
                "建议改选更小的 16:9 启动分辨率或在设置中开启「自动调整游戏分辨率」。"
            )
            write_message(msg, msg)
    except Exception:
        pass


def launch_game_direct(
    direct_exe: Path,
    timeout: float,
    record: dict,
    *,
    resolution: tuple[int, int] | None = None,
) -> tuple[str, str | None]:
    """Launch InfinityNikki.exe with -SkipLauncherTokenCheck (and optional 16:9 windowed size).

    Returns ``(status, reason)`` where ``status`` is:
    - ``"ok"``: game window appeared (record updated with game_hwnd & remaining_seconds)
    - ``"cancelled"``: user declined UAC elevation (do not silently retry)
    - ``"exit_nonzero"`` | ``"error"`` | ``"timeout"``: eligible for launcher fallback
    """
    started = time.monotonic()
    cmd = [str(direct_exe), DIRECT_LAUNCH_ARG]
    res_label = None
    if resolution is not None:
        res_w, res_h = int(resolution[0]), int(resolution[1])
        cmd.extend(["-WINDOWED", f"-ResX={res_w}", f"-ResY={res_h}"])
        res_label = f"{res_w}x{res_h}"
    record.update(
        stage="direct_launch",
        launch_method="skip_launcher",
        direct_exe=str(direct_exe),
        applied_launch_resolution=res_label,
    )
    save_record(record)
    try:
        proc = subprocess.Popen(cmd, cwd=str(direct_exe.parent))
    except OSError as error:
        if getattr(error, "winerror", None) == 1223:
            return "cancelled", "已取消启动游戏的权限确认。"
        return "error", f"跳过启动器拉起游戏失败：{error}"

    record["direct_pid"] = proc.pid
    save_record(record)
    wait_limit = min(float(timeout), DIRECT_LAUNCH_WINDOW_TIMEOUT)
    deadline = started + wait_limit
    while time.monotonic() < deadline:
        hwnd = game_window()
        if hwnd:
            elapsed = time.monotonic() - started
            record.update(
                success=True,
                stage="game_window",
                game_hwnd=hwnd,
                game_class="UnrealWindow",
                direct_launch_seconds=round(elapsed, 2),
                remaining_seconds=max(0.0, float(timeout) - elapsed),
            )
            save_record(record)
            return "ok", None
        rc = proc.poll()
        # A zero exit code is normal: InfinityNikki.exe hands off to X6Game-Win64-Shipping.exe
        # and exits ~30-45s before UnrealWindow is created. Only non-zero exits signal failure.
        if rc is not None and rc != 0:
            grace_end = min(deadline, time.monotonic() + 1.5)
            while time.monotonic() < grace_end:
                hwnd = game_window()
                if hwnd:
                    elapsed = time.monotonic() - started
                    record.update(
                        success=True,
                        stage="game_window",
                        game_hwnd=hwnd,
                        game_class="UnrealWindow",
                        direct_launch_seconds=round(elapsed, 2),
                        remaining_seconds=max(0.0, float(timeout) - elapsed),
                    )
                    save_record(record)
                    return "ok", None
                time.sleep(0.25)
            record["direct_exit_code"] = rc
            save_record(record)
            return "exit_nonzero", f"跳过启动器时游戏引导程序异常退出（退出码 {rc}）。"
        time.sleep(0.25)

    elapsed = time.monotonic() - started
    record["remaining_seconds"] = max(0.0, float(timeout) - elapsed)
    save_record(record)
    return "timeout", f"跳过启动器后 {wait_limit:g} 秒内未检测到游戏窗口。"


def _close_direct_window_for_fallback(hwnd: int | None, record: dict) -> None:
    """Close a directly launched game window before handing over to the official launcher."""
    if not hwnd:
        return
    try:
        from game_close import Win32Api, close_connected_game

        api = Win32Api()
        res = close_connected_game(
            api,
            hwnd,
            force_on_timeout=False,
            countdown_seconds=0,
            grace_seconds=12.0,
            window_gone_extra_grace_seconds=10.0,
        )
        record["fallback_close_status"] = res.status
        record["fallback_close_message"] = res.message
        save_record(record)
    except Exception as error:
        record["fallback_close_error"] = f"{type(error).__name__}: {error}"
        save_record(record)


def prepare_game(
    timeout,
    record,
    options=None,
    *,
    direct_exe: Path | None = None,
    direct_resolution: tuple[int, int] | None = None,
    allow_launcher_fallback: bool = False,
):
    """Keep the batch disconnected until hot updates and restarts are complete."""
    os.environ["MAAFW_BINARY_PATH"] = str(ROOT / "maafw")
    from maa.library import Library
    from maa.resource import Resource
    from maa.tasker import Tasker
    from registration import local_registration

    Library.open(ROOT / "maafw")
    Tasker.set_log_dir(str(logs_dir(ROOT) / "startup/framework"))
    Tasker.set_save_on_error(False)
    focus_mode = resolve_focus_lost_mode(options)
    hud_mode = resolve_task_hud_mode(options)
    background = focus_mode == "background"
    remaining = float(record.get("remaining_seconds", timeout))
    restarts = 0
    record.update(success=False, stage="enter_game", focus_mode=focus_mode)
    save_record(record)
    hwnd = game_window()
    while hwnd and remaining >= (1.0 if restarts == 0 else 5.0):
        preparing_at = time.monotonic()
        with startup_step(record, "focus_game"):
            ready_win = ensure_unminimized(hwnd) if background else focus_window(hwnd)
            if not ready_win:
                raise RuntimeError(
                    "游戏窗口处于最小化状态且无法恢复，请取消最小化后重试。"
                    if background
                    else "未能自动将无限暖暖切到前台，请检查窗口状态和权限后重试。"
                )
        with startup_step(record, "load_game_resource"):
            resource = Resource()
            resource.use_cpu()
            if not resource.post_bundle(ROOT / "resource").wait().succeeded:
                raise RuntimeError("无法加载进入游戏所需的资源。")
            with local_registration(resource) as handlers:
                from action import start_game as _start_game
                from action import gameplay as _gameplay
                from action import game_key as _game_key
                from recognition import ui_template as _ui_template
        with startup_step(record, "connect_game"):
            controller, cap_name = _connect_game_controller(hwnd, background)
            record.update(game_hwnd=hwnd, screencap=cap_name)
            tasker = Tasker()
            if not tasker.bind(resource, controller):
                raise RuntimeError("无法建立进入游戏的启动会话。")
        remaining -= time.monotonic()-preparing_at
        if remaining <= 0:
            break
        action = handlers["nikki.start_game"]
        record["stage"] = "enter_game"
        save_record(record)
        try:
            from tall_window import is_auto_adjust_resolution_enabled
            action_timeout = min(900, max(1, math.ceil(remaining)))
            result = tasker.post_task("MaaNikki_StartGame", {
                "MaaNikki_StartGame": {"custom_action_param": {
                    "timeout": action_timeout, "bootstrap": True,
                    "allow_restart": restarts < 3,
                    "already_running": bool(record.get("already_running")) and restarts == 0,
                    "allow_launcher_fallback": bool(allow_launcher_fallback),
                }},
                "MaaNikki_AutoAdjustResolution": {"custom_action_param": {
                    "value": is_auto_adjust_resolution_enabled(options=options),
                }},
                "MaaNikki_FocusLost": {"custom_action_param": {"mode": focus_mode}},
                "MaaNikki_TaskHud": {"custom_action_param": {"mode": hud_mode}},
            }).wait().get()
        finally:
            # A stop requested inside a local callback can complete the task
            # job before the callback returns. Drain the stop queue before the
            # owning Tasker is destroyed, including on failure or restart.
            with startup_step(record, "close_game_session"):
                action.callback_finished.wait()
                tasker.post_stop().wait()
            record["stage"] = "enter_game"
        remaining -= action.elapsed_seconds
        fallback_reason = getattr(action, "launcher_fallback_reason", None)
        if fallback_reason and allow_launcher_fallback:
            raise _LauncherFallbackRequested(fallback_reason, hwnd, max(0.0, remaining))
        if not action.restart_requested:
            if result and result.status.succeeded:
                record.update(success=True, stage="ready", restarts=restarts,
                              game_hwnd=hwnd, game_class="UnrealWindow")
                return
            if getattr(action, "window_closed", False) and restarts < 3 and remaining >= 5.0:
                prev_hwnd = hwnd
                wait_closed_at = time.monotonic()
                rebind_deadline = wait_closed_at + min(5.0, max(0.0, remaining - 2.0))
                rebound_hwnd = None
                while time.monotonic() < rebind_deadline:
                    candidate = game_window()
                    if candidate and candidate != prev_hwnd:
                        rebound_hwnd = candidate
                        break
                    time.sleep(.25)
                if rebound_hwnd:
                    restarts += 1
                    remaining -= time.monotonic() - wait_closed_at
                    del result, tasker, controller, resource, handlers, action
                    hwnd = rebound_hwnd
                    record.update(
                        stage="enter_game",
                        restarts=restarts,
                        previous_game_hwnd=prev_hwnd,
                        game_hwnd=hwnd,
                    )
                    save_record(record)
                    continue
            stop_reason = getattr(action, "stop_reason", None)
            if stop_reason:
                record["message_logged"] = True
                raise RuntimeError(stop_reason)
            raise RuntimeError("尚未完成进入游戏，请检查 logs/startup 中的记录和截图。")

        restarts += 1
        record.update(stage="wait_restart", restarts=restarts, previous_game_hwnd=hwnd)
        save_record(record)
        # The old task has ended. Dispose its controller and rebuild the whole
        # local session on the new HWND; queued daily tasks do not exist yet.
        del result, tasker, controller, resource, handlers, action
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        previous_hwnd, disappeared = hwnd, False
        disappeared_at = None
        no_game_process_since = None
        relaunched_direct = False
        waiting_at = time.monotonic()
        deadline = waiting_at+remaining
        while time.monotonic() < deadline:
            if not disappeared and not user32.IsWindow(previous_hwnd):
                disappeared = True
                disappeared_at = time.monotonic()
            candidate = game_window()
            if candidate and (candidate != previous_hwnd or disappeared):
                hwnd = candidate
                remaining -= time.monotonic()-waiting_at
                record.update(stage="enter_game", game_hwnd=hwnd)
                break
            if direct_exe is not None and disappeared and not relaunched_direct:
                # Never spawn a second direct instance while either the exiting
                # game or a self-relaunched InfinityNikki/X6Game process is alive.
                active_pids = running_game_pids()
                if active_pids is None:
                    no_game_process_since = disappeared_at
                elif active_pids:
                    no_game_process_since = None
                elif no_game_process_since is None:
                    no_game_process_since = time.monotonic()
            if (
                direct_exe is not None
                and disappeared
                and not relaunched_direct
                and no_game_process_since is not None
                and time.monotonic() - no_game_process_since >= DIRECT_RESTART_SELF_RELAUNCH_WAIT
            ):
                # Without the official launcher watching, hot-update restart may exit
                # without re-spawning the game process. Re-launch directly once.
                relaunched_direct = True
                remaining_now = max(0.0, deadline - time.monotonic())
                status, reason = launch_game_direct(
                    direct_exe,
                    remaining_now,
                    record,
                    resolution=direct_resolution,
                )
                if status == "ok":
                    hwnd = record.get("game_hwnd") or game_window()
                    remaining = float(record.get("remaining_seconds", remaining_now))
                    record.update(stage="enter_game", game_hwnd=hwnd)
                    break
                raise RuntimeError(reason or "热更新重启后重新直接启动游戏失败。")
            if not disappeared and time.monotonic()-waiting_at >= 15:
                raise RuntimeError("重启确认后原游戏窗口仍未关闭，请检查游戏提示。")
            time.sleep(.25)
        else:
            raise RuntimeError("等待更新后的游戏窗口超时，请检查游戏是否已自动重启。")
    raise RuntimeError("启动等待时间已用完，请检查游戏更新或登录提示。")


def _main_macos(record):
    """Launch the App Store game; the pretask entry finishes logging in after connecting."""
    from start_game_macos import start
    try:
        save_record(record)
        options = json.loads(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].strip() else {}
        raw_timeout = ((options if isinstance(options, dict) else {}).get("StartGameTimeout") or {}).get("seconds")
        timeout = 900 if raw_timeout in (None, "") else int(raw_timeout)
        if not 30 <= timeout <= 900:
            raise ValueError("启动等待上限应在30至900秒之间。")
        start(timeout, record, save_record)
        return 0
    except (OSError, ValueError, TypeError, RuntimeError) as error:
        record.update(success=False, reason=str(error))
        print(record["reason"], file=sys.stderr, flush=True)
        try:
            from message_log import write_message
            write_message(record["reason"], record["reason"])
        except Exception:
            pass
        return 1
    finally:
        save_record(record)


def main():
    record = {"stage": "launch", "success": False}
    code = 1
    fault_log = None
    try:
        if sys.platform == "darwin":
            return _main_macos(record)
        if os.name != "nt":
            raise RuntimeError("启动游戏任务仅支持 Windows 和 macOS。")
        save_record(record)
        import faulthandler
        fault_log = REPORT.with_suffix(".fault.log").open("w", encoding="utf-8")
        faulthandler.enable(file=fault_log)
        options = json.loads(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].strip() else {}
        if not isinstance(options, dict):
            options = {}
        raw_timeout = (options.get("StartGameTimeout") or {}).get("seconds")
        timeout = (
            900
            if raw_timeout is None or (isinstance(raw_timeout, str) and not raw_timeout.strip())
            else int(raw_timeout)
        )
        if not 30 <= timeout <= 900:
            raise ValueError("启动等待上限应在30至900秒之间。")
        window = game_window()
        mode = resolve_start_game_mode(options)
        fallback_enabled = resolve_launcher_fallback(options)
        launch_resolution = resolve_start_game_resolution(options) if mode == "skip_launcher" else None
        background = resolve_focus_lost_mode(options) == "background"
        record.update(
            requested_mode=mode,
            fallback_enabled=fallback_enabled,
            requested_resolution=(
                f"{launch_resolution[0]}x{launch_resolution[1]}" if launch_resolution else "default"
            ),
        )
        targets = None
        active_direct_exe = None
        fallback_used = False

        if window:
            record.update(success=True, already_running=True, launch_method="already_running",
                          game_hwnd=window, game_class="UnrealWindow")
        else:
            raw_path = (options.get("StartGameProgram") or {}).get("path")
            targets = resolve_launch_targets(raw_path if isinstance(raw_path, str) else "")
            if mode == "skip_launcher":
                if targets.direct_exe is not None:
                    status, reason = launch_game_direct(
                        targets.direct_exe,
                        timeout,
                        record,
                        resolution=launch_resolution,
                    )
                    if status == "ok":
                        active_direct_exe = targets.direct_exe
                        from tall_window import is_auto_adjust_resolution_enabled
                        _warn_if_launch_resolution_exceeds_work_area(
                            record.get("game_hwnd"),
                            launch_resolution,
                            auto_adjust_enabled=is_auto_adjust_resolution_enabled(options=options),
                        )
                    elif status == "cancelled":
                        raise RuntimeError(reason or "已取消启动游戏的权限确认。")
                    elif fallback_enabled and targets.launcher is not None:
                        fallback_used = True
                        record.update(
                            fallback_used=True,
                            fallback_reason=reason,
                            launch_method="launcher_fallback",
                            applied_launch_resolution=None,
                        )
                        save_record(record)
                        remaining = float(record.get("remaining_seconds", timeout))
                        if remaining < 15.0:
                            raise RuntimeError(f"{reason} 剩余启动时间不足，无法继续回退至官方启动器。")
                        launch_game(targets.launcher, remaining, record, background=background)
                    else:
                        hint = (
                            "；如需自动处理，请开启「异常或需大版本更新时自动回退官方启动器」或切回官方启动器模式。"
                            if targets.launcher is not None
                            else "；未找到可用的官方启动器 launcher.exe，无法自动回退。"
                        )
                        raise RuntimeError(f"{reason}{hint}")
                elif fallback_enabled and targets.launcher is not None:
                    fallback_used = True
                    record.update(
                        fallback_used=True,
                        fallback_reason="未找到游戏引导程序 InfinityNikki.exe，已自动回退至官方启动器。",
                        launch_method="launcher_fallback",
                        applied_launch_resolution=None,
                    )
                    save_record(record)
                    launch_game(targets.launcher, timeout, record, background=background)
                else:
                    raise ValueError(
                        "未找到游戏引导程序 InfinityNikki.exe，请重新选择 launcher.exe 或 InfinityNikki.exe，或切换为官方启动器模式。"
                    )
            else:
                if targets.launcher is None:
                    raise ValueError(
                        "未找到官方启动器 launcher.exe；请重新选择 launcher.exe，或将启动方式切换为「跳过启动器直接启动」。"
                    )
                record["launch_method"] = "launcher"
                launch_game(targets.launcher, timeout, record, background=background)

        can_runtime_fallback = bool(
            active_direct_exe is not None
            and not fallback_used
            and fallback_enabled
            and targets is not None
            and targets.launcher is not None
        )
        try:
            prepare_game(
                timeout,
                record,
                options=options,
                direct_exe=active_direct_exe,
                direct_resolution=launch_resolution,
                allow_launcher_fallback=can_runtime_fallback,
            )
        except _LauncherFallbackRequested as req:
            fallback_used = True
            record.update(
                success=False,
                fallback_used=True,
                fallback_reason=req.reason,
                launch_method="launcher_fallback",
                applied_launch_resolution=None,
                stage="fallback_close_game",
                remaining_seconds=req.remaining,
            )
            save_record(record)
            _close_direct_window_for_fallback(req.hwnd, record)
            remaining = max(0.0, req.remaining)
            if remaining < 15.0:
                raise RuntimeError(f"{req.reason}；剩余启动时间不足，请先手动打开官方启动器完成更新。")
            launch_game(targets.launcher, remaining, record, background=background)
            prepare_game(
                remaining,
                record,
                options=options,
                direct_exe=None,
                direct_resolution=None,
                allow_launcher_fallback=False,
            )
        from tall_window import persist_session_16_9_handoff
        persist_session_16_9_handoff()
        code = 0
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError, ImportError, configparser.Error) as error:
        record["success"] = False
        record["reason"] = str(error)
        try:
            print(record["reason"], file=sys.stderr, flush=True)
        except Exception:
            pass
        if not record.get("message_logged"):
            try:
                from message_log import write_message
                write_message(record["reason"], record["reason"])
            except Exception:
                pass
        record.pop("message_logged", None)
    finally:
        if code != 0:
            try:
                from tall_window import restore_session_16_9_windows
                restore_session_16_9_windows()
            except Exception:
                pass
        save_record(record)
        if fault_log is not None:
            faulthandler.disable()
            fault_log.close()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
