"""World interaction, gramophone, chat, animal, placement, and realm-amount mixin."""
from __future__ import annotations

from contextlib import nullcontext
import math
import re

import cv2

import navigation.controller as _nav_controller
from task_control import task_time as time

from . import settings as _settings


# Chat panel, 1280x720: the friend list column and its bottom 「跳转至好友」 button.
CHAT_LIST_ROI = [90, 40, 265, 580]
CHAT_FRIENDS_BUTTON_ROI = [120, 650, 220, 50]
PROMPTS = {"music": "编辑歌单|更改音乐", "bottle": "漂流瓶|查看", "delivery": "投递",
           "animal": "变身", "chat": "坐下", "bell": "召唤摇铃|摇动星之铃|摇铃"}
INTERACTION_ROI = [265, 97, 897, 534]
# v3.0 Sea of Stars gramophone (留声机 / 唱片详情) 1280x720 ROIs calibrated on live captures.
GRAMOPHONE_TITLE_ROI = [50, 8, 130, 48]
GRAMOPHONE_CENTER_TRACK_ROI = [165, 326, 385, 48]
GRAMOPHONE_TRACK_CANDIDATE_YS = (444, 254, 539, 159)
GRAMOPHONE_TRACK_CLICK_X = 350
GRAMOPHONE_MAIN_ACTION_ROI = [25, 598, 200, 56]
GRAMOPHONE_SWITCH_BTN_ROI = [545, 598, 165, 56]
GRAMOPHONE_MODAL_TITLE_ROI = [540, 96, 200, 62]
GRAMOPHONE_MODAL_ACTION_ROI = [385, 526, 240, 62]
GRAMOPHONE_MODAL_ALBUM_BADGE_ROI = [255, 422, 785, 42]
GRAMOPHONE_ALBUM_SLOTS = (
    (327, 474), (455, 474), (583, 474),
    (711, 474), (839, 474), (967, 474),
)


class RuntimeInteractionsMixin:
    """Reusable world/UI interaction workflows mixed into daily.runtime.Executors."""

    def _wait_world_prompt(self, prompt):
        if self.ui.wait_text(prompt, INTERACTION_ROI, attempts=3):
            return True
        adjustments = (
            (("forward", .18),),
            (("backward", .30), ("forward", .08)),
            (("right", .28), ("left", .08)),
            (("left", .52), ("right", .08)),
        )
        for steps in adjustments:
            if self.stopped or not self.ui.page_matches("MaaNikki_MainDetected"):
                return False
            for key_name, seconds in steps:
                if not self.hold(key_name, seconds) or not self.pause(.12):
                    return False
            if not self.pause(.15):
                return False
            if self.ui.wait_text(prompt, INTERACTION_ROI, attempts=2):
                return True
        return False

    def interaction(self, kind):
        if not self._wait_world_prompt(PROMPTS[kind]):
            return False
        if kind == "music":
            return self.music_change()
        scope = (
            self.foreground_task("鼠标绑定交互操作")
            if self.game_keys.get("interact").kind == "mouse" else nullcontext()
        )
        with scope:
            if kind == "delivery":
                return self.delivery_page() and self.delivery_confirm()
        return False

    def music_page(self):
        source = self.ui.feature(text=PROMPTS["music"], roi=INTERACTION_ROI)
        destination = self.ui.feature(text="^留声机$", roi=GRAMOPHONE_TITLE_ROI)
        scope = (
            self.foreground_task("鼠标绑定交互操作")
            if self.game_keys.get("interact").kind == "mouse" else nullcontext()
        )
        with scope:
            return self.ui.enter_page(
                lambda: self.key("interact", 0), destination, source=source,
                recover=lambda: self.main() and self.ui.wait_page(source),
            )

    def _gramophone_center_track(self, image=None):
        return re.sub(r"\s+", "", self.ui.text(GRAMOPHONE_CENTER_TRACK_ROI, image=image))

    def _gramophone_unlocked_track_ys(self, frame=None):
        """Return candidate adjacent track row Y centers that contain an unlocked track title."""
        image = self.capture() if frame is None else frame
        if image is None:
            return []
        unlocked = []
        for cy in GRAMOPHONE_TRACK_CANDIDATE_YS:
            x0 = 196 if cy in (539, 159) else 165
            roi = [x0, cy - 23, 550 - x0, 48]
            result = self.recognize("MaaNikki_Daily_OCR", {"roi": roi, "expected": r".+"}, image=image)
            if not result or not result.hit or not result.best_result:
                continue
            bx, by, bw, bh = result.best_result.box
            patch = image[by:by + bh, bx:bx + bw]
            # Unlocked track titles render bright white (~249..251), whereas locked rows render dim gray (~190).
            if patch.size and int(patch.max()) >= 215:
                unlocked.append(cy)
        return unlocked

    def _gramophone_set_playing(self, action_roi):
        return bool(
            self.ui.find(roi=action_roi, text="设为当前播放", exact=True, scroll=False)
            and self.ui.wait_text(r"^取消当前播放$", action_roi, attempts=6)
        )

    def _gramophone_toggle_replay(self, action_roi):
        return bool(
            self.text(action_roi, r"^取消当前播放$")
            and self.ui.find(roi=action_roi, text="取消当前播放", exact=True, scroll=False)
            and self.ui.wait_text(r"^设为当前播放$", action_roi, attempts=6)
            and self._gramophone_set_playing(action_roi)
        )

    def music_change(self):
        # Legacy direct-switch prompt (pre-3.0) has no gramophone panel.
        prompt_text = self.ui.text(INTERACTION_ROI)
        if "更改音乐" in prompt_text and "编辑歌单" not in prompt_text:
            scope = (
                self.foreground_task("鼠标绑定交互操作")
                if self.game_keys.get("interact").kind == "mouse" else nullcontext()
            )
            with scope:
                return self.key("interact", 1)
        if not self.music_page():
            return False
        self.ui.wait_text(r"设为当前播放|取消当前播放|切换歌单", [25, 598, 690, 56], attempts=4)
        # Priority 1: switch to another unlocked track directly on the main 留声机 screen,
        # then click 设为当前播放 if the album/track is not yet active.
        frame = self.capture()
        before_track = self._gramophone_center_track(frame)
        switched_track = False
        for cy in self._gramophone_unlocked_track_ys(frame):
            if self.stopped:
                return False
            if not self.action("Click", target=[GRAMOPHONE_TRACK_CLICK_X, cy]) or not self.pause(.35):
                return False
            for _ in range(4):
                after_track = self._gramophone_center_track()
                if after_track and after_track != before_track:
                    switched_track = True
                    break
                if not self.pause(.25):
                    return False
            if switched_track:
                break
        if switched_track:
            if self.ui.wait_text(r"^设为当前播放$", GRAMOPHONE_MAIN_ACTION_ROI, attempts=2):
                return self._gramophone_set_playing(GRAMOPHONE_MAIN_ACTION_ROI)
            if self.text(GRAMOPHONE_MAIN_ACTION_ROI, r"^取消当前播放$"):
                return True
        if self.text(GRAMOPHONE_MAIN_ACTION_ROI, r"^设为当前播放$"):
            return self._gramophone_set_playing(GRAMOPHONE_MAIN_ACTION_ROI)
        # Priority 2: switch to another unlocked album via 切换歌单 -> 唱片详情.
        gramophone_ready = self.ui.feature(text="^留声机$", roi=GRAMOPHONE_TITLE_ROI)
        modal_ready = self.ui.feature(text="^唱片详情$", roi=GRAMOPHONE_MODAL_TITLE_ROI)
        if self.ui.enter_page(
            lambda: self.ui.find(roi=GRAMOPHONE_SWITCH_BTN_ROI, text="切换歌单", exact=True, scroll=False),
            modal_ready, source=gramophone_ready, recover=self.music_page,
        ):
            self.ui.wait_text(r"设为当前播放|取消当前播放", GRAMOPHONE_MODAL_ACTION_ROI, attempts=4)
            playing = self.recognize(
                "MaaNikki_Daily_OCR",
                {"roi": GRAMOPHONE_MODAL_ALBUM_BADGE_ROI, "expected": r"^正在播放$"},
            )
            playing_x = (
                playing.box[0] + playing.box[2] / 2
                if (playing and playing.hit and playing.box) else None
            )
            candidates = [
                pt for pt in GRAMOPHONE_ALBUM_SLOTS
                if playing_x is None or abs(pt[0] - playing_x) >= 64
            ]
            if not self.text(GRAMOPHONE_MODAL_ACTION_ROI, r"^设为当前播放$"):
                for cx, cy in candidates:
                    if self.stopped:
                        return False
                    if not self.action("Click", target=[cx, cy]) or not self.pause(.35):
                        return False
                    if self.ui.wait_text(r"^设为当前播放$", GRAMOPHONE_MODAL_ACTION_ROI, attempts=3):
                        break
            if self.text(GRAMOPHONE_MODAL_ACTION_ROI, r"^设为当前播放$"):
                return self._gramophone_set_playing(GRAMOPHONE_MODAL_ACTION_ROI)
            # Priority 3: fallback when only one unlocked song & album exist — cancel then re-enable playback.
            return self._gramophone_toggle_replay(GRAMOPHONE_MODAL_ACTION_ROI)
        return self._gramophone_toggle_replay(GRAMOPHONE_MAIN_ACTION_ROI)

    def delivery_page(self):
        source = self.ui.feature(text=PROMPTS["delivery"], roi=INTERACTION_ROI)
        destination = self.ui.feature(text="^确认投递$", roi=self.ui.roi("AreaDialog"))
        return self.ui.enter_page(lambda: self.key("interact", 0), destination, source=source,
                                  recover=lambda: self.main() and self.ui.wait_page(source))

    def delivery_confirm(self):
        roi = self.ui.roi("AreaDialog")
        destination = self.ui.feature(text="^确认$", roi=roi)
        return (self.ui.enter_page(lambda: self.ui.find(roi=roi, text="确认投递", exact=True, scroll=False),
                    destination, source=self.ui.feature(text="^确认投递$", roi=roi),
                    recover=self.delivery_page)
                and self.ui.find(roi=roi, text="确认", exact=True, scroll=False))

    def photo_open(self):
        return self.ui.enter_page(lambda: self.key("photo", 0), "MaaNikki_Daily_PhotoReady",
                                  source="MaaNikki_MainDetected", recover=self.main)

    def photo_shutter(self):
        if not self.key("shutter", .8):
            return False
        if self.wait_hit("MaaNikki_Daily_PhotoTaken", 10):
            return True
        if not self.stopped:
            self.diagnostic("photo_shutter", "未能确认照片已拍摄")
        self.log("未能确认照片已拍摄，请检查相机界面和快门键设置。")
        return False

    def photo(self, mode):
        if not self.photo_open() or not self.photo_shutter():
            return False
        # Only this newly produced photo can be deleted, never an album item.
        if self.setting(mode).get("delete_photo", False):
            return self.click_template("MaaNikki_Daily_PhotoDelete") and self.click_template("MaaNikki_Daily_PhotoDeleteConfirm")
        return True

    def chat(self, mode):
        def sit_on_couch():
            for _ in range(2):
                if not self.main() or not self._wait_world_prompt(PROMPTS["chat"]):
                    return False
                if not self.key("interact", 2):
                    return False
                if self.text([1050, 120, 220, 500], r"牵手|添加好友"):
                    self.key("menu", .5)
                    if not self.hold("forward", .25) or not self.pause(.2):
                        return False
                    continue
                if not self.text(INTERACTION_ROI, PROMPTS["chat"]):
                    return True
            return False

        mouse_interact = self.game_keys.get("interact").kind == "mouse"

        def chat_panel_open():
            # The party channel header, or the 「跳转至好友」 button when the friend
            # list is scrolled so that header is out of view.
            return bool(self.hit("MaaNikki_Daily_GroupChat") or self.text(CHAT_FRIENDS_BUTTON_ROI, "跳转至好友"))

        def stand_up():
            # Confirm the chat drawer is fully closed before pressing interact,
            # otherwise the keystroke is typed into the chat editor and Nikki stays seated.
            # The panel stays open after sending, and the world HUD beside it still
            # reads as the main page. On macOS the editor also keeps focus. Close it
            # with the panel's top-left X first.
            if chat_panel_open() and not self.ui.enter_page(
                    lambda: self.action("Click", target=[32, 32]),
                    lambda: not chat_panel_open(), source=chat_panel_open):
                return False
            if not self.main() or chat_panel_open():
                return False
            with (self.foreground_task("鼠标绑定起身交互") if mouse_interact else nullcontext()):
                for attempt in range(2):
                    prompt = self.text(INTERACTION_ROI, r"起身|坐下")
                    if "起身" not in prompt:
                        if "坐下" in prompt:
                            return True
                        if attempt > 0 or not self.ui.wait_text(r"起身", INTERACTION_ROI, attempts=3):
                            return not self.text(INTERACTION_ROI, r"起身")
                    if not self.key("interact", .5):
                        return False
                    if self.ui.wait_page(lambda: not self.text(INTERACTION_ROI, r"起身"), seconds=2.5):
                        return True
            return not self.text(INTERACTION_ROI, r"起身")

        with (self.foreground_task("鼠标绑定坐下交互") if mouse_interact else nullcontext()):
            # Gathering chat only appears while seated; never open chat standing.
            if not sit_on_couch():
                return False
        sent = False
        try:
            # 3.0: an unread message can open its conversation with the friend list
            # scrolled so the 聚会频道 entry at its top is out of view; accept the
            # open panel (its 「跳转至好友」 button) and scroll the list back up.
            if not self.ui.enter_page(lambda: self.key("chat", 0), chat_panel_open,
                                      source="MaaNikki_MainDetected", recover=sit_on_couch):
                return False
            if not self.ui.wait_page("MaaNikki_Daily_GroupChat", stable=True, seconds=2):
                if not (self.ui.scroll(CHAT_LIST_ROI, 1800) and self.pause(.5)):
                    return False
            # An unread message opens its own conversation first while the party
            # channel entry stays visible, so the entry must be clicked. Wait for
            # the panel to finish sliding in so the click lands on the entry.
            def party_ready():
                return self.ui.wait_page("MaaNikki_Daily_GroupChat", stable=True)
            if not (party_ready() and self.click_template("MaaNikki_Daily_GroupChat", attempts=1)
                    and party_ready()):
                self.log("未能切换到聚会频道，本次不发言。")
                return False
            raw_chat = self.setting(mode).get("chat_text")
            content = (str(raw_chat).strip() if raw_chat is not None else "")[:40] or "1"
            if not content:
                return False
            # Selecting the channel removes editor focus. Refocus inside the text
            # field, clear of the emoji and Send buttons, in the 1280x720 frame.
            toast_roi = [460, 160, 360, 100]
            empty_toast = r"无法发送空|無法發送空|空白信息|空白消息"
            for attempt in range(2):
                if (not self.action("Click", target=[500, 680])
                        or not self.pause(.3)
                        or not self.input_text(content)
                        or not self.pause(.2)):
                    return False
                # Chat opening is rebindable; the text editor's Send is always Enter.
                if not self.key(13, .5):
                    return False
                if not self.text(toast_roi, empty_toast):
                    sent = True
                    return stand_up()
                if attempt == 0:
                    self.log("聚会频道触发空白消息提示，等待提示消失后重新输入发送。", detail=True)
                    self.ui.wait_page(lambda: not self.text(toast_roi, empty_toast), seconds=2.5)
                    continue
                self.log("聚会频道发言失败：游戏提示无法发送空白信息。")
                return False
            return False
        finally:
            if not sent and not self.stopped:
                stand_up()

    def animal(self, card, times=None):
        if times is None:
            times = card.remaining if card.remaining is not None else (3 if card.rule.key == "animal_three" else 1)
        if type(times) is not int or not 1 <= times <= 3:
            return False
        mouse_interact = self.game_keys.get("interact").kind == "mouse"
        with (self.foreground_task("鼠标绑定动物互动") if mouse_interact else nullcontext()):
            for _ in range(times):
                if not self.ui.wait_text("变身", INTERACTION_ROI, attempts=10) or not self.key("interact", 2):
                    return False
        roi = self.ui.roi("AreaDialog")
        return (self.key("exit", 0) and self.ui.wait_page(text="^确认$", roi=roi)
                and self.ui.find(roi=roi, text="确认", exact=True, scroll=False))

    def select_item(self):
        def item_browser_ready():
            # The category icon is also present while configuring quick slots.
            # It cannot prove that Finish Settings has actually been clicked.
            return (self.hit("MaaNikki_Daily_ItemCategory")
                    and not self.hit("MaaNikki_Daily_ItemFinish"))

        def drawer_open():
            # The category tab can outlive the drawer in placement mode, and the
            # ItemSetting gear only exists on the wheel. The 快捷设置 button is
            # drawn by the drawer itself.
            return item_browser_ready() and bool(self.text([1040, 640, 170, 55], "快捷设置"))

        def open_wheel():
            return self.main() and self.ui.enter_page(lambda: self.hold("item", 3),
                "MaaNikki_Daily_ItemSetting", source="MaaNikki_MainDetected", recover=self.main)
        def open_settings():
            return open_wheel() and self.ui.enter_page(lambda: self.click_template(
                "MaaNikki_Daily_ItemSetting", attempts=1, wait_seconds=0), "MaaNikki_Daily_ItemFinish",
                source="MaaNikki_Daily_ItemSetting", recover=open_wheel)
        first_roi = list(self.ui.roi("AreaItemFirstItem"))
        if not (open_settings() and self.ui.enter_page(lambda: self.click_template(
                    "MaaNikki_Daily_ItemFinish", attempts=1, wait_seconds=0), item_browser_ready,
                    source="MaaNikki_Daily_ItemFinish", recover=open_settings)
                and self.click_template("MaaNikki_Daily_ItemCategory")
                and self.pause(.5) and self.action("Click", target=first_roi)
                and self.pause(.5)):
            return False

        def wait_placement_opened(seconds):
            # Large 3D ornaments can take over a second to load their preview and
            # close the item browser. Because MouseLeft is also the default Place
            # binding in placement mode, wait for that transition before concluding
            # that the click left the browser open.
            deadline = time.monotonic() + seconds
            still_open = False
            while not self.stopped and time.monotonic() < deadline:
                with self.observe(fresh=True):
                    if (self.placement_ready()
                            or self.hit("MaaNikki_Daily_LanternConfirm")
                            or not drawer_open()):
                        return True
                    still_open = True
                if not self.pause(.25):
                    return False
            return not still_open

        if wait_placement_opened(2.5):
            return True
        if self.stopped:
            return False
        # Clicking an already-deployed ornament recalls it and keeps the drawer open;
        # retry slot 1 once before stepping past unplaceable items (e.g. fireworks).
        self.log("摆饰选择面板仍打开，可能已收回原有摆饰，再选择一次进入放置。")
        if not (self.action("Click", target=first_roi) and self.pause(.5)):
            return False
        if wait_placement_opened(1.5):
            return True
        if self.stopped:
            return False
        # Verified 720p 2-column x 6-row visible grid in the 摆饰 drawer:
        # col step = +82 px, row step = +87 px relative to AreaItemFirstItem.
        fx, fy, fw, fh = first_roi
        fallback_slots = [
            [fx + col * 82, fy + row * 87, fw, fh]
            for row in range(6)
            for col in range(2)
            if not (row == 0 and col == 0)
        ]
        self.log("首个摆饰点击后未进入放置模式，依次尝试后续摆饰格位。", detail=True)
        for slot_roi in fallback_slots:
            if self.stopped:
                return False
            if not (self.action("Click", target=slot_roi) and self.pause(.4)):
                return False
            if wait_placement_opened(1.2):
                return True
        return True

    def _placement_controls(self, pattern, *, image=None):
        # Check both the full bottom hint bar (y=500..720) and the right-middle
        # placement action column (✓ 放置 / ✕ 取消, x=1100..1280, y=300..480) so
        # bright beach/water reflections behind the bottom bar cannot hide 放置.
        bottom = self.text([0, 500, 1280, 220], pattern, image=image)
        if bottom:
            return bottom
        return self.text([1100, 300, 180, 180], pattern, image=image)

    def _placement_load(self, *, image=None):
        raw = self.text([1020, 60, 260, 60], r"\d+\s*[/／]\s*\d+", image=image)
        match = re.search(r"(\d+)\s*[/／]\s*(\d+)", raw or "")
        if not match:
            return None
        used, cap = int(match.group(1)), int(match.group(2))
        return (used, cap) if cap > 0 and 0 <= used <= cap else None

    def _placement_confirm_button(self, *, image=None):
        result = self.recognize(
            "MaaNikki_Daily_OCR",
            {"roi": [1100, 300, 180, 180], "expected": "放置"},
            image=image,
        )
        if not result or not result.hit or not result.box:
            return None
        bx, by, bw, _bh = result.box
        # Green ✓ circle sits centred 23 px above the 放置 label on 720p captures.
        return [int(bx + bw / 2), max(300, int(by - 23))]

    def placement_ready(self):
        # The category tab and minimap can remain visible in placement mode.
        # Require the actual placement control instead of their disappearance.
        return bool(self._placement_controls(r"放置|摆放"))

    def _try_place_angles(self):
        def pitch_camera(total_dy, *, step=240):
            remaining = int(total_dy)
            while remaining:
                delta = max(-step, min(step, remaining))
                if not _nav_controller.relative_camera(self.controller, 0, delta):
                    return False
                remaining -= delta
                if remaining and not self.pause(.08):
                    return False
            return self.pause(.3)

        def restore_sky_pitch():
            if not self.stopped:
                pitch_camera(480)

        if not _nav_controller.relative_camera(self.controller, 0, -133) or not self.pause(.3):
            return "error"
        init_frame = self.capture()
        recover_before = bool(self._placement_controls(r"收回|回收", image=init_frame))
        load_before = self._placement_load(image=init_frame)
        button_fallback_used = False
        sky_pitched = False
        # Phase 1: normal pitch across 8 narrow headings (existing behavior).
        # Phase 2: if every normal-view heading is blocked (common for giant
        # ornaments whose footprint overlaps Nikki or nearby slopes), pitch up
        # toward the sky to project the placement point farther out and sweep
        # wider headings around Nikki.
        phases = ((8, -133, False), (8, -360, True))
        for attempts, yaw_step, high_pitch in phases:
            if high_pitch:
                self.log("常规视角各朝向均无法放置摆饰，尝试拉高视角后重试。", detail=True)
                if not pitch_camera(-960):
                    return "error"
                sky_pitched = True
            for _ in range(attempts):
                if not self.key("place", .3):
                    return "error"
                while True:
                    deadline = time.monotonic() + 4
                    confirmations = 0
                    rejected = False
                    last_frame = None
                    while not self.stopped and time.monotonic() < deadline:
                        frame = self.capture()
                        if frame is None:
                            return "error"
                        last_frame = frame
                        if self.hit("MaaNikki_Daily_CantPlace", image=frame):
                            rejected = True
                            break
                        toast = self.text([250, 100, 780, 420], r"放置成功|已放置|不可放置|无法放置", image=frame)
                        if re.search(r"不可放置|无法放置", toast):
                            rejected = True
                            break
                        success = bool(re.search(r"放置成功|已放置", toast))
                        load_now = None if success or load_before is None else self._placement_load(image=frame)
                        load_increased = (
                            load_before is not None
                            and load_now is not None
                            and load_now[0] > load_before[0]
                        )
                        controls = "" if (success or load_increased) else self._placement_controls(r"放置|摆放|收回|回收", image=frame)
                        preview = bool(re.search(r"放置|摆放", controls))
                        recover_ready = bool(re.search(r"收回|回收", controls))
                        returned = self.hit("MaaNikki_MainDetected", image=frame)
                        confirmed = (
                            success
                            or load_increased
                            or (returned and not preview)
                            or (recover_ready and not recover_before)
                        )
                        confirmations = confirmations + 1 if confirmed else 0
                        if confirmations >= 2:
                            self.log("已确认摆饰放置完成，稍后核实任务积分。", detail=True)
                            if not self.main():
                                return "error"
                            if sky_pitched:
                                restore_sky_pitch()
                            return "placed"
                        if not self.pause(.3):
                            return "error"
                    # If raw MouseLeft had zero effect (load positively unchanged and
                    # placement preview + on-screen ✓ 放置 button still present), click
                    # the on-screen ✓ 放置 button once without risking duplicate placement.
                    if (
                        not rejected
                        and not button_fallback_used
                        and last_frame is not None
                        and load_before is not None
                    ):
                        load_after = self._placement_load(image=last_frame)
                        confirm_pt = self._placement_confirm_button(image=last_frame)
                        if (
                            load_after is not None
                            and load_after[0] == load_before[0]
                            and confirm_pt is not None
                        ):
                            button_fallback_used = True
                            self.log("鼠标左键未触发摆饰放置，改点界面放置确认按钮一次。", detail=True)
                            if not (self.action("Click", target=confirm_pt) and self.pause(.3)):
                                return "error"
                            continue
                    break
                # Retry only after an explicit cannot-place response. An ambiguous
                # submitted placement must not create another object.
                if not rejected:
                    self.log("摆饰停止：点击后未能确认放置结果。")
                    self.save_placement_failure("placement_unconfirmed")
                    self.main()
                    if sky_pitched:
                        restore_sky_pitch()
                    return "error"
                if not _nav_controller.relative_camera(self.controller, yaw_step, 0) or not self.pause(.3):
                    return "error"
                deadline = time.monotonic() + 3
                while not self.stopped and self.hit("MaaNikki_Daily_CantPlace"):
                    if time.monotonic() >= deadline or not self.pause(.3):
                        self.log("无法放置提示未消失，本项停止，避免重复提交。")
                        self.main()
                        if sky_pitched:
                            restore_sky_pitch()
                        return "error"
        if sky_pitched:
            restore_sky_pitch()
        return "cannot_place"

    def place(self):
        # Retry once after shifting to a fresh spot if all orientations are blocked
        # (for instance by a nearby prop in Starsea co-op).
        for spot in range(2):
            # Selecting the item / confirming a lantern can activate placement
            # immediately. Do not move away from UI controls after these inputs.
            with self.ui.preserve_cursor():
                if (not self.background_mode() and not _settings.foreground_inputs()) or not self.select_item():
                    self.log("摆饰停止：未能选择摆饰。")
                    return False
                lantern = self.hit("MaaNikki_Daily_LanternConfirm")
                if lantern:
                    if (not self.click_template("MaaNikki_Daily_LanternConfirm")
                            or not self.ui.find(roi=self.ui.roi("AreaDialog"), text="确认", exact=True, scroll=False)):
                        return False
                if not self.ui.wait_page(self.placement_ready, seconds=20):
                    self.log("摆饰停止：选中物品后未出现放置操作提示。")
                    self.save_placement_failure("placement_not_ready")
                    self.main()
                    return False
            if not _settings.foreground_inputs():
                self.log("摆饰调整视角需要前台鼠标和键盘输入，请设置为 Seize。")
                self.main()
                return False
            with self.foreground_task("放置摆饰（需控制视角与鼠标放置）"):
                outcome = self._try_place_angles()
                if outcome == "placed":
                    return True
                if outcome != "cannot_place":
                    return False
                if spot == 0:
                    self.key("recover", .3)
                    if not self.pause(.5) or not self.main() or not self.hold("forward", 1.4):
                        return False
                    self.log("当前位置摆饰受阻，微调站位后重试放置。", detail=True)
                    continue
                self.save_placement_failure("cannot_place")
                self.key("recover", .3)
        self.log("当前朝向均无法放置摆饰，本项停止。")
        self.main()
        return False

    def save_placement_failure(self, stage):
        self.diagnostic("placement", stage)

    def set_amount(self, kind, minimum_energy, *, desired_count=None, allow_partial_cap=False):
        self._last_jihua_capped = False
        self._last_jihua_staged_energy = 0
        if kind != "jihua":
            def read_quick_count():
                res = self.recognize("MaaNikki_Daily_QuickCount")
                raw_frac = getattr(res.best_result, "text", "") if res and res.hit else ""
                m_frac = re.search(r"(\d+)\s*[/／]\s*(\d+)", raw_frac)
                if m_frac:
                    cur, cap = int(m_frac.group(1)), int(m_frac.group(2))
                    if 1 <= cur <= cap <= 99:
                        return cur, cap
                summary = self.text([470, 396, 340, 38])
                m_sum = re.search(r"领取奖励\s*(\d+)\s*次", summary)
                if m_sum and 1 <= int(m_sum.group(1)) <= 99:
                    return int(m_sum.group(1)), None
                return None, None

            current, max_count = read_quick_count()
            if current is None:
                self.diagnostic("realm_amount", "无法读取快速挑战次数", details={"kind": kind})
                self.log("无法读取挑战数量，请补充数量弹窗截图；本次未确认消耗。")
                return False
            desired = int(desired_count) if desired_count is not None else 1
            if desired_count is None and minimum_energy:
                text = self.text([400, 215, 480, 225])
                match = re.search(r"(?:消耗|投入|注入)\D{0,8}(\d+)\s*(?:点|活跃能量)", text)
                if not match or int(match.group(1)) <= 0 or int(match.group(1)) % current:
                    self.diagnostic("realm_amount", "无法读取本次活跃能量消耗", details={"kind": kind, "text": text})
                    self.log("无法读取本次活跃能量消耗，不自动调整挑战次数。")
                    return False
                desired = math.ceil(minimum_energy / (int(match.group(1)) // current))
            if max_count is not None and desired > max_count:
                desired = max_count
            if current != desired:
                if max_count is not None and desired == max_count:
                    prefix = {"bless": "Bless", "monster": "Monster", "weekly": "Weekly"}.get(kind)
                    clicked = (
                        self.click_template(f"MaaNikki_{prefix}_Max", wait_seconds=0.25)
                        if prefix and self.context.get_node_data(f"MaaNikki_{prefix}_Max")
                        else (self.action("Click", target=[733, 338, 27, 27]) and self.pause(0.25))
                    )
                    if not clicked:
                        return False
                else:
                    plus_box = [698, 338, 27, 27]
                    if current < desired:
                        # Try the + step button immediately left of Max ([733, 338, 27, 27]),
                        # falling back to proportional slider track selection if unchanged.
                        if not (self.action("Click", target=plus_box) and self.pause(0.2)):
                            return False
                        stepped, new_max = read_quick_count()
                        if new_max is not None:
                            max_count = new_max
                        if stepped == current + 1:
                            current = stepped
                            while current < desired:
                                if not (self.action("Click", target=plus_box) and self.pause(0.2)):
                                    return False
                                nxt, _ = read_quick_count()
                                if nxt is None or nxt <= current:
                                    break
                                current = nxt
                        elif max_count is not None and max_count > 1:
                            track_x = round(562 + (desired - 1) / (max_count - 1) * (718 - 562))
                            if not (self.action("Click", target=[track_x, 351]) and self.pause(0.25)):
                                return False
                    elif max_count is not None and max_count > 1:
                        # When opening count already exceeds desired, jump along the slider track
                        # and fine-tune upward if rounding landed short of desired.
                        track_x = round(562 + (desired - 1) / (max_count - 1) * (718 - 562))
                        if not (self.action("Click", target=[track_x, 351]) and self.pause(0.25)):
                            return False
                        slid, _ = read_quick_count()
                        while slid is not None and slid < desired:
                            if not (self.action("Click", target=plus_box) and self.pause(0.2)):
                                return False
                            nxt, _ = read_quick_count()
                            if nxt is None or nxt <= slid:
                                break
                            slid = nxt
                adjusted_cur, _ = read_quick_count()
                if adjusted_cur != desired:
                    self.diagnostic(
                        "realm_amount",
                        "快速挑战数量未能设置为目标值",
                        details={"kind": kind, "desired": desired, "actual": adjusted_cur, "max": max_count},
                    )
                    self.log("挑战数量未能设置为要求值，取消本项。")
                    return False
            self.log(f"已确认本次挑战数量：{desired} 次。")
            return True

        count_node = "MaaNikki_Daily_JihuaCount"
        data = self.context.get_node_data(count_node) or {}
        recognition = data.get("recognition")
        roi = recognition.get("param", {}).get("roi") if isinstance(recognition, dict) else data.get("roi")
        if not roi:
            return False

        is_kg_unit = False

        def _parse_jihua_units(raw_str):
            nonlocal is_kg_unit
            m = re.fullmatch(r"\s*(\d+)(?:\.0+)?\s*([kK][gG])?\s*", raw_str or "")
            if not m:
                return None
            val = int(m.group(1))
            if not (1 <= val <= 999):
                return None
            if m.group(2) or "." in (raw_str or ""):
                is_kg_unit = True
            return val

        def read_jihua_count():
            res = self.recognize(count_node)
            raw_text = getattr(res.best_result, "text", "") if res and res.hit else ""
            val = _parse_jihua_units(raw_text)
            if val is not None:
                return val
            frame = self.frame()
            if frame is not None and len(roi) == 4:
                rx, ry, rw, rh = map(int, roi)
                crop = frame[max(0, ry):min(frame.shape[0], ry + rh), max(0, rx):min(frame.shape[1], rx + rw)]
                if crop.size > 0:
                    up = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
                    padded = cv2.copyMakeBorder(up, 12, 12, 12, 12, cv2.BORDER_REPLICATE)
                    ph, pw = padded.shape[:2]
                    for only_rec in (True, False):
                        res_up = self.recognize("MaaNikki_Daily_OCR", {
                            "roi": [0, 0, pw, ph],
                            "only_rec": only_rec,
                            "expected": r"^\s*\d+(?:\.0+)?\s*(?:[kK][gG])?\s*$",
                            "threshold": 0.45,
                        }, image=padded)
                        txt_up = getattr(res_up.best_result, "text", "") if res_up and res_up.hit else ""
                        val = _parse_jihua_units(txt_up)
                        if val is not None:
                            return val
            return None

        def read_jihua_energy():
            # Dedicated single-row ROI below "预计获得 ... 100" so gain digits never shadow cost digits.
            row_text = self.text([485, 408, 320, 36])
            m_row = re.search(r"(?:消耗|投入|注入)\D{0,16}(\d+)", row_text)
            if m_row and int(m_row.group(1)) > 0:
                return int(m_row.group(1)), row_text
            if "消耗" in row_text:
                frame = self.frame()
                if frame is not None:
                    crop = frame[408:444, 640:805]
                    if crop.size > 0:
                        up = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
                        padded = cv2.copyMakeBorder(up, 12, 12, 12, 12, cv2.BORDER_REPLICATE)
                        ph, pw = padded.shape[:2]
                        res_cost = self.recognize("MaaNikki_Daily_OCR", {
                            "roi": [0, 0, pw, ph],
                            "expected": r"^\s*\d+\s*$",
                            "threshold": 0.45,
                        }, image=padded)
                        txt_cost = getattr(res_cost.best_result, "text", "") if res_cost and res_cost.hit else ""
                        m_num = re.search(r"\d+", txt_cost)
                        if m_num and int(m_num.group(0)) > 0:
                            return int(m_num.group(0)), f"{row_text} {txt_cost}".strip()
            wide_text = self.text([400, 215, 480, 240])
            m_wide = re.search(r"(?:消耗|投入|注入)\D{0,8}(\d+)\s*(?:点|活跃能量)", wide_text)
            if not m_wide and "预计获得" not in wide_text:
                m_wide = re.search(r"(?:消耗|投入|注入)\D{0,8}(\d+)", wide_text)
            if m_wide and int(m_wide.group(1)) > 0:
                return int(m_wide.group(1)), wide_text
            return None, (row_text or wide_text)

        current = read_jihua_count()
        if current is None:
            self.diagnostic("realm_amount", "无法读取激化投入数量", details={"kind": kind, "roi": list(roi)})
            self.log("无法读取挑战数量，请补充数量弹窗截图；本次未确认消耗。")
            return False
        desired = int(desired_count) if desired_count is not None else 1
        cost = None
        if desired_count is None and minimum_energy:
            cost, cost_text = read_jihua_energy()
            if cost is None or cost <= 0:
                self.diagnostic("realm_amount", "无法读取激化活跃能量消耗", details={"kind": kind, "text": cost_text})
                self.log("无法读取本次活跃能量消耗，不自动调整挑战次数。")
                return False
            desired = (
                math.ceil(minimum_energy / (cost // current))
                if cost % current == 0
                else math.ceil(minimum_energy * current / cost)
            )
        desired = max(1, min(999, desired))

        unit_suffix = ".0kg" if is_kg_unit else " 个"
        if current != desired:
            minus_box = [568, 301, 22, 22]
            plus_box = [697, 301, 22, 22]
            input_box = list(roi)

            def step_adjust(cur_val, target_val, max_passes=2):
                val = cur_val
                for _ in range(max_passes):
                    diff = target_val - val
                    if diff == 0:
                        return val
                    btn = plus_box if diff > 0 else minus_box
                    steps = min(abs(diff), 45)
                    for _click in range(steps):
                        if not (self.action("Click", target=btn) and self.pause(0.16)):
                            return None
                    nxt = read_jihua_count()
                    if nxt is None or nxt == val:
                        return nxt
                    val = nxt
                    if abs(target_val - val) > (45 if is_kg_unit else 8):
                        break
                return val

            adjusted = None
            if abs(desired - current) <= (45 if is_kg_unit else 8):
                adjusted = step_adjust(current, desired)
            else:
                if not self.action("Click", target=input_box):
                    return False
                active = self._active_inputs()
                if self._use_window_input(active):
                    if not self.action("ClickKey", key=35):
                        return False
                    for _ in range(max(4, len(str(current)) + 2)):
                        if not self.action("ClickKey", key=8):
                            return False
                    for _ in range(2):
                        if not self.action("ClickKey", key=46):
                            return False
                else:
                    if not self.action("KeyDown", key=17):
                        return False
                    try:
                        if not self.key(65, 0.1):
                            return False
                    finally:
                        self.release_key(17)
                if not self.input_text(str(desired)) or not self.pause(0.15):
                    return False
                self.action("ClickKey", key=13)
                if not self.pause(0.25):
                    return False
                adjusted = read_jihua_count()
                if adjusted is not None and adjusted != desired:
                    if abs(desired - adjusted) <= 12:
                        adjusted = step_adjust(adjusted, desired)
                    elif adjusted == current and abs(desired - current) <= 45:
                        adjusted = step_adjust(current, desired)

            capped_at = None
            if adjusted is not None and adjusted < desired:
                if self.action("Click", target=plus_box) and self.pause(0.18):
                    probe = read_jihua_count()
                    if probe == adjusted:
                        capped_at = adjusted
            if adjusted != desired:
                if allow_partial_cap and capped_at is not None and 1 <= capped_at < desired:
                    self._last_jihua_capped = True
                    if cost is not None and current > 0:
                        self._last_jihua_staged_energy = max(1, round(capped_at * cost / current))
                    self.log(f"当前所选激化材料已达持有上限，本次先投入 {capped_at}{unit_suffix}。")
                    return True
                self.diagnostic(
                    "realm_amount",
                    "激化投入数量达到材料上限" if capped_at is not None else "激化数量未能设置为目标值",
                    details={"kind": kind, "desired": desired, "actual": adjusted, "capped_at": capped_at},
                )
                self.log(
                    f"当前所选激化材料最多仅可投入 {capped_at}{unit_suffix}（不足所需 {desired}{unit_suffix}），取消本项。"
                    if capped_at is not None
                    else "挑战数量未能设置为要求值，取消本项。"
                )
                return False
        if cost is not None and current > 0:
            self._last_jihua_staged_energy = max(1, round(desired * cost / current))
        self.log(f"已确认本次激化投入数量：{desired}{unit_suffix}。")
        return True
