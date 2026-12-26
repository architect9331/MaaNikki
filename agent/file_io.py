"""Shared atomic JSON snapshots; task owners decide how write failures surface."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time


def write_bytes(path, payload: bytes, *, durable: bool = True):
    """Publish a complete binary snapshot atomically, leaving the old file intact on failure."""
    path = Path(path)
    parent = path.parent
    try:
        descriptor, filename = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=parent)
    except FileNotFoundError:
        parent.mkdir(parents=True, exist_ok=True)
        descriptor, filename = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=parent)
    temporary = Path(filename)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        # Windows readers/scanners may briefly deny deletion of either file.
        # Retry only the atomic publish, keeping the snapshot and old
        # destination intact. Persistent access failures still reach callers
        # after at most 0.75 seconds of backoff; successful writes never wait.
        for attempt in range(5):
            try:
                temporary.replace(path)
                break
            except PermissionError as error:
                if (os.name != "nt" or getattr(error, "winerror", None) not in {5, 32, 33}
                        or attempt == 4):
                    raise
                time.sleep(.05 * (2 ** attempt))
    finally:
        temporary.unlink(missing_ok=True)


def write_text(path, content: str, *, encoding: str = "utf-8", durable: bool = True):
    """Publish a complete text snapshot atomically."""
    write_bytes(path, content.encode(encoding), durable=durable)


def write_json(path, data, *, durable: bool = True):
    """Publish a complete UTF-8 snapshot, leaving the old file intact on failure."""
    content = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    write_bytes(path, content.encode("utf-8"), durable=durable)
