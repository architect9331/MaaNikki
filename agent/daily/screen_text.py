"""One full OCR pass for a loop's entry frame. Never cache across captures."""
from typing import NamedTuple
from unicodedata import normalize

from ui_grid import banded_ocr, rect_xywh


class ScreenLine(NamedTuple):
    text: str
    box: tuple[int, int, int, int]


def screen_text(rt, frame):
    """Keep the text and click bounds together for all checks on this frame."""
    if frame is None or rt.stopped:
        return []
    height, width = frame.shape[:2]
    generation = rt.observation_generation()
    items = banded_ocr(rt, [0, 0, width, height], frame)
    if rt.stopped or generation != rt.observation_generation():
        return []
    lines = []
    for item in items:
        try:
            box = rect_xywh(getattr(item, "box", None))
        except (TypeError, ValueError, OverflowError):
            continue
        if box is None:
            continue
        x, y, w, h = box
        if w <= 0 or h <= 0 or not (0 <= x <= width-w and 0 <= y <= height-h):
            continue
        text = "".join(normalize("NFKC", item.text or "").split())
        if text:
            lines.append(ScreenLine(text, box))
    return lines
