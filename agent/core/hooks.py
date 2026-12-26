"""Lightweight hook & factory registry breaking upward dependencies from core/control layers."""
from __future__ import annotations

from threading import RLock
import traceback
from typing import Any, Callable, Protocol, runtime_checkable


@runtime_checkable
class InputAdapterProtocol(Protocol):
    """Minimal contract expected by task_control.ForegroundSession from input adapters."""

    hwnd: int
    window_only: bool

    def window_alive(self) -> bool: ...
    def minimized(self) -> bool: ...
    def foreground(self) -> bool: ...
    def capturable(self) -> bool: ...
    def focus_game(self) -> bool: ...
    def hung(self) -> bool: ...
    def release(self) -> None: ...


InputAdapterFactory = Callable[..., InputAdapterProtocol]
StopHook = Callable[[Any], None]

_LOCK = RLock()
_INPUT_ADAPTER_FACTORIES: dict[str, InputAdapterFactory] = {}
_STOP_HOOKS: dict[str, StopHook] = {}
_SERVICES: dict[str, Callable[..., Any]] = {}


def register_input_adapter_factory(mode: str, factory: InputAdapterFactory) -> None:
    """Register an input adapter constructor for ``mode`` ('foreground' or 'background')."""
    if mode not in ("foreground", "background"):
        raise ValueError(f"Unsupported input adapter mode: {mode!r}")
    with _LOCK:
        _INPUT_ADAPTER_FACTORIES[mode] = factory


def has_input_adapter_factory(mode: str) -> bool:
    with _LOCK:
        return mode in _INPUT_ADAPTER_FACTORIES


def create_input_adapter(mode: str, controller, stopped, **kwargs) -> InputAdapterProtocol:
    """Instantiate a registered input adapter without importing navigation.controller."""
    with _LOCK:
        factory = _INPUT_ADAPTER_FACTORIES.get(mode)
    if factory is None:
        raise RuntimeError(
            f"输入适配器工厂 '{mode}' 尚未注册，请确认已初始化 navigation.controller。"
        )
    return factory(controller, stopped, **kwargs)


def register_stop_hook(name: str, callback: StopHook) -> None:
    """Register a cleanup callback invoked when a foreground task session halts or closes."""
    with _LOCK:
        _STOP_HOOKS[str(name)] = callback


def unregister_stop_hook(name: str) -> None:
    with _LOCK:
        _STOP_HOOKS.pop(str(name), None)


def run_stop_hooks(session=None) -> None:
    """Invoke all registered stop hooks best-effort without masking primary errors."""
    with _LOCK:
        callbacks = list(_STOP_HOOKS.values())
    for callback in callbacks:
        try:
            callback(session)
        except Exception:
            traceback.print_exc()


def register_service(name: str, handler: Callable[..., Any]) -> None:
    """Register a named cross-layer callback/service handler."""
    with _LOCK:
        _SERVICES[str(name)] = handler


def get_service(name: str) -> Callable[..., Any] | None:
    with _LOCK:
        return _SERVICES.get(str(name))
