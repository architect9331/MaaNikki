"""Capture-excluded Win32 route overlay with minimap trajectory and 3D AR ground guidance."""
from __future__ import annotations

import base64
from collections import OrderedDict
import ctypes
from ctypes import wintypes as w
import json
import math
import os
from pathlib import Path
import threading
import time

import cv2
import numpy as np

from message_log import write_message
from overlay_style import (
    FONT_FAMILY,
    PROC,
    BitmapInfo,
    Blend,
    Paint,
    Win32WakeEvent,
    WindowClass,
    _blend_rect,
    _gdi_text_extent,
    bgr_to_colorref,
    bind,
    checked,
    hud_scale,
    mix_bgr,
    render_top_center_banner,
    resolve_overlay_theme,
    sync_overlay_zorder,
)
from vision import read_image
from client_config import config_dir


NAV_ROOT = Path(__file__).resolve().parents[2] / "resource/navigation"

ACTION_LABELS = {
    "": "途经",
    "teleport": "传送",
    "wait": "等待",
    "collect": "采集",
    "insect": "捕虫",
    "fishing": "钓鱼",
    "fishing_star": "钓星",
    "bottle": "漂流瓶",
    "macro": "连招",
    "key": "按键",
    "photo": "拍照",
    "place": "摆放",
    "music": "音乐",
    "chat": "聊天",
    "delivery": "投递",
    "animal": "动物",
}

ACTION_BGR = {
    "": (245, 245, 245),
    "teleport": (240, 108, 124),
    "wait": (44, 138, 194),
    "collect": (106, 157, 63),
    "insect": (58, 162, 122),
    "fishing": (196, 143, 47),
    "fishing_star": (196, 143, 47),
    "bottle": (168, 168, 74),
    "macro": (122, 86, 208),
    "key": (115, 127, 138),
}


class _TerrainSampler:
    """Multi-layer 3D world surface reader combining terrain heightmaps, 3D solid structures, and spire anchors."""

    _cache: dict[str, "_TerrainSampler"] = {}
    _pillars_by_map: dict[str, list[tuple[float, float, float]]] | None = None
    _lock = threading.Lock()
    _MESH_CACHE_MAX = 512
    _INST_CACHE_MAX = 1536

    def __init__(self, map_id: str):
        self.map_id = map_id
        self.px_scale = 0.5
        self.z_offset = -300.0
        self.z_scale = 64.0
        # Store quantized uint16 height (0 = invalid) instead of float32 + bool valid_grid (halves grid RAM).
        self.hu16_grid: np.ndarray | None = None
        self.obs_grid: np.ndarray | None = None
        self.h = 0
        self.w = 0
        self._raw_meshes: list = []
        self._mesh_cache: OrderedDict[int, tuple[np.ndarray, np.ndarray] | None] = OrderedDict()
        self._instances: list = []
        self._buckets: dict[tuple[int, int], list[int]] = {}
        self._inst_cache: OrderedDict[int, tuple | None] = OrderedDict()
        self._layer_cache: dict[tuple[int, int], tuple[float, ...]] = {}
        self._query_lock = threading.Lock()
        self.pillars: list[tuple[float, float, float]] = self._load_pillars(map_id)
        try:
            manifest_path = NAV_ROOT / "terrain/manifest.json"
            if manifest_path.is_file():
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                info = manifest.get(map_id)
                if info and info.get("image"):
                    self.px_scale = float(info.get("px_scale", 0.5))
                    self.z_offset = float(info.get("z_offset", -500.0))
                    self.z_scale = float(info.get("z_scale", 10.0))
                    img = read_image(NAV_ROOT / info["image"], cv2.IMREAD_COLOR)
                    if img is not None and img.ndim == 3:
                        self.h, self.w = img.shape[:2]
                        b = img[:, :, 0]
                        g = img[:, :, 1].astype(np.uint16)
                        r = img[:, :, 2].astype(np.uint16)
                        hu16 = (r << 8) | g
                        valid = ((b & 1) != 0) & (hu16 > 0)
                        self.obs_grid = ((b >> 1) & 1) != 0
                        self.hu16_grid = np.where(valid, hu16, np.uint16(0))
                        del img, b, g, r, hu16, valid
                if info and info.get("structures"):
                    struct_path = NAV_ROOT / info["structures"]
                    if struct_path.is_file():
                        sdata = json.loads(struct_path.read_text(encoding="utf-8"))
                        self._raw_meshes = sdata.get("meshes") or []
                        self._instances = sdata.get("instances") or []
                        buckets: dict[tuple[int, int], list[int]] = {}
                        for idx, row in enumerate(self._instances):
                            bx0 = int(math.floor(float(row[0]))) >> 5
                            bx1 = int(math.floor(float(row[2]))) >> 5
                            by0 = int(math.floor(float(row[1]))) >> 5
                            by1 = int(math.floor(float(row[3]))) >> 5
                            for bx in range(bx0, bx1 + 1):
                                for by in range(by0, by1 + 1):
                                    buckets.setdefault((bx, by), []).append(idx)
                        self._buckets = buckets
        except Exception:
            self.hu16_grid = None
            self.obs_grid = None

    @classmethod
    def _load_pillars(cls, map_id: str) -> list[tuple[float, float, float]]:
        if cls._pillars_by_map is None:
            loaded: dict[str, list[tuple[float, float, float]]] = {}
            try:
                cat_path = NAV_ROOT / "materials_catalog_v1.json"
                if cat_path.is_file():
                    cat = json.loads(cat_path.read_text(encoding="utf-8"))
                    for mid, pts in (cat.get("pillars") or {}).items():
                        loaded[mid] = [(float(p[0]), float(p[1]), float(p[2])) for p in pts if len(p) >= 3]
            except Exception:
                loaded = {}
            cls._pillars_by_map = loaded
        return cls._pillars_by_map.get(map_id, [])

    @classmethod
    def get(cls, map_id: str) -> "_TerrainSampler":
        with cls._lock:
            sampler = cls._cache.get(map_id)
            if sampler is None:
                # Keep only the active map in RAM; evict previous maps immediately on map switch.
                cls._cache.clear()
                sampler = cls(map_id)
                cls._cache[map_id] = sampler
            return sampler

    @classmethod
    def clear_cache(cls) -> None:
        with cls._lock:
            cls._cache.clear()

    def _decode_z(self, iy: int, ix: int) -> float:
        raw = int(self.hu16_grid[iy, ix])
        if raw == 0:
            return math.nan
        return raw / self.z_scale + self.z_offset

    def sample_z(self, wx: float, wy: float, fallback: float = 0.0) -> float:
        if self.hu16_grid is None:
            return fallback
        gx = wx * self.px_scale
        gy = wy * self.px_scale
        x0 = int(math.floor(gx))
        y0 = int(math.floor(gy))
        if x0 < 0 or x0 >= self.w - 1 or y0 < 0 or y0 >= self.h - 1:
            ix = min(self.w - 1, max(0, int(round(gx))))
            iy = min(self.h - 1, max(0, int(round(gy))))
            v = self._decode_z(iy, ix)
            return fallback if math.isnan(v) else v
        fx = gx - x0
        fy = gy - y0
        z00 = self._decode_z(y0, x0)
        z10 = self._decode_z(y0, x0 + 1)
        z01 = self._decode_z(y0 + 1, x0)
        z11 = self._decode_z(y0 + 1, x0 + 1)
        if not (math.isnan(z00) or math.isnan(z10) or math.isnan(z01) or math.isnan(z11)):
            return (
                z00 * (1.0 - fx) * (1.0 - fy)
                + z10 * fx * (1.0 - fy)
                + z01 * (1.0 - fx) * fy
                + z11 * fx * fy
            )
        vals = [v for v in (z00, z10, z01, z11) if not math.isnan(v)]
        return sum(vals) / len(vals) if vals else fallback

    def is_base_obstacle(self, wx: float, wy: float) -> bool:
        if self.obs_grid is None:
            return False
        ix = min(self.w - 1, max(0, int(round(wx * self.px_scale))))
        iy = min(self.h - 1, max(0, int(round(wy * self.px_scale))))
        return bool(self.obs_grid[iy, ix])

    def nearest_pillar_z(self, wx: float, wy: float, max_dist_m: float = 14.0) -> float | None:
        best_d = max_dist_m
        best_z: float | None = None
        for px, py, pz in self.pillars:
            d_m = math.hypot(wx - px, wy - py) * 0.90
            if d_m <= best_d:
                best_d = d_m
                best_z = pz
        return best_z

    def _get_mesh(self, mesh_idx: int) -> tuple[np.ndarray, np.ndarray] | None:
        if mesh_idx in self._mesh_cache:
            self._mesh_cache.move_to_end(mesh_idx)
            return self._mesh_cache[mesh_idx]
        if mesh_idx < 0 or mesh_idx >= len(self._raw_meshes):
            return None
        try:
            m = self._raw_meshes[mesh_idx]
            bx0, by0, bz0, bx1, by1, bz1 = (float(m[k]) for k in range(6))
            dx, dy, dz = max(1.0, bx1 - bx0), max(1.0, by1 - by0), max(1.0, bz1 - bz0)
            vb = np.frombuffer(base64.b64decode(m[6]), dtype=np.uint8).reshape(-1, 3).astype(np.float32)
            tb = base64.b64decode(m[7]) if len(m) > 7 and m[7] else b""
            if len(vb) < 3 or len(tb) < 3:
                res = None
            else:
                tris = np.frombuffer(tb, dtype=np.uint8).reshape(-1, 3)
                if int(tris.max()) >= len(vb):
                    res = None
                else:
                    verts = np.column_stack((
                        bx0 + vb[:, 0] * (dx / 255.0),
                        by0 + vb[:, 1] * (dy / 255.0),
                        bz0 + vb[:, 2] * (dz / 255.0),
                    ))
                    res = (verts, tris)
        except Exception:
            res = None
        self._mesh_cache[mesh_idx] = res
        while len(self._mesh_cache) > self._MESH_CACHE_MAX:
            self._mesh_cache.popitem(last=False)
        return res

    def _get_inst_tris(self, idx: int) -> tuple | None:
        if idx in self._inst_cache:
            self._inst_cache.move_to_end(idx)
            return self._inst_cache[idx]
        row = self._instances[idx]
        mesh_idx = int(row[8]) if len(row) > 8 else max(0, min(5, int(row[6]) - 1))
        mesh = self._get_mesh(mesh_idx)
        if mesh is None:
            self._inst_cache[idx] = None
            while len(self._inst_cache) > self._INST_CACHE_MAX:
                self._inst_cache.popitem(last=False)
            return None
        verts, tris = mesh
        tx = float(row[9]) if len(row) > 9 else (float(row[0]) + float(row[2])) * 0.5
        ty = float(row[10]) if len(row) > 10 else (float(row[1]) + float(row[3])) * 0.5
        tz = float(row[11]) if len(row) > 11 else (float(row[4]) + float(row[5])) * 0.5
        yr = math.radians(float(row[7]) if len(row) > 7 else 0.0)
        pr = math.radians(float(row[12]) if len(row) > 12 else 0.0)
        rr = math.radians(float(row[13]) if len(row) > 13 else 0.0)
        sx = float(row[14]) if len(row) > 14 else 1.0
        sy = float(row[15]) if len(row) > 15 else 1.0
        sz = float(row[16]) if len(row) > 16 else 1.0
        flip = -1.0 if (sx * sy * sz < 0.0) else 1.0
        cp, sp = math.cos(pr), math.sin(pr)
        cy, syr = math.cos(yr), math.sin(yr)
        cr, sr = math.cos(rr), math.sin(rr)
        rot = np.array([
            [cp * cy, cp * syr, sp],
            [sr * sp * cy - cr * syr, sr * sp * syr + cr * cy, -sr * cp],
            [-cr * sp * cy - sr * syr, -cr * sp * syr + sr * cy, cr * cp],
        ], dtype=np.float32)
        wv = (verts * np.array([sx, sy, sz], dtype=np.float32)) @ rot
        vx = tx + wv[:, 0] / 90.0
        vy = ty + wv[:, 1] / 90.0
        vz = tz + wv[:, 2] / 100.0
        i0, i1, i2 = tris[:, 0], tris[:, 1], tris[:, 2]
        x0, y0, z0 = vx[i0], vy[i0], vz[i0]
        x1, y1, z1 = vx[i1], vy[i1], vz[i1]
        x2, y2, z2 = vx[i2], vy[i2], vz[i2]
        e1 = np.column_stack(((x1 - x0) * 0.90, (y1 - y0) * 0.90, z1 - z0))
        e2 = np.column_stack(((x2 - x0) * 0.90, (y2 - y0) * 0.90, z2 - z0))
        n = -np.cross(e1, e2) * flip
        nzu = n[:, 2] / np.maximum(1e-6, np.linalg.norm(n, axis=1))
        denom = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
        keep = (np.abs(denom) > 1e-6) & ((nzu >= 0.36) | (nzu <= -0.30))
        if not np.any(keep):
            self._inst_cache[idx] = None
            while len(self._inst_cache) > self._INST_CACHE_MAX:
                self._inst_cache.popitem(last=False)
            return None
        x0, y0, z0 = x0[keep], y0[keep], z0[keep]
        x1, y1, z1 = x1[keep], y1[keep], z1[keep]
        x2, y2, z2 = x2[keep], y2[keep], z2[keep]
        denom = denom[keep]
        nzu = nzu[keep]
        inv_d = 1.0 / denom
        abs_d = np.abs(denom)
        e0_pad = -0.07 * np.hypot(x2 - x1, y2 - y1) / abs_d
        e1_pad = -0.07 * np.hypot(x0 - x2, y0 - y2) / abs_d
        e2_pad = -0.07 * np.hypot(x1 - x0, y1 - y0) / abs_d
        tx0 = np.minimum(np.minimum(x0, x1), x2) - 0.08
        tx1 = np.maximum(np.maximum(x0, x1), x2) + 0.08
        ty0 = np.minimum(np.minimum(y0, y1), y2) - 0.08
        ty1 = np.maximum(np.maximum(y0, y1), y2) + 0.08
        ux = (y1 - y2) * inv_d
        uy = (x2 - x1) * inv_d
        uc = -ux * x2 - uy * y2
        vx_c = (y2 - y0) * inv_d
        vy_c = (x0 - x2) * inv_d
        vc = -vx_c * x2 - vy_c * y2
        res = (tx0, tx1, ty0, ty1, ux, uy, uc, vx_c, vy_c, vc, z0, z1, z2, e0_pad, e1_pad, e2_pad, nzu)
        self._inst_cache[idx] = res
        while len(self._inst_cache) > self._INST_CACHE_MAX:
            self._inst_cache.popitem(last=False)
        return res

    def query_layers(self, wx: float, wy: float, fallback: float = 0.0) -> list[float]:
        qkey = (int(round(wx * 20.0)), int(round(wy * 20.0)))
        cached = self._layer_cache.get(qkey)
        if cached is not None:
            return list(cached)
        qwx = qkey[0] * 0.05
        qwy = qkey[1] * 0.05
        gz = self.sample_z(qwx, qwy, math.nan)
        struct_tops: list[float] = []
        buried_spans: list[tuple[float, float]] = []
        cand_indices = self._buckets.get((int(math.floor(qwx)) >> 5, int(math.floor(qwy)) >> 5))
        if cand_indices:
            with self._query_lock:
                for idx in cand_indices:
                    row = self._instances[idx]
                    if not (float(row[0]) - 0.12 <= qwx <= float(row[2]) + 0.12 and float(row[1]) - 0.12 <= qwy <= float(row[3]) + 0.12):
                        continue
                    td = self._get_inst_tris(idx)
                    if td is None:
                        continue
                    tx0, tx1, ty0, ty1, ux, uy, uc, vx_c, vy_c, vc, z0, z1, z2, e0_pad, e1_pad, e2_pad, nzu = td
                    m_bb = (qwx >= tx0) & (qwx <= tx1) & (qwy >= ty0) & (qwy <= ty1)
                    if not np.any(m_bb):
                        continue
                    u = ux[m_bb] * qwx + uy[m_bb] * qwy + uc[m_bb]
                    v = vx_c[m_bb] * qwx + vy_c[m_bb] * qwy + vc[m_bb]
                    w = 1.0 - u - v
                    z0_m, z1_m, z2_m = z0[m_bb], z1[m_bb], z2[m_bb]
                    nzu_m = nzu[m_bb]
                    hit_pad = (u >= e0_pad[m_bb]) & (v >= e1_pad[m_bb]) & (w >= e2_pad[m_bb])
                    up_m = hit_pad & (nzu_m >= 0.38)
                    if np.any(up_m):
                        zh_u = np.sort(u[up_m] * z0_m[up_m] + v[up_m] * z1_m[up_m] + w[up_m] * z2_m[up_m])
                        grp_max = float(zh_u[0])
                        for zv in zh_u[1:]:
                            zf = float(zv)
                            if zf - grp_max <= 0.65:
                                grp_max = zf
                            else:
                                struct_tops.append(grp_max)
                                grp_max = zf
                        struct_tops.append(grp_max)
                    hit_s = (u >= -1e-4) & (v >= -1e-4) & (w >= -1e-4)
                    up_s = hit_s & (nzu_m >= 0.38)
                    dn_s = hit_s & (nzu_m <= -0.30)
                    if np.any(up_s) and np.any(dn_s):
                        z_up_s = float(np.max(u[up_s] * z0_m[up_s] + v[up_s] * z1_m[up_s] + w[up_s] * z2_m[up_s]))
                        z_dn_s = float(np.min(u[dn_s] * z0_m[dn_s] + v[dn_s] * z1_m[dn_s] + w[dn_s] * z2_m[dn_s]))
                        if 0.05 < z_up_s - z_dn_s <= 24.0:
                            buried_spans.append((z_dn_s - 0.80, z_up_s - 0.18))

        raw: list[tuple[float, bool]] = [(z, True) for z in struct_tops]
        if not math.isnan(gz):
            raw.append((gz, False))
        if not raw:
            return [fallback]
        raw.sort(key=lambda it: (it[0], it[1]))
        filtered: list[tuple[float, bool]] = []
        for zc, is_st in raw:
            if any(lo <= zc < hi for lo, hi in buried_spans):
                continue
            filtered.append((zc, is_st))
        if not filtered:
            filtered = [raw[-1]]
        merged: list[tuple[float, bool]] = [filtered[0]]
        for zc, is_st in filtered[1:]:
            pz, pst = merged[-1]
            if zc - pz <= 0.26:
                if is_st or not pst:
                    merged[-1] = (zc, is_st)
            else:
                merged.append((zc, is_st))
        out_tuple = tuple(z for z, _ in merged)
        if len(self._layer_cache) > 24576:
            self._layer_cache.clear()
        self._layer_cache[qkey] = out_tuple
        return list(out_tuple)

    @staticmethod
    def _step_cost(z0: float, z1: float, ds_m: float, is_jump: bool, obs1: bool, multi1: bool) -> float:
        dz = z1 - z0
        pen = 1.6 if (obs1 and multi1) else 0.0
        if is_jump:
            max_r = 0.75 + ds_m * 0.95
            min_r = -1.20 - ds_m * 1.15
            if min_r <= dz <= max_r:
                return pen + abs(dz) * 0.38
            if max_r < dz <= 4.8:
                return pen + 0.35 + abs(dz) * 0.42
            if -18.0 <= dz < min_r:
                return pen + 0.55 + abs(dz) * 0.45
            return pen + 28.0 + abs(dz) * 9.0
        max_w = 0.72 + ds_m * 0.95
        min_w = -0.85 - ds_m * 1.05
        if min_w <= dz <= max_w:
            return pen + abs(dz) * 0.45
        if dz < min_w:
            return pen + 1.20 + abs(dz) * 0.85
        return pen + 16.0 + dz * 6.5

    def resolve_char_surface_z(
        self,
        wx: float,
        wy: float,
        prev_z: float | None,
        upcoming_pts: list[tuple[float, float, bool]],
    ) -> float:
        layers = self.query_layers(wx, wy, prev_z if prev_z is not None else 0.0)
        if prev_z is None:
            pz = self.nearest_pillar_z(wx, wy, 14.0)
            if pz is not None:
                best = min(layers, key=lambda z: abs(z - pz))
                if abs(best - pz) <= 4.5:
                    return best
            if len(layers) > 1 and upcoming_pts:
                chain = [(wx, wy, False)] + upcoming_pts[:4]
                node_layers = [layers] + [self.query_layers(px, py, layers[0]) for px, py, _ in upcoming_pts[:4]]
                obs0 = self.is_base_obstacle(wx, wy)
                best_start = 0
                best_total = math.inf
                for s_idx in range(len(layers)):
                    dp = [math.inf] * len(layers)
                    dp[s_idx] = 1.5 if (obs0 and s_idx == 0) else 0.02 * s_idx
                    for step_i in range(1, len(chain)):
                        x0, y0, _ = chain[step_i - 1]
                        x1, y1, jmp = chain[step_i]
                        ds_m = math.hypot(x1 - x0, y1 - y0) * 0.90
                        cur_ls = node_layers[step_i]
                        obs1 = self.is_base_obstacle(x1, y1)
                        dp = [
                            min(
                                dp[k] + self._step_cost(node_layers[step_i - 1][k], z1, ds_m, jmp, obs1 and j == 0, len(cur_ls) > 1)
                                for k in range(len(dp))
                            )
                            for j, z1 in enumerate(cur_ls)
                        ]
                    tot = min(dp)
                    if tot < best_total:
                        best_total = tot
                        best_start = s_idx
                return layers[best_start]
            return layers[1] if (len(layers) > 1 and self.is_base_obstacle(wx, wy)) else layers[0]

        # Capsule-perimeter support check (0.25m foot radius) to prevent minimap jitter on ledge edges
        if all(abs(z - prev_z) > 0.60 for z in layers):
            z_low = min(layers)
            for ox, oy in ((0.28, 0.0), (-0.28, 0.0), (0.0, 0.28), (0.0, -0.28)):
                for zp in self.query_layers(wx + ox, wy + oy, prev_z):
                    if abs(zp - prev_z) <= 0.48 and zp > z_low + 0.60:
                        layers = sorted(layers + [zp])
                        break
                else:
                    continue
                break

        obs_here = self.is_base_obstacle(wx, wy)
        best_z = layers[0]
        best_c = math.inf
        for idx_l, zc in enumerate(layers):
            dz = zc - prev_z
            if abs(dz) <= 0.85:
                c = abs(dz) * 0.4
            elif 0.85 < dz <= 4.8:
                c = 1.2 + dz * 0.85
            elif dz < -0.85:
                c = 1.0 + abs(dz) * 0.65
            else:
                c = 30.0 + abs(dz) * 8.0
            if obs_here and idx_l == 0 and len(layers) > 1:
                c += 1.5
            if c < best_c:
                best_c = c
                best_z = zc
        return best_z

    def sample_footing_slope(self, wx: float, wy: float, surface_z: float) -> tuple[float, float]:
        """Return continuous footing gradient (dz/dx_m, dz/dy_m), rejecting cliff/wall steps."""
        step_px = 1.2  # ~1.08m around character capsule

        def _same_layer(nx: float, ny: float) -> float | None:
            ls = self.query_layers(nx, ny, surface_z)
            near = min(ls, key=lambda z: abs(z - surface_z))
            return near if abs(near - surface_z) <= 0.68 else None

        zx1, zx0 = _same_layer(wx + step_px, wy), _same_layer(wx - step_px, wy)
        zy1, zy0 = _same_layer(wx, wy + step_px), _same_layer(wx, wy - step_px)
        half_m = step_px * 0.90
        if zx1 is not None and zx0 is not None:
            dz_dx = (zx1 - zx0) / (2.0 * half_m)
        elif zx1 is not None:
            dz_dx = (zx1 - surface_z) / half_m
        elif zx0 is not None:
            dz_dx = (surface_z - zx0) / half_m
        else:
            dz_dx = 0.0

        if zy1 is not None and zy0 is not None:
            dz_dy = (zy1 - zy0) / (2.0 * half_m)
        elif zy1 is not None:
            dz_dy = (zy1 - surface_z) / half_m
        elif zy0 is not None:
            dz_dy = (surface_z - zy0) / half_m
        else:
            dz_dy = 0.0
        return max(-0.40, min(0.40, dz_dx)), max(-0.40, min(0.40, dz_dy))

    def solve_path_elevations(
        self,
        dense_pts: list[tuple[float, float, bool, str]],
        start_z: float,
        tail_wps: list[tuple[float, float, bool]],
    ) -> tuple[list[float], list[float]]:
        if not dense_pts:
            return [], []
        nodes: list[tuple[float, float, bool]] = [(p[0], p[1], p[2]) for p in dense_pts] + list(tail_wps)
        node_layers: list[list[float]] = [[start_z]]
        node_obs: list[bool] = [False]
        for wx, wy, _ in nodes[1:]:
            node_layers.append(self.query_layers(wx, wy, start_z))
            node_obs.append(self.is_base_obstacle(wx, wy))

        n_nodes = len(nodes)
        back_ptrs: list[list[int]] = [[0]]
        dp = [0.0]
        for i in range(1, n_nodes):
            x0, y0, _ = nodes[i - 1]
            x1, y1, is_jmp = nodes[i]
            ds_m = math.hypot(x1 - x0, y1 - y0) * 0.90
            prev_ls = node_layers[i - 1]
            cur_ls = node_layers[i]
            obs1 = node_obs[i]
            multi1 = len(cur_ls) > 1
            cur_dp: list[float] = []
            cur_bp: list[int] = []
            for j, z1 in enumerate(cur_ls):
                best_k = 0
                best_v = math.inf
                o_flag = obs1 and j == 0
                for k, z0 in enumerate(prev_ls):
                    v = dp[k] + self._step_cost(z0, z1, ds_m, is_jmp, o_flag, multi1)
                    if v < best_v:
                        best_v = v
                        best_k = k
                cur_dp.append(best_v)
                cur_bp.append(best_k)
            dp = cur_dp
            back_ptrs.append(cur_bp)

        idx_best = int(min(range(len(dp)), key=dp.__getitem__))
        solved = [0.0] * n_nodes
        for i in range(n_nodes - 1, -1, -1):
            solved[i] = node_layers[i][idx_best]
            idx_best = back_ptrs[i][idx_best]

        m = len(dense_pts)
        zs = solved[:m]
        tail_zs = solved[m:]

        # Bridge narrow (<3.2m) V-shaped crevasses/tile seams where surface drops >0.65m and immediately recovers
        if m >= 3:
            cum = [0.0] * m
            for i in range(1, m):
                cum[i] = cum[i - 1] + math.hypot(dense_pts[i][0] - dense_pts[i - 1][0], dense_pts[i][1] - dense_pts[i - 1][1]) * 0.90
            i = 0
            while i < m - 2:
                bridged = False
                for j in range(min(m - 1, i + 8), i + 1, -1):
                    span_m = cum[j] - cum[i]
                    if span_m <= 0.05 or span_m > 3.2 or abs(zs[j] - zs[i]) > 0.85:
                        continue
                    min_drop = min(zs[k] - (zs[i] + (zs[j] - zs[i]) * ((cum[k] - cum[i]) / span_m)) for k in range(i + 1, j))
                    if min_drop < -0.65:
                        for k in range(i + 1, j):
                            u_t = (cum[k] - cum[i]) / span_m
                            zs[k] = max(zs[k], zs[i] + (zs[j] - zs[i]) * u_t)
                        i = j
                        bridged = True
                        break
                if not bridged:
                    i += 1

            # Suppress narrow (<2.2m) grazed-column/roof spikes that immediately return to the same base elevation
            i = 0
            while i < m - 2:
                bridged = False
                for j in range(min(m - 1, i + 7), i + 1, -1):
                    span_m = cum[j] - cum[i]
                    if span_m <= 0.05 or span_m > 2.2 or abs(zs[j] - zs[i]) > 0.75:
                        continue
                    max_rise = max(zs[k] - (zs[i] + (zs[j] - zs[i]) * ((cum[k] - cum[i]) / span_m)) for k in range(i + 1, j))
                    has_jump = any(dense_pts[k][2] for k in range(i + 1, j + 1))
                    if max_rise > 3.2 or (max_rise > 0.75 and not has_jump):
                        for k in range(i + 1, j):
                            u_t = (cum[k] - cum[i]) / span_m
                            zs[k] = min(zs[k], zs[i] + (zs[j] - zs[i]) * u_t)
                        i = j
                        bridged = True
                        break
                if not bridged:
                    i += 1

            # Edge-preserving micro-smoothing: smooth flat/sloped ground while keeping wall/ledge steps >0.45m razor-sharp
            for _ in range(2):
                nxt = list(zs)
                for k in range(1, m - 1):
                    if abs(zs[k] - zs[k - 1]) <= 0.45 and abs(zs[k + 1] - zs[k]) <= 0.45:
                        nxt[k] = 0.25 * zs[k - 1] + 0.50 * zs[k] + 0.25 * zs[k + 1]
                zs = nxt

        return zs, tail_zs


# Unpacked 3C jump + float vertical profile (DA_PlayerJumpStageConfig_Nikki_DoubleJump_V3 +
# Curve_JumpGravityCurve_Nikki_Jump_V3: JumpZVelocity=10.0m/s, 0.30s hold + 0.10s gap ->
# 2.148m apex at t=0.395s, then Float stage FloatGravity=0.1 capped at MaxZVelocity=-1.0m/s).
_JUMP_V3_ASCENT_M = (0.000, 0.453, 0.816, 1.129, 1.419, 1.694, 1.938, 2.101, 2.148)
_JUMP_V3_APEX_S = 0.40
_JUMP_V3_APEX_M = 2.148
_FLOAT_MAX_AIRTIME_S = 3.05


def _nikki_jump_float_height_m(dt: float) -> float:
    """Evaluate Nikki's unpacked Jump_V3 ascent + Floating descent offset above takeoff (meters)."""
    if dt <= 0.0 or dt >= _FLOAT_MAX_AIRTIME_S:
        return 0.0
    if dt <= _JUMP_V3_APEX_S:
        pos = (dt / _JUMP_V3_APEX_S) * (len(_JUMP_V3_ASCENT_M) - 1)
        idx = min(len(_JUMP_V3_ASCENT_M) - 2, int(pos))
        frac = pos - idx
        return _JUMP_V3_ASCENT_M[idx] + (_JUMP_V3_ASCENT_M[idx + 1] - _JUMP_V3_ASCENT_M[idx]) * frac
    s = dt - _JUMP_V3_APEX_S
    if s <= 0.95:
        return max(0.0, _JUMP_V3_APEX_M - 0.07 * s - 0.49 * s * s)
    return max(0.0, 1.639 - 1.00 * (s - 0.95))


def _premul(bgr: tuple[int, int, int], alpha: float) -> tuple[int, int, int, int]:
    a = max(0.0, min(1.0, float(alpha)))
    return (
        int(round(bgr[0] * a)),
        int(round(bgr[1] * a)),
        int(round(bgr[2] * a)),
        int(round(255.0 * a)),
    )


class MinimapHudSurface:
    """Full-client BGRA surface rendering both the 3D AR ground route and top-left minimap."""

    MM_REF_W = 420
    MM_REF_H = 230

    def __init__(self, client_w: int, client_h: int):
        self.client_w = max(1, client_w)
        self.client_h = max(1, client_h)
        self.sx = self.client_w / 1280.0
        self.sy = self.client_h / 720.0
        self.s = min(self.sx, self.sy)
        self.width = self.client_w
        self.height = self.client_h
        self.mm_w = max(64, min(self.client_w, round(self.MM_REF_W * self.sx)))
        self.mm_h = max(64, min(self.client_h, round(self.MM_REF_H * self.sy)))
        self.dirty_boxes: list[tuple[int, int, int, int]] = []
        self._smooth_pose: tuple[float, float, float] | None = None
        self._last_map_id: str = ""
        self._char_xy: tuple[float, float] | None = None
        self._char_surface_z: float | None = None
        self._smooth_pitch_deg: float | None = None
        self._last_jump_start: float = 0.0
        self._jump_takeoff_z: float = 0.0
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        self.dc = self.bitmap = self.old_bitmap = None
        self.pixels = None
        self.select = bind(self.gdi, "SelectObject", w.HANDLE, w.HDC, w.HANDLE)
        self.delete = bind(self.gdi, "DeleteObject", w.BOOL, w.HANDLE)
        self.delete_dc = bind(self.gdi, "DeleteDC", w.BOOL, w.HDC)
        self._create_font = bind(
            self.gdi, "CreateFontW", w.HFONT, *([ctypes.c_int] * 5), *([w.DWORD] * 8), w.LPCWSTR)
        self._text_out = bind(
            self.gdi, "TextOutW", w.BOOL, w.HDC, ctypes.c_int, ctypes.c_int, w.LPCWSTR, ctypes.c_int)
        self._set_bk_mode = bind(self.gdi, "SetBkMode", ctypes.c_int, w.HDC, ctypes.c_int)
        self._set_text_color = bind(self.gdi, "SetTextColor", w.DWORD, w.HDC, w.DWORD)
        self._gdi_flush = bind(self.gdi, "GdiFlush", w.BOOL)
        self._font_cache: dict[tuple[int, int], int] = {}
        self._circle_clip_key: tuple[float, float, float] | None = None
        self._circle_clip: np.ndarray | None = None
        self._mm_bgr = np.zeros((self.mm_h, self.mm_w, 3), dtype=np.uint8)
        self._mm_alpha = np.zeros((self.mm_h, self.mm_w), dtype=np.uint8)
        try:
            self.dc = checked(bind(self.gdi, "CreateCompatibleDC", w.HDC, w.HDC)(None),
                              "创建小地图路线遮罩绘图缓冲")
            info = BitmapInfo()
            info.size = BitmapInfo.color_table.offset
            info.width, info.height = self.width, -self.height
            info.planes, info.bits = 1, 32
            bits = ctypes.c_void_p()
            make_bitmap = bind(self.gdi, "CreateDIBSection", w.HBITMAP, w.HDC,
                               ctypes.POINTER(BitmapInfo), w.UINT,
                               ctypes.POINTER(ctypes.c_void_p), w.HANDLE, w.DWORD)
            self.bitmap = checked(make_bitmap(self.dc, ctypes.byref(info), 0,
                                             ctypes.byref(bits), None, 0), "创建小地图路线遮罩位图")
            self.old_bitmap = checked(self.select(self.dc, self.bitmap), "选择小地图路线遮罩位图")
            storage = (ctypes.c_uint32 * (self.width * self.height)).from_address(bits.value)
            self.pixels = np.ctypeslib.as_array(storage).reshape(self.height, self.width)
        except Exception:
            self.close()
            raise
        self.update = bind(self.user, "UpdateLayeredWindow", w.BOOL, w.HWND, w.HDC,
                           ctypes.POINTER(w.POINT), ctypes.POINTER(w.SIZE), w.HDC,
                           ctypes.POINTER(w.POINT), w.DWORD, ctypes.POINTER(Blend), w.DWORD)

    def _get_font(self, height_px: int, weight: int):
        key = (int(height_px), int(weight))
        h_font = self._font_cache.get(key)
        if h_font:
            return h_font
        h_font = checked(
            self._create_font(-key[0], 0, 0, 0, key[1], 0, 0, 0, 1, 0, 0, 5, 0, FONT_FAMILY),
            "创建导航遮罩字体",
        )
        self._font_cache[key] = h_font
        return h_font

    def _get_circle_clip(self, cx_ref: float, cy_ref: float, r_ref: float) -> np.ndarray:
        key = (round(float(cx_ref), 3), round(float(cy_ref), 3), round(float(r_ref), 3))
        if self._circle_clip is not None and self._circle_clip_key == key:
            return self._circle_clip
        yy, xx = np.ogrid[:self.mm_h, :self.mm_w]
        dist_circle = np.hypot(xx / self.sx - cx_ref, yy / self.sy - cy_ref)
        self._circle_clip = np.clip(r_ref + 0.5 - dist_circle, 0.0, 1.0).astype(np.float32)
        self._circle_clip_key = key
        return self._circle_clip

    def close(self):
        self.pixels = None
        for h_font in self._font_cache.values():
            if h_font:
                self.delete(h_font)
        self._font_cache.clear()
        self._circle_clip = None
        self._circle_clip_key = None
        if self.old_bitmap:
            self.select(self.dc, self.old_bitmap)
            self.old_bitmap = None
        if self.bitmap:
            self.delete(self.bitmap)
            self.bitmap = None
        if self.dc:
            self.delete_dc(self.dc)
            self.dc = None

    def present(self, hwnd, origin):
        size, source, blend = w.SIZE(self.width, self.height), w.POINT(0, 0), Blend(0, 0, 255, 1)
        checked(self.update(hwnd, None, ctypes.byref(origin), ctypes.byref(size), self.dc,
                            ctypes.byref(source), 0, ctypes.byref(blend), 2), "显示小地图路线图层")

    def _measure_text_pill(self, text: str, *, font_px: int, font_scale: float = 1.0) -> tuple[int, int]:
        _, _, base_s = hud_scale(self.width, self.height)
        s = base_s * font_scale
        f_h = max(10, round(font_px * s))
        h_font = self._get_font(f_h, 700)
        old = checked(self.select(self.dc, h_font), "选择测量字体")
        try:
            tw, th = _gdi_text_extent(self.dc, self.gdi, text)
        finally:
            self.select(self.dc, old)
        pad_x = max(8, round(9 * s))
        pad_y = max(4, round(5 * s))
        return tw + pad_x * 2, max(round(20 * s), th + pad_y * 2)

    def _draw_text_pill(
        self,
        pixels: np.ndarray,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        title_line: str,
        sub_line: str = "",
        *,
        bg_bgr: tuple[int, int, int] = (34, 30, 32),
        border_bgr: tuple[int, int, int] = (140, 128, 138),
        title_color: int = 0xEAF0F6,
        sub_color: int = 0xC0C9D3,
        font_scale: float = 1.0,
    ):
        _, _, base_s = hud_scale(self.width, self.height)
        s = base_s * font_scale
        x0 = max(2, min(self.width - 20, x0))
        y0 = max(2, min(self.height - 20, y0))
        x1 = max(x0 + 16, min(self.width - 2, x1))
        y1 = max(y0 + 14, min(self.height - 2, y1))
        _blend_rect(
            pixels, x0, y0, x1, y1, bg_bgr,
            radius=max(5, round(7 * s)), opacity=0.88,
            border_bgr=border_bgr, border_px=max(1.0, 1.3 * s),
        )
        dc, gdi = self.dc, self.gdi
        old_font = None
        try:
            sub_px = pixels[y0:y1, x0:x1]
            alpha_before = sub_px[..., 3].copy()
            rgb_slice = self.pixels[y0:y1, x0:x1]
            rgb_before = (rgb_slice & 0x00FFFFFF).copy()
            f_bold = self._get_font(max(10, round(12 * s)), 700)
            f_sub = self._get_font(max(9, round(11 * s)), 400) if sub_line else None
            self._set_bk_mode(dc, 1)
            tx = x0 + max(7, round(9 * s))
            if title_line:
                old_font = checked(self.select(dc, f_bold), "选择遮罩字体")
                _, th = _gdi_text_extent(dc, gdi, title_line)
                self._set_text_color(dc, title_color)
                ty_title = y0 + max(1, (y1 - y0 - th) // 2) if not sub_line else y0 + round(4 * s)
                checked(self._text_out(dc, tx, ty_title, title_line, len(title_line)), "绘制遮罩标题")
            if sub_line and f_sub:
                handle = self.select(dc, f_sub)
                if old_font is None:
                    old_font = checked(handle, "选择遮罩副字体")
                self._set_text_color(dc, sub_color)
                ty = y0 + round((21 if title_line else 5) * s)
                checked(self._text_out(dc, tx, ty, sub_line, len(sub_line)), "绘制遮罩副标题")
            checked(self._gdi_flush(), "提交遮罩文字")
            changed = (rgb_slice & 0x00FFFFFF) != rgb_before
            sub_px[..., 3] = np.where(changed, 255, alpha_before)
        finally:
            if old_font:
                self.select(dc, old_font)
        self.dirty_boxes.append((x0, y0, x1, y1))

    def _draw_3d_ar_route(
        self,
        pixels: np.ndarray,
        cur_x: float,
        cur_y: float,
        heading_deg: float,
        move_heading_deg: float | None,
        jump_start: float,
        points: tuple,
        current_index: int,
        map_id: str,
        now: float,
        velocity: float = 0.0,
        theme=None,
    ):
        if current_index < 0 or current_index >= len(points):
            return
        theme = theme or resolve_overlay_theme()
        sampler = _TerrainSampler.get(map_id) if map_id else None

        upcoming_wps: list[tuple[int, float, float, bool, str]] = []
        for idx in range(current_index, min(len(points), current_index + 6)):
            pt = points[idx]
            act = pt[4] if len(pt) >= 5 else ""
            if idx > current_index and act == "teleport":
                break
            upcoming_wps.append((idx, float(pt[0]), float(pt[1]), bool(pt[3]) if len(pt) >= 4 else False, act))

        reloc = (
            map_id != self._last_map_id
            or self._char_xy is None
            or math.hypot(cur_x - self._char_xy[0], cur_y - self._char_xy[1]) * 0.90 > 12.0
        )
        if reloc:
            self._last_map_id = map_id
            self._char_surface_z = None
            self._smooth_pitch_deg = None
            self._last_jump_start = 0.0
        self._char_xy = (cur_x, cur_y)

        upcoming_for_char = [(wx_p, wy_p, jmp_p) for _, wx_p, wy_p, jmp_p, _ in upcoming_wps]
        target_surf_z = sampler.resolve_char_surface_z(cur_x, cur_y, self._char_surface_z, upcoming_for_char) if sampler else 0.0
        if self._char_surface_z is None:
            char_surface_z = target_surf_z
        elif abs(target_surf_z - self._char_surface_z) <= 0.55:
            char_surface_z = self._char_surface_z + (target_surf_z - self._char_surface_z) * 0.45
        else:
            char_surface_z = self._char_surface_z + (target_surf_z - self._char_surface_z) * 0.65
        self._char_surface_z = char_surface_z

        char_feet_z = char_surface_z
        if jump_start <= 0.0:
            self._last_jump_start = 0.0
        elif jump_start != self._last_jump_start:
            self._last_jump_start = jump_start
            self._jump_takeoff_z = char_surface_z
        dt_jmp = now - jump_start if jump_start > 0.0 else -1.0
        if 0.0 < dt_jmp < _FLOAT_MAX_AIRTIME_S:
            arc_h = _nikki_jump_float_height_m(dt_jmp)
            if arc_h > 0.0:
                char_feet_z = max(char_surface_z, self._jump_takeoff_z + arc_h)

        dz_dx_m, dz_dy_m = sampler.sample_footing_slope(cur_x, cur_y, char_surface_z) if sampler else (0.0, 0.0)

        rad = math.radians(heading_deg)
        fwd_x, fwd_y = math.sin(rad), -math.cos(rad)
        right_x, right_y = math.cos(rad), math.sin(rad)
        m_rad = math.radians(move_heading_deg if move_heading_deg is not None else heading_deg)
        move_fx, move_fy = math.sin(m_rad), -math.cos(m_rad)

        # Unpacked 3C follow camera (CBPD_CameraConfigBase + CameraSlopeFollowPitchCurve + ArmlengthFixedByPitch_Normal):
        # - BirthRotation.Pitch = -18.0 deg (AirLandPitch = -18.0 deg), flat-ground PitchSync band [-18.0, -15.0] deg
        # - Horizontal FOV = 75.0 deg (MaintainXFOV -> focal = (width * 0.5) / tan(37.5 deg))
        # - BaseArmLength = 4.00m + ArmlengthFixedByPitch_Normal cubic curve (+5.50m at -45 deg, 0m in [-10, +10] deg)
        # - SpringArm pivot height = 0.90m above character feet, centered at (0.50 * width, 0.50 * height)
        fwd_slope = dz_dx_m * fwd_x + dz_dy_m * fwd_y
        fwd_slope_deg = math.degrees(math.atan(fwd_slope))
        raw_pitch_deg = max(8.0, min(28.0, 17.5 - fwd_slope_deg * 0.55))
        if self._smooth_pitch_deg is None:
            pitch_down_deg = raw_pitch_deg
        else:
            pitch_down_deg = self._smooth_pitch_deg + (raw_pitch_deg - self._smooth_pitch_deg) * 0.30
        self._smooth_pitch_deg = pitch_down_deg

        pitch_rad = math.radians(pitch_down_deg)
        cos_p, sin_p = math.cos(pitch_rad), math.sin(pitch_rad)
        if pitch_down_deg > 10.0:
            u_arm = min(1.0, (pitch_down_deg - 10.0) / 35.0)
            arm_len_m = 4.00 + 5.50 * (3.0 * u_arm * u_arm - 2.0 * u_arm * u_arm * u_arm)
        else:
            arm_len_m = 4.00
        cam_back_m = arm_len_m * cos_p
        cam_h_m = 0.90 + arm_len_m * sin_p
        focal = (self.width * 0.50) / math.tan(math.radians(37.5))
        cx_scr, cy_scr = self.width * 0.50, self.height * 0.50

        def project_3d(
            wx: float,
            wy: float,
            wz: float,
            offset_x_m: float = 0.0,
            offset_y_m: float = 0.0,
            offset_z_m: float = 0.0,
        ):
            dx_m = (wx - cur_x) * 0.90 + offset_x_m
            dy_m = (wy - cur_y) * 0.90 + offset_y_m
            dz_m = (wz - char_feet_z) + offset_z_m
            cam_r = dx_m * right_x + dy_m * right_y
            horiz_f = dx_m * fwd_x + dy_m * fwd_y + cam_back_m
            vz = dz_m - cam_h_m
            cz = horiz_f * cos_p - vz * sin_p
            if cz <= 1.35:
                return None
            cam_u = horiz_f * sin_p + vz * cos_p
            scale = focal / cz
            sx_f = cx_scr + cam_r * scale
            sy_f = cy_scr - cam_u * scale
            if abs(sx_f) > self.width * 4 or abs(sy_f) > self.height * 4:
                return None
            return int(round(sx_f)), int(round(sy_f)), cz, scale

        # Build corner-rounded 3D path from character feet through upcoming waypoints (up to 44 meters)
        raw_chain = [(cur_x, cur_y, False, "")]
        skipped_cur = False
        for idx, wx_pt, wy_pt, jmp_pt, act_pt in upcoming_wps:
            if idx == current_index and idx + 1 < len(points):
                d_cur_m = math.hypot(wx_pt - cur_x, wy_pt - cur_y) * 0.90
                cur_rad = float(points[idx][2]) if len(points[idx]) >= 3 else 1.0
                if d_cur_m < 0.35 or (
                    not act_pt
                    and d_cur_m <= max(1.25, cur_rad * 1.35)
                    and (wx_pt - cur_x) * move_fx + (wy_pt - cur_y) * move_fy < -0.15
                ):
                    skipped_cur = True
                    continue
            raw_chain.append((wx_pt, wy_pt, jmp_pt, act_pt))

        dense_2d: list[tuple[float, float, bool, str]] = []
        jump_spans: list[tuple[int, int, float]] = []
        tail_wps: list[tuple[float, float, bool]] = []
        max_dist_m = 44.0
        acc_chain_m = 0.0
        for i in range(len(raw_chain) - 1):
            x0, y0, _, _ = raw_chain[i]
            x1, y1, jmp1, act1 = raw_chain[i + 1]
            seg_len_m = math.hypot(x1 - x0, y1 - y0) * 0.90
            if seg_len_m < 0.12:
                continue
            if acc_chain_m >= max_dist_m:
                tail_wps.append((x1, y1, jmp1))
                continue
            step_m = 0.36 if (jmp1 or acc_chain_m < 16.0) else 0.65
            n_sub = max(2, int(math.ceil(seg_len_m / step_m)))
            include_end = (i == len(raw_chain) - 2) or (acc_chain_m + seg_len_m >= max_dist_m)
            span_start = len(dense_2d)
            for s_i in range(n_sub + (1 if include_end else 0)):
                t = s_i / n_sub
                seg_d = acc_chain_m + seg_len_m * t
                if seg_d > max_dist_m and dense_2d:
                    tail_wps.append((x1, y1, jmp1))
                    break
                dense_2d.append((x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, jmp1, act1))
            span_end = len(dense_2d) - 1 if include_end else min(len(dense_2d), span_start + n_sub)
            if jmp1 and span_end > span_start and seg_len_m >= 0.65:
                jump_spans.append((span_start, span_end, seg_len_m))
            acc_chain_m += seg_len_m

        if len(dense_2d) >= 5:
            for _ in range(2):
                smoothed = [dense_2d[0]]
                for i in range(1, len(dense_2d) - 1):
                    px = 0.25 * dense_2d[i - 1][0] + 0.50 * dense_2d[i][0] + 0.25 * dense_2d[i + 1][0]
                    py = 0.25 * dense_2d[i - 1][1] + 0.50 * dense_2d[i][1] + 0.25 * dense_2d[i + 1][1]
                    smoothed.append((px, py, dense_2d[i][2], dense_2d[i][3]))
                smoothed.append(dense_2d[-1])
                dense_2d = smoothed

        if sampler and dense_2d:
            solved_zs, tail_zs = sampler.solve_path_elevations(dense_2d, char_surface_z, tail_wps)
        else:
            solved_zs = [char_surface_z] * len(dense_2d)
            tail_zs = [char_surface_z] * len(tail_wps)

        # Synthesize expected 3D airborne trajectory over jump segments from unpacked 3C
        # Jump_V3 ascent (2.15m apex in ~2.1m run) + Float glide (-1.0m/s sink over live
        # 3.9..5.9m/s suit float speed, adapting automatically to Bubble vs Paper Crane).
        live_float_mps = max(3.90, min(5.95, float(velocity or 0.0) * 0.90))
        glide_drop_per_m = 1.00 / live_float_mps
        traj_zs = list(solved_zs)
        for s0, s1_raw, seg_len_m in jump_spans:
            s1 = min(len(traj_zs) - 1, s1_raw)
            if s1 <= s0 + 1:
                continue
            z_takeoff = char_feet_z if (s0 == 0 and char_feet_z > char_surface_z + 0.08) else solved_zs[s0]
            z_land = solved_zs[s1]
            obstacle_top = max(solved_zs[s0 : s1 + 1])
            natural_apex = z_takeoff + min(_JUMP_V3_APEX_M, max(1.15, seg_len_m * 0.48))
            z_peak = min(z_takeoff + 3.15, max(natural_apex, z_land + 0.35, obstacle_top + 0.30))
            rise_m = max(0.0, z_peak - z_takeoff)
            d_asc = min(2.15, max(0.75, seg_len_m * 0.40))
            seg_cum = [0.0]
            for k in range(s0 + 1, s1 + 1):
                seg_cum.append(seg_cum[-1] + math.hypot(dense_2d[k][0] - dense_2d[k - 1][0], dense_2d[k][1] - dense_2d[k - 1][1]) * 0.90)
            tot_d = max(0.25, seg_cum[-1])
            d_asc = min(d_asc, tot_d * 0.52)
            for idx_k, k in enumerate(range(s0, s1 + 1)):
                d_k = seg_cum[idx_k]
                if d_k <= 1e-4:
                    z_arc = z_takeoff
                elif idx_k == s1 - s0:
                    z_arc = z_land
                elif d_k <= d_asc:
                    u_asc = d_k / max(0.05, d_asc)
                    unit_h = _nikki_jump_float_height_m(u_asc * _JUMP_V3_APEX_S) / _JUMP_V3_APEX_M
                    z_arc = z_takeoff + rise_m * unit_h
                else:
                    rem_d = max(0.05, tot_d - d_asc)
                    v_gl = min(1.0, (d_k - d_asc) / rem_d)
                    z_glide = max(z_land, z_peak - glide_drop_per_m * (d_k - d_asc))
                    blend = v_gl ** 2.2
                    z_arc = (1.0 - blend) * z_glide + blend * z_land
                traj_zs[k] = max(solved_zs[k], z_arc)

        # Subdivide steep vertical climbs/drops (>= 0.55m) so wall faces clip cleanly and carry upward 3D chevrons
        pts_3d: list[tuple[float, float, float, float, bool, str]] = []
        for i in range(len(dense_2d)):
            wx, wy, sj, sa = dense_2d[i]
            wz = traj_zs[i]
            gz = solved_zs[i]
            pts_3d.append((wx, wy, wz, gz, sj, sa))
            if i + 1 < len(dense_2d):
                wx2, wy2, sj2, sa2 = dense_2d[i + 1]
                wz2 = traj_zs[i + 1]
                gz2 = solved_zs[i + 1]
                dz_step = abs(wz2 - wz)
                if dz_step >= 0.55:
                    n_vert = max(2, min(14, int(math.ceil(dz_step / 0.42))))
                    for v_i in range(1, n_vert):
                        ut = v_i / n_vert
                        pts_3d.append((
                            wx + (wx2 - wx) * ut,
                            wy + (wy2 - wy) * ut,
                            wz + (wz2 - wz) * ut,
                            gz + (gz2 - gz) * ut,
                            sj2,
                            sa2,
                        ))

        samples_3d = []  # (wx, wy, wz, gz, hx, hy, tx_m, ty_m, tz_m, cum_xy_m, cum_3d_m, is_jump, act)
        cum_xy_m = 0.0
        cum_3d_m = 0.0
        last_hx, last_hy = fwd_x, fwd_y
        for i in range(len(pts_3d)):
            wx, wy, wz, gz, seg_jump, seg_act = pts_3d[i]
            if i > 0:
                ds_xy = math.hypot(wx - pts_3d[i - 1][0], wy - pts_3d[i - 1][1]) * 0.90
                ds_z = wz - pts_3d[i - 1][2]
                cum_xy_m += ds_xy
                cum_3d_m += math.hypot(ds_xy, ds_z)
            if i + 1 < len(pts_3d):
                dx_w, dy_w, dz_w = pts_3d[i + 1][0] - wx, pts_3d[i + 1][1] - wy, pts_3d[i + 1][2] - wz
            elif i > 0:
                dx_w, dy_w, dz_w = wx - pts_3d[i - 1][0], wy - pts_3d[i - 1][1], wz - pts_3d[i - 1][2]
            else:
                dx_w, dy_w, dz_w = fwd_x, fwd_y, 0.0
            dx_m_t, dy_m_t = dx_w * 0.90, dy_w * 0.90
            h_len = math.hypot(dx_m_t, dy_m_t)
            if h_len > 1e-4:
                last_hx, last_hy = dx_m_t / h_len, dy_m_t / h_len
            t3_len = max(1e-5, math.hypot(h_len, dz_w))
            tx_m, ty_m, tz_m = dx_m_t / t3_len, dy_m_t / t3_len, dz_w / t3_len
            samples_3d.append((wx, wy, wz, gz, last_hx, last_hy, tx_m, ty_m, tz_m, cum_xy_m, cum_3d_m, seg_jump, seg_act))

        min_bx, min_by = self.width, self.height
        max_bx, max_by = 0, 0

        def mark_dirty(x0: int, y0: int, x1: int, y1: int, pad: int = 8):
            nonlocal min_bx, min_by, max_bx, max_by
            min_bx = min(min_bx, max(0, x0 - pad))
            min_by = min(min_by, max(0, y0 - pad))
            max_bx = max(max_bx, min(self.width, x1 + pad))
            max_by = max(max_by, min(self.height, y1 + pad))

        # 1. Project & draw 3D perspective surface/wall/jump-arc ribbon + subtle ground drop-stems
        half_w_m = 0.42
        proj_ribbon = []
        last_stem_xy = -10.0
        stem_w = max(1, round(1.3 * self.s))
        for wx, wy, wz, gz, hx, hy, tx_m, ty_m, tz_m, d_xy_m, d_3d_m, seg_jump, seg_act in samples_3d:
            # Horizontal cross-ribbon vector keeps ribbon level across slopes and vertical wall climbs
            nx_m, ny_m = -hy * half_w_m, hx * half_w_m
            p_left = project_3d(wx, wy, wz + 0.06, -nx_m, -ny_m)
            p_ctr = project_3d(wx, wy, wz + 0.06, 0.0, 0.0)
            p_right = project_3d(wx, wy, wz + 0.06, nx_m, ny_m)
            if p_left and p_ctr and p_right:
                proj_ribbon.append((p_left, p_ctr, p_right, d_xy_m, d_3d_m, seg_jump, seg_act))
                if seg_jump and (wz - gz) >= 0.28 and (d_xy_m - last_stem_xy) >= 1.25 and d_xy_m <= 36.0:
                    p_gnd = project_3d(wx, wy, gz + 0.06, 0.0, 0.0)
                    if p_gnd and (
                        max(p_ctr[0], p_gnd[0]) >= 0 and min(p_ctr[0], p_gnd[0]) < self.width
                        and max(p_ctr[1], p_gnd[1]) >= 0 and min(p_ctr[1], p_gnd[1]) < self.height
                    ):
                        last_stem_xy = d_xy_m
                        s_fade = max(0.14, min(0.85, 1.0 - d_xy_m / 38.0))
                        cv2.line(pixels, (p_gnd[0], p_gnd[1]), (p_ctr[0], p_ctr[1]),
                                 _premul(theme.warning_bgr, s_fade * 0.34), stem_w, cv2.LINE_AA)
                        if 0 <= p_gnd[0] < self.width and 0 <= p_gnd[1] < self.height:
                            cv2.circle(pixels, (p_gnd[0], p_gnd[1]), max(2, round(2.2 * self.s)),
                                       _premul(theme.warning_bgr, s_fade * 0.46), -1, cv2.LINE_AA)
                        mark_dirty(
                            min(p_ctr[0], p_gnd[0]), min(p_ctr[1], p_gnd[1]),
                            max(p_ctr[0], p_gnd[0]), max(p_ctr[1], p_gnd[1]), pad=6,
                        )

        rail_w = max(2, round(2.2 * self.s))
        # Draw from far to near so closer translucent segments and wall faces layer cleanly
        for i in range(len(proj_ribbon) - 2, -1, -1):
            l0, c0, r0, d0_xy, d0_3d, jmp0, act0 = proj_ribbon[i]
            l1, c1, r1, d1_xy, d1_3d, *_ = proj_ribbon[i + 1]
            if d1_3d < 0.42:
                continue
            if (
                max(l0[0], r0[0], l1[0], r1[0]) < 0
                or min(l0[0], r0[0], l1[0], r1[0]) >= self.width
                or max(l0[1], r0[1], l1[1], r1[1]) < 0
                or min(l0[1], r0[1], l1[1], r1[1]) >= self.height
            ):
                continue
            fade = max(0.16, min(0.92, 1.0 - d0_xy / 45.0))
            if jmp0:
                base_bgr = theme.warning_bgr
            elif act0:
                base_bgr = theme.success_bgr
            else:
                base_bgr = mix_bgr(theme.accent_bgr, (250, 244, 248), 0.18)

            ql1, qr1 = (r1, l1) if (r0[0] - l0[0]) * (r1[0] - l1[0]) + (r0[1] - l0[1]) * (r1[1] - l1[1]) < 0 else (l1, r1)
            quad = np.array([[l0[0], l0[1]], [r0[0], r0[1]], [qr1[0], qr1[1]], [ql1[0], ql1[1]]], dtype=np.int32)
            cv2.fillConvexPoly(pixels, quad, _premul(base_bgr, fade * 0.24), cv2.LINE_AA)
            cv2.line(pixels, (l0[0], l0[1]), (ql1[0], ql1[1]), _premul(base_bgr, fade * 0.82), rail_w, cv2.LINE_AA)
            cv2.line(pixels, (r0[0], r0[1]), (qr1[0], qr1[1]), _premul(base_bgr, fade * 0.82), rail_w, cv2.LINE_AA)
            mark_dirty(
                min(l0[0], r0[0], l1[0], r1[0]),
                min(l0[1], r0[1], l1[1], r1[1]),
                max(l0[0], r0[0], l1[0], r1[0]),
                max(l0[1], r0[1], l1[1], r1[1]),
                pad=rail_w + 4,
            )

        # 2. Draw animated flowing 3D tangent-aligned chevrons (>>>) across ground, slopes, and walls
        if len(samples_3d) >= 2:
            chev_spacing_m = 3.0
            phase_m = (now * 4.2) % chev_spacing_m
            chev_w = max(2, round(2.6 * self.s))
            for idx in range(len(samples_3d) - 1):
                wx0, wy0, wz0, _, hx0, hy0, tx0, ty0, tz0, d0_xy, d0_3d, jmp0, _ = samples_3d[idx]
                wx1, wy1, wz1, _, _, _, _, _, _, d1_xy, d1_3d, _, _ = samples_3d[idx + 1]
                if d1_3d <= d0_3d:
                    continue
                k = math.ceil((max(0.95, d0_3d) - phase_m) / chev_spacing_m)
                d_tip = phase_m + k * chev_spacing_m
                if d0_3d <= d_tip <= d1_3d:
                    u = (d_tip - d0_3d) / (d1_3d - d0_3d)
                    d_xy = d0_xy + (d1_xy - d0_xy) * u
                    if d_xy > 38.0:
                        continue
                    cx_w = wx0 + (wx1 - wx0) * u
                    cy_w = wy0 + (wy1 - wy0) * u
                    cz_w = wz0 + (wz1 - wz0) * u + 0.08
                    nx_m, ny_m = -hy0 * 0.30, hx0 * 0.30
                    back_x_m, back_y_m, back_z_m = -tx0 * 0.68, -ty0 * 0.68, -tz0 * 0.68
                    p_tip = project_3d(cx_w, cy_w, cz_w)
                    p_lw = project_3d(cx_w, cy_w, cz_w, back_x_m - nx_m, back_y_m - ny_m, back_z_m)
                    p_rw = project_3d(cx_w, cy_w, cz_w, back_x_m + nx_m, back_y_m + ny_m, back_z_m)
                    if p_tip and p_lw and p_rw:
                        if (
                            max(p_lw[0], p_rw[0], p_tip[0]) < 0
                            or min(p_lw[0], p_rw[0], p_tip[0]) >= self.width
                            or max(p_lw[1], p_rw[1], p_tip[1]) < 0
                            or min(p_lw[1], p_rw[1], p_tip[1]) >= self.height
                        ):
                            continue
                        fade = max(0.22, min(0.96, 1.0 - d_xy / 40.0))
                        c_bgr = (mix_bgr(theme.warning_bgr, (255, 255, 255), 0.25)
                                 if jmp0 else mix_bgr((234, 240, 246), theme.accent_bgr, 0.20))
                        col = _premul(c_bgr, fade * 0.92)
                        cv2.line(pixels, (p_lw[0], p_lw[1]), (p_tip[0], p_tip[1]), col, chev_w, cv2.LINE_AA)
                        cv2.line(pixels, (p_rw[0], p_rw[1]), (p_tip[0], p_tip[1]), col, chev_w, cv2.LINE_AA)
                        mark_dirty(
                            min(p_lw[0], p_rw[0], p_tip[0]),
                            min(p_lw[1], p_rw[1], p_tip[1]),
                            max(p_lw[0], p_rw[0], p_tip[0]),
                            max(p_lw[1], p_rw[1], p_tip[1]),
                            pad=chev_w + 4,
                        )

        # 3. Draw 3D Holographic Waypoint Pillars, Surface Rings & Floating Distance Badges
        ref_nodes: list[tuple[float, float, float]] = [
            (dense_2d[k][0], dense_2d[k][1], solved_zs[k]) for k in range(len(dense_2d))
        ] + [
            (tail_wps[k][0], tail_wps[k][1], tail_zs[k]) for k in range(len(tail_wps))
        ]
        eff_cur_idx = current_index + 1 if skipped_cur else current_index
        badge_queue = []
        for wp_idx in range(min(len(points) - 1, eff_cur_idx + 2), eff_cur_idx - 1, -1):
            pt = points[wp_idx]
            act = pt[4] if len(pt) >= 5 else ""
            if wp_idx > eff_cur_idx and act == "teleport":
                continue
            wx, wy = float(pt[0]), float(pt[1])
            dist_m = math.hypot(wx - cur_x, wy - cur_y) * 0.90
            if wp_idx > eff_cur_idx and dist_m > 45.0:
                continue
            ref_z = char_surface_z
            if ref_nodes:
                ref_z = min(ref_nodes, key=lambda rn: (rn[0] - wx) ** 2 + (rn[1] - wy) ** 2)[2]
            if sampler:
                wp_layers = sampler.query_layers(wx, wy, ref_z)
                wz = min(wp_layers, key=lambda z: abs(z - ref_z))
            else:
                wz = ref_z

            is_cur = wp_idx == eff_cur_idx
            jmp = bool(pt[3]) if len(pt) >= 4 else False
            if act:
                b_bgr = ACTION_BGR.get(act, theme.success_bgr)
            elif jmp:
                b_bgr = theme.warning_bgr
            else:
                b_bgr = theme.secondary_bgr if is_cur else mix_bgr(theme.accent_bgr, (242, 234, 238), 0.24)

            # Surface 3D arrival ring anchored on the resolved waypoint elevation layer
            ring_r_m = min(2.2, max(0.65, float(pt[2] if len(pt) >= 3 else 1.0) * 0.85)) if is_cur else 0.55
            ring_pts = []
            for a_i in range(16):
                ang = (a_i / 16.0) * math.pi * 2.0
                pr = project_3d(wx, wy, wz + 0.06, math.cos(ang) * ring_r_m, math.sin(ang) * ring_r_m)
                if pr:
                    ring_pts.append([pr[0], pr[1]])
            if len(ring_pts) >= 6:
                arr = np.array(ring_pts, dtype=np.int32)
                if (
                    arr[:, 0].max() >= 0
                    and arr[:, 0].min() < self.width
                    and arr[:, 1].max() >= 0
                    and arr[:, 1].min() < self.height
                ):
                    ring_w = max(2, round((2.4 if is_cur else 1.6) * self.s))
                    cv2.polylines(pixels, [arr], True, _premul(b_bgr, 0.82 if is_cur else 0.50), ring_w, cv2.LINE_AA)
                    mark_dirty(int(arr[:, 0].min()), int(arr[:, 1].min()), int(arr[:, 0].max()), int(arr[:, 1].max()), pad=6)

            # Vertical holographic beacon pillar
            pillar_h_m = 2.45 if is_cur else 1.55
            p_base = project_3d(wx, wy, wz + 0.06)
            p_top = project_3d(wx, wy, wz + pillar_h_m)
            if p_base and p_top:
                bx, by = p_base[0], p_base[1]
                tx_p, ty_p = p_top[0], p_top[1]
                if (
                    max(bx, tx_p) >= 0
                    and min(bx, tx_p) < self.width
                    and max(by, ty_p) >= 0
                    and min(by, ty_p) < self.height
                ):
                    glow_w = max(4, round((6.0 if is_cur else 3.5) * self.s))
                    core_w = max(2, round((2.5 if is_cur else 1.6) * self.s))
                    cv2.line(pixels, (bx, by), (tx_p, ty_p), _premul(b_bgr, 0.32 if is_cur else 0.20), glow_w, cv2.LINE_AA)
                    cv2.line(pixels, (bx, by), (tx_p, ty_p), _premul((255, 255, 255), 0.90 if is_cur else 0.62), core_w, cv2.LINE_AA)
                    orb_r = max(4, round((5.5 if is_cur else 3.8) * self.s))
                    if 0 <= tx_p < self.width and 0 <= ty_p < self.height:
                        cv2.circle(pixels, (tx_p, ty_p), orb_r + 2, _premul(b_bgr, 0.85), -1, cv2.LINE_AA)
                        cv2.circle(pixels, (tx_p, ty_p), max(2, orb_r - 1), _premul((255, 255, 255), 0.95), -1, cv2.LINE_AA)
                    mark_dirty(min(bx, tx_p), min(by, ty_p), max(bx, tx_p), max(by, ty_p), pad=orb_r + 8)
                    if wp_idx <= eff_cur_idx + 1:
                        act_label = ACTION_LABELS.get(act, act or ("跳跃" if jmp else "途经"))
                        tag = f"#{wp_idx + 1} {act_label} · {dist_m:.1f}m" if is_cur else f"#{wp_idx + 1} {act_label} · {dist_m:.0f}m"
                        if 0 <= tx_p < self.width and round(58 * self.sy) <= ty_p < self.height:
                            badge_queue.append((tx_p, ty_p, tag, b_bgr, is_cur))
                        elif ty_p < round(58 * self.sy) and by >= round(72 * self.sy):
                            t_clamp = (round(64 * self.sy) - by) / (ty_p - by) if ty_p != by else 0.0
                            bx_top = int(round(bx + (tx_p - bx) * max(0.0, min(1.0, t_clamp))))
                            if 0 <= bx_top < self.width:
                                badge_queue.append((bx_top, round(64 * self.sy), tag, b_bgr, is_cur))

        if max_bx > min_bx and max_by > min_by:
            self.dirty_boxes.append((min_bx, min_by, max_bx, max_by))

        # Render floating text pills above pillar tops
        mm_excl_w = round(218 * self.sx)
        mm_excl_h = round(186 * self.sy)
        for tx_p, ty_p, tag, b_bgr, is_cur in badge_queue:
            f_scale = 0.94 if is_cur else 0.84
            pw, ph = self._measure_text_pill(tag, font_px=12, font_scale=f_scale)
            px0 = max(round(6 * self.sx), min(self.width - pw - round(6 * self.sx), tx_p - pw // 2))
            py0 = max(round(6 * self.sy), ty_p - ph - round(10 * self.sy))
            # Keep outside top-left circular minimap area
            if px0 < mm_excl_w and py0 < mm_excl_h:
                continue
            self._draw_text_pill(
                pixels, px0, py0, px0 + pw, py0 + ph, tag,
                bg_bgr=theme.hud_bg_bgr, border_bgr=b_bgr,
                title_color=theme.hud_title_ref if is_cur else theme.hud_body_ref,
                font_scale=f_scale,
            )

    def draw(self, snapshot: dict, now: float | None = None) -> int:
        if now is None:
            now = time.monotonic()
        # Clear only dirty regions from previous frame for <0.05ms full-screen turnaround
        if self.dirty_boxes:
            for x0, y0, x1, y1 in self.dirty_boxes:
                self.pixels[y0:y1, x0:x1] = 0
            self.dirty_boxes.clear()
        else:
            self.pixels.fill(0)

        sx, sy, s = self.sx, self.sy, self.s
        pixels = self.pixels.view(np.uint8).reshape(self.height, self.width, 4)
        theme = resolve_overlay_theme()
        active_col = theme.secondary_bgr
        upcoming_col = mix_bgr(theme.accent_bgr, (245, 240, 244), 0.28)
        visited_col = (178, 172, 166)

        cx_ref, cy_ref = snapshot["center"]
        r_ref = max(12.0, float(snapshot["radius"]) - 3.0)
        map_scale = max(0.05, float(snapshot["scale"]))
        pose = snapshot.get("pose")
        points = snapshot.get("points") or ()
        current_index = int(snapshot.get("current_index", 0))
        title_line = str(snapshot.get("title") or "").strip()
        sub_line = str(snapshot.get("subtitle") or "").strip()
        banner_role = str(snapshot.get("role") or "accent")
        banner_badge = str(snapshot.get("badge") or "自动寻路")
        delegate_banner = bool(snapshot.get("delegate_banner"))

        if pose is not None and len(pose) == 2:
            px_world, py_world = float(pose[0]), float(pose[1])
            heading = snapshot.get("heading")
            move_heading = snapshot.get("move_heading")
            pose_time = float(snapshot.get("pose_time") or now)
            move_until = float(snapshot.get("move_until") or 0.0)
            vel = float(snapshot.get("velocity") or 0.0)
            eff_move_h = float(move_heading) if move_heading is not None else (float(heading) if heading is not None else None)
            if eff_move_h is not None and move_until > pose_time and now > pose_time and vel > 0.1:
                dt_move = min(now - pose_time, move_until - pose_time, 0.85)
                rad_m = math.radians(eff_move_h)
                px_world += math.sin(rad_m) * vel * dt_move
                py_world -= math.cos(rad_m) * vel * dt_move
            # Render 3D AR trajectory and jump state at 30 FPS between observations
            if snapshot.get("ar_active") and heading is not None:
                jump_start = float(snapshot.get("jump_start") or 0.0)

                h_val = float(heading)
                if self._smooth_pose is not None:
                    sx_prev, sy_prev, sh_prev = self._smooth_pose
                    dh = (h_val - sh_prev + 180.0) % 360.0 - 180.0
                    if math.hypot(px_world - sx_prev, py_world - sy_prev) <= 6.5 and abs(dh) <= 65.0:
                        px_world = sx_prev + (px_world - sx_prev) * 0.42
                        py_world = sy_prev + (py_world - sy_prev) * 0.42
                        h_val = (sh_prev + dh * 0.42) % 360.0
                self._smooth_pose = (px_world, py_world, h_val)

                self._draw_3d_ar_route(
                    pixels,
                    px_world,
                    py_world,
                    h_val,
                    eff_move_h if (move_until > now and vel > 0.1) else None,
                    jump_start,
                    points,
                    current_index,
                    str(snapshot.get("map_id") or ""),
                    now,
                    velocity=vel,
                    theme=theme,
                )

            # Top-Left Minimap Overlay (drawn in mm_h x mm_w sub-region)
            mm_h, mm_w = self.mm_h, self.mm_w
            cx, cy = cx_ref * sx, cy_ref * sy
            rx, ry = r_ref * sx, r_ref * sy
            r_px = min(rx, ry)

            canvas_bgr = self._mm_bgr
            canvas_alpha = self._mm_alpha
            canvas_bgr.fill(0)
            canvas_alpha.fill(0)

            def to_px(wx: float, wy: float) -> tuple[int, int]:
                mx = cx_ref + (wx - px_world) / map_scale
                my = cy_ref + (wy - py_world) / map_scale
                return round(mx * sx), round(my * sy)

            coords = [to_px(pt[0], pt[1]) for pt in points]
            line_w = max(2, round(2.4 * s))
            active_w = max(2, round(3.0 * s))
            for idx in range(1, len(points)):
                p0, p1 = coords[idx - 1], coords[idx]
                is_teleport = len(points[idx]) >= 5 and points[idx][4] == "teleport"
                if is_teleport:
                    continue
                if idx < current_index:
                    cv2.line(canvas_bgr, p0, p1, visited_col, line_w, cv2.LINE_AA)
                    cv2.line(canvas_alpha, p0, p1, 115, line_w, cv2.LINE_AA)
                elif idx == current_index:
                    cv2.line(canvas_bgr, p0, p1, active_col, active_w, cv2.LINE_AA)
                    cv2.line(canvas_alpha, p0, p1, 235, active_w, cv2.LINE_AA)
                else:
                    cv2.line(canvas_bgr, p0, p1, upcoming_col, line_w, cv2.LINE_AA)
                    cv2.line(canvas_alpha, p0, p1, 185, line_w, cv2.LINE_AA)

            if 0 <= current_index < len(coords):
                p_cur = coords[current_index]
                c_pt = (round(cx), round(cy))
                cv2.line(canvas_bgr, c_pt, p_cur, active_col, max(1, round(1.8 * s)), cv2.LINE_AA)
                cv2.line(canvas_alpha, c_pt, p_cur, 215, max(1, round(1.8 * s)), cv2.LINE_AA)

            dot_r = max(3, round(3.8 * s))
            act_r = max(4, round(5.2 * s))
            for idx, pt in enumerate(points):
                if idx == current_index:
                    continue
                x_px, y_px = coords[idx]
                if idx < current_index:
                    cv2.circle(canvas_bgr, (x_px, y_px), max(2, dot_r - 1), visited_col, -1, cv2.LINE_AA)
                    cv2.circle(canvas_alpha, (x_px, y_px), max(2, dot_r - 1), 120, -1, cv2.LINE_AA)
                else:
                    action = pt[4] if len(pt) >= 5 else ""
                    jump = bool(pt[3]) if len(pt) >= 4 else False
                    col = ACTION_BGR.get(action, (235, 235, 235)) if action else (theme.warning_bgr if jump else (245, 245, 245))
                    r_use = act_r if action else dot_r
                    cv2.circle(canvas_bgr, (x_px, y_px), r_use + 1, (30, 26, 24), -1, cv2.LINE_AA)
                    cv2.circle(canvas_bgr, (x_px, y_px), r_use, col, -1, cv2.LINE_AA)
                    cv2.circle(canvas_alpha, (x_px, y_px), r_use + 1, 225, -1, cv2.LINE_AA)

            if 0 <= current_index < len(points):
                tx, ty = coords[current_index]
                pt = points[current_index]
                rad_world = float(pt[2]) if len(pt) >= 3 else 1.0
                rad_px = max(act_r + 3, round((rad_world / map_scale) * s))
                dx, dy = (tx - cx) / max(1.0, sx), (ty - cy) / max(1.0, sy)
                dist_ref = math.hypot(dx, dy)
                if dist_ref <= r_ref - 2.0:
                    if rad_px <= r_px * 0.75:
                        cv2.circle(canvas_bgr, (tx, ty), rad_px, active_col, max(1, round(1.5 * s)), cv2.LINE_AA)
                        cv2.circle(canvas_alpha, (tx, ty), rad_px, 165, max(1, round(1.5 * s)), cv2.LINE_AA)
                    cv2.circle(canvas_bgr, (tx, ty), act_r + 2, (255, 255, 255), -1, cv2.LINE_AA)
                    cv2.circle(canvas_bgr, (tx, ty), act_r, theme.accent_bgr, -1, cv2.LINE_AA)
                    cv2.circle(canvas_alpha, (tx, ty), act_r + 2, 250, -1, cv2.LINE_AA)
                else:
                    ang = math.atan2(dy, dx)
                    rim_x = round((cx_ref + math.cos(ang) * (r_ref - 5.0)) * sx)
                    rim_y = round((cy_ref + math.sin(ang) * (r_ref - 5.0)) * sy)
                    cv2.circle(canvas_bgr, (rim_x, rim_y), act_r + 2, (255, 255, 255), -1, cv2.LINE_AA)
                    cv2.circle(canvas_bgr, (rim_x, rim_y), act_r, theme.accent_bgr, -1, cv2.LINE_AA)
                    cv2.circle(canvas_alpha, (rim_x, rim_y), act_r + 2, 250, -1, cv2.LINE_AA)

            clip = self._get_circle_clip(cx_ref, cy_ref, r_ref)
            alpha_f = (canvas_alpha.astype(np.float32) * (1.0 / 255.0)) * clip
            mm_slice = pixels[:mm_h, :mm_w]
            mask_nz = alpha_f > 0.01
            mm_slice[mask_nz, :3] = np.clip(
                np.rint(canvas_bgr[mask_nz].astype(np.float32) * alpha_f[mask_nz, None]), 0, 255
            ).astype(np.uint8)
            mm_slice[mask_nz, 3] = np.clip(np.rint(alpha_f[mask_nz] * 255.0), 0, 255).astype(np.uint8)
            self.dirty_boxes.append((0, 0, mm_w, mm_h))

        if (title_line or sub_line) and not delegate_banner:
            dirty_banner = render_top_center_banner(
                pixels,
                self.pixels,
                self.dc,
                self.gdi,
                self.select,
                self.delete,
                self.width,
                self.height,
                badge=banner_badge,
                title=title_line,
                subtitle=sub_line,
                role=banner_role,
                theme=theme,
            )
            self.dirty_boxes.append(dirty_banner)

        return len(self.dirty_boxes)


ROOT_DIR = Path(__file__).resolve().parents[2]
MXU_CONFIG_FILE = config_dir(ROOT_DIR) / "mxu-MaaNikki.json"
_CASE_TO_MODE = {
    "Full": "full",
    "MinimapOnly": "minimap",
    "Off": "off",
    "full": "full",
    "minimap": "minimap",
    "off": "off",
}


def _mxu_mtime_ns() -> int:
    try:
        return MXU_CONFIG_FILE.stat().st_mtime_ns
    except OSError:
        return 0


def _read_live_overlay_mode(fallback: str = "full", *, prefer_global: bool = False) -> str:
    try:
        if not MXU_CONFIG_FILE.is_file():
            return fallback
        cfg = json.loads(MXU_CONFIG_FILE.read_text(encoding="utf-8-sig"))
        if not isinstance(cfg, dict):
            return fallback
        if not prefer_global:
            active_id = cfg.get("lastActiveInstanceId")
            inst = next((it for it in cfg.get("instances", []) if isinstance(it, dict) and it.get("id") == active_id), None)
            if isinstance(inst, dict):
                for task in inst.get("tasks", []):
                    if not isinstance(task, dict) or not task.get("enabled", True):
                        continue
                    if task.get("taskName") in ("open_world_collect", "custom_route"):
                        t_opt = (task.get("optionValues") or {}).get("TaskRouteOverlay")
                        if isinstance(t_opt, dict):
                            t_case = t_opt.get("caseName")
                            if t_case in ("Full", "MinimapOnly", "Off"):
                                return _CASE_TO_MODE[t_case]
        g_opt = (cfg.get("globalOptionValues") or {}).get("RouteOverlayMode")
        if isinstance(g_opt, dict):
            if g_opt.get("type") == "switch":
                return "full" if g_opt.get("value", True) else "off"
            g_case = g_opt.get("caseName")
            if g_case in _CASE_TO_MODE:
                return _CASE_TO_MODE[g_case]
    except Exception:
        pass
    return fallback


def resolve_route_overlay_config(context=None) -> tuple[str, bool]:
    """Return (mode, is_task_override) from pipeline override or live config."""
    if context is not None:
        try:
            from client_config import node_action_params
            params = node_action_params(context, "MaaNikki_RouteOverlay")
            raw = str(params.get("mode") or "").strip()
            if raw in _CASE_TO_MODE:
                return _CASE_TO_MODE[raw], bool(params.get("task_override"))
        except Exception:
            pass
    return _read_live_overlay_mode("full"), False


def resolve_route_overlay_mode(context=None) -> str:
    return resolve_route_overlay_config(context)[0]


_CAPTURE_INCOMPATIBLE = False


class RouteMinimapOverlay:
    """Capture-excluded Win32 overlay showing active 3D AR route guidance and minimap trajectory."""

    _active_lock = threading.Lock()
    _active_count = 0

    def __init__(
        self,
        game_hwnd: int,
        spec,
        *,
        exclude_from_capture: bool = True,
        initial_mode: str | None = None,
        task_override: bool = False,
        hud_sink=None,
        allow_background: bool = False,
    ):
        self.game = int(game_hwnd or 0)
        self.spec = spec
        self.exclude_from_capture = exclude_from_capture
        self.task_override = bool(task_override)
        self.hud_sink = hud_sink
        self.allow_background = bool(allow_background)
        self.mode = "off" if _CAPTURE_INCOMPATIBLE else (
            _CASE_TO_MODE.get(initial_mode or "", "") or _read_live_overlay_mode("full"))
        self._cfg_mtime_ns = _mxu_mtime_ns()
        self.lock = threading.Lock()
        self.snapshot: dict | None = None
        self.updated_at = 0.0
        self.last_heading: float | None = None
        self.move_heading: float | None = None
        self.move_until: float = 0.0
        self.velocity: float = 0.0
        self.jump_start: float = 0.0
        self._window_shown: bool = False
        self._closed: bool = False
        with RouteMinimapOverlay._active_lock:
            RouteMinimapOverlay._active_count += 1
        self.wake = Win32WakeEvent()
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.thread: threading.Thread | None = None
        if self.game > 0 and not _CAPTURE_INCOMPATIBLE:
            self.thread = threading.Thread(target=self._thread_main, name="route-minimap-overlay", daemon=True)
            self.thread.start()
            self.ready.wait(1.5)

    def set_hud_sink(self, hud_sink) -> None:
        self.hud_sink = hud_sink

    def set_background_mode(self, enabled: bool) -> None:
        self.allow_background = bool(enabled)

    def is_presenting(self) -> bool:
        """Return True only when a capture-excluded overlay window is actively visible."""
        return bool(
            self.exclude_from_capture
            and self.thread is not None
            and self._window_shown
            and self.mode != "off"
        )

    def disable_for_capture(self):
        global _CAPTURE_INCOMPATIBLE
        if not _CAPTURE_INCOMPATIBLE:
            _CAPTURE_INCOMPATIBLE = True
            write_message("检测到当前窗口截图方式与路线导航遮罩不兼容（截图画面全黑），已自动关闭路线遮罩。", None)
        hud = self.hud_sink
        if hud is not None:
            try:
                hud.disable_due_to_capture("路线导航截图全黑保护")
            except Exception:
                pass
        self.mode = "off"
        self.close()

    def notify_camera_turn(self, delta_deg: float):
        if not math.isfinite(delta_deg):
            return
        with self.lock:
            if self.last_heading is not None:
                self.last_heading = (self.last_heading + float(delta_deg)) % 360.0
            if self.snapshot is not None and self.snapshot.get("heading") is not None:
                self.snapshot = {
                    **self.snapshot,
                    "heading": (float(self.snapshot["heading"]) + float(delta_deg)) % 360.0,
                }
                self.updated_at = time.monotonic()
        self.wake.set()

    def notify_motion(
        self,
        velocity: float,
        duration: float,
        jumping: bool,
        *,
        move_heading: float | None = None,
        new_jump: bool = False,
        cancel_jump: bool = False,
    ):
        now = time.monotonic()
        with self.lock:
            self.velocity = max(0.0, float(velocity))
            self.move_until = now + max(0.0, float(duration))
            if move_heading is not None and math.isfinite(float(move_heading)):
                self.move_heading = float(move_heading) % 360.0
            elif duration <= 0.0:
                self.move_heading = None
            if cancel_jump:
                self.jump_start = 0.0
            elif new_jump or (jumping and (self.jump_start <= 0.0 or now - self.jump_start >= _FLOAT_MAX_AIRTIME_S)):
                self.jump_start = now
            if self.snapshot is not None:
                self.snapshot = {
                    **self.snapshot,
                    "velocity": self.velocity,
                    "move_until": self.move_until,
                    "move_heading": self.move_heading,
                    "jump_start": self.jump_start,
                }
                self.updated_at = now
        self.wake.set()

    def publish_route(self, route, current_index: int, pose):
        if self.thread is None or route is None or pose is None or not getattr(pose, "position_reliable", False):
            self.hide()
            return
        pts = route.points
        idx = max(0, min(int(current_index), len(pts) - 1)) if pts else 0
        title = str(route.document.get("title") or route.id or "路线导航").strip()
        header = f"{title} · 第 {idx + 1}/{len(pts)} 点"
        subtitle = ""
        if pts:
            target = pts[idx]
            act_label = ACTION_LABELS.get(target.action or "", target.action or "途经")
            if target.jump and not target.action:
                act_label = "途经·跳跃"
            dist = math.hypot(target.x - pose.x, target.y - pose.y)
            subtitle = f"目标：{act_label}（距 {dist:.1f}）"
        point_tuples = tuple(
            (round(p.x, 2), round(p.y, 2), round(p.radius, 2), bool(p.jump), p.action or "")
            for p in pts
        )
        now = time.monotonic()
        raw_h = getattr(pose, "heading", None)
        with self.lock:
            if raw_h is not None and math.isfinite(float(raw_h)):
                self.last_heading = float(raw_h) % 360.0
            eff_heading = self.last_heading
            self.snapshot = {
                "center": self.spec.center,
                "radius": self.spec.radius,
                "scale": self.spec.scale,
                "map_id": getattr(self.spec, "id", ""),
                "pose": (round(float(pose.x), 2), round(float(pose.y), 2)),
                "pose_time": now,
                "heading": eff_heading,
                "move_heading": self.move_heading,
                "ar_active": eff_heading is not None,
                "velocity": self.velocity,
                "move_until": self.move_until,
                "jump_start": self.jump_start,
                "points": point_tuples,
                "current_index": idx,
                "badge": "自动寻路",
                "title": header,
                "subtitle": subtitle,
                "role": "accent",
            }
            self.updated_at = now
        self.wake.set()
        hud = self.hud_sink
        if hud is not None and hud.alive():
            if self.mode != "off":
                hud.set_route(header, subtitle, role="accent", active=True)
            else:
                hud.clear_route()

    def publish_recording(self, samples: list, events: list, pose, state_text: str = "正在录制"):
        if self.thread is None or pose is None or not getattr(pose, "position_reliable", False):
            self.hide()
            return
        tail = samples[-60:] if len(samples) > 60 else list(samples)
        point_tuples = tuple((round(float(pt[0]), 2), round(float(pt[1]), 2), 1.0, False, "") for pt in tail)
        title = f"{state_text} · {len(samples)} 采样 · {len(events)} 标记"
        subtitle = "F6关键点 F7采集 F8等待 F9钓鱼 F10下落"
        with self.lock:
            self.snapshot = {
                "center": self.spec.center,
                "radius": self.spec.radius,
                "scale": self.spec.scale,
                "map_id": getattr(self.spec, "id", ""),
                "pose": (round(float(pose.x), 2), round(float(pose.y), 2)),
                "ar_active": False,
                "points": point_tuples,
                "current_index": max(0, len(point_tuples) - 1),
                "badge": "路线录制",
                "title": title,
                "subtitle": subtitle,
                "role": "accent",
            }
            self.updated_at = time.monotonic()
        self.wake.set()
        hud = self.hud_sink
        if hud is not None and hud.alive():
            if self.mode != "off":
                hud.set_route(title, subtitle, role="accent", active=True)
            else:
                hud.clear_route()

    def publish_status(
        self,
        title: str,
        subtitle: str = "",
        *,
        border_bgr: tuple[int, int, int] = (120, 152, 180),
        title_color: int = 0xFFF6EA,
    ):
        if self.thread is None or (not title and not subtitle):
            self.hide()
            return
        b, g, r = border_bgr
        role = "recovered" if (g >= 190 and r < 140) else ("paused" if (r >= 210 and g < 165) else "accent")
        with self.lock:
            self.snapshot = {
                "center": self.spec.center,
                "radius": self.spec.radius,
                "scale": self.spec.scale,
                "pose": None,
                "ar_active": False,
                "points": (),
                "current_index": 0,
                "badge": "路线提示",
                "title": title,
                "subtitle": subtitle,
                "role": role,
                "border_bgr": border_bgr,
                "title_color": title_color,
            }
            self.updated_at = time.monotonic()
        self.wake.set()
        hud = self.hud_sink
        if hud is not None and hud.alive():
            if self.mode != "off":
                hud.set_route(title, subtitle, role=role, active=True)
            else:
                hud.clear_route()

    def hide(self):
        with self.lock:
            self.snapshot = None
            self.updated_at = 0.0
        self.wake.set()
        hud = self.hud_sink
        if hud is not None:
            hud.clear_route()

    def close(self):
        self.hide()
        self.stop.set()
        self.wake.set()
        if self.thread is not None:
            self.thread.join(timeout=0.8)
            alive = self.thread.is_alive()
            self.thread = None
            if not alive:
                self.wake.close()
        else:
            self.wake.close()
        should_clear = False
        with RouteMinimapOverlay._active_lock:
            if not self._closed:
                self._closed = True
                RouteMinimapOverlay._active_count = max(0, RouteMinimapOverlay._active_count - 1)
                should_clear = RouteMinimapOverlay._active_count == 0
        if should_clear:
            _TerrainSampler.clear_cache()

    def _thread_main(self):
        try:
            self._run()
        except Exception as error:
            write_message(f"小地图路线遮罩不可用（{type(error).__name__}）：{error}", None)
        finally:
            self.ready.set()

    def _run(self):
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        dpi = bind(user, "SetThreadDpiAwarenessContext", w.HANDLE, w.HANDLE)
        previous_dpi = dpi(ctypes.c_void_p(-4))
        module = bind(kernel, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)(None)
        default = bind(user, "DefWindowProcW", ctypes.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        begin = bind(user, "BeginPaint", w.HDC, w.HWND, ctypes.POINTER(Paint))
        end = bind(user, "EndPaint", w.BOOL, w.HWND, ctypes.POINTER(Paint))
        hwnd = surface = None
        class_name = f"MaaNikkiRouteHud-{os.getpid()}-{id(self)}"
        registered = False

        @PROC
        def procedure(window, message, wp, lp):
            if message == 0x000F:
                ps = Paint()
                begin(window, ctypes.byref(ps))
                end(window, ctypes.byref(ps))
                return 0
            if message == 0x0014:
                return 1
            if message == 0x0084:
                return -1
            if message == 0x0021:
                return 3
            return default(window, message, wp, lp)

        try:
            register = bind(user, "RegisterClassW", w.ATOM, ctypes.POINTER(WindowClass))
            checked(register(ctypes.byref(WindowClass(0, procedure, 0, 0, module, None, None,
                                                      None, None, class_name))), "注册小地图路线遮罩窗口")
            registered = True
            create = bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                          *([ctypes.c_int] * 4), w.HWND, w.HMENU, w.HINSTANCE, ctypes.c_void_p)
            exstyle = 0x08080080 | 0x00000020  # LAYERED | TOOLWINDOW | NOACTIVATE | TRANSPARENT
            hwnd = checked(create(exstyle, class_name, "MaaNikki 路线导航遮罩", 0x80000000,
                                  0, 0, 1, 1, None, None, module, None), "创建小地图路线遮罩窗口")
            affinity = 0x11 if self.exclude_from_capture else 0
            if affinity and not bind(user, "SetWindowDisplayAffinity", w.BOOL, w.HWND, w.DWORD)(hwnd, affinity):
                return
            get_client = bind(user, "GetClientRect", w.BOOL, w.HWND, ctypes.POINTER(w.RECT))
            to_screen = bind(user, "ClientToScreen", w.BOOL, w.HWND, ctypes.POINTER(w.POINT))
            foreground = bind(user, "GetForegroundWindow", w.HWND)
            valid = bind(user, "IsWindow", w.BOOL, w.HWND)
            iconic = bind(user, "IsIconic", w.BOOL, w.HWND)
            shown = bind(user, "IsWindowVisible", w.BOOL, w.HWND)
            show = bind(user, "ShowWindow", w.BOOL, w.HWND, ctypes.c_int)
            peek = bind(user, "PeekMessageW", w.BOOL, ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
            translate = bind(user, "TranslateMessage", w.BOOL, ctypes.POINTER(w.MSG))
            dispatch = bind(user, "DispatchMessageW", w.BOOL, ctypes.POINTER(w.MSG))
            self.ready.set()
            geometry = rendered = None
            last_z = None
            next_zorder = 0.0
            next_cfg_poll = 0.0

            while not self.stop.is_set():
                self.wake.clear()
                with self.lock:
                    snap, updated = self.snapshot, self.updated_at
                ar_active = False
                ar_moving = False
                now = time.monotonic()
                if now >= next_cfg_poll:
                    next_cfg_poll = now + 0.35
                    cur_mtime = _mxu_mtime_ns()
                    if cur_mtime != self._cfg_mtime_ns:
                        self._cfg_mtime_ns = cur_mtime
                        if not self.task_override:
                            self.mode = _read_live_overlay_mode(self.mode, prefer_global=True)
                mode = self.mode
                hud = self.hud_sink
                hud_alive = bool(hud is not None and hud.alive())
                if mode == "off" and hud_alive:
                    hud.clear_route()
                bg_active = bool(self.allow_background or (hud_alive and hud.is_background_mode()))
                fg = foreground()
                focused = fg in (self.game, hwnd)
                fresh = snap is not None and (now - updated < 3.5)
                if not fresh and hud_alive:
                    hud.clear_route()
                visible = (
                    mode != "off"
                    and fresh
                    and bool(valid(self.game))
                    and not bool(iconic(self.game))
                    and (focused or bg_active)
                )
                if visible:
                    rect, origin = w.RECT(), w.POINT()
                    if get_client(self.game, ctypes.byref(rect)) and to_screen(self.game, ctypes.byref(origin)) and rect.right > 0 and rect.bottom > 0:
                        next_geom = (origin.x, origin.y, rect.right, rect.bottom)
                        if surface is None or (surface.client_w, surface.client_h) != (rect.right, rect.bottom):
                            if surface:
                                surface.close()
                            surface = MinimapHudSurface(rect.right, rect.bottom)
                            rendered = None
                        ar_active = bool(snap.get("ar_active")) and (mode == "full")
                        jump_start = float(snap.get("jump_start") or 0.0)
                        ar_moving = ar_active and (
                            float(snap.get("move_until") or 0.0) > now
                            or (jump_start > 0.0 and now - jump_start < _FLOAT_MAX_AIRTIME_S)
                            or (now - updated < 0.35)
                        )
                        ar_hz = 24 if ar_moving else 6
                        draw_snap = dict(snap)
                        draw_snap["ar_active"] = ar_active
                        draw_snap["delegate_banner"] = hud_alive
                        theme = resolve_overlay_theme()
                        sig = (
                            mode,
                            hud_alive,
                            theme.mode,
                            theme.accent_name,
                            int(now * ar_hz) if ar_active else None,
                            snap.get("pose"),
                            snap.get("heading"),
                            snap.get("current_index"),
                            snap.get("title"),
                            snap.get("subtitle"),
                            len(snap.get("points") or ()),
                            snap.get("role"),
                        )
                        if sig != rendered:
                            surface.draw(draw_snap, now)
                        was_shown = bool(shown(hwnd))
                        if sig != rendered or next_geom != geometry or not was_shown:
                            surface.present(hwnd, origin)
                            rendered, geometry = sig, next_geom
                        if not was_shown:
                            show(hwnd, 4)
                            last_z = None
                        self._window_shown = True
                        z_sig = (focused, bg_active, fg)
                        if z_sig != last_z or now >= next_zorder:
                            sync_overlay_zorder(user, hwnd, self.game,
                                                want_topmost=focused, stay_above_game=bg_active)
                            last_z = z_sig
                            next_zorder = now + 1.0
                    else:
                        visible = False
                if not visible and shown(hwnd):
                    show(hwnd, 0)
                    self._window_shown = False
                    rendered = None
                    last_z = None
                msg = w.MSG()

                def pump_messages() -> int:
                    pump_started = time.monotonic()
                    drained = 0
                    for _ in range(32):
                        if self.stop.is_set() or time.monotonic() - pump_started >= 0.01:
                            break
                        if not peek(ctypes.byref(msg), None, 0, 0, 1):
                            break
                        drained += 1
                        translate(ctypes.byref(msg))
                        dispatch(ctypes.byref(msg))
                    return drained

                pump_messages()
                wait_sec = (
                    (1 / 24 if ar_moving else 1 / 6) if (visible and ar_active)
                    else 0.10 if visible else 0.2
                )
                self.wake.wait_or_pump(wait_sec, pump_fn=pump_messages, stop_event=self.stop)
        finally:
            self._window_shown = False
            if hwnd:
                bind(user, "DestroyWindow", w.BOOL, w.HWND)(hwnd)
            if surface:
                surface.close()
            if registered:
                bind(user, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)(class_name, module)
            if previous_dpi:
                dpi(previous_dpi)
