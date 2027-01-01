"""Select the owned shadow staff and verify the active element on the 720p HUD."""
from functools import lru_cache
import math

import cv2
import numpy as np

from navigation.models import NavigationError
from .settings import ROOT


@lru_cache(maxsize=1)
def _staff_templates():
    # High-pass luminance of the staff head, star and handle, excluding outfit and text.
    with np.load(ROOT / "resource/image/nikki/common/shadow_staff.npz", allow_pickle=False) as data:
        icon = data["icon"].astype(np.float32)
    return tuple(cv2.resize(icon, None, fx=s, fy=s) for s in (1, .94, 1.06, .88, 1.12))


def _staff_icon(frame, roi):
    if not isinstance(frame, np.ndarray) or frame.shape[:2] != (720, 1280):
        return None
    x, y, w, h = roi
    gray = cv2.cvtColor(frame[y:y+h, x:x+w, :3], cv2.COLOR_BGR2GRAY).astype(np.float32)
    detail = np.rint(gray - cv2.GaussianBlur(gray, (0, 0), 3))
    best, center = .55, None
    for template in _staff_templates():
        scores = cv2.matchTemplate(detail, template, cv2.TM_CCOEFF_NORMED)
        _, score, _, (dx, dy) = cv2.minMaxLoc(scores)
        if math.isfinite(score) and score > best:
            best = score
            center = [x + dx + template.shape[1] // 2, y + dy + template.shape[0] // 2]
    return center


def _text(rt, frame, roi, label):
    if frame is None:
        return False
    result = rt.recognize("MaaNikki_Daily_OCR", {
        "roi": roi, "only_rec": True, "expected": f"^{label}$",
    }, image=frame)
    return bool(result and result.hit)


_ATTACK_SLOT_TARGET = [152, 304]
_ATTACK_ICON_ROI = [108, 260, 88, 86]
_ATTACK_TEXT_ROI = [130, 340, 45, 21]
_GUN_TEXT_ROI = [136, 339, 32, 23]
# Wide enough for 1-4 character weapon/aerial names (e.g. 铳, 法杖, 漂浮, 悬羽) centred at x=152.
_ATTACK_LABEL_ROI = [118, 339, 68, 23]
_FLOAT_TEXT_ROI = [131, 457, 44, 22]
_AERIAL_LABEL_ROI = [118, 456, 68, 24]
_SAVE_LABEL_ROI = [91, 644, 105, 36]
_PLAN_DROPDOWN_ROW1_ROI = [21, 113, 195, 37]
_ALL_FILTER_ROI = [958, 79, 55, 28]
_WORLD_HEADER_ROI = [960, 81, 50, 26]
_WEAPON_LIST_ROI = [925, 105, 337, 535]
_WEAPON_SCROLL_ROI = [980, 150, 160, 320]
_ABILITY_NAME_PATTERN = "[一-龥]{1,6}"


def staff_selected(rt, frame=None):
    frame = rt.frame() if frame is None else frame
    if frame is None:
        return False
    # Bypass the text detector: it often drops the single-character gun label.
    if _text(rt, frame, _GUN_TEXT_ROI, "铳"):
        return False
    return (_staff_icon(frame, _ATTACK_ICON_ROI) is not None
            or _text(rt, frame, _ATTACK_TEXT_ROI, "法杖")
            or _text(rt, frame, _ATTACK_LABEL_ROI, "法杖"))


def _attack_slot_ready(rt, frame=None):
    """Confirm the ability page chrome and uncovered left attack/aerial slots have settled.

    The lower-left aerial slot shows whichever floating/aerial outfit ability is equipped
    (e.g. 漂浮, 悬羽). Check the standard 漂浮 label first, then fall back to validating
    both left-column Chinese labels plus a closed plan dropdown.
    """
    frame = rt.frame() if frame is None else frame
    if frame is None or not rt.ui.ability_page_visible():
        return False
    if _text(rt, frame, _FLOAT_TEXT_ROI, "漂浮"):
        return True
    if not _text(rt, frame, _SAVE_LABEL_ROI, "保存搭配"):
        return False
    if not _text(rt, frame, _AERIAL_LABEL_ROI, _ABILITY_NAME_PATTERN):
        return False
    if not _text(rt, frame, _ATTACK_LABEL_ROI, _ABILITY_NAME_PATTERN):
        return False
    dropdown = rt.ui.text(_PLAN_DROPDOWN_ROW1_ROI, image=frame)
    return not (isinstance(dropdown, str) and dropdown.strip())


def select_staff(rt):
    generation = None
    for attempt in range(8):
        with rt.observe(fresh=True):
            frame = rt.frame()
            if _attack_slot_ready(rt, frame):
                generation = rt._focus_generation
                break
        if attempt == 7 or not rt.pause(0.25):
            raise NavigationError("未确认能力配置左侧攻击与滞空槽位，无法切换法杖。")

    if not rt.ui.click_box(_ATTACK_SLOT_TARGET, focus_generation=generation):
        raise NavigationError("未能打开攻击方式列表。")

    # The vertical list puts names above icons, the two-column grid below them.
    saw_world_list = False
    for attempt in range(16):
        if not rt.pause(0.25) or rt._focus_generation != generation:
            break
        with rt.observe(fresh=True):
            frame = rt.frame()
            if frame is None or not rt.ui.ability_page_visible():
                continue
            # The left slot may look like a staff before the weapon switch takes
            # effect. Always click a visible staff in the list, exactly once.
            icon = _staff_icon(frame, _WEAPON_LIST_ROI)
        if icon is not None:
            if not rt.ui.click_box(icon, focus_generation=generation):
                raise NavigationError("未能点击法杖图标，取消保存。")
            if rt.ui.wait_page(lambda: rt.ui.ability_page_visible() and staff_selected(rt)):
                return
            raise NavigationError("已点击法杖图标，但左侧攻击槽未切换为法杖，取消保存。")
        world_open = _text(rt, frame, _WORLD_HEADER_ROI, "世界")
        saw_world_list = saw_world_list or world_open
        if not world_open and attempt in (3, 7) and _text(rt, frame, _ALL_FILTER_ROI, "全部"):
            if not rt.ui.click_box(_ATTACK_SLOT_TARGET, focus_generation=generation):
                break
        elif ((attempt >= 3 and world_open) or attempt > 7) and staff_selected(rt, frame):
            # Allow the list to animate in before accepting an already equipped
            # staff that has no separate clickable entry.
            return
        elif saw_world_list and attempt == 7:
            rt.ui.scroll(_WEAPON_SCROLL_ROI, -1200)
    raise NavigationError("未找到法杖图标，请确认已拥有影套并解锁法杖。")


def _lavender(image):
    b, g, r = cv2.split(image.astype(np.float32))
    bright = np.clip((np.minimum(r, g) - 130) / 65, 0, 1)
    lavender = bright * np.clip((b - np.maximum(g, r) + 6) / 18, 0, 1)
    # Warm or green backgrounds can tint the translucent strokes. Recover
    # narrow highlights by local contrast without accepting a flat bright area.
    neutral = np.minimum(np.minimum(b, g), r)
    detail = cv2.morphologyEx(neutral, cv2.MORPH_TOPHAT, np.ones((5, 5), np.uint8))
    return np.maximum(lavender, bright * np.clip((detail - 20) / 65, 0, 1))


# 影之息 above E. Windows daylight HUD (PNG/JPEG, 1600x900 -> 720p): 0.947/0.944.
# Menu icons resized to the HUD crop: 冰 0.245, 火 0.185, 雷 0.243, 影 0.647.
# These menu scores are not in-world bounds. Night and macOS HUDs remain unverified.
_ELEMENT = np.array([[c == "#" for c in row] for row in (
    "............................",
    "................#...........",
    "...............##...........",
    "..............###...........",
    ".............####...........",
    "..............###...........",
    "....###.......###...........",
    ".....###.......##...........",
    "......####.....##...........",
    ".......#..#....##...........",
    ".......##......##....#......",
    "........##.....##...........",
    ".........##....##.#.........",
    ".........##....###..........",
    "..........##....#...........",
    "..........###..#............",
    "..........###.##............",
    "........#....##.............",
    ".........#...#.##...........",
    ".........#####.##...........",
    "..........###..##...........",
    "...........##..##..#........",
    "...............#####........",
    "...............####.........",
    "...............###..........",
    "...............##...........",
    "..............#.............",
    "............................",
)], dtype=np.float32)


def element_score(frame):
    region = _lavender(frame[465:499, 1170:1206])
    score = float(cv2.matchTemplate(region, _ELEMENT, cv2.TM_CCOEFF_NORMED).max())
    return score if math.isfinite(score) else None


def ensure_element(rt, inputs, binding):
    max_switches = 6
    for attempt in range(max_switches + 1):
        # Require two matching observations before accepting or changing the element.
        previous = None
        for _ in range(16):
            if not rt.pause(0.15):
                return
            generation = inputs.generation
            frame = rt.capture()
            if frame is None or not rt.hit("MaaNikki_MainDetected", image=frame):
                previous = None
                continue
            score = element_score(frame)
            if score is None or inputs.generation != generation:
                previous = None
                continue
            matched = score >= 0.60
            observation = (generation, matched)
            if observation == previous:
                if matched:
                    return
                break
            previous = observation
        else:
            raise NavigationError("未能稳定识别大世界法杖属性图标。")
        if attempt == max_switches:
            raise NavigationError(f"切换 {max_switches} 次仍未识别到影套「影之息」，请确认已在法杖配置中装配「影之息」，并检查战技键位。")
        rt._hold_binding(inputs, binding, 0.10)
        if not rt.pause(0.75):
            return
