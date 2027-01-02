"""Verify one complete 萌兽排排走 VIII round and replay its clicks from the menu."""
from dataclasses import dataclass
import math
from pathlib import Path
import re

import cv2
import numpy as np

from task_control import task_time as time
from .screen_text import screen_text

REFERENCE = Path(__file__).resolve().parents[2] / "resource/data/beast_parade.npz"
# Recorded solution order, with body positions on the 1280 x 720 game capture.
# The 44px reference patches follow exactly this order.
POINTS = (
    (1074, 591), (967, 591), (206, 591), (306, 187), (378, 195), (425, 573),
    (467, 188), (504, 244), (325, 244), (1031, 422), (856, 571), (931, 432),
    (866, 447), (1007, 307), (926, 191), (268, 305), (695, 511), (815, 187),
    (416, 246), (590, 514), (1002, 513), (382, 298), (464, 310), (795, 491),
    (259, 393), (292, 542), (595, 576), (352, 444), (418, 362), (534, 421),
    (880, 370), (743, 438), (495, 367), (649, 421), (702, 356), (766, 363),
    (867, 245), (997, 195), (760, 239), (904, 300), (734, 306), (829, 306),
    (749, 594), (642, 312), (554, 191), (421, 495), (443, 438), (577, 257),
    (680, 169), (686, 245), (592, 370),
)
RABBITS = {20, 45}
SUPPORTED_SIZES = ((1600, 900), (1920, 1080), (2560, 1440))
FULL_BLING = 1950
DEFAULT_DURATION = 28
REPLAY_START_BUFFER = .5


@dataclass
class _Replay:
    # Local to one run. Starting on the board gives us no measured loading time.
    load_seconds: float = 3.25
    points: tuple[tuple[int, int], ...] = ()


def _supported_size(rt):
    # Maa scales supported client sizes to 1280x720. Read the raw size after capture.
    size = getattr(rt.controller, "resolution", None)
    if not size or size in ((0, 0), (1280, 720)):
        from core.win32_api import client_size, get_user32, per_monitor_dpi
        from tall_window import window_hwnd

        hwnd = window_hwnd(rt=rt)
        if hwnd:
            u32 = get_user32()
            with per_monitor_dpi(u32):
                size = client_size(u32, hwnd)
    if size not in SUPPORTED_SIZES:
        supported = "、".join(f"{w}×{h}" for w, h in SUPPORTED_SIZES)
        rt.log(f"萌兽排排走当前仅支持 {supported}，检测到游戏窗口尺寸 {size}。")
        return False
    return True


def _navigate(rt):
    from .beast_map import BeastTeleporter
    from .route_studio import UserRouteRun

    route = UserRouteRun(rt.context)
    route.teleporter_type = BeastTeleporter
    route.label = "前往萌兽排排走"
    return route.run_test({"route": "beast_parade", "mode": "full"})


def _challenge_prompt(rt):
    # The prompt follows the table, which can land on either side of the player.
    prompt_roi = [360, 225, 560, 230]
    focus = rt._focus_generation
    for attempt in range(10):
        if rt.stopped:
            return False
        frame = rt.capture()
        if frame is not None and rt.hit("MaaNikki_MainDetected", image=frame):
            # A small ROI can miss the table entirely. Widen on a miss,
            # but don't run full OCR on every frame of the bell animation.
            if attempt in (1, 5, 9):
                lines = screen_text(rt, frame)
                if rt.stopped or rt._focus_generation != focus:
                    return False
                if any(re.fullmatch(r"(?:\[?F\]?)?开启挑战", row.text) for row in lines):
                    rt.log("已在全屏识别到「开启挑战」。")
                    return True
            elif rt.text(prompt_roi, "开启挑战", image=frame):
                return True
        if not rt.pause(.2):
            return False
    return False


def _open_challenge(rt):
    if not _navigate(rt) or rt.stopped:
        return False
    rt.log("已对准萌兽排排走，向前走一步靠近桌子。")
    rt.check_focus()
    focus = rt._focus_generation
    if not rt.hold("forward", .25) or not rt.pause(.2):
        return False
    if rt.stopped or rt._focus_generation != focus:
        return False
    rt.log("长按摇铃键 2 秒。")
    if not rt.hold("bell", 2.0) or not rt.pause(.25):
        return False
    if not _challenge_prompt(rt) or rt.stopped or rt._focus_generation != focus:
        rt.log("未能稳定确认「开启挑战」，已停止交互。")
        return False
    return rt.key("interact")


def match(image, template):
    scores = cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, location = cv2.minMaxLoc(scores)
    return score, location


def calibrate(frame):
    if frame is None or frame.shape[:2] != (720, 1280):
        return None
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    with np.load(REFERENCE) as ref:
        if match(gray[88:115, 95:125], ref["count"])[0] < .85:
            return None
        patches = ref["patches"]
    # Moving ears and tails must not shift individual click targets.
    offsets = []
    for (x, y), patch in zip(POINTS, patches, strict=True):
        score, (u, v) = match(gray[y-34:y+34, x-34:x+34], patch)
        if score >= .65:
            offsets.append((u-12, v-12))
    if len(offsets) < 35:
        return None
    shift = np.rint(np.median(offsets, axis=0)).astype(int)
    if np.count_nonzero(np.max(np.abs(offsets - shift), axis=1) <= 4) < 35:
        return None
    return tuple(map(int, shift))


def rabbit_outline(frame, x, y):
    # Look for white on both sides above the sheep. Exclude the cursor
    # near the centre and the fleece below the rabbit.
    roi = frame[y-35:y+1, x-34:x+34, :3]
    white = roi.min(axis=2) >= 210
    # A folded ear can put the entire right edge just 6–10 px from the centre.
    # Require opposed edges on several rows so the cursor alone cannot qualify.
    left, right = white[:, :28], white[:, 40:]
    return (all(8 <= side.sum() <= 200 and side[:23].sum() >= 5 for side in (left, right))
            and np.count_nonzero(left.any(axis=1) & right.any(axis=1)) >= 4)


def aim_rabbit(rt, x, y, focus):
    for dx, dy in ((0, -9), (2, -14), (-3, -6), (0, 0)):
        point = [x+dx, y+dy]
        if not rt.action("TouchMove", target=point, focus_generation=focus):
            return None
        if not rt.pause(.15):
            return None
        image = rt.capture_parked(point, settle_s=.15)
        if image is None or rt.stopped:
            return None
        if rabbit_outline(image, x, y):
            return point
    return None


# The VIII glyph appears twice. Only the left one is a clickable row.
MENU_REFERENCE = REFERENCE.with_name("beast_parade_menu.npz")
MENU_ORIGINS = {
    "menu": (76, 21), "normal": (544, 22), "last": (49, 574),
    "selected": (1182, 88), "start": (1089, 634),
}
RESULT_ORIGINS = {"reward": (589, 174), "bling": (607, 324), "full": (644, 386)}
EXIT_ORIGINS = {"success": (521, 299), "rewind": (559, 379), "exit": (609, 455)}
ORIGINS = {**MENU_ORIGINS, **RESULT_ORIGINS, **EXIT_ORIGINS,
           "behind_reward": (543, 408), "board_label": (56, 26)}


def _find(frame, name, threshold=.72, *, margin=6):
    if not isinstance(frame, np.ndarray) or frame.shape[:2] != (720, 1280):
        return None
    with np.load(MENU_REFERENCE) as ref:
        template = ref[name]
    h, w = template.shape
    x, y = ORIGINS[name]
    left, top = max(0, x-margin), max(0, y-margin)
    roi = cv2.cvtColor(frame[top:y+h+margin, left:x+w+margin], cv2.COLOR_BGR2GRAY)
    score, (u, v) = match(roi, template)
    return [left+u, top+v, w, h] if score >= threshold else None


_LABELS = {
    "menu": r"萌兽排排走", "normal": r"普通模式", "last": r"VIII",
    "selected": r"萌兽排排走[·•.・]?VIII", "start": r"开启挑战",
    "reward": r"恭喜获得", "success": r"挑战成功[!！]?", "exit": r"退出",
    "rewind": r"(?:本次)?回溯次数.*",
}


class _Page:
    """One observation. Share a single screen scan across all candidate states."""

    def __init__(self, rt, frame, *, scan=True):
        self.frame = frame
        self.scan = scan
        self.lines = screen_text(rt, frame) if scan else []
        self.boxes = {}

    def find(self, name):
        if name not in self.boxes:
            box = _find(self.frame, name)
            if not box and self.scan:
                box = self._text_box(name) or _find(self.frame, name, .84, margin=100)
            self.boxes[name] = box
        return self.boxes[name]

    def _text_box(self, name):
        pattern = _LABELS.get(name)
        if not pattern:
            return None
        boxes = []
        for text, box in self.lines:
            if not re.fullmatch(pattern, text):
                continue
            x, y, w, h = box
            # A title on the right is not the level row. Nor is a world
            # interaction label or dialogue a stage-selection button.
            if name == "last" and x+w/2 >= 320:
                continue
            if name == "selected" and x+w/2 <= 640:
                continue
            if name == "start" and (x+w/2 <= 640 or y+h/2 <= 360):
                continue
            boxes.append(list(box))
        return boxes[0] if len(boxes) == 1 else None

    def menu(self):
        return self.find("menu") and self.find("normal")

    def start_button(self):
        # A clean OCR reading of a different title vetoes a similar numeral.
        if any(re.fullmatch(r"萌兽排排走[·•.・]?(?:I{1,3}|IV|VI{0,2})", line.text)
               for line in self.lines):
            return None
        if self.menu() and self.find("selected"):
            return self.find("start")
        return None

    def exit_button(self):
        if self.find("success") and self.find("rewind") and not self.find("reward"):
            return self.find("exit")
        return None

    def reward_visible(self):
        # Other tasks also award Bling. Require the blurred victory panel underneath.
        return bool(self.find("reward") and self.find("bling") and self.find("behind_reward"))

    def board_visible(self):
        words = {line.text for line in self.lines}
        return self.find("board_label") or (
            {"普通模式", "关卡"} <= words and words.intersection({"返场", "呼唤", "转向"}))

    def blocked(self):
        return bool(self.find("reward") or self.find("success")
                    or any("挑战失败" in line.text for line in self.lines))


# Startup polls arbitrary game screens. Keep its probes template-only.
def result_exit_box(frame):
    return _Page(None, frame, scan=False).exit_button()


def reward_visible(frame):
    return _Page(None, frame, scan=False).reward_visible()


def menu_visible(frame):
    return bool(_Page(None, frame, scan=False).menu())


def _select_last_stage(rt, focus):
    # Aim the wheel inside the left column. The final row settles at y=589.
    for _ in range(5):
        if rt.stopped or rt._focus_generation != focus:
            return False
        if not rt.ui.scroll([35, 290, 42, 58], -1200) or not rt.pause(.5):
            return False
        frame = rt.capture()
        page = _Page(rt, frame, scan=False)
        if not page.menu() or not page.find("last"):
            page = _Page(rt, frame)
        if not page.menu() or rt.stopped or rt._focus_generation != focus:
            return False
        last = page.find("last")
        if last:
            return rt.ui.click_box(last, focus_generation=focus) and rt.pause(.45)
    return False


def _wait_for_menu(rt, focus):
    for attempt in range(24):
        if rt.stopped or rt._focus_generation != focus:
            return None
        page = _Page(rt, rt.capture(), scan=attempt in (0, 4, 12, 23))
        if page.menu():
            return page if not rt.stopped and rt._focus_generation == focus else None
        if not rt.pause(.3):
            return None
    return None


def _start_challenge(rt, focus, page=None, *, time_from_release=False):
    if not page or not page.menu():
        page = _wait_for_menu(rt, focus)
    if not page:
        rt.log("未识别到萌兽排排走选关列表。")
        return False
    # After a run the game keeps VIII selected. Do not scroll or reselect it.
    start = page.start_button() if page.find("last") else None
    if start:
        rt.log("选关页已选中普通模式 VIII，直接开启挑战。")
    else:
        if not _select_last_stage(rt, focus):
            rt.log("未能确认列表底部的第 VIII 关，停止选关。")
            return False
        for attempt in range(12):
            start = _Page(rt, rt.capture(), scan=attempt in (0, 5, 11)).start_button()
            if start:
                break
            if rt.stopped or rt._focus_generation != focus or not rt.pause(.25):
                return False
        else:
            rt.log("未确认右侧第 VIII 关标题和「开启挑战」按钮，停止挑战。")
            return False
    if rt.stopped or rt._focus_generation != focus:
        return False
    if not time_from_release:
        return rt.ui.click_box(start, focus_generation=focus)
    # The usual UI click waits and parks the cursor after release. With an
    # explicit delay we need the release time, so keep only its pre-hover.
    x, y, w, h = start
    point = [round(x + w / 2), round(y + h / 2)]
    if not rt.action("TouchMove", target=point, focus_generation=focus) or not rt.pause(.3):
        return False
    return (not rt.stopped and rt._focus_generation == focus
            and rt.action("Click", target=point, ui_click=False, focus_generation=focus))


def _enter_board(rt, replay, page=None):
    focus = rt._focus_generation
    if not _start_challenge(rt, focus, page):
        return None
    started = time.monotonic()
    for _ in range(40):
        if rt.stopped:
            return None
        frame = rt.capture()
        offset = calibrate(frame)
        if offset is not None:
            replay.load_seconds = max(replay.load_seconds, time.monotonic() - started + .25)
            # Check for a modal over a still-visible board before the 51-step loop.
            page = _Page(rt, frame)
            if rt.stopped or rt._focus_generation != focus or page.blocked() or page.menu():
                rt.log("棋盘未处于可操作状态，已停止。")
                return None
            return offset
        if not rt.pause(.3):
            return None
    rt.log("未确认第 VIII 关的 51 只动物全部就位，停止挑战。")
    return None


def _reward_amount(rt, page, icon):
    frame = page.frame
    x, y = icon[:2]
    if _find(frame, "full", threshold=.95):
        return FULL_BLING
    # Only read a number attached to this Bling icon. An unrelated balance
    # or a UID on the same screen is not the reward for this round.
    for text, (left, top, w, h) in page.lines:
        if (text.replace(",", "") == str(FULL_BLING) and x+33 <= left+w/2 <= x+77
                and y+55 <= top+h/2 <= y+80):
            return FULL_BLING
    from ui_grid import extract_ocr_items, ocr_upscaled_roi

    # Recheck partial amounts at higher resolution before inferring a cap.
    result = ocr_upscaled_roi(rt, frame, [x+36, y+61, 37, 15], scale=4, pad=3,
                              only_rec=True, threshold=.8)
    for item in extract_ocr_items(result):
        digits = re.sub(r"[,\s，]", "", item.text)
        if re.fullmatch(r"[0-9]{1,4}", digits) and int(digits) <= FULL_BLING:
            return int(digits)
    return None


def exit_to_menu(rt, focus, box):
    if rt.stopped or rt._focus_generation != focus:
        return False
    target = box
    for retry in range(3):
        if rt.stopped or rt._focus_generation != focus:
            return False
        if not rt.ui.click_box(target, focus_generation=focus):
            return False
        if retry == 2:
            if _wait_for_menu(rt, focus):
                rt.log("已返回萌兽排排走选关页。")
                return True
            break
        still_box = None
        for attempt in range(8):
            if rt.stopped or rt._focus_generation != focus:
                return False
            page = _Page(rt, rt.capture(), scan=attempt in (0, 4, 7))
            if page.menu():
                if rt.stopped or rt._focus_generation != focus:
                    return False
                rt.log("已返回萌兽排排走选关页。")
                return True
            still_box = page.exit_button()
            if not rt.pause(.3):
                return False
        if still_box:
            # Click was swallowed while the victory panel remained active; retry once.
            target = still_box
            continue
        if _wait_for_menu(rt, focus):
            rt.log("已返回萌兽排排走选关页。")
            return True
        break
    rt.log("已点击「退出」，未确认返回萌兽排排走选关页。")
    return False


def close_reward_and_exit(rt, focus):
    if rt.stopped or rt._focus_generation != focus:
        return False
    # Click blank space rather than the item icon, which can open a tooltip.
    if not rt.ui.click_box([820, 620], focus_generation=focus):
        return False
    for attempt in range(24):
        if not rt.pause(.25) or rt.stopped:
            return False
        frame = rt.capture()
        if rt._focus_generation != focus:
            return False
        page = _Page(rt, frame, scan=attempt in (0, 4, 10, 16, 23))
        box = page.exit_button()
        if box:
            return exit_to_menu(rt, focus, box)
        if attempt in (4, 10, 16) and page.reward_visible():
            # Reward popup can swallow an early click during fade-in or input drop.
            if not rt.ui.click_box([820, 620], focus_generation=focus):
                return False
    rt.log("已点击奖励页空白处，未识别到萌兽结算页的「退出」按钮。")
    return False


def _settlement(rt, focus, *, initial=None) -> int | None:
    """Return confirmed Bling after reaching the menu. Zero is a success, None a failure."""
    success_at = None
    reward_frames = 0
    previous = None
    for attempt in range(48):
        if attempt == 0 and initial is not None:
            page = initial
        else:
            if not rt.pause(.25) or rt.stopped:
                return None
            frame = rt.capture()
            if frame is None:
                # A lost capture confirms neither an amount nor the absence of a reward.
                previous = None
                success_at = None
                continue
            page = _Page(rt, frame, scan=attempt in (0, 5, 16, 32, 47))
        if rt.stopped or rt._focus_generation != focus:
            return None
        frame = page.frame
        icon = page.find("bling")
        if not icon and not page.scan:
            # The reward may appear between screen scans. A displaced icon
            # still needs two consecutive amounts before deciding the cap.
            icon = _find(frame, "bling", .84, margin=100)
        if icon or page.find("reward"):
            reward_frames += 1
            amount = _reward_amount(rt, page, icon) if icon else None
            if amount is not None and previous == amount:
                if amount < FULL_BLING:
                    rt.log(f"挑战成功，获得 {amount} 噗灵，少于 {FULL_BLING}，今日噗灵已满。")
                else:
                    rt.log(f"挑战成功，获得 {amount} 噗灵。")
                return amount if close_reward_and_exit(rt, focus) else None
            if reward_frames >= 12:
                rt.log("未能确认噗灵数量，无法判断是否已满，正在退出结算。")
                close_reward_and_exit(rt, focus)
                return None
            previous = amount
            continue
        previous = None
        if page.find("menu"):
            break
        box = page.exit_button()
        if page.find("success"):
            status = "挑战成功"
        elif page.scan:
            status = " ".join(line.text for line in page.lines)
        else:
            status = rt.text([400, 175, 480, 245], "挑战成功|挑战失败", image=frame)
        if "挑战失败" in status:
            rt.log("萌兽排排走挑战失败。")
            return None
        if "挑战成功" in status and success_at is None:
            success_at = attempt
        if box and success_at is not None and attempt - success_at >= 16 and not reward_frames:
            rt.log("挑战成功，未出现噗灵奖励，今日噗灵已满。")
            return 0 if exit_to_menu(rt, focus, box) else None
    if reward_frames:
        rt.log("已看到奖励弹窗，未能确认噗灵数量，无法判断是否已满。")
    else:
        rt.log("未能确认萌兽排排走结算，停止挑战。")
    return None


def _counter(frame):
    # Compare the glyphs, not the animated board or the animals still in flight.
    if frame is None or frame.shape[:2] != (720, 1280):
        return None
    crop = cv2.cvtColor(frame[92:111, 99:121], cv2.COLOR_BGR2GRAY)
    return crop if 10 <= np.count_nonzero(crop > 155) <= 200 else None


def _empty_cell(frame, x, y):
    # Flowers can cover the centre (notably step 28). Check the larger tile
    # as well, keeping the tighter check for cells beside another animal.
    b, g, r = cv2.split(frame[y-14:y+15, x-14:x+15].astype(np.int16))
    grass = (g > r + 10) & (g > b + 25)
    return grass.mean() >= .65 or grass[4:-4, 4:-4].mean() >= .50


def _resume_step(frame, *, verified_board=False):
    """Resume only a contiguous cleared prefix with the expected VIII animals left."""
    if (not verified_board and not _find(frame, "board_label")) or _counter(frame) is None:
        return None
    empty = [_empty_cell(frame, x, y) for x, y in POINTS]
    done = sum(empty)
    if not 1 <= done <= len(POINTS) - 4 or not all(empty[:done]):
        return None
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    with np.load(REFERENCE) as ref:
        patches = ref["patches"]
    matched = 0
    for i, (x, y) in enumerate(POINTS[done:], done):
        score, (u, v) = match(gray[y-34:y+34, x-34:x+34], patches[i])
        if score >= .65 and abs(u-12) <= 4 and abs(v-12) <= 4:
            matched += 1
        elif i == done and i+1 not in RABBITS:
            return None
    return done + 1 if matched >= .8 * (len(POINTS) - done) else None


def _wait_progress(rt, before, focus, x, y):
    previous = None
    empty_frames = 0
    for attempt in range(20):
        if not rt.pause(.35 if attempt == 0 else .12) or rt.stopped:
            return None
        frame = rt.capture()
        current = _counter(frame)
        if rt._focus_generation != focus or rt.stopped:
            return None
        empty_frames = empty_frames + 1 if current is not None and _empty_cell(frame, x, y) else 0
        if empty_frames >= 3:
            return current
        if current is None or np.count_nonzero(cv2.absdiff(before, current) > 60) < 6:
            previous = None
            continue
        if previous is not None and np.count_nonzero(cv2.absdiff(previous, current) > 60) < 6:
            return current
        previous = current
    return None


def _first_round(rt, replay, *, navigate, single) -> int | None:
    focus = rt._focus_generation
    frame = rt.capture()
    if rt.stopped or frame is None or not _supported_size(rt) or frame.shape[:2] != (720, 1280):
        return None
    page = _Page(rt, frame)
    if rt.stopped or rt._focus_generation != focus:
        return None
    box = page.exit_button()
    if box and single:
        # A manually collected reward can leave this page exposed. Only the
        # exit is needed for a single round, without inferring a daily cap.
        rt.log("已识别萌兽排排走挑战成功页，点击「退出」返回选关页。")
        return 0 if exit_to_menu(rt, focus, box) else None
    if box or page.reward_visible():
        rt.log("已识别萌兽排排走结算页，正在确认本局奖励。")
        return _settlement(rt, focus, initial=page)
    if page.blocked():
        rt.log("已看到结算提示，但未确认萌兽奖励或退出按钮，已保留现场。")
        return None
    offset = calibrate(frame)
    first_step = 1
    if offset is None and page.board_visible():
        first_step = _resume_step(frame, verified_board=True)
        if first_step is None:
            rt.log("当前棋盘与第 VIII 关的点击顺序不符，已保留现场。")
            return None
        offset = (0, 0)
    if offset is None:
        # The task option only controls travel from outside the minigame.
        if page.menu() or _find(frame, "menu"):
            offset = _enter_board(rt, replay, page)
        elif navigate:
            if rt.hit("MaaNikki_MenuReady", image=frame):
                rt.log("已识别美鸭梨，正在返回大世界。")
            if not rt.main() or rt.stopped:
                rt.log("未能确认已返回大世界，停止前往萌兽排排走。")
                return None
            if not _open_challenge(rt):
                return None
            offset = _enter_board(rt, replay)
        else:
            rt.log("未识别到萌兽选关页、VIII 初始棋盘或结算页。从大世界启动请选择自动跑图。")
            return None
        if offset is None:
            return None
    return _play_board(rt, replay, offset, first_step)


def _play_board(rt, replay, offset, first_step=1) -> int | None:
    focus = rt._focus_generation
    rt.log(f"萌兽排排走 VIII 棋盘校验通过，偏移 {offset}，从第 {first_step} 步开始。")
    counter = _counter(rt.capture())
    if counter is None or not _supported_size(rt):
        return None
    points = []
    for step, (x, y) in enumerate(POINTS[first_step-1:], first_step):
        x, y = x + offset[0], y + offset[1]
        if rt.stopped or rt._focus_generation != focus:
            return None
        point = [x, y]
        if step in RABBITS:
            point = aim_rabbit(rt, x, y, focus)
            if point is None:
                rt.log(f"第 {step} 步未确认兔子轮廓，已停止，未点击遮挡处。")
                return None
        elif not rt.action("TouchMove", target=point, focus_generation=focus) or not rt.pause(.08):
            return None
        if not rt.action("Click", target=point, ui_click=False, focus_generation=focus):
            return None
        points.append(tuple(point))
        if step < len(POINTS):
            counter = _wait_progress(rt, counter, focus, x, y)
            if counter is None:
                rt.log(f"第 {step} 步后未确认数量变化或格子腾空，已停止，避免继续错点。")
                return None
    amount = _settlement(rt, focus)
    if amount == FULL_BLING and len(points) == len(POINTS):
        # Preserve the calibrated offset and the actual successful rabbit targets.
        replay.points = tuple(points)
    return amount


def _timed_round(rt, replay, duration, first_click_delay=0) -> int | None:
    focus = rt._focus_generation
    if not _supported_size(rt) or not _start_challenge(rt, focus, time_from_release=first_click_delay > 0):
        return None
    started = time.monotonic()
    interval = duration / len(replay.points)
    # A manual value is the entire delay, including the first click slot.
    delay = first_click_delay or (replay.load_seconds + REPLAY_START_BUFFER + interval)
    deadline = started + delay
    mode = "手动" if first_click_delay else "自动"
    rt.log(f"复用首局点位，首击延时 {delay:.3f} 秒（{mode}），直接点击 {len(replay.points)} 次，"
           f"间隔 {interval * 1000:.1f} 毫秒。")
    for x, y in replay.points:
        if rt.stopped or rt._focus_generation != focus:
            return None
        # Charge input latency to the slot. Never burst-click to catch up after a stall.
        remaining = deadline - time.monotonic()
        if remaining > 0 and not rt.pause(remaining):
            return None
        if rt.stopped or rt._focus_generation != focus:
            return None
        now = time.monotonic()
        if now - deadline > .05:
            deadline = now
        # Seize positions the cursor on button-down. Leave it at the previous
        # animal until the next deadline and bypass Runtime's UI pre-hover.
        if not rt.action("Click", target=[x, y], ui_click=False, focus_generation=focus):
            return None
        deadline += interval
    return _settlement(rt, focus)


def _seconds(value):
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) else None


def run(rt, *, navigate=False, rounds=1, duration_seconds=DEFAULT_DURATION, first_click_delay=0) -> bool:
    if isinstance(rounds, str) and re.fullmatch(r"[1-9][0-9]*", rounds):
        try:
            rounds = int(rounds)
        except ValueError:
            rounds = None
    if type(rounds) is not int or rounds < 1:
        rt.log("萌兽排排走局数无效，请输入大于 0 的整数。")
        return False
    duration = _seconds(duration_seconds)
    if duration is None or duration <= 0:
        rt.log("萌兽排排走点击总时长无效，请输入大于 0 的秒数。")
        return False
    first_click_delay = _seconds(first_click_delay)
    if first_click_delay is None or first_click_delay < 0:
        rt.log("萌兽排排走首击延时无效，请输入非负秒数，0 表示自动。")
        return False

    replay = _Replay()
    total = 0
    for number in range(1, rounds + 1):
        if rt.stopped:
            return False
        if rounds > 1:
            rt.log(f"萌兽排排走 VIII 第 {number}/{rounds} 局，已获得 {total} 噗灵。", live=True)
        if number == 1:
            amount = _first_round(rt, replay, navigate=navigate, single=rounds == 1)
        elif replay.points:
            amount = _timed_round(rt, replay, duration, first_click_delay)
        else:
            # Resuming a settlement or a partial board left no complete click sequence.
            offset = _enter_board(rt, replay)
            if offset is None:
                return False
            amount = _play_board(rt, replay, offset)
        if amount is None or rt.stopped:
            return False
        total += amount
        if amount < FULL_BLING:
            break
    if rounds > 1:
        rt.log(f"萌兽排排走已完成 {number}/{rounds} 局，共获得 {total} 噗灵，已返回选关页。")
    return True
