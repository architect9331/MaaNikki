"""Shared periodic lattice row detection and card occupancy helpers."""
from __future__ import annotations

from dataclasses import dataclass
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


def detect_periodic_rows(
    spec: LatticeSearchSpec,
    score_row_fn: Callable[[int], float],
) -> list[int]:
    """Find periodic row Y coordinates via coarse phase sweep and local (pitch, phase) refinement."""

    def _eval(phase: float, pitch: float) -> tuple[float, list[int]]:
        ys = generate_lattice_positions(
            spec.origin_y,
            phase,
            pitch,
            spec.min_eval_y,
            spec.max_eval_y,
            strict_lower=spec.strict_lower,
            strict_upper=spec.strict_upper,
        )
        if not ys:
            return -1e9, []
        total = sum(score_row_fn(y) for y in ys)
        return total / len(ys), ys

    best_score, best_ys, best_phase = -1e9, [], 0.0
    for phase in np.linspace(0.0, spec.nominal_pitch, spec.coarse_steps, endpoint=False):
        sc, ys = _eval(float(phase), spec.nominal_pitch)
        if sc > best_score:
            best_score, best_ys, best_phase = sc, ys, float(phase)

    for pitch in np.linspace(
        spec.nominal_pitch - spec.pitch_delta,
        spec.nominal_pitch + spec.pitch_delta,
        spec.pitch_steps,
    ):
        for phase in best_phase + np.linspace(-spec.phase_delta, spec.phase_delta, spec.phase_steps):
            sc, ys = _eval(float(phase), float(pitch))
            if sc > best_score:
                best_score, best_ys = sc, ys

    return [y for y in best_ys if spec.min_keep_y <= y <= spec.max_keep_y]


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
