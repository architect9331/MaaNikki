"""Shared minimap localization policy and trusted position history."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from functools import lru_cache
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from task_control import task_time as time
import cv2
import numpy as np
from client_config import cache_dir
from vision import read_image
from .camera import CameraBackground, camera_heading
from .heading import player_heading
from .frames import minimap_sample, reference_crop
from .matching import MIN_KNOWN_COVERAGE, coverage, match_map, prepare_local_correlation
from .models import MINIMAP_POSITION_SCORE, MapSpec, NavigationError


MIN_HEADING_CONFIDENCE = .3
# Maps with `position_score_floor: null` allow pale low-contrast plains (~0.25-0.50),
# but must still reject post-teleport fade or noise frames with <=0.15 correlation.
MIN_UNFLOORED_POSITION_SCORE = .15

_ROOT = Path(__file__).resolve().parents[2]
_LARGE_MAP_PIXEL_THRESHOLD = 32_000_000
_MMAP_WRITE_LOCK = threading.Lock()
_MMAP_WRITING: set[str] = set()
_PLAYER_HEADING_SPEC = SimpleNamespace(center=(22.0 / 1.5, 22.0 / 1.5))


def _map_mmap_cache_path(image_path: Path, stat: os.stat_result) -> Path:
    base = cache_dir(_ROOT) / "navigation_maps"
    tag = f"{image_path.stem}_{stat.st_mtime_ns}_{stat.st_size}.npy"
    return base / tag


def _write_mmap_cache_async(cache_path: Path, array: np.ndarray) -> None:
    key = str(cache_path)
    with _MMAP_WRITE_LOCK:
        if key in _MMAP_WRITING or cache_path.is_file():
            return
        _MMAP_WRITING.add(key)

    def _worker():
        tmp = cache_path.with_suffix(".tmp.npy")
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            # Remove stale cache versions of the same map stem to avoid disk bloat.
            prefix = cache_path.name.split("_", 1)[0] + "_"
            for old in cache_path.parent.glob(f"{prefix}*.npy"):
                if old != cache_path and old != tmp:
                    try:
                        old.unlink()
                    except OSError:
                        pass
            np.save(tmp, array, allow_pickle=False)
            os.replace(tmp, cache_path)
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
        finally:
            with _MMAP_WRITE_LOCK:
                _MMAP_WRITING.discard(key)

    threading.Thread(target=_worker, name="nav-map-cache", daemon=True).start()


def _load_map_grayscale(image_path: Path, expected_shape: tuple[int, int]):
    """Load grayscale map, using a verified read-only .npy mmap cache for huge maps."""
    use_cache = expected_shape[0] * expected_shape[1] >= _LARGE_MAP_PIXEL_THRESHOLD
    cache_path = None
    if use_cache:
        try:
            stat = image_path.stat()
            cache_path = _map_mmap_cache_path(image_path, stat)
            if cache_path.is_file():
                mapped = np.load(cache_path, mmap_mode="r", allow_pickle=False)
                if mapped.shape == expected_shape and mapped.dtype == np.uint8:
                    return mapped
        except Exception:
            cache_path = None
    img = read_image(image_path, cv2.IMREAD_GRAYSCALE)
    if img is None or img.shape != expected_shape:
        return img
    if cache_path is not None:
        _write_mmap_cache_async(cache_path, img)
    return img


@lru_cache(maxsize=16)
def _locate_masks(shape: tuple[int, int], radius: float, scale_720: float):
    h, w = shape
    scale = scale_720 / 1.5
    anchor = ((w - 1) / 2.0, (h - 1) / 2.0)
    yy, xx = np.indices((h, w), dtype=np.float32)
    xx = (xx - anchor[0]) / scale
    yy = (yy - anchor[1]) / scale
    radius_squared = xx * xx + yy * yy
    ring = (radius_squared <= (radius * 1.5) ** 2) & (radius_squared > 13.0 ** 2)
    mask = ring.astype(np.uint8)
    edge_ring = (radius_squared <= 96.0 ** 2) & (radius_squared > 16.0 ** 2)
    edge_mask = edge_ring.astype(np.uint8)
    angles = np.degrees(np.arctan2(xx, -yy))
    return anchor, mask, edge_ring, edge_mask, angles


def _detect_dark_border_shift(frame):
    """Detect an asymmetric black capture border in the 720p game frame."""
    height, width = frame.shape[:2]
    max_bar = 24
    probe = max_bar + 12

    def edge_bar(strip, *, axis, reverse=False):
        # Stride-8 sampling along the long edge reduces pixel work by 8x while
        # preserving exact border width detection with integer arithmetic.
        sampled = strip[::8, :] if axis == 0 else strip[:, ::8]
        rgb_sum = sampled.astype(np.uint16).sum(axis=2)
        if reverse:
            rgb_sum = rgb_sum[:, ::-1] if axis == 0 else rgb_sum[::-1, :]
        # Fast reject: almost all normal frames have bright outermost 2 pixels.
        outer = rgb_sum[:, :2] if axis == 0 else rgb_sum[:2, :]
        if float(outer.mean()) > 13.5:
            return 0
        means = rgb_sum.mean(axis=axis) * (1.0 / 3.0)
        dark_ratios = (rgb_sum <= 48).mean(axis=axis)
        bar = 0
        for mean_val, dark_ratio in zip(means[:max_bar], dark_ratios[:max_bar]):
            if mean_val <= 4.5 and dark_ratio >= .95:
                bar += 1
            else:
                break
        if bar < 2:
            return 0
        interior = float(np.mean(means[bar:bar + 12]))
        if interior < float(np.mean(means[:bar])) + 10.0:
            return 0
        return bar

    left = edge_bar(frame[:, :probe], axis=0)
    right = edge_bar(frame[:, width - probe:], axis=0, reverse=True)
    top = edge_bar(frame[:probe, :], axis=1)
    bottom = edge_bar(frame[height - probe:, :], axis=1, reverse=True)
    dx = left if (left >= 2 and right == 0) else (-right if (right >= 2 and left == 0) else 0)
    dy = top if (top >= 2 and bottom == 0) else (-bottom if (bottom >= 2 and top == 0) else 0)
    return dx, dy


def _detect_minimap_circle(reference, cx, cy, search_pad=130):
    """Find the circular minimap bezel near `(cx, cy)` in 1080p coordinates."""
    x0, y0 = max(0, round(cx - search_pad)), max(0, round(cy - search_pad))
    x1, y1 = min(1920, round(cx + search_pad)), min(1080, round(cy + search_pad))
    crop = reference_crop(reference, x0, y0, x1, y1)
    if crop.size == 0:
        return None
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    circles = cv2.HoughCircles(
        cv2.GaussianBlur(gray, (5, 5), 1.2),
        cv2.HOUGH_GRADIENT, dp=1.0, minDist=20,
        param1=90, param2=30, minRadius=96, maxRadius=112,
    )
    if circles is None:
        return None
    best = min(circles[0], key=lambda c: np.hypot(c[0] + x0 - cx, c[1] + y0 - cy))
    return float(best[0] + x0), float(best[1] + y0), float(best[2])


def _detect_cyan_pivots(reference, cx, cy, search=18):
    """Return centroids of cyan minimap chevron candidates near `(cx, cy)`."""
    x0, y0 = max(0, round(cx - search)), max(0, round(cy - search))
    x1, y1 = min(1920, round(cx + search + 1)), min(1080, round(cy + search + 1))
    crop = reference_crop(reference, x0, y0, x1, y1)
    if crop.size == 0:
        return []
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (75, 45, 80), (110, 255, 255))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    centers = []
    for contour in contours:
        area = cv2.contourArea(contour)
        if not 25 <= area <= 220:
            continue
        moments = cv2.moments(contour)
        if moments["m00"] > 0:
            centers.append((moments["m10"] / moments["m00"] + x0,
                            moments["m01"] / moments["m00"] + y0))
    return centers


def _player_heading_fast(frame_or_ref, spec):
    """Run heading.player_heading on a tiny 45x45 1080p crop without upscaling the full frame."""
    cx, cy = (round(value * 1.5) for value in spec.center)
    radius = 22
    crop = reference_crop(frame_or_ref, cx - radius, cy - radius, cx + radius + 1, cy + radius + 1)
    if crop.shape[:2] != (2 * radius + 1, 2 * radius + 1):
        return {"heading": None, "reason": "crop_unavailable"}
    return player_heading(crop, _PLAYER_HEADING_SPEC)


@dataclass(frozen=True)
class Pose:
    x: float
    y: float
    score: float
    margin: float
    heading: float | None
    heading_confidence: float
    position_reliable: bool = True

    def dict(self):
        return asdict(self)


class Locator:
    # Keep the existing tooling entry point; the implementation lives in the
    # shared map matcher so legacy callers also receive missing-tile fixes.
    match = staticmethod(match_map)

    def __init__(self, spec: MapSpec):
        self._base_spec = spec
        self.spec = spec
        if not spec.image.is_file():
            raise NavigationError("地图资源缺失。")
        self.map = _load_map_grayscale(spec.image, (spec.height, spec.width))
        if self.map is None or self.map.shape != (spec.height, spec.width):
            raise NavigationError("地图图片尺寸不符合清单。")
        self._coarse_path = spec.image.with_name(spec.id+"_bigmap.png")
        self._mask_path = spec.image.with_name(spec.id+"_mask.png")
        self._coarse = None
        self._coarse_loaded = False
        self._bigmap_mask = None
        self._bigmap_mask_loaded = False
        self.previous = None
        self.position_time = time.monotonic()-30
        self.heading_diagnostics = {}
        self.last_frame = None
        self.camera_background = CameraBackground()
        self._border_shift = (0, 0)
        self._center_calibrated = False
        self._circle_checked = False
        self._last_circle_check_at = 0.0

    @property
    def coarse(self):
        if not self._coarse_loaded:
            self._coarse = (read_image(self._coarse_path, cv2.IMREAD_GRAYSCALE)
                            if self._coarse_path.is_file()
                            else cv2.resize(self.map, None, fx=.25, fy=.25))
            self._coarse_loaded = True
        return self._coarse

    @coarse.setter
    def coarse(self, value):
        self._coarse = value
        self._coarse_loaded = True

    @property
    def bigmap_mask(self):
        if not self._bigmap_mask_loaded:
            self._bigmap_mask = (read_image(self._mask_path, cv2.IMREAD_GRAYSCALE)
                                 if self._mask_path.is_file() else None)
            self._bigmap_mask_loaded = True
        return self._bigmap_mask

    @bigmap_mask.setter
    def bigmap_mask(self, value):
        self._bigmap_mask = value
        self._bigmap_mask_loaded = True

    def reset(self):
        self.spec = self._base_spec
        self.previous = None
        self.position_time = time.monotonic()-30
        self.camera_background.reset()
        self._border_shift = (0, 0)
        self._center_calibrated = False
        self._circle_checked = False
        self._last_circle_check_at = 0.0

    def sync_minimap_center(self, frame, reference=None):
        """Adapt minimap pivot when capture borders or HUD offsets shift the frame."""
        dx, dy = _detect_dark_border_shift(frame)
        bx, by = self._base_spec.center
        bx_1080, by_1080 = bx * 1.5, by * 1.5
        src = reference if reference is not None else frame
        if dx or dy:
            if self._center_calibrated and (dx, dy) == self._border_shift:
                return self.spec
            cand_x, cand_y = bx_1080 + dx * 1.5, by_1080 + dy * 1.5
            pivots = _detect_cyan_pivots(src, cand_x, cand_y, search=18)
            chev_ok = any(np.hypot(px - cand_x, py - cand_y) <= 5.0 for px, py in pivots)
            circ_ok = chev_ok
            if not circ_ok:
                circ = _detect_minimap_circle(src, cand_x, cand_y)
                circ_ok = circ is not None and np.hypot(circ[0] - cand_x, circ[1] - cand_y) <= 5.0
            if circ_ok:
                self.spec = replace(self._base_spec, center=(round(bx + dx, 4), round(by + dy, 4)))
                self._border_shift = (dx, dy)
                self._center_calibrated = True
                self._circle_checked = True
                self._last_circle_check_at = time.monotonic()
            return self.spec
        if self._border_shift != (0, 0):
            self.spec = self._base_spec
            self._border_shift = (0, 0)
            self._center_calibrated = False
            self._circle_checked = False
        if not self._circle_checked:
            now = time.monotonic()
            self._circle_checked = True
            self._last_circle_check_at = now
            # Fast chevron check around the expected center: if the player chevron
            # sits cleanly at the default pivot, skip expensive HoughCircles.
            cx_cur, cy_cur = self.spec.center[0] * 1.5, self.spec.center[1] * 1.5
            fast_pivots = _detect_cyan_pivots(src, cx_cur, cy_cur, search=12)
            if len(fast_pivots) == 1 and np.hypot(fast_pivots[0][0] - cx_cur, fast_pivots[0][1] - cy_cur) <= 3.5:
                return self.spec
            circ = _detect_minimap_circle(src, bx_1080, by_1080)
            if circ is not None and np.hypot(circ[0] - bx_1080, circ[1] - by_1080) >= 3.5:
                pivots = _detect_cyan_pivots(src, circ[0], circ[1], search=12)
                if len(pivots) == 1 and np.hypot(pivots[0][0] - circ[0], pivots[0][1] - circ[1]) <= 4.5:
                    self.spec = replace(
                        self._base_spec,
                        center=(round(pivots[0][0]) / 1.5, round(pivots[0][1]) / 1.5),
                    )
                    self._center_calibrated = True
        return self.spec

    def accept(self, pose):
        if not pose.position_reliable:
            raise NavigationError("未通过校验的位置不能更新导航记录。")
        self.previous = pose
        self.position_time = time.monotonic()

    def camera_heading(self, reference, x, y, *, use_terrain=False):
        heading, confidence, self.heading_diagnostics = camera_heading(
            reference, self.map, self.spec, x, y,
            terrain=self.camera_background if use_terrain else None)
        return heading, confidence

    def locate(self, frame, hint=None, search_radius=75, *, commit=True, reset_continuity=False,
               progress=None):
        self.last_frame = frame
        self.sync_minimap_center(frame)
        patch = minimap_sample(frame, self.spec)
        anchor, mask, edge_ring, edge_mask, angles = _locate_masks(
            patch.shape, float(self.spec.radius), float(self.spec.scale))
        if hint is None and self.previous:
            hint = self.previous.x, self.previous.y
        if hint is None:
            small = cv2.resize(patch, None, fx=.25, fy=.25, interpolation=cv2.INTER_NEAREST)
            px, py, _, _ = match_map(self.coarse, small, kernel=9, peak_mask=self.bigmap_mask)
            hint = px*4, py*4
        pad_x, pad_y = max(patch.shape[1]*1.3/2, search_radius), max(patch.shape[0]*1.3/2, search_radius)
        x, y = max(0, round(hint[0]-pad_x)), max(0, round(hint[1]-pad_y))
        local = self.map[y:min(self.spec.height, round(hint[1]+pad_y)),
                         x:min(self.spec.width, round(hint[0]+pad_x))]
        local_prep_luma = prepare_local_correlation(local, edges=False)
        local_valid = local_prep_luma["valid"]
        matches = {}

        # Per-frame cache so camera_heading runs at most once per pose/tick.
        cam_cache: list[tuple[float, float, float | None, float, dict]] = []

        def cached_camera_heading(cx_abs: float, cy_abs: float, *, use_terrain: bool = False):
            for qx, qy, qh, qc, qd in cam_cache:
                if abs(cx_abs - qx) <= 1.5 and abs(cy_abs - qy) <= 1.5:
                    # Only recompute when terrain filling is requested on an incomplete
                    # background and we actually have a cached live terrain patch.
                    need_fill = (
                        use_terrain
                        and qd.get("incomplete", False)
                        and self.camera_background.origin is not None
                        and qd.get("live_background_pixels", 0) == 0
                    )
                    if not need_fill:
                        self.heading_diagnostics = dict(qd)
                        return qh, qc
            heading_val, conf_val = self.camera_heading(frame, cx_abs, cy_abs, use_terrain=use_terrain)
            diag_copy = dict(self.heading_diagnostics)
            cam_cache.append((cx_abs, cy_abs, heading_val, conf_val, diag_copy))
            return heading_val, conf_val

        def attempt(name, sample, sample_mask, floor, *, edges=False):
            try:
                prep = None if edges else local_prep_luma
                result = match_map(local, sample, sample_mask, minimum_score=floor,
                                   edges=edges, anchor=anchor, _prepared=prep)
                mx, my, score, peak = result
                matches[name] = {"position": [mx+x, my+y], "score": score, "local_peak": peak}
                return result
            except (NavigationError, cv2.error) as error:
                matches[name] = {"error": str(error)}
                return None
            finally:
                if progress:
                    progress()

        floor = self.spec.position_score_floor
        match_floor = MINIMAP_POSITION_SCORE if floor is None else floor
        selected = initial = attempt("luma", patch, mask, match_floor)
        method = "luma"
        consensus_accepted = False

        def evaluate_outside_cone(lx, ly):
            direction, confidence = cached_camera_heading(lx+x, ly+y)
            matches["outside_camera_cone"] = {"heading": direction, "confidence": confidence,
                                               "accepted": False}
            if progress:
                progress()
            if direction is None or confidence < .5:
                return None, matches["outside_camera_cone"]
            outside = edge_ring & (np.abs((angles-direction+180) % 360-180) > 55)
            cone_mask = outside.astype(np.uint8)
            cone = attempt("outside_camera_cone", patch, cone_mask, match_floor)
            diagnostics = matches["outside_camera_cone"]
            diagnostics.update(heading=direction, confidence=confidence, accepted=False)
            return (cone, cone_mask), diagnostics

        if selected is not None and selected[2] >= match_floor:
            # On high-contrast or low-feature shorelines, the minimap flashlight cone
            # can shift full-ring peaks or pull luma to a side ripple along the shore;
            # prefer outside-cone terrain when it matches cleanly and keeps valid heading.
            lx, ly = initial[:2]
            cone_result, diagnostics = evaluate_outside_cone(lx, ly)
            if cone_result is not None:
                cone, cone_mask = cone_result
                if cone is not None:
                    cx, cy, score, peak = cone
                    agreement = float(np.hypot(cx-lx, cy-ly))
                    known_fraction = (
                        1.0 if local_prep_luma["fast_no_zero"]
                        else coverage(local, patch.shape, cone_mask, (cx+.5, cy+.5), _valid=local_valid)
                    )
                    cone_floor = max(.65, match_floor)
                    near_refinement = (
                        agreement <= 4.0
                        and score >= max(cone_floor, initial[2]+.02)
                        and (
                            peak >= max(.02, initial[3]*.75)
                            or (score >= .92 and peak >= max(.005, initial[3]*.5))
                        )
                    )
                    shoreline_override = False
                    strong_shoreline_cone = (
                        score >= max(.94, initial[2]+.10)
                        and peak >= max(.008, initial[3]*1.25)
                    )
                    # Near the 1.0 correlation ceiling on smooth straight beaches,
                    # an additive +0.10 margin is unreachable once luma exceeds 0.90
                    # and along-shore prominence stays low (~0.002) for both methods.
                    # Accept outside-cone when masking the cone cuts residual error
                    # by at least 4x into near-exact fit while keeping peak parity.
                    near_perfect_cone = (
                        score >= .98
                        and (1.0-score) <= (1.0-initial[2])*.25
                        and peak >= max(.0015, initial[3]*.75)
                    )
                    if not near_refinement and (strong_shoreline_cone or near_perfect_cone):
                        dir2, conf2 = cached_camera_heading(cx+x, cy+y)
                        shoreline_override = (
                            dir2 is not None and conf2 >= .7
                            and abs((dir2-diagnostics["heading"]+180) % 360-180) <= 10.0
                        )
                        diagnostics.update(override_heading=dir2, override_confidence=conf2)
                    accepted = (
                        known_fraction >= MIN_KNOWN_COVERAGE
                        and (near_refinement or shoreline_override)
                    )
                    diagnostics.update(
                        method_agreement=agreement,
                        known_fraction=known_fraction,
                        refinement=True,
                        accepted=accepted,
                    )
                    if accepted:
                        selected, method = cone, "outside_camera_cone"
        else:
            edge = attempt("known_terrain_edges", patch, edge_mask, match_floor, edges=True)
            if edge is not None and edge[2] >= match_floor:
                selected, method = edge, "known_terrain_edges"
            elif initial is not None:
                # A failed edge candidate has no vote over this fallback.
                lx, ly = initial[:2]
                cone_result, diagnostics = evaluate_outside_cone(lx, ly)
                if cone_result is not None:
                    cone, cone_mask = cone_result
                    cone_floor = max(.65, match_floor)
                    if cone is not None:
                        cx, cy, score, peak = cone
                        agreement = float(np.hypot(cx-lx, cy-ly))
                        edge_agreement = (
                            float(np.hypot(cx-edge[0], cy-edge[1]))
                            if edge is not None else float("inf")
                        )
                        known_fraction = (
                            1.0 if local_prep_luma["fast_no_zero"]
                            else coverage(local, patch.shape, cone_mask, (cx+.5, cy+.5), _valid=local_valid)
                        )
                        # Dense checkpoint/building icons, multi-layer floor shading,
                        # or translucent colored quest-zone circles (which compound
                        # with the camera cone tint) can cap normalized scores around
                        # 0.35-0.54 even at the true sub-pixel pose; accept when
                        # luma, terrain edges, and outside-cone all peak within
                        # 1.5 px with sharp local prominence.
                        triple_consensus = (
                            agreement <= 1.5
                            and edge_agreement <= 1.5
                            and score >= max(.45, match_floor-.10)
                            and peak >= .05
                            and initial[2] >= .35
                            and initial[3] >= .045
                            and edge is not None
                            and edge[2] >= .40
                            and edge[3] >= .06
                        )
                        accepted = (
                            agreement <= 2
                            and known_fraction >= MIN_KNOWN_COVERAGE
                            and (
                                (score >= cone_floor and peak >= .02)
                                or (
                                    score >= match_floor
                                    and peak >= .04
                                    and edge is not None
                                    and edge[2] >= .45
                                    and edge[3] >= .05
                                    and edge_agreement <= 2
                                )
                                or triple_consensus
                            )
                        )
                        diagnostics.update(
                            method_agreement=agreement,
                            edge_agreement=edge_agreement if np.isfinite(edge_agreement) else None,
                            known_fraction=known_fraction,
                            triple_consensus=triple_consensus,
                            accepted=accepted,
                        )
                        if accepted:
                            selected, method = cone, "outside_camera_cone"
                            consensus_accepted = triple_consensus
        px, py, score, detail = selected or (hint[0]-x, hint[1]-y, 0.0, 0.0)
        px, py = px+x, py+y
        candidate = [px, py]
        elapsed = time.monotonic()-self.position_time
        unreliable = (selected is None or not np.isfinite(score)
                      or score < MIN_UNFLOORED_POSITION_SCORE
                      or (floor is not None and score < floor and not consensus_accepted))
        rejected = bool(self.previous and not reset_continuity and elapsed <= 20
                        and np.hypot(px-self.previous.x, py-self.previous.y) >= 50*elapsed+.5)
        if rejected or unreliable:
            px, py = (self.previous.x, self.previous.y) if self.previous else hint
            heading, confidence = None, 0.0
            if not self.heading_diagnostics:
                self.heading_diagnostics = {}
        else:
            heading, confidence = cached_camera_heading(px, py, use_terrain=True)
        self.heading_diagnostics["player_arrow"] = _player_heading_fast(frame, self.spec)
        self.heading_diagnostics.update(position_method="correlation_rejected" if unreliable else
            "speed_rejected" if rejected else "map_correlation", position_reliable=not (unreliable or rejected),
            candidate_position=candidate, position_elapsed=elapsed, score=score, local_peak=detail,
            position_match=method, position_matches=matches, position_score_floor=floor,
            position_sampling="native_centered_antialias", position_center=list(self.spec.center),
            position_patch_shape=list(patch.shape))
        # Every consumer receives the same trust decision, including local
        # insect approaches and teleport checks that do not use Navigator.
        if unreliable or rejected:
            self.heading_diagnostics.update(camera_method=self.heading_diagnostics.get("method"),
                                            method="position_unavailable")
            heading, confidence = None, 0.0
        elif heading is not None and confidence < MIN_HEADING_CONFIDENCE:
            self.heading_diagnostics["method"] = "heading_uncertain"
            heading = None
        if unreliable or rejected:
            self._circle_checked = False
        pose = Pose(px, py, score, detail, heading, confidence, not (unreliable or rejected))
        if commit and pose.position_reliable:
            self.accept(pose)
        return pose
