"""Unified parameterized material route planner for Gingerbread and AOE gathering suits."""
from __future__ import annotations

import math

import numpy as np

from .material_route_catalog import (
    AnchorCluster,
    GatherSuitSpec,
    GeneratedRoutePlan,
    M_PER_MAP_PX,
    MaterialPoint,
    SpireCheckpoint,
    _deduplicate_wait_points,
    _micro_cluster_key,
    _point_in_suit_range,
)


def _trim_trailing_waypoints(waypoints: list[dict], walk_m: float, action_name: str) -> tuple[list[dict], float]:
    """Drop zero-yield trailing walk waypoints after the final action stop."""
    last_idx = max(
        (i for i, wp in enumerate(waypoints) if wp.get("action") == action_name),
        default=len(waypoints) - 1,
    )
    if last_idx < len(waypoints) - 1:
        waypoints = waypoints[: last_idx + 1]
        walk_m = (
            sum(
                math.hypot(waypoints[i + 1]["x"] - waypoints[i]["x"], waypoints[i + 1]["y"] - waypoints[i]["y"])
                for i in range(len(waypoints) - 1)
            )
            * M_PER_MAP_PX
        )
    return waypoints, walk_m


def _build_base_waypoints(
    spire: SpireCheckpoint,
    selected_anchors: list[AnchorCluster],
    path_segments: list[list[tuple[float, float, float, bool]]],
) -> tuple[list[dict], list[float], list[int]]:
    """Build the initial waypoint chain starting at the Warp Spire landing zone."""
    waypoints: list[dict] = [
        {
            "x": round(spire.x, 2),
            "y": round(spire.y, 2),
            "radius": 8.5,
            "jump": False,
            "action": "",
            "params": {},
        }
    ]
    wp_z: list[float] = [spire.z]
    anchor_wp_indices: list[int] = []

    for anc_i, (_, seg) in enumerate(zip(selected_anchors, path_segments)):
        if (
            anc_i == 0
            and len(seg) == 1
            and math.hypot(seg[0][0] - spire.x, seg[0][1] - spire.y) * M_PER_MAP_PX <= 3.0
        ):
            waypoints[0]["x"] = round(seg[0][0], 2)
            waypoints[0]["y"] = round(seg[0][1], 2)
            waypoints[0]["radius"] = 8.5
            wp_z[0] = seg[0][2]
            anchor_wp_indices.append(0)
            continue
        for idx, (px, py, pz, jmp) in enumerate(seg):
            is_anchor = idx == len(seg) - 1
            waypoints.append(
                {
                    "x": round(px, 2),
                    "y": round(py, 2),
                    "radius": 3.2 if is_anchor else 2.8,
                    "jump": bool(jmp),
                    "action": "",
                    "params": {},
                }
            )
            wp_z.append(pz)
            if is_anchor:
                anchor_wp_indices.append(len(waypoints) - 1)
    return waypoints, wp_z, anchor_wp_indices


class MaterialRoutePlannerMixin:
    """Unified anchor clustering, A* greedy ordering, and route assembly mixin."""

    def _filter_local_points(
        self,
        spire: SpireCheckpoint,
        map_points: list[MaterialPoint],
        *,
        target_cids: set[str] | None,
        suit: GatherSuitSpec | None,
        max_spire_dist_px: float,
    ) -> tuple[list[MaterialPoint], list[bool], list[int]]:
        tgrid = self.grid(spire.map_id)
        spire_gz = tgrid.elevation(spire.x, spire.y, default=spire.z)
        spire_on_ground = math.isnan(spire_gz) or abs(spire.z - spire_gz) <= 6.5
        if suit is None:
            max_ground_dz = min(5.2, self.spec.max_dz_m + 0.4)
            z_lim_ground, z_lim_elev, slp_lim = 38.0, 18.0, 45.0
            obs_dz_lim = 1.2
        else:
            max_ground_dz = min(max(6.5, suit.max_dz_m + 1.0), 22.0)
            z_lim_ground, z_lim_elev, slp_lim = 45.0, 22.0, 46.0
            obs_dz_lim = 1.5

        raw_local: list[tuple[MaterialPoint, bool]] = []
        for p in map_points:
            if suit is not None and p.kind not in suit.kinds:
                continue
            if math.hypot(p.x - spire.x, p.y - spire.y) > max_spire_dist_px:
                continue
            pgz = tgrid.elevation(p.x, p.y, default=p.z)
            has_terrain_z = not math.isnan(pgz)
            if spire_on_ground:
                if has_terrain_z and abs(p.z - pgz) > max_ground_dz:
                    continue
                if abs(p.z - spire.z) > z_lim_ground:
                    continue
            elif abs(p.z - spire.z) > z_lim_elev:
                continue

            steep_or_water = False
            if has_terrain_z and (suit is not None or p.kind != "fish"):
                slp = tgrid.slope(p.x, p.y)
                in_water = tgrid.is_water(p.x, p.y)
                obs_cliff = tgrid.is_obstacle(p.x, p.y) and slp >= 40.0 and abs(p.z - pgz) >= obs_dz_lim
                if in_water or slp >= slp_lim or obs_cliff:
                    steep_or_water = True
                    skip_bad = (target_cids is None or in_water) if suit is None else (
                        suit.safe_radius_m <= 16.0 and (target_cids is None or in_water)
                    )
                    if skip_bad:
                        continue
                elif slp >= 35.0:
                    steep_or_water = True
            raw_local.append((p, steep_or_water))

        if not raw_local:
            return [], [], []

        cluster_counts: dict[tuple, int] = {}
        local_points: list[MaterialPoint] = []
        local_steep: list[bool] = []
        local_rank: list[int] = []
        for p, is_steep in raw_local:
            ckey = _micro_cluster_key(p)
            rank = cluster_counts.get(ckey, 0)
            if suit is None and p.kind == "fish" and rank >= 1:
                continue
            if rank >= 2 and (target_cids is None or p.catalog_id not in target_cids):
                continue
            cluster_counts[ckey] = rank + 1
            local_points.append(p)
            local_steep.append(is_steep)
            local_rank.append(rank)
        return local_points, local_steep, local_rank

    def _build_anchors_around_spire_unified(
        self,
        spire: SpireCheckpoint,
        map_points: list[MaterialPoint],
        *,
        target_cids: set[str] | None,
        kind_weights: dict[str, float] | None = None,
        suit: GatherSuitSpec | None = None,
        max_spire_dist_px: float = 210.0,
    ) -> tuple[list[AnchorCluster], list[MaterialPoint]]:
        """Build non-overlapping walkable anchors for either Gingerbread or an AOE GatherSuitSpec."""
        local_points, local_steep, local_rank = self._filter_local_points(
            spire,
            map_points,
            target_cids=target_cids,
            suit=suit,
            max_spire_dist_px=max_spire_dist_px,
        )
        if not local_points:
            return [], []

        tgrid = self.grid(spire.map_id)
        weights_map = kind_weights or {"plant": 1.0, "insect": 1.5, "animal": 1.8, "fish": 2.0}
        n_pts = len(local_points)
        px_arr = np.array([p.x for p in local_points], dtype=np.float32)
        py_arr = np.array([p.y for p in local_points], dtype=np.float32)
        pz_arr = np.array([p.z for p in local_points], dtype=np.float32)
        is_tgt_arr = np.array(
            [True if target_cids is None else (p.catalog_id in target_cids) for p in local_points],
            dtype=bool,
        )

        if suit is None:
            def _gb_w(pt: MaterialPoint, rk: int, stp: bool) -> float:
                sf = 1.0 if rk == 0 else (0.40 if rk == 1 else (0.15 if rk == 2 else 0.0))
                tf = 0.35 if stp else 1.0
                if target_cids is not None:
                    base = 10.0 if pt.catalog_id in target_cids else 0.15
                    return base * tf * (sf if pt.catalog_id not in target_cids or rk < 2 else 0.10)
                return weights_map.get(pt.kind, 1.0) * sf * tf

            w_arr = np.array(
                [_gb_w(p, rk, stp) for p, rk, stp in zip(local_points, local_rank, local_steep)],
                dtype=np.float32,
            )
            srv_arr = np.array(
                [
                    (
                        1.0 if p.kind == "plant" else (
                            self.spec.insect_s if p.kind == "insect" else (
                                self.spec.animal_s if p.kind == "animal" else self.spec.fish_s
                            )
                        )
                    ) if rk < 2 else 0.0
                    for p, rk in zip(local_points, local_rank)
                ],
                dtype=np.float32,
            )
            r_m = self.spec.safe_radius_m
            max_dz = self.spec.max_dz_m
            min_sep_m = self.spec.min_anchor_sep_m
            claim_r_m = min(self.spec.aura_radius_m - 0.4, r_m + 0.5)
            shape = "sphere3d"
            max_anchor_count = 24
        else:
            w_arr = np.array(
                [
                    (10.0 if (target_cids is not None and p.catalog_id in target_cids) else (0.15 if target_cids is not None else 1.0))
                    * (1.0 if rk == 0 else (0.45 if rk == 1 else 0.15))
                    * (0.45 if stp else 1.0)
                    for p, rk, stp in zip(local_points, local_rank, local_steep)
                ],
                dtype=np.float32,
            )
            srv_arr = None
            r_m = suit.safe_radius_m
            max_dz = suit.max_dz_m
            min_sep_m = suit.min_anchor_sep_m
            claim_r_m = min(suit.aura_radius_m - 0.4, r_m + 0.5)
            shape = suit.shape
            max_anchor_count = 26

        cand_idx = np.where(is_tgt_arr)[0]
        if len(cand_idx) == 0:
            return [], []
        tx, ty, tz = px_arr[cand_idx], py_arr[cand_idx], pz_arr[cand_idx]
        cx_list, cy_list, cz_list = list(tx), list(ty), list(tz)

        if len(cand_idx) <= 320:
            tdx_m = np.abs(tx[:, None] - tx[None, :]) * M_PER_MAP_PX
            tdy_m = np.abs(ty[:, None] - ty[None, :]) * M_PER_MAP_PX
            tdz_m = np.abs(tz[:, None] - tz[None, :])
            if shape == "cube3d":
                pair_d = np.maximum(tdx_m, tdy_m)
            elif shape == "cyl2d":
                pair_d = np.hypot(tdx_m, tdy_m)
            else:
                pair_d = np.sqrt(tdx_m * tdx_m + tdy_m * tdy_m + tdz_m * tdz_m)
            iu, ju = np.triu_indices(len(cand_idx), k=1)
            pair_cap = 750 if suit is None else 700
            pair_r_mult = 2.0 if suit is None else 1.95
            pair_dz_mult = 1.4 if suit is None else 1.35
            pair_mask = (pair_d[iu, ju] <= r_m * pair_r_mult) & (tdz_m[iu, ju] <= max_dz * pair_dz_mult)
            for idx_p in np.where(pair_mask)[0][:pair_cap]:
                ii, jj = int(iu[idx_p]), int(ju[idx_p])
                cx_list.append((tx[ii] + tx[jj]) * 0.5)
                cy_list.append((ty[ii] + ty[jj]) * 0.5)
                cz_list.append((tz[ii] + tz[jj]) * 0.5)
            rad_choices = (r_m, r_m * 1.38) if suit is None else (r_m * 1.15,)
            for rad_c in rad_choices:
                nb_mat = (pair_d <= rad_c) & (tdz_m <= max_dz)
                for ii in range(len(cand_idx)):
                    nbs = np.where(nb_mat[ii])[0]
                    if len(nbs) >= 3:
                        cx_list.append(float(np.mean(tx[nbs])))
                        cy_list.append(float(np.mean(ty[nbs])))
                        cz_list.append(float(np.mean(tz[nbs])))

        cx_arr = np.array(cx_list, dtype=np.float32)
        cy_arr = np.array(cy_list, dtype=np.float32)
        cz_arr = np.array(cz_list, dtype=np.float32)
        dx_m = np.abs(px_arr[:, None] - cx_arr[None, :]) * M_PER_MAP_PX
        dy_m = np.abs(py_arr[:, None] - cy_arr[None, :]) * M_PER_MAP_PX
        dz_m = np.abs(pz_arr[:, None] - cz_arr[None, :])
        if shape == "cube3d":
            cover_mat = (dx_m <= r_m) & (dy_m <= r_m) & (dz_m <= max_dz)
        elif shape == "cyl2d":
            cover_mat = ((dx_m * dx_m + dy_m * dy_m) <= r_m * r_m) & (dz_m <= max_dz)
        else:
            cover_mat = ((dx_m * dx_m + dy_m * dy_m + dz_m * dz_m) <= r_m * r_m) & (dz_m <= max_dz)

        active = np.ones(n_pts, dtype=bool)
        anchors: list[AnchorCluster] = []
        existing_xyz: list[tuple[float, float, float]] = []

        while np.any(active & is_tgt_arr) and len(anchors) < max_anchor_count:
            cur_w = np.where(active, w_arr, 0.0)
            raw_scores = cover_mat.T @ cur_w
            tgt_counts = cover_mat.T @ (active & is_tgt_arr).astype(np.int32)
            if suit is None and target_cids is None:
                new_cnts = cover_mat.T @ active.astype(np.int32)
                est_srv = cover_mat.T @ np.where(active, srv_arr, 0.0)
                cand_scores = raw_scores / (3.4 + 0.30 * est_srv)
            else:
                new_cnts = None
                cand_scores = raw_scores.copy()
            cand_scores = np.where(tgt_counts > 0, cand_scores, -1.0)

            if existing_xyz:
                ex_arr = np.array(existing_xyz, dtype=np.float32)
                adx_m = (cx_arr[:, None] - ex_arr[None, :, 0]) * M_PER_MAP_PX
                ady_m = (cy_arr[:, None] - ex_arr[None, :, 1]) * M_PER_MAP_PX
                adz_m = np.abs(cz_arr[:, None] - ex_arr[None, :, 2])
                min_d_anc = np.min(np.sqrt(adx_m * adx_m + ady_m * ady_m + adz_m * adz_m), axis=1)
                if suit is None:
                    overlap_pen = 1.0 - 0.40 * np.clip((28.0 - min_d_anc) / 10.0, 0.0, 0.85)
                    cand_scores = cand_scores * overlap_pen + 1e-3 * np.minimum(min_d_anc, 30.0)
                    if target_cids is None:
                        cand_scores = np.where(min_d_anc >= min_sep_m, cand_scores, -1.0)
                        cand_scores = np.where((new_cnts >= 3) | (min_d_anc >= 24.0), cand_scores, -1.0)
                    else:
                        pref = np.where(min_d_anc >= min_sep_m, cand_scores, -1.0)
                        cand_scores = pref if np.max(pref) > 0.0 else np.where(min_d_anc >= 16.5, cand_scores, -1.0)
                else:
                    if target_cids is None:
                        cand_scores = np.where(min_d_anc >= min_sep_m, cand_scores, -1.0)
                    else:
                        pref = np.where(min_d_anc >= min_sep_m, cand_scores, -1.0)
                        cand_scores = pref if np.max(pref) > 0.0 else np.where(min_d_anc >= min_sep_m * 0.7, cand_scores, -1.0)

            best_c = int(np.argmax(cand_scores))
            if cand_scores[best_c] <= 0.0:
                break

            grp_idx = np.where(active & cover_mat[:, best_c])[0]
            best_group = [local_points[i] for i in grp_idx]
            if suit is None:
                ax, ay, az = tgrid.find_walkable_anchor(best_group, self.spec, existing_anchors=existing_xyz)
            else:
                ax, ay, az = tgrid.find_walkable_anchor_for_suit(best_group, suit, existing_anchors=existing_xyz)
                if not tgrid.is_walkable(ax, ay, max_slope=42.0):
                    active[grp_idx] = False
                    continue

            if existing_xyz:
                min_after_m = min(
                    math.sqrt(((ax - ex) * M_PER_MAP_PX) ** 2 + ((ay - ey) * M_PER_MAP_PX) ** 2 + (az - ez) ** 2)
                    for ex, ey, ez in existing_xyz
                )
                min_lim = (
                    (min_sep_m - 1.5 if target_cids is None else 15.0)
                    if suit is None
                    else min_sep_m * (0.85 if target_cids is None else 0.65)
                )
                if min_after_m < min_lim:
                    active[grp_idx] = False
                    continue

            if suit is None:
                dist_3d_m = np.sqrt(
                    ((px_arr - ax) * M_PER_MAP_PX) ** 2
                    + ((py_arr - ay) * M_PER_MAP_PX) ** 2
                    + (pz_arr - az) ** 2
                )
                cov_mask = active & (dist_3d_m <= claim_r_m) & (np.abs(pz_arr - az) <= max_dz)
                if not np.any(cov_mask & is_tgt_arr):
                    cov_mask = np.zeros(n_pts, dtype=bool)
                    cov_mask[grp_idx] = True
                cov_indices = list(np.where(cov_mask)[0])
                covered_now = [local_points[i] for i in cov_indices]
                tgt_pts = [local_points[i] for i in cov_indices if is_tgt_arr[i]]
                wait_pts = _deduplicate_wait_points(covered_now if target_cids is None else tgt_pts)
                raw_wait = self.spec.net_wait_seconds(wait_pts, anchor_xyz=(ax, ay, az))
                wait_s = min(65.0, raw_wait) if target_cids is None else raw_wait
                sc_val = float(np.sum(w_arr[cov_indices]))
                tgt_cnt = len(tgt_pts)
            else:
                cov_indices = [
                    i for i in range(n_pts)
                    if active[i] and _point_in_suit_range(suit, ax, ay, az, local_points[i].x, local_points[i].y, local_points[i].z, claim_r_m)
                ]
                if not cov_indices or not any(is_tgt_arr[i] for i in cov_indices):
                    active[grp_idx] = False
                    continue
                covered_now = [local_points[i] for i in cov_indices]
                tgt_cnt = sum(1 for i in cov_indices if is_tgt_arr[i])
                sc_val = float(sum(w_arr[i] for i in cov_indices))
                if suit.regrow and (len(covered_now) >= suit.regrow_min_cluster or (target_cids is not None and tgt_cnt >= 2)):
                    sc_val *= 1.85
                wait_s = suit.cast_s

            anchors.append(
                AnchorCluster(
                    x=ax, y=ay, z=az, points=covered_now,
                    score=sc_val, target_count=tgt_cnt, wait_seconds=wait_s,
                )
            )
            existing_xyz.append((ax, ay, az))
            active[cov_indices] = False

        return anchors, local_points

    def _plan_spire_route_unified(
        self,
        spire: SpireCheckpoint,
        map_points: list[MaterialPoint],
        *,
        target_cids: set[str] | None,
        kind_weights: dict[str, float] | None = None,
        suit: GatherSuitSpec | None = None,
        max_anchors: int = 8,
        max_route_seconds: float = 135.0,
        route_id_prefix: str = "gingerbread",
        route_index: int = 1,
        primary_material_name: str = "",
        max_spire_dist_px: float | None = None,
        relaxed_astar: bool = False,
    ) -> GeneratedRoutePlan | None:
        search_r = max_spire_dist_px or (210.0 if suit is None else suit.max_spire_dist_px)
        anchors, local_points = self._build_anchors_around_spire_unified(
            spire,
            map_points,
            target_cids=target_cids,
            kind_weights=kind_weights,
            suit=suit,
            max_spire_dist_px=search_r,
        )
        if not anchors:
            return None

        tgrid = self.grid(spire.map_id)
        cur_pos = (spire.x, spire.y, spire.z)
        remaining = list(anchors)
        selected_anchors: list[AnchorCluster] = []
        path_segments: list[list[tuple[float, float, float, bool]]] = []
        total_walk_m = 0.0
        total_time_s = self.spec.teleport_overhead_s if suit is None else suit.teleport_overhead_s
        max_step_px = max(145.0 if suit is None else 165.0, search_r + (10.0 if suit is None else 15.0))
        max_step_dz = 48.0 if relaxed_astar else (25.0 if suit is None else 28.0)
        regrow_so_far = 0
        effective_max_s = (
            min(max_route_seconds, 125.0)
            if (suit is not None and suit.shape == "corridor3d")
            else max_route_seconds
        )
        min_dt_floor = 2.5 if suit is None else 2.0
        min_ratio = 0.28 if suit is None else (0.14 if suit.kinds == ("animal",) else 0.22)

        def _estimate_dt(anc: AnchorCluster, walk_m: float) -> float:
            if suit is None:
                return walk_m / self.spec.run_speed_mps + anc.wait_seconds + self.spec.quiet_tail_s
            will_regrow = suit.regrow and (
                len(anc.points) >= suit.regrow_min_cluster
                or (target_cids is not None and anc.target_count >= 2)
            )
            extra_s = (suit.regrow_first_s if regrow_so_far == 0 else suit.regrow_next_s) if will_regrow else 0.0
            cd_s = suit.cast_cd_s if selected_anchors else 0.0
            return max(walk_m / suit.run_speed_mps, cd_s) + suit.cast_s + extra_s

        while remaining and len(selected_anchors) < max_anchors:
            best_idx = -1
            best_ratio = -1.0
            best_seg: list[tuple[float, float, float, bool]] | None = None
            best_seg_m = 0.0
            best_dt = 0.0

            for idx, anc in enumerate(remaining):
                dist_px = math.hypot(anc.x - cur_pos[0], anc.y - cur_pos[1])
                if dist_px > max_step_px or abs(anc.z - cur_pos[2]) > max_step_dz:
                    continue
                est_dt = _estimate_dt(anc, dist_px * M_PER_MAP_PX)
                if total_time_s + est_dt > effective_max_s and selected_anchors:
                    continue
                if anc.score / max(min_dt_floor, est_dt) <= best_ratio:
                    continue
                seg = tgrid.find_path_astar(cur_pos, (anc.x, anc.y, anc.z), relaxed=relaxed_astar)
                if not seg and not selected_anchors and target_cids is not None:
                    seg = tgrid.find_path_astar(cur_pos, (anc.x, anc.y, anc.z), relaxed=True)
                if not seg:
                    continue
                pts_chain = [cur_pos[:2]] + [(s[0], s[1]) for s in seg]
                seg_m = (
                    sum(
                        math.hypot(pts_chain[k + 1][0] - pts_chain[k][0], pts_chain[k + 1][1] - pts_chain[k][1])
                        for k in range(len(pts_chain) - 1)
                    )
                    * M_PER_MAP_PX
                )
                dt = _estimate_dt(anc, seg_m)
                if total_time_s + dt > effective_max_s and selected_anchors:
                    continue
                true_ratio = anc.score / max(min_dt_floor, dt)
                if true_ratio > best_ratio:
                    best_ratio = true_ratio
                    best_idx = idx
                    best_seg = seg
                    best_seg_m = seg_m
                    best_dt = dt

            if best_idx < 0 or best_seg is None:
                break
            if selected_anchors and best_ratio < min_ratio:
                break

            chosen = remaining.pop(best_idx)
            if suit is not None and suit.regrow and (
                len(chosen.points) >= suit.regrow_min_cluster
                or (target_cids is not None and chosen.target_count >= 2)
            ):
                regrow_so_far += 1
            selected_anchors.append(chosen)
            path_segments.append(best_seg)
            total_walk_m += best_seg_m
            total_time_s += best_dt
            cur_pos = (chosen.x, chosen.y, chosen.z)

        if not selected_anchors:
            return None
        return self._assemble_route_plan_unified(
            spire=spire,
            selected_anchors=selected_anchors,
            path_segments=path_segments,
            local_points=local_points,
            target_cids=target_cids,
            walk_m=total_walk_m,
            route_id_prefix=route_id_prefix,
            route_index=route_index,
            primary_material_name=primary_material_name,
            suit=suit,
        )

    def _apply_gingerbread_stops(
        self,
        waypoints: list[dict],
        wp_z: list[float],
        anchor_wp_indices: list[int],
        selected_anchors: list[AnchorCluster],
        local_points: list[MaterialPoint],
        target_cids: set[str] | None,
        walk_m: float,
    ) -> tuple[list[dict], list[MaterialPoint], float, float]:
        wp_items: dict[int, list[MaterialPoint]] = {i: [] for i in range(len(waypoints))}
        covered_ids: set[str] = set()
        for anc, wp_i in zip(selected_anchors, anchor_wp_indices):
            for p in anc.points:
                if p.id not in covered_ids:
                    covered_ids.add(p.id)
                    wp_items[wp_i].append(p)

        claim_r_m = self.spec.aura_radius_m - 0.2
        pass_r_m = self.spec.pass_radius_m
        max_dz = self.spec.max_dz_m

        for p in local_points:
            if p.id in covered_ids:
                continue
            if target_cids is not None and p.catalog_id not in target_cids and p.kind != "plant":
                continue
            best_wi = -1
            best_d_m = claim_r_m
            for wi in anchor_wp_indices:
                dz = abs(p.z - wp_z[wi])
                if dz > max_dz:
                    continue
                d_3d_m = math.hypot(math.hypot(p.x - waypoints[wi]["x"], p.y - waypoints[wi]["y"]) * M_PER_MAP_PX, dz)
                if d_3d_m <= best_d_m:
                    best_d_m = d_3d_m
                    best_wi = wi
            if best_wi >= 0:
                covered_ids.add(p.id)
                wp_items[best_wi].append(p)

        stop_wis: list[int] = list(dict.fromkeys(anchor_wp_indices))
        for wi, wp in enumerate(waypoints):
            if wi in stop_wis:
                continue
            if any(
                math.sqrt(
                    ((wp["x"] - waypoints[sw]["x"]) * M_PER_MAP_PX) ** 2
                    + ((wp["y"] - waypoints[sw]["y"]) * M_PER_MAP_PX) ** 2
                    + (wp_z[wi] - wp_z[sw]) ** 2
                )
                < self.spec.min_anchor_sep_m
                for sw in stop_wis
            ):
                continue
            cand_pts = [
                p for p in local_points
                if p.id not in covered_ids
                and abs(p.z - wp_z[wi]) <= max_dz
                and math.hypot(math.hypot(p.x - wp["x"], p.y - wp["y"]) * M_PER_MAP_PX, abs(p.z - wp_z[wi])) <= claim_r_m
                and (target_cids is None or p.catalog_id in target_cids or p.kind == "plant")
            ]
            tgt_here = [p for p in cand_pts if target_cids is not None and p.catalog_id in target_cids]
            slow_here = [p for p in cand_pts if p.kind != "plant" and (target_cids is None or p.catalog_id in target_cids)]
            if len(cand_pts) >= 3 or len(tgt_here) >= 2 or len(slow_here) >= 1:
                stop_wis.append(wi)
                for p in cand_pts:
                    covered_ids.add(p.id)
                    wp_items[wi].append(p)

        in_stride_items: list[MaterialPoint] = []
        for p in local_points:
            if p.id in covered_ids or p.kind != "plant":
                continue
            for k in range(len(waypoints) - 1):
                x0, y0, z0 = waypoints[k]["x"], waypoints[k]["y"], wp_z[k]
                x1, y1, z1 = waypoints[k + 1]["x"], waypoints[k + 1]["y"], wp_z[k + 1]
                vx, vy, vz = x1 - x0, y1 - y0, z1 - z0
                seg_len_sq = vx * vx + vy * vy
                t = max(0.0, min(1.0, ((p.x - x0) * vx + (p.y - y0) * vy) / seg_len_sq)) if seg_len_sq > 1e-6 else 0.0
                cx, cy, cz = x0 + t * vx, y0 + t * vy, z0 + t * vz
                dz = abs(p.z - cz)
                if dz <= max_dz and math.hypot(math.hypot(p.x - cx, p.y - cy) * M_PER_MAP_PX, dz) <= pass_r_m:
                    covered_ids.add(p.id)
                    in_stride_items.append(p)
                    break

        stop_wi_set = set(stop_wis)
        total_wait_s = 0.0
        stationary_stop_cnt = 0
        all_covered: list[MaterialPoint] = list(in_stride_items)
        final_waypoints: list[dict] = []
        for wi, wp in enumerate(waypoints):
            items = wp_items.get(wi, [])
            if wi not in stop_wi_set or not items:
                final_waypoints.append(wp)
                continue
            all_covered.extend(items)
            raw_dwell = items if target_cids is None else [p for p in items if p.catalog_id in target_cids or p.kind == "plant"]
            dwell_items = _deduplicate_wait_points(raw_dwell)
            wait_s = (
                self.spec.net_wait_seconds(dwell_items, anchor_xyz=(wp["x"], wp["y"], wp_z[wi]), is_start_point=(wi == 0))
                if dwell_items
                else 0.0
            )
            if target_cids is None and wait_s > 65.0:
                wait_s = 65.0
            if wait_s <= 0.0:
                final_waypoints.append(wp)
                continue
            total_wait_s += wait_s
            stationary_stop_cnt += 1
            wp_copy = dict(wp)
            wp_copy["action"] = "wait"
            wp_copy["params"] = {"seconds": round(min(150.0, wait_s), 1)}
            wp_copy["radius"] = 8.5 if wi == 0 else 3.2
            final_waypoints.append(wp_copy)

        if final_waypoints[-1]["action"] == "" and wp_items.get(len(final_waypoints) - 1):
            final_waypoints[-1]["action"] = "wait"
            final_waypoints[-1]["params"] = {"seconds": 5.0}
            final_waypoints[-1]["radius"] = 3.2
            total_wait_s += 5.0
            stationary_stop_cnt += 1

        est_seconds = round(
            self.spec.teleport_overhead_s
            + walk_m / self.spec.run_speed_mps
            + total_wait_s
            + stationary_stop_cnt * self.spec.quiet_tail_s,
            1,
        )
        return final_waypoints, all_covered, walk_m, est_seconds

    def _apply_corridor_harvests(
        self,
        waypoints: list[dict],
        wp_z: list[float],
        local_points: list[MaterialPoint],
        suit: GatherSuitSpec,
        target_cids: set[str] | None,
        walk_m: float,
    ) -> tuple[list[dict], list[MaterialPoint], float, float, int, int, int]:
        all_covered: list[MaterialPoint] = []
        covered_ids: set[str] = set()
        harvest_stops = 0
        effective_yield = 0
        target_effective = 0
        est_action_s = 0.0
        bag_count = 0
        cap = max(10, suit.bag_capacity or 30)
        harvest_trigger = max(cap - 2, 24)
        corridor_r = suit.safe_radius_m

        for k in range(len(waypoints)):
            wx, wy, wz = waypoints[k]["x"], waypoints[k]["y"], wp_z[k]
            seg_pts: list[MaterialPoint] = []
            if k == 0:
                seg_walk_s = 1.5
                for p in local_points:
                    if p.id not in covered_ids and _point_in_suit_range(suit, wx, wy, wz, p.x, p.y, p.z, corridor_r):
                        seg_pts.append(p)
            else:
                x0, y0, z0 = waypoints[k - 1]["x"], waypoints[k - 1]["y"], wp_z[k - 1]
                vx, vy, vz = wx - x0, wy - y0, wz - z0
                seg_walk_s = max(0.8, math.hypot(vx, vy) * M_PER_MAP_PX / suit.run_speed_mps)
                seg_len_sq = vx * vx + vy * vy
                for p in local_points:
                    if p.id in covered_ids:
                        continue
                    t = max(0.0, min(1.0, ((p.x - x0) * vx + (p.y - y0) * vy) / seg_len_sq)) if seg_len_sq > 1e-6 else 0.0
                    cx, cy, cz = x0 + t * vx, y0 + t * vy, z0 + t * vz
                    if _point_in_suit_range(suit, cx, cy, cz, p.x, p.y, p.z, corridor_r):
                        seg_pts.append(p)

            if target_cids is not None:
                seg_pts.sort(key=lambda p: (0 if p.catalog_id in target_cids else 1))
            max_pull = max(4, int(math.ceil(seg_walk_s * suit.attract_rate_ips + 3.0)))
            for p in seg_pts[:max_pull]:
                covered_ids.add(p.id)
                all_covered.append(p)
                bag_count += 1
                effective_yield += 1
                if target_cids is None or p.catalog_id in target_cids:
                    target_effective += 1

            is_last = k == len(waypoints) - 1
            if (bag_count >= harvest_trigger) or (is_last and (bag_count > 0 or harvest_stops == 0)):
                waypoints[k]["action"] = "aoe_gather"
                waypoints[k]["params"] = {
                    "ability": "forest_light_harvest",
                    "swings": suit.harvest_swings,
                    "wait_s": 2.0 if suit.harvest_swings == 1 else 0.9,
                    "expected_count": bag_count,
                }
                waypoints[k]["radius"] = 8.5 if k == 0 else 3.2
                harvest_stops += 1
                est_action_s += suit.harvest_s
                bag_count = 0

        waypoints, walk_m = _trim_trailing_waypoints(waypoints, walk_m, "aoe_gather")
        est_seconds = round(suit.teleport_overhead_s + walk_m / suit.run_speed_mps + est_action_s, 1)
        return waypoints, all_covered, walk_m, est_seconds, effective_yield, target_effective, harvest_stops

    def _apply_instant_aoe_casts(
        self,
        waypoints: list[dict],
        wp_z: list[float],
        anchor_wp_indices: list[int],
        selected_anchors: list[AnchorCluster],
        local_points: list[MaterialPoint],
        suit: GatherSuitSpec,
        target_cids: set[str] | None,
        walk_m: float,
    ) -> tuple[list[dict], list[MaterialPoint], float, float, int, int, int]:
        all_covered: list[MaterialPoint] = []
        covered_ids: set[str] = set()
        regrow_casts = 0
        effective_yield = 0
        target_effective = 0
        est_action_s = 0.0
        wp_items: dict[int, list[MaterialPoint]] = {wi: [] for wi in anchor_wp_indices}
        for anc, wi in zip(selected_anchors, anchor_wp_indices):
            for p in anc.points:
                if p.id not in covered_ids:
                    covered_ids.add(p.id)
                    wp_items[wi].append(p)
        claim_r = suit.aura_radius_m - 0.3
        for p in local_points:
            if p.id in covered_ids:
                continue
            for wi in anchor_wp_indices:
                if _point_in_suit_range(suit, waypoints[wi]["x"], waypoints[wi]["y"], wp_z[wi], p.x, p.y, p.z, claim_r):
                    covered_ids.add(p.id)
                    wp_items[wi].append(p)
                    break

        prev_wp_idx = 0
        for cast_order, wi in enumerate(anchor_wp_indices):
            items = wp_items.get(wi, [])
            if not items:
                continue
            all_covered.extend(items)
            tgt_here = sum(1 for p in items if target_cids is None or p.catalog_id in target_cids)
            do_regrow = bool(
                suit.regrow
                and (len(items) >= suit.regrow_min_cluster or (target_cids is not None and tgt_here >= 2))
            )
            mult = 2 if do_regrow else 1
            effective_yield += len(items) * mult
            target_effective += tgt_here * mult
            if do_regrow:
                regrow_casts += 1
                est_action_s += suit.regrow_first_s if regrow_casts == 1 else suit.regrow_next_s

            seg_px = sum(
                math.hypot(waypoints[j + 1]["x"] - waypoints[j]["x"], waypoints[j + 1]["y"] - waypoints[j]["y"])
                for j in range(prev_wp_idx, wi)
            )
            leg_walk_s = seg_px * M_PER_MAP_PX / suit.run_speed_mps
            cd_wait_s = max(0.0, suit.cast_cd_s - leg_walk_s) if cast_order > 0 else 0.0
            est_action_s += suit.cast_s + cd_wait_s
            prev_wp_idx = wi

            params: dict = {
                "ability": suit.ability_action,
                "wait_s": suit.cast_s,
                "expected_count": len(items) * mult,
            }
            if suit.ability_action == "firefly_elf":
                params["regrow"] = do_regrow
            waypoints[wi]["action"] = "aoe_gather"
            waypoints[wi]["params"] = params
            waypoints[wi]["radius"] = 8.5 if wi == 0 else 3.2

        waypoints, walk_m = _trim_trailing_waypoints(waypoints, walk_m, "aoe_gather")
        est_seconds = round(suit.teleport_overhead_s + walk_m / suit.run_speed_mps + est_action_s, 1)
        return waypoints, all_covered, walk_m, est_seconds, effective_yield, target_effective, regrow_casts

    def _assemble_route_plan_unified(
        self,
        *,
        spire: SpireCheckpoint,
        selected_anchors: list[AnchorCluster],
        path_segments: list[list[tuple[float, float, float, bool]]],
        local_points: list[MaterialPoint],
        target_cids: set[str] | None,
        walk_m: float,
        route_id_prefix: str,
        route_index: int,
        primary_material_name: str,
        suit: GatherSuitSpec | None = None,
    ) -> GeneratedRoutePlan:
        waypoints, wp_z, anchor_wp_indices = _build_base_waypoints(spire, selected_anchors, path_segments)
        regrow_casts = 0
        harvest_stops = 0

        if suit is None:
            waypoints, all_covered, walk_m, est_seconds = self._apply_gingerbread_stops(
                waypoints, wp_z, anchor_wp_indices, selected_anchors, local_points, target_cids, walk_m,
            )
            effective_yield = 0
            target_effective = None
        elif suit.shape == "corridor3d":
            waypoints, all_covered, walk_m, est_seconds, effective_yield, target_effective, harvest_stops = (
                self._apply_corridor_harvests(waypoints, wp_z, local_points, suit, target_cids, walk_m)
            )
        else:
            waypoints, all_covered, walk_m, est_seconds, effective_yield, target_effective, regrow_casts = (
                self._apply_instant_aoe_casts(
                    waypoints, wp_z, anchor_wp_indices, selected_anchors, local_points, suit, target_cids, walk_m,
                )
            )

        counts_by_name: dict[str, int] = {}
        counts_by_kind: dict[str, int] = {}
        target_names: set[str] = set()
        raw_target_count = 0
        for p in all_covered:
            counts_by_name[p.name] = counts_by_name.get(p.name, 0) + 1
            counts_by_kind[p.kind] = counts_by_kind.get(p.kind, 0) + 1
            if target_cids is None or p.catalog_id in target_cids:
                raw_target_count += 1
                if target_cids is not None:
                    target_names.add(p.name)

        target_count = raw_target_count if target_effective is None else target_effective
        total_count = len(all_covered) if suit is None else effective_yield
        eff_per_min = round(target_count * 60.0 / max(10.0, est_seconds), 2)
        timeout_mult = 2.2 if suit is None else 2.4
        timeout_s = int(min(900, max(120, round(est_seconds * timeout_mult + 45))))

        sorted_names = sorted(counts_by_name.keys(), key=lambda k: -counts_by_name[k])
        matched_target_sorted = sorted(target_names, key=lambda k: (-counts_by_name.get(k, 0), k))
        if primary_material_name and "、" in primary_material_name and matched_target_sorted:
            main_mat = "、".join(matched_target_sorted[:2])
        else:
            main_mat = primary_material_name or (sorted_names[0] if sorted_names else "")
        route_id = f"{route_id_prefix}_{spire.map_id}_{route_index:02d}"

        if suit is None:
            title_prefix = (
                main_mat
                if (primary_material_name and "、" not in primary_material_name) or matched_target_sorted
                else "姜饼人全收集"
            )
            title = f"【{title_prefix}】{spire.region}·{spire.name}（{target_count}个/{int(round(est_seconds))}秒）"
        else:
            if primary_material_name:
                title_prefix = primary_material_name
            elif matched_target_sorted:
                title_prefix = f"{suit.short_label}·{'、'.join(matched_target_sorted[:2])}"
            else:
                title_prefix = suit.short_label
            yield_tag = f"预计{target_count}个" + (f"(催熟×{regrow_casts})" if regrow_casts else "")
            title = f"【{title_prefix}】{spire.region}·{spire.name}（{yield_tag}/{int(round(est_seconds))}秒）"

        route_doc: dict = {
            "schema_version": 3,
            "id": route_id,
            "title": title,
            "map": spire.map_id,
            "start_radius": 12,
            "timeout": timeout_s,
            "teleport": {
                "name": spire.name,
                "province": spire.province,
                "region": spire.region,
                "x": round(spire.x, 3),
                "y": round(spire.y, 3),
            },
            "material": main_mat,
            "count_materials": sorted_names[:16],
            "capacity": min(500, max(1, len(all_covered) if suit is None else effective_yield)),
            "points": waypoints,
        }
        if suit is not None:
            route_doc["gather_profile"] = suit.key

        return GeneratedRoutePlan(
            route_doc=route_doc,
            checkpoint=spire,
            covered_points=all_covered,
            target_count=target_count,
            total_count=total_count,
            counts_by_name=counts_by_name,
            counts_by_kind=counts_by_kind,
            walk_distance_m=round(walk_m, 1),
            estimated_seconds=est_seconds,
            efficiency_per_min=eff_per_min,
            suit_profile="gingerbread" if suit is None else suit.key,
            effective_yield=effective_yield,
            regrow_casts=regrow_casts,
            harvest_stops=harvest_stops,
        )

    # Backward-compatible method entrypoints delegating to the unified planner
    def _build_anchors_around_spire(
        self, spire, map_points, target_cids, kind_weights, max_spire_dist_px: float = 210.0,
    ):
        return self._build_anchors_around_spire_unified(
            spire, map_points, target_cids=target_cids, kind_weights=kind_weights, max_spire_dist_px=max_spire_dist_px,
        )

    def _plan_spire_route(
        self, spire, map_points, target_cids, kind_weights, max_anchors=8, max_route_seconds=135.0,
        route_id_prefix="gingerbread", route_index=1, primary_material_name="",
        max_spire_dist_px=210.0, relaxed_astar=False,
    ):
        return self._plan_spire_route_unified(
            spire, map_points, target_cids=target_cids, kind_weights=kind_weights, max_anchors=max_anchors,
            max_route_seconds=max_route_seconds, route_id_prefix=route_id_prefix, route_index=route_index,
            primary_material_name=primary_material_name, max_spire_dist_px=max_spire_dist_px, relaxed_astar=relaxed_astar,
        )

    def _assemble_route_plan(
        self, spire, selected_anchors, path_segments, local_points, target_cids, walk_m,
        route_id_prefix, route_index, primary_material_name,
    ):
        return self._assemble_route_plan_unified(
            spire=spire, selected_anchors=selected_anchors, path_segments=path_segments,
            local_points=local_points, target_cids=target_cids, walk_m=walk_m,
            route_id_prefix=route_id_prefix, route_index=route_index, primary_material_name=primary_material_name,
        )

    def _build_suit_anchors_around_spire(self, spire, map_points, suit, target_cids, max_spire_dist_px):
        return self._build_anchors_around_spire_unified(
            spire, map_points, target_cids=target_cids, suit=suit, max_spire_dist_px=max_spire_dist_px,
        )

    def _plan_aoe_spire_route(
        self, spire, map_points, suit, target_cids, max_anchors=10, max_route_seconds=175.0,
        route_id_prefix="aoe_auto", route_index=1, primary_material_name="",
        max_spire_dist_px=None, relaxed_astar=False,
    ):
        return self._plan_spire_route_unified(
            spire, map_points, target_cids=target_cids, suit=suit, max_anchors=max_anchors,
            max_route_seconds=max_route_seconds, route_id_prefix=route_id_prefix, route_index=route_index,
            primary_material_name=primary_material_name, max_spire_dist_px=max_spire_dist_px, relaxed_astar=relaxed_astar,
        )

    def _assemble_aoe_route_plan(
        self, spire, suit, selected_anchors, path_segments, local_points, target_cids, walk_m,
        route_id_prefix, route_index, primary_material_name,
    ):
        return self._assemble_route_plan_unified(
            spire=spire, selected_anchors=selected_anchors, path_segments=path_segments,
            local_points=local_points, target_cids=target_cids, walk_m=walk_m,
            route_id_prefix=route_id_prefix, route_index=route_index, primary_material_name=primary_material_name,
            suit=suit,
        )
