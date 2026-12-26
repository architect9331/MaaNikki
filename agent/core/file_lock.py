"""Cross-platform advisory file locking (Windows msvcrt / POSIX fcntl)."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import os
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


@contextmanager
def file_lock(path: Path | str):
    """Acquire an exclusive lock on a 1-byte lockfile until exiting the context."""
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError as exc:
                _LOGGER.warning("释放文件锁 %s 失败：%s", lock_path, exc)
