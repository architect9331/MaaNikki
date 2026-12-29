"""菲狄斯金币任务离线回归: python/python.exe -B scripts/test_phedis_coins.py."""
from __future__ import annotations

import json
import math
import re
import os
import sys
import unittest
from unittest.mock import Mock, patch
from itertools import chain, repeat
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
if (ROOT / "maafw").is_dir():
    os.environ.setdefault("MAAFW_BINARY_PATH", str(ROOT / "maafw"))

from daily.phedis_coins import (  # noqa: E402
    BUILTIN_ROUTE, BUY_CONFIRM_DELAY, DETAIL_BUY, DIALOG_BUY, LAMP_CIRCLE_STEPS,
    SHOP_AFTER_OPEN, SHOP_CLICK_GAP, FIRST_SLOT, PhedisCoins, Stock,
)
from daily import phedis_sell as sell
from navigation.engine import SceneUnavailable  # noqa: E402
from navigation.fishing import (  # noqa: E402
    COIN_BITE_TIMEOUT, Fishing, FishingResult, FishingState,
)


class FakeResult:
    def __init__(self, hit, text="", box=None):
        self.hit = hit
        self.text = text
        self.box = box
        self.filtered_results = [self] if hit else []


class FakeContext:
    def get_node_data(self, node):
        return {"expected": "已售罄"} if node == "MaaNikki_Phedis_SoldOut" else {}


class FakeUI:
    def __init__(self, *, detail=True, dialog=True, shop=True, keys_required=4, spot=True):
        self.detail, self.dialog, self.shop = detail, dialog, shop
        self.keys_required = keys_required
        self.key_count = 0
        self.spot = spot
        self.asset_calls = []

    def page_matches(self, page):
        return page == "MaaNikki_Phedis_ToyShop" and self.shop

    def asset(self, name, **kwargs):
        self.asset_calls.append((name, kwargs))
        return [800, 250, 60, 40] if self.spot else None

    def wait_page(self, page, **kwargs):
        if page == "MaaNikki_Phedis_ItemDetail":
            return self.detail
        if page == "MaaNikki_Phedis_BuyDialog":
            return self.dialog
        if page == "MaaNikki_Phedis_ToyShop":
            return self.shop or self.key_count >= self.keys_required
        return False


class FakeRT:
    def __init__(self, ui):
        self.ui = ui
        self.context = FakeContext()
        self.stopped = False
        self.keys = []
        self.clicks = []
        self.logs = []
        self.pauses = []
        self.sold_out = False
        self.price_hit = True
        self.no_fish_prompt = False

    def key(self, value, delay=0):
        self.keys.append(value)
        self.ui.key_count += 1
        return True

    def action(self, action, **fields):
        self.clicks.append(fields.get("target"))
        return True

    def click_text(self, words, roi=None):
        self.clicks.append(("text", words))
        return True

    def pause(self, seconds):
        self.pauses.append(seconds)
        return True

    def hit(self, node, *, image=None):
        return node == "MaaNikki_Phedis_BuyDialog" and self.ui.dialog

    def recognize(self, node, fields=None, image=None):
        if node == "MaaNikki_Phedis_NoFishPrompt":
            return FakeResult(self.no_fish_prompt, "去了别的地方")
        if node == "MaaNikki_Daily_OCR" and fields and fields.get("expected") == "已售罄":
            return FakeResult(self.sold_out, "已售罄")
        return FakeResult(self.price_hit, "30")

    def log(self, message, **kwargs):
        self.logs.append(message)

    def main(self):
        return True

    def capture(self):
        return object()


CIRCLES = [
    {"a": [4276.93, 3916.88], "b": [4283.88, 3917.88]},
    {"a": [4285.23, 3917.93], "b": [4275.48, 3916.88]},
]


def sample_route(include_circles=False):
    document = {
        "schema_version": 3,
        "map": "miraland",
        "teleport": {"name": "演乐花庭", "x": 4257.17, "y": 3928.688},
        "material": "狄菲斯金币",
        "points": [
            {"x": 4257.02, "y": 3926.82, "radius": 1, "jump": False},
            {"x": 4268.23, "y": 3920.18, "radius": 1, "jump": False},
            {"x": 4277.57, "y": 3916.88, "radius": .5, "jump": False},
            {"x": 4277.57, "y": 3916.88, "radius": .5, "jump": False,
             "action": "collect", "params": {}},
            {"x": 4028.03, "y": 3954.62, "radius": 1, "jump": False,
             "action": "teleport", "params": {"checkpoint": {"name": "晨曦集市"}}},
            {"x": 3994.72, "y": 4003.88, "radius": .5, "jump": False,
             "action": "fishing", "params": {"cast_count": 3, "facing_heading": 242.6}},
            {"x": 3984.22, "y": 4001.62, "radius": .5, "jump": False,
             "action": "fishing", "params": {"cast_count": 3, "facing_heading": 300}},
            {"x": 3986.22, "y": 3980.03, "radius": .5, "jump": False,
             "action": "fishing", "params": {"cast_count": 3, "facing_heading": 72.4}},
            {"x": 3978, "y": 3913, "radius": 1, "jump": False},
        ],
    }
    if include_circles:
        document["phedis"] = {"circles": CIRCLES}
    return document


def ring_points(points):
    """只取金灯后、传送前由脚本插入的圆周点。"""
    lamp = next(i for i, p in enumerate(points)
                if p.get("action") == "key" and p.get("params", {}).get("key") == "interact")
    # 阶段裁剪后可能不再有传送点，此时取到列表末尾即可。
    teleport = next((i for i, p in enumerate(points) if p.get("action") == "teleport"), len(points))
    return [p for p in points[lamp + 1:teleport]
            if "action" not in p and p["radius"] == 0.8 and p["jump"] is False]


class TumblerSaleTests(unittest.TestCase):
    def setUp(self):
        self.rt = Mock(stopped=False, _focus_generation=3)
        self.task = sell.TumblerSale(self.rt)

    def test_sale_only_and_explicit_full_run(self):
        task = PhedisCoins(self.rt)
        task._lamp = Mock(return_value=True)
        task._fishing = Mock(return_value=True)
        task._spend = Mock(return_value=True)
        with patch.object(sell.TumblerSale, "run", return_value=True) as run:
            for phase in ("sell", "all", "all_sell"):
                task._phase = Mock(return_value=phase)
                self.assertTrue(task.run())
            self.assertEqual([c.kwargs["submit"] for c in run.call_args_list], [False, False])
            self.assertEqual(task._spend.call_count, 2)
            for phase in ("sell_tumblers", "all_sell_tumblers"):
                task._phase = Mock(return_value=phase)
                self.assertTrue(task.run())
                run.assert_called_with(submit=True)
            self.assertEqual(task._spend.call_count, 3)
            task._spend.return_value = False
            self.assertFalse(task.run())
            self.assertEqual(run.call_count, 4)

    def test_templates_cover_all_catalogue_cards(self):
        import numpy as np
        self.assertEqual(len(sell.templates()), 20)
        for template in sell.templates():
            frame = np.zeros((720, 1280, 3), dtype=np.uint8)
            frame[435:471, 132:181, :] = template[:, :, None]
            self.assertIn((156, 453), sell.candidates(frame))

    def test_title_and_furniture_label_required(self):
        row = FakeResult(True, "不倒翁·心光破晓时", [220, 386, 195, 22])
        furniture = FakeResult(True, "家园家具", [242, 429, 70, 19])
        self.rt.recognize.return_value.filtered_results = [row, furniture]
        self.assertEqual(self.task._hover((156, 453), 3), row.text)
        self.assertFalse(self.task._hover((249, 453), 3))
        row.text = "暖暖木雕不倒翁。静置时会微微晃动"
        self.assertFalse(self.task._hover((156, 453), 3))
        row.text = "不倒翁·心光破晓时"
        self.rt.recognize.return_value.filtered_results = [row]
        self.assertFalse(self.task._hover((156, 453), 3))

    def test_fourth_column_reads_left_tooltip_and_count(self):
        title = FakeResult(True, "不倒翁·梅妲伊尔", [80, 322, 172, 21])
        self.rt.recognize.return_value.filtered_results = [
            title, FakeResult(True, "家园家具", [99, 364, 72, 17]),
            FakeResult(True, "持有：1", [318, 364, 49, 19]),
        ]
        self.assertEqual(self.task._hover((435, 360), 3), title.text)
        self.assertEqual(self.task.held, 1)
        self.assertEqual(self.rt.recognize.call_args.args[1]["roi"], [65, 110, 350, 588])
        self.assertEqual(self.rt.recognize.call_count, 1)
        self.assertFalse(self.task._hover((342, 360), 3))
        self.assertIsNone(self.task.held)

    def test_fourth_column_other_furniture_skips_without_retry(self):
        self.rt.recognize.return_value.filtered_results = [
            FakeResult(True, "落地灯", [80, 322, 72, 21]),
            FakeResult(True, "家园家具", [99, 364, 72, 17]),
        ]
        self.assertFalse(self.task._hover((435, 360), 3))
        self.assertEqual(self.rt.recognize.call_count, 1)

    def test_existing_cart_aborts_before_click(self):
        self.task._page = Mock(return_value=True)
        self.task._gain = Mock(return_value=123)
        self.assertFalse(self.task.run())
        self.rt.ui.click_box.assert_not_called()

    def _ready_sale(self):
        self.task._open = Mock()
        self.task._select = Mock(return_value=(9, 53009, 3))
        self.task._grid_frame = Mock()
        self.task._gain = Mock(side_effect=[53009, 0, 0])
        self.task._cart_matches = Mock(return_value=True)
        self.task._button = Mock(return_value=[1100, 607, 52, 24])
        self.rt.recognize.return_value = None
        self.rt.main.return_value = True

    def test_sale_once_after_scan_and_verify_empty(self):
        self._ready_sale()
        self.assertTrue(self.task.run(submit=True))
        self.rt.ui.click_box.assert_called_once_with([1100, 607, 52, 24], focus_generation=3)
        self.assertEqual([c.args[1] for c in self.task._cart_matches.call_args_list], [0, 0])
        self.rt.main.assert_called_once()

    def test_empty_scan_skips_sale(self):
        self._ready_sale()
        self.task._select.return_value = (0, 0, 3)
        self.assertTrue(self.task.run(submit=True))
        self.rt.ui.click_box.assert_not_called()

    def test_sale_aborts_on_changed_cart_focus_or_missing_button(self):
        for reason in ("gain", "slots", "focus", "button"):
            with self.subTest(reason=reason):
                self._ready_sale()
                self.rt._focus_generation = 3
                if reason == "gain":
                    self.task._gain.side_effect = [53100]
                elif reason == "slots":
                    self.task._select.return_value = (3, 53009, 3)
                    self.task._cart_matches.return_value = False
                elif reason == "focus":
                    self.rt._focus_generation = 4
                else:
                    self.task._button.return_value = None
                self.assertFalse(self.task.run(submit=True))
                self.rt.ui.click_box.assert_not_called()

    def test_unconfirmed_sale_never_resubmits(self):
        self._ready_sale()
        self.task._gain = Mock(return_value=53009)
        self.assertFalse(self.task.run(submit=True))
        self.rt.ui.click_box.assert_called_once()
        self.rt.main.assert_not_called()

    def test_weekly_limit_skips_only_sale(self):
        self.task._page = Mock(return_value=True)
        self.task._gain = Mock(return_value=0)
        self.rt.text.return_value = "本周售卖已获得：600,000 / 600,000"
        self.rt.main.return_value = True
        self.assertTrue(self.task.run(submit=True))
        self.rt.ui.click_box.assert_not_called()
        self.rt.text.return_value = "本周售卖已获得：64856/600000"
        self.assertTrue(self.task._open())
        self.rt.ui.click_box.assert_called_once()

    def test_noisy_weekly_limit_and_unknown_quota_never_select(self):
        self.task._page = Mock(return_value=True)
        self.task._gain = Mock(return_value=0)
        for text in ("600000/600000星", "600001／600000", "本周已达上限", "已达到收购上限"):
            self.rt.text.return_value = text
            self.assertFalse(self.task._open())
        for text in ("", "600000/0", "本周售卖已获得"):
            self.rt.text.return_value = text
            with self.assertRaises(sell.NavigationError):
                self.task._open()
        self.rt.ui.click_box.assert_not_called()

    def test_mac_scroll_uses_pixels_and_keeps_overlap(self):
        with patch.object(sell.sys, "platform", "darwin"):
            task = sell.TumblerSale(self.rt)
        task._scroll = Mock()
        with patch.object(sell, "travel", side_effect=[297, 396, 60]):
            for delta in (297, 396, 60):
                task._advance(object(), delta)
        self.assertEqual([c.args[1] for c in task._scroll.call_args_list], [-141, -188, -28])

    def test_four_rows_of_travel(self):
        import numpy as np
        image = np.random.default_rng(1).integers(0, 256, (1200, 1280, 3), dtype=np.uint8)
        self.assertEqual(sell.travel(image[:720], image[396:1116]), 396)

    def test_align_first_then_scan_four_rows(self):
        self.task._grid_frame = Mock()
        self.task._cart_matches = Mock(return_value=True)
        self.task._scroll = Mock(return_value=None)
        self.task._advance = Mock(side_effect=[object(), object(), None])
        self.task._gain = Mock(return_value=0)
        self.task._hover = Mock(return_value="不倒翁·开心蘑")
        self.task._add = Mock(return_value=5170)
        with patch.object(sell, "candidates", side_effect=[[], [(342, 358)], [(342, 171)]]):
            self.assertEqual(self.task._select(), (1, 5170, 3))
        self.assertEqual([c.args[1] for c in self.task._advance.call_args_list], [297, 187, 396])
        self.task._add.assert_called_once_with((342, 171), 3, 0, "不倒翁·开心蘑", 1)

    def test_preview_adds_nine_types_without_selling(self):
        self.task._grid_frame = Mock()
        self.task._cart_matches = Mock(return_value=True)
        self.task._scroll = Mock(return_value=None)
        self.task._advance = Mock(side_effect=[None, object(), None])
        self.task._gain = Mock(return_value=0)
        self.task._hover = Mock(side_effect=lambda point, gen: str(point))
        self.task._add = Mock(side_effect=range(1, 10))
        with patch.object(sell, "candidates", side_effect=[[(x, 171) for x in range(8)], [(156, 270)]]):
            self.task._open = Mock()
            self.assertTrue(self.task.run())
        self.assertEqual([c.args[-1] for c in self.task._add.call_args_list], list(range(1, 10)))
        self.assertEqual(self.task._hover.call_count, 9)
        self.rt.ui.click_box.assert_not_called()
        self.rt.main.assert_not_called()

    def test_eighth_item_uses_stable_gain_instead_of_visible_slot_count(self):
        self.task._quantity = Mock(return_value=True)
        self.task._gain = Mock(side_effect=[53009, 53010, 60000, 60000])
        self.task._cart_matches = Mock(return_value=False)
        self.assertEqual(self.task._add((156, 453), 3, 53009, "不倒翁·梅戈希尔", 8), 60000)
        self.task._cart_matches.assert_not_called()
        self.rt.ui.click_box.assert_called_once_with([156, 453], focus_generation=3)

    def test_eighth_item_no_gain_stops_without_resubmission(self):
        self.task._quantity = Mock(return_value=True)
        self.task._gain = Mock(return_value=53009)
        with self.assertRaisesRegex(sell.NavigationError, "第 8 种"):
            self.task._add((156, 453), 3, 53009, "不倒翁·梅戈希尔", 8)
        self.rt.ui.click_box.assert_called_once_with([156, 453], focus_generation=3)

    def test_hover_retries_incomplete_tooltip(self):
        self.task._read_hover = Mock(side_effect=[None, "不倒翁·开心蘑"])
        self.assertEqual(self.task._hover((342, 171), 3), "不倒翁·开心蘑")
        self.assertEqual(self.task._read_hover.call_count, 2)

    def test_unchanged_gain_does_not_submit(self):
        self.task._quantity = Mock(return_value=False)
        self.task._gain = Mock(return_value=0)
        with self.assertRaises(sell.NavigationError):
            self.task._add((156, 453), 3, 0, "不倒翁·伊风祓舞", 1)
        self.rt.ui.click_box.assert_called_once_with([156, 453], focus_generation=3)

    def test_quantity_max_before_confirmation(self):
        self.task.held = 3
        panel = ["选择材料", "请选择放入不倒翁·伊风祓舞的数量"]
        self.task._text = Mock(side_effect=panel * 2 + ["3"])
        self.task._button = Mock(return_value=[702, 441, 48, 29])
        self.assertTrue(self.task._quantity(object(), 3, "不倒翁·伊风祓舞"))
        self.assertEqual([c.args[0] for c in self.rt.ui.click_box.call_args_list],
                         [[742, 324], [702, 441, 48, 29]])

    def test_wrong_material_never_confirmed(self):
        self.task._text = Mock(side_effect=["选择材料", "请选择放入花架的数量"])
        with self.assertRaises(sell.NavigationError):
            self.task._quantity(object(), 3, "不倒翁·伊风祓舞")
        self.rt.ui.click_box.assert_not_called()

    def test_maximum_not_applied(self):
        self.task.held = 3
        self.task._material = Mock(return_value=True)
        self.task._text = Mock(return_value="1")
        with self.assertRaises(sell.NavigationError):
            self.task._quantity(object(), 3, "不倒翁·伊风祓舞")
        self.rt.ui.click_box.assert_called_once_with([742, 324], focus_generation=3)


class PhedisCoinsTests(unittest.TestCase):
    def test_entry_action_is_registered(self):
        pipeline = json.loads((ROOT / "resource/pipeline/phedis_coins.json").read_text(encoding="utf-8"))
        entry = pipeline["MaaNikki_PhedisCoins"]
        self.assertEqual(entry["custom_action"], "nikki.gameplay")
        self.assertEqual(entry["custom_action_param"]["kind"], "phedis_coins")
        actions = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "agent/action").glob("*.py"))
        self.assertIn('@agent_action("nikki.gameplay")', actions)

    def test_builtin_route_exists(self):
        path = ROOT / "resource/routes/daily" / (BUILTIN_ROUTE + ".json")
        self.assertTrue(path.is_file(), f"内置路线缺失: {path}")
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(doc["id"], BUILTIN_ROUTE)
        actions = [p.get("action") for p in doc["points"]]
        self.assertIn("key", actions)
        self.assertEqual(actions.count("fishing_coin"), 6)
        self.assertIn("teleport", actions)
        self.assertEqual(doc["phedis"]["circles"], CIRCLES)
        fishing = [p for p in doc["points"] if p.get("action") == "fishing_coin"]
        self.assertEqual([(p["x"], p["y"]) for p in fishing],
                         [(3997.78, 3980.97), (4004.07, 3991.47), (3998.62, 4002.47),
                          (3987.18, 4003.72), (3979.47, 3993.07), (3983.72, 3982.62)])
        self.assertEqual([p["params"]["cast_count"] for p in fishing], [1] * 6)
        self.assertEqual([p["params"]["facing_heading"] for p in fishing],
                         [103.2, 184.4, 241.8, 299.1, 351.2, 49.4])

    def test_fishing_segment_keeps_recorded_waypoints_and_jump(self):
        points = self._phase_route("fishing")["points"]
        self.assertEqual([(p["x"], p["y"], p["jump"]) for p in points[:3]],
                         [(4028.56, 3950.23, False), (4028.03, 3950.82, False), (3997.22, 3977.53, True)])
        self.assertFalse(any(p.get("action") == "key" for p in points))
        self.assertEqual(points[3]["params"]["facing_heading"], 103.2)
        self.assertEqual([p["params"]["cast_count"] for p in points[3:]], [1] * 6)
        self.assertTrue(all(p["radius"] == .5 for p in points[3:]))

    def test_empty_spot_prompt_node_exists(self):
        """大喵“去了别的地方”提示节点：抛竿后命中即右键收竿。"""
        pipeline = json.loads((ROOT / "resource/pipeline/phedis_coins.json").read_text(encoding="utf-8"))
        node = pipeline["MaaNikki_Phedis_NoFishPrompt"]
        self.assertEqual(node["recognition"], "OCR")
        self.assertIn("去了别的地方", node["expected"])
        source = (ROOT / "agent/navigation/fishing.py").read_text(encoding="utf-8")
        self.assertIn("MaaNikki_Phedis_NoFishPrompt", source)
        self.assertIn("coin_fishing_empty_spot", source)

    def test_run_segments_without_opening_time_menu(self):
        class SegmentTask(PhedisCoins):
            def __init__(self, runtime, phase):
                super().__init__(runtime)
                self.phase, self.calls = phase, []

            def _phase(self):
                return self.phase

            def _lamp(self):
                self.calls.append("lamp")
                return True

            def _fishing(self):
                self.calls.append("fishing")
                return True

            def _spend(self):
                self.calls.append("spend")
                return True

        rt = Mock(stopped=False)
        task = SegmentTask(rt, "all")
        self.assertTrue(task.run())
        self.assertEqual(task.calls, ["lamp", "fishing", "spend"])

        for phase, expected in (
            ("lamp", ["lamp"]),
            ("fishing", ["fishing"]),
            ("spend", ["spend"]),
            ("collect", ["lamp", "fishing"]),
        ):
            with self.subTest(phase=phase):
                task = SegmentTask(rt, phase)
                self.assertTrue(task.run())
                self.assertEqual(task.calls, expected)
        rt.ui.menu.assert_not_called()
        rt.action.assert_not_called()

    def test_phase_option_keeps_sale_opt_in(self):
        document = json.loads((ROOT / "tasks/PhedisCoins.json").read_text(encoding="utf-8"))
        option = document["option"]["PhedisPhase"]
        self.assertEqual(option["default_case"], "Collect")
        self.assertFalse(document["task"][0]["default_check"])
        self.assertEqual(document["task"][0]["option"], ["PhedisPhase"])
        lamps = ["PhedisLampDelay", "PhedisLampLaps"]
        buy = ["PhedisBuyMode"]
        cases = option["cases"]
        self.assertEqual([c.get("option", []) for c in cases], [lamps, buy, [], lamps + buy])
        values = [case["pipeline_override"]["MaaNikki_Phedis_Phase"]["custom_action_param"]["value"]
                  for case in cases]
        self.assertEqual(values, ["collect", "spend", "sell_tumblers", "all_sell_tumblers"])
        pipeline = json.loads((ROOT / "resource/pipeline/phedis_coins.json").read_text(encoding="utf-8"))
        self.assertEqual(pipeline["MaaNikki_Phedis_Phase"]["custom_action_param"]["value"], "collect")
        imports = json.loads((ROOT / "interface.json").read_text(encoding="utf-8"))["import"]
        self.assertEqual(imports.index("tasks/PhedisCoins.json") + 1, imports.index("tasks/Home.json"))

    def test_unknown_mode_does_not_spend_or_sell(self):
        for params in ({}, {"value": "obsolete"}):
            with patch("daily.phedis_coins.parameters", return_value=params):
                self.assertEqual(PhedisCoins(Mock())._phase(), "collect")

    def _phase_route(self, phase):
        return PhedisCoins._route_document(2, 6, 16, phase=phase)


    def test_single_phase_routes_do_not_cross_trigger(self):
        # 金灯段：只到传送前，带金灯按键、固定等待和同心圆，不碰钓鱼/商店。
        lamp = self._phase_route("lamp")
        actions = [point.get("action") for point in lamp["points"]]
        self.assertEqual(actions.count("key"), 1)
        self.assertEqual(actions.count("wait"), 1)
        self.assertEqual(len(ring_points(lamp["points"])), 2 * LAMP_CIRCLE_STEPS)
        self.assertNotIn("teleport", actions)
        self.assertNotIn("fishing_coin", actions)
        self.assertEqual(lamp["teleport"]["name"], "演乐花庭")

        # 钓鱼段：从晨曦集市起步，保留录制的落点/途径点/跳跃点 + 六个钓点，无金灯交互。
        fishing = self._phase_route("fishing")
        actions = [point.get("action") for point in fishing["points"]]
        self.assertEqual(actions, [None, None, None] + ["fishing_coin"] * 6)
        self.assertEqual(fishing["teleport"]["name"], "晨曦集市")

        # 商店段：从晨曦集市走到托佩并转向，不按金灯、不钓鱼。
        spend = self._phase_route("spend")
        actions = [point.get("action") for point in spend["points"]]
        self.assertEqual(actions.count("face"), 1)
        self.assertNotIn("key", actions)
        self.assertNotIn("fishing_coin", actions)
        self.assertEqual((spend["points"][-1]["x"], spend["points"][-1]["y"]), (3978, 3913))
        self.assertEqual(spend["teleport"]["name"], "晨曦集市")

    def test_face_camera_avoids_ctrl(self):
        source = (ROOT / "agent/navigation/controller.py").read_text(encoding="utf-8")
        method = source.split("def face_camera(self):", 1)[1].split("def release_key", 1)[0]
        self.assertIn('self._down(forward', method)
        self.assertNotIn('Binding("key", 17)', method)
        self.assertNotIn('Binding("key", 162)', method)

    def test_spend_segment_goes_straight_to_shop_without_water_pool(self):
        # 商店段传送后直奔托佩：起点是传送点本体，然后走用户新录制的避障
        # 途径点，再到商店到达点和 face；不再经过水池途径点/入水跳跃点
        # （真机 23:43 绕一大圈才到商店）。
        spend = self._phase_route("spend")
        points = spend["points"]
        self.assertEqual(len(points), 4)
        self.assertEqual((points[0]["x"], points[0]["y"]), (4028.03, 3954.62))
        self.assertNotIn("action", points[0])  # 不支持二次传送
        self.assertEqual(points[0]["radius"], 12)
        self.assertEqual((points[1]["x"], points[1]["y"]), (3994.65, 3943.15))
        self.assertNotIn("action", points[1])
        self.assertEqual((points[2]["x"], points[2]["y"]), (3978, 3913))
        self.assertEqual(points[3]["action"], "face")
        # 不保留水池区（y>3960）的旧途径/跳跃点。
        self.assertFalse(any(p["y"] > 3960 for p in points))

    def test_full_route_does_not_detour_through_shop_waypoint(self):
        # 避障途径点只在商店段裁剪后生效；完整路线钓鱼出水后去商店不应绕它。
        doc = json.loads((ROOT / "resource/routes/daily/phedis_coins.json").read_text(encoding="utf-8"))
        waypoint = doc["phedis"]["shop_waypoint"]
        self.assertEqual(waypoint, [3994.65, 3943.15])
        route_points = [(p["x"], p["y"]) for p in doc["points"]]
        self.assertNotIn((float(waypoint[0]), float(waypoint[1])), route_points)

    def test_clipped_segments_loosen_start_radius_for_teleport_landing(self):
        # 分阶段裁剪后传送挪到 prepare 阶段完成，落点会偏离登记传送点数米；
        # 引擎 follow 的起点检查以 points[0] 为原点，默认 start_radius=6 会在
        # 传送后立刻误判“不在起点附近”而停止（真机 23:50/23:53 复现）。
        for phase in ("fishing", "spend"):
            document = self._phase_route(phase)
            first = document["points"][0]
            checkpoint = document["teleport"]
            reach = math.hypot(checkpoint["x"] - first["x"], checkpoint["y"] - first["y"])
            # 放宽后必须覆盖登记点到首点的距离，且给传送抖动留余量。
            self.assertGreater(document["start_radius"], reach)
            if phase == "fishing":
                # 钓鱼段首点改为录制的传送落点本体（离登记点约 2.2 米），
                # 但仍需覆盖实测落点抖动（约 8 米）。
                self.assertGreaterEqual(document["start_radius"], 9)
            else:
                # 商店段首点已改为传送点本体（离登记点约 4.5 米），起点检查
                # 只需覆盖落点抖动，无需再按旧水池首点放宽到 16。
                self.assertGreaterEqual(document["start_radius"], 12)
        # 金灯段与全量路线未改传送点，起点仍在落点附近，保持默认半径。
        self.assertEqual(self._phase_route("lamp")["start_radius"], 6)
        self.assertEqual(self._phase_route(None)["start_radius"], 6)

    def test_full_route_keeps_every_phase(self):
        document = self._phase_route(None)
        actions = [point.get("action") for point in document["points"]]
        self.assertEqual([p["params"]["key"] for p in document["points"] if p.get("action") == "key"],
                         ["interact"])
        self.assertEqual(actions.count("fishing_coin"), 6)
        self.assertEqual(actions.count("face"), 1)

    def test_task_has_no_route_options(self):
        task = json.loads((ROOT / "tasks/PhedisCoins.json").read_text(encoding="utf-8"))["task"][0]
        self.assertNotIn("PhedisRoute", task["option"])
        for name in ("PhedisLampRoute", "PhedisFishingRoute", "PhedisShopRoute", "PhedisLampRadius"):
            self.assertNotIn(name, task["option"])

    def test_route_rewrite_waits_and_uses_recorded_diameters(self):
        original = sample_route(include_circles=True)
        with patch("daily.phedis_coins.read_test_document", return_value=original):
            rewritten = PhedisCoins._route_document(2, 6, 8)
        points = rewritten["points"]
        self.assertEqual([p.get("action") for p in points[:5]],
                         [None, None, None, "key", "wait"])
        self.assertEqual(points[3]["params"]["key"], "interact")
        self.assertEqual(points[4]["params"]["seconds"], 8)
        rings = ring_points(points)
        self.assertEqual(len(rings), 2 * LAMP_CIRCLE_STEPS)
        # 两圈都由录制的直径计算，圆心在 4280.4 附近，半径不超过 5。
        self.assertTrue(all(3.3 <= math.hypot(p["x"] - 4280.4, p["y"] - 3917.4) <= 5.1
                            for p in rings))
        self.assertLess(max(p["x"] for p in rings), 4286)
        self.assertEqual([p["action"] for p in points if p.get("action") in {"fishing", "fishing_coin"}],
                         ["fishing_coin"] * 3)  # sample_route 仍是旧的三钓点样本
        self.assertEqual([p["params"]["cast_count"] for p in points if p.get("action") == "fishing_coin"],
                         [1, 1, 1])

    def _coin_actions(self):
        from contextlib import nullcontext
        from navigation.daily_route import RouteActions
        actions = RouteActions.__new__(RouteActions)
        actions.inputs = Mock()
        actions.rt = Mock()
        actions.rt.foreground_task.return_value = nullcontext()
        actions.rt.ui.revived = False
        actions.rt.recognize.return_value = None
        actions.navigator = Mock()
        actions.event = Mock()
        actions.executor = "navigation"
        actions.quota = None
        actions.count = actions.successes = actions.attempts = 0
        return actions

    def test_lamp_turn_after_final_adjustment_even_without_laps(self):
        from daily.route_test import test_document
        doc = PhedisCoins._route_document(0, 6, 0, phase="lamp")
        model, _ = test_document(ROOT / "resource", {"mode": "full"}, document=doc)
        point = next(p for p in model.points if p.action == "key")
        actions = self._coin_actions()
        actions.navigator.locator.previous = Mock(x=4277.175, y=3916.925)
        order = []
        actions.navigator.face_heading.side_effect = lambda angle, tolerance: order.append(angle)
        actions.inputs.hold.side_effect = lambda key, duration: order.append(key)
        self.assertEqual(actions(point), "continue")
        self.assertEqual(len(order), 2)
        self.assertAlmostEqual(order[0], 98.4, delta=.2)
        self.assertEqual(order[1], "interact")

    def test_only_three_successful_coin_catches_end_fishing(self):
        from daily.route_test import test_document
        doc = self._phase_route("fishing")
        model, _ = test_document(ROOT / "resource", {"mode": "full"}, document=doc)
        point = next(p for p in model.points if p.action == "fishing_coin")
        actions = self._coin_actions()
        actions.count_materials = (doc["material"],)
        actions.fishing = Mock()
        for count in (0, 1, 2, 2, 3):
            actions.fishing.materials = {"菲狄斯金币": count}
            self.assertEqual(actions(point), "done" if count == 3 else "continue")
            self.assertEqual(actions.count, count)

    def test_lamp_key_checks_no_response_after_press(self):
        """金灯按 F 后 2 秒仍显示“交互”即判定今日已领，跳过本段等待与绕圈。"""
        points = PhedisCoins._route_document(2, 6, 16)["points"]
        key = next(p for p in points if p.get("action") == "key" and p["params"].get("key") == "interact")
        self.assertEqual(key["params"]["no_response_prompt"], "MaaNikki_Phedis_LampPrompt")
        self.assertEqual(key["params"]["no_response_delay"], 2)
        pipeline = json.loads((ROOT / "resource/pipeline/phedis_coins.json").read_text(encoding="utf-8"))
        self.assertIn("交互", pipeline["MaaNikki_Phedis_LampPrompt"]["expected"])
        source = (ROOT / "agent/navigation/daily_route.py").read_text(encoding="utf-8")
        self.assertIn('(point.params or {}).get("no_response_prompt")', source)
        self.assertIn('"prompt_still_visible": hit', source)

    def test_builtin_route_generates_small_concentric_circles(self):
        points = PhedisCoins._route_document(2, 6, 16)["points"]
        rings = ring_points(points)
        self.assertEqual(len(rings), 2 * LAMP_CIRCLE_STEPS)
        radii = sorted({round(math.hypot(p["x"] - 4280.38, p["y"] - 3917.4), 1) for p in rings})
        self.assertEqual(len(radii), 2)
        self.assertAlmostEqual(radii[0], 3.5, delta=.2)
        self.assertAlmostEqual(radii[1], 4.9, delta=.2)
        self.assertEqual(points[2]["action"], "key")
        self.assertEqual(points[3]["action"], "wait")
        self.assertEqual(points[3]["params"]["seconds"], 16)
        # 金灯掉落没有左侧拾取 toast，必须固定等满，不能被姜饼人提前退出。
        self.assertTrue(points[3]["params"].get("fixed_wait"))

    def test_one_lap_only_uses_first_recorded_circle(self):
        points = PhedisCoins._route_document(1, 6, 0)["points"]
        self.assertEqual(len(ring_points(points)), LAMP_CIRCLE_STEPS)

    def test_existing_circles_are_not_duplicated(self):
        points = sample_route()["points"]
        for step in range(12):
            points.insert(4, {"x": 4277.57 + 6, "y": 3916.88, "radius": 1, "jump": False})
        self.assertFalse(PhedisCoins._expand_lamp(points, 2, 6, 0))

    def test_recorded_keypoints_replace_generated_circles(self):
        points = sample_route()["points"]
        points.insert(4, {"x": 4283.57, "y": 3916.88, "radius": 1, "jump": False})
        before = len(points)
        self.assertTrue(PhedisCoins._expand_lamp(points, 3, 6, 16))
        self.assertEqual(len(points), before + 1)  # 只插入等待点，不生成同心圆
        self.assertEqual(points[4]["params"]["seconds"], 16)

    def test_open_shop_follows_recording_timing_without_page_wait(self):
        rt = FakeRT(FakeUI(shop=False))
        self.assertTrue(PhedisCoins(rt)._open_shop())
        # 录制脚本 6 次 F＝3 组连按 2 次，组内约 100ms、组间 1 秒，最后停 2.12 秒。
        self.assertEqual(len(rt.keys), 6)
        self.assertTrue(all(key == "interact" for key in rt.keys))
        self.assertEqual(rt.pauses.count(.1), 3)  # 组内每次连按前
        self.assertEqual(rt.pauses.count(1.0), 2)  # 组间
        self.assertEqual(rt.pauses[-1], SHOP_AFTER_OPEN)
        # 不再靠页面识别等待（旧实现会 wait_page 十几秒）。
        self.assertFalse(getattr(rt.ui, "waited", False))

    def test_buy_clicks_fixed_sequence_with_confirm_delay(self):
        rt = FakeRT(FakeUI())
        task = PhedisCoins(rt)
        task._ocr = Mock(return_value=[])
        self.assertTrue(task._buy_slot(FIRST_SLOT))
        self.assertEqual(rt.clicks,
                         [list(FIRST_SLOT), list(DETAIL_BUY), list(DIALOG_BUY), list(DIALOG_BUY)])
        self.assertEqual(rt.pauses,
                         [SHOP_CLICK_GAP, SHOP_CLICK_GAP, BUY_CONFIRM_DELAY, SHOP_CLICK_GAP])
        self.assertNotIn("menu", rt.keys)

    def shop(self, mode, count, states):
        rt = FakeRT(FakeUI())
        task = PhedisCoins(rt)
        task._run_route = Mock(return_value=True)
        task._open_shop = Mock(return_value=True)
        task._buy_slot = Mock(return_value=True)
        task._ocr = Mock(return_value=[])
        task._stock = Mock(side_effect=chain((v for v in states for _ in range(2)), repeat(states[-1])))
        settings = {"MaaNikki_Phedis_BuyMode": mode, "MaaNikki_Phedis_BuyCount": count}
        with patch("daily.phedis_coins.parameters", side_effect=lambda _, key: {"value": settings[key]}):
            result = task._spend()
        self.assertTrue(all(c.args == (FIRST_SLOT,) for c in task._buy_slot.call_args_list))
        return result, task._buy_slot.call_count

    def test_missing_dialog_never_clicks_twice(self):
        rt = FakeRT(FakeUI(dialog=False))
        task = PhedisCoins(rt)
        task._ocr = Mock(return_value=[])
        self.assertTrue(task._buy_slot(FIRST_SLOT))
        self.assertEqual(rt.clicks.count(list(DIALOG_BUY)), 1)

    def test_early_reward_skips_second_dialog_click(self):
        rt = FakeRT(FakeUI())
        task = PhedisCoins(rt)
        task._ocr = Mock(return_value=[FakeResult(True, "/ 空白区域继续")])
        self.assertTrue(task._buy_slot(FIRST_SLOT))
        self.assertEqual(rt.clicks.count(list(DIALOG_BUY)), 1)

    def test_zero_count_requires_shop_before_full_run_can_sell(self):
        rt = FakeRT(FakeUI(shop=False, keys_required=7))
        task = PhedisCoins(rt)
        task._run_route = Mock(return_value=True)
        task._phase = Mock(return_value="all_sell_tumblers")
        settings = {"MaaNikki_Phedis_BuyMode": "count", "MaaNikki_Phedis_BuyCount": 0}
        with patch("daily.phedis_coins.parameters", side_effect=lambda _, key: {"value": settings[key]}), \
                patch.object(sell.TumblerSale, "run") as run:
            self.assertFalse(task.run())
            run.assert_not_called()
        self.assertFalse(rt.clicks)

    def test_invalid_buy_settings_do_not_buy(self):
        self.assertEqual(self.shop("count", -1, [None]), (False, 0))
        self.assertEqual(self.shop("unknown", 5, [None]), (False, 0))

    def test_all_phases_pass_current_route_validation(self):
        path = ROOT / "resource/routes/daily" / (BUILTIN_ROUTE + ".json")
        original = path.read_bytes()
        for phase in ("lamp", "fishing", "spend"):
            with self.subTest(phase=phase), patch("daily.phedis_coins.PhedisRouteRun") as runner:
                task = PhedisCoins(FakeRT(None))
                with patch.object(task, "_number", side_effect=[2, 16]):
                    self.assertTrue(task._run_route(phase, phase))
                runner.return_value.run_single.assert_called_once()
        self.assertEqual(path.read_bytes(), original)

    def test_invalid_phase_never_runs_full_route(self):
        from navigation.models import NavigationError
        with self.assertRaises(NavigationError):
            PhedisCoins._route_document(2, 6, 16, phase="invalid")

    def test_fixed_count(self):
        states = [Stock(False, 335, 30), Stock(False, 305, 30), Stock(False, 275, 30)]
        self.assertEqual(self.shop("count", 2, states), (True, 2))
        self.assertEqual(self.shop("count", 0, states), (True, 0))

    def test_until_empty_uses_next_price(self):
        states = [Stock(False, 40, 10), Stock(False, 30, 30), Stock(False, 0, 30)]
        self.assertEqual(self.shop("until_empty", 1, states), (True, 2))
        self.assertEqual(self.shop("until_empty", 5, [Stock(False, 29, 30)]), (True, 0))

    def test_last_item_and_sold_out(self):
        for mode in ("count", "until_empty"):
            self.assertEqual(self.shop(mode, 5, [Stock(False, 80, 30), Stock(True, 50, 0)]), (True, 1))
            self.assertEqual(self.shop(mode, 5, [Stock(True, 50, 0)]), (True, 0))

    def test_unconfirmed_purchase_never_retries(self):
        for after in (None, Stock(False, 304, 30), Stock(True, 335, 0), Stock(False, 335, 30)):
            self.assertEqual(self.shop("until_empty", 5, [Stock(False, 335, 30), after]), (False, 1))
        self.assertEqual(self.shop("count", 5, [None]), (False, 0))

    def test_only_first_slot_determines_sold_out(self):
        task = PhedisCoins(FakeRT(FakeUI()))
        for label in ("已售罄", "售罄", ""):
            def read(frame, roi, pattern):
                if roi == [890, 78, 225, 40]:
                    return [True]
                self.assertEqual(roi, [720, 215, 52, 22])
                return [True] if re.fullmatch(pattern, label) else []

            task._ocr = read
            task._digits = Mock(side_effect=[228, 30])
            self.assertEqual(task._stock(object()), Stock(bool(label), 228, 0 if label else 30))
            self.assertEqual(task._digits.call_count, 1 if label else 2)

    def test_until_empty_has_no_grid_limit(self):
        states = [Stock(False, n * 10, 10) for n in range(13, 0, -1)] + [Stock(True, 0, 0)]
        self.assertEqual(self.shop("until_empty", 5, states), (True, 13))

    def test_remaining_two_purchases_until_empty(self):
        states = [Stock(False, 258, 30), Stock(False, 228, 30), Stock(False, 198, 30), Stock(True, 168, 0)]
        self.assertEqual(self.shop("until_empty", 1, states), (True, 3))

    def test_reward_overlay_dismissed_once_before_next_purchase(self):
        rt = FakeRT(FakeUI())
        task = PhedisCoins(rt)
        task._reward_layer = Mock(side_effect=["返回", "返回", None, None])
        task._stock = Mock(return_value=Stock(False, 335, 30))
        self.assertEqual(task._wait_stock(Stock(False, 345, 10)), Stock(False, 335, 30))
        self.assertEqual(rt.clicks, [[480, 520]])

    def test_two_reward_layers_before_stock_check(self):
        rt = FakeRT(FakeUI())
        task = PhedisCoins(rt)
        task._reward_layer = Mock(side_effect=["返回", "返回", "继续", "继续", None, None])
        task._stock = Mock(return_value=Stock(False, 202, 30))
        self.assertEqual(task._wait_stock(Stock(False, 232, 30)), Stock(False, 202, 30))
        self.assertEqual(rt.clicks, [[480, 520], [480, 520]])
        self.assertEqual(task._stock.call_count, 2)

    def test_new_item_overlay_ignores_first_continue_click(self):
        rt = FakeRT(FakeUI())
        task = PhedisCoins(rt)
        task._reward_layer = Mock(side_effect=["返回"] + ["继续"] * 5 + [None, None])
        task._stock = Mock(return_value=Stock(False, 292, 10))
        self.assertEqual(task._wait_stock(Stock(False, 302, 10)), Stock(False, 292, 10))
        self.assertEqual(rt.clicks, [[480, 520]] * 3)
        self.assertEqual(task._stock.call_count, 2)

    def test_reward_title_fallback_and_no_repurchase(self):
        rt = FakeRT(FakeUI())
        task = PhedisCoins(rt)
        task._ocr = Mock(side_effect=lambda _, roi, pattern: (
            [FakeResult(True, "恭喜获得")] if pattern == "^恭喜获得$" else []))
        self.assertIsNone(task._wait_stock(Stock(False, 232, 30)))
        self.assertEqual(rt.clicks, [[480, 520]] * 3)

    def test_coin_prompt_loss_requires_reeling_before_counting(self):
        actions = Mock()
        actions.rt.hit.return_value = True
        fishing = Fishing(actions, "coin")
        for state in (FishingState.STRIKE, FishingState.PULL_LINE, FishingState.FINISH):
            fishing.last_known_state = state
            self.assertEqual(fishing.prompts_ended(), FishingResult.NO_FISH)
        self.assertEqual(fishing.materials, {})
        fishing.last_known_state = FishingState.REEL_IN
        self.assertEqual(fishing.prompts_ended(), FishingResult.SUCCESS)
        self.assertEqual(fishing.materials, {"菲狄斯金币": 1})

    def test_coin_fishing_skips_material_ocr(self):
        class NoFishOCR(FakeRT):
            def recognize(self, node, fields=None):
                if node == "MaaNikki_Daily_OCR":
                    raise AssertionError("钓金币不应读取鱼名和重量")
                return super().recognize(node, fields)

        class Inputs:
            def check(self):
                return True

        rt = NoFishOCR(FakeUI())
        events = []
        actions = type("Actions", (), {"rt": rt, "inputs": Inputs(), "event": events.append})()
        fishing = Fishing(actions, "coin")
        fishing.record_material()
        self.assertEqual(fishing.materials, {"菲狄斯金币": 1})
        self.assertEqual(events[0]["type"], "coin_fished")

        # 金币钓获没有奖励页，按一次交互后直接结束，不等待 30 秒确认。
        rt.keys.clear()
        fishing.skip()
        self.assertEqual(rt.keys, ["interact"])
        self.assertEqual(fishing.materials["菲狄斯金币"], 2)

    def test_coin_fishing_spot_glow_is_hint_not_gate(self):
        class Inputs:
            def check(self):
                return True

        # 白天识别不到绿圈：记录事件但继续抛竿，不能把六个钓点全略过。
        rt = FakeRT(FakeUI(spot=False))
        events = []
        actions = type("Actions", (), {"rt": rt, "inputs": Inputs(), "event": events.append})()
        fishing = Fishing(actions, "coin")
        self.assertTrue(fishing.spot_available())
        self.assertEqual(events[-1], {"type": "coin_fishing_spot", "found": False, "attempt": 1})
        self.assertEqual(rt.ui.asset_calls[-1][0], "PhedisFishingSpotGlow")
        self.assertTrue(any("照常抛竿" in line for line in rt.logs))

        # 识别到光圈时同样继续，并记录 found=True；普通钓鱼不做这个检查。
        rt.ui.spot = True
        events.clear()
        self.assertTrue(fishing.spot_available())
        self.assertTrue(events[-1]["found"])
        self.assertTrue(Fishing(actions, "fish").spot_available())

        # 没光圈也要进入钓鱼能力并抛竿（由有没有鱼判断钓位是否存在）。
        rt.ui.spot = False
        selected = []
        fishing.ability = type("Ability", (), {
            "select": lambda self: selected.append(True) or True,
        })()
        fishing.face_water = lambda heading: None
        fishing.run_casts = lambda limit: selected.append("cast") or True
        self.assertTrue(fishing.run())
        self.assertEqual(selected, [True, "cast"])

    def test_coin_bite_timeout_is_16_seconds(self):
        class Inputs:
            def check(self):
                return True

        actions = type("Actions", (), {"rt": FakeRT(FakeUI()), "inputs": Inputs(),
                                        "event": lambda event: None})()
        self.assertEqual(COIN_BITE_TIMEOUT, 16)
        self.assertEqual(Fishing(actions, "coin").bite_timeout(), 16)
        self.assertEqual(Fishing(actions, "fish").bite_timeout(), 30)

    def test_coin_cast_no_bite_returns_no_fish_after_timeout(self):
        """抛竿后一直停在“等待上钩”，到 16 秒判定无金币并收竿，不中断整条路线。"""
        import time as real_time
        import navigation.fishing as fishing_module

        class Inputs:
            def check(self):
                return True

        # spot=False 让 IconFishingNoFish 检测返回 None，走超时分支而不是无鱼图标。
        rt = FakeRT(FakeUI(spot=False))
        events = []
        actions = type("Actions", (), {"rt": rt, "inputs": Inputs(), "event": events.append})()
        fishing = Fishing(actions, "coin")
        fishing.state = lambda image=None: FishingState.FINISH

        # 假时钟：每次 pause 推进对应的秒数，避免测试真的等 16 秒。
        clock = {"now": real_time.monotonic()}
        original_pause = rt.pause

        def fake_pause(seconds):
            rt.pauses.append(seconds)
            clock["now"] += seconds + 0.01
            return True

        rt.pause = fake_pause
        # 金币超时走墙钟，任务暂停走 task_time；假时钟同时驱动两者。
        original_monotonic = fishing_module.time.monotonic
        original_wall = fishing_module.wall_time.monotonic
        fishing_module.time.monotonic = lambda: clock["now"]
        fishing_module.wall_time.monotonic = lambda: clock["now"]
        self.addCleanup(setattr, rt, "pause", original_pause)
        self.addCleanup(setattr, fishing_module.time, "monotonic", original_monotonic)
        self.addCleanup(setattr, fishing_module.wall_time, "monotonic", original_wall)

        result = fishing.cast()

        self.assertEqual(result, FishingResult.NO_FISH)
        no_bite = [e for e in events if e.get("type") == "coin_fishing_no_bite"]
        self.assertEqual(len(no_bite), 1)
        self.assertEqual(no_bite[0]["timeout"], 16)
        self.assertIn(no_bite[0]["stage"], ("waiting", "prompt"))
        self.assertTrue(any("16 秒未上钩" in line for line in rt.logs))
        # 无鱼分支不抛 NavigationError，也不调用 fail_state（不会触碰 navigation_halted）。
        self.assertFalse(getattr(rt, "navigation_halted", False))

    def test_coin_empty_spot_prompt_exits_immediately_with_right_click(self):
        """抛竿后大喵提示“去了别的地方”：立刻按右键收竿，不等 16 秒。"""
        class Inputs:
            def check(self):
                return True

        rt = FakeRT(FakeUI(spot=False))
        rt.no_fish_prompt = True
        events = []
        actions = type("Actions", (), {"rt": rt, "inputs": Inputs(), "event": events.append})()
        fishing = Fishing(actions, "coin")
        fishing.state = lambda image=None: FishingState.FINISH

        result = fishing.cast()

        self.assertEqual(result, FishingResult.NO_FISH)
        empty = [e for e in events if e.get("type") == "coin_fishing_empty_spot"]
        self.assertEqual(len(empty), 1)
        # 命中提示就收竿，不走 16 秒超时分支。
        self.assertFalse(any(e.get("type") == "coin_fishing_no_bite" for e in events))
        # 收竿用右键（ability_use），不按 Esc；退出事件确认。
        exits = [e for e in events if e.get("type") == "coin_fishing_exit"]
        self.assertTrue(exits)
        self.assertTrue(all(e.get("key") == "ability_use" for e in exits))
        self.assertIn("ability_use", rt.keys)

    def test_shop_approach_faces_north_before_interaction(self):
        doc = json.loads((ROOT / "resource/routes/daily/phedis_coins.json").read_text(encoding="utf-8"))
        points = doc["points"]
        # face 必须是到店后最后一个动作；后面若还有同坐标路点，导航会重新定向，
        # 把角色从正北又转回去（真机反馈“朝向反的”就是这个原因）。
        face = points[-1]
        self.assertEqual(face["action"], "face")
        self.assertEqual(face["params"]["facing_heading"], 0)
        self.assertEqual((face["x"], face["y"]), (3978, 3913))
        self.assertEqual((points[-2]["x"], points[-2]["y"]), (3978, 3913))
        self.assertNotIn("action", points[-2])

    def test_face_water_retries_focus_loss_and_continues(self):
        class Inputs:
            def check(self):
                return True

        rt = FakeRT(FakeUI())
        events = []
        actions = type("Actions", (), {"rt": rt, "inputs": Inputs(), "event": events.append})()
        fishing = Fishing(actions, "coin")

        class Navigator:
            def __init__(self, failures):
                self.calls = 0
                self.failures = failures

            def face_heading(self, heading, tolerance=5):
                self.calls += 1
                if self.calls <= self.failures:
                    raise SceneUnavailable("游戏已恢复前台，重新确认位置和方向。")

        actions.navigator = Navigator(1)
        fishing.face_water(186)
        self.assertEqual(actions.navigator.calls, 2)  # 第一次被打断后重试成功
        self.assertFalse(any("按当前视角" in line for line in rt.logs))

        actions.navigator = Navigator(2)
        fishing.face_water(240)
        self.assertEqual(actions.navigator.calls, 2)  # 两次都失败也继续抛竿
        self.assertTrue(any("按当前视角继续抛竿" in line for line in rt.logs))

    def test_coin_cast_casts_once_and_ignores_constant_finish_prompt(self):
        """“R收竿 ESC取消钓鱼”是抛竿后的常驻提示，不会再触发右键收竿重抛。"""
        import time as real_time
        import navigation.fishing as fishing_module

        class Inputs:
            def check(self):
                return True

        rt = FakeRT(FakeUI(spot=False))
        events = []
        actions = type("Actions", (), {"rt": rt, "inputs": Inputs(), "event": events.append})()
        fishing = Fishing(actions, "coin")
        casts = []
        original_switch = fishing.switch_fishing

        def fake_switch():
            casts.append(1)
            original_switch()

        fishing.switch_fishing = fake_switch
        fishing.state = lambda image=None: FishingState.FINISH
        clock = {"now": real_time.monotonic()}
        original_pause = rt.pause

        def fake_pause(seconds):
            rt.pauses.append(seconds)
            clock["now"] += seconds + 0.01
            return True

        rt.pause = fake_pause
        original_monotonic = fishing_module.time.monotonic
        original_wall = fishing_module.wall_time.monotonic
        fishing_module.time.monotonic = lambda: clock["now"]
        fishing_module.wall_time.monotonic = lambda: clock["now"]
        self.addCleanup(setattr, rt, "pause", original_pause)
        self.addCleanup(setattr, fishing_module.time, "monotonic", original_monotonic)
        self.addCleanup(setattr, fishing_module.wall_time, "monotonic", original_wall)

        result = fishing.cast()

        self.assertEqual(result, FishingResult.NO_FISH)
        # 进点抛一次；16 秒无鱼后右键收竿退出。中间不再因常驻提示重抛。
        self.assertEqual(casts[0], 1)  # 第一次是抛竿
        self.assertGreaterEqual(len(casts), 2)
        self.assertFalse(any(e.get("type") == "coin_fishing_stale_prompt" for e in events))
        no_bite = [e for e in events if e.get("type") == "coin_fishing_no_bite"]
        self.assertEqual(len(no_bite), 1)

    def test_coin_unknown_prompt_does_not_time_out_early(self):
        """抛竿后一直 UNKNOWN 也不能在 5 秒提前判无鱼，要等满 16 秒。"""
        import time as real_time
        import navigation.fishing as fishing_module

        class Inputs:
            def check(self):
                return True

        rt = FakeRT(FakeUI(spot=False))
        events = []
        actions = type("Actions", (), {"rt": rt, "inputs": Inputs(), "event": events.append})()
        fishing = Fishing(actions, "coin")
        fishing.wait_main = lambda gap, strict=True: None
        fishing.state = lambda image=None: FishingState.UNKNOWN
        clock = {"now": real_time.monotonic()}
        original_pause = rt.pause

        def fake_pause(seconds):
            rt.pauses.append(seconds)
            clock["now"] += seconds + 0.01
            return True

        rt.pause = fake_pause
        original_monotonic = fishing_module.time.monotonic
        original_wall = fishing_module.wall_time.monotonic
        fishing_module.time.monotonic = lambda: clock["now"]
        fishing_module.wall_time.monotonic = lambda: clock["now"]
        self.addCleanup(setattr, rt, "pause", original_pause)
        self.addCleanup(setattr, fishing_module.time, "monotonic", original_monotonic)
        self.addCleanup(setattr, fishing_module.wall_time, "monotonic", original_wall)

        fishing.cast()

        no_bite = [e for e in events if e.get("type") == "coin_fishing_no_bite"]
        self.assertEqual(len(no_bite), 1)
        self.assertEqual(no_bite[0]["stage"], "waiting")
        self.assertEqual(no_bite[0]["timeout"], 16)

    def test_coin_timeout_uses_wall_clock_not_pausable_task_time(self):
        """窗口失焦/hung 让 task_time 冻结时，金币 16 秒仍按真实经过时间到点收竿。"""
        import navigation.fishing as fishing_module

        class Inputs:
            def check(self):
                return True

        # 墙钟正常推进；task_time 恒定落后 30 秒（模拟暂停累积的 paused_seconds）。
        # 金币若误用 task_time，16 秒会被拖到 46 秒；用墙钟则 16 秒到点。
        wall = {"now": 0.0}
        task_lag = 30
        fired_at = {}

        def record(event, *args, **kwargs):
            # 兼容 event(dict) 与 event(type, **fields) 两种调用形式。
            if not isinstance(event, dict):
                event = {"type": event, **kwargs}
            if event.get("type") == "coin_fishing_no_bite" and "wall" not in fired_at:
                fired_at["wall"] = wall["now"]
            events.append(event)

        rt = FakeRT(FakeUI(spot=False))
        events = []
        actions = type("Actions", (), {"rt": rt, "inputs": Inputs()})()
        actions.event = record  # 实例属性，避免被当作方法绑定 self
        fishing = Fishing(actions, "coin")
        fishing.wait_main = lambda gap, strict=True: None
        fishing.state = lambda image=None: FishingState.UNKNOWN

        original_pause = rt.pause

        def fake_pause(seconds):
            rt.pauses.append(seconds)
            wall["now"] += seconds + 0.01
            return True

        rt.pause = fake_pause
        original_monotonic = fishing_module.time.monotonic
        original_wall = fishing_module.wall_time
        fishing_module.time.monotonic = lambda: wall["now"] - task_lag  # 任务时钟落后
        # 只替换 fishing 模块看到的墙钟对象，不动标准 time 模块本身。
        fishing_module.wall_time = type("Wall", (), {"monotonic": staticmethod(lambda: wall["now"])})()
        self.addCleanup(setattr, rt, "pause", original_pause)
        self.addCleanup(setattr, fishing_module.time, "monotonic", original_monotonic)
        self.addCleanup(setattr, fishing_module, "wall_time", original_wall)

        fishing.cast()

        no_bite = [e for e in events if e.get("type") == "coin_fishing_no_bite"]
        self.assertEqual(len(no_bite), 1)
        self.assertEqual(no_bite[0]["stage"], "waiting")
        self.assertEqual(no_bite[0]["timeout"], 16)
        # 关键回归点：任务时钟落后 30 秒时，仍在墙钟约 16 秒判定无鱼，
        # 而不是被落后的任务时钟拖成 46 秒。
        self.assertIn("wall", fired_at)
        self.assertGreaterEqual(fired_at["wall"], 16)
        self.assertLess(fired_at["wall"], 20)

    def test_blank_reward_text_is_not_a_coin_catch(self):
        actions = Mock()
        actions.rt.ui.asset.return_value = None
        for text in ("点击空白", "空白区域继续"):
            actions.rt.ui.text.return_value = text
            self.assertEqual(Fishing(actions, "coin").state(), FishingState.UNKNOWN)
            self.assertEqual(Fishing(actions, "home").state(), FishingState.SKIP)

    def test_coin_repeated_strikes_use_right_click_exit(self):
        actions = Mock()
        actions.rt.stopped = False
        actions.rt.ui.asset.return_value = None
        fishing = Fishing(actions, "coin")
        fishing.state = Mock(return_value=FishingState.STRIKE)
        fishing._coin_prompt_hit = Mock(return_value=False)
        fishing.exit_coin_fishing = Mock(return_value=True)
        fishing._cancel_active_fishing = Mock()
        self.assertEqual(fishing.cast(), FishingResult.NO_FISH)
        fishing.exit_coin_fishing.assert_called_once()
        fishing._cancel_active_fishing.assert_not_called()

    def test_coin_exit_does_not_recast_behind_overlay(self):
        actions = Mock()
        actions.rt.stopped = False
        actions.rt.hit.return_value = False
        fishing = Fishing(actions, "coin")
        fishing.switch_fishing = Mock()
        fishing.state = Mock(return_value=FishingState.UNKNOWN)
        with patch("navigation.fishing.time.monotonic", side_effect=[0, 4]):
            self.assertFalse(fishing.exit_coin_fishing())
        fishing.switch_fishing.assert_called_once()

    def test_coin_exit_uses_right_click_not_escape(self):
        """金币钓位收竿退出只用右键（ability_use），不按 Esc 弹确认框。"""
        class Inputs:
            def check(self):
                return True

        rt = FakeRT(FakeUI())
        events = []
        actions = type("Actions", (), {"rt": rt, "inputs": Inputs(), "event": events.append})()
        fishing = Fishing(actions, "coin")
        checks = []

        def fake_hit(node):
            checks.append(node)
            return len(checks) > 1  # 第一次未回主界面，收竿后确认已回

        rt.hit = fake_hit
        self.assertTrue(fishing.exit_coin_fishing())
        self.assertNotIn("menu", rt.keys)
        exit_events = [e for e in events if e.get("type") == "coin_fishing_exit"]
        self.assertEqual(len(exit_events), 1)
        self.assertEqual(exit_events[0]["key"], "ability_use")


    def test_fixed_wait_batches_long_wait_within_input_limit(self):
        """金灯 16 秒固定等待必须分批（单次 inputs.wait 上限 8 秒），否则真机中断。"""
        from navigation.daily_route import RouteActions
        from navigation.models import NavigationError
        from types import SimpleNamespace

        class WaitInputs:
            def __init__(self):
                self.calls = []

            def check(self):
                return True

            def wait(self, seconds):
                # 复刻 ForegroundInput.wait 的 0~8 秒硬限制。
                if not 0 <= seconds <= 8:
                    raise NavigationError("动作等待时间超出限制。")
                self.calls.append(seconds)

        class WaitRT:
            stopped = False
            ui = SimpleNamespace(revived=False)

            def main(self, event=None):
                return True

        events = []
        actions = RouteActions.__new__(RouteActions)
        actions.inputs = WaitInputs()
        actions.rt = WaitRT()
        actions.navigator = SimpleNamespace(current_index=3)
        actions.event = events.append
        actions.executor = "navigation"
        actions.quota = None
        actions.count = 0
        actions.successes = 0
        actions.attempts = 0
        point = SimpleNamespace(action="wait", params={"seconds": 16, "fixed_wait": True})
        self.assertEqual(RouteActions.__call__(actions, point), "continue")
        self.assertEqual(actions.inputs.calls, [8.0, 8.0])
        self.assertTrue(all(abs(s - 8) < 1e-9 for s in actions.inputs.calls))

        # 非整批秒数也覆盖：10 秒 -> 8 + 2。
        actions.inputs.calls.clear()
        point = SimpleNamespace(action="wait", params={"seconds": 10, "fixed_wait": True})
        RouteActions.__call__(actions, point)
        self.assertEqual(actions.inputs.calls, [8.0, 2.0])


if __name__ == "__main__":
    unittest.main()
