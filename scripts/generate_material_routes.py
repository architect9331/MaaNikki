"""CLI entry point for generating Gingerbread-Man material routes and route collections."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

from navigation.material_route_generator import (  # noqa: E402
    GATHER_SUIT_SPECS,
    GingerbreadSpec,
    KIND_LABELS,
    MaterialRouteGenerator,
)


def build_full_library(gen: MaterialRouteGenerator, out_dir: Path) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    for old_f in out_dir.glob("gb_*.json"):
        old_f.unlink(missing_ok=True)

    saved_routes = 0
    saved_collections = 0

    def save_plans(plans):
        nonlocal saved_routes
        for p in plans:
            rp = out_dir / f"{p.route_doc['id']}.json"
            rp.write_text(json.dumps(p.route_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            saved_routes += 1

    def save_collection(plans, col_id: str, title: str):
        nonlocal saved_collections
        if not plans:
            return
        col_doc = gen.build_route_collection(plans, col_id, title)
        (out_dir / f"{col_id}.json").write_text(
            json.dumps(col_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        saved_collections += 1

    # 1. All-material regional sweep routes
    regional_specs = [
        ("florawish", ["miraland"], ["花愿镇"], 3, "全材料·花愿镇"),
        ("breezy", ["miraland"], ["微风绿野"], 4, "全材料·微风绿野"),
        ("stonewoods", ["miraland"], ["小石树田村"], 3, "全材料·小石树田村"),
        ("abandoned", ["miraland"], ["石树田无人区"], 4, "全材料·石树田无人区"),
        ("wishing", ["miraland"], ["祈愿树林"], 4, "全材料·祈愿树林"),
        ("gianttree", ["miraland"], ["巨木之森"], 5, "全材料·巨木之森"),
        ("snailcity", ["miraland"], ["蜗牛城"], 2, "全材料·蜗牛城"),
        ("boneyard", ["miraland"], ["埋骨地"], 4, "全材料·埋骨地"),
        ("cicia_city", ["miraland"], ["西西亚城"], 5, "全材料·西西亚城"),
        ("hermes", ["miraland"], ["茜尔梅斯"], 4, "全材料·茜尔梅斯"),
        ("hermes_marsh", ["miraland"], ["茜尔梅斯·浊息之沼"], 3, "全材料·浊息之沼"),
        ("firework", ["firework"], None, 4, "全材料·花焰群岛"),
        ("serenity", ["serenity"], None, 4, "全材料·无忧岛"),
        ("danqing", ["danqing"], None, 4, "全材料·丹青屿"),
        ("wanxiang", ["wanxiang"], None, 4, "全材料·万相境"),
    ]
    by_region: dict[str, list] = {}
    for slug, m_ids, regs, k, label in regional_specs:
        plans = gen.generate_max_yield(
            map_ids=m_ids,
            regions=regs,
            top_k=k,
            route_id_prefix=f"gb_all_{slug}",
            title_label=label,
        )
        save_plans(plans)
        by_region[slug] = plans

    # 2. Category-specific max-yield sweep routes
    cat_specs = [
        ("plant", {"plant": 2.0, "insect": 0.0, "animal": 0.0, "fish": 0.0}, 8, "全植物速刷"),
        ("insect", {"plant": 0.2, "insect": 3.0, "animal": 0.0, "fish": 0.0}, 8, "全昆虫速刷"),
        ("animal", {"plant": 0.2, "insect": 0.0, "animal": 3.5, "fish": 0.0}, 8, "全动物清洁"),
        ("fish", {"plant": 0.1, "insect": 0.0, "animal": 0.0, "fish": 4.0}, 8, "全鱼类垂钓"),
    ]
    by_cat: dict[str, list] = {}
    for slug, weights, k, label in cat_specs:
        plans = gen.generate_max_yield(
            top_k=k,
            kind_weights=weights,
            route_id_prefix=f"gb_cat_{slug}",
            title_label=label,
        )
        save_plans(plans)
        by_cat[slug] = plans

    # 3. Curated multi-target rare/legendary sweep routes (replaces 250+ single-material routes)
    rare_specs = [
        (
            "legendary_animal",
            [
                "曦光毛团", "天星之羽", "盛宴毛毡", "围兜毛球",
                "玫色天鹅绒", "夜色天鹅绒", "贵族卷毛", "鹿冠毛团", "涅拉羽",
                "萦花绒团", "嫩绿萦芽绒团", "淡红萦芽绒团", "鹅黄萦芽绒团",
            ],
            ["miraland"],
            6,
            "稀有动物毛羽",
        ),
        (
            "rare_flora",
            [
                "晴日蝶兰/雨滴蝶兰", "烛融花/烛荧花", "日光果/星光果",
                "风旋果", "袋袋果", "浮冠果", "机芯果", "蓝鳞晶",
            ],
            ["miraland", "firework"],
            5,
            "稀有演化植物",
        ),
        (
            "rare_fish",
            ["纱裙鱼", "拉夫领鱼"],
            ["miraland"],
            3,
            "稀有鱼类钓点",
        ),
    ]
    rare_plans: list = []
    for slug, mats, m_ids, k, label in rare_specs:
        plans = gen.generate_for_materials(
            mats,
            map_ids=m_ids,
            top_k=k,
            route_id_prefix=f"gb_cat_rare_{slug}",
        )
        save_plans(plans)
        rare_plans.extend(plans)

    # 4. Curated multi-route playlists (route_collection)
    wf_plans = (
        by_region["florawish"] + by_region["breezy"] + by_region["stonewoods"]
        + by_region["abandoned"] + by_region["wishing"]
    )
    iz_plans = by_region["gianttree"] + by_region["snailcity"] + by_region["boneyard"]
    cc_plans = by_region["cicia_city"] + by_region["hermes"] + by_region["hermes_marsh"]
    is_plans = by_region["firework"] + by_region["serenity"] + by_region["danqing"] + by_region["wanxiang"]
    global_top = sorted(wf_plans + iz_plans + cc_plans + is_plans, key=lambda r: r.efficiency_per_min, reverse=True)[:28]

    save_collection(global_top, "gb_col_01_all_global", f"【姜饼人合集】全地图高密度大丰收总合集（{len(global_top)}条）")
    save_collection(wf_plans, "gb_col_02_wishfield", f"【姜饼人合集】心愿原野·全区域材料大丰收（{len(wf_plans)}条）")
    save_collection(iz_plans, "gb_col_03_izhan", f"【姜饼人合集】伊赞之土·巨木之森与埋骨地大丰收（{len(iz_plans)}条）")
    save_collection(cc_plans, "gb_col_04_cicia", f"【姜饼人合集】西西亚·西西亚城与茜尔梅斯大丰收（{len(cc_plans)}条）")
    save_collection(is_plans, "gb_col_05_islands", f"【姜饼人合集】群岛秘境·花焰/无忧/丹青/万相大丰收（{len(is_plans)}条）")
    save_collection(rare_plans, "gb_col_06_legendary_daily", f"【姜饼人合集】每日传奇动物与稀有材料综合巡猎（{len(rare_plans)}条）")
    save_collection(by_cat["plant"], "gb_col_07_fast_plants", f"【姜饼人合集】全植物高密采集跑图合集（{len(by_cat['plant'])}条）")
    save_collection(by_cat["insect"], "gb_col_08_insects", f"【姜饼人合集】全昆虫高密捕捉合集（{len(by_cat['insect'])}条）")
    save_collection(by_cat["animal"], "gb_col_09_animals", f"【姜饼人合集】全动物清洁撸毛合集（{len(by_cat['animal'])}条）")
    save_collection(by_cat["fish"], "gb_col_10_fishing", f"【姜饼人合集】全鱼类高密垂钓合集（{len(by_cat['fish'])}条）")

    print(f"Built full Gingerbread library in {out_dir}: {saved_routes} routes + {saved_collections} collections!")
    return 0


def build_aoe_library(gen: MaterialRouteGenerator, out_dir: Path) -> int:
    """Build curated Tier 1 range-gathering route sets & playlists under resource/routes/aoe."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for old_f in out_dir.glob("aoe_*.json"):
        old_f.unlink(missing_ok=True)

    saved_routes = 0
    saved_collections = 0

    def save_plans(plans):
        nonlocal saved_routes
        for p in plans:
            rp = out_dir / f"{p.route_doc['id']}.json"
            rp.write_text(json.dumps(p.route_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            saved_routes += 1

    def save_collection(plans, col_id: str, title: str):
        nonlocal saved_collections
        if not plans:
            return
        col_doc = gen.build_route_collection(plans, col_id, title)
        (out_dir / f"{col_id}.json").write_text(
            json.dumps(col_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        saved_collections += 1

    wf_regions = ["花愿镇", "微风绿野", "小石树田村", "石树田无人区", "祈愿树林"]
    iz_regions = ["巨木之森", "蜗牛城", "埋骨地"]
    cc_regions = ["西西亚城", "茜尔梅斯", "茜尔梅斯·浊息之沼"]
    island_maps = ["firework", "serenity", "danqing", "wanxiang"]

    # 1. 森之涟 · 芳间巡游（植物 15m 双倍催熟）
    plant_wf = gen.generate_for_suit(
        "firefly_elf_regrow", map_ids=["miraland"], regions=wf_regions,
        top_k=5, route_id_prefix="aoe_plant_wf", title_label="森之涟双倍·心愿原野",
    )
    plant_iz = gen.generate_for_suit(
        "firefly_elf_regrow", map_ids=["miraland"], regions=iz_regions,
        top_k=5, route_id_prefix="aoe_plant_iz", title_label="森之涟双倍·伊赞之土",
    )
    plant_cc = gen.generate_for_suit(
        "firefly_elf_regrow", map_ids=["miraland"], regions=cc_regions,
        top_k=5, route_id_prefix="aoe_plant_cc", title_label="森之涟双倍·西西亚",
    )
    plant_is = gen.generate_for_suit(
        "firefly_elf_regrow", map_ids=island_maps,
        top_k=4, route_id_prefix="aoe_plant_is", title_label="森之涟双倍·群岛秘境",
    )
    plant_rare = gen.generate_for_suit(
        "firefly_elf_regrow",
        mode="target",
        materials=[
            "晴日蝶兰/雨滴蝶兰", "烛融花/烛荧花", "日光果/星光果",
            "风旋果", "袋袋果", "浮冠果", "机芯果", "蓝鳞晶",
        ],
        map_ids=["miraland", "firework"],
        top_k=5,
        route_id_prefix="aoe_plant_rare",
        title_label="森之涟双倍·稀有演化植物",
    )
    for grp in (plant_wf, plant_iz, plant_cc, plant_is, plant_rare):
        save_plans(grp)

    # 2. 仙踪绮遇 · 洁净魔法（动物 26.5m 瞬清）
    animal_wf = gen.generate_for_suit(
        "godmother", map_ids=["miraland"], regions=wf_regions,
        top_k=5, route_id_prefix="aoe_animal_wf", title_label="仙踪动物清·心愿原野",
    )
    animal_iz = gen.generate_for_suit(
        "godmother", map_ids=["miraland"], regions=iz_regions,
        top_k=4, route_id_prefix="aoe_animal_iz", title_label="仙踪动物清·伊赞之土",
    )
    animal_cc = gen.generate_for_suit(
        "godmother", map_ids=["miraland"], regions=cc_regions,
        top_k=4, route_id_prefix="aoe_animal_cc", title_label="仙踪动物清·西西亚",
    )
    animal_is = gen.generate_for_suit(
        "godmother", map_ids=island_maps,
        top_k=3, route_id_prefix="aoe_animal_is", title_label="仙踪动物清·群岛秘境",
    )
    animal_rare = gen.generate_for_suit(
        "godmother",
        mode="target",
        materials=[
            "曦光毛团", "天星之羽", "盛宴毛毡", "围兜毛球",
            "玫色天鹅绒", "夜色天鹅绒", "贵族卷毛", "鹿冠毛团", "涅拉羽",
            "萦花绒团", "嫩绿萦芽绒团", "淡红萦芽绒团", "鹅黄萦芽绒团",
        ],
        map_ids=["miraland"],
        top_k=6,
        route_id_prefix="aoe_animal_rare",
        title_label="仙踪动物清·传奇稀有毛羽",
    )
    for grp in (animal_wf, animal_iz, animal_cc, animal_is, animal_rare):
        save_plans(grp)

    # 3. 栖骨生花 · 璨花捕影（昆虫 40m 立方体瞬捕）
    insect_wf = gen.generate_for_suit(
        "bonebloom", map_ids=["miraland"], regions=wf_regions,
        top_k=5, route_id_prefix="aoe_insect_wf", title_label="栖骨捕虫·心愿原野",
    )
    insect_iz = gen.generate_for_suit(
        "bonebloom", map_ids=["miraland"], regions=iz_regions,
        top_k=4, route_id_prefix="aoe_insect_iz", title_label="栖骨捕虫·伊赞之土",
    )
    insect_cc = gen.generate_for_suit(
        "bonebloom", map_ids=["miraland"], regions=cc_regions,
        top_k=4, route_id_prefix="aoe_insect_cc", title_label="栖骨捕虫·西西亚",
    )
    insect_is = gen.generate_for_suit(
        "bonebloom", map_ids=island_maps,
        top_k=3, route_id_prefix="aoe_insect_is", title_label="栖骨捕虫·群岛秘境",
    )
    for grp in (insect_wf, insect_iz, insect_cc, insect_is):
        save_plans(grp)

    # 4. 花影心期 · 栖林沐光（80m 走廊聚虫 + 初始网 / 栖骨生花一网收）
    fl_basic_wf = gen.generate_for_suit(
        "forest_light", map_ids=["miraland"], regions=wf_regions,
        top_k=4, route_id_prefix="aoe_fl_basic_wf", title_label="花影聚虫(初始网)·心愿原野",
    )
    fl_basic_iz = gen.generate_for_suit(
        "forest_light", map_ids=["miraland"], regions=iz_regions,
        top_k=4, route_id_prefix="aoe_fl_basic_iz", title_label="花影聚虫(初始网)·伊赞之土",
    )
    fl_basic_cc = gen.generate_for_suit(
        "forest_light", map_ids=["miraland"], regions=cc_regions,
        top_k=4, route_id_prefix="aoe_fl_basic_cc", title_label="花影聚虫(初始网)·西西亚",
    )
    fl_basic_is = gen.generate_for_suit(
        "forest_light", map_ids=island_maps,
        top_k=2, route_id_prefix="aoe_fl_basic_is", title_label="花影聚虫(初始网)·群岛秘境",
    )
    fl_bb_wf = gen.generate_for_suit(
        "forest_light_bonebloom", map_ids=["miraland"], regions=wf_regions,
        top_k=4, route_id_prefix="aoe_fl_bb_wf", title_label="花影+栖骨联捕·心愿原野",
    )
    fl_bb_iz = gen.generate_for_suit(
        "forest_light_bonebloom", map_ids=["miraland"], regions=iz_regions,
        top_k=4, route_id_prefix="aoe_fl_bb_iz", title_label="花影+栖骨联捕·伊赞之土",
    )
    fl_bb_cc = gen.generate_for_suit(
        "forest_light_bonebloom", map_ids=["miraland"], regions=cc_regions,
        top_k=4, route_id_prefix="aoe_fl_bb_cc", title_label="花影+栖骨联捕·西西亚",
    )
    fl_bb_is = gen.generate_for_suit(
        "forest_light_bonebloom", map_ids=island_maps,
        top_k=2, route_id_prefix="aoe_fl_bb_is", title_label="花影+栖骨联捕·群岛秘境",
    )
    for grp in (fl_basic_wf, fl_basic_iz, fl_basic_cc, fl_basic_is, fl_bb_wf, fl_bb_iz, fl_bb_cc, fl_bb_is):
        save_plans(grp)

    # 5. Curated playlists (route_collection)
    all_plant = plant_wf + plant_iz + plant_cc + plant_is
    all_animal = animal_wf + animal_iz + animal_cc + animal_is
    all_insect = insect_wf + insect_iz + insect_cc + insect_is
    all_fl_basic = fl_basic_wf + fl_basic_iz + fl_basic_cc + fl_basic_is
    all_fl_bb = fl_bb_wf + fl_bb_iz + fl_bb_cc + fl_bb_is

    save_collection(all_plant, "aoe_col_01_firefly_plants", f"【森之涟合集】全地图植物 15m 双倍催熟速刷（{len(all_plant)}条）")
    save_collection(plant_rare, "aoe_col_02_firefly_rare_plants", f"【森之涟合集】稀有演化植物双倍催熟巡猎（{len(plant_rare)}条）")
    save_collection(all_animal, "aoe_col_03_godmother_animals", f"【仙踪绮遇合集】全地图动物 26.5m 移动瞬清（{len(all_animal)}条）")
    save_collection(animal_rare, "aoe_col_04_godmother_rare_animals", f"【仙踪绮遇合集】传奇稀有动物 26.5m 巡猎（{len(animal_rare)}条）")
    save_collection(all_insect, "aoe_col_05_bonebloom_insects", f"【栖骨生花合集】全地图昆虫 40m 立方瞬捕（{len(all_insect)}条）")
    save_collection(all_fl_basic, "aoe_col_06_forestlight_basic", f"【花影心期合集】80m 走廊聚虫 + 初始捕虫网收网（{len(all_fl_basic)}条）")
    save_collection(all_fl_bb, "aoe_col_07_forestlight_bonebloom", f"【花影+栖骨合集】80m 走廊聚虫一网全收（{len(all_fl_bb)}条）")

    print(f"Built Tier 1 AOE library in {out_dir}: {saved_routes} routes + {saved_collections} collections!")
    for name, grp in [
        ("森之涟·植物双倍", all_plant),
        ("森之涟·稀有植物", plant_rare),
        ("仙踪绮遇·动物瞬清", all_animal),
        ("仙踪绮遇·传奇动物", animal_rare),
        ("栖骨生花·立方捕虫", all_insect),
        ("花影心期·初始网", all_fl_basic),
        ("花影+栖骨联捕", all_fl_bb),
    ]:
        if grp:
            tot_y = sum(p.effective_yield or p.total_count for p in grp)
            tot_s = sum(p.estimated_seconds for p in grp)
            rate = tot_y * 60.0 / max(1.0, tot_s)
            print(f"  - {name}: {len(grp)} routes, yield={tot_y}, time={tot_s/60:.1f}min, avg={rate:.1f}/min")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate Gingerbread-Man material collection routes from Pear-Pal 3D spawners and terrain."
    )
    parser.add_argument(
        "--mode",
        choices=("target", "max-yield", "list-materials", "build-library", "build-aoe-library"),
        default="target",
        help="Generation mode: 'target', 'max-yield', 'list-materials', 'build-library', or 'build-aoe-library'.",
    )
    parser.add_argument(
        "--suit",
        choices=tuple(GATHER_SUIT_SPECS.keys()),
        default="gingerbread",
        help="Gathering suit profile (gingerbread, firefly_elf_regrow, firefly_elf, godmother, bonebloom, forest_light, forest_light_bonebloom).",
    )
    parser.add_argument(
        "--materials",
        default="",
        help="Comma-separated material names, catalog IDs, or categories (plant/insect/animal/fish).",
    )
    parser.add_argument(
        "--maps",
        default="",
        help="Optional comma-separated map IDs (miraland,wanxiang,firework,serenity,danqing).",
    )
    parser.add_argument(
        "--regions",
        default="",
        help="Optional comma-separated region or province names (e.g. 花愿镇,巨木之森).",
    )
    parser.add_argument("--top-k", type=int, default=5, help="Max routes to generate.")
    parser.add_argument("--quota", type=int, default=None, help="Target item count quota.")
    parser.add_argument("--radius", type=float, default=13.8, help="Safe Gingerbread cover radius in meters.")
    parser.add_argument("--fish-casts", type=int, default=1, help="Fishing catches per fishing spot.")
    parser.add_argument(
        "--output-dir",
        default=str(ROOT / "config/routes"),
        help="Directory to save generated route JSONs and route_collection manifest.",
    )
    parser.add_argument("--prefix", default="gb_auto", help="Route ID prefix.")
    parser.add_argument("--no-save", action="store_true", help="Print summary without writing JSON files.")
    parser.add_argument("--json-stdout", action="store_true", help="Output generated routes and stats as JSON.")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    spec = GingerbreadSpec(
        safe_radius_m=args.radius,
        pass_radius_m=min(15.0, args.radius + 0.7),
        fish_casts_per_spot=args.fish_casts,
    )
    gen = MaterialRouteGenerator(ROOT, spec=spec)

    if args.mode == "list-materials":
        by_kind: dict[str, list[str]] = {}
        for cid, info in sorted(gen.catalog.catalogs.items(), key=lambda kv: int(kv[0])):
            by_kind.setdefault(info["kind"], []).append(f"{info['name']}(id={cid}, {info['count']})")
        for k, items in by_kind.items():
            print(f"=== {KIND_LABELS.get(k, k)} ({len(items)}) ===")
            print("  " + ", ".join(items))
        return 0

    if args.mode == "build-library":
        lib_dir = (
            ROOT / "resource/routes/gingerbread"
            if args.output_dir == str(ROOT / "config/routes")
            else Path(args.output_dir)
        )
        return build_full_library(gen, lib_dir)

    if args.mode == "build-aoe-library":
        lib_dir = (
            ROOT / "resource/routes/aoe"
            if args.output_dir == str(ROOT / "config/routes")
            else Path(args.output_dir)
        )
        return build_aoe_library(gen, lib_dir)

    map_ids = [m.strip() for m in args.maps.split(",") if m.strip()] or None
    regions = [r.strip() for r in args.regions.split(",") if r.strip()] or None
    suit_spec = GATHER_SUIT_SPECS[args.suit]
    if args.suit != "gingerbread":
        queries = [m.strip() for m in args.materials.split(",") if m.strip()]
        if args.mode == "target" and not queries:
            parser.error("--materials is required when --mode=target")
        plans = gen.generate_for_suit(
            args.suit,
            mode=args.mode,
            materials=queries if args.mode == "target" else None,
            map_ids=map_ids,
            regions=regions,
            top_k=args.top_k,
            quota=args.quota,
            radius_override=args.radius if args.radius != 13.8 else None,
            route_id_prefix=args.prefix,
        )
        col_title = (
            f"【{suit_spec.short_label}速刷】{'/'.join(queries[:2])}（共{len(plans)}条）"
            if args.mode == "target"
            else f"【{suit_spec.short_label}】高密采集清单（共{len(plans)}条）"
        )
    elif args.mode == "target":
        queries = [m.strip() for m in args.materials.split(",") if m.strip()]
        if not queries:
            parser.error("--materials is required when --mode=target")
        plans = gen.generate_for_materials(
            queries,
            map_ids=map_ids,
            regions=regions,
            top_k=args.top_k,
            quota=args.quota,
            route_id_prefix=args.prefix,
        )
        col_title = f"【姜饼人速刷】{'/'.join(queries[:2])}（共{len(plans)}条）"
    else:
        plans = gen.generate_max_yield(
            map_ids=map_ids,
            regions=regions,
            top_k=args.top_k,
            route_id_prefix=args.prefix,
        )
        col_title = f"【姜饼人大丰收】高密度综合采集清单（共{len(plans)}条）"

    out_dir = Path(args.output_dir)
    col_id = f"{args.prefix}_collection"
    col_doc = gen.build_route_collection(plans, col_id, col_title) if plans else None
    if not args.no_save and plans:
        out_dir.mkdir(parents=True, exist_ok=True)
        for p in plans:
            rp = out_dir / f"{p.route_doc['id']}.json"
            rp.write_text(json.dumps(p.route_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if col_doc:
            (out_dir / f"{col_id}.json").write_text(
                json.dumps(col_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

    if args.json_stdout:
        payload = {
            "routes": [p.route_doc for p in plans],
            "collection": col_doc,
            "summaries": [
                {
                    "id": p.route_doc["id"],
                    "title": p.route_doc["title"],
                    "map": p.checkpoint.map_id,
                    "region": p.checkpoint.region,
                    "checkpoint": p.checkpoint.name,
                    "target_count": p.target_count,
                    "total_count": p.total_count,
                    "counts_by_name": p.counts_by_name,
                    "counts_by_kind": p.counts_by_kind,
                    "walk_distance_m": p.walk_distance_m,
                    "estimated_seconds": p.estimated_seconds,
                    "efficiency_per_min": p.efficiency_per_min,
                    "covered_points": [
                        {
                            "name": cp.name,
                            "kind": cp.kind,
                            "x": cp.x,
                            "y": cp.y,
                            "z": cp.z,
                        }
                        for cp in p.covered_points
                    ],
                }
                for p in plans
            ],
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 0

    for idx, p in enumerate(plans, 1):
        top_items = ", ".join(f"{k}×{v}" for k, v in sorted(p.counts_by_name.items(), key=lambda x: -x[1])[:6])
        kinds_str = ", ".join(f"{KIND_LABELS.get(k, k)}×{v}" for k, v in p.counts_by_kind.items())
        print(
            f"[{idx}] {p.route_doc['title']} | map={p.checkpoint.map_id} | "
            f"target={p.target_count}, total={p.total_count} ({kinds_str}) | "
            f"walk={p.walk_distance_m}m, time={p.estimated_seconds}s, rate={p.efficiency_per_min}/min\n"
            f"    明细: {top_items}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
