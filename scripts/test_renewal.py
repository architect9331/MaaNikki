"""Offline renewal recognition tests. Run with python -B scripts/test_renewal.py."""
from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from wardrobe import renewal_card_reader as reader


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


if __name__ == "__main__":
    unittest.main()
