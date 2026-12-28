"""Select the owned shadow staff and verify the active element on the 720p HUD."""
import math

import cv2
import numpy as np

from navigation.models import NavigationError


def _text(rt, frame, roi, label, *, detect=False):
    if frame is None:
        return None
    result = rt.recognize("MaaNikki_Daily_OCR", {
        "roi": roi, "only_rec": not detect, "expected": f"^{label}$",
    }, image=frame)
    return result if result and result.hit else None


def staff_selected(rt, frame=None):
    return bool(_text(rt, rt.frame() if frame is None else frame, [130, 340, 45, 21], "法杖"))


def select_staff(rt):
    with rt.observe(fresh=True):
        if not rt.ui.ability_page_visible() or not _text(rt, rt.frame(), [131, 457, 44, 22], "漂浮"):
            raise NavigationError("未确认能力配置的漂浮槽位，无法定位上方的攻击方式。")
        generation = rt._focus_generation
    if not rt.ui.click_box([152, 304], focus_generation=generation):
        raise NavigationError("未能打开攻击方式列表。")

    # Weapon order depends on ownership. Locate the label before clicking its icon.
    for _ in range(12):
        if not rt.pause(0.25):
            break
        frame = rt.capture()
        label = _text(rt, frame, [925, 105, 337, 480], "法杖", detect=True)
        if not label or label.box is None:
            continue
        # MaaFramework Rect is iterable but does not implement len().
        try:
            x, y, w, h = (int(v) for v in label.box)
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        cx, cy = x + w // 2, y + h // 2
        roi = [min(max(cx - 29, 0), 1280 - 59), min(max(cy - 34, 0), 720 - 23), 59, 23]
        if _text(rt, frame, roi, "已配置") and staff_selected(rt, frame):
            return
        if not rt.ui.click_box([cx, cy - 48], focus_generation=generation):
            break
        if rt.ui.wait_page(lambda: rt.ui.ability_page_visible() and staff_selected(rt)):
            return
        break
    raise NavigationError("未找到或未能配置法杖，请确认已拥有影套并解锁法杖。")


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
            raise NavigationError(f"切换 {max_switches} 次仍未识别到影套「影之息」，请检查法杖和战技键位。")
        rt._hold_binding(inputs, binding, 0.10)
        if not rt.pause(0.75):
            return
