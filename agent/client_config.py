from __future__ import annotations

import json
import os
from pathlib import Path


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def parse_custom_param(payload, label: str = "参数") -> dict:
    value = json.loads(payload or "{}") if isinstance(payload, str) else payload
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{label}必须是对象。")
    return value


def data_dir(root: Path) -> Path:
    """Writable root for user config, logs, debug files and caches.

    Windows keeps them portable next to the app (``<root>``); macOS stores them
    under ``~/Library/Application Support/MXU`` via ``MAANIKKI_DATA_DIR`` (or
    the parent of ``MAANIKKI_CONFIG_DIR`` when only that variable is set).
    """
    value = os.environ.get("MAANIKKI_DATA_DIR")
    if value:
        return Path(value)
    cfg = os.environ.get("MAANIKKI_CONFIG_DIR")
    if cfg:
        cfg_path = Path(cfg)
        if cfg_path.name == "config":
            return cfg_path.parent
    return Path(root)


def config_dir(root: Path) -> Path:
    """Directory where the desktop client keeps user config.

    Windows keeps it portable next to the app (``<root>/config``); the macOS
    client stores it under ``~/Library/Application Support/MXU/config`` and
    passes that location through ``MAANIKKI_CONFIG_DIR``.
    """
    value = os.environ.get("MAANIKKI_CONFIG_DIR")
    return Path(value) if value else data_dir(root) / "config"


def logs_dir(root: Path) -> Path:
    """Writable directory for runtime/task logs (app data on macOS, ``<root>/logs`` on Windows)."""
    return data_dir(root) / "logs"


def debug_dir(root: Path) -> Path:
    """Writable directory for diagnostic/debug logs (app data on macOS, ``<root>/debug`` on Windows)."""
    return data_dir(root) / "debug"


def cache_dir(root: Path) -> Path:
    """Writable directory for local caches (app data on macOS, ``<root>/cache`` on Windows)."""
    return data_dir(root) / "cache"


def node_action_params(context, name: str) -> dict:
    node = context.get_node_data(name) or {}
    action = node.get("action", {})
    value = (action.get("param", {}).get("custom_action_param", {}) if isinstance(action, dict)
             else node.get("custom_action_param", {}))
    return parse_custom_param(value, f"{name} 的动作参数")


def mxu_config(root: Path) -> dict | None:
    path = config_dir(root) / "mxu-MaaNikki.json"
    return read_json(path) if path.is_file() else None


def active_instance(root: Path) -> tuple[str, dict] | None:
    config = mxu_config(root)
    if config is None:
        return None
    instance = next((item for item in config.get("instances", [])
                     if item.get("id") == config.get("lastActiveInstanceId")), None)
    return ("mxu", instance) if instance else None


def active_controller(root: Path) -> dict | None:
    """The submitted controller overrides the tab currently saved by the UI."""
    value = os.environ.get("PI_CONTROLLER")
    if value is not None:
        try:
            controller = json.loads(value)
            return controller if isinstance(controller, dict) else None
        except (ValueError, TypeError):
            return None
    saved = active_instance(root)
    if saved is None:
        return None
    return next((item for item in read_json(root / "interface.json").get("controller", [])
                 if item.get("name") == saved[1].get("controllerName")), None)


def supports_foreground_inputs(controller):
    if isinstance(controller, dict) and controller.get("type") == "MacOS":
        # GlobalEvent posts real HID events to the frontmost game, like Win32 Seize.
        macos = controller.get("macos")
        return isinstance(macos, dict) and macos.get("input", "GlobalEvent") == "GlobalEvent"
    if not isinstance(controller, dict) or controller.get("type") != "Win32":
        return False
    win32 = controller.get("win32")
    allowed = {"Seize", "SeizeWithBlockInput"}
    return (isinstance(win32, dict) and win32.get("mouse") in allowed
            and win32.get("keyboard") in allowed)


def task_options(task: dict, definitions: dict) -> dict:
    options = []
    for name, value in task.get("optionValues", {}).items():
        definition = definitions.get(name, {})
        item = {"name": name}
        kind = value.get("type")
        if kind == "input":
            item["data"] = value.get("values", {})
        elif kind == "checkbox":
            item["selected_cases"] = value.get("caseNames", [])
        elif kind in {"select", "switch"}:
            chosen = value.get("caseName") if kind == "select" else ("Yes" if value.get("value") else "No")
            item["index"] = next((i for i, case in enumerate(definition.get("cases", []))
                                  if case["name"] == chosen), None)
        options.append(item)
    return {"name": task["taskName"], "option": options}
