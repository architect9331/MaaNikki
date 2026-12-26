"""Pure crafting/renewal material requirement calculations and history recording."""
from __future__ import annotations

import json
import math

from account_state import AccountState, game_day
from .backpack import renewal_source, wardrobe_snapshot, wardrobe_snapshot_key
from .dominance import strictly_dominated_standalone_ids
from .regions import (
    active_region_order,
    curve_region,
    is_all_regions_enabled,
    normalize_region_config,
    sketch_region,
)

MAX_LEVEL = 10
RENEWED_LEVEL = 11
COSMETIC_PARTS = {"281", "282", "283", "284", "285", "286"}
RENEWAL_TRACKED_KINDS = {"monster_glow"}
RENEWAL_TRACKED_IDS = {"50361309"}
SHINY_BUBBLE_ID = "50361309"
THREAD_ID = "3448636403"
BLING_ID = "992617511"


def load_catalogs():
    from data_paths import data_path
    crafting = json.loads(data_path("resource/data/crafting_catalog.json").read_text(encoding="utf-8"))
    scoring = json.loads(data_path("resource/data/wardrobe_scoring.json").read_text(encoding="utf-8"))
    return crafting, scoring


def owned_score_ids(role: dict, scoring: dict) -> set[str]:
    snapshot = wardrobe_snapshot(role)
    parts = snapshot.get("parts") or {}
    game_items = scoring.get("game_items") or {}
    owned = set()
    for state in parts.values():
        if not isinstance(state, dict):
            continue
        for row in state.get("items") or []:
            if not isinstance(row, dict) or row.get("source") == "selected_card_unconfirmed":
                continue
            item_ids = row.get("item_ids") or []
            entries = [game_items.get(str(gid)) for gid in item_ids]
            if not entries or any(not e for e in entries):
                continue
            meanings = {f"{e['score_id']}:{e['group']}:{e['glow_reward']}" for e in entries}
            if len(meanings) == 1:
                owned.add(str(entries[0]["score_id"]))
    return owned


def plan_mode(plan) -> str:
    """Normalize plan mode: ``all``, ``power`` or ``selected``."""
    if isinstance(plan, dict) and plan.get("mode") in ("power", "selected"):
        return plan["mode"]
    return "all"


def normalize_renewal_scope(scope) -> str:
    if scope in ("complete_suits", "five_star", "five_plus_four_suits", "four_plus", "all"):
        return str(scope)
    return "all"


def matches_renewal_scope(quality: int, in_suit: bool, scope: str, in_complete_suit: bool = False) -> bool:
    if scope == "complete_suits":
        return quality >= 4 and in_suit and in_complete_suit
    if scope == "five_star":
        return quality >= 5
    if scope == "five_plus_four_suits":
        return quality >= 5 or (quality == 4 and in_suit)
    if scope == "four_plus":
        return quality >= 4
    return True


def _build_cumulative_region_tiers(
    totals: dict[str, int],
    by_region: dict[str, dict[str, int]],
    order: list[str] | None,
) -> list[dict[str, int]]:
    """Convert per-region requirements into cumulative priority tiers clamped to ``totals``."""
    if not order:
        return [dict(totals)]
    tiers: list[dict[str, int]] = []
    running: dict[str, int] = {}
    for reg in order:
        reg_req = by_region.get(reg) or {}
        for mid, cnt in reg_req.items():
            running[mid] = running.get(mid, 0) + cnt
        clamped = {
            mid: min(cnt, totals.get(mid, 0))
            for mid, cnt in running.items()
            if min(cnt, totals.get(mid, 0)) > 0
        }
        tiers.append(clamped)
    tiers.append(dict(totals))
    return tiers


def owned_game_ids(role: dict) -> set[int]:
    """Return confirmed owned game_item IDs from the wardrobe snapshot."""
    snapshot = wardrobe_snapshot(role)
    parts = snapshot.get("parts") or {}
    owned: set[int] = set()
    for state in parts.values():
        if not isinstance(state, dict):
            continue
        for row in state.get("items") or []:
            if not isinstance(row, dict) or row.get("source") == "selected_card_unconfirmed":
                continue
            for gid in row.get("item_ids") or []:
                if isinstance(gid, int) or str(gid).isdigit():
                    owned.add(int(gid))
    return owned


def evolvable_suit_state(role: dict, crafting: dict, scoring: dict) -> tuple[set[str], set[str]]:
    """Return ``(evolvable_suit_ids, evo_done_suit_ids)`` for 4★/5★ craftable suits needing Copy 2."""
    owned_gids = owned_game_ids(role)
    suit_by_id = {str(s.get("id")): s for s in (scoring.get("suits") or []) if s.get("id")}
    suit_by_name = {str(s.get("name")): s for s in (scoring.get("suits") or []) if s.get("name")}
    sketch_scan = (role.get("materials") or {}).get("sketch_scan") or {}
    scan_evo_done = {str(s) for s in (sketch_scan.get("evo_crafted_suit_ids") or [])}

    evolvable: set[str] = set()
    evo_done: set[str] = set()
    seen_suits: set[str] = set()
    for sketch in crafting.get("sketches") or []:
        if sketch.get("category") != "suit":
            continue
        suit_id = str(sketch.get("suit_id") or "")
        suit_name = str(sketch.get("suit_name") or "")
        key = suit_id or suit_name
        if not key or key in seen_suits:
            continue
        seen_suits.add(key)
        smeta = suit_by_id.get(suit_id) or suit_by_name.get(suit_name)
        if not smeta:
            continue
        evos = [v for v in (smeta.get("variants") or []) if v.get("kind") == "evo"]
        if not evos:
            continue
        evolvable.add(key)
        if key in scan_evo_done:
            evo_done.add(key)
            continue
        last_evo = max(evos, key=lambda v: int(v.get("stage") or 0))
        evo_gids = [int(g) for g in (last_evo.get("game_items") or []) if isinstance(g, int) or str(g).isdigit()]
        if evo_gids and all(g in owned_gids for g in evo_gids):
            evo_done.add(key)
    return evolvable, evo_done


def compute_crafting_requirements_tiered(
    role: dict,
    crafting: dict,
    scoring: dict,
) -> tuple[dict[str, int], list[dict[str, int]]]:
    """Return ``(totals, cumulative_tiers)`` for crafting with region filter, priority & Copy-2 evo."""
    owned = owned_score_ids(role, scoring)
    evolvable_suits, evo_done_suits = evolvable_suit_state(role, crafting, scoring)
    materials_state = role.get("materials") or {}
    plan = materials_state.get("crafting_plan")
    mode = plan_mode(plan)
    selected = mode == "selected"
    picked = {str(sid) for sid in (plan.get("sketch_ids") or [])} if selected else set()
    scope = materials_state.get("crafting_scope", "all")
    include_evo = bool(materials_state.get("crafting_include_evo", True))
    region_cfg = normalize_region_config(materials_state.get("crafting_regions"))
    enabled_regions = set(region_cfg["enabled"])
    all_regions = is_all_regions_enabled(region_cfg)
    mat_defs = crafting.get("materials") or {}
    sketches = crafting.get("sketches") or []
    dominated: set[str] = set()
    if mode == "power" and scope != "suits":
        available = owned | {str(sk["id"]) for sk in sketches}
        uncrafted = [str(sk["id"]) for sk in sketches if str(sk["id"]) not in owned]
        dominated = strictly_dominated_standalone_ids(scoring, uncrafted, available)
    totals: dict[str, int] = {}
    by_region: dict[str, dict[str, int]] = {}

    def _accumulate(sketch: dict, reg: str | None) -> None:
        bucket = by_region.setdefault(reg or "_other", {})
        for mid, cnt in (sketch.get("costs") or {}).items():
            key = str(mid)
            amount = int(cnt)
            totals[key] = totals.get(key, 0) + amount
            bucket[key] = bucket.get(key, 0) + amount

    for sketch in sketches:
        sid = str(sketch["id"])
        reg = sketch_region(sketch, mat_defs)
        if sid not in owned:
            if selected:
                include_c1 = sid in picked
            else:
                include_c1 = (
                    (scope != "suits" or sketch.get("category") == "suit")
                    and not (mode == "power" and sid in dominated)
                    and (all_regions or reg in enabled_regions)
                )
            if include_c1:
                _accumulate(sketch, reg)

        if sketch.get("category") == "suit":
            suit_key = str(sketch.get("suit_id") or sketch.get("suit_name") or "")
            if suit_key in evolvable_suits and suit_key not in evo_done_suits:
                evo_sid = f"evo:{sid}"
                include_c2 = False
                if selected:
                    include_c2 = evo_sid in picked
                elif mode == "all" and include_evo:
                    include_c2 = all_regions or reg in enabled_regions
                if include_c2:
                    _accumulate(sketch, reg)
    wb_key = wardrobe_snapshot_key(role)
    if not selected and wb_key and materials_state.get("wardrobe_baseline_key") == wb_key:
        consumed = materials_state.get("crafted_consumed") or {}
        for mid, used in consumed.items():
            if str(mid) in totals and int(used) > 0:
                totals[str(mid)] = max(0, totals[str(mid)] - int(used))
    tiers = _build_cumulative_region_tiers(totals, by_region, active_region_order(region_cfg))
    return totals, tiers


def compute_crafting_requirements(role: dict, crafting: dict, scoring: dict) -> dict[str, int]:
    return compute_crafting_requirements_tiered(role, crafting, scoring)[0]


def renewal_baseline_key(role: dict) -> str:
    """Saved levels or a new wardrobe read restart the renewal consumption ledger."""
    wb_key = wardrobe_snapshot_key(role)
    scoring = (role.get("wardrobe") or {}).get("scoring") or {}
    return f"{wb_key}|{scoring.get('updated_at') or ''}" if wb_key else ""


def level_cost(curve: dict, from_level: int, to_level: int) -> dict[str, int]:
    costs = curve.get("costs") or []
    if from_level >= to_level or to_level >= len(costs):
        return {}
    base = costs[from_level] if 0 <= from_level < len(costs) else {}
    return {
        str(mid): int(value) - int(base.get(mid, 0))
        for mid, value in (costs[to_level] or {}).items()
        if int(value) - int(base.get(mid, 0)) > 0
    }


def renewal_groups(role: dict, scoring: dict) -> list[dict]:
    """Owned clothing groups with their shared level, mirroring the client profile."""
    snapshot = wardrobe_snapshot(role)
    game_items = scoring.get("game_items") or {}
    items = scoring.get("items") or {}
    curves = scoring.get("curves") or []
    levels = ((role.get("wardrobe") or {}).get("scoring") or {}).get("levels") or {}
    groups: dict[str, dict] = {}
    for part, state in (snapshot.get("parts") or {}).items():
        if str(part) in COSMETIC_PARTS or not isinstance(state, dict):
            continue
        for row in state.get("items") or []:
            if not isinstance(row, dict) or row.get("source") == "selected_card_unconfirmed":
                continue
            entries = [game_items.get(str(gid)) for gid in row.get("item_ids") or []]
            if not entries or any(not e for e in entries):
                continue
            if len({f"{e['score_id']}:{e['group']}:{e['glow_reward']}" for e in entries}) != 1:
                continue
            entry = entries[0]
            group = groups.setdefault(str(entry["group"]), {"id": str(entry["group"]), "score_id": None, "reward": False})
            group["score_id"] = group["score_id"] or str(entry["score_id"])
            group["reward"] = group["reward"] or bool(entry.get("glow_reward"))
    suit_item_ids = {str(iid) for suit in (scoring.get("suits") or []) for iid in (suit.get("items") or [])}
    owned = owned_score_ids(role, scoring)
    complete_suit_item_ids: set[str] = set()
    for suit in scoring.get("suits") or []:
        parts = [
            str(iid) for iid in (suit.get("items") or [])
            if str(iid) in items and int(items[str(iid)].get("type", 0)) < 200
        ]
        if parts and all(pid in owned for pid in parts):
            complete_suit_item_ids.update(parts)
    material_names = scoring.get("material_names") or {}
    result = []
    for group in groups.values():
        item = items.get(group["score_id"] or "")
        if not item or int(item.get("type", 0)) >= 200 or int(item.get("curve", -1)) >= len(curves):
            continue
        curve = curves[int(item["curve"])]
        manual = levels.get(group["id"])
        level = RENEWED_LEVEL if group["reward"] else manual if isinstance(manual, int) and 0 <= manual <= RENEWED_LEVEL else 0
        renewable = bool(level_cost(curve, MAX_LEVEL, RENEWED_LEVEL))
        result.append({
            "id": group["id"],
            "score_id": group["score_id"],
            "quality": int(item.get("quality", 0)),
            "in_suit": group["score_id"] in suit_item_ids,
            "suit_complete": group["score_id"] in complete_suit_item_ids,
            "curve": curve,
            "level": level,
            "renewable": renewable,
            "region": curve_region(curve, material_names),
        })
    return result


def compute_renewal_requirement_tiers(
    role: dict,
    scoring: dict,
) -> tuple[dict[str, int], dict[str, int], list[dict[str, int]]]:
    """Return ``(totals, priority_totals, ordered_tiers)`` after subtracting consumption."""
    mats = role.get("materials") or {}
    plan = mats.get("renewal_plan") or {}
    mode = plan_mode(plan)
    scope = normalize_renewal_scope(mats.get("renewal_scope"))
    region_cfg = normalize_region_config(mats.get("renewal_regions"))
    enabled_regions = set(region_cfg["enabled"])
    all_regions = is_all_regions_enabled(region_cfg)
    selected = mode == "selected"
    targets = plan.get("targets") or {}
    priority_targets = plan.get("priority_targets") or {}
    groups = renewal_groups(role, scoring)
    dominated: set[str] = set()
    if mode == "power":
        owned_score = {g["score_id"] for g in groups}
        dominated = strictly_dominated_standalone_ids(scoring, owned_score, owned_score)
    totals: dict[str, int] = {}
    priority: dict[str, int] = {}
    by_region: dict[str, dict[str, int]] = {}
    for group in groups:
        top = RENEWED_LEVEL if group["renewable"] else MAX_LEVEL
        base_target: int | None = None
        if selected:
            wanted = targets.get(group["id"])
            if wanted in (MAX_LEVEL, RENEWED_LEVEL):
                base_target = min(int(wanted), top)
        else:
            if (
                not (mode == "power" and group["score_id"] in dominated)
                and matches_renewal_scope(group["quality"], group["in_suit"], scope, group["suit_complete"])
                and (all_regions or group.get("region") in enabled_regions)
            ):
                base_target = top
        prio_wanted = priority_targets.get(group["id"])
        p_target: int | None = None
        if isinstance(prio_wanted, int) and not isinstance(prio_wanted, bool) and prio_wanted > 0:
            p_target = min(int(prio_wanted), top)
        effective_target = max(base_target or 0, p_target or 0)
        if effective_target <= 0:
            continue
        bucket = by_region.setdefault(group.get("region") or "_other", {})
        for mid, cnt in level_cost(group["curve"], group["level"], effective_target).items():
            totals[mid] = totals.get(mid, 0) + cnt
            bucket[mid] = bucket.get(mid, 0) + cnt
        if p_target is not None and p_target > 0:
            for mid, cnt in level_cost(group["curve"], group["level"], p_target).items():
                priority[mid] = priority.get(mid, 0) + cnt
    key = renewal_baseline_key(role)
    if key and mats.get("renewal_baseline_key") == key:
        for mid, used in (mats.get("renewal_consumed") or {}).items():
            if str(mid) in totals and int(used) > 0:
                totals[str(mid)] = max(0, totals[str(mid)] - int(used))
    for mid in list(priority):
        capped = min(priority[mid], totals.get(mid, 0))
        if capped > 0:
            priority[mid] = capped
        else:
            del priority[mid]
    region_tiers = _build_cumulative_region_tiers(totals, by_region, active_region_order(region_cfg))
    return totals, priority, [priority, *region_tiers]


def compute_renewal_requirements_tiered(role: dict, scoring: dict) -> tuple[dict[str, int], dict[str, int]]:
    totals, priority, _ = compute_renewal_requirement_tiers(role, scoring)
    return totals, priority


def compute_renewal_requirements(role: dict, scoring: dict) -> dict[str, int]:
    return compute_renewal_requirements_tiered(role, scoring)[0]


def goal_requirements(
    goal: str,
    role: dict,
    crafting: dict,
    scoring: dict,
) -> dict[str, int]:
    """Materials a goal still needs, computed live from the wardrobe and plan data."""
    mats = role.get("materials") or {}
    if goal == "crafting":
        if not wardrobe_snapshot(role):
            return {}
        mat_defs = crafting.get("materials") or {}
        return {
            mid: count for mid, count in compute_crafting_requirements(role, crafting, scoring).items()
            if (mat_defs.get(mid) or {}).get("kind") == "monster_craft"
        }
    if goal == "renewal":
        if renewal_source(mats) == "targets":
            glow_plan = mats.get("glow_plan") or {}
            if glow_plan.get("completed") or glow_plan.get("enabled") is False:
                return {}
            return {str(mid): int(value) for mid, value in (glow_plan.get("targets") or {}).items() if int(value) > 0}
        if not wardrobe_snapshot(role):
            return {}
        return compute_renewal_requirements(role, scoring)
    return {}


def goal_priority_requirements(
    goal: str,
    role: dict,
    crafting: dict,
    scoring: dict,
) -> dict[str, int]:
    """Priority sub-requirements (e.g. from 搭配计算) that should be stocked before general goals."""
    if goal != "renewal":
        return {}
    mats = role.get("materials") or {}
    if renewal_source(mats) != "plan" or not wardrobe_snapshot(role):
        return {}
    _, prio = compute_renewal_requirements_tiered(role, scoring)
    return prio


def _goal_energy_summary(
    goal: str,
    role: dict,
    inventory: dict,
    crafting: dict,
    scoring: dict,
) -> tuple[int, int]:
    mat_defs = crafting.get("materials") or {}
    energy_total = 0
    missing_kinds = 0
    for mid, need in goal_requirements(goal, role, crafting, scoring).items():
        meta = mat_defs.get(str(mid)) or {}
        drop = int(meta.get("drop") or 0)
        energy = int(meta.get("energy") or 0)
        deficit = max(0, int(need) - int(inventory.get(str(mid), 0)))
        if deficit > 0 and drop > 0 and energy > 0:
            energy_total += math.ceil(deficit / drop) * energy
            missing_kinds += 1
    return energy_total, missing_kinds


def record_material_history(
    account: AccountState,
    crafting: dict,
    scoring: dict,
):
    """Record one daily point of remaining crafting/renewal energy for trend charts."""
    try:
        day = str(game_day())

        def update(data):
            inv = (data.get("materials") or {}).get("inventory") or {}
            mats = data.get("materials") or {}
            has_wb = bool(wardrobe_snapshot(data))
            has_renewal = renewal_source(mats) == "targets" or has_wb
            if not has_wb and not has_renewal:
                return
            point = {}
            if has_renewal:
                r_energy, r_missing = _goal_energy_summary("renewal", data, inv, crafting, scoring)
                point["renewal_energy"] = r_energy
                point["renewal_missing"] = r_missing
            if has_wb:
                c_energy, c_missing = _goal_energy_summary("crafting", data, inv, crafting, scoring)
                point["crafting_energy"] = c_energy
                point["crafting_missing"] = c_missing
            history = data.setdefault("observations", {}).setdefault("material_history", {})
            history[day] = point
            for old_day in sorted(history)[:-1000]:
                del history[old_day]

        account.update(update)
    except Exception:
        pass
