"""Material spawn catalog, suit kinematics, and Pear-Pal data loading."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
from pathlib import Path
from typing import Iterable

from core.pearpal_protocol import API, WORLDS, decode, localized_text, request
from core.terrain_store import load_materials_catalog_json

MAP_TO_WORLD = {v: k for k, v in WORLDS.items()}
GINGERBREAD_GROUPS = {
    17: "animal",
    18: "insect",
    19: "plant",
    20: "fish",
}
KIND_LABELS = {
    "plant": "植物采集",
    "insect": "昆虫采集",
    "animal": "动物清洁",
    "fish": "钓鱼点",
}
CM_PER_MAP_PX = 90.0
M_PER_MAP_PX = 0.90

NON_GINGERBREAD_CIDS = frozenset({"89", "282"})
NON_GINGERBREAD_INFO: dict[str, tuple[str, str]] = {
    "89": ("瓜子珠", "包裹在硬壳宝匣瓜内，需跳跃急坠震碎后才能拾取"),
    "282": ("骨焰花", "需使用净化/弓箭击打触发绽放，无法由姜饼人直接采集"),
}
NIGHT_ONLY_CIDS = frozenset({"68", "72", "76", "97", "137"})
NIGHT_ONLY_KEYWORDS = ("仅夜晚", "仅晴天夜晚")
CONDITIONAL_OTHER_CIDS = frozenset({"61", "88", "281"})

SPECIAL_MECHANISM_NOTES: dict[str, str] = {
    "61": "布布袜虫仅晴天出现且受惊后易钻洞潜伏，全天候挂机路线已跳过，建议按需手动或智能生成单独捕捉。",
    "68": "裙撑萤多数点位仅夜晚出现（宴席白牛周边少量全天刷新），请注意切换游戏时段。",
    "72": "刺绣蛾仅夜晚可采集，全收集路线已避开，需要时请切至夜晚后智能生成。",
    "76": "耳坠萤仅夜晚可采集，全收集路线已避开，需要时请切至夜晚后智能生成。",
    "80": "日光果/星光果随昼夜自动切换形态，全天候均可拾取。",
    "82": "飞球果多悬挂于高空树枝或藤蔓（需击打震落），已自动优先筛选低矮可触及点位。",
    "85": "晴日蝶兰/雨滴蝶兰随天气切换形态，全天候均可拾取对应时段形态。",
    "88": "香薰睡莲仅白天可采集，全收集路线已避开，需要时请切至白天后智能生成。",
    "92": "星荧草多位于洞窟深层，已自动剔除与流转之柱/地表高差悬殊的地下点位。",
    "93": "花伞藤萝常攀附较高藤架，高差超过 4.8m 的空中点位已自动跳过。",
    "94": "风絮草多处于高空树冠或气流上方（超出 4.8m 垂直光环），已优先保留贴近地面的点位。",
    "95": "壁灯红椒多生于陡峭岩壁且常垂向叠聚，全收集路线已滤除 35°+ 陡壁并对其降权去重。",
    "97": "滋滋花粉仅晴天夜晚开放采集，全收集路线已避开。",
    "98": "小星扇贝部分刷新点位于海面水体内，已过滤纯水下点位并保留平缓沙滩可拾取点。",
    "137": "噼啪花粉仅晴天夜晚开放采集，全收集路线已避开。",
    "191": "花纹围巾蚯蚓会在土丘间周期探头/潜伏，实际拾取数量随刷新窗口波动。",
    "196": "袋袋果部分挂于树枝高处，已优先保留低处点位。",
    "207": "暮暮蝶存在晨昏时段限制，请在对应时段收集。",
    "208": "朝朝蝶存在晨昏时段限制，请在对应时段收集。",
    "234": "风旋果多位于高处树冠（需击落），已过滤高差过大点位。",
    "281": "晴雨伞仅雨天开放掉落、晴天处于闭合状态，全收集路线已避开；请在雨天时段智能生成单刷。",
    "284": "烛融花/烛荧花随昼夜自动切换形态，全天候均可拾取对应时段形态。",
    "286": "蓝鳞晶常贴附峭壁且重叠聚集，已滤除极陡岩壁并抑制同点位堆叠虚高。",
    "73": "围巾蚯蚓会周期性缩回土丘，单轮可拾取数量可能略有波动。",
    "30004": "夜爵绒蝠多栖息于西西亚高空建筑檐角或塔楼（高差常超 20m），已优先筛选低处可达点位。",
    "30036": "布里欧灯球果部分挂于梧桐高枝，已优先保留低矮可触及点位。",
}

EXCLUDED_INDOOR_SPIRES = frozenset({
    "居落广场升降台",
    "往归摆厅",
    "灵魂观察所廊柱厅",
    "福鸣之井",
    "愿望梦境仓库旋廊",
    "母菇林地洞窟",
    "幽荧潭水洞窟",
    "巨人密殿遗迹",
    "幽灵列车入口",
    "乘风磨坊中层",
    "火锅坊",
    "摇篮",
    "艺术的裂隙",
    "“理想之城”",
})

UNMODELED_OBSTACLE_BOXES: dict[str, tuple[tuple[float, float, float, float], ...]] = {
    "miraland": (
        (4819.0, 8913.0, 4829.5, 8929.5),
        (10270.0, 9938.0, 10275.5, 9942.5),
        (7830.5, 9368.5, 7836.5, 9374.5),
        (3720.0, 9218.0, 3727.0, 9227.0),
        (3751.0, 9134.5, 3758.5, 9145.0),
        (2915.0, 8574.0, 2935.0, 8588.0),
        (8035.0, 5165.0, 8145.0, 5198.0),
        (8095.0, 5135.0, 8175.0, 5175.0),
    ),
    "serenity": (
        (801.5, 528.0, 807.5, 533.5),
    ),
    "wanxiang": (
        (1378.0, 1096.0, 1400.0, 1107.0),
    ),
}


def _is_strict_night_only(cid: str, cond: str) -> bool:
    if "白天" in cond or "无时间要求" in cond:
        return False
    if cid in NIGHT_ONLY_CIDS:
        return True
    return any(k in cond for k in NIGHT_ONLY_KEYWORDS)


def _is_conditional_sweep_excluded(cid: str, cond: str) -> bool:
    if cid in NON_GINGERBREAD_CIDS:
        return True
    if _is_strict_night_only(cid, cond):
        return True
    if cid in CONDITIONAL_OTHER_CIDS or "仅白天" in cond or "仅晴天" in cond:
        return True
    return False


def _micro_cluster_key(pt: "MaterialPoint") -> tuple:
    if pt.kind == "fish":
        return ("fish", round(pt.x / 6.0), round(pt.y / 6.0), round(pt.z / 3.0))
    return (pt.catalog_id, round(pt.x / 2.6), round(pt.y / 2.6), round(pt.z / 2.5))


def _deduplicate_wait_points(
    points: Iterable["MaterialPoint"],
    max_fish_per_pond: int = 1,
    max_per_cell: int = 2,
) -> list["MaterialPoint"]:
    counts: dict[tuple, int] = {}
    out: list[MaterialPoint] = []
    for pt in points:
        ckey = _micro_cluster_key(pt)
        n = counts.get(ckey, 0)
        limit = max_fish_per_pond if pt.kind == "fish" else max_per_cell
        if n >= limit:
            continue
        counts[ckey] = n + 1
        out.append(pt)
    return out


def describe_material_mechanisms(cids: Iterable[str]) -> list[str]:
    notes: list[str] = []
    for cid in cids:
        note = SPECIAL_MECHANISM_NOTES.get(str(cid))
        if note and note not in notes:
            notes.append(note)
    return notes


@dataclass(frozen=True)
class GingerbreadSpec:
    """Exact reverse-engineered kinematics and 3D spherical range of the Gingerbread-Man ability."""

    aura_radius_m: float = 15.0
    safe_radius_m: float = 13.8
    pass_radius_m: float = 13.2
    max_dz_m: float = 4.8
    min_anchor_sep_m: float = 20.5
    run_speed_mps: float = 6.0
    teleport_overhead_s: float = 11.0
    quiet_tail_s: float = 5.2
    replan_interval_s: float = 0.5
    move_total_time_s: float = 2.0
    arrive_radius_m: float = 1.0
    collect_exit_s: float = 0.55
    plant_collect_s: float = 1.0
    insect_collect_s: float = 3.35
    animal_collect_s: float = 4.5
    fish_collect_s: float = 8.2
    plant_first_s: float = 2.8
    plant_extra_s: float = 2.2
    insect_s: float = 5.4
    animal_s: float = 6.6
    fish_s: float = 9.8
    fish_casts_per_spot: int = 1

    @property
    def safe_radius_px(self) -> float:
        return self.safe_radius_m / M_PER_MAP_PX

    @property
    def pass_radius_px(self) -> float:
        return self.pass_radius_m / M_PER_MAP_PX

    @property
    def aura_radius_px(self) -> float:
        return self.aura_radius_m / M_PER_MAP_PX

    def item_collect_seconds(self, kind: str) -> float:
        if kind == "plant":
            return self.plant_collect_s
        if kind == "insect":
            return self.insect_collect_s
        if kind == "animal":
            return self.animal_collect_s
        return self.fish_collect_s * max(1, self.fish_casts_per_spot)

    def move_flight_seconds(self, dist_m: float) -> float:
        if dist_m <= self.arrive_radius_m:
            return 0.15
        return self.move_total_time_s * (dist_m - self.arrive_radius_m) / dist_m

    def service_seconds(
        self,
        points: Iterable["MaterialPoint"],
        anchor_xyz: tuple[float, float, float] | None = None,
    ) -> float:
        pts = list(points)
        if not pts:
            return 0.0
        if anchor_xyz is not None:
            ax, ay, az = anchor_xyz
        else:
            ax = sum(p.x for p in pts) / len(pts)
            ay = sum(p.y for p in pts) / len(pts)
            az = sum(p.z for p in pts) / len(pts)

        ordered = sorted(
            pts,
            key=lambda p: (
                ((p.x - ax) * M_PER_MAP_PX) ** 2
                + ((p.y - ay) * M_PER_MAP_PX) ** 2
                + (p.z - az) ** 2
            ),
        )
        cur_x, cur_y, cur_z = ax, ay, az
        total_s = 0.0
        for p in ordered:
            dx_m = (p.x - cur_x) * M_PER_MAP_PX
            dy_m = (p.y - cur_y) * M_PER_MAP_PX
            dz_m = p.z - cur_z
            step_d_m = math.sqrt(dx_m * dx_m + dy_m * dy_m + dz_m * dz_m)
            move_s = self.move_flight_seconds(step_d_m)
            collect_s = self.item_collect_seconds(p.kind)
            total_s += move_s + collect_s + self.collect_exit_s
            if step_d_m > self.arrive_radius_m:
                ratio = (step_d_m - self.arrive_radius_m) / step_d_m
                cur_x += (p.x - cur_x) * ratio
                cur_y += (p.y - cur_y) * ratio
                cur_z += (p.z - cur_z) * ratio
        return total_s

    def net_wait_seconds(
        self,
        points: list["MaterialPoint"],
        chord_m: float = 16.0,
        anchor_xyz: tuple[float, float, float] | None = None,
        is_start_point: bool = False,
    ) -> float:
        if not points:
            return 0.0
        total_service = self.service_seconds(points, anchor_xyz=anchor_xyz)
        has_slow = any(p.kind in ("insect", "animal", "fish") for p in points)
        if is_start_point:
            net = total_service + 1.25
        else:
            approach_overlap_s = min(1.1, 0.45 * max(0.0, chord_m / max(1.0, self.run_speed_mps)))
            net = total_service - approach_overlap_s
        min_floor = 4.8 if has_slow else (2.4 if len(points) == 1 else 3.2)
        return round(min(150.0, max(min_floor, net)), 1)


@dataclass(frozen=True)
class GatherSuitSpec:
    """Verified geometry and kinematic parameters for Tier 1 range-gathering suits."""

    key: str
    label: str
    short_label: str
    ability_action: str
    kinds: tuple[str, ...]
    shape: str  # "sphere3d" | "cyl2d" | "cube3d" | "corridor3d"
    aura_radius_m: float
    safe_radius_m: float
    max_dz_m: float
    min_anchor_sep_m: float
    run_speed_mps: float = 6.2
    teleport_overhead_s: float = 10.5
    cast_s: float = 1.35
    cast_cd_s: float = 1.2
    regrow: bool = False
    regrow_min_cluster: int = 3
    regrow_first_s: float = 9.2
    regrow_next_s: float = 6.1
    bag_capacity: int = 0
    attract_rate_ips: float = 2.0
    harvest_swings: int = 1
    harvest_s: float = 2.0
    max_spire_dist_px: float = 240.0

    @property
    def safe_radius_px(self) -> float:
        return self.safe_radius_m / M_PER_MAP_PX

    @property
    def aura_radius_px(self) -> float:
        return self.aura_radius_m / M_PER_MAP_PX

    def with_radius(self, radius_m: float | None) -> "GatherSuitSpec":
        if radius_m is None or radius_m <= 0:
            return self
        clamped = max(6.0, min(self.aura_radius_m, float(radius_m)))
        sep = max(12.0, min(self.min_anchor_sep_m, clamped * 1.45))
        return GatherSuitSpec(
            key=self.key,
            label=self.label,
            short_label=self.short_label,
            ability_action=self.ability_action,
            kinds=self.kinds,
            shape=self.shape,
            aura_radius_m=self.aura_radius_m,
            safe_radius_m=clamped,
            max_dz_m=self.max_dz_m,
            min_anchor_sep_m=sep,
            run_speed_mps=self.run_speed_mps,
            teleport_overhead_s=self.teleport_overhead_s,
            cast_s=self.cast_s,
            cast_cd_s=self.cast_cd_s,
            regrow=self.regrow,
            regrow_min_cluster=self.regrow_min_cluster,
            regrow_first_s=self.regrow_first_s,
            regrow_next_s=self.regrow_next_s,
            bag_capacity=self.bag_capacity,
            attract_rate_ips=self.attract_rate_ips,
            harvest_swings=self.harvest_swings,
            harvest_s=self.harvest_s,
            max_spire_dist_px=self.max_spire_dist_px,
        )


GATHER_SUIT_SPECS: dict[str, GatherSuitSpec] = {
    "gingerbread": GatherSuitSpec(
        key="gingerbread",
        label="绽若颂愿心·幸福雪未融（姜饼人全能）",
        short_label="姜饼人",
        ability_action="wait",
        kinds=("plant", "insect", "animal", "fish"),
        shape="sphere3d",
        aura_radius_m=15.0,
        safe_radius_m=13.8,
        max_dz_m=4.8,
        min_anchor_sep_m=20.5,
    ),
    "firefly_elf_regrow": GatherSuitSpec(
        key="firefly_elf_regrow",
        label="森之涟·芳间巡游（植物15m双倍催熟）",
        short_label="森之涟双倍",
        ability_action="firefly_elf",
        kinds=("plant",),
        shape="cyl2d",
        aura_radius_m=15.0,
        safe_radius_m=13.8,
        max_dz_m=8.0,
        min_anchor_sep_m=21.5,
        cast_s=1.35,
        cast_cd_s=1.15,
        regrow=True,
        regrow_min_cluster=3,
        max_spire_dist_px=245.0,
    ),
    "firefly_elf": GatherSuitSpec(
        key="firefly_elf",
        label="森之涟·芳间巡游（植物15m极速单采）",
        short_label="森之涟极速",
        ability_action="firefly_elf",
        kinds=("plant",),
        shape="cyl2d",
        aura_radius_m=15.0,
        safe_radius_m=13.8,
        max_dz_m=8.0,
        min_anchor_sep_m=21.5,
        cast_s=1.35,
        cast_cd_s=1.15,
        regrow=False,
        max_spire_dist_px=245.0,
    ),
    "godmother": GatherSuitSpec(
        key="godmother",
        label="仙踪绮遇·洁净魔法（动物26.5m瞬清）",
        short_label="仙踪动物清",
        ability_action="clean_animal",
        kinds=("animal",),
        shape="sphere3d",
        aura_radius_m=26.5,
        safe_radius_m=24.0,
        max_dz_m=10.0,
        min_anchor_sep_m=36.0,
        cast_s=0.9,
        cast_cd_s=5.0,
        max_spire_dist_px=260.0,
    ),
    "bonebloom": GatherSuitSpec(
        key="bonebloom",
        label="栖骨生花·璨花捕影（昆虫40m立方瞬捕）",
        short_label="栖骨捕虫",
        ability_action="catch_insect",
        kinds=("insect",),
        shape="cube3d",
        aura_radius_m=20.0,
        safe_radius_m=18.5,
        max_dz_m=18.0,
        min_anchor_sep_m=29.0,
        cast_s=1.65,
        cast_cd_s=1.65,
        max_spire_dist_px=260.0,
    ),
    "forest_light": GatherSuitSpec(
        key="forest_light",
        label="花影心期·栖林沐光（80m聚虫+初始网收）",
        short_label="花影聚虫",
        ability_action="forest_light_harvest",
        kinds=("insect",),
        shape="corridor3d",
        aura_radius_m=78.0,
        safe_radius_m=68.0,
        max_dz_m=26.0,
        min_anchor_sep_m=62.0,
        cast_s=0.0,
        cast_cd_s=0.0,
        bag_capacity=30,
        attract_rate_ips=2.0,
        harvest_swings=6,
        harvest_s=6.0,
        max_spire_dist_px=290.0,
    ),
    "forest_light_bonebloom": GatherSuitSpec(
        key="forest_light_bonebloom",
        label="花影心期+栖骨生花（80m聚虫一网全收）",
        short_label="花影栖骨联",
        ability_action="forest_light_harvest",
        kinds=("insect",),
        shape="corridor3d",
        aura_radius_m=78.0,
        safe_radius_m=68.0,
        max_dz_m=26.0,
        min_anchor_sep_m=62.0,
        cast_s=0.0,
        cast_cd_s=0.0,
        bag_capacity=30,
        attract_rate_ips=2.0,
        harvest_swings=1,
        harvest_s=2.0,
        max_spire_dist_px=290.0,
    ),
}


def _point_in_suit_range(
    suit: GatherSuitSpec,
    ax: float,
    ay: float,
    az: float,
    px: float,
    py: float,
    pz: float,
    radius_m: float | None = None,
) -> bool:
    r = suit.safe_radius_m if radius_m is None else radius_m
    dz = abs(pz - az)
    if dz > suit.max_dz_m:
        return False
    dx_m = abs(px - ax) * M_PER_MAP_PX
    dy_m = abs(py - ay) * M_PER_MAP_PX
    if suit.shape == "cube3d":
        return dx_m <= r and dy_m <= r
    if suit.shape == "cyl2d":
        return (dx_m * dx_m + dy_m * dy_m) <= r * r
    return (dx_m * dx_m + dy_m * dy_m + dz * dz) <= r * r


@dataclass(frozen=True)
class MaterialPoint:
    id: str
    catalog_id: str
    name: str
    kind: str
    map_id: str
    x: float
    y: float
    z: float
    tag: str = ""
    condition: str = ""


@dataclass(frozen=True)
class SpireCheckpoint:
    name: str
    province: str
    region: str
    map_id: str
    x: float
    y: float
    z: float


@dataclass
class AnchorCluster:
    x: float
    y: float
    z: float
    points: list[MaterialPoint] = field(default_factory=list)
    score: float = 0.0
    target_count: int = 0
    wait_seconds: float = 0.0


@dataclass
class GeneratedRoutePlan:
    route_doc: dict
    checkpoint: SpireCheckpoint
    covered_points: list[MaterialPoint]
    target_count: int
    total_count: int
    counts_by_name: dict[str, int]
    counts_by_kind: dict[str, int]
    walk_distance_m: float
    estimated_seconds: float
    efficiency_per_min: float
    suit_profile: str = "gingerbread"
    effective_yield: int = 0
    regrow_casts: int = 0
    harvest_stops: int = 0


class PearPalMaterialCatalog:
    """Fetches and caches all open-world material spawners and 3D spire elevations."""

    def __init__(self, root: Path):
        from client_config import cache_dir
        from data_paths import data_path
        self.root = root
        self.builtin_path = data_path("resource/navigation/materials_catalog_v1.json", root)
        self.cache_path = cache_dir(root) / "map-mask/materials_catalog_v1.json"
        self.checkpoints_path = root / "resource/navigation/checkpoints.json"
        self.catalogs: dict[str, dict] = {}
        self.name_to_ids: dict[str, list[str]] = {}
        self.points_by_map: dict[str, list[MaterialPoint]] = {}
        self.spires_by_map: dict[str, list[SpireCheckpoint]] = {}

    def load(self, refresh: bool = False) -> None:
        raw_data = None
        if not refresh:
            raw_data = load_materials_catalog_json(self.builtin_path, self.cache_path)
        if raw_data is None:
            raw_data = self._fetch_from_pearpal()
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(
                json.dumps(raw_data, ensure_ascii=False), encoding="utf-8"
            )
        self._populate(raw_data)

    def _fetch_from_pearpal(self) -> dict:
        cat_res = decode(request(f"{API}/v1/strategy/map/catalog/list", {"client_id": 1106}))
        catalogs = {}
        for group in cat_res.get("data", {}).get("list", []):
            gid = group.get("id")
            if gid not in GINGERBREAD_GROUPS:
                continue
            kind = GINGERBREAD_GROUPS[gid]
            for entry in group.get("catalogs", []):
                cid = str(entry.get("id"))
                name = localized_text(entry.get("name"))
                if cid and name:
                    catalogs[cid] = {
                        "id": cid,
                        "name": name,
                        "kind": kind,
                        "group_id": gid,
                        "count": int(entry.get("count") or 0),
                    }

        spawners_by_map = {}
        pillars_by_map = {}
        for world_id, map_id in WORLDS.items():
            res = decode(
                request(
                    f"{API}/v1/strategy/map/spawner/list",
                    {"client_id": 1106, "world_id": world_id, "catalog_type_id": []},
                )
            )
            pts = []
            pillars = []
            for item in res.get("list", []):
                if item.get("stage_id") or item.get("stageId"):
                    continue
                item_world = str(item.get("world_id") or item.get("worldId") or world_id)
                if item_world != world_id:
                    continue
                cat = item.get("catalog") or item.get("catalog_id") or item.get("catalogId")
                if cat is None and item.get("catalog_ids"):
                    cat = item["catalog_ids"][0]
                if isinstance(cat, list):
                    cat = cat[0] if cat else None
                if isinstance(cat, dict):
                    cat = cat.get("id")
                cid = str(cat)
                try:
                    x = round(float(item["x"]) / CM_PER_MAP_PX, 2)
                    y = round(float(item["y"]) / CM_PER_MAP_PX, 2)
                    z = round(float(item.get("z", 0.0)) / 100.0, 2)
                except (KeyError, TypeError, ValueError):
                    continue
                if cid == "10":
                    pillars.append({"id": str(item.get("id")), "x": x, "y": y, "z": z})
                elif cid in catalogs:
                    cond = localized_text(item.get("description"))
                    pts.append({
                        "id": str(item.get("id")),
                        "cid": cid,
                        "x": x,
                        "y": y,
                        "z": z,
                        "tag": str(item.get("tag") or ""),
                        "cond": cond,
                    })
            spawners_by_map[map_id] = pts
            pillars_by_map[map_id] = pillars
        return {
            "schema_version": 1,
            "catalogs": catalogs,
            "spawners": spawners_by_map,
            "pillars": pillars_by_map,
        }

    def _populate(self, data: dict) -> None:
        self.catalogs = data.get("catalogs", {})
        self.name_to_ids.clear()
        for cid, info in self.catalogs.items():
            full_name = info["name"]
            self.name_to_ids.setdefault(full_name, []).append(cid)
            for part in full_name.split("/"):
                part = part.strip()
                if part and part != full_name:
                    self.name_to_ids.setdefault(part, []).append(cid)

        self.points_by_map.clear()
        for map_id, rows in data.get("spawners", {}).items():
            parsed = []
            for idx, r in enumerate(rows):
                if isinstance(r, list):
                    cid = str(r[0])
                    rx, ry, rz = float(r[1]), float(r[2]), float(r[3])
                    rcond = str(r[4]) if len(r) > 4 else ""
                    rid = f"{map_id}_{idx}"
                    rtag = ""
                else:
                    cid = str(r["cid"])
                    rx, ry, rz = float(r["x"]), float(r["y"]), float(r["z"])
                    rcond = r.get("cond", "")
                    rid = str(r.get("id", f"{map_id}_{idx}"))
                    rtag = r.get("tag", "")
                if cid in NON_GINGERBREAD_CIDS:
                    continue
                cinfo = self.catalogs.get(cid)
                if not cinfo:
                    continue
                parsed.append(
                    MaterialPoint(
                        id=rid,
                        catalog_id=cid,
                        name=cinfo["name"],
                        kind=cinfo["kind"],
                        map_id=map_id,
                        x=rx,
                        y=ry,
                        z=rz,
                        tag=rtag,
                        condition=rcond,
                    )
                )
            self.points_by_map[map_id] = parsed

        ckpt_raw = json.loads(self.checkpoints_path.read_text(encoding="utf-8")).get("maps", {})
        pillars_raw = data.get("pillars", {})
        self.spires_by_map.clear()
        for map_id, ckpts in ckpt_raw.items():
            pillars = pillars_raw.get(map_id, [])
            spires = []
            for ck in ckpts:
                if ck.get("name") in EXCLUDED_INDOOR_SPIRES:
                    continue
                cx, cy = float(ck["x"]), float(ck["y"])
                best_z = 0.0
                best_d = 25.0
                for p in pillars:
                    px = float(p[0]) if isinstance(p, list) else float(p["x"])
                    py = float(p[1]) if isinstance(p, list) else float(p["y"])
                    pz = float(p[2]) if isinstance(p, list) else float(p["z"])
                    d = math.hypot(px - cx, py - cy)
                    if d < best_d:
                        best_d = d
                        best_z = pz
                spires.append(
                    SpireCheckpoint(
                        name=ck["name"],
                        province=ck["province"],
                        region=ck["region"],
                        map_id=map_id,
                        x=cx,
                        y=cy,
                        z=best_z,
                    )
                )
            self.spires_by_map[map_id] = spires

    def resolve_catalog_ids(self, queries: Iterable[str]) -> set[str]:
        cids, _ = self.resolve_target_filter(queries)
        return cids

    @staticmethod
    def parse_fish_species(condition: str) -> tuple[str, ...]:
        if not condition:
            return ()
        txt = condition.replace("可能在该钓鱼点出现的鱼类：", "").replace("可能在该钓鱼点出现的鱼类:", "")
        return tuple(
            p.strip()
            for p in txt.replace("、", "/").replace("，", "/").replace(",", "/").split("/")
            if p.strip()
        )

    def resolve_target_filter(self, queries: Iterable[str]) -> tuple[set[str], set[str]]:
        matched: set[str] = set()
        fish_species: set[str] = set()
        known_fish: set[str] = set()
        for pts in self.points_by_map.values():
            for p in pts:
                if p.kind == "fish" and p.condition:
                    known_fish.update(self.parse_fish_species(p.condition))
        for q in queries:
            q = q.strip()
            if not q:
                continue
            if q in known_fish:
                matched.add("99")
                fish_species.add(q)
                continue
            if q in self.catalogs:
                matched.add(q)
                continue
            if q in KIND_LABELS or q in GINGERBREAD_GROUPS.values():
                for cid, info in self.catalogs.items():
                    if info["kind"] == q or KIND_LABELS.get(info["kind"]) == q:
                        matched.add(cid)
                continue
            if q in self.name_to_ids:
                matched.update(self.name_to_ids[q])
                continue
            for name, cids in self.name_to_ids.items():
                if q in name:
                    matched.update(cids)
            for fsp in known_fish:
                if q in fsp:
                    matched.add("99")
                    fish_species.add(fsp)
        return matched, fish_species
