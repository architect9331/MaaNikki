"""Shared card-grid structure comparison, color-disambiguated scroll matching, and session helpers."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Sequence

import cv2
import numpy as np


class RescanSlot(Exception):
    """Restart traversal when a foreground pause or filter reset invalidates list positions."""


def region(frame: np.ndarray, roi: Sequence[int]) -> np.ndarray:
    x, y, w, h = roi
    return frame[y:y + h, x:x + w]


def features(frame: np.ndarray) -> np.ndarray:
    """Extract high-pass luminance edges for scroll and structure matching."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
    return gray - cv2.GaussianBlur(gray, (0, 0), 3)


def same_pixels(first: np.ndarray | None, second: np.ndarray | None, roi: Sequence[int]) -> bool:
    if first is None or second is None or first.shape != second.shape:
        return False
    a, b = region(first, roi), region(second, roi)
    if not a.size or a.shape != b.shape:
        return False
    delta = cv2.absdiff(a, b)
    return float(delta.mean()) <= 0.6 and float(np.mean(delta > 6)) <= 0.002


def same_structure(
    first: np.ndarray | None,
    second: np.ndarray | None,
    roi: Sequence[int],
    threshold: float = 0.985,
) -> bool:
    if first is None or second is None or first.shape != second.shape:
        return False
    a, b = region(first, roi), region(second, roi)
    if not a.size or a.shape != b.shape:
        return False
    a, b = features(a), features(b)
    if min(float(a.std()), float(b.std())) < 1:
        return same_pixels(first, second, roi)
    score = float(cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)[0, 0])
    return bool(np.isfinite(score) and score >= threshold)


def normalized_chroma(image: np.ndarray) -> np.ndarray:
    """Preserve broad colour fields while removing overall brightness gain."""
    mean = image.mean(axis=-1, keepdims=True)
    return (image - mean) / np.maximum(mean, 0.08)


def distinguish_color(
    template: np.ndarray,
    search: np.ndarray,
    offsets: Sequence[int],
    weights: np.ndarray,
    *,
    threshold: float,
    margin: float,
) -> tuple[int | None, dict[str, Any]]:
    """Disambiguate shape-tied scroll candidate offsets using normalised foreground chroma."""
    reference = normalized_chroma(template.astype(np.float32) / 255)
    weighted = weights * np.sum(reference ** 2, axis=2)
    total = float(weighted.sum() * 3)
    if total <= 0:
        return None, {"accepted": False, "reason": "no_coloured_foreground"}
    candidates = []
    for offset in offsets:
        patch = search[offset:offset + template.shape[0]]
        observed = normalized_chroma(patch.astype(np.float32) / 255)
        distance = float(np.sqrt(np.sum((reference - observed) ** 2 * weighted[:, :, None]) / total))
        candidates.append({"offset": offset, "score": float(np.clip(1 - distance, 0, 1))})
    candidates.sort(key=lambda candidate: candidate["score"], reverse=True)
    if len(candidates) < 2:
        return None, {"accepted": False, "reason": "insufficient_candidates"}
    best = candidates[0]
    separation = best["score"] - candidates[1]["score"]
    accepted = best["score"] >= threshold and separation >= margin
    return best["offset"] if accepted else None, {
        "accepted": accepted,
        "reason": "distinct_colour" if accepted else "colour_uncertain",
        "score": round(best["score"], 4),
        "margin": round(separation, 4),
        "minimum_score": threshold,
        "minimum_margin": margin,
        "candidates": [
            {"offset": candidate["offset"], "score": round(candidate["score"], 4)}
            for candidate in candidates
        ],
    }


def joint_card_translation(
    before: np.ndarray,
    after: np.ndarray,
    first: np.ndarray,
    second: np.ndarray,
    boxes: Sequence[Sequence[int]],
    layout: dict[str, Any],
    *,
    threshold: float,
    margin: float,
    neighbourhood: int,
    color_threshold: float,
    color_margin: float,
) -> tuple[int | None, dict[str, Any]]:
    """Resolve scroll ambiguity with one shared translation across all card columns."""
    gx, gy, gw, gh = layout["grid"]
    width, height = layout["card_size"]
    maximum = gh - height - layout.get("row_pitch", 123)
    if layout.get("adaptive_scroll_delta"):
        valid_ys = [b[1] for b in boxes if b[1] + height - 30 <= gy + gh - 8]
        if valid_ys:
            maximum = max(maximum, int(max(valid_ys) + 22 - gy))
    columns = layout["columns"]
    diagnostic: dict[str, Any] = {"accepted": False, "maximum_delta": maximum, "reference_boxes": []}
    if maximum < 0:
        return None, {**diagnostic, "reason": "insufficient_overlap"}

    rows: list[list[Sequence[int]]] = []
    for box in sorted(boxes, key=lambda value: (value[1], value[0])):
        row = next((row for row in rows if abs(row[0][1] - box[1]) < 12), None)
        if row is None:
            row = []
            rows.append(row)
        row.append(box)
    inferred = []
    anchors = list(boxes)
    for row in rows:
        present = {round((box[0] - layout["first_x"]) / layout["column_pitch"]) for box in row}
        top = round(float(np.median([box[1] for box in row])))
        for column in range(max(present) + 1):
            if column not in present:
                box = [round(layout["first_x"] + column * layout["column_pitch"]), top, width, height]
                anchors.append(box)
                inferred.append(box)
    diagnostic["inferred_boxes"] = inferred

    profiles: list[list[np.ndarray]] = [[] for _ in range(columns)]
    patches = []
    for box in anchors:
        bx, by, _, _ = box
        column = round((bx - layout["first_x"]) / layout["column_pitch"])
        left, right, top, bottom = bx + 12, bx + width - 12, by + 22, by + height - 30
        if (not 0 <= column < columns or left < gx or right > gx + gw
                or top - maximum < gy or bottom > gy + gh - 8):
            continue
        template = first[top:bottom, left:right]
        if float(np.std(template)) < 2:
            continue
        search = second[top - maximum:bottom, left:right]
        scores = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED).ravel()[::-1]
        profiles[column].append(np.nan_to_num(scores, nan=-1, posinf=-1, neginf=-1))
        patches.append((left, right, top, bottom, box))
    diagnostic["reference_boxes"] = [list(patch[4]) for patch in patches]
    if any(not values for values in profiles):
        return None, {**diagnostic, "reason": "missing_reference_column"}

    scores = np.stack([np.mean(values, axis=0) for values in profiles])
    joint = scores.mean(axis=0)
    joint[np.any(scores < threshold, axis=0)] = -1
    order = np.argsort(joint)[::-1]
    best = int(order[0])
    competing = [int(value) for value in order if abs(int(value) - best) > neighbourhood]
    gap = float(joint[best] - joint[competing[0]]) if competing else 1.0
    diagnostic.update(
        delta=best,
        score=round(float(joint[best]), 4),
        margin=round(gap, 4),
        column_scores=[round(float(value), 4) for value in scores[:, best]],
        minimum_score=threshold,
        minimum_margin=margin,
    )
    if competing:
        diagnostic.update(
            competing_delta=competing[0],
            competing_score=round(float(joint[competing[0]]), 4),
        )
    if joint[best] < threshold:
        return None, {**diagnostic, "reason": "low_joint_score"}
    if gap >= margin:
        return best, {**diagnostic, "accepted": True, "reason": "distinct_joint_shape"}

    offsets: list[int] = []
    for value in order:
        value = int(value)
        if joint[value] < max(threshold, float(joint[best]) - margin):
            break
        if all(abs(value - other) > neighbourhood for other in offsets):
            offsets.append(value)
    template = np.concatenate(
        [before[top:bottom, left:right] for left, right, top, bottom, _ in patches],
        axis=1,
    )
    candidates = [
        np.concatenate(
            [after[top - delta:bottom - delta, left:right] for left, right, top, bottom, _ in patches],
            axis=1,
        )
        for delta in offsets
    ]
    search = np.concatenate(candidates, axis=0)
    weights = []
    for left, right, top, bottom, box in patches:
        weight = np.maximum(first[top:bottom, left:right], 0) ** 2
        weight[max(0, box[1] + height - 35 - top):, max(0, box[0] + width - 30 - left):] = 0
        weights.append(weight)
    block_height = template.shape[0]
    chosen, color = distinguish_color(
        template,
        search,
        [index * block_height for index in range(len(offsets))],
        np.concatenate(weights, axis=1),
        threshold=color_threshold,
        margin=color_margin,
    )
    diagnostic["color"] = color
    diagnostic["color_candidate_deltas"] = offsets
    if chosen is None:
        return None, {**diagnostic, "reason": "ambiguous_joint_match"}
    delta = offsets[chosen // block_height]
    return delta, {
        **diagnostic,
        "accepted": True,
        "gray_best_delta": best,
        "delta": delta,
        "score": round(float(joint[delta]), 4),
        "column_scores": [round(float(value), 4) for value in scores[:, delta]],
        "reason": "distinct_joint_color",
    }


def measure_card_grid_scroll(
    before: np.ndarray,
    after: np.ndarray,
    *,
    layout: dict[str, Any],
    cards_fn: Callable[[np.ndarray, list[Any]], list[list[int]]],
    color_threshold: float,
    color_margin: float,
    ocr_anchor_fn: Callable[[np.ndarray], list[Any]] | None = None,
) -> tuple[int | None, dict[str, Any]]:
    """Confirm vertical card-grid translation via individual anchors or joint column profiles."""
    gx, gy, gw, gh = layout["grid"]
    width, height = layout["card_size"]
    contours = cards_fn(before, [])
    boxes = [box for box in contours if gy + gh / 2 <= box[1] <= gy + gh - height - 8]
    first, second = features(before), features(after)
    maximum = gh - height - layout.get("row_pitch", 123)
    if layout.get("adaptive_scroll_delta") and boxes:
        maximum = max(maximum, int(max(b[1] for b in boxes) + 22 - gy))
    matched: dict[tuple[int, ...], dict[str, Any]] = {}

    def read_card(box: Sequence[int]) -> dict[str, Any]:
        bx, by, _, _ = box
        column = round((bx - layout["first_x"]) / layout["column_pitch"])
        result: dict[str, Any] = {"box": list(box), "column": column, "accepted": False}
        left, right, top, bottom = bx + 12, bx + width - 12, by + 22, by + height - 30
        template = first[top:bottom, left:right]
        if float(np.std(template)) < 2:
            return {**result, "reason": "insufficient_texture"}
        low, high = max(gy, top - maximum), min(top + 3, gy + gh - template.shape[0])
        search = second[low:high + template.shape[0], left:right]
        scores = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED).ravel()
        scores = np.nan_to_num(scores, nan=-1, posinf=-1, neginf=-1)
        order = np.argsort(scores)[::-1]
        best = int(order[0])
        competing = [int(i) for i in order if abs(int(i) - best) > 8]
        gap = float(scores[best] - scores[competing[0]]) if competing else 1.0
        result.update(score=round(float(scores[best]), 4), margin=round(gap, 4), delta=top - (low + best))
        if competing:
            result.update(
                competing_score=round(float(scores[competing[0]]), 4),
                competing_delta=top - (low + competing[0]),
            )
        if scores[best] < 0.80:
            return {**result, "reason": "low_score"}
        if gap < 0.04:
            offsets: list[int] = []
            for offset in order:
                offset = int(offset)
                if scores[offset] < max(0.80, float(scores[best]) - 0.04):
                    break
                if all(abs(offset - previous) > 8 for previous in offsets):
                    offsets.append(offset)
            weights = np.maximum(template, 0) ** 2
            weights[max(0, by + height - 35 - top):, max(0, bx + width - 30 - left):] = 0
            chosen, color = distinguish_color(
                before[top:bottom, left:right],
                after[low:high + template.shape[0], left:right],
                offsets,
                weights,
                threshold=color_threshold,
                margin=color_margin,
            )
            result["color"] = color
            if chosen is None:
                return {**result, "reason": "ambiguous_match"}
            result.update(
                matching_basis="shape_and_color",
                gray_best_delta=result["delta"],
                delta=top - (low + chosen),
                score=round(float(scores[chosen]), 4),
            )
        return {**result, "accepted": True}

    def match_card(box: Sequence[int]) -> dict[str, Any]:
        key = tuple(box)
        if key not in matched:
            matched[key] = read_card(box)
        return matched[key]

    def evaluate(anchors: Sequence[Sequence[int]], source: str) -> tuple[int | None, dict[str, Any]]:
        candidates = [match_card(box) for box in anchors]
        votes = [
            {key: candidate[key] for key in ("column", "delta", "score")}
            for candidate in candidates
            if candidate["accepted"]
        ]
        clusters = [
            [vote for vote in votes if abs(vote["delta"] - candidate["delta"]) <= 2]
            for candidate in votes
        ]
        cluster = max(
            clusters,
            key=lambda values: (len({v["column"] for v in values}), len(values)),
            default=[],
        )
        columns = len({vote["column"] for vote in cluster})
        diagnostic: dict[str, Any] = {
            "anchors": len(anchors),
            "anchor_source": source,
            "candidates": candidates,
            "votes": votes,
            "consistent_columns": columns,
        }
        delta = None
        if columns >= 3 and len(cluster) > len(votes) / 2:
            value = round(float(np.median([vote["delta"] for vote in cluster])))
            if -2 <= value <= maximum:
                delta = max(0, value)
        diagnostic["delta"] = delta
        return delta, diagnostic

    def joint(anchors: Sequence[Sequence[int]], source: str) -> tuple[int | None, dict[str, Any]]:
        delta, evidence = joint_card_translation(
            before,
            after,
            first,
            second,
            anchors,
            layout,
            threshold=0.80,
            margin=0.04,
            neighbourhood=8,
            color_threshold=color_threshold,
            color_margin=color_margin,
        )
        return delta, {"anchor_source": source, "delta": delta, "joint": evidence}

    attempts: list[dict[str, Any]] = []
    if (
        len(boxes) >= 6
        and len({round((box[0] - layout["first_x"]) / layout["column_pitch"]) for box in boxes}) >= 3
    ):
        delta, diagnostic = evaluate(boxes, "lower_contours")
        attempts.append(diagnostic)
        if delta is not None:
            return delta, diagnostic

    delta, diagnostic = joint(contours, "joint_contours")
    if delta is not None:
        return delta, {**diagnostic, "attempts": attempts}
    attempts.append(diagnostic)

    levels = (
        ocr_anchor_fn(before)
        if (layout.get("scroll_anchor_ocr", True) and ocr_anchor_fn is not None)
        else []
    )
    boxes = [
        box for box in cards_fn(before, levels)
        if gy <= box[1] <= gy + gh - height - 8
    ]
    delta, diagnostic = evaluate(boxes, "levels_and_contours")
    if delta is None:
        attempts.append(diagnostic)
        delta, diagnostic = joint(boxes, "joint_levels_and_contours")
    return delta, {**diagnostic, "attempts": attempts}


class CardGridSession:
    """Composable session helper for evidence capture, focus generation guards, and scroll logs."""

    def __init__(self, runtime, folder: Path):
        self.rt = runtime
        self.folder = folder

    def save_image(self, filename: str, frame: np.ndarray | None) -> str:
        if frame is not None:
            from diagnostics import save_image
            save_image(
                self.folder / filename,
                frame,
                full_frame=frame.shape[:2] in ((720, 1280), (5120, 1280)),
            )
        return filename

    def current_generation(self, *, focus_sensitive: bool = False):
        self.rt.check_focus()
        if focus_sensitive:
            return self.rt._focus_generation
        return self.rt.observation_generation()

    def check_generation(self, generation, *, focus_sensitive: bool = False) -> None:
        if self.current_generation(focus_sensitive=focus_sensitive) != generation:
            raise RescanSlot()

    def record_scroll(
        self,
        snapshot: dict[str, Any],
        diagnostics: dict[str, Any],
        before: np.ndarray | None,
        after: np.ndarray | None,
        amount: int,
        delta: int | None,
        phase: str,
    ) -> None:
        events = snapshot["scan"]["scrolls"]
        event = {
            **diagnostics,
            "phase": phase,
            "wheel_amount": amount,
            "delta": delta,
        }
        if delta is None:
            prefix = f"scroll_{len(events):03d}_{phase}"
            event["before"] = self.save_image(prefix + "_before.jpg", before)
            event["after"] = self.save_image(prefix + "_after.jpg", after)
        events.append(event)
