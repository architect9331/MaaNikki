"""Daily Inspiration (每日灵感) tab state recognizer for the v3.0 unified daily UI.

Starting in v3.0, 朝夕心愿 and 星海拾光 share the unified 每日灵感 screen with top
tabs (`Q [朝夕心愿] [星海拾光] E`) and a sliding score indicator along the right-side
vertical reward track. This recognizer anchors on live OCR boxes for the page title
and both tab labels, then compares their warm-gold active highlight contrast on the
same frame so tab detection never depends on theme-specific templates.
"""
from __future__ import annotations

import re
import cv2
import numpy as np

from maa.custom_recognition import CustomRecognition
from client_config import parse_custom_param
from registration import agent_recognition


_RE_ZHAOXI = re.compile(r"朝夕心愿")
_RE_XINGHAI = re.compile(r"星海拾光")
# Bounding box of any _tab_highlight_metrics patch derived from ZhaoxiTab [460,5,190,62]
# or XinghaiTab [625,5,190,62]: x in [416, 843], y in [0, 85].
_TAB_BAR_X0 = 416
_TAB_BAR_X1 = 843
_TAB_BAR_Y0 = 0
_TAB_BAR_Y1 = 85
# Minimum patch area in _tab_highlight_metrics is >= 72*58 = 4,176 px; achieving
# gold_diff >= 0.25 mathematically requires >= 1,044 warm-gold pixels inside the bar.
# 500 provides >2x safety margin while short-circuiting non-Daily frames with 0 OCRs.
_MIN_GOLD_PIXELS = 500


def _unpack_box(box) -> list[int] | None:
    if box is None:
        return None
    # MaaFramework Rect is iterable but does not implement len().
    try:
        coords = [int(v) for v in box]
    except (TypeError, ValueError):
        return None
    return coords[:4] if len(coords) >= 4 else None


def _ocr_items(result) -> list:
    if not result or not result.hit:
        return []
    items = list(getattr(result, "filtered_results", None) or [])
    if not items:
        best = getattr(result, "best_result", None)
        if best is not None:
            items = [best]
        elif getattr(result, "text", None) is not None:
            items = [result]
    return [item for item in items if item is not None]


def _tab_highlight_metrics(
    image: np.ndarray,
    box: list[int],
    *,
    bar_hsv: np.ndarray | None = None,
    bar_gold: np.ndarray | None = None,
    bar_origin: tuple[int, int] = (_TAB_BAR_X0, _TAB_BAR_Y0),
) -> tuple[float, float]:
    """Return (mean_luma, gold_ratio) over the tab plate surrounding an OCR label."""
    h, w = image.shape[:2]
    bx, by, bw, bh = [int(v) for v in box]
    x0 = max(0, bx - 44)
    x1 = min(w, bx + bw + 28)
    y0 = max(0, min(6, by - 14))
    y1 = min(h, max(by + bh + 18, 64))
    if y1 <= y0 or x1 <= x0:
        return 0.0, 0.0
    if bar_hsv is not None and bar_gold is not None:
        ox, oy = bar_origin
        bh_bar, bw_bar = bar_hsv.shape[:2]
        if x0 >= ox and y0 >= oy and x1 <= ox + bw_bar and y1 <= oy + bh_bar:
            sub_v = bar_hsv[y0 - oy:y1 - oy, x0 - ox:x1 - ox, 2]
            sub_gold = bar_gold[y0 - oy:y1 - oy, x0 - ox:x1 - ox]
            if sub_v.size == 0:
                return 0.0, 0.0
            return float(sub_v.mean()), float((sub_gold > 0).mean())
    patch = image[y0:y1, x0:x1]
    if patch is None or patch.size == 0:
        return 0.0, 0.0
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    mean_v = float(hsv[:, :, 2].mean())
    gold_mask = cv2.inRange(hsv, (10, 38, 125), (36, 255, 255))
    gold_ratio = float((gold_mask > 0).mean())
    return mean_v, gold_ratio


@agent_recognition("nikki.daily_tab_ready")
class DailyTabReadyRecognition(CustomRecognition):
    """Confirm 每日灵感 is open with the requested tab (zhaoxi or xinghai) active."""

    def analyze(self, context, argv):
        image = argv.image
        if image is None or image.size == 0:
            return None
        try:
            param = parse_custom_param(getattr(argv, "custom_recognition_param", None))
        except (ValueError, TypeError):
            param = {}
        tab = param.get("tab")
        if tab not in ("zhaoxi", "xinghai"):
            return None

        # Low-cost photometric pre-check: an active tab always renders a luminous
        # warm-gold plate in the top-center bar. Skip all OCR calls on unrelated
        # pages (calendar, main world, loading screens, menus) lacking gold pixels.
        h, w = image.shape[:2]
        bar_x0 = max(0, min(w, _TAB_BAR_X0))
        bar_x1 = max(bar_x0, min(w, _TAB_BAR_X1))
        bar_y0 = max(0, min(h, _TAB_BAR_Y0))
        bar_y1 = max(bar_y0, min(h, _TAB_BAR_Y1))
        if bar_x1 <= bar_x0 or bar_y1 <= bar_y0:
            return None
        bar_patch = image[bar_y0:bar_y1, bar_x0:bar_x1]
        bar_hsv = cv2.cvtColor(bar_patch, cv2.COLOR_BGR2HSV)
        bar_gold = cv2.inRange(bar_hsv, (10, 38, 125), (36, 255, 255))
        if cv2.countNonZero(bar_gold) < _MIN_GOLD_PIXELS:
            return None

        # Single merged OCR across both adjacent top-center tabs [460, 5, 355, 62].
        tabs_res = context.run_recognition("MaaNikki_Daily_TopTabs", image)
        zhaoxi_box = None
        xinghai_box = None
        merged_single_box = False
        for item in _ocr_items(tabs_res):
            text = str(getattr(item, "text", "") or "")
            box = _unpack_box(getattr(item, "box", None))
            if box is None:
                continue
            has_z = bool(_RE_ZHAOXI.search(text))
            has_x = bool(_RE_XINGHAI.search(text))
            if has_z and has_x:
                merged_single_box = True
                break
            if has_z and zhaoxi_box is None:
                zhaoxi_box = box
            if has_x and xinghai_box is None:
                xinghai_box = box

        if merged_single_box:
            # Rare fallback if OCR merges both adjacent labels into one wide box.
            zhaoxi = context.run_recognition("MaaNikki_Daily_ZhaoxiTab", image)
            xinghai = context.run_recognition("MaaNikki_Daily_XinghaiTab", image)
            zhaoxi_box = _unpack_box(getattr(zhaoxi, "box", None)) if zhaoxi and zhaoxi.hit else None
            xinghai_box = _unpack_box(getattr(xinghai, "box", None)) if xinghai and xinghai.hit else None
            if zhaoxi_box is None or xinghai_box is None:
                return None
        elif zhaoxi_box is None or xinghai_box is None:
            return None

        z_luma, z_gold = _tab_highlight_metrics(
            image, zhaoxi_box, bar_hsv=bar_hsv, bar_gold=bar_gold, bar_origin=(bar_x0, bar_y0),
        )
        x_luma, x_gold = _tab_highlight_metrics(
            image, xinghai_box, bar_hsv=bar_hsv, bar_gold=bar_gold, bar_origin=(bar_x0, bar_y0),
        )

        if tab == "zhaoxi":
            target_box = zhaoxi_box
            target_luma, other_luma = z_luma, x_luma
            target_gold, other_gold = z_gold, x_gold
        else:
            target_box = xinghai_box
            target_luma, other_luma = x_luma, z_luma
            target_gold, other_gold = x_gold, z_gold

        luma_diff = target_luma - other_luma
        gold_diff = target_gold - other_gold

        # Active tab renders a luminous warm-gold plate (meanV ~160-180, gold_ratio ~0.6-0.75)
        # while the inactive tab sits over the dark top bar (meanV ~50-60, gold_ratio ~0.0-0.08).
        # Top-left FPS overlays (e.g. RTSS/Afterburner) can occlude the top-left 每日灵感 title;
        # when both top-center tabs match with an un-dimmed bright gold plate (target_luma >= 120),
        # confirm the page without requiring an extra corner-title OCR call.
        if luma_diff < 45.0 or gold_diff < 0.25:
            return CustomRecognition.AnalyzeResult(
                box=None,
                detail={
                    "tab": tab,
                    "selected": False,
                    "title_hit": False,
                    "luma_diff": round(luma_diff, 1),
                    "gold_diff": round(gold_diff, 3),
                },
            )

        title_hit = False
        if target_luma < 120.0:
            title = context.run_recognition("MaaNikki_Daily_InspirationTitle", image)
            title_hit = bool(title and title.hit)
            if not title_hit:
                return CustomRecognition.AnalyzeResult(
                    box=None,
                    detail={
                        "tab": tab,
                        "selected": False,
                        "title_hit": False,
                        "luma_diff": round(luma_diff, 1),
                        "gold_diff": round(gold_diff, 3),
                    },
                )

        return CustomRecognition.AnalyzeResult(
            box=target_box,
            detail={
                "tab": tab,
                "selected": True,
                "title_hit": title_hit,
                "luma_diff": round(luma_diff, 1),
                "gold_diff": round(gold_diff, 3),
                "target_luma": round(target_luma, 1),
                "target_gold": round(target_gold, 3),
            },
        )
