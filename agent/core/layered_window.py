"""Shared Win32 32-bit BGRA DIB surface and UpdateLayeredWindow host helpers."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as w
import time

import numpy as np

from .win32_api import BitmapInfo, Blend, WindowClass, bind, checked


class LayeredDIBSurface:
    """Persistent top-down 32bpp BGRA DIB surface submitted via UpdateLayeredWindow."""

    def __init__(self, width: int, height: int, *, label: str = "遮罩"):
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self._label = label
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        self.dc = self.bitmap = self.old_bitmap = None
        self.pixels = None
        self.select = bind(self.gdi, "SelectObject", w.HANDLE, w.HDC, w.HANDLE)
        self.delete = bind(self.gdi, "DeleteObject", w.BOOL, w.HANDLE)
        self.delete_dc = bind(self.gdi, "DeleteDC", w.BOOL, w.HDC)
        try:
            self.dc = checked(
                bind(self.gdi, "CreateCompatibleDC", w.HDC, w.HDC)(None),
                f"创建{label}绘图缓冲",
            )
            info = BitmapInfo()
            info.size = BitmapInfo.color_table.offset
            info.width, info.height = self.width, -self.height
            info.planes, info.bits = 1, 32
            bits = ctypes.c_void_p()
            make_bitmap = bind(
                self.gdi,
                "CreateDIBSection",
                w.HBITMAP,
                w.HDC,
                ctypes.POINTER(BitmapInfo),
                w.UINT,
                ctypes.POINTER(ctypes.c_void_p),
                w.HANDLE,
                w.DWORD,
            )
            self.bitmap = checked(
                make_bitmap(self.dc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0),
                f"创建{label}位图",
            )
            self.old_bitmap = checked(self.select(self.dc, self.bitmap), f"选择{label}位图")
            storage = (ctypes.c_uint32 * (self.width * self.height)).from_address(bits.value)
            self.pixels = np.ctypeslib.as_array(storage).reshape(self.height, self.width)
        except Exception:
            self.close()
            raise
        self.update = bind(
            self.user,
            "UpdateLayeredWindow",
            w.BOOL,
            w.HWND,
            w.HDC,
            ctypes.POINTER(w.POINT),
            ctypes.POINTER(w.SIZE),
            w.HDC,
            ctypes.POINTER(w.POINT),
            w.DWORD,
            ctypes.POINTER(Blend),
            w.DWORD,
        )

    def close(self) -> None:
        self.pixels = None
        if self.old_bitmap:
            self.select(self.dc, self.old_bitmap)
            self.old_bitmap = None
        if self.bitmap:
            self.delete(self.bitmap)
            self.bitmap = None
        if self.dc:
            self.delete_dc(self.dc)
            self.dc = None

    def present(self, hwnd, origin) -> None:
        size = w.SIZE(self.width, self.height)
        source = w.POINT(0, 0)
        blend = Blend(0, 0, 255, 1)
        checked(
            self.update(
                hwnd,
                None,
                ctypes.byref(origin),
                ctypes.byref(size),
                self.dc,
                ctypes.byref(source),
                0,
                ctypes.byref(blend),
                2,
            ),
            f"显示{self._label}图层",
        )


def register_and_create_layered_window(
    user,
    module,
    class_name: str,
    title: str,
    procedure,
    *,
    exstyle: int,
    style: int = 0x80000000,
    label: str = "遮罩窗口",
):
    """Register a Win32 window class and create a 1x1 layered popup window.

    Returns ``(hwnd, registered)``. Caller is responsible for destroying ``hwnd``
    and unregistering ``class_name`` via :func:`destroy_layered_window`.
    """
    register = bind(user, "RegisterClassW", w.ATOM, ctypes.POINTER(WindowClass))
    checked(
        register(ctypes.byref(WindowClass(0, procedure, 0, 0, module, None, None, None, None, class_name))),
        f"注册{label}",
    )
    registered = True
    try:
        create = bind(
            user,
            "CreateWindowExW",
            w.HWND,
            w.DWORD,
            w.LPCWSTR,
            w.LPCWSTR,
            w.DWORD,
            *([ctypes.c_int] * 4),
            w.HWND,
            w.HMENU,
            w.HINSTANCE,
            ctypes.c_void_p,
        )
        hwnd = checked(
            create(exstyle, class_name, title, style, 0, 0, 1, 1, None, None, module, None),
            f"创建{label}",
        )
        return hwnd, registered
    except Exception:
        bind(user, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)(class_name, module)
        raise


def destroy_layered_window(user, hwnd, surface, registered: bool, class_name: str, module) -> None:
    """Safely tear down a layered Win32 overlay window, DIB surface, and window class."""
    if hwnd:
        bind(user, "DestroyWindow", w.BOOL, w.HWND)(hwnd)
    if surface:
        surface.close()
    if registered:
        bind(user, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)(class_name, module)


def pump_win32_messages(
    peek,
    translate,
    dispatch,
    stop_event,
    *,
    max_messages: int = 32,
    max_seconds: float = 0.01,
    on_phase=None,
    record_messages: list[str] | None = None,
) -> int:
    """Drain queued Win32 messages within a bounded tick budget."""
    msg = w.MSG()
    started = time.monotonic()
    drained = 0
    for _ in range(max_messages):
        if stop_event.is_set() or time.monotonic() - started >= max_seconds:
            break
        if on_phase is not None:
            on_phase("peek")
        if not peek(ctypes.byref(msg), None, 0, 0, 1):
            break
        drained += 1
        if record_messages is not None:
            record_messages.append(hex(msg.message))
        if on_phase is not None:
            on_phase(f"dispatch:{hex(msg.message)}")
        translate(ctypes.byref(msg))
        dispatch(ctypes.byref(msg))
    if on_phase is not None:
        on_phase("idle")
    return drained
