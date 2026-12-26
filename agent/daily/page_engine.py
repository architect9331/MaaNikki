"""Core template/OCR matching, scroll-search, and page state-machine engine."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
import json
import math
from pathlib import Path
import re
import sys

import cv2
import numpy as np

from client_config import node_action_params as parameters
from file_io import write_json
from performance import count, measure
from task_control import task_time as time
from vision import prepared_template
from .modal_handlers import NETWORK_NOTICE_CHECK_INTERVAL

# stable() needs four similar frames. A macOS capture takes ~0.5s, so the short
# remainder of a wait_page deadline cannot hold four of them there.
STABLE_MIN_SECONDS = 2.5 if sys.platform == "darwin" else 0.6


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


class PageEngineMixin:
    """Screenshot template/OCR recognition, scroll search, and page transition helpers."""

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
        **{
            f"MaaNikki_{kind}_PageReady": "MaaNikki_RealmPageReady"
            for kind in ("Jihua", "Bless", "Monster", "Weekly")
        },
    }

    @contextmanager
    def cache_assets(self):
        """Snapshot static asset configuration only for a resident helper run."""
        previous = (
            self._asset_definitions,
            self._asset_paths,
            getattr(self, "_asset_context", None),
            getattr(self, "_asset_resource", None),
            getattr(self, "_asset_image_root", None),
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
        node = "MaaNikki_Asset_" + name.lower()
        if self._asset_definitions is None:
            count("asset.config_queries")
            return fields(self.rt.context, node)
        if getattr(self, "_asset_context", None) is not self.rt.context:
            self._asset_context = self.rt.context
            self._asset_definitions.clear()
        if name not in self._asset_definitions:
            count("asset.config_queries")
            self._asset_definitions[name] = fields(self.rt.context, node)
        else:
            count("asset.config_reused")
        return self._asset_definitions[name]

    def asset_path(self, template_path):
        if getattr(self, "_asset_resource", None) != self.resource:
            self._asset_resource = self.resource
            self._asset_image_root = (self.resource / "image").resolve()
            if self._asset_paths is not None:
                self._asset_paths.clear()
        if self._asset_paths is not None and template_path in self._asset_paths:
            return self._asset_paths[template_path]
        image_root = getattr(self, "_asset_image_root", None) or (self.resource / "image").resolve()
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
        if float(cv2.matchTemplate(before, after, cv2.TM_CCORR_NORMED)[0, 0]) <= 0.99:
            return False
        if float(cv2.absdiff(before, after).mean()) <= 1.5:
            return True
        return float(cv2.matchTemplate(before, after, cv2.TM_CCOEFF_NORMED)[0, 0]) > 0.95

    def stable(self, threshold=0.9995, seconds=5, roi=None):
        end, previous = time.monotonic() + seconds, None
        unchanged_since, confirmations = time.monotonic(), 0
        while not self.rt.stopped and time.monotonic() < end:
            frame = self.rt.capture()
            if frame is None:
                return False
            if roi:
                x, y, w, h = roi
                frame = frame[y:y + h, x:x + w]
            if self.similarity(previous, frame) <= threshold:
                unchanged_since, confirmations = time.monotonic(), 0
            confirmations += 1
            if confirmations > 3 and time.monotonic() - unchanged_since > 0.25:
                return True
            previous = frame
            if not self.rt.pause(0.1):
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
            mask = cv2.inRange(
                cv2.cvtColor(frame[y:y + h, x:x + w], cv2.COLOR_BGR2HSV),
                np.array(color[0], dtype=np.uint8),
                np.array(color[1], dtype=np.uint8),
            )
            crop_bgr = cv2.cvtColor(mask, cv2.COLOR_GRAY2BGR)
            return self.rt.text([0, 0, w, h], image=crop_bgr)
        return self.rt.text(roi, image=frame)

    @measure("recognition.asset")
    def asset_boxes(
        self,
        name,
        image=None,
        roi=None,
        scale=1,
        threshold=0.75,
        color=None,
        count=1,
        gray=None,
        gray_limit=None,
        method=None,
        stroke_dilate=0,
    ):
        if self.rt.image_current(image) is False:
            return []
        data = catalog(self.resource)["assets"][name]
        definition = self.asset_definition(name)
        if method is None:
            method = definition.get(
                "method",
                cv2.TM_CCORR_NORMED if name.startswith(("Icon", "Button")) else cv2.TM_CCOEFF_NORMED,
            )
        gray = gray or gray_limit or definition.get("gray_limit")
        template_path = definition.get("template", data["template"])
        if isinstance(template_path, list):
            template_path = template_path[0] if template_path else None
        if not template_path:
            return []
        if template_path.startswith("nikki/"):
            scale = 1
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
        target = frame[y:y + h, x:x + w]
        if color:
            target = cv2.inRange(cv2.cvtColor(target, cv2.COLOR_BGR2HSV), np.array(color[0]), np.array(color[1]))
        elif gray:
            target = cv2.threshold(cv2.cvtColor(target, cv2.COLOR_BGR2GRAY), gray[0], gray[1], cv2.THRESH_BINARY)[1]
        if stroke_dilate and (color or gray):
            kernel = np.ones((stroke_dilate, stroke_dilate), np.uint8)
            target = cv2.dilate(target, kernel)
            template = cv2.dilate(template, kernel)
            if mask is not None:
                mask = cv2.dilate(mask, kernel)
        if target.shape[0] < template.shape[0] or target.shape[1] < template.shape[1]:
            return []
        with measure("recognition.match." + name):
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
            boxes.append([x + px, y + py, tw, th])
            if len(boxes) == count:
                break
            top, left = max(0, py - th), max(0, px - tw)
            bottom, right = min(rates.shape[0], py + th + 1), min(rates.shape[1], px + tw + 1)
            yy, xx = np.indices((bottom - top, right - left))
            overlap = np.maximum(0, tw - np.abs(xx + left - px)) * np.maximum(0, th - np.abs(yy + top - py))
            view = rates[top:bottom, left:right]
            view[overlap > tw * th * 0.5] = -1
        self.rt.evidence.observe(
            "asset",
            name=name,
            roi=roi,
            threshold=threshold,
            score=best_score,
            hit=bool(boxes),
            template=template_path,
            method=method,
            scale=scale,
            gray=gray,
            color=color,
            stroke_dilate=stroke_dilate,
        )
        return boxes

    def asset(self, name, **kwargs):
        boxes = self.asset_boxes(name, **kwargs)
        return boxes[0] if boxes else None

    def walking(self, image=None):
        return bool(
            self.asset(
                "IconMovementWalk",
                image=image,
                threshold=0.9,
                method=cv2.TM_CCORR_NORMED,
                color=([0, 0, 210], [180, 50, 255]),
            )
        )

    def lightspot_jump_ready(self, image=None):
        return bool(self.asset("IconLightSpotJump", image=image, threshold=0.68, method=cv2.TM_CCOEFF_NORMED))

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
                    return self.click_box(box, focus_generation=focus_gen) and self.rt.pause(0.15)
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
        limit = definition.get("threshold", 0.75)
        limit = limit[0] if isinstance(limit, list) else limit
        deadline = time.monotonic() + seconds
        frame = None
        self.last_pickup_frame = None
        self.last_pickup_diagnostics = {"roi": list(roi), "best_score": 0.0, "method": "none"}
        while not self.rt.stopped and time.monotonic() < deadline:
            frame = self.rt.capture()
            if frame is None:
                return False
            self.last_pickup_frame = frame
            x, y, w, h = roi
            crop = cv2.cvtColor(frame[y:y + h, x:x + w], cv2.COLOR_BGR2GRAY)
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
            if not self.rt.pause(0.2):
                return False
        found = bool(frame is not None and not self.rt.stopped and self.rt.text(roi, "拾取", image=frame))
        if found:
            self.last_pickup_diagnostics["method"] = "pickup_text"
        return found

    @staticmethod
    def next_page_amount(roi, windows_amount=-600):
        if sys.platform != "darwin":
            return windows_amount
        return -max(40, min(abs(windows_amount), round(roi[3] * 0.6 / 2.1)))

    def scroll(self, roi, amount, *, paged=False):
        x, y, w, h = roi
        target = [round(x + w / 2), round(y + h / 2)] if paged else [x + w - 8, y + h - 8]
        if paged:
            amount = 120 if amount > 0 else -120 if amount < 0 else 0
        if not (self.rt.action("TouchMove", target=target) and self.rt.pause(0.3 if paged else 0.15)):
            return False
        if not (self.rt.action("Scroll", target=target, dx=0, dy=amount) and self.rt.pause(0.6 if paged else 0.2)):
            return False
        if sys.platform == "darwin":
            return self.unhover() and self.rt.pause(0.15)
        return True

    def find(
        self,
        *,
        roi,
        text=None,
        pattern=None,
        node=None,
        asset=None,
        scale=1,
        threshold=0.75,
        color=None,
        method=None,
        variants=None,
        exact=False,
        scroll=True,
        click=True,
        scroll_roi=None,
        paged=False,
    ):
        """Search current view, then top to bottom; optionally return the box without clicking."""
        if node:
            definition = fields(self.rt.context, node)
            roi = definition.get("roi", roi)
            text = definition.get("expected", text)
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
                    box = self.asset(
                        asset, image=image, roi=roi, scale=cand_scale,
                        threshold=cand_threshold, color=cand_color, method=method,
                    )
                    if box:
                        break
            else:
                if node:
                    result = self.rt.recognize(node, {"roi": roi}, image=image)
                    box = list(result.box) if result and result.hit else None
                else:
                    expected = pattern if pattern is not None else ("^" + re.escape(text) + "$" if exact else re.escape(text))
                    if color:
                        x, y, w, h = roi
                        filtered = cv2.inRange(
                            cv2.cvtColor(image[y:y + h, x:x + w], cv2.COLOR_BGR2HSV),
                            np.array(color[0], dtype=np.uint8),
                            np.array(color[1], dtype=np.uint8),
                        )
                        crop_bgr = cv2.cvtColor(filtered, cv2.COLOR_GRAY2BGR)
                        result = self.rt.recognize(
                            "MaaNikki_Daily_OCR", {"roi": [0, 0, w, h], "expected": expected}, image=crop_bgr
                        )
                        box = (
                            [result.box[0] + x, result.box[1] + y, result.box[2], result.box[3]]
                            if result and result.hit else None
                        )
                    else:
                        result = self.rt.recognize("MaaNikki_Daily_OCR", {"roi": roi, "expected": expected}, image=image)
                        box = list(result.box) if result and result.hit else None
            if box:
                if not click:
                    return box
                try:
                    if node and parameters(self.rt.context, node).get("ready"):
                        return self.rt.click_template(node)
                    return self.click_box(box, focus_generation=frame_gen)
                except ForegroundChanged:
                    self.rt.invalidate_frame()
                    continue
            if not scroll:
                return False
            x, y, w, h = scroll_roi
            before = raw_image[y:y + h, x:x + w].copy()
            if not reset:
                for _ in range(12):
                    if not self.scroll(scroll_roi, 1800, paged=paged):
                        return False
                    self.rt.check_focus()
                    next_gen = self.rt._focus_generation
                    frame = self.rt.capture()
                    if frame is None:
                        return False
                    current = frame[y:y + h, x:x + w]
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
            current = frame[y:y + h, x:x + w]
            similarity = self.similarity(before, current)
            if paged:
                self.rt.evidence.observe("menu_scroll", direction="next", similarity=similarity)
            if self.scroll_unchanged(before, current):
                scroll = False
            next_image = frame
            scroll_steps += 1
        return False

    def feature(self, *, asset=None, text=None, roi=None, **options):
        """Adapt existing local features to the shared page checks."""
        if (asset is None) == (text is None):
            raise ValueError("页面特征必须指定图像或文字。")
        if text is not None and roi is None:
            raise ValueError("文字页面特征必须指定识别区域。")

        def check():
            return self.asset(asset, roi=roi, **options) if asset else self.rt.text(roi, text)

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
    def wait_page(
        self,
        node=None,
        *,
        asset=None,
        text=None,
        threshold=0.99,
        seconds=5,
        roi=None,
        stable=False,
        allow_reward=False,
        already_matched=False,
    ):
        """Confirm a page twice; image stability is an optional local requirement."""
        page = node
        if asset or text:
            page = self.feature(asset=asset, text=text, roi=roi, threshold=threshold, method=cv2.TM_CCORR_NORMED)
        if page is None:
            raise ValueError("缺少目标页面特征。")
        if stable and roi is None:
            roi = self.roi(asset) if asset else fields(self.rt.context, node).get("roi")
        if stable and roi is None:
            raise ValueError("页面稳定检查必须指定局部区域。")
        dismiss_rewards = not allow_reward and self.page_name(page) not in self.REWARD_TARGET_PAGES
        deadline = time.monotonic() + seconds
        needed = 1 if already_matched else 2
        confirmations = 0
        next_network_check = time.monotonic() + NETWORK_NOTICE_CHECK_INTERVAL
        while not self.rt.stopped and (time.monotonic() < deadline or confirmations == 1):
            with self.rt.observe(fresh=True):
                tutorial_started = time.monotonic()
                tutorial = self.dismiss_tutorial()
                if tutorial is False:
                    return False
                if tutorial:
                    deadline += time.monotonic() - tutorial_started
                    confirmations = 0
                    needed = 2
                    continue
                if dismiss_rewards:
                    reward_started = time.monotonic()
                    reward = self.dismiss_reward()
                    if reward is False:
                        return False
                    if reward:
                        deadline += time.monotonic() - reward_started
                        confirmations = 0
                        needed = 2
                        continue
                matched = self.page_matches(page)
                if matched and confirmations == 0 and page != "MaaNikki_MainDetected" and not self.unhover():
                    return False
            if matched:
                confirmations += 1
                if confirmations >= needed:
                    if stable:
                        remaining = max(STABLE_MIN_SECONDS, deadline - time.monotonic())
                        if not self.stable(0.98, seconds=remaining, roi=roi):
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
                        deadline += time.monotonic() - network_started
                    next_network_check = time.monotonic() + NETWORK_NOTICE_CHECK_INTERVAL
            if time.monotonic() >= deadline and confirmations == 0:
                break
            if not self.rt.pause(0.12 if confirmations > 0 else 0.25):
                return False
        return False

    def enter_page(
        self,
        click,
        destination,
        *,
        source=None,
        recover=None,
        attempts=3,
        seconds=5,
        diagnostic_context=None,
    ):
        """Recheck the source or recover it before every bounded entrance retry."""
        events, failed = [], False
        dismiss_rewards = (
            self.page_name(destination) not in self.REWARD_TARGET_PAGES
            and self.page_name(source) not in self.REWARD_TARGET_PAGES
        )

        def failure_frame(attempt, stage):
            return self.rt.diagnostic(
                "page_entry",
                stage,
                details={
                    "attempt": attempt,
                    "source": self.page_name(source),
                    "destination": self.page_name(destination),
                    "events": events[-6:],
                    "context": diagnostic_context or {},
                },
            ) or {}

        attempts = attempts if source else 1
        try:
            for attempt in range(1, attempts + 1):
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
                if destination_visible and source:
                    source_visible = self.page_matches(source)
                if source and not source_visible:
                    if self.wait_page(destination, seconds=seconds):
                        events.append({"type": "arrived", "attempt": attempt, "late": True})
                        return True
                    failed = True
                    events.append({"type": "source_unavailable", "attempt": attempt, **failure_frame(attempt, "source_unavailable")})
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
                events.append({
                    "type": "not_arrived",
                    "attempt": attempt,
                    "source_visible": bool(source and self.page_matches(source)),
                    **failure_frame(attempt, "not_arrived"),
                })
                if attempt < attempts:
                    self.rt.log(f"未确认进入目标页面，将重新检查并重试（{attempt + 1}/{attempts}）。", detail=True)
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
            record = {
                "time": stamp.isoformat(timespec="seconds"),
                "operation": "page_entry",
                "source": self.page_name(source),
                "destination": self.page_name(destination),
                "stopped": bool(self.rt.stopped),
                "status": (
                    "stopped" if self.rt.stopped
                    else ("recovered" if any(e["type"] == "arrived" for e in events) else "failed")
                ),
                "events": events,
            }
            path = directory / (stamp.strftime("%Y%m%d-%H%M%S-%f") + "-page.json")
            write_json(path, record)
        except (OSError, ValueError):
            self.rt.log("页面进入记录未能保存。")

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
            if (
                node in ("MaaNikki_Bless_PageReady", "MaaNikki_Monster_PageReady", "MaaNikki_Weekly_PageReady")
                and self.dismiss_realm_confirm() is False
            ):
                return False
            for parent in route:
                if not self.enter_page(lambda: self.rt.key("menu", 0), parent, source=node, attempts=1):
                    return False
                node = parent
            return True
        return False
