"""Card lattice detection, banded OCR, thumbnails, and grid scrolling for 服装焕新."""
from __future__ import annotations

import base64
import re
import sys

import cv2
import numpy as np

from ui_grid.band_ocr import extract_ocr_items, iter_row_chunks, ocr_upscaled_roi
from ui_grid.lattice import (
    LatticeSearchSpec,
    detect_occupied_rows,
    detect_periodic_rows_from_lut,
    has_card_texture,
)
from ui_grid.scroller import (
    ScrollProfile,
    capture_park_point,
    grids_visually_same,
    scroll_and_park,
    scroll_to_top,
)
from .glyph_match import clean_clothing_name, parse_style_major

COLS = 6
FIRST_X = 172
COL_PITCH = 176
CARD_W = 150
CARD_H = 188
ROW_PITCH_EXACT = 245.33
# One scroll step in the 16:9 window must stay inside what
# measure_rejuv_scroll_delta can see (~300 px). On macOS, trackpad-style
# scrolling moves ~1.7-2.1 px/unit so -75 moves ~half a row (~125-155 px).
REGULAR_STEP_DY = -75 if sys.platform == "darwin" else -480
GRID_TOP = 94
GRID_BOTTOM_MARGIN = 10
GRID_SCROLL_TARGET = [620, 360]

MAX_LEVEL = 10
RENEWED_LEVEL = 11
_LEVEL_CENTER_Y = 140
_LEVEL_LINE_TOLERANCE = 8
_NUMERIC_LEVEL_LABEL = re.compile(r"(?:等级|LV|级)[.:：]?\d{1,2}", re.I)

REJUV_SCROLL_PROFILE = ScrollProfile(
    target=(620, 360),
    park_point=(640, 36),
    clamp_park=True,
    pre_pause=0.10,
    post_pause=0.28,
    park_pause=0.12,
    top_dy_regular=14400,
    top_dy_tall=24000,
    top_wait=0.28,
    top_max_steps=12,
    double_scroll_confirm=True,
)


def parse_rejuv_level(text: str) -> int | None:
    cleaned = re.sub(r"\s+", "", str(text or ""))
    if not cleaned:
        return None
    upper = cleaned.upper()
    if "MAX" in upper or "МАХ" in upper:
        return MAX_LEVEL
    match = re.search(r"(?:等级|LV|级)\s*[.:：]?\s*(\d{1,2})", cleaned, re.IGNORECASE)
    if match:
        lv = int(match.group(1))
        return lv if 0 <= lv <= MAX_LEVEL else None
    full = re.fullmatch(r"(\d{1,2})", cleaned)
    if full:
        lv = int(full.group(1))
        return lv if 0 <= lv <= MAX_LEVEL else None
    return None


def _level_text(fragments: list[tuple[int, float, str]]) -> str:
    """Read one line of level text, ignoring digits in the artwork above it."""
    if not fragments:
        return ""
    # Y is relative to the card top. Prefer a complete label over a stray
    # digit, even when OCR gives both boxes equally high confidence.
    ordered = sorted(fragments, key=lambda f: abs(f[1] - _LEVEL_CENTER_Y))
    for _, _, label in ordered:
        if _NUMERIC_LEVEL_LABEL.fullmatch(label) or label.upper() in ("MAX", "МАХ"):
            return label
    # OCR can also split a real label into e.g. "等级", "1", "0".
    anchor = next((y for _, y, t in ordered if re.search(r"级|LV", t, re.I)), ordered[0][1])
    line = "".join(
        t for _, y, t in sorted(fragments, key=lambda f: f[0])
        if abs(y - anchor) <= _LEVEL_LINE_TOLERANCE
    )
    # An isolated digit above the label can come from the artwork alone.
    if line.isdecimal() and anchor < _LEVEL_CENTER_Y - _LEVEL_LINE_TOLERANCE:
        return ""
    return line


def detect_rejuv_rows(frame: np.ndarray, grid_top: int = GRID_TOP, grid_bottom: int | None = None) -> list[int]:
    """Detect all complete visible card row top Y coordinates in 服装焕新."""
    if frame is None:
        return []
    if grid_bottom is None:
        grid_bottom = frame.shape[0] - GRID_BOTTOM_MARGIN
    if grid_bottom - grid_top < CARD_H + 34:
        return []
    h_img, w_img = frame.shape[:2]
    # Left/right vertical card side borders vanish cleanly in the sky/title gap between rows.
    # Convert only the 12 narrow 7px border columns instead of grayscale-converting the full 1280px frame.
    bv = np.zeros(h_img, dtype=np.float32)
    for c in range(COLS):
        lx0 = FIRST_X + c * COL_PITCH - 2
        rx0 = FIRST_X + c * COL_PITCH + CARD_W - 3
        if lx0 >= 1 and lx0 + 6 <= w_img:
            lg = cv2.cvtColor(frame[:, lx0 - 1:lx0 + 6], cv2.COLOR_BGR2GRAY).astype(np.float32)
            l_mean = np.abs(np.diff(lg, axis=1)).mean(axis=1)
        else:
            l_mean = np.zeros(h_img, dtype=np.float32)
        if rx0 >= 1 and rx0 + 6 <= w_img:
            rg = cv2.cvtColor(frame[:, rx0 - 1:rx0 + 6], cv2.COLOR_BGR2GRAY).astype(np.float32)
            r_mean = np.abs(np.diff(rg, axis=1)).mean(axis=1)
        else:
            r_mean = np.zeros(h_img, dtype=np.float32)
        np.maximum(bv, l_mean + r_mean, out=bv)

    by_min = grid_top - CARD_H + 1
    by_max = h_img - 41
    if by_max < by_min:
        return []

    # Prefix sum LUT for all possible integer row-top coordinates `by` in O(h_img).
    cs = np.empty(h_img + 1, dtype=np.float64)
    cs[0] = 0.0
    np.cumsum(bv, dtype=np.float64, out=cs[1:])

    bys = np.arange(by_min, by_max + 1, dtype=np.int32)
    c0 = np.maximum(grid_top + 2, bys + 6)
    c1 = np.minimum(h_img, bys + 184)
    c_len = c1 - c0
    in_card = np.where(c_len > 10, (cs[np.maximum(c0, c1)] - cs[c0]) / np.maximum(c_len, 1), 0.0)

    g1_0 = np.maximum(grid_top + 2, bys - 36)
    g1_1 = np.maximum(grid_top + 2, bys - 2)
    g1_len = g1_1 - g1_0
    g1 = np.where(g1_len > 4, (cs[np.maximum(g1_0, g1_1)] - cs[g1_0]) / np.maximum(g1_len, 1), 0.0)

    g2_0 = np.minimum(h_img, bys + 190)
    g2_1 = np.minimum(h_img, bys + 238)
    g2_len = g2_1 - g2_0
    g2 = np.where(g2_len > 8, (cs[np.maximum(g2_0, g2_1)] - cs[g2_0]) / np.maximum(g2_len, 1), 0.0)

    score_lut = in_card - 1.5 * g1 - 1.5 * g2
    spec = LatticeSearchSpec(
        nominal_pitch=ROW_PITCH_EXACT,
        coarse_steps=245,
        pitch_delta=0.6,
        pitch_steps=13,
        phase_delta=3.0,
        phase_steps=13,
        origin_y=-180.0,
        min_eval_y=float(grid_top - CARD_H),
        max_eval_y=float(h_img - 40),
        min_keep_y=grid_top,
        max_keep_y=grid_bottom - 222,
        strict_lower=True,
        strict_upper=True,
    )
    return detect_periodic_rows_from_lut(spec, score_lut, by_min)


def is_card_present(frame: np.ndarray, bx: int, by: int) -> bool:
    if by < 0 or by + CARD_H > frame.shape[0] or bx < 0 or bx + CARD_W > frame.shape[1]:
        return False
    body = frame[by + 16:by + 166, bx + 12:bx + 138]
    gray = cv2.cvtColor(body, cv2.COLOR_BGR2GRAY)
    return has_card_texture(gray, min_std=9.0, edge_threshold=14, min_edge_ratio=0.005)


def has_renewed_star(frame: np.ndarray, bx: int, by: int) -> bool:
    """Detect the glowing 4-pointed compass badge at the top-right corner of renewed cards."""
    y0 = max(0, by - 4)
    y1 = min(frame.shape[0], by + 32)
    x0 = max(0, bx + 112)
    x1 = min(frame.shape[1], bx + CARD_W)
    roi = frame[y0:y1, x0:x1]
    if roi.size == 0:
        return False
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    return int(np.sum(gray > 235)) >= 25


def encode_card_thumbnail(crop: np.ndarray | None) -> str | None:
    """Encode an unmatched card crop as a compact JPEG data URL (~5-8 KB) for manual confirmation."""
    if crop is None or crop.size == 0:
        return None
    h, w = crop.shape[:2]
    if h < 20 or w < 20:
        return None
    target_w = 136
    target_h = max(24, int(round(h * (target_w / float(w)))))
    resized = cv2.resize(crop, (target_w, target_h), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", resized, [int(cv2.IMWRITE_JPEG_QUALITY), 78])
    if not ok:
        return None
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")


def extract_card_crop(frame: np.ndarray, bx: int, by: int) -> np.ndarray | None:
    if frame is None:
        return None
    y0 = max(0, by - 4)
    y1 = min(frame.shape[0], by + 226)
    x0 = max(0, bx - 6)
    x1 = min(frame.shape[1], bx + CARD_W + 6)
    if y1 - y0 < 40 or x1 - x0 < 40:
        return None
    return frame[y0:y1, x0:x1].copy()


def is_blank_card_crop(crop: np.ndarray | None) -> bool:
    """Require a missing style strip, name and both borders on a full-size crop."""
    if crop is None or crop.shape[:2] != (230, CARD_W + 12):
        return False
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY).astype(np.int16)
    dx = np.abs(np.diff(gray, axis=1))
    dy = np.abs(np.diff(gray, axis=0))
    edges = dx[:-1, :] + dy[:, :-1] > 14
    # Coordinates include extract_card_crop's 6px horizontal and 4px top padding.
    if edges[172:193, 12:150].mean() >= 0.10 or edges[198:225, 12:150].mean() >= 0.09:
        return False
    # A bubble may have sharp edges on a few rows. A card has long vertical sides.
    return all(np.median(side.max(axis=1)) < 4 for side in (dx[26:160, 2:12], dx[26:160, 150:160]))


def read_single_ocr(
    rt,
    frame: np.ndarray,
    roi: list[int],
    expected: str,
    *,
    threshold: float = 0.50,
    scale: float = 2.0,
    only_rec: bool = False,
) -> str:
    res = ocr_upscaled_roi(
        rt,
        frame,
        roi,
        expected=expected,
        threshold=threshold,
        scale=scale,
        pad=10,
        only_rec=only_rec,
    )
    items = extract_ocr_items(res)
    if items:
        return "".join(getattr(item, "text", "") or "" for item in items).strip()
    if only_rec:
        return ""
    return rt.text(roi, image=frame).strip()


def _read_single_level(rt, frame: np.ndarray, bx: int, by: int) -> int | None:
    """Keep the OCR boxes for both retries so we can select the same line as in band OCR."""
    top, scale, pad = 118, 2, 10
    roi = [bx + 18, by + top, 114, 36]
    enlarged = ocr_upscaled_roi(
        rt, frame, roi, expected=r"(?:MAX|等级\d+|\d+)", threshold=0.55, scale=scale, pad=pad,
    )
    for upscaled in (True, False):
        result = enlarged if upscaled else rt.recognize(
            "MaaNikki_Daily_OCR", {"roi": roi, "expected": ".+"}, image=frame,
        )
        fragments = []
        for item in extract_ocr_items(result):
            x, y, _, h = item.box
            cy = y + h / 2
            # The enlarged image uses padded crop coordinates, the original uses screen coordinates.
            card_y = top + (cy - pad) / scale if upscaled else cy - by
            text = re.sub(r"\s+", "", item.text or "")
            if text:
                fragments.append((x, card_y, text))
        level = parse_rejuv_level(_level_text(fragments))
        if level is not None:
            return level
    return None


def retry_unmatched_card_ocr(
    rt,
    frame: np.ndarray,
    bx: int,
    by: int,
    style_major: int | None,
) -> tuple[list[str], int | None]:
    """Run high-res single-card name re-OCR (det+rec and tight only_rec) plus style-pill read."""
    extra_names: list[str] = []
    name_roi = [bx - 8, by + 192, 166, 34]
    nm_hi = read_single_ocr(rt, frame, name_roi, ".+", threshold=0.40, scale=3.0)
    if clean_clothing_name(nm_hi):
        extra_names.append(nm_hi)

    rx, ry, rw, rh = name_roi
    crop = frame[max(0, ry):min(frame.shape[0], ry + rh), max(0, rx):min(frame.shape[1], rx + rw)]
    if crop.size > 0:
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        thresh = max(135.0, float(np.percentile(gray, 84)))
        ys, xs = np.where(gray >= thresh)
        if len(xs) >= 12:
            tx0 = max(0, int(xs.min()) - 5)
            tx1 = min(crop.shape[1], int(xs.max()) + 6)
            ty0 = max(0, int(ys.min()) - 3)
            ty1 = min(crop.shape[0], int(ys.max()) + 4)
            if tx1 - tx0 >= 14 and ty1 - ty0 >= 10:
                tight_roi = [max(0, rx) + tx0, max(0, ry) + ty0, tx1 - tx0, ty1 - ty0]
                nm_rec = read_single_ocr(rt, frame, tight_roi, ".+", threshold=0.40, scale=3.0, only_rec=True)
                if clean_clothing_name(nm_rec) and nm_rec not in extra_names:
                    extra_names.append(nm_rec)

    resolved_style = style_major
    if resolved_style is None:
        style_raw = read_single_ocr(
            rt,
            frame,
            [bx + 2, by + 168, 66, 26],
            r"典雅|清新|甜美|性感|帅气",
            threshold=0.45,
            scale=2.0,
        )
        resolved_style = parse_style_major(style_raw)
    return extra_names, resolved_style


def batch_read_rows_ocr(
    rt,
    frame: np.ndarray,
    rows: list[tuple[int, list[int]]],
) -> dict[tuple[int, int], tuple[str, int | None, bool, int | None]]:
    """Read (name_raw, level, renewed, style_major) for active columns using <=480px OCR bands."""
    if not rows:
        return {}
    level_by_cell: dict[tuple[int, int], tuple[int | None, bool]] = {}
    name_by_cell: dict[tuple[int, int], str] = {}
    style_by_cell: dict[tuple[int, int], int | None] = {}

    for chunk in iter_row_chunks(rows, chunk_size=2):
        top_y = max(GRID_TOP, min(by for by, _ in chunk) + 114)
        bot_y = min(frame.shape[0], max(by for by, _ in chunk) + 234)
        band_roi = [FIRST_X - 10, top_y, 1080, bot_y - top_y]
        res = rt.recognize("MaaNikki_Daily_OCR", {
            "roi": band_roi,
            "expected": ".+",
            "threshold": 0.55,
        }, image=frame)
        items = extract_ocr_items(res)

        lv_frags: dict[tuple[int, int], list[tuple[int, float, str]]] = {}
        style_frags: dict[tuple[int, int], list[tuple[float, str]]] = {}
        name_frags: dict[tuple[int, int], list[tuple[float, str]]] = {}
        for item in items:
            ix, iy, iw, ih = list(item.box)
            cx = ix + iw / 2.0
            cy = iy + ih / 2.0
            col = round((cx - (FIRST_X + CARD_W / 2.0)) / COL_PITCH)
            if not (0 <= col < COLS):
                continue
            bx = FIRST_X + col * COL_PITCH
            if cx < bx - 12 or cx > bx + CARD_W + 12:
                continue
            matched_by = min((by for by, _ in chunk), key=lambda r_by: abs(cy - (r_by + 168.0)))
            txt = (getattr(item, "text", "") or "").strip()
            if not txt:
                continue
            if matched_by + 112 <= cy <= matched_by + 158:
                lv_frags.setdefault((matched_by, col), []).append((ix, cy - matched_by, re.sub(r"\s+", "", txt)))
            elif matched_by + 164 <= cy < matched_by + 192:
                style_frags.setdefault((matched_by, col), []).append((ix, txt))
            elif matched_by + 192 <= cy <= matched_by + 232:
                name_frags.setdefault((matched_by, col), []).append((ix, txt))

        for by, cols in chunk:
            for col in cols:
                lv_txt = _level_text(lv_frags.get((by, col), []))
                lv = parse_rejuv_level(lv_txt)
                explicit = lv is not None and _NUMERIC_LEVEL_LABEL.fullmatch(lv_txt) is not None
                level_by_cell[(by, col)] = (lv, explicit)
                st_txt = "".join(t for _, t in sorted(style_frags.get((by, col), []), key=lambda p: p[0]))
                style_by_cell[(by, col)] = parse_style_major(st_txt)
                nm_txt = "".join(t for _, t in sorted(name_frags.get((by, col), []), key=lambda p: p[0]))
                name_by_cell[(by, col)] = nm_txt

    out: dict[tuple[int, int], tuple[str, int | None, bool, int | None]] = {}
    for by, cols in rows:
        for col in cols:
            bx = FIRST_X + col * COL_PITCH
            # Hover highlights can look like a star. A complete numeric label
            # rules it out, but MAX, a bare digit or missing OCR do not.
            lv, explicit = level_by_cell[(by, col)]
            renewed = not explicit and has_renewed_star(frame, bx, by)
            if renewed:
                lv = RENEWED_LEVEL
            elif lv is None:
                lv = _read_single_level(rt, frame, bx, by)
            nm = name_by_cell.get((by, col), "")
            if not clean_clothing_name(nm):
                nm = read_single_ocr(rt, frame, [bx - 4, by + 193, 158, 34], ".+", threshold=0.45)
            out[(by, col)] = (nm, lv, renewed, style_by_cell.get((by, col)))
    return out


def same_rejuv_grid(
    first: np.ndarray | None,
    second: np.ndarray | None,
    occupied_rows: list[tuple[int, int]] | None = None,
) -> bool:
    def _row_band(img: np.ndarray, by: int, n_cols: int):
        y0, y1 = max(GRID_TOP + 6, by + 14), min(img.shape[0] - 20, by + 150)
        x0, x1 = FIRST_X + 8, min(img.shape[1] - 20, FIRST_X + max(1, n_cols) * COL_PITCH - 24)
        if y1 - y0 < 60 or x1 - x0 < 80:
            return None
        return y0, y1, x0, x1

    def _fallback_slice(img: np.ndarray):
        y1 = max(GRID_TOP + 20, img.shape[0] - 24)
        return GRID_TOP + 6, y1, 168, 1224

    return grids_visually_same(
        first,
        second,
        occupied_rows=occupied_rows,
        row_band_fn=_row_band,
        fallback_slice_fn=_fallback_slice,
        ncc_threshold=0.94,
        min_patch_std=5.0,
    )


def park_point(rt) -> list[int]:
    return capture_park_point(rt, (640, 36))


def scroll_rejuv_and_park(rt, dy: int, wait_seconds: float) -> np.ndarray | None:
    return scroll_and_park(rt, dy, REJUV_SCROLL_PROFILE, wait_seconds=wait_seconds, capture=True)


def detect_occupied_rejuv_rows(frame: np.ndarray, row_ys: list[int]) -> list[tuple[int, list[int]]]:
    """Return [(by, present_cols)] for rows with visible cards before empty space."""
    return detect_occupied_rows(
        row_ys,
        COLS,
        lambda by, col: is_card_present(frame, FIRST_X + col * COL_PITCH, by),
        stop_on_partial_left_aligned=True,
    )


def scroll_rejuv_to_top(rt) -> np.ndarray | None:
    def _same(before: np.ndarray, after: np.ndarray) -> bool:
        grid_bottom = before.shape[0] - GRID_BOTTOM_MARGIN
        row_ys = detect_rejuv_rows(before, grid_top=GRID_TOP, grid_bottom=grid_bottom)
        occ = [(by, len(cols)) for by, cols in detect_occupied_rejuv_rows(before, row_ys)]
        return same_rejuv_grid(before, after, occ)

    return scroll_to_top(rt, REJUV_SCROLL_PROFILE, same_fn=_same)


def is_card_artwork_present(frame: np.ndarray, bx: int, by: int, grid_bottom: int) -> bool:
    y1 = min(frame.shape[0], grid_bottom, by + 146)
    if (
        by < GRID_TOP
        or y1 - (by + 16) < 72
        or bx < 0
        or bx + CARD_W > frame.shape[1]
    ):
        return False
    body = frame[by + 16:y1, bx + 12:bx + 138]
    gray = cv2.cvtColor(body, cv2.COLOR_BGR2GRAY)
    return has_card_texture(gray, min_std=9.0, edge_threshold=14, min_edge_ratio=0.005)


def build_scroll_anchors(
    frame: np.ndarray,
    occ_rows: list[tuple[int, list[int]]],
    grid_bottom: int,
) -> list[tuple[int, int]]:
    anchors = [(by, len(cols)) for by, cols in occ_rows]
    if occ_rows and len(occ_rows[-1][1]) == COLS:
        next_by = int(round(occ_rows[-1][0] + ROW_PITCH_EXACT))
        if next_by + 96 <= min(frame.shape[0], grid_bottom):
            extra_cols = 0
            for col in range(COLS):
                bx = FIRST_X + col * COL_PITCH
                if not is_card_artwork_present(frame, bx, next_by, grid_bottom):
                    break
                extra_cols += 1
            if extra_cols > 0:
                anchors.append((next_by, extra_cols))
    return anchors


def measure_rejuv_scroll_delta(
    before: np.ndarray,
    after: np.ndarray,
    occupied_rows: list[tuple[int, int]],
) -> int | None:
    if before is None or after is None or before.shape != after.shape or not occupied_rows:
        return None
    grid_bottom = before.shape[0] - GRID_BOTTOM_MARGIN
    anchors = [(cy, n_cols) for cy, n_cols in reversed(occupied_rows) if cy >= GRID_TOP][:4]
    b_gray = cv2.cvtColor(before, cv2.COLOR_BGR2GRAY)
    a_gray = cv2.cvtColor(after, cv2.COLOR_BGR2GRAY)
    votes: list[int] = []
    for cy, n_cols in anchors:
        x0 = FIRST_X + 10
        x1 = min(before.shape[1] - 10, FIRST_X + max(1, n_cols) * COL_PITCH - 24)
        bands = [(cy + 16, min(grid_bottom, cy + 146))]
        if cy + 186 <= grid_bottom:
            bands.append((cy + 86, cy + 186))
        for t0, t1 in bands:
            if t1 - t0 < 72:
                continue
            tmpl = b_gray[t0:t1, x0:x1]
            if tmpl.shape[1] < 80 or float(np.std(tmpl)) < 4.0:
                continue
            low = GRID_TOP
            high = min(t0 + 12, grid_bottom - tmpl.shape[0])
            if high < low + 8:
                continue
            search = a_gray[low:high + tmpl.shape[0], x0:x1]
            res = cv2.matchTemplate(search, tmpl, cv2.TM_CCOEFF_NORMED).ravel()
            best_idx = int(np.argmax(res))
            if float(res[best_idx]) >= 0.86:
                votes.append(t0 - (low + best_idx))
                break
    if not votes:
        return None
    delta = int(round(float(np.median(votes))))
    return delta if delta >= 0 else None


def detect_grid_cards_with_retry(
    rt,
    frame: np.ndarray,
    *,
    prev_grid_frame: np.ndarray | None = None,
    max_wait_seconds: float = 1.5,
    poll_interval: float = 0.15,
) -> tuple[np.ndarray, list[int], list[tuple[int, list[int]]], bool]:
    """Detect visible card rows, retrying briefly only when the grid is empty, stale, or populating."""
    from task_control import task_time

    def _eval(cur: np.ndarray) -> tuple[list[int], list[tuple[int, list[int]]], bool]:
        cur_bottom = cur.shape[0] - GRID_BOTTOM_MARGIN
        r_ys = detect_rejuv_rows(cur, grid_top=GRID_TOP, grid_bottom=cur_bottom)
        occ = detect_occupied_rejuv_rows(cur, r_ys) if r_ys else []
        stale = bool(
            prev_grid_frame is not None
            and occ
            and same_rejuv_grid(cur, prev_grid_frame, [(by, len(cols)) for by, cols in occ])
        )
        return r_ys, occ, stale

    def _card_count(occ: list[tuple[int, list[int]]]) -> int:
        return sum(len(cols) for _, cols in occ)

    def _has_row_gap(occ: list[tuple[int, list[int]]]) -> bool:
        for idx_r, (_by, cols) in enumerate(occ):
            if not cols:
                continue
            if len(cols) < max(cols) + 1:
                return True
            if idx_r < len(occ) - 1 and len(cols) < COLS:
                return True
        return False

    row_ys, occ_rows, stale = _eval(frame)
    waited_from_unready = False
    deadline = task_time.monotonic() + max_wait_seconds

    while (not occ_rows or stale) and not rt.stopped:
        if task_time.monotonic() >= deadline:
            break
        if not rt.pause(poll_interval):
            break
        fresh = rt.capture()
        if fresh is None:
            break
        waited_from_unready = True
        frame = fresh
        row_ys, occ_rows, stale = _eval(frame)

    if occ_rows and not stale and not rt.stopped:
        has_gap = _has_row_gap(occ_rows)
        is_partial = has_gap or len(occ_rows[-1][1]) < COLS or len(occ_rows) < len(row_ys)
        if waited_from_unready or is_partial:
            prev_count = _card_count(occ_rows)
            for settle_step in range(4):
                if rt.stopped or (settle_step > 0 and task_time.monotonic() >= deadline):
                    break
                if not rt.pause(poll_interval):
                    break
                fresh = rt.capture()
                if fresh is None:
                    break
                r2, o2, s2 = _eval(fresh)
                if s2 or not o2:
                    break
                new_count = _card_count(o2)
                if new_count >= prev_count:
                    frame, row_ys, occ_rows = fresh, r2, o2
                if new_count <= prev_count and not (_has_row_gap(occ_rows) and settle_step < 2):
                    break
                prev_count = new_count

    return frame, row_ys, occ_rows, stale
