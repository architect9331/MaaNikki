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
MAX_ADJUSTMENTS = 3
SKILL_LABELS = {"column": "垂星", "row": "月弦", "square": "秘阵"}


def nearby_pose(locator, image, point, radius):
    try:
        pose = locator.locate(image, hint=(point.x, point.y), commit=False)
    except TaskStopped:
        raise
    except NavigationError:
        return None
    # Only movement needs a heading. A visible prompt can be used without it.
    if (pose.position_reliable and pose.score >= .72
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


def detail(gray):
    if find(gray, "destination", (93, 489, 235, 96)):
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
    def __init__(self, runtime):
        self.rt = runtime
        self.image = self.gray = self.generation = None
        self.stage = "启动"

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

    def wait(self, label, detect, seconds=8, *, stable=1, allow_tutorial=False):
        self.stage = label
        deadline = time.monotonic() + seconds
        last, hits = None, 0
        while time.monotonic() < deadline:
            self.capture()
            value = detect(self.gray)
            if not value and allow_tutorial and self._dismiss_tutorial():
                deadline = time.monotonic() + seconds
                last, hits = None, 0
                continue
            hits = hits + 1 if value and value == last else int(bool(value))
            if hits >= stable:
                return value
            last = value
            self.pause(.18)
        raise NavigationError("超时，未能确认" + label)

    def fresh(self):
        if (not self.rt.image_current(self.image)
                or self.rt.observation_generation() != self.generation):
            raise NavigationError("画面已切换，已取消原操作")

    def click(self, xy):
        self.fresh()
        if not self.rt.action("Click", target=list(xy), focus_generation=self.focus):
            raise NavigationError("点击失败")

    def interact(self):
        self.fresh()
        if not self.rt.key("interact", .45):
            raise NavigationError("交互按键失败")

    def _map_spire_locked(self) -> bool:
        return bool(self.rt.text([675, 177, 551, 391], r"未解锁", image=self.image))

    def _calendar_still_daily(self) -> bool:
        return bool(self.rt.text([120, 100, 480, 560], r"每日灵感|朝夕心愿", image=self.image))

    def select_spire(self, spire):
        """Click the nearby spire and retry if the map transition swallows the click."""
        for attempt in range(1, 4):
            self.click(spire)
            try:
                return self.wait("露珀之家", destination, 3.5)
            except NavigationError:
                self.capture()
                found = destination(self.gray)
                if found:
                    return found
                if self._map_spire_locked():
                    raise NavigationError("流转之柱「露珀之家」尚未解锁，请先在游戏中解锁后再试")
                if attempt == 3:
                    raise
                next_spire = spire_on_map(self.gray)
                if not next_spire:
                    raise
                spire = next_spire
                self.rt.log(
                    f"真真占卜：流转之柱点击未生效，重试选中露珀之家（第 {attempt+1}/3 次）。",
                    detail=True,
                )

    def travel(self, locator, inputs):
        self.stage = "打开奇想日历"
        self.log("前往露珀之家。")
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
        target = self.wait("露珀之家传送按钮", detail, stable=2)
        self.click(target)
        self.wait("露珀之家落点", lambda _: self.rt.hit(MAIN, image=self.image)
                  and near(locator, self.image, WALK.points[0], WALK.start_radius), 55, stable=2)

        from navigation.session import create_navigator
        from navigation.teleport import Teleporter
        self.stage = "步行至希比娅"
        self.log("已确认露珀之家落点，开始步行。")
        ready = inputs.ready
        try:
            inputs.ready = lambda: self.rt.hit(MAIN)
            nav = create_navigator(self.rt, Teleporter(self.rt, locator, inputs=inputs))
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

    def enter(self, inputs):
        locator = Locator(STREET)
        self.capture()
        if not ((self.rt.hit(MAIN, image=self.image) or world_icons(self.gray))
                and near(locator, self.image, WALK.points[-1], 7)):
            self.travel(locator, inputs)
        self.approach(locator)
        chosen = False
        for _ in range(12):
            self.wait("希比娅对话或水晶球", lambda g: crystal(g) or dialogue(g), allow_tutorial=True)
            if crystal(self.gray):
                return
            start = find(self.gray, "start", (825, 337, 391, 133))
            if start and not chosen:
                self.click(start)
                chosen = True
                self.pause(.8)
            elif start:
                self.pause(.3)
            else:
                if chosen:
                    line = re.sub(r"\s+", "", self.rt.text([315, 578, 705, 80], image=self.image))
                    if re.search(r"占卜[0零]次|次数已用完|明天再来|无法再占卜", line):
                        raise NavigationError("今日已无占卜次数，未开启新局")
                # Never advance an unrecognized choice menu with the default key.
                if self.rt.text([806, 376, 430, 169], "占卜", image=self.image):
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
            outcome = result_action(self.gray)
            if outcome:
                value, needed = outcome, 2
            else:
                board = read_board(self.image, self.gray)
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

    def cast_skill_target(self, move):
        """Confirm skill target-selection exits after clicking, retrying if swallowed."""
        for attempt in range(1, 4):
            self.click(CENTERS[move.index])
            deadline = time.monotonic() + 1.2
            while time.monotonic() < deadline:
                self.capture()
                if not skill_prompt(self.gray):
                    return
                self.pause(.18)
            if attempt < 3:
                self.rt.log(
                    f"真真占卜：灵技目标选择未生效，重试点击第 {move.index//6+1} 行第 {move.index%6+1} 列（第 {attempt+1}/3 次）。",
                    detail=True,
                )
                # Re-verify the banner is still open immediately before retrying so a
                # delayed cast can never turn into an unintended ordinary card tap.
                self.capture()
                if not skill_prompt(self.gray):
                    return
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
            move = board.choose()
            if board.unlocked and not (last and last.unlocked):
                self.log("已解锁线索，继续获取占卜馈赠。")
            if move.skill:
                self.click(SKILLS[move.skill])
                self.wait("灵技目标选择", skill_prompt, stable=2)
                self.cast_skill_target(move)
            else:
                self.click(CENTERS[move.index])
            reward = board.rewards(move)
            phase = "收集馈赠" if board.unlocked else "解读好运牌"
            if board.progress:
                phase = f"好运预言 {board.progress[0]}/{board.progress[1]}"
            self.rt.log(f"真真占卜：第 {step} 步，{phase}，剩余 {board.moves} 次，启示 {board.insight}，"
                        f"{SKILL_LABELS.get(move.skill, '解读')}第 {move.index//6+1} 行第 {move.index%6+1} 列，"
                        f"预计直接 {len(move.cells)} 张，脚印 {reward.footprints}，"
                        f"启示 {reward.insight_delta:+d}。",
                        detail=True)
            last = board
            last_footprints = reward.footprints
            self.pause(1.05 + 1.25 * reward.footprints)
        raise NavigationError("单局操作达到上限")

    def play_rounds(self):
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
            self.click(target)
            if count == 0:
                self.wait("返回主界面", lambda _: self.rt.hit(MAIN, image=self.image), 16)
                return
            previous = count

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
                    if account.load()["observations"].get("divination_completed") == day:
                        self.log("今日线索已全部取得，跳过。")
                        return True
                    self.enter(inputs)
                self.play_rounds()
                if account and game_day().isoformat() == day:
                    account.update(lambda data: data["observations"].update(divination_completed=day))
                return self.rt.finish(ENTRY)[1]
        except TaskStopped:
            raise
        except (ValueError, RuntimeError, OSError, KeyError, TypeError, cv2.error) as exc:
            if not self.rt.stopped:
                self.log(f"{self.stage}失败，{exc}。已停止。")
                self.rt.diagnostic("divination", str(exc), image=self.image, details={"stage": self.stage})
            return False
