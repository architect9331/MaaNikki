"""Temporary 彼岸无归 cutscene setting for the 万灵指引 bow (720p UI)."""
import json

import numpy as np

from account_state import AccountState
from client_config import config_dir
from file_io import write_json
from navigation.ability import VALID_ABILITY_PLANS
from navigation.models import NavigationError
from task_control import ForegroundChanged

from .dragonbone import _locate_label, _visible
from .settings import ROOT

FLOAT = ("漂浮/滞空槽位", [118, 456, 68, 24])
_AERIAL_NAME = ("[一-龥]{1,6}", [118, 456, 68, 24])
_ATTACK_NAME = ("[一-龥]{1,6}", [118, 339, 68, 23])
_PLAN_ROW1_ROI = [21, 113, 195, 37]
WORLD = ("世界", [960, 81, 50, 26])
BOW = ("弓箭", [130, 340, 45, 21])
RIGHT_BOW = ("弓箭", [1013, 298, 52, 25])
SUIT = ("套装配置", [1110, 648, 85, 33])
BATTLE = ("战斗配置", [73, 15, 103, 38])
GUIDANCE = ("万灵指引", [1034, 49, 98, 34])
# Scroll inside the list, away from the scrollbar and the first weapon name.
BOW_LIST = [960, 65, 188, 333]
WEAPON = ("武器配置", [119, 362, 79, 28])
DIALOG = ("武器设置", [589, 194, 102, 32])
ANIMATION = ("彼岸无归演出动画", [439, 306, 142, 27])
SAVE = ("保存搭配", [91, 644, 105, 36])


def _layout_button(frame):
    """Three white horizontal strokes on the ability page, 1280 × 720."""
    if frame is None or frame.shape[:2] != (720, 1280):
        return False
    area = frame[86:106, 1229:1241, :3]
    bright = np.min(area, axis=2) >= 175
    return any(all(bright[i+j:i+j+2].sum() >= 14 for j in (0, 6, 12))
               and all(bright[i+j].sum() <= 3 for j in (3, 9)) for i in range(7))


def animation_state(frame):
    """Read only the lower switch. Require both the white thumb and the track."""
    if frame is None or frame.shape[:2] != (720, 1280):
        return None
    left, right = (np.median(frame[315:324, x-4:x+5, :3], axis=(0, 1)) for x in (800, 831))
    b, g, r = left
    if min(right) > 215 and r > 175 and r > g > b and r - b > 45:
        return True
    if min(left) > 215 and max(right) < 135:
        return False
    return None


class DragonAnimation:
    def __init__(self, rt, inputs, plan):
        self.rt, self.inputs, self.plan = rt, inputs, plan
        account = AccountState.for_runtime(ROOT, rt)
        self.marker = config_dir(ROOT) / "dragonbone" / account.region / (account.uid + ".json")
        self.generation = None

    def _click(self, target):
        rt = self.rt
        try:
            if rt.stopped or not rt.ui.click_box(target, focus_generation=self.generation) or not rt.pause(0.35):
                raise NavigationError("龙骨武器设置操作中断。")
        except ForegroundChanged as error:
            raise NavigationError("龙骨武器设置期间前台发生变化。") from error

    def _left_slots_ready(self, frame):
        rt = self.rt
        if frame is None or not rt.ui.ability_page_visible():
            return False
        if _visible(rt, frame, ("漂浮", [131, 457, 44, 22])):
            return True
        if not (_visible(rt, frame, SAVE)
                and _visible(rt, frame, _AERIAL_NAME)
                and _visible(rt, frame, _ATTACK_NAME)):
            return False
        dropdown = rt.ui.text(_PLAN_ROW1_ROI, image=frame)
        return not (isinstance(dropdown, str) and dropdown.strip())

    def _label_visible(self, frame, label):
        if label == FLOAT:
            return self._left_slots_ready(frame)
        return _visible(self.rt, frame, label)

    def _wait(self, label, *, guard=None, search=None):
        rt = self.rt
        for _ in range(16):
            if rt.stopped:
                break
            with rt.observe(fresh=True):
                frame = rt.frame()
                if rt._focus_generation != self.generation:
                    raise NavigationError("配置龙骨武器期间前台发生变化。")
                if frame is not None and (guard is None or self._label_visible(frame, guard)):
                    if label == SAVE and _visible(rt, frame, DIALOG):
                        pass
                    elif label == FLOAT:
                        if self._left_slots_ready(frame):
                            return frame, list(FLOAT[1])
                    else:
                        box = _locate_label(rt, frame, label, fallback_roi=search)
                        if box is not None and len(box) == 4:
                            x, y, w, h = box
                            if 0 <= x < x + w <= frame.shape[1] and 0 <= y < y + h <= frame.shape[0]:
                                return frame, box
            rt.pause(0.2)
        raise NavigationError(f"未确认龙骨配置界面「{label[0]}」。")

    def _bow_list_top(self):
        rt = self.rt
        frame, _ = self._wait(BATTLE)
        if _visible(rt, frame, GUIDANCE):
            return
        for _ in range(4):
            # The title can be entirely clipped while the equipped outfit cards
            # are still visible. Re-read the battle page after every scroll.
            before = frame[43:670, 1025:1220].copy()
            if rt.stopped or not rt.ui.scroll(BOW_LIST, 1800) or not rt.pause(0.35):
                raise NavigationError("未能向上滚动弓箭列表。")
            frame, _ = self._wait(BATTLE)
            if _visible(rt, frame, GUIDANCE) or rt.ui.scroll_unchanged(before, frame[43:670, 1025:1220]):
                break
        # A different weapon may occupy the first slot. Locate by name below.
        if not rt.ui.unhover():
            raise NavigationError("未能移开弓箭列表上的鼠标。")

    def _ensure_suit_layout(self):
        # In list mode the labels move above the weapons and 套装配置 is hidden.
        # Never reuse that frame for the grid's label-to-icon offset.
        for _ in range(2):
            frame, _ = self._wait(FLOAT)
            if _visible(self.rt, frame, SUIT):
                return
            if not _layout_button(frame):
                self._wait(SUIT, guard=FLOAT)
                return
            if not self.rt.pause(.2):
                raise NavigationError("检查能力配置排版时中断。")
        self._click([1232, 95])
        self._wait(SUIT, guard=FLOAT)

    def _open(self, plan):
        rt = self.rt
        rt.verify_account_uid()
        rt._open_farm_plan(self.inputs, plan)
        self.generation = rt._focus_generation
        self._wait(FLOAT)
        for attempt in range(2):
            self._click([152, 304])
            try:
                self._wait(WORLD, guard=FLOAT)
                break
            except NavigationError:
                if attempt == 1:
                    raise
        self._ensure_suit_layout()
        _, (x, y, w, h) = self._wait(RIGHT_BOW, search=[925, 105, 337, 480])
        self._click([x + w // 2, y + h // 2 - 48])
        self._wait(SUIT, guard=BOW)
        self._click([1140, 666])
        self._bow_list_top()
        frame, (x, y, w, h) = self._wait(GUIDANCE, guard=BATTLE, search=[1025, 42, 195, 639])
        # The selected weapon has a light gold header. Avoid collapsing an open row.
        if np.median(frame[y:y+h, x:x+w, :3]) < 155:
            self._click([x + w // 2, y + h // 2])
            frame, (x, y, w, h) = self._wait(GUIDANCE, guard=BATTLE, search=[1025, 42, 195, 639])
            if np.median(frame[y:y+h, x:x+w, :3]) < 155:
                raise NavigationError("未能选中「万灵指引」，未更改武器设置。")
        self._wait(WEAPON, guard=BATTLE)
        self._click([341, 376])

    def _read(self, expected=None):
        last = None
        for _ in range(12):
            frame, _ = self._wait(ANIMATION, guard=DIALOG)
            state = animation_state(frame)
            if state is not None and state == last and (expected is None or state == expected):
                return state
            last = state
            self.rt.pause(0.15)
        raise NavigationError("未能确认「彼岸无归演出动画」开关状态。")

    def _save(self):
        self._click([879, 209])  # Close weapon settings, not the battle configuration.
        self._wait(SAVE, guard=BATTLE)
        self._click([146, 662])
        if not self.rt.main():
            raise NavigationError("保存龙骨搭配后未能回到大世界。")

    def prepare(self):
        if self.marker.exists():
            self.rt.log("检测到上次未恢复的龙骨演出设置，先恢复原设置。")
            self.restore()
            if self.rt.stopped:
                return
        self._open(self.plan)
        enabled = self._read()
        if enabled:
            # Write ahead of the click: interruption may happen before its acknowledgement.
            write_json(self.marker, {"plan": self.plan, "enabled": True})
            self._click([815, 319])
            self._read(False)
        self._save()
        self.rt.log("本次刷怪已临时关闭「彼岸无归演出动画」。" if enabled
                    else "「彼岸无归演出动画」原本已关闭，保持不变。")

    def restore(self):
        if not self.marker.exists():
            return
        if self.rt.stopped:
            self.rt.log("任务已停止，保留演出恢复记录，下次该账号运行龙骨时重试。")
            return
        data = json.loads(self.marker.read_text(encoding="utf-8"))
        plan = data.get("plan") if isinstance(data, dict) else None
        if type(plan) is not int or plan not in (0, *VALID_ABILITY_PLANS) or data.get("enabled") is not True:
            raise NavigationError("龙骨演出恢复记录无效。")
        if not self.rt.main():
            raise NavigationError("未能回到大世界，无法恢复龙骨演出。")
        self.rt.log("正在恢复「彼岸无归演出动画」，如中断将在下次龙骨任务重试。", detail=True)
        self._open(plan)
        if not self._read():
            self._click([815, 319])
            self._read(True)
        self._save()
        self.marker.unlink()
        self.rt.log("已恢复「彼岸无归演出动画」。")
