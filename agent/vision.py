"""Shared immutable template preparation; keys include file revision and parameters."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import time

import cv2
import numpy as np

from performance import count, measure

_BUNDLED_IMAGE_PREFIX = (
    os.path.normcase(str((Path(__file__).resolve().parents[1] / "resource" / "image").resolve()))
    + os.sep
)
_BUNDLED_STAT_TTL = 5.0
_STAT_CACHE: dict[str, tuple[float, tuple[int, int]]] = {}
_STAT_CACHE_MAX = 512


@dataclass(frozen=True)
class Template:
    image: np.ndarray
    mask: np.ndarray | None


def read_image(path, flags=cv2.IMREAD_COLOR):
    """Read through Python's filesystem API so Windows Unicode paths work."""
    try:
        encoded = np.fromfile(path, dtype=np.uint8)
        return cv2.imdecode(encoded, flags) if encoded.size else None
    except (OSError, ValueError, cv2.error):
        return None


@lru_cache(maxsize=64)
def _decode(path, revision, grayscale):
    del revision  # Part of the key: replacing a file invalidates its cached pixels.
    with measure("template.decode"):
        count("template.decodes")
        image = read_image(path, cv2.IMREAD_GRAYSCALE if grayscale else cv2.IMREAD_UNCHANGED)
        if image is None:
            raise ValueError("任务图像资源缺失。")
        image.setflags(write=False)
        return image


@lru_cache(maxsize=128)
def _prepare(path, revision, scale, gray, color, grayscale):
    with measure("template.prepare"):
        count("template.preparations")
        image = _decode(path, revision, grayscale)
        mask = None
        if not grayscale:
            if image.ndim != 3:
                image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
            if image.shape[2] == 4:
                mask = (image[:, :, 3] > 128).astype(np.uint8)*255
            image = image[:, :, :3]
        if scale != 1:
            image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
            if mask is not None:
                mask = cv2.resize(mask, (image.shape[1], image.shape[0]), interpolation=cv2.INTER_NEAREST)
        if color:
            image = cv2.inRange(cv2.cvtColor(image, cv2.COLOR_BGR2HSV),
                                np.array(color[0]), np.array(color[1]))
        elif gray:
            image = cv2.threshold(image if grayscale else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY),
                                  gray[0], gray[1], cv2.THRESH_BINARY)[1]
        if color or gray:
            x, y, width, height = cv2.boundingRect(image)
            image = image[y:y+height, x:x+width]
            if mask is not None:
                mask = mask[y:y+height, x:x+width]
        image.setflags(write=False)
        if mask is not None:
            mask.setflags(write=False)
        return Template(image, mask)


def _stat_revision(path_str: str, stat_ttl: float) -> tuple[int, int]:
    if stat_ttl > 0.0:
        now = time.monotonic()
        cached = _STAT_CACHE.get(path_str)
        if cached is not None and 0.0 <= now - cached[0] < stat_ttl:
            return cached[1]
        st = os.stat(path_str)
        revision = (st.st_mtime_ns, st.st_size)
        if len(_STAT_CACHE) >= _STAT_CACHE_MAX:
            _STAT_CACHE.clear()
        _STAT_CACHE[path_str] = (now, revision)
        return revision
    st = os.stat(path_str)
    return (st.st_mtime_ns, st.st_size)


def prepared_template(path, *, scale=1, gray=None, color=None, grayscale=False, stat_ttl=None):
    path_str = os.fspath(path)
    count("template.requests")
    if stat_ttl is None:
        ttl = _BUNDLED_STAT_TTL if os.path.normcase(path_str).startswith(_BUNDLED_IMAGE_PREFIX) else 0.0
    else:
        ttl = float(stat_ttl)
    revision = _stat_revision(path_str, ttl)
    return _prepare(path_str, revision, scale,
                    tuple(gray) if gray else None,
                    tuple(tuple(bound) for bound in color) if color else None, grayscale)


def clear_template_cache():
    _STAT_CACHE.clear()
    _prepare.cache_clear()
    _decode.cache_clear()
