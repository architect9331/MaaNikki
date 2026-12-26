"""Offline unit tests for high-risk destructive collection operations:
- agent/collection/locking.py (BlessingLocker)
- agent/collection/decompose.py (LowRarityDecomposer, DuplicateDecomposer, surplus_targets, SurplusDecomposer)
- agent/collection/upgrade.py (UpgradeUI)

Run with:
    python -B scripts/test_collection_ops.py
    python -m unittest scripts/test_collection_ops.py
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

from collection.decompose import (
    DuplicateDecomposer,
    LowRarityDecomposer,
    SurplusDecomposer,
    surplus_targets,
)
from collection.locking import BlessingLocker
from collection.upgrade import UpgradeUI


BASE_LOCK_LAYOUT = {
    "grid": [938, 72, 316, 560],
    "bottom_fade_margin": 32,
    "capacity": [1120, 633, 145, 30],
    "card_size": [95, 101],
    "columns": 3,
    "first_x": 942,
    "column_pitch": 107,
    "level_bottom_padding": 8,
    "row_pitch": 116,
    "scroll_step": 1800,
    "tooltip_view": [0, 70, 1254, 550],
    "lock_icon": [210, 658, 31, 34],
    "lock_background": [200, 650, 50, 50],
    "lock_button": [225, 676],
    "sort_label": [1055, 663, 158, 37],
    "slot_buttons": [[895, 110], [895, 180], [895, 252]],
}


def _make_locker(*, allow_unlock: bool = False) -> BlessingLocker:
    locker = BlessingLocker.__new__(BlessingLocker)
    locker.allow_unlock = allow_unlock
    locker.read_only = False
    locker.layout = deepcopy(BASE_LOCK_LAYOUT)
    locker._base_layout = deepcopy(BASE_LOCK_LAYOUT)
    locker._tall_mode = False
    locker._sort_verified = False
    locker.grid = locker.layout["grid"]
    locker._ordered_scroll_step = locker.layout["scroll_step"]
    locker.report = {}
    locker.pending = None
    locker.catalog = {
        "sets": [
            {"name": "初雪", "rarity": 5, "colors": ["蓝", "粉", "彩"], "lock_mutable": True},
            {"name": "限定特殊", "rarity": 3, "colors": ["蓝"], "lock_mutable": False, "collection_target": False, "decomposable": False},
        ],
        "upgrade_costs": {
            "3": {"max_level": 5},
            "4": {"max_level": 10},
            "5": {"max_level": 10},
        },
    }
    locker.rt = Mock(stopped=False, _focus_generation=1)

    # Synthetic 50x50 gold button background reference in Lab.
    ref_gold_bgr = np.full((50, 50, 3), (70, 190, 230), dtype=np.uint8)
    locker.lock_background_mask = np.ones((50, 50), dtype=bool)
    locker.lock_background_lab = cv2.cvtColor(ref_gold_bgr, cv2.COLOR_BGR2LAB)

    # Synthetic 34x31 shackle anchor (upper-right) and gap mask (upper-left).
    locker.lock_shackle_anchor = np.zeros((34, 31), dtype=bool)
    locker.lock_shackle_anchor[4:10, 16:26] = True
    locker.lock_gap_mask = np.zeros((34, 31), dtype=bool)
    locker.lock_gap_mask[6:12, 6:12] = True
    locker.lock_gap_roi = [6, 6, 6, 6]
    locker.lock_white_cutoff = 190.0
    return locker


def _paint_card_border(
    frame: np.ndarray,
    box: list[int],
    *,
    gold_sides: bool = False,
    gold_top: bool = False,
    opaque_fill: bool = False,
    warm_translucent_fill: bool = False,
) -> None:
    x, y, w, h = box
    # Base dark card interior
    frame[y : y + h, x : x + w] = (50, 45, 55)
    # Gold HSV H~22, S~170, V~230 -> BGR (75, 185, 230)
    gold_bgr = (75, 185, 230)
    if gold_sides:
        frame[y + 5 : y + h - 8, x - 3 : x + 2] = gold_bgr
        frame[y + 5 : y + h - 8, x + w - 5 : x + w + 1] = gold_bgr
    if gold_top:
        frame[y - 3 : y + 2, x + 5 : x + w - 5] = gold_bgr
    if opaque_fill:
        # Bright warm-gold opaque margin (H~22, S~130, V~235)
        fill_bgr = (115, 200, 235)
        frame[y + 10 : y + h - 28, x + 5 : x + 13] = fill_bgr
        frame[y + 10 : y + h - 28, x + w - 15 : x + w - 7] = fill_bgr
    elif warm_translucent_fill:
        # Warm but below opaque V>=175 threshold (R-B > 2, V~125)
        glow_bgr = (95, 110, 125)
        frame[y + 10 : y + h - 28, x + 5 : x + 13] = glow_bgr
        frame[y + 10 : y + h - 28, x + w - 15 : x + w - 7] = glow_bgr



class BlessingLockerTests(unittest.TestCase):
    def test_white_mask_preserves_white_glyph_and_rejects_colored_background(self):
        img = np.full((24, 24, 3), (60, 140, 210), dtype=np.uint8)  # warm colored background
        img[6:14, 8:16] = (235, 240, 245)  # neutral white stroke
        mask = BlessingLocker.white_mask(img)
        self.assertEqual(mask.shape, (24, 24))
        self.assertTrue((mask[6:14, 8:16] == 255).all())
        self.assertEqual(int(mask[0:4, 0:4].max()), 0)

    def test_button_background_gold_sectors_and_bounds(self):
        locker = _make_locker()
        frame = np.full((720, 1280, 3), (40, 40, 45), dtype=np.uint8)
        bx, by, bw, bh = locker.layout["lock_background"]

        # Unfilled dark background -> unlocked
        res_dark = locker.button_background(frame)
        self.assertEqual(res_dark["state"], "unlocked")

        # Full gold background matching Lab chroma -> locked
        frame[by : by + bh, bx : bx + bw] = (70, 190, 230)
        res_gold = locker.button_background(frame)
        self.assertEqual(res_gold["state"], "locked")
        self.assertGreaterEqual(res_gold["gold_fraction"], 0.99)

        # Stronger yellow (higher b* in Lab) still passes
        frame[by : by + bh, bx : bx + bw] = (30, 195, 235)
        self.assertEqual(locker.button_background(frame)["state"], "locked")

        # Missing one full quadrant -> min(sectors) < 0.75 -> unlocked
        frame[by : by + bh, bx : bx + bw] = (70, 190, 230)
        frame[by : by + bh // 2, bx : bx + bw // 2] = (180, 90, 60)
        self.assertEqual(locker.button_background(frame)["state"], "unlocked")

        # Out-of-bounds crop -> state None
        tiny = np.zeros((10, 10, 3), dtype=np.uint8)
        self.assertEqual(locker.button_background(tiny), {"state": None})

    def test_icon_state_asymmetric_gap_and_gold_background_rule(self):
        locker = _make_locker()
        ix, iy, iw, ih = locker.layout["lock_icon"]
        bx, by, bw, bh = locker.layout["lock_background"]

        # Incomplete crop -> None
        self.assertIsNone(locker.icon_state(np.zeros((20, 20, 3), dtype=np.uint8)))
        self.assertEqual(locker.report["lock_recognition"]["reason"], "incomplete_lock_crop")

        # Dark frame (shackle not visible) -> None
        frame = np.full((720, 1280, 3), (40, 40, 40), dtype=np.uint8)
        self.assertIsNone(locker.icon_state(frame))
        self.assertEqual(locker.report["lock_recognition"]["reason"], "shackle_not_visible")

        # Shackle visible, gap non-white -> immediately unlocked WITHOUT checking gold background
        frame_open = frame.copy()
        frame_open[iy + 4 : iy + 10, ix + 16 : ix + 26] = (240, 240, 240)
        with patch.object(locker, "button_background", side_effect=AssertionError("must not be called")):
            self.assertEqual(locker.icon_state(frame_open), "unlocked")
        self.assertFalse(locker.report["lock_recognition"]["gap_white"])
        self.assertEqual(locker.report["lock_recognition"]["background"], {"checked": False})

        # Shackle shifted by (+1, -1), gap white, BUT background non-gold (e.g. white clothing) -> unlocked
        frame_white_bg = np.full((720, 1280, 3), (120, 120, 120), dtype=np.uint8)
        frame_white_bg[iy + 3 : iy + 9, ix + 17 : ix + 27] = (245, 245, 245)
        frame_white_bg[iy + 5 : iy + 11, ix + 7 : ix + 13] = (245, 245, 245)
        self.assertEqual(locker.icon_state(frame_white_bg), "unlocked")
        self.assertTrue(locker.report["lock_recognition"]["gap_white"])
        self.assertEqual(locker.report["lock_recognition"]["alignment_shift"], [1, -1])

        # Shackle visible, gap white, AND gold background -> locked
        frame_locked = np.full((720, 1280, 3), (40, 40, 40), dtype=np.uint8)
        frame_locked[by : by + bh, bx : bx + bw] = (70, 190, 230)
        frame_locked[iy + 4 : iy + 10, ix + 16 : ix + 26] = (245, 245, 245)
        frame_locked[iy + 6 : iy + 12, ix + 6 : ix + 12] = (245, 245, 245)
        self.assertEqual(locker.icon_state(frame_locked), "locked")
        self.assertTrue(locker.report["lock_recognition"]["gap_white"])

    def test_selection_border_selected_and_unhovered_selected(self):
        locker = _make_locker()
        box = [942, 72, 95, 101]
        sib_box = [942 + 107, 72, 95, 101]
        base = np.full((720, 1280, 3), (40, 40, 45), dtype=np.uint8)

        # Unselected plain card
        f_plain = base.copy()
        _paint_card_border(f_plain, box)
        self.assertFalse(locker._selection_border(f_plain, box))
        self.assertFalse(locker.selected(f_plain, box))
        self.assertFalse(locker.unhovered_selected(f_plain, box))

        # Hovered unselected card: side gold borders only, dark interior
        f_hover = base.copy()
        _paint_card_border(f_hover, box, gold_sides=True)
        self.assertTrue(locker._selection_border(f_hover, box))
        self.assertFalse(locker.selected(f_hover, box))
        self.assertFalse(locker.unhovered_selected(f_hover, box))

        # Opaque selected card: side gold borders + opaque warm-gold margins
        f_sel = base.copy()
        _paint_card_border(f_sel, box, gold_sides=True, opaque_fill=True)
        self.assertTrue(locker._selection_border(f_sel, box))
        self.assertTrue(locker.selected(f_sel, box))
        self.assertTrue(locker.unhovered_selected(f_sel, box))

        # Unhovered translucent selected card: top + side gold borders + warm glow, no sibling selected
        f_glow = base.copy()
        _paint_card_border(f_glow, box, gold_sides=True, gold_top=True, warm_translucent_fill=True)
        self.assertFalse(locker.selected(f_glow, box))
        self.assertTrue(locker.unhovered_selected(f_glow, box))

        # Same glow card rejected if a sibling holds opaque selection
        f_glow_sib = f_glow.copy()
        _paint_card_border(f_glow_sib, sib_box, gold_sides=True, opaque_fill=True)
        self.assertFalse(locker.unhovered_selected(f_glow_sib, box))

    def test_sort_direction_desc_asc_none_and_tall_offset(self):
        locker = _make_locker()
        # Construct an asymmetric downward arrow template (16x16)
        tpl = np.full((16, 16), 30, dtype=np.uint8)
        tpl[2:10, 7:9] = 240
        tpl[10, 4:12] = 240
        tpl[11, 5:11] = 240
        tpl[12, 6:10] = 240
        tpl[13, 7:9] = 240

        def make_frame(height: int, patch: np.ndarray | None) -> np.ndarray:
            frame = np.full((height, 1280, 3), 30, dtype=np.uint8)
            if patch is not None:
                dy = height - 720
                y0, x0 = 675 + dy, 1228
                frame[y0 : y0 + 16, x0 : x0 + 16] = cv2.cvtColor(patch, cv2.COLOR_GRAY2BGR)
            return frame

        self.assertEqual(locker.sort_direction(make_frame(720, tpl), tpl), "desc")
        self.assertEqual(
            locker.sort_direction(make_frame(720, cv2.rotate(tpl, cv2.ROTATE_180)), tpl),
            "asc",
        )
        self.assertIsNone(locker.sort_direction(make_frame(720, None), tpl))
        # Tall frame (5120p) offsets crop y by 5120 - 720.
        self.assertEqual(locker.sort_direction(make_frame(5120, tpl), tpl), "desc")

    def test_set_tall_layout_scales_and_restores_cleanly(self):
        locker = _make_locker()
        dy = 5120 - 720
        locker.set_tall_layout(True)
        self.assertTrue(locker._tall_mode)
        self.assertEqual(locker.layout["grid"][3], BASE_LOCK_LAYOUT["grid"][3] + dy)
        self.assertEqual(locker.layout["capacity"][1], BASE_LOCK_LAYOUT["capacity"][1] + dy)
        self.assertEqual(locker.layout["lock_icon"][1], BASE_LOCK_LAYOUT["lock_icon"][1] + dy)
        self.assertEqual(locker.layout["lock_background"][1], BASE_LOCK_LAYOUT["lock_background"][1] + dy)
        self.assertEqual(locker.layout["lock_button"][1], BASE_LOCK_LAYOUT["lock_button"][1] + dy)
        self.assertEqual(locker.layout["sort_label"][1], BASE_LOCK_LAYOUT["sort_label"][1] + dy)
        self.assertEqual(locker.layout["scroll_step"], 14400)
        self.assertTrue(locker.layout["adaptive_scroll_delta"])
        self.assertGreater(locker.layout["bottom_fade_margin"], BASE_LOCK_LAYOUT["bottom_fade_margin"])

        locker.set_tall_layout(False)
        self.assertFalse(locker._tall_mode)
        self.assertEqual(locker.layout, BASE_LOCK_LAYOUT)

    def test_capacity_values_parses_overflow_and_filters_noise(self):
        locker = _make_locker()
        locker.ocr = Mock(
            return_value=[
                SimpleNamespace(text="1006/1000", score=0.98),
                SimpleNamespace(text="42／1000", score=0.95),
                SimpleNamespace(text="12/1000", score=0.80),  # below 0.90 threshold
                SimpleNamespace(text="5/0", score=0.99),  # limit == 0 invalid
                SimpleNamespace(text="20000/1000", score=0.99),  # used > 10000 invalid
            ]
        )
        self.assertEqual(locker.capacity_values(np.zeros((10, 10, 3), dtype=np.uint8)), [(1006, 1000), (42, 1000)])

    def test_check_coverage_accepts_full_grid_and_raises_on_gaps(self):
        locker = _make_locker()
        fx = locker.layout["first_x"]
        cp = locker.layout["column_pitch"]
        rp = locker.layout["row_pitch"]
        gy = locker.grid[1]

        # Complete 2 full rows + partial 3rd row (left-aligned cols 0, 1) -> OK
        seen_ok = [
            (fx + c * cp, gy + r * rp)
            for r in range(2)
            for c in range(3)
        ] + [(fx + 0 * cp, gy + 2 * rp), (fx + 1 * cp, gy + 2 * rp)]
        locker.check_coverage(seen_ok)

        # Empty seen or shifted first row -> raises
        with self.assertRaisesRegex(RuntimeError, "未完整识别列表首行"):
            locker.check_coverage([])
        with self.assertRaisesRegex(RuntimeError, "未完整识别列表首行"):
            locker.check_coverage([(fx, gy + 25)])

        # Missing column in non-final row -> raises
        seen_missing_col = [
            (fx + 0 * cp, gy),
            (fx + 2 * cp, gy),
            (fx + 0 * cp, gy + rp),
        ]
        with self.assertRaisesRegex(RuntimeError, "库存格子存在识别空缺"):
            locker.check_coverage(seen_missing_col)

        # Missing whole row (gap of 2 * row_pitch) -> raises
        seen_missing_row = [
            (fx + c * cp, gy) for c in range(3)
        ] + [
            (fx + c * cp, gy + 2 * rp) for c in range(3)
        ]
        with self.assertRaisesRegex(RuntimeError, "库存格子存在识别空缺"):
            locker.check_coverage(seen_missing_row)

    def test_allow_unlock_false_safety_gate_and_non_bool_validation(self):
        locker = _make_locker(allow_unlock=False)
        facts = {"name": "初雪", "slot": "头部", "color": "蓝", "rarity": 5, "level": 10}
        with self.assertRaisesRegex(RuntimeError, "解锁选项关闭"):
            locker.change_lock([942, 72, 95, 101], facts, {}, 0, target="unlocked")
        locker.rt.action.assert_not_called()

        # Immutable special blessing cannot be changed either.
        special = {"name": "限定特殊", "slot": "头部", "color": "蓝", "rarity": 3, "level": 5}
        with self.assertRaisesRegex(RuntimeError, "不可修改锁定状态"):
            locker.change_lock([942, 72, 95, 101], special, {}, 0, target="locked")

        # Invalid target value -> ValueError
        with self.assertRaises(ValueError):
            locker.change_lock([942, 72, 95, 101], facts, {}, 0, target="invalid")

        # Non-bool allow_unlock in __init__ raises ValueError
        with patch("collection.locking.InventoryScanner.__init__", return_value=None):
            with self.assertRaisesRegex(ValueError, "必须为布尔值"):
                BlessingLocker(Mock(), locker.catalog, Path("."), allow_unlock=1)



BASE_DECOMPOSE_LAYOUT = {
    "count": [830, 455, 280, 35],
    "capacity": [650, 645, 150, 40],
    "particles": [1166, 18, 99, 38],
    "gain": [982, 307, 125, 36],
    "filter": [836, 490, 215, 38],
    "filter_choices": [830, 300, 230, 190],
    "auto_fill": [1060, 490, 148, 38],
    "clear": [1245, 507],
    "submit": [1070, 635, 175, 48],
    "dialog": [330, 180, 620, 360],
}


def _make_decomposer(cls=LowRarityDecomposer, *, dry_run: bool = False):
    dec = cls.__new__(cls)
    rt = Mock(stopped=False, _focus_generation=1, _pause_generation=0)
    rt.pause.return_value = True
    rt.action.return_value = True
    rt.hit.return_value = False
    rt.log = Mock()
    rt.check_focus = Mock()
    rt.ui = Mock()
    rt.ui.enter_page.return_value = True
    owner = SimpleNamespace(
        rt=rt,
        report={},
        organization={"slots": {}, "capacity": [500, 1000], "particles": 1000},
        pending=None,
        view=SimpleNamespace(slot="头部"),
        verified={"a"},
        definitions={"初雪": {"colors": ["蓝", "粉"]}, "雪羽": {"colors": ["白"]}},
        owned_colors=lambda: {("初雪", "头部"): {"蓝", "粉"}, ("雪羽", "头部"): set()},
        part_complete=lambda name, slot, owned=None: name == "初雪" and slot == "头部",
        current_generation=Mock(return_value=1),
        check_generation=Mock(),
        ensure_known_materials=Mock(),
        queued_rolls=Mock(return_value=[]),
        begin_change=Mock(),
        submit_change=Mock(),
        confirm_change=Mock(),
        reconcile_change=Mock(),
        checkpoint=Mock(),
        _has_live_pending=Mock(return_value=False),
    )
    dec.o = owner
    dec.rt = rt
    dec.layout = deepcopy(BASE_DECOMPOSE_LAYOUT)
    dec.generation = 1
    dec._last_read_focus_gen = 1
    if cls is SurplusDecomposer:
        dec.dry_run = dry_run
        dec.page = Mock()
    return dec


class DecomposeTests(unittest.TestCase):
    def test_number_ocr_cleaning(self):
        self.assertEqual(LowRarityDecomposer.number("0"), 0)
        self.assertEqual(LowRarityDecomposer.number("1,234"), 1234)
        self.assertEqual(LowRarityDecomposer.number("9，876"), 9876)
        self.assertEqual(LowRarityDecomposer.number("O350"), 350)
        self.assertIsNone(LowRarityDecomposer.number(""))
        self.assertIsNone(LowRarityDecomposer.number("AB123"))
        self.assertIsNone(LowRarityDecomposer.number("12a"))

    def test_values_valid_and_boundary_rejections(self):
        dec = _make_decomposer()
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)

        def set_ocr(mapping):
            by_roi = {tuple(dec.layout[k]): v for k, v in mapping.items()}
            dec.rt.text.side_effect = lambda roi, image=None: by_roi.get(tuple(roi), "")

        set_ocr(
            {
                "count": "消耗材料（12/100）",
                "capacity": "容量:500/1000",
                "particles": "3,500",
                "filter": "4星及以下素材",
                "gain": "240",
            }
        )
        self.assertEqual(
            dec.values(frame),
            {
                "count": 12,
                "capacity": 500,
                "particles": 3500,
                "filter": "4星及以下素材",
                "gain": 240,
            },
        )

        # Boundary checks: limit != 100, amount > used, total == 0, used > 10000
        bad_cases = [
            {"count": "消耗材料(10/50)", "capacity": "容量:500/1000", "particles": "100"},
            {"count": "消耗材料(20/100)", "capacity": "容量:10/1000", "particles": "100"},
            {"count": "消耗材料(0/100)", "capacity": "容量:0/0", "particles": "100"},
            {"count": "消耗材料(0/100)", "capacity": "容量:10001/1000", "particles": "100"},
            {"count": "消耗材料(0/100)", "capacity": "容量:10/1000", "particles": "bad"},
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                set_ocr({**case, "filter": "4星及以下素材", "gain": "10"})
                self.assertIsNone(dec.values(frame))

    def test_surplus_targets_filtering_rules(self):
        dec = _make_decomposer()
        owner = dec.o
        owner.organization["unfinished"] = "row-unfinished"
        owner.organization["slots"] = {
            "头部": [
                # Valid surplus copy 1 (count=2)
                {"id": "ok1", "name": "初雪", "rarity": 5, "maximum": False, "locked": False, "mutable": True, "collectible": True, "color": "蓝", "level": 0, "count": 2},
                # Valid surplus copy 2 same key (count=1 -> merges to 3)
                {"id": "ok2", "name": "初雪", "rarity": 5, "maximum": False, "locked": False, "mutable": True, "collectible": True, "color": "蓝", "level": 0, "count": 1},
                # Excluded: 4-star
                {"id": "r4", "name": "初雪", "rarity": 4, "maximum": False, "locked": False, "mutable": True, "collectible": True, "color": "蓝", "level": 0, "count": 1},
                # Excluded: already maximum
                {"id": "max", "name": "初雪", "rarity": 5, "maximum": True, "locked": False, "mutable": True, "collectible": True, "color": "蓝", "level": 10, "count": 1},
                # Excluded: locked
                {"id": "lck", "name": "初雪", "rarity": 5, "maximum": False, "locked": True, "mutable": True, "collectible": True, "color": "蓝", "level": 0, "count": 1},
                # Excluded: immutable
                {"id": "imm", "name": "初雪", "rarity": 5, "maximum": False, "locked": False, "mutable": False, "collectible": True, "color": "蓝", "level": 0, "count": 1},
                # Excluded: unfinished upgrade target
                {"id": "row-unfinished", "name": "初雪", "rarity": 5, "maximum": False, "locked": False, "mutable": True, "collectible": True, "color": "粉", "level": 3, "count": 1},
                # Excluded: not collectible
                {"id": "nc", "name": "初雪", "rarity": 5, "maximum": False, "locked": False, "mutable": True, "collectible": False, "color": "粉", "level": 0, "count": 1},
                # Excluded: part not complete (missing colors)
                {"id": "inc", "name": "雪羽", "rarity": 5, "maximum": False, "locked": False, "mutable": True, "collectible": True, "color": "白", "level": 0, "count": 1},
            ]
        }
        self.assertEqual(surplus_targets(owner), {("初雪", "头部", "蓝", 0): 3})

    def test_await_result_blocks_five_star_or_locked_prompt(self):
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        before = {"count": 5, "capacity": 100, "particles": 500, "gain": 50}

        for prompt, five_star in (
            ("分解包含五星素材，是否确定？取消", False),
            ("分解包含5星素材，确认或取消", False),
            ("分解包含已锁定物品，是否确定？取消", False),
            ("分解包含已锁定物品，是否确定？取消", True),
        ):
            with self.subTest(prompt=prompt, five_star=five_star):
                dec = _make_decomposer()
                dec.rt.capture.return_value = frame
                dec.rt.text.return_value = prompt
                with self.assertRaisesRegex(RuntimeError, "五星或锁定"):
                    dec.await_result(before, five_star=five_star)
                dec.rt.action.assert_not_called()

    def test_duplicate_decomposer_skips_safely_when_pending_or_unfinished(self):
        for reason_key, setup in (
            ("pending", lambda o: setattr(o, "pending", {"id": "op1"})),
            ("recovery", lambda o: o.organization.update(recovery={"slots": ["头部"]})),
            ("unfinished", lambda o: o.organization.update(unfinished="u1")),
            ("queued_rolls", lambda o: setattr(o, "queued_rolls", Mock(return_value=[{"id": "q1"}]))),
        ):
            with self.subTest(reason=reason_key):
                dec = _make_decomposer(DuplicateDecomposer)
                setup(dec.o)
                self.assertFalse(dec.run())
                dec.o.ensure_known_materials.assert_not_called()
                dec.rt.action.assert_not_called()

    def test_surplus_decomposer_dry_run_selects_without_submitting_and_forget_shifts_ordinals(self):
        dec = _make_decomposer(SurplusDecomposer, dry_run=True)
        dec.o.organization["slots"] = {
            "头部": [
                {"id": "s1", "name": "初雪", "rarity": 5, "maximum": False, "locked": False, "mutable": True, "collectible": True, "color": "蓝", "level": 0, "count": 1, "ordinal": 0},
                {"id": "s2", "name": "初雪", "rarity": 5, "maximum": False, "locked": False, "mutable": True, "collectible": True, "color": "粉", "level": 0, "count": 2, "ordinal": 1},
                {"id": "s3", "name": "初雪", "rarity": 5, "maximum": True, "locked": True, "mutable": True, "collectible": True, "color": "蓝", "level": 10, "count": 1, "ordinal": 2},
            ]
        }
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        initial_state = {"count": 0, "capacity": 500, "particles": 1000, "filter": "5星及以下素材", "gain": 0}
        selected_state = {"count": 1, "capacity": 500, "particles": 1000, "filter": "5星及以下素材", "gain": 80}

        with patch.object(dec, "_ensure_open_and_filter", return_value=initial_state), \
                patch.object(dec, "_select_batch", return_value=(1, [["初雪", "头部", "蓝", 0]])), \
                patch.object(dec, "read", return_value=(selected_state, frame)), \
                patch.object(dec, "click") as mock_click:
            result = dec.run()

        self.assertFalse(result)
        self.assertTrue(dec.o.report["surplus_decomposition"]["complete"])
        self.assertEqual(dec.o.report["surplus_decomposition"]["copies"], 1)
        self.assertEqual(dec.o.report["surplus_decomposition"]["picks"], [["初雪", "头部", "蓝", 0]])
        dec.o.begin_change.assert_not_called()
        dec.o.submit_change.assert_not_called()
        mock_click.assert_not_called()

        # Verify _forget decrements stack count and shifts later ordinals upon removal.
        dec._forget([["初雪", "头部", "粉", 0]])
        rows = dec.o.organization["slots"]["头部"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]["count"], 1)
        self.assertEqual(rows[2]["ordinal"], 2)

        dec._forget([["初雪", "头部", "蓝", 0]])
        rows = dec.o.organization["slots"]["头部"]
        self.assertEqual([r["id"] for r in rows], ["s2", "s3"])
        self.assertEqual([r["ordinal"] for r in rows], [0, 1])
        self.assertIsNone(dec.o.view.slot)
        self.assertEqual(dec.o.verified, set())



BASE_UPGRADE_LAYOUT = {
    "entrance": [22, 654, 172, 44],
    "name": [825, 62, 270, 40],
    "level": [948, 115, 180, 41],
    "xp": [1160, 119, 105, 40],
    "bling": [1135, 18, 122, 38],
    "color": [948, 180, 215, 35],
    "maxed": [978, 458, 150, 40],
    "material_count": [832, 456, 220, 30],
    "material_filter": [836, 490, 215, 38],
    "filter_choices": [834, 373, 220, 116],
    "auto_fill": [1060, 490, 148, 38],
    "clear": [1245, 507],
    "cost": [830, 640, 190, 38],
    "submit": [1070, 635, 175, 48],
}


def _make_upgrade_ui(*, reserve_bling: int = 0) -> UpgradeUI:
    rt = Mock(stopped=False, _focus_generation=1, _pause_generation=0)
    rt.pause.return_value = True
    rt.action.return_value = True
    rt.check_focus = Mock()
    rt.ui = Mock()
    rt.ui.enter_page.return_value = True
    owner = SimpleNamespace(
        rt=rt,
        upgrade_layout=deepcopy(BASE_UPGRADE_LAYOUT),
        catalog={"upgrade_costs": {"3": {"max_level": 5}, "4": {"max_level": 10}, "5": {"max_level": 10}}},
        definitions={
            "初雪": {"colors": ["蓝", "粉", "彩"]},
            "星光": {"colors": ["蓝"]},
            "月光": {"colors": ["白"]},
            "晴空": {"colors": ["蓝"]},
        },
        reserve_bling=reserve_bling,
        ensure_known_materials=Mock(),
        check_generation=Mock(),
        current_generation=Mock(return_value=1),
        observe_bling=Mock(),
        begin_change=Mock(),
        submit_change=Mock(),
        reconcile_change=Mock(),
        _has_live_pending=Mock(return_value=False),
    )
    return UpgradeUI(owner)


class UpgradeUITests(unittest.TestCase):
    def test_integer_and_experience_parsing(self):
        self.assertEqual(UpgradeUI.integer("12,345"), 12345)
        self.assertEqual(UpgradeUI.integer(" 0 "), 0)
        self.assertEqual(UpgradeUI.integer("1 234"), 1234)
        self.assertEqual(UpgradeUI.integer("等级10"), 10)
        self.assertIsNone(UpgradeUI.integer("1/2"))
        self.assertIsNone(UpgradeUI.integer("3»7"))
        self.assertIsNone(UpgradeUI.integer("无数字"))

        self.assertEqual(UpgradeUI.experience("0/100"), 0)
        self.assertEqual(UpgradeUI.experience("经验45／100"), 45)
        self.assertEqual(UpgradeUI.experience("100/100"), 100)
        self.assertIsNone(UpgradeUI.experience("101/100"))
        self.assertIsNone(UpgradeUI.experience("0/0"))
        self.assertIsNone(UpgradeUI.experience("50/0"))
        self.assertIsNone(UpgradeUI.experience("bad"))

    def test_parse_preview_levels_normal_and_green_pixel_split(self):
        ui = _make_upgrade_ui()
        frame = np.full((720, 1280, 3), (40, 40, 40), dtype=np.uint8)

        # Normal OCR with separator preserved
        self.assertEqual(ui._parse_preview_levels("等级 3 » 7", frame, 3, 10), [3, 7])
        self.assertEqual(ui._parse_preview_levels("等级 5", frame, 5, 10), [5])

        # Missing '»' -> OCR returns merged "310" -> green pixel split separates left/right halves
        x, y, w, h = ui.layout["level"]
        # Paint green pixels on the right half (g - r > 15, g > 110, g - b > 10)
        frame[y + 8 : y + 28, x + 90 : x + 150] = (60, 210, 80)

        def fake_ocr(roi, image=None):
            return "3" if roi[0] == x else "10"

        ui.rt.text.side_effect = fake_ocr
        self.assertEqual(ui._parse_preview_levels("310", frame, 3, 10), [3, 10])

        # Invalid preview without green split raises RuntimeError
        dark = np.zeros((720, 1280, 3), dtype=np.uint8)
        with self.assertRaisesRegex(RuntimeError, "升级预览等级无效"):
            ui._parse_preview_levels("310", dark, 3, 10)

    def test_matches_zhencai_name_one_char_tolerance_and_ambiguity_rejection(self):
        ui = _make_upgrade_ui()
        # Exact match
        self.assertTrue(ui._matches_zhencai_name("初雪", "初雪"))
        # Unique 1-char OCR typo ('初雪' -> '刀雪')
        self.assertTrue(ui._matches_zhencai_name("刀雪", "初雪"))
        # Read name is another catalog set -> rejected
        self.assertFalse(ui._matches_zhencai_name("月光", "星光"))
        # Ambiguous: '日光' is distance 1 from BOTH '星光' and '月光' -> rejected
        self.assertFalse(ui._matches_zhencai_name("日光", "星光"))
        # Length mismatch or >= 2 char differences -> rejected
        self.assertFalse(ui._matches_zhencai_name("初雪星", "初雪"))
        self.assertFalse(ui._matches_zhencai_name("风暴", "初雪"))

    def test_run_materials_shortage_and_bling_shortage_with_reserve_bling(self):
        frame = np.full((720, 1280, 3), 220, dtype=np.uint8)
        facts = {"name": "初雪", "slot": "头部", "rarity": 5, "level": 0, "color": None}

        # 1. Materials shortage (material_count == 0)
        ui_mat = _make_upgrade_ui(reserve_bling=0)
        read_seq = [
            ({"name": "初雪", "level": "0", "xp": "0/100", "maxed": ""}, frame),
            (
                {
                    "name": "初雪",
                    "level": "0",
                    "bling": "99999",
                    "cost": "0",
                    "material_count": "0",
                    "material_filter": "5星及以下素材",
                },
                frame,
            ),
        ]
        with patch.object(ui_mat, "read", side_effect=read_seq), \
                patch.object(ui_mat, "_ensure_five_star_filter", return_value=frame), \
                patch.object(ui_mat, "return_list") as mock_return:
            result = ui_mat.run([942, 72, 95, 101], facts, {}, 1)
        self.assertEqual(result["status"], "materials_shortage")
        mock_return.assert_called_once()
        ui_mat.owner.submit_change.assert_not_called()

        # 2. Bling shortage due to reserve_bling (5000 < 2000 + 4000)
        ui_bling = _make_upgrade_ui(reserve_bling=4000)
        read_seq_bling = [
            ({"name": "初雪", "level": "0", "xp": "0/100", "maxed": ""}, frame),
            (
                {
                    "name": "初雪",
                    "level": "0 » 5",
                    "bling": "5000",
                    "cost": "2000",
                    "material_count": "10",
                    "material_filter": "5星及以下素材",
                },
                frame,
            ),
        ]
        with patch.object(ui_bling, "read", side_effect=read_seq_bling), \
                patch.object(ui_bling, "_ensure_five_star_filter", return_value=frame), \
                patch.object(ui_bling, "clear") as mock_clear, \
                patch.object(ui_bling, "return_list") as mock_return:
            result = ui_bling.run([942, 72, 95, 101], facts, {}, 1, once=False)
        self.assertEqual(result["status"], "bling_shortage")
        self.assertEqual(result["bling"], 5000)
        self.assertEqual(result["cost"], 2000)
        self.assertEqual(result["reserve_bling"], 4000)
        mock_clear.assert_called_once_with(1)
        mock_return.assert_called_once()
        ui_bling.owner.observe_bling.assert_called_once_with(5000)
        ui_bling.owner.submit_change.assert_not_called()


if __name__ == "__main__":
    unittest.main()
