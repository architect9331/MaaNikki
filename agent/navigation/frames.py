"""Shared coordinates for the game's 720p capture and 1080p minimap reference."""
from __future__ import annotations

from functools import lru_cache
import math

import cv2
import numpy as np

from game_view import require_game_frame
from .matching import luma
from .models import MINIMAP_CENTER, MINIMAP_RADIUS


def reference_frame(frame):
    require_game_frame(frame)
    return cv2.resize(frame, (1920, 1080), interpolation=cv2.INTER_LINEAR)


def reference_crop(frame_or_ref, x0: int, y0: int, x1: int, y1: int):
    """Return the exact 1080p region `[y0:y1, x0:x1]` from either a 1080p ref or 720p frame.

    Aligning the 1080p crop bounds to multiples of 3 (exact 2px steps in 720p)
    makes `cv2.resize(..., INTER_LINEAR)` bit-exact with resizing the entire
    1280x720 frame to 1920x1080 first while avoiding 98% of the pixel work.
    """
    h, w = frame_or_ref.shape[:2]
    x0c, y0c = max(0, int(x0)), max(0, int(y0))
    x1c, y1c = min(1920, int(x1)), min(1080, int(y1))
    if x1c <= x0c or y1c <= y0c:
        return frame_or_ref[0:0, 0:0]
    if h == 1080 and w == 1920:
        return frame_or_ref[y0c:y1c, x0c:x1c]
    if h == 720 and w == 1280:
        ax0 = max(0, (x0c // 3) * 3 - 3)
        ay0 = max(0, (y0c // 3) * 3 - 3)
        ax1 = min(1920, ((x1c + 2) // 3) * 3 + 3)
        ay1 = min(1080, ((y1c + 2) // 3) * 3 + 3)
        sx0, sy0 = (ax0 // 3) * 2, (ay0 // 3) * 2
        sx1, sy1 = (ax1 // 3) * 2, (ay1 // 3) * 2
        resized = cv2.resize(
            frame_or_ref[sy0:sy1, sx0:sx1],
            (ax1 - ax0, ay1 - ay0),
            interpolation=cv2.INTER_LINEAR,
        )
        return resized[y0c - ay0:y1c - ay0, x0c - ax0:x1c - ax0]
    return reference_frame(frame_or_ref)[y0c:y1c, x0c:x1c]


def minimap_crop(reference, *, padding=0, spec=None):
    center = spec.center if spec else MINIMAP_CENTER
    radius = round((spec.radius if spec else MINIMAP_RADIUS) * 1.5) + padding
    x, y = (round(v * 1.5) for v in center)
    return reference_crop(reference, x - radius, y - radius, x + radius, y + radius)


@lru_cache(maxsize=32)
def _minimap_sample_plan(center_x: float, center_y: float, radius: float, scale: float,
                         height: int, width: int):
    half = round(radius * scale)
    cx, cy = center_x - 0.5, center_y - 0.5
    sigma = 0.5 * math.sqrt(max(0.0, 1.0 / (scale * scale) - 1.0))
    padding = max(2, math.ceil(3.0 * sigma) + 1)
    extent = half / scale
    left = max(0, math.floor(cx - extent) - padding)
    top = max(0, math.floor(cy - extent) - padding)
    right = min(width, math.ceil(cx + extent) + padding + 1)
    bottom = min(height, math.ceil(cy + extent) + padding + 1)
    size = half * 2 + 1
    yy, xx = np.indices((size, size), dtype=np.float32)
    map_x = (xx - half) / scale + cx - left
    map_y = (yy - half) / scale + cy - top
    map1, map2 = cv2.convertMaps(map_x, map_y, cv2.CV_16SC2)
    return left, top, right, bottom, sigma, map1, map2


def minimap_sample(frame, spec):
    """Sample at map density with the exact player pivot on the middle pixel.

    Avoid the 720p -> 1080p -> nearest-neighbor reduction. An odd patch keeps
    its anchor independent of dimension rounding, including other map scales.
    """
    require_game_frame(frame)
    height, width = frame.shape[:2]
    left, top, right, bottom, sigma, map1, map2 = _minimap_sample_plan(
        float(spec.center[0]),
        float(spec.center[1]),
        float(spec.radius),
        float(spec.scale),
        height,
        width,
    )
    gray = luma(frame[top:bottom, left:right])
    if sigma > 0:
        gray = cv2.GaussianBlur(gray, (0, 0), sigma)
    return cv2.remap(gray, map1, map2, cv2.INTER_LINEAR)
