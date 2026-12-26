"""Dual-layer game data & recognition model resolver (hot-update overlay -> built-in)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time

ROOT = Path(__file__).resolve().parents[1]
_SLOT_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_OVERLAY_TTL = 5.0
_OVERLAY_CACHE: dict[tuple[str, str], tuple[float, Path | None]] = {}
_BUILTIN_WS_CACHE: dict[str, tuple[tuple[int, int], tuple[str, int]]] = {}

_REQUIRED_OVERLAY_FILES = (
    "resource/data/wardrobe_scoring.json",
    "resource/data/blessing_catalog.json",
    "resource/data/crafting_catalog.json",
    "resource/data/xinghai_rotation.json",
    "resource/navigation/materials_catalog_v1.json",
    "resource/model/wardrobe/labels.json",
    "resource/model/wardrobe/parts.json",
    "resource/model/wardrobe/coverage.json",
    "resource/model/wardrobe/model-contract.json",
    "resource/model/backpack/catalog.json",
    "resource/model/backpack/icons.npz",
    "resource/model/rejuvenate/categories.json",
    "resource/model/rejuvenate/icons.npz",
    "resource/model/blessing_identity.json",
    "resource/model/blessing_identity.onnx",
    "resource/model/blessing_badge.json",
    "resource/model/blessing_badge.onnx",
    "resource/model/blessing_level.json",
    "resource/model/blessing_level.onnx",
)


def clear_overlay_cache() -> None:
    _OVERLAY_CACHE.clear()
    _BUILTIN_WS_CACHE.clear()


def _builtin_wardrobe_meta(builtin_ws: Path) -> tuple[str, int] | None:
    key = os.fspath(builtin_ws)
    try:
        st = os.stat(key)
    except OSError:
        return None
    sig = (st.st_mtime_ns, st.st_size)
    cached = _BUILTIN_WS_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    try:
        ws = json.loads(builtin_ws.read_text(encoding="utf-8-sig"))
        meta = (str(ws.get("version") or ""), len(ws.get("game_items") or {}))
    except (OSError, ValueError, TypeError):
        return None
    _BUILTIN_WS_CACHE[key] = (sig, meta)
    return meta


def _slot_complete(slot_dir: Path) -> bool:
    return slot_dir.is_dir() and all((slot_dir / rel).is_file() for rel in _REQUIRED_OVERLAY_FILES)


def _resolve_active_overlay_dir(root: Path, env_slot: str) -> Path | None:
    if env_slot:
        candidate = Path(env_slot)
        if _slot_complete(candidate):
            return candidate

    active_file = root / "data_overlay" / "active.json"
    if not active_file.is_file():
        return None
    try:
        record = json.loads(active_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    slot = str(record.get("slot") or "")
    if record.get("schema_version") != 1 or not _SLOT_RE.fullmatch(slot) or ".." in slot:
        return None
    candidate = root / "data_overlay" / "slots" / slot
    if not _slot_complete(candidate):
        return None

    meta = _builtin_wardrobe_meta(root / "resource/data/wardrobe_scoring.json")
    if meta is not None:
        try:
            b_ver, b_cnt = meta
            o_ver = str(record.get("wardrobe_version") or "")
            o_cnt = int(record.get("game_items") or 0)
            if (b_ver and o_ver and b_ver > o_ver) or b_cnt > o_cnt:
                return None
        except (ValueError, TypeError):
            pass
    return candidate


def active_overlay_dir(root: Path = ROOT) -> Path | None:
    env_slot = os.environ.get("PI_MAANIKKI_DATA_OVERLAY", "").strip()
    cache_key = (os.fspath(root), env_slot)
    now = time.monotonic()
    cached = _OVERLAY_CACHE.get(cache_key)
    if cached is not None and 0.0 <= now - cached[0] < _OVERLAY_TTL:
        return cached[1]
    resolved = _resolve_active_overlay_dir(root, env_slot)
    if len(_OVERLAY_CACHE) > 32:
        _OVERLAY_CACHE.clear()
    _OVERLAY_CACHE[cache_key] = (now, resolved)
    return resolved


def data_path(rel_path: str, root: Path = ROOT) -> Path:
    clean = rel_path.replace("\\", "/").lstrip("./")
    overlay = active_overlay_dir(root)
    if overlay is not None:
        candidate = overlay / clean
        if candidate.exists():
            return candidate
    return root / clean
