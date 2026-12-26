"""Acquisition-order observations and bounded, anchor-delimited lookups.

Coordinates are hints, never item identities. Only a complete interval between
immutable locked anchors (or physical list ends) can prove an item absent.
"""
from collections import Counter
from copy import deepcopy
from functools import wraps
import re
from uuid import uuid4
from task_control import task_time as time

from .blessing import SLOTS
from .policy import capabilities, observation_fields
from .quantity import read_count
from .scanner import LEVEL, FocusRetryBudget, IncompleteObservation, RescanSlot, clean_text
from .recovery import RecheckSlot
from tall_window import is_capture_point_safe, window_hwnd
from ui_grid.band_ocr import banded_ocr


def resumable_observation(method):
    """Allow unbounded in-place focus recovery while bounding stalled failures."""
    @wraps(method)
    def run(self, *args, **kwargs):
        budget = FocusRetryBudget(self.o.rt, max_stalled=6)
        while True:
            obs_gen = self.o.current_generation()
            budget.begin(pause_generation=self.o.rt._pause_generation)
            try:
                return method(self, *args, **kwargs)
            except (RescanSlot, RuntimeError):
                recover = getattr(self.o, "recover_ordered_focus", None)
                if (self._recovering_focus or self.o.rt.stopped or recover is None
                        or (self.generation == obs_gen and not budget.progressed())):
                    raise
                if not budget.advance():
                    raise
                gen_before = self.o.rt._focus_generation
                try:
                    result = recover(self, method.__name__, args)
                except RescanSlot:
                    if self.o.rt._focus_generation == gen_before:
                        raise
                    continue
                if method.__name__ == "step":
                    return result
    return run


class IncompleteLookup(IncompleteObservation):
    """A read-only interval observation failed; saved identities are intact."""


class TallSelectUnsafe(IncompleteObservation):
    """Selection check skipped because target sits outside clickable work area during tall scan."""

    def __init__(self, slot, message="超长竖屏下待核对卡片位于安全可点击区外"):
        super().__init__(message)
        self.slot = slot


def signature(row):
    return row["name"], row["slot"], row["level"], row.get("color") if row["maximum"] else None


def anchor(row):
    return signature(row) if (row["locked"] and row["maximum"] and row.get("mutable", True)
                              and row.get("anchor_eligible", True)) else None


def anchors(rows):
    counts = Counter(anchor(row) for row in rows if anchor(row))
    return {anchor(row): index for index, row in enumerate(rows)
            if anchor(row) and counts[anchor(row)] == 1}


def pending(row):
    return row["rarity"] == 5 and not row["maximum"] and not row["locked"] and row["collectible"]


def make_row(owner, facts, locked, ordinal):
    flags = capabilities(owner.catalog, facts["name"], observed=facts)
    return {**{key: facts[key] for key in ("name", "slot", "rarity", "level", "color")},
            **observation_fields(facts),
            "id": uuid4().hex, "locked": locked, "maximum": owner.is_maximum(facts),
            "collectible": flags["collection_target"], "mutable": flags["lock_mutable"],
            "ordinal": ordinal, "priority": 0}


class OrderedView:
    LOCAL_PAGES = 6
    PREFIX_PAGES = 24

    def __init__(self, owner):
        self.o = owner
        self.slot = None
        self.position = 0
        self.generation = None
        self._focus_checkpoint = None
        self._page_frame = None
        self._page_cells = []
        self._slot_header = None
        self._recovering_focus = False
        self._last_quantities = True

    def remember_view(self, frame, boxes):
        self._focus_checkpoint = {"frame": frame, "boxes": list(boxes),
                                  "slot": self.slot, "position": self.position}

    @resumable_observation
    def enter(self, slot):
        if self.slot == slot:
            self.o.check_generation(self.generation)
            return
        if not self.o.set_slot(slot):
            raise RuntimeError("未确认" + slot + "列表")
        self.o.acquisition_sort()
        self.generation = self.o.current_generation()
        top_frame = self.o.top()
        if top_frame is None:
            raise RuntimeError("未确认获得时间列表顶部")
        self.slot, self.position = slot, 0
        self.remember_view(top_frame, self.o.cards(top_frame, []))
        self._slot_header = None

    @resumable_observation
    def step(self, direction):
        started = time.monotonic()
        scroll_index = len(self.o.snapshot["scan"]["scrolls"])
        checkpoint = self._focus_checkpoint
        before = self.o.clear_hover(self.generation, settle_card=True)
        boxes = checkpoint["boxes"] if checkpoint else []
        if (checkpoint is not None and checkpoint.get("slot") == self.slot
                and checkpoint.get("frame") is not None
                and not self.o.unchanged(checkpoint["frame"], before)):
            # A delayed wheel animation from the previous step can finish after
            # its initial capture. Wait for the grid to settle and measure that
            # translation against the previous checkpoint before scrolling again.
            for _ in range(4):
                if not self.o.rt.pause(.15):
                    break
                settled = self.o.frame(self.generation)
                if self.o.unchanged(before, settled):
                    before = settled
                    break
                before = settled
            self.o._scroll_diagnostics = {}
            prior_delta = (self.o.scroll_position(checkpoint["frame"], before) if direction > 0
                           else self.o.scroll_position(before, checkpoint["frame"]))
            if prior_delta is None:
                self.o.record_scroll(checkpoint["frame"], before, 0, None, "delayed_settle")
                raise IncompleteLookup("获得时间列表延迟滚动位移未确认，保留进度")
            if prior_delta > 0:
                self.o.record_scroll(checkpoint["frame"], before, 0, prior_delta, "delayed_settle")
                self.position = max(0, self.position + direction * prior_delta)
                self.remember_view(before, [[x, y - direction * prior_delta, w, h]
                                            for x, y, w, h in boxes
                                            if self.o.grid[1] <= y - direction * prior_delta
                                            and y - direction * prior_delta + h <= self.o.grid[1] + self.o.grid[3]])
                self._page_frame, self._page_cells = None, []
                self.o.report.setdefault("page_turns", []).append({
                    "slot": self.slot, "direction": direction, "delta": prior_delta,
                    "scroll_step": 0, "delayed": True,
                    "attempts": 1, "seconds": round(time.monotonic() - started, 6)})
                return prior_delta
            # Zero displacement confirms the list has not scrolled; only local
            # lighting or an unrecorded hover overlay differed from the verified
            # checkpoint. Keep the clean checkpoint frame rather than polluting it.
            before = checkpoint["frame"]
        else:
            self.remember_view(before, boxes)
        if direction > 0:
            after, delta = self.o.advance(before, self.generation)
        else:
            self.o._last_failed_scroll_after = None
            after, delta = None, None
            # Reverse the two frames to reuse the verified downward matcher.
            amounts = self.o.scroll_amounts()
            for attempt, amount in enumerate(amounts):
                self.o._scroll_diagnostics = {}
                if not self.o.scroll_list(amount):
                    break
                after = self.o.frame(self.generation)
                delta = 0 if self.o.unchanged(before, after) else self.o.scroll_position(after, before)
                if delta is None:
                    settled = self.o._settle_scroll_capture(after, self.generation)
                    if settled is None:
                        after = None
                        break
                    if settled is not after:
                        after = settled
                        self.o._scroll_diagnostics = {}
                        delta = (
                            0 if self.o.unchanged(before, after) else self.o.scroll_position(after, before)
                        )
                self.o.record_scroll(before, after, amount, delta, "ordered_up")
                if delta is not None:
                    break
                self.o._last_failed_scroll_after = after
                if attempt == len(amounts) - 1 or not self.o.scroll_list(-amount):
                    break
                restored = self.o.frame(self.generation)
                if not self.o.unchanged(before, restored):
                    settled_restore = self.o._settle_scroll_capture(restored, self.generation)
                    if settled_restore is None or not self.o.unchanged(before, settled_restore):
                        break
        if after is None or delta is None:
            scrolls = self.o.snapshot["scan"]["scrolls"]
            # The scanner's local before/after files are outside Sentry's
            # attachment selection. Publish the terminal pair at the existing
            # failure boundary, including rejected candidate scores.
            if not self.o.rt.stopped and len(scrolls) > scroll_index:
                attempt_scrolls = scrolls[scroll_index:]
                failed_forward = next(
                    (
                        item
                        for item in attempt_scrolls
                        if item.get("phase") in ("down", "ordered_up") and item.get("delta") is None
                    ),
                    attempt_scrolls[-1],
                )
                details = {
                    "slot": self.slot,
                    "position": self.position,
                    "direction": direction,
                    "scroll": failed_forward,
                    "attempts": attempt_scrolls,
                }
                failed_after = getattr(self.o, "_last_failed_scroll_after", None)
                current = (
                    after
                    if after is not None
                    else failed_after
                    if failed_after is not None
                    else self.o.rt.evidence.frame
                )
                self.o.rt.diagnostic("blessing_scroll_before", "列表位移未确认：滚动前画面",
                                     image=before, details=details)
                if current is not None and current is not before:
                    self.o.rt.diagnostic("blessing_scroll_after", "列表位移未确认：滚动后画面",
                                         image=current, details=details)
            raise IncompleteLookup("获得时间列表位移未确认，保留进度")
        self.position = max(0, self.position + direction * delta)
        self.remember_view(after, [[x, y - direction * delta, w, h] for x, y, w, h in boxes
                                  if self.o.grid[1] <= y - direction * delta
                                  and y - direction * delta + h <= self.o.grid[1] + self.o.grid[3]])
        self._page_frame, self._page_cells = None, []
        self.o.report.setdefault("page_turns", []).append({
            "slot": self.slot, "direction": direction, "delta": delta,
            "scroll_step": self.o._ordered_scroll_step,
            "attempts": len(self.o.snapshot["scan"]["scrolls"]) - scroll_index,
            "seconds": round(time.monotonic() - started, 6)})
        return delta

    def seek(self, ordinal):
        target = max(0, (ordinal // self.o.layout["columns"] - 1) * self.o.layout["row_pitch"])
        # Navigation only: no tooltip audit while moving to a saved area.
        rows = int(abs(target - self.position) / self.o.layout["row_pitch"]) + 2
        limit = max(160, min(2000, rows * self.o.layout["columns"] * 2 + 12))
        for _ in range(limit):
            distance = target - self.position
            if target != 0 and abs(distance) < self.o.layout["row_pitch"] * 2:
                return
            direction = 1 if distance > 0 else -1
            if self.step(direction) == 0:
                if direction < 0:
                    self.position = 0
                return
        raise IncompleteLookup("定位滚动达到上限，保留进度")

    @resumable_observation
    def cells(self, *, at_bottom=False, seen=None, quantities=None):
        started = time.monotonic()
        need_quantities = self._last_quantities if quantities is None else bool(quantities)
        self._last_quantities = need_quantities
        frame = self.o.clear_hover(self.generation)
        header_roi = [930, 15, 330, 52]
        cached = self._slot_header
        focus_gen = self.o.rt._focus_generation
        # Wheel input changes the list, not the title. Reuse a verified title
        # only while its pixels retain the existing page-cache tolerance and
        # the focus generation is unchanged. Changed titles need OCR.
        if (cached is None or cached[0] != focus_gen
                or not self.o.same_structure(frame, cached[1], header_roi, threshold=.997)):
            if not self.o.rt.text(header_roi, self.slot, image=frame):
                raise RuntimeError("获得时间列表部位变化")
            self._slot_header = (focus_gen, frame)
        self.o.check_generation(self.generation)
        roi = list(self.o.grid)
        if not at_bottom:
            roi[3] -= self.o.layout.get("bottom_fade_margin", 32)
        ocr_fn = getattr(self.o, "ocr", None)

        def _run_ocr():
            return ocr_fn(roi, frame) if ocr_fn is not None else banded_ocr(self.o.rt, roi, frame, threshold=0.65)

        if not need_quantities:
            # Skip full-grid (8-9 band on 5120p) OCR when quantities are not read;
            # contour discovery + row-packing geometry handles all visible cards,
            # falling back to OCR only if contours find zero cells.
            self.labels = []
            boxes = self.o.cards(frame, [])
            if not boxes:
                self.labels = _run_ocr()
                levels = [item for item in self.labels
                          if re.fullmatch(LEVEL, clean_text(item.text), re.IGNORECASE)]
                boxes = self.o.cards(frame, levels)
        else:
            prev_win = self.o.report.get("reading_window", {})
            if (at_bottom and getattr(self.o, "_tall_mode", False)
                    and prev_win.get("slot") == self.slot
                    and prev_win.get("position") == self.position
                    and prev_win.get("deferred_cards") == 0
                    and getattr(self, "labels", None) is not None):
                pass
            else:
                self.labels = _run_ocr()
            # Stack counts share the page OCR, but are not level baselines and
            # must never create extra card rows or shift their coordinates.
            levels = [item for item in self.labels
                      if re.fullmatch(LEVEL, clean_text(item.text), re.IGNORECASE)]
            boxes = self.o.cards(frame, levels)
        if not boxes and not self.o.rt.text(self.o.grid, "暂无|没有|未获得|空空如也", image=frame):
            raise RuntimeError("获得时间列表格子无法读取")
        # Contours can still discover cards in the faded strip. Defer the
        # entire card, including its count and lock glyph, until it is clear.
        visible = len(boxes)
        boxes = [box for box in boxes if box[1] + box[3] <= roi[1] + roi[3]]
        deferred = visible - len(boxes)
        # The list is packed left-to-right, then top-to-bottom. An observed
        # card proves that earlier columns on that row are occupied, even
        # when level OCR and a broken outline both miss one of those cards.
        # A later observed row also proves that the previous row is full.
        # Infer only candidate geometry; normal icon models and lock reads
        # still establish each item's identity and state. Never extend the
        # last row to the right, where the list can actually be empty.
        card_rows = []
        for box in boxes:
            row = next((row for row in card_rows if abs(row[0][1] - box[1]) < 12), None)
            if row is None:
                row = []
                card_rows.append(row)
            row.append(box)
        inferred = []
        first_x, pitch = self.o.layout["first_x"], self.o.layout["column_pitch"]
        for index, row in enumerate(card_rows):
            columns = {round((box[0] - first_x) / pitch) for box in row}
            top = sorted(box[1] for box in row)[len(row) // 2]
            end = (self.o.layout["columns"] if index < len(card_rows) - 1
                   else max(columns) + 1)
            for column in range(end):
                if column not in columns:
                    inferred.append([round(first_x + column * pitch), top,
                                     *self.o.layout["card_size"]])
        boxes = sorted(boxes + inferred, key=self.ordinal)
        self.o.report["reading_window"] = {"slot": self.slot, "position": self.position,
                                            "roi": roi, "at_bottom": at_bottom,
                                            "deferred_cards": deferred,
                                            "inferred_cards": inferred}
        # Known scroll translation keeps the acquisition-order coordinates
        # stable. Skip overlap before cropping or running any of the models.
        new_boxes = [box for box in boxes if seen is None or not any(
            abs(box[0] - x) < 12 and abs(box[1] + self.position - y) < 12 for x, y in seen)]
        self.o.check_generation(self.generation)
        matches = self.o.recognize_cards(frame, new_boxes, self.slot)
        self.o.check_generation(self.generation)
        values = [match["model_facts"]["level"] for match in matches]
        self._page_frame, self._page_cells = frame, list(zip(new_boxes, values, matches))
        self.o.report["reading_window"].update(new_cards=len(new_boxes), overlap_cards=len(boxes) - len(new_boxes),
                                              read_seconds=round(time.monotonic() - started, 6))
        self.o.report.setdefault("page_reads", []).append(dict(self.o.report["reading_window"]))
        self.remember_view(frame, boxes)
        return frame, self._page_cells

    def pages(self, limit, *, seen=None, quantities=True):
        """Read clear cards first, then include the tail only at a proven end."""
        for _ in range(limit):
            frame, cells = self.cells(seen=seen, quantities=quantities)
            yield frame, cells, False
            if self.step(1) == 0 and self.step(1) == 0:
                # The bottom fade disappears at the physical list end. Read
                # this viewport again before coverage or absence is decided.
                frame, cells = self.cells(at_bottom=True, seen=seen, quantities=quantities)
                self.o.image(f"bottom_{self.slot}_{self.o.counter:05d}.jpg", frame)
                yield frame, cells, True
                return

    @resumable_observation
    def observe(self, frame, cell, *, verify_selection=False, quantities=False):
        if self._page_frame is not None and frame is not self._page_frame:
            # A resumed page has fresh OCR, icon and quantity observations.
            original_box = cell[0]
            frame = self._page_frame
            cell = next((value for value in self._page_cells
                         if all(abs(a - b) <= 2 for a, b in zip(value[0], original_box))), None)
            if cell is None:
                raise RuntimeError("恢复后目标格子位置未能确认")
        box, level, match = cell
        self.o.counter += 1
        facts, evidence = self.o.confirm_copy(frame, box, match, level, self.generation, self.o.counter)
        if facts is None or facts["slot"] != self.slot:
            raise RuntimeError("顺序记录身份或部位无法确认")
        flags = capabilities(self.o.catalog, facts["name"], observed=facts)
        inspect_lock = flags["lock_mutable"] or facts.get("catalog_unknown")
        state = self.o.card_lock_state(frame, box, classification=match.get("badge_classification")) if inspect_lock else "locked"
        badge_classification = dict(self.o.report["last_card_lock"]) if inspect_lock else None
        stats = self.o.report.setdefault("selection_stats", {"badge_reads": 0, "clicked_reads": 0})
        selected = inspect_lock and (verify_selection or state is None)
        if selected:
            if getattr(self.o, "_tall_mode", False):
                point = [round(box[0] + box[2] / 2), round(box[1] + box[3] * .45)]
                if not is_capture_point_safe(
                    window_hwnd(self.o.rt),
                    point,
                    capture_size=(frame.shape[1], frame.shape[0]),
                    margin_px=6,
                    require_work_area=True,
                ):
                    raise TallSelectUnsafe(self.slot)
            state = self.o.select(box, facts, self.generation, verify_details=verify_selection)
            stats["clicked_reads"] += 1
        else:
            stats["badge_reads"] += 1
        locked = state == "locked"
        ordinal = self.ordinal(box)
        row = make_row(self.o, facts, locked, ordinal)
        observation = {**evidence, "selected_for_observation": selected,
                       "badge_classification": badge_classification}
        if quantities:
            try:
                row["count"], row["count_evidence"] = read_count(
                    self.o, frame, box, locked, self.labels, self.generation, self.o.counter,
                    classification=badge_classification)
            except RuntimeError as error:
                self.o.record_card(frame, box, row, observation, self.generation, self.o.counter, error=str(error))
                raise
        self.o.record_card(frame, box, row, observation, self.generation, self.o.counter)
        if selected:
            remember = getattr(self.o, "remember_ordered_selection", None)
            if remember is not None:
                remember(self)
        return row, facts, observation

    def ordinal(self, box):
        return (round((box[1] + self.position - self.o.grid[1]) / self.o.layout["row_pitch"])
                * self.o.layout["columns"]
                + round((box[0] - self.o.layout["first_x"]) / self.o.layout["column_pitch"]))

    def _save_scan_progress(self):
        save_progress = getattr(self.o, "save_progress", None)
        if save_progress is not None:
            save_progress()
        else:
            self.o.save()

    def scan(self, slot, *, old=None, quantities=False):
        """One full organization audit, or only the newly acquired prefix."""
        self.slot = None
        self.enter(slot)
        self.o.rt.log(f"{'整理' if quantities else '检查新增闪光'}：{slot}。")
        last_notice = time.monotonic()
        old_anchors = anchors(old or [])
        expected = list(old_anchors)[:3]
        matched = []
        rows, seen = [], []
        last_saved_rows = 0
        # Full audits must still reach the end after reducing the wheel step.
        # Prefix lookups retain their separate, small bound.
        copies = self.o.snapshot["scan"].get("reported_capacity") or len(old or [])
        limit = self.PREFIX_PAGES if expected else max(160, min(2000, copies * 2 + 12))
        if old is not None and not expected:
            self.o.rt.log(f"{slot}尚无唯一满级锁定参照，本轮仅在开始时完整读取该部位一次。",
                          ui_text=f"正在读取{slot}完整列表，建立定位参照。")
        for frame, cells, at_bottom in self.pages(limit, seen=seen, quantities=quantities):
            for cell in cells:
                box = cell[0]
                point = (box[0], box[1] + self.position)
                if any(abs(point[0] - x) < 12 and abs(point[1] - y) < 12 for x, y in seen):
                    continue
                seen.append(point)
                row, _, _ = self.observe(frame, cell, quantities=quantities)
                rows.append(row)
                if len(rows) % 30 == 0:
                    self.o.report["traversal"] = {"slot": slot, "visited_cells": len(rows)}
                    self._save_scan_progress()
                    last_saved_rows = len(rows)
                    self.o.rt.log(f"祝福闪光{slot}：已核对 {len(rows)} 格。", detail=True)
                key = anchor(row)
                if old is not None and key in old_anchors:
                    if len(matched) >= len(expected) or key != expected[len(matched)]:
                        raise RecheckSlot(slot, "已有锁定参照顺序改变，核对该部位")
                    matched.append(key)
                    if matched == expected:
                        self.o.check_coverage(seen)
                        self.o.report["traversal"] = {"slot": slot, "visited_cells": len(rows)}
                        self.o.save()
                        return rows, old_anchors[key] + 1
            if len(rows) > last_saved_rows:
                self.o.report["traversal"] = {"slot": slot, "visited_cells": len(rows)}
                self._save_scan_progress()
                last_saved_rows = len(rows)
            self.o.rt.log(f"祝福闪光{slot}：{'读取新增前缀' if old is not None else '记录获得顺序'}，已读取 {len(rows)} 格。", detail=True)
            if time.monotonic() - last_notice >= 30:
                self.o.rt.log(f"正在处理{slot}，已查看 {len(rows)} 格。")
                last_notice = time.monotonic()
            if at_bottom:
                if expected and matched != expected:
                    raise RecheckSlot(slot, "未找到完整的旧锁定参照，核对该部位")
                if seen:
                    self.o.check_coverage(seen)
                if rows:
                    self.o.report["traversal"] = {"slot": slot, "visited_cells": len(rows)}
                    self.o.save()
                return rows, len(old or [])
        raise RecheckSlot(slot, "新增区域超出原有参照范围，核对该部位")

    def locate(self, target, rows, *, exact_lock=None, quantities=False):
        """Check a bounded neighbourhood, with anchor proof for absence.

        Fast icon filtering applies only to exclusion; mutations always verify
        tooltip identity, selection highlight and the actual lock button.
        """
        self.enter(target["slot"])
        stats = self.o.report.setdefault("lookup_stats", {
            "current_view_hits": 0, "local_lookups": 0, "local_pages": 0, "confirmed_absent": 0})
        duplicates = sum(signature(row) == signature(target) and row["locked"] == target["locked"]
                         for row in rows) > 1
        # Esc retains this viewport. Most consecutive embryos are found here;
        # do not scroll back to an interval boundary after every upgrade.
        frame, cells = self.cells(quantities=False)
        for cell in ([] if duplicates and exact_lock is None else cells):
            _, level, match = cell
            candidate = match.get("candidate") or {}
            if match.get("identity_accepted") and candidate.get("name") != target["name"]:
                continue
            if level is not None and level != 1 and level != target["level"]:
                continue
            row, facts, evidence = self.observe(frame, cell)
            expected_lock = False if exact_lock is None else exact_lock
            if signature(row) == signature(target) and row["locked"] == expected_lock:
                if quantities:
                    self.target_quantity(frame, cell[0], row, evidence)
                self.select_target(cell[0], facts, expected_lock, evidence)
                target["ordinal"] = row["ordinal"]
                stats["current_view_hits"] += 1
                return cell[0], facts, evidence, self.generation
        index = next(i for i, row in enumerate(rows) if row["id"] == target["id"])
        stable = anchors(rows)
        before = [(key, i) for key, i in stable.items() if i < index]
        after = [(key, i) for key, i in stable.items() if i > index]
        left = before[-1] if before else None
        right = after[0] if after else None
        # Leave two screenfuls for shifts from consumed stacks. Never turn a
        # stale coordinate into a click or an unbounded search from the top.
        hint = target["ordinal"]
        if left and hint - rows[left[1]]["ordinal"] <= 18:
            hint = rows[left[1]]["ordinal"]
        self.seek(max(0, hint - 18))
        stats["local_lookups"] += 1
        self.o.rt.log(f"祝福闪光{target['slot']}：在记录位置附近查找 {target['name']}·{target['level']}级，最多 {self.LOCAL_PAGES} 页。", detail=True)
        left_seen = left is None and self.position == 0
        right_seen = False
        left_ordinal = -1 if left_seen else None
        right_ordinal = None
        observed_ordinals = set()
        seen = []

        def complete_interval(end):
            return (left_ordinal is not None and end > left_ordinal
                    and all(value in observed_ordinals for value in range(left_ordinal + 1, end)))

        for frame, cells, at_bottom in self.pages(self.LOCAL_PAGES, quantities=False):
            stats["local_pages"] += 1
            for cell in cells:
                box, level, match = cell
                point = (box[0], box[1] + self.position)
                if any(abs(point[0] - x) < 12 and abs(point[1] - y) < 12 for x, y in seen):
                    continue
                seen.append(point)
                observed_ordinals.add(self.ordinal(box))
                candidate = match.get("candidate") or {}
                possible_target = not match.get("identity_accepted") or candidate.get("name") == target["name"]
                possible_anchor = any(bound and (not match.get("identity_accepted") or candidate.get("name") == bound[0][0])
                                      for bound in (left, right))
                if not possible_target and not possible_anchor:
                    continue
                row, facts, evidence = self.observe(frame, cell)
                key = anchor(row)
                if left and key == left[0]:
                    left_seen = True
                    left_ordinal = row["ordinal"]
                    rows[left[1]]["ordinal"] = row["ordinal"]
                if right and key == right[0]:
                    right_seen = True
                    right_ordinal = row["ordinal"]
                    rows[right[1]]["ordinal"] = row["ordinal"]
                if (signature(row) == signature(target)
                        and not right_seen
                        and (exact_lock is None and not row["locked"] or row["locked"] == exact_lock)):
                    if quantities:
                        self.target_quantity(frame, box, row, evidence)
                    self.select_target(box, facts, row["locked"], evidence)
                    target["ordinal"] = row["ordinal"]
                    return box, facts, evidence, self.generation
            if left_seen and right_seen:
                self.o.report["lookup_interval"] = {
                    "target": {key: target[key] for key in ("name", "slot", "level", "ordinal")},
                    "left": list(left[0]) if left else None, "left_ordinal": left_ordinal,
                    "right": list(right[0]), "right_ordinal": right_ordinal,
                    "observed_ordinals": sorted(observed_ordinals)}
                if right_ordinal <= left_ordinal:
                    raise RecheckSlot(target["slot"], "定位参照顺序变化，核对该部位")
                if complete_interval(right_ordinal):
                    stats["confirmed_absent"] += 1
                    return None
                raise IncompleteLookup("定位区间读取不完整，已保留待处理项，可重新运行")
            if at_bottom:
                end = max(observed_ordinals, default=-1) + 1
                if left_seen and right is None and complete_interval(end):
                    stats["confirmed_absent"] += 1
                    return None
                break
        raise RecheckSlot(target["slot"], "目标已超出原有局部定位范围，核对该部位")

    def target_quantity(self, frame, box, row, evidence):
        # Only the selected upgrade candidate needs a quantity. Reuse its
        # same-frame badge classification; stacks then enter count OCR.
        try:
            count, proof = read_count(self.o, frame, box, row["locked"], self.labels,
                                      self.generation, self.o.counter,
                                      classification=evidence.get("badge_classification"))
        except RuntimeError as error:
            self.o.record_card(frame, box, row, evidence, self.generation, self.o.counter, error=str(error))
            raise
        evidence.update(copies_before=count, quantity=proof)
        row.update(count=count, count_evidence=proof)
        self.o.record_card(frame, box, row, evidence, self.generation, self.o.counter)

    @resumable_observation
    def select_target(self, box, facts, locked, evidence):
        """Only matching mutation targets require selected-detail verification."""
        selected = evidence.get("selected_for_observation", False)
        state = self.o.select(box, facts, self.generation, verify_details=True, already_selected=selected)
        stats = self.o.report.setdefault("selection_stats", {"badge_reads": 0, "clicked_reads": 0})
        stats["clicked_reads"] += int(not selected)
        if state != ("locked" if locked else "unlocked"):
            raise RuntimeError("选中目标后锁定状态发生变化，未操作锁按钮")
        remember = getattr(self.o, "remember_ordered_selection", None)
        if remember is not None and not selected:
            remember(self)


def merge_prefix(old, prefix, cut, next_priority):
    """Moved/merged old stacks retain their oldest queue priority."""
    available = list(old)
    for row in prefix:
        same = [item for item in available
                if signature(item) == signature(row) and item["locked"] == row["locked"]]
        if same:
            prior = min(same, key=lambda item: item["priority"])
            row.update(id=prior["id"], priority=prior["priority"])
            available.remove(prior)
    for row in reversed(prefix):
        if row["priority"] == 0:
            row["priority"] = next_priority
            next_priority += 1
    used = {row["id"] for row in prefix}
    suffix = [deepcopy(row) for row in old[cut:] if row["id"] not in used]
    shift = (prefix[-1]["ordinal"] - old[cut - 1]["ordinal"]
             if prefix and cut else len(prefix))
    for row in suffix:
        row["ordinal"] = max(0, row["ordinal"] + shift)
    return prefix + suffix, next_priority


def baseline(ordered):
    priority = 1
    for slot in SLOTS:
        for row in reversed(ordered[slot]):
            row["priority"] = priority
            priority += 1
    decomposition_pending = any(
        row["rarity"] <= 4 and row["level"] == 0 and not row["locked"] and row["mutable"]
        for rows in ordered.values() for row in rows
    )
    return {"version": 1, "anchor_policy_version": 2, "complete": True, "sort": "acquired_desc",
            "slots": ordered, "next_priority": priority, "unfinished": None,
            "pending_operation": None, "decomposition_pending": decomposition_pending,
            "reason": None}
