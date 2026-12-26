"""Terrain-aware material route generator coordinator & compatibility facade.

Combines Pear-Pal 3D material spawn coordinates (x, y, z), Warp Spire checkpoints,
and unpacked 3D terrain height/slope/obstacle grids to synthesize high-yield
single-material farming routes and all-in-one sweep routes.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Iterable

from core.pearpal_protocol import API, WORLDS, decode, localized_text, request
from .material_route_catalog import (
    AnchorCluster,
    CM_PER_MAP_PX,
    CONDITIONAL_OTHER_CIDS,
    EXCLUDED_INDOOR_SPIRES,
    GATHER_SUIT_SPECS,
    GINGERBREAD_GROUPS,
    GatherSuitSpec,
    GeneratedRoutePlan,
    GingerbreadSpec,
    KIND_LABELS,
    MAP_TO_WORLD,
    M_PER_MAP_PX,
    MaterialPoint,
    NIGHT_ONLY_CIDS,
    NIGHT_ONLY_KEYWORDS,
    NON_GINGERBREAD_CIDS,
    NON_GINGERBREAD_INFO,
    PearPalMaterialCatalog,
    SPECIAL_MECHANISM_NOTES,
    SpireCheckpoint,
    UNMODELED_OBSTACLE_BOXES,
    _deduplicate_wait_points,
    _is_conditional_sweep_excluded,
    _is_strict_night_only,
    _micro_cluster_key,
    _point_in_suit_range,
    describe_material_mechanisms,
)
from .material_route_planner import MaterialRoutePlannerMixin
from .material_route_terrain import MAP_SEA_Z, TerrainWalkabilityGrid


def _select_non_overlapping_plans(
    candidates: list[GeneratedRoutePlan],
    *,
    target_cids: set[str] | None,
    route_id_prefix: str,
    top_k: int,
    quota: int | None = None,
    min_ratio: float = 0.6,
    min_new_count: int = 1,
    count_by_target: bool = True,
) -> list[GeneratedRoutePlan]:
    """Deduplicate overlapping routes across adjacent spires while preserving top yield."""
    selected: list[GeneratedRoutePlan] = []
    claimed_ids: set[str] = set()
    accumulated = 0
    for cand in candidates:
        new_pts = [p for p in cand.covered_points if p.id not in claimed_ids]
        if target_cids is not None:
            new_base = sum(1 for p in new_pts if p.catalog_id in target_cids)
            orig_base = (
                cand.target_count
                if count_by_target
                else max(1, sum(1 for p in cand.covered_points if p.catalog_id in target_cids))
            )
            if new_base < max(min_new_count, int(orig_base * min_ratio)):
                continue
            gain = new_base if count_by_target else cand.target_count
        else:
            orig_base = cand.total_count if count_by_target else len(cand.covered_points)
            if len(new_pts) < max(min_new_count, int(orig_base * min_ratio)):
                continue
            gain = cand.target_count
        idx = len(selected) + 1
        cand.route_doc["id"] = f"{route_id_prefix}_{cand.checkpoint.map_id}_{idx:02d}"
        selected.append(cand)
        claimed_ids.update(p.id for p in cand.covered_points)
        accumulated += gain
        if len(selected) >= top_k or (quota is not None and accumulated >= quota):
            break
    return selected

__all__ = [
    "API",
    "WORLDS",
    "decode",
    "localized_text",
    "request",
    "MAP_TO_WORLD",
    "GINGERBREAD_GROUPS",
    "KIND_LABELS",
    "CM_PER_MAP_PX",
    "M_PER_MAP_PX",
    "NON_GINGERBREAD_CIDS",
    "NON_GINGERBREAD_INFO",
    "NIGHT_ONLY_CIDS",
    "NIGHT_ONLY_KEYWORDS",
    "CONDITIONAL_OTHER_CIDS",
    "SPECIAL_MECHANISM_NOTES",
    "EXCLUDED_INDOOR_SPIRES",
    "UNMODELED_OBSTACLE_BOXES",
    "MAP_SEA_Z",
    "GingerbreadSpec",
    "GatherSuitSpec",
    "GATHER_SUIT_SPECS",
    "MaterialPoint",
    "SpireCheckpoint",
    "AnchorCluster",
    "GeneratedRoutePlan",
    "PearPalMaterialCatalog",
    "TerrainWalkabilityGrid",
    "MaterialRouteGenerator",
    "describe_material_mechanisms",
    "generate_from_request_dict",
]


class MaterialRouteGenerator(MaterialRoutePlannerMixin):
    """Synthesizes Gingerbread-Man and AOE gathering suit material routes."""

    def __init__(self, root: Path, spec: GingerbreadSpec | None = None):
        self.root = root
        self.spec = spec or GingerbreadSpec()
        self.catalog = PearPalMaterialCatalog(root)
        self.catalog.load()
        from navigation.models import maps
        self.map_specs = maps(root / "resource")
        self._grids: dict[str, TerrainWalkabilityGrid] = {}

    def grid(self, map_id: str) -> TerrainWalkabilityGrid:
        if map_id not in self._grids:
            ms = self.map_specs[map_id]
            self._grids[map_id] = TerrainWalkabilityGrid(self.root, map_id, ms.width, ms.height)
        return self._grids[map_id]

    @staticmethod
    def build_route_collection(
        plans: list[GeneratedRoutePlan],
        collection_id: str,
        title: str,
    ) -> dict:
        return {
            "schema_version": 1,
            "kind": "route_collection",
            "id": collection_id,
            "title": title,
            "continue_on_failure": True,
            "routes": [
                {"route": p.route_doc["id"], "title": p.route_doc["title"]}
                for p in plans
            ],
        }

    def generate_for_materials(
        self,
        materials: Iterable[str],
        *,
        map_ids: Iterable[str] | None = None,
        regions: Iterable[str] | None = None,
        top_k: int = 5,
        quota: int | None = None,
        max_anchors: int = 8,
        max_route_seconds: float = 220.0,
        route_id_prefix: str = "gb_target",
    ) -> list[GeneratedRoutePlan]:
        queries = [m.strip() for m in materials if m.strip()]
        blocked_msgs: list[str] = []
        allowed_queries: list[str] = []
        for q in queries:
            blocked_hit = None
            for cid, (nm, reason) in NON_GINGERBREAD_INFO.items():
                if q == cid or q == nm:
                    blocked_hit = f"{nm}（cid={cid}）{reason}，小姜饼人能力无法直接拾取。"
                    break
            if blocked_hit:
                if blocked_hit not in blocked_msgs:
                    blocked_msgs.append(blocked_hit)
            else:
                allowed_queries.append(q)
        if blocked_msgs and not allowed_queries:
            raise ValueError(" ".join(blocked_msgs))
        queries = allowed_queries or queries
        target_cids, fish_species = self.catalog.resolve_target_filter(queries)
        if not target_cids:
            raise ValueError(f"未在美鸭梨目录中找到匹配的材料：{', '.join(queries)}")

        primary_name = queries[0] if len(queries) == 1 else "、".join(queries[:2])
        active_maps = list(map_ids) if map_ids else list(WORLDS.values())
        region_set = {r.strip() for r in regions if r.strip()} if regions else None
        kind_weights = {"plant": 1.0, "insect": 1.5, "animal": 1.8, "fish": 2.0}

        def prepare_map_points(raw_pts: list[MaterialPoint]) -> list[MaterialPoint]:
            if not fish_species:
                return raw_pts
            out = []
            for p in raw_pts:
                if p.catalog_id == "99":
                    sp_tuple = self.catalog.parse_fish_species(p.condition)
                    matched_fish = [sp for sp in fish_species if sp in sp_tuple]
                    if matched_fish:
                        out.append(MaterialPoint(
                            id=p.id, catalog_id="99",
                            name=matched_fish[0] if len(queries) > 1 else primary_name,
                            kind=p.kind, map_id=p.map_id, x=p.x, y=p.y, z=p.z, tag=p.tag, condition=p.condition,
                        ))
                    else:
                        out.append(MaterialPoint(
                            id=p.id, catalog_id="99_other", name=p.name,
                            kind=p.kind, map_id=p.map_id, x=p.x, y=p.y, z=p.z, tag=p.tag, condition=p.condition,
                        ))
                else:
                    out.append(p)
            return out

        candidates: list[GeneratedRoutePlan] = []
        for search_r, relax in ((210.0, False), (295.0, True)):
            for map_id in active_maps:
                pts = prepare_map_points(self.catalog.points_by_map.get(map_id, []))
                if not any(p.catalog_id in target_cids for p in pts):
                    continue
                scored_spires = []
                for spire in self.catalog.spires_by_map.get(map_id, []):
                    if region_set and spire.region not in region_set and spire.province not in region_set:
                        continue
                    near_target = sum(
                        1 for p in pts
                        if p.catalog_id in target_cids
                        and abs(p.x - spire.x) <= search_r
                        and abs(p.y - spire.y) <= search_r
                        and math.hypot(p.x - spire.x, p.y - spire.y) <= search_r
                    )
                    if near_target > 0:
                        scored_spires.append((near_target, spire))
                scored_spires.sort(key=lambda x: x[0], reverse=True)
                for _, spire in scored_spires[: max(top_k * 3, 10)]:
                    plan = self._plan_spire_route_unified(
                        spire=spire,
                        map_points=pts,
                        target_cids=target_cids,
                        kind_weights=kind_weights,
                        max_anchors=max_anchors,
                        max_route_seconds=max_route_seconds,
                        route_id_prefix=route_id_prefix,
                        route_index=1,
                        primary_material_name=primary_name,
                        max_spire_dist_px=search_r,
                        relaxed_astar=relax,
                    )
                    if plan and plan.target_count > 0:
                        candidates.append(plan)
            if candidates:
                break

        candidates.sort(key=lambda r: (r.efficiency_per_min, r.target_count, r.total_count), reverse=True)
        return _select_non_overlapping_plans(
            candidates,
            target_cids=target_cids,
            route_id_prefix=route_id_prefix,
            top_k=top_k,
            quota=quota,
            min_ratio=0.6,
            min_new_count=1,
            count_by_target=True,
        )

    def generate_max_yield(
        self,
        *,
        map_ids: Iterable[str] | None = None,
        regions: Iterable[str] | None = None,
        top_k: int = 5,
        kind_weights: dict[str, float] | None = None,
        max_anchors: int = 8,
        max_route_seconds: float = 205.0,
        route_id_prefix: str = "gb_sweep",
        title_label: str = "",
        exclude_night_only: bool = True,
        exclude_conditional: bool | None = None,
    ) -> list[GeneratedRoutePlan]:
        weights = kind_weights or {"plant": 1.0, "insect": 1.8, "animal": 2.2, "fish": 2.4}
        active_maps = list(map_ids) if map_ids else list(WORLDS.values())
        region_set = {r.strip() for r in regions if r.strip()} if regions else None
        skip_conditional = exclude_night_only if exclude_conditional is None else bool(exclude_conditional)
        candidates: list[GeneratedRoutePlan] = []

        for map_id in active_maps:
            pts = [
                p for p in self.catalog.points_by_map.get(map_id, [])
                if weights.get(p.kind, 0.0) > 0
                and not (skip_conditional and _is_conditional_sweep_excluded(p.catalog_id, p.condition))
            ]
            if not pts:
                continue
            spires = self.catalog.spires_by_map.get(map_id, [])
            if region_set:
                spires = [s for s in spires if s.region in region_set or s.province in region_set]
            if not spires:
                continue
            scored_spires = []
            for sp in spires:
                local_w = sum(
                    weights.get(p.kind, 1.0)
                    for p in pts
                    if abs(p.x - sp.x) <= 165.0 and abs(p.y - sp.y) <= 165.0 and abs(p.z - sp.z) <= 35.0
                )
                if local_w >= 4.0:
                    scored_spires.append((local_w, sp))
            scored_spires.sort(key=lambda x: x[0], reverse=True)

            for _, spire in scored_spires[: max(top_k * 3, 18)]:
                plan = self._plan_spire_route_unified(
                    spire=spire,
                    map_points=pts,
                    target_cids=None,
                    kind_weights=weights,
                    max_anchors=max_anchors,
                    max_route_seconds=max_route_seconds,
                    route_id_prefix=route_id_prefix,
                    route_index=1,
                    primary_material_name=title_label,
                )
                if plan and plan.total_count >= 4:
                    candidates.append(plan)

        candidates.sort(
            key=lambda r: (
                r.efficiency_per_min * min(1.0, 0.72 + 0.025 * r.total_count),
                r.total_count,
            ),
            reverse=True,
        )
        return _select_non_overlapping_plans(
            candidates,
            target_cids=None,
            route_id_prefix=route_id_prefix,
            top_k=top_k,
            min_ratio=0.65,
            min_new_count=4,
            count_by_target=True,
        )

    def generate_for_suit(
        self,
        suit_profile: str,
        *,
        mode: str = "max-yield",
        materials: Iterable[str] | None = None,
        map_ids: Iterable[str] | None = None,
        regions: Iterable[str] | None = None,
        top_k: int = 5,
        quota: int | None = None,
        radius_override: float | None = None,
        max_anchors: int = 10,
        max_route_seconds: float = 175.0,
        route_id_prefix: str = "aoe_auto",
        title_label: str = "",
        exclude_conditional: bool = True,
    ) -> list[GeneratedRoutePlan]:
        if suit_profile not in GATHER_SUIT_SPECS:
            raise ValueError(f"不支持的采集套装方案：{suit_profile}")
        if suit_profile == "gingerbread":
            if mode == "target" and materials:
                return self.generate_for_materials(
                    materials,
                    map_ids=map_ids,
                    regions=regions,
                    top_k=top_k,
                    quota=quota,
                    max_anchors=max_anchors,
                    max_route_seconds=max_route_seconds,
                    route_id_prefix=route_id_prefix,
                )
            return self.generate_max_yield(
                map_ids=map_ids,
                regions=regions,
                top_k=top_k,
                max_anchors=max_anchors,
                max_route_seconds=max_route_seconds,
                route_id_prefix=route_id_prefix,
                title_label=title_label,
                exclude_conditional=exclude_conditional,
            )

        suit = GATHER_SUIT_SPECS[suit_profile].with_radius(radius_override)
        active_maps = list(map_ids) if map_ids else list(WORLDS.values())
        region_set = {r.strip() for r in regions if r.strip()} if regions else None

        target_cids: set[str] | None = None
        primary_name = title_label
        if mode == "target":
            queries = [m.strip() for m in (materials or ()) if m.strip()]
            if not queries:
                raise ValueError("指定材料模式需要至少一种目标材料。")
            resolved_cids, _ = self.catalog.resolve_target_filter(queries)
            valid_cids = {
                cid for cid in resolved_cids
                if cid in self.catalog.catalogs and self.catalog.catalogs[cid]["kind"] in suit.kinds
            }
            if not valid_cids:
                kind_names = "、".join(KIND_LABELS.get(k, k) for k in suit.kinds)
                raise ValueError(f"「{suit.short_label}」仅支持{kind_names}，所选材料不匹配该套装能力。")
            target_cids = valid_cids
            if not primary_name:
                primary_name = queries[0] if len(queries) == 1 else "、".join(queries[:2])

        candidates: list[GeneratedRoutePlan] = []
        search_passes = (
            ((suit.max_spire_dist_px, False), (suit.max_spire_dist_px + 75.0, True))
            if target_cids is not None
            else ((suit.max_spire_dist_px, False),)
        )
        for search_r, relax in search_passes:
            for map_id in active_maps:
                pts = [
                    p for p in self.catalog.points_by_map.get(map_id, [])
                    if p.kind in suit.kinds
                    and (target_cids is not None or not (exclude_conditional and _is_conditional_sweep_excluded(p.catalog_id, p.condition)))
                ]
                if not pts:
                    continue
                if target_cids is not None and not any(p.catalog_id in target_cids for p in pts):
                    continue
                spires = self.catalog.spires_by_map.get(map_id, [])
                if region_set:
                    spires = [s for s in spires if s.region in region_set or s.province in region_set]
                if not spires:
                    continue
                scored_spires = []
                for sp in spires:
                    near = sum(
                        1 for p in pts
                        if (target_cids is None or p.catalog_id in target_cids)
                        and abs(p.x - sp.x) <= search_r
                        and abs(p.y - sp.y) <= search_r
                        and abs(p.z - sp.z) <= 45.0
                    )
                    if near >= (1 if target_cids is not None else 3):
                        scored_spires.append((near, sp))
                scored_spires.sort(key=lambda x: x[0], reverse=True)
                for _, spire in scored_spires[: max(top_k * 3, 18)]:
                    plan = self._plan_spire_route_unified(
                        spire=spire,
                        map_points=pts,
                        suit=suit,
                        target_cids=target_cids,
                        max_anchors=max_anchors,
                        max_route_seconds=max_route_seconds,
                        route_id_prefix=route_id_prefix,
                        route_index=1,
                        primary_material_name=primary_name,
                        max_spire_dist_px=search_r,
                        relaxed_astar=relax,
                    )
                    min_cnt = 1 if target_cids is not None else 4
                    if plan and plan.target_count >= min_cnt:
                        candidates.append(plan)
            if candidates:
                break

        candidates.sort(
            key=lambda r: (
                r.efficiency_per_min * min(1.0, 0.72 + 0.02 * r.target_count),
                r.target_count,
                r.total_count,
            ),
            reverse=True,
        )
        return _select_non_overlapping_plans(
            candidates,
            target_cids=target_cids,
            route_id_prefix=route_id_prefix,
            top_k=top_k,
            quota=quota,
            min_ratio=0.6 if target_cids is not None else 0.62,
            min_new_count=1 if target_cids is not None else 3,
            count_by_target=False,
        )


def generate_from_request_dict(root: Path, req: dict) -> dict:
    """Entry point for UI on-demand route generation."""
    suit_profile = str(req.get("suit_profile") or "gingerbread").strip().lower()
    if suit_profile not in GATHER_SUIT_SPECS:
        suit_profile = "gingerbread"
    raw_mode = str(req.get("mode") or "").strip()
    default_rad = GATHER_SUIT_SPECS[suit_profile].safe_radius_m
    radius = float(req.get("radius") or default_rad)
    top_k = max(1, min(15, int(req.get("top_k") or 3)))
    quota = int(req["quota"]) if req.get("quota") else None
    default_prefix = "gb_custom" if suit_profile == "gingerbread" else f"aoe_{suit_profile}_custom"
    prefix = str(req.get("prefix") or default_prefix)
    map_ids = [m for m in (req.get("maps") or []) if m] or None
    regions = [r for r in (req.get("regions") or []) if r] or None
    materials = [m for m in (req.get("materials") or []) if m]
    mode = raw_mode if raw_mode in ("target", "max-yield") else ("target" if materials else "max-yield")

    spec = GingerbreadSpec(
        safe_radius_m=radius if suit_profile == "gingerbread" else 13.8,
        pass_radius_m=min(14.5, max(12.0, radius - 0.5)) if suit_profile == "gingerbread" else 13.2,
    )
    gen = MaterialRouteGenerator(root, spec=spec)
    suit_spec = GATHER_SUIT_SPECS[suit_profile]
    extra_notes: list[str] = []

    if suit_profile != "gingerbread":
        plans = gen.generate_for_suit(
            suit_profile,
            mode=mode,
            materials=materials if mode == "target" else None,
            map_ids=map_ids,
            regions=regions,
            top_k=top_k,
            quota=quota,
            radius_override=radius,
            route_id_prefix=prefix,
            title_label=str(req.get("title_label") or ""),
        )
        col_title = (
            f"【{suit_spec.short_label}·按需】{'/'.join(materials[:2])}（{len(plans)}条）"
            if mode == "target" and materials
            else f"【{suit_spec.short_label}·按需】高密采集清单（{len(plans)}条）"
        )
    elif mode == "target" and materials:
        for cid, (nm, reason) in NON_GINGERBREAD_INFO.items():
            if any(m.strip() in (cid, nm) for m in materials):
                note = f"{nm}（cid={cid}）{reason}，小姜饼人能力无法直接拾取。"
                if note not in extra_notes:
                    extra_notes.append(note)
        plans = gen.generate_for_materials(
            materials,
            map_ids=map_ids,
            regions=regions,
            top_k=top_k,
            quota=quota,
            route_id_prefix=prefix,
        )
        col_title = f"【按需生成】{'/'.join(materials[:2])}（{len(plans)}条）"
    else:
        category = str(req.get("category") or "all")
        weights_map = {
            "plant": {"plant": 2.0, "insect": 0.0, "animal": 0.0, "fish": 0.0},
            "insect": {"plant": 0.2, "insect": 3.0, "animal": 0.0, "fish": 0.0},
            "animal": {"plant": 0.2, "insect": 0.0, "animal": 3.5, "fish": 0.0},
            "fish": {"plant": 0.1, "insect": 0.0, "animal": 0.0, "fish": 4.0},
        }
        plans = gen.generate_max_yield(
            map_ids=map_ids,
            regions=regions,
            top_k=top_k,
            kind_weights=weights_map.get(category),
            route_id_prefix=prefix,
            title_label=str(req.get("title_label") or "按需大丰收"),
        )
        col_title = f"【按需大丰收】综合采集清单（{len(plans)}条）"

    col_doc = gen.build_route_collection(plans, f"{prefix}_col", col_title) if plans else None
    all_notes = list(dict.fromkeys(extra_notes + describe_material_mechanisms(
        {cp.catalog_id for p in plans for cp in p.covered_points}
        | (gen.catalog.resolve_catalog_ids(materials) if mode == "target" and materials else set())
    )))
    return {
        "suit_profile": suit_profile,
        "routes": [p.route_doc for p in plans],
        "collection": col_doc,
        "mechanism_notes": all_notes,
        "summaries": [
            {
                "id": p.route_doc["id"],
                "title": p.route_doc["title"],
                "map": p.checkpoint.map_id,
                "region": p.checkpoint.region,
                "checkpoint": p.checkpoint.name,
                "suit_profile": p.suit_profile,
                "target_count": p.target_count,
                "total_count": p.total_count,
                "effective_yield": p.effective_yield or p.total_count,
                "regrow_casts": p.regrow_casts,
                "harvest_stops": p.harvest_stops,
                "counts_by_name": p.counts_by_name,
                "counts_by_kind": p.counts_by_kind,
                "walk_distance_m": p.walk_distance_m,
                "estimated_seconds": p.estimated_seconds,
                "efficiency_per_min": p.efficiency_per_min,
                "mechanism_notes": describe_material_mechanisms(cp.catalog_id for cp in p.covered_points),
                "covered_points": [
                    {"name": cp.name, "kind": cp.kind, "x": cp.x, "y": cp.y, "z": cp.z}
                    for cp in p.covered_points
                ],
            }
            for p in plans
        ],
    }
