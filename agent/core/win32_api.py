"""Shared Win32 ctypes bindings, structures, and window utilities (zero business deps)."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w
import os
import re
import sys
from threading import Lock


# Common Win32 window style & placement constants
GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_MAXIMIZE = 0x01000000
WS_POPUP = 0x80000000
WS_BORDERLESS_MASK = 0x00CF0000
WS_EX_BORDERLESS_MASK = 0x00020301
SW_SHOWNORMAL = 1
SW_SHOWMINIMIZED = 2
SW_SHOWMAXIMIZED = 3
SW_SHOWNOACTIVATE = 4
SW_RESTORE = 9
MONITOR_DEFAULTTONEAREST = 2
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

GAME_WINDOW_CLASS = "UnrealWindow"
GAME_WINDOW_TITLE_RE = re.compile(r"\s*(Infinity\s*Nikki|无限暖暖|無限暖暖)\s*")

# Win32 window procedure type; degrades to c_void_p on non-Windows platforms.
PROC = (
    ctypes.WINFUNCTYPE(ctypes.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
    if hasattr(ctypes, "WINFUNCTYPE")
    else ctypes.c_void_p
)


class POINT(ctypes.Structure):
    _fields_ = [("x", w.LONG), ("y", w.LONG)]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", w.LONG),
        ("top", w.LONG),
        ("right", w.LONG),
        ("bottom", w.LONG),
    ]


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", w.UINT),
        ("flags", w.UINT),
        ("showCmd", w.UINT),
        ("ptMinPosition", POINT),
        ("ptMaxPosition", POINT),
        ("rcNormalPosition", RECT),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", w.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", w.DWORD),
    ]


class MouseEvent(ctypes.Structure):
    _fields_ = [
        ("dx", w.LONG),
        ("dy", w.LONG),
        ("mouseData", w.DWORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("extra", ctypes.c_size_t),
    ]


class InputPayload(ctypes.Union):
    # Windows x64 INPUT's largest member is MOUSEINPUT (32 bytes).
    _fields_ = [("mouse", MouseEvent), ("alignment", ctypes.c_byte * 32)]


class MouseInput(ctypes.Structure):
    _fields_ = [("type", w.DWORD), ("payload", InputPayload)]


class BitmapInfo(ctypes.Structure):
    _fields_ = [
        ("size", w.DWORD),
        ("width", w.LONG),
        ("height", w.LONG),
        ("planes", w.WORD),
        ("bits", w.WORD),
        ("compression", w.DWORD),
        ("image_size", w.DWORD),
        ("x_resolution", w.LONG),
        ("y_resolution", w.LONG),
        ("colors", w.DWORD),
        ("important_colors", w.DWORD),
        ("color_table", w.DWORD),
    ]


class Blend(ctypes.Structure):
    _fields_ = [
        ("operation", w.BYTE),
        ("flags", w.BYTE),
        ("alpha", w.BYTE),
        ("format", w.BYTE),
    ]


class WindowClass(ctypes.Structure):
    _fields_ = [
        ("style", w.UINT),
        ("proc", PROC),
        ("extra", ctypes.c_int),
        ("window_extra", w.INT),
        ("instance", w.HINSTANCE),
        ("icon", w.HICON),
        ("cursor", w.HANDLE),
        ("background", w.HBRUSH),
        ("menu", w.LPCWSTR),
        ("name", w.LPCWSTR),
    ]


class Paint(ctypes.Structure):
    _fields_ = [
        ("dc", w.HDC),
        ("erase", w.BOOL),
        ("rect", w.RECT),
        ("restore", w.BOOL),
        ("update", w.BOOL),
        ("reserved", w.BYTE * 32),
    ]


def bind(library, name: str, result, *args):
    """Bind argtypes and restype on a Win32 ctypes function and return it."""
    function = getattr(library, name)
    function.restype, function.argtypes = result, list(args)
    return function


def checked(result, operation: str):
    """Raise OSError with Win32 last-error code when a Win32 API call returns falsy."""
    if not result:
        raise OSError(f"{operation}失败（Win32={ctypes.get_last_error()}）。")
    return result


def is_game_window_title(title: str) -> bool:
    return bool(GAME_WINDOW_TITLE_RE.fullmatch(title or ""))


_DLL_LOCK = Lock()
_USER32_CACHE: dict[bool, object] = {}
_KERNEL32_CACHE: dict[bool, object] = {}
_GDI32_CACHE: dict[bool, object] = {}


def _configure_user32(u32) -> None:
    u32.IsWindow.argtypes = [w.HWND]
    u32.IsWindow.restype = w.BOOL
    u32.IsIconic.argtypes = [w.HWND]
    u32.IsIconic.restype = w.BOOL
    u32.IsZoomed.argtypes = [w.HWND]
    u32.IsZoomed.restype = w.BOOL
    u32.IsWindowVisible.argtypes = [w.HWND]
    u32.IsWindowVisible.restype = w.BOOL
    u32.IsHungAppWindow.argtypes = [w.HWND]
    u32.IsHungAppWindow.restype = w.BOOL
    u32.GetForegroundWindow.argtypes = []
    u32.GetForegroundWindow.restype = w.HWND
    u32.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
    u32.ShowWindow.restype = w.BOOL
    u32.BringWindowToTop.argtypes = [w.HWND]
    u32.BringWindowToTop.restype = w.BOOL
    u32.SetForegroundWindow.argtypes = [w.HWND]
    u32.SetForegroundWindow.restype = w.BOOL
    u32.GetWindowLongPtrW.argtypes = [w.HWND, ctypes.c_int]
    u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    u32.SetWindowLongPtrW.argtypes = [w.HWND, ctypes.c_int, ctypes.c_ssize_t]
    u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    u32.GetWindowPlacement.argtypes = [w.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
    u32.GetWindowPlacement.restype = w.BOOL
    u32.SetWindowPlacement.argtypes = [w.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
    u32.SetWindowPlacement.restype = w.BOOL
    u32.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(RECT)]
    u32.GetWindowRect.restype = w.BOOL
    u32.GetClientRect.argtypes = [w.HWND, ctypes.POINTER(RECT)]
    u32.GetClientRect.restype = w.BOOL
    u32.ClientToScreen.argtypes = [w.HWND, ctypes.POINTER(POINT)]
    u32.ClientToScreen.restype = w.BOOL
    u32.ScreenToClient.argtypes = [w.HWND, ctypes.POINTER(POINT)]
    u32.ScreenToClient.restype = w.BOOL
    u32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    u32.GetCursorPos.restype = w.BOOL
    u32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    u32.SetCursorPos.restype = w.BOOL
    u32.GetAncestor.argtypes = [w.HWND, w.UINT]
    u32.GetAncestor.restype = w.HWND
    u32.GetLastActivePopup.argtypes = [w.HWND]
    u32.GetLastActivePopup.restype = w.HWND
    u32.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
    u32.GetWindowThreadProcessId.restype = w.DWORD
    u32.AttachThreadInput.argtypes = [w.DWORD, w.DWORD, w.BOOL]
    u32.AttachThreadInput.restype = w.BOOL
    u32.MonitorFromWindow.argtypes = [w.HWND, w.DWORD]
    u32.MonitorFromWindow.restype = w.HMONITOR
    u32.GetMonitorInfoW.argtypes = [w.HMONITOR, ctypes.POINTER(MONITORINFO)]
    u32.GetMonitorInfoW.restype = w.BOOL
    u32.SetWindowPos.argtypes = [
        w.HWND, w.HWND,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        w.UINT,
    ]
    u32.SetWindowPos.restype = w.BOOL
    u32.MapVirtualKeyW.argtypes = [w.UINT, w.UINT]
    u32.MapVirtualKeyW.restype = w.UINT
    u32.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    u32.PostMessageW.restype = w.BOOL
    u32.SendMessageTimeoutW.argtypes = [
        w.HWND, w.UINT, w.WPARAM, w.LPARAM,
        w.UINT, w.UINT, ctypes.POINTER(ctypes.c_size_t),
    ]
    u32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
    u32.GetWindowTextLengthW.argtypes = [w.HWND]
    u32.GetWindowTextLengthW.restype = ctypes.c_int
    u32.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    u32.GetWindowTextW.restype = ctypes.c_int
    u32.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    u32.GetClassNameW.restype = ctypes.c_int
    u32.SendInput.argtypes = [w.UINT, ctypes.POINTER(MouseInput), ctypes.c_int]
    u32.SendInput.restype = w.UINT
    try:
        u32.SetThreadDpiAwarenessContext.argtypes = [w.HANDLE]
        u32.SetThreadDpiAwarenessContext.restype = w.HANDLE
    except Exception:
        pass
    try:
        u32.GetDpiForWindow.argtypes = [w.HWND]
        u32.GetDpiForWindow.restype = w.UINT
    except Exception:
        pass


def _configure_kernel32(k32) -> None:
    k32.GetCurrentThreadId.argtypes = []
    k32.GetCurrentThreadId.restype = w.DWORD
    k32.GetModuleHandleW.argtypes = [w.LPCWSTR]
    k32.GetModuleHandleW.restype = w.HMODULE
    k32.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    k32.OpenProcess.restype = w.HANDLE
    k32.CloseHandle.argtypes = [w.HANDLE]
    k32.CloseHandle.restype = w.BOOL
    k32.GetProcessTimes.argtypes = [
        w.HANDLE,
        ctypes.POINTER(w.FILETIME),
        ctypes.POINTER(w.FILETIME),
        ctypes.POINTER(w.FILETIME),
        ctypes.POINTER(w.FILETIME),
    ]
    k32.GetProcessTimes.restype = w.BOOL


def get_user32(*, use_last_error: bool = True):
    """Return a pre-configured ``user32`` WinDLL instance (cached by use_last_error)."""
    key = bool(use_last_error)
    with _DLL_LOCK:
        cached = _USER32_CACHE.get(key)
        if cached is None:
            dll = ctypes.WinDLL("user32", use_last_error=key)
            _configure_user32(dll)
            _USER32_CACHE[key] = dll
            cached = dll
        return cached


def get_kernel32(*, use_last_error: bool = True):
    """Return a pre-configured ``kernel32`` WinDLL instance (cached by use_last_error)."""
    key = bool(use_last_error)
    with _DLL_LOCK:
        cached = _KERNEL32_CACHE.get(key)
        if cached is None:
            dll = ctypes.WinDLL("kernel32", use_last_error=key)
            _configure_kernel32(dll)
            _KERNEL32_CACHE[key] = dll
            cached = dll
        return cached


def get_gdi32(*, use_last_error: bool = True):
    """Return a ``gdi32`` WinDLL instance (cached by use_last_error)."""
    key = bool(use_last_error)
    with _DLL_LOCK:
        cached = _GDI32_CACHE.get(key)
        if cached is None:
            dll = ctypes.WinDLL("gdi32", use_last_error=key)
            _GDI32_CACHE[key] = dll
            cached = dll
        return cached


@contextmanager
def per_monitor_dpi(u32=None):
    """Run Win32 window geometry queries and updates in physical monitor pixels."""
    if sys.platform != "win32":
        yield
        return
    dll = u32 if u32 is not None else get_user32()
    prev = None
    try:
        prev = dll.SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    except Exception:
        prev = None
    try:
        yield
    finally:
        if prev:
            try:
                dll.SetThreadDpiAwarenessContext(prev)
            except Exception:
                pass


def client_size(u32, hwnd: int) -> tuple[int, int] | None:
    rc = RECT()
    if not u32.GetClientRect(hwnd, ctypes.byref(rc)):
        return None
    return int(rc.right - rc.left), int(rc.bottom - rc.top)


def client_screen_rect(u32, hwnd: int) -> tuple[int, int, int, int] | None:
    """Return rendered client bounds in physical screen pixels (excluding DWM shadow)."""
    csize = client_size(u32, hwnd)
    if csize is None or csize[0] <= 0 or csize[1] <= 0:
        return None
    pt = POINT(0, 0)
    if not u32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    left, top = int(pt.x), int(pt.y)
    return left, top, left + csize[0], top + csize[1]


def monitor_info(u32, hwnd: int) -> MONITORINFO | None:
    hmon = u32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    if not hmon:
        return None
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if not u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return None
    return mi


def find_game_window() -> int | None:
    """Locate the live Infinity Nikki UnrealWindow HWND without importing startup code."""
    if os.name != "nt":
        return None
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    u32.EnumWindows.argtypes = [callback_type, w.LPARAM]
    u32.EnumWindows.restype = w.BOOL
    u32.IsWindowVisible.argtypes = [w.HWND]
    u32.IsWindowVisible.restype = w.BOOL
    u32.IsIconic.argtypes = [w.HWND]
    u32.IsIconic.restype = w.BOOL
    u32.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    u32.GetWindowTextW.restype = ctypes.c_int
    u32.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
    u32.GetClassNameW.restype = ctypes.c_int
    u32.GetClientRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]
    u32.GetClientRect.restype = w.BOOL
    found: list[int] = []

    @callback_type
    def visit(hwnd, _):
        title = ctypes.create_unicode_buffer(257)
        class_name = ctypes.create_unicode_buffer(257)
        if (
            u32.IsWindowVisible(hwnd)
            and u32.GetClassNameW(hwnd, class_name, len(class_name))
            and class_name.value == GAME_WINDOW_CLASS
            and u32.GetWindowTextW(hwnd, title, len(title))
            and GAME_WINDOW_TITLE_RE.fullmatch(title.value)
        ):
            rect = w.RECT()
            if u32.IsIconic(hwnd):
                found.append(int(hwnd))
            elif u32.GetClientRect(hwnd, ctypes.byref(rect)):
                width, height = rect.right - rect.left, rect.bottom - rect.top
                if width >= 640 and height >= 360:
                    found.append(int(hwnd))
        return True

    if not u32.EnumWindows(visit, 0):
        raise OSError("无法枚举游戏窗口。")
    return found[0] if found else None


def bring_window_to_foreground(u32, hwnd: int) -> None:
    """Attach foreground/target thread input queues and activate ``hwnd`` on Windows."""
    if sys.platform != "win32" or not hwnd:
        return
    k32 = get_kernel32(use_last_error=False)
    current_thread = k32.GetCurrentThreadId()
    fg_thread = u32.GetWindowThreadProcessId(u32.GetForegroundWindow(), None)
    target_thread = u32.GetWindowThreadProcessId(hwnd, None)
    attached: list[int] = []
    try:
        for thread in dict.fromkeys((fg_thread, target_thread)):
            if thread and thread != current_thread and u32.AttachThreadInput(current_thread, thread, True):
                attached.append(thread)
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, SW_RESTORE)
        u32.BringWindowToTop(hwnd)
        u32.SetForegroundWindow(hwnd)
    finally:
        for thread in reversed(attached):
            u32.AttachThreadInput(current_thread, thread, False)


def window_process_identity(hwnd: int) -> tuple[int, int] | None:
    """Return ``(pid, creation_filetime)`` for a live Win32 window handle."""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        u32 = get_user32(use_last_error=False)
        k32 = get_kernel32(use_last_error=False)
        pid = w.DWORD(0)
        u32.GetWindowThreadProcessId(w.HWND(int(hwnd)), ctypes.byref(pid))
        if not pid.value:
            return None
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not handle:
            return int(pid.value), 0
        try:
            creation = w.FILETIME()
            exit_t = w.FILETIME()
            kernel_t = w.FILETIME()
            user_t = w.FILETIME()
            if k32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            ):
                created = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
                return int(pid.value), created
            return int(pid.value), 0
        finally:
            k32.CloseHandle(handle)
    except (AttributeError, OSError, ValueError, TypeError):
        return None
