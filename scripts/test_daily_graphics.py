"""Regression tests for the temporary daily graphics preset."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from daily import daily_graphics as dg


class GraphicsTests(unittest.TestCase):
    def setUp(self):
        rt = Mock(stopped=False)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(dg, "config_dir", return_value=self.folder))
        account = self.enterContext(patch.object(dg.AccountState, "for_runtime")).return_value
        account.region, account.uid = "CN", "123"
        self.g = dg.DailyGraphics(rt)
        self.original = dict(zip(dg.DETAILS, (0, 1, 2, 2, 2, 2, 0, 1, 0)))
        self.low = dict(zip(dg.DETAILS, (0, 0, 1, 0, 0, 0, 0, 1, 0)))
        self.frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.g._frame = Mock(return_value=self.frame)
        self.g._click = Mock()

    def test_pending_restore_and_discard_own_changes(self):
        g = self.g
        self.assertFalse(dg.pending_restore())
        dg.write_json(g.marker, {"preset": "精致"})
        self.assertTrue(dg.pending_restore())
        g.editing = True
        g.rt.hit.return_value = False
        g.rt.recognize.return_value.box = [500, 410, 60, 30]
        g.rt.main.return_value = True
        with patch.object(dg, "_visible", return_value=False):
            self.assertTrue(g.recover_page())
        g._click.assert_called_once_with(530, 425)
        self.assertTrue(g.marker.exists())
        g.generation = 1
        g.rt._focus_generation = 2
        self.assertFalse(g.recover_page())
        g._click.assert_called_once()

    def test_mac_detail_scroll_overlaps_the_detection_window(self):
        from daily.page_engine import PageEngineMixin
        g = self.g
        g.rt.ui.next_page_amount = PageEngineMixin.next_page_amount
        g._scroll = Mock()
        g._rows = Mock(side_effect=[None, (188, self.low), (188, self.low)])
        with patch.object(sys, "platform", "darwin"):
            self.assertEqual(g._details(), (188, self.low))
        g._scroll.assert_called_once_with(-53)

    def test_read_four_stops_and_dimmed_switches(self):
        for i, x in enumerate((797, 804, 811, 818)):
            self.frame.fill(90)
            self.frame[201:204, x-1:x+2] = (118, 120, 215)
            self.assertEqual(dg.detail_value(self.frame, "场景细节", 188), i)
        self.frame[201:204, 796:799] = (118, 120, 215)
        self.assertIsNone(dg.detail_value(self.frame, "场景细节", 188))
        self.assertIsNone(dg.detail_value(self.frame, "动态模糊", 188))
        self.frame[180:195, 838:878] = 145
        self.assertEqual(dg.detail_value(self.frame, "光线追踪", 188), 0)
        self.frame[180:195, 605:645] = 215
        self.assertEqual(dg.detail_value(self.frame, "动态模糊", 188), 1)

    def test_restart_dialog_only_clicks_later(self):
        for confirmed in (False, True):
            self.g._click.reset_mock()
            shown = [dg.APPLY, dg.RESTART] + ([dg.LATER] if confirmed else [])

            def visible(rt, frame, label):
                return bool(shown and shown[0] == label and shown.pop(0))

            with patch.object(dg, "_visible", visible):
                if confirmed:
                    self.g._apply()
                else:
                    with self.assertRaises(dg.NavigationError):
                        self.g._apply()
            clicks = [c.args for c in self.g._click.call_args_list]
            self.assertEqual(clicks, [(1071, 672)] + ([(550, 456)] if confirmed else []))

    def test_no_change_without_full_backup_or_if_already_smooth(self):
        self.g._details = Mock(side_effect=dg.NavigationError("unknown"))
        for preset in ("流畅", "自定义"):
            self.g._open = Mock(return_value=preset)
            self.g.prepare()
            self.g._click.assert_not_called()
            self.assertFalse(self.g.marker.exists())

    def test_named_presets_skip_all_detail_processing(self):
        g = self.g
        g._scroll = Mock()
        g._details = Mock()
        g._restore_rows = Mock()
        for preset in ("平衡", "精致", "极致", "推荐"):
            with self.subTest(preset=preset):
                g._open = Mock(side_effect=[preset, "流畅"])
                g._top = Mock(return_value=preset)
                g._select = Mock()
                g._apply = Mock()
                g._preset = Mock(side_effect=["流畅", preset])
                g.prepare()
                self.assertEqual(json.loads(g.marker.read_text(encoding="utf-8")), {"preset": preset})
                g.restore()
                self.assertEqual([c.args[0] for c in g._select.call_args_list], ["流畅", preset])
                self.assertEqual(g._apply.call_count, 2)
                self.assertFalse(g.marker.exists())
        g._scroll.assert_not_called()
        g._details.assert_not_called()
        g._restore_rows.assert_not_called()

    def test_legacy_named_backup_retained_if_restore_verification_fails(self):
        g = self.g
        dg.write_json(g.marker, {"preset": "精致", "details": self.original})
        g._open = Mock(return_value="流畅")
        g._select = Mock()
        g._apply = Mock()
        g._preset = Mock(return_value="流畅")
        g._details = Mock()
        with self.assertRaises(dg.NavigationError):
            g.restore()
        g._details.assert_not_called()
        self.assertTrue(g.marker.exists())
        self.assertFalse(dg.valid_snapshot({"preset": "自定义"}))

    def test_save_before_switch_then_restore_custom_and_verify(self):
        g = self.g
        g._open = Mock(side_effect=["自定义", "流畅"])
        g._top = Mock(return_value="自定义")
        g._details = Mock(side_effect=[(188, self.original), (188, self.low), (188, self.original)])
        g._scroll = Mock()
        g._select = Mock(side_effect=lambda _: self.assertTrue(g.marker.exists()))
        g._preset = Mock(side_effect=["流畅", "自定义"])
        g._apply = Mock()
        g._rows = Mock(return_value=(188, self.original))
        g._restore_rows = Mock()
        with patch.object(dg, "save_image"), patch.object(dg, "_visible", return_value=True):
            g.prepare()
            backup = json.loads(g.marker.read_text(encoding="utf-8"))
            self.assertEqual(backup, {"preset": "自定义", "details": self.original})
            g.rt.stopped = True
            g.restore()
            self.assertTrue(g.marker.exists())
            g.rt.stopped = False
            g.restore()
        g._restore_rows.assert_called_once_with(188, self.low, self.original)
        self.assertEqual(g._apply.call_count, 2)
        self.assertFalse(g.marker.exists())

    def test_invalid_restore_or_wrong_account_does_not_click(self):
        dg.write_json(self.g.marker, {"preset": "自定义", "details": {"光照质量": -1}})
        with self.assertRaises(dg.NavigationError):
            self.g.restore()
        self.assertTrue(self.g.marker.exists())
        self.g._click.assert_not_called()


if __name__ == "__main__":
    unittest.main()
