"""Run on Windows with the packaged runtime and MaaFramework binaries."""
import os
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "agent"))
from _test_env import configure_maafw_env
configure_maafw_env(ROOT)

from map_mask.service import MapMask


class BigMapLayoutTests(unittest.TestCase):
    def setUp(self):
        self.mask = MapMask.__new__(MapMask)
        self.mask.region_roi = [1042, 59, 160, 27]
        self.mask.kinds = ["star"]

    def project(self, x, y, count=1, pan=0):
        locator = SimpleNamespace(spec=SimpleNamespace(id="miraland"))
        point = SimpleNamespace(x=x, y=y, kind="star")
        self.mask.data = SimpleNamespace(visible=lambda *args: ([point] * count, ""))
        markers, _ = self.mask._project(locator, 640 + pan, 360, 1, (640, 360),
                                        (0, 65, 1280, 650), None)
        return markers

    def test_region_panel_hides_overlapping_icons_until_panned_clear(self):
        for x, y in [(1193, 65), (1238, 115), (1050, 151), (1020, 165), (1010, 190)]:
            with self.subTest(x=x, y=y):
                self.assertFalse(self.project(x, y))
                self.assertTrue(self.project(x, y, pan=300))

    def test_count_badge_and_clear_edges(self):
        self.assertTrue(self.project(1000, 170))
        self.assertFalse(self.project(1000, 170, count=12))
        self.assertTrue(self.project(1100, 201))
        self.assertTrue(self.project(970, 130, count=3))

    def test_controls_leave_bottom_center_clear(self):
        for x, y in [(55, 66), (92, 634), (262, 625), (1081, 632), (1176, 615)]:
            with self.subTest(x=x, y=y):
                self.assertFalse(self.project(x, y))
        self.assertFalse(self.project(325, 570))
        self.assertFalse(self.project(1015, 615, count=12))
        self.assertTrue(self.project(1015, 615))
        self.assertTrue(self.project(640, 640))
        self.assertTrue(self.project(280, 560))

    def test_menu_discards_pending_result(self):
        mask = self.mask
        mask.lock = threading.Lock()
        mask.window = Mock(error=None)
        mask.next_submit = 0
        mask.mode = "bigmap"
        mask.latest = object()
        mask.generation = 2
        mask.gates = {"map": SimpleNamespace(hit=lambda frame: True)}
        mask.region_menu = SimpleNamespace(hit=lambda frame: True)
        mask.observe(object(), foreground=True)
        self.assertIsNone(mask.latest)
        self.assertEqual(mask.mode, "hidden")
        self.assertEqual(mask.generation, 3)
        mask.window.hide.assert_called_once()


if __name__ == "__main__":
    unittest.main()
