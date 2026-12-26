from __future__ import annotations

import os
import sys
from pathlib import Path


def _discover_maafw_dir(root: Path) -> Path | None:
    """Locate a local maafw binary directory if present (repo-local or sibling to python/)."""
    candidates = [
        Path(root) / "maafw",
        Path(sys.executable).resolve().parents[1] / "maafw",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def configure_maafw_env(root: Path) -> Path | None:
    """Configure MAAFW_BINARY_PATH when a local maafw/ directory exists.

    Checks ``<root>/maafw`` first, then a sibling ``maafw/`` next to the bundled
    ``python/`` runtime (common in git worktrees). When neither exists (e.g. CI
    using a standard ``maafw`` wheel), ``MAAFW_BINARY_PATH`` is left unset so
    ``maa`` loads its bundled ``bin/`` automatically.
    """
    existing = os.environ.get("MAAFW_BINARY_PATH")
    if existing and Path(existing).is_dir():
        return Path(existing)
    maafw_dir = _discover_maafw_dir(root)
    if maafw_dir is not None:
        os.environ["MAAFW_BINARY_PATH"] = str(maafw_dir)
        return maafw_dir
    return None


def resolve_maafw_binary_path(root: Path) -> Path:
    """Return the active MaaFramework binary directory (local maafw/ or wheel bin/)."""
    configured = configure_maafw_env(root)
    if configured is not None:
        return configured
    import maa
    return Path(maa.__file__).resolve().parent / "bin"


def ensure_build_temp_dir(root: Path) -> Path:
    """Ensure ``<root>/.build`` exists and return its path."""
    build_dir = Path(root) / ".build"
    build_dir.mkdir(parents=True, exist_ok=True)
    return build_dir

