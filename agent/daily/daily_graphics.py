"""Temporarily use the 流畅 preset. 自定义 does not remember its previous values."""
import json
import sys

import numpy as np

from account_state import AccountState
from client_config import config_dir
from diagnostics import save_image
from file_io import write_json
from navigation.models import NavigationError
from task_control import TaskStopped

from .dragonbone import _visible
from .settings import ROOT

PRESETS = ("流畅", "平衡", "精致", "极致", "推荐", "自定义")
DETAILS = ("场景细节", "光照质量", "阴影质量", "特效质量", "材质质量", "后期质量",
           "动态模糊", "泛光效果", "光线追踪")
SWITCHES = {"动态模糊", "光线追踪"}
APPLY = ("应用", [1040, 654, 64, 36])
LATER = ("稍后重启", [503, 442, 98, 29])
RESTART = ("设置需重启", [580, 220, 120, 31])
SCROLL = [300, 200, 160, 185]


def detail_value(frame, name, y):
    """Read the red position dot (four stops) or the lighter selected switch half."""
    if name in SWITCHES:
        left, right = (float(np.median(frame[y-6:y+7, x:x+40, 1])) for x in (605, 838))
        return int(left > right) if abs(left - right) > 35 else None
    # Four dots centred at x=807, with 6.7 px spacing in the 720p capture.
    dots = frame[y+10:y+18, 794:821, :3].astype(float)
    redness = dots[:, :, 2] - dots[:, :, 1]
    peaks = [redness[:, x:x+6].max() for x in (0, 7, 14, 21)]
    first, second = sorted(peaks, reverse=True)[:2]
    return peaks.index(first) if first > 45 and first - second > 16 else None


def valid_snapshot(data):
    if not isinstance(data, dict) or data.get("preset") not in PRESETS[1:]:
        return False
    if data["preset"] != "自定义":
        return True  # Older snapshots may also contain redundant detail values.
    values = data.get("details")
    return (isinstance(values, dict) and set(values) == set(DETAILS)
            and all(type(v) is int and 0 <= v < (2 if k in SWITCHES else 4) for k, v in values.items()))


def pending_restore():
    return any((config_dir(ROOT) / "daily_graphics" / sys.platform).glob("*/*/restore.json"))


class DailyGraphics:
    def __init__(self, rt):
        self.rt = rt
        account = AccountState.for_runtime(ROOT, rt)
        self.folder = config_dir(ROOT) / "daily_graphics" / sys.platform / account.region / account.uid
        self.marker = self.folder / "restore.json"
        self.generation = None
        self.editing = False

    def _frame(self):
        rt = self.rt
        frame = rt.capture()
        if (rt.stopped or frame is None or frame.shape[:2] != (720, 1280)
                or rt._focus_generation != self.generation):
            raise NavigationError("画质设置窗口已变化，停止操作。")
        return frame

    def _click(self, x, y):
        rt = self.rt
        if (rt.stopped or not rt.ui.click_box([x, y], focus_generation=self.generation)
                or not rt.pause(.4) or not rt.ui.unhover()):
            raise NavigationError("画质设置操作中断。")

    def _scroll(self, amount):
        if (self.rt.stopped or self.rt._focus_generation != self.generation
                or not self.rt.ui.scroll(SCROLL, amount) or not self.rt.pause(.45)
                or not self.rt.ui.unhover()):
            raise NavigationError("图像列表滚动失败。")

    def _preset(self):
        frame = self._frame()
        if not _visible(self.rt, frame, ("预设", [248, 132, 42, 26])):
            return None
        result = self.rt.recognize("MaaNikki_Daily_OCR", {
            "roi": [772, 133, 62, 24], "expected": "^(" + "|".join(PRESETS) + ")$", "only_rec": True,
        }, image=frame)
        return result.best_result.text if result and result.hit and result.best_result else None

    def _top(self):
        for _ in range(5):
            preset = self._preset()
            if preset in PRESETS:
                return preset
            self._scroll(2400)
        raise NavigationError("无法识别图像预设。")

    def _open(self):
        rt = self.rt
        rt.verify_account_uid()
        if not rt.ui.menu() or not rt.click_template("MaaNikki_GameKeys_SettingsEntrance"):
            raise NavigationError("无法打开游戏设置。")
        self.generation = rt._focus_generation
        if not _visible(rt, self._frame(), ("图像", [349, 16, 49, 29])):
            raise NavigationError("未找到图像设置。")
        self._click(374, 31)
        preset = self._top()
        if _visible(rt, self._frame(), APPLY):
            raise NavigationError("存在未保存的图像设置，停止切换。")
        return preset

    def _select(self, preset):
        if self._top() == preset:
            return
        self._click(714, 145)
        y = round(188 + PRESETS.index(preset) * 45)
        if not _visible(self.rt, self._frame(), (preset, [768, y-12, 64, 25])):
            raise NavigationError(f"未找到图像预设「{preset}」。")
        self.editing = True
        self._click(717, y)
        if self._preset() != preset:
            raise NavigationError(f"未能切换至「{preset}」。")

    def _apply(self):
        if not _visible(self.rt, self._frame(), APPLY):
            raise NavigationError("没有识别到图像设置的应用按钮。")
        self._click(1071, 672)
        stable = 0
        for _ in range(24):
            frame = self._frame()
            if _visible(self.rt, frame, RESTART):
                if not _visible(self.rt, frame, LATER):
                    raise NavigationError("无法确认「稍后重启」，停止操作。")
                self._click(550, 456)
                stable = 0
            elif self.rt.hit("MaaNikki_GameKeys_SettingsReady", image=frame) and not _visible(self.rt, frame, APPLY):
                stable += 1
                if stable >= 3:
                    self.editing = False
                    return
            else:
                stable = 0
            self.rt.pause(.25)
        raise NavigationError("图像设置保存未确认。")

    def _rows(self, frame):
        result = self.rt.recognize("MaaNikki_Daily_OCR", {
            "roi": [235, 105, 165, 535], "expected": "场景细节",
        }, image=frame)
        if not result or not result.hit or not result.box:
            return None
        _, top, _, height = result.box
        y = round(top + height / 2)
        if not 126 <= y <= 245:
            return None
        values = {}
        for i, name in enumerate(DETAILS):
            row = y + i * 48
            if not _visible(self.rt, frame, (name, [248, row-12, 74, 25])):
                return None
            value = detail_value(frame, name, row)
            if value is None:
                return None
            values[name] = value
        return y, values

    def _details(self, *, backup=False):
        # Scroll in small steps until all nine rows are fully visible together.
        for i in range(24):
            frame = self._frame()
            if backup and i % 2 == 0:
                save_image(self.folder / f"settings-{i:02}.png", frame, roi=[220, 84, 864, 560])
            rows = self._rows(frame)
            if rows and rows == self._rows(self._frame()):
                if backup:
                    save_image(self.folder / "details.png", frame, roi=[220, 84, 864, 560])
                return rows
            self._scroll(self.rt.ui.next_page_amount(SCROLL, -480))
        raise NavigationError("未能完整识别九项画面细节。")

    def _restore_rows(self, y, values, target):
        for i, name in enumerate(DETAILS):
            row = y + i * 48
            current = values[name]
            for _ in range(5):
                if current == target[name]:
                    break
                frame = self._frame()
                if (not _visible(self.rt, frame, (name, [248, row-12, 74, 25]))
                        or detail_value(frame, name, row) != current):
                    raise NavigationError(f"恢复时「{name}」已变化。")
                if name in SWITCHES:
                    x = 690 if target[name] else 920
                else:
                    x = 988 if target[name] > current else 625
                self.editing = True
                self._click(x, row)
                current = detail_value(self._frame(), name, row)
                if current is None:
                    raise NavigationError(f"无法确认「{name}」档位。")
            if current != target[name]:
                raise NavigationError(f"未能恢复「{name}」。")

    def _leave(self):
        if not self.rt.main():
            raise NavigationError("图像设置后未能返回大世界。")

    def recover_page(self):
        """Discard only edits made by this run. Never approve a generic restart prompt."""
        rt = self.rt
        if rt.stopped or (self.generation is not None and rt._focus_generation != self.generation):
            return False
        if self.editing:
            escaped = False
            for _ in range(8):
                frame = self._frame()
                if rt.hit("MaaNikki_MainDetected", image=frame):
                    return True
                if _visible(rt, frame, RESTART):
                    if not _visible(rt, frame, LATER):
                        return False
                    self._click(550, 456)
                    break
                result = rt.recognize("MaaNikki_Daily_OCR", {
                    "roi": [320, 355, 640, 210],
                    "expected": "^(不保存|放弃(修改|更改|保存)?|舍弃(修改|更改)?)$",
                }, image=frame)
                if result and result.hit and result.box:
                    x, y, w, h = result.box
                    self._click(x + w // 2, y + h // 2)
                    break
                if not escaped and rt.hit("MaaNikki_GameKeys_SettingsReady", image=frame):
                    if not rt.key("menu"):
                        return False
                    escaped = True
                rt.pause(.2)
        return not rt.stopped and rt.main()

    def prepare(self):
        if self.marker.exists():
            self.restore()
        preset = self._open()
        if preset == "流畅":
            self._leave()
            return
        snapshot = {"preset": preset}
        if preset == "自定义":
            try:
                _, values = self._details(backup=True)
            except TaskStopped:
                raise
            except NavigationError:
                self.rt.log("画面细节无法完整备份，保留原画质。")
                self._leave()
                return
            self._scroll(-2400)
            save_image(self.folder / "bottom.png", self._frame(), roi=[220, 84, 864, 560])
            snapshot["details"] = values
        if self._top() != preset:
            raise NavigationError("图像预设发生变化，未应用流畅。")
        write_json(self.marker, snapshot)
        self._select("流畅")
        self._apply()
        if self._preset() != "流畅":
            raise NavigationError("保存后未确认流畅预设。")
        self._leave()
        self.rt.log(f"画质已从「{preset}」临时切换至「流畅」，未重启游戏。")

    def restore(self):
        if not self.marker.exists():
            return
        if self.rt.stopped:
            self.rt.log("画质恢复记录已保留，下次该账号运行日常时重试。")
            return
        data = json.loads(self.marker.read_text(encoding="utf-8"))
        if not valid_snapshot(data):
            raise NavigationError("画质恢复记录无效。")
        self._leave()
        preset = self._open()
        if preset not in ("流畅", data["preset"]):
            raise NavigationError("玩家已更改画质预设，保留备份并停止恢复。")
        target = data["preset"]
        self._select(target)
        if target == "自定义":
            y, values = self._details()
            if values != data["details"]:
                self._restore_rows(y, values, data["details"])
            if self._rows(self._frame()) != (y, data["details"]) or self._top() != target:
                raise NavigationError("未能完整还原画质，已保留备份。")
        if preset != target or _visible(self.rt, self._frame(), APPLY):
            self._apply()
        if self._preset() != target or (target == "自定义" and self._details()[1] != data["details"]):
            raise NavigationError("保存后画质校验失败，已保留备份。")
        self._leave()
        self.marker.unlink()
        self.rt.log(f"已恢复原图像预设「{target}」。")
