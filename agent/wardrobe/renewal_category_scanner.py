"""Per-category card grid scanning, OCR matching, and post-scan reconciliation for 服装焕新."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Callable

import numpy as np

from ui_grid.scroller import advance_with_fallback
from .glyph_match import clean_clothing_name
from .renewal_card_reader import (
    COL_PITCH,
    COLS,
    FIRST_X,
    GRID_BOTTOM_MARGIN,
    GRID_TOP,
    REGULAR_STEP_DY,
    REJUV_SCROLL_PROFILE,
    RENEWED_LEVEL,
    ROW_PITCH_EXACT,
    batch_read_rows_ocr,
    build_scroll_anchors,
    detect_grid_cards_with_retry,
    detect_occupied_rejuv_rows,
    detect_rejuv_rows,
    encode_card_thumbnail,
    extract_card_crop,
    is_blank_card_crop,
    measure_rejuv_scroll_delta,
    retry_unmatched_card_ocr,
    same_rejuv_grid,
    scroll_rejuv_to_top,
)


@dataclass
class CategoryScanState:
    """Mutable per-category scan tracking state."""

    cid: str
    owned_groups: set[str]
    prev_map: dict[str, int]
    matched_slots: set[tuple[int, int]] = field(default_factory=set)
    unmatched_slots: dict[tuple[int, int], tuple[int, str, int | None, bool, list[str], int | None]] = field(default_factory=dict)
    unmatched_crops: dict[tuple[int, int], np.ndarray] = field(default_factory=dict)
    blank_candidates: set[tuple[int, int]] = field(default_factory=set)
    matched_groups: set[str] = field(default_factory=set)
    renewed_slots: set[tuple[int, int]] = field(default_factory=set)
    known_tail_streak: int = 0


def expand_row_cols(
    occ_rows_list: list[tuple[int, list[int]]],
    scroll_y: int,
    first_row_y: int,
) -> list[tuple[int, int, list[int]]]:
    """Expand interior mid-FadeIn gaps (cols < max_col or rows above non-final rows)."""
    out_rows: list[tuple[int, int, list[int]]] = []
    for idx_r, (by, present_cols) in enumerate(occ_rows_list):
        if not present_cols:
            continue
        row_idx = int(round((by + scroll_y - first_row_y) / ROW_PITCH_EXACT))
        if row_idx < 0:
            continue
        max_col = COLS - 1 if idx_r < len(occ_rows_list) - 1 else max(present_cols)
        out_rows.append((by, row_idx, list(range(max_col + 1))))
    return out_rows


def build_row_read_spec(
    target_occ: list[tuple[int, list[int]]],
    scroll_y: int,
    first_row_y: int,
    state: CategoryScanState,
) -> list[tuple[int, int, list[int]]]:
    spec: list[tuple[int, int, list[int]]] = []
    for by, row_idx, scan_cols in expand_row_cols(target_occ, scroll_y, first_row_y):
        cols_needed: list[int] = []
        for col in scan_cols:
            slot_key = (row_idx, col)
            if slot_key in state.matched_slots:
                continue
            prev_unmatched = state.unmatched_slots.get(slot_key)
            if prev_unmatched is not None and abs(by - prev_unmatched[0]) < 40:
                continue
            cols_needed.append(col)
        if cols_needed:
            spec.append((by, row_idx, cols_needed))
    return spec


class RenewalCategoryScanner:
    """Scans one 服装焕新 category grid page-by-page and reconciles unmatched cards."""

    def __init__(
        self,
        *,
        rt,
        model,
        summary: dict,
        scanned_levels: dict[str, int],
        scanned_renewed: dict[str, bool],
        confirmed_aliases: dict[str, str],
        incremental_stop_streak: int,
        sort_box_roi: list[int],
        ensure_sort_fn: Callable[[], None],
        on_frame: Callable[[np.ndarray], None],
    ):
        self.rt = rt
        self.model = model
        self.summary = summary
        self.scanned_levels = scanned_levels
        self.scanned_renewed = scanned_renewed
        self.confirmed_aliases = confirmed_aliases
        self.incremental_stop_streak = incremental_stop_streak
        self.sort_box_roi = sort_box_roi
        self.ensure_sort_fn = ensure_sort_fn
        self.on_frame = on_frame

    def _record_matched_slot(
        self,
        state: CategoryScanState,
        slot_key: tuple[int, int],
        groups: list[str],
        lv: int,
        renewed: bool,
    ) -> bool:
        state.unmatched_slots.pop(slot_key, None)
        state.unmatched_crops.pop(slot_key, None)
        state.blank_candidates.discard(slot_key)
        state.matched_slots.add(slot_key)
        owned_hits = [g for g in groups if g in state.owned_groups]
        targets = owned_hits if owned_hits else [groups[0]]
        is_renewed = lv == RENEWED_LEVEL or renewed
        was_known = all(g in state.owned_groups and state.prev_map.get(g) == lv for g in targets)
        for grp in targets:
            self.scanned_levels[grp] = lv
            self.scanned_renewed[grp] = is_renewed
            state.matched_groups.add(grp)
        if is_renewed:
            state.renewed_slots.add(slot_key)
        return was_known

    @staticmethod
    def _record_unmatched_slot(
        state: CategoryScanState,
        slot_key: tuple[int, int],
        by: int,
        col: int,
        raw_name: str,
        lv: int | None,
        renewed: bool,
        variants: list[str],
        style_major: int | None,
        src_frame: np.ndarray,
    ) -> None:
        if slot_key in state.matched_slots:
            return
        prev_u = state.unmatched_slots.get(slot_key)
        merged_vars = list(prev_u[4]) if prev_u else []
        for alt in variants:
            if alt and alt not in merged_vars:
                merged_vars.append(alt)
        best_raw = max(merged_vars, key=lambda s: len(clean_clothing_name(s)), default=raw_name)
        merged_style = style_major if style_major is not None else (prev_u[5] if prev_u else None)
        state.unmatched_slots[slot_key] = (by, best_raw, lv, renewed, merged_vars, merged_style)
        crop = extract_card_crop(src_frame, FIRST_X + col * COL_PITCH, by)
        if lv is not None and crop is not None:
            state.unmatched_crops[slot_key] = crop
        # One or two bubbles may read as 0, O or o in the name band.
        # Stronger evidence in any view still protects the slot.
        if (
            renewed or lv not in (None, 0) or merged_style is not None
            or any(re.fullmatch(r"[0Oo]{0,2}", clean_clothing_name(v)) is None for v in merged_vars)
            or not is_blank_card_crop(crop)
        ):
            state.blank_candidates.discard(slot_key)
        elif prev_u is None:
            state.blank_candidates.add(slot_key)

    def _prepare_initial_frame(
        self,
        *,
        initial_frame: np.ndarray | None,
        prev_grid_frame: np.ndarray | None,
        assume_at_top: bool,
        verify_sort: bool,
        page0_wait: float,
    ) -> tuple[np.ndarray | None, list[int], list[tuple[int, list[int]]], bool]:
        frame = initial_frame if (assume_at_top and initial_frame is not None) else None
        rows: list[int] = []
        occ: list[tuple[int, list[int]]] = []
        stale = False

        if frame is not None:
            if verify_sort and "获得时间" not in clean_clothing_name(self.rt.text(self.sort_box_roi, image=frame)):
                self.ensure_sort_fn()
                frame, verify_sort = None, False
            if frame is not None:
                frame, rows, occ, stale = detect_grid_cards_with_retry(
                    self.rt, frame, prev_grid_frame=prev_grid_frame, max_wait_seconds=page0_wait,
                )
                if occ and not stale and occ[0][0] > GRID_TOP + 55:
                    frame, rows, occ, stale = None, [], [], False

        if frame is None:
            frame = scroll_rejuv_to_top(self.rt)
            if frame is None:
                return None, [], [], False
            if verify_sort and "获得时间" not in clean_clothing_name(self.rt.text(self.sort_box_roi, image=frame)):
                self.ensure_sort_fn()
                frame = scroll_rejuv_to_top(self.rt)
                if frame is None:
                    return None, [], [], False
            frame, rows, occ, stale = detect_grid_cards_with_retry(
                self.rt, frame, prev_grid_frame=prev_grid_frame, max_wait_seconds=page0_wait,
            )
        return frame, rows, occ, stale

    def _process_ocr_rows(
        self,
        state: CategoryScanState,
        src_frame: np.ndarray,
        read_spec: list[tuple[int, int, list[int]]],
        *,
        incremental: bool,
        allow_incremental_stop: bool,
    ) -> bool:
        if not read_spec:
            return False
        batch_step = 2 if (incremental and allow_incremental_stop) else len(read_spec)
        for start in range(0, len(read_spec), batch_step):
            if self.rt.stopped:
                return False
            chunk = read_spec[start:start + batch_step]
            parsed = batch_read_rows_ocr(self.rt, src_frame, [(by, cols) for by, _ri, cols in chunk])
            for by, row_idx, cols in chunk:
                for col in cols:
                    item = parsed.get((by, col))
                    if item is None:
                        continue
                    raw_name, lv, renewed, style_major = item
                    slot_key = (row_idx, col)
                    if lv is None and not clean_clothing_name(raw_name):
                        if slot_key in state.blank_candidates:
                            crop = extract_card_crop(src_frame, FIRST_X + col * COL_PITCH, by)
                            if style_major is not None or not is_blank_card_crop(crop):
                                state.blank_candidates.discard(slot_key)
                        continue
                    if lv is None:
                        self._record_unmatched_slot(
                            state, slot_key, by, col, raw_name, None, renewed,
                            [raw_name] if raw_name else [], style_major, src_frame,
                        )
                        state.known_tail_streak = 0
                        continue
                    groups = self.model.lookup_groups(state.cid, raw_name)
                    name_variants = [raw_name] if raw_name else []
                    if not groups and not self.rt.stopped:
                        bx = FIRST_X + col * COL_PITCH
                        retry_names, style_major = retry_unmatched_card_ocr(
                            self.rt, src_frame, bx, by, style_major,
                        )
                        for alt in retry_names:
                            if alt not in name_variants:
                                name_variants.append(alt)
                            groups = self.model.lookup_groups(state.cid, alt)
                            if groups:
                                break
                    if not groups:
                        self._record_unmatched_slot(
                            state, slot_key, by, col, raw_name, lv, renewed,
                            name_variants, style_major, src_frame,
                        )
                        state.known_tail_streak = 0
                        continue
                    was_known = self._record_matched_slot(state, slot_key, groups, lv, renewed)
                    if incremental and allow_incremental_stop and was_known:
                        state.known_tail_streak += 1
                        if state.known_tail_streak >= self.incremental_stop_streak:
                            return True
                    else:
                        state.known_tail_streak = 0
        return False

    def _reconcile_unmatched_slots(self, state: CategoryScanState) -> None:
        if not state.unmatched_slots or self.rt.stopped:
            return
        reconciled_notes: list[str] = []
        if self.confirmed_aliases:
            for slot_key, (_u_by, raw_name, lv, renewed, variants, _st) in list(sorted(state.unmatched_slots.items())):
                if lv is None or not variants:
                    continue
                alias_grp: str | None = None
                for alt in variants:
                    clean_alt = clean_clothing_name(alt)
                    if not clean_alt:
                        continue
                    cand_grp = self.confirmed_aliases.get(f"{state.cid}:{clean_alt}")
                    if cand_grp and cand_grp not in state.matched_groups:
                        meta = self.model.group_meta.get(cand_grp)
                        if meta and meta.get("part") == state.cid:
                            alias_grp = cand_grp
                            break
                if alias_grp is not None:
                    self._record_matched_slot(state, slot_key, [alias_grp], lv, renewed)
                    meta_name = (self.model.group_meta.get(alias_grp) or {}).get("name") or alias_grp
                    reconciled_notes.append(f"{raw_name}->{meta_name}(记忆)")

        while True:
            best_pick = None
            for slot_key, (_u_by, raw_name, lv, renewed, variants, style_major) in sorted(state.unmatched_slots.items()):
                if lv is None or not variants:
                    continue
                m_key, m_groups, m_reason, m_score = self.model.reconcile_groups(
                    state.cid, variants, exclude_groups=state.matched_groups, style=style_major,
                )
                if not m_groups or m_key is None or m_reason is None:
                    continue
                if best_pick is None or m_score > best_pick[0]:
                    best_pick = (m_score, slot_key, m_key, m_groups, m_reason, lv, renewed, raw_name)
            if best_pick is None:
                break
            _sc, slot_key, m_key, m_groups, _m_reason, lv, renewed, raw_name = best_pick
            self._record_matched_slot(state, slot_key, m_groups, lv, renewed)
            reconciled_notes.append(f"{raw_name}->{m_key}")

        if reconciled_notes:
            preview = "、".join(reconciled_notes[:8])
            suffix = f" 等 {len(reconciled_notes)} 项" if len(reconciled_notes) > 8 else ""
            self.rt.log(
                f"焕新读取：「{self.model.category_name(state.cid)}」后台补全 {len(reconciled_notes)} 张识别偏差卡片（{preview}{suffix}）。",
                detail=True,
            )

    def _finalize_summary(self, state: CategoryScanState, *, complete: bool) -> None:
        cat_cards = len(state.matched_slots) + len(state.unmatched_slots)
        cat_unmatched = len(state.unmatched_slots)
        part_label = self.model.category_name(state.cid)
        self.summary["scanned_cards"] += cat_cards
        self.summary["unmatched_count"] += cat_unmatched
        for slot_key, (_u_by, raw_name, lv, u_ren, u_vars, u_style) in sorted(state.unmatched_slots.items()):
            if lv is None:
                continue
            if len(self.summary["unmatched_samples"]) < 20:
                self.summary["unmatched_samples"].append({"part": state.cid, "name": raw_name, "level": lv})
            if len(self.summary["pending_review"]) < 30:
                row_idx, col_idx = slot_key
                self.summary["pending_review"].append({
                    "id": f"{state.cid}:{row_idx}:{col_idx}:{clean_clothing_name(raw_name) or 'blank'}",
                    "part": state.cid,
                    "part_name": part_label,
                    "ocr_name": raw_name,
                    "level": int(lv),
                    "renewed": bool(lv == RENEWED_LEVEL or u_ren),
                    "style": u_style,
                    "image": encode_card_thumbnail(state.unmatched_crops.get(slot_key)),
                    "candidates": self.model.suggest_groups(
                        state.cid, u_vars, exclude_groups=state.matched_groups, style=u_style, limit=6,
                    ),
                })
        if cat_unmatched > 0:
            rem_preview = "、".join(
                f"{raw_name}(Lv{lv})"
                for _sk, (_ub, raw_name, lv, _ur, _uv, _us) in sorted(state.unmatched_slots.items())[:8]
                if lv is not None and raw_name
            )
            if rem_preview:
                self.rt.log(
                    f"焕新读取：「{part_label}」仍有 {cat_unmatched} 张卡片未匹配（{rem_preview}）。",
                    detail=True,
                )
        self.summary["parts"][state.cid] = {
            "name": part_label,
            "cards": cat_cards,
            "matched": len(state.matched_groups),
            "renewed": len(state.renewed_slots),
            "unmatched": cat_unmatched,
            "complete": complete,
        }
        self.summary["matched_groups"] = len(self.scanned_levels)

    def _advance_page(
        self,
        frame: np.ndarray,
        occ_anchors: list[tuple[int, int]],
        grid_bottom: int,
        *,
        is_tall: bool,
        partial_bottom: bool,
    ):
        anchors_box = [occ_anchors]

        def _on_undo(undo_frame: np.ndarray) -> None:
            self.on_frame(undo_frame)
            undo_rows = detect_rejuv_rows(undo_frame, grid_top=GRID_TOP, grid_bottom=grid_bottom)
            if undo_rows:
                undo_occ = detect_occupied_rejuv_rows(undo_frame, undo_rows)
                if undo_occ:
                    anchors_box[0] = build_scroll_anchors(undo_frame, undo_occ, grid_bottom)

        step_dy = -9600 if is_tall else REGULAR_STEP_DY
        return advance_with_fallback(
            self.rt,
            frame,
            step_dy,
            REJUV_SCROLL_PROFILE,
            same_fn=lambda before, after: same_rejuv_grid(before, after, anchors_box[0]),
            measure_fn=lambda before, after: measure_rejuv_scroll_delta(before, after, anchors_box[0]),
            skip_double_confirm=partial_bottom,
            on_undo=_on_undo,
        )

    def _retry_final_viewport_unmatched(
        self,
        state: CategoryScanState,
        last_occ_rows: list[tuple[int, list[int]]],
        scroll_y: int,
        first_row_y: int | None,
        *,
        incremental: bool,
    ) -> None:
        if not state.unmatched_slots or not last_occ_rows or first_row_y is None or self.rt.stopped:
            return
        retry_spec = [
            (by, ri, [col for col in cols if (ri, col) in state.unmatched_slots])
            for by, ri, cols in expand_row_cols(last_occ_rows, scroll_y, first_row_y)
        ]
        retry_spec = [entry for entry in retry_spec if entry[2]]
        if retry_spec and self.rt.pause(0.35):
            settled = self.rt.capture()
            if settled is not None:
                self.on_frame(settled)
                self._process_ocr_rows(
                    state, settled, retry_spec, incremental=incremental, allow_incremental_stop=False,
                )
                if state.blank_candidates and not self.rt.stopped:
                    self._discard_blank_tail(state, settled, retry_spec)

    @staticmethod
    def _discard_blank_tail(
        state: CategoryScanState,
        settled: np.ndarray,
        retry_spec: list[tuple[int, int, list[int]]],
    ) -> None:
        # The retry uses the old viewport coordinates. A bounce at the end
        # of the list can move a real card away from that crop.
        rows = detect_rejuv_rows(settled)
        other_slots = state.unmatched_slots.keys() - state.blank_candidates
        last_card = max(state.matched_slots | other_slots, default=(-1, -1))
        for by, ri, cols in retry_spec:
            aligned = next((y for y in rows if abs(y - by) <= 4), None)
            if aligned is None:
                continue
            for col in cols:
                key = (ri, col)
                if key <= last_card or key not in state.blank_candidates:
                    continue
                # A completely empty retry produces no OCR record at all.
                crop = extract_card_crop(settled, FIRST_X + col * COL_PITCH, aligned)
                if is_blank_card_crop(crop):
                    state.unmatched_slots.pop(key, None)
                    state.unmatched_crops.pop(key, None)
                    state.blank_candidates.discard(key)

    def scan(
        self,
        cid: str,
        is_tall: bool,
        owned_groups: set[str],
        prev_levels: dict[str, int] | None = None,
        *,
        expects_items: bool,
        incremental: bool = False,
        initial_frame: np.ndarray | None = None,
        prev_grid_frame: np.ndarray | None = None,
        assume_at_top: bool = False,
        verify_sort: bool = False,
    ) -> bool:
        page0_wait = 2.4 if (expects_items or (not incremental and cid in self.model.non_skip_majors)) else 1.2
        frame, prefetched_rows, prefetched_occ, page0_stale = self._prepare_initial_frame(
            initial_frame=initial_frame,
            prev_grid_frame=prev_grid_frame,
            assume_at_top=assume_at_top,
            verify_sort=verify_sort,
            page0_wait=page0_wait,
        )
        if frame is None:
            return False

        self.on_frame(frame)
        grid_bottom = frame.shape[0] - GRID_BOTTOM_MARGIN
        scroll_y = 0
        first_row_y: int | None = None
        state = CategoryScanState(cid=cid, owned_groups=owned_groups, prev_map=prev_levels or {})
        complete = False
        last_occ_rows: list[tuple[int, list[int]]] = []

        max_pages = 64 if is_tall else 400
        page, page0_ocr_retries = 0, 0
        while page < max_pages and not self.rt.stopped:
            if page == 0 and page0_ocr_retries == 0:
                row_ys = prefetched_rows
                occ_rows = [] if page0_stale else prefetched_occ
            else:
                frame, row_ys, occ_rows, page0_stale = detect_grid_cards_with_retry(
                    self.rt, frame, prev_grid_frame=prev_grid_frame if page == 0 else None, max_wait_seconds=1.1,
                )
                self.on_frame(frame)
                grid_bottom = frame.shape[0] - GRID_BOTTOM_MARGIN
                if page == 0 and page0_stale:
                    occ_rows = []
            if not row_ys or not occ_rows:
                complete = page == 0 and not expects_items and not page0_stale
                break

            last_occ_rows = occ_rows
            if first_row_y is None:
                first_row_y = row_ys[0]
            occ_anchors = build_scroll_anchors(frame, occ_rows, grid_bottom)
            last_cols = occ_rows[-1][1]
            clean_short_tail = len(last_cols) <= COLS - 2 and last_cols == list(range(len(last_cols)))
            reached_list_end = (page == 0 and len(occ_rows) < len(row_ys)) or (page >= 1 and clean_short_tail)
            defer_bottom = (
                is_tall and not incremental and not reached_list_end
                and len(occ_rows) == len(row_ys) and len(occ_rows) >= 4
            )
            scan_occ_rows = occ_rows[:-1] if defer_bottom else occ_rows
            deferred_occ_rows = occ_rows[-1:] if defer_bottom else []

            rows_to_read = build_row_read_spec(scan_occ_rows, scroll_y, first_row_y, state)
            hit_tail = self._process_ocr_rows(
                state, frame, rows_to_read, incremental=incremental, allow_incremental_stop=True,
            )
            if page == 0 and rows_to_read and (len(state.matched_slots) + len(state.unmatched_slots)) == 0:
                if page0_ocr_retries < 3 and not self.rt.stopped and self.rt.pause(0.2):
                    fresh = self.rt.capture()
                    if fresh is None:
                        break
                    page0_ocr_retries += 1
                    frame = fresh
                    self.on_frame(frame)
                    grid_bottom = frame.shape[0] - GRID_BOTTOM_MARGIN
                    first_row_y = None
                    state = CategoryScanState(cid=cid, owned_groups=owned_groups, prev_map=prev_levels or {})
                    continue
                complete = not expects_items
                break
            if hit_tail or reached_list_end:
                complete = True
                break

            adv = self._advance_page(
                frame, occ_anchors, grid_bottom, is_tall=is_tall, partial_bottom=(len(last_cols) < COLS),
            )
            if adv.at_bottom:
                complete = True
            elif adv.moved and adv.delta is not None and adv.frame is not None:
                scroll_y += adv.delta
                frame = adv.frame
                self.on_frame(adv.frame)
                page += 1
                continue
            elif adv.frame is not None:
                frame = adv.frame

            if deferred_occ_rows and not self.rt.stopped:
                defer_spec = build_row_read_spec(deferred_occ_rows, scroll_y, first_row_y, state)
                self._process_ocr_rows(
                    state, frame, defer_spec, incremental=incremental, allow_incremental_stop=False,
                )
            break

        self._retry_final_viewport_unmatched(state, last_occ_rows, scroll_y, first_row_y, incremental=incremental)
        self._reconcile_unmatched_slots(state)
        # The settled retry can remove the only slot that passed the page-zero check.
        if expects_items and not state.matched_slots and not state.unmatched_slots:
            complete = False
        self._finalize_summary(state, complete=complete)
        return complete
