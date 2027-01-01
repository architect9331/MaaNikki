"""Paint-can minigame at 巴赛勒. Only repeat after a verified settlement."""
from __future__ import annotations

from functools import lru_cache
import math

import cv2

from account_state import AccountState, period_key
from navigation.models import MapSpec, NavigationError, Point, Route
from navigation.vision import Locator
from task_control import TaskStopped, task_time as time
from vision import read_image
from . import beast_parade
from .divination import nearby_pose, world_icons
from .divination_board import find as find_dialogue
from .paint_board import (
    CANS, BudgetPrompt, Result, amount, budget_button, budget_roi, confirm_button,
    find, highlighted, npc_visible, progress, ready, result, round_end,
)
from .paint_map import locate_spire, selection, visible_pin
from .settings import ROOT

ENTRY = "MaaNikki_PaintCoins"
MAIN = "MaaNikki_MainDetected"
ALLEY = MapSpec("paint", "地下·锈舌巷", ROOT / "resource/navigation/paint.png",
                1., 288, 288, position_score_floor=.68)
STALL = Point(104.5, 147.35, 6.5)
# At the counter the interaction prompt can follow 巴赛勒 to the bottom
# edge (observed at y=654). Only look for it after confirming the stall pose.
TALK_ROI = (0, 0, 1280, 720)
# Hand off to prompt-guided steps on either side of the counter. The whole
# arrival circle is within four minimap units of the stall.
ARRIVAL = Point(104, 147.25, 3.4)
STAIR_SIDE = Point(102.5, 146.3)
# At (104.5, 148.7) the prompt is still missing. Aim inside the observed
# interaction zone so a short first step does not turn back to the stairs.
TABLE_SIDE = Point(106.2, 148.3)
# The turn radii matter here: the navigator can turn at the near edge of
# each circle. Clear the stacked crates and the stair wall before turning.
WALK = Route("paint", ALLEY.id, (
    Point(165, 112, 6), Point(159.4, 118.7, 1.65),
    Point(127.6, 118.85, 1.05), Point(124.35, 130.7, 1.25),
    Point(113.15, 132.5, 1), Point(111.45, 138.7, 1.25),
    Point(104.35, 139.35, 1.35), ARRIVAL,
), 8, 75, None, {})
MAX_STEPS = 12
MAX_STALLED = 4
MAX_LOSSES = 40


class ScreenTimeout(NavigationError):
    """Only a recognition timeout may be retried after rechecking the screen."""


@lru_cache(maxsize=1)
def _dialog_skip_template():
    ref = read_image(ROOT / "resource/image/game/ui/iconskipdialog.png", cv2.IMREAD_GRAYSCALE)
    if ref is None:
        raise ValueError("缺少对话跳过识别资源 iconskipdialog")
    return ref


def dialogue(gray):
    return find(gray, "npc", (307, 513, 195, 86))


def dialogue_hud(gray):
    """Match the bottom-right dialogue skip indicator when Momo or Nikki speaks."""
    if world_icons(gray):
        return None
    sub = gray[650:712, 1110:1265]
    ref = _dialog_skip_template()
    if sub.shape[0] < ref.shape[0] or sub.shape[1] < ref.shape[1]:
        return None
    _, score, _, (dx, dy) = cv2.minMaxLoc(cv2.matchTemplate(sub, ref, cv2.TM_CCOEFF_NORMED))
    if score >= .78:
        return 1110 + dx + ref.shape[1] // 2, 650 + dy + ref.shape[0] // 2
    return None


def dialogue_active(gray):
    return dialogue(gray) or dialogue_hud(gray)


def start_choice(gray):
    return find(gray, "start", (807, 330, 396, 213))


def stall_step(pose, target):
    dx, dy = target.x - pose.x, pose.y - target.y
    bearing = math.degrees(math.atan2(dx, dy))
    sector = int((bearing - pose.heading + 45) % 360 // 90)
    key = ("forward", "right", "backward", "left")[sector]
    return key, min(.22, max(.12, math.hypot(dx, dy) / 9))


def game_state(gray):
    return round_end(gray) or progress(gray)


class PaintCoins:
    def __init__(self, runtime, options):
        self.rt = runtime
        self.target = options.get("target", 4)
        limit = options.get("limit", 0)
        if type(self.target) is not int or self.target not in (3, 4):
            raise ValueError("收手时机配置无效")
        if type(limit) is not int or limit not in (0, 1):
            raise ValueError("运行目标配置无效")
        self.once = limit == 1
        self.stage = "启动"
        self.image = None

    def log(self, message):
        self.rt.log("小游戏刷金币：" + message)

    def pause(self, seconds):
        if not self.rt.pause(seconds):
            raise TaskStopped("小游戏刷金币已停止")

    def capture(self, *, hover=None):
        if hover is None:
            self.image = self.rt.capture()
        else:
            # A background TouchMove returns the borrowed cursor before a
            # later screenshot. Keep it over the can only during this capture.
            self.image = self.rt.capture_parked(hover, settle_s=.16)
        if self.rt.stopped:
            raise TaskStopped("小游戏刷金币已停止")
        if self.image is None:
            raise NavigationError("无法截图")
        self.gray = cv2.cvtColor(self.image, cv2.COLOR_BGR2GRAY)
        self.generation = self.rt.observation_generation()
        # Background focus switches are allowed. A real pause still changes
        # observation_generation and invalidates the click in fresh().
        self.focus = None if self.rt._seamless_background() else self.rt._focus_generation

    def fresh(self):
        if (not self.rt.image_current(self.image)
                or self.rt.observation_generation() != self.generation):
            raise NavigationError("画面已切换，取消原操作")

    def wait(self, label, detect, seconds=12, stable=2):
        """None means unknown. Zero is valid for both new rounds and balances."""
        self.stage = label
        deadline = time.monotonic() + seconds
        previous, consecutive = None, 0
        while time.monotonic() < deadline:
            self.capture()
            value = detect(self.gray)
            consecutive = consecutive + 1 if value == previous else 1
            if value is not None and consecutive >= stable:
                return value
            previous = value
            self.pause(.16)
        raise ScreenTimeout("超时，未能确认" + label)

    def click(self, point, *, ui=True):
        self.fresh()
        if not self.rt.action("Click", target=list(point), ui_click=ui, focus_generation=self.focus):
            raise NavigationError("点击未成功")

    def click_and_wait(self, label, button, detect, seconds, *, retry_button, settle=0):
        """Retry only while the original prompt and button are still visible."""
        self.click(button)
        attempts = 1
        retry_at = time.monotonic() + 3
        if settle:
            self.pause(settle)
        pending = False

        def check(gray):
            nonlocal attempts, retry_at, pending
            state = detect(gray)
            if state is not None or attempts >= 3 or time.monotonic() < retry_at:
                pending = False
                return state
            # Recheck on the next capture. A delayed transition cancels the retry.
            if retry_button(gray) != button:
                pending = False
            elif pending:
                self.click(button)
                attempts += 1
                self.log(f"等待{label}时仍在原页面，已重试点击（第 {attempts}/3 次）。")
                retry_at = time.monotonic() + 3
                pending = False
            else:
                pending = True
            return None

        return self.wait(label, check, seconds)

    def world(self):
        return self.rt.hit(MAIN, image=self.image) or world_icons(self.gray)

    def entry(self, gray):
        state = game_state(gray)
        if state is not None:
            return "game", state
        if dialogue_active(gray):
            return "dialogue", None
        selected = selection(gray)
        if selected:
            return selected
        if self.world():
            return "world", None
        if beast_parade.menu_visible(self.image):
            return "beast_menu", None
        return None

    def walk(self, locator, inputs):
        from navigation.session import create_navigator
        from navigation.teleport import Teleporter
        self.stage = "步行至巴赛勒"
        self.log("已确认地下·锈舌巷落点，开始步行。")

        def report(event):
            if event.get("type") == "unstuck":
                self.log(f"第 {event['index']} 段通行受阻，正在尝试脱困。")
            elif event.get("type") == "waypoint" and event["index"] == len(WALK.points) - 1:
                pose = event["pose"]
                self.log(f"步行结束（{pose['x']:.1f}, {pose['y']:.1f}），开始确认对话提示。")

        original = inputs.ready
        try:
            inputs.ready = lambda: self.rt.hit(MAIN)
            with create_navigator(self.rt, Teleporter(self.rt, locator, inputs=inputs), event=report) as nav:
                nav.relocalize = None
                nav.follow(WALK)
        finally:
            inputs.ready = original

    def stall_pose(self, locator):
        return nearby_pose(locator, self.image, STALL, STALL.radius)

    def _talk_prompt_at_stall(self, locator):
        pose = self.stall_pose(locator) if self.world() else None
        if not pose:
            return False
        has_talk = (
            find_dialogue(self.gray, "talk", TALK_ROI)
            or self.rt.text(list(TALK_ROI), r"^\s*[A-Za-z]?\s*对\s*话\s*$", image=self.image)
        )
        if not has_talk:
            return False
        if math.hypot(pose.x - STALL.x, pose.y - STALL.y) > 4 and not npc_visible(self.gray):
            return False
        return True

    def approach(self, locator):
        self.stage = "巴赛勒对话提示"
        pending = target = previous_distance = None
        attempts = stalled = 0
        deadline = time.monotonic() + 18
        while time.monotonic() < deadline:
            self.capture()
            pose = self.stall_pose(locator) if self.world() else None
            if not pose:
                pending = None
            elif find_dialogue(self.gray, "talk", TALK_ROI) or self.rt.text(
                    list(TALK_ROI), r"^\s*[A-Za-z]?\s*对\s*话\s*$", image=self.image):
                # The counter can occlude the name. Never walk past a prompt.
                if math.hypot(pose.x - STALL.x, pose.y - STALL.y) > 4 and not npc_visible(self.gray):
                    pending = None
                elif pending == "talk":
                    self.log(f"已确认巴赛勒对话提示（{pose.x:.1f}, {pose.y:.1f}），开始交互。")
                    self.interact()
                    return
                else:
                    pending = "talk"
            elif pose.heading is not None and attempts < MAX_STEPS and stalled < MAX_STALLED:
                if target is None:
                    # Don't backtrack to the stairs once we have passed the corner.
                    past_stairs = pose.x >= STAIR_SIDE.x and pose.y >= STAIR_SIDE.y
                    target = TABLE_SIDE if past_stairs or pose.y >= 148 else STAIR_SIDE
                distance = math.hypot(pose.x - target.x, pose.y - target.y)
                # Short background pulses can move only 0.3 minimap units.
                # Measure progress toward the intended side once per input.
                switch = distance < .75
                if previous_distance is not None:
                    stalled = 0 if previous_distance - distance >= .1 else stalled + 1
                    previous_distance = None
                    if stalled == MAX_STALLED:
                        self.log("连续微调未靠近摊位，停止移动，等待对话提示。")
                        deadline = min(deadline, time.monotonic() + 1.5)
                        continue
                    switch = switch or stalled == 2
                if switch:
                    target = STAIR_SIDE if target == TABLE_SIDE else TABLE_SIDE
                    distance = math.hypot(pose.x - target.x, pose.y - target.y)
                    pending = None
                key, duration = stall_step(pose, target)
                if pending == key:
                    self.fresh()
                    self.log(f"摊位位置（{pose.x:.1f}, {pose.y:.1f}），微调 {attempts+1}/{MAX_STEPS}，"
                             f"朝向 {pose.heading:.0f}°，{key} {duration:.2f} 秒。")
                    if not self.rt.hold(key, duration):
                        raise NavigationError("靠近摊位失败")
                    attempts += 1
                    previous_distance = distance
                    pending = None
                    self.pause(.35)
                    if attempts == MAX_STEPS:
                        deadline = min(deadline, time.monotonic() + 1.5)
                else:
                    pending = key
            else:
                pending = None
            self.pause(.16)
        raise NavigationError("请走到巴赛勒身旁，确保名字和「对话」提示可见")

    def interact(self):
        self.fresh()
        if not self.rt.key("interact", .4):
            raise NavigationError("交互按键失败")

    def select_destination(self, kind, button):
        """Only repeat a swallowed map click if its source is still visible."""
        def destination(gray):
            current = selection(gray)
            if current and current[0] != kind:
                return current
            return None

        for attempt in range(3):
            self.click(button)
            try:
                return self.wait("地下·锈舌巷点位或传送按钮", destination, 4)
            except ScreenTimeout:
                if attempt == 2:
                    raise
                self.capture()
                current = selection(self.gray)
                if current:
                    if current[0] != kind:
                        return current
                    button = current[1]
                elif kind == "pin":
                    button = visible_pin(self.image, self.gray)
                else:
                    raise
                if not button:
                    raise
                self.log("点位点击未生效，已重新确认，正在重试。")

    def travel(self, kind, button, inputs, locator):
        def location(_):
            if not self.world():
                return None
            if self.stall_pose(locator):
                return "npc"
            if nearby_pose(locator, self.image, WALK.points[0], WALK.start_radius):
                return "spire"
            return "away"

        if kind == "world":
            where = self.wait("当前大世界位置", location, 5)
            if where != "away":
                return where
            marker = locate_spire(self, locator, inputs)
            kind, button = self.select_destination("pin", marker)
        if kind == "map":
            kind, button = self.select_destination(kind, button)
        if kind != "teleport":
            raise NavigationError("未能确认地下·锈舌巷传送按钮")
        self.click(button)
        self.log("已确认地下·锈舌巷，等待传送落地。")
        return self.wait("地下·锈舌巷落点", lambda g: "spire" if location(g) == "spire" else None, 55)

    def enter(self, kind, button, inputs):
        def page(gray):
            if progress(gray) == 0:
                return "game"
            if dialogue_active(gray):
                return "choice" if start_choice(gray) else "line"
            return None

        if kind in ("map", "teleport", "world"):
            locator = Locator(ALLEY)
            if self.travel(kind, button, inputs, locator) == "spire":
                self.walk(locator, inputs)
            self.approach(locator)
            for retry in range(3):
                try:
                    self.wait("巴赛勒对话或彩桶", page, 4 if retry < 2 else 24)
                    break
                except ScreenTimeout:
                    if retry == 2:
                        raise
                    self.capture()
                    if page(self.gray) is not None:
                        break
                    if not self._talk_prompt_at_stall(locator):
                        self.wait("巴赛勒对话或彩桶", page, 24)
                        break
                    self.pause(.16)
                    self.capture()
                    if page(self.gray) is not None:
                        break
                    if not self._talk_prompt_at_stall(locator):
                        self.wait("巴赛勒对话或彩桶", page, 24)
                        break
                    self.log(f"等待巴赛勒对话时仍在摊位前，已重试交互（第 {retry + 2}/3 次）。")
                    self.interact()

        def after_start(gray):
            state = page(gray)
            return None if state == "choice" else state

        started = False
        for _ in range(24):
            state = self.wait("巴赛勒对话或彩桶", page, 24)
            if state == "choice" and not started:
                started = True
                state = self.click_and_wait(
                    "开始游戏后的对话或彩桶", start_choice(self.gray), after_start, 24,
                    retry_button=lambda g: dialogue_active(g) and start_choice(g), settle=.45,
                )
            if state == "game":
                return 0
            if state == "choice":
                self.pause(.45)
            elif self.rt.text([820, 315, 385, 251], "预算|规则|游戏|别的事", image=self.image):
                self.pause(.3)
            else:
                self.interact()
        raise NavigationError("未能开始游戏，请核对剩余创作预算及教学状态")

    def choose_can(self, hits):
        can = CANS[hits]
        left, top, right, bottom = can
        point = ((left+right)//2, (top+bottom)//2)

        def selectable(gray):
            if not ready(gray):
                return round_end(gray)
            state = game_state(gray)
            # The 越界开场 banner briefly replaces the counters after hit two.
            # Use it only when we have already verified that exact count.
            if state is None and hits == 2 and find(gray, "transition", (525, 310, 226, 98)):
                return hits
            return state

        def changed(gray):
            state = game_state(gray)
            return state if state != hits else None

        def aimed():
            # Require both outlines and the same count on the hover frame.
            return selectable(self.gray) == hits and highlighted(self.image, can)

        for attempt in range(3):
            # Do not repeat a late input on a different state.
            state = self.wait("彩桶动画结束", selectable)
            if isinstance(state, (Result, BudgetPrompt)) or state == hits+1:
                return state
            if state != hits:
                raise NavigationError("彩桶数量变化，已取消点击")
            self.stage = f"选择第 {hits+1} 个彩桶"
            self.fresh()
            if self.rt._use_window_input(self.rt._active_inputs()):
                # Borrow once per attempt, then recheck the board before retrying.
                self.capture(hover=point)
                if not aimed():
                    continue
            else:
                if not self.rt.action("TouchMove", target=list(point), focus_generation=self.focus):
                    raise NavigationError("无法移动指针")
                self.pause(.22)
                deadline = time.monotonic() + 1.6
                while time.monotonic() < deadline:
                    self.capture()
                    if aimed():
                        break
                    self.pause(.12)
                else:
                    continue
            self.click(point, ui=False)
            # The two-hit counter is briefly visible before 越界开场 covers it.
            self.pause(.3)
            try:
                return self.wait("彩桶结果", changed, 6)
            except ScreenTimeout:
                if attempt == 2 or progress(self.gray) != hits:
                    raise
                self.log("计数未变化，重新确认同一彩桶。")
        raise NavigationError("未确认彩桶高亮，请检查游戏画面和鼠标输入")

    def cash_out(self, hits):
        # The counter may advance just before the automatic budget dialog.
        state = self.wait("可领取奖金", lambda g: round_end(g) or (
            hits if progress(g) == hits and ready(g) else None))
        if isinstance(state, (Result, BudgetPrompt)):
            return state
        for _ in range(2):
            if progress(self.gray) != hits:
                break
            self.fresh()
            if not self.rt.hold(27, 1.35):
                raise NavigationError("无法长按 Esc")
            try:
                button = self.wait("恰到好处确认框", lambda g: round_end(g) or confirm_button(g), 4)
            except ScreenTimeout:
                continue
            if isinstance(button, (Result, BudgetPrompt)):
                return button
            return self.click_and_wait("领取结果", button, round_end, 15, retry_button=confirm_button)
        raise NavigationError("未确认领奖弹窗")

    def play_round(self, state, budget):
        while isinstance(state, int):
            hits = state
            if hits >= 3:
                if hits >= self.target or (budget is not None and budget <= 1500):
                    return self.cash_out(hits)
                # Check the projected balance before risking a fourth draw.
                roi = budget_roi(self.gray)
                projected = amount(self.rt, self.image, roi) if roi else None
                if not projected or (budget is not None and projected != budget - 1500):
                    return self.cash_out(hits)
            state = self.choose_can(hits)
            if isinstance(state, int) and state != hits + 1:
                raise NavigationError("彩桶计数与操作不符")
        return state

    def settlement(self, outcome, previous):
        def read(gray):
            page = result(gray)
            if page and page.won == outcome.won:
                balance = amount(self.rt, self.image, page.budget_roi)
                if balance is not None:
                    return balance
            return None

        balance = self.wait("结算页剩余创作预算", read, 8)
        if previous is not None:
            if outcome.won and balance not in (max(0, previous-1500), max(0, previous-2500)):
                raise NavigationError(f"领奖后预算变化异常（{previous} → {balance}）")
            if not outcome.won and balance != previous:
                raise NavigationError(f"失败后预算变化异常（{previous} → {balance}）")
        return balance

    def retry(self, page, budget):
        if not page.retry:
            raise NavigationError("未识别到重试按钮")
        self.click(page.retry)
        # A slow transition must not cause a second click on a different page.
        since = time.monotonic()
        retried = False

        def new_round(gray):
            nonlocal retried
            if progress(gray) == 0:
                return 0
            if not retried and time.monotonic() - since > 3:
                current = result(gray)
                if current == page and amount(self.rt, self.image, current.budget_roi) == budget:
                    retried = True
                    self.click(current.retry)
            return None

        return self.wait("下一局六黄两紫", new_round, 28)

    def play(self, state):
        budget = None
        losses = rounds = 0
        while True:
            outcome = self.play_round(state, budget)
            at_limit = isinstance(outcome, BudgetPrompt)
            if at_limit:
                self.log("已识别「奖励不足」，确认结算当前奖金。")
                outcome = self.click_and_wait("预算用尽结算页", outcome.button, result, 15,
                                              retry_button=budget_button)
                if not outcome.won:
                    raise NavigationError("未能确认预算用尽后的领奖结果")
            budget = self.settlement(outcome, budget)
            if at_limit and budget != 0:
                raise NavigationError(f"确认「奖励不足」后剩余创作预算为 {budget}，已取消重试")
            rounds += 1
            losses = 0 if outcome.won else losses+1
            self.log(f"第 {rounds} 局{'已领取' if outcome.won else '遇到紫桶'}，剩余创作预算 {budget}。")
            page = result(self.gray)
            if not budget or self.once:
                self.click(page.leave)
                self.wait("返回主界面", lambda _: True if self.world() else None, 20)
                if not budget:
                    self.log("本周剩余创作预算为零，已退出。")
                return budget
            if losses >= MAX_LOSSES:
                raise NavigationError("连续多局未获得奖金，已停止")
            state = self.retry(page, budget)

    def run(self):
        try:
            self.log(f"{self.target} 黄收手，{'仅玩一局' if self.once else '刷完剩余创作预算'}。")
            if self.rt.background_mode():
                self.log("跟随后台运行设置，选桶时会短暂借用鼠标，请勿最小化游戏。")
            with self.rt.input_guard() as inputs:
                kind, value = self.wait("大世界、巴赛勒或彩桶新局", self.entry)
                if kind == "beast_menu":
                    self.stage = "从萌兽选关页返回大世界"
                    self.log("已识别萌兽排排走选关页，正在返回大世界。")
                    self.fresh()
                    if not self.rt.main() or self.rt.stopped:
                        raise NavigationError("未能确认返回大世界")
                    kind = "world"
                account = None
                key = period_key("paint_coins")
                if kind == "world":
                    account = AccountState.for_runtime(ROOT, self.rt)
                    if account.load()["observations"].get("paint_completed") == key:
                        self.log("本周创作预算已用尽，跳过。")
                        return True
                if kind == "game":
                    if value != 0 and not isinstance(value, (Result, BudgetPrompt)):
                        raise NavigationError("请在新局六黄两紫时启动")
                    state = value
                else:
                    state = self.enter(kind, value, inputs)
                budget = self.play(state)
                if budget == 0 and account and period_key("paint_coins") == key:
                    account.update(lambda data: data["observations"].update(paint_completed=key))
                return self.rt.finish(ENTRY)[1]
        except TaskStopped:
            raise
        except (ValueError, RuntimeError, OSError, KeyError, TypeError, cv2.error) as error:
            if not self.rt.stopped:
                self.log(f"{self.stage}失败，{error}。已停止。")
                self.rt.diagnostic("paint_coins", str(error), image=self.image, details={"stage": self.stage})
            return False
