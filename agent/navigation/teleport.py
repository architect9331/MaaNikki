"""Map transport: browse, select detail/list, confirm, then wait for arrival."""
from __future__ import annotations
import math
import re
from task_control import task_time as time
import cv2
from core.regions import (
    PROVINCE_FIRST_REGION,
    detect_map_mismatch,
    is_known_non_home_region,
)
from game_view import require_game_frame
from .geometry import route_distance
from .models import NavigationError, NavigationLockedError, NavigationMapMismatchError
from .vision import Locator, Pose
from .matching import luma, match_map

POINT_DETAIL_DELAY = .12
LOCKED_SPIRE_LABEL = "未解锁的流转之柱"


def terrain_pan(dx, dy):
    # Move most of the remaining distance while keeping both drag endpoints
    # inside the HUD-free central terrain viewport (x in 260..940, y in 130..570),
    # well clear of the bottom-left circular menu buttons (x <= 220, y >= 605).
    factor = min(.8, 680/max(abs(dx), 1), 440/max(abs(dy), 1))
    vx, vy = -dx*factor, -dy*factor
    return ([round(600-vx/2), round(350-vy/2)],
            [round(600+vx/2), round(350+vy/2)])


def normalized(text):
    return re.sub(r"\s+", "", text)


class Teleporter:
    def __init__(self, runtime, locator: Locator, event=lambda value: None, inputs=None):
        self.rt, self.locator, self.event, self.inputs = runtime, locator, event, inputs
        self.deadline = 0
        self.hint = None
        self.last_frame = None
        self.last_pose = None
        self.last_selection_frame = None
        self.last_clicked_target = None
        self._pre_click_frame = None
        self.map_diagnostics = []
        self.home_region_name = None
        self._in_home = False
        self.confirmed_regions: list[tuple[str, str]] = []
        self.confirmed_spires: list[tuple[str, str, str]] = []

    def fixed_panel_roi(self):
        """Return the fixed overlapping-marker list region, widened for long checkpoint names."""
        x, y, w, h = self.rt.ui.roi("AreaBigMapTeleporterSelect")
        width = min(1240 - x, max(w, 380))
        height = min(620 - y, max(h, 220))
        return [x, y, width, height]

    def candidate_panel_roi(self):
        """Return candidate popup bounds anchored on the last clicked map coordinate."""
        if isinstance(self.last_clicked_target, (list, tuple)) and len(self.last_clicked_target) >= 2:
            tx, ty = int(self.last_clicked_target[0]), int(self.last_clicked_target[1])
            x0, y0 = max(0, tx - 24), max(140, ty - 200)
            x1, y1 = min(1240, max(tx + 420, 1220)), min(620, ty + 220)
            if x1 > x0 and y1 > y0:
                return [x0, y0, x1 - x0, y1 - y0]
        return self.fixed_panel_roi()

    def check(self, browse=False):
        if self.inputs:
            self.inputs.check()
        if self.rt.stopped or time.monotonic() >= self.deadline:
            raise NavigationError("地图传送已停止或超时。")
        reward_started = time.monotonic()
        reward = self.rt.ui.dismiss_reward()
        if reward is False:
            raise NavigationError("未能跳过获取提示。")
        if reward:
            self.deadline += time.monotonic()-reward_started
            self.event({"type": "map_reward_dismissed"})
        # Map browsing and selected-point details have different page features.
        if browse and not self.rt.hit("MaaNikki_Navigation_MapFeature"):
            if not self.rt.ui.wait_page("MaaNikki_Navigation_MapFeature", seconds=2.0):
                raise NavigationError("未能确认地图浏览页面。")

    def region_name(self, expected=None, *, image=None):
        """Read the small map header without discarding its antialiased strokes."""
        frame = self.rt.frame() if image is None else image
        if frame is None:
            return ""
        x, y, w, h = self.rt.ui.roi("AreaBigMapRegionName")
        # Leave room around the glyphs instead of fitting text detection into
        # the original 27-pixel-high click region.
        left, top = max(0, x-4), max(0, y-6)
        right, bottom = min(frame.shape[1], x+w+4), min(frame.shape[0], y+h+6)
        roi = [left, top, right-left, bottom-top]
        raw = normalized(self.rt.ui.text(roi, image=frame))
        wanted = normalized(expected) if expected is not None else None
        readings = [{"method": "original", "text": raw}]
        value = raw
        if not raw or wanted is not None and raw != wanted:
            # Re-read the same pixels at a useful OCR size. A mismatch is not
            # an alias: only the exact requested name can confirm the region.
            patch = cv2.resize(frame[top:bottom, left:right], None, fx=3, fy=3,
                               interpolation=cv2.INTER_CUBIC)
            patch = cv2.copyMakeBorder(patch, 8, 8, 8, 8, cv2.BORDER_REPLICATE)
            enlarged = normalized(self.rt.text([0, 0, patch.shape[1], patch.shape[0]],
                                               image=patch))
            readings.append({"method": "enlarged", "text": enlarged})
            if not raw or wanted is not None and enlarged == wanted:
                value = enlarged
        self.rt.evidence.observe("map_region_name", roi=roi, expected=wanted,
                                 readings=readings, selected=value)
        return value

    def region_menu_visible(self):
        # An expanded province can push every destination out of view. The
        # menu title proves the dropdown is open independently of its scroll.
        return self.rt.hit("MaaNikki_Navigation_RegionMenuReady")

    def close_region_menu(self):
        self.check()
        def ready():
            return (self.rt.hit("MaaNikki_Navigation_MapFeature")
                    and not self.region_menu_visible())
        closed = self.rt.ui.enter_page(lambda: self.rt.click_template(
            "MaaNikki_Navigation_RegionMenuClose", attempts=1, wait_seconds=0, verify=False),
            ready, source=self.region_menu_visible, recover=lambda: False, seconds=3)
        self.event({"type": "map_region_menu_closed", "success": closed})
        return closed

    def region(self, checkpoint, *, reselect=False):
        wanted = checkpoint["region"]
        province = checkpoint["province"]
        region_roi = self.rt.ui.roi("AreaBigMapRegionName")
        list_roi = self.rt.ui.roi("AreaBigMapRegionSelect")
        scroll_roi = [890, 95, 240, 505]
        if wanted == "家园":
            # Home names are user-defined; upstream selects the home glyph.
            return self.home_region(region_roi, list_roi)
        leaving_home = bool(self._in_home)
        if leaving_home:
            # A custom Home island named after a real region (e.g. "星海") displays
            # the same header string; never reuse the Home map without switching.
            reselect = True

        home_icon_color = ([10, 0, 190], [30, 80, 255])

        def _real_frame(candidate):
            shape = getattr(candidate, "shape", None)
            return candidate if isinstance(shape, tuple) and len(shape) >= 2 else None

        def find_non_home_entry(target_text):
            wanted_norm = normalized(target_text)
            frame = (
                _real_frame(self.rt.capture())
                if (leaving_home or reselect or self.home_region_name == wanted_norm)
                else None
            )
            if frame is not None:
                home_box = self.rt.ui.asset(
                    "IconBigMapHomeFeature",
                    image=frame,
                    roi=list_roi,
                    scale=2 / 3,
                    threshold=.9,
                    color=home_icon_color,
                )
                ocr = self.rt.recognize(
                    "MaaNikki_Daily_OCR",
                    {"roi": list_roi, "expected": "^" + re.escape(target_text) + "$"},
                    image=frame,
                )
                rows = list(getattr(ocr, "filtered_results", None) or []) if ocr and ocr.hit else []
                if not rows and ocr and ocr.hit and getattr(ocr, "best_result", None) is not None:
                    rows = [ocr.best_result]
                home_cy = (home_box[1] + home_box[3] * 0.5) if home_box else None
                home_collided = False
                for item in rows:
                    box = list(getattr(item, "box", ()) or ())
                    if len(box) != 4:
                        continue
                    if normalized(str(getattr(item, "text", "") or "")) != wanted_norm:
                        continue
                    item_cy = box[1] + box[3] * 0.5
                    if home_cy is not None and abs(item_cy - home_cy) <= 22:
                        home_collided = True
                        continue
                    if self.rt.image_current(frame):
                        return self.rt.ui.click_box(box)
                if home_collided:
                    # The custom Home row shares target_text and sits at the top;
                    # scroll downward until the real world region row appears.
                    x, y, w, h = scroll_roi
                    before = frame[y:y + h, x:x + w].copy()
                    for _ in range(12):
                        if not self.rt.ui.scroll(scroll_roi, self.rt.ui.next_page_amount(scroll_roi)):
                            return False
                        next_frame = self.rt.capture()
                        if next_frame is None:
                            return False
                        next_home = self.rt.ui.asset(
                            "IconBigMapHomeFeature",
                            image=next_frame,
                            roi=list_roi,
                            scale=2 / 3,
                            threshold=.9,
                            color=home_icon_color,
                        )
                        next_home_cy = (next_home[1] + next_home[3] * 0.5) if next_home else None
                        next_ocr = self.rt.recognize(
                            "MaaNikki_Daily_OCR",
                            {"roi": list_roi, "expected": "^" + re.escape(target_text) + "$"},
                            image=next_frame,
                        )
                        next_rows = (
                            list(getattr(next_ocr, "filtered_results", None) or [])
                            if next_ocr and next_ocr.hit else []
                        )
                        for item in next_rows:
                            box = list(getattr(item, "box", ()) or ())
                            if len(box) != 4:
                                continue
                            if normalized(str(getattr(item, "text", "") or "")) != wanted_norm:
                                continue
                            item_cy = box[1] + box[3] * 0.5
                            if next_home_cy is not None and abs(item_cy - next_home_cy) <= 22:
                                continue
                            if self.rt.image_current(next_frame):
                                return self.rt.ui.click_box(box)
                        current_crop = next_frame[y:y + h, x:x + w]
                        if self.rt.ui.scroll_unchanged(before, current_crop):
                            return False
                        before = current_crop.copy()
                    return False
            return self.rt.ui.find(
                roi=list_roi, text=target_text, exact=True, scroll=True, scroll_roi=scroll_roi
            )

        def read_region():
            value = self.region_name(wanted)
            self.event({"type": "map_region_observed", "wanted": wanted, "actual": value})
            return value

        menu_visible = self.region_menu_visible

        def region_ready():
            return (self.rt.hit("MaaNikki_Navigation_MapFeature")
                    and not menu_visible() and read_region() == normalized(wanted))

        def open_region_menu():
            self.check()
            if not self.rt.ui.open_map(self.event):
                return False
            opened = self.rt.ui.enter_page(lambda: self.rt.ui.click_box(region_roi), menu_visible,
                source="MaaNikki_Navigation_MapFeature",
                recover=lambda: self.rt.ui.open_map(self.event), seconds=3)
            self.event({"type": "map_region_menu", "opened": opened})
            return opened

        def select_region():
            self.check()
            if province == wanted:
                return find_non_home_entry(province)
            result = self.rt.recognize("MaaNikki_Daily_OCR", {"roi": list_roi, "expected": ".+"})
            entries = {normalized(getattr(item, "text", "")) for item in
                       (getattr(result, "filtered_results", None) or [])}
            first = PROVINCE_FIRST_REGION.get(province)
            expanded = province in entries and (not first or first in entries)
            if not expanded:
                if not find_non_home_entry(province):
                    return False
                if not self.rt.ui.wait_page(menu_visible, seconds=3):
                    return False
                expanded = not first or bool(self.rt.text(list_roi, re.escape(first)))
            if find_non_home_entry(wanted):
                return True
            if expanded and menu_visible():
                raise NavigationLockedError(
                    f"地图区域「{wanted}」尚未解锁。",
                    kind="region",
                    map_id=self.locator.spec.id,
                    region=wanted,
                )
            return False

        try:
            if not reselect and read_region() == normalized(wanted):
                if menu_visible() and not self.close_region_menu():
                    raise NavigationError("当前已在目标区域，但地图区域列表未能关闭。")
                if self.rt.ui.wait_page(region_ready, seconds=8):
                    return
            if not open_region_menu():
                raise NavigationError("地图区域列表未展开，未继续滚动或选择点位。")
            if self.rt.ui.enter_page(select_region, region_ready, source=menu_visible,
                                      recover=open_region_menu, seconds=8,
                                      diagnostic_context={"operation": "select_map_region",
                                                          "province": province, "wanted": wanted,
                                                          "header_roi": region_roi,
                                                          "list_roi": list_roi}):
                self._in_home = False
                return
            raise NavigationError("地图区域切换未完成。")
        except NavigationError as error:
            if not self.rt.stopped:
                self.rt.ui.map_failure(0, str(error), self.event, stage="region")
            raise

    def _read_home_row_name(self, box, list_roi, *, image=None):
        """Read the user-defined home island label beside IconBigMapHomeFeature."""
        frame = self.rt.frame() if image is None else image
        if frame is None:
            return ""
        x, y, w, h = box
        text_x = x + w + 4
        name_roi = [text_x, max(0, y - 8), max(1, list_roi[0] + list_roi[2] - text_x), h + 16]
        name = normalized(self.rt.ui.text(name_roi, image=frame))
        if name:
            return name
        # Short ASCII / kaomoji custom home names (e.g. "oVo") can score around
        # 0.55..0.64, below MaaNikki_Daily_OCR's default 0.65 threshold. Retry
        # with a relaxed threshold and a 3x enlarged crop like region_name().
        ocr = self.rt.recognize(
            "MaaNikki_Daily_OCR",
            {"roi": name_roi, "expected": ".+", "threshold": 0.4},
            image=frame,
        )
        rows = (
            getattr(ocr, "filtered_results", None)
            or getattr(ocr, "all_results", None)
            or []
        ) if ocr else []
        name = normalized("".join(str(getattr(item, "text", "") or "") for item in rows))
        if name:
            return name
        left = max(0, name_roi[0])
        top = max(0, name_roi[1])
        right = min(frame.shape[1], name_roi[0] + name_roi[2])
        bottom = min(frame.shape[0], name_roi[1] + name_roi[3])
        if right - left >= 4 and bottom - top >= 4:
            patch = cv2.resize(
                frame[top:bottom, left:right],
                None,
                fx=3,
                fy=3,
                interpolation=cv2.INTER_CUBIC,
            )
            patch = cv2.copyMakeBorder(patch, 8, 8, 8, 8, cv2.BORDER_REPLICATE)
            enlarged = self.rt.recognize(
                "MaaNikki_Daily_OCR",
                {"roi": [0, 0, patch.shape[1], patch.shape[0]], "expected": ".+", "threshold": 0.4},
                image=patch,
            )
            erows = (
                getattr(enlarged, "filtered_results", None)
                or getattr(enlarged, "all_results", None)
                or []
            ) if enlarged else []
            name = normalized("".join(str(getattr(item, "text", "") or "") for item in erows))
        return name

    def home_region(self, region_roi, list_roi):
        color = ([10, 0, 190], [30, 80, 255])
        menu_visible = self.region_menu_visible
        current = self.region_name()
        def known_home_ready():
            return (self.rt.hit("MaaNikki_Navigation_MapFeature") and not menu_visible()
                    and self.region_name(self.home_region_name) == self.home_region_name)
        if current and current == self.home_region_name:
            if menu_visible() and not self.close_region_menu():
                raise NavigationError("当前已在家园，但地图区域列表未能关闭。")
            if self.rt.ui.wait_page(known_home_ready, seconds=3):
                self._in_home = True
                self.event({"type": "map_region_reused", "actual": current})
                return
        def open_menu():
            self.check()
            return self.rt.ui.open_map(self.event) and self.rt.ui.enter_page(
                lambda: self.rt.ui.click_box(region_roi), menu_visible,
                source="MaaNikki_Navigation_MapFeature",
                recover=lambda: self.rt.ui.open_map(self.event), seconds=3)
        selected = False
        home_name = None
        missing_resource = None
        next_missing_check = 0.0
        def choose_home():
            nonlocal selected, home_name
            self.check()
            box = self.rt.ui.find(roi=list_roi, asset="IconBigMapHomeFeature",
                                 scale=2/3, threshold=.9, color=color, scroll=True,
                                 scroll_roi=[890, 95, 240, 505], click=False)
            if not box:
                return False
            # Compare the home row with the current header, including renamed
            # homes. Reselecting an active region resets the map zoom.
            name = self._read_home_row_name(box, list_roi)
            home_name = name
            same = bool(current and name == current)
            self.event({"type": "map_home_observed", "actual": current, "entry": name, "reused": same})
            selected = self.close_region_menu() if same else self.rt.ui.click_box(box)
            if selected and same:
                self.event({"type": "map_region_reused", "actual": current})
            return selected
        def ready():
            nonlocal missing_resource, next_missing_check
            if selected and self.rt.hit("MaaNikki_Navigation_MapFeature") and not menu_visible():
                missing_resource = None
                return True
            if selected:
                now = time.monotonic()
                if missing_resource is not None or now >= next_missing_check:
                    info = self.rt.ui.missing_resource_modal()
                    if info is not None:
                        missing_resource = info
                        return True
                    missing_resource = None
                    next_missing_check = now + 1.2
            return False
        try:
            if open_menu() and self.rt.ui.enter_page(choose_home, ready, source=menu_visible,
                                                     recover=open_menu, seconds=8):
                if missing_resource is not None:
                    region_label = missing_resource.get("region") or "家园"
                    self.event({"type": "teleport_missing_resource", "region": region_label,
                                "checkpoint": "家园"})
                    self.rt.ui.dismiss_missing_resource_modal(info=missing_resource)
                    raise NavigationError(
                        f"游戏缺少「{region_label}」资源包，无法前往家园，请先在游戏内下载该区域资源后再运行。"
                    )
                # Remember only a confirmed home selection for this route.
                # Empty/changed names still use the glyph-based entrance.
                actual = self.region_name(home_name)
                self.home_region_name = home_name if home_name and actual == home_name else None
                self._in_home = True
                self.event({"type": "map_home_selected"})
                return
            raise NavigationError("地图家园图标未找到或区域切换未完成。")
        except NavigationError as error:
            if not self.rt.stopped:
                self.rt.ui.map_failure(0, str(error), self.event, stage="region")
            raise

    def player_in_home(self):
        """Compare a fresh player map with the named home row without selecting it."""
        self.deadline = time.monotonic()+120
        self.check()
        if not self.rt.main() or not self.rt.ui.open_map(self.event):
            raise NavigationError("未能打开地图确认是否位于家园。")
        region_roi = self.rt.ui.roi("AreaBigMapRegionName")
        list_roi = self.rt.ui.roi("AreaBigMapRegionSelect")
        raw_map_frame = self.rt.frame()
        map_shape = getattr(raw_map_frame, "shape", None)
        map_frame = raw_map_frame if isinstance(map_shape, tuple) and len(map_shape) >= 2 else None
        current = self.region_name(image=map_frame) if map_frame is not None else self.region_name()
        if not current:
            raise NavigationError("未能读取当前地图名称，无法确认是否位于家园。")
        if not self.rt.ui.enter_page(lambda: self.rt.ui.click_box(region_roi),
                self.region_menu_visible, source="MaaNikki_Navigation_MapFeature",
                recover=lambda: self.rt.ui.open_map(self.event), seconds=3):
            raise NavigationError("未能打开地图区域列表确认家园。")
        box = self.rt.ui.find(roi=list_roi, asset="IconBigMapHomeFeature", scale=2/3,
                              threshold=.9, color=([10, 0, 190], [30, 80, 255]),
                              scroll=True, click=False)
        if not box:
            if not self.region_menu_visible():
                raise NavigationError("未找到家园地图图标，无法确认当前地图。")
            self._in_home = False
            self.event({"type": "map_player_home", "actual": current, "entry": None,
                        "in_home": False})
            if not self.close_region_menu():
                raise NavigationError("确认家园后未能关闭地图区域列表。")
            return False
        name = self._read_home_row_name(box, list_roi)
        if not name:
            if is_known_non_home_region(current):
                self._in_home = False
                self.event({"type": "map_player_home", "actual": current, "entry": "",
                            "in_home": False, "fallback": "known_non_home"})
                if not self.close_region_menu():
                    raise NavigationError("确认家园后未能关闭地图区域列表。")
                return False
            raise NavigationError("未能读取家园地图名称，无法确认当前地图。")
        in_home = current == name or (
            map_frame is not None and self.region_name(name, image=map_frame) == name
        )
        self._in_home = in_home
        if in_home:
            self.home_region_name = name
        self.event({"type": "map_player_home", "actual": current, "entry": name,
                    "in_home": in_home})
        if not self.close_region_menu():
            raise NavigationError("确认家园后未能关闭地图区域列表。")
        return in_home

    def exit_layer_view(self):
        """Close the left-hand multi-layer floor overlay so surface terrain is undimmed."""
        for _ in range(3):
            self.check()
            if not self.rt.hit("MaaNikki_Navigation_LayerClose"):
                return True
            clicked = self.rt.click_template(
                "MaaNikki_Navigation_LayerClose", attempts=1, wait_seconds=.35, verify=False)
            self.event({"type": "map_layer_closed", "clicked": bool(clicked)})
            if not clicked:
                return False
        return not self.rt.hit("MaaNikki_Navigation_LayerClose")

    def zoom(self):
        self.exit_layer_view()
        for _ in range(3):
            self.check()
            if self.rt.hit("MaaNikki_Navigation_MapMaxScale"):
                self.exit_layer_view()
                return
            if not self.rt.click_template("MaaNikki_Navigation_MapZoom", attempts=1):
                break
            zoom_end = time.monotonic() + .5
            while time.monotonic() < zoom_end:
                if not self.rt.pause(.1):
                    break
                if self.rt.hit("MaaNikki_Navigation_MapMaxScale"):
                    self.exit_layer_view()
                    return
        if not self.rt.hit("MaaNikki_Navigation_MapMaxScale"):
            raise NavigationError("未能放大地图，请确认没有点位详情遮挡缩放按钮。")
        self.exit_layer_view()

    def map_pose(self, frame, *, expected=None):
        self.map_diagnostics = []
        require_game_frame(frame)
        scale = self.locator.spec.bigmap_scale*.25
        patch = cv2.resize(luma(frame), None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
        x, y, score, detail = match_map(self.locator.coarse, patch,
                                           peak_mask=self.locator.bigmap_mask, kernel=9)
        if not all(math.isfinite(v) for v in (x, y, score, detail)) or score <= 0 or detail <= 0:
            raise NavigationError("地图画面没有可用的定位特征，未继续拖动或选择点位。")
        pose = x*4, y*4, score, detail
        self.map_diagnostics = [{"method": "whole_map_local_peak", "x": pose[0], "y": pose[1],
                                 "score": score, "local_peak": detail}]
        if pose[2] < .6:
            pose = self.refine_player_pose(frame, pose)
        if pose[2] < .6 and self.locator.bigmap_mask is not None:
            # A drag near the edge of bigmap_mask (such as Unbound Hub near the
            # western boundary of Star Sea) can push the viewport center just
            # outside the mask; accept an unmasked coarse peak only when at
            # least two disjoint terrain tiles confirm it on the full-scale map.
            ux, uy, uscore, udetail = match_map(self.locator.coarse, patch, kernel=9)
            if all(math.isfinite(v) for v in (ux, uy, uscore, udetail)) and uscore >= .20 and udetail >= .01:
                unmasked = ux*4, uy*4, uscore, udetail
                self.map_diagnostics.append({"method": "whole_map_unmasked_peak", "x": unmasked[0], "y": unmasked[1],
                                             "score": uscore, "local_peak": udetail})
                refined = self.refine_player_pose(frame, unmasked)
                if refined is not unmasked and refined[2] >= .6 and refined[3] >= .01:
                    pose = refined
        if expected is not None and (pose[2] < .6 or pose[3] < .01):
            # The checkpoint or pan prediction is only a search hint. Even a strong
            # local peak needs independent full-resolution terrain confirmation.
            cx, cy = expected[0]*.25, expected[1]*.25
            ph, pw = patch.shape[:2]
            pad_c = 90
            x0 = max(0, math.floor(cx-pw/2-pad_c))
            y0 = max(0, math.floor(cy-ph/2-pad_c))
            x1 = min(self.locator.coarse.shape[1], math.ceil(cx+pw/2+pad_c))
            y1 = min(self.locator.coarse.shape[0], math.ceil(cy+ph/2+pad_c))
            if x1-x0 >= pw and y1-y0 >= ph:
                try:
                    lx, ly, lscore, ldetail = match_map(
                        self.locator.coarse[y0:y1, x0:x1], patch, kernel=9)
                except NavigationError:
                    lx = ly = lscore = ldetail = float("nan")
                if all(math.isfinite(v) for v in (lx, ly, lscore, ldetail)) and lscore >= .20 and ldetail >= .01:
                    local_pose = (lx+x0)*4, (ly+y0)*4, lscore, ldetail
                    self.map_diagnostics.append({"method": "bounded_local_peak",
                                                 "expected": [expected[0], expected[1]],
                                                 "x": local_pose[0], "y": local_pose[1],
                                                 "score": lscore, "local_peak": ldetail})
                    refined = self.refine_player_pose(frame, local_pose)
                    if refined is not local_pose and refined[2] >= .6 and refined[3] >= .01:
                        pose = refined
        return pose, 1

    def locate_map(self, *, expected=None):
        self.check()
        self.last_frame = self.rt.capture()
        pose, _ = self.map_pose(self.last_frame, expected=expected)
        self.last_pose = pose
        self.event({"type": "bigmap_pose", "x": pose[0], "y": pose[1],
                    "score": pose[2], "local_peak": pose[3], "windows": self.map_diagnostics})
        if pose[2] < .6 or pose[3] < .01:
            raise NavigationError("地图画面没有可用的定位特征，未继续拖动或选择点位。")
        self.hint = pose[:2]
        return self.hint

    def refine_player_pose(self, frame, pose):
        """Cross-check a coarse global candidate using separate terrain tiles."""
        if pose[2] < .20 or pose[3] < .01:
            return pose
        scale = self.locator.spec.bigmap_scale
        candidates = []
        # These disjoint tiles avoid the player marker, map labels near the
        # center and fixed corner controls (including the top-right region card
        # and bottom-right filter bar). Missing terrain can spoil one tile
        # without discarding a match supported by two others.
        tiles = [(left, top, 240, 200) for top in (160, 400) for left in (260, 500, 740)]
        tiles.append((980, 240, 240, 200))
        for left, top, width, height in tiles:
            patch = cv2.resize(luma(frame[top:top+height, left:left+width]),
                               None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            dx, dy = (left+width/2-640)*scale, (top+height/2-360)*scale
            cx, cy = pose[0]+dx, pose[1]+dy
            x0 = max(0, math.floor(cx-patch.shape[1]/2-12))
            y0 = max(0, math.floor(cy-patch.shape[0]/2-12))
            x1 = min(self.locator.spec.width, math.ceil(cx+patch.shape[1]/2+12))
            y1 = min(self.locator.spec.height, math.ceil(cy+patch.shape[0]/2+12))
            try:
                x, y, score, peak = match_map(
                    self.locator.map[y0:y1, x0:x1], patch, minimum_score=.35)
            except NavigationError:
                continue
            center = x+x0-dx, y+y0-dy
            # Locked Home Island expansion plots overlay a dark tint and
            # dashed border on valid terrain, lowering normalized score
            # while keeping a sharp local correlation peak.
            accepted = (((score >= .60 and peak >= .008) or (score >= .35 and peak >= .04))
                        and math.hypot(center[0]-pose[0], center[1]-pose[1]) <= 6)
            self.map_diagnostics.append({"method": "player_terrain_tile",
                "roi": [left, top, width, height], "x": center[0], "y": center[1],
                "score": score, "local_peak": peak, "accepted": accepted})
            if accepted:
                candidates.append((*center, score, peak))
        best_cluster = []
        for anchor in candidates:
            neighbors = sorted(
                (p for p in candidates if math.hypot(p[0]-anchor[0], p[1]-anchor[1]) <= 2.5),
                key=lambda p: (p is not anchor, -p[2]),
            )
            cluster = []
            for p in neighbors:
                if all(math.hypot(p[0]-q[0], p[1]-q[1]) <= 2.5 for q in cluster):
                    cluster.append(p)
            if (len(cluster), sum(p[2] for p in cluster)) > (len(best_cluster), sum(p[2] for p in best_cluster)):
                best_cluster = cluster
        candidates = best_cluster
        strong_ok = max((p[2] for p in candidates), default=0) >= .60
        consensus_ok = (len(candidates) >= 3
                        and max((p[2] for p in candidates), default=0) >= .45
                        and min((p[3] for p in candidates), default=0) >= .04)
        if (len(candidates) < 2
                or not (strong_ok or consensus_ok)
                or max(p[3] for p in candidates) < .01):
            return pose
        return (sum(p[0] for p in candidates)/len(candidates),
                sum(p[1] for p in candidates)/len(candidates),
                max(.6, min(p[2] for p in candidates)),
                max(.01, min(p[3] for p in candidates)))

    def player_location(self, expected=None):
        """A freshly opened map centers the player; never pan this view."""
        self.rt.log("导航位置需要复核，正在打开大地图定位角色。")
        previous = None
        hint = expected if expected is not None else self.hint
        self.deadline = time.monotonic()+30
        try:
            # Close any old map first: only a fresh opening establishes that
            # its viewport center is the player's current position.
            if not self.rt.main() or not self.rt.ui.open_map(self.event):
                raise NavigationError("未能打开大地图复核角色位置。")
            self.zoom()
            # Full-map coarse correlation on Miraland takes ~3.5-5s per frame;
            # leave enough budget for two consecutive confirmations.
            end = min(self.deadline, time.monotonic()+15)
            while time.monotonic() < end:
                self.check(browse=True)
                self.last_frame = self.rt.capture()
                self.map_diagnostics = []
                try:
                    pose, _ = self.map_pose(self.last_frame, expected=hint)
                except NavigationError:
                    pose = None
                if (pose and pose[2] >= .6 and pose[3] >= .01
                        and not any(d.get("method") == "player_terrain_tile" for d in self.map_diagnostics)):
                    pose = self.refine_player_pose(self.last_frame, pose)
                self.event({"type": "map_player_match", "pose": list(pose) if pose else None,
                            "windows": list(self.map_diagnostics)})
                if pose and pose[2] >= .6 and pose[3] >= .01:
                    self.event({"type": "map_player_observation", "x": pose[0], "y": pose[1],
                                "score": pose[2], "local_peak": pose[3]})
                    if previous and math.hypot(pose[0]-previous[0], pose[1]-previous[1]) <= 1.5:
                        self.hint = pose[:2]
                        return pose[:2]
                    previous = pose
                else:
                    previous = None
                if not self.rt.pause(.12):
                    break
            self._check_map_mismatch()
            raise NavigationError("大地图角色位置未能稳定匹配，未继续移动。")
        except NavigationMapMismatchError:
            raise
        except NavigationError as error:
            if not self.rt.stopped:
                self.rt.ui.map_failure(0, str(error), self.event, stage="relocalization")
            raise
        finally:
            if not self.rt.stopped and not self.rt.main():
                raise NavigationError("复核角色位置后未能返回主界面。")

    def _check_map_mismatch(self):
        if self.last_frame is None:
            return
        header = self.region_name(image=self.last_frame)
        if not header:
            return
        spec_id = self.locator.spec.id
        spec_title = self.locator.spec.title
        if detect_map_mismatch(header, spec_id, spec_title):
            self.event({"type": "map_mismatch", "actual_header": header,
                        "expected_map": spec_id, "expected_title": spec_title})
            self.rt.evidence.observe("map_mismatch", actual_header=header,
                                     expected_map=spec_id, expected_title=spec_title)
            raise NavigationMapMismatchError(
                f"当前所在地图（{header}）与路线所属地图（{spec_title}）不一致，请先前往对应地图或为路线设置传送点。",
                actual_header=header,
                expected_map=spec_id,
                expected_title=spec_title,
            )

    def retry_after_map_mismatch(self, checkpoint, error, *, retry, max_retries, on_transport=None):
        """Reset cached map state and retry teleporting to `checkpoint` after a map mismatch."""
        actual = error.actual_header or "其他地图"
        expected = error.expected_title or self.locator.spec.title
        if retry > max_retries:
            raise NavigationMapMismatchError(
                f"多次重新传送后仍位于{actual}，与路线所属地图（{expected}）不一致，本轮停止。",
                actual_header=error.actual_header,
                expected_map=error.expected_map,
                expected_title=error.expected_title,
            ) from error
        self.event({
            "type": "map_mismatch_retry",
            "retry": retry,
            "max_retries": max_retries,
            "actual_header": error.actual_header,
            "expected_map": error.expected_map,
            "expected_title": error.expected_title,
        })
        self.rt.log(
            f"当前仍在{actual}，与目标地图（{expected}）不一致，重新尝试传送（{retry}/{max_retries}）。"
        )
        if self.inputs:
            self.inputs.release()
            self.inputs.check()
        self.home_region_name = None
        self.locator.reset()
        if on_transport is not None:
            on_transport()
        self.transport(checkpoint)

    def settle_pan(self):
        if not self.rt.pause(.08):
            raise NavigationError("地图传送已停止。")
        # Animated HUD decorations should not delay every terrain drag.
        self.rt.ui.stable(threshold=.995, seconds=1.5, roi=[300, 120, 650, 480])

    def pan(self, begin, end, *, focus_generation=None):
        self.event({"type": "map_pan", "begin": begin, "end": end})
        if not self.rt.action("Swipe", begin=begin, end=end, duration=300,
                              focus_generation=focus_generation):
            raise NavigationError("地图拖动失败。")
        self.settle_pan()

    def center(self, x, y, force=False, *, allow_visible=False):
        panned = False
        # Nearby checkpoints may already be in view when the global match fails.
        # After a drag, use the predicted viewport center instead.
        expected = (x, y)
        for _ in range(10):
            self.check()
            px, py = self.locate_map(expected=expected)
            scale = self.locator.spec.bigmap_scale
            dx, dy = (x-px)/scale, (y-py)/scale
            target = [round(640+dx), round(360+dy)]
            # A crystal-map handoff or a prior pan can already place the
            # checkpoint inside the safe central area, avoiding an extra short
            # drag whose inertia may overshoot near map boundaries.
            if (allow_visible or panned) and not force and 240 <= target[0] <= 820 and 140 <= target[1] <= 580:
                if self.last_pose[2] >= .6 and self.last_pose[3] >= .01:
                    self.event({"type": "checkpoint_visible", "target": target})
                    return target
            if math.hypot(dx, dy) < (20/2/scale if force else 200*2/3):
                return target
            begin, end = terrain_pan(dx, dy)
            self.pan(begin, end)
            expected = (px-(end[0]-begin[0])*scale, py-(end[1]-begin[1])*scale)
            panned = True
        raise NavigationError("多次拖动地图后仍未能将目标传送点移入视野。")

    def _candidate_text_changed(self, frame, hit):
        """Reject static baked map area labels (e.g. 繁星之滨) that existed before clicking."""
        if self._pre_click_frame is None or frame is None or not hit:
            return True
        if self._pre_click_frame.shape != frame.shape:
            return True
        bx, by, bw, bh = [int(v) for v in hit]
        x0 = max(0, bx - 6)
        y0 = max(0, by - 6)
        x1 = min(frame.shape[1], bx + bw + 6)
        y1 = min(frame.shape[0], by + bh + 6)
        if x1 - x0 < 8 or y1 - y0 < 8:
            return True
        before = self._pre_click_frame[y0:y1, x0:x1]
        after = frame[y0:y1, x0:x1]
        # A newly opened candidate list row renders a translucent dark banner
        # over the map terrain; a baked map label at the same pixel position
        # remains visually identical before and after the click. Over the flat
        # green Home map the darkened banner keeps nearly the same colour
        # direction (CCORR 0.962 for 星实之树), so also accept a large mean
        # pixel change (41 there; a static label stays near 0).
        return (self.rt.ui.similarity(before, after) < .96
                or float(cv2.absdiff(before, after).mean()) > 12)

    def _find_candidate_entry(self, name, *, click=False):
        """Find a freshly appeared candidate list entry, ignoring static map labels."""
        panel = self.candidate_panel_roi()
        fixed_panel = self.fixed_panel_roi()
        for roi in (panel, fixed_panel) if panel != fixed_panel else (panel,):
            # Strict white filtering isolates list rows from bright map art, but
            # semi-transparent row backgrounds can erode thin leading strokes
            # (e.g. "星实之树" -> "4实之树"). Fall back to raw exact OCR.
            hit = (self.rt.ui.find(roi=roi, text=name, exact=True,
                                    color=([0, 0, 220], [180, 15, 255]),
                                    scroll=False, click=False)
                   or self.rt.ui.find(roi=roi, text=name, exact=True,
                                      scroll=False, click=False))
            if hit and self._candidate_text_changed(self.rt.frame(), hit):
                if click:
                    if not self.rt.action("Click", target=hit):
                        return None
                return hit
        return None

    def confirm_transport(self, checkpoint):
        button = self.rt.ui.roi("AreaBigMapTeleportButton")
        panel = self.candidate_panel_roi()
        fixed_panel = self.fixed_panel_roi()
        observations = 0
        text = ""
        def detail_ready():
            nonlocal observations, text
            self.check()
            frame = self.rt.capture()
            self.last_selection_frame = frame
            text = normalized(self.rt.ui.text(button, image=frame)) if frame is not None else ""
            observations += 1
            self.event({"type": "teleport_button_observed", "attempt": observations, "text": text, "roi": button})
            return text in ("传送", "追踪")
        def locked_popup_visible():
            return bool(
                self.rt.text(panel, LOCKED_SPIRE_LABEL)
                or (panel != fixed_panel and self.rt.text(fixed_panel, LOCKED_SPIRE_LABEL))
            )
        def find_entry(click=False):
            self.check()
            return self._find_candidate_entry(checkpoint["name"], click=click)
        def select_entry():
            clicked = bool(find_entry(click=True))
            self.event({"type": "teleport_list_selected", "name": checkpoint["name"], "clicked": clicked})
            return clicked and self.rt.pause(POINT_DETAIL_DELAY)
        def _raise_locked_spire():
            raise NavigationLockedError(
                "传送点尚未解锁。",
                kind="spire",
                map_id=self.locator.spec.id,
                region=str(checkpoint.get("region") or ""),
                name=str(checkpoint.get("name") or ""),
            )
        try:
            if not detail_ready() and not find_entry(click=False) and locked_popup_visible():
                _raise_locked_spire()
            # Overlapping markers open a candidate list first. Only retry that
            # safe selection while the named entry is still visible; wait for
            # its detail button instead of reading the list's previous frame.
            if not self.rt.ui.enter_page(select_entry, detail_ready,
                    source=find_entry, attempts=2, seconds=4):
                if locked_popup_visible():
                    _raise_locked_spire()
                raise NavigationError("选中点位后未找到传送按钮。")
            if text == "追踪":
                _raise_locked_spire()
            clicked = self.rt.action("Click", target=button)
            self.event({"type": "teleport_button", "clicked": clicked, "target": button})
            if not clicked:
                raise NavigationError("传送按钮点击失败。")
            return True
        except NavigationError as error:
            if not self.rt.stopped:
                self.rt.ui.map_failure(0, str(error), self.event, stage="selection")
            raise

    def transport(self, checkpoint, *, on_map_ready=None, reuse_map=False):
        """Prepare the map; an explicit False from its precheck skips transport."""
        self.deadline = time.monotonic()+120
        self.last_clicked_target = None
        self._pre_click_frame = None
        self.check()
        # Confirm the handed-off page before any recovery that may close it.
        # A short feature miss should wait on this map rather than reopen it.
        map_reused = reuse_map and self.rt.ui.wait_page(
            "MaaNikki_Navigation_MapFeature", seconds=1.5)
        if reuse_map:
            self.event({"type": "map_handoff", "reused": bool(map_reused),
                        "checkpoint": checkpoint["name"]})
        if not map_reused and not self.rt.ui.open_map(self.event):
            raise NavigationError("无法打开地图。")
        self.region(checkpoint)
        region_key = (self.locator.spec.id, str(checkpoint.get("region") or ""))
        if region_key[1] and region_key not in self.confirmed_regions:
            self.confirmed_regions.append(region_key)
        if not map_reused and not self.rt.hit("MaaNikki_Navigation_MapMaxScale"):
            self.rt.pause(.15)
        self.zoom()
        if on_map_ready is not None:
            if on_map_ready() is False:
                self.event({"type": "teleport_skipped", "reason": "map_precheck",
                            "checkpoint": checkpoint["name"]})
                return False
        def selection_visible():
            if normalized(self.rt.ui.text(self.rt.ui.roi("AreaBigMapTeleportButton"))) in ("传送", "追踪"):
                return True
            # Never match candidate popup text before clicking a map marker:
            # baked map area labels (e.g. 繁星之滨) sit inside the widened
            # fixed panel ROI even before any marker is clicked.
            if self.last_clicked_target is None:
                return False
            if self._find_candidate_entry(checkpoint["name"], click=False):
                return True
            panel = self.candidate_panel_roi()
            fixed_panel = self.fixed_panel_roi()
            return bool(self.rt.text(panel, LOCKED_SPIRE_LABEL)
                        or (panel != fixed_panel and self.rt.text(fixed_panel, LOCKED_SPIRE_LABEL)))
        need_restore = False
        reselect_region_on_restore = False
        def restore_map():
            nonlocal need_restore, reselect_region_on_restore
            need_restore = False
            force_reselect = reselect_region_on_restore
            reselect_region_on_restore = False
            self.last_clicked_target = None
            self._pre_click_frame = None
            if not self.rt.main() or not self.rt.ui.open_map(self.event):
                return False
            if force_reselect:
                self.region(checkpoint, reselect=True)
            else:
                self.region(checkpoint)
            if not self.rt.hit("MaaNikki_Navigation_MapMaxScale"):
                self.rt.pause(.15)
            self.zoom()
            return True
        def select_checkpoint():
            nonlocal need_restore, reselect_region_on_restore
            if need_restore and not restore_map():
                return False
            self.check(browse=True)
            try:
                target = self.center(checkpoint["x"], checkpoint["y"], allow_visible=map_reused)
            except NavigationError as error:
                self.event({"type": "checkpoint_center_failed", "name": checkpoint["name"], "reason": str(error)})
                need_restore = True
                reselect_region_on_restore = True
                return False
            self._pre_click_frame = self.rt.capture()
            self.event({"type": "checkpoint_click", "name": checkpoint["name"], "target": target})
            self.last_clicked_target = list(target)
            return self.rt.action("Click", target=target)
        if not self.rt.ui.enter_page(select_checkpoint, selection_visible,
                source="MaaNikki_Navigation_MapFeature", recover=restore_map):
            raise NavigationError("传送点选择失败。")
        missing_resource = None
        next_missing_check = 0.0
        def teleport_settled():
            nonlocal missing_resource, next_missing_check
            if self.rt.ui.star_collect_world_ready():
                missing_resource = None
                return True
            now = time.monotonic()
            # wait_page requires two consecutive True reads ~0.25s apart. Once
            # the modal is seen once, recheck immediately on the next poll so
            # the 1.2s throttle never resets wait_page's confirmation counter.
            if missing_resource is not None or now >= next_missing_check:
                info = self.rt.ui.missing_resource_modal()
                if info is not None:
                    missing_resource = info
                    return True
                missing_resource = None
                next_missing_check = now + 1.2
            return False
        if not self.rt.ui.enter_page(lambda: self.confirm_transport(checkpoint),
                teleport_settled, source=selection_visible, attempts=1, seconds=60):
            raise NavigationError("传送后未恢复主界面。")
        if missing_resource is not None:
            region_label = missing_resource.get("region") or checkpoint.get("province") or checkpoint.get("region") or "目标区域"
            self.event({"type": "teleport_missing_resource", "region": region_label,
                        "checkpoint": checkpoint["name"]})
            self.rt.ui.dismiss_missing_resource_modal(info=missing_resource)
            raise NavigationError(
                f"游戏缺少「{region_label}」资源包，无法传送，请先在游戏内下载该区域资源后再运行。"
            )
        self.locator.reset()
        self.hint = checkpoint["x"], checkpoint["y"]
        spire_key = (
            self.locator.spec.id,
            str(checkpoint.get("region") or ""),
            str(checkpoint.get("name") or ""),
        )
        if spire_key[1] and spire_key[2] and spire_key not in self.confirmed_spires:
            self.confirmed_spires.append(spire_key)
        self.event({"type": "teleport", "checkpoint": checkpoint})

    def prepare(self, route) -> Pose | None:
        """Return a verified position only when joining an existing route in place."""
        pose = self.nearby(route)
        if pose is not None:
            return pose
        checkpoint = route.document.get("teleport")
        if checkpoint:
            self.transport(checkpoint)
            return
        self.check_start(route)

    def check_start(self, route):
        # A local match around the requested start cannot authorize skipping points.
        origin = route.points[0]
        pose = self.locator.locate(self.rt.capture(), (origin.x, origin.y))
        if not pose.position_reliable:
            raise NavigationError("路线起点的小地图位置未能可信匹配，尚未开始移动。")
        if math.hypot(pose.x-origin.x, pose.y-origin.y) > route.start_radius:
            raise NavigationError("当前不在路线起点，且路线没有登记传送点。")

    def nearby(self, route) -> Pose | None:
        """Join the polyline only after two reliable main-page location reads.

        Do not seed the first search with the destination: that would match a
        local area around the wanted position rather than the player's position.
        A low-confidence/global-search failure falls back to normal transport.
        """
        previous = None
        self.locator.reset()
        for _ in range(2):
            if self.inputs:
                self.inputs.check()
            if self.rt.stopped:
                raise NavigationError("地图传送已停止。")
            frame = self.rt.capture()
            found = self.rt.recognize("MaaNikki_MainDetected", image=frame) if frame is not None else None
            if not found or not found.hit:
                self.locator.reset()
                return None
            try:
                hint = (previous.x, previous.y) if previous else None
                pose = self.locator.locate(frame, hint)
            except NavigationError:
                self.locator.reset()
                return None
            reliable = (pose.score >= .75 and pose.margin >= .05 and pose.heading is not None
                        and pose.position_reliable)
            if (not reliable or route_distance(pose, route.points) > route.start_radius
                    or previous and math.hypot(pose.x-previous.x, pose.y-previous.y) > 1):
                self.locator.reset()
                return None
            previous = pose
            if not self.rt.pause(.10):
                raise NavigationError("地图传送已停止。")
        if checkpoint := route.document.get("teleport"):
            self.event({"type": "teleport_skipped_nearby", "checkpoint": checkpoint, **pose.dict()})
        return pose
