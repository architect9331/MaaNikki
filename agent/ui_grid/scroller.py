"""Unified grid scrolling, anti-hover parking, bottom double-scroll detection, and macOS scaling."""
from __future__ import annotations

from dataclasses import dataclass
import sys
from typing import Any, Callable, Sequence

import cv2
import numpy as np

from tall_window import clamp_capture_park_point

IS_DARWIN = sys.platform == "darwin"

# macOS phased trackpad scrolls travel ~6.4x-10x farther per unit than Windows wheel ticks.
MACOS_SCROLL_SCALE = (1.0 / 6.4) if IS_DARWIN else 1.0
MAC_BLESSING_SCROLL_STEP = 140
MIN_BLESSING_SCROLL_STEP = 20 if IS_DARWIN else 120


def scale_scroll_dy(dy: int, *, scale: float | None = None) -> int:
    """Scale wheel delta for the current platform."""
    factor = MACOS_SCROLL_SCALE if scale is None else scale
    return int(round(dy * factor))


def platform_scroll_layout(layout: dict, *, mac_step: int = MAC_BLESSING_SCROLL_STEP) -> dict:
    """Apply macOS wheel step adjustment to a blessing/inventory layout dict in place."""
    if IS_DARWIN:
        layout["scroll_step"] = mac_step
    return layout


def capture_park_point(rt, default: Sequence[int] = (640, 36)) -> list[int]:
    """Return a safe anti-hover cursor parking point clamped inside the active capture area."""
    hwnd, cap_size = rt._pointer_guard_context()
    return clamp_capture_park_point(hwnd, list(default), capture_size=cap_size)


@dataclass(frozen=True)
class ScrollProfile:
    """Explicit per-scene configuration for grid scrolling, parking, and bottom confirmation."""

    target: tuple[int, int] = (640, 360)
    park_point: tuple[int, int] = (640, 36)
    clamp_park: bool = True
    pre_pause: float = 0.1
    post_pause: float = 0.28
    park_pause: float = 0.12
    scale_for_platform: bool = False
    top_dy_regular: int = 14400
    top_dy_tall: int = 24000
    top_wait: float = 0.28
    top_max_steps: int = 12
    double_scroll_confirm: bool = True
    retry_points: tuple[tuple[int, int], ...] = ()
    retry_waits: tuple[float, ...] = ()


@dataclass
class ScrollAdvanceResult:
    """Outcome of a bounded downward grid scroll attempt with step fallback."""

    moved: bool
    at_bottom: bool
    delta: int | None
    frame: Any
    attempt_dy: int | None = None


def scroll_and_park(
    rt,
    dy: int,
    profile: ScrollProfile,
    *,
    target: Sequence[int] | None = None,
    wait_seconds: float | None = None,
    capture: bool = True,
) -> Any:
    """Hover scroll target, send wheel delta, park cursor out of grid, and optionally capture."""
    point = list(target) if target is not None else list(profile.target)
    actual_dy = scale_scroll_dy(dy) if profile.scale_for_platform else int(dy)
    wait_s = profile.post_pause if wait_seconds is None else wait_seconds
    park_pt = capture_park_point(rt, profile.park_point) if profile.clamp_park else list(profile.park_point)
    ok = (
        rt.action("TouchMove", target=point)
        and rt.pause(profile.pre_pause)
        and rt.action("Scroll", target=point, dx=0, dy=actual_dy)
        and rt.pause(wait_s)
        and rt.action("TouchMove", target=park_pt)
        and rt.pause(profile.park_pause)
    )
    if not ok:
        return None if capture else False
    return rt.capture() if capture else True


def grids_visually_same(
    first: np.ndarray | None,
    second: np.ndarray | None,
    *,
    occupied_rows: Sequence[tuple[int, int]] | None = None,
    row_band_fn: Callable[[np.ndarray, int, int], tuple[int, int, int, int] | None] | None = None,
    fallback_slice_fn: Callable[[np.ndarray], tuple[int, int, int, int]] | None = None,
    ncc_threshold: float = 0.94,
    min_patch_std: float = 4.0,
    mean_diff_threshold: float = 1.5,
    pixel_diff_threshold: int = 24,
    pixel_frac_threshold: float = 0.015,
) -> bool:
    """Compare two grid frames using occupied-row NCC with full-grid absdiff fallback."""
    if first is None or second is None or first.shape != second.shape:
        return False
    if occupied_rows and row_band_fn is not None:
        scores: list[float] = []
        f_gray = cv2.cvtColor(first, cv2.COLOR_BGR2GRAY)
        s_gray = cv2.cvtColor(second, cv2.COLOR_BGR2GRAY)
        picks = (
            list(occupied_rows)
            if len(occupied_rows) <= 3
            else [occupied_rows[0], occupied_rows[len(occupied_rows) // 2], occupied_rows[-1]]
        )
        for row_y, n_cols in picks:
            band = row_band_fn(first, row_y, n_cols)
            if band is None:
                continue
            y0, y1, x0, x1 = band
            p1 = f_gray[y0:y1, x0:x1]
            s_y0, s_y1 = max(0, y0 - 2), min(second.shape[0], y1 + 2)
            p2 = s_gray[s_y0:s_y1, x0:x1]
            if float(np.std(p1)) < min_patch_std or p2.shape[0] < p1.shape[0]:
                continue
            scores.append(float(np.max(cv2.matchTemplate(p2, p1, cv2.TM_CCOEFF_NORMED))))
        if scores:
            return float(np.median(scores)) >= ncc_threshold
    if fallback_slice_fn is None:
        diff = cv2.absdiff(first, second)
    else:
        y0, y1, x0, x1 = fallback_slice_fn(first)
        diff = cv2.absdiff(first[y0:y1, x0:x1], second[y0:y1, x0:x1])
    return float(np.mean(diff)) < mean_diff_threshold or float(np.mean(diff > pixel_diff_threshold)) < pixel_frac_threshold


def scroll_to_top(
    rt,
    profile: ScrollProfile,
    *,
    same_fn: Callable[[np.ndarray, np.ndarray], bool],
    initial_frame: np.ndarray | None = None,
    dy_override: int | None = None,
    is_tall: bool | None = None,
    double_confirm: bool = False,
    check_at_top: Callable[[np.ndarray], bool] | None = None,
    scroll_fn: Callable[[int, np.ndarray], np.ndarray | None] | None = None,
    on_after_capture: Callable[[np.ndarray], None] | None = None,
    return_none_on_exhaust: bool = False,
) -> np.ndarray | None:
    """Scroll upward repeatedly until ``check_at_top`` or ``same_fn`` confirms the top of list."""
    frame = initial_frame if initial_frame is not None else rt.capture()
    if frame is None:
        return None
    if check_at_top is not None and check_at_top(frame):
        return frame
    tall = (frame.shape[0] > 1200) if is_tall is None else bool(is_tall)
    scroll_dy = dy_override if dy_override is not None else (
        profile.top_dy_tall if tall else profile.top_dy_regular
    )
    do_scroll = scroll_fn or (
        lambda dy, _cur: scroll_and_park(rt, dy, profile, wait_seconds=profile.top_wait)
    )
    for _ in range(profile.top_max_steps):
        if rt.stopped or frame is None:
            return None
        after = do_scroll(scroll_dy, frame)
        if after is None:
            return None
        if on_after_capture is not None:
            on_after_capture(after)
        if check_at_top is not None and check_at_top(after):
            return after
        if same_fn(frame, after):
            if not double_confirm:
                return after
            confirm = do_scroll(scroll_dy, after)
            if confirm is None:
                return None
            if on_after_capture is not None:
                on_after_capture(confirm)
            if same_fn(after, confirm):
                return confirm
            frame = confirm
            continue
        frame = after
    return None if return_none_on_exhaust else frame


def advance_with_fallback(
    rt,
    frame: np.ndarray,
    step_dy: int,
    profile: ScrollProfile,
    *,
    same_fn: Callable[[np.ndarray, np.ndarray], bool],
    measure_fn: Callable[[np.ndarray, np.ndarray], int | None],
    step_divisors: Sequence[int] = (1, 2, 4),
    skip_double_confirm: bool = False,
    undo_wait: float | None = None,
    on_attempt: Callable[[int, bool, int | None], None] | None = None,
    on_undo: Callable[[np.ndarray], None] | None = None,
) -> ScrollAdvanceResult:
    """Scroll downward trying decreasing wheel steps, with double-scroll bottom confirmation and rewind."""
    cur_frame = frame
    rewind_wait = profile.post_pause if undo_wait is None else undo_wait
    for divisor in step_divisors:
        attempt_dy = step_dy // divisor if divisor != 1 else step_dy
        after = scroll_and_park(rt, attempt_dy, profile)
        if after is None:
            return ScrollAdvanceResult(moved=False, at_bottom=False, delta=None, frame=None, attempt_dy=attempt_dy)
        same = same_fn(cur_frame, after)
        delta = 0 if same else measure_fn(cur_frame, after)
        if same or delta == 0:
            if not profile.double_scroll_confirm or skip_double_confirm:
                return ScrollAdvanceResult(moved=True, at_bottom=True, delta=0, frame=after, attempt_dy=attempt_dy)
            after2 = scroll_and_park(rt, attempt_dy, profile)
            if after2 is None:
                return ScrollAdvanceResult(moved=False, at_bottom=False, delta=None, frame=None, attempt_dy=attempt_dy)
            same = same_fn(cur_frame, after2)
            delta = 0 if same else measure_fn(cur_frame, after2)
            if same or delta == 0:
                return ScrollAdvanceResult(moved=True, at_bottom=True, delta=0, frame=after2, attempt_dy=attempt_dy)
            after = after2
        if on_attempt is not None:
            on_attempt(attempt_dy, same, delta)
        if delta is not None and delta > 0:
            return ScrollAdvanceResult(moved=True, at_bottom=False, delta=delta, frame=after, attempt_dy=attempt_dy)
        undo = scroll_and_park(rt, -attempt_dy, profile, wait_seconds=rewind_wait)
        if undo is None:
            return ScrollAdvanceResult(moved=False, at_bottom=False, delta=None, frame=None, attempt_dy=attempt_dy)
        cur_frame = undo
        if on_undo is not None:
            on_undo(undo)
    return ScrollAdvanceResult(moved=False, at_bottom=False, delta=None, frame=cur_frame, attempt_dy=None)


def retry_stalled_scroll(
    rt,
    prev_frame: np.ndarray,
    dy: int,
    profile: ScrollProfile,
    *,
    moved_fn: Callable[[np.ndarray, np.ndarray], bool],
    schedule: Sequence[tuple[float, Sequence[int] | None]] | None = None,
) -> np.ndarray | None:
    """Retry a stalled wheel scroll with longer waits and alternate points before concluding bottom."""
    if schedule is None:
        points: list[Sequence[int] | None] = [None, *profile.retry_points]
        waits = list(profile.retry_waits)
        while len(waits) < len(points):
            waits.append(waits[-1] if waits else max(0.8, profile.post_pause))
        schedule = list(zip(waits, points))
    for wait_s, point in schedule:
        if rt.stopped:
            return None
        nxt = scroll_and_park(rt, dy, profile, target=point, wait_seconds=wait_s)
        if nxt is None:
            return None
        if moved_fn(prev_frame, nxt):
            return nxt
    return None


def double_scroll_bottom_check(
    advance_fn: Callable[[np.ndarray, Any], tuple[np.ndarray | None, int | None]],
    frame: np.ndarray,
    generation: Any,
) -> tuple[np.ndarray | None, int | None, bool, bool]:
    """Advance once, and if ``delta == 0`` confirm bottom with a second advance call.

    Returns ``(after, delta, at_bottom, failed_confirm)``.
    """
    after, delta = advance_fn(frame, generation)
    if after is None or delta is None:
        return after, delta, False, False
    if delta == 0:
        after, delta = advance_fn(after, generation)
        if after is None or delta is None:
            return after, delta, False, True
        if delta == 0:
            return after, 0, True, False
    return after, delta, False, False
