"""Shared ultra-tall (5120p) banded OCR splitting, deduplication, and upscaled single-ROI OCR."""
from __future__ import annotations

from typing import Any, Iterator, Sequence

import cv2


def rect_xywh(box: Any) -> tuple[int, int, int, int] | None:
    """Extract ``(x, y, w, h)`` from a MaaFramework Rect or 4-element sequence."""
    if box is None:
        return None
    if all(hasattr(box, attr) for attr in ("x", "y", "w", "h")):
        return int(box.x), int(box.y), int(box.w), int(box.h)
    try:
        vals = tuple(int(v) for v in box)
    except TypeError:
        return None
    return vals[:4] if len(vals) >= 4 else None


def extract_ocr_items(result: Any, *, include_all: bool = False) -> list[Any]:
    """Normalize OCR recognition results into a flat list of item objects."""
    if not result:
        return []
    if include_all:
        rows = getattr(result, "all_results", None) or getattr(result, "filtered_results", None) or []
        return list(rows)
    if not getattr(result, "hit", False):
        return []
    filtered = getattr(result, "filtered_results", None)
    if filtered:
        return list(filtered)
    best = getattr(result, "best_result", None)
    return [best] if best is not None else []


def iter_vertical_bands(
    y_start: int,
    y_end: int,
    *,
    band_height: int = 620,
    overlap: int = 40,
) -> list[tuple[int, int]]:
    """Split vertical interval ``[y_start, y_end)`` into overlapping ``(y, h)`` bands."""
    if y_end <= y_start:
        return []
    total = y_end - y_start
    if total <= band_height:
        return [(y_start, total)]
    step = max(1, band_height - overlap)
    bands: list[tuple[int, int]] = []
    y = y_start
    while y < y_end:
        h = min(band_height, y_end - y)
        bands.append((y, h))
        if y + h >= y_end:
            break
        y += step
    return bands


def dedupe_ocr_items(
    items: Sequence[Any],
    existing: list[Any] | None = None,
    *,
    center_dx: float = 12.0,
    center_dy: float = 10.0,
) -> list[Any]:
    """Append OCR items whose bounding-box center is not a duplicate of an existing item."""
    merged = list(existing) if existing is not None else []
    centers: list[tuple[float, float]] = []
    for old in merged:
        xywh = rect_xywh(getattr(old, "box", None))
        if xywh is not None:
            centers.append((xywh[0] + xywh[2] / 2.0, xywh[1] + xywh[3] / 2.0))

    for item in items:
        xywh = rect_xywh(getattr(item, "box", None))
        if xywh is None:
            merged.append(item)
            continue
        cx, cy = xywh[0] + xywh[2] / 2.0, xywh[1] + xywh[3] / 2.0
        if not any(abs(cx - ox) < center_dx and abs(cy - oy) < center_dy for ox, oy in centers):
            merged.append(item)
            centers.append((cx, cy))
    return merged


def banded_ocr(
    rt,
    roi: Sequence[int],
    frame,
    *,
    expected: str = ".+",
    threshold: float = 0.65,
    max_single_height: int = 720,
    band_height: int = 620,
    overlap: int = 40,
    center_dx: float = 12.0,
    center_dy: float = 10.0,
    include_all: bool = False,
) -> list[Any]:
    """Run ``MaaNikki_Daily_OCR`` across a normal or tall ROI with cross-band deduplication."""
    rx, ry, rw, rh = (int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3]))
    if rh <= max_single_height:
        param: dict[str, Any] = {"roi": [rx, ry, rw, rh], "expected": expected}
        if not include_all:
            param["threshold"] = threshold
        result = rt.recognize("MaaNikki_Daily_OCR", param, image=frame)
        return extract_ocr_items(result, include_all=include_all)

    merged: list[Any] = []
    for by, bh in iter_vertical_bands(ry, ry + rh, band_height=band_height, overlap=overlap):
        param = {"roi": [rx, by, rw, bh], "expected": expected}
        if not include_all:
            param["threshold"] = threshold
        result = rt.recognize("MaaNikki_Daily_OCR", param, image=frame)
        items = extract_ocr_items(result, include_all=include_all)
        if items:
            merged = dedupe_ocr_items(items, merged, center_dx=center_dx, center_dy=center_dy)
    return merged


def iter_row_chunks(rows: Sequence[Any], chunk_size: int = 2) -> Iterator[Sequence[Any]]:
    """Yield consecutive row slices so each banded OCR crop stays below detector downscale limits."""
    step = max(1, int(chunk_size))
    for start in range(0, len(rows), step):
        yield rows[start:start + step]


def ocr_upscaled_roi(
    rt,
    frame,
    roi: Sequence[int],
    *,
    expected: str = ".+",
    threshold: float | None = 0.50,
    scale: float = 2.0,
    pad: int = 10,
    only_rec: bool = False,
) -> Any:
    """Upscale and border-pad a tight ROI before invoking ``MaaNikki_Daily_OCR``."""
    rx, ry, rw, rh = (int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3]))
    y0, y1 = max(0, ry), min(frame.shape[0], ry + rh)
    x0, x1 = max(0, rx), min(frame.shape[1], rx + rw)
    crop = frame[y0:y1, x0:x1]
    if crop.size == 0:
        return None
    up = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    padded = cv2.copyMakeBorder(up, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
    param: dict[str, Any] = {
        "roi": [0, 0, padded.shape[1], padded.shape[0]],
        "expected": expected,
    }
    if threshold is not None:
        param["threshold"] = threshold
    if only_rec:
        param["only_rec"] = True
    return rt.recognize("MaaNikki_Daily_OCR", param, image=padded)
