"""Left-rail category icon model and rail navigation for 服装焕新 (RenewalScanner)."""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import sys
from typing import Callable

import cv2
import numpy as np

from tall_window import safe_capture_y_range, window_hwnd
from ui_grid.scroller import ScrollProfile, scroll_and_park
from .glyph_match import (
    clean_clothing_name,
    match_catalog_candidates,
    rank_catalog_candidates,
)
from .model import load_cached_json
from .scanner import MAKEUP_PARTS

RAIL_X0 = 62
RAIL_SIZE = 48
RAIL_CENTER_X = 86
RAIL_MINOR_SIZE = 39
RAIL_MINOR_X0 = RAIL_CENTER_X - RAIL_MINOR_SIZE // 2
RAIL_MINOR_BAND_TOP_OFFSET = 42
RAIL_MINOR_BAND_HEIGHT = 370
RAIL_GLOW_X0 = 54
RAIL_GLOW_X1 = 118
RAIL_TOP_Y = 130
RAIL_BOTTOM_MARGIN = 50
RAIL_MINOR_BOTTOM_MARGIN = 16
RAIL_MAJOR_MAX_Y = 920
RAIL_MAX_Y = 2200
RAIL_TOP_SLOT = [86, 174]

# Small nudge of the accessory sub-rail (~6.4x macOS scroll ratio vs Windows).
ACC_SUBLIST_NUDGE_DY = -40 if sys.platform == "darwin" else -240

ACCESSORY_PARTS = {
    "270", "271", "272", "273", "274", "275", "276", "277", "278", "279",
    "287", "292", "293", "294", "295", "296",
}

ACC_SUBLIST_SCROLL_PROFILE = ScrollProfile(
    target=(RAIL_CENTER_X, 360),
    park_point=(640, 36),
    clamp_park=True,
    pre_pause=0.08,
    post_pause=0.25,
    park_pause=0.10,
)


def load_wardrobe_catalogs() -> tuple[dict, dict]:
    """Load crafting and wardrobe scoring catalogs directly via cached JSON loader."""
    from data_paths import data_path
    crafting = load_cached_json(data_path("resource/data/crafting_catalog.json"), default={})
    scoring = load_cached_json(data_path("resource/data/wardrobe_scoring.json"), default={})
    return crafting, scoring


class RejuvenateModel:
    """Packed left-rail category icons + scoring catalog name-to-group lookup."""

    def __init__(self, directory: Path, scoring: dict):
        cat = json.loads((directory / "categories.json").read_text(encoding="utf-8"))
        self.majors: list[dict] = list(cat.get("major_categories") or [])
        self.minors: list[dict] = list(cat.get("accessory_minors") or [])
        self.meta_by_id: dict[str, dict] = {m["id"]: m for m in [*self.majors, *self.minors]}
        self.major_ids: list[str] = [m["id"] for m in self.majors]
        self.minor_ids: list[str] = [m["id"] for m in self.minors]
        self.non_skip_majors: list[str] = [m["id"] for m in self.majors if not m.get("skip") and m["id"] != "acc"]
        self.expected_categories: list[str] = [*self.non_skip_majors, *self.minor_ids]

        self._load_icon_templates(directory)
        self._build_group_index(scoring)

    def _load_icon_templates(self, directory: Path) -> None:
        major_id_set = set(self.major_ids)
        minor_id_set = set(self.minor_ids)
        self.major_templates: list[tuple[str, np.ndarray]] = []
        self.minor_templates: list[tuple[str, np.ndarray]] = []
        self.templates: list[tuple[str, np.ndarray]] = []
        with np.load(directory / "icons.npz") as npz:
            for key in npz.files:
                cid = key[4:].removesuffix("_s") if key.startswith("cat_") else key
                alpha = npz[key][:, :, 3].astype(np.float32) / 255.0
                norm_t = alpha - float(alpha.mean())
                denom = float(np.sqrt((norm_t ** 2).sum()))
                if denom > 1e-6:
                    tmpl = norm_t / denom
                    self.templates.append((cid, tmpl))
                    if cid in major_id_set:
                        self.major_templates.append((cid, tmpl))
                if cid in minor_id_set:
                    alpha_minor = cv2.resize(alpha, (RAIL_MINOR_SIZE, RAIL_MINOR_SIZE), interpolation=cv2.INTER_AREA)
                    norm_m = alpha_minor - float(alpha_minor.mean())
                    denom_m = float(np.sqrt((norm_m ** 2).sum()))
                    if denom_m > 1e-6:
                        self.minor_templates.append((cid, norm_m / denom_m))

        self._major_cids: list[str] = [cid for cid, _ in self.major_templates]
        self._major_mat: np.ndarray = (
            np.ascontiguousarray(
                np.stack([t.ravel() for _, t in self.major_templates], axis=0),
                dtype=np.float32,
            )
            if self.major_templates
            else np.empty((0, RAIL_SIZE * RAIL_SIZE), dtype=np.float32)
        )
        self._minor_cids: list[str] = [cid for cid, _ in self.minor_templates]
        self._minor_mat: np.ndarray = (
            np.ascontiguousarray(
                np.stack([t.ravel() for _, t in self.minor_templates], axis=0),
                dtype=np.float32,
            )
            if self.minor_templates
            else np.empty((0, RAIL_MINOR_SIZE * RAIL_MINOR_SIZE), dtype=np.float32)
        )

    def _build_group_index(self, scoring: dict) -> None:
        self.part_groups: dict[str, dict[str, list[str]]] = {}
        self.group_meta: dict[str, dict] = {}
        game_items = scoring.get("game_items") or {}
        score_items = scoring.get("items") or {}
        entries = sorted(
            game_items.items(),
            key=lambda kv: (kv[0] != str(kv[1].get("group")), int(kv[0])),
        )
        for gid, g in entries:
            part = str(g.get("part") or "")
            if not part or part == "413" or part in MAKEUP_PARTS:
                continue
            cname = clean_clothing_name(g.get("name", ""))
            grp = str(g.get("group") or "")
            if not cname or not grp:
                continue
            s_item = score_items.get(str(g.get("score_id") or ""))
            major_raw = s_item.get("major") if isinstance(s_item, dict) else None
            major = int(major_raw) if isinstance(major_raw, int) and 0 <= major_raw < 5 else None
            meta = self.group_meta.setdefault(grp, {
                "group": grp,
                "part": part,
                "base_gid": int(gid),
                "name": str(g.get("name") or ""),
                "quality": int(g.get("quality") or 3),
                "major": major,
                "reward_gid": None,
                "reward_name": None,
                "reward_quality": None,
            })
            if meta.get("major") is None and major is not None:
                meta["major"] = major
            if g.get("glow_reward") and meta["reward_gid"] is None:
                meta["reward_gid"] = int(gid)
                meta["reward_name"] = str(g.get("name") or "")
                meta["reward_quality"] = int(g.get("quality") or meta["quality"])
            for bucket in ([part, "acc"] if part in ACCESSORY_PARTS else [part]):
                table = self.part_groups.setdefault(bucket, {})
                groups = table.setdefault(cname, [])
                if grp not in groups:
                    groups.append(grp)

        self.part_entries: dict[str, list[tuple[str, tuple[str, ...], int | None]]] = {}
        for bucket, table in self.part_groups.items():
            bucket_entries: list[tuple[str, tuple[str, ...], int | None]] = []
            for key, groups in table.items():
                majors = {
                    (self.group_meta.get(g) or {}).get("major")
                    for g in groups
                    if (self.group_meta.get(g) or {}).get("major") is not None
                }
                entry_major = next(iter(majors)) if len(majors) == 1 else None
                bucket_entries.append((key, tuple(groups), entry_major))
            self.part_entries[bucket] = bucket_entries

    def lookup_groups(self, part: str, raw_name: str) -> list[str]:
        cname = clean_clothing_name(raw_name)
        if not cname:
            return []
        table = self.part_groups.get(part) or {}
        if cname in table:
            return list(table[cname])
        entries = self.part_entries.get(part) or []
        _key, groups, _reason, _score = match_catalog_candidates(
            [raw_name],
            entries,
            allow_short_drop=False,
            allow_visual=False,
        )
        return groups

    def reconcile_groups(
        self,
        part: str,
        raw_names: list[str] | tuple[str, ...],
        *,
        exclude_groups: set[str] | None = None,
        style: int | None = None,
    ) -> tuple[str | None, list[str], str | None, float]:
        """Evidence-gated background reconciliation for unmatched cards after a category scan."""
        entries = self.part_entries.get(part) or []
        if not entries:
            return None, [], None, 0.0
        if exclude_groups:
            pool: list[tuple[str, tuple[str, ...], int | None]] = []
            for key, groups, maj in entries:
                rem = tuple(g for g in groups if g not in exclude_groups)
                if rem:
                    pool.append((key, rem, maj))
        else:
            pool = entries
        return match_catalog_candidates(
            list(raw_names),
            pool,
            style=style,
            allow_short_drop=True,
            allow_visual=True,
        )

    def suggest_groups(
        self,
        part: str,
        raw_names: list[str] | tuple[str, ...],
        *,
        exclude_groups: set[str] | None = None,
        style: int | None = None,
        limit: int = 6,
    ) -> list[dict]:
        """Return top ranked unmatched catalog candidates for manual user confirmation."""
        entries = self.part_entries.get(part) or []
        if not entries:
            return []
        if exclude_groups:
            pool: list[tuple[str, tuple[str, ...], int | None]] = []
            for key, groups, maj in entries:
                rem = tuple(g for g in groups if g not in exclude_groups)
                if rem:
                    pool.append((key, rem, maj))
        else:
            pool = entries
        ranked = rank_catalog_candidates(list(raw_names), pool, style=style, limit=limit)
        out: list[dict] = []
        seen_grp: set[str] = set()
        for _key, groups, sc in ranked:
            grp = groups[0]
            if grp in seen_grp:
                continue
            meta = self.group_meta.get(grp)
            if not meta:
                continue
            seen_grp.add(grp)
            out.append({
                "group": grp,
                "name": meta["name"],
                "quality": int(meta.get("quality") or 3),
                "major": meta.get("major"),
                "score": round(float(sc), 3),
            })
        return out

    def category_name(self, cid: str) -> str:
        meta = self.meta_by_id.get(cid)
        return str(meta.get("name") or cid) if meta else cid

    def _rail_glow_candidates(self, frame: np.ndarray) -> tuple[int, list[tuple[np.ndarray, int, float, float]]]:
        """Collect sorted left-rail major-tab golden highlight block candidates."""
        if frame is None:
            return 0, []
        h, _w = frame.shape[:2]
        y_end = min(max(RAIL_TOP_Y + 40, h - 24), RAIL_MAJOR_MAX_Y)
        strip = frame[RAIL_TOP_Y:y_end, RAIL_GLOW_X0:RAIL_GLOW_X1]
        if strip.size == 0:
            return 0, []
        r = strip[:, :, 2].astype(np.int32)
        b = strip[:, :, 0].astype(np.int32)
        glow_rows = np.where(((r > 145) & ((r - b) > 22)).sum(axis=1) >= 20)[0] + RAIL_TOP_Y
        if len(glow_rows) < 16:
            return int(len(glow_rows)), []

        breaks = np.where(np.diff(glow_rows) > 8)[0]
        candidates: list[tuple[np.ndarray, int, float, float]] = []
        for seg in np.split(glow_rows, breaks + 1):
            if len(seg) < 16:
                continue
            yc = int(round(float(np.median(seg))))
            box = frame[max(0, yc - 34):min(h, yc + 34), RAIL_GLOW_X0:RAIL_GLOW_X1]
            if box.size == 0:
                continue
            box_r = box[:, :, 2].astype(np.int32)
            box_b = box[:, :, 0].astype(np.int32)
            warm_frac = float(((box_r > 145) & ((box_r - box_b) > 22)).mean())
            if warm_frac < 0.25:
                continue
            bright_warm = float(((box_r > 180) & ((box_r - box_b) > 30)).mean())
            candidates.append((seg, yc, warm_frac, bright_warm))
        candidates.sort(key=lambda item: (len(item[0]) > 120, -item[2], -item[3], -len(item[0])))
        return int(len(glow_rows)), candidates

    def _detect_active_major(self, frame: np.ndarray) -> tuple[str | None, int | None, float]:
        """Locate the glowing selected major-tab slot (T_UI_common_btn_tab_04_s, 48x48 icon)."""
        if frame is None:
            return None, None, -1.0
        h, w = frame.shape[:2]
        _glow_count, candidates = self._rail_glow_candidates(frame)
        if not candidates:
            return None, None, -1.0
        x_lo = max(0, RAIL_X0 - 2)
        x_hi = min(w - RAIL_SIZE, RAIL_X0 + 3)
        if x_hi <= x_lo or self._major_mat.shape[0] == 0:
            return None, candidates[0][1], -1.0
        strip_x1 = (x_hi - 1) + RAIL_SIZE
        gray_strip = cv2.cvtColor(frame[:, x_lo:strip_x1], cv2.COLOR_BGR2GRAY).astype(np.float32)
        major_mat_t = self._major_mat.T

        fallback_yc = candidates[0][1]
        fallback_sc = -1.0
        best_hit: tuple[tuple[int, float, float, float], str, int, float] | None = None
        for seg, yc, wf, bw in candidates[:6]:
            y_lo = max(0, yc - 38)
            y_hi = min(h - RAIL_SIZE, yc - 20)
            if y_hi <= y_lo:
                continue
            last_y0 = y_lo + ((y_hi - 1 - y_lo) // 2) * 2
            sub = gray_strip[y_lo:last_y0 + RAIL_SIZE, :]
            windows = np.lib.stride_tricks.sliding_window_view(sub, (RAIL_SIZE, RAIL_SIZE))[::2, :]
            patches = windows.reshape(-1, RAIL_SIZE * RAIL_SIZE)
            p = patches - patches.mean(axis=1, keepdims=True)
            norms = np.sqrt(np.einsum("ij,ij->i", p, p))
            valid = norms >= 1e-6
            if not np.any(valid):
                continue
            pn = p[valid] / norms[valid, None]
            scores = pn @ major_mat_t
            max_per_tmpl = scores.max(axis=0)
            best_by_cid: dict[str, float] = {}
            for cid, sc_val in zip(self._major_cids, max_per_tmpl):
                sc = float(sc_val)
                if sc > best_by_cid.get(cid, -1.0):
                    best_by_cid[cid] = sc
            if not best_by_cid:
                continue
            ranked = sorted(best_by_cid.items(), key=lambda kv: -kv[1])
            top1_id, top1_sc = ranked[0]
            top2_sc = ranked[1][1] if len(ranked) > 1 else -1.0
            if top1_sc > fallback_sc:
                fallback_sc = top1_sc
                fallback_yc = yc
            if top1_sc >= 0.62 and (top1_sc - top2_sc) >= 0.06:
                rank_key = (
                    1 if len(seg) <= 120 else 0,
                    round(float(wf), 3),
                    round(float(bw), 3),
                    top1_sc,
                )
                if best_hit is None or rank_key > best_hit[0]:
                    best_hit = (rank_key, top1_id, yc, top1_sc)
        if best_hit is not None:
            return best_hit[1], best_hit[2], best_hit[3]
        return None, fallback_yc, fallback_sc

    def _minor_glow_candidates(
        self,
        frame: np.ndarray,
        y_start: int,
        y_end: int,
    ) -> list[tuple[int, float, float]]:
        """Locate accessory minor highlight bands (T_UI_common_btn_tab_05_s bottom warm crescent)."""
        h, _w = frame.shape[:2]
        y0 = max(RAIL_TOP_Y - 10, int(y_start))
        y1 = min(h - RAIL_MINOR_BOTTOM_MARGIN, int(y_end))
        if y1 - y0 < 32:
            return []
        strip = frame[y0:y1, RAIL_GLOW_X0:RAIL_GLOW_X1]
        if strip.size == 0:
            return []
        r = strip[:, :, 2].astype(np.int32)
        b = strip[:, :, 0].astype(np.int32)
        glow_rows = np.where(((r > 145) & ((r - b) > 22)).sum(axis=1) >= 16)[0] + y0
        if len(glow_rows) < 8:
            return []

        breaks = np.where(np.diff(glow_rows) > 8)[0]
        candidates: list[tuple[int, float, float]] = []
        for seg in np.split(glow_rows, breaks + 1):
            if len(seg) < 8:
                continue
            if len(seg) <= 80:
                glow_yc = int(round(float(np.median(seg))))
                box = frame[max(0, glow_yc - 14):min(h, glow_yc + 14), RAIL_GLOW_X0 + 4:RAIL_GLOW_X1 - 4]
                if box.size == 0:
                    continue
                br = box[:, :, 2].astype(np.int32)
                bb = box[:, :, 0].astype(np.int32)
                wf = float(((br > 145) & ((br - bb) > 22)).mean())
                if wf < 0.30:
                    continue
                bw = float(((br > 180) & ((br - bb) > 30)).mean())
                candidates.append((glow_yc, wf, bw))
            else:
                s0, s1 = int(seg[0]), int(seg[-1]) + 1
                sub = frame[s0:s1, RAIL_GLOW_X0 + 4:RAIL_GLOW_X1 - 4].astype(np.float32)
                if sub.shape[0] < 22 or sub.shape[1] < 24:
                    continue
                side = np.concatenate([sub[:, :10, :], sub[:, -10:, :]], axis=1)
                row_luma = side[:, :, 2] * 0.5 + side[:, :, 1] * 0.35 + side[:, :, 0] * 0.15
                row_sig = np.median(row_luma, axis=1)
                excess = np.maximum(0.0, row_sig - float(np.median(row_sig)))
                kernel = np.ones(14, dtype=np.float32) / 14.0
                conv = np.convolve(excess, kernel, mode="same").copy()
                for _ in range(3):
                    peak_idx = int(np.argmax(conv))
                    peak_val = float(conv[peak_idx])
                    if peak_val < 3.5:
                        break
                    candidates.append((s0 + peak_idx, 0.45, peak_val / 50.0))
                    lo = max(0, peak_idx - 48)
                    hi = min(len(conv), peak_idx + 49)
                    conv[lo:hi] = 0.0
        candidates.sort(key=lambda item: (-item[1], -item[2]))
        return candidates

    def _minor_frame_candidates(
        self,
        frame: np.ndarray,
        y_start: int,
        y_end: int,
    ) -> list[tuple[int, int, float]]:
        """Fallback locator for T_UI_common_btn_tab_05_s using symmetric left/right box borders."""
        h, w = frame.shape[:2]
        if w < 128:
            return []
        y0 = max(RAIL_TOP_Y - 10, int(y_start))
        y1 = min(h - RAIL_MINOR_BOTTOM_MARGIN, int(y_end))
        if y1 - y0 < 36:
            return []

        def _wluma(patch: np.ndarray) -> np.ndarray:
            p = patch.astype(np.float32)
            return p[:, :, 2] * 0.55 + p[:, :, 1] * 0.30 + p[:, :, 0] * 0.15

        left_edge = _wluma(frame[y0:y1, 55:62]).max(axis=1)
        left_bg = np.median(_wluma(frame[y0:y1, 44:50]), axis=1)
        right_edge = _wluma(frame[y0:y1, 110:117]).max(axis=1)
        right_bg = np.median(_wluma(frame[y0:y1, 122:128]), axis=1)
        pair_excess = np.minimum(left_edge - left_bg, right_edge - right_bg)

        rows = np.where(pair_excess >= 16.0)[0] + y0
        if len(rows) < 20:
            return []
        breaks = np.where(np.diff(rows) > 6)[0]
        candidates: list[tuple[int, int, float]] = []
        for seg in np.split(rows, breaks + 1):
            if len(seg) < 20 or len(seg) > 76:
                continue
            seg_top, seg_bot = int(seg[0]), int(seg[-1])
            strength = float(np.median(pair_excess[seg - y0]))
            if strength < 20.0:
                continue
            candidates.append((seg_top, seg_bot, strength))
        candidates.sort(key=lambda item: -item[2])
        return candidates

    def _classify_minor_window(
        self,
        gray: np.ndarray,
        y_lo: int,
        y_hi: int,
        *,
        x_offset: int = 0,
        frame_width: int | None = None,
    ) -> tuple[str | None, int | None, float, float]:
        """Run detrended 39x39 NCC across [y_lo, y_hi] and return (top1_id, icon_yc, top1_sc, top2_sc)."""
        h, w_local = gray.shape[:2]
        w = w_local if frame_width is None else int(frame_width)
        y_lo = max(0, int(y_lo))
        y_hi = min(h - RAIL_MINOR_SIZE, int(y_hi))
        if y_hi < y_lo or self._minor_mat.shape[0] == 0:
            return None, None, -1.0, -1.0
        x_lo = max(0, RAIL_MINOR_X0 - 3)
        x_hi = min(w - RAIL_MINOR_SIZE, RAIL_MINOR_X0 + 4)
        if x_hi <= x_lo:
            return None, None, -1.0, -1.0
        local_x0 = x_lo - x_offset
        local_x1 = (x_hi - 1 - x_offset) + RAIL_MINOR_SIZE
        if local_x0 < 0 or local_x1 > w_local:
            return None, None, -1.0, -1.0
        y_coords = np.arange(y_lo, y_hi + 1, 2, dtype=np.int32)
        if y_coords.size == 0:
            return None, None, -1.0, -1.0
        sub = gray[y_lo:int(y_coords[-1]) + RAIL_MINOR_SIZE, local_x0:local_x1]
        windows = np.lib.stride_tricks.sliding_window_view(
            sub, (RAIL_MINOR_SIZE, RAIL_MINOR_SIZE)
        )[::2, :]
        ny, nx = windows.shape[0], windows.shape[1]
        # Exact 25th percentile across 39 columns: index 0.25 * 38 = 9.5 -> mean of 9th and 10th smallest.
        part = np.partition(windows, (9, 10), axis=3)
        q25 = 0.5 * (part[..., 9:10] + part[..., 10:11])
        detrend = (windows - q25).reshape(ny * nx, RAIL_MINOR_SIZE * RAIL_MINOR_SIZE)
        p = detrend - detrend.mean(axis=1, keepdims=True)
        norms = np.sqrt(np.einsum("ij,ij->i", p, p))
        valid_idx = np.flatnonzero(norms >= 1e-6)
        if valid_idx.size == 0:
            return None, None, -1.0, -1.0
        pn = p[valid_idx] / norms[valid_idx, None]
        scores = pn @ self._minor_mat.T
        best_pos = np.argmax(scores, axis=0)
        best_vals = scores[best_pos, np.arange(scores.shape[1])]
        best_by_cid: dict[str, float] = {}
        best_y0_by_cid: dict[str, int] = {}
        for t_idx, cid in enumerate(self._minor_cids):
            sc = float(best_vals[t_idx])
            if sc > best_by_cid.get(cid, -1.0):
                best_by_cid[cid] = sc
                flat_i = int(valid_idx[int(best_pos[t_idx])])
                best_y0_by_cid[cid] = int(y_coords[flat_i // nx])
        if not best_by_cid:
            return None, None, -1.0, -1.0
        ranked = sorted(best_by_cid.items(), key=lambda kv: -kv[1])
        top1_id, top1_sc = ranked[0]
        top2_sc = ranked[1][1] if len(ranked) > 1 else -1.0
        icon_yc = best_y0_by_cid[top1_id] + RAIL_MINOR_SIZE // 2
        return top1_id, icon_yc, top1_sc, top2_sc

    def _detect_active_minor(
        self,
        frame: np.ndarray,
        y_start: int,
        y_end: int,
    ) -> tuple[str | None, int | None, float]:
        """Classify the active 0.8x accessory minor sub-slot inside [y_start, y_end]."""
        if frame is None or not self.minor_templates:
            return None, None, -1.0
        h, w = frame.shape[:2]
        x_lo = max(0, RAIL_MINOR_X0 - 3)
        x_hi = min(w - RAIL_MINOR_SIZE, RAIL_MINOR_X0 + 4)
        if x_hi <= x_lo:
            return None, None, -1.0
        strip_x1 = (x_hi - 1) + RAIL_MINOR_SIZE
        gray_strip = cv2.cvtColor(frame[:, x_lo:strip_x1], cv2.COLOR_BGR2GRAY).astype(np.float32)

        candidates = self._minor_glow_candidates(frame, y_start, y_end)
        best_hit: tuple[tuple[float, float, float], str, int, float] | None = None
        fallback_yc: int | None = None
        fallback_sc = -1.0
        for glow_yc, wf, bw in candidates[:4]:
            top1_id, icon_yc, top1_sc, top2_sc = self._classify_minor_window(
                gray_strip,
                glow_yc - 44,
                glow_yc - 22,
                x_offset=x_lo,
                frame_width=w,
            )
            if top1_id is None or icon_yc is None:
                continue
            if top1_sc > fallback_sc:
                fallback_sc = top1_sc
                fallback_yc = icon_yc
            if top1_sc >= 0.56 and (top1_sc - top2_sc) >= 0.08:
                rank_key = (round(float(wf), 3), round(float(bw), 3), top1_sc)
                if best_hit is None or rank_key > best_hit[0]:
                    best_hit = (rank_key, top1_id, icon_yc, top1_sc)
        if best_hit is not None:
            return best_hit[1], best_hit[2], best_hit[3]

        frame_cands = self._minor_frame_candidates(frame, y_start, y_end)
        best_frame_hit: tuple[tuple[float, float], str, int, float] | None = None
        for seg_top, seg_bot, strength in frame_cands[:3]:
            y_lo = max(0, seg_top - 4)
            y_hi = min(h - RAIL_MINOR_SIZE, max(seg_top + 20, seg_bot - 26))
            top1_id, icon_yc, top1_sc, top2_sc = self._classify_minor_window(
                gray_strip, y_lo, y_hi, x_offset=x_lo, frame_width=w
            )
            if top1_id is None or icon_yc is None:
                continue
            if top1_sc > fallback_sc:
                fallback_sc = top1_sc
                fallback_yc = icon_yc
            if top1_sc >= 0.56 and (top1_sc - top2_sc) >= 0.08:
                rank_key = (round(float(strength), 2), top1_sc)
                if best_frame_hit is None or rank_key > best_frame_hit[0]:
                    best_frame_hit = (rank_key, top1_id, icon_yc, top1_sc)
        if best_frame_hit is not None:
            return best_frame_hit[1], best_frame_hit[2], best_frame_hit[3]
        return None, fallback_yc, fallback_sc

    def detect_active_category(self, frame: np.ndarray) -> tuple[str | None, int | None, float]:
        """Locate the active left-rail category, resolving '饰品' to its selected minor subcategory."""
        if frame is None:
            return None, None, -1.0
        h, _w = frame.shape[:2]
        major_cid, major_yc, major_sc = self._detect_active_major(frame)
        if major_cid is not None and major_cid != "acc":
            return major_cid, major_yc, major_sc
        if major_cid == "acc" and major_yc is not None:
            minor_cid, minor_yc, minor_sc = self._detect_active_minor(
                frame,
                major_yc + RAIL_MINOR_BAND_TOP_OFFSET,
                min(h - RAIL_MINOR_BOTTOM_MARGIN, major_yc + RAIL_MINOR_BAND_TOP_OFFSET + RAIL_MINOR_BAND_HEIGHT),
            )
            if minor_cid is not None:
                return minor_cid, minor_yc, minor_sc
            return "acc", major_yc, major_sc
        minor_cid, minor_yc, minor_sc = self._detect_active_minor(
            frame,
            RAIL_TOP_Y,
            min(h - RAIL_MINOR_BOTTOM_MARGIN, RAIL_MAX_Y),
        )
        if minor_cid is not None:
            return minor_cid, minor_yc, minor_sc
        return None, major_yc, major_sc

    def debug_active_category(self, frame: np.ndarray | None) -> dict:
        """Return JSON-safe rail detection metrics for incomplete-scan diagnostics."""
        if frame is None:
            return {
                "frame_shape": None,
                "glow_rows_count": 0,
                "candidates": [],
                "minor_candidates": [],
                "detected_cid": None,
                "detected_yc": None,
                "detected_score": -1.0,
            }
        h = int(frame.shape[0])
        glow_count, candidates = self._rail_glow_candidates(frame)
        major_cid, major_yc, _major_sc = self._detect_active_major(frame)
        if major_cid == "acc" and major_yc is not None:
            minor_y0 = major_yc + RAIL_MINOR_BAND_TOP_OFFSET
            minor_y1 = min(h - RAIL_MINOR_BOTTOM_MARGIN, minor_y0 + RAIL_MINOR_BAND_HEIGHT)
            minor_cands = self._minor_glow_candidates(frame, minor_y0, minor_y1)
            minor_frame_cands = self._minor_frame_candidates(frame, minor_y0, minor_y1)
        else:
            minor_cands = []
            minor_frame_cands = []
        cid, yc, sc = self.detect_active_category(frame)
        return {
            "frame_shape": [h, int(frame.shape[1])],
            "glow_rows_count": glow_count,
            "candidates": [
                {
                    "yc": int(cand_yc),
                    "len": int(len(seg)),
                    "warm_frac": round(float(wf), 3),
                    "bright_warm": round(float(bw), 3),
                }
                for seg, cand_yc, wf, bw in candidates[:6]
            ],
            "minor_candidates": [
                {
                    "glow_yc": int(gyc),
                    "warm_frac": round(float(wf), 3),
                    "bright_warm": round(float(bw), 3),
                }
                for gyc, wf, bw in minor_cands[:4]
            ],
            "minor_frame_candidates": [
                {
                    "top": int(seg_top),
                    "bot": int(seg_bot),
                    "strength": round(float(strength), 2),
                }
                for seg_top, seg_bot, strength in minor_frame_cands[:3]
            ],
            "detected_cid": cid,
            "detected_yc": int(yc) if yc is not None else None,
            "detected_score": round(float(sc), 4),
        }


@lru_cache(maxsize=2)
def load_rejuvenate_model(scoring_version: str = "") -> RejuvenateModel:
    from data_paths import data_path
    _crafting, scoring = load_wardrobe_catalogs()
    return RejuvenateModel(data_path("resource/model/rejuvenate"), scoring)


class RenewalRailNavigator:
    """Navigates the left category rail (reset to top, step down, and accessory sub-list handling)."""

    def __init__(self, rt, model: RejuvenateModel):
        self.rt = rt
        self.model = model

    def reset_rail_top(self) -> tuple[np.ndarray | None, str | None, int | None]:
        frame = self.rt.capture()
        if frame is None:
            for _ in range(12):
                if self.rt.stopped or not self.rt.pause(0.35):
                    return None, None, None
                self.rt.invalidate_frame()
                frame = self.rt.capture()
                if frame is not None:
                    break
        for _ in range(26):
            if self.rt.stopped or frame is None:
                return None, None, None
            cid, yc, _sc = self.model.detect_active_category(frame)
            if cid == "299":
                return frame, cid, yc
            self.rt.key(87, delay=0.25)  # VK_W
            after = self.rt.capture()
            if after is not None:
                diff_y1 = min(
                    frame.shape[0] - RAIL_MINOR_BOTTOM_MARGIN,
                    after.shape[0] - RAIL_MINOR_BOTTOM_MARGIN,
                    1150,
                )
                if diff_y1 > RAIL_TOP_Y + 40:
                    rail_diff = float(np.mean(cv2.absdiff(
                        frame[RAIL_TOP_Y:diff_y1, RAIL_GLOW_X0:RAIL_GLOW_X1],
                        after[RAIL_TOP_Y:diff_y1, RAIL_GLOW_X0:RAIL_GLOW_X1],
                    )))
                    if rail_diff < 1.0 and cid is not None and cid != "acc":
                        break
            frame = after
        self.rt.action("Click", target=RAIL_TOP_SLOT)
        self.rt.pause(0.3)
        frame = self.rt.capture()
        cid, yc, _sc = self.model.detect_active_category(frame)
        return frame, cid, yc

    def step_rail_down(
        self,
        prev_frame: np.ndarray,
        prev_cid: str | None,
        prev_yc: int | None,
        *,
        same_grid_fn: Callable[[np.ndarray, np.ndarray], bool],
    ) -> tuple[np.ndarray | None, str | None, int | None, bool]:
        """Step one slot down the left category rail using [S] hotkey with click fallback."""
        if prev_frame is None or self.rt.stopped:
            return None, None, None, False
        self.rt.key(83, delay=0.22)  # VK_S
        after = self.rt.capture()
        if after is not None:
            cid, yc, _sc = self.model.detect_active_category(after)
            if cid is not None and cid != "acc" and cid != prev_cid:
                return after, cid, yc, True
            for wait_s in (0.16, 0.18, 0.20):
                if not self.rt.pause(wait_s):
                    return None, None, None, False
                after_retry = self.rt.capture()
                if after_retry is None:
                    break
                after = after_retry
                cid, yc, _sc = self.model.detect_active_category(after_retry)
                if cid is not None and cid != "acc" and cid != prev_cid:
                    return after_retry, cid, yc, True
            if cid == "acc" and prev_cid != "acc":
                return after, cid, yc, True

        if prev_yc is not None and prev_cid != "acc":
            try:
                safe_min_y, safe_max_y = safe_capture_y_range(
                    window_hwnd(self.rt),
                    prev_frame.shape[0],
                    capture_width=prev_frame.shape[1],
                    margin_px=8,
                )
            except OSError:
                safe_min_y, safe_max_y = 0, prev_frame.shape[0]
            pitch = 60 if prev_cid in ACCESSORY_PARTS else 70
            cand_y = min(prev_frame.shape[0] - 32, safe_max_y - 12, prev_yc + pitch)
            if cand_y >= safe_min_y + 12 and cand_y > prev_yc + 18:
                self.rt.action("Click", target=[RAIL_CENTER_X, cand_y])
                self.rt.pause(0.28)
                after2 = self.rt.capture()
                if after2 is not None:
                    cid2, yc2, _sc2 = self.model.detect_active_category(after2)
                    if cid2 is not None and cid2 != "acc" and cid2 != prev_cid:
                        return after2, cid2, yc2, True
                    if not same_grid_fn(prev_frame, after2):
                        for wait_s in (0.16, 0.20, 0.24):
                            if not self.rt.pause(wait_s):
                                return None, None, None, False
                            retry2 = self.rt.capture()
                            if retry2 is None:
                                break
                            after2 = retry2
                            cid2, yc2, _sc2 = self.model.detect_active_category(retry2)
                            if cid2 is not None and cid2 != "acc" and cid2 != prev_cid:
                                return retry2, cid2, yc2, True
                        return after2, cid2, yc2, True
        return (after if after is not None else prev_frame), prev_cid, prev_yc, False

    def scroll_accessory_sublist_down(self, acc_yc: int, frame: np.ndarray) -> np.ndarray | None:
        """Scroll X6ScrollBox_0 down slightly to bring a bottom-clipped active minor into view."""
        try:
            safe_min_y, safe_max_y = safe_capture_y_range(
                window_hwnd(self.rt),
                frame.shape[0],
                capture_width=frame.shape[1],
                margin_px=8,
            )
        except OSError:
            safe_min_y, safe_max_y = 0, frame.shape[0]
        target_y = min(frame.shape[0] - 60, safe_max_y - 24, acc_yc + 180)
        if target_y < max(safe_min_y + 12, acc_yc + 50):
            return None
        return scroll_and_park(
            self.rt,
            ACC_SUBLIST_NUDGE_DY,
            ACC_SUBLIST_SCROLL_PROFILE,
            target=[RAIL_CENTER_X, target_y],
            capture=True,
        )

    def resolve_accessory_header(
        self,
        frame: np.ndarray,
        yc: int | None,
        *,
        in_accessory_sublist: bool,
        acc_expand_retries: int,
    ) -> tuple[np.ndarray | None, str | None, int | None, int, bool]:
        """Try to resolve the 'acc' parent highlight to its active accessory minor subcategory.

        Returns ``(frame, cid, yc, new_retries, handled)`` where ``handled=False`` means
        the caller should fall through to stepping down the rail.
        """
        if acc_expand_retries == 0:
            if self.rt.pause(0.3):
                nxt = self.rt.capture()
                cid, new_yc, _sc = self.model.detect_active_category(nxt)
                return nxt, cid, new_yc, 1, True
            return frame, "acc", yc, 1, False
        if in_accessory_sublist:
            if yc is not None and acc_expand_retries < 3:
                scrolled = self.scroll_accessory_sublist_down(yc, frame)
                nxt = scrolled if scrolled is not None else frame
                cid, new_yc, _sc = self.model.detect_active_category(nxt)
                return nxt, cid, new_yc, acc_expand_retries + 1, True
            return frame, "acc", yc, acc_expand_retries, False
        if yc is not None and acc_expand_retries == 1:
            self.rt.action("Click", target=[RAIL_CENTER_X, yc])
            self.rt.pause(0.35)
            nxt = self.rt.capture()
            cid, new_yc, _sc = self.model.detect_active_category(nxt)
            return nxt, cid, new_yc, 2, True
        if yc is not None and acc_expand_retries == 2:
            slot1_y = min(frame.shape[0] - 32, yc + 95)
            self.rt.action("Click", target=[RAIL_CENTER_X, slot1_y])
            self.rt.pause(0.35)
            nxt = self.rt.capture()
            cid, new_yc, _sc = self.model.detect_active_category(nxt)
            return nxt, cid, new_yc, 3, True
        return frame, "acc", yc, acc_expand_retries, False
