"""Check the Beast Parade markers on the enlarged Forest map before travelling."""
from math import hypot
from pathlib import Path

import cv2
import numpy as np

from navigation.models import NavigationError
from .route_test import TestTeleporter
from .screen_text import screen_text


REFERENCE = Path(__file__).resolve().parents[2] / "resource/data/beast_parade_map.npz"
# Horizontal offsets from the spire in a 720p map capture. The player arrow
# often covers the upper half of the pentagon, leaving its base visible.
MARKERS = {"game": ("小游戏", 40, .62), "beast": ("小巨兽", 69, .72), "tree": ("传送树", 113, .72)}


def local_spire(frame, terrain, x, y, scale):
    """Two disjoint river bends west of the spire survive changes to the village."""
    if frame is None or frame.shape[:2] != (720, 1280):
        return None
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    best = None
    # The two observed maps differ slightly in terrain scale at max zoom.
    for ratio in (scale, .46, .44):
        small = cv2.resize(gray, None, fx=ratio, fy=ratio, interpolation=cv2.INTER_AREA)
        points = []
        for dx, dy, w, h in ((-148, -95, 100, 106), (-135, 32, 95, 68)):
            u, v = round(x) + dx, round(y) + dy
            patch = terrain[v:v+h, u:u+w]
            scores = cv2.matchTemplate(small, patch, cv2.TM_CCOEFF_NORMED)
            _, score, _, (left, top) = cv2.minMaxLoc(scores)
            if score < .78:
                break
            points.append(((left-dx)/ratio, (top-dy)/ratio, score))
        if len(points) != 2:
            continue
        (a, b, first), (c, d, second) = points
        if hypot(a-c, b-d) > 7:
            continue
        cx, cy = round((a+c)/2), round((b+d)/2)
        if 370 <= cx <= 820 and 230 <= cy <= 480 and (best is None or min(first, second) > best[0]):
            best = (min(first, second), cx, cy)
    return list(best[1:]) if best else None


def map_markers(frame, target):
    # The generic pentagon is meaningful only in the village north-east of
    # 安眠之林. The tree patch excludes the overlapping travel arrow.
    x, y = target
    found = []
    with np.load(REFERENCE) as refs:
        for key, (label, dx, threshold) in MARKERS.items():
            area = frame[y-140:y-52, x+dx-42:x+dx+42]
            gray = cv2.cvtColor(area, cv2.COLOR_BGR2GRAY)
            score = cv2.minMaxLoc(cv2.matchTemplate(gray, refs[key], cv2.TM_CCOEFF_NORMED))[1]
            if score >= threshold:
                found.append(label)
    return found


class BeastTeleporter(TestTeleporter):
    def _local_target(self, x, y):
        self.check(browse=True)
        target = local_spire(self.rt.capture(), self.locator.map, x, y, self.locator.spec.bigmap_scale)
        if target:
            self.event({"type": "beast_local_spire", "target": target})
        return target

    def center(self, x, y, force=False, *, allow_visible=False):
        if force:
            return super().center(x, y, force, allow_visible=allow_visible)
        target = self._local_target(x, y)
        if target:
            return target
        try:
            return super().center(x, y, allow_visible=allow_visible)
        except NavigationError:
            # A pan may have brought the village into view before global
            # localization failed. Recheck the current viewport once.
            target = self._local_target(x, y)
            if target is None:
                raise
            return target

    def _inspect(self, checkpoint):
        rt = self.rt
        rt.phase("beast_map", "正在检查安眠之林附近的小游戏、小巨兽和传送树。")
        target = self.center(checkpoint["x"], checkpoint["y"])
        x, y = target
        if not (240 <= x <= 820 and 210 <= y <= 580):
            raise NavigationError("萌兽区域未完整进入地图视野，无法判断前置任务。")
        focus = rt._focus_generation
        previous = None
        for attempt in range(3):
            if attempt and not rt.pause(.3):
                raise NavigationError("萌兽地图检查已停止。")
            self.check(browse=True)
            frame = rt.capture()
            if (frame is None or frame.shape[:2] != (720, 1280)
                    or not rt.hit("MaaNikki_Navigation_MapMaxScale", image=frame)
                    or rt.stopped or rt._focus_generation != focus):
                raise NavigationError("安眠之林地图未就绪，无法判断前置任务。")
            area = frame[y-145:y-48, x-8:x+162]
            markers = map_markers(frame, target)
            self.event({"type": "beast_map_markers", "target": target, "markers": markers})
            if markers:
                rt.log("已在安眠之林附近识别到" + "、".join(markers) + "。")
                return
            if (cv2.cvtColor(area, cv2.COLOR_BGR2GRAY).std() < 3
                    or previous is not None and cv2.absdiff(previous, area).mean() > 8):
                raise NavigationError("安眠之林地图尚未稳定，无法判断前置任务。")
            previous = area.copy()

        # The player arrow can cover an icon. Inspect the overlapping-marker
        # list once, without choosing an entry or confirming a user map pin.
        self.check(browse=True)
        if rt._focus_generation != focus or not rt.action("Click", target=[x+43, y-95], focus_generation=focus):
            raise NavigationError("未能打开萌兽地图提示，无法判断前置任务。")
        for attempt in range(5):
            if not rt.pause(.3) or rt.stopped or rt._focus_generation != focus:
                raise NavigationError("萌兽地图检查已停止。")
            frame = rt.capture()
            if frame is None or frame.shape[:2] != (720, 1280) or not frame.any():
                raise NavigationError("未取得地图提示画面，无法判断前置任务。")
            if attempt == 4:
                # The overlap list may open on either side of the village.
                prompt = any(line.text in ("萌兽排排走", "小巨兽") for line in screen_text(rt, frame))
            else:
                prompt = rt.text([x+70, y-190, min(420, 1210-x), 210], "萌兽排排走|小巨兽", image=frame)
            if rt.stopped or rt._focus_generation != focus:
                raise NavigationError("萌兽地图检查已停止。")
            if prompt or map_markers(frame, target):
                rt.log("已从地图提示确认萌兽区域。")
                break
        else:
            if rt.stopped or rt._focus_generation != focus:
                raise NavigationError("萌兽地图检查已停止。")
            rt.main()
            raise NavigationError("安眠之林附近未发现萌兽排排走，请先完成前置任务「巨兽养成」。")
        if not rt.main() or not rt.ui.open_map(self.event):
            raise NavigationError("确认萌兽区域后未能重新打开地图。")
        self.region(checkpoint)
        self.zoom()

    def prepare(self, route):
        # Even a character already standing by the spire needs the quest check.
        checkpoint = route.document["teleport"]
        entry_pose = self.nearby(route)

        def verify():
            self._inspect(checkpoint)
            if entry_pose is not None:
                if not self.rt.main():
                    raise NavigationError("检查萌兽区域后未能返回大世界。")
                return False
            return True

        self.transport(checkpoint, on_map_ready=verify)
        return entry_pose
