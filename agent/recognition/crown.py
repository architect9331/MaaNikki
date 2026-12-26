"""Recognize Mira Crown arrival, mode, match, and summit pages in one frame pass."""
from __future__ import annotations

import json
import re

from maa.custom_recognition import CustomRecognition
from registration import agent_recognition


_RE_REPORT_TITLE = re.compile(r"^巅峰赛速报$")
_RE_ENTRY_REWARD_TITLE = re.compile(r"^恭喜获得$")
_RE_MATCH_TITLE = re.compile(r"奇迹之冠搭配赛")
_RE_SUMMIT_TITLE = re.compile(r"奇迹之冠巅峰赛")


def _parse_param(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        return json.loads(raw)
    return {}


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


def _item_box(item, fallback_result) -> list[int] | None:
    box = getattr(item, "box", None) or getattr(fallback_result, "box", None)
    if not box or len(box) < 4:
        return None
    return [int(v) for v in box[:4]]


@agent_recognition("nikki.crown_ready")
class CrownReadyRecognition(CustomRecognition):
    """Unified single-frame Crown page recognizer avoiding duplicate popup/title OCRs.

    Modes (via ``custom_recognition_param.mode``, default ``"summit"``):
    - ``"summit"``: Summit page only after entry popups have closed (original behavior).
    - ``"summit_arrival"``: ReportReady | EntryRewardReady | SummitReady.
    - ``"match_ready"``: SummitArrivalReady | PageReady (MatchTitle | LegacyPageReady).
    - ``"entry_ready"``: ModeReady | MatchReady.
    """

    def analyze(self, context, argv):
        image = argv.image
        if image is None or image.size == 0:
            return None

        param = _parse_param(getattr(argv, "custom_recognition_param", None))
        mode = param.get("mode", "summit")
        if mode not in ("summit", "summit_arrival", "match_ready", "entry_ready"):
            return None

        if mode == "entry_ready":
            mode_res = context.run_recognition("MaaNikki_Crown_ModeReady", image)
            if mode_res and mode_res.hit and mode_res.box:
                return CustomRecognition.AnalyzeResult(
                    box=list(mode_res.box),
                    detail={"page": "mode"},
                )

        # Single merged OCR over [480, 145, 320, 115] covers both ReportTitle and
        # EntryRewardTitle (previously queried up to 4 times per transition frame).
        popup_res = context.run_recognition("MaaNikki_Crown_PopupTitleOCR", image)
        report_box = None
        reward_box = None
        for item in _ocr_items(popup_res):
            text = str(getattr(item, "text", "") or "")
            if report_box is None and _RE_REPORT_TITLE.search(text):
                report_box = _item_box(item, popup_res) or [480, 145, 320, 90]
            if reward_box is None and _RE_ENTRY_REWARD_TITLE.search(text):
                reward_box = _item_box(item, popup_res) or [480, 150, 320, 110]

        summit_blocked = False
        if report_box is not None:
            if mode == "summit":
                return CustomRecognition.AnalyzeResult(
                    box=None,
                    detail={"blocking": "MaaNikki_Crown_ReportTitle"},
                )
            claim = context.run_recognition("MaaNikki_Crown_ReportClaim", image)
            if claim and claim.hit:
                return CustomRecognition.AnalyzeResult(
                    box=list(claim.box) if claim.box else list(report_box),
                    detail={"page": "report"},
                )
            summit_blocked = True

        if reward_box is not None:
            if mode == "summit":
                return CustomRecognition.AnalyzeResult(
                    box=None,
                    detail={"blocking": "MaaNikki_Crown_EntryRewardTitle"},
                )
            cont = context.run_recognition("MaaNikki_Crown_EntryRewardContinue", image)
            if cont and cont.hit:
                return CustomRecognition.AnalyzeResult(
                    box=list(cont.box) if cont.box else list(reward_box),
                    detail={"page": "entry_reward"},
                )
            summit_blocked = True

        if summit_blocked and mode == "summit_arrival":
            return None

        # Single merged OCR over [55, 85, 550, 65] covers both MatchTitle and
        # SummitTitle (previously queried up to 3 times per transition frame).
        header_res = context.run_recognition("MaaNikki_Crown_HeaderTitleOCR", image)
        match_box = None
        summit_box = None
        for item in _ocr_items(header_res):
            text = str(getattr(item, "text", "") or "")
            if match_box is None and _RE_MATCH_TITLE.search(text):
                match_box = _item_box(item, header_res)
            if summit_box is None and _RE_SUMMIT_TITLE.search(text):
                summit_box = _item_box(item, header_res)

        # The Summit tab icon is also visible while Match is selected. It is
        # an entrance there, not evidence that the Summit page has opened.
        if not summit_blocked and match_box is None:
            if summit_box is not None:
                return CustomRecognition.AnalyzeResult(
                    box=list(summit_box),
                    detail={"page": "summit", "entry_popup": False},
                )
            legacy = context.run_recognition("MaaNikki_Crown_SummitLegacyFeature", image)
            if legacy and legacy.hit and legacy.box:
                return CustomRecognition.AnalyzeResult(
                    box=list(legacy.box),
                    detail={"page": "summit", "entry_popup": False},
                )

        if mode in ("match_ready", "entry_ready"):
            if match_box is not None:
                return CustomRecognition.AnalyzeResult(
                    box=list(match_box),
                    detail={"page": "match"},
                )
            legacy_page = context.run_recognition("MaaNikki_Crown_LegacyPageReady", image)
            if legacy_page and legacy_page.hit and legacy_page.box:
                return CustomRecognition.AnalyzeResult(
                    box=list(legacy_page.box),
                    detail={"page": "legacy_match"},
                )

        return None
