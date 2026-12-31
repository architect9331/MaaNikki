"""Shared fishing flow for route actions and manual exploration assistance."""
from __future__ import annotations

from enum import Enum
from task_control import task_time as time
import re
import time as wall_time

import cv2
import numpy as np

from game_keys import Binding
from .ability import Ability, WHITE
from .engine import SceneUnavailable
from .models import NavigationError


class FishingState(Enum):
    FINISH = 1
    STRIKE = 2
    PULL_LINE = 3
    REEL_IN = 4
    SKIP = 5
    UNKNOWN = 6


class FishingResult(Enum):
    SUCCESS = 0
    NO_FISH = 1
    WRONG_POSITION = 2


STATES = (("IconFishingFinish", FishingState.FINISH),
          ("IconFishingStrike", FishingState.STRIKE),
          ("IconFishingPullLine", FishingState.PULL_LINE),
          ("IconFishingPullLineHome", FishingState.PULL_LINE),
          ("IconFishingReelIn", FishingState.REEL_IN),
          ("IconSkip", FishingState.SKIP))
TENSION_COLOR = ([20, 50, 245], [30, 90, 255])
# 夜间水池钓鱼点的绿色光圈：只保留偏青绿的亮像素，避免水草/金币误报。
FISHING_SPOT_COLOR = ([80, 60, 110], [94, 255, 255])
FISHING_SPOT_THRESHOLD = 0.55
# 金币钓位没有鱼名/重量提示；抛竿进入“等待上钩”后 16 秒仍无咬钩，就判定该点无金币。
COIN_BITE_TIMEOUT = 16


def cast_count(value, default):
    if value is None or value == "":
        return default
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if type(value) is not int or value <= 0:
        raise NavigationError("钓鱼抛竿次数必须为正整数。")
    return value


def fish_name(text):
    for line in text.splitlines():
        match = re.fullmatch(r"(.+?)[×xX]([0-9]+(?:\.[0-9]+)?)kg", re.sub(r"\s+", "", line))
        if match:
            return match.group(1)
    return None


class Fishing:
    def __init__(self, actions, kind="fish"):
        if kind not in (None, "fish", "home", "coin"):
            raise NavigationError("钓鱼类型无效。")
        self.kind = kind
        self.actions, self.rt = actions, actions.rt
        self.ui, self.inputs = self.rt.ui, actions.inputs
        if kind == "home":
            self.ability = Ability(actions, "采星", "IconAbilityStarCollect",
                                   "MaaNikki_Navigation_StarCollectAbility", "star_collect", "home")
        else:
            # 钓金币使用普通钓鱼能力，但不依赖鱼名/重量提示。
            self.ability = Ability(actions, "钓鱼", "IconAbilityFishing",
                                   "MaaNikki_Navigation_FishingAbility", "fishing", "fishing")
        self.materials = {}
        self.passive = False
        self.last_state_frame = None
        self.last_state_details = None
        self.previous_state = None
        self.last_known_state = None

    @property
    def label(self):
        return { "home": "钓星", "coin": "钓金币" }.get(self.kind, "钓鱼")

    @property
    def event_prefix(self):
        return { "home": "star_fishing", "coin": "coin_fishing" }.get(self.kind, "fishing")

    def detect_kind(self):
        frame = self.last_state_frame
        text = (self.last_state_details or {}).get("text", "")
        self.kind = ("home" if "陨星" in text or frame is not None and self.ui.asset("IconFishingHomeFeature",
            image=frame, roi=self.ui.roi("AreaFishingIcons"), scale=2/3, gray=(210, 255), threshold=.8)
            else "fish")
        self.actions.event({"type": "fishing_type", "kind": self.kind})

    def switch_fishing(self):
        self.press("sub_ability" if self.kind == "home" else "ability_use")

    def configure(self):
        return self.ability.configure() and self.rt.main()

    def face_water(self, heading):
        if heading is None:
            timing = self.inputs.face_camera()
            self.actions.event({"type": "character_facing", "source": "current_camera", **timing})
            return
        navigator = getattr(self.actions, "navigator", None)
        if navigator is None:
            raise NavigationError("指定钓鱼朝向需要路线导航器。")
        if self.kind != "coin":
            navigator.face_heading(heading)
            return
        try:
            navigator.face_heading(heading)
        except SceneUnavailable:
            # 传送/回到前台后的第一次校准常被打断；重试一次，仍失败就
            # 按当前视角继续抛竿，不让整个钓点被跳过。
            self.wait(.8)
            try:
                navigator.face_heading(heading)
            except SceneUnavailable:
                self.rt.log(f"朝向 {heading} 度校准被游戏焦点打断，按当前视角继续抛竿。", detail=True)

    def wait(self, seconds):
        if not self.rt.pause(seconds):
            raise NavigationError(f"{self.label}已停止。")
        self.inputs.check()

    def press(self, name, delay=0):
        self.inputs.check()
        if not self.rt.key(name, delay):
            raise NavigationError(f"{self.label}输入未成功。")

    def state(self, image=None):
        self.inputs.check()
        frame = self.rt.capture() if image is None else image
        self.last_state_frame = frame
        area = self.ui.roi("AreaFishingIcons")
        found, source, text = FishingState.UNKNOWN, None, ""
        for icon, state in STATES:
            if frame is not None and self.ui.asset(icon, image=frame, roi=area, threshold=.8, gray=(210, 255),
                             scale=1 if icon == "IconSkip" else 2/3):
                found, source = state, icon
                break
        if frame is not None and found == FishingState.UNKNOWN:
            text = re.sub(r"\s+", "", self.ui.text(area, image=frame))
            for label, state in (("提竿", FishingState.STRIKE), ("S提", FishingState.STRIKE),
                                 ("调整发力", FishingState.PULL_LINE), ("调整", FishingState.PULL_LINE),
                                 ("拉扯鱼线", FishingState.PULL_LINE), ("拉扯", FishingState.PULL_LINE),
                                 ("收线", FishingState.REEL_IN),
                                 ("收竿", FishingState.FINISH), ("R收", FishingState.FINISH),
                                 ("跳过", FishingState.SKIP),
                                 ("空白区域继续", FishingState.SKIP),
                                 ("点击空白", FishingState.SKIP)):
                if self.kind == "coin" and label in ("空白区域继续", "点击空白"):
                    continue
                if label in text:
                    found, source = state, "text"
                    break
            if found == FishingState.UNKNOWN and "取消钓" in text:
                if re.search(r"R.*取消钓", text):
                    found, source = FishingState.FINISH, "text"
                else:
                    # Bright shore or meteor clutter behind the left prompt can
                    # distort a character in OCR and pull the template below .8.
                    for cutoff in (.74, .69, .64):
                        for icon, state in STATES[:-1]:
                            if self.ui.asset(icon, image=frame, roi=area, threshold=cutoff,
                                             gray=(210, 255), scale=2/3):
                                found, source = state, icon
                                break
                        if found != FishingState.UNKNOWN:
                            break
        self.last_state_details = {"state": found.name, "source": source, "text": text, "roi": area}
        if found != FishingState.UNKNOWN:
            self.last_known_state = found
        if found != self.previous_state:
            self.actions.event({"type": self.event_prefix+"_state", **self.last_state_details})
            self.previous_state = found
        return found

    def fail_state(self, reason, *, leave_home=False):
        record = {"type": self.event_prefix+"_unconfirmed", "reason": reason,
                  "recognition": self.last_state_details}
        record["evidence"] = self.rt.diagnostic("fishing_state", reason,
            image=self.last_state_frame, details={"recognition": self.last_state_details})
        self.actions.event(record)
        phase = {FishingState.FINISH: "等待上钩", FishingState.STRIKE: "提竿",
                 FishingState.PULL_LINE: "拉线", FishingState.REEL_IN: "收线",
                 FishingState.SKIP: "领取钓获"}.get(self.last_known_state, "识别操作提示")
        self.rt.log(reason+" 识别信息已记录，本轮停止。",
                    ui_text=f"{self.label}在{phase}阶段停止：{reason}")
        if leave_home:
            if (not self.rt.hit("MaaNikki_Home_StarCollectReady")
                    and not self.ui.page_matches("MaaNikki_MainDetected")):
                self.rt.key("menu", 1.0)
            if self.rt.hit("MaaNikki_Home_StarCollectReady"):
                exited = bool(self.ui.leave_star_collect())
                self.actions.event({"type": "star_collect_exit", "success": exited})
                if exited:
                    raise NavigationError(reason)
        if self.last_known_state is None and self.ui.page_matches("MaaNikki_MainDetected"):
            raise NavigationError(reason)
        # An unclassified fishing page must not reach ordinary Esc recovery.
        self.rt.navigation_halted = True
        raise NavigationError(reason)

    def tension(self):
        self.inputs.check()
        frame = self.rt.capture()
        if frame is None:
            raise NavigationError(f"无法读取{self.label}进度。")
        x, y, w, h = self.ui.roi("AreaFishingDetection")
        mask = cv2.inRange(cv2.cvtColor(frame[y:y+h, x:x+w], cv2.COLOR_BGR2HSV),
                           np.array(TENSION_COLOR[0]), np.array(TENSION_COLOR[1]))
        return cv2.countNonZero(mask)

    def pull_direction(self, key, pixels):
        # The fishing minigame uses physical A/D/S.
        binding = Binding("key", ord(key))
        try:
            self.inputs._down(binding)
            while not self.rt.stopped:
                self.wait(.2)
                current = self.tension()
                if pixels-current > 5 or current == 0:
                    pixels = current
                    if not pixels:
                        break
                else:
                    pixels = current
                    break
        finally:
            ready = self.inputs.capturable() if getattr(self.inputs, "window_only", False) else self.inputs.foreground()
            if self.rt.stopped or not ready:
                self.inputs.release()
            else:
                self.inputs._up(binding)
        return pixels

    def pull_line(self):
        self.rt.log(f"{self.label}：拉扯鱼线。", detail=True)
        pixels = self.tension()
        while not self.rt.stopped:
            pixels = self.pull_direction("A", pixels)
            if self.state() != FishingState.PULL_LINE:
                break
            pixels = self.pull_direction("D", pixels)
            if self.state() != FishingState.PULL_LINE:
                break

    def reel_in(self):
        self.rt.log(f"{self.label}：收线。", detail=True)
        while not self.rt.stopped:
            begin = time.monotonic()
            self.press("fishing_reel")
            if self.state() != FishingState.REEL_IN:
                break
            gap = time.monotonic()-begin
            if gap < .18:
                self.wait(.18-gap)

    def skip(self):
        if self.kind == "coin":
            # 金币钓获没有奖励确认流程，按一次交互后直接回到路线。
            self.press("interact")
            self.wait(.5)
            self.record_material()
            return
        deadline = time.monotonic()+30
        while not self.rt.stopped and time.monotonic() < deadline:
            self.wait(.5)
            with self.rt.observe(fresh=True):
                frame = self.rt.frame()
                skip = (self.ui.asset("IconSkip", image=frame, threshold=.8, gray=(210, 255))
                        or self.rt.hit("MaaNikki_Energy_SkipReward")
                        or self.state(image=frame) == FishingState.SKIP)
                returned = not skip and self.rt.hit("MaaNikki_MainDetected")
            if skip:
                self.press("interact")
                continue
            if returned:
                self.record_material()
                return
        if not self.rt.stopped:
            self.state()
            self.fail_state(f"{self.label}奖励结束后未确认返回。")
        raise NavigationError(f"{self.label}已停止。")

    def record_material(self):
        if self.kind == "coin":
            # 水池钓到的是菲狄斯金币，没有鱼名/重量提示可识别。
            name = "菲狄斯金币"
        else:
            name = "陨星" if self.kind == "home" else None
            if self.kind != "home":
                result = self.rt.recognize("MaaNikki_Daily_OCR", {"roi": self.ui.roi("AreaMaterialGetText")})
                if result and result.hit:
                    rows = getattr(result, "filtered_results", []) or [result.best_result]
                    name = fish_name("\n".join(getattr(row, "text", "") for row in rows))
        if not name:
            self.actions.event({"type": "fishing_material_unconfirmed"})
            self.rt.log("钓鱼流程已结束，但未识别到鱼名和重量提示。")
            return
        self.materials[name] = self.materials.get(name, 0)+1
        if self.kind == "coin":
            event_type = "coin_fished"
        else:
            event_type = "star_fished" if self.kind == "home" else "fish_caught"
        event = {"type": event_type, "material": name, "count": self.materials[name]}
        self.actions.event(event)
        self.rt.log(f"获得{name}，本次累计 {self.materials[name]}。", detail=True)

    def wait_main(self, gap, *, strict=True):
        deadline = time.monotonic()+5
        while not self.rt.stopped and not self.rt.hit("MaaNikki_MainDetected"):
            if time.monotonic() >= deadline:
                # 金币钓位无鱼时收竿，即使没识别回主界面也不中断整条路线，
                # 交给路线继续下一个钓点。
                if strict and self.kind != "coin":
                    self.state()
                    self.fail_state(f"收竿后未确认返回{self.label}入口界面。")
                self.rt.log(f"未确认返回{self.label}入口界面，继续路线。", detail=True)
                return
            self.wait(gap)

    def bite_timeout(self):
        """等待上钩的超时秒数：金币 16 秒，普通钓鱼/钓星沿用 30 秒。"""
        return COIN_BITE_TIMEOUT if self.kind == "coin" else 30

    def exit_coin_fishing(self):
        """金币钓位收竿退出：优先按右键收竿；若仍滞留钓鱼态则通过主界面恢复确认退出钓鱼。"""
        for attempt in range(1, 4):
            if self.rt.hit("MaaNikki_MainDetected"):
                return True
            if self.rt.stopped or (attempt > 1 and self.state() != FishingState.FINISH):
                break
            self.switch_fishing()  # ability_use = MouseRight 右键收竿
            self.actions.event({"type": "coin_fishing_exit", "attempt": attempt,
                                "key": "ability_use"})
            deadline = time.monotonic() + 3
            while not self.rt.stopped and time.monotonic() < deadline:
                if self.rt.hit("MaaNikki_MainDetected"):
                    return True
                self.wait(.25)
        if not self.rt.stopped and not self.rt.hit("MaaNikki_MainDetected"):
            exited = bool(self.ui.main(self.actions.event))
            self.actions.event({"type": "coin_fishing_exit_fallback", "success": exited})
            if exited:
                return True
        self.rt.log("右键收竿后未确认回到主界面，继续路线。", detail=True)
        return False

    def _coin_no_bite(self, stage):
        """金币 16 秒内没上钩：右键收竿返回 NO_FISH，路线继续下一个钓点。"""
        self.actions.event({"type": "coin_fishing_no_bite",
                            "timeout": COIN_BITE_TIMEOUT, "stage": stage})
        self.rt.log(f"抛竿后 {COIN_BITE_TIMEOUT} 秒未上钩，判定该钓位无金币，右键收竿前往下一钓点。",
                    detail=True)
        self.exit_coin_fishing()
        return FishingResult.NO_FISH

    def _coin_empty_spot(self):
        """抛竿后大喵提示“鱼儿们好像都去了别的地方”：该钓位无金币，立即右键收竿。

        1、4 号钓位是二选一随机出现金币；大喵这句提示是明确的“此点无鱼”，
        比 16 秒超时更快，检测到就直接收竿去下一钓点。
        """
        self.actions.event({"type": "coin_fishing_empty_spot"})
        self.rt.log("大喵提示此钓位无金币，右键收竿前往下一钓点。", detail=True)
        self.exit_coin_fishing()
        return FishingResult.NO_FISH

    def _coin_prompt_hit(self):
        """大喵“去了别的地方/去附近的钓鱼点再试”提示是否出现。

        优先复用 state() 刚抓的帧；没有时由识别层自己抓一帧，不依赖
        state() 一定更新 last_state_frame。
        """
        result = self.rt.recognize("MaaNikki_Phedis_NoFishPrompt",
                                  image=self.last_state_frame)
        return bool(result and getattr(result, "hit", False))

    def cast(self):
        self.last_known_state = None
        started = False
        waited_after_cast = False
        retried = False
        toast_checks = 0
        # 金币从抛竿那一刻计绝对超时：16 秒内没真正上钩（没进入提竿/拉线/收线）
        # 就右键收竿退出，不受下方“R收竿 ESC取消钓鱼”常驻提示影响。
        coin = self.kind == "coin"
        coin_deadline = None
        deadline = time.monotonic()+5
        if coin:
            # 金币钓位进点后先抛竿。屏幕下方的“R收竿 ESC取消钓鱼”是抛竿后的
            # 常驻提示，上一钓点也会残留；不先抛竿就会把残留当成已进入钓鱼。
            self.switch_fishing()
            # 金币 16 秒用墙钟计时：task_time.monotonic() 会扣除窗口失焦/hung
            # 造成的任务暂停秒数（task_control.TaskTime），抛竿后游戏画面长时间
            # 静止常被判为无响应，16 秒会被拖成几十秒，直到用户动一下相机才继续。
            # 金币是否上钩与游戏画面无关，按真实经过时间到点即收竿。
            coin_deadline = wall_time.monotonic() + COIN_BITE_TIMEOUT
            deadline = coin_deadline
            started = True
            self.wait(.5)
        while not self.rt.stopped:
            if coin_deadline is not None and wall_time.monotonic() >= coin_deadline:
                return self._coin_no_bite("waiting")
            if (wall_time.monotonic() if coin else time.monotonic()) >= deadline:
                if self.kind == "coin":
                    return self._coin_no_bite("prompt")
                if self.kind == "home" and not self.passive:
                    # Retry only from a fresh, confirmed entrance; R can also
                    # withdraw the rod if fishing has already started.
                    pending = self.state()
                    if pending != FishingState.UNKNOWN:
                        break
                    frame = self.last_state_frame
                    ready = (self.rt.recognize("MaaNikki_Home_StarCollectActive", image=frame)
                             if frame is not None else None)
                    box = (self.ui.asset("IconAbilityFish", image=frame,
                               roi=self.ui.roi("AreaSubAbilityButton"), color=WHITE, threshold=.8)
                           if ready and ready.hit else None)
                    if box:
                        if not retried:
                            retried = True
                            self.actions.event({"type": "star_fishing_retry", "attempt": 2, "box": box})
                            self.rt.log("钓星未启动，已确认副能力可用，重试一次。")
                            self.switch_fishing()
                            deadline = time.monotonic()+5
                            continue
                        self.fail_state('多次按下“家园能力衍生功能1”按键仍未进入钓星，请检查键位设置是否与游戏内一致。',
                                        leave_home=True)
                if self.passive and self.last_known_state is None:
                    self.actions.event({"type": self.event_prefix+"_prompts_ended",
                                        "main": bool(self.rt.hit("MaaNikki_MainDetected")),
                                        "last_state": None})
                    return FishingResult.NO_FISH
                self.fail_state(f"已触发{self.label}，但未识别到{self.label}操作提示。",
                                leave_home=self.kind == "home" and self.last_known_state is None)
            pending = self.state()
            if coin and self._coin_prompt_hit():
                return self._coin_empty_spot()
            if pending != FishingState.UNKNOWN:
                break
            if not started:
                if self.passive and (
                    not self.rt.hit("MaaNikki_Home_StarCollectReady")
                    if self.kind == "home"
                    else not self.ui.page_matches("MaaNikki_MainDetected")
                ):
                    self.actions.event({"type": self.event_prefix+"_prompts_ended",
                                        "main": bool(self.rt.hit("MaaNikki_MainDetected")),
                                        "last_state": None})
                    return FishingResult.NO_FISH
                started = True
                self.switch_fishing()
            else:
                if (waited_after_cast and not self.passive and self.kind != "home"
                        and toast_checks < 3 and self.last_state_frame is not None):
                    toast_checks += 1
                    toast = re.sub(r"\s+", "", self.ui.text([350, 150, 580, 200], image=self.last_state_frame))
                    if re.search(r"离水面近一点|无法钓鱼|不可钓鱼", toast):
                        self.actions.event({"type": "fishing_cast_rejected", "toast": toast})
                        self.fail_state("当前位置离水面太远或无法抛竿，请靠近水边鱼点后再试。")
                self.wait(.5)
                waited_after_cast = True
        if self.rt.stopped:
            raise NavigationError(f"{self.label}已停止。")
        if self.kind is None:
            self.detect_kind()
        if self.kind == "home":
            self.materials.setdefault("陨星", 0)
        elif self.kind == "coin":
            self.materials.setdefault("菲狄斯金币", 0)
        # The 30s idle timeout guards only the waiting-for-bite phase (FINISH).
        # Clear it as soon as any active bite/fight/skip prompt is observed,
        # including when passive exploration joins mid-fight or polling misses
        # a brief STRIKE prompt before PULL_LINE / REEL_IN begins.
        active_fight_states = (
            FishingState.STRIKE,
            FishingState.PULL_LINE,
            FishingState.REEL_IN,
            FishingState.SKIP,
        )
        idle_deadline = (None if pending in active_fight_states
                         else time.monotonic() + self.bite_timeout())
        if coin and pending not in active_fight_states:
            # 金币沿用从抛竿起算的绝对 deadline，不重新计时。
            idle_deadline = coin_deadline
        # A fish can already be biting when the entrance is first recognized.
        # Only the waiting-for-bite phase needs the original settling delay.
        if pending == FishingState.FINISH and not coin:
            self.wait(2)
            pending = None
        if self.ui.asset("IconFishingNoFish", threshold=.9, scale=2/3,
                         color=([0, 0, 175], [20, 255, 255])):
            self.switch_fishing()
            self.wait_main(.5)
            return FishingResult.NO_FISH
        unknown_since, strikes = None, 0
        # 金币的 idle_deadline 与 coin_deadline 同为墙钟基准，比较时钟要一致。
        deadline_clock = wall_time.monotonic if coin else time.monotonic
        while not self.rt.stopped:
            if idle_deadline is not None and deadline_clock() >= idle_deadline:
                if coin:
                    return self._coin_no_bite("waiting")
                self.switch_fishing()
                self.wait_main(.2)
                return FishingResult.WRONG_POSITION
            state = pending if pending is not None else self.state()
            pending = None
            if coin and self._coin_prompt_hit():
                return self._coin_empty_spot()
            if state != FishingState.UNKNOWN:
                unknown_since = None
                if state in active_fight_states:
                    idle_deadline = None
                if state == FishingState.FINISH:
                    # “R收竿 ESC取消钓鱼”是抛竿后的常驻提示，不是钓鱼结束，
                    # 更不是上一钓点的残留。等待上钩直到绝对 deadline 即可。
                    self.wait(.5)
                elif state == FishingState.STRIKE:
                    if strikes > 3:
                        if coin:
                            self.exit_coin_fishing()
                        elif not self.passive:
                            self._cancel_active_fishing()
                        return FishingResult.NO_FISH
                    self.press(83)
                    strikes += 1
                elif state == FishingState.PULL_LINE:
                    self.pull_line()
                elif state == FishingState.REEL_IN:
                    self.reel_in()
                elif state == FishingState.SKIP:
                    self.skip()
                    break
            else:
                if unknown_since is None:
                    unknown_since = time.monotonic()
                if coin and idle_deadline is not None:
                    # 金币常没有钓鱼提示；识别不到就继续等绝对 deadline，不中断路线。
                    self.wait(.1)
                    continue
                if time.monotonic()-unknown_since >= 3:
                    result = self.prompts_ended()
                    if result is not None:
                        return result
                    self.fail_state(f"{self.label}操作提示持续未识别。")
                self.wait(.1)
        return FishingResult.SUCCESS

    def prompts_ended(self):
        """Classify a round whose prompts vanished without a skip screen."""
        reeling = self.last_known_state == FishingState.REEL_IN
        returned = bool(self.rt.hit("MaaNikki_MainDetected"))
        if not returned and not self.passive:
            return None
        self.actions.event({"type": self.event_prefix+"_prompts_ended", "main": returned,
                            "last_state": getattr(self.last_known_state, "name", None)})
        if returned and reeling:
            # 缺少领取提示时，只有确认过收线才计入钓获，避免中途脱钩被计数。
            self.record_material()
            return FishingResult.SUCCESS
        # In assist mode the player owns the game: another page or a withdrawn
        # rod ends this round, without casting again or stopping the assistant.
        return FishingResult.NO_FISH

    def spot_available(self):
        """只记录光圈识别结果，六个角都实际抛竿一次。"""
        if self.kind != "coin":
            return True
        frame = self.rt.capture()
        box = self.ui.asset("PhedisFishingSpotGlow", image=frame, color=FISHING_SPOT_COLOR,
                            threshold=FISHING_SPOT_THRESHOLD, method=cv2.TM_CCORR_NORMED) if frame is not None else None
        event = {"type": "coin_fishing_spot", "found": bool(box), "attempt": 1}
        if box:
            event["box"] = box
        else:
            self.rt.log("未识别到绿色光圈，照常抛竿确认钓位。", detail=True)
        self.actions.event(event)
        return True

    def run(self, *, passive=False, max_cast_count=None, use_rhythms=False, facing_heading=None):
        self.passive = passive
        limit = cast_count(max_cast_count, None)
        if self.kind is None:
            if not passive:
                raise NavigationError("未指定主动钓鱼类型。")
            if self.state() == FishingState.UNKNOWN:
                return False
            self.detect_kind()
        if self.kind == "home" and passive:
            self.materials.setdefault("陨星", 0)
        elif self.kind == "home":
            if not self.prepare_home(facing_heading):
                return True
        elif not passive:
            if self.kind == "coin":
                self.spot_available()
            if use_rhythms:
                rhythms = Ability(self.actions, "万物交响", "IconAbilityRhythms",
                                  "MaaNikki_Navigation_RhythmsAbility", "rhythms", "fishing")
                if rhythms.select():
                    self.press("ability_use")
                    self.wait(2)
                    if not self.ui.wait_page("MaaNikki_MainDetected", seconds=20):
                        raise NavigationError("打窝能力结束后未确认返回主页。")
                # Configuring bait can replace the remembered wheel slot.
                self.ability.slot = None
            if not self.ability.select():
                return False
            self.face_water(facing_heading)
        return self.run_casts(limit)

    def run_casts(self, limit=None):
        caught_before = self.materials.get("陨星", 0)
        if self.kind == "home":
            self.rt.log("开始钓星。")
        for _ in range(limit if limit is not None else (5 if self.kind == "home" else 3)):
            self.inputs.check()
            if self.kind == "home" and self.home_exhausted():
                self.materials.setdefault("陨星", 0)
                self.actions.event({"type": "star_fishing_skipped", "reason": "meteors_exhausted"})
                self.rt.log("可感应陨星已耗尽，停止钓星。", detail=True)
                break
            result = self.cast()
            self.wait(.5)
            if result in {FishingResult.NO_FISH, FishingResult.WRONG_POSITION}:
                break
        if self.kind == "home":
            if not self.passive:
                self.wait(2)
                self.rt.log("结束采星能力。", detail=True)
                self.exit_home()
            self.rt.log(f"钓星完成：本次钓获 {self.materials.get('陨星', 0)-caught_before} 次。")
        return True

    def _cancel_active_fishing(self):
        """Withdraw an active fishing rod or dismiss a reward card before leaving fishing.

        Only sends cancel input when ``self.state()`` positively classifies an active
        fishing HUD (never sends Esc on ``UNKNOWN``).
        """
        for _ in range(3):
            if self.rt.stopped:
                return
            state = self.state()
            if state == FishingState.UNKNOWN:
                return
            if state == FishingState.SKIP:
                self.skip()
                return
            if state == FishingState.FINISH:
                self.switch_fishing()
            else:
                # Active bite/fight HUD (STRIKE / PULL_LINE / REEL_IN) shows "ESC 取消钓鱼/取消钓陨星".
                self.press("menu", 0.5)
            self.wait(0.8)

    def exit_home(self):
        # If an earlier cast exited while the rod was still active (e.g. PULL_LINE),
        # cancel fishing with ESC/R first; right-clicking while hooked is ignored even
        # though the top "可感应陨星" bar still matches MaaNikki_Home_StarCollectReady.
        self._cancel_active_fishing()
        if self.ui.star_collect_world_ready():
            self.actions.event({"type": "star_collect_exit", "success": True})
            return
        # Only toggle off a freshly observed active mode. An unconditional
        # right click can reopen it if the game already returned to the world.
        returned = self.ui.leave_star_collect()
        self.actions.event({"type": "star_collect_exit", "success": bool(returned)})
        if not returned:
            self.state()
            self.fail_state("结束采星后未确认返回普通主界面。")

    def home_exhausted(self, image=None):
        # A disabled refresh glyph still belongs to star sensing, not the world.
        # Require its title on the same frame before declaring global depletion.
        image = self.rt.capture() if image is None else image
        found = self.rt.recognize("MaaNikki_Home_StarCollectExhausted", image=image) if image is not None else None
        return bool(found and found.hit)

    def prepare_home(self, facing_heading=None):
        # Preserve the upstream key-presence check, including a zero-catch run.
        if "陨星" in self.materials:
            self.rt.log("之前已执行钓星，无需再钓。", detail=True)
            return False
        if not self.ability.select():
            raise NavigationError("采星能力选择未完成。")
        # Align before sensing hides the minimap. Camera orientation alone
        # does not undo a character turn caused by the last position correction.
        self.face_water(facing_heading)
        # Do not inspect the secondary action until the mode actually opens.
        # Retry only while a fresh frame still confirms the ordinary world.
        with self.ui.preserve_cursor():
            entered = self.ui.enter_page(lambda: self.rt.key("ability_use"),
                "MaaNikki_Home_StarCollectReady", source=self.ui.star_collect_world_ready)
        self.actions.event({"type": "star_collect_enter", "success": bool(entered)})
        if not entered:
            raise NavigationError("未确认进入采星界面，尚未检查钓星副能力。")
        self.wait(2)
        available = False
        area = self.ui.roi("AreaSubAbilityButton")
        frame = None
        for attempt in range(1, 4):
            frame = self.rt.capture()
            if frame is not None and self.home_exhausted(frame):
                self.materials["陨星"] = 0
                self.actions.event({"type": "star_fishing_skipped", "reason": "meteors_exhausted"})
                self.rt.log("可感应陨星已耗尽，跳过钓星并继续路线。", detail=True)
                self.exit_home()
                return False
            box = self.ui.asset("IconAbilityFish", image=frame, roi=area,
                                color=WHITE, threshold=.8) if frame is not None else None
            self.actions.event({"type": "star_fishing_availability", "attempt": attempt,
                                "available": bool(box), "box": box, "roi": area,
                                "threshold": .8, "scale": 1})
            if box:
                available = True
                break
            self.wait(1)
        if not available:
            record = {"type": "star_fishing_skipped", "reason": "subability_not_detected"}
            record["evidence"] = self.rt.diagnostic("star_fishing_availability",
                "未识别到钓星副能力图标", image=frame)
            self.actions.event(record)
            self.rt.log("未识别到钓星副能力图标，跳过当前点，继续路线。")
            self.exit_home()
            return False
        return True


class StarFishing(Fishing):
    def __init__(self, actions):
        super().__init__(actions, "home")
