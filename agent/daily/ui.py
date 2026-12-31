"""Shared screenshot-driven page, search and reward operations."""
from __future__ import annotations

import cv2

from client_config import node_action_params as parameters
from task_control import task_time as time
from ui_grid.pearpal_nav import page_pear_pal_menu

from .modal_handlers import (
    BLESSING_DECOMPOSE_TUTORIAL_ROI,
    BLESSING_DECOMPOSE_TUTORIAL_STEP2_ROI,
    BLESSING_DECOMPOSE_TUTORIAL_STEP2_TARGET,
    BLESSING_DECOMPOSE_TUTORIAL_TARGET,
    BLESSING_OVERFLOW_MODAL_ROI,
    CENTER_MODAL_OCR_ROI,
    DISCONNECT_NOTICE_ROI,
    EXPIRED_NOTICE_ROI,
    FISHING_QUIT_MODAL_ROI,
    MISSING_RESOURCE_CLOSE_TARGET,
    MISSING_RESOURCE_MODAL_ROI,
    NETWORK_NOTICE_CHECK_INTERVAL,
    REWARD_BLANK_CLICK_TARGET,
    REWARD_TARGET_PAGES,
    SAFE_AREA_MODAL_ROI,
    ModalHandlersMixin,
    _find_disconnect_notice_detail,
    find_blessing_decompose_tutorial_target,
    find_blessing_overflow_cancel_box,
    find_disconnect_notice_confirm_box,
    find_expired_notice_confirm_box,
    find_fishing_quit_confirm_box,
    find_missing_resource_modal,
    find_network_notice_confirm_box,
    find_safe_area_confirm_box,
)
from .page_engine import (
    STABLE_MIN_SECONDS,
    PageEngineMixin,
    catalog,
    expected_text,
    fields,
)
__all__ = [
    "EXPIRED_NOTICE_ROI",
    "BLESSING_DECOMPOSE_TUTORIAL_ROI",
    "BLESSING_DECOMPOSE_TUTORIAL_TARGET",
    "BLESSING_DECOMPOSE_TUTORIAL_STEP2_ROI",
    "BLESSING_DECOMPOSE_TUTORIAL_STEP2_TARGET",
    "SAFE_AREA_MODAL_ROI",
    "FISHING_QUIT_MODAL_ROI",
    "DISCONNECT_NOTICE_ROI",
    "STABLE_MIN_SECONDS",
    "NETWORK_NOTICE_CHECK_INTERVAL",
    "BLESSING_OVERFLOW_MODAL_ROI",
    "MISSING_RESOURCE_MODAL_ROI",
    "CENTER_MODAL_OCR_ROI",
    "MISSING_RESOURCE_CLOSE_TARGET",
    "REWARD_BLANK_CLICK_TARGET",
    "REWARD_TARGET_PAGES",
    "find_expired_notice_confirm_box",
    "find_blessing_decompose_tutorial_target",
    "find_safe_area_confirm_box",
    "find_fishing_quit_confirm_box",
    "_find_disconnect_notice_detail",
    "find_disconnect_notice_confirm_box",
    "find_network_notice_confirm_box",
    "find_blessing_overflow_cancel_box",
    "find_missing_resource_modal",
    "fields",
    "expected_text",
    "catalog",
    "GameUI",
]


class GameUI(PageEngineMixin, ModalHandlersMixin):
    """High-level game page navigation facade combining page matching and modal handlers."""

    def __init__(self, runtime, resource):
        self.rt, self.resource = runtime, resource
        self._preserve_cursor = False
        self._dismissing_reward = False
        self._dismissing_notice = False
        self._dismissing_decompose_tutorial = False
        self._dismissing_blessing_overflow = False
        self._dismissing_missing_resource = False
        self._dismissing_fishing_quit = False
        self._last_disconnect_kind = "disconnect"
        self._asset_definitions = {}
        self._asset_paths = {}
        self._asset_context = None
        self._asset_resource = None
        self._asset_image_root = None
        self._tutorial = None
        self.monthly_paradise_unavailable = False
        self.revived = False

    def menu(self):
        if self.page_matches("MaaNikki_MenuReady") and self.wait_page("MaaNikki_MenuReady", already_matched=True):
            return self.dismiss_reward() is not False
        if not self.main():
            return False
        opened = self.enter_page(
            lambda: self.rt.key("menu", 0),
            "MaaNikki_MenuReady",
            source="MaaNikki_MainDetected",
            recover=self.main,
        )
        return opened and self.dismiss_reward() is not False

    def _locate_menu_entry(self, node, roi, *, ready=None):
        """Ensure Pear-Pal is open and scroll or page until `node` is visible."""
        if not self.menu():
            return False
        if self.rt.hit(node):
            return True
        # Only the feature grid scrolls. Keep the profile, bottom toolbar
        # and page dots outside both recognition and scrolling comparisons.
        if self.find(node=node, roi=roi, scroll_roi=[70, 130, 660, 460], click=False, paged=True):
            return True
        # Reuse shared Pear-Pal horizontal paging helper when wheel scrolling is ignored.
        found, already_ready = page_pear_pal_menu(self.rt, node, ready_node=ready)
        if already_ready:
            return True
        if not found and ready and not self.rt.hit("MaaNikki_MenuReady"):
            return bool(self.page_matches(ready))
        return found

    def find_menu_entry(self, *, node, scroll=False):
        """Open a verified Esc entrance, optionally searching its left-hand pages."""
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
            return (
                self.recover_page("MaaNikki_CompendiumReady")
                and self.rt.click_template("MaaNikki_Compendium_ClothesEntrance")
            )
        if page == "MaaNikki_CompendiumSearchReady":
            return (
                self.recover_page("MaaNikki_CompendiumReady")
                and self.rt.click_template("MaaNikki_Compendium_SearchEntrance")
            )
        if page == "MaaNikki_Monthly_PageReady":
            return self.monthly_page()
        if page == "MaaNikki_Monthly_Start":
            return self.monthly_start()
        return False

    def item_panel_open(self):
        with self.rt.observe():
            return bool(
                self.rt.hit("MaaNikki_Daily_ItemCategory")
                or self.rt.hit("MaaNikki_Daily_ItemFinish")
                or self.rt.hit("MaaNikki_Daily_ItemSetting")
            )

    def star_collect_world_ready(self):
        with self.rt.observe():
            return bool(
                self.rt.hit("MaaNikki_MainDetected")
                and not self.rt.hit("MaaNikki_Home_StarCollectReady")
                and not self.item_panel_open()
            )

    def leave_star_collect(self):
        with self.preserve_cursor():
            return self.enter_page(
                lambda: self.rt.key("ability_use", 0.35),
                self.star_collect_world_ready,
                source="MaaNikki_Home_StarCollectReady",
            )

    def _classify_main_page(self):
        """Classify the current screenshot while returning to the main world."""
        if self.rt.hit("MaaNikki_Home_StarCollectReady"):
            return "star_collect", None
        if self.rt.hit("MaaNikki_RewardOverlayReady") or self.rt.hit("MaaNikki_Pursuit_UpgradeResult"):
            return "reward_overlay", None
        if self.rt.hit("MaaNikki_Bless_Cancel"):
            return "realm_confirm", None
        if self.asset("ButtonDungeonQuitOK", threshold=0.75, method=cv2.TM_CCOEFF_NORMED):
            return "quit_confirm", None
        if self.star_collect_world_ready():
            return "main", None
        if self.rt.hit("MaaNikki_Navigation_ReviveButton"):
            return "death", None
        if self.asset("IconDungeonFeature", threshold=0.9, gray=(230, 255), method=cv2.TM_CCORR_NORMED):
            return "dungeon", None
        if self.rt.hit("MaaNikki_Energy_SkipReward"):
            return "reward", None
        if self.asset("IconUILoading", threshold=0.99, method=cv2.TM_CCORR_NORMED):
            return "loading", None
        return self._classify_blocking_modal()

    def _handle_main_non_modal_page(self, page: str, event, escapes: int) -> tuple[str, int]:
        """Handle world/dungeon/unknown transitions in ``main()``. Returns ``(outcome, escapes)``."""
        if page == "death":
            return ("return_true" if self.revive(event) else "return_false"), escapes
        if page == "quit_confirm":
            ok = self.click_asset("ButtonDungeonQuitOK", threshold=0.75, method=cv2.TM_CCOEFF_NORMED, attempts=1)
            return ("continue" if ok else "return_false"), escapes
        if page == "dungeon":
            ok = (
                self.rt.key("exit", 0)
                and self.wait_page(asset="ButtonDungeonQuitOK", threshold=0.75)
                and self.click_asset("ButtonDungeonQuitOK", attempts=1)
            )
            return ("continue" if ok else "return_false"), escapes
        if self.page_matches("MaaNikki_MainDetected"):
            return "loop", escapes
        if escapes >= 8:
            return "break", escapes
        escapes += 1
        if not self.rt.key("menu", 0.35):
            return "return_false", escapes
        return "continue", escapes

    def main(self, event=lambda value: None):
        self.revived = False
        if self.dismiss_reward(allow_upgrade_result=True) is False:
            return False
        if self.dismiss_realm_confirm() is False:
            return False
        with self.rt.observe():
            star_collect = self.rt.hit("MaaNikki_Home_StarCollectReady")
        if star_collect:
            return self.leave_star_collect()
        if self.page_matches("MaaNikki_MainDetected") and self.wait_page("MaaNikki_MainDetected", already_matched=True):
            return True
        deadline, escapes, loading_remaining = time.monotonic() + 15, 0, 60.0
        modal_pages = frozenset({
            "reward_overlay", "realm_confirm", "reward", "expired_notice",
            "network_notice", "safe_area_return", "fishing_quit_confirm",
            "decompose_tutorial", "blessing_overflow", "missing_resource",
        })
        while not self.rt.stopped:
            observed_at = time.monotonic()
            with self.rt.observe():
                tutorial_started = time.monotonic()
                tutorial = self.dismiss_tutorial()
                if tutorial is False:
                    return False
                if tutorial:
                    deadline += time.monotonic() - tutorial_started
                    continue
                page, payload = self._classify_main_page()
            if page == "star_collect":
                return self.leave_star_collect()
            if page == "main":
                if self.wait_page("MaaNikki_MainDetected", seconds=2):
                    return True
                if time.monotonic() >= deadline:
                    break
                continue
            if page == "loading":
                if loading_remaining <= 0:
                    self.rt.diagnostic("main_loading_timeout", "返回主界面时场景加载超过60秒")
                    self.rt.log("场景加载超过60秒，本项停止。")
                    return False
                if not self.rt.pause(min(0.5, loading_remaining)):
                    return False
                elapsed = time.monotonic() - observed_at
                loading_remaining -= elapsed
                deadline += elapsed
                continue
            if page == "disconnect_notice":
                self.abort_on_disconnect()
            if time.monotonic() >= deadline:
                break
            if page in modal_pages:
                if not self._dispatch_blocking_modal(page, payload, event):
                    return False
            else:
                outcome, escapes = self._handle_main_non_modal_page(page, event, escapes)
                if outcome == "return_true":
                    return True
                if outcome == "return_false":
                    return False
                if outcome == "break":
                    break
                if outcome == "loop":
                    continue
            if self.wait_page("MaaNikki_MainDetected", seconds=min(1.5, max(0, deadline - time.monotonic()))):
                return True
        return False

    def calendar(self):
        if self.back_to("MaaNikki_CalendarReady"):
            return True
        if self.main() and self.enter_page(
            lambda: self.rt.key("calendar", 0),
            "MaaNikki_CalendarReady",
            source="MaaNikki_MainDetected",
            recover=self.main,
        ):
            return True
        self.rt.log("未能进入奇想日历，请检查当前游戏页面。")
        return False

    @staticmethod
    def _wardrobe_tab_underline_bright(frame, x0, x1):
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
        return float((val >= 225).mean()) >= 0.45

    def _wardrobe_ocr_tab_active(self, frame, active_node, inactive_node):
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
        with self.rt.observe():
            frame = self.rt.frame()
            if frame is None:
                return False
            box = self.asset("IconWardrobeFeature", image=frame, threshold=0.78, method=cv2.TM_CCOEFF_NORMED)
            if box and self._wardrobe_tab_underline_bright(frame, box[0] + 8, box[0] + box[2] - 8):
                return True
            return self._wardrobe_ocr_tab_active(frame, "MaaNikki_Wardrobe_DressTab", "MaaNikki_Wardrobe_AbilityTab")

    def ability_page_visible(self):
        with self.rt.observe():
            frame = self.rt.frame()
            if frame is None:
                return False
            if self.asset("ButtonDungeonQuitOK", image=frame, threshold=0.75, method=cv2.TM_CCOEFF_NORMED):
                return False
            box = self.asset("IconAbilityFeature", image=frame, threshold=0.78, method=cv2.TM_CCOEFF_NORMED)
            if box and self._wardrobe_tab_underline_bright(frame, box[0] + 8, box[0] + box[2] - 8):
                return True
            return self._wardrobe_ocr_tab_active(frame, "MaaNikki_Wardrobe_AbilityTab", "MaaNikki_Wardrobe_DressTab")

    def ability_page(self):
        # The centered top tab bar shifts right by half a tab pitch (+63px) when
        # the fourth tab (战斗配置) is not unlocked; the catalog ROIs span both
        # 3-tab and 4-tab positions while requiring the active-tab highlight.
        if self.page_matches(self.ability_page_visible) and self.wait_page(self.ability_page_visible, already_matched=True):
            return True

        def open_wardrobe():
            return self.main() and self.enter_page(
                lambda: self.rt.key("dress", 0),
                self.wardrobe_page_visible,
                source="MaaNikki_MainDetected",
                recover=self.main,
            )

        if open_wardrobe() and self.enter_page(
            lambda: self.rt.key("ability_config", 0),
            self.ability_page_visible,
            source=self.wardrobe_page_visible,
            recover=open_wardrobe,
        ):
            return True
        self.rt.log("未能进入能力配置，请检查换装页面及「游戏键位」中的换装按键是否与游戏内一致；若仍是旧版界面，请先接取“变强吧大喵”任务。")
        return False

    def open_map(self, event=lambda value: None, *, attempts=3, seconds=5):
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

        if self.enter_page(
            open_once, node, source="MaaNikki_MainDetected", recover=self.main,
            attempts=attempts, seconds=seconds,
        ):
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
        record["evidence"] = self.rt.diagnostic(
            "map_" + stage,
            reason,
            image=frame,
            details={"attempt": attempt, "main_detected": record.get("main_detected")},
        )
        event(record)

    def realm(self, kind):
        prefix = {"jihua": "Jihua", "bless": "Bless", "monster": "Monster", "weekly": "Weekly"}[kind]
        destination = f"MaaNikki_{prefix}_PageReady"
        if self.rt.hit(destination) and self.wait_page(destination, already_matched=True):
            return True
        if self.realm_overview() and self.rt.click_template(f"MaaNikki_{prefix}_Entrance"):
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
        destination = "MaaNikki_Monthly_PageReady"
        if self.page_matches("MaaNikki_Monthly_Start") and self.wait_page("MaaNikki_Monthly_Start", already_matched=True):
            return True
        if not (self.main() and self.rt.key("monthly", 0)):
            return False
        if not self.wait_page("MaaNikki_Monthly_Opened", seconds=5):
            if self.rt.stopped:
                return False

            def returned():
                with self.rt.observe():
                    return (
                        self.page_matches("MaaNikki_MainDetected")
                        or self.page_matches("MaaNikki_MenuReady")
                    )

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
        def settled():
            with self.rt.observe():
                return (
                    self.page_matches("MaaNikki_Monthly_Start")
                    or self.page_matches("MaaNikki_Monthly_PageReady")
                )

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
