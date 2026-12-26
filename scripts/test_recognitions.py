"""Offline unit tests for custom recognitions (crown, daily, shop).

Run with:
    python -B scripts/test_recognitions.py
    python -m unittest scripts/test_recognitions.py
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
AGENT_DIR = ROOT / "agent"
for _p in (str(SCRIPTS_DIR), str(AGENT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _test_env import configure_maafw_env

configure_maafw_env(ROOT)

from recognition.crown import CrownReadyRecognition
from recognition.daily import DailyTabReadyRecognition, _tab_highlight_metrics
from recognition.shop import (
    ShopQuietReadyRecognition,
    ShopTabSelectedRecognition,
    _mean_luma_bgr,
)


def _rec_result(
    *,
    hit: bool = True,
    box: list[int] | None = None,
    text: str | None = None,
    items: list[tuple[str, list[int] | None]] | None = None,
):
    filtered = None
    best = None
    if items is not None:
        filtered = [SimpleNamespace(text=t, box=b) for t, b in items]
        best = filtered[0] if filtered else None
    elif text is not None:
        best = SimpleNamespace(text=text, box=box)
        filtered = [best]
    return SimpleNamespace(hit=hit, box=box, text=text, best_result=best, filtered_results=filtered)


class _StubContext:
    def __init__(self, responses: dict[str, object]):
        self.responses = dict(responses)
        self.calls: list[str] = []

    def run_recognition(self, node: str, image):
        self.calls.append(node)
        value = self.responses.get(node)
        return value(image) if callable(value) else value


def _make_argv(image, param: dict | str | None = None, node_name: str = "TestNode"):
    if isinstance(param, dict):
        param_text = json.dumps(param, ensure_ascii=False)
    else:
        param_text = param or ""
    return SimpleNamespace(
        image=image,
        custom_recognition_param=param_text,
        node_name=node_name,
        task_detail=SimpleNamespace(task_id=0),
    )


class CrownReadyRecognitionTests(unittest.TestCase):
    def setUp(self):
        self.rec = CrownReadyRecognition()
        self.frame = np.zeros((720, 1280, 3), dtype=np.uint8)

    def test_empty_or_none_image_returns_none(self):
        ctx = _StubContext({})
        self.assertIsNone(self.rec.analyze(ctx, _make_argv(None)))
        self.assertIsNone(self.rec.analyze(ctx, _make_argv(np.empty((0, 0, 3), dtype=np.uint8))))
        self.assertEqual(ctx.calls, [])

    def test_report_popup_blocks_before_summit_check(self):
        ctx = _StubContext(
            {
                "MaaNikki_Crown_PopupTitleOCR": _rec_result(
                    hit=True, items=[("巅峰赛速报", [490, 160, 120, 30])]
                ),
                "MaaNikki_Crown_HeaderTitleOCR": _rec_result(
                    hit=True, items=[("奇迹之冠巅峰赛", [100, 100, 150, 40])]
                ),
            }
        )
        res = self.rec.analyze(ctx, _make_argv(self.frame))
        self.assertIsNotNone(res)
        self.assertIsNone(res.box)
        self.assertEqual(res.detail, {"blocking": "MaaNikki_Crown_ReportTitle"})
        self.assertEqual(ctx.calls, ["MaaNikki_Crown_PopupTitleOCR"])

    def test_entry_reward_popup_blocks_before_summit_check(self):
        ctx = _StubContext(
            {
                "MaaNikki_Crown_PopupTitleOCR": _rec_result(
                    hit=True, items=[("恭喜获得", [500, 170, 110, 30])]
                ),
                "MaaNikki_Crown_HeaderTitleOCR": _rec_result(
                    hit=True, items=[("奇迹之冠巅峰赛", [100, 100, 150, 40])]
                ),
            }
        )
        res = self.rec.analyze(ctx, _make_argv(self.frame))
        self.assertIsNotNone(res)
        self.assertIsNone(res.box)
        self.assertEqual(res.detail, {"blocking": "MaaNikki_Crown_EntryRewardTitle"})
        self.assertEqual(ctx.calls, ["MaaNikki_Crown_PopupTitleOCR"])

    def test_match_title_rejects_even_if_summit_feature_visible(self):
        ctx = _StubContext(
            {
                "MaaNikki_Crown_PopupTitleOCR": _rec_result(hit=False),
                "MaaNikki_Crown_HeaderTitleOCR": _rec_result(
                    hit=True,
                    items=[
                        ("奇迹之冠搭配赛", [80, 95, 160, 40]),
                        ("奇迹之冠巅峰赛", [260, 95, 160, 40]),
                    ],
                ),
                "MaaNikki_Crown_SummitLegacyFeature": _rec_result(hit=True, box=[200, 200, 60, 60]),
            }
        )
        self.assertIsNone(self.rec.analyze(ctx, _make_argv(self.frame)))
        self.assertNotIn("MaaNikki_Crown_SummitLegacyFeature", ctx.calls)

    def test_summit_feature_passes_when_clear(self):
        ctx = _StubContext(
            {
                "MaaNikki_Crown_PopupTitleOCR": _rec_result(hit=False),
                "MaaNikki_Crown_HeaderTitleOCR": _rec_result(
                    hit=True, items=[("奇迹之冠巅峰赛", [310, 140, 80, 44])]
                ),
            }
        )
        res = self.rec.analyze(ctx, _make_argv(self.frame))
        self.assertIsNotNone(res)
        self.assertEqual(res.box, [310, 140, 80, 44])
        self.assertEqual(res.detail, {"page": "summit", "entry_popup": False})
        self.assertEqual(
            ctx.calls,
            ["MaaNikki_Crown_PopupTitleOCR", "MaaNikki_Crown_HeaderTitleOCR"],
        )

    def test_missing_summit_feature_returns_none(self):
        ctx = _StubContext(
            {
                "MaaNikki_Crown_PopupTitleOCR": _rec_result(hit=False),
                "MaaNikki_Crown_HeaderTitleOCR": _rec_result(hit=False),
                "MaaNikki_Crown_SummitLegacyFeature": _rec_result(hit=False),
            }
        )
        self.assertIsNone(self.rec.analyze(ctx, _make_argv(self.frame)))



class DailyTabReadyRecognitionTests(unittest.TestCase):
    def setUp(self):
        self.rec = DailyTabReadyRecognition()
        self.zhaoxi_box = [420, 22, 110, 26]
        self.xinghai_box = [620, 22, 110, 26]

    @staticmethod
    def _paint_plate(frame: np.ndarray, box: list[int], bgr: tuple[int, int, int]) -> None:
        h, w = frame.shape[:2]
        bx, by, bw, bh = box
        x0 = max(0, bx - 44)
        x1 = min(w, bx + bw + 28)
        y0 = max(0, min(6, by - 14))
        y1 = min(h, max(by + bh + 18, 64))
        frame[y0:y1, x0:x1] = bgr

    def _frame_with_tabs(
        self,
        zhaoxi_bgr: tuple[int, int, int],
        xinghai_bgr: tuple[int, int, int],
    ) -> np.ndarray:
        frame = np.full((720, 1280, 3), (45, 45, 50), dtype=np.uint8)
        self._paint_plate(frame, self.zhaoxi_box, zhaoxi_bgr)
        self._paint_plate(frame, self.xinghai_box, xinghai_bgr)
        return frame

    def test_tab_highlight_metrics_gold_vs_dark_and_empty(self):
        empty = np.zeros((10, 10, 3), dtype=np.uint8)
        self.assertEqual(_tab_highlight_metrics(empty, [200, 200, 10, 10]), (0.0, 0.0))

        # Warm-gold plate: BGR=(80, 175, 225) -> HSV H~22, S~164, V~225
        frame = self._frame_with_tabs((80, 175, 225), (45, 45, 50))
        z_luma, z_gold = _tab_highlight_metrics(frame, self.zhaoxi_box)
        x_luma, x_gold = _tab_highlight_metrics(frame, self.xinghai_box)
        self.assertGreater(z_luma, 160.0)
        self.assertGreater(z_gold, 0.8)
        self.assertLess(x_luma, 70.0)
        self.assertLess(x_gold, 0.05)

    def test_invalid_tab_or_empty_image_returns_none(self):
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        ctx = _StubContext({})
        self.assertIsNone(self.rec.analyze(ctx, _make_argv(None, {"tab": "zhaoxi"})))
        self.assertIsNone(self.rec.analyze(ctx, _make_argv(frame, {"tab": "invalid"})))
        self.assertIsNone(self.rec.analyze(ctx, _make_argv(frame, {})))

    def test_missing_tab_ocr_returns_none(self):
        frame = self._frame_with_tabs((80, 175, 225), (45, 45, 50))
        ctx = _StubContext(
            {
                "MaaNikki_Daily_TopTabs": _rec_result(
                    hit=True, items=[("朝夕心愿", self.zhaoxi_box)]
                ),
            }
        )
        self.assertIsNone(self.rec.analyze(ctx, _make_argv(frame, {"tab": "zhaoxi"})))

    def test_non_daily_dark_frame_short_circuits_with_zero_ocr(self):
        dark_frame = np.full((720, 1280, 3), (40, 40, 45), dtype=np.uint8)
        ctx = _StubContext({})
        self.assertIsNone(self.rec.analyze(ctx, _make_argv(dark_frame, {"tab": "zhaoxi"})))
        self.assertEqual(ctx.calls, [])

    def test_zhaoxi_and_xinghai_highlight_selection(self):
        gold = (80, 175, 225)
        dark = (45, 45, 50)
        ctx = _StubContext(
            {
                "MaaNikki_Daily_TopTabs": _rec_result(
                    hit=True,
                    items=[
                        ("朝夕心愿", self.zhaoxi_box),
                        ("星海拾光", self.xinghai_box),
                    ],
                ),
            }
        )

        z_frame = self._frame_with_tabs(gold, dark)
        res_z = self.rec.analyze(ctx, _make_argv(z_frame, {"tab": "zhaoxi"}))
        self.assertEqual(res_z.box, self.zhaoxi_box)
        self.assertTrue(res_z.detail["selected"])
        self.assertEqual(ctx.calls, ["MaaNikki_Daily_TopTabs"])

        res_x_wrong = self.rec.analyze(ctx, _make_argv(z_frame, {"tab": "xinghai"}))
        self.assertIsNone(res_x_wrong.box)
        self.assertFalse(res_x_wrong.detail["selected"])

        x_frame = self._frame_with_tabs(dark, gold)
        res_x = self.rec.analyze(ctx, _make_argv(x_frame, {"tab": "xinghai"}))
        self.assertEqual(res_x.box, self.xinghai_box)
        self.assertTrue(res_x.detail["selected"])

        res_z_wrong = self.rec.analyze(ctx, _make_argv(x_frame, {"tab": "zhaoxi"}))
        self.assertIsNone(res_z_wrong.box)
        self.assertFalse(res_z_wrong.detail["selected"])

    def test_occluded_title_allows_bright_gold_plate_but_rejects_dimmed_plate(self):
        ctx = _StubContext(
            {
                "MaaNikki_Daily_InspirationTitle": _rec_result(hit=False),
                "MaaNikki_Daily_TopTabs": _rec_result(
                    hit=True,
                    items=[
                        ("朝夕心愿", self.zhaoxi_box),
                        ("星海拾光", self.xinghai_box),
                    ],
                ),
            }
        )
        # Bright gold plate (V=210 >= 120): allowed even without top-left title.
        bright_frame = self._frame_with_tabs((70, 165, 210), (45, 45, 50))
        res_ok = self.rec.analyze(ctx, _make_argv(bright_frame, {"tab": "zhaoxi"}))
        self.assertEqual(res_ok.box, self.zhaoxi_box)
        self.assertTrue(res_ok.detail["selected"])
        self.assertFalse(res_ok.detail["title_hit"])

        # Dimmed overlay plate (V=105 < 120): short-circuited before OCR as non-bright gold.
        dimmed_frame = self._frame_with_tabs((35, 82, 105), (20, 20, 22))
        res_bad = self.rec.analyze(ctx, _make_argv(dimmed_frame, {"tab": "zhaoxi"}))
        self.assertTrue(res_bad is None or (res_bad.box is None and not res_bad.detail["selected"]))


class ShopRecognitionsTests(unittest.TestCase):
    def test_mean_luma_bgr(self):
        self.assertEqual(_mean_luma_bgr(None), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(_mean_luma_bgr(np.empty((0, 0, 3), dtype=np.uint8)), (0.0, 0.0, 0.0, 0.0))
        patch = np.full((10, 10, 3), (100, 150, 200), dtype=np.uint8)
        luma, b, g, r = _mean_luma_bgr(patch)
        self.assertAlmostEqual(b, 100.0)
        self.assertAlmostEqual(g, 150.0)
        self.assertAlmostEqual(r, 200.0)
        self.assertAlmostEqual(luma, 0.114 * 100 + 0.587 * 150 + 0.299 * 200, places=4)

    def test_shop_tab_selected_bounds_and_gold_edge(self):
        rec = ShopTabSelectedRecognition()
        tab_node = "MaaNikki_Shop_ResonanceTab"
        frame = np.full((720, 1280, 3), (110, 115, 120), dtype=np.uint8)

        # Missing image / missing param / page not ready -> None
        self.assertIsNone(rec.analyze(_StubContext({}), _make_argv(None, {"tab_node": tab_node})))
        self.assertIsNone(rec.analyze(_StubContext({}), _make_argv(frame, {})))
        self.assertIsNone(
            rec.analyze(
                _StubContext({"MaaNikki_Shop_PageReady": _rec_result(hit=False)}),
                _make_argv(frame, {"tab_node": tab_node}),
            )
        )

        # Left rail out-of-bounds (bx + bw > 138) -> None
        ctx_oob = _StubContext(
            {
                "MaaNikki_Shop_PageReady": _rec_result(hit=True),
                tab_node: _rec_result(hit=True, box=[60, 200, 90, 26]),
            }
        )
        self.assertIsNone(rec.analyze(ctx_oob, _make_argv(frame, {"tab_node": tab_node})))

        # Unselected dark sidebar -> box=None, selected=False
        tab_box = [20, 200, 90, 28]
        ctx_ok = _StubContext(
            {
                "MaaNikki_Shop_PageReady": _rec_result(hit=True),
                tab_node: _rec_result(hit=True, box=tab_box),
            }
        )
        res_dark = rec.analyze(ctx_ok, _make_argv(frame, {"tab_node": tab_node}))
        self.assertIsNotNone(res_dark)
        self.assertIsNone(res_dark.box)
        self.assertFalse(res_dark.detail["selected"])

        # Bright neutral white edge (R-B = 0 < 45) -> still rejected
        white_frame = frame.copy()
        white_frame[192:238, 116:131] = (230, 230, 230)
        res_white = rec.analyze(ctx_ok, _make_argv(white_frame, {"tab_node": tab_node}))
        self.assertIsNone(res_white.box)
        self.assertFalse(res_white.detail["selected"])

        # Luminous warm-gold right edge (luma~201, R=240, R-B=110) -> passes
        gold_frame = frame.copy()
        gold_frame[192:238, 116:131] = (130, 195, 240)
        res_gold = rec.analyze(ctx_ok, _make_argv(gold_frame, {"tab_node": tab_node}))
        self.assertEqual(res_gold.box, tab_box)
        self.assertEqual(res_gold.detail["tab"], tab_node)
        self.assertGreaterEqual(res_gold.detail["edge_luma"], 165.0)

    def _make_quiet_frame(
        self,
        *,
        surge_bgr: tuple[int, int, int],
        quiet_bgr: tuple[int, int, int],
        surge_box: list[int],
        quiet_box: list[int],
    ) -> np.ndarray:
        frame = np.full((720, 1280, 3), (80, 80, 80), dtype=np.uint8)
        for box, bgr in ((surge_box, surge_bgr), (quiet_box, quiet_bgr)):
            _x, y, _w, h = box
            frame[max(85, y - 52) : min(720, y + h + 4), 145:262] = bgr
        return frame

    def test_shop_quiet_ready_triple_lock_checks(self):
        rec = ShopQuietReadyRecognition()
        surge_box = [155, 190, 95, 24]
        quiet_box = [155, 340, 95, 24]
        quiet_selected_frame = self._make_quiet_frame(
            surge_bgr=(110, 110, 110),
            quiet_bgr=(190, 195, 200),
            surge_box=surge_box,
            quiet_box=quiet_box,
        )
        surge_selected_frame = self._make_quiet_frame(
            surge_bgr=(195, 195, 200),
            quiet_bgr=(110, 110, 110),
            surge_box=surge_box,
            quiet_box=quiet_box,
        )

        # Geometry inversion (quiet_y <= surge_y + 25) -> None
        ctx_bad_geom = _StubContext(
            {
                "MaaNikki_Shop_PageReady": _rec_result(hit=True),
                "MaaNikki_Shop_ResonanceSubTabs": _rec_result(
                    hit=True,
                    items=[
                        ("澎湃浪花兑换", [155, 200, 95, 24]),
                        ("静谧水滴兑换", [155, 220, 95, 24]),
                    ],
                ),
            }
        )
        self.assertIsNone(rec.analyze(ctx_bad_geom, _make_argv(quiet_selected_frame)))

        # Photometric flip (Surge brighter than Quiet) -> rejected before content checks
        ctx_base = {
            "MaaNikki_Shop_PageReady": _rec_result(hit=True),
            "MaaNikki_Shop_ResonanceSubTabs": _rec_result(
                hit=True,
                items=[
                    ("澎湃浪花兑换", surge_box),
                    ("静谧水滴兑换", quiet_box),
                ],
            ),
            "MaaNikki_Shop_QuietGridScan": _rec_result(
                hit=True,
                items=[("闪亮泡泡", [340, 200, 90, 24])],
            ),
        }
        ctx_flip = _StubContext(ctx_base)
        res_flip = rec.analyze(ctx_flip, _make_argv(surge_selected_frame))
        self.assertIsNone(res_flip.box)
        self.assertFalse(res_flip.detail["selected"])
        self.assertNotIn("MaaNikki_Shop_QuietGridScan", ctx_flip.calls)

        # SurgeOnlyItems blocks even when card photometry matches Quiet
        ctx_surge_only = _StubContext(
            {
                **ctx_base,
                "MaaNikki_Shop_QuietGridScan": _rec_result(
                    hit=True,
                    items=[
                        ("闪亮泡泡", [340, 200, 90, 24]),
                        ("慢慢恢复花露", [480, 200, 110, 24]),
                    ],
                ),
            }
        )
        res_blocked = rec.analyze(ctx_surge_only, _make_argv(quiet_selected_frame))
        self.assertIsNone(res_blocked.box)
        self.assertEqual(res_blocked.detail, {"selected": False, "blocking": "surge_only_items"})

        # Missing QuietGridAnchor rejects
        ctx_no_anchor = _StubContext(
            {
                **ctx_base,
                "MaaNikki_Shop_QuietGridScan": _rec_result(
                    hit=True, items=[("无关文本", [340, 200, 90, 24])]
                ),
            }
        )
        res_missing = rec.analyze(ctx_no_anchor, _make_argv(quiet_selected_frame))
        self.assertIsNone(res_missing.box)
        self.assertEqual(res_missing.detail, {"selected": False, "missing": "quiet_grid_anchor"})

        # All triple-lock checks pass -> returns Quiet box using only 3 recognition calls
        ctx_pass = _StubContext(ctx_base)
        res_pass = rec.analyze(ctx_pass, _make_argv(quiet_selected_frame))
        self.assertEqual(res_pass.box, quiet_box)
        self.assertTrue(res_pass.detail["selected"])
        self.assertGreaterEqual(res_pass.detail["body_diff"], 12.0)
        self.assertGreaterEqual(res_pass.detail["label_diff"], 18.0)
        self.assertEqual(
            ctx_pass.calls,
            [
                "MaaNikki_Shop_PageReady",
                "MaaNikki_Shop_ResonanceSubTabs",
                "MaaNikki_Shop_QuietGridScan",
            ],
        )


if __name__ == "__main__":
    unittest.main()
