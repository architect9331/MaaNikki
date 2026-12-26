"""Hybrid 3D terrain walkability grid, anchor search, and local A* pathfinder."""
from __future__ import annotations

import heapq
import json
import math
from pathlib import Path

import cv2
import numpy as np

from core.terrain_store import load_terrain_heightmap
from .material_route_catalog import (
    GatherSuitSpec,
    GingerbreadSpec,
    M_PER_MAP_PX,
    MaterialPoint,
    UNMODELED_OBSTACLE_BOXES,
    _point_in_suit_range,
)

MAP_SEA_Z = {
    "miraland": -246.5,
    "serenity": -17.2,
    "danqing": -248.0,
    "wanxiang": -180.0,
    "firework": 1.5,
}


class TerrainWalkabilityGrid:
    """Hybrid 3D terrain + 2D map water/obstacle walkability and local A* pathfinder."""

    def __init__(self, root: Path, map_id: str, width: int, height: int):
        self.root = root
        self.map_id = map_id
        self.width = width
        self.height = height
        self.px_scale = 1.0
        self.z_map: np.ndarray | None = None
        self.slope_deg: np.ndarray | None = None
        self.obs_mask: np.ndarray | None = None
        self.near_obs_mask: np.ndarray | None = None
        self.wide_obs_mask: np.ndarray | None = None
        self.water_mask: np.ndarray | None = None
        self.sea_z: float = MAP_SEA_Z.get(map_id, -999.0)
        self._load_grids()

    def _load_grids(self) -> None:
        npz_path = self.root / ".local/terrain_grids" / f"{self.map_id}.npz"
        if npz_path.is_file():
            try:
                with np.load(npz_path) as data:
                    z = data["z_map"].astype(np.float32)
                    self.z_map = z
                    self.slope_deg = data["slope_deg"].astype(np.float32)
                    self.obs_mask = data["obs_mask"].astype(bool)
                    self.px_scale = float(data["px_scale"]) if "px_scale" in data.files else 1.0
                if self.map_id not in MAP_SEA_Z:
                    valid_z = z[~np.isnan(z)]
                    if valid_z.size > 0:
                        self.sea_z = float(np.percentile(valid_z, 3.5))
            except Exception:
                self.z_map = None

        decoded, _ = load_terrain_heightmap(
            self.root / "resource/navigation",
            self.map_id,
            include_slope=True,
        )
        if decoded is not None:
            png_obs = decoded.obs_grid
            if self.z_map is None:
                self.px_scale = decoded.px_scale
                self.z_map = decoded.to_float32_z_map()
                self.slope_deg = decoded.slope_deg
                self.obs_mask = png_obs.copy()
            elif self.obs_mask is not None:
                if png_obs.shape == self.obs_mask.shape:
                    self.obs_mask |= png_obs
                else:
                    up_obs = (
                        cv2.resize(
                            png_obs.astype(np.uint8),
                            (self.obs_mask.shape[1], self.obs_mask.shape[0]),
                            interpolation=cv2.INTER_NEAREST,
                        )
                        > 0
                    )
                    self.obs_mask |= up_obs

        img_path = self.root / "resource/navigation/maps" / f"{self.map_id}.png"
        if img_path.is_file() and (self.z_map is None or self.width * self.height <= 4096 * 4096):
            try:
                raw = np.fromfile(str(img_path), dtype=np.uint8)
                bgr = cv2.imdecode(raw, cv2.IMREAD_COLOR)
                if bgr is not None:
                    b, r = bgr[:, :, 0].astype(np.int16), bgr[:, :, 2].astype(np.int16)
                    self.water_mask = (b - r >= 28) & (b >= 95) & (r <= 145)
            except Exception:
                self.water_mask = None

        if self.obs_mask is not None:
            self._apply_telemetry_obstacles()
            base_u8 = self.obs_mask.astype(np.uint8)
            k_near = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
            k_wide = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
            self.near_obs_mask = cv2.dilate(base_u8, k_near, iterations=1) > 0
            self.wide_obs_mask = cv2.dilate(base_u8, k_wide, iterations=1) > 0

    def _apply_telemetry_obstacles(self) -> None:
        """Mark verified unmodeled prop footprints and repeated telemetry stuck poses in obs_mask."""
        if self.obs_mask is None:
            return
        gh, gw = self.obs_mask.shape

        for x0, y0, x1, y1 in UNMODELED_OBSTACLE_BOXES.get(self.map_id, ()):
            gx0 = max(0, int(math.floor(x0 * self.px_scale)))
            gx1 = min(gw - 1, int(math.ceil(x1 * self.px_scale)))
            gy0 = max(0, int(math.floor(y0 * self.px_scale)))
            gy1 = min(gh - 1, int(math.ceil(y1 * self.px_scale)))
            if gx0 <= gx1 and gy0 <= gy1:
                self.obs_mask[gy0 : gy1 + 1, gx0 : gx1 + 1] = True

        from client_config import debug_dir
        telem_dir = debug_dir(self.root) / "route_telemetry"
        if not telem_dir.is_dir():
            return
        spire_coords: list[tuple[float, float]] = []
        ckpt_path = self.root / "resource/navigation/checkpoints.json"
        if ckpt_path.is_file():
            try:
                ckpts = json.loads(ckpt_path.read_text(encoding="utf-8")).get("maps", {}).get(self.map_id, [])
                spire_coords = [(float(c["x"]), float(c["y"])) for c in ckpts if "x" in c and "y" in c]
            except Exception:
                spire_coords = []

        stuck_pts: list[tuple[float, float, int]] = []
        for jf in sorted(telem_dir.glob("*.jsonl"))[-60:]:
            try:
                for line in jf.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    if rec.get("map") != self.map_id:
                        continue
                    for wp in rec.get("waypoints") or ():
                        unstucks = int(wp.get("unstuck_count") or 0)
                        if unstucks < 2 and not (wp.get("outcome") == "failed" and unstucks >= 1):
                            continue
                        for sp in wp.get("stuck_poses") or ():
                            if isinstance(sp, (list, tuple)) and len(sp) >= 2:
                                sx, sy = float(sp[0]), float(sp[1])
                                if any(math.hypot(sx - cx, sy - cy) <= 4.0 for cx, cy in spire_coords):
                                    continue
                                stuck_pts.append((sx, sy, unstucks))
            except Exception:
                continue

        for sx, sy, unstucks in stuck_pts:
            rad_px = 3.2 if unstucks >= 4 else 2.0
            rad_cells = max(1, int(round(rad_px * self.px_scale)))
            gx = int(round(sx * self.px_scale))
            gy = int(round(sy * self.px_scale))
            for dy in range(-rad_cells, rad_cells + 1):
                for dx in range(-rad_cells, rad_cells + 1):
                    if dx * dx + dy * dy <= rad_cells * rad_cells:
                        nx, ny = gx + dx, gy + dy
                        if 0 <= nx < gw and 0 <= ny < gh:
                            self.obs_mask[ny, nx] = True

    def elevation(self, x: float, y: float, default: float = float("nan")) -> float:
        if self.z_map is None:
            return default
        gh, gw = self.z_map.shape
        gx = int(round(x * self.px_scale))
        gy = int(round(y * self.px_scale))
        if 0 <= gx < gw and 0 <= gy < gh:
            v = float(self.z_map[gy, gx])
            if not math.isnan(v):
                return v
        return default

    def slope(self, x: float, y: float) -> float:
        if self.slope_deg is None:
            return 0.0
        gh, gw = self.slope_deg.shape
        gx = int(round(x * self.px_scale))
        gy = int(round(y * self.px_scale))
        if 0 <= gx < gw and 0 <= gy < gh:
            return float(self.slope_deg[gy, gx])
        return 0.0

    def is_water(self, x: float, y: float) -> bool:
        if self.water_mask is not None:
            wh, ww = self.water_mask.shape
            ix, iy = int(round(x)), int(round(y))
            if 0 <= ix < ww and 0 <= iy < wh and self.water_mask[iy, ix]:
                return True
        z = self.elevation(x, y)
        if not math.isnan(z) and z < self.sea_z - 0.5:
            return True
        return False

    def is_obstacle(self, x: float, y: float) -> bool:
        if self.obs_mask is None:
            return False
        gh, gw = self.obs_mask.shape
        gx = int(round(x * self.px_scale))
        gy = int(round(y * self.px_scale))
        if 0 <= gx < gw and 0 <= gy < gh:
            return bool(self.obs_mask[gy, gx])
        return False

    def has_obstacle_near(self, x: float, y: float, clearance_px: float = 2.4) -> bool:
        mask = self.wide_obs_mask if clearance_px >= 3.6 else self.near_obs_mask
        if mask is None:
            return self.is_obstacle(x, y)
        gh, gw = mask.shape
        gx = int(round(x * self.px_scale))
        gy = int(round(y * self.px_scale))
        if 0 <= gx < gw and 0 <= gy < gh:
            return bool(mask[gy, gx])
        return False

    def is_walkable(self, x: float, y: float, ref_z: float | None = None, max_slope: float = 42.0) -> bool:
        if not (4.0 <= x < self.width - 4.0 and 4.0 <= y < self.height - 4.0):
            return False
        if self.is_water(x, y) or self.is_obstacle(x, y):
            return False
        slp = self.slope(x, y)
        if slp > max_slope:
            return False
        if ref_z is not None:
            gz = self.elevation(x, y)
            if not math.isnan(gz) and abs(gz - ref_z) <= 6.0 and slp > max_slope:
                return False
        return True

    def _find_walkable_anchor_common(
        self,
        points: list[MaterialPoint],
        *,
        safe_radius_px: float,
        max_dz_m: float,
        cover_counter,
        existing_anchors: list[tuple[float, float, float]] | None,
        sep_z_limit: float,
        sep_penalty_fn,
        max_r_cap: int | None,
        min_cover_ratio: float,
        r_weight: float,
    ) -> tuple[float, float, float]:
        """Unified ground-anchor search shared by Gingerbread and AOE suit profiles."""
        cx = sum(p.x for p in points) / len(points)
        cy = sum(p.y for p in points) / len(points)
        cz = float(np.median([p.z for p in points]))
        gz = self.elevation(cx, cy, default=cz)
        anchor_z = gz if (not math.isnan(gz) and abs(gz - cz) <= max(6.5, max_dz_m)) else cz

        def min_sep_m(tx: float, ty: float, tz: float) -> float:
            if not existing_anchors:
                return 999.0
            best = 999.0
            for ax, ay, az in existing_anchors:
                if abs(tz - az) <= sep_z_limit:
                    d_m = math.hypot(tx - ax, ty - ay) * M_PER_MAP_PX
                    if d_m < best:
                        best = d_m
            return best

        if not existing_anchors:
            if self.is_walkable(cx, cy, ref_z=anchor_z, max_slope=34.0) and not self.has_obstacle_near(cx, cy, clearance_px=3.8):
                if cover_counter(cx, cy, anchor_z, 0.0) == len(points):
                    return round(cx, 2), round(cy, 2), round(anchor_z, 2)

        best_pt = (round(cx, 2), round(cy, 2), round(anchor_z, 2))
        best_score = -1e9
        max_r = int(math.ceil(safe_radius_px))
        if max_r_cap is not None:
            max_r = min(max_r_cap, max_r)
        step_r = 2 if max_r <= 20 else 3
        radii = [0] + list(range(1, max_r + 1, step_r))
        min_covered = len(points) if min_cover_ratio >= 1.0 else max(1, int(len(points) * min_cover_ratio))
        z_dev_limit = 5.0 if max_r_cap is None else max(6.0, max_dz_m)
        for r in radii:
            if r == 0:
                steps = 1
            elif max_r_cap is None:
                steps = max(8, int(round(2 * math.pi * r / 2.0)))
            else:
                steps = max(8, min(28, int(round(2 * math.pi * r / 2.5))))
            for s in range(steps):
                ang = 2.0 * math.pi * s / steps
                tx = cx if r == 0 else cx + r * math.cos(ang)
                ty = cy if r == 0 else cy + r * math.sin(ang)
                if not self.is_walkable(tx, ty, ref_z=anchor_z, max_slope=38.0):
                    continue
                tz = self.elevation(tx, ty, default=cz)
                if math.isnan(tz) or abs(tz - cz) > z_dev_limit:
                    tz = cz
                covered = cover_counter(tx, ty, tz, 0.35)
                if covered < min_covered and len(points) > 1:
                    continue
                slp_pen = self.slope(tx, ty) * 0.08
                obs_pen = (
                    80.0 if self.has_obstacle_near(tx, ty, clearance_px=3.8)
                    else (24.0 if self.has_obstacle_near(tx, ty, clearance_px=5.5) else 0.0)
                )
                sep_term = sep_penalty_fn(min_sep_m(tx, ty, tz)) if existing_anchors else 0.0
                sc = covered * 100.0 + sep_term - r * r_weight - slp_pen - obs_pen
                if sc > best_score:
                    best_score = sc
                    best_pt = (round(tx, 2), round(ty, 2), round(tz, 2))
            if not existing_anchors and best_score >= len(points) * 100.0 - 15.0:
                break
        return best_pt

    def find_walkable_anchor(
        self,
        points: list[MaterialPoint],
        spec: GingerbreadSpec,
        existing_anchors: list[tuple[float, float, float]] | None = None,
    ) -> tuple[float, float, float]:
        """Find a safe walkable ground anchor within safe_radius_m (3D) covering the cluster."""

        def _count(tx: float, ty: float, tz: float, tol_m: float) -> int:
            r_lim = spec.safe_radius_m + tol_m
            cnt = 0
            for p in points:
                dz = abs(p.z - tz)
                if dz > spec.max_dz_m:
                    continue
                dx_m = (p.x - tx) * M_PER_MAP_PX
                dy_m = (p.y - ty) * M_PER_MAP_PX
                if dx_m * dx_m + dy_m * dy_m + dz * dz <= r_lim * r_lim:
                    cnt += 1
            return cnt

        def _sep_pen(sep_m: float) -> float:
            return (-500.0 + sep_m * 20.0) if sep_m < 17.5 else (min(sep_m, 26.5) * 2.2)

        return self._find_walkable_anchor_common(
            points,
            safe_radius_px=spec.safe_radius_px,
            max_dz_m=spec.max_dz_m,
            cover_counter=_count,
            existing_anchors=existing_anchors,
            sep_z_limit=10.5,
            sep_penalty_fn=_sep_pen,
            max_r_cap=None,
            min_cover_ratio=1.0,
            r_weight=0.32,
        )

    def find_walkable_anchor_for_suit(
        self,
        points: list[MaterialPoint],
        suit: GatherSuitSpec,
        existing_anchors: list[tuple[float, float, float]] | None = None,
    ) -> tuple[float, float, float]:
        """Find a safe walkable ground anchor covering ``points`` under ``suit`` geometry."""

        def _count(tx: float, ty: float, tz: float, tol_m: float) -> int:
            r_lim = suit.safe_radius_m + tol_m
            return sum(1 for p in points if _point_in_suit_range(suit, tx, ty, tz, p.x, p.y, p.z, r_lim))

        def _sep_pen(sep_m: float) -> float:
            if sep_m < suit.min_anchor_sep_m * 0.85:
                return -500.0 + sep_m * 15.0
            return min(sep_m, suit.min_anchor_sep_m * 1.25) * 1.6

        return self._find_walkable_anchor_common(
            points,
            safe_radius_px=suit.safe_radius_px,
            max_dz_m=suit.max_dz_m,
            cover_counter=_count,
            existing_anchors=existing_anchors,
            sep_z_limit=max(10.5, suit.max_dz_m),
            sep_penalty_fn=_sep_pen,
            max_r_cap=32,
            min_cover_ratio=0.8,
            r_weight=0.35,
        )

    def find_path_astar(
        self,
        start: tuple[float, float, float],
        goal: tuple[float, float, float],
        step_px: float = 3.0,
        relaxed: bool = False,
    ) -> list[tuple[float, float, float, bool]] | None:
        """Find a smooth walkable path from start to goal using 3D terrain A*."""
        sx, sy, sz = start
        gx, gy, gz = goal
        dist = math.hypot(gx - sx, gy - sy)
        if dist <= step_px * 1.5:
            jmp = (gz - sz) >= 0.85
            return [(round(gx, 2), round(gy, 2), round(gz, 2), jmp)]
        if dist > 315.0:
            return None
        if dist > 170.0 and step_px < 4.0:
            step_px = 4.0

        n_samples = max(2, int(math.ceil(dist / 2.0)))
        line_ok = True
        prev_z = sz
        for i in range(1, n_samples + 1):
            t = i / n_samples
            mx = sx + (gx - sx) * t
            my = sy + (gy - sy) * t
            if not self.is_walkable(mx, my, max_slope=36.0) or self.has_obstacle_near(mx, my, clearance_px=2.2):
                line_ok = False
                break
            mz = self.elevation(mx, my, default=sz + (gz - sz) * t)
            if abs(mz - prev_z) > 2.2:
                line_ok = False
                break
            prev_z = mz
        if line_ok:
            jmp = 0.55 <= (gz - sz) <= 2.5
            return [(round(gx, 2), round(gy, 2), round(gz, 2), jmp)]

        margin = 55.0
        min_x = max(4.0, min(sx, gx) - margin)
        max_x = min(self.width - 5.0, max(sx, gx) + margin)
        min_y = max(4.0, min(sy, gy) - margin)
        max_y = min(self.height - 5.0, max(sy, gy) + margin)
        cols = max(2, int(round((max_x - min_x) / step_px)) + 1)
        rows = max(2, int(round((max_y - min_y) / step_px)) + 1)

        def to_cell(x: float, y: float) -> tuple[int, int]:
            c = max(0, min(cols - 1, int(round((x - min_x) / step_px))))
            r = max(0, min(rows - 1, int(round((y - min_y) / step_px))))
            return c, r

        def to_xy(c: int, r: int) -> tuple[float, float]:
            return min_x + c * step_px, min_y + r * step_px

        sc, sr = to_cell(sx, sy)
        gc, gr = to_cell(gx, gy)
        open_heap: list[tuple[float, float, int, int]] = [(0.0, 0.0, sc, sr)]
        g_score: dict[tuple[int, int], float] = {(sc, sr): 0.0}
        came_from: dict[tuple[int, int], tuple[int, int]] = {}
        neighbors = [
            (-1, 0, 1.0), (1, 0, 1.0), (0, -1, 1.0), (0, 1, 1.0),
            (-1, -1, 1.414), (1, -1, 1.414), (-1, 1, 1.414), (1, 1, 1.414),
        ]

        max_slp = 56.0 if relaxed else 45.0
        max_step_dz = 5.0 if relaxed else 3.2
        visited = 0
        reached = False
        while open_heap and visited < 6500:
            _, cost, c, r = heapq.heappop(open_heap)
            if (c, r) == (gc, gr):
                reached = True
                break
            if cost > g_score.get((c, r), 1e18):
                continue
            visited += 1
            cx, cy = to_xy(c, r)
            cz = self.elevation(cx, cy, default=sz)
            for dc, dr, d_mult in neighbors:
                nc, nr = c + dc, r + dr
                if not (0 <= nc < cols and 0 <= nr < rows):
                    continue
                nx, ny = to_xy(nc, nr)
                if (nc, nr) != (gc, gr) and not self.is_walkable(nx, ny, max_slope=max_slp):
                    continue
                nz = self.elevation(nx, ny, default=cz)
                dz = nz - cz if not (math.isnan(nz) or math.isnan(cz)) else 0.0
                if abs(dz) > max_step_dz:
                    continue
                slp = self.slope(nx, ny)
                obs_pen = 0.0
                if (nc, nr) != (gc, gr):
                    if self.has_obstacle_near(nx, ny, clearance_px=2.4):
                        obs_pen = 2.4
                    elif self.has_obstacle_near(nx, ny, clearance_px=4.2):
                        obs_pen = 0.75
                step_cost = d_mult * step_px * (
                    1.0 + obs_pen + max(0.0, slp - 15.0) * 0.04 + max(0.0, dz) * 0.35
                )
                ng = cost + step_cost
                if ng < g_score.get((nc, nr), 1e18):
                    g_score[(nc, nr)] = ng
                    came_from[(nc, nr)] = (c, r)
                    h = math.hypot(gc - nc, gr - nr) * step_px
                    heapq.heappush(open_heap, (ng + h, ng, nc, nr))

        if not reached:
            return None

        cells = [(gc, gr)]
        cur = (gc, gr)
        while cur in came_from:
            cur = came_from[cur]
            cells.append(cur)
        cells.reverse()

        raw_pts = []
        for idx, (c, r) in enumerate(cells):
            if idx == 0:
                px, py, pz = sx, sy, sz
            elif idx == len(cells) - 1:
                px, py, pz = gx, gy, gz
            else:
                px, py = to_xy(c, r)
                pz = self.elevation(px, py, default=sz)
            raw_pts.append((px, py, pz))

        return self._simplify_path(raw_pts)

    def _simplify_path(
        self, raw_pts: list[tuple[float, float, float]]
    ) -> list[tuple[float, float, float, bool]]:
        if len(raw_pts) <= 2:
            gx, gy, gz = raw_pts[-1]
            sz = raw_pts[0][2]
            jmp = 0.55 <= (gz - sz) <= 2.5
            return [(round(gx, 2), round(gy, 2), round(gz, 2), jmp)]

        simplified = [raw_pts[0]]
        i = 0
        n = len(raw_pts)
        while i < n - 1:
            best_j = i + 1
            for j in range(min(n - 1, i + 15), i + 1, -1):
                p0, p1 = raw_pts[i], raw_pts[j]
                seg_d = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
                if seg_d > 38.0:
                    continue
                max_dev = 0.0
                if seg_d > 1e-3:
                    ux = (p1[0] - p0[0]) / seg_d
                    uy = (p1[1] - p0[1]) / seg_d
                    for k in range(i + 1, j):
                        pk = raw_pts[k]
                        dev = abs((pk[0] - p0[0]) * (-uy) + (pk[1] - p0[1]) * ux)
                        if dev > max_dev:
                            max_dev = dev
                is_collinear = max_dev <= 0.65
                orig_near_obs = any(
                    self.has_obstacle_near(raw_pts[k][0], raw_pts[k][1], clearance_px=2.4)
                    for k in range(i, j + 1)
                )
                if seg_d > 24.0 and orig_near_obs:
                    continue
                clear = True
                steps = max(2, int(math.ceil(seg_d / 1.8)))
                prev_mz = p0[2]
                for s in range(1, steps):
                    t = s / steps
                    mx = p0[0] + (p1[0] - p0[0]) * t
                    my = p0[1] + (p1[1] - p0[1]) * t
                    if not self.is_walkable(mx, my, max_slope=42.0):
                        clear = False
                        break
                    if not is_collinear and not orig_near_obs and self.has_obstacle_near(mx, my, clearance_px=2.4):
                        clear = False
                        break
                    mz = self.elevation(mx, my, default=prev_mz)
                    if not math.isnan(mz) and not math.isnan(prev_mz) and abs(mz - prev_mz) > 2.4:
                        clear = False
                        break
                    prev_mz = mz
                if clear:
                    best_j = j
                    break
            simplified.append(raw_pts[best_j])
            i = best_j

        out: list[tuple[float, float, float, bool]] = []
        for k in range(1, len(simplified)):
            prev_z = simplified[k - 1][2]
            x, y, z = simplified[k]
            dz = (z - prev_z) if not (math.isnan(z) or math.isnan(prev_z)) else 0.0
            jmp = 0.65 <= dz <= 2.5
            if (
                out
                and k < len(simplified) - 1
                and math.hypot(x - out[-1][0], y - out[-1][1]) < 4.2
                and (jmp or out[-1][3])
            ):
                out[-1] = (round(x, 2), round(y, 2), round(z, 2), bool(jmp or out[-1][3]))
            else:
                out.append((round(x, 2), round(y, 2), round(z, 2), jmp))
        return out
