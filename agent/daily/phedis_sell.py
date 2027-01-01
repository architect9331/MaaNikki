"""Find wooden tumblers in 园宝收购. Icon matches alone never authorize a sale."""
from functools import lru_cache
import re
import sys

import cv2
import numpy as np

from navigation.models import NavigationError
from task_control import ForegroundChanged
from .home_shop import WeeklyHomeShop
from .settings import ROOT

# One 120-unit wheel notch moves just under a third of a furniture row.
VISIBLE_SLOTS = 7
ROW = 99
FIRST_ROW = 171
SCROLL_ROI = [114, 128, 189, 244]  # unpaged scroll targets the lower right of this ROI
COLUMNS = (156, 249, 342, 435)


@lru_cache(maxsize=1)
def templates():
    # Twenty catalogue thumbnails sampled at the furniture grid scale.
    # The centre patch excludes quantity badges, ticks and card borders.
    with np.load(ROOT / "resource/image/nikki/phedis/tumblers.npz", allow_pickle=False) as data:
        return data["templates"]


def candidates(frame):
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    hits = []
    for x in COLUMNS:
        strip = gray[128:601, x-31:x+31]
        for template in templates():
            scores = cv2.matchTemplate(strip, template, cv2.TM_CCOEFF_NORMED).max(axis=1)
            for y in np.flatnonzero(scores >= .65):
                hits.append((scores[y], x, int(y) + 146))
    points = []
    for _, x, y in sorted(hits, reverse=True):
        if not any(x == px and abs(y-py) < 46 for px, py in points):
            points.append((x, y))
    return sorted(points, key=lambda p: (p[1], p[0]))


def travel(before, after):
    """Measure upward card motion using the strip shared by adjacent views."""
    a, b = (cv2.cvtColor(f[133:598, 116:475], cv2.COLOR_BGR2GRAY) for f in (before, after))
    # Moving four rows still leaves about 70 pixels of overlap.
    scores = cv2.matchTemplate(a, b[:54], cv2.TM_CCOEFF_NORMED)
    _, score, _, (_, pixels) = cv2.minMaxLoc(scores)
    return pixels if score >= .80 else None


class TumblerSale:
    def __init__(self, rt):
        self.rt = rt
        self.ui = rt.ui
        # macOS uses pixel deltas (~2.1 game pixels per unit), Windows wheel notches.
        self.mac = sys.platform == "darwin"
        self.units_per_pixel = 1 / 2.1 if self.mac else 1200 / (3 * ROW)
        self.held = None

    def _text(self, frame, roi, pattern=".+"):
        if frame is None:
            return ""
        return re.sub(r"\s+", "", self.rt.text(roi, pattern, image=frame))

    def _page(self, frame):
        return (self._text(frame, [60, 15, 120, 35], "园宝收购")
                and self._text(frame, [590, 460, 153, 48], "出售清单"))

    def _open(self):
        if not self._page(self.rt.capture()):
            home = WeeklyHomeShop(self.rt)
            if not home.open_management() or not self.ui.page_matches("MaaNikki_HomeShop_ManageReady"):
                raise NavigationError("未能打开家园经营。")
            if not self.ui.enter_page(
                lambda: self.rt.click_text("园宝收购", [765, 551, 190, 69]),
                lambda: bool(self._page(self.rt.frame())), source="MaaNikki_HomeShop_ManageReady",
                attempts=2, seconds=6,
            ):
                raise NavigationError("未能打开园宝收购。")
        frame = self.rt.capture()
        if self._gain(frame) != 0:
            raise NavigationError("未确认出售清单为空，请先清空清单。")
        # 只在家园收购页检查周额度，不影响在大世界收集和购买。
        progress = self._text(frame, [940, 462, 286, 46]).replace(",", "")
        quota = re.search(r"(\d+)[/／](\d+)", progress.replace("，", ""))
        full = re.search(r"已达(?:到)?.{0,6}上限|额度已满|已售满|额度已用尽", progress)
        if not full and (not quota or int(quota[2]) <= 0):
            raise NavigationError("无法确认本周收购额度，未选择或出售家具。")
        if full or int(quota[1]) >= int(quota[2]):
            self.rt.log("园宝本周收购已达上限，保留不倒翁，跳过出售。")
            return False
        if not self.ui.click_box([215, 104]) or not self.rt.pause(.5):
            raise NavigationError("未能选中家具类目。")
        return True

    def _gain(self, frame):
        if not self._page(frame):
            return None
        text = self._text(frame, [608, 603, 180, 37])
        match = re.fullmatch(r"预期获得[:：]?([0-9,]+)", text)
        if match and match[1].replace(",", "").isdigit():
            return int(match[1].replace(",", ""))
        return None

    def _hover(self, point, generation):
        for attempt in range(3):
            if self.rt.stopped:
                raise NavigationError("扫描已停止。")
            if attempt:
                self.ui.unhover()
                self.rt.pause(.2)
            name = self._read_hover(point, generation, .5 + .2 * attempt)
            if name is not None:
                return name
        self.rt.log(f"位置 {point} 悬停三次仍未确认不倒翁，跳过。", detail=True)
        return ""

    def _read_hover(self, point, generation, delay):
        # The fourth column opens its tooltip on the left. Anchor both
        # OCR and title validation to the same edge of the tooltip.
        self.held = None
        x, y = point
        target = [x + 18, y]
        if self.rt._use_window_input(self.rt._active_inputs()):
            frame = self.rt.capture_parked(target, settle_s=delay)
        else:
            if not self.rt.action("TouchMove", target=target, focus_generation=generation):
                return ""
            if not self.rt.pause(delay):
                return ""
            frame = self.rt.capture()
        if frame is None:
            return None
        origin = x - 370 if x == COLUMNS[-1] else x + 46
        roi = [origin, 110, 350, 588]
        result = self.rt.recognize("MaaNikki_Daily_OCR", {"roi": roi, "expected": ".+"}, image=frame)
        raw_rows = getattr(result, "filtered_results", None)
        rows = list(raw_rows) if isinstance(raw_rows, (list, tuple)) else []
        for row in rows:
            name = re.sub(r"\s+", "", row.text)
            left, top, _, height = row.box
            if (re.fullmatch(r"不倒翁[·•・.．].+", name) and height >= 16
                    and origin + 2 <= left <= origin + 48 and top <= y + 35
                    and any("家园家具" in item.text and 22 <= item.box[1] - top <= 70 for item in rows)):
                for item in rows:
                    count = re.fullmatch(r"持有[:：]([0-9]+)", re.sub(r"\s+", "", item.text))
                    if count and 22 <= item.box[1] - top <= 70:
                        self.held = int(count[1])
                return name
        # A different readable title needs no retry. An absent or incomplete
        # tooltip may still be animating, so let _hover park the pointer again.
        if any("家园家具" in item.text for item in rows) and any(
            row.box[3] >= 18 and origin + 2 <= row.box[0] <= origin + 48
            and "不倒翁" not in row.text and row.box[1] <= y + 35
            and any("家园家具" in item.text and 22 <= item.box[1] - row.box[1] <= 70 for item in rows)
            for row in rows
        ):
            return ""
        return None

    def _grid_frame(self):
        for _ in range(3):
            if not self.ui.unhover() or not self.rt.pause(.3):
                break
            frame = self.rt.capture()
            if self._page(frame):
                line = frame[123:128, 191:239].mean(axis=1)
                if any(r > 170 and r > b + 20 for b, g, r in line):
                    return frame
        raise NavigationError("未确认园宝收购家具页，请检查页面或遮挡。")

    def _scroll(self, frame, amount):
        for _ in range(2):
            if not self.ui.scroll(SCROLL_ROI, amount, paged=False) or not self.rt.pause(.35):
                raise NavigationError("滚动家具列表失败。")
            after = self._grid_frame()
            if not self.ui.scroll_unchanged(frame[132:598, 116:475], after[132:598, 116:475]):
                return after
        return None

    def _advance(self, frame, pixels):
        start = frame
        for _ in range(3):
            if abs(pixels) <= 16:
                break
            step = 1 if self.mac else 120
            units = max(1, round(abs(pixels) * self.units_per_pixel / step)) * step
            after = self._scroll(frame, -units if pixels > 0 else units)
            if after is None:
                break
            moved = travel(frame, after) if pixels > 0 else travel(after, frame)
            frame = after
            if not moved:
                break
            if .75 * abs(pixels) <= moved <= 1.25 * abs(pixels) and moved >= 150:
                low, high = (.35, .5) if self.mac else (2, 6)
                self.units_per_pixel = min(high, max(low, units / moved))
            pixels -= moved if pixels > 0 else -moved
        return frame if frame is not start else None

    def _click(self, box, generation):
        if not self.ui.click_box(list(box), focus_generation=generation) or not self.rt.pause(.5):
            raise NavigationError("出售操作已中断。")

    def _button(self, frame, roi, pattern):
        result = self.rt.recognize("MaaNikki_Daily_OCR", {"roi": roi, "expected": pattern}, image=frame)
        return list(result.box) if result and result.hit else None

    def _material(self, frame, name):
        if self._text(frame, [580, 214, 120, 37], "^选择材料$") != "选择材料":
            return False
        prompt = self._text(frame, [405, 255, 470, 48])
        def normalize(text):
            return re.sub(r"[·•・.．]", "", text)

        if normalize(prompt) != normalize(f"请选择放入{name}的数量"):
            raise NavigationError(f"选择材料弹窗与悬停名称「{name}」不符，取消本批出售。")
        return True

    def _quantity(self, frame, generation, name):
        if not self._material(frame, name):
            return False
        # Rightmost arrow in the 720p material picker, beyond the + button.
        self._click([742, 324], generation)
        frame = self.rt.capture()
        if not self._material(frame, name):
            raise NavigationError("选择最大数量后未能确认材料。")
        if self.held is not None:
            amount = self._text(frame, [602, 307, 76, 36], "^[0-9]+$")
            if not amount.isdecimal() or int(amount) != self.held:
                raise NavigationError(f"未确认选中全部 {self.held} 件「{name}」，取消本批出售。")
        confirm = self._button(frame, [663, 438, 130, 39], "^确认$")
        if not confirm:
            raise NavigationError("未找到材料数量确认按钮。")
        self._click(confirm, generation)
        return True

    @staticmethod
    def _cart_matches(frame, count):
        # Filled cards have a bright rarity background. Empty slots are dark.
        for index in range(VISIBLE_SLOTS):
            x = 622 + 84 * index
            brightness = np.median(frame[518:580, x:x+54].max(axis=2))
            if (brightness >= 120) != (index < count):
                return False
        return True

    def _add(self, point, generation, gain, name, count):
        self._click(point, generation)
        adjusted = False
        retried_click = False
        previous = None
        for poll in range(11):
            frame = self.rt.capture()
            if frame is None or self.rt.stopped:
                break
            if not adjusted:
                adjusted = self._quantity(frame, generation, name)
                if (
                    not adjusted
                    and not retried_click
                    and poll == 3
                    and isinstance(getattr(frame, "shape", None), tuple)
                    and len(frame.shape) >= 3
                    and self._page(frame)
                ):
                    retried_click = True
                    if self._hover(point, generation) == name:
                        self.rt.log(f"点击「{name}」后未弹出选择材料框，重新核对悬停并补点一次。", detail=True)
                        self._click(point, generation)
            else:
                current = self._gain(frame)
                if current is not None and current > gain:
                    # A horizontally scrolling cart can hide earlier entries.
                    # Beyond the visible slots, require two stable gain readings.
                    if count > VISIBLE_SLOTS:
                        if current == previous:
                            return current
                    elif self._cart_matches(frame, count):
                        return current
                previous = current
            if not self.rt.pause(.25):
                break
        stage = "确认后未检测到预期收益稳定增加" if adjusted else "未确认选择材料弹窗"
        raise NavigationError(f"第 {count} 种「{name}」{stage}，请检查清单容量。已保留清单，未出售。")

    def _select(self):
        frame = self._grid_frame()
        if self._gain(frame) != 0 or not self._cart_matches(frame, 0):
            raise NavigationError("已有物品在出售清单中。")
        generation = self.rt._focus_generation
        for _ in range(120):
            above = self._scroll(frame, 140 if self.mac else 1200)
            if above is None:
                break
            frame = above
        else:
            raise NavigationError("未找到家具列表顶部。")

        seen = set()
        aligned = False
        gain = 0
        for page in range(1, 121):
            points = candidates(frame)
            self.rt.log(f"家具第 {page} 屏，候选 {len(points)} 个，已识别 {len(seen)} 种。", detail=True)
            first_card = None
            if not aligned:
                for point in points:
                    first = self._hover(point, generation)
                    if first:
                        aligned = True
                        self.rt.log(f"已找到{first}，对齐第一排，之后每次滚动四行。")
                        adjusted = self._advance(frame, point[1] - FIRST_ROW)
                        if adjusted is not None:
                            frame = adjusted
                            points = candidates(frame)
                        else:
                            first_card = (point, first)
                        break
            if aligned:
                for point in points:
                    if first_card and point != first_card[0]:
                        continue
                    name = first_card[1] if first_card else self._hover(point, generation)
                    first_card = None
                    if not name or name in seen:
                        continue
                    gain = self._add(point, generation, gain, name, len(seen) + 1)
                    self.rt.log(f"第 {len(seen) + 1} 种已加入清单：{name}，预期获得 {gain}。")
                    frame = self._grid_frame()
                    seen.add(name)
            below = self._advance(frame, (4 if aligned else 3) * ROW)
            if below is None:
                break
            frame = below
        else:
            raise NavigationError("未找到家具列表底部。")
        return len(seen), gain, generation

    def _submit(self, count, gain, generation):
        frame = self._grid_frame()
        if (self.rt.stopped or self.rt._focus_generation != generation or count <= 0 or gain <= 0
                or self._gain(frame) != gain
                or (count <= VISIBLE_SLOTS and not self._cart_matches(frame, count))):
            raise NavigationError("出售清单或预期收益发生变化，未点击出售。")
        button = self._button(frame, [1040, 593, 180, 53], r"^出\s*售$")
        if not button:
            raise NavigationError("未识别到右下角出售按钮，已保留清单。")
        self.rt.log(f"已核对 {count} 种不倒翁，预期获得 {gain} 星实，提交出售。")
        # 成交不可逆。只提交一次，后续仅关闭明确识别的奖励并检查清单。
        self._click(button, generation)
        empty_frames = 0
        dismiss_count = 0
        last_dismiss = -4
        for poll in range(20):
            if self.rt.stopped or self.rt._focus_generation != generation:
                break
            frame = self.rt.capture()
            reward = self.rt.recognize("MaaNikki_RewardOverlayReady", image=frame) if frame is not None else None
            if reward and reward.hit:
                empty_frames = 0
                # Reward pop-in swallows clicks during its entrance animation; retry
                # blank space only while the reward overlay stays visible.
                if dismiss_count < 4 and poll - last_dismiss >= 4:
                    self._click([640, 620], generation)
                    dismiss_count += 1
                    last_dismiss = poll
            elif frame is not None and self._gain(frame) == 0 and self._cart_matches(frame, 0):
                empty_frames += 1
                if empty_frames >= 2:
                    self.rt.log(f"出售清单已清空，已出售 {count} 种不倒翁。")
                    return self.rt.main()
            else:
                empty_frames = 0
            if not self.rt.pause(.3):
                break
        raise NavigationError("已点击出售，未能确认清单清空，请核对游戏内结果，不会重复提交。")

    def run(self, *, submit=False):
        try:
            if not self._open():
                return self.rt.main()
            count, gain, generation = self._select()
            if not count:
                self.rt.log("未找到可出售的不倒翁，跳过出售。")
                return self.rt.main() if submit else True
            if not submit:
                self.rt.log(f"扫描完成，共加入 {count} 种，测试模式不出售。")
                return True
            return self._submit(count, gain, generation)
        except (NavigationError, ForegroundChanged) as error:
            if not self.rt.stopped:
                self.rt.log(f"不倒翁收购流程停止：{error}")
                self.rt.diagnostic("phedis_sell", str(error))
            return False
