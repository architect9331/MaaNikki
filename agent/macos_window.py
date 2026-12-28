"""macOS game-window helpers for the input adapters (ctypes only, no PyObjC).

Covers what ForegroundInput does with user32 on Windows: is the connected window still
there, is it minimized, is the game the frontmost app, bring it to the front, and press
or release a mouse button where the pointer already is (scene buttons must not move the
cursor, otherwise the camera turns).
"""
from __future__ import annotations

import ctypes
import ctypes.util
from functools import lru_cache
import re
import subprocess
import sys
import threading


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


_K_CG_WINDOW_LIST_OPTION_INCLUDING_WINDOW = 1 << 3
_K_CF_NUMBER_SINT32 = 3
_K_CF_NUMBER_DOUBLE = 13
_K_CF_STRING_ENCODING_UTF8 = 0x08000100
_K_CG_HID_EVENT_TAP = 0
_K_CG_EVENT_SOURCE_STATE_HID_SYSTEM = 1
_K_CG_MOUSE_EVENT_CLICK_STATE = 1
_NS_APPLICATION_ACTIVATE_IGNORING_OTHER_APPS = 1 << 1
# (down event, up event, CGMouseButton) per MaaNikki button id (0 left, 1 right, 2 middle, 3/4 side)
_MOUSE_EVENTS = {0: (1, 2, 0), 1: (3, 4, 1), 2: (25, 26, 2), 3: (25, 26, 3), 4: (25, 26, 4)}


@lru_cache(maxsize=1)
def _libs():
    if sys.platform != "darwin":
        raise OSError("macOS only")
    cg = ctypes.CDLL(ctypes.util.find_library("CoreGraphics")
                     or "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation")
                     or "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")

    vp = ctypes.c_void_p
    cg.CGWindowListCopyWindowInfo.restype = vp
    cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    cg.CGEventCreate.restype = vp
    cg.CGEventCreate.argtypes = [vp]
    cg.CGEventGetLocation.restype = _CGPoint
    cg.CGEventGetLocation.argtypes = [vp]
    cg.CGEventCreateMouseEvent.restype = vp
    cg.CGEventCreateMouseEvent.argtypes = [vp, ctypes.c_uint32, _CGPoint, ctypes.c_uint32]
    cg.CGEventPost.argtypes = [ctypes.c_uint32, vp]
    cg.CGEventSourceCreate.restype = vp
    cg.CGEventSourceCreate.argtypes = [ctypes.c_int32]
    cg.CGEventSetIntegerValueField.argtypes = [vp, ctypes.c_uint32, ctypes.c_int64]
    cg.CGEventSourceKeyState.restype = ctypes.c_bool
    cg.CGEventSourceKeyState.argtypes = [ctypes.c_int32, ctypes.c_uint16]
    cg.CGEventSourceButtonState.restype = ctypes.c_bool
    cg.CGEventSourceButtonState.argtypes = [ctypes.c_int32, ctypes.c_uint32]
    cg.CGRectMakeWithDictionaryRepresentation.restype = ctypes.c_bool
    cg.CGRectMakeWithDictionaryRepresentation.argtypes = [vp, vp]
    cf.CFRelease.argtypes = [vp]
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetCount.argtypes = [vp]
    cf.CFArrayGetValueAtIndex.restype = vp
    cf.CFArrayGetValueAtIndex.argtypes = [vp, ctypes.c_long]
    cf.CFDictionaryGetValue.restype = vp
    cf.CFDictionaryGetValue.argtypes = [vp, vp]
    cf.CFNumberGetValue.restype = ctypes.c_bool
    cf.CFNumberGetValue.argtypes = [vp, ctypes.c_long, vp]
    cf.CFBooleanGetValue.restype = ctypes.c_bool
    cf.CFBooleanGetValue.argtypes = [vp]
    cf.CFStringCreateWithCString.restype = vp
    cf.CFStringCreateWithCString.argtypes = [vp, ctypes.c_char_p, ctypes.c_uint32]
    objc.objc_getClass.restype = vp
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = vp
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.objc_autoreleasePoolPush.restype = vp
    objc.objc_autoreleasePoolPop.argtypes = [vp]
    return cg, cf, objc


def _cfstr(text: str):
    _, cf, _ = _libs()
    return cf.CFStringCreateWithCString(None, text.encode(), _K_CF_STRING_ENCODING_UTF8)


def _msg(restype, *argtypes):
    """Typed objc_msgSend (arm64 needs the exact signature)."""
    _, _, objc = _libs()
    send = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
    return ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *argtypes)(send)


def _sel(name: str):
    _, _, objc = _libs()
    return objc.sel_registerName(name.encode())


def window_info(window_id: int) -> dict | None:
    """Owner pid, on-screen flag and bounds of a window, or None if it no longer exists.

    Bounds are (x, y, width, height) in global points, top-left origin, title bar included.
    """
    cg, cf, _ = _libs()
    array = cg.CGWindowListCopyWindowInfo(_K_CG_WINDOW_LIST_OPTION_INCLUDING_WINDOW, int(window_id))
    if not array:
        return None
    try:
        if cf.CFArrayGetCount(array) < 1:
            return None
        info = cf.CFArrayGetValueAtIndex(array, 0)
        pid = ctypes.c_int32(0)
        key_pid, key_onscreen = _cfstr("kCGWindowOwnerPID"), _cfstr("kCGWindowIsOnscreen")
        key_bounds = _cfstr("kCGWindowBounds")
        try:
            number = cf.CFDictionaryGetValue(info, key_pid)
            if not number or not cf.CFNumberGetValue(number, _K_CF_NUMBER_SINT32, ctypes.byref(pid)):
                return None
            onscreen_ref = cf.CFDictionaryGetValue(info, key_onscreen)
            onscreen = bool(onscreen_ref and cf.CFBooleanGetValue(onscreen_ref))
            rect = (ctypes.c_double * 4)()
            bounds_ref = cf.CFDictionaryGetValue(info, key_bounds)
            if not bounds_ref or not cg.CGRectMakeWithDictionaryRepresentation(bounds_ref, rect):
                return None
        finally:
            cf.CFRelease(key_pid)
            cf.CFRelease(key_onscreen)
            cf.CFRelease(key_bounds)
        return {"pid": int(pid.value), "onscreen": onscreen, "bounds": tuple(rect)}
    finally:
        cf.CFRelease(array)


def game_view(bounds: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """The game picture inside the window: a window slightly taller than 16:9 has a title bar.

    Same rule as detect_geometry in client/src-tauri/src/macos_window_controller.rs.
    """
    x, y, width, height = bounds
    title_bar = height - width * 9 / 16
    if 8 < title_bar < height / 8:
        return x, y + title_bar, width, height - title_bar
    return bounds


_K_CG_WINDOW_LIST_OPTION_ON_SCREEN_ONLY = 1 << 0
_K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS = 1 << 4


# Our own overlay helper processes. Their panels can sit at layer 0 above the game, and the
# task would wait for the game forever if one of them were taken for the frontmost app.
OVERLAY_PIDS: set[int] = set()


def frontmost_pid() -> int | None:
    """Owner pid of the frontmost normal (layer 0), visible, full-size window.

    Not NSWorkspace.frontmostApplication: that property is updated through the main run
    loop, which the agent process never runs, so it keeps returning its first value.
    The on-screen window list is ordered front to back and is always current.
    """
    cg, cf, _ = _libs()
    array = cg.CGWindowListCopyWindowInfo(
        _K_CG_WINDOW_LIST_OPTION_ON_SCREEN_ONLY | _K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS, 0)
    if not array:
        return None
    keys = {name: _cfstr(name) for name in (
        "kCGWindowLayer", "kCGWindowOwnerPID", "kCGWindowAlpha", "kCGWindowBounds", "Width", "Height")}

    def number(ref, kind, ctype):
        value = ctype(0)
        return value.value if ref and cf.CFNumberGetValue(ref, kind, ctypes.byref(value)) else None

    try:
        for i in range(cf.CFArrayGetCount(array)):
            info = cf.CFArrayGetValueAtIndex(array, i)
            if number(cf.CFDictionaryGetValue(info, keys["kCGWindowLayer"]),
                      _K_CF_NUMBER_SINT32, ctypes.c_int32) != 0:
                continue
            # Input-method candidates, clipboard/launcher panels and pinned snippets can sit
            # at layer 0 above the game while it still has focus: skip clear or tiny windows.
            alpha = number(cf.CFDictionaryGetValue(info, keys["kCGWindowAlpha"]),
                           _K_CF_NUMBER_DOUBLE, ctypes.c_double)
            if alpha is not None and alpha < .1:
                continue
            bounds = cf.CFDictionaryGetValue(info, keys["kCGWindowBounds"])
            if bounds:
                width = number(cf.CFDictionaryGetValue(bounds, keys["Width"]), _K_CF_NUMBER_DOUBLE, ctypes.c_double)
                height = number(cf.CFDictionaryGetValue(bounds, keys["Height"]), _K_CF_NUMBER_DOUBLE, ctypes.c_double)
                if width is not None and height is not None and (width < 200 or height < 120):
                    continue
            pid = number(cf.CFDictionaryGetValue(info, keys["kCGWindowOwnerPID"]),
                         _K_CF_NUMBER_SINT32, ctypes.c_int32)
            if pid is not None and pid not in OVERLAY_PIDS:
                return int(pid)
        return None
    finally:
        for key in keys.values():
            cf.CFRelease(key)
        cf.CFRelease(array)


def frontmost_app() -> tuple[int, str] | None:
    """(pid, localized name) of the frontmost application (name via NSRunningApplication)."""
    pid = frontmost_pid()
    if pid is None:
        return None
    return pid, app_name(pid)


def app_name(pid: int) -> str:
    _, _, objc = _libs()
    pool = objc.objc_autoreleasePoolPush()
    try:
        app = _msg(ctypes.c_void_p, ctypes.c_int32)(
            objc.objc_getClass(b"NSRunningApplication"),
            _sel("runningApplicationWithProcessIdentifier:"), int(pid))
        name_ref = _msg(ctypes.c_void_p)(app, _sel("localizedName")) if app else None
        raw = _msg(ctypes.c_char_p)(name_ref, _sel("UTF8String")) if name_ref else None
        return raw.decode("utf-8", "replace") if raw else ""
    finally:
        objc.objc_autoreleasePoolPop(pool)


def _workspace_frontmost_app() -> tuple[int, str] | None:
    """NSWorkspace view (stale without a run loop); kept for comparison only."""
    _, _, objc = _libs()
    pool = objc.objc_autoreleasePoolPush()
    try:
        workspace = _msg(ctypes.c_void_p)(objc.objc_getClass(b"NSWorkspace"), _sel("sharedWorkspace"))
        app = _msg(ctypes.c_void_p)(workspace, _sel("frontmostApplication")) if workspace else None
        if not app:
            return None
        pid = _msg(ctypes.c_int32)(app, _sel("processIdentifier"))
        name_ref = _msg(ctypes.c_void_p)(app, _sel("localizedName"))
        name = ""
        if name_ref:
            raw = _msg(ctypes.c_char_p)(name_ref, _sel("UTF8String"))
            name = raw.decode("utf-8", "replace") if raw else ""
        return int(pid), name
    finally:
        objc.objc_autoreleasePoolPop(pool)


def activate(pid: int) -> bool:
    """[[NSRunningApplication runningApplicationWithProcessIdentifier:pid] activateWithOptions:...]"""
    _, _, objc = _libs()
    pool = objc.objc_autoreleasePoolPush()
    try:
        cls = objc.objc_getClass(b"NSRunningApplication")
        app = _msg(ctypes.c_void_p, ctypes.c_int32)(
            cls, _sel("runningApplicationWithProcessIdentifier:"), int(pid))
        if not app:
            return False
        return bool(_msg(ctypes.c_bool, ctypes.c_ulong)(
            app, _sel("activateWithOptions:"), _NS_APPLICATION_ACTIVATE_IGNORING_OTHER_APPS))
    finally:
        objc.objc_autoreleasePoolPop(pool)


def mouse_button(button: int, *, down: bool) -> bool:
    """Press/release a mouse button at the current pointer position (no cursor move)."""
    cg, cf, _ = _libs()
    if button not in _MOUSE_EVENTS:
        return False
    down_type, up_type, cg_button = _MOUSE_EVENTS[button]
    probe = cg.CGEventCreate(None)
    if not probe:
        return False
    at = cg.CGEventGetLocation(probe)
    cf.CFRelease(probe)
    # Shape it like a hardware click (HID source, click state 1): with the defaults
    # (null source, click state 0) the game's list tabs ignore the click.
    source = cg.CGEventSourceCreate(_K_CG_EVENT_SOURCE_STATE_HID_SYSTEM)
    event = cg.CGEventCreateMouseEvent(source, down_type if down else up_type, at, cg_button)
    if source:
        cf.CFRelease(source)
    if not event:
        return False
    cg.CGEventSetIntegerValueField(event, _K_CG_MOUSE_EVENT_CLICK_STATE, 1)
    cg.CGEventPost(_K_CG_HID_EVENT_TAP, event)
    cf.CFRelease(event)
    return True


# Windows virtual-key code -> macOS kVK code (same table as the Rust controller wrapper).
_LETTERS = (0, 11, 8, 2, 14, 3, 5, 4, 34, 38, 40, 37, 46, 45, 31, 35, 12, 15, 1, 17, 32, 9, 13, 7, 16, 6)
_VK_TO_MAC = {
    **{65 + i: code for i, code in enumerate(_LETTERS)},
    **{48 + i: code for i, code in enumerate((29, 18, 19, 20, 21, 23, 22, 26, 28, 25))},
    **{96 + i: code for i, code in enumerate((82, 83, 84, 85, 86, 87, 88, 89, 91, 92))},
    **{112 + i: code for i, code in enumerate((122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111))},
    8: 51, 9: 48, 13: 36, 16: 56, 160: 56, 161: 60, 17: 59, 162: 59, 163: 62, 18: 58, 164: 58, 165: 61,
    20: 57, 27: 53, 32: 49, 33: 116, 34: 121, 35: 119, 36: 115, 37: 123, 38: 126, 39: 124, 40: 125,
    46: 117, 91: 55, 92: 55, 106: 67, 107: 69, 109: 78, 110: 65, 111: 75, 186: 41, 187: 24, 188: 43,
    189: 27, 190: 47, 191: 44, 192: 50, 219: 33, 220: 42, 221: 30, 222: 39,
}
# Windows mouse virtual keys -> CGMouseButton
_VK_MOUSE_BUTTON = {0x01: 0, 0x02: 1, 0x04: 2, 0x05: 3, 0x06: 4}


def key_pressed(vk: int) -> bool:
    """GetAsyncKeyState-style check: is this Windows virtual key physically held?"""
    cg = _libs()[0]
    if vk in _VK_MOUSE_BUTTON:
        return bool(cg.CGEventSourceButtonState(_K_CG_EVENT_SOURCE_STATE_HID_SYSTEM, _VK_MOUSE_BUTTON[vk]))
    code = _VK_TO_MAC.get(vk)
    if code is None:
        return False
    return bool(cg.CGEventSourceKeyState(_K_CG_EVENT_SOURCE_STATE_HID_SYSTEM, code))


_SOUND_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def beep(sound: str = "Tink") -> None:
    """Short confirmation sound that does not block the caller."""
    if not isinstance(sound, str) or not _SOUND_NAME_RE.fullmatch(sound):
        return
    try:
        proc = subprocess.Popen(
            ["afplay", f"/System/Library/Sounds/{sound}.aiff"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return

    def _reap(p: subprocess.Popen) -> None:
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                p.kill()
                p.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
        except OSError:
            pass

    threading.Thread(target=_reap, args=(proc,), daemon=True).start()


class MacGameWindow:
    """The connected game window, identified by its CGWindowID."""

    def __init__(self, window_id: int):
        info = window_info(window_id)
        if info is None:
            raise LookupError(window_id)
        self.window_id = int(window_id)
        self.pid = info["pid"]

    def alive(self) -> bool:
        info = window_info(self.window_id)
        return info is not None and info["pid"] == self.pid

    def minimized(self) -> bool:
        # A minimized window is off screen; so is a full-screen window on another Space,
        # which ScreenCaptureKit can still capture, so only report it when not frontmost.
        info = window_info(self.window_id)
        return info is not None and not info["onscreen"] and not self.frontmost()

    def frontmost(self) -> bool:
        return frontmost_pid() == self.pid

    def frontmost_name(self) -> str:
        front = frontmost_app()
        return front[1] if front else ""

    def activate(self) -> bool:
        return activate(self.pid)


GAME_BUNDLE_ID = "com.papegames.infinitynikki"


def running_pids(bundle_id: str = GAME_BUNDLE_ID) -> list[int]:
    """Pids of running applications with this bundle id (NSRunningApplication)."""
    _, _, objc = _libs()
    pool = objc.objc_autoreleasePoolPush()
    try:
        bid = _msg(ctypes.c_void_p, ctypes.c_char_p)(
            objc.objc_getClass(b"NSString"), _sel("stringWithUTF8String:"), bundle_id.encode())
        apps = _msg(ctypes.c_void_p, ctypes.c_void_p)(
            objc.objc_getClass(b"NSRunningApplication"),
            _sel("runningApplicationsWithBundleIdentifier:"), bid)
        if not apps:
            return []
        count = _msg(ctypes.c_ulong)(apps, _sel("count"))
        pids = []
        for i in range(count):
            app = _msg(ctypes.c_void_p, ctypes.c_ulong)(apps, _sel("objectAtIndex:"), i)
            if app:
                pids.append(int(_msg(ctypes.c_int32)(app, _sel("processIdentifier"))))
        return pids
    finally:
        objc.objc_autoreleasePoolPop(pool)


def main_window_id(pid: int, min_height: float = 300) -> int | None:
    """Id of a normal (layer 0) window of this process that is at least min_height tall."""
    cg, cf, _ = _libs()
    array = cg.CGWindowListCopyWindowInfo(_K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS, 0)
    if not array:
        return None
    keys = {k: _cfstr(k) for k in ("kCGWindowLayer", "kCGWindowOwnerPID", "kCGWindowNumber",
                                     "kCGWindowBounds", "Height")}
    try:
        for i in range(cf.CFArrayGetCount(array)):
            info = cf.CFArrayGetValueAtIndex(array, i)
            layer, owner, number = ctypes.c_int32(-1), ctypes.c_int32(0), ctypes.c_int32(0)
            refs = [cf.CFDictionaryGetValue(info, keys[k])
                    for k in ("kCGWindowLayer", "kCGWindowOwnerPID", "kCGWindowNumber")]
            if not all(refs):
                continue
            cf.CFNumberGetValue(refs[0], _K_CF_NUMBER_SINT32, ctypes.byref(layer))
            cf.CFNumberGetValue(refs[1], _K_CF_NUMBER_SINT32, ctypes.byref(owner))
            cf.CFNumberGetValue(refs[2], _K_CF_NUMBER_SINT32, ctypes.byref(number))
            if layer.value != 0 or owner.value != pid:
                continue
            bounds = cf.CFDictionaryGetValue(info, keys["kCGWindowBounds"])
            height_ref = cf.CFDictionaryGetValue(bounds, keys["Height"]) if bounds else None
            height = ctypes.c_double(0)
            if height_ref:
                cf.CFNumberGetValue(height_ref, 13, ctypes.byref(height))  # kCFNumberDoubleType
            if height.value >= min_height:
                return int(number.value)
        return None
    finally:
        for ref in keys.values():
            cf.CFRelease(ref)
        cf.CFRelease(array)


def terminate(pid: int, *, force: bool = False) -> bool:
    """Ask an application to quit (terminate) or kill it (forceTerminate)."""
    _, _, objc = _libs()
    pool = objc.objc_autoreleasePoolPush()
    try:
        app = _msg(ctypes.c_void_p, ctypes.c_int32)(
            objc.objc_getClass(b"NSRunningApplication"),
            _sel("runningApplicationWithProcessIdentifier:"), int(pid))
        if not app:
            return False
        return bool(_msg(ctypes.c_bool)(app, _sel("forceTerminate" if force else "terminate")))
    finally:
        objc.objc_autoreleasePoolPop(pool)


def process_alive(pid: int) -> bool:
    import os
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def send_command_q(pid: int) -> bool:
    """Bring an app to the front and press ⌘Q, like quitting it from the keyboard."""
    cg, cf, _ = _libs()
    if not activate(pid):
        return False
    import time
    time.sleep(.4)
    if frontmost_pid() != pid:
        return False
    cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
    cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
    cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
    source = cg.CGEventSourceCreate(_K_CG_EVENT_SOURCE_STATE_HID_SYSTEM)
    try:
        for down in (True, False):
            event = cg.CGEventCreateKeyboardEvent(source, 12, down)  # kVK_ANSI_Q
            if not event:
                # No event when Accessibility access was withdrawn; don't pass NULL on.
                return False
            cg.CGEventSetFlags(event, 1 << 20)  # kCGEventFlagMaskCommand
            cg.CGEventPost(_K_CG_HID_EVENT_TAP, event)
            cf.CFRelease(event)
            time.sleep(.05)
    finally:
        if source:
            cf.CFRelease(source)
    return True
