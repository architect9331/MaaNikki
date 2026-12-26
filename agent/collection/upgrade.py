"""Repeated Eureka upgrades with individually confirmed, never retried spending."""
from __future__ import annotations

import re

import numpy as np

from task_control import ForegroundChanged, task_time as time
from .details import COLORS, TEXT_NORMALIZATION, TITLE, parse_title
from .locking import READY
from .scanner import LEVEL, FocusRetryBudget, IncompleteObservation, RescanSlot, clean_text


UPGRADE = "MaaNikki_Pursuit_UpgradeReady"
RESULT = "MaaNikki_Pursuit_UpgradeResult"
ZHENCAI = "MaaNikki_Pursuit_ZhencaiPage"
FILTER = r"[5五]星及以下素材"

# Verified on 1280x720 v3.0 Lv.10 RESULT + 祝福闪光臻彩进阶 captures.
# ZHENCAI_TITLE_ROI stops at x=1155, cleanly before the 5-star icons at x>=1170.
RESULT_LEVEL_ROI = [590, 160, 95, 70]
RESULT_COLOR_LABEL_ROI = [440, 365, 200, 48]
RESULT_COLOR_VALUE_ROI = [690, 365, 145, 50]
ZHENCAI_TITLE_ROI = [890, 35, 265, 48]
ZHENCAI_COLOR_ROI = [960, 228, 130, 42]
ZHENCAI_BACK_TARGET = [38, 38]


class UpgradeUI:
    def __init__(self, owner):
        self.owner, self.rt = owner, owner.rt
        self.layout = owner.upgrade_layout
        self._last_read_focus_gen = None

    def upgrade_ready(self):
        # The fixed right-hand panel is present at every upgrade level. The
        # result overlay dims it and shows the stat summary until dismissed.
        # In v3.0, a maxed 5-star blessing's top-left title switches to
        # "祝福闪光臻彩进阶" even on the upgrade panel itself; rely on the
        # bright right-hand UPGRADE panel (color label + upgrade/max/zhencai
        # button) and absence of RESULT rather than rejecting ZHENCAI here.
        with self.rt.observe():
            frame = self.rt.frame()
            return (frame is not None and int(frame[180:215, 948:1028].max()) >= 180
                    and self.rt.hit(UPGRADE) and not self.rt.hit(RESULT))

    def in_zhencai_subpage(self):
        """Return True only when genuinely on a bright Zhencai subpage (no RESULT overlay and no UPGRADE panel)."""
        with self.rt.observe():
            frame = self.rt.frame()
            return (frame is not None and int(frame[180:215, 948:1028].max()) >= 180
                    and not self.rt.hit(RESULT)
                    and not self.rt.hit(UPGRADE)
                    and self.rt.hit(ZHENCAI))

    def list_ready(self):
        """Return True when back on the blessing inventory list with no RESULT overlay."""
        with self.rt.observe():
            return bool(not self.rt.hit(RESULT) and self.rt.hit(READY))

    def frame(self, generation, page=UPGRADE):
        frame = self.rt.capture()
        self.owner.check_generation(generation)
        if frame is None or frame.shape[:2] != (720, 1280):
            raise IncompleteObservation("升级截图尺寸无效")
        overlay = self.rt.recognize(RESULT, image=frame) if page == UPGRADE else None
        self.owner.check_generation(generation)
        if overlay and overlay.hit:
            raise IncompleteObservation("升级结果弹层尚未关闭，未读取底下升级页")
        result = self.rt.recognize(page, image=frame)
        self.owner.check_generation(generation)
        if not result or not result.hit:
            if page == UPGRADE:
                zhencai = self.rt.recognize(ZHENCAI, image=frame)
                self.owner.check_generation(generation)
                if zhencai and zhencai.hit:
                    raise IncompleteObservation("误入祝福闪光臻彩进阶界面，先返回升级页")
            raise IncompleteObservation("升级页面特征未确认")
        if page == UPGRADE and int(frame[180:215, 948:1028].max()) < 180:
            raise IncompleteObservation("升级结果弹层尚未关闭，未读取底下升级页")
        return frame

    def _field_roi(self, field):
        roi = list(self.layout[field])
        if field == "material_filter" and len(roi) == 4:
            # Exclude the right-side dropdown chevron so OCR never appends stray glyph noise.
            roi[2] = min(roi[2], 180)
        return roi

    def text(self, field, frame):
        return clean_text(self.rt.text(self._field_roi(field), image=frame))

    def _same_roi_pixels(self, first, second, roi):
        same_fn = getattr(self.owner, "same_pixels", None)
        if callable(same_fn):
            return bool(same_fn(first, second, roi))
        return False

    def read(self, generation, keys=("name", "level", "xp", "maxed")):
        previous = None
        prev_frame = None
        rois = {key: self._field_roi(key) for key in keys}
        for attempt in range(8):
            self.rt.check_focus()
            focus_gen = self.rt._focus_generation
            frame = self.frame(generation)
            if previous is not None and prev_frame is not None:
                # Independent fresh capture with unchanged field pixels: reuse
                # prior deterministic OCR instead of running 4-6 redundant passes.
                fields = {
                    key: (previous[key] if self._same_roi_pixels(prev_frame, frame, rois[key])
                          else self.text(key, frame))
                    for key in keys
                }
            else:
                fields = {key: self.text(key, frame) for key in keys}
            self.owner.check_generation(generation)
            if fields == previous:
                self._last_read_focus_gen = focus_gen
                return fields, frame
            previous = fields
            prev_frame = frame
            if not self.rt.pause(.10 if attempt == 0 else .15):
                raise IncompleteObservation("升级信息核对中断")
        raise IncompleteObservation("升级页面信息未稳定")

    @staticmethod
    def integer(text):
        numbers = re.findall(r"\d+", re.sub(r"[,，\s]", "", text))
        return int(numbers[0]) if len(numbers) == 1 else None

    @staticmethod
    def experience(text):
        match = re.fullmatch(r"(?:经验)?(\d+)[/／](\d+)", text)
        if not match:
            return None
        current, total = map(int, match.groups())
        return current if 0 <= current <= total and total > 0 else None

    def return_list(self, generation=None):
        self.rt.check_focus()
        # Returning via Esc is non-destructive and preserves selection. Allow a
        # short ready recheck and bounded retries when post-level-up UI settles.
        if not self.rt.ui.enter_page(
                lambda: self.rt.key(27, 0),
                READY,
                source=self.upgrade_ready,
                recover=lambda: self.rt.ui.wait_page(self.upgrade_ready, seconds=2),
                attempts=3):
            raise IncompleteObservation("升级页面未能返回祝福闪光列表")
        self.rt.check_focus()

    def clear(self, generation):
        self.owner.check_generation(generation)
        if not self.rt.action("Click", target=self.layout["clear"]):
            raise RuntimeError("未能清空升级材料")
        fields, _ = self.read(generation, ("material_count",))
        if self.integer(fields["material_count"]) != 0:
            raise RuntimeError("未确认升级材料为空")

    def _parse_preview_levels(self, raw_level, frame, current_level, maximum):
        """Parse '等级 X » Y' even when OCR drops '»' between current and green preview levels."""
        levels = [int(value) for value in re.findall(r"\d+", raw_level)]
        if 1 <= len(levels) <= 2 and levels[0] == current_level and all(
            current_level <= value <= maximum for value in levels
        ):
            return levels
        x, y, w, h = self.layout["level"]
        patch = frame[y:y + h, x:x + w].astype(np.int16)
        b, g, r = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
        green = (g - r > 15) & (g > 110) & (g - b > 10)
        xs = np.where(green)[1]
        if len(xs) >= 10:
            split_x = max(8, min(w - 8, int(xs.min()) - 4))
            left_val = self.integer(clean_text(self.rt.text([x, y, split_x, h], image=frame)))
            right_val = self.integer(clean_text(self.rt.text([x + split_x, y, w - split_x, h], image=frame)))
            if left_val == current_level and right_val is not None and current_level <= right_val <= maximum:
                return [left_val, right_val]
        raise RuntimeError("升级预览等级无效，未提交升级")

    def full_color(self, generation, name, maximum=10):
        fields, frame = self.read(generation, ("name", "level", "maxed", "color"))
        colors = {mapped for label, mapped in COLORS.items() if label in fields["color"]}
        if (fields["name"] != name or self.integer(fields["level"]) != maximum
                or "等级已满" not in fields["maxed"] or len(colors) != 1):
            raise RuntimeError("未同时确认名称、满级等级、等级已满提示和颜色")
        color = next(iter(colors))
        if color not in self.owner.definitions[name]["colors"]:
            raise RuntimeError("满级页颜色不在当前图鉴中")
        return color, frame

    def _arrived(self, *, allow_list=False):
        with self.rt.observe():
            return self.upgrade_ready() or (allow_list and self.list_ready())

    def leave_zhencai(self, *, attempts=4, allow_list=False):
        """Back out of a separate v3.0 祝福闪光臻彩进阶 subpage via Esc (with back-button fallback)."""
        arrived = (lambda: self._arrived(allow_list=True)) if allow_list else self.upgrade_ready
        if not self.in_zhencai_subpage():
            return arrived()
        click_count = 0

        def step_back():
            nonlocal click_count
            click_count += 1
            if click_count <= 2:
                return self.rt.key(27, 0)
            return self.rt.action("Click", target=ZHENCAI_BACK_TARGET)

        return self.rt.ui.enter_page(
            step_back,
            arrived,
            source=self.in_zhencai_subpage,
            attempts=attempts,
        )

    def dismiss_result(self, *, attempts=4, allow_list=False, stay_on_zhencai=False):
        # Click the blank 3D-preview floor as prompted ("点击空白区域继续") rather
        # than immediately pressing interact (F): in v3.0, F on a maxed non-rainbow
        # 5-star blessing opens 祝福闪光臻彩进阶 directly, and Esc does not close RESULT.
        # Fall back to an alternate blank point and then skip key (only while RESULT
        # is still confirmed open) if a single blank click is swallowed during animation.
        arrived = (lambda: self._arrived(allow_list=True)) if allow_list else self.upgrade_ready
        click_count = 0

        def dismiss_once():
            nonlocal click_count
            click_count += 1
            if click_count <= 2:
                return self.rt.action("Click", target=[640, 660])
            if click_count == 3:
                return self.rt.action("Click", target=[260, 500])
            return bool(self.rt.hit(RESULT) and self.rt.key("skip", 0))

        if self.rt.ui.enter_page(
            dismiss_once,
            lambda: arrived() or self.in_zhencai_subpage(),
            source=RESULT,
            recover=lambda: self.rt.ui.wait_page(RESULT, seconds=2),
            attempts=attempts,
        ):
            if self.in_zhencai_subpage():
                return True if stay_on_zhencai else self.leave_zhencai(allow_list=allow_list)
            return arrived()
        if not self.rt.stopped and self.in_zhencai_subpage():
            return True if stay_on_zhencai else self.leave_zhencai(allow_list=allow_list)
        return arrived()

    def _read_result_color(self, current, maximum, *, expected_focus_gen=None):
        """Opportunistically read the newly rolled Lv.10 color from the RESULT overlay."""
        for attempt in range(3):
            if self.rt.stopped:
                return None, None
            if expected_focus_gen is not None and self.rt._focus_generation != expected_focus_gen:
                return None, None
            frame = self.rt.capture()
            if frame is None or frame.shape[:2] != (720, 1280):
                return None, None
            if expected_focus_gen is not None and self.rt._focus_generation != expected_focus_gen:
                return None, None
            overlay = self.rt.recognize(RESULT, image=frame)
            if not overlay or not overlay.hit:
                return None, None
            level = self.integer(clean_text(self.rt.text(RESULT_LEVEL_ROI, image=frame)))
            label = clean_text(self.rt.text(RESULT_COLOR_LABEL_ROI, image=frame))
            color_text = clean_text(self.rt.text(RESULT_COLOR_VALUE_ROI, image=frame))
            colors = {mapped for text_label, mapped in COLORS.items() if text_label in color_text}
            if level == maximum and "刷新颜色" in label and len(colors) == 1:
                color = next(iter(colors))
                if color in self.owner.definitions[current["name"]]["colors"]:
                    return color, frame
            if attempt < 2 and not self.rt.pause(0.25):
                return None, None
        return None, None

    def _matches_zhencai_name(self, read_name: str, expected_name: str) -> bool:
        """Confirm a Zhencai title matches the upgraded blessing without cross-set ambiguity.

        On 720p captures, OCR can occasionally drop a radical on one CJK character
        (e.g. '初雪' -> '刀雪'). When the slot already matches exactly on the Zhencai
        panel opened directly for the just-upgraded blessing, accept a 1-character
        substitution only if ``read_name`` is not another catalog set name, has the
        exact same length (>= 2), and ``expected_name`` is the unique catalog set
        within Hamming distance <= 1 of ``read_name``.
        """
        if read_name == expected_name:
            return True
        if len(read_name) != len(expected_name) or len(expected_name) < 2:
            return False
        catalog_names = self.owner.definitions
        if read_name in catalog_names:
            return False
        if sum(a != b for a, b in zip(read_name, expected_name)) != 1:
            return False
        close = [
            name
            for name in catalog_names
            if len(name) == len(read_name) and sum(a != b for a, b in zip(read_name, name)) <= 1
        ]
        return close == [expected_name]

    def _read_maxed_from_zhencai(self, generation, current, maximum, *, need_color):
        """Read confirmed Lv.10 identity and color directly from the v3.0 祝福闪光臻彩进阶 panel.

        In v3.0, the 祝福闪光臻彩进阶 subpage exclusively opens for maxed (Lv.10)
        5-star blessings. Do not gate on OCR of the sparkle-occluded ``等级.10``
        overlay inside the animated preview card; instead require the bright
        un-dimmed Zhencai panel, unambiguous ``name · slot`` title match, and (when
        needed) a unique catalog color on the solid beige panel.
        """
        previous = None
        prev_frame = None
        for attempt in range(8):
            self.rt.check_focus()
            frame = self.rt.capture()
            self.owner.check_generation(generation)
            if frame is None or frame.shape[:2] != (720, 1280):
                raise IncompleteObservation("臻彩进阶截图尺寸无效")
            overlay = self.rt.recognize(RESULT, image=frame)
            self.owner.check_generation(generation)
            if overlay and overlay.hit:
                raise IncompleteObservation("升级结果弹层尚未关闭，未读取臻彩进阶页")
            if int(frame[180:215, 948:1028].max()) < 180:
                raise IncompleteObservation("升级结果弹层尚未关闭，未读取臻彩进阶页")
            zhencai = self.rt.recognize(ZHENCAI, image=frame)
            self.owner.check_generation(generation)
            if not zhencai or not zhencai.hit:
                raise IncompleteObservation("臻彩进阶页面特征未确认")
            if (previous is not None and prev_frame is not None
                    and self._same_roi_pixels(prev_frame, frame, ZHENCAI_TITLE_ROI)
                    and (not need_color or self._same_roi_pixels(prev_frame, frame, ZHENCAI_COLOR_ROI))):
                fields = previous
            else:
                fields = (
                    clean_text(self.rt.text(ZHENCAI_TITLE_ROI, image=frame)).translate(TEXT_NORMALIZATION),
                    clean_text(self.rt.text(ZHENCAI_COLOR_ROI, image=frame)) if need_color else "",
                )
            self.owner.check_generation(generation)
            title_text, color_text = fields
            # Do not treat fading-in empty right-panel fields as a stabilized mismatch.
            fields_populated = bool(title_text and (not need_color or color_text))
            if fields_populated and fields == previous:
                parsed = parse_title(title_text)
                read_name, read_slot = parsed if parsed is not None else ("", "")
                if (
                    parsed is None
                    or read_slot != current["slot"]
                    or not self._matches_zhencai_name(read_name, current["name"])
                ):
                    raise RuntimeError("臻彩进阶页未同时确认同一对象的名称和部位，停止且不重试")
                if read_name != current["name"]:
                    self.rt.log(
                        f"臻彩进阶页标题单字容错确认：「{read_name}·{current['slot']}」→「{current['name']}·{current['slot']}」。",
                        detail=True,
                    )
                color = None
                if need_color:
                    colors = {label_map for label_key, label_map in COLORS.items() if label_key in color_text}
                    if len(colors) != 1:
                        raise RuntimeError("臻彩进阶页未能唯一读取满级颜色，停止且不重试")
                    color = next(iter(colors))
                    if color not in self.owner.definitions[current["name"]]["colors"]:
                        raise RuntimeError("臻彩进阶页颜色不在当前图鉴中")
                return color, frame
            previous = fields if fields_populated else None
            prev_frame = frame if fields_populated else None
            if not self.rt.pause(0.10 if fields_populated and attempt == 0 else 0.16):
                raise IncompleteObservation("臻彩进阶信息核对中断")
        raise IncompleteObservation("臻彩进阶页面信息未稳定")

    def _cleanup_hover_best_effort(self, generation):
        if getattr(self.owner, "_hover_box", None) is None:
            return
        if self.rt.stopped:
            self.owner._hover_box = None
            return
        try:
            self.owner.clear_hover(generation)
        except Exception:
            self.owner._hover_box = None

    def _read_maxed_from_list(self, current, maximum, *, need_color):
        """Verify a newly maxed blessing after v3.0 auto-returns to the inventory list."""
        list_gen = self.owner.current_generation()
        frame = self.owner.clear_hover(list_gen)
        levels = self.owner.ocr(self.owner.grid, frame, LEVEL)
        cards = self.owner.cards(frame, levels)
        selected_boxes = [card_box for card_box in cards if self.owner.selected(frame, card_box)]
        if not selected_boxes and hasattr(self.owner, "unhovered_selected"):
            selected_boxes = [
                card_box for card_box in cards if self.owner.unhovered_selected(frame, card_box)
            ]
        if len(selected_boxes) != 1:
            raise IncompleteObservation("满级返回列表后未唯一确认当前选中闪光")
        selected_box = selected_boxes[0]
        settled_frame = self.owner._settle_selected_card(frame, selected_box, list_gen)
        if not (getattr(self.owner, "active", None) or {}).get("locked", False):
            # An unlocked embryo never becomes locked automatically on reaching Lv.10.
            # If an already-locked copy of the same (name, slot) is selected instead,
            # abort without confirming so recovery reconciles and protects the real roll.
            if self.owner.lock_state(list_gen, frame=settled_frame) != "unlocked":
                raise RuntimeError("满级返回列表后选中项为已锁定状态，与刚升级闪光不符，停止且不重试")
        result_frame = settled_frame
        try:
            tooltip, latest = self.owner._read_selected_tooltip(selected_box, list_gen)
            if tooltip is not None and latest is not None:
                result_frame = latest
            observed = tooltip
            # For newly rolled 5-star colors, require authoritative tooltip text in
            # 720p mode rather than inferring color from the cream-highlighted icon.
            if observed is None and (not need_color or getattr(self.owner, "_tall_mode", False)):
                selected, = self.owner.recognize_cards(
                    settled_frame, [selected_box], current["slot"], purpose="selected_recheck"
                )
                observed = selected["model_facts"]
        except BaseException:
            self._cleanup_hover_best_effort(list_gen)
            raise
        if observed is None:
            self._cleanup_hover_best_effort(list_gen)
            raise IncompleteObservation("满级返回列表后未能读取选中闪光详情")
        if (
            observed.get("name") != current["name"]
            or observed.get("slot") != current["slot"]
            or observed.get("rarity") != current["rarity"]
            or observed.get("level") != maximum
        ):
            self._cleanup_hover_best_effort(list_gen)
            raise RuntimeError("满级返回列表后未确认同一对象的满级状态，停止且不重试")
        color = None
        if need_color:
            color = observed.get("color")
            if color not in self.owner.definitions[current["name"]]["colors"]:
                self._cleanup_hover_best_effort(list_gen)
                raise RuntimeError("满级返回列表后颜色不在当前图鉴中")
        if getattr(self.owner, "_hover_box", None) is not None:
            self.owner.clear_hover(list_gen)
        return color, result_frame, list_gen

    def _recover_upgrade_page(self, current, *, step=0, evidence=None, maximum=10):
        self.rt.check_focus()
        if self.rt.hit(RESULT):
            if not self.dismiss_result(attempts=3):
                raise IncompleteObservation("切回后未能关闭升级完成界面，已保存进度")
        if self.in_zhencai_subpage():
            self.leave_zhencai()
        if not self.rt.ui.wait_page(self.upgrade_ready, seconds=3):
            raise IncompleteObservation("切回后未确认祝福闪光升级页面，已保存进度")
        new_gen = self.owner.current_generation()
        chk, _ = self.read(new_gen, ("name", "level", "maxed", "material_count"))
        if chk["name"] != current["name"]:
            raise IncompleteObservation("切回后升级对象或等级已变化，已保存进度")
        if self.owner.pending is None:
            mat_count = self.integer(chk["material_count"])
            if mat_count is None or mat_count > 0:
                self.clear(new_gen)
                chk, _ = self.read(new_gen, ("name", "level", "maxed", "material_count"))
        chk_level = self.integer(chk["level"])
        level_ok = (
            chk_level is not None and (
                chk_level == current["level"]
                or (
                    step == 0
                    and isinstance(evidence, dict)
                    and evidence.get("level_source") == "numeral_model"
                    and 0 <= chk_level < maximum
                    and "等级已满" not in chk["maxed"]
                )
            )
        )
        if chk["name"] != current["name"] or not level_ok:
            raise IncompleteObservation("切回后升级对象或等级已变化，已保存进度")
        return new_gen

    def _recover_selection_after_upgrade(self, facts, list_gen):
        if not getattr(self.owner, "prepared", False):
            # Uninitialized daily wishes do not lock colors; avoid extra list OCR.
            self.owner.protect_selected(facts, list_gen)
            return
        if self.owner.key(facts) in self.owner.protected:
            self.owner.protect_selected(facts, list_gen)
            return
        frame = (
            self.owner.clear_hover(list_gen)
            if hasattr(self.owner, "clear_hover")
            else self.owner.frame(list_gen)
        )
        levels = self.owner.ocr(self.owner.grid, frame, LEVEL)
        cards = self.owner.cards(frame, levels)
        selected_boxes = [box for box in cards if self.owner.selected(frame, box)]
        if not selected_boxes and hasattr(self.owner, "unhovered_selected"):
            selected_boxes = [box for box in cards if self.owner.unhovered_selected(frame, box)]
        for box in selected_boxes:
            matched, _ = self.owner.verify_selected_card(
                frame, box, facts, list_gen, slot=facts["slot"]
            )
            if matched:
                self.owner.protect_selected(facts, list_gen)
                return
        if getattr(self.owner, "prepared", False):
            self.owner.rebuild_slot(facts["slot"])
            return
        self.owner.protect_selected(facts, list_gen)

    def _ensure_five_star_filter(self, frame, page_gen):
        text = self.text("material_filter", frame)
        self.owner.check_generation(page_gen)
        if re.fullmatch(FILTER, text):
            # Already verified on the settled pre-fill frame; skip redundant re-capture & OCR.
            return frame
        selected = False
        for _ in range(2):
            self.owner.check_generation(page_gen)
            if not self.rt.action("Click", target=self.layout["material_filter"]):
                continue
            if not self.rt.pause(0.35):
                self.owner.check_generation(page_gen)
                raise IncompleteObservation("升级素材筛选切换中断")
            deadline = time.monotonic() + 1.5
            while not self.rt.stopped and time.monotonic() < deadline:
                self.owner.check_generation(page_gen)
                if self.rt.click_text("^" + FILTER + "$", self.layout["filter_choices"]):
                    selected = True
                    break
                if not self.rt.pause(0.2):
                    self.owner.check_generation(page_gen)
                    raise IncompleteObservation("升级素材筛选选择中断")
            if selected:
                break
        if not selected:
            self.owner.check_generation(page_gen)
            raise RuntimeError("未能选择五星及以下升级素材")
        for attempt in range(6):
            self.owner.check_generation(page_gen)
            frame = self.frame(page_gen)
            if re.fullmatch(FILTER, self.text("material_filter", frame)):
                self.owner.check_generation(page_gen)
                return frame
            if attempt < 5 and not self.rt.pause(0.2):
                self.owner.check_generation(page_gen)
                raise IncompleteObservation("升级素材筛选确认中断")
        self.owner.check_generation(page_gen)
        raise RuntimeError("升级素材星级未确认，未一键放入")

    def run(self, box, facts, evidence, generation, *, once=False):
        self.owner.ensure_known_materials()
        maximum = self.owner.catalog["upgrade_costs"][str(facts["rarity"])]["max_level"]
        if (facts["rarity"] not in ((3, 4, 5) if once else (5,))
                or not 0 <= facts["level"] < maximum):
            raise RuntimeError("升级对象星级或等级不符合当前处理模式")
        self.owner.check_generation(generation)
        if not self.rt.ui.enter_page(
                lambda: self.rt.action("Click", target=self.layout["entrance"]),
                self.upgrade_ready, source=READY, attempts=1):
            raise IncompleteObservation("未确认祝福闪光升级页面")
        current = dict(facts)
        page_gen = self.owner.current_generation()
        focus_switched = page_gen != generation
        # Each auto-fill may stop at an intermediate level. Keep this selection
        # until maxed or short of resources; never infer colour from the overlay.
        for step in range(100):
            # A fresh upgrade page, or a confirmed completed upgrade, starts
            # with no selected materials. Only clear a nonempty rejected batch.
            prepared = None
            pre_budget = FocusRetryBudget(self.rt, max_stalled=4)
            while True:
                pre_budget.begin()
                try:
                    fields, frame = self.read(page_gen)
                    page_level = self.integer(fields["level"])
                    if (
                        step == 0
                        and fields["name"] == current["name"]
                        and page_level is not None
                        and page_level != current["level"]
                        and 0 <= page_level < maximum
                        and "等级已满" not in fields["maxed"]
                        and isinstance(evidence, dict)
                        and evidence.get("level_source") == "numeral_model"
                    ):
                        current["level"] = page_level
                        if getattr(self.owner, "active", None) is not None:
                            self.owner.active["level"] = page_level
                    if fields["name"] != current["name"] or page_level != current["level"]:
                        raise RuntimeError("升级页名称或当前等级与选中闪光不一致")
                    old_xp = self.experience(fields["xp"])
                    frame = self._ensure_five_star_filter(frame, page_gen)
                    # The page, target and filter are already verified. Small button
                    # text is not a reliable OCR gate; verify the resulting count below.
                    self.owner.check_generation(page_gen)
                    if (not self.rt.action("Click", target=self.layout["auto_fill"])
                            or not self.rt.pause(.25)):
                        raise RuntimeError("未能一键放入升级素材")
                    fields, frame = self.read(page_gen, ("name", "level", "bling", "cost", "material_count", "material_filter"))
                    submit_focus_gen = self._last_read_focus_gen
                    if fields["name"] != current["name"]:
                        raise RuntimeError("放入材料后升级对象发生变化")
                    levels = self._parse_preview_levels(fields["level"], frame, current["level"], maximum)
                    amount = self.integer(fields["material_count"])
                    if amount is None:
                        raise RuntimeError("升级材料数量无法读取")
                    bling = self.integer(fields["bling"])
                    if bling is not None and bling >= 0:
                        self.owner.observe_bling(bling)
                    if amount == 0:
                        self.return_list()
                        return {"status": "materials_shortage", "facts": current}
                    cost = self.integer(fields["cost"])
                    if bling is None or cost is None or cost <= 0:
                        raise RuntimeError("升级噗灵持有量或费用无法读取")
                    reserve = 0 if once else max(0, int(getattr(self.owner, "reserve_bling", 0) or 0))
                    if bling < cost + reserve:
                        self.clear(page_gen)
                        self.return_list()
                        return {"status": "bling_shortage", "bling": bling, "cost": cost,
                                "reserve_bling": reserve, "facts": current}
                    if not re.fullmatch(FILTER, fields["material_filter"]):
                        self.owner.check_generation(page_gen)
                        raise RuntimeError("提交前升级素材选项发生变化")
                    self.owner.check_generation(page_gen)
                    self.rt.check_focus()
                    if submit_focus_gen is None or self.rt._focus_generation != submit_focus_gen:
                        raise ForegroundChanged("提交前焦点变化，重新核对升级预览")
                    operation = self.owner.begin_change("upgrade", current, evidence, frame,
                                                        preview_level=levels[-1], cost=cost, bling_before=bling,
                                                        material_rarity_max=5, experience_before=old_xp)
                    try:
                        self.owner.check_generation(page_gen)
                        self.owner.submit_change(operation)
                        clicked = self.rt.action("Click", target=self.layout["submit"], focus_generation=submit_focus_gen)
                    except (RescanSlot, ForegroundChanged):
                        self.owner.reconcile_change("cancelled_before_input")
                        raise
                    if not clicked:
                        raise RuntimeError("升级提交结果不确定，已停止且不重试")
                    prepared = (operation, old_xp, levels[-1], submit_focus_gen)
                    break
                except (RescanSlot, ForegroundChanged):
                    if self.owner._has_live_pending() or self.rt.stopped or not pre_budget.advance():
                        raise
                    focus_switched = True
                    page_gen = self._recover_upgrade_page(
                        current, step=step, evidence=evidence, maximum=maximum
                    )
            if prepared is None:
                raise IncompleteObservation("切回后升级准备未完成，已保存进度")
            operation, old_xp, preview_level, submit_focus_gen = prepared

            updated = None
            expect_result_modal = preview_level > current["level"]
            allow_list_return = preview_level == maximum
            returned_to_list = False
            need_verify_selection = False
            observed_result = None

            def _capture_result_color():
                nonlocal observed_result
                if (
                    allow_list_return
                    and observed_result is None
                    and not focus_switched
                    and self.rt._focus_generation == submit_focus_gen
                    and (not once or facts["rarity"] == 5)
                ):
                    res_color, res_frame = self._read_result_color(
                        current, maximum, expected_focus_gen=submit_focus_gen
                    )
                    if res_color is not None:
                        observed_result = (res_color, res_frame)

            def _post_page_ready():
                with self.rt.observe():
                    return (
                        self.upgrade_ready()
                        or (allow_list_return and (self.list_ready() or self.in_zhencai_subpage()))
                    )

            def _post_any_page():
                with self.rt.observe():
                    return _post_page_ready() or self.rt.hit(RESULT) or self.in_zhencai_subpage()

            post_budget = FocusRetryBudget(self.rt, max_stalled=4)
            first_post = True
            while True:
                post_budget.begin()
                try:
                    if expect_result_modal and first_post and not focus_switched:
                        if not self.rt.ui.wait_page(RESULT, seconds=20):
                            if not _post_page_ready():
                                raise RuntimeError("未确认升级完成界面，已停止且不重试")
                    elif not expect_result_modal:
                        def _xp_settled():
                            if self.rt.hit(RESULT):
                                return True
                            if not self.upgrade_ready():
                                return False
                            snap = self.rt.frame()
                            if snap is None:
                                return False
                            cur_lv = self.integer(self.text("level", snap))
                            cur_xp = self.experience(self.text("xp", snap))
                            return bool(
                                (cur_lv is not None and cur_lv > current["level"])
                                or (
                                    cur_lv == current["level"]
                                    and cur_xp is not None
                                    and old_xp is not None
                                    and cur_xp > old_xp
                                )
                            )
                        if not self.rt.ui.wait_page(_xp_settled, seconds=10):
                            if not self.upgrade_ready():
                                raise RuntimeError("未确认升级完成界面，已停止且不重试")
                    elif not _post_page_ready():
                        if not self.rt.ui.wait_page(RESULT, seconds=20):
                            if not _post_page_ready():
                                raise RuntimeError("未确认升级完成界面，已停止且不重试")
                    first_post = False
                    page_gen = self.owner.current_generation()
                    if page_gen != generation:
                        focus_switched = True
                    if self.rt.hit(RESULT):
                        _capture_result_color()
                        if not self.dismiss_result(
                            attempts=4,
                            allow_list=allow_list_return,
                            stay_on_zhencai=allow_list_return,
                        ):
                            raise RuntimeError("未能关闭升级完成界面")
                    if not allow_list_return and self.in_zhencai_subpage():
                        if not self.leave_zhencai(allow_list=False):
                            raise RuntimeError("未能从臻彩进阶返回升级界面")
                    if not _post_page_ready():
                        # Max-level (10) upgrades play a brief dimmed "(10)"
                        # transition after the result overlay closes; wait for
                        # the underlying upgrade, Zhencai, or inventory list page to settle.
                        if not self.rt.ui.wait_page(_post_any_page, seconds=5):
                            raise IncompleteObservation("升级结果弹层尚未关闭，未读取底下升级页")
                        if self.rt.hit(RESULT):
                            _capture_result_color()
                            if not self.dismiss_result(
                                attempts=4,
                                allow_list=allow_list_return,
                                stay_on_zhencai=allow_list_return,
                            ):
                                raise RuntimeError("未能关闭升级完成界面")
                        if not allow_list_return and self.in_zhencai_subpage():
                            if not self.leave_zhencai(allow_list=False):
                                raise RuntimeError("未能从臻彩进阶返回升级界面")
                    with self.rt.observe():
                        on_upgrade = self.upgrade_ready()
                        on_zhencai = allow_list_return and not on_upgrade and self.in_zhencai_subpage()
                        on_list = allow_list_return and not on_upgrade and not on_zhencai and self.list_ready()
                    if on_zhencai:
                        need_color = not once or facts["rarity"] == 5
                        color, frame = self._read_maxed_from_zhencai(
                            page_gen, current, maximum, need_color=need_color
                        )
                        if not self.leave_zhencai(allow_list=True):
                            raise RuntimeError("未能从臻彩进阶返回升级界面")
                        with self.rt.observe():
                            returned_to_list = not self.upgrade_ready() and self.list_ready()
                        level, xp = maximum, None
                        updated = {**current, "level": maximum, "color": color}
                        need_verify_selection = returned_to_list
                        break
                    if on_list:
                        need_color = not once or facts["rarity"] == 5
                        try:
                            color, frame, page_gen = self._read_maxed_from_list(
                                current, maximum, need_color=need_color
                            )
                        except IncompleteObservation:
                            if (
                                observed_result is None
                                or focus_switched
                                or self.rt._focus_generation != submit_focus_gen
                                or not self.list_ready()
                            ):
                                raise
                            # When a newly maxed Lv.10 roll merges into an existing
                            # unlocked duplicate stack, the inventory list drops the
                            # single-card selection highlight. Fall back to the color
                            # positively read from the Lv.10 RESULT overlay and let
                            # _recover_selection_after_upgrade verify/lock any new color.
                            color, frame = observed_result
                            page_gen = self.owner.current_generation()
                            need_verify_selection = True
                        level, xp = maximum, None
                        updated = {**current, "level": maximum, "color": color}
                        returned_to_list = True
                        break
                    fields, frame = self.read(page_gen)
                    level, xp = self.integer(fields["level"]), self.experience(fields["xp"])
                    if (fields["name"] != current["name"] or level is None
                            or not current["level"] <= level <= maximum
                            or level == current["level"] and (xp is None or old_xp is None or xp <= old_xp)):
                        raise RuntimeError("升级后未确认同一对象的等级或经验增长，停止且不重试")
                    updated = {**current, "level": level, "color": None}
                    if level == maximum and (not once or facts["rarity"] == 5):
                        updated["color"], frame = self.full_color(page_gen, current["name"], maximum)
                    break
                except IncompleteObservation:
                    first_post = False
                    if self.rt.stopped or not post_budget.advance(stalled=True):
                        raise
                    if self.rt.hit(RESULT):
                        _capture_result_color()
                        page_gen = self.owner.current_generation()
                        if not self.dismiss_result(
                            attempts=4,
                            allow_list=allow_list_return,
                            stay_on_zhencai=allow_list_return,
                        ):
                            raise RuntimeError("未能关闭升级完成界面")
                    elif self.in_zhencai_subpage():
                        page_gen = self.owner.current_generation()
                        if not allow_list_return and not self.leave_zhencai(allow_list=False):
                            raise RuntimeError("未能从臻彩进阶返回升级界面")
                    elif allow_list_return and self.list_ready():
                        page_gen = self.owner.current_generation()
                    elif not _post_page_ready() and self.rt.ui.wait_page(_post_any_page, seconds=5):
                        page_gen = self.owner.current_generation()
                        if self.rt.hit(RESULT):
                            _capture_result_color()
                            if not self.dismiss_result(
                                attempts=4,
                                allow_list=allow_list_return,
                                stay_on_zhencai=allow_list_return,
                            ):
                                raise RuntimeError("未能关闭升级完成界面")
                        if not allow_list_return and self.in_zhencai_subpage() and not self.leave_zhencai(allow_list=False):
                            raise RuntimeError("未能从臻彩进阶返回升级界面")
                    else:
                        raise
                except (RescanSlot, ForegroundChanged):
                    first_post = False
                    if self.rt.stopped or not post_budget.advance():
                        raise
                    focus_switched = True
                    page_gen = self.owner.current_generation()
            if updated is None:
                raise RuntimeError("切回后未能确认升级结果，已停止且不重试")

            operation["result_image"] = self.owner.image(
                f"upgrade_result_{len(self.owner.journal['operations']):04d}.jpg", frame)
            operation["experience_after"] = xp
            self.owner.confirm_upgrade(operation, current, updated)
            if level == maximum or once:
                if not returned_to_list:
                    self.return_list()
                list_gen = self.owner.current_generation()
                if self.rt._focus_generation != submit_focus_gen or list_gen != page_gen:
                    focus_switched = True
                # Esc (or v3.0's auto-return on Lv.10) preserves the selected item when focus was uninterrupted.
                if level == maximum and facts["rarity"] == 5:
                    protect_budget = FocusRetryBudget(self.rt, max_stalled=1)
                    while True:
                        protect_budget.begin()
                        try:
                            if focus_switched or need_verify_selection:
                                self._recover_selection_after_upgrade(updated, list_gen)
                            else:
                                self.owner.protect_selected(updated, list_gen)
                            break
                        except (RescanSlot, ForegroundChanged):
                            if self.owner._has_live_pending() or self.rt.stopped or not protect_budget.advance():
                                raise
                            focus_switched = True
                            list_gen = self.owner.current_generation()
                return {"status": "upgraded", "facts": updated}
            current = updated
        raise RuntimeError("同一闪光连续升级次数超过上限，已保存进度")
