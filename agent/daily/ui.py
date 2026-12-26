"""Shared screenshot-driven page, search and reward operations."""
from __future__ import annotations

import sys

from file_io import write_json

from functools import lru_cache
from contextlib import contextmanager
from datetime import datetime
import json
import math
from pathlib import Path
import re
from task_control import task_time as time

import cv2
import numpy as np
from performance import count, measure
from vision import prepared_template


EXPIRED_NOTICE_ROI = [420, 175, 440, 385]
_RE_NOTICE_TITLE = re.compile(r"^提示$")
_RE_EXPIRED_NOTICE_BODY = re.compile(
    r"以下道具已[过過]期|道具已[过過]期或即[将將][过過]期|已[过過]期或即[将將][过過]期"
)
_RE_NOTICE_CONFIRM = re.compile(r"^确认$|^確認$")
_RE_NOTICE_CANCEL = re.compile(r"^取消$")
BLESSING_DECOMPOSE_TUTORIAL_ROI = [670, 190, 320, 130]
BLESSING_DECOMPOSE_TUTORIAL_TARGET = [1040, 245]
_RE_DECOMPOSE_TUTORIAL = re.compile(r"分解后预计获得|闪光粒子数量|将在此显示")
BLESSING_DECOMPOSE_TUTORIAL_STEP2_ROI = [785, 610, 300, 95]
BLESSING_DECOMPOSE_TUTORIAL_STEP2_TARGET = [1155, 658]
_RE_DECOMPOSE_TUTORIAL_STEP2 = re.compile(
    r"点击可将选中的祝福闪光分解|祝福闪光分解并转换|转换为闪光粒子"
)
SAFE_AREA_MODAL_ROI = [360, 200, 560, 320]
_RE_SAFE_AREA_BODY = re.compile(r"是否返回安全[区區]域")
DISCONNECT_NOTICE_ROI = [360, 220, 560, 300]
_RE_DISCONNECT_NOTICE_BODY = re.compile(r"返回登[录錄]界面|尝试重新进入游[戏戲]")
_RE_UPDATE_RESTART_BODY = re.compile(r"更新完成.*(?:请|請)重[启啟啓]|(?:请|請)重[启啟啓]游[戏戲]")
# stable() needs four similar frames. A macOS capture takes ~0.5s, so the short
# remainder of a wait_page deadline cannot hold four of them there.
STABLE_MIN_SECONDS = 2.5 if sys.platform == "darwin" else .6
# 「网络状况不佳，请稍后再试」 with a single 确认: shows up on scene loads over a slow
# connection (often when reaching the CN server from abroad); confirming just closes it.
# 「网关链接断开,请检查网络并重新尝试」 has the same layout and shows up on the entry page.
_RE_NETWORK_NOTICE_BODY = re.compile(
    r"网[络絡]状况不佳|网[络絡](连接)?异常|请稍后再试|网[关關][链鏈连連]接断开|(?:请|請)[检檢]查网[络絡]"
)
NETWORK_NOTICE_CHECK_INTERVAL = 1.0
BLESSING_OVERFLOW_MODAL_ROI = [360, 195, 560, 315]
_RE_BLESSING_OVERFLOW_TITLE = re.compile(r"祝福[闪閃]光[数數]量溢出")
_RE_BLESSING_OVERFLOW_BODY = re.compile(r"祝福[闪閃]光[数數]量已超[过過]容量上限")
MISSING_RESOURCE_MODAL_ROI = [340, 150, 600, 420]
CENTER_MODAL_OCR_ROI = MISSING_RESOURCE_MODAL_ROI
MISSING_RESOURCE_CLOSE_TARGET = [906, 183]
_RE_MISSING_RESOURCE_TITLE = re.compile(r"缺失[资資]源")
_RE_MISSING_RESOURCE_BODY = re.compile(r"[检檢][测測]到缺少[「“\"]([^」”\"]+)[」”\"][资資]源|[检檢][测測]到缺少.*[资資]源")
_RE_MISSING_RESOURCE_ACTION = re.compile(r"^前往[设設]置$|^下[载載]$")


def find_expired_notice_confirm_box(rows):
    """Locate the centered Confirm button on the item-expiry notice modal.

    Requires all three geometric and semantic anchors together:
    - Centered "提示" header (y in [170, 300], x in [440, 840])
    - Expiring-item notice body (y in [235, 355], x in [420, 860])
    - Centered single-button "确认" (y in [415, 560], x in [525, 755]) with no
      sibling "取消" button on the same row.

    This guarantees two-button purchase/quit/update dialogs and update-restart
    prompts are never matched.
    """
    has_title = False
    has_body = False
    has_cancel = False
    confirm_box = None
    for row in rows or ():
        if row is None:
            continue
        clean = str(getattr(row, "text", "") or "").strip()
        if not clean:
            continue
        score = getattr(row, "score", 1.0)
        if isinstance(score, (int, float)) and score < 0.4:
            continue
        box = getattr(row, "box", None)
        if not box or len(box) < 4:
            continue
        bx, by, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
        cx, cy = bx + bw * 0.5, by + bh * 0.5
        if 170 <= cy <= 300 and 440 <= cx <= 840 and _RE_NOTICE_TITLE.search(clean):
            has_title = True
        if 235 <= cy <= 355 and 420 <= cx <= 860 and _RE_EXPIRED_NOTICE_BODY.search(clean):
            has_body = True
        if 415 <= cy <= 560:
            if 380 <= cx <= 900 and _RE_NOTICE_CANCEL.search(clean):
                has_cancel = True
            if 525 <= cx <= 755 and confirm_box is None and _RE_NOTICE_CONFIRM.search(clean):
                confirm_box = [bx, by, bw, bh]
    if has_title and has_body and confirm_box is not None and not has_cancel:
        return confirm_box
    return None


def find_blessing_decompose_tutorial_target(rows):
    """Locate the spotlight cutout click target on the first-time decompose tutorial."""
    parts = []
    for row in rows or ():
        if row is None:
            continue
        clean = str(getattr(row, "text", "") or "").strip()
        if not clean:
            continue
        score = getattr(row, "score", 1.0)
        if isinstance(score, (int, float)) and score < 0.45:
            continue
        parts.append(clean)
    joined = "".join(parts)
    if joined and _RE_DECOMPOSE_TUTORIAL.search(joined):
        return list(BLESSING_DECOMPOSE_TUTORIAL_TARGET)
    if joined and _RE_DECOMPOSE_TUTORIAL_STEP2.search(joined):
        return list(BLESSING_DECOMPOSE_TUTORIAL_STEP2_TARGET)
    return None


def find_safe_area_confirm_box(rows):
    """Locate the right-hand Confirm button on the safe-area return modal.

    Requires all three geometric and semantic anchors together:
    - Centered prompt body matching "是否返回安全区域" (y in [240, 395], x in [400, 880])
    - Left "取消" button (y in [415, 505], x in [440, 640])
    - Right "确认" button (y in [415, 505], x in [640, 840])
    """
    has_body = False
    has_cancel = False
    confirm_box = None
    for row in rows or ():
        if row is None:
            continue
        clean = str(getattr(row, "text", "") or "").strip()
        if not clean:
            continue
        score = getattr(row, "score", 1.0)
        if isinstance(score, (int, float)) and score < 0.4:
            continue
        box = getattr(row, "box", None)
        if not box or len(box) < 4:
            continue
        bx, by, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
        cx, cy = bx + bw * 0.5, by + bh * 0.5
        if 240 <= cy <= 395 and 400 <= cx <= 880 and _RE_SAFE_AREA_BODY.search(clean):
            has_body = True
        if 415 <= cy <= 505:
            if 440 <= cx <= 640 and _RE_NOTICE_CANCEL.search(clean):
                has_cancel = True
            if 640 <= cx <= 840 and confirm_box is None and _RE_NOTICE_CONFIRM.search(clean):
                confirm_box = [bx, by, bw, bh]
    if has_body and has_cancel and confirm_box is not None:
        return confirm_box
    return None


def _find_disconnect_notice_detail(rows):
    """Locate the centered Confirm button on a disconnect, relogin, or hotfix-restart modal.

    Requires all three geometric and semantic anchors together:
    - Prompt body matching disconnect/relogin or update-restart text
      (y in [240, 410], x in [380, 900])
    - Centered single "确认" button (y in [415, 510], x in [525, 755])
    - No sibling "取消" button (y in [415, 510], x in [380, 900])
    """
    kind = None
    has_cancel = False
    confirm_box = None
    for row in rows or ():
        if row is None:
            continue
        clean = str(getattr(row, "text", "") or "").strip()
        if not clean:
            continue
        score = getattr(row, "score", 1.0)
        if isinstance(score, (int, float)) and score < 0.4:
            continue
        box = getattr(row, "box", None)
        if not box or len(box) < 4:
            continue
        bx, by, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
        cx, cy = bx + bw * 0.5, by + bh * 0.5
        if 240 <= cy <= 410 and 380 <= cx <= 900:
            if _RE_DISCONNECT_NOTICE_BODY.search(clean):
                kind = "disconnect"
            elif kind is None and _RE_UPDATE_RESTART_BODY.search(clean):
                kind = "update_restart"
        if 415 <= cy <= 510:
            if 380 <= cx <= 900 and _RE_NOTICE_CANCEL.search(clean):
                has_cancel = True
            if 525 <= cx <= 755 and confirm_box is None and _RE_NOTICE_CONFIRM.search(clean):
                confirm_box = [bx, by, bw, bh]
    if kind is not None and confirm_box is not None and not has_cancel:
        return confirm_box, kind
    return None, None


def find_disconnect_notice_confirm_box(rows):
    """Locate the centered Confirm button on a disconnect, relogin, or hotfix-restart modal."""
    box, _ = _find_disconnect_notice_detail(rows)
    return box


def find_network_notice_confirm_box(rows):
    """Locate the centered single 确认 of the 「网络状况不佳，请稍后再试」 notice.

    Same geometry as the disconnect notice: body text in the middle (y in [240, 410]),
    one centered 「确认」 below it (y in [415, 510], x in [525, 755]) and no 「取消」.
    """
    has_body = False
    has_cancel = False
    confirm_box = None
    for row in rows or ():
        if row is None:
            continue
        clean = str(getattr(row, "text", "") or "").strip()
        if not clean:
            continue
        score = getattr(row, "score", 1.0)
        if isinstance(score, (int, float)) and score < 0.4:
            continue
        box = getattr(row, "box", None)
        if not box or len(box) < 4:
            continue
        bx, by, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
        cx, cy = bx + bw * 0.5, by + bh * 0.5
        if 240 <= cy <= 410 and 380 <= cx <= 900 and _RE_NETWORK_NOTICE_BODY.search(clean):
            has_body = True
        if 415 <= cy <= 510:
            if 380 <= cx <= 900 and _RE_NOTICE_CANCEL.search(clean):
                has_cancel = True
            if 525 <= cx <= 755 and confirm_box is None and _RE_NOTICE_CONFIRM.search(clean):
                confirm_box = [bx, by, bw, bh]
    if has_body and confirm_box is not None and not has_cancel:
        return confirm_box
    return None


def find_blessing_overflow_cancel_box(rows):
    """Locate the left-hand Cancel button on the Eureka overflow warning modal.

    Requires all three geometric and semantic anchors together:
    - Centered title "祝福闪光数量溢出" (y in [195, 275], x in [440, 840]) or
      body "祝福闪光数量已超过容量上限" (y in [265, 395], x in [380, 900])
    - Left "取消" button (y in [415, 505], x in [440, 640])
    - Right "确认" button (y in [415, 505], x in [640, 840])

    Always returns the Cancel button rather than Confirm ("是否前往消耗？") so
    realm challenges never jump unexpectedly into the Eureka inventory screen.
    """
    has_overflow = False
    has_confirm = False
    cancel_box = None
    for row in rows or ():
        if row is None:
            continue
        clean = str(getattr(row, "text", "") or "").strip()
        if not clean:
            continue
        score = getattr(row, "score", 1.0)
        if isinstance(score, (int, float)) and score < 0.4:
            continue
        box = getattr(row, "box", None)
        if not box or len(box) < 4:
            continue
        bx, by, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
        cx, cy = bx + bw * 0.5, by + bh * 0.5
        if 195 <= cy <= 275 and 440 <= cx <= 840 and _RE_BLESSING_OVERFLOW_TITLE.search(clean):
            has_overflow = True
        if 265 <= cy <= 395 and 380 <= cx <= 900 and _RE_BLESSING_OVERFLOW_BODY.search(clean):
            has_overflow = True
        if 415 <= cy <= 505:
            if 440 <= cx <= 640 and cancel_box is None and _RE_NOTICE_CANCEL.search(clean):
                cancel_box = [bx, by, bw, bh]
            if 640 <= cx <= 840 and _RE_NOTICE_CONFIRM.search(clean):
                has_confirm = True
    if has_overflow and has_confirm and cancel_box is not None:
        return cancel_box
    return None


def find_missing_resource_modal(rows):
    """Detect the v3.0 missing region resource-pack modal ("缺失资源").

    Requires all three geometric and semantic anchors together:
    - Centered title "缺失资源" (y in [150, 230], x in [500, 780])
    - Body matching "检测到缺少「...」资源" (y in [210, 330], x in [360, 920])
    - Bottom action button "前往设置" or "下载" (y in [450, 545], x in [400, 880])

    Returns ``{"region": <region or "">, "close_target": [906, 183]}`` so callers
    can close via the top-right × without clicking Download or Settings.
    """
    has_title = False
    has_body = False
    has_action = False
    region = ""
    for row in rows or ():
        if row is None:
            continue
        clean = str(getattr(row, "text", "") or "").strip()
        if not clean:
            continue
        score = getattr(row, "score", 1.0)
        if isinstance(score, (int, float)) and score < 0.4:
            continue
        box = getattr(row, "box", None)
        if not box or len(box) < 4:
            continue
        bx, by, bw, bh = int(box[0]), int(box[1]), int(box[2]), int(box[3])
        cx, cy = bx + bw * 0.5, by + bh * 0.5
        if 150 <= cy <= 230 and 500 <= cx <= 780 and _RE_MISSING_RESOURCE_TITLE.search(clean):
            has_title = True
        if 210 <= cy <= 330 and 360 <= cx <= 920:
            match = _RE_MISSING_RESOURCE_BODY.search(clean)
            if match:
                has_body = True
                if match.lastindex and match.group(1):
                    region = match.group(1).strip()
        if 450 <= cy <= 545 and 400 <= cx <= 880 and _RE_MISSING_RESOURCE_ACTION.search(clean):
            has_action = True
    if has_title and has_body and has_action:
        return {"region": region, "close_target": list(MISSING_RESOURCE_CLOSE_TARGET)}
    return None


def fields(context, node):
    data = context.get_node_data(node) or {}
    recognition = data.get("recognition", {})
    value = recognition.get("param", {}) if isinstance(recognition, dict) else data
    custom = value.get("custom_recognition_param")
    if isinstance(custom, str):
        custom = json.loads(custom or "{}")
    return {**value, **custom} if isinstance(custom, dict) else value


def expected_text(value, default=""):
    """Normalize MaaFramework `expected` field (str or list[str]) into a clean string."""
    if isinstance(value, (list, tuple)):
        for item in value:
            text = str(item or "").strip()
            if text:
                return text
        return default
    text = str(value or "").strip()
    return text or default


@lru_cache(maxsize=4)
def catalog(resource):
    path = Path(resource) / "image/game/catalog.json"
    if not path.is_file():
        raise ValueError("图像资源索引缺失，请先补全并保存所需截图资源。")
    data = json.loads(path.read_text(encoding="utf-8"))
    value = {}
    for name in ("assets", "materials"):
        entries = data.get(name, {})
        if not isinstance(entries, dict):
            raise ValueError("图像资源索引格式无效，请重新保存截图资源。")
        value[name] = entries
    return value


class GameUI:
    # Confirmed parent relationships allow Esc without returning to the world.
    PAGE_PARENTS = {
        "MaaNikki_MenuReady": "MaaNikki_MainDetected",
        "MaaNikki_HomeShop_ManageReady": "MaaNikki_MainDetected",
        "MaaNikki_HomeShop_ShopReady": "MaaNikki_HomeShop_ManageReady",
        "MaaNikki_GameKeys_SettingsReady": "MaaNikki_MenuReady",
        "MaaNikki_Mailbox_PageReady": "MaaNikki_MenuReady",
        "MaaNikki_CompendiumReady": "MaaNikki_MenuReady",
        "MaaNikki_Compendium_ClothesReady": "MaaNikki_CompendiumReady",
        "MaaNikki_CompendiumSearchReady": "MaaNikki_CompendiumReady",
        "MaaNikki_Zhaoxi_DailyReady": "MaaNikki_CalendarReady",
        "MaaNikki_Xinghai_DailyReady": "MaaNikki_CalendarReady",
        "MaaNikki_RealmPageReady": "MaaNikki_CalendarReady",
        **{f"MaaNikki_{kind}_PageReady": "MaaNikki_RealmPageReady"
           for kind in ("Jihua", "Bless", "Monster", "Weekly")},
    }
    REWARD_TARGET_PAGES = frozenset({
        "MaaNikki_RewardLayer",
        "MaaNikki_RewardLayerPrompt",
        "MaaNikki_RewardOverlayReady",
        "MaaNikki_RewardOverlayContinue",
        "MaaNikki_Dig_SkipReward",
        "MaaNikki_Energy_SkipReward",
        "MaaNikki_Monthly_ParadiseReward",
        "MaaNikki_Monthly_ParadiseContinue",
        "MaaNikki_Crown_SummitArrivalReady",
        "MaaNikki_Crown_EntryRewardReady",
        "MaaNikki_Crown_EntryRewardTitle",
        "MaaNikki_Pursuit_UpgradeResult",
    })
    def __init__(self, runtime, resource):
        self.rt, self.resource = runtime, resource
        self._preserve_cursor = False
        self._dismissing_reward = False
        self._dismissing_notice = False
        self._dismissing_decompose_tutorial = False
        self._dismissing_blessing_overflow = False
        self._dismissing_missing_resource = False
        self._last_disconnect_kind = "disconnect"
        self._asset_definitions = {}
        self._asset_paths = {}
        self._asset_context = None
        self._asset_resource = None
        self._asset_image_root = None
        self._tutorial = None
        self.monthly_paradise_unavailable = False
        self.revived = False

    @contextmanager
    def cache_assets(self):
        """Snapshot static asset configuration only for a resident helper run."""
        previous = (
            self._asset_definitions,
            self._asset_paths,
            self._asset_context,
            self._asset_resource,
            self._asset_image_root,
        )
        self._asset_definitions, self._asset_paths = {}, {}
        self._asset_context = self.rt.context
        self._asset_resource = None
        self._asset_image_root = None
        try:
            yield
        finally:
            (
                self._asset_definitions,
                self._asset_paths,
                self._asset_context,
                self._asset_resource,
                self._asset_image_root,
            ) = previous

    def asset_definition(self, name):
        node = "MaaNikki_Asset_"+name.lower()
        if self._asset_definitions is None:
            count("asset.config_queries")
            return fields(self.rt.context, node)
        if self._asset_context is not self.rt.context:
            self._asset_context = self.rt.context
            self._asset_definitions.clear()
        if name not in self._asset_definitions:
            count("asset.config_queries")
            self._asset_definitions[name] = fields(self.rt.context, node)
        else:
            count("asset.config_reused")
        return self._asset_definitions[name]

    def asset_path(self, template_path):
        if self._asset_resource != self.resource:
            self._asset_resource = self.resource
            self._asset_image_root = (self.resource / "image").resolve()
            if self._asset_paths is not None:
                self._asset_paths.clear()
        if self._asset_paths is not None and template_path in self._asset_paths:
            return self._asset_paths[template_path]
        image_root = self._asset_image_root or (self.resource / "image").resolve()
        path = (image_root / template_path).resolve()
        if not path.is_relative_to(image_root):
            raise ValueError("任务图像资源路径无效。")
        if self._asset_paths is not None:
            self._asset_paths[template_path] = path
        return path

    @contextmanager
    def preserve_cursor(self):
        """Keep the pointer after UI inputs that can immediately enter a scene."""
        previous = self._preserve_cursor
        self._preserve_cursor = True
        try:
            yield
        finally:
            self._preserve_cursor = previous

    def roi(self, name):
        definition = self.asset_definition(name)
        value = definition.get("roi", catalog(self.resource)["assets"][name]["roi"])
        if value is None:
            raise ValueError("此图像没有登记页面区域。")
        return value

    @staticmethod
    def similarity(a, b):
        if a is None or b is None or a.shape != b.shape:
            return 0.0
        return float(cv2.matchTemplate(a, b, cv2.TM_CCORR_NORMED)[0, 0])

    @staticmethod
    def scroll_unchanged(before, after):
        """Detect end-of-scroll without confusing bright uniform cards for static content."""
        if before is None or after is None or before.shape != after.shape:
            return False
        if float(cv2.matchTemplate(before, after, cv2.TM_CCORR_NORMED)[0, 0]) <= .99:
            return False
        if float(cv2.absdiff(before, after).mean()) <= 1.5:
            return True
        return float(cv2.matchTemplate(before, after, cv2.TM_CCOEFF_NORMED)[0, 0]) > .95

    def stable(self, threshold=.9995, seconds=5, roi=None):
        end, previous = time.monotonic()+seconds, None
        unchanged_since, confirmations = time.monotonic(), 0
        while not self.rt.stopped and time.monotonic() < end:
            frame = self.rt.capture()
            if frame is None:
                return False
            if roi:
                x, y, w, h = roi
                frame = frame[y:y+h, x:x+w]
            if self.similarity(previous, frame) <= threshold:
                unchanged_since, confirmations = time.monotonic(), 0
            confirmations += 1
            if confirmations > 3 and time.monotonic()-unchanged_since > .25:
                return True
            previous = frame
            if not self.rt.pause(.1):
                return False
        return False

    def unhover(self):
        """Leave UI controls without clicking or turning the game camera."""
        if self.rt.stopped:
            return False
        if self._preserve_cursor:
            return True
        from tall_window import clamp_capture_park_point
        nav_inputs = self.rt._active_inputs()
        use_window = self.rt._use_window_input(nav_inputs)
        if use_window and not nav_inputs.foreground():
            # Unfocused window-targeted WM_MOUSEMOVE without OS cursor borrow cannot
            # rotate the 3D overworld camera, so skip the extra capture + Main check.
            self.rt.invalidate_frame()
            hwnd, cap_size = self.rt._pointer_guard_context(nav_inputs)
            safe_x, safe_y = clamp_capture_park_point(hwnd, [0, 0], capture_size=cap_size, margin_px=4)
            return nav_inputs.move_window_point(safe_x, safe_y, capture_size=cap_size, with_cursor_pos=False)
        main = self.rt.hit("MaaNikki_MainDetected")
        self.rt.invalidate_frame()
        if main:
            return True
        hwnd, cap_size = self.rt._pointer_guard_context(nav_inputs)
        safe_x, safe_y = clamp_capture_park_point(hwnd, [0, 0], capture_size=cap_size, margin_px=4)
        if use_window:
            return nav_inputs.move_window_point(safe_x, safe_y, capture_size=cap_size, with_cursor_pos=False)
        return self.rt.controller.post_touch_move(safe_x, safe_y).wait().succeeded

    def text(self, roi, image=None, color=None):
        if self.rt.image_current(image) is False:
            return ""
        frame = self.rt.frame() if image is None else image
        if frame is None:
            return ""
        if color:
            x, y, w, h = roi
            mask = cv2.inRange(cv2.cvtColor(frame[y:y+h, x:x+w], cv2.COLOR_BGR2HSV),
                               np.array(color[0], dtype=np.uint8), np.array(color[1], dtype=np.uint8))
            crop_bgr = cv2.cvtColor(mask, cv2.COLOR_GRAY2BGR)
            return self.rt.text([0, 0, w, h], image=crop_bgr)
        return self.rt.text(roi, image=frame)

    @measure("recognition.asset")
    def asset_boxes(self, name, image=None, roi=None, scale=1, threshold=.75, color=None, count=1, gray=None,
                    gray_limit=None,
                    method=None, stroke_dilate=0):
        if self.rt.image_current(image) is False:
            return []
        data = catalog(self.resource)["assets"][name]
        definition = self.asset_definition(name)
        if method is None:
            # UI glyphs and raw game/material artwork use different metrics.
            method = definition.get("method", cv2.TM_CCORR_NORMED if name.startswith(("Icon", "Button"))
                                    else cv2.TM_CCOEFF_NORMED)
        gray = gray or gray_limit or definition.get("gray_limit")
        template_path = definition.get("template", data["template"])
        if isinstance(template_path, list):
            template_path = template_path[0] if template_path else None
        if not template_path:
            return []
        if template_path.startswith("nikki/"):
            scale = 1  # These crops already use the 720p baseline.
        frame = self.rt.frame() if image is None else image
        if frame is None:
            return []
        path = self.asset_path(template_path)
        prepared = prepared_template(path, scale=scale, gray=gray, color=color)
        template, mask = prepared.image, prepared.mask
        if not template.size:
            return []
        roi = roi or definition.get("roi") or data["roi"] or [0, 0, 1280, 720]
        x, y, w, h = roi
        target = frame[y:y+h, x:x+w]
        if color:
            target = cv2.inRange(cv2.cvtColor(target, cv2.COLOR_BGR2HSV), np.array(color[0]), np.array(color[1]))
        elif gray:
            target = cv2.threshold(cv2.cvtColor(target, cv2.COLOR_BGR2GRAY), gray[0], gray[1], cv2.THRESH_BINARY)[1]
        if stroke_dilate and (color or gray):
            # Compare stroke shape rather than stroke width: dilate the binary
            # target and template alike so a thickened glyph still correlates.
            kernel = np.ones((stroke_dilate, stroke_dilate), np.uint8)
            target = cv2.dilate(target, kernel)
            template = cv2.dilate(template, kernel)
            if mask is not None:
                mask = cv2.dilate(mask, kernel)
        if target.shape[0] < template.shape[0] or target.shape[1] < template.shape[1]:
            return []
        with measure("recognition.match."+name):
            rates = cv2.matchTemplate(target, template, method, mask=mask)
        sanitized = False
        best_score = None
        boxes = []
        th, tw = template.shape[:2]
        for _ in range(count):
            _, score, _, (px, py) = cv2.minMaxLoc(rates)
            if not math.isfinite(score):
                if score > 0 and not sanitized:
                    rates[~np.isfinite(rates)] = -1.0
                    sanitized = True
                    _, score, _, (px, py) = cv2.minMaxLoc(rates)
                    if not math.isfinite(score):
                        score = -1.0
                else:
                    score = -1.0
            if best_score is None:
                best_score = float(score)
            if score < threshold:
                break
            boxes.append([x+px, y+py, tw, th])
            if len(boxes) == count:
                break  # No further match needs the overlap-suppression arrays.
            # Suppress only boxes whose overlapping area exceeds 50%, matching
            # the resource-image search rather than a rectangular half-width.
            top, left = max(0, py-th), max(0, px-tw)
            bottom, right = min(rates.shape[0], py+th+1), min(rates.shape[1], px+tw+1)
            yy, xx = np.indices((bottom-top, right-left))
            overlap = np.maximum(0, tw-np.abs(xx+left-px))*np.maximum(0, th-np.abs(yy+top-py))
            view = rates[top:bottom, left:right]
            view[overlap > tw*th*.5] = -1
        self.rt.evidence.observe("asset", name=name, roi=roi, threshold=threshold,
                                 score=best_score, hit=bool(boxes), template=template_path,
                                 method=method, scale=scale, gray=gray, color=color,
                                 stroke_dilate=stroke_dilate)
        return boxes

    def asset(self, name, **kwargs):
        boxes = self.asset_boxes(name, **kwargs)
        return boxes[0] if boxes else None

    def walking(self, image=None):
        # The .9 threshold is for correlation of the white glyph mask. Maa
        # fills omitted pipeline methods with CCOEFF_NORMED, which otherwise
        # overrides asset_boxes' icon default and falsely reports airborne.
        return bool(self.asset("IconMovementWalk", image=image, threshold=.9, method=cv2.TM_CCORR_NORMED,
                               color=([0, 0, 210], [180, 50, 255])))

    def lightspot_jump_ready(self, image=None):
        # v3.0 浮光垂梦 (LightJump) replaces the bottom-right jump icon with the
        # umbrella-leap silhouette while overlapping an airborne LightSpot
        # platform (LightSpotLifeTime=1.5s). The circularly masked silhouette
        # ignores the rotating/breathing golden border and separates real
        # LightSpot frames (>=0.82 even faded, >=0.93 across backdrops) from
        # non-LightSpot states (<=0.48 across 190 historical 720p frames).
        return bool(self.asset("IconLightSpotJump", image=image, threshold=.68,
                               method=cv2.TM_CCOEFF_NORMED))

    def click_asset(self, name, attempts=3, **kwargs):
        from task_control import ForegroundChanged
        misses = 0
        provided_image = kwargs.get("image")
        while not self.rt.stopped and misses < attempts:
            if provided_image is None:
                self.rt.check_focus()
                focus_gen = self.rt._focus_generation
                frame = self.rt.frame()
                if frame is None:
                    break
                box = self.asset(name, **{**kwargs, "image": frame})
            else:
                focus_gen = None
                box = self.asset(name, **kwargs)
            if box:
                try:
                    return self.click_box(box, focus_generation=focus_gen) and self.rt.pause(.15)
                except ForegroundChanged:
                    self.rt.invalidate_frame()
                    continue
            misses += 1
            if misses < attempts and not self.rt.pause(1):
                break
        return False

    def click_box(self, box, *, focus_generation=None):
        """All UI clicks share Runtime's centering, hover and release timing."""
        return self.rt.action("Click", target=box, focus_generation=focus_generation)

    def wait_text(self, text, roi, attempts=3):
        return self.wait_page(text=text, roi=roi, seconds=attempts)

    def wait_pickup(self, seconds=2):
        """Match the white pickup lettering independently of scene background."""
        definition = fields(self.rt.context, "MaaNikki_Navigation_Pickup")
        name = definition.get("template", "game/navigation/pickup.png")
        if isinstance(name, list):
            name = name[0]
        root = (self.resource / "image").resolve()
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise ValueError("拾取图像资源路径无效。")
        template = prepared_template(path, grayscale=True, gray=(210, 255)).image
        if not template.size:
            raise ValueError("拾取图像没有可识别的亮色文字。")
        roi = definition.get("roi", [265, 97, 897, 534])
        limit = definition.get("threshold", .75)
        limit = limit[0] if isinstance(limit, list) else limit
        deadline = time.monotonic()+seconds
        frame = None
        self.last_pickup_frame = None
        self.last_pickup_diagnostics = {"roi": list(roi), "best_score": 0.0, "method": "none"}
        while not self.rt.stopped and time.monotonic() < deadline:
            frame = self.rt.capture()
            if frame is None:
                return False
            self.last_pickup_frame = frame
            x, y, w, h = roi
            crop = cv2.cvtColor(frame[y:y+h, x:x+w], cv2.COLOR_BGR2GRAY)
            crop = cv2.threshold(crop, 210, 255, cv2.THRESH_BINARY)[1]
            if crop.shape[0] >= template.shape[0] and crop.shape[1] >= template.shape[1]:
                rates = cv2.matchTemplate(crop, template, cv2.TM_CCORR_NORMED)
                _, score, _, _ = cv2.minMaxLoc(rates)
                if not math.isfinite(score):
                    if score > 0:
                        rates[~np.isfinite(rates)] = -1.0
                        _, score, _, _ = cv2.minMaxLoc(rates)
                        if not math.isfinite(score):
                            score = -1.0
                    else:
                        score = -1.0
                score = float(score)
                self.last_pickup_diagnostics["best_score"] = max(score, self.last_pickup_diagnostics["best_score"])
                if score >= limit:
                    self.last_pickup_diagnostics["method"] = "white_template"
                    return True
            if not self.rt.pause(.2):
                return False
        # Only the interaction verb counts, not a floating object/name label.
        found = bool(frame is not None and not self.rt.stopped and self.rt.text(roi, "拾取", image=frame))
        if found:
            self.last_pickup_diagnostics["method"] = "pickup_text"
        return found

    @staticmethod
    def next_page_amount(roi, windows_amount=-600):
        """Wheel amount for one downward page in a list search.

        On Windows a 600-unit wheel step moves these lists roughly half a view.
        macOS phased trackpad scrolls move ~2 px per unit, so the same amount
        jumps several views and skips entries; size the step to ~60% of the
        visible list height instead.
        """
        if sys.platform != "darwin":
            return windows_amount
        return -max(40, min(abs(windows_amount), round(roi[3] * 0.6 / 2.1)))

    def scroll(self, roi, amount, *, paged=False):
        x, y, w, h = roi
        # post_scroll(dx, dy) uses a default target of (0, 0) and moves
        # there even after post_touch_move. Supply the target atomically.
        target = [round(x+w/2), round(y+h/2)] if paged else [x+w-8, y+h-8]
        # Unreal's Slate UI updates hover focus on the tick after WM_MOUSEMOVE.
        # Move the pointer into the scroll area before the wheel event so the
        # first scroll after unhover() is not dropped.
        if paged:
            amount = 120 if amount > 0 else -120 if amount < 0 else 0
        if not (self.rt.action("TouchMove", target=target) and self.rt.pause(.3 if paged else .15)):
            return False
        if not (self.rt.action("Scroll", target=target, dx=0, dy=amount)
                and self.rt.pause(.6 if paged else .2)):
            return False
        if sys.platform == "darwin":
            # The macOS cursor stays where the wheel event landed, and the
            # hovered list row turns cream, which breaks white-glyph matching
            # (e.g. the fishing icon in the ability list). Park it before the
            # caller captures the scrolled list.
            return self.unhover() and self.rt.pause(.15)
        return True

    def menu(self):
        if self.page_matches("MaaNikki_MenuReady") and self.wait_page("MaaNikki_MenuReady", already_matched=True):
            return self.dismiss_reward() is not False
        if not self.main():
            return False
        opened = self.enter_page(lambda: self.rt.key("menu", 0), "MaaNikki_MenuReady",
                                 source="MaaNikki_MainDetected", recover=self.main)
        return opened and self.dismiss_reward() is not False

    def reward_overlay_visible(self, *, include_title=False, allow_upgrade_result=False):
        with self.rt.observe():
            # Overworld HUD never coexists with the modal reward overlay.
            if self.rt.hit("MaaNikki_MainDetected"):
                return False
            matched = (self.page_matches("MaaNikki_RewardOverlayReady")
                       or bool(include_title and self.rt.hit("MaaNikki_Monthly_ParadiseReward"))
                       or bool(allow_upgrade_result and self.rt.hit("MaaNikki_Pursuit_UpgradeResult")))
            if not matched:
                return False
            if allow_upgrade_result:
                return True
            return not self.rt.hit("MaaNikki_Pursuit_UpgradeResultStats")

    def dismiss_reward(self, *, include_title=False, allow_upgrade_result=False):
        """Close one or more queued reward popups covering the active UI page."""
        if self._dismissing_reward or not self.reward_overlay_visible(
            include_title=include_title,
            allow_upgrade_result=allow_upgrade_result,
        ):
            return None
        self._dismissing_reward = True
        deadline = time.monotonic()+15
        try:
            # Overworld rewards queue up and pop up back-to-back once any UI
            # page opens; a press during fade-in only fast-forwards the reveal.
            for attempt in range(20):
                if self.rt.stopped or time.monotonic() >= deadline:
                    return False
                # Prefer the configured skip/interact key first so background
                # keyboard dismissal stays cursor-free; if two key presses leave
                # a modal reward overlay open (e.g. player rebound Interact in-game
                # without updating MaaNikki's keybinding), alternate with a safe
                # blank-area click matching the "[key] / 左键 空白区域继续" prompt.
                use_blank_click = attempt >= 2 and attempt % 2 == 1
                if use_blank_click:
                    if not (self.rt.action("Click", target=[640, 660]) and self.rt.pause(.25)):
                        return False
                elif not self.rt.key("skip", .25):
                    return False
                clear = 0
                check_deadline = min(deadline, time.monotonic()+2.5)
                while not self.rt.stopped and time.monotonic() < check_deadline:
                    with self.rt.observe(fresh=True):
                        visible = self.reward_overlay_visible(
                            include_title=True,
                            allow_upgrade_result=allow_upgrade_result,
                        )
                    if visible:
                        break
                    clear += 1
                    if clear >= 2:
                        return True
                    if not self.rt.pause(.25):
                        return False
            return False
        finally:
            self._dismissing_reward = False

    def dismiss_realm_confirm(self, cancel="MaaNikki_Bless_Cancel"):
        """Close a realm challenge confirmation dialog before leaving the page."""
        if not self.page_matches(cancel):
            return None
        for _ in range(3):
            if not self.rt.click_template(cancel, attempts=1, wait_seconds=.2):
                return False
            if self.wait_page(lambda: not self.page_matches(cancel), seconds=2.5):
                return True
            with self.rt.observe(fresh=True):
                if self.rt.stopped or not self.rt.hit(cancel):
                    return False
        return False

    def _modal_ocr_rows(self, roi, *, frame=None, skip_main_check=False):
        """Capture non-main modal OCR rows within one observation frame."""
        with self.rt.observe():
            image = self.rt.frame() if frame is None else frame
            if image is None or (not skip_main_check and self.rt.hit("MaaNikki_MainDetected", image=image)):
                return None
            ocr = self.rt.recognize(
                "MaaNikki_Daily_OCR",
                {"roi": roi, "expected": ".+", "threshold": 0.4},
                image=image,
            )
        if not ocr:
            return None
        return (
            getattr(ocr, "all_results", None)
            or getattr(ocr, "filtered_results", None)
            or [getattr(ocr, "best_result", None)]
        )

    def expired_notice_confirm_box(self, *, frame=None):
        """Return the Confirm button box of an item-expiry notice modal, if visible."""
        rows = self._modal_ocr_rows(EXPIRED_NOTICE_ROI, frame=frame)
        return find_expired_notice_confirm_box(rows) if rows is not None else None

    def dismiss_expired_notice(self, *, box=None):
        """Dismiss the item-expiry notice modal by clicking its centered Confirm button."""
        if self._dismissing_notice:
            return None
        target = box if box is not None else self.expired_notice_confirm_box()
        if target is None:
            return None
        self._dismissing_notice = True
        self.rt.log("检测到道具过期提示弹窗，正在点击确认关闭。")
        try:
            for attempt in range(3):
                if self.rt.stopped:
                    return False
                if attempt > 0:
                    with self.rt.observe(fresh=True):
                        target = self.expired_notice_confirm_box()
                    if target is None:
                        return True
                if not self.click_box(target):
                    return False
                clear = 0
                check_deadline = time.monotonic() + 2.5
                while not self.rt.stopped and time.monotonic() < check_deadline:
                    with self.rt.observe(fresh=True):
                        if self.rt.hit("MaaNikki_MainDetected"):
                            return True
                        still_open = self.expired_notice_confirm_box() is not None
                    if still_open:
                        clear = 0
                    else:
                        clear += 1
                        if clear >= 2:
                            return True
                    if not self.rt.pause(.25):
                        return False
            return False
        finally:
            self._dismissing_notice = False

    def blessing_decompose_tutorial_target(self, *, frame=None):
        """Return the spotlight click target for the first-time decompose tutorial, if visible."""
        with self.rt.observe():
            image = self.rt.frame() if frame is None else frame
            if image is None or self.rt.hit("MaaNikki_MainDetected", image=image):
                return None
            if not self.rt.hit("MaaNikki_Blessing_DecomposeReady", image=image):
                return None
            for roi in (BLESSING_DECOMPOSE_TUTORIAL_ROI, BLESSING_DECOMPOSE_TUTORIAL_STEP2_ROI):
                ocr = self.rt.recognize(
                    "MaaNikki_Daily_OCR",
                    {"roi": roi, "expected": ".+", "threshold": 0.4},
                    image=image,
                )
                if not ocr:
                    continue
                rows = (
                    getattr(ocr, "all_results", None)
                    or getattr(ocr, "filtered_results", None)
                    or [getattr(ocr, "best_result", None)]
                )
                hit = find_blessing_decompose_tutorial_target(rows)
                if hit is not None:
                    return hit
        return None

    def dismiss_blessing_decompose_tutorial(self, *, target=None):
        """Dismiss the first-time blessing decomposition spotlight tutorial sequentially."""
        if self._dismissing_decompose_tutorial:
            return None
        resolved = target if target is not None else self.blessing_decompose_tutorial_target()
        if resolved is None:
            return None
        self._dismissing_decompose_tutorial = True
        self.rt.log("检测到祝福闪光分解引导提示，正在点击关闭。")
        try:
            next_target = None
            for attempt in range(6):
                if self.rt.stopped:
                    return False
                if attempt > 0:
                    if next_target is not None:
                        resolved, next_target = next_target, None
                    else:
                        with self.rt.observe(fresh=True):
                            resolved = self.blessing_decompose_tutorial_target()
                        if resolved is None:
                            return True
                if not self.rt.action("Click", target=resolved):
                    return False
                clear = 0
                check_deadline = time.monotonic() + 2.0
                while not self.rt.stopped and time.monotonic() < check_deadline:
                    with self.rt.observe(fresh=True):
                        if self.rt.hit("MaaNikki_MainDetected"):
                            return True
                        current_target = self.blessing_decompose_tutorial_target()
                    if current_target is not None:
                        clear = 0
                        if current_target != resolved:
                            next_target = current_target
                            break
                    else:
                        clear += 1
                        if clear >= 3:
                            return True
                    if not self.rt.pause(.25):
                        return False
            return False
        finally:
            self._dismissing_decompose_tutorial = False

    def safe_area_confirm_box(self, *, frame=None):
        """Return the Confirm button box of the safe-area return modal, if visible."""
        rows = self._modal_ocr_rows(SAFE_AREA_MODAL_ROI, frame=frame)
        return find_safe_area_confirm_box(rows) if rows is not None else None

    def disconnect_notice_box(self, *, frame=None):
        """Return the Confirm button box of a disconnect, relogin, or hotfix-restart modal."""
        rows = self._modal_ocr_rows(DISCONNECT_NOTICE_ROI, frame=frame)
        if rows is None:
            return None
        box, kind = _find_disconnect_notice_detail(rows)
        if box is not None and kind is not None:
            self._last_disconnect_kind = kind
        return box

    def network_notice_box(self, *, frame=None):
        """Return the Confirm button box of the 「网络状况不佳」 notice, if visible."""
        rows = self._modal_ocr_rows(DISCONNECT_NOTICE_ROI, frame=frame)
        return find_network_notice_confirm_box(rows) if rows is not None else None

    def dismiss_network_notice(self, *, box=None):
        """Close the 「网络状况不佳，请稍后再试」 notice with its 确认 and wait until it is gone."""
        target = box if box is not None else self.network_notice_box()
        if target is None:
            return None
        self.rt.log("检测到「网络状况不佳」提示，正在点击确认后继续。")
        for attempt in range(3):
            if self.rt.stopped:
                return False
            if attempt > 0:
                with self.rt.observe(fresh=True):
                    target = self.network_notice_box()
                if target is None:
                    return True
            if not self.click_box(target):
                return False
            if not self.rt.pause(.8):
                return False
            with self.rt.observe(fresh=True):
                if self.network_notice_box() is None:
                    return True
        return False

    def blessing_overflow_cancel_box(self, *, frame=None):
        """Return the Cancel button box of the Eureka overflow warning modal, if visible."""
        rows = self._modal_ocr_rows(BLESSING_OVERFLOW_MODAL_ROI, frame=frame)
        return find_blessing_overflow_cancel_box(rows) if rows is not None else None

    def missing_resource_modal(self, *, frame=None):
        """Return details of the v3.0 missing region resource modal, if visible."""
        rows = self._modal_ocr_rows(MISSING_RESOURCE_MODAL_ROI, frame=frame)
        return find_missing_resource_modal(rows) if rows is not None else None

    def dismiss_missing_resource_modal(self, *, info=None):
        """Close the v3.0 missing region resource modal via its top-right × button."""
        if self._dismissing_missing_resource:
            return None
        resolved = info if info is not None else self.missing_resource_modal()
        if resolved is None:
            return None
        self._dismissing_missing_resource = True
        close_target = resolved.get("close_target") or list(MISSING_RESOURCE_CLOSE_TARGET)
        try:
            for attempt in range(3):
                if self.rt.stopped:
                    return False
                if attempt > 0:
                    with self.rt.observe(fresh=True):
                        if self.missing_resource_modal() is None:
                            return True
                if not self.rt.action("Click", target=close_target):
                    return False
                clear = 0
                check_deadline = time.monotonic() + 2.5
                while not self.rt.stopped and time.monotonic() < check_deadline:
                    with self.rt.observe(fresh=True):
                        if self.rt.hit("MaaNikki_MainDetected"):
                            return True
                        still_open = self.missing_resource_modal() is not None
                    if still_open:
                        clear = 0
                    else:
                        clear += 1
                        if clear >= 2:
                            return True
                    if not self.rt.pause(.25):
                        return False
            return False
        finally:
            self._dismissing_missing_resource = False

    def dismiss_blessing_overflow(self, *, box=None):
        """Dismiss the Eureka overflow warning modal by clicking its left Cancel button."""
        if self._dismissing_blessing_overflow:
            return None
        target = box if box is not None else self.blessing_overflow_cancel_box()
        if target is None:
            return None
        self._dismissing_blessing_overflow = True
        try:
            for attempt in range(3):
                if self.rt.stopped:
                    return False
                if attempt > 0:
                    with self.rt.observe(fresh=True):
                        target = self.blessing_overflow_cancel_box()
                    if target is None:
                        return True
                if not self.click_box(target):
                    return False
                clear = 0
                check_deadline = time.monotonic() + 2.5
                while not self.rt.stopped and time.monotonic() < check_deadline:
                    with self.rt.observe(fresh=True):
                        if self.rt.hit("MaaNikki_MainDetected"):
                            return True
                        still_open = self.blessing_overflow_cancel_box() is not None
                    if still_open:
                        clear = 0
                    else:
                        clear += 1
                        if clear >= 2:
                            return True
                    if not self.rt.pause(.25):
                        return False
            return False
        finally:
            self._dismissing_blessing_overflow = False

    def abort_on_disconnect(self):
        """Stop the task queue cleanly when a disconnect, relogin, or hotfix-restart modal appears."""
        from task_control import TaskStopped, active_session
        if self.rt.navigation_inputs:
            self.rt.navigation_inputs.release()
        if self._last_disconnect_kind == "update_restart":
            message = "检测到游戏热更新重启提示，后续任务已停止。请重启游戏后再运行。"
        else:
            message = "检测到游戏断线或需要重新登录提示，后续任务已停止。请重新进入游戏后再运行。"
        session = active_session()
        if session is not None:
            session.game_disconnected(message=message)
        self.rt.diagnostic("game_disconnected", message)
        self.rt.log(message)
        try:
            self.rt.context.tasker.post_stop()
        except Exception:
            pass
        raise TaskStopped(message)

    def dismiss_safe_area_return(self, *, box=None, event=lambda value: None):
        """Confirm the safe-area return modal and wait for main world recovery."""
        if self.rt.stopped:
            return None
        target = box if box is not None else self.safe_area_confirm_box()
        if target is None:
            return None
        if self.rt.navigation_inputs:
            self.rt.navigation_inputs.release()
        self.rt.log("检测到返回安全区域提示弹窗，正在点击确认返回。")
        if box is None:
            # Recheck after releasing inputs so a disappearing modal is not clicked late.
            target = self.safe_area_confirm_box()
            if target is None:
                return None
        self.revived = True
        deadline = time.monotonic() + 15
        loading_remaining = 60.0
        clicks, last_click_at, need_click = 0, 0.0, True
        restored = False
        pending_box = target
        while not self.rt.stopped and time.monotonic() < deadline:
            observed_at = time.monotonic()
            if pending_box is not None:
                clicked = bool(self.click_box(pending_box))
                pending_box = None
                clicks += 1
                last_click_at = time.monotonic()
                need_click = False
                if not clicked:
                    break
                continue
            with self.rt.observe(fresh=True):
                reward_overlay = self.page_matches("MaaNikki_RewardOverlayReady")
                skip_prompt = not reward_overlay and self.rt.hit("MaaNikki_Energy_SkipReward")
                main_ready = not reward_overlay and not skip_prompt and self.page_matches("MaaNikki_MainDetected")
                loading = (
                    not reward_overlay
                    and not skip_prompt
                    and not main_ready
                    and self.asset("IconUILoading", threshold=.99, method=cv2.TM_CCORR_NORMED)
                )
                revive_ready = (
                    not reward_overlay
                    and not skip_prompt
                    and not main_ready
                    and not loading
                    and self.rt.hit("MaaNikki_Navigation_ReviveButton")
                )
                confirm_box = (
                    None
                    if (reward_overlay or skip_prompt or main_ready or loading or revive_ready)
                    else self.safe_area_confirm_box()
                )
            if reward_overlay:
                if self.dismiss_reward() is not True:
                    break
                need_click = True
                continue
            if skip_prompt:
                if not self.rt.key("skip", .5):
                    break
                need_click = True
                continue
            if main_ready:
                remaining = min(2.0, max(.5, deadline - time.monotonic()))
                if self.wait_page("MaaNikki_MainDetected", seconds=remaining):
                    if self.dismiss_reward() is False:
                        break
                    if self.page_matches("MaaNikki_MainDetected"):
                        restored = True
                        break
                continue
            if loading:
                if loading_remaining <= 0:
                    break
                if not self.rt.pause(min(.5, loading_remaining)):
                    break
                elapsed = time.monotonic() - observed_at
                loading_remaining -= elapsed
                deadline += elapsed
                continue
            if revive_ready:
                revived = self.revive(event)
                if revived is not None:
                    event({
                        "type": "safe_area_return",
                        "success": bool(revived),
                        "attempts": clicks,
                        "handoff": "revive",
                    })
                    return bool(revived)
                continue
            if confirm_box is not None and clicks < 3 and (need_click or time.monotonic() - last_click_at >= 1.5):
                clicked = bool(self.click_box(confirm_box))
                clicks += 1
                last_click_at = time.monotonic()
                need_click = False
                if not clicked:
                    break
                continue
            if not self.rt.pause(.25):
                break
        event({"type": "safe_area_return", "success": restored, "attempts": clicks})
        if not restored and not self.rt.stopped:
            self.rt.diagnostic("safe_area_return", "未能确认返回安全区域并回到主界面。")
        return restored

    def recover_world_scene(self, event=lambda value: None):
        """Recover from death or safe-area return prompts back to the main world."""
        revived = self.revive(event)
        if revived is not None:
            return revived
        returned = self.dismiss_safe_area_return(event=event)
        if returned is not None:
            return returned
        if self.disconnect_notice_box() is not None:
            self.abort_on_disconnect()
        return None

    def _locate_menu_entry(self, node, roi, *, ready=None):
        """Ensure Pear-Pal is open and scroll or page until `node` is visible."""
        if not self.menu():
            return False
        if self.rt.hit(node):
            return True
        # Only the feature grid scrolls. Keep the profile, bottom toolbar
        # and page dots outside both recognition and scrolling comparisons.
        if self.find(node=node, roi=roi, scroll_roi=[70, 130, 660, 460],
                     click=False, paged=True):
            return True
        # Pear-Pal paginates horizontally via < / > arrows when mouse wheel
        # scrolling is ignored or when focus shifts return to another page.
        for arrow in ([55, 345], [55, 345], [711, 345], [711, 345]):
            if self.rt.hit(node):
                return True
            if not self.rt.action("Click", target=arrow) or not self.rt.pause(.45):
                return False
            frame = self.rt.capture()
            if not self.rt.hit("MaaNikki_MenuReady", image=frame):
                return bool(ready and self.page_matches(ready))
        return bool(self.rt.hit(node))

    def find_menu_entry(self, *, node, scroll=False):
        """Open a verified Esc entrance, optionally searching its left-hand pages."""
        from .runtime import parameters
        param = parameters(self.rt.context, node)
        ready = param.get("ready")
        if ready and self.page_matches(ready) and self.wait_page(ready, already_matched=True):
            return True
        if not self.menu():
            return False
        if not scroll:
            return self.rt.click_template(node)
        roi = fields(self.rt.context, node).get("roi", [70, 130, 660, 460])
        source = param.get("source")
        def locate_and_click():
            if not self._locate_menu_entry(node, roi, ready=ready):
                return False
            if ready and self.page_matches(ready):
                return True
            if ready:
                return self.rt.click_template(node, attempts=1, wait_seconds=0, verify=False)
            return self.rt.click_template(node)
        if not ready:
            return locate_and_click()
        return self.enter_page(
            locate_and_click,
            ready,
            source=source,
            recover=self.menu if source == "MaaNikki_MenuReady" else None,
            attempts=3,
        )

    def find(self, *, roi, text=None, pattern=None, node=None, asset=None, scale=1, threshold=.75,
             color=None, method=None, variants=None, exact=False, scroll=True, click=True, scroll_roi=None, paged=False):
        """Search current view, then top to bottom; optionally return the box without clicking."""
        if node:
            definition = fields(self.rt.context, node)
            roi = definition.get("roi", roi)
            text = definition.get("expected", text)
        # Recognition can include a margin outside the actual scrollable list.
        # Keep scrolling and end-of-list comparison inside that list.
        scroll_roi = roi if scroll_roi is None else scroll_roi
        from task_control import ForegroundChanged
        reset = False
        next_image = None
        next_gen = None
        scroll_steps = 0
        max_steps = 80 if scroll else 1
        while scroll_steps < max_steps:
            if self.rt.stopped:
                return False
            if next_image is None and node not in self.REWARD_TARGET_PAGES:
                if self.dismiss_reward() is False:
                    return False
            self.rt.check_focus()
            if next_image is None:
                frame_gen = self.rt._focus_generation
                image = self.rt.capture()
            else:
                frame_gen = next_gen
                image = next_image
            next_image = None
            next_gen = None
            if image is None:
                return False
            raw_image = image
            if asset:
                candidates = variants or ((scale, color, threshold),)
                box = None
                for cand_scale, cand_color, cand_threshold in candidates:
                    box = self.asset(asset, image=image, roi=roi, scale=cand_scale,
                                     threshold=cand_threshold, color=cand_color, method=method)
                    if box:
                        break
            else:
                if node:
                    result = self.rt.recognize(node, {"roi": roi}, image=image)
                    box = list(result.box) if result and result.hit else None
                else:
                    expected = pattern if pattern is not None else ("^"+re.escape(text)+"$" if exact else re.escape(text))
                    if color:
                        x, y, w, h = roi
                        filtered = cv2.inRange(cv2.cvtColor(image[y:y+h, x:x+w], cv2.COLOR_BGR2HSV),
                                               np.array(color[0], dtype=np.uint8), np.array(color[1], dtype=np.uint8))
                        crop_bgr = cv2.cvtColor(filtered, cv2.COLOR_GRAY2BGR)
                        result = self.rt.recognize("MaaNikki_Daily_OCR", {"roi": [0, 0, w, h], "expected": expected},
                                                   image=crop_bgr)
                        box = ([result.box[0]+x, result.box[1]+y, result.box[2], result.box[3]]
                               if result and result.hit else None)
                    else:
                        result = self.rt.recognize("MaaNikki_Daily_OCR", {"roi": roi, "expected": expected}, image=image)
                        box = list(result.box) if result and result.hit else None
            if box:
                if not click:
                    return box
                try:
                    if node:
                        from .runtime import parameters
                        if parameters(self.rt.context, node).get("ready"):
                            return self.rt.click_template(node)
                    return self.click_box(box, focus_generation=frame_gen)
                except ForegroundChanged:
                    self.rt.invalidate_frame()
                    continue
            if not scroll:
                return False
            x, y, w, h = scroll_roi
            before = raw_image[y:y+h, x:x+w].copy()
            if not reset:
                for _ in range(12):
                    if not self.scroll(scroll_roi, 1800, paged=paged):
                        return False
                    self.rt.check_focus()
                    next_gen = self.rt._focus_generation
                    frame = self.rt.capture()
                    if frame is None:
                        return False
                    current = frame[y:y+h, x:x+w]
                    similarity = self.similarity(before, current)
                    if paged:
                        self.rt.evidence.observe("menu_scroll", direction="start", similarity=similarity)
                    if self.scroll_unchanged(before, current):
                        break
                    before = current.copy()
                next_image = frame
                reset = True
                scroll_steps += 1
                continue
            if not self.scroll(scroll_roi, self.next_page_amount(scroll_roi), paged=paged):
                return False
            self.rt.check_focus()
            next_gen = self.rt._focus_generation
            frame = self.rt.capture()
            if frame is None:
                return False
            current = frame[y:y+h, x:x+w]
            similarity = self.similarity(before, current)
            if paged:
                self.rt.evidence.observe("menu_scroll", direction="next", similarity=similarity)
            if self.scroll_unchanged(before, current):
                # Even at the end, recognize the final frame before reporting
                # absence: the comparison must not discard a matching entry.
                scroll = False
            next_image = frame
            scroll_steps += 1
        return False

    def skip_reward(self, *, node="MaaNikki_RewardLayer", abort=None):
        deadline = time.monotonic()+10
        while not self.rt.stopped and time.monotonic() < deadline:
            if self.rt.hit(node):
                if not self.rt.pause(1):
                    return False
                if node == "MaaNikki_RewardLayer":
                    return self.dismiss_reward(include_title=True) is True
                # A press during the reward item reveal can only fast-forward
                # the animation; verify closure and retry if the popup remains.
                # Fall back to blank-area click after two key misses so players
                # who rebound Interact in-game can still dismiss the overlay.
                for attempt in range(6):
                    if attempt >= 2 and attempt % 2 == 1:
                        if not self.rt.action("Click", target=[640, 660]):
                            return False
                    elif not self.rt.key("skip", 0):
                        return False
                    if self.wait_page(lambda: not self.rt.hit(node), seconds=2.5, allow_reward=True):
                        return True
                    with self.rt.observe(fresh=True):
                        if self.rt.stopped or not self.rt.hit(node):
                            return False
                return False
            if abort is not None and abort():
                return False
            if not self.rt.pause(.3):
                break
        return False

    def feature(self, *, asset=None, text=None, roi=None, **options):
        """Adapt existing local features to the shared page checks."""
        if (asset is None) == (text is None):
            raise ValueError("页面特征必须指定图像或文字。")
        if text is not None and roi is None:
            raise ValueError("文字页面特征必须指定识别区域。")
        def check():
            return (self.asset(asset, roi=roi, **options) if asset else self.rt.text(roi, text))
        # Node data can supply OCR text as a list, which remains valid for
        # recognition but cannot be used directly as a function name.
        name = asset or text
        check.__name__ = name if isinstance(name, str) else "|".join(map(str, name))
        return check

    def page_matches(self, page):
        with self.rt.observe():
            if page == "MaaNikki_MainDetected":
                return self.star_collect_world_ready()
            return bool(page() if callable(page) else self.rt.hit(page))

    def dismiss_tutorial(self):
        if self._tutorial is None:
            from .tutorial import TutorialOverlay
            self._tutorial = TutorialOverlay(self.rt)
        return self._tutorial.dismiss()

    @measure("wait.page")
    def wait_page(self, node=None, *, asset=None, text=None, threshold=.99, seconds=5,
                  roi=None, stable=False, allow_reward=False, already_matched=False):
        """Confirm a page twice; image stability is an optional local requirement."""
        page = node
        if asset or text:
            page = self.feature(asset=asset, text=text, roi=roi, threshold=threshold,
                                method=cv2.TM_CCORR_NORMED)
        if page is None:
            raise ValueError("缺少目标页面特征。")
        if stable and roi is None:
            roi = self.roi(asset) if asset else fields(self.rt.context, node).get("roi")
        if stable and roi is None:
            raise ValueError("页面稳定检查必须指定局部区域。")
        dismiss_rewards = not allow_reward and self.page_name(page) not in self.REWARD_TARGET_PAGES
        deadline = time.monotonic()+seconds
        needed = 1 if already_matched else 2
        confirmations = 0
        next_network_check = time.monotonic() + NETWORK_NOTICE_CHECK_INTERVAL
        # If the first confirmation check started before deadline and matched,
        # allow one immediate follow-up capture even when that OCR call plus the
        # inter-frame pause crossed a tight deadline (such as 1.2s world prompts).
        while not self.rt.stopped and (time.monotonic() < deadline or confirmations == 1):
            # Two confirmations must come from separate captures, even inside
            # a caller's observation scope.
            with self.rt.observe(fresh=True):
                tutorial_started = time.monotonic()
                tutorial = self.dismiss_tutorial()
                if tutorial is False:
                    return False
                if tutorial:
                    # Finish the overlay before evaluating the underlying page,
                    # then give that page its original transition time.
                    deadline += time.monotonic()-tutorial_started
                    confirmations = 0
                    needed = 2
                    continue
                if dismiss_rewards:
                    reward_started = time.monotonic()
                    reward = self.dismiss_reward()
                    if reward is False:
                        return False
                    if reward:
                        deadline += time.monotonic()-reward_started
                        confirmations = 0
                        needed = 2
                        continue
                matched = self.page_matches(page)
                if (matched and confirmations == 0 and page != "MaaNikki_MainDetected"
                        and not self.unhover()):
                    return False
            if matched:
                confirmations += 1
                if confirmations >= needed:
                    if stable:
                        remaining = max(STABLE_MIN_SECONDS, deadline-time.monotonic())
                        if not self.stable(.98, seconds=remaining, roi=roi):
                            return False
                        if self.rt.stopped:
                            return False
                        if self.page_matches(page):
                            return True
                        confirmations = 0
                        needed = 2
                    else:
                        return True
            else:
                confirmations = 0
                needed = 2
                if time.monotonic() >= next_network_check:
                    network_started = time.monotonic()
                    network = self.dismiss_network_notice()
                    if network is False:
                        return False
                    if network:
                        deadline += time.monotonic()-network_started
                    next_network_check = time.monotonic() + NETWORK_NOTICE_CHECK_INTERVAL
            if time.monotonic() >= deadline and confirmations == 0:
                break
            if not self.rt.pause(.12 if confirmations > 0 else .25):
                return False
        return False

    def enter_page(self, click, destination, *, source=None, recover=None, attempts=3, seconds=5,
                   diagnostic_context=None):
        """Recheck the source or recover it before every bounded entrance retry."""
        events, failed = [], False
        dismiss_rewards = (self.page_name(destination) not in self.REWARD_TARGET_PAGES
                           and self.page_name(source) not in self.REWARD_TARGET_PAGES)
        def failure_frame(attempt, stage):
            return self.rt.diagnostic("page_entry", stage, details={
                "attempt": attempt, "source": self.page_name(source),
                "destination": self.page_name(destination), "events": events[-6:],
                "context": diagnostic_context or {}}) or {}
        # Without a known source, an input can only be submitted once.
        attempts = attempts if source else 1
        try:
            for attempt in range(1, attempts+1):
                if self.rt.stopped:
                    return False
                with self.rt.observe():
                    if self.dismiss_tutorial() is False:
                        return False
                    if dismiss_rewards and self.dismiss_reward() is False:
                        return False
                    destination_visible = self.page_matches(destination)
                    source_visible = bool(source and not destination_visible and self.page_matches(source))
                if destination_visible and self.wait_page(destination, seconds=seconds, already_matched=True):
                    events.append({"type": "arrived", "attempt": attempt, "already_open": True})
                    return True
                # If a visible destination failed confirmation, reclassify the
                # source on a new frame before considering recovery.
                if destination_visible and source:
                    source_visible = self.page_matches(source)
                if source and not source_visible:
                    # Give a late transition time to finish before any recovery input.
                    if self.wait_page(destination, seconds=seconds):
                        events.append({"type": "arrived", "attempt": attempt, "late": True})
                        return True
                    failed = True
                    events.append({"type": "source_unavailable", "attempt": attempt,
                                   **failure_frame(attempt, "source_unavailable")})
                    if not recover:
                        self.rt.log("未确认目标页面或入口所在页面，本项停止。")
                        return False
                    if self.rt.stopped:
                        return False
                    self.rt.log(f"未确认当前页面，正在恢复入口页面（{attempt}/{attempts}）。")
                    recovered = bool(recover())
                    events.append({"type": "recovery", "attempt": attempt, "success": recovered})
                    if self.rt.stopped:
                        return False
                    if self.page_matches(destination) and self.wait_page(destination, seconds=seconds, already_matched=True):
                        events.append({"type": "arrived", "attempt": attempt, "after_recovery": True})
                        return True
                    if not recovered or not self.page_matches(source):
                        continue
                if self.rt.stopped:
                    return False
                submitted = bool(click())
                events.append({"type": "input", "attempt": attempt, "success": submitted})
                if self.wait_page(destination, seconds=seconds):
                    events.append({"type": "arrived", "attempt": attempt})
                    return True
                failed = True
                events.append({"type": "not_arrived", "attempt": attempt,
                               "source_visible": bool(source and self.page_matches(source)),
                               **failure_frame(attempt, "not_arrived")})
                if attempt < attempts:
                    self.rt.log(f"未确认进入目标页面，将重新检查并重试（{attempt+1}/{attempts}）。", detail=True)
            self.rt.log("多次尝试后仍未进入目标页面，本项停止。")
            return False
        finally:
            if failed:
                self.report_entry(source, destination, events)

    @staticmethod
    def page_name(page):
        return getattr(page, "__name__", str(page)) if page else None

    def report_entry(self, source, destination, events):
        try:
            from .settings import ROOT
            from client_config import logs_dir
            directory = logs_dir(ROOT) / "navigation"
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now()
            record = {"time": stamp.isoformat(timespec="seconds"), "operation": "page_entry",
                      "source": self.page_name(source), "destination": self.page_name(destination),
                      "stopped": bool(self.rt.stopped),
                      "status": "stopped" if self.rt.stopped else
                                "recovered" if any(e["type"] == "arrived" for e in events) else "failed",
                      "events": events}
            path = directory / (stamp.strftime("%Y%m%d-%H%M%S-%f")+"-page.json")
            write_json(path, record)
        except (OSError, ValueError):
            self.rt.log("页面进入记录未能保存。")

    def recover_page(self, page):
        """Rebuild known entrance paths through ordinary main recovery."""
        if self.page_matches(page) and self.wait_page(page, already_matched=True):
            return True
        if page == "MaaNikki_MainDetected":
            return self.main()
        if page == "MaaNikki_MenuReady":
            return self.menu()
        if page == "MaaNikki_CalendarReady":
            return self.calendar()
        if page == "MaaNikki_RealmPageReady":
            return self.realm_overview()
        for kind in ("Jihua", "Bless", "Monster", "Weekly"):
            if page == f"MaaNikki_{kind}_PageReady":
                return self.realm(kind.lower())
        if page == "MaaNikki_Xinghai_LookbookReady":
            return self.find_menu_entry(node="MaaNikki_Xinghai_OpenLookbook", scroll=True)
        if page == "MaaNikki_Crown_PageReady":
            return self.find_menu_entry(node="MaaNikki_Crown_Open", scroll=True)
        if page == "MaaNikki_CompendiumReady":
            return self.find_menu_entry(node="MaaNikki_Compendium_Entrance", scroll=True)
        if page == "MaaNikki_Compendium_ClothesReady":
            return (self.recover_page("MaaNikki_CompendiumReady")
                    and self.rt.click_template("MaaNikki_Compendium_ClothesEntrance"))
        if page == "MaaNikki_CompendiumSearchReady":
            return (self.recover_page("MaaNikki_CompendiumReady")
                    and self.rt.click_template("MaaNikki_Compendium_SearchEntrance"))
        if page == "MaaNikki_Monthly_PageReady":
            return self.monthly_page()
        if page == "MaaNikki_Monthly_Start":
            return self.monthly_start()
        return False

    def item_panel_open(self):
        with self.rt.observe():
            return bool(self.rt.hit("MaaNikki_Daily_ItemCategory")
                        or self.rt.hit("MaaNikki_Daily_ItemFinish")
                        or self.rt.hit("MaaNikki_Daily_ItemSetting"))

    def star_collect_world_ready(self):
        with self.rt.observe():
            return bool(self.rt.hit("MaaNikki_MainDetected")
                        and not self.rt.hit("MaaNikki_Home_StarCollectReady")
                        and not self.item_panel_open())

    def leave_star_collect(self):
        with self.preserve_cursor():
            return self.enter_page(lambda: self.rt.key("ability_use", .35),
                                   self.star_collect_world_ready,
                                   source="MaaNikki_Home_StarCollectReady")

    def revive_button(self):
        with self.rt.observe(fresh=True):
            if self.rt.hit("MaaNikki_MainDetected"):
                return None
            button = self.rt.recognize("MaaNikki_Navigation_ReviveButton")
            box = getattr(getattr(button, "best_result", None), "box", None)
        return box if button and button.hit else None

    def revive(self, event=lambda value: None):
        """Return None for other pages; every death screen offers the same button."""
        if self.rt.stopped or self.revive_button() is None:
            return None
        if self.rt.navigation_inputs:
            self.rt.navigation_inputs.release()
        self.rt.log("角色倒下，正在复活。")
        # Recheck after releasing inputs and reporting the interruption, so a
        # focus transition cannot leave a stale death-screen click behind.
        if self.revive_button() is None:
            return None
        self.revived = True
        deadline = time.monotonic()+60
        clicks, last_click_at, need_click = 0, 0.0, True
        restored = False
        while not self.rt.stopped and time.monotonic() < deadline:
            with self.rt.observe(fresh=True):
                tutorial_started = time.monotonic()
                tutorial = self.dismiss_tutorial()
                if tutorial is False:
                    break
                if tutorial:
                    deadline += time.monotonic()-tutorial_started
                    need_click = True
                    continue
                reward_overlay = self.page_matches("MaaNikki_RewardOverlayReady")
                skip_prompt = not reward_overlay and self.rt.hit("MaaNikki_Energy_SkipReward")
                main_ready = not reward_overlay and not skip_prompt and self.page_matches("MaaNikki_MainDetected")
                button = (None if reward_overlay or skip_prompt or main_ready
                          else self.rt.recognize("MaaNikki_Navigation_ReviveButton"))
                box = getattr(getattr(button, "best_result", None), "box", None) if button and button.hit else None
            if reward_overlay:
                if self.dismiss_reward() is not True:
                    break
                event({"type": "revive_reward_dismissed"})
                need_click = True
                continue
            if skip_prompt:
                if not self.rt.key("skip", .5):
                    break
                event({"type": "revive_reward_dismissed"})
                need_click = True
                continue
            if main_ready:
                remaining = min(2.0, max(.5, deadline-time.monotonic()))
                if self.wait_page("MaaNikki_MainDetected", seconds=remaining):
                    if self.dismiss_reward() is False:
                        break
                    if self.page_matches("MaaNikki_MainDetected"):
                        restored = True
                        break
                continue
            if box is not None and clicks < 5 and (need_click or time.monotonic()-last_click_at >= 1.5):
                # Combat drops can open a reward overlay on top of the death
                # screen during or after the first click; re-click Revive once
                # any covering popup is dismissed or if fade-in ignored the click.
                clicked = bool(self.click_box(box))
                clicks += 1
                last_click_at = time.monotonic()
                need_click = False
                event({"type": "revive", "clicked": clicked, "attempt": clicks})
                if not clicked:
                    break
                continue
            if not self.rt.pause(.25):
                break
        event({"type": "revive_recovered", "success": restored, "attempts": clicks})
        if not restored and not self.rt.stopped:
            self.rt.diagnostic("revive", "未能完成复活并返回主界面。")
        return restored

    def main(self, event=lambda value: None):
        self.revived = False
        # Reward layers can leave underlying page features visible. Close the
        # confirmed overlay before accepting the world or sending Esc.
        if self.dismiss_reward(allow_upgrade_result=True) is False:
            return False
        if self.dismiss_realm_confirm() is False:
            return False
        # The chat icon remains visible in star sensing and is insufficient
        # to establish that ordinary world controls are available.
        with self.rt.observe():
            star_collect = self.rt.hit("MaaNikki_Home_StarCollectReady")
        if star_collect:
            return self.leave_star_collect()
        if self.page_matches("MaaNikki_MainDetected"):
            if self.wait_page("MaaNikki_MainDetected", already_matched=True):
                return True
        deadline, escapes = time.monotonic()+15, 0
        # Match the existing teleport wait budget. Loading has its own bounded
        # allowance and does not consume the time used to navigate UI layers.
        loading_remaining = 60.0
        while not self.rt.stopped:
            observed_at = time.monotonic()
            # Reclassify before every input; animated backgrounds need not stop.
            with self.rt.observe():
                tutorial_started = time.monotonic()
                tutorial = self.dismiss_tutorial()
                if tutorial is False:
                    return False
                if tutorial:
                    deadline += time.monotonic()-tutorial_started
                    continue
                if self.rt.hit("MaaNikki_Home_StarCollectReady"):
                    page = "star_collect"
                elif self.rt.hit("MaaNikki_RewardOverlayReady") or self.rt.hit("MaaNikki_Pursuit_UpgradeResult"):
                    page = "reward_overlay"
                elif self.rt.hit("MaaNikki_Bless_Cancel"):
                    page = "realm_confirm"
                elif self.asset("ButtonDungeonQuitOK", threshold=.75, method=cv2.TM_CCOEFF_NORMED):
                    page = "quit_confirm"
                elif self.star_collect_world_ready():
                    page = "main"
                elif self.rt.hit("MaaNikki_Navigation_ReviveButton"):
                    page = "death"
                elif self.asset("IconDungeonFeature", threshold=.9, gray=(230, 255), method=cv2.TM_CCORR_NORMED):
                    page = "dungeon"
                elif self.rt.hit("MaaNikki_Energy_SkipReward"):
                    page = "reward"
                elif self.asset("IconUILoading", threshold=.99, method=cv2.TM_CCORR_NORMED):
                    page = "loading"
                else:
                    modal_overrides = any(
                        name in self.__dict__ for name in (
                            "safe_area_confirm_box",
                            "expired_notice_confirm_box",
                            "disconnect_notice_box",
                            "network_notice_box",
                            "blessing_overflow_cancel_box",
                            "missing_resource_modal",
                        )
                    )
                    if modal_overrides:
                        safe_area_box = self.safe_area_confirm_box()
                        expired_notice_box = (
                            None if safe_area_box is not None else self.expired_notice_confirm_box()
                        )
                        disconnect_notice_box = (
                            None if (safe_area_box is not None or expired_notice_box is not None)
                            else self.disconnect_notice_box()
                        )
                        network_notice_box = (
                            None
                            if (safe_area_box is not None
                                or expired_notice_box is not None
                                or disconnect_notice_box is not None)
                            else self.network_notice_box()
                        )
                        decompose_tutorial_target = (
                            None
                            if (safe_area_box is not None
                                or expired_notice_box is not None
                                or disconnect_notice_box is not None
                                or network_notice_box is not None)
                            else self.blessing_decompose_tutorial_target()
                        )
                        blessing_overflow_box = (
                            None
                            if (safe_area_box is not None
                                or expired_notice_box is not None
                                or disconnect_notice_box is not None
                                or network_notice_box is not None
                                or decompose_tutorial_target is not None)
                            else self.blessing_overflow_cancel_box()
                        )
                        missing_resource_info = (
                            None
                            if (safe_area_box is not None
                                or expired_notice_box is not None
                                or disconnect_notice_box is not None
                                or network_notice_box is not None
                                or decompose_tutorial_target is not None
                                or blessing_overflow_box is not None)
                            else self.missing_resource_modal()
                        )
                    else:
                        # All 6 centered modal ROIs lie inside CENTER_MODAL_OCR_ROI and each
                        # parser enforces its own screen-space coordinate anchors; scan once.
                        center_rows = self._modal_ocr_rows(CENTER_MODAL_OCR_ROI, skip_main_check=True)
                        safe_area_box = (
                            find_safe_area_confirm_box(center_rows) if center_rows is not None else None
                        )
                        expired_notice_box = (
                            None if (safe_area_box is not None or center_rows is None)
                            else find_expired_notice_confirm_box(center_rows)
                        )
                        if safe_area_box is not None or expired_notice_box is not None or center_rows is None:
                            disconnect_notice_box = None
                        else:
                            disconnect_notice_box, disconnect_kind = _find_disconnect_notice_detail(center_rows)
                            if disconnect_notice_box is not None and disconnect_kind is not None:
                                self._last_disconnect_kind = disconnect_kind
                        network_notice_box = (
                            None
                            if (safe_area_box is not None
                                or expired_notice_box is not None
                                or disconnect_notice_box is not None
                                or center_rows is None)
                            else find_network_notice_confirm_box(center_rows)
                        )
                        decompose_tutorial_target = (
                            None
                            if (safe_area_box is not None
                                or expired_notice_box is not None
                                or disconnect_notice_box is not None
                                or network_notice_box is not None)
                            else self.blessing_decompose_tutorial_target()
                        )
                        blessing_overflow_box = (
                            None
                            if (safe_area_box is not None
                                or expired_notice_box is not None
                                or disconnect_notice_box is not None
                                or network_notice_box is not None
                                or decompose_tutorial_target is not None
                                or center_rows is None)
                            else find_blessing_overflow_cancel_box(center_rows)
                        )
                        missing_resource_info = (
                            None
                            if (safe_area_box is not None
                                or expired_notice_box is not None
                                or disconnect_notice_box is not None
                                or network_notice_box is not None
                                or decompose_tutorial_target is not None
                                or blessing_overflow_box is not None
                                or center_rows is None)
                            else find_missing_resource_modal(center_rows)
                        )
                    if safe_area_box is not None:
                        page = "safe_area_return"
                    elif expired_notice_box is not None:
                        page = "expired_notice"
                    elif disconnect_notice_box is not None:
                        page = "disconnect_notice"
                    elif network_notice_box is not None:
                        page = "network_notice"
                    elif decompose_tutorial_target is not None:
                        page = "decompose_tutorial"
                    elif blessing_overflow_box is not None:
                        page = "blessing_overflow"
                    elif missing_resource_info is not None:
                        page = "missing_resource"
                    else:
                        page = "unknown"
            if page == "star_collect":
                return self.leave_star_collect()
            elif page == "main":
                if self.wait_page("MaaNikki_MainDetected", seconds=2):
                    return True
                if time.monotonic() >= deadline:
                    break
                continue
            elif page == "loading":
                if loading_remaining <= 0:
                    self.rt.diagnostic("main_loading_timeout", "返回主界面时场景加载超过60秒")
                    self.rt.log("场景加载超过60秒，本项停止。")
                    return False
                if not self.rt.pause(min(.5, loading_remaining)):
                    return False
                elapsed = time.monotonic()-observed_at
                loading_remaining -= elapsed
                deadline += elapsed
                continue
            elif page == "disconnect_notice":
                self.abort_on_disconnect()
            elif time.monotonic() >= deadline:
                break
            elif page == "death":
                return bool(self.revive(event))
            elif page == "quit_confirm":
                if not self.click_asset("ButtonDungeonQuitOK", threshold=.75,
                                        method=cv2.TM_CCOEFF_NORMED, attempts=1):
                    return False
            elif page == "dungeon":
                if not (self.rt.key("exit", 0)
                        and self.wait_page(asset="ButtonDungeonQuitOK", threshold=.75)
                        and self.click_asset("ButtonDungeonQuitOK", attempts=1)):
                    return False
            elif page == "reward_overlay":
                if self.dismiss_reward(allow_upgrade_result=True) is not True:
                    return False
            elif page == "realm_confirm":
                if self.dismiss_realm_confirm() is not True:
                    return False
            elif page == "reward":
                if not self.rt.key("skip", .5):
                    return False
            elif page == "expired_notice":
                if self.dismiss_expired_notice(box=expired_notice_box) is not True:
                    return False
            elif page == "network_notice":
                if self.dismiss_network_notice(box=network_notice_box) is not True:
                    return False
            elif page == "safe_area_return":
                if self.dismiss_safe_area_return(box=safe_area_box, event=event) is not True:
                    return False
            elif page == "decompose_tutorial":
                if self.dismiss_blessing_decompose_tutorial(target=decompose_tutorial_target) is not True:
                    return False
            elif page == "blessing_overflow":
                if self.dismiss_blessing_overflow(box=blessing_overflow_box) is not True:
                    return False
            elif page == "missing_resource":
                if self.dismiss_missing_resource_modal(info=missing_resource_info) is not True:
                    return False
            else:
                if self.page_matches("MaaNikki_MainDetected"):
                    continue
                if escapes >= 8:
                    break
                escapes += 1
                if not self.rt.key("menu", .35):
                    return False
            if self.wait_page("MaaNikki_MainDetected", seconds=min(1.5, max(0, deadline-time.monotonic()))):
                return True
        return False

    def back_to(self, destination):
        """Follow verified parents; no page cache or blind Esc sequence."""
        with self.rt.observe():
            already_open = self.rt.hit(destination)
            frame = None if already_open else self.rt.frame()
        if already_open:
            return self.wait_page(destination, already_matched=True)
        if frame is None:
            return False
        for node in self.PAGE_PARENTS:
            route, current = [], node
            while current in self.PAGE_PARENTS:
                current = self.PAGE_PARENTS[current]
                route.append(current)
                if current == destination:
                    break
            if not route or route[-1] != destination:
                continue
            result = self.rt.recognize(node, image=frame)
            if not result or not result.hit:
                continue
            if (node in ("MaaNikki_Bless_PageReady", "MaaNikki_Monster_PageReady", "MaaNikki_Weekly_PageReady")
                    and self.dismiss_realm_confirm() is False):
                return False
            for parent in route:
                if not self.enter_page(lambda: self.rt.key("menu", 0), parent,
                                       source=node, attempts=1):
                    return False
                node = parent
            return True
        return False

    def calendar(self):
        if self.back_to("MaaNikki_CalendarReady"):
            return True
        if self.main() and self.enter_page(lambda: self.rt.key("calendar", 0),
                "MaaNikki_CalendarReady", source="MaaNikki_MainDetected", recover=self.main):
            return True
        self.rt.log("未能进入奇想日历，请检查当前游戏页面。")
        return False

    @staticmethod
    def _wardrobe_tab_underline_bright(frame, x0, x1):
        """Return True when the active tab's crisp bright bottom highlight line is lit."""
        if frame is None:
            return False
        left = max(0, int(x0))
        right = min(frame.shape[1], int(x1))
        if right <= left:
            return False
        patch = frame[63:67, left:right]
        if patch.size == 0:
            return False
        val = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)[..., 2]
        return float((val >= 225).mean()) >= .45

    def _wardrobe_ocr_tab_active(self, frame, active_node, inactive_node):
        """Fallback active-tab check for custom wardrobe backgrounds via OCR + bright underline."""
        if frame is None or not self.rt.hit("MaaNikki_Wardrobe_TextReady", image=frame):
            return False
        active_res = self.rt.recognize(active_node, image=frame)
        active_box = getattr(active_res.best_result, "box", None) if active_res and active_res.hit else None
        if active_box is None or len(active_box) != 4:
            return False
        active_cx = round(active_box[0] + active_box[2] / 2)
        if not self._wardrobe_tab_underline_bright(frame, active_cx - 50, active_cx + 50):
            return False
        inactive_res = self.rt.recognize(inactive_node, image=frame)
        inactive_box = getattr(inactive_res.best_result, "box", None) if inactive_res and inactive_res.hit else None
        if inactive_box is None or len(inactive_box) != 4:
            return False
        inactive_cx = round(inactive_box[0] + inactive_box[2] / 2)
        if self._wardrobe_tab_underline_bright(frame, inactive_cx - 50, inactive_cx + 50):
            return False
        return True

    def wardrobe_page_visible(self):
        """Confirm the Dress-Up (换装) tab is actively selected, not Ability Config or another UI."""
        with self.rt.observe():
            frame = self.rt.frame()
            if frame is None:
                return False
            # Mean-subtracted correlation plus the active tab's bright white
            # bottom highlight line rejects both non-wardrobe pages and warm
            # sunset wardrobe backgrounds where unselected tabs are gold-tinted.
            box = self.asset("IconWardrobeFeature", image=frame, threshold=.78,
                             method=cv2.TM_CCOEFF_NORMED)
            if box and self._wardrobe_tab_underline_bright(frame, box[0] + 8, box[0] + box[2] - 8):
                return True
            return self._wardrobe_ocr_tab_active(
                frame, "MaaNikki_Wardrobe_DressTab", "MaaNikki_Wardrobe_AbilityTab"
            )

    def ability_page_visible(self):
        """Confirm the Ability Config (能力配置) tab is actively selected."""
        with self.rt.observe():
            frame = self.rt.frame()
            if frame is None:
                return False
            if self.asset("ButtonDungeonQuitOK", image=frame, threshold=.75,
                          method=cv2.TM_CCOEFF_NORMED):
                return False
            # Unmasked TM_CCORR_NORMED >= 0.99 falsely matched unselected warm-lit
            # 能力配置 tabs on the 换装 page and bright non-wardrobe headers; require
            # mean-subtracted CCOEFF >= 0.78 plus the active tab's bright underline.
            box = self.asset("IconAbilityFeature", image=frame, threshold=.78,
                             method=cv2.TM_CCOEFF_NORMED)
            if box and self._wardrobe_tab_underline_bright(frame, box[0] + 8, box[0] + box[2] - 8):
                return True
            return self._wardrobe_ocr_tab_active(
                frame, "MaaNikki_Wardrobe_AbilityTab", "MaaNikki_Wardrobe_DressTab"
            )

    def ability_page(self):
        # The centered top tab bar shifts right by half a tab pitch (+63px) when
        # the fourth tab (战斗配置) is not unlocked; the catalog ROIs span both
        # 3-tab and 4-tab positions while requiring the active-tab highlight.
        if self.page_matches(self.ability_page_visible) and self.wait_page(self.ability_page_visible, already_matched=True):
            return True
        def open_wardrobe():
            return self.main() and self.enter_page(
                lambda: self.rt.key("dress", 0), self.wardrobe_page_visible,
                source="MaaNikki_MainDetected", recover=self.main)
        if open_wardrobe() and self.enter_page(
                lambda: self.rt.key("ability_config", 0), self.ability_page_visible,
                source=self.wardrobe_page_visible, recover=open_wardrobe):
            return True
        self.rt.log("未能进入能力配置，请检查换装页面及「游戏键位」中的换装按键是否与游戏内一致；若仍是旧版界面，请先接取“变强吧大喵”任务。")
        return False

    def open_map(self, event=lambda value: None, *, attempts=3, seconds=5):
        """Retry only from a confirmed main page; never toggle an unknown page."""
        node = "MaaNikki_Navigation_MapFeature"
        if self.rt.hit(node) and self.wait_page(node, seconds=seconds, already_matched=True):
            return True
        if not self.main():
            self.map_failure(0, "main_unavailable", event)
            return False
        attempt = 0
        def open_once():
            nonlocal attempt
            attempt += 1
            event({"type": "map_open_attempt", "attempt": attempt})
            return self.rt.key("map", 0)
        if self.enter_page(open_once, node, source="MaaNikki_MainDetected", recover=self.main,
                           attempts=attempts, seconds=seconds):
            event({"type": "map_opened", "attempt": attempt})
            return True
        self.map_failure(attempt, "not_detected_after_retries", event)
        return False

    def map_failure(self, attempt, reason, event, stage="open"):
        frame = self.rt.capture()
        record = {"type": f"map_{stage}_failure", "attempt": attempt, "reason": reason}
        if frame is not None:
            main = self.rt.recognize("MaaNikki_MainDetected", image=frame)
            record["main_detected"] = bool(main and main.hit)
        record["evidence"] = self.rt.diagnostic("map_"+stage, reason, image=frame,
                                                details={"attempt": attempt,
                                                         "main_detected": record.get("main_detected")})
        event(record)

    def realm(self, kind):
        prefix = {"jihua": "Jihua", "bless": "Bless", "monster": "Monster", "weekly": "Weekly"}[kind]
        destination = f"MaaNikki_{prefix}_PageReady"
        if self.rt.hit(destination) and self.wait_page(destination, already_matched=True):
            return True
        if (self.realm_overview() and self.rt.click_template(f"MaaNikki_{prefix}_Entrance")):
            return True
        self.rt.log("未能进入所选幻境页面，本次没有注入活跃能量。")
        return False

    def realm_overview(self):
        if self.page_matches("MaaNikki_RealmPageReady") and self.wait_page("MaaNikki_RealmPageReady", already_matched=True):
            return True
        return self.calendar() and self.rt.click_template("MaaNikki_Jihua_Huanjing")

    def monthly_page(self):
        destination = "MaaNikki_Monthly_PageReady"
        if self.page_matches(destination) and self.wait_page(destination, already_matched=True):
            return True
        if not self.monthly_start():
            return self.wait_page(destination)
        if self.page_matches(destination):
            return self.wait_page(destination, already_matched=True)
        return self.rt.click_template("MaaNikki_Monthly_Start")

    def monthly_start(self):
        """Recover the introduction/start page without submitting Start again."""
        destination = "MaaNikki_Monthly_PageReady"
        if self.page_matches("MaaNikki_Monthly_Start") and self.wait_page("MaaNikki_Monthly_Start", already_matched=True):
            return True
        if not (self.main() and self.rt.key("monthly", 0)):
            return False
        # In Home, the shortcut can point to the unavailable Paradise season.
        # Try it once, then use Travel's own menu entrance without teleporting.
        # A missing shortcut landing is expected here; only failure of the
        # independent menu entrance should report a page-entry failure.
        if not self.wait_page("MaaNikki_Monthly_Opened", seconds=5):
            if self.rt.stopped:
                return False
            # Home's shortcut points to Paradise. Retain a confirmed return
            # to the world/menu so Travel will not try that entrance again.
            def returned():
                with self.rt.observe():
                    return (self.page_matches("MaaNikki_MainDetected")
                            or self.page_matches("MaaNikki_MenuReady"))
            if self.wait_page(returned, seconds=1.5):
                self.monthly_paradise_unavailable = True
            self.rt.log("快捷入口未打开，正在从美鸭梨菜单查找奇迹之旅。", detail=True)
            if not self.find_menu_entry(node="MaaNikki_Monthly_MenuEntrance", scroll=True):
                if not self.rt.stopped:
                    self.rt.diagnostic("monthly_menu_entry", "未能从美鸭梨菜单进入奇迹之旅")
                return False
        if self.page_matches(destination):
            return False
        return self.monthly_intro_start()

    def monthly_intro_start(self):
        """Resolve the version intro via 3s long-press skip for direct and Paradise entrances."""
        def settled():
            with self.rt.observe():
                return (self.page_matches("MaaNikki_Monthly_Start")
                        or self.page_matches("MaaNikki_Monthly_PageReady"))

        for attempt in range(2):
            if self.rt.stopped:
                return False
            with self.rt.observe(fresh=True):
                if (self.page_matches("MaaNikki_Monthly_PageReady")
                        and self.wait_page("MaaNikki_Monthly_PageReady", already_matched=True)):
                    return True
                if (self.page_matches("MaaNikki_Monthly_Start")
                        and self.wait_page("MaaNikki_Monthly_Start", already_matched=True)):
                    return True
                can_skip = self.rt.hit("MaaNikki_Monthly_IntroSkip")
            if not can_skip:
                break
            if attempt == 0:
                self.rt.log("正在长按跳过奇迹之旅开场动画。", detail=True)
            if not self.rt.hold("skip", 3):
                return False
            if self.wait_page(settled, seconds=5):
                return True
        return self.wait_page(settled, seconds=5)
