"""Wardrobe inventory merging and account persistence for 服装焕新 (RenewalScanner)."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone

from .glyph_match import clean_clothing_name
from .progress import wardrobe_snapshot, wardrobe_snapshot_key
from .renewal_rail_nav import ACCESSORY_PARTS
from .scanner import MAKEUP_PARTS


def default_scoring() -> dict:
    return {
        "schema_version": 1,
        "heart": {
            "flat": [0, 0, 0, 0, 0],
            "stat": [0, 0, 0, 0, 0, 0],
            "part": [0, 0, 0, 0, 0, 0],
            "display": 0,
        },
        "levels": {},
        "rank_thresholds": {},
    }


def owned_groups_from_role(role: dict, scoring: dict) -> set[str]:
    snapshot = wardrobe_snapshot(role)
    game_items = scoring.get("game_items") or {}
    owned: set[str] = set()
    for state in (snapshot.get("parts") or {}).values():
        if not isinstance(state, dict):
            continue
        for row in state.get("items") or []:
            for iid in row.get("item_ids") or []:
                meta = game_items.get(str(iid))
                if meta and meta.get("group"):
                    owned.add(str(meta["group"]))
    return owned


def _index_part_groups_and_ids(
    parts: dict,
    game_items: dict,
) -> tuple[dict[str, set[str]], dict[str, set[int]]]:
    groups_by_part: dict[str, set[str]] = {}
    ids_by_part: dict[str, set[int]] = {}
    for part_code, pstate in parts.items():
        if not isinstance(pstate, dict):
            continue
        gset: set[str] = set()
        iset: set[int] = set()
        for row in pstate.get("items") or []:
            if not isinstance(row, dict):
                continue
            for iid in row.get("item_ids") or []:
                iset.add(int(iid))
                meta = game_items.get(str(iid))
                if meta and meta.get("group"):
                    gset.add(str(meta["group"]))
        groups_by_part[str(part_code)] = gset
        ids_by_part[str(part_code)] = iset
    return groups_by_part, ids_by_part


def _incremental_needs_merge(
    prev_inv: dict,
    game_items: dict,
    model,
    wb_catalog,
    scanned_renewed: dict[str, bool],
    *,
    mode: str = "incremental",
    summary_parts: dict | None = None,
) -> bool:
    inv_parts = prev_inv["parts"]
    if mode == "full" and isinstance(summary_parts, dict):
        for cid, pinfo in summary_parts.items():
            if isinstance(pinfo, dict) and pinfo.get("complete") and cid != "acc":
                if not bool((inv_parts.get(cid) or {}).get("complete")):
                    return True
    inv_groups, inv_ids = _index_part_groups_and_ids(inv_parts, game_items)
    for grp, is_renewed in scanned_renewed.items():
        meta = model.group_meta.get(grp)
        if not meta:
            continue
        pcode = meta["part"]
        if grp not in inv_groups.get(pcode, ()) and meta["base_gid"] not in inv_ids.get(pcode, ()):
            return True
        reward_gid = meta.get("reward_gid")
        if is_renewed and reward_gid and reward_gid not in inv_ids.get(pcode, ()):
            return True
    p278_raw = inv_parts.get("278")
    if isinstance(p278_raw, dict) and p278_raw.get("complete"):
        ids278 = inv_ids.get("278", set())
        for entry in wb_catalog.infer_suit_handhelds(inv_parts):
            iids = [int(x) for x in entry.get("item_ids") or []]
            if iids and not any(i in ids278 for i in iids):
                return True
    return False


def merge_wardrobe_inventory(
    *,
    data: dict,
    now: str,
    mode: str,
    started_at: str,
    account_uid,
    scoring: dict,
    model,
    wb_catalog,
    scanned_renewed: dict[str, bool],
    summary_parts: dict,
    summary_complete: bool,
) -> tuple[int, bool]:
    """Merge scanned clothes & renewed rewards into ``wardrobe.inventory`` / ``last_scan``."""
    wardrobe = data.setdefault("wardrobe", {})
    prev_inv = wardrobe.get("inventory")
    prev_last = wardrobe.get("last_scan")
    game_items = scoring.get("game_items") or {}

    # Short-circuit before deepcopying multi-MB inventory JSON when there are zero additions
    # and no newly completed parts to mark (both incremental and full modes).
    if (
        isinstance(prev_inv, dict)
        and prev_inv.get("complete")
        and isinstance(prev_inv.get("parts"), dict)
        and not _incremental_needs_merge(
            prev_inv,
            game_items,
            model,
            wb_catalog,
            scanned_renewed,
            mode=mode,
            summary_parts=summary_parts,
        )
    ):
        return 0, True

    base = deepcopy(
        prev_inv
        if isinstance(prev_inv, dict) and isinstance(prev_inv.get("parts"), dict)
        else prev_last
        if isinstance(prev_last, dict) and isinstance(prev_last.get("parts"), dict)
        else None
    )
    if not isinstance(base, dict):
        base = {
            "schema_version": 2,
            "model_version": wb_catalog.version,
            "uid": account_uid,
            "label_fingerprint": wb_catalog.fingerprint,
            "sort": "rejuvenate_acquired_desc" if mode == "incremental" else "rejuvenate_full",
            "identity_policy": "compendium_ocr",
            "identity_verified": True,
            "scan_source": "rejuvenate",
            "started_at": started_at,
            "updated_at": now,
            "complete": False,
            "parts": {},
            "verified_parts": [],
            "skipped_categories": [],
        }
    parts: dict = base.setdefault("parts", {})
    existing_groups_by_part, existing_ids_by_part = _index_part_groups_and_ids(parts, game_items)

    def ensure_part(pcode: str) -> dict:
        pstate = parts.get(pcode)
        if not isinstance(pstate, dict):
            pname = (wb_catalog.parts.get(pcode) or {}).get("name") or model.category_name(pcode)
            pstate = {
                "name": pname,
                "items": [],
                "scanned_count": 0,
                "reused_count": 0,
                "ambiguous_count": 0,
                "unconfirmed_count": 0,
                "complete": False,
            }
            parts[pcode] = pstate
        existing_groups_by_part.setdefault(pcode, set())
        existing_ids_by_part.setdefault(pcode, set())
        return pstate

    added = 0
    for grp, is_renewed in scanned_renewed.items():
        meta = model.group_meta.get(grp)
        if not meta:
            continue
        pcode = meta["part"]
        pstate = ensure_part(pcode)
        items = list(pstate.get("items") or [])
        if grp not in existing_groups_by_part[pcode] and meta["base_gid"] not in existing_ids_by_part[pcode]:
            items.append({
                "class_id": -1,
                "item_ids": [meta["base_gid"]],
                "names": [meta["name"]],
                "qualities": [meta["quality"]],
                "source": "rejuvenate_ocr",
            })
            existing_groups_by_part[pcode].add(grp)
            existing_ids_by_part[pcode].add(meta["base_gid"])
            added += 1
        reward_gid = meta.get("reward_gid")
        if is_renewed and reward_gid and reward_gid not in existing_ids_by_part[pcode]:
            items.append({
                "class_id": -1,
                "item_ids": [reward_gid],
                "names": [meta.get("reward_name") or meta["name"]],
                "qualities": [int(meta.get("reward_quality") or meta["quality"])],
                "source": "rejuvenate_renewed",
            })
            existing_ids_by_part[pcode].add(reward_gid)
            added += 1
        pstate["items"] = items

    if mode == "full":
        for cid, pinfo in summary_parts.items():
            if not isinstance(pinfo, dict) or not pinfo.get("complete") or cid == "acc":
                continue
            ensure_part(cid)["complete"] = True

    p278 = parts.get("278")
    if isinstance(p278, dict) and p278.get("complete"):
        for entry in wb_catalog.infer_suit_handhelds(parts):
            iids = [int(x) for x in entry.get("item_ids") or []]
            if iids and not any(i in existing_ids_by_part["278"] for i in iids):
                p278.setdefault("items", []).append(entry)
                existing_ids_by_part["278"].update(iids)
                added += 1

    verified_parts = list(base.get("verified_parts") or [])
    for pcode, pstate in parts.items():
        if not isinstance(pstate, dict):
            continue
        items = list(pstate.get("items") or [])
        pstate["scanned_count"] = len(items)
        pstate["ambiguous_count"] = sum(len(item.get("item_ids") or []) > 1 for item in items)
        pstate["unconfirmed_count"] = sum(
            item.get("source") == "compendium_ocr_unconfirmed" for item in items
        )
        if pstate.get("complete") and pcode not in verified_parts:
            verified_parts.append(pcode)

    non_makeup_parts = [
        m["id"] for m in model.majors if not m.get("skip") and m["id"] != "acc"
    ] + sorted(ACCESSORY_PARTS)
    all_non_makeup_complete = all(bool((parts.get(p) or {}).get("complete")) for p in non_makeup_parts)
    has_makeup = all(bool((parts.get(p) or {}).get("complete")) for p in MAKEUP_PARTS)
    base["updated_at"] = now
    base["scanned_count"] = sum(int((p or {}).get("scanned_count") or 0) for p in parts.values() if isinstance(p, dict))
    base["ambiguous_count"] = sum(int((p or {}).get("ambiguous_count") or 0) for p in parts.values() if isinstance(p, dict))
    base["unconfirmed_count"] = sum(int((p or {}).get("unconfirmed_count") or 0) for p in parts.values() if isinstance(p, dict))
    base["completed_parts"] = sum(bool((p or {}).get("complete")) for p in parts.values() if isinstance(p, dict))
    base["total_parts"] = len(non_makeup_parts) + (len(MAKEUP_PARTS) if has_makeup else 0)
    base["verified_parts"] = verified_parts
    base["complete"] = bool(base.get("complete") or (mode == "full" and all_non_makeup_complete and summary_complete))

    wardrobe["last_scan"] = base
    if base["complete"]:
        wardrobe["inventory"] = base
    return added, bool(base["complete"])


def merge_pending_review(prev_pending: list | None, new_pending: list, *, limit: int = 30) -> list[dict]:
    if not isinstance(prev_pending, list) or not prev_pending:
        return list(new_pending)
    seen_keys = {
        (str(item.get("part") or ""), clean_clothing_name(item.get("ocr_name") or ""))
        for item in new_pending
        if isinstance(item, dict)
    }
    merged = list(new_pending)
    for old_item in prev_pending:
        if not isinstance(old_item, dict):
            continue
        key = (str(old_item.get("part") or ""), clean_clothing_name(old_item.get("ocr_name") or ""))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        merged.append(old_item)
        if len(merged) >= limit:
            break
    return merged


def persist_renewal_scan(
    *,
    account,
    mode: str,
    started_at: str,
    scoring_catalog: dict,
    model,
    wb_catalog,
    scanned_levels: dict[str, int],
    scanned_renewed: dict[str, bool],
    summary: dict,
    saved_added: int,
    saved_levels: int,
) -> tuple[int, int]:
    """Persist scanned levels, merged wardrobe inventory, and renewal summary to account state."""
    now = datetime.now(timezone.utc).isoformat()
    summary["updated_at"] = now
    saved: dict[str, int] = {}

    def update(data):
        wardrobe = data.setdefault("wardrobe", {})
        scoring = wardrobe.get("scoring")
        if not isinstance(scoring, dict) or scoring.get("schema_version") != 1:
            scoring = default_scoring()
            levels = scoring.setdefault("levels", {})
            changed_levels = 0
            for grp, lv in scanned_levels.items():
                key, val = str(grp), int(lv)
                if levels.get(key) != val:
                    levels[key] = val
                    changed_levels += 1
            scoring["updated_at"] = now
            wardrobe["scoring"] = scoring
        else:
            orig_levels = scoring.get("levels") or {}
            changed_levels = sum(
                orig_levels.get(str(grp)) != int(lv)
                for grp, lv in scanned_levels.items()
            )
            if changed_levels > 0 or not scoring.get("updated_at"):
                scoring = deepcopy(scoring)
                levels = scoring.setdefault("levels", {})
                for grp, lv in scanned_levels.items():
                    levels[str(grp)] = int(lv)
                scoring["updated_at"] = now
                wardrobe["scoring"] = scoring

        added, _inv_complete = merge_wardrobe_inventory(
            data=data,
            now=now,
            mode=mode,
            started_at=started_at,
            account_uid=account.uid,
            scoring=scoring_catalog,
            model=model,
            wb_catalog=wb_catalog,
            scanned_renewed=scanned_renewed,
            summary_parts=summary.get("parts") or {},
            summary_complete=bool(summary.get("complete")),
        )
        saved.update(added=added, levels=changed_levels)
        summary["added_items"] = saved_added + added
        summary["updated_levels"] = saved_levels + changed_levels
        summary_copy = dict(summary)
        if mode == "incremental":
            prev_pending = (
                (wardrobe.get("renewal_scan") or {}).get("pending_review")
                if isinstance(wardrobe.get("renewal_scan"), dict)
                else None
            )
            summary_copy["pending_review"] = merge_pending_review(
                prev_pending,
                list(summary_copy.get("pending_review") or []),
            )
        wardrobe["renewal_scan"] = summary_copy

        if summary.get("complete"):
            cn = (((data.get("observations") or {}).get("pearpal_notebook") or {}).get("summary") or {}).get("cloth_num")
            if cn is not None:
                wardrobe["pearpal_cloth_num"] = cn

        mats = data.setdefault("materials", {})
        wb_key = wardrobe_snapshot_key(data)
        if wb_key and (changed_levels > 0 or added > 0 or not mats.get("renewal_baseline_key")):
            mats["renewal_baseline_key"] = f"{wb_key}|{scoring.get('updated_at') or now}"
            mats["renewal_consumed"] = {}
        if wb_key and (added > 0 or not mats.get("wardrobe_baseline_key")):
            mats["wardrobe_baseline_key"] = wb_key
            mats["crafted_consumed"] = {}

    account.update(update)
    return saved_added + saved.get("added", 0), saved_levels + saved.get("levels", 0)
