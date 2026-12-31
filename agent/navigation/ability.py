"""Shared ability-wheel setup and selection for route actions.

Wheel stability, empty-slot detection, and deselection rationale & limits:
- Entering the ability config page or switching plans triggers a brief fade/scale
  animation across the 8 wheel slots; reading a single frame immediately after the
  header text changes can miss already-equipped icons and trigger redundant writes.
  ``wait_wheel_settled`` compares only the 8 slot patches (ignoring Nikki's live 3D
  idle animation in the centre) and returns 3 settled frames whose matched-icon
  union identifies equipped abilities reliably.
- Empty slots render a dark translucent disc without white icon strokes; across
  12 real ability-config captures (96 slots), empty slots contain 0 WHITE pixels
  inside inner radius r<=22 (clear of the outer selection ring at r=26..34 and the
  bottom slot number badge), whereas occupied slots contain 116..1074 WHITE pixels.
  A slot is treated as empty only when every settled frame stays <= 20 WHITE pixels
  (fail-closed so occupied slots are never overwritten).
- Selected slots carry a bright golden highlight ring whose specular pixels intrude
  into wide thin templates (e.g. 化万相) and reduce TM_CCORR_NORMED scores toward
  the 0.78 threshold. Clicking neutral empty sky ([260, 200], clear of tabs, plan
  dropdown, left combat/float buttons, wheel slots, and Save) dismisses the
  selection ring before verifying the equipped icon.
- The selection persists after leaving the page: the slot last clicked (for example
  the one just equipped) is still selected when the page is reopened, and
  deselection clicks do not clear it. In that state the icon is drawn with thicker,
  filled strokes on a gold disc, so the thin-outline template scores below the
  threshold (化万相 0.757-0.761 on real macOS captures; other slots <= 0.36).
  The selected slot is the one whose outer ring (r=26..33) is >= 25% warm gold
  (0.41-0.43 selected vs <= 0.10 elsewhere). For that slot only, the match is
  retried with target and template both dilated by 3x3, comparing stroke shape
  rather than width: 化万相 0.85, every other ability template <= 0.59 there.
"""
from __future__ import annotations

import re
import cv2
import numpy as np
from task_control import task_time as time
from vision import read_image

from .models import NavigationError

WHITE = ([0, 0, 230], [180, 60, 255])
# 720p HUD button strokes are 1-2 px wide over a translucent circle; preserve
# anti-aliased white edges that dip below V=230 without admitting coloured backgrounds.
HUD_WHITE = ([0, 0, 200], [180, 60, 255])
# Grouped-list thumbnails sit at 5/8 wheel size (WHITE), while 2-column grid
# thumbnails render slightly smaller (~0.61) with softer anti-aliased strokes.
LIST_ICON_SCALE = 5/8
GRID_ICON_SCALE = 0.61
LIST_ICON_THRESHOLD = 0.78
# Keep wheel scrolling and end-of-list comparison inside the curved list body
# rather than the bottom-right corner above the outfit-switch button.
LIST_SCROLL_ROI = [980, 150, 160, 320]
SLOTS = ((1063, 257), (1205, 433), (1199, 640), (1048, 829),
         (641, 829), (498, 640), (485, 433), (610, 257))
SINGLE_PREFERRED_SLOTS = (8, 7, 6, 5, 4, 3, 2, 1)
# Empty sky between the plan dropdown (y<=115), left combat/float icons (x<=190),
# and slot 8 (x>=373); clicking here dismisses an active slot selection highlight.
WHEEL_DESELECT_POINT = [260, 200]
_SLOT_SIZE = 67
_EMPTY_SLOT_MAX_WHITE = 20
_SLOT_YY, _SLOT_XX = np.mgrid[0:_SLOT_SIZE, 0:_SLOT_SIZE]
_SLOT_RADIUS = np.hypot(_SLOT_XX - 33.0, _SLOT_YY - 33.0)
_INNER_DISC_MASK = _SLOT_RADIUS <= 22.0
_SELECTED_RING_MASK = (_SLOT_RADIUS >= 26.0) & (_SLOT_RADIUS <= 33.0)
_SELECTED_GOLD = ([8, 40, 170], [35, 255, 255])
_SELECTED_MIN_GOLD = 0.25
_SELECTED_STROKE_DILATE = 3


def slot_area(slot: int) -> list[int]:
    """Return the 720p 67x67 ROI centred on wheel ``slot`` (1..8)."""
    x, y = SLOTS[slot - 1]
    return [round((x - 50) * 2 / 3), round((y - 50) * 2 / 3), _SLOT_SIZE, _SLOT_SIZE]


def is_slot_empty(frame, slot: int) -> bool:
    """Return True only when inner disc (r<=22) clearly lacks white ability icon strokes."""
    if frame is None:
        return False
    x, y, w, h = slot_area(slot)
    patch = frame[y:y + h, x:x + w]
    if patch.shape[:2] != (_SLOT_SIZE, _SLOT_SIZE):
        return False
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    white = cv2.inRange(
        hsv,
        np.array(WHITE[0], dtype=np.uint8),
        np.array(WHITE[1], dtype=np.uint8),
    )
    return int((white[_INNER_DISC_MASK] > 0).sum()) <= _EMPTY_SLOT_MAX_WHITE


def is_slot_selected(frame, slot: int) -> bool:
    """Return True when wheel ``slot`` shows the warm-gold selection ring."""
    if frame is None:
        return False
    x, y, w, h = slot_area(slot)
    patch = frame[y:y + h, x:x + w]
    if patch.shape[:2] != (_SLOT_SIZE, _SLOT_SIZE):
        return False
    gold = cv2.inRange(
        cv2.cvtColor(patch, cv2.COLOR_BGR2HSV),
        np.array(_SELECTED_GOLD[0], dtype=np.uint8),
        np.array(_SELECTED_GOLD[1], dtype=np.uint8),
    )
    return float((gold[_SELECTED_RING_MASK] > 0).mean()) >= _SELECTED_MIN_GOLD


def _wheel_slots_strip(frame) -> np.ndarray | None:
    if frame is None:
        return None
    patches = []
    for slot in range(1, len(SLOTS) + 1):
        x, y, w, h = slot_area(slot)
        patch = frame[y:y + h, x:x + w]
        if patch.shape[:2] != (_SLOT_SIZE, _SLOT_SIZE):
            return None
        patches.append(patch)
    return np.hstack(patches)


def _strips_similar(before: np.ndarray | None, after: np.ndarray | None) -> bool:
    if before is None or after is None or before.shape != after.shape:
        return False
    mean_diff = float(np.mean(cv2.absdiff(before, after)))
    if mean_diff < 2.5:
        return True
    if mean_diff >= 8.0:
        return False
    b_gray = cv2.cvtColor(before, cv2.COLOR_BGR2GRAY)
    a_gray = cv2.cvtColor(after, cv2.COLOR_BGR2GRAY)
    # Reject opacity fade-in/out animations where correlation stays 1.0 while
    # overall brightness or contrast is still ramping toward full intensity.
    if (
        abs(float(b_gray.mean()) - float(a_gray.mean())) >= 3.5
        or abs(float(b_gray.std()) - float(a_gray.std())) >= 3.5
    ):
        return False
    if float(np.std(b_gray)) < 2.0 or float(np.std(a_gray)) < 2.0:
        return float(np.mean(cv2.absdiff(b_gray, a_gray))) < 3.0
    score = float(cv2.matchTemplate(b_gray, a_gray, cv2.TM_CCOEFF_NORMED)[0, 0])
    return score >= 0.985


def wait_wheel_settled(runtime, *, check_page=None, seconds: float = 2.5, settle_frames: int = 3) -> list[np.ndarray]:
    """Wait for the 8 ability-wheel slots to stop animating and return the settled frames."""
    deadline = time.monotonic() + seconds
    prev_strip = None
    settled: list[np.ndarray] = []
    recent: list[np.ndarray] = []
    while not runtime.stopped:
        frame = runtime.capture()
        if frame is not None and (check_page is None or check_page()):
            recent.append(frame)
            if len(recent) > settle_frames:
                recent.pop(0)
            strip = _wheel_slots_strip(frame)
            if strip is not None and _strips_similar(prev_strip, strip):
                settled.append(frame)
                if len(settled) >= settle_frames:
                    return settled[-settle_frames:]
            else:
                settled = [frame]
            prev_strip = strip
        else:
            prev_strip = None
            settled = []
        if time.monotonic() >= deadline or not runtime.pause(0.12):
            break
    return settled if len(settled) >= 2 else recent


def slot_matches_icon(runtime, icon: str, slot: int, frame, *, color=WHITE, threshold: float = 0.78) -> bool:
    """Match a single wheel slot against ``icon`` using the shared 2/3-scale white mask."""
    if frame is None:
        return False
    options = dict(
        image=frame,
        roi=slot_area(slot),
        scale=2 / 3,
        color=color,
        threshold=threshold,
        method=cv2.TM_CCORR_NORMED,
    )
    if runtime.ui.asset(icon, **options):
        return True
    if not is_slot_selected(frame, slot):
        return False
    return bool(runtime.ui.asset(icon, stroke_dilate=_SELECTED_STROKE_DILATE, **options))


def scan_wheel_slots(
    runtime,
    icons: dict[str, tuple[str, tuple[list[int], list[int]]]],
    frames: list[np.ndarray],
    *,
    threshold: float = 0.78,
) -> tuple[dict[str, int], list[int]]:
    """Scan settled wheel frames: union matched icons across frames, intersect empty slots."""
    valid_frames = [f for f in frames if f is not None]
    if not valid_frames:
        return {}, []
    slot_by_key: dict[str, int] = {}
    for key, (icon, color) in icons.items():
        for frame in valid_frames:
            for slot in range(1, len(SLOTS) + 1):
                if slot_matches_icon(runtime, icon, slot, frame, color=color, threshold=threshold):
                    slot_by_key[key] = slot
                    break
            if key in slot_by_key:
                break
    matched_slots = set(slot_by_key.values())
    empty_slots = [
        slot
        for slot in range(1, len(SLOTS) + 1)
        if slot not in matched_slots and all(is_slot_empty(frame, slot) for frame in valid_frames)
    ]
    return slot_by_key, empty_slots


def deselect_wheel_slot(runtime, permitted_plan) -> None:
    """Dismiss an active slot highlight ring by clicking neutral sky when the list is open."""
    if runtime.stopped:
        return
    if permitted_plan() and runtime.ui.asset("ButtonAbilityChangeList", method=cv2.TM_CCORR_NORMED):
        runtime.action("Click", target=WHEEL_DESELECT_POINT)
        runtime.pause(0.25)


def open_slot_ability_list(runtime, target_slot, permitted_plan, list_roi):
    """Select ``target_slot`` and wait until the right-hand ability list settles."""
    ui = runtime.ui
    x, y = SLOTS[target_slot - 1]
    click_pt = [round(x * 2 / 3), round(y * 2 / 3)]

    def ability_list_open():
        return bool(
            permitted_plan()
            and ui.asset("ButtonAbilityChangeList", method=cv2.TM_CCORR_NORMED)
        )

    # Opening the ability page or switching to an empty plan leaves slot 1 focused
    # with the right-hand list already open; click the requested slot explicitly so
    # transient assignments target that slot rather than overwriting slot 1.
    if ability_list_open():
        if not runtime.action("Click", target=click_pt) or not runtime.pause(0.35):
            return False
    if not ability_list_open():
        if not ui.enter_page(
            lambda: runtime.action("Click", target=click_pt),
            ability_list_open,
            source=permitted_plan,
        ):
            return False
    return bool(ui.wait_page(ability_list_open, roi=list_roi, stable=True))


def find_ability_in_list(runtime, icon, list_roi, *, primary_color=WHITE, fallback_color=HUD_WHITE):
    """Scroll the right-hand ability list once, matching grouped-list and grid layouts."""
    variants = [(LIST_ICON_SCALE, primary_color, LIST_ICON_THRESHOLD)]
    if (GRID_ICON_SCALE, fallback_color) != (LIST_ICON_SCALE, primary_color) and fallback_color is not None:
        variants.append((GRID_ICON_SCALE, fallback_color, LIST_ICON_THRESHOLD))
    return bool(
        runtime.ui.find(
            roi=list_roi,
            scroll_roi=LIST_SCROLL_ROI,
            asset=icon,
            variants=variants,
            method=cv2.TM_CCORR_NORMED,
        )
    )


def ability_matches(runtime, node):
    """Recognize the equipped ability with the common wheel/HUD scale."""
    from daily.ui import fields
    definition = fields(runtime.context, node)
    template = definition.get("template", "")
    if isinstance(template, list):
        template = template[0] if template else ""
    if not template:
        return False
    root = (runtime.ui.resource / "image").resolve()
    path = (root / template).resolve()
    if not path.is_relative_to(root):
        return False
    image, frame = read_image(path), runtime.capture()
    if image is None or frame is None:
        return False
    x, y, w, h = definition.get("roi", runtime.ui.roi("AreaAbilityButton"))
    def white(value, bounds=WHITE):
        return cv2.inRange(cv2.cvtColor(value, cv2.COLOR_BGR2HSV),
                           np.array(bounds[0]), np.array(bounds[1]))
    scale = .73*2/3 if template.startswith("game/") else 1
    image = cv2.resize(white(image), None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
    patch = white(frame[y:y+h, x:x+w], HUD_WHITE)
    if patch.shape[0] < image.shape[0] or patch.shape[1] < image.shape[1]:
        return False
    x, y, w, h = cv2.boundingRect(image)
    if not w or not h:
        return False
    return float(cv2.matchTemplate(patch, image[y:y+h, x:x+w], cv2.TM_CCORR_NORMED).max()) > .78


# Plan header text ROI stops before the vertical divider (x≈206) and dropdown
# chevron "V" (x≈216..239) inside AreaAbilityPlanChangeButton ([21, 77, 220, 30])
# so OCR never appends "V" to the selected plan name.
PLAN_HEADER_TEXT_ROI = [21, 77, 175, 30]
# Dropdown row OCR stops before the right-side padlock icon (x≈226..240) on the
# locked 5th plan row so OCR never appends a spurious "8" to its label.
PLAN_ENTRY_TEXT_MAX_WIDTH = 195
PLAN_LOCKED_TOAST_ROI = [440, 180, 400, 60]
_PLAN_LOCKED_TOAST_RE = re.compile(r"半[载載]心[约約].*解[锁鎖]|激活.*半[载載]心[约約]")
BASE_ABILITY_PLAN_COUNT = 4
MAX_ABILITY_PLAN_COUNT = 5
VALID_ABILITY_PLANS = tuple(range(1, MAX_ABILITY_PLAN_COUNT + 1))
# Strip only whitespace and decorative bullet/diamond dots; keep hyphens/dashes
# because OCR can confuse horizontal stroke "一" with "-" or "—".
_PLAN_DECORATION_RE = re.compile(r"[\s·•・◆◇♦]+")
_PLAN_EDGE_LOOKALIKES = (
    frozenset("1Il|一-—_"),
    frozenset("0Oo〇"),
)


def _normalize_plan_name(text):
    """Strip whitespace and decorative bullet dots from an ability-plan label."""
    return _PLAN_DECORATION_RE.sub("", text or "")


def _single_char_ocr_submatch(a, b):
    """True when one normalized plan name differs by a single alphanumeric/CJK edge char."""
    if not a or not b or abs(len(a) - len(b)) != 1:
        return False
    shorter, longer = (a, b) if len(a) < len(b) else (b, a)
    if len(shorter) < 2:
        return False
    if longer.startswith(shorter):
        extra = longer[-1]
    elif longer.endswith(shorter):
        extra = longer[0]
    else:
        return False
    return extra.isalnum()


def _edge_lookalike_match(a, b):
    """True when same-length labels share all chars except an OCR-confusable edge char."""
    if not a or not b or len(a) != len(b) or len(a) < 2:
        return False
    pairs = []
    if a[:-1] == b[:-1] and a[-1] != b[-1]:
        pairs.append((a[-1], b[-1]))
    if a[1:] == b[1:] and a[0] != b[0]:
        pairs.append((a[0], b[0]))
    return any(
        ca in group and cb in group
        for ca, cb in pairs
        for group in _PLAN_EDGE_LOOKALIKES
    )


class Ability:
    def __init__(self, actions, label, icon, node, ability_id, mode):
        self.actions, self.rt = actions, actions.rt
        self.ui, self.inputs = self.rt.ui, actions.inputs
        self.label, self.icon, self.node = label, icon, node
        self.ability_id, self.mode, self.slot = ability_id, mode, None
        self.plan_label = None
        self._plan_names = None
        self._plan_index = None

    def ability_plan(self):
        """Plan the player allows this feature to modify when the ability is missing."""
        return self.rt.setting(self.mode).get("ability_plan", 3)

    def configure(self):
        if self.actions.ability(self.node):
            return True
        if not self.ui.ability_page():
            raise NavigationError(f"未能进入能力配置，尚未开始{self.label}。")
        ability = self.ui.ability_page_visible
        if not self.ui.wait_page(ability):
            raise NavigationError("未能确认能力配置页面，未更改能力轮盘。")
        frames = wait_wheel_settled(self.rt, check_page=ability)
        if not frames:
            raise NavigationError("无法读取能力轮盘，未更改能力配置。")
        matched, _empty = scan_wheel_slots(self.rt, {self.ability_id: (self.icon, WHITE)}, frames)
        slot = matched.get(self.ability_id)
        if slot is None:
            plan = self.ability_plan()
            if type(plan) is not int or plan not in VALID_ABILITY_PLANS:
                raise NavigationError(f"{self.label}能力方案设置无效，请选择方案一至五。")
            if not self.change_plan(plan):
                return False
            if not self.plan_selected():
                raise NavigationError("未能确认允许修改的能力方案，未更改能力轮盘。")
            def permitted_plan():
                return bool(ability() and self.plan_selected())
            frames = wait_wheel_settled(self.rt, check_page=permitted_plan)
            if not frames:
                raise NavigationError("无法读取所选方案的能力轮盘，未更改能力配置。")
            matched, empty_slots = scan_wheel_slots(self.rt, {self.ability_id: (self.icon, WHITE)}, frames)
            slot = matched.get(self.ability_id)
            if slot is None:
                empty_set = set(empty_slots)
                candidates = [s for s in SINGLE_PREFERRED_SLOTS if s in empty_set]
                if not candidates:
                    raise NavigationError(
                        f"能力方案 {plan} 的 8 个槽位均已占满，为防覆盖已有能力未自动替换，请腾出空槽位或改选有空位的方案。"
                    )
                slot = candidates[0]
                list_roi = self.ui.roi("AreaAbilityChange")
                if not open_slot_ability_list(self.rt, slot, permitted_plan, list_roi):
                    return False
                self.actions.event({"type": "ability_slot_requested", "ability": self.ability_id,
                                    "plan": plan, "slot": slot})
                # The text is a category heading in the grouped list. Choose
                # the actual icon at the list thumbnail size in either layout.
                # Do not infer the layout from OCR word counts or a swap button.
                if not find_ability_in_list(self.rt, self.icon, list_roi):
                    raise NavigationError(f"能力列表中未能识别{self.label}图标，请确认已解锁该能力。")
                configured_slot = None
                def configured():
                    nonlocal configured_slot
                    if not permitted_plan():
                        return False
                    found = self.find_slot()
                    if found is not None:
                        configured_slot = found
                        return True
                    return False
                if not self.ui.wait_page(configured, seconds=2.0):
                    deselect_wheel_slot(self.rt, permitted_plan)
                    if not self.ui.wait_page(configured, seconds=3.0):
                        raise NavigationError(f"未能确认{self.label}已配置到快捷键{slot}，尚未保存搭配。")
                slot = configured_slot
            if not self.ui.click_asset("ButtonAbilitySave"):
                return False
            deselect_wheel_slot(self.rt, permitted_plan)
            if not self.ui.wait_page(lambda: permitted_plan() and self.find_slot() == slot):
                raise NavigationError(f"未能确认所选方案已装备{self.label}，本项停止。")
            self.actions.event({"type": "ability_configured", "ability": self.ability_id, "plan": plan, "slot": slot})
        self.slot = slot
        return True

    def select(self):
        if self.actions.ability(self.node):
            return True
        if self.slot is None and not self.configure():
            return False
        if not self.rt.main() or not self.rt.key(f"ability_{self.slot}", .2):
            return False
        for _ in range(5):
            if not self.rt.pause(.5):
                return False
            if self.actions.ability(self.node):
                self.actions.event({"type": "ability_selected", "ability": self.ability_id, "slot": self.slot})
                return True
        raise NavigationError(f"已切换{self.label}快捷键，但未能确认当前能力图标。")

    def find_slot(self, *, fresh=False):
        frame = self.rt.capture() if fresh else self.rt.frame()
        if frame is None:
            raise NavigationError("无法读取能力轮盘，未更改能力配置。")
        for index, (x, y) in enumerate(SLOTS, 1):
            area = [round((x-50)*2/3), round((y-50)*2/3), 67, 67]
            if self.ui.asset(self.icon, image=frame, roi=area, scale=2/3, color=WHITE,
                             threshold=.78, method=cv2.TM_CCORR_NORMED):
                return index
        return None

    def plan_name(self, roi, *, image=None):
        return re.sub(r"\s+", "", self.ui.text(roi, image=image))

    def _plan_name_upscaled(self, roi, frame=None):
        """Re-read a 720p plan-label ROI at 2x scale so thin strokes like '一'/'二' are preserved."""
        image = self.rt.frame() if frame is None else frame
        if image is None or not roi or len(roi) != 4:
            return ""
        x, y, w, h = roi
        x0, y0 = max(0, x - 4), max(0, y - 4)
        x1, y1 = min(image.shape[1], x + w + 4), min(image.shape[0], y + h + 4)
        if x1 <= x0 or y1 <= y0:
            return ""
        patch = image[y0:y1, x0:x1]
        up = cv2.resize(patch, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
        if up.shape[0] + 100 > 720 or up.shape[1] + 100 > 1280:
            return ""
        canvas = np.zeros((720, 1280, 3), dtype=np.uint8)
        canvas[100:100 + up.shape[0], 100:100 + up.shape[1]] = up
        return re.sub(r"\s+", "", self.ui.text([95, 95, up.shape[1] + 10, up.shape[0] + 10], image=canvas))

    def _header_plan_name(self):
        return self.plan_name(PLAN_HEADER_TEXT_ROI)

    def _header_plan_name_upscaled(self):
        """Re-read the plan header at 2x scale so thin trailing strokes like '一' are preserved."""
        return self._plan_name_upscaled(PLAN_HEADER_TEXT_ROI)

    @staticmethod
    def _plan_entry_text_roi(roi):
        if not roi or len(roi) != 4:
            return roi
        return [roi[0], roi[1], min(roi[2], PLAN_ENTRY_TEXT_MAX_WIDTH), roi[3]]

    def _plan_locked_toast_visible(self):
        return bool(_PLAN_LOCKED_TOAST_RE.search(self.plan_name(PLAN_LOCKED_TOAST_ROI)))

    def _read_plan_names(self, entries):
        """Read all dropdown rows from one 720p frame at 2x scale to preserve thin trailing strokes."""
        frame = self.rt.capture()
        if frame is None:
            return ["" for _ in entries]
        return [self._plan_name_upscaled(self._plan_entry_text_roi(roi), frame=frame) for roi in entries]

    def plan_selected(self, *, strict=False):
        if not self.plan_label:
            return False
        header_clean = _normalize_plan_name(self._header_plan_name())
        if not header_clean:
            return False
        if not self._plan_names or self._plan_index is None:
            target_clean = _normalize_plan_name(self.plan_label)
            if header_clean == target_clean:
                return True
            upscaled_clean = _normalize_plan_name(self._header_plan_name_upscaled())
            return bool(upscaled_clean and upscaled_clean == target_clean)
        cleaned = [_normalize_plan_name(name) for name in self._plan_names]
        target = cleaned[self._plan_index]
        others = [name for idx, name in enumerate(cleaned) if idx != self._plan_index and name]
        if header_clean == target:
            return True
        if header_clean not in others:
            # At 720p, PaddleOCR's text detector can clip a 2px-tall trailing '一'
            # (e.g. reading '自定义方案' for '自定义方案一'), which then collides
            # with sibling '自定义方案二'. Re-read at 2x scale before matching.
            upscaled_clean = _normalize_plan_name(self._header_plan_name_upscaled())
            if upscaled_clean:
                header_clean = upscaled_clean
                if header_clean == target:
                    return True
        if strict or header_clean in others:
            return False
        # Allow a single edge-character OCR drop (e.g. dropdown reading
        # "自定义方案" while header reads "自定义方案二") only when it matches
        # the target uniquely and cannot be a submatch or edge-char lookalike of
        # either sibling plan.
        return (
            _single_char_ocr_submatch(header_clean, target)
            and not any(
                _single_char_ocr_submatch(header_clean, other)
                or _edge_lookalike_match(header_clean, other)
                for other in others
            )
        )

    def change_plan(self, plan):
        # Players can rename plans, so list position identifies the permitted
        # plan. Its name only confirms what the header shows afterwards.
        if type(plan) is not int or plan not in VALID_ABILITY_PLANS:
            raise NavigationError(f"{self.label}能力方案设置无效，请选择方案一至五。")
        ability = self.ui.ability_page_visible
        if not self.ui.wait_page(ability):
            raise NavigationError("未能确认能力配置页面，未更改能力轮盘。")
        header = self.ui.roi("AreaAbilityPlanChangeButton")
        entries = [self.ui.roi(f"AreaAbilityPlan{index}Button") for index in VALID_ABILITY_PLANS]
        entry = entries[plan - 1]
        row1_text_roi = self._plan_entry_text_roi(entries[0])
        required_count = max(BASE_ABILITY_PLAN_COUNT, plan)
        closed_optional = {}
        closed_frame = self.rt.frame()
        if closed_frame is not None and not self.plan_name(row1_text_roi, image=closed_frame):
            for idx in range(BASE_ABILITY_PLAN_COUNT, len(entries)):
                baseline = _normalize_plan_name(
                    self._plan_name_upscaled(self._plan_entry_text_roi(entries[idx]), frame=closed_frame)
                )
                if baseline:
                    closed_optional[idx] = baseline

        def read_visible_plan_names():
            raw_names = self._read_plan_names(entries)
            if not closed_optional:
                return raw_names
            filtered = list(raw_names)
            for idx, baseline in closed_optional.items():
                if _normalize_plan_name(filtered[idx]) == baseline:
                    filtered[idx] = ""
            return filtered

        last_names = []
        saw_base_without_target = False
        def plan_list_visible():
            nonlocal saw_base_without_target
            names = read_visible_plan_names()
            self.rt.evidence.observe("ability_plan", requested=plan, roi=entry, names=names)
            # The list slides down when it opens. A fast capture mid-slide can
            # cut a thin final glyph (方案二 read as 方案), so accept the names
            # only once the next frame reads them the same. Normal accounts have
            # 4 plans while unlocked accounts have 5; require the first 4 rows
            # (or all 5 when plan 5 is requested) to be non-empty.
            if (
                plan > BASE_ABILITY_PLAN_COUNT
                and all(names[:BASE_ABILITY_PLAN_COUNT])
                and not names[plan - 1]
                and names == last_names
            ):
                saw_base_without_target = True
            settled = all(names[:required_count]) and names == last_names
            last_names[:] = names
            return settled
        def click_header_if_closed():
            if any(_normalize_plan_name(name) for name in last_names[:BASE_ABILITY_PLAN_COUNT]):
                return True
            return self.rt.action("Click", target=header)

        def open_plan_list():
            return self.ui.ability_page() and self.ui.enter_page(
                click_header_if_closed, plan_list_visible,
                source=ability, recover=self.ui.ability_page, seconds=8,
                diagnostic_context={"operation": "open_ability_plan_list", "requested": plan,
                                    "header_roi": header, "entry_roi": entry})
        if not open_plan_list():
            if self.rt.stopped:
                return False
            if saw_base_without_target:
                raise NavigationError(
                    f"未能读取第 {plan} 个能力方案，请确认已开通「半载心约」权益，或改选方案一至四。"
                )
            raise NavigationError("未能确认能力方案列表，未更改能力轮盘。")
        names = read_visible_plan_names()
        cleaned = [_normalize_plan_name(name) for name in names]
        if not cleaned[plan-1] or cleaned.count(cleaned[plan-1]) > 1:
            # A shared name could not tell the permitted plan from another one.
            raise NavigationError("能力方案名称重复或无法读取，未更改能力轮盘，请先改用不同的名称。")
        self.plan_label = names[plan-1]
        self._plan_names = list(names)
        self._plan_index = plan - 1
        # Only skip clicking the dropdown entry on an exact header match; any
        # fuzzy/OCR-dropped match clicks the target row explicitly (which both
        # switches to the permitted plan and closes the dropdown).
        target = header if self.plan_selected(strict=True) else entry
        locked_toast_seen = False
        def selected():
            nonlocal locked_toast_seen
            if not ability():
                locked_toast_seen = False
                return False
            if self.plan_selected() and not self.plan_name(row1_text_roi):
                locked_toast_seen = False
                return True
            if plan > BASE_ABILITY_PLAN_COUNT and self._plan_locked_toast_visible():
                locked_toast_seen = True
                return True
            locked_toast_seen = False
            return False
        if not self.ui.enter_page(lambda: self.rt.action("Click", target=target), selected,
                                  source=plan_list_visible, recover=open_plan_list,
                                  diagnostic_context={"operation": "select_ability_plan",
                                                      "requested": plan, "entry_roi": entry,
                                                      "plan_names": names}):
            if plan > BASE_ABILITY_PLAN_COUNT and not self.rt.stopped:
                raise NavigationError(
                    f"未能切换到第 {plan} 个能力方案，请确认已开通「半载心约」权益，或改选方案一至四。"
                )
            return False
        if locked_toast_seen:
            raise NavigationError(
                f"未能切换到第 {plan} 个能力方案：当前账号尚未开通「半载心约」权益，请先开通或改选方案一至四。"
            )
        if self.ui.wait_page(self.plan_selected):
            self.actions.event({"type": "ability_plan_selected", "plan": plan, "name": self.plan_label})
            return True
        raise NavigationError("未能确认已切换到所选能力方案，未更改能力轮盘。")
