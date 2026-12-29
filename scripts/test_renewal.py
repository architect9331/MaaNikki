"""Offline renewal recognition tests. Run with python -B scripts/test_renewal.py."""
from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from wardrobe import renewal_card_reader as reader
from wardrobe import renewal_category_scanner as scanner


class LevelTests(unittest.TestCase):
    def read(self, fragments, *, star=False):
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        x, y = reader.FIRST_X, 100
        if star:
            frame[y:y + 8, x + 120:x + 128] = 255
        items = [
            SimpleNamespace(text=t, box=[x + dx, y + dy - 8, 12, 16])
            for t, dx, dy in [*fragments, ("测试服装", 60, 210)]
        ]
        result = SimpleNamespace(hit=True, filtered_results=items)
        rt = SimpleNamespace(recognize=lambda *args, **kwargs: result)
        _, level, renewed, _ = reader.batch_read_rows_ocr(rt, frame, [(y, [0])])[y, 0]
        return level, renewed

    def test_digits_above_level_do_not_extend_it(self):
        for label, noise, expected in [
            ("等级0", "2", 0), ("等级0", "1", 0), ("等级1", "0", 1), ("MAX", "4", 10),
        ]:
            with self.subTest(label=label, noise=noise):
                self.assertEqual(self.read([(label, 52, 140), (noise, 80, 123)]), (expected, False))

    def test_split_labels_stay_on_one_line(self):
        self.assertEqual(self.read([("等级", 50, 140), ("10", 80, 139)]), (10, False))
        self.assertEqual(self.read([
            ("0", 88, 142), ("等级", 50, 139), ("1", 78, 140), ("5", 60, 123),
        ]), (10, False))
        self.assertEqual(self.read([("5", 60, 140)]), (5, False))

    def test_numeric_label_overrides_hover_highlight(self):
        for label, expected in [("等级0", 0), ("等级 5", 5), ("Lv.1", 1)]:
            with self.subTest(label=label):
                self.assertEqual(self.read([(label, 52, 140)], star=True), (expected, False))
        self.assertEqual(self.read([("等级", 52, 140), ("0", 80, 139)], star=True), (0, False))

    def test_max_or_unreliable_text_does_not_veto_a_star(self):
        for label in ("MAX", "МАХ", "0", "等级99", ""):
            with self.subTest(label=label):
                self.assertEqual(self.read([(label, 52, 140)], star=True), (11, True))
        self.assertEqual(self.read([("MAX", 52, 140)]), (10, False))

    def read_with_retry(self, band, enlarged, original=()):
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        x, y = reader.FIRST_X, 345

        def result(items):
            return SimpleNamespace(hit=bool(items), filtered_results=[
                SimpleNamespace(text=text, box=box) for text, box in items
            ])

        band_items = [("测试服装", [x + 52, y + 200, 55, 16]), *band]
        rt = SimpleNamespace(
            recognize=Mock(side_effect=[result(band_items), result(enlarged), result(original)]),
            text=lambda *_args, **_kwargs: " ".join(t for t, _ in original),
        )
        _, level, renewed, _ = reader.batch_read_rows_ocr(rt, frame, [(y, [0])])[y, 0]
        self.assertFalse(renewed)
        return level

    def test_enlarged_level_retry_ignores_artwork_digits(self):
        # 2x crop with 10px padding: these centers map to card y=140 and y=123.
        boxes = [("等级0", [76, 36, 84, 36]), ("2", [118, 10, 14, 20])]
        self.assertEqual(self.read_with_retry([], boxes), 0)
        split = [("5", [118, 10, 14, 20]), ("10", [130, 38, 34, 32]), ("等级", [76, 36, 52, 36])]
        self.assertEqual(self.read_with_retry([], split), 10)

    def test_original_level_retry_uses_full_frame_coordinates(self):
        boxes = [("等级0", [224, 476, 42, 18]), ("1", [252, 463, 8, 10])]
        self.assertEqual(self.read_with_retry([], [], boxes), 0)
        self.assertEqual(self.read_with_retry([], [], [("5", [240, 476, 10, 18])]), 5)

    def test_stray_digit_above_level_is_not_a_level_by_itself(self):
        noise = [("2", [252, 463, 8, 10])]
        enlarged_noise = [("2", [118, 10, 14, 20])]
        self.assertEqual(self.read_with_retry(noise, [("MAX", [83, 38, 77, 31])]), 10)
        self.assertIsNone(self.read_with_retry([], enlarged_noise, noise))
        self.assertEqual(self.read_with_retry([], enlarged_noise, [("等级0", [224, 476, 42, 18])]), 0)
        self.assertEqual(self.read_with_retry([], [("0", [118, 36, 14, 36])]), 0)


class BlankTailTests(unittest.TestCase):
    def setUp(self):
        self.frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.state = scanner.CategoryScanState("210", set(), {})
        self.rt = SimpleNamespace(stopped=False, pause=lambda _: True, capture=lambda: self.frame)
        self.scanner = scanner.RenewalCategoryScanner(
            rt=self.rt, model=None, summary={}, scanned_levels={}, scanned_renewed={},
            confirmed_aliases={}, incremental_stop_streak=10, sort_box_roi=[],
            ensure_sort_fn=lambda: None, on_frame=lambda _: None,
        )

    def record(self, name="", level=0, style=None, renewed=False):
        self.scanner._record_unmatched_slot(
            self.state, (0, 0), 100, 0, name, level, renewed, [name], style, self.frame,
        )

    def retry(self, row=100, result=("", None, False, None)):
        with patch.object(scanner, "detect_rejuv_rows", return_value=[row]), patch.object(
            scanner, "batch_read_rows_ocr", return_value={(100, 0): result},
        ):
            self.scanner._retry_final_viewport_unmatched(
                self.state, [(100, [0])], 0, 100, incremental=False,
            )

    def test_empty_retry_clears_level_zero_and_thumbnail(self):
        self.record()
        self.assertIn((0, 0), self.state.unmatched_crops)
        self.retry(row=103)
        self.assertFalse(self.state.unmatched_slots)
        self.assertFalse(self.state.unmatched_crops)
        self.assertFalse(self.state.blank_candidates)

    def test_scan_rechecks_completion_after_removing_the_only_slot(self):
        # A faint edge and background decoration trigger the initial grid
        # detector without providing a real card border, style strip or name.
        x = reader.FIRST_X
        self.frame[106:284, x] = 2
        self.frame[185:215, x + 60:x + 90] = 110
        self.scanner.model = SimpleNamespace(
            non_skip_majors=[], category_name=lambda _: "测试", lookup_groups=lambda *_: [],
        )
        for incremental in (False, True):
            for expects_items in (False, True):
                with self.subTest(incremental=incremental, expects_items=expects_items):
                    self.scanner.summary = dict(scanned_cards=0, unmatched_count=0, parts={}, pending_review=[])
                    readings = [{(100, 0): ("", 0, False, None)}, {(100, 0): ("", None, False, None)}]
                    with patch.object(scanner, "batch_read_rows_ocr", side_effect=readings) as ocr, patch.object(
                        scanner, "retry_unmatched_card_ocr", return_value=([], None),
                    ):
                        complete = self.scanner.scan(
                            "210", False, set(), expects_items=expects_items, incremental=incremental,
                            initial_frame=self.frame, assume_at_top=True,
                        )
                    self.assertEqual(ocr.call_count, 2)
                    part = self.scanner.summary["parts"]["210"]
                    self.assertEqual(part["cards"], 0)
                    self.assertEqual(complete, not expects_items)
                    self.assertEqual(part["complete"], complete)

    def test_bubble_read_as_name_does_not_inflate_count(self):
        self.record(name="0", level=None)
        self.retry(result=("0", None, False, None))
        self.assertFalse(self.state.unmatched_slots)

    def test_short_bubble_variants_do_not_count_as_names(self):
        for name in ("O", "o", "00", ":00", "0o", "O0", "OO"):
            with self.subTest(name=name):
                self.state = scanner.CategoryScanState("210", set(), {})
                self.record(name=name, level=None)
                self.retry(result=(":00", None, False, None))
                self.assertFalse(self.state.unmatched_slots)

    def test_rightmost_double_bubble_does_not_block_an_earlier_zero(self):
        self.record(name="0", level=0)
        self.scanner._record_unmatched_slot(
            self.state, (0, 2), 100, 2, "00", None, False, ["00"], None, self.frame,
        )
        readings = {(100, 0): ("", None, False, None), (100, 2): (":00", None, False, None)}
        with patch.object(scanner, "detect_rejuv_rows", return_value=[100]), patch.object(
            scanner, "batch_read_rows_ocr", return_value=readings,
        ):
            self.scanner._retry_final_viewport_unmatched(
                self.state, [(100, [0, 1, 2])], 0, 100, incremental=False,
            )
        self.assertFalse(self.state.unmatched_slots)
        self.assertFalse(self.state.unmatched_crops)
        self.assertFalse(self.state.blank_candidates)

    def test_name_with_other_characters_or_more_than_two_symbols_is_protected(self):
        for name in ("0花", "O2", "01", "000", "Ooo"):
            with self.subTest(name=name):
                self.state = scanner.CategoryScanState("210", set(), {})
                self.record(name=name)
                self.retry(result=("O", None, False, None))
                self.assertIn((0, 0), self.state.unmatched_slots)

    def test_shifted_or_missing_retry_keeps_previous_record(self):
        self.record()
        self.retry(row=223)
        self.assertIn((0, 0), self.state.unmatched_slots)
        self.rt.capture = lambda: None
        self.retry()
        self.assertIn((0, 0), self.state.unmatched_crops)

    def test_card_fading_in_keeps_original_zero(self):
        self.record()
        self.frame[130:250, reader.FIRST_X] = 255
        self.retry()
        self.assertEqual(self.state.unmatched_slots[0, 0][2], 0)
        self.assertFalse(self.state.blank_candidates)

    def test_stopped_scan_does_not_discard(self):
        self.record()
        self.rt.stopped = True
        self.retry()
        self.assertIn((0, 0), self.state.unmatched_slots)

    def test_gap_before_real_card_is_not_a_tail(self):
        self.record()
        self.state.matched_slots.add((0, 1))
        self.retry()
        self.assertIn((0, 0), self.state.unmatched_slots)

    def test_prior_evidence_is_not_lost_on_blank_views(self):
        for evidence in (dict(name="花"), dict(style=0), dict(level=1), dict(level=11, renewed=True)):
            with self.subTest(evidence=evidence):
                self.state = scanner.CategoryScanState("210", set(), {})
                self.record(**evidence)
                self.record()
                self.retry()
                self.assertIn((0, 0), self.state.unmatched_slots)

    def test_style_on_retry_protects_card_even_without_name_or_level(self):
        self.record()
        self.retry(result=("", None, False, 0))
        self.assertIn((0, 0), self.state.unmatched_slots)

    def test_partial_crop_and_each_visible_structure_are_protected(self):
        crop = np.zeros((230, 162, 3), dtype=np.uint8)
        self.assertFalse(reader.is_blank_card_crop(crop[:-1]))
        for band in (crop[172:193], crop[198:225], crop[:, 2:12], crop[:, 150:160]):
            crop.fill(0)
            band[:, ::2] = 255
            self.assertFalse(reader.is_blank_card_crop(crop))


if __name__ == "__main__":
    unittest.main()
