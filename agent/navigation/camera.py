"""Camera-cone direction from recorded map terrain, independent of route tasks."""
from __future__ import annotations

from functools import lru_cache

import cv2
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from scipy.signal import find_peaks
from task_control import task_time as time
from .frames import minimap_crop
from .matching import align_reference, luma
from .models import NavigationError


_KERNEL_7 = np.ones((7, 7), np.uint8)
_KERNEL_3 = np.ones((3, 3), np.uint8)


@lru_cache(maxsize=16)
def _smooth_weights(radius: int) -> np.ndarray:
    return np.array([radius - abs(n) for n in range(1 - radius, radius)], dtype=np.int64)


@lru_cache(maxsize=8)
def _annulus_mask(h: int, w: int) -> np.ndarray:
    yy, xx = np.indices((h, w), dtype=np.float32)
    r = np.hypot(xx - w / 2.0, yy - h / 2.0)
    return (r >= 20.0) & (r <= 72.0)


@lru_cache(maxsize=4)
def _polar_tables(d: int = 204, pad: int = 8):
    r0, r1 = d * 2 // 10, d * 7 // 10
    rows = np.arange(r0, r1, dtype=np.float32)[:, None]
    cols = (np.arange(-pad, d + pad, dtype=np.int32) % d).astype(np.float32)[None, :]
    angle = cols * (2.0 * np.pi / d)
    half = d / 2.0
    map_x = (half + (rows * 0.5) * np.cos(angle)).astype(np.float32)
    map_y = (half + (rows * 0.5) * np.sin(angle)).astype(np.float32)
    map1_lin, map2_lin = cv2.convertMaps(map_x, map_y, cv2.CV_16SC2)
    map1_nn, map2_nn = cv2.convertMaps(map_x, map_y, cv2.CV_16SC2, nninterpolation=True)
    radial_fade = np.linspace(1.0, 1.4, (r1 - r0) * 2, dtype=np.float32)[:, None]
    return map1_lin, map2_lin, map1_nn, map2_nn, radial_fade


@lru_cache(maxsize=8)
def _remember_polar(h: int, w: int):
    yy, xx = np.indices((h, w), dtype=np.float32)
    xx, yy = xx - w / 2.0, yy - h / 2.0
    angles = np.degrees(np.arctan2(xx, -yy))
    radius = np.hypot(xx, yy)
    ring = (radius > 18.0) & (radius < 76.0)
    return angles, ring


def _find_peaks_height_1d(arr: np.ndarray, height: float) -> np.ndarray:
    """Exact NumPy equivalent of `scipy.signal.find_peaks(arr, height=height)[0]`."""
    n = arr.size
    if n < 3:
        return np.empty(0, dtype=np.intp)
    cand = np.flatnonzero(arr[1:-1] >= height) + 1
    if cand.size == 0:
        return cand
    vals = arr[cand]
    left = arr[cand - 1]
    right = arr[cand + 1]
    strict = (vals > left) & (vals > right)
    plateau_mask = (vals > left) & (vals == right)
    if not np.any(plateau_mask):
        return cand[strict]
    peaks = list(cand[strict])
    for idx in cand[plateau_mask]:
        val = arr[idx]
        j = int(idx) + 1
        while j < n - 1 and arr[j] == val:
            j += 1
        if arr[j] < val:
            peaks.append((int(idx) + j - 1) // 2)
    peaks.sort()
    return np.asarray(peaks, dtype=np.intp)


class CameraBackground:
    """Short-lived terrain translated with the player's local displacement."""

    MAX_SHIFT_PIXELS = 24

    def __init__(self):
        self.reset()

    def reset(self):
        self.origin = None
        self.image = None
        self.valid = None
        self.candidate = None
        self.created_at = 0.0

    def aligned(self, x, y, scale, shape):
        if self.origin is None:
            return None
        shift = ((self.origin[0]-x)/scale, (self.origin[1]-y)/scale)
        if (np.hypot(*shift) > self.MAX_SHIFT_PIXELS
                or time.monotonic()-self.created_at > 30 or self.image.shape != shape):
            self.reset()
            return None
        transform = np.float32([[1, 0, shift[0]], [0, 1, shift[1]]])
        size = (shape[1], shape[0])
        image = cv2.warpAffine(self.image, transform, size, flags=cv2.INTER_LINEAR)
        valid = cv2.warpAffine(self.valid.astype(np.float32), transform, size,
                               flags=cv2.INTER_LINEAR) >= .99
        return image, valid

    def remember(self, observed, x, y, heading, confidence, *, strong_edges):
        if self.image is not None:
            return
        if heading is None or confidence < .7 or not strong_edges:
            self.candidate = None
            return
        now = time.monotonic()
        previous = self.candidate
        self.candidate = (x, y, heading, now)
        if (previous is None or np.hypot(x-previous[0], y-previous[1]) > .5
                or abs((heading-previous[2]+180) % 360-180) > 5 or now-previous[3] > 2):
            return
        angles, ring = _remember_polar(*observed.shape)
        # Only retain terrain outside the confirmed light cone and the player
        # icon. Subsequent turns can then expose a cone over unrecorded terrain.
        self.valid = (np.abs((angles-heading+180) % 360-180) > 60) & ring
        self.image = observed.copy()
        self.origin = (x, y)
        self.created_at = now


def circular_smooth(values, radius):
    arr = np.asarray(values)
    if radius <= 1:
        return arr.copy()
    pad = radius - 1
    weights = _smooth_weights(radius)
    padded = np.concatenate((arr[..., -pad:], arr, arr[..., :pad]), axis=-1)
    windows = sliding_window_view(padded, 2 * radius - 1, axis=-1)
    if np.issubdtype(arr.dtype, np.integer):
        return ((windows * weights) // radius).sum(axis=-1)
    return np.floor((windows * weights) / radius).sum(axis=-1)


def prominence(values):
    length = values.size
    peaks, info = find_peaks(np.tile(values, 3), height=0, prominence=10)
    heights = sorted((height for p, height in zip(peaks, info["peak_heights"]) if length <= p < 2*length), reverse=True)
    return float((heights[0]-heights[1])/heights[0]) if len(heights) > 1 and heights[0] else 1.0


def camera_heading(reference, map_image, spec, x, y, *, terrain=None):
    observed = luma(minimap_crop(reference, padding=2, spec=spec))
    scale = spec.scale/1.5
    radius = 102*scale
    left, top = max(0, int(x-radius*1.15)), max(0, int(y-radius*1.15))
    background = map_image[top:min(spec.height, int(y+radius*1.15)), left:min(spec.width, int(x+radius*1.15))]
    background = cv2.resize(background, None, fx=1/scale, fy=1/scale, interpolation=cv2.INTER_LINEAR)
    if min(background.shape) < 204:
        diagnostics = {"method": "camera_background_unavailable"}
        return None, 0.0, diagnostics
    try:
        aligned, valid = align_reference(background, observed)
    except NavigationError:
        return None, 0.0, {"method": "camera_background_unavailable"}
    incomplete = not bool(valid.all())
    # Mask before the blur/remap/derivative chain. Masking only the final polar
    # gradient leaves the neutral fill boundary looking like a cone edge.
    if not incomplete:
        gradient_valid = None
    else:
        gradient_valid = cv2.erode(valid.astype(np.uint8), _KERNEL_7)
    live_pixels = 0
    cached = terrain.aligned(x, y, scale, observed.shape) if (incomplete and terrain is not None) else None
    if incomplete and cached is not None:
        image, known = cached
        fill = known & ~valid
        aligned[fill] = image[fill]
        valid |= fill
        # Keep the seam between recorded and live brightness out of derivatives.
        gradient_valid |= cv2.erode(fill.astype(np.uint8), _KERNEL_7)
        live_pixels = int(fill.sum())
    ratio = (255.0 - aligned.astype(np.float32)) / (255.0 - observed.astype(np.float32) + 0.1)
    # Nighttime, dark-water, or multi-layer minimap shading can darken observed
    # terrain relative to the reference map, scaling non-cone ratios below 1.0
    # and attenuating cone-edge Scharr gradients. Because the 90-degree view
    # cone covers only 25% of the circle, the 40th percentile across the valid
    # evaluation annulus (0.2R..0.7R) tracks the non-cone background ratio.
    annulus_base = _annulus_mask(*observed.shape)
    annulus = annulus_base if not incomplete else (valid & annulus_base)
    bg_gain = 1.0
    ann_vals = ratio[annulus]
    n_ann = ann_vals.size
    if n_ann >= 400:
        # Exact linear-time 40th percentile via partition (same interpolation as np.percentile)
        pos = 0.4 * (n_ann - 1)
        lo = int(pos)
        hi = min(n_ann - 1, lo + 1)
        part = np.partition(ann_vals, (lo, hi))
        base_ratio = float(part[lo] + (part[hi] - part[lo]) * (pos - lo))
        if 0.35 <= base_ratio < 0.92:
            bg_gain = min(2.0, 1.0 / base_ratio)
    cone = np.clip(ratio * (64.0 * bg_gain), 0.0, 255.0).astype(np.uint8)
    if incomplete:
        cone[~valid] = 64
    cone = cv2.GaussianBlur(cone, (3, 3), 0)
    d = 204
    pad = 8
    map1_lin, map2_lin, map1_nn, map2_nn, radial_fade = _polar_tables(d, pad)
    polar_u8 = cv2.remap(cone, map1_lin, map2_lin, cv2.INTER_LINEAR)
    polar_u8_2x = cv2.resize(polar_u8, None, fx=2, fy=2, interpolation=cv2.INTER_LINEAR)
    # The minimap light-cone shader fades radially from 0.2R to 0.7R; compensate
    # the outer radial rows before the uniform peak height gate.
    gradient = cv2.Scharr(polar_u8_2x, cv2.CV_32F, 1, 0) * radial_fade
    polar_h = polar_u8_2x.shape[0]
    if gradient_valid is not None:
        polar_valid = cv2.remap(gradient_valid, map1_nn, map2_nn, cv2.INTER_NEAREST)
        polar_valid = cv2.resize(polar_valid, None, fx=2, fy=2, interpolation=cv2.INTER_NEAREST)
        polar_valid = cv2.erode(polar_valid, _KERNEL_3)
        gradient[polar_valid == 0] = 0
    width = d*2
    pad2 = pad*2
    padded_width = width+2*pad2
    grad_flat = gradient.ravel()
    rising_peaks = _find_peaks_height_1d(grad_flat, 150.0)
    falling_peaks = _find_peaks_height_1d(-grad_flat, 150.0)
    rising_r, rising_c = divmod(rising_peaks, padded_width)
    falling_r, falling_c = divmod(falling_peaks, padded_width)
    rising_keep = (rising_c >= pad2) & (rising_c < pad2+width)
    falling_keep = (falling_c >= pad2) & (falling_c < pad2+width)
    rising_r, rising_c = rising_r[rising_keep], rising_c[rising_keep]-pad2
    falling_r, falling_c = falling_r[falling_keep], falling_c[falling_keep]-pad2
    rising = np.bincount(rising_c, minlength=width)
    falling = np.bincount(falling_c, minlength=width)
    rising_rows = np.zeros((polar_h, width), bool)
    falling_rows = np.zeros((polar_h, width), bool)
    rising_rows[rising_r, rising_c] = True
    falling_rows[falling_r, falling_c] = True
    left_edge, right_edge = np.maximum(rising-falling, 0), np.maximum(falling-rising, 0)
    # circular_smooth is shift-equivariant; compute smoothed right_edge once instead of 7x.
    smooth_r6 = circular_smooth(right_edge, 6)
    smooth_r20 = circular_smooth(right_edge, 20)
    q = width // 4
    shifts = (-3, -2, -1, 0, 1, 2, 3)
    raw_profiles = np.empty((len(shifts), width), dtype=np.int64)
    for idx_s, shift in enumerate(shifts):
        # np.roll(a, k) equals taking elements starting at (-k) % width
        s6 = (-q + shift) % width
        s20 = shift % width
        r6 = smooth_r6 if s6 == 0 else np.concatenate((smooth_r6[-s6:], smooth_r6[:-s6]))
        r20 = smooth_r20 if s20 == 0 else np.concatenate((smooth_r20[-s20:], smooth_r20[:-s20]))
        raw_profiles[idx_s] = left_edge * r6 - (left_edge * r20) // 5
    profiles = np.maximum(circular_smooth(raw_profiles, 6), 1)
    signal = profiles.max(axis=0)
    if prominence(signal) <= .3:
        signal = circular_smooth(signal*profiles.mean(axis=0)*profiles.min(axis=0), 4)
    if not rising.any() or not falling.any() or float(signal.max()) <= 1 or np.ptp(signal) <= 0:
        diagnostics = {"method": "cone_boundaries", "edges": 0,
                       "live_background_pixels": live_pixels, "incomplete": incomplete}
        return None, 0.0, diagnostics
    # Evaluate separated angular peaks before selecting a direction. A bright
    # road can win the relative peak score without forming two radial rays.
    peaks = find_peaks(np.tile(signal, 3), distance=width//24)[0]
    peaks = [int(peak-width) for peak in peaks if width <= peak < 2*width]
    peaks.sort(key=lambda peak: float(signal[peak]), reverse=True)
    coverage_floor = .1 if live_pixels else .2
    runner_up_strength = float(signal[peaks[1]]) if len(peaks) > 1 else 1.0
    candidates = []
    for rank, boundary in enumerate(peaks):
        left_bins = (boundary+np.arange(-6, 7)) % width
        right_bins = (boundary+width//4+np.arange(-9, 10)) % width
        # Polar columns are 2x upsampled (0.88 deg/bin) around the minimap
        # center, so a straight cone ray steps across 2-4 adjacent bins from
        # inner to outer radius. Sum net-polarity peaks over a 3-bin (~2.6 deg)
        # local ray band; 1D peak spacing prevents any radial row from counting
        # twice across three adjacent bins.
        support = [int(np.convolve(left_edge[left_bins], (1, 1, 1), mode="valid").max()),
                   int(np.convolve(right_edge[right_bins], (1, 1, 1), mode="valid").max())]
        rows = [rising_rows[:, left_bins].any(axis=1), falling_rows[:, right_bins].any(axis=1)]
        radial_coverage = [float(value.mean()) for value in rows]
        halves = [float(part.mean()) for value in rows for part in np.array_split(value, 2)]
        # Keep the existing missing-background support allowance, while accounting
        # for ~85% 3-bin slice capture on 4-bin tilted rays and allowing a single
        # icon-occluded half-ray when the primary 90-degree cone is unambiguous.
        full_ray_ok = (min(support) >= polar_h*coverage_floor*.85
                       and min(radial_coverage) >= coverage_floor
                       and min(halves) >= coverage_floor/2)
        icon_occluded_ok = (
            rank == 0
            and float(signal[boundary]) >= runner_up_strength*8.0
            and min(support) >= max(45, polar_h*coverage_floor)
            and max(radial_coverage) >= .55
            and min(radial_coverage) >= max(.30, coverage_floor*1.5)
            and sum(h >= coverage_floor/2 for h in halves) >= 3
            and max(halves[:2]) >= .60
            and max(halves[2:]) >= .60
        )
        supported = full_ray_ok or icon_occluded_ok
        candidates.append({"heading": (boundary/width*360+135) % 360,
                           "strength": float(signal[boundary]), "edge_support": support,
                           "radial_coverage": radial_coverage, "radial_halves": halves,
                           "supported": supported})
    accepted = [candidate for candidate in candidates if candidate["supported"]]
    best = accepted[0] if accepted else candidates[0] if candidates else None
    heading = best["heading"] if best else None
    confidence = (1-float(accepted[1]["strength"])/accepted[0]["strength"]
                  if len(accepted) > 1 else 1.0 if accepted else 0.0)
    diagnostics = {"method": "cone_boundaries", "heading": heading, "confidence": confidence,
                   "live_background_pixels": live_pixels, "bg_gain": round(bg_gain, 3),
                   "edge_support": best["edge_support"] if best else [0, 0],
                   "edges_supported": bool(accepted), "candidates": candidates[:6],
                   "selected": best, "coverage_floor": coverage_floor, "incomplete": incomplete}
    if not accepted:
        if terrain is not None:
            terrain.candidate = None
        return None, 0.0, diagnostics
    if terrain is not None and incomplete:
        terrain.remember(observed, x, y, heading, confidence,
                         strong_edges=min(best["radial_coverage"]) >= .25)
    return float(heading), confidence, diagnostics
