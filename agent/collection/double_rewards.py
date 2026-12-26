"""Backward-compatible lazy re-export for ``action.double_rewards``.

The implementation now lives in ``agent/action/double_rewards.py`` so the
``collection`` layer never imports upward into ``action``.
"""
from __future__ import annotations

import importlib

_TARGET_MODULE = "action.double_rewards"
_loaded = None


def _load():
    global _loaded
    if _loaded is None:
        _loaded = importlib.import_module(_TARGET_MODULE)
    return _loaded


def __getattr__(name: str):
    mod = _load()
    try:
        value = getattr(mod, name)
    except AttributeError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_load())))
