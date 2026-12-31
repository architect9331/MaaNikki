"""Locate the underground spire on the third zoom level of the 西西亚城 map."""
from __future__ import annotations

import cv2
import numpy as np

from navigation.models import NavigationError
from navigation.teleport import Teleporter, terrain_pan
from task_control import task_time as time
from .paint_board import find, match, template

# Centers of independent street patches in the same reference view as the pin.
LANDMARKS = ((610, 589), (742, 537), (973, 449), (792, 368), (506, 111), (855, 249))
PIN = (700, 216)
CITY = {"province": "西西亚", "region": "西西亚城"}
ZOOM_CENTERS = (85, 126, 167, 209)


def zoom_level(image):
    """Only one of the four segments should be gold."""
    bar = cv2.cvtColor(image[690:697, :230], cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(bar, (10, 80, 160), (30, 255, 255))
    active = [i for i, x in enumerate(ZOOM_CENTERS, 1) if mask[:, x-9:x+9].mean() > 160]
    return active[0] if len(active) == 1 else None


def project_pin(gray):
    # Terrain pans as a single translation. Ignore isolated matches to other
    # streets, map markers, quest overlays and player-specific icons.
    offsets = []
    for (x, y), patch in zip(LANDMARKS, np.split(template("streets"), len(LANDMARKS))):
        score, u, v = match(gray, patch)
        if score >= .81:
            offsets.append((u-x, v-y))
    if len(offsets) < 2:
        return None
    shifts = np.array(offsets)
    shift = np.median(shifts, axis=0)
    agree = np.max(np.abs(shifts - shift), axis=1) <= 3
    if agree.sum() < 2 or agree.sum() * 2 <= len(offsets):
        return None
    dx, dy = np.rint(np.median(shifts[agree], axis=0)).astype(int)
    return PIN[0] + int(dx), PIN[1] + int(dy)


ALLEY_ROW_SLICES = ((0, 40), (54, 119))
_ALLEY_ROW_GAP = ((ALLEY_ROW_SLICES[1][0] + ALLEY_ROW_SLICES[1][1])
                  - (ALLEY_ROW_SLICES[0][0] + ALLEY_ROW_SLICES[0][1])) / 2


def _find_alley_row(gray, name, roi, threshold=.78):
    """Match '地下' and '锈舌巷' separately so ~2% font-advance drift cannot drop the score."""
    x, y, w, h = roi
    sub = gray[y:y+h, x:x+w]
    ref = template(name)
    seg1 = ref[:, ALLEY_ROW_SLICES[0][0]:ALLEY_ROW_SLICES[0][1]]
    seg2 = ref[:, ALLEY_ROW_SLICES[1][0]:ALLEY_ROW_SLICES[1][1]]
    if sub.shape[0] < ref.shape[0] or sub.shape[1] < ref.shape[1]:
        return None
    scores1 = cv2.matchTemplate(sub, seg1, cv2.TM_CCOEFF_NORMED).copy()
    h1, w1 = seg1.shape[:2]
    h2, w2 = seg2.shape[:2]
    for _ in range(4):
        _, s1, _, (x1, y1) = cv2.minMaxLoc(scores1)
        if s1 < threshold:
            break
        cx1, cy1 = x1 + w1 // 2, y1 + h1 // 2
        rx0 = max(0, int(round(cx1 + _ALLEY_ROW_GAP - w2 // 2 - 6)))
        rx1 = min(sub.shape[1], int(round(cx1 + _ALLEY_ROW_GAP + w2 // 2 + 7)))
        ry0 = max(0, cy1 - h2 // 2 - 3)
        ry1 = min(sub.shape[0], cy1 + h2 // 2 + 4)
        win = sub[ry0:ry1, rx0:rx1]
        if win.shape[0] >= h2 and win.shape[1] >= w2:
            s2, wx, wy = match(win, seg2)
            if s2 >= threshold:
                cx2, cy2 = rx0 + wx, ry0 + wy
                return x + (cx1 + cx2) // 2, y + (cy1 + cy2) // 2
        scores1[max(0, y1 - h1 // 2):min(scores1.shape[0], y1 + h1 // 2 + 1),
                max(0, x1 - w1 // 2):min(scores1.shape[1], x1 + w1 // 2 + 1)] = -1.0
    return None


def selection(gray):
    if find(gray, "spire", (80, 491, 276, 88)):
        button = find(gray, "teleport", (947, 609, 293, 110))
        if button:
            return "teleport", button
    # The unhovered entry over the surface map has a different background
    # from the red selected row on the underground map; cover lower-half popups too.
    roi = (670, 162, 546, 490)
    row = (find(gray, "city_row", roi, .78) or find(gray, "row", roi, .78)
           or _find_alley_row(gray, "city_row", roi, .78)
           or _find_alley_row(gray, "row", roi, .78))
    if row:
        return "map", row

    # The translucent list can put a map marker behind 地下· and drop the
    # full-row score to .71. Require both 锈舌巷 and its smaller list icon.
    x, y, w, h = roi
    suffix = template("city_row")[:, 50:]
    score, u, v = match(gray[y:y+h, x:x+w], suffix)
    if score >= .76:
        cx, cy = x + u - 25, y + v  # Restore the centre of the full label.
        icon = cv2.resize(template("alley_pin"), (17, 23))
        icon_x = cx - 81
        if match(gray[cy-17:cy+17, icon_x-14:icon_x+14], icon)[0] >= .74:
            return "map", (cx, cy)
    return None


def city_scale(image, gray):
    if find(gray, "city", (1036, 45, 190, 57), .8):
        return zoom_level(image)
    return None


def in_view(point):
    x, y = point
    return 240 <= x <= 976 and 125 <= y <= 555


def pin_icon(gray, point):
    x, y = point
    return find(gray, "alley_pin", (x-23, y-26, 46, 52), .76)


def visible_pin(image, gray):
    if city_scale(image, gray) == 3:
        point = project_pin(gray)
        if point and in_view(point):
            return pin_icon(gray, point)
    return None


def drag_points(point, stalled):
    x, y = point
    begin, end = terrain_pan(x - 640, y - 360)
    if not stalled:
        return begin, end
    # Move the start away from the quest marker above the garden. At the
    # default city view the road and river are clear around (612, 196).
    dx, dy = end[0] - begin[0], end[1] - begin[1]
    start = [612 if stalled == 1 else 660, 196 if dy > 0 else 510]
    return start, [min(940, max(260, start[0] + dx)), min(570, max(130, start[1] + dy))]


def drag_map(game, travel, point, stalled):
    rt, inputs = game.rt, travel.inputs
    begin, end = drag_points(point, stalled)
    # Background window input borrows the cursor per action. It must keep the
    # entire gesture in swipe_window_points, even after a missed drag.
    window = rt._use_window_input(inputs)
    # Only Windows foreground Seize needs the stepped fallback. On macOS
    # the controller tracks held buttons inside its own swipe gesture.
    stepped = stalled and inputs.mac is None and not window and not rt.background_mode()
    method = "窗口拖动" if window else "分段拖动" if stepped else "标准拖动"
    game.log(f"传送点 {point}，{method} {begin} → {end}。")
    game.fresh()

    def move(target):
        if not rt.action("TouchMove", target=target, focus_generation=game.focus):
            raise NavigationError("地图拖动时移动鼠标失败")

    if not window:
        # Seize can press before the game sees the new cursor position.
        move(begin)
        game.pause(.3)
        game.fresh()
    if not stepped:
        travel.pan(begin, end, focus_generation=game.focus)
        return

    # Only fall back after the landmarks confirmed the native swipe stalled.
    # Use the project's guarded button handling and release even on Stop.
    try:
        inputs.mouse_down(0)
        game.pause(.12)
        for i in range(1, 21):
            move([round(a + (b-a)*i/20) for a, b in zip(begin, end)])
            game.pause(.02)
        game.pause(.1)
    finally:
        inputs.release_mouse(0)
    travel.settle_pan()


def locate_spire(game, locator, inputs):
    """Recenter even if the player started in another part of the city."""
    game.stage = "切换西西亚城"
    game.log("打开地图，前往地下·锈舌巷。")
    rt = game.rt
    if not rt.ui.open_map():
        raise NavigationError("未能打开地图")
    travel = Teleporter(rt, locator, inputs=inputs)
    travel.deadline = time.monotonic() + 90
    travel.region(CITY, reselect=True)
    # The header switches to 西西亚城 before the camera leaves the old region.
    rt.ui.stable(threshold=.99, seconds=4, roi=[300, 120, 650, 480])
    if not travel.exit_layer_view():
        raise NavigationError("未能关闭地图楼层面板")

    def scale(gray):
        return city_scale(game.image, gray)

    def position(gray):
        return project_pin(gray) if scale(gray) == 3 else None

    for _ in range(4):
        level = game.wait("西西亚城地图比例尺", scale, 8)
        if level == 3:
            break
        game.click((251 if level < 3 else 41, 693))
        game.pause(.6)
    else:
        raise NavigationError("未能调整西西亚城地图比例尺")

    point = game.wait("西西亚城街道位置", position, 8)
    stalled = 0
    for _ in range(4):
        if in_view(point):
            break
        game.stage = "拖动西西亚城地图"
        drag_map(game, travel, point, stalled)
        before = point
        point = game.wait("拖动后西西亚城街道位置", position, 8)
        dx, dy = point[0] - before[0], point[1] - before[1]
        game.log(f"地图实际位移 ({dx}, {dy})，传送点 {point}。")
        stalled = stalled + 1 if max(abs(dx), abs(dy)) < 10 else 0
        if stalled >= 3 and not in_view(point):
            raise NavigationError("连续三次拖动地图未见明显位移")
    if not in_view(point):
        raise NavigationError("未能将地下·锈舌巷移入视野")
    # Several visually identical spires are close to one another.
    # Require an icon at the projected point, then verify its name.
    marker = pin_icon(game.gray, point)
    if not marker:
        raise NavigationError("未在预期位置识别到流转之柱，请检查地图标记点筛选")
    return marker
