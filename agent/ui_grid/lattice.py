"""Shared periodic lattice row detection and card occupancy helpers."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Callable, Sequence

import numpy as np


@dataclass(frozen=True)
class LatticeSearchSpec:
    """Search parameters for coarse-to-fine periodic row lattice detection."""

    nominal_pitch: float
    coarse_steps: int
    pitch_delta: float
    pitch_steps: int
    phase_delta: float
    phase_steps: int
    origin_y: float
    min_eval_y: float
    max_eval_y: float
    min_keep_y: int
    max_keep_y: int
    strict_lower: bool = False
    strict_upper: bool = False


def generate_lattice_positions(
    origin_y: float,
    phase: float,
    pitch: float,
    min_y: float,
    max_y: float,
    *,
    strict_lower: bool = False,
    strict_upper: bool = False,
) -> list[int]:
    """Generate integer row positions along ``origin_y + phase + k * pitch``."""
    ys: list[int] = []
    k = 0
    while True:
        y = int(round(origin_y + phase + k * pitch))
        k += 1
        if (y >= max_y) if strict_upper else (y > max_y):
            break
        if (y > min_y) if strict_lower else (y >= min_y):
            ys.append(y)
    return ys


def _eval_y_bounds(spec: LatticeSearchSpec) -> tuple[int, int]:
    y_lo = math.floor(spec.min_eval_y) + 1 if spec.strict_lower else math.ceil(spec.min_eval_y)
    y_hi = math.ceil(spec.max_eval_y) - 1 if spec.strict_upper else math.floor(spec.max_eval_y)
    return int(y_lo), int(y_hi)


def detect_periodic_rows_from_lut(
    spec: LatticeSearchSpec,
    score_lut: np.ndarray,
    lut_origin_y: int,
) -> list[int]:
    """Vectorized coarse-to-fine periodic row lattice detection using a precomputed per-row LUT."""
    lut = np.asarray(score_lut, dtype=np.float64)
    if lut.size == 0 or spec.coarse_steps <= 0 or spec.nominal_pitch <= 0:
        return []
    y_lo, y_hi = _eval_y_bounds(spec)
    eff_lo = max(y_lo, int(lut_origin_y))
    eff_hi = min(y_hi, int(lut_origin_y) + int(lut.size) - 1)
    if eff_hi < eff_lo:
        return []

    min_pitch = max(1e-6, spec.nominal_pitch - abs(spec.pitch_delta))
    min_start = spec.origin_y - abs(spec.phase_delta)
    k_max = max(1, int((eff_hi - min_start) / min_pitch) + 3)
    k_vec = np.arange(k_max, dtype=np.float64)[None, :]
    origin_f = float(spec.origin_y)
    lut_offset = int(lut_origin_y)

    def _eval_batch(phases: np.ndarray, pitches: np.ndarray) -> tuple[float, np.ndarray, int]:
        y_mat = np.rint(origin_f + phases[:, None] + k_vec * pitches[:, None]).astype(np.int32)
        valid = (y_mat >= eff_lo) & (y_mat <= eff_hi)
        counts = valid.sum(axis=1)
        safe_idx = np.where(valid, y_mat - lut_offset, 0)
        totals = np.where(valid, lut[safe_idx], 0.0).sum(axis=1)
        scores = np.where(counts > 0, totals / np.maximum(counts, 1), -1e9)
        best_idx = int(np.argmax(scores))
        if int(counts[best_idx]) == 0:
            return -1e9, np.empty(0, dtype=np.int32), best_idx
        return float(scores[best_idx]), y_mat[best_idx][valid[best_idx]], best_idx

    coarse_phases = np.linspace(0.0, spec.nominal_pitch, spec.coarse_steps, endpoint=False, dtype=np.float64)
    coarse_pitches = np.full(spec.coarse_steps, spec.nominal_pitch, dtype=np.float64)
    best_score, best_arr, best_coarse_idx = _eval_batch(coarse_phases, coarse_pitches)
    best_phase = float(coarse_phases[best_coarse_idx]) if best_arr.size > 0 else 0.0

    if spec.pitch_steps > 0 and spec.phase_steps > 0:
        pitch_vals = np.linspace(
            spec.nominal_pitch - spec.pitch_delta,
            spec.nominal_pitch + spec.pitch_delta,
            spec.pitch_steps,
            dtype=np.float64,
        )
        phase_vals = best_phase + np.linspace(
            -spec.phase_delta, spec.phase_delta, spec.phase_steps, dtype=np.float64
        )
        fine_pitches = np.repeat(pitch_vals, phase_vals.size)
        fine_phases = np.tile(phase_vals, pitch_vals.size)
        fine_score, fine_arr, _ = _eval_batch(fine_phases, fine_pitches)
        if fine_score > best_score:
            best_arr = fine_arr

    return [int(y) for y in best_arr.tolist() if spec.min_keep_y <= y <= spec.max_keep_y]


def detect_periodic_rows(
    spec: LatticeSearchSpec,
    score_row_fn: Callable[[int], float],
) -> list[int]:
    """Find periodic row Y coordinates via coarse phase sweep and local (pitch, phase) refinement."""
    y_lo, y_hi = _eval_y_bounds(spec)
    if y_hi < y_lo:
        return []
    score_lut = np.fromiter(
        (float(score_row_fn(y)) for y in range(y_lo, y_hi + 1)),
        dtype=np.float64,
        count=(y_hi - y_lo + 1),
    )
    return detect_periodic_rows_from_lut(spec, score_lut, y_lo)


def has_card_texture(
    gray_crop: np.ndarray,
    *,
    min_std: float,
    edge_threshold: int,
    min_edge_ratio: float,
) -> bool:
    """Distinguish rendered cards from smooth translucent 3D background sky/clouds."""
    if gray_crop.size == 0 or gray_crop.shape[0] < 2 or gray_crop.shape[1] < 2:
        return False
    if float(np.std(gray_crop)) < min_std:
        return False
    ig = gray_crop.astype(np.int16)
    dx = np.abs(np.diff(ig, axis=1))[:-1, :]
    dy = np.abs(np.diff(ig, axis=0))[:, :-1]
    return float(np.mean((dx + dy) > edge_threshold)) >= min_edge_ratio


def detect_occupied_rows(
    row_ys: Sequence[int],
    cols: int,
    is_occupied_fn: Callable[[int, int], bool],
    *,
    stop_on_partial_left_aligned: bool = False,
) -> list[tuple[int, list[int]]]:
    """Return ``[(row_y, occupied_cols)]`` for the contiguous block of occupied rows."""
    rows: list[tuple[int, list[int]]] = []
    for row_y in row_ys:
        present = [col for col in range(cols) if is_occupied_fn(row_y, col)]
        if not present:
            if rows:
                break
            continue
        rows.append((row_y, present))
        if stop_on_partial_left_aligned and len(present) < cols and present == list(range(len(present))):
            break
    return rows
