"""Detailed task messages persisted independently of the UI focus channel."""
import atexit
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import json
import os
from pathlib import Path
from threading import Lock


from client_config import debug_dir

_ACTION = ContextVar("maanikki_message_action", default=None)
_LOCK = Lock()
_PID = os.getpid()
# The client exports and clears .log files recursively under debug/.
_DIRECTORY = debug_dir(Path(__file__).resolve().parents[1]) / "messages"
_READY_DIR: Path | None = None
_SCOPE_DEPTH = 0
_STREAM = None
_STREAM_PATH: Path | None = None
_CACHED_DAY: tuple[Path, int, int, int] | None = None
_CACHED_PATH: Path | None = None


def _close_stream_locked():
    global _STREAM, _STREAM_PATH
    stream = _STREAM
    _STREAM = None
    _STREAM_PATH = None
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass


def _close_stream_atexit():
    with _LOCK:
        _close_stream_locked()


atexit.register(_close_stream_atexit)


@contextmanager
def message_scope(action):
    global _SCOPE_DEPTH
    token = _ACTION.set(action)
    with _LOCK:
        _SCOPE_DEPTH += 1
    try:
        yield
    finally:
        with _LOCK:
            _SCOPE_DEPTH = max(0, _SCOPE_DEPTH - 1)
            if _SCOPE_DEPTH == 0:
                _close_stream_locked()
        _ACTION.reset(token)


def _log_path_locked(now: datetime) -> Path:
    global _CACHED_DAY, _CACHED_PATH
    day_key = (_DIRECTORY, now.year, now.month, now.day)
    if _CACHED_DAY != day_key or _CACHED_PATH is None:
        _CACHED_DAY = day_key
        _CACHED_PATH = _DIRECTORY / f"{now:%Y%m%d}-{_PID}.log"
    return _CACHED_PATH


def _open_append_locked(path: Path):
    global _READY_DIR
    if _READY_DIR != _DIRECTORY:
        _DIRECTORY.mkdir(parents=True, exist_ok=True)
        _READY_DIR = _DIRECTORY
    try:
        return path.open("a", encoding="utf-8")
    except FileNotFoundError:
        _DIRECTORY.mkdir(parents=True, exist_ok=True)
        _READY_DIR = _DIRECTORY
        return path.open("a", encoding="utf-8")


def write_message(text, display=None):
    """Append before UI delivery, including file-only and stopped-task messages.

    Return False on an IO failure so the caller can keep detail visible rather
    than silently discarding the only human-readable copy.
    """
    global _STREAM, _STREAM_PATH
    now = datetime.now().astimezone()
    record = {"timestamp": now.isoformat(timespec="milliseconds"), "pid": _PID,
              "action": _ACTION.get(), "message": text, "display": display}
    line = json.dumps(record, ensure_ascii=False) + "\n"
    try:
        with _LOCK:
            path = _log_path_locked(now)
            if _SCOPE_DEPTH > 0:
                if _STREAM is None or _STREAM_PATH != path:
                    _close_stream_locked()
                    _STREAM = _open_append_locked(path)
                    _STREAM_PATH = path
                _STREAM.write(line)
                _STREAM.flush()
            else:
                if _STREAM is not None:
                    _close_stream_locked()
                with _open_append_locked(path) as stream:
                    stream.write(line)
        return True
    except OSError:
        with _LOCK:
            _close_stream_locked()
        return False
