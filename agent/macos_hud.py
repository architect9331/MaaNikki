"""macOS window for the task HUD: a click-through panel owned by a small helper process.

AppKit windows only work on a process's main thread, and the agent's main thread runs the
MaaFramework server. ``HudWindow`` (agent side) therefore starts this file as a script and
sends it the wanted state as one JSON line per change. The helper reuses the Windows card
layout and drawing in overlay_style; only the text calls are replaced, by Core Text. It
exits when its stdin closes or its parent process changes, so it cannot outlive the agent.

Unlike the Windows overlays the panel is not hidden from screen capture: MaaNikki captures only
the game's own window here, and a hidden card would be missing for anyone on a remote desktop.
"""
from __future__ import annotations

import ctypes
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time
import traceback
from types import SimpleNamespace

if __name__ == "__main__":  # started with -I: the script directory is not on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np

from macos_window import OVERLAY_PIDS, _cfstr, _libs, _msg, _sel


# Seconds between repeated "just above the game" orders while another app is in front.
REORDER_INTERVAL = 1.0
# Seconds to wait for room in the pipe before a helper counts as hung.
WRITE_TIMEOUT = 5.0


class HudWindow:
    """Agent-side handle of the helper process. Raises OSError once the helper is gone."""

    def __init__(self, game_window: int):
        self.visible = False
        self._sent = None
        self._sent_at = 0.0
        self._process = subprocess.Popen(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()),
             str(int(game_window)), str(os.getpid())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={**os.environ, "OPENBLAS_NUM_THREADS": "1"})  # no BLAS worker pool just for a small card
        os.set_blocking(self._process.stdin.fileno(), False)  # see _write
        OVERLAY_PIDS.add(self._process.pid)

    def show(self, view, card: dict, *, front: bool, config: int = 0) -> None:
        """Draw card at the top centre of view (x, y, w, h in global points, top-left origin).

        front floats the panel above every normal window; otherwise it is placed directly
        above the game, below whatever covers the game. A new config value redraws the card
        with the current theme.
        """
        self._send({"view": [float(v) for v in view], "card": card, "front": bool(front), "config": config},
                   repeat=not front)
        self.visible = True

    def hide(self) -> None:
        if self.visible:
            self._send(None)
            self.visible = False
        elif self._process.poll() is not None:
            raise OSError(self._failure())

    def _send(self, state, *, repeat: bool = False) -> None:
        if self._process.poll() is not None:
            raise OSError(self._failure())
        now = time.monotonic()
        if self._sent_at and state == self._sent and not (repeat and now - self._sent_at >= REORDER_INTERVAL):
            return
        try:
            self._write(json.dumps(state).encode("ascii") + b"\n")
        except TimeoutError:
            raise
        except OSError as error:
            raise OSError(self._failure()) from error
        self._sent, self._sent_at = state, now

    def _write(self, data: bytes) -> None:
        """Write one line. The pipe has room for many, so it only stays full if the helper hangs."""
        pipe, deadline = self._process.stdin.fileno(), time.monotonic() + WRITE_TIMEOUT
        room = select.poll()
        room.register(pipe, select.POLLOUT)
        while data:
            left = deadline - time.monotonic()
            if left <= 0 or not room.poll(left * 1000):
                raise TimeoutError("状态提示窗口没有响应")
            try:
                data = data[os.write(pipe, data):]
            except BlockingIOError:
                time.sleep(0.01)

    def _failure(self) -> str:
        try:
            output = self._process.communicate(timeout=1.0)[0].decode("utf-8", "replace").strip()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            output = ""
        return output or f"状态提示窗口进程已退出（{self._process.returncode}）"

    def kill(self) -> None:
        """End the helper; safe from any thread, even while another one is writing to it."""
        self._process.kill()  # nothing to save; the window server removes the panel

    def close(self) -> None:
        self.kill()
        try:
            self._process.stdin.close()
        except OSError:
            pass
        self._process.stdout.close()
        self._process.wait()
        OVERLAY_PIDS.discard(self._process.pid)


# --- Drawing -----------------------------------------------------------------------------

_BGRA_PREMULTIPLIED = 2 | (2 << 12)  # kCGImageAlphaPremultipliedFirst | kCGBitmapByteOrder32Little


class _Rect(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double),
                ("w", ctypes.c_double), ("h", ctypes.c_double)]


@lru_cache(maxsize=1)
def _draw_libs():
    cg, cf, _ = _libs()
    ct = ctypes.CDLL("/System/Library/Frameworks/CoreText.framework/CoreText")
    vp, real, size = ctypes.c_void_p, ctypes.c_double, ctypes.c_size_t
    for lib, name, result, args in (
        (cg, "CGColorSpaceCreateWithName", vp, [vp]),
        (cg, "CGColorCreate", vp, [vp, ctypes.POINTER(real)]),
        (cg, "CGBitmapContextCreate", vp, [vp, size, size, size, size, vp, ctypes.c_uint32]),
        (cg, "CGBitmapContextCreateImage", vp, [vp]),
        (cg, "CGContextSetTextPosition", None, [vp, real, real]),
        (cf, "CFDictionaryCreate", vp, [vp, ctypes.POINTER(vp), ctypes.POINTER(vp), ctypes.c_long, vp, vp]),
        (cf, "CFAttributedStringCreate", vp, [vp, vp, vp]),
        (ct, "CTFontCreateWithName", vp, [vp, real, vp]),
        (ct, "CTLineCreateWithAttributedString", vp, [vp]),
        (ct, "CTLineGetTypographicBounds", real, [vp, *[ctypes.POINTER(real)] * 3]),
        (ct, "CTLineDraw", None, [vp, vp]),
    ):
        function = getattr(lib, name)
        function.restype, function.argtypes = result, args
    return cg, cf, ct


@lru_cache(maxsize=1)
def _srgb():
    cg, _, _ = _draw_libs()
    return cg.CGColorSpaceCreateWithName(ctypes.c_void_p.in_dll(cg, "kCGColorSpaceSRGB"))


def _text_line(font, text: str, color_ref: int):
    """(CTLine, width, ascent, descent); the caller releases the line."""
    cg, cf, ct = _draw_libs()
    vp = ctypes.c_void_p
    components = (ctypes.c_double * 4)(*(((color_ref >> shift) & 0xFF) / 255.0 for shift in (0, 8, 16)), 1.0)
    color, string = cg.CGColorCreate(_srgb(), components), _cfstr(text)
    keys = (vp * 2)(vp.in_dll(ct, "kCTFontAttributeName"), vp.in_dll(ct, "kCTForegroundColorAttributeName"))
    attributes = cf.CFDictionaryCreate(
        None, keys, (vp * 2)(font, color), 2,
        ctypes.addressof(vp.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")),
        ctypes.addressof(vp.in_dll(cf, "kCFTypeDictionaryValueCallBacks")))
    attributed = cf.CFAttributedStringCreate(None, string, attributes)
    line = ct.CTLineCreateWithAttributedString(attributed)
    for ref in (attributed, attributes, string, color):
        cf.CFRelease(ref)
    ascent, descent, leading = ctypes.c_double(), ctypes.c_double(), ctypes.c_double()
    width = ct.CTLineGetTypographicBounds(line, ascent, descent, leading)
    return line, width, ascent.value, descent.value


class _TextTarget:
    """Stands in for a GDI device context: selected font, text colour, bitmap to draw on."""

    def __init__(self, context=None, height: int = 0):
        self.context, self.height, self.font, self.color = context, height, "default", 0


def _core_text_gdi() -> SimpleNamespace:
    """The GDI text functions overlay_style binds, implemented with Core Text.

    Plain functions, because overlay_style.bind() sets restype/argtypes on them.
    """
    _, cf, ct = _draw_libs()

    def create_font(height, _width, _escapement, _orientation, weight, *_rest):
        name = _cfstr("PingFangSC-Semibold" if weight >= 600 else "PingFangSC-Regular")
        try:
            return ct.CTFontCreateWithName(name, float(abs(height)), None)
        finally:
            cf.CFRelease(name)

    def text_extent(target, text, _length, size):
        line, width, ascent, descent = _text_line(target.font, text, 0)
        cf.CFRelease(line)
        size._obj.cx, size._obj.cy = math.ceil(width), math.ceil(ascent + descent)
        return 1

    def text_out(target, x, y, text, _length):
        line, _, ascent, _ = _text_line(target.font, text, target.color)
        # Core Graphics counts y from the bottom, and positions the baseline.
        _draw_libs()[0].CGContextSetTextPosition(target.context, x, target.height - y - ascent)
        ct.CTLineDraw(line, target.context)
        cf.CFRelease(line)
        return 1

    def set_color(target, color_ref):
        target.color = color_ref
        return 0

    return SimpleNamespace(CreateFontW=create_font, GetTextExtentPoint32W=text_extent, TextOutW=text_out,
                           SetTextColor=set_color, SetBkMode=lambda target, mode: 1, GdiFlush=lambda: 1)


def render_card(card: dict, view_w: int, view_h: int) -> tuple[np.ndarray, int, int]:
    """Draw a HUD card for a game view of this pixel size.

    Returns premultiplied BGRA pixels and where their top-left corner goes in the view.
    """
    from overlay_style import draw_hud_card, hud_top_center_anchor, measure_hud_card, resolve_overlay_theme
    cg, cf, _ = _draw_libs()
    gdi = _core_text_gdi()

    def select(target, font):
        previous, target.font = target.font, font
        return previous

    layout = measure_hud_card(_TextTarget(), gdi, select, cf.CFRelease, view_w, view_h,
                              badge=card["badge"], title=card["title"], subtitle=card["subtitle"])
    pad = max(6, round(6 * layout["s"]))
    width, height = layout["width"] + pad * 2, layout["height"] + pad * 2
    pixels = np.zeros((height, width, 4), np.uint8)
    context = cg.CGBitmapContextCreate(pixels.ctypes.data, width, height, 8, width * 4, _srgb(), _BGRA_PREMULTIPLIED)
    if not context:
        raise OSError("创建状态提示画布失败")
    try:
        draw_hud_card(pixels, pixels.view(np.uint32).reshape(height, width), _TextTarget(context, height), gdi,
                      select, cf.CFRelease, pad, pad, layout, resolve_overlay_theme(),
                      role=card["role"], emphasized=card["emphasized"], opacity=card["opacity"])
    finally:
        cf.CFRelease(context)
    x, y = hud_top_center_anchor(view_w, view_h, layout["width"])
    return pixels, x - pad, y - pad


# --- Helper process ----------------------------------------------------------------------

def _call(target, selector: str, *args, result=ctypes.c_void_p, types=()):
    return _msg(result, *types)(target, _sel(selector), *args)


def _class(name: str):
    return _libs()[2].objc_getClass(name.encode())


class _Panel:
    """Borderless, click-through NSPanel showing one rendered card."""

    _NORMAL_LEVEL, _FLOATING_LEVEL = 0, 3
    # canJoinAllSpaces | transient | ignoresCycle | fullScreenAuxiliary
    _BEHAVIOR = 1 << 0 | 1 << 3 | 1 << 6 | 1 << 8

    def __init__(self, game_window: int):
        self.game = game_window
        self._drawn = None
        self._placement = None  # card size in pixels and offset inside the game view
        ulong, flag = ctypes.c_ulong, ctypes.c_bool
        self.window = _call(
            _call(_class("NSPanel"), "alloc"), "initWithContentRect:styleMask:backing:defer:",
            _Rect(0, 0, 1, 1), 1 << 7, 2, False,  # NSWindowStyleMaskNonactivatingPanel, buffered
            types=(_Rect, ulong, ulong, flag))
        for selector, value, kind in (
            ("setOpaque:", False, flag),
            ("setHasShadow:", False, flag),
            ("setIgnoresMouseEvents:", True, flag),
            ("setHidesOnDeactivate:", False, flag),
            ("setAnimationBehavior:", 2, ctypes.c_long),  # none: it would pop in at every pause
            ("setCollectionBehavior:", self._BEHAVIOR, ulong),
            ("setBackgroundColor:", _call(_class("NSColor"), "clearColor"), ctypes.c_void_p),
        ):
            _call(self.window, selector, value, result=None, types=(kind,))
        view = _call(self.window, "contentView")
        _call(view, "setWantsLayer:", True, result=None, types=(flag,))
        # AppKit rounds the frame out to whole points; stretching the card to fit would blur it.
        _call(view, "setLayerContentsPlacement:", 11, result=None, types=(ctypes.c_long,))  # top left, unscaled
        self.layer = _call(view, "layer")

    @staticmethod
    def _screen(x: float, y: float) -> tuple[float, float]:
        """(height of the primary screen, backing scale of the screen showing this point)."""
        screens = _call(_class("NSScreen"), "screens")
        primary_h = scale = None
        for index in range(_call(screens, "count", result=ctypes.c_ulong)):
            screen = _call(screens, "objectAtIndex:", index, types=(ctypes.c_ulong,))
            frame = _call(screen, "frame", result=_Rect)
            if primary_h is None:
                primary_h = frame.h
            top = primary_h - frame.y - frame.h
            if scale is None or (frame.x <= x < frame.x + frame.w and top <= y < top + frame.h):
                scale = _call(screen, "backingScaleFactor", result=ctypes.c_double)
        return primary_h or 0.0, scale or 1.0

    def apply(self, state: dict | None) -> None:
        if state is None:
            _call(self.window, "orderOut:", None, result=None, types=(ctypes.c_void_p,))
            return
        x, y, w, h = state["view"]
        primary_h, scale = self._screen(x + w / 2, y + h / 2)
        size = round(w * scale), round(h * scale)
        wanted = state["card"], size, scale, state["config"]
        if wanted != self._drawn:
            pixels, left, top = render_card(state["card"], *size)
            self._set_image(pixels, scale)
            self._placement = pixels.shape[1] / scale, pixels.shape[0] / scale, left / scale, top / scale
            self._drawn = wanted
        width, height, left, top = self._placement
        # AppKit counts y from the bottom of the primary screen.
        frame = _Rect(x + left, primary_h - (y + top) - height, width, height)
        _call(self.window, "setFrame:display:", frame, True, result=None, types=(_Rect, ctypes.c_bool))
        level = self._FLOATING_LEVEL if state["front"] else self._NORMAL_LEVEL
        _call(self.window, "setLevel:", level, result=None, types=(ctypes.c_long,))
        if state["front"]:
            _call(self.window, "orderFrontRegardless", result=None)
        else:
            _call(self.window, "orderWindow:relativeTo:", 1, self.game,  # NSWindowAbove
                  result=None, types=(ctypes.c_long, ctypes.c_long))

    def _set_image(self, pixels: np.ndarray, scale: float) -> None:
        cg, cf, _ = _draw_libs()
        height, width = pixels.shape[:2]
        context = cg.CGBitmapContextCreate(pixels.ctypes.data, width, height, 8, width * 4, _srgb(),
                                           _BGRA_PREMULTIPLIED)
        image = cg.CGBitmapContextCreateImage(context)
        _call(self.layer, "setContentsScale:", scale, result=None, types=(ctypes.c_double,))
        _call(self.layer, "setContents:", image, result=None, types=(ctypes.c_void_p,))
        cf.CFRelease(image)
        cf.CFRelease(context)


def _fail() -> None:
    """Report through stdout (HudWindow puts it in the message log) and end the helper."""
    sys.stdout.buffer.write(traceback.format_exc().encode("utf-8", "replace"))
    sys.stdout.flush()
    os._exit(1)


def _exit_with(agent_pid: int) -> None:
    """End a helper whose main thread hangs and so never sees its stdin close."""
    while os.getppid() == agent_pid:
        time.sleep(2.0)
    os._exit(0)


def _serve(game_window: int) -> None:
    _, cf, objc = _libs()
    vp, ulong = ctypes.c_void_p, ctypes.c_ulong
    pool = objc.objc_autoreleasePoolPush()
    app = _call(_class("NSApplication"), "sharedApplication")
    # Accessory: no Dock icon or menu bar, and showing the panel never activates it.
    _call(app, "setActivationPolicy:", 1, result=ctypes.c_bool, types=(ctypes.c_long,))
    panel = _Panel(game_window)
    objc.objc_autoreleasePoolPop(pool)
    pending = bytearray()

    @ctypes.CFUNCTYPE(None, vp, ulong, vp)
    def readable(descriptor, _flags, _info):
        nonlocal pending
        inner = objc.objc_autoreleasePoolPush()
        try:
            data = os.read(0, 1 << 16)
            if not data:
                os._exit(0)  # the agent closed the HUD or is gone
            pending += data
            *lines, pending = pending.split(b"\n")
            if lines:  # every line is the complete wanted state: only the newest matters
                panel.apply(json.loads(lines[-1]))
            cf.CFFileDescriptorEnableCallBacks(descriptor, 1)
        except Exception:
            _fail()
        finally:
            objc.objc_autoreleasePoolPop(inner)

    cf.CFFileDescriptorCreate.restype = vp
    cf.CFFileDescriptorCreate.argtypes = [vp, ctypes.c_int, ctypes.c_bool, type(readable), vp]
    cf.CFFileDescriptorEnableCallBacks.restype = None
    cf.CFFileDescriptorEnableCallBacks.argtypes = [vp, ulong]
    cf.CFFileDescriptorCreateRunLoopSource.restype = vp
    cf.CFFileDescriptorCreateRunLoopSource.argtypes = [vp, vp, ctypes.c_long]
    cf.CFRunLoopGetMain.restype = vp
    cf.CFRunLoopAddSource.restype = None
    cf.CFRunLoopAddSource.argtypes = [vp, vp, vp]
    descriptor = cf.CFFileDescriptorCreate(None, 0, False, readable, None)
    cf.CFFileDescriptorEnableCallBacks(descriptor, 1)  # kCFFileDescriptorReadCallBack, one-shot
    cf.CFRunLoopAddSource(cf.CFRunLoopGetMain(), cf.CFFileDescriptorCreateRunLoopSource(None, descriptor, 0),
                          vp.in_dll(cf, "kCFRunLoopCommonModes"))
    _call(app, "run", result=None)


if __name__ == "__main__":
    try:
        threading.Thread(target=_exit_with, args=(int(sys.argv[2]),), daemon=True).start()
        _serve(int(sys.argv[1]))
    except Exception:
        _fail()
