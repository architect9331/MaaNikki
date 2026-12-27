"""Single-player Crown challenge refresh for the Dragonbone farming spot."""
import cv2
import numpy as np

from navigation.models import NavigationError
from task_control import ForegroundChanged, task_time as time

from .modal_handlers import NetworkNoticeWatch

# Text crops in Maa's 1280x720 coordinate space. Read only the label to avoid
# adjacent team challenge buttons and unrelated confirmation dialogs.
SPIRIT = ("心向万灵", [1094, 86, 77, 25])
CROWN = ("奇迹之冠", [590, 380, 130, 40])
# Fallback search area covering the Whim Calendar card grid if event ordering shifts Crown.
CALENDAR_CARD_ROI = [120, 140, 1040, 520]
CONTEST = ("奇迹之冠争锋赛", [888, 232, 240, 48])
# The title is outside the clickable panel. Hover/click the astrolabe below it.
CONTEST_TARGET = [946, 385]
ENTER = ("进入", [1124, 603, 66, 36])
SOLO = ("单人挑战", [932, 652, 112, 35])
START = ("开始挑战", [590, 216, 100, 38])
CONFIRM = ("确认", [699, 439, 58, 32])
INTRO = ("点击空白区域关闭", [558, 665, 164, 30])
# The first objective varies by stage. Its prefix identifies a solo arena.
ARENA = ("单人挑战.*", [62, 252, 186, 25])
CONTINUE = ("继续", [1073, 548, 53, 38])
ABANDON = ("放弃", [1073, 612, 53, 38])
SETTLE = ("确认结算", [588, 216, 104, 38])
CONTEST_PAGE = ("奇迹之冠争锋赛", [73, 15, 161, 38])
# The intro page sometimes ignores Esc for several seconds after it appears.
INTRO_RETRIES = 5
# A popup can swallow the click that opens the next page, so click the previous button again.
LOST_CLICK_RETRY_SECONDS = 3.0
LOST_CLICK_RETRIES = 2


def _visible(rt, frame, label):
    text, roi = label
    result = rt.recognize("MaaNikki_Daily_OCR", {
        "roi": roi, "only_rec": True, "expected": f"^{text}$",
    }, image=frame)
    return bool(result and result.hit)


def _locate_label(rt, frame, label, *, fallback_roi=None):
    """Return the matched box for label, checking its default ROI before an optional wider ROI."""
    if _visible(rt, frame, label):
        return label[1]
    if fallback_roi is None:
        return None
    text, _ = label
    result = rt.recognize("MaaNikki_Daily_OCR", {
        "roi": fallback_roi, "expected": f"^{text}$",
    }, image=frame)
    if result and result.hit and getattr(result, "box", None):
        return list(result.box)
    return None


def _wait(rt, label, *, guard=None, seconds=12, fallback_roi=None, previous=None):
    """Return ``(focus_generation, matched_box)`` for the frame that verified both labels.

    ``previous`` is the ``(button, guard)`` that leads here. It is clicked again if it stays on screen.
    """
    deadline = time.monotonic() + seconds
    retry_at = time.monotonic() + LOST_CLICK_RETRY_SECONDS
    retries = 0
    notice = NetworkNoticeWatch(rt, rewards=True)
    while not rt.stopped and time.monotonic() < deadline:
        rt.check_focus()
        generation = rt._focus_generation
        frame = rt.capture()
        if frame is not None:
            box = _locate_label(rt, frame, label, fallback_roi=fallback_roi)
            if box is not None and (
                guard is None or _visible(rt, frame, guard)
            ) and generation == rt._focus_generation:
                return generation, box
            spent = notice.dismiss(frame)
            if spent:
                deadline += spent
                continue
            if previous and retries < LOST_CLICK_RETRIES and time.monotonic() >= retry_at and (
                _visible(rt, frame, previous[0]) and _visible(rt, frame, previous[1])
            ):
                rt.log(f"页面未切换，重试点击「{previous[0][0]}」。", detail=True)
                try:
                    rt.ui.click_box(previous[0][1], focus_generation=generation)
                except ForegroundChanged:
                    rt.invalidate_frame()
                else:
                    retries += 1
                    retry_at = time.monotonic() + LOST_CLICK_RETRY_SECONDS
        rt.pause(0.22)
    name = f"{guard[0]} → {label[0]}" if guard else label[0]
    raise NavigationError(f"未能确认争锋赛界面「{name}」，停止刷怪。")


def _click(rt, label, *, guard=None, target=None, fallback_roi=None, previous=None):
    while not rt.stopped:
        generation, box = _wait(rt, label, guard=guard, fallback_roi=fallback_roi, previous=previous)
        try:
            click_target = target if target is not None else box
            if not rt.stopped and rt.ui.click_box(click_target, focus_generation=generation):
                rt.pause(0.4)
                return
            break
        except ForegroundChanged:
            # The runtime cancelled before dispatch. Recheck the page and the
            # dialog title on a fresh frame, even for a retry of the same button.
            rt.invalidate_frame()
    raise NavigationError(f"未能点击「{label[0]}」。")


# 720p HUD: the glowing ring is centred at (816, 669), just above Ctrl.
_y, _x = np.ogrid[-20:20, -20:20]
_BURST_RING = (14**2 <= _x**2 + _y**2) & (_x**2 + _y**2 <= 19**2)


def burst_ready(frame):
    """Require blue glow and white rim around the icon, independent of key text."""
    icon = frame[-71:-31, 796:836, :3]
    if icon.shape != (40, 40, 3):
        return False
    blue, green, red = icon.astype(np.int16).transpose(2, 0, 1)
    glow = _BURST_RING & (blue > 205) & (blue - red > 20)
    rim = _BURST_RING & (blue > 200) & (green > 200) & (red > 200)
    # Reject isolated bright scenery and partially charged arcs.
    return all((mask.reshape(2, 20, 2, 20).sum(axis=(1, 3)) >= 10).all()
               for mask in (glow, rim))


def _float_mask():
    """White silhouette with a separate upward arrow, excluding the key label."""
    mask = np.zeros((54, 46), np.uint8)
    cv2.circle(mask, (21, 5), 4, 255, -1)
    cv2.fillPoly(mask, [np.array([(19, 10), (25, 10), (30, 31), (23, 39),
                                  (7, 51), (14, 35), (4, 29), (17, 25)]),
                        np.array([(40, 5), (45, 16), (35, 16)])], 255)
    mask[16:23, 38:43] = 255
    return mask


_FLOAT_MASK = _float_mask()


def floating_icon(frame):
    if not isinstance(frame, np.ndarray) or frame.ndim != 3:
        return False
    roi = frame[-104:-32, 1170:1250, :3]
    if roi.shape != (72, 80, 3):
        return False
    white = cv2.inRange(roi, (165, 165, 165), (255, 255, 255))
    score = cv2.minMaxLoc(cv2.matchTemplate(white, _FLOAT_MASK, cv2.TM_CCOEFF_NORMED))[1]
    return score >= 0.60


def landed(frame):
    """Recognise the jump icon by its pink hair; the white floating silhouette has no pink hair."""
    hair = frame[-92:-74, 1186:1224, :3]
    if hair.shape != (18, 38, 3):
        return False
    blue, green, red = hair.astype(np.int16).transpose(2, 0, 1)
    pink = (red > 150) & (red - green > 18) & (blue - green > -8)
    # The icon reaches about 175 of 684 pixels once faded in; the frames before it have at most 1.
    # A pink scene would fill far more.
    return 20 <= int(pink.sum()) <= 320


def spirit_visible(rt, frame):
    return _visible(rt, frame, SPIRIT)


def _open_panel(rt, source, destination, target=None, *, fallback_roi=None):
    """Retry once only if the original page is still visible."""
    for attempt in range(2):
        _click(rt, source, target=target, fallback_roi=fallback_roi)
        retry_after = time.monotonic() + 2
        deadline = time.monotonic() + 12
        notice = NetworkNoticeWatch(rt, rewards=True)
        while not rt.stopped and time.monotonic() < deadline:
            frame = rt.capture()
            if frame is not None:
                if _visible(rt, frame, destination):
                    return
                spent = notice.dismiss(frame)
                if spent:
                    deadline += spent
                    continue
                if attempt == 0 and time.monotonic() >= retry_after and (
                    _locate_label(rt, frame, source, fallback_roi=fallback_roi) is not None
                ):
                    rt.log(f"页面未切换，重试点击「{source[0]}」。", detail=True)
                    break
            rt.pause(0.3)
        else:
            break
    raise NavigationError(f"点击「{source[0]}」后未能确认下一页「{destination[0]}」。")


def _open_contest(rt):
    _open_panel(rt, CROWN, CONTEST, fallback_roi=CALENDAR_CARD_ROI)
    _open_panel(rt, CONTEST, CONTEST_PAGE, CONTEST_TARGET)


def _open_pause_menu(rt):
    """Wait for the arena HUD between Esc presses. Never toggle a visible menu."""
    _wait(rt, INTRO, seconds=45, previous=(CONFIRM, START))
    if not rt.key("menu", 1.5):
        raise NavigationError("未能关闭争锋赛入场说明。")

    deadline = time.monotonic() + 15
    arena_frames = 0
    pause_attempts = 0
    intro_retries = 0
    notice = NetworkNoticeWatch(rt, rewards=True)
    while not rt.stopped and time.monotonic() < deadline:
        frame = rt.capture()
        if frame is None:
            arena_frames = 0
        elif _visible(rt, frame, ABANDON) or _visible(rt, frame, CONTINUE):
            # The two labels can fade in at different times. The caller checks
            # both on the same frame before clicking.
            return
        elif _visible(rt, frame, INTRO):
            arena_frames = 0
            if intro_retries < INTRO_RETRIES and not pause_attempts:
                intro_retries += 1
                rt.log(f"入场说明仍未关闭，重按 Esc（第 {intro_retries} 次）。", detail=True)
                if not rt.key("menu", 1.5):
                    break
                continue
        elif _visible(rt, frame, ARENA):
            arena_frames += 1
            if arena_frames >= 2 and pause_attempts < 2:
                pause_attempts += 1
                arena_frames = 0
                rt.log(f"已确认单人赛场，按 Esc 打开暂停菜单（第 {pause_attempts} 次）。", detail=True)
                if not rt.key("menu", 2.0):
                    break
                continue
        else:
            arena_frames = 0
            spent = notice.dismiss(frame)
            if spent:
                deadline += spent
                continue
        rt.pause(0.3)
    if pause_attempts:
        raise NavigationError("已进入赛场，但按 Esc 后未出现暂停菜单。")
    raise NavigationError("关闭入场说明后未能确认单人赛场。")


def _open_calendar_now(rt):
    """Press the calendar key without the usual page checks, which take about 3 s on macOS."""
    return bool(rt.key("calendar", 0) and rt.ui.wait_page("MaaNikki_CalendarReady", seconds=3))


def refresh_monsters(rt, *, just_landed=False):
    """Try the calendar shortcut immediately after landing, with normal page recovery if ignored."""
    if not (just_landed and _open_calendar_now(rt)) and not rt.ui.calendar():
        raise NavigationError("未能打开奇想日历。")
    _open_contest(rt)
    _click(rt, ENTER, guard=CONTEST_PAGE)
    _click(rt, SOLO, guard=CONTEST_PAGE, previous=(ENTER, CONTEST_PAGE))
    _click(rt, CONFIRM, guard=START, previous=(SOLO, CONTEST_PAGE))
    _open_pause_menu(rt)
    _click(rt, ABANDON, guard=CONTINUE)
    _click(rt, CONFIRM, guard=SETTLE)
    # Settlement loads the stage selector again. An early Esc during loading is lost.
    _wait(rt, SOLO, guard=CONTEST_PAGE, seconds=45)
    if not rt.pause(0.5) or not rt.key("menu", 0.5):
        raise NavigationError("结算后未能按 Esc 退出争锋赛选关页。")
