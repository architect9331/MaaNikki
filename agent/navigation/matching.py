"""Map-image correlation. Unrecorded terrain is always excluded.

This module is for navigation reference maps, where zero means missing data.
UI templates have different pixel semantics and use agent/vision.py instead.
"""
from __future__ import annotations

from collections import OrderedDict
import threading

import cv2
import numpy as np

from .models import NavigationError


MIN_KNOWN_COVERAGE = .6
_ERODE_KERNEL_7 = np.ones((7, 7), np.uint8)
_DILATE_KERNEL_3 = np.ones((3, 3), np.uint8)

# Bounded cache for static coarse/medium map stats (never holds full 320MB maps).
_MAP_CACHE_LOCK = threading.Lock()
_MAP_INTEGRAL_CACHE: OrderedDict[tuple[int, tuple[int, int], bool], tuple[np.ndarray, dict]] = OrderedDict()
_MAP_CACHE_MAX = 2
_MAP_CACHE_MAX_PIXELS = 30_000_000
_MASK_DFT_CACHE: OrderedDict[tuple[int, int, int], tuple[np.ndarray, np.ndarray, float]] = OrderedDict()
_MASK_DFT_CACHE_MAX = 16


def clear_map_cache():
    with _MAP_CACHE_LOCK:
        _MAP_INTEGRAL_CACHE.clear()
        _MASK_DFT_CACHE.clear()


def _cached_mask_dft(mask: np.ndarray, dh: int, dw: int) -> tuple[np.ndarray, np.ndarray, float]:
    """Cache CCS DFT of repeated constant masks (e.g. locator's ring mask)."""
    key = (id(mask), dh, dw)
    entry = _MASK_DFT_CACHE.get(key)
    if entry is not None and entry[0] is mask:
        _MASK_DFT_CACHE.move_to_end(key)
        return entry[1], entry[2], entry[3]
    weights = (mask > 0).astype(np.float32)
    w_sum = float(weights.sum())
    F_w = _ccs_dft(weights, dh, dw)
    _MASK_DFT_CACHE[key] = (mask, weights, F_w, w_sum)
    _MASK_DFT_CACHE.move_to_end(key)
    while len(_MASK_DFT_CACHE) > _MASK_DFT_CACHE_MAX:
        _MASK_DFT_CACHE.popitem(last=False)
    return weights, F_w, w_sum


def luma(frame):
    return cv2.cvtColor(frame, cv2.COLOR_BGR2YUV)[:, :, 0] if frame.ndim == 3 else frame


def known_pixels(image):
    """Exclude missing tiles and their interpolated/blurred boundary."""
    return cv2.erode((image > 0).astype(np.uint8), _ERODE_KERNEL_7).astype(np.float32)


def coverage(image, shape, mask, center, *, _valid=None):
    valid = known_pixels(image) if _valid is None else _valid
    patch = cv2.getRectSubPix(valid, (shape[1], shape[0]), (center[0]-.5, center[1]-.5))
    selected = np.ones(shape, dtype=bool) if mask is None else mask > 0
    return float(np.mean(patch[selected] >= .99)) if selected.any() else 0.0


def _box_sum_valid(arr: np.ndarray, ph: int, pw: int) -> np.ndarray:
    """Exact valid-region `(ih-ph+1, iw-pw+1)` sum via fast float32 boxFilter."""
    # Anchor at (0, 0) puts sum of [y:y+ph, x:x+pw] directly at output [y, x].
    full = cv2.boxFilter(
        arr, cv2.CV_32F, (pw, ph),
        anchor=(0, 0), normalize=False, borderType=cv2.BORDER_CONSTANT,
    )
    return full[:arr.shape[0] - ph + 1, :arr.shape[1] - pw + 1]


def _box_sum_integral_f64(arr: np.ndarray, ph: int, pw: int) -> np.ndarray:
    """High-precision float64 integral sum for squared terms to avoid cancellation."""
    integ = cv2.integral(arr, sdepth=cv2.CV_64F)
    return (
        integ[ph:, pw:]
        - integ[:-ph, pw:]
        - integ[ph:, :-pw]
        + integ[:-ph, :-pw]
    ).astype(np.float32, copy=False)


def _get_large_map_prep(image: np.ndarray, edges: bool) -> dict | None:
    """Cache eroded validity and source arrays for static coarse maps (e.g. miraland_bigmap)."""
    if image.size < 400_000 or image.size > _MAP_CACHE_MAX_PIXELS:
        return None
    key = (id(image), image.shape, bool(edges))
    with _MAP_CACHE_LOCK:
        entry = _MAP_INTEGRAL_CACHE.get(key)
        if entry is not None and entry[0] is image:
            _MAP_INTEGRAL_CACHE.move_to_end(key)
            return entry[1]
    nz = image > 0
    if not np.any(nz):
        prep = {"empty": True}
    else:
        ys = np.flatnonzero(nz.any(axis=1))
        xs = np.flatnonzero(nz.any(axis=0))
        y0, y1 = int(ys[0]), int(ys[-1]) + 1
        x0, x1 = int(xs[0]), int(xs[-1]) + 1
        crop = image[y0:y1, x0:x1]
        valid = known_pixels(crop)
        source = crop.astype(np.float32)
        if edges:
            source = cv2.GaussianBlur(source, (0, 0), 1) - cv2.GaussianBlur(source, (0, 0), 2)
        else:
            source = source - 128.0
        source *= valid
        source_sq = source * source
        prep = {
            "empty": False,
            "bbox": (x0, y0, x1, y1),
            "valid": valid,
            "source": source,
            "source_sq": source_sq,
            "windows": OrderedDict(),
        }
    with _MAP_CACHE_LOCK:
        _MAP_INTEGRAL_CACHE[key] = (image, prep)
        _MAP_INTEGRAL_CACHE.move_to_end(key)
        while len(_MAP_INTEGRAL_CACHE) > _MAP_CACHE_MAX:
            _MAP_INTEGRAL_CACHE.popitem(last=False)
    return prep


def _get_large_window_stats(prep: dict, ph: int, pw: int) -> dict:
    """Cache per-template-size count/source_sum/source_var on a static coarse map."""
    wkey = (ph, pw)
    windows: OrderedDict = prep["windows"]
    cached = windows.get(wkey)
    if cached is not None:
        windows.move_to_end(wkey)
        return cached
    valid = prep["valid"]
    source = prep["source"]
    source_sq = prep["source_sq"]
    count = _box_sum_valid(valid, ph, pw)
    size = np.maximum(count, 1.0)
    source_sum = _box_sum_integral_f64(source, ph, pw)
    source_sq_sum = _box_sum_integral_f64(source_sq, ph, pw)
    source_var = np.maximum(source_sq_sum - (source_sum * source_sum) / size, 0.0)
    source_std = np.sqrt(source_var)
    area = float(ph * pw)
    usable_cov = (count >= area * MIN_KNOWN_COVERAGE) & (source_std > 1e-3)
    partial = usable_cov & (count < area - 0.5)
    partial_idx = np.nonzero(partial)
    stats = {
        "count": count,
        "size": size,
        "source_sum": source_sum,
        "source_std": source_std,
        "usable_cov": usable_cov,
        "partial": partial,
        "partial_ys": partial_idx[0],
        "partial_xs": partial_idx[1],
    }
    windows[wkey] = stats
    while len(windows) > 2:
        windows.popitem(last=False)
    return stats


def _ccs_dft(arr: np.ndarray, dh: int, dw: int) -> np.ndarray:
    buf = np.zeros((dh, dw), dtype=np.float32)
    buf[:arr.shape[0], :arr.shape[1]] = arr
    return cv2.dft(buf)


def _ccs_ccorr(F_a: np.ndarray, F_b: np.ndarray, out_h: int, out_w: int) -> np.ndarray:
    prod = cv2.mulSpectrums(F_a, F_b, 0, conjB=True)
    inv = cv2.idft(prod, flags=cv2.DFT_SCALE | cv2.DFT_REAL_OUTPUT)
    return inv[:out_h, :out_w]


def prepare_local_correlation(image: np.ndarray, *, edges: bool = False) -> dict:
    """Precompute left-hand CCS DFT spectra for a local search window shared across masks."""
    has_zero = bool(np.any(image == 0))
    ih, iw = image.shape
    dh = cv2.getOptimalDFTSize(ih)
    dw = cv2.getOptimalDFTSize(iw)
    if not edges and not has_zero:
        source = image.astype(np.float32) - 128.0
        return {
            "fast_no_zero": True,
            "image": image,
            "valid": None,
            "dft_shape": (dh, dw),
            "F_source": _ccs_dft(source, dh, dw),
            "F_source_sq": _ccs_dft(source * source, dh, dw),
        }
    valid = known_pixels(image)
    source = image.astype(np.float32)
    if edges:
        source = cv2.GaussianBlur(source, (0, 0), 1) - cv2.GaussianBlur(source, (0, 0), 2)
    else:
        source = source - 128.0
    source *= valid
    return {
        "fast_no_zero": False,
        "image": image,
        "edges": edges,
        "valid": valid,
        "source": source,
        "dft_shape": (dh, dw),
        "F_valid": _ccs_dft(valid, dh, dw),
        "F_source": _ccs_dft(source, dh, dw),
        "F_source_sq": _ccs_dft(source * source, dh, dw),
    }


def _correlation_rates_large_unmasked(image, patch, *, edges=False):
    ih, iw = image.shape
    ph, pw = patch.shape
    out_h, out_w = ih - ph + 1, iw - pw + 1
    prep = _get_large_map_prep(image, edges)
    if prep is None:
        return None
    if prep["empty"]:
        return np.full((out_h, out_w), -1.0, dtype=np.float32)
    x0, y0, x1, y1 = prep["bbox"]
    bh, bw = y1 - y0, x1 - x0
    if bh < ph or bw < pw:
        return None
    target = patch.astype(np.float32)
    if edges:
        target = cv2.GaussianBlur(target, (0, 0), 1) - cv2.GaussianBlur(target, (0, 0), 2)
    else:
        target = target - 128.0
    # Zero-mean target eliminates target_sum on all 99%+ full-coverage pixels!
    t_mean = float(target.mean())
    t_centered = target - t_mean
    t_sq_full = float(np.sum(t_centered * t_centered))
    t_std = float(np.sqrt(max(t_sq_full, 0.0)))
    if t_std <= 1e-6:
        return np.full((out_h, out_w), -1.0, dtype=np.float32)

    wstats = _get_large_window_stats(prep, ph, pw)
    source = prep["source"]
    valid = prep["valid"]
    source_sum = wstats["source_sum"]
    source_std = wstats["source_std"]
    size = wstats["size"]
    usable_cov = wstats["usable_cov"]

    # Only 1 matchTemplate call over the entire coarse map!
    cross = cv2.matchTemplate(source, t_centered, cv2.TM_CCORR)
    denom_full = source_std * t_std
    rates_crop = cross / np.maximum(denom_full, 1.0)
    usable = usable_cov & (denom_full > 1.0)
    rates_crop = np.where(usable, np.clip(rates_crop, -1.0, 1.0), -1.0).astype(np.float32)

    # Refine only the narrow partial-coverage rim (<1% of pixels) where approximate
    # score could matter, or compute exact values on all partial pixels if compact.
    pys, pxs = wstats["partial_ys"], wstats["partial_xs"]
    if pys.size > 0:
        # On partial pixels, approximate cross/(source_std*t_std) can deviate slightly;
        # compute exact masked correlation on promising partial pixels (or all if small).
        if pys.size > 8192:
            # Only refine partial pixels whose approximate score can plausibly compete.
            cand = rates_crop[pys, pxs] > 0.15
            if np.any(cand):
                pys = pys[cand]
                pxs = pxs[cand]
            else:
                pys = pxs = np.empty(0, dtype=np.intp)
        if pys.size > 0:
            t_sq = t_centered * t_centered
            # Vectorized strided gather in chunks to stay cache-friendly
            v_strides = valid.strides
            view4d = np.lib.stride_tricks.as_strided(
                valid,
                shape=(valid.shape[0] - ph + 1, valid.shape[1] - pw + 1, ph, pw),
                strides=(v_strides[0], v_strides[1], v_strides[0], v_strides[1]),
            )
            t_flat = t_centered.ravel()
            t2_flat = t_sq.ravel()
            chunk = 4096
            for start in range(0, pys.size, chunk):
                cy = pys[start:start + chunk]
                cx = pxs[start:start + chunk]
                vwins = view4d[cy, cx].reshape(-1, ph * pw)
                ts = vwins @ t_flat
                t2 = vwins @ t2_flat
                sz = size[cy, cx]
                t_var = np.maximum(t2 - (ts * ts) / sz, 0.0)
                cov = cross[cy, cx] - (source_sum[cy, cx] * ts) / sz
                den = source_std[cy, cx] * np.sqrt(t_var)
                ok = den > 1.0
                r = np.where(ok, np.clip(cov / np.maximum(den, 1.0), -1.0, 1.0), -1.0)
                rates_crop[cy, cx] = r

    rates_crop = np.nan_to_num(rates_crop, nan=-1.0, posinf=-1.0, neginf=-1.0)
    if x0 == 0 and y0 == 0 and x1 == iw and y1 == ih:
        return rates_crop
    out = np.full((out_h, out_w), -1.0, dtype=np.float32)
    out[y0:y0 + rates_crop.shape[0], x0:x0 + rates_crop.shape[1]] = rates_crop
    return out


def correlation_rates(image, patch, mask=None, *, edges=False, _prepared=None):
    """All callers share coverage and invalid-pixel rules, including alignment."""
    if image.shape[0] < patch.shape[0] or image.shape[1] < patch.shape[1]:
        raise NavigationError("地图匹配区域不足。")

    ph, pw = patch.shape
    ih, iw = image.shape
    out_h, out_w = ih - ph + 1, iw - pw + 1

    # Fast shared-DFT path when caller precomputed left-hand spectra on a zero-free window
    if _prepared is not None and _prepared.get("fast_no_zero"):
        if mask is None:
            rates = cv2.matchTemplate(image, patch, cv2.TM_CCOEFF_NORMED)
            return np.nan_to_num(rates, nan=-1, posinf=-1, neginf=-1)
        dh, dw = _prepared["dft_shape"]
        weights, F_w, w_sum = _cached_mask_dft(mask, dh, dw)
        if w_sum <= 1.0:
            return np.full((out_h, out_w), -1.0, dtype=np.float32)
        target = patch.astype(np.float32)
        t_mean = float(np.sum(target * weights)) / w_sum
        t_zero = (target - t_mean) * weights
        t_norm = float(np.sqrt(np.sum(t_zero * t_zero)))
        if t_norm <= 1e-6:
            return np.full((out_h, out_w), -1.0, dtype=np.float32)
        F_source = _prepared["F_source"]
        F_source_sq = _prepared["F_source_sq"]
        F_tz = _ccs_dft(t_zero, dh, dw)
        source_sum = _ccs_ccorr(F_source, F_w, out_h, out_w)
        source_sq_sum = _ccs_ccorr(F_source_sq, F_w, out_h, out_w)
        source_var = np.maximum(source_sq_sum - (source_sum * source_sum) / w_sum, 0.0)
        cross = _ccs_ccorr(F_source, F_tz, out_h, out_w)
        denom = np.sqrt(source_var) * t_norm
        rates = np.where(denom > 1e-5, np.clip(cross / np.maximum(denom, 1e-5), -1.0, 1.0), 0.0)
        return np.nan_to_num(rates, nan=-1.0, posinf=-1.0, neginf=-1.0).astype(np.float32)

    if _prepared is None and not edges and not np.any(image == 0):
        rates = cv2.matchTemplate(image, patch, cv2.TM_CCOEFF_NORMED, mask=mask)
        return np.nan_to_num(rates, nan=-1, posinf=-1, neginf=-1)

    if mask is None and _prepared is None and image.size >= 400_000:
        large = _correlation_rates_large_unmasked(image, patch, edges=edges)
        if large is not None:
            return large

    target = patch.astype(np.float32)
    if edges:
        target = cv2.GaussianBlur(target, (0, 0), 1) - cv2.GaussianBlur(target, (0, 0), 2)
    else:
        # Center values before subtracting squared means on pale terrain.
        target = target - 128.0

    # Fast boxFilter path for unmasked medium/small images (e.g. align_reference)
    if mask is None and _prepared is None:
        valid = known_pixels(image)
        source = image.astype(np.float32)
        if edges:
            source = cv2.GaussianBlur(source, (0, 0), 1) - cv2.GaussianBlur(source, (0, 0), 2)
        else:
            source = source - 128.0
        source *= valid
        count = _box_sum_valid(valid, ph, pw)
        size = np.maximum(count, 1.0)
        source_sum = _box_sum_valid(source, ph, pw)
        source_sq_sum = _box_sum_integral_f64(source * source, ph, pw)
        source_var = np.maximum(source_sq_sum - (source_sum * source_sum) / size, 0.0)
        cross = cv2.matchTemplate(source, target, cv2.TM_CCORR)

        area = float(ph * pw)
        min_cov = area * MIN_KNOWN_COVERAGE
        usable_cov = count >= min_cov
        partial = usable_cov & (count < area - 0.5)
        if np.any(partial):
            target_sum = cv2.matchTemplate(valid, target, cv2.TM_CCORR)
            target_sq_sum = cv2.matchTemplate(valid, target * target, cv2.TM_CCORR)
            target_var = np.maximum(target_sq_sum - (target_sum * target_sum) / size, 0.0)
            covariance = cross - (source_sum * target_sum) / size
        else:
            t_sum_full = float(target.sum())
            t_sq_full = float(np.sum(target * target))
            target_var = max(t_sq_full - (t_sum_full * t_sum_full) / area, 0.0)
            covariance = cross - source_sum * (t_sum_full / area)
        denominator = np.sqrt(source_var * target_var)
        rates = covariance / np.maximum(denominator, 1.0)
        usable = usable_cov & (denominator > 1.0)
        return np.nan_to_num(
            np.where(usable, np.clip(rates, -1.0, 1.0), -1.0),
            nan=-1.0, posinf=-1.0, neginf=-1.0,
        ).astype(np.float32)

    # Masked correlation (or shared prepared local window): reuse compact CCS 2D DFT spectra!
    prep = prepare_local_correlation(image, edges=edges) if _prepared is None else _prepared
    dh, dw = prep["dft_shape"]
    F_valid = prep["F_valid"]
    F_source = prep["F_source"]
    F_source_sq = prep["F_source_sq"]

    if mask is None:
        weights = np.ones(patch.shape, np.float32)
        w_sum = float(weights.size)
        F_w = _ccs_dft(weights, dh, dw)
    else:
        weights, F_w, w_sum = _cached_mask_dft(mask, dh, dw)
    tw = target * weights

    F_tw = _ccs_dft(tw, dh, dw)

    count = _ccs_ccorr(F_valid, F_w, out_h, out_w)
    size = np.maximum(count, 1.0)
    source_sum = _ccs_ccorr(F_source, F_w, out_h, out_w)
    source_sq_sum = _ccs_ccorr(F_source_sq, F_w, out_h, out_w)
    source_var = np.maximum(source_sq_sum - (source_sum * source_sum) / size, 0.0)
    cross = _ccs_ccorr(F_source, F_tw, out_h, out_w)

    min_cov = w_sum * MIN_KNOWN_COVERAGE
    usable_cov = count >= min_cov
    partial = usable_cov & (count < w_sum - 0.5)
    if np.any(partial):
        F_t2w = _ccs_dft(target * tw, dh, dw)
        target_sum = _ccs_ccorr(F_valid, F_tw, out_h, out_w)
        target_sq_sum = _ccs_ccorr(F_valid, F_t2w, out_h, out_w)
        target_var = np.maximum(target_sq_sum - (target_sum * target_sum) / size, 0.0)
        covariance = cross - (source_sum * target_sum) / size
    else:
        t_sum_full = float(tw.sum())
        t_sq_full = float(np.sum(target * tw))
        denom_area = max(w_sum, 1.0)
        target_var = max(t_sq_full - (t_sum_full * t_sum_full) / denom_area, 0.0)
        covariance = cross - source_sum * (t_sum_full / denom_area)

    denominator = np.sqrt(source_var * target_var)
    rates = covariance / np.maximum(denominator, 1.0)
    usable = usable_cov & (denominator > 1.0)
    return np.nan_to_num(
        np.where(usable, np.clip(rates, -1.0, 1.0), -1.0),
        nan=-1.0, posinf=-1.0, neginf=-1.0,
    ).astype(np.float32)


def match_map(image, patch, mask=None, peak_mask=None, kernel=5, minimum_score=None, *, edges=False,
              anchor=None, _prepared=None):
    rates = correlation_rates(image, patch, mask, edges=edges, _prepared=_prepared)
    # Invalid candidates must not manufacture sharp peaks next to missing tiles.
    all_valid = float(rates.min()) > -1.0
    if all_valid:
        local = rates - cv2.GaussianBlur(rates, (kernel, kernel), 0)
    else:
        valid = (rates > -1).astype(np.float32)
        weights = cv2.GaussianBlur(valid, (kernel, kernel), 0)
        baseline = cv2.GaussianBlur(rates*valid, (kernel, kernel), 0)/np.maximum(weights, 1e-6)
        local = np.where(valid > 0, rates-baseline, -np.inf)
    if peak_mask is not None:
        h, w = local.shape
        mh, mw = peak_mask.shape
        dh, dw = max(0, h-mh), max(0, w-mw)
        if dh or dw:
            peak_mask = cv2.copyMakeBorder(peak_mask, dh//2, dh-dh//2, dw//2, dw-dw//2,
                                          cv2.BORDER_CONSTANT, value=0)
        oy, ox = (peak_mask.shape[0]-h)//2, (peak_mask.shape[1]-w)//2
        local = np.where(peak_mask[oy:oy+h, ox:ox+w] > 0, local, -np.inf)
        all_valid = False
    if minimum_score is not None:
        if all_valid:
            strongest = float(rates.max())
            credible = rates >= max(minimum_score, strongest-.12)
            peaks = credible & (rates >= cv2.dilate(rates, _DILATE_KERNEL_3))
        else:
            eligible = np.isfinite(local)
            strongest = float(np.max(rates[eligible])) if np.any(eligible) else -1
            credible = eligible & (rates >= max(minimum_score, strongest-.12))
            peaks = credible & (rates >= cv2.dilate(
                np.where(eligible, rates, -np.inf), _DILATE_KERNEL_3))
        interior = np.zeros_like(peaks)
        interior[1:-1, 1:-1] = True
        if np.any(peaks & interior):
            local = np.where(peaks & interior, local, -np.inf)
        elif np.any(peaks):
            local = np.where(peaks, local, -np.inf)
        elif np.any(credible):
            local = np.where(credible, local, -np.inf)
    _, detail, _, (px, py) = cv2.minMaxLoc(local)
    left, top = max(0, px-4), max(0, py-4)
    fine = rates[top:min(rates.shape[0], py+4), left:min(rates.shape[1], px+4)]
    if not fine.size or not np.isfinite(detail):
        raise NavigationError("没有可识别的地图区域。")
    _, score, _, (fx, fy) = cv2.minMaxLoc(
        cv2.resize(fine, None, fx=20, fy=20, interpolation=cv2.INTER_CUBIC))
    if anchor is not None:
        # OpenCV resize maps destination pixel centers back to source centers.
        # Report the caller's actual sample anchor, not a rounded patch center.
        return (left+(fx+.5)/20-.5+anchor[0], top+(fy+.5)/20-.5+anchor[1],
                float(score), float(detail))
    # Preserve existing big-map/tool coordinate conventions until those callers
    # explicitly supply their own sample anchors.
    return (left+fx/20-1+patch.shape[1]/2, top+fy/20-1+patch.shape[0]/2,
            float(score), float(detail))


def align_reference(background, observed):
    """Align camera-background pixels using the same missing-terrain rules."""
    has_zero = bool(np.any(background == 0))
    bh, bw = background.shape
    oh, ow = observed.shape
    if not has_zero:
        rates = np.nan_to_num(
            cv2.matchTemplate(background, observed, cv2.TM_CCOEFF_NORMED),
            nan=-1.0, posinf=-1.0, neginf=-1.0,
        )
    else:
        rates = correlation_rates(background, observed)
    _, max_val, _, (px, py) = cv2.minMaxLoc(rates)
    if max_val <= -1.0:
        raise NavigationError("视角识别缺少已采集的地图背景。")
    rh, rw = rates.shape
    left, top = max(0, px - 4), max(0, py - 4)
    right, bottom = min(rw, px + 5), min(rh, py + 5)
    fine = rates[top:bottom, left:right]
    _, _, _, (fx, fy) = cv2.minMaxLoc(
        cv2.resize(fine, None, fx=20, fy=20, interpolation=cv2.INTER_CUBIC))
    dx = left + fx / 20.0
    dy = top + fy / 20.0
    dsize = (ow, oh)
    transform = np.array([[1.0, 0.0, dx], [0.0, 1.0, dy]], dtype=np.float32)
    aligned = cv2.warpAffine(
        background, transform, dsize, flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
    if (not has_zero
            and dx >= 0.0 and dy >= 0.0
            and dx + ow <= bw
            and dy + oh <= bh):
        valid = np.ones(observed.shape, dtype=bool)
    else:
        valid = cv2.warpAffine(
            known_pixels(background), transform, dsize,
            flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP) >= .99
    return aligned, valid
