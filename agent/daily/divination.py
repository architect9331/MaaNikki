"""Daily task for 真真占卜. Coordinates are in the framework's 720p frame."""
from __future__ import annotations

import math
import re

import cv2

from account_state import AccountState, game_day
from navigation.models import MapSpec, NavigationError, Point, Route
from navigation.vision import Locator
from task_control import TaskStopped, task_time as time
from vision import prepared_template
from .divination_board import (
    CENTERS, SKILLS, find, match, on_board, read_board, read_counters, remaining,
)
from .settings import ROOT

# The atlas covers only the street from the spire to the tent. Its pixels
# are local minimap units, never coordinates in the global Miraland map.
STREET = MapSpec("divination", "露珀之家", ROOT / "resource/navigation/divination.png",
                 1., 296, 296, position_score_floor=.69)
WALK = Route("divination", STREET.id, (
    Point(102, 190, 7), Point(126, 149, 2.5), Point(134, 144, 2),
    Point(145, 146, 2.5), Point(155, 145, 2), Point(178, 110, 1.4),
), 12, 70, None, {})
# The minimap marker is behind the counter. Use it for the bearing only.
TENT = Point(177, 106.5)
# The prompt follows the NPC on screen. Side-on approaches put it near x=320.
TALK_ROI = (140, 150, 1000, 390)
# Full right column of the 西西亚 Whim Calendar page: 真真占卜 sits in row 1
# (y≈251) when no other card precedes it, or lower rows (y≈436+) otherwise.
CALENDAR_CARD_ROI = (645, 95, 540, 550)
# South-west quadrant around the centered 真真占卜 pin: covers both zoomed-out
# (≈577, 432) and zoomed-in (≈525, 488 or closer) map views without reaching
# the eastern spire (x≈722) or western island spires (x<200).
SPIRE_ROI = (430, 371, 205, 155)
MAIN = "MaaNikki_MainDetected"
ENTRY = "MaaNikki_Divination"
PARK = (953, 97)
MAX_ROUNDS = 3
DEFAULT_THREAD_TARGET = 200
DEFAULT_THREAD_MAX_ROUNDS = 12
MAX_CUSTOM_ROUNDS = 50
MAX_ADJUSTMENTS = 3
SKILL_LABELS = {"column": "垂星", "row": "月弦", "square": "秘阵"}
DIALOGUE_CHOICE_ROI = [806, 300, 440, 260]
# Right-hand settlement summary panel (x=680..1120): covers '占卜结束',
# '已获得全部线索' (right edge ~x=1058), '好运未至', and '今日还可获得线索'
# without scanning the glowing crystal ball on the left.
SETTLEMENT_TEXT_ROI = [680, 180, 440, 380]
REWARD_ROW_ROI = (690, 340, 410, 175)
RESULT_BUTTONS = {"again": ("再来一局", (877, 547, 196, 78)), "exit": ("退出", (747, 551, 132, 63))}
CAP_NOTICE_ROI = [200, 70, 880, 420]
THREAD_CAP_RE = re.compile(r"丝线.*已达.*上限|今日丝线.*上限")
THREAD_HOLDING_RE = re.compile(r"持有[:：]?(\d+)")
EXHAUSTED_SETTLE_RE = re.compile(r"已获得全部线索|全部线索")
NO_CLUE_SETTLE_RE = re.compile(r"好运未至|未获得好运")


def nearby_pose(locator, image, point, radius):
    try:
        pose = locator.locate(image, hint=(point.x, point.y), commit=False)
    except TaskStopped:
        raise
    except NavigationError:
        return None
    # Only movement needs a heading. A visible prompt can be used without it.
    # Respect the map's calibrated position_score_floor (e.g. 0.68 in 地下·锈舌巷,
    # 0.69 in 露珀之家) rather than clamping it up to 0.72.
    spec = getattr(locator, "spec", None)
    floor = getattr(spec, "position_score_floor", None)
    min_score = .72 if floor is None else floor
    if (pose.position_reliable and pose.score >= min_score
            and math.hypot(pose.x-point.x, pose.y-point.y) <= radius):
        return pose
    return None


def near(locator, image, point, radius):
    return nearby_pose(locator, image, point, radius) is not None


def prompt(gray):
    return find(gray, "talk", TALK_ROI, .72)


def world_icons(gray):
    # MainDetected thresholds bright pixels. Check the same three corner
    # icons in grayscale when a dim frame loses those highlights.
    root = ROOT / "resource/image/nikki/common"
    for name, patch in (("dress", gray[14:56, 1216:1266]),
                        ("sketch", gray[10:56, 1163:1215]),
                        ("pearpal", gray[12:62, 18:68])):
        ref = prepared_template(root / f"main_{name}_icon.png", grayscale=True).image
        if match(patch, ref)[0] < .74:
            return False
    return True


def approach_key(pose):
    if pose.heading is None or math.hypot(pose.x-TENT.x, pose.y-TENT.y) < 2.3:
        return None
    bearing = math.degrees(math.atan2(TENT.x-pose.x, pose.y-TENT.y))
    sector = int((bearing - pose.heading + 45) % 360 // 90)
    return ("forward", "right", "backward", "left")[sector]


def destination_name(gray):
    return find(gray, "destination", (93, 489, 235, 96))


def detail(gray):
    if destination_name(gray):
        return find(gray, "teleport", (932, 602, 295, 113))
    return None


def spire_on_map(gray):
    return (find(gray, "map", (94, 490, 205, 90))
            and find(gray, "spire", SPIRE_ROI, .77))


def destination(gray):
    if detail(gray):
        return "detail", None
    row = find(gray, "list", (675, 177, 551, 391))
    return ("list", row) if row else None


def dialogue(gray):
    return find(gray, "npc", (290, 508, 230, 88))


def crystal(gray):
    return find(gray, "ball", (452, 488, 369, 134))


def skill_prompt(gray):
    return find(gray, "skill", (340, 38, 594, 65))


def result_action(gray):
    count = remaining(gray)
    if count is None:
        return None
    target = (find(gray, "again", (877, 547, 196, 78)) if count
              else find(gray, "exit", (747, 551, 132, 63)))
    return (count, target) if target else None


class Divination:
    def __init__(self, runtime, options=None):
        self.rt = runtime
        self.image = self.gray = self.generation = None
        self.stage = "启动"
        opts = options if isinstance(options, dict) else {}
        mode = str(opts.get("mode", "clues")).strip().lower()
        self.mode = mode if mode in ("clues", "thread", "rounds") else "clues"
        if self.mode == "thread":
            self.target_thread = max(1, int(opts.get("target_thread", DEFAULT_THREAD_TARGET)))
            self.max_rounds = max(1, min(MAX_CUSTOM_ROUNDS, int(opts.get("max_rounds", DEFAULT_THREAD_MAX_ROUNDS))))
        elif self.mode == "rounds":
            self.target_thread = 0
            self.max_rounds = max(1, min(MAX_CUSTOM_ROUNDS, int(opts.get("max_rounds", 10))))
        else:
            self.target_thread = 0
            self.max_rounds = MAX_ROUNDS
        self.clues_exhausted = False
        self.round_thread = 0
        self.round_thread_est = 0.0
        self.total_thread = 0
        self.bag_thread_prev = None
        self.thread_capped = False
        self._already_done_at_npc = False
        self.network_dismissed = 0

    def _ocr_text(self, roi, image=None):
        raw = self.rt.text(roi, image=self.image if image is None else image)
        return raw if isinstance(raw, str) else ""

    def _find_dialogue_choice(self, expected):
        result = self.rt.recognize(
            "MaaNikki_Daily_OCR",
            {"roi": DIALOGUE_CHOICE_ROI, "expected": expected},
            self.image,
        )
        box = getattr(getattr(result, "best_result", None), "box", None) if result and result.hit else None
        if not box or len(box) < 4:
            return None
        return int(box[0] + box[2] // 2), int(box[1] + box[3] // 2)

    def _check_thread_cap(self):
        if self.thread_capped or self.mode != "thread":
            return
        notice = re.sub(r"\s+", "", self._ocr_text(CAP_NOTICE_ROI))
        if notice and THREAD_CAP_RE.search(notice):
            self.thread_capped = True

    def _read_settlement_bag_thread(self):
        """Hover the thread icon in the settlement reward row to read exact backpack count.

        Rewards are sorted by (quality DESC, id ASC), and at most 1 purple + 2 blue
        collectibles + 1 bling can precede Pure Thread, so it always sits in the first
        5 visible slots without scrolling. Hovering (never clicking) opens the tooltip
        immediately to the left of the icon; cursor is always parked back afterward.
        """
        if self.mode != "thread" or self.gray is None:
            return None
        # Downscaled 720p captures soften the thin 1px yarn lines (~0.76 score
        # vs <=0.32 for all other reward icons); tooltip OCR verifies '丝线' + '持有'.
        icon = find(self.gray, "thread_reward", REWARD_ROW_ROI, .65)
        if not icon:
            return None
        tx, ty = icon
        tip_roi = [max(200, tx - 365), max(250, ty - 55), 355, 145]
        self.fresh()
        if not self.rt.action("TouchMove", target=[tx, ty], focus_generation=self.focus):
            return None
        try:
            self.pause(.30)
            for attempt in range(3):
                self.capture()
                text = re.sub(r"\s+", "", self._ocr_text(tip_roi))
                if "丝线" in text:
                    m = THREAD_HOLDING_RE.search(text)
                    if m:
                        return int(m.group(1))
                if attempt < 2:
                    self.pause(.22)
            return None
        finally:
            self.fresh()
            self.rt.action("TouchMove", target=list(PARK), focus_generation=self.focus)
            self.pause(.22)
            self.capture()

    def _settlement_outcome(self):
        outcome = result_action(self.gray)
        if outcome is not None:
            count, default_target = outcome
            if self.mode == "clues":
                return count, default_target
            again = find(self.gray, "again", (877, 547, 196, 78))
            exit_pt = find(self.gray, "exit", (747, 551, 132, 63))
            return (count, again, exit_pt) if (again and exit_pt) else None
        if not find(self.gray, "result", (766, 161, 250, 109)):
            return None
        again = find(self.gray, "again", (877, 547, 196, 78))
        exit_pt = find(self.gray, "exit", (747, 551, 132, 63))
        if not (again and exit_pt):
            return None
        has_remaining = bool(find(self.gray, "remaining", (788, 512, 180, 62)))
        settle_text = re.sub(r"\s+", "", self._ocr_text(SETTLEMENT_TEXT_ROI))
        if not has_remaining and EXHAUSTED_SETTLE_RE.search(settle_text):
            return (0, exit_pt) if self.mode == "clues" else (0, again, exit_pt)
        if has_remaining and NO_CLUE_SETTLE_RE.search(settle_text):
            count_text = re.sub(r"\s+", "", self._ocr_text([930, 515, 65, 55]))
            m = re.search(r"([0-3])", count_text)
            if m:
                count = int(m.group(1))
                if self.mode == "clues":
                    return count, (again if count else exit_pt)
                return count, again, exit_pt
        return None

    def log(self, text):
        self.rt.log("真真占卜：" + text)

    def _window_input_active(self):
        active = getattr(self.rt, "_active_inputs", None)
        use_window = getattr(self.rt, "_use_window_input", None)
        return bool(callable(active) and callable(use_window) and use_window(active()) is True)

    def capture(self, *, parked=False):
        if parked and self._window_input_active() and hasattr(self.rt, "capture_parked"):
            image = self.rt.capture_parked(PARK, settle_s=.12)
        else:
            image = self.rt.capture()
        if self.rt.stopped:
            raise TaskStopped("真真占卜已停止")
        if image is None:
            raise NavigationError("无法获取游戏画面")
        self.image = image
        self.gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        self.generation = self.rt.observation_generation()
        seamless = getattr(self.rt, "_seamless_background", None)
        self.focus = None if (callable(seamless) and seamless() is True) else self.rt._focus_generation

    def pause(self, seconds):
        if not self.rt.pause(seconds):
            raise TaskStopped("真真占卜已停止")

    def _dismiss_tutorial(self):
        ui = getattr(self.rt, "ui", None)
        dismiss = getattr(ui, "dismiss_tutorial", None)
        if not callable(dismiss):
            return False
        result = dismiss()
        if result is False:
            raise NavigationError("功能教程未能关闭")
        return result is True

    def _dismiss_network_notice(self):
        """Close the 「网络状况不佳」 notice through the shared GameUI helper."""
        ui = getattr(self.rt, "ui", None)
        dismiss = getattr(ui, "dismiss_network_notice", None)
        if not callable(dismiss):
            return False
        result = dismiss()
        if result is False:
            raise NavigationError("「网络状况不佳」提示未能关闭")
        if result is True:
            self.network_dismissed += 1
            return True
        return False

    def wait(self, label, detect, seconds=8, *, stable=1, allow_tutorial=False, network=False, explain=None):
        self.stage = label
        deadline = time.monotonic() + seconds
        last, hits = None, 0
        next_network_check = time.monotonic() + 2
        while time.monotonic() < deadline:
            self.capture()
            value = detect(self.gray)
            if not value and allow_tutorial and self._dismiss_tutorial():
                deadline = time.monotonic() + seconds
                last, hits = None, 0
                continue
            if network and not value and time.monotonic() >= next_network_check:
                started = time.monotonic()
                if self._dismiss_network_notice():
                    deadline += time.monotonic() - started
                    last, hits = None, 0
                    continue
                next_network_check = time.monotonic() + 2
            hits = hits + 1 if value and value == last else int(bool(value))
            if hits >= stable:
                return value
            last = value
            self.pause(.18)
        reason = "超时，未能确认" + label
        if explain is not None:
            reason += f"（{explain()}）"
        raise NavigationError(reason)

    def fresh(self):
        if (not self.rt.image_current(self.image)
                or self.rt.observation_generation() != self.generation):
            raise NavigationError("画面已切换，已取消原操作")

    def click(self, xy):
        self.fresh()
        if not self.rt.action("Click", target=list(xy), focus_generation=self.focus):
            raise NavigationError("点击失败")

    def click_until(self, label, target, done, again, seconds):
        """Click until ``done`` sees the screen the click leads to; return its value, or None.

        The game sometimes ignores a click; a background window click reports
        success either way. Before each new click ``again`` re-reads the target
        on a new frame and returns None once the old screen has gone, so a click
        the game took late is never sent twice. At most three clicks.
        """
        for attempt in range(1, 4):
            self.click(target)
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                self.capture()
                value = done(self.gray)
                if value:
                    return value
                self.pause(.18)
            if attempt == 3:
                return None
            self.capture()
            value = done(self.gray)
            if value:
                return value
            target = again(self.gray)
            if not target:
                return None
            self.rt.log(f"真真占卜：{label}点击未生效，重试（第 {attempt+1}/3 次）。", detail=True)
        return None

    def interact(self):
        self.fresh()
        if not self.rt.key("interact", .45):
            raise NavigationError("交互按键失败")

    def _map_spire_locked(self) -> bool:
        return bool(self.rt.text([675, 177, 551, 391], r"未解锁", image=self.image))

    def _calendar_still_daily(self) -> bool:
        return bool(self.rt.text([120, 100, 480, 560], r"每日灵感|朝夕心愿", image=self.image))

    def select_spire(self, spire):
        """Click the nearby spire; the map transition can swallow the click."""
        self.stage = "露珀之家"
        found = self.click_until(
            "流转之柱", spire, destination,
            lambda g: None if self._map_spire_locked() else spire_on_map(g), 3.5)
        if found:
            return found
        if self._map_spire_locked():
            raise NavigationError("流转之柱「露珀之家」尚未解锁，请先在游戏中解锁后再试")
        raise NavigationError("超时，未能确认露珀之家")

    def teleport(self, target):
        """Click 传送; the detail closes once the teleport starts. The landing wait decides."""
        self.stage = "露珀之家传送"
        # The name says the detail closed: the button matches weakly, and one
        # frame without it would otherwise end the retries.
        self.click_until("传送按钮", target, lambda g: not destination_name(g), detail, 3.5)

    def landing_problem(self, locator):
        """Describe the last frame of a landing timeout."""
        if detail(self.gray):
            return "画面仍停留在露珀之家传送详情"
        if not self.rt.hit(MAIN, image=self.image):
            return "未识别到游戏主界面"
        point = WALK.points[0]
        try:
            pose = locator.locate(self.image, hint=(point.x, point.y), commit=False)
        except TaskStopped:
            raise
        except (NavigationError, cv2.error):
            return "已在游戏主界面，但小地图未能匹配露珀之家街区"
        if not pose.position_reliable:
            return f"已在游戏主界面，但小地图匹配度 {pose.score:.2f} 不足"
        return (f"已在游戏主界面，小地图位置 ({pose.x:.0f}, {pose.y:.0f})，"
                f"距落点 {math.hypot(pose.x-point.x, pose.y-point.y):.0f}，匹配度 {pose.score:.2f}")

    def land(self, locator):
        """Wait for the street after 传送; a timeout names what the last frame showed."""
        point = WALK.points[0]
        self.wait("露珀之家落点",
                  lambda _: self.rt.hit(MAIN, image=self.image)
                  and near(locator, self.image, point, WALK.start_radius),
                  55, stable=2, network=True, explain=lambda: self.landing_problem(locator))

    def travel(self, locator, inputs):
        self.log("前往露珀之家。")
        for attempt in range(3):
            before = self.network_dismissed
            try:
                self.teleport_home(locator)
                break
            except NavigationError:
                # Only a teleport interrupted by the notice is worth repeating.
                if attempt == 2 or self.network_dismissed == before:
                    raise
                self.log(f"传送时遇到「网络状况不佳」，重新传送（第 {attempt + 2} 次）。")
        self.after_landing(locator, inputs)

    def teleport_home(self, locator):
        self.stage = "打开奇想日历"
        if not self.rt.ui.calendar():
            raise NavigationError("未能进入奇想日历")
        self.wait("奇想日历", lambda _: self.rt.hit("MaaNikki_CalendarReady", image=self.image))
        self.click((94, 273))
        try:
            card = self.wait("西西亚的真真占卜入口",
                             lambda g: find(g, "calendar", CALENDAR_CARD_ROI))
        except NavigationError:
            if self._calendar_still_daily():
                raise NavigationError("奇想日历尚未解锁西西亚页面，请先解锁西西亚后再试")
            raise
        self.click(card)
        spire = self.wait("占卜店附近的流转之柱", spire_on_map, 16, stable=3)
        selected = self.select_spire(spire)
        if selected[0] == "list":
            self.click(selected[1])
        self.teleport(self.wait("露珀之家传送按钮", detail, stable=2))
        self.land(locator)

    def after_landing(self, locator, inputs):
        from navigation.session import create_navigator
        from navigation.teleport import Teleporter
        self.stage = "步行至希比娅"
        self.log("已确认露珀之家落点，开始步行。")
        ready = inputs.ready
        try:
            inputs.ready = lambda: self.rt.hit(MAIN)
            with create_navigator(self.rt, Teleporter(self.rt, locator, inputs=inputs)) as nav:
                # A world-map recovery cannot return a coordinate in this street atlas.
                nav.relocalize = None
                nav.follow(WALK)
        finally:
            inputs.ready = ready

    def approach(self, locator):
        """Stop on a confirmed talk prompt, not just a minimap waypoint."""
        self.stage = "希比娅对话提示"
        deadline = time.monotonic() + 10
        attempts = hits = 0
        pending = None
        reason = "未能确认摊位"
        while time.monotonic() < deadline:
            self.capture()
            main = self.rt.hit(MAIN, image=self.image) or world_icons(self.gray)
            pose = nearby_pose(locator, self.image, WALK.points[-1], 7) if main else None
            if not pose:
                reason = "小地图未能确认摊位位置" if main else "未识别到游戏主界面"
                hits, pending = 0, None
            elif prompt(self.gray) or self.rt.text(list(TALK_ROI), r"^\s*[A-Za-z]?\s*对\s*话\s*$",
                                                   image=self.image):
                hits += 1
                pending = None
                if hits >= 2:
                    self.log("已确认摊位和对话提示，开始交互。")
                    self.interact()
                    return
                reason = "对话提示未稳定"
            else:
                hits = 0
                key = approach_key(pose)
                reason = f"摊位附近未见对话提示，位置 ({pose.x:.1f}, {pose.y:.1f})，已微调 {attempts} 次"
                if pose.heading is None:
                    reason += "，无法确认镜头方向"
                if key and key == pending and attempts < MAX_ADJUSTMENTS:
                    self.fresh()
                    attempts += 1
                    self.log(f"未见对话提示，向摊位微调 {attempts}/{MAX_ADJUSTMENTS}（{key}）。")
                    if not self.rt.hold(key, .18):
                        raise NavigationError("摊位微调按键失败")
                    pending = None
                    self.pause(.45)
                    continue
                pending = key
            self.pause(.08 if hits else .22)
        raise NavigationError(reason)

    def _talk_prompt_at_stall(self, locator):
        main = self.rt.hit(MAIN, image=self.image) or world_icons(self.gray)
        pose = nearby_pose(locator, self.image, WALK.points[-1], 7) if main else None
        if not pose:
            return False
        return bool(
            prompt(self.gray)
            or self.rt.text(list(TALK_ROI), r"^\s*[A-Za-z]?\s*对\s*话\s*$", image=self.image)
        )

    def enter(self, inputs):
        locator = Locator(STREET)
        self.capture()
        if not ((self.rt.hit(MAIN, image=self.image) or world_icons(self.gray))
                and near(locator, self.image, WALK.points[-1], 7)):
            self.travel(locator, inputs)
        self.approach(locator)
        for retry in range(3):
            try:
                self.wait(
                    "希比娅对话或水晶球",
                    lambda g: crystal(g) or dialogue(g),
                    seconds=3.5 if retry < 2 else 8,
                    allow_tutorial=True,
                )
                break
            except NavigationError:
                if retry == 2:
                    raise
                self.capture()
                if crystal(self.gray) or dialogue(self.gray):
                    break
                if not self._talk_prompt_at_stall(locator):
                    self.wait("希比娅对话或水晶球", lambda g: crystal(g) or dialogue(g), allow_tutorial=True)
                    break
                self.pause(.16)
                self.capture()
                if crystal(self.gray) or dialogue(self.gray):
                    break
                if not self._talk_prompt_at_stall(locator):
                    self.wait("希比娅对话或水晶球", lambda g: crystal(g) or dialogue(g), allow_tutorial=True)
                    break
                self.rt.log(f"真真占卜：对话交互未生效，重试（第 {retry + 2}/3 次）。", detail=True)
                self.interact()
        chosen = False
        continued = False
        for _ in range(20):
            self.wait("希比娅对话或水晶球", lambda g: crystal(g) or dialogue(g), allow_tutorial=True)
            if crystal(self.gray):
                return
            start = find(self.gray, "start", (825, 337, 391, 133))
            if start and not chosen:
                self.click(start)
                chosen = True
                self.pause(.8)
                continue
            if start:
                self.pause(.3)
                continue
            if chosen:
                cont = self._find_dialogue_choice(r"继续占卜")
                if cont:
                    self.clues_exhausted = True
                    if self.mode == "clues":
                        decline = self._find_dialogue_choice(r"暂时不需要")
                        if decline:
                            self.click(decline)
                            self.wait("返回主界面", lambda _: self.rt.hit(MAIN, image=self.image), 12)
                            self._already_done_at_npc = True
                            return
                        raise NavigationError("今日已无占卜次数，未开启新局")
                    if not continued:
                        self.log("今日线索已全部取得，选择继续占卜。")
                        self.click(cont)
                        continued = True
                        self.pause(.8)
                        continue
                    self.pause(.3)
                    continue
                line = re.sub(r"\s+", "", self._ocr_text([315, 578, 705, 80]))
                if self.mode == "clues" and re.search(r"占卜[0零]次|次数已用完|明天再来|无法再占卜", line):
                    raise NavigationError("今日已无占卜次数，未开启新局")
            # Never advance an unrecognized choice menu with the default key.
            choice_text = self._ocr_text([806, 376, 430, 169])
            if "占卜" in choice_text:
                self.pause(.35)
                continue
            self.interact()
        raise NavigationError("希比娅未开启占卜，请检查今日剩余次数和教学进度")

    def wait_board_or_result(self, last, move, *, board_stable=2):
        self.stage = "稳定的新牌面或结算页"
        deadline = time.monotonic() + 14
        prev, hits = None, 0
        use_parked = False
        last_repark = 0.0
        while time.monotonic() < deadline:
            self.capture(parked=use_parked)
            outcome = self._settlement_outcome()
            if outcome:
                self._check_thread_cap()
                value, needed = outcome, 2
            else:
                if not on_board(self.gray):
                    self._check_thread_cap()
                board = read_board(self.image, self.gray, text_reader=self._ocr_text)
                value = board if board and (last is None or board.follows(last, move)) else None
                needed = board_stable
                if (board is None and on_board(self.gray)
                        and read_counters(self.image[:, :, 2], self.gray) is not None):
                    # Board HUD is settled but a tile failed color matching (e.g. a
                    # yellow hover preview when the user's cursor rests over the grid).
                    if self._window_input_active():
                        use_parked = True
                    elif time.monotonic() - last_repark >= .6:
                        last_repark = time.monotonic()
                        self.fresh()
                        self.rt.action("TouchMove", target=list(PARK), focus_generation=self.focus)
            hits = hits + 1 if value and value == prev else int(bool(value))
            if hits >= needed:
                return value
            prev = value
            self.pause(.18)
        raise NavigationError("超时，未能确认稳定的新牌面或结算页")

    def select_skill(self, skill):
        """Click a skill button until its target banner shows."""
        button = SKILLS[skill]
        self.stage = "灵技目标选择"
        # A swallowed click leaves the plain board: its header, no banner.
        self.click_until(f"{SKILL_LABELS[skill]}按钮", button, skill_prompt,
                         lambda g: button if on_board(g) else None, 2.5)
        self.wait("灵技目标选择", skill_prompt, stable=2)

    def cast_skill_target(self, move):
        """Click the target card; a swallowed click leaves the target banner open."""
        cell = CENTERS[move.index]
        # The banner is checked on a new frame before each new click, so a late
        # cast can never turn into an ordinary card tap.
        if not self.click_until(f"灵技目标第 {move.index//6+1} 行第 {move.index%6+1} 列", cell,
                                lambda g: not skill_prompt(g),
                                lambda g: cell if skill_prompt(g) else None, 1.2):
            raise NavigationError("灵技目标点击未生效，仍停留在目标选择界面")

    def _enter_board(self):
        """Enter the board from the crystal ball screen, dismissing first-time tutorials."""
        self.stage = "水晶球或棋盘"
        deadline = time.monotonic() + 18
        crystal_clicks = 0
        last_crystal_click = -float("inf")
        while time.monotonic() < deadline:
            self.capture()
            if on_board(self.gray):
                return
            if crystal(self.gray):
                now = time.monotonic()
                if now - last_crystal_click >= 2.5:
                    if crystal_clicks >= 3:
                        raise NavigationError("多次点击水晶球后仍未进入占卜棋盘")
                    self.stage = "真真占卜棋盘"
                    self.click((640, 348))
                    crystal_clicks += 1
                    last_crystal_click = now
                    self.pause(.4)
                    continue
            elif self._dismiss_tutorial():
                # A first-time illustrated guide leaves the crystal ball behind
                # it; allow an immediate click once the overlay closes.
                deadline = time.monotonic() + 18
                last_crystal_click = -float("inf")
                continue
            self.pause(.18)
        raise NavigationError("超时，未能确认" + self.stage)

    def play(self):
        self._enter_board()
        self.round_thread = 0
        self.round_thread_est = 0.0
        last = move = None
        last_footprints = 0
        for step in range(1, 41):
            # Moving off the grid removes the game's yellow preview and tooltips.
            self.fresh()
            if not self.rt.action("TouchMove", target=list(PARK), focus_generation=self.focus):
                raise NavigationError("未能移开指针")
            self.pause(.28)

            # Footprint draws resolve after the refill with a brief gap between
            # cascades and counter ticks; require a longer unchanged window then.
            state_now = self.wait_board_or_result(
                last, move, board_stable=5 if last_footprints else 2,
            )
            if isinstance(state_now, tuple):
                return state_now
            board = state_now
            if board.progress and board.progress[1] >= 100:
                self.clues_exhausted = True
            prefer_thread = (self.mode == "thread" or self.clues_exhausted)
            move = board.choose(prefer_thread=prefer_thread)
            if board.unlocked and not (last and last.unlocked):
                if self.clues_exhausted:
                    self.log("已触发好运刷新，优先收集纯真丝线与馈赠。")
                else:
                    self.log("已解锁线索，继续获取占卜馈赠。")
            if move.skill:
                self.select_skill(move.skill)
                self.cast_skill_target(move)
            else:
                self.click(CENTERS[move.index])
            reward = board.rewards(move)
            self.round_thread += reward.thread
            self.round_thread_est += reward.thread + board.estimate_footprint_thread(move, reward)
            phase = "收集馈赠" if board.unlocked else "解读好运牌"
            if board.progress:
                phase = f"好运预言 {board.progress[0]}/{board.progress[1]}"
            self.rt.log(f"真真占卜：第 {step} 步，{phase}，剩余 {board.moves} 次，启示 {board.insight}，"
                        f"{SKILL_LABELS.get(move.skill, '解读')}第 {move.index//6+1} 行第 {move.index%6+1} 列，"
                        f"预计直接 {len(move.cells)} 张，脚印 {reward.footprints}，"
                        f"丝线 +{reward.thread}，启示 {reward.insight_delta:+d}。",
                        detail=True)
            last = board
            last_footprints = reward.footprints
            self.pause(1.05 + 1.25 * reward.footprints)
        raise NavigationError("单局操作达到上限")

    def _record_progress(self, account, day, *, clues_done=False, thread_done=False):
        if not account or game_day().isoformat() != day:
            return
        if self.mode == "clues":
            if clues_done:
                account.update(lambda data: data["observations"].update(divination_completed=day))
            return
        earned = self.total_thread

        def _update(data):
            obs = data["observations"]
            if clues_done:
                obs["divination_completed"] = day
            if thread_done:
                obs["divination_thread_completed"] = day
            obs["divination_thread_earned"] = {"day": day, "earned": earned}

        account.update(_update)

    def leave_settlement(self, name, target):
        """Click 再来一局 or 退出; a swallowed click leaves the settlement page up."""
        label, roi = RESULT_BUTTONS[name]
        self.stage = "离开结算页"
        if not self.click_until(f"{label}按钮", target, lambda g: not find(g, name, roi),
                                lambda g: find(g, name, roi), 3.5):
            raise NavigationError(f"{label}按钮点击未生效，仍停留在结算页")

    def play_rounds(self, account=None, day=None):
        if self.mode == "clues":
            previous = MAX_ROUNDS
            for game in range(1, MAX_ROUNDS + 1):
                self.log(f"开始本次任务的第 {game} 局。")
                count, target = self.play()
                self.stage = "核对剩余线索"
                self.log(f"结算完成，今日还可获得 {count} 条线索。")
                if count >= previous:
                    raise NavigationError("剩余线索没有减少，不再开局")
                if count and game == MAX_ROUNDS:
                    raise NavigationError("达到三局上限，不再开局")
                self.leave_settlement("again" if count else "exit", target)
                if count == 0:
                    self.wait("返回主界面", lambda _: self.rt.hit(MAIN, image=self.image), 16)
                    return
                previous = count
            return

        for game in range(1, self.max_rounds + 1):
            if self.mode == "thread":
                self.log(
                    f"开始第 {game}/{self.max_rounds} 局"
                    f"（今日已累计纯真丝线约 {self.total_thread}/{self.target_thread}）。"
                )
            else:
                self.log(f"开始本次任务的第 {game}/{self.max_rounds} 局。")
            outcome = self.play()
            if len(outcome) == 3:
                count, again_pt, exit_pt = outcome
            else:
                count, target = outcome
                again_pt = exit_pt = target
            self.stage = "核对结算结果"
            round_est = max(self.round_thread, int(self.round_thread_est))
            bag_now = self._read_settlement_bag_thread()
            bag_delta = None
            if bag_now is not None:
                if self.bag_thread_prev is not None:
                    delta = bag_now - self.bag_thread_prev
                    if delta >= 0:
                        bag_delta = delta
                        if self.round_thread > 0 and delta < self.round_thread:
                            self.thread_capped = True
                self.bag_thread_prev = bag_now
            round_gain = bag_delta if bag_delta is not None else round_est
            self.total_thread += round_gain
            if count == 0:
                self.clues_exhausted = True
            clue_note = "今日线索已全部取得" if count == 0 else f"今日还可获得 {count} 条线索"
            if self.mode == "thread":
                if bag_delta is not None:
                    gain_note = f"背包纯真丝线实增 {bag_delta}（当前持有 {bag_now}）"
                elif bag_now is not None:
                    gain_note = f"本局估算约 {round_est}（当前持有 {bag_now}）"
                else:
                    gain_note = f"本局估算约 {round_est}（直接 {self.round_thread}）"
                self.log(
                    f"第 {game} 局结算完成，{clue_note}；{gain_note}，"
                    f"今日累计约 {self.total_thread}/{self.target_thread}。"
                )
            else:
                self.log(
                    f"第 {game}/{self.max_rounds} 局结算完成，{clue_note}；"
                    f"本局估算纯真丝线约 {round_est}（直接 {self.round_thread}）。"
                )

            stop_reason = None
            thread_done = False
            if self.mode == "thread" and self.thread_capped:
                stop_reason = "检测到今日纯真丝线已达上限"
                thread_done = True
            elif self.mode == "thread" and self.total_thread >= self.target_thread:
                stop_reason = f"今日纯真丝线已达目标（约 {self.total_thread}/{self.target_thread}）"
                thread_done = True
            elif game >= self.max_rounds:
                stop_reason = f"已完成设定的 {self.max_rounds} 局"

            self._record_progress(account, day, clues_done=(count == 0))
            if stop_reason:
                self.log(f"{stop_reason}，退出占卜。")
                self.leave_settlement("exit", exit_pt)
                self.wait("返回主界面", lambda _: self.rt.hit(MAIN, image=self.image), 16)
                if thread_done:
                    self._record_progress(account, day, clues_done=(count == 0), thread_done=True)
                return
            self.leave_settlement("again", again_pt)

    def run(self):
        try:
            with self.rt.input_guard() as inputs:
                self.capture()
                day = game_day().isoformat()
                account = None
                # Resolving a missing UID can leave the minigame. Only bind
                # the account when entering from the world.
                if not (on_board(self.gray) or crystal(self.gray)):
                    account = AccountState.for_runtime(ROOT, self.rt)
                    obs = account.load()["observations"]
                    earned = obs.get("divination_thread_earned")
                    if isinstance(earned, dict) and earned.get("day") == day:
                        self.total_thread = max(0, int(earned.get("earned", 0)))
                    if self.mode == "clues":
                        if obs.get("divination_completed") == day:
                            self.log("今日线索已全部取得，跳过。")
                            return True
                    elif self.mode == "thread":
                        if obs.get("divination_thread_completed") == day:
                            self.log("今日真真占卜纯真丝线已达目标或上限，跳过。")
                            return True
                        if obs.get("divination_completed") == day:
                            self.clues_exhausted = True
                    else:
                        if obs.get("divination_completed") == day:
                            self.clues_exhausted = True
                    self.enter(inputs)
                    if self._already_done_at_npc:
                        self._record_progress(account, day, clues_done=True)
                        return self.rt.finish(ENTRY)[1]
                self.play_rounds(account=account, day=day)
                if self.mode == "clues":
                    self._record_progress(account, day, clues_done=True)
                return self.rt.finish(ENTRY)[1]
        except TaskStopped:
            raise
        except (ValueError, RuntimeError, OSError, KeyError, TypeError, cv2.error) as exc:
            if not self.rt.stopped:
                self.log(f"{self.stage}失败，{exc}。已停止。")
                self.rt.diagnostic("divination", str(exc), image=self.image, details={"stage": self.stage})
            return False
