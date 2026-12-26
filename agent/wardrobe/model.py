"""Wardrobe Compendium identity catalog."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading

from .glyph_match import match_catalog_candidates

_JSON_CACHE_LOCK = threading.Lock()
_JSON_CACHE: dict[tuple[str, int, int], object] = {}
_JSON_CACHE_MAX = 32

_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE: dict[tuple, dict] = {}
_CATALOG_CACHE_MAX = 8


def _file_sig(path: Path) -> tuple[str, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not os.path.isfile(path):
        return None
    return (os.path.normcase(os.path.abspath(path)), int(st.st_mtime_ns), int(st.st_size))


def load_cached_json(path: str | Path, *, default=None):
    """Process-level (path, mtime_ns, size)-keyed cache for static read-only JSON metadata."""
    p = Path(path)
    sig = _file_sig(p)
    if sig is None:
        return {} if default is None else default
    with _JSON_CACHE_LOCK:
        cached = _JSON_CACHE.get(sig)
    if cached is not None:
        return cached
    data = json.loads(p.read_text(encoding="utf-8"))
    with _JSON_CACHE_LOCK:
        # Evict stale entries for the same path first, then oldest if full.
        stale = [k for k in _JSON_CACHE if k[0] == sig[0] and k != sig]
        for k in stale:
            _JSON_CACHE.pop(k, None)
        while len(_JSON_CACHE) >= _JSON_CACHE_MAX:
            _JSON_CACHE.pop(next(iter(_JSON_CACHE)))
        _JSON_CACHE[sig] = data
    return data


def _clone_rec(rec: dict) -> dict:
    return {
        "class_id": rec["class_id"],
        "item_ids": list(rec["item_ids"]),
        "names": list(rec["names"]),
        "qualities": list(rec["qualities"]),
    }


def _clean_name(value: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]", "", str(value or "")).replace("・", "·")


def _build_catalog_bundle(directory: Path, scoring_path: Path) -> dict:
    contract_path = directory / "model-contract.json"
    labels_path = directory / "labels.json"
    parts_path = directory / "parts.json"
    cache_key = (
        _file_sig(contract_path),
        _file_sig(labels_path),
        _file_sig(parts_path),
        _file_sig(scoring_path),
    )
    if all(sig is not None for sig in cache_key[:3]):
        with _CATALOG_CACHE_LOCK:
            cached = _CATALOG_CACHE.get(cache_key)
        if cached is not None:
            return cached

    contract = load_cached_json(contract_path)
    labels = load_cached_json(labels_path)
    parts = load_cached_json(parts_path)
    scoring = load_cached_json(scoring_path, default={})
    game_items = scoring.get("game_items") or {}

    by_part_name: dict[str, dict[str, dict]] = {}
    by_item_id: dict[int, dict] = {}
    class_by_part_item: dict[tuple[str, int], dict] = {}
    for part, entries in labels.items():
        part_s = str(part)
        for entry in entries:
            for iid in entry.get("item_ids", []):
                class_by_part_item[(part_s, int(iid))] = entry

    game_items_by_part: dict[str, list[tuple[str, dict]]] = {}
    for gid, g in game_items.items():
        p = str(g.get("part"))
        game_items_by_part.setdefault(p, []).append((gid, g))

    for part in parts:
        part_s = str(part)
        by_cname: dict[str, dict] = {}
        part_game_items = game_items_by_part.get(part_s, [])
        part_game_items.sort(key=lambda kv: (kv[0] != kv[1].get("group"), int(kv[0])))
        for gid, g in part_game_items:
            iid = int(gid)
            cname = _clean_name(g.get("name", ""))
            if not cname:
                continue
            label_entry = class_by_part_item.get((part_s, iid))
            class_id = int(label_entry["class_id"]) if label_entry else -1
            if cname not in by_cname:
                rec = {
                    "class_id": class_id,
                    "item_ids": [iid],
                    "names": [g["name"]],
                    "qualities": [int(g.get("quality", 3))],
                }
                by_cname[cname] = rec
            else:
                first_gid = str(by_cname[cname]["item_ids"][0])
                first_g = game_items.get(first_gid, {})
                if ((g.get("score_id"), g.get("group"), g.get("glow_reward"))
                        == (first_g.get("score_id"), first_g.get("group"), first_g.get("glow_reward"))):
                    if iid not in by_cname[cname]["item_ids"]:
                        by_cname[cname]["item_ids"].append(iid)
            by_item_id[iid] = by_cname[cname]

        for entry in labels.get(part_s, []):
            for name in entry.get("names", []):
                cname = _clean_name(name)
                if not cname:
                    continue
                if cname not in by_cname:
                    rec = {
                        "class_id": int(entry["class_id"]),
                        "item_ids": list(entry["item_ids"]),
                        "names": [name],
                        "qualities": list(entry["qualities"]),
                    }
                    by_cname[cname] = rec
                for iid in entry.get("item_ids", []):
                    by_item_id.setdefault(int(iid), by_cname[cname])

        by_part_name[part_s] = by_cname

    fallback_entries: dict[str, list[tuple[str, tuple[str, ...], None]]] = {
        part_s: [
            (key, tuple(str(i) for i in rec.get("item_ids") or ()) or (str(key),), None)
            for key, rec in table.items()
        ]
        for part_s, table in by_part_name.items()
    }

    # Pre-index 10-digit 102078xxxx handheld items and their sibling suit pieces (O(N) once).
    siblings_by_suffix: dict[str, list[str]] = {}
    for other, og in game_items.items():
        if len(other) == 10 and other.startswith("1020") and str(og.get("part")) not in ("278", "413"):
            siblings_by_suffix.setdefault(other[-4:], []).append(other)

    handheld_candidates: list[tuple[str, tuple[str, ...], dict]] = []
    for gid, g in sorted(game_items.items(), key=lambda kv: int(kv[0])):
        if str(g.get("part")) != "278" or len(gid) != 10 or not gid.startswith("102078"):
            continue
        siblings = tuple(s for s in siblings_by_suffix.get(gid[-4:], ()) if s != gid)
        if len(siblings) >= 6:
            rec = by_item_id.get(int(gid)) or {
                "class_id": -1,
                "item_ids": [int(gid)],
                "names": [g["name"]],
                "qualities": [int(g.get("quality", 4))],
            }
            handheld_candidates.append((gid, siblings, rec))

    bundle = {
        "version": contract["version"],
        "fingerprint": contract["label_fingerprint"],
        "labels": labels,
        "parts": parts,
        "game_items": game_items,
        "by_part_name": by_part_name,
        "by_item_id": by_item_id,
        "fallback_entries": fallback_entries,
        "handheld_candidates": handheld_candidates,
    }
    if all(sig is not None for sig in cache_key[:3]):
        with _CATALOG_CACHE_LOCK:
            while len(_CATALOG_CACHE) >= _CATALOG_CACHE_MAX:
                _CATALOG_CACHE.pop(next(iter(_CATALOG_CACHE)))
            _CATALOG_CACHE[cache_key] = bundle
    return bundle


class WardrobeCatalog:
    """Fast Compendium name lookup backed by deployed wardrobe labels and scoring metadata."""

    def __init__(self, directory, scoring_path=None):
        directory = Path(directory)
        if scoring_path is None:
            scoring_path = directory.parents[1] / "data/wardrobe_scoring.json"
        else:
            scoring_path = Path(scoring_path)
        bundle = _build_catalog_bundle(directory, scoring_path)
        self.version = bundle["version"]
        self.fingerprint = bundle["fingerprint"]
        self.labels = bundle["labels"]
        self.parts = bundle["parts"]
        self.game_items = bundle["game_items"]
        self.by_part_name: dict[str, dict[str, dict]] = bundle["by_part_name"]
        self.by_item_id: dict[int, dict] = bundle["by_item_id"]
        self._fallback_entries: dict[str, list[tuple[str, tuple[str, ...], None]]] = bundle["fallback_entries"]
        self._handheld_candidates: list[tuple[str, tuple[str, ...], dict]] = bundle["handheld_candidates"]

    def lookup(self, part: str, raw_name: str) -> dict | None:
        part = str(part)
        cname = _clean_name(raw_name)
        if not cname:
            return None
        table = self.by_part_name.get(part) or {}
        if cname in table:
            return {**_clone_rec(table[cname]), "source": "compendium_ocr"}
        cname_no_ascii = re.sub(r"[A-Za-z]", "", cname)
        if cname_no_ascii and cname_no_ascii != cname:
            cname = cname_no_ascii
            if cname in table:
                return {**_clone_rec(table[cname]), "source": "compendium_ocr"}
        # Fallback to shared evidence-gated single-edit, 2-char edge-drop, and
        # visual glyph similarity recovery within the same clothing part.
        entries = self._fallback_entries.get(part)
        if entries is None:
            entries = [
                (key, tuple(str(i) for i in rec.get("item_ids") or ()) or (str(key),), None)
                for key, rec in table.items()
            ]
        matched_key, _groups, _reason, _score = match_catalog_candidates(
            [raw_name],
            entries,
            allow_short_drop=True,
            allow_visual=True,
        )
        if matched_key is not None and matched_key in table:
            return {**_clone_rec(table[matched_key]), "source": "compendium_ocr", "ocr_text": raw_name}
        return None

    def infer_suit_handhelds(self, parts_state: dict) -> list[dict]:
        """Infer base ability suit handhelds (TbClothesGallerySpecialAdd) when all sibling suit pieces are owned."""
        owned_gids: set[str] = set()
        existing_278: set[str] = set()
        for part, state in parts_state.items():
            if not isinstance(state, dict):
                continue
            for item in state.get("items") or []:
                for iid in item.get("item_ids") or []:
                    s_iid = str(iid)
                    owned_gids.add(s_iid)
                    if str(part) == "278":
                        existing_278.add(s_iid)
        added = []
        for gid, siblings, rec in self._handheld_candidates:
            if gid in existing_278:
                continue
            if all(s in owned_gids for s in siblings):
                added.append({**_clone_rec(rec), "source": "compendium_suit_inferred"})
                existing_278.add(gid)
        return added

