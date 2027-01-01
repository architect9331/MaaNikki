"""Automated Jusen Dock (巨森码头) monster farming loop for daily Bling & Thread.

Shadow uses the Goddess route with one charged staff attack per round.
Dragonbone uses the recorded route by default and refreshes via Crown.
The default Goddess strategy navigates from the Jusen Dock Warp Spire (巨森码头) in Itzaland's Giant Tree Forest
(巨木之森) to the northern cliff camp, then loops:
  1. Unless just arriving by route, enter Material Escalation Realm (素材激化幻境) without spending
     vital energy and immediately exit back to the overworld camp (respawning camp
     Esselings in place).
  2. Cast the Born Flawless (生于无瑕 / 神女套装) combat skill (E) and bow attack
     burst (MouseLeft), monitoring for daily Bling / Thread cap notices.
  3. Every batch (default 10 rounds), walk back briefly to the camp reset anchor,
     press Q, and return to the combat anchor to maintain exact positioning.
"""
from __future__ import annotations

from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
from types import SimpleNamespace
import json
import math
import re
import sys

import cv2
from account_state import game_day
from adventure_report import try_record_adventure_entry
from client_config import logs_dir
from collection.backpack import read_top_bling
from data_paths import data_path
from file_io import write_json
from game_keys import Binding, MOUSE, SPECIAL, format_key_label, parse_key
from navigation.ability import Ability, VALID_ABILITY_PLANS

_MOUSE_CODE_NAMES = {code: name for name, code in MOUSE.items() if name.startswith("MOUSE")}
_SPECIAL_CODE_NAMES = {}
for _kname, _kcode in SPECIAL.items():
    _SPECIAL_CODE_NAMES.setdefault(_kcode, _kname)


def _binding_label(binding: Binding) -> str:
    raw = getattr(binding, "name", None)
    if raw:
        return format_key_label(raw)
    if binding.kind == "mouse":
        return format_key_label(_MOUSE_CODE_NAMES.get(binding.code, f"Mouse{binding.code}"))
    code = binding.code
    if 65 <= code <= 90 or 48 <= code <= 57:
        return format_key_label(chr(code))
    if 112 <= code <= 135:
        return format_key_label(f"F{code - 111}")
    if 96 <= code <= 105:
        return format_key_label(f"NUMPAD{code - 96}")
    return format_key_label(_SPECIAL_CODE_NAMES.get(code, str(code)))
from navigation.controller import ForegroundInput, MAX_CAMERA_PIXELS, relative_camera
from navigation.frames import reference_frame
from navigation.heading import difference as heading_difference
from navigation.models import GameWindowClosed, NavigationError, maps
from navigation.vision import Locator
from task_control import task_time as time

from . import shadow_staff
from .dragon_animation import DragonAnimation
from .dragonbone import burst_ready, floating_icon, landed, refresh_monsters, spirit_visible
from .modal_handlers import NetworkNoticeWatch
from .route_test import RouteTest
from .runtime import RESOURCE, Runtime
from .screen_text import screen_text
from .settings import ROOT, foreground_inputs as inputs_allowed
from .startup import focus_game

DEFAULT_ROUTE = "jusen_dock_farm"

# Verified Miraland pixel coordinates converted from jsmt.json anchored at 巨森码头
# (3659.669, 9690.566) at 90.0 cm/px.
CAMP_RESET_X = 3784.42
CAMP_RESET_Y = 9599.32
CAMP_FIGHT_X = 3785.24
CAMP_FIGHT_Y = 9591.85

# Proximity and repositioning radii (in Miraland map pixels; 1 px = 0.90 m).
SKIP_ROUTE_RADIUS_PX = 12.0
POST_ROUTE_RADIUS_PX = 14.0
MANUAL_START_RADIUS_PX = 18.0
CAMP_VERIFY_RADIUS_PX = 28.0
CAMP_VERIFY_MIN_SCORE = 0.22
DRIFT_REPOSITION_RADIUS_PX = 4.5
ANCHOR_ARRIVE_RADIUS_PX = 2.0
STEER_MAX_STEPS = 12
# The skill and bow fire along the camera. After leaving the realm the camera
# can face away from the camp monsters (their red HUD markers then sit along the
# bottom edge), so turn the camera to the reset→fight bearing before the burst.
MONSTER_BEARING_DEG = math.degrees(math.atan2(CAMP_FIGHT_X - CAMP_RESET_X, -(CAMP_FIGHT_Y - CAMP_RESET_Y))) % 360.0
CAMERA_PIXELS_PER_DEGREE = 12.5  # starting guess: median of macOS navigation calibrations
FACE_MONSTERS_TOLERANCE_DEG = 15.0


@dataclass(frozen=True)
class _DragonSpot:
    route: str
    point: tuple[float, float]
    verify_radius: float
    bearing: float | None
    tolerance: float


# Route arrival and repeated minimap checks have different precision. Keep the
# recorded route's 0.6 endpoint, but allow small map jitter after menu changes.
DRAGON_SPOTS = {
    "camp": _DragonSpot(DEFAULT_ROUTE, (CAMP_FIGHT_X, CAMP_FIGHT_Y), ANCHOR_ARRIVE_RADIUS_PX,
                        MONSTER_BEARING_DEG, FACE_MONSTERS_TOLERANCE_DEG),
    "recorded": _DragonSpot("jusen_dock_dragonbone", (3768.12, 9573.38), 1.2, None, 5.0),
}

# The burst cutscene hides the HUD for about 7 s on macOS, longer than the fixed 4 s wait.
DRAGON_BURST_HUD_TIMEOUT_SECONDS = 12.0
MAC_CAMERA_BEHAVIOR = sys.platform == "darwin"
# Start timing at burst key-down. Allow the banner to appear after each key release.
DRAGON_FOLLOW_EARLIEST_SECONDS = 2.4
DRAGON_FOLLOW_OBSERVE_SECONDS = 0.5
DRAGON_FOLLOW_POLL_SECONDS = 0.1
DRAGON_SPIRIT_TIMEOUT_SECONDS = 12.0
DRAGON_LANDING_TIMEOUT_SECONDS = 5.0
DRAGON_LANDING_POLL_SECONDS = 0.5

MAX_CONSECUTIVE_REALM_FAILURES = 3
MAX_REVIVE_RECOVERIES = 3
REALM_LOAD_TIMEOUT_SECONDS = 30.0
REALM_ENTER_LOAD_MIN_SECONDS = 2.0
REALM_DELAYED_ENTER_WATCH_SECONDS = 15.0
REALM_EXIT_LOAD_MIN_SECONDS = 1.5
EXIT_CONFIRM_WAIT_SECONDS = 4.5

# 1280x720 ROIs for cap notices, exit confirmation modals, and left pickup toasts.
CAP_NOTICE_ROI = [200, 70, 880, 420]
EXIT_MODAL_ROI = [340, 220, 600, 340]
PICKUP_TOAST_ROI = [44, 365, 236, 230]

_CAP_RE = re.compile(r"已达.*上限|今日.*上限|获取上限|达到上限|无法获得更多")
_BLING_CAP_RE = re.compile(r"噗灵")
_THREAD_CAP_RE = re.compile(r"丝线")
_EXP_CAP_RE = re.compile(r"心得|经验")
_EXIT_MODAL_CONFIRM_RE = re.compile(r"^(确认|确定|好的|离开|退出)$")
_EXIT_MODAL_HINT_RE = re.compile(r"退出|离开|幻境|确认")
_DROP_BLING_RE = re.compile(r"[噗联扑]灵\s*[xX×*+:]?\s*(\d+)")
_DROP_THREAD_RE = re.compile(r"纯真丝线\s*[xX×*+:]?\s*(\d+)?")
_DROP_QTY_RE = re.compile(r"([\u4e00-\u9fa5]{2,12})\s*(?:[xX×*+:]|\s+)?(\d{1,3})$")
_DROP_TRAILING_X_RE = re.compile(r"([\u4e00-\u9fa5]{2,12})\s*[xX×*+:]$")
_TOAST_NOISE_KEYWORDS = (
    "心得", "经验", "探索度", "任务", "追踪", "距离", "前往", "点击",
    "查看", "地图", "奇想日历", "幻境挑战", "后刷新", "星光的追寻", "拾光",
)

# Backpack Bling delta guardrails: one Jusen Dock camp clear yields ~600 Bling
# (up to a generous bound of 3,000/round); larger jumps are treated as OCR glitches.
_MAX_BLING_PER_ROUND = 3000
_MIN_BLING_DELTA_CEILING = 20000
_TOAST_POLL_MIN_INTERVAL_S = 0.42
_TOAST_SLOT_EXPIRE_S = 3.2


@lru_cache(maxsize=1)
def _known_drop_materials() -> frozenset[str]:
    """Load canonical material names from crafting_catalog.json for toast matching."""
    names: set[str] = {
        "纯真丝线",
        "破碎陶片",
        "缠乱麻绳",
        "焦枯布块",
        "缠绕丝带",
        "振翅布块",
        "狠厉布块",
        "重铸布块",
    }
    try:
        catalog_path = data_path("resource/data/crafting_catalog.json", ROOT)
        if catalog_path.is_file():
            raw = json.loads(catalog_path.read_text(encoding="utf-8-sig"))
            for meta in (raw.get("materials") or {}).values():
                if not isinstance(meta, dict):
                    continue
                nm = str(meta.get("name") or "").strip()
                if len(nm) >= 2 and nm != "噗灵":
                    names.add(nm)
    except Exception:
        pass
    return frozenset(names)


def _match_drop_material(candidate: str, known: frozenset[str]) -> str | None:
    """Resolve an OCR candidate string against known world/monster drop material names."""
    cand = re.sub(r"[^\u4e00-\u9fa5]", "", candidate or "")
    if len(cand) < 2:
        return None
    if cand in known:
        return cand
    if len(cand) >= 3:
        best_name: str | None = None
        for name in known:
            if len(name) == len(cand) and sum(1 for a, b in zip(cand, name) if a != b) == 1:
                if best_name is not None:
                    return None
                best_name = name
        if best_name is not None:
            return best_name
    return None


@dataclass
class _ActiveDropSlot:
    name: str
    qty: int
    y_center: float
    last_seen: float


class _DropToastTracker:
    """Tracks left-HUD drop toasts with vertical-scroll deduplication and per-line cap checks."""

    def __init__(self, known_materials: frozenset[str] | None = None):
        self._known = known_materials if known_materials is not None else _known_drop_materials()
        self._slots: list[_ActiveDropSlot] = []

    def reset(self) -> None:
        self._slots.clear()

    @staticmethod
    def inspect_cap_rows(rows: list[tuple[str, list[int] | None]], stats: dict) -> str | None:
        """Inspect OCR rows individually for Bling/Thread daily cap notices.

        Checked line-by-line so an adjacent combat-EXP cap line ('今日战斗心得已达上限')
        never merges with a '噗灵×100' drop line to trigger a false Bling cap.
        """
        cap_kind: str | None = None
        for text, _ in rows:
            compact = re.sub(r"\s+", "", text or "")
            if not compact or not _CAP_RE.search(compact):
                continue
            has_bling = bool(_BLING_CAP_RE.search(compact))
            has_thread = bool(_THREAD_CAP_RE.search(compact))
            if has_bling:
                stats["bling_capped"] = True
                cap_kind = "both" if (has_thread or cap_kind == "thread") else "bling"
            if has_thread:
                stats["thread_capped"] = True
                cap_kind = "both" if (has_bling or cap_kind == "bling") else "thread"
            if not has_bling and not has_thread:
                if _EXP_CAP_RE.search(compact):
                    stats["exp_capped"] = True
                else:
                    stats["generic_capped"] = True
                    cap_kind = cap_kind or "generic"
        return cap_kind

    def _parse_drop_row(self, text: str) -> tuple[str, int] | None:
        compact = re.sub(r"\s+", "", text or "")
        if len(compact) < 2:
            return None
        if _CAP_RE.search(compact):
            return None
        if any(noise in compact for noise in _TOAST_NOISE_KEYWORDS):
            return None

        m_bling = _DROP_BLING_RE.search(compact)
        if m_bling:
            qty = int(m_bling.group(1))
            if 1 <= qty <= 50000:
                return "噗灵", qty
            return None

        m_thread = _DROP_THREAD_RE.search(compact)
        if m_thread:
            qty = int(m_thread.group(1)) if m_thread.group(1) else 1
            if 1 <= qty <= 100:
                return "纯真丝线", qty
            return None

        qty_m = _DROP_QTY_RE.search(compact)
        if qty_m:
            raw_name = re.sub(r"^获得", "", qty_m.group(1))
            qty = int(qty_m.group(2))
            if 1 <= qty <= 50:
                resolved = _match_drop_material(raw_name, self._known)
                if resolved is not None:
                    return resolved, qty
            return None

        trail_m = _DROP_TRAILING_X_RE.search(compact)
        if trail_m:
            raw_name = re.sub(r"^获得", "", trail_m.group(1))
            resolved = _match_drop_material(raw_name, self._known)
            if resolved is not None:
                return resolved, 1
            return None

        raw_name = re.sub(r"^获得", "", compact)
        if raw_name in self._known:
            return raw_name, 1
        return None

    def process_toast_rows(
        self,
        rows: list[tuple[str, list[int] | None]],
        stats: dict,
        *,
        now: float | None = None,
    ) -> str | None:
        """Process one frame of left-toast OCR rows: update cap flags & deduplicated drops."""
        ts = time.monotonic() if now is None else now
        cap_kind = self.inspect_cap_rows(rows, stats)

        self._slots = [s for s in self._slots if (ts - s.last_seen) <= _TOAST_SLOT_EXPIRE_S]

        parsed: list[tuple[str, int, float]] = []
        for idx, (text, box) in enumerate(rows):
            item = self._parse_drop_row(text)
            if item is None:
                continue
            name, qty = item
            if box is not None and len(box) >= 4:
                y_center = float(box[1]) + float(box[3]) * 0.5
            else:
                y_center = float(PICKUP_TOAST_ROI[1] + 28 * idx)
            parsed.append((name, qty, y_center))

        if not parsed:
            return cap_kind

        # Greedy 1-to-1 matching against active toast slots (new toasts push older rows downward).
        candidates: list[tuple[float, int, int]] = []
        for oi, (name, _qty, y_c) in enumerate(parsed):
            for si, slot in enumerate(self._slots):
                if slot.name != name:
                    continue
                dy = slot.y_center - y_c
                if -155.0 <= dy <= 115.0:
                    candidates.append((abs(dy), oi, si))
        candidates.sort(key=lambda pair: pair[0])

        matched_obs: dict[int, int] = {}
        used_slots: set[int] = set()
        for _, oi, si in candidates:
            if oi in matched_obs or si in used_slots:
                continue
            matched_obs[oi] = si
            used_slots.add(si)

        observed_items: dict[str, int] = stats.setdefault("observed_items", {})
        for oi, (name, qty, y_c) in enumerate(parsed):
            if oi in matched_obs:
                slot = self._slots[matched_obs[oi]]
                slot.y_center = y_c
                slot.last_seen = ts
                continue
            self._slots.append(_ActiveDropSlot(name=name, qty=qty, y_center=y_c, last_seen=ts))
            if name == "噗灵":
                stats["observed_bling_toasts"] += 1
                stats["observed_bling_sum"] += qty
                stats["bling_toasts_since_read"] = int(stats.get("bling_toasts_since_read") or 0) + qty
            elif name == "纯真丝线":
                stats["observed_thread_toasts"] += 1
                stats["observed_thread_sum"] += qty
                observed_items["纯真丝线"] = observed_items.get("纯真丝线", 0) + qty
            else:
                observed_items[name] = observed_items.get(name, 0) + qty
        return cap_kind

# Faithfully preserves the combat burst timings from hjh.json (hold_s, gap_after_s).
_BURST_CLICKS: tuple[tuple[float, float], ...] = (
    (0.10, 0.35),
    (0.11, 0.43),
    (0.12, 0.43),
    (0.14, 0.61),
    (0.12, 0.50),
    (0.14, 0.54),
    (0.14, 0.38),
    (0.14, 0.35),
)
_BATCH_TAIL_CLICKS: tuple[tuple[float, float], ...] = (
    (0.10, 0.35),
    (0.11, 0.43),
    (0.12, 0.43),
    (0.14, 0.80),
)


def _extract_ocr_rows(result, *, min_score: float = 0.45) -> list[tuple[str, list[int] | None]]:
    if not result or not result.hit:
        return []
    raw_rows = (
        getattr(result, "filtered_results", None)
        or getattr(result, "all_results", None)
        or ([result.best_result] if getattr(result, "best_result", None) is not None else [])
    )
    out: list[tuple[str, list[int] | None]] = []
    for row in raw_rows:
        if row is None:
            continue
        score = getattr(row, "score", None)
        if isinstance(score, (int, float)) and score < min_score:
            continue
        text = str(getattr(row, "text", "") or "").strip()
        if not text:
            continue
        raw_box = getattr(row, "box", None)
        box = None
        if raw_box is not None:
            # MaaFramework Rect is iterable but does not implement len().
            try:
                coords = [int(v) for v in raw_box]
            except (TypeError, ValueError):
                coords = []
            if len(coords) >= 4:
                box = coords[:4]
        out.append((text, box))
    return out


class _ApproachRoute(RouteTest):
    """Use the route start hook only on the initial trip, never on recovery runs."""

    def __init__(self, context, setup, *, flying=False):
        super().__init__(context)
        self.setup = setup
        self.flying = flying

    def run_single(self, settings, *, prepared, **kwargs):
        if self.flying:
            model, spec = prepared
            # Keep both shared route files and their normal jump behaviour intact.
            points = tuple(replace(point, jump=False, jump_mode="") for point in model.points)
            document = {**model.document, "points": [
                {**point, "jump": False, "jump_mode": ""} for point in model.document["points"]
            ]}
            prepared = replace(model, points=points, document=document, allow_recovery_jump=False), spec
        return super().run_single(settings, prepared=prepared, **kwargs)

    def after_route_reteleport(self):
        if self.flying and self.setup is not None:
            self.invalidate_frame()
            self.setup()
            self.invalidate_frame()

    def prepare_route(self, settings, actions, inputs):
        if self.setup is not None:
            self.setup()
            self.invalidate_frame()
        super().prepare_route(settings, actions, inputs)


class JusenDockFarmRun(Runtime):
    """Runs the Jusen Dock camp realm-reset monster farming loop."""

    def __init__(self, context):
        super().__init__(context)
        self._dragon_spot = DRAGON_SPOTS["recorded"]
        self._locator: Locator | None = None
        self._last_pose = None
        self._toast_tracker = _DropToastTracker()

    def _miraland_locator(self) -> Locator | None:
        if self._locator is None:
            spec = maps(RESOURCE).get("miraland")
            if spec is not None:
                self._locator = Locator(spec)
        return self._locator

    def _locate_camp(
        self,
        target_x: float = CAMP_FIGHT_X,
        target_y: float = CAMP_FIGHT_Y,
        *,
        max_radius_px: float = CAMP_VERIFY_RADIUS_PX,
        min_score: float = CAMP_VERIFY_MIN_SCORE,
        frame=None,
    ):
        self._last_pose = None
        locator = self._miraland_locator()
        if locator is None:
            return None
        try:
            if frame is None:
                if not self.hit("MaaNikki_MainDetected"):
                    return None
                frame = self.capture()
                if frame is None:
                    return None
            elif not self.hit("MaaNikki_MainDetected", image=frame):
                return None
            pose = locator.locate(
                frame,
                hint=(target_x, target_y),
                # Locator crops the map before matching the whole minimap patch.
                # Leave a full half-patch around the recorded route endpoint.
                search_radius=100.0 if (target_x, target_y) == DRAGON_SPOTS["recorded"].point else max(45.0, max_radius_px + 20.0),
                commit=False,
            )
            self._last_pose = pose
            if pose and pose.position_reliable and pose.score >= min_score:
                if math.hypot(pose.x - target_x, pose.y - target_y) <= max_radius_px:
                    return pose
        except Exception as error:
            self._last_pose = f"{type(error).__name__}: {error}"
        return None

    def _describe_pose(self, target_x: float = CAMP_FIGHT_X, target_y: float = CAMP_FIGHT_Y) -> str:
        pose = self._last_pose
        if pose is None:
            return "未定位到（不在主界面或小地图匹配失败）"
        if isinstance(pose, str):
            return f"定位异常（{pose}）"
        dist = math.hypot(pose.x - target_x, pose.y - target_y)
        return f"({pose.x:.2f}, {pose.y:.2f})，距目标点 {dist:.2f}px，匹配分 {pose.score:.2f}"

    @staticmethod
    def _steer_keys(pose, target_x: float, target_y: float) -> tuple[float, tuple[str, ...]] | None:
        if pose is None or pose.heading is None or getattr(pose, "heading_confidence", 0.0) < 0.45:
            return None
        dist = math.hypot(target_x - pose.x, target_y - pose.y)
        bearing = math.degrees(math.atan2(target_x - pose.x, -(target_y - pose.y))) % 360.0
        rel = heading_difference(bearing, pose.heading)
        if -22.5 <= rel < 22.5:
            keys: tuple[str, ...] = ("forward",)
        elif 22.5 <= rel < 67.5:
            keys = ("forward", "right")
        elif 67.5 <= rel < 112.5:
            keys = ("right",)
        elif 112.5 <= rel < 157.5:
            keys = ("backward", "right")
        elif -67.5 <= rel < -22.5:
            keys = ("forward", "left")
        elif -112.5 <= rel < -67.5:
            keys = ("left",)
        elif -157.5 <= rel < -112.5:
            keys = ("backward", "left")
        else:
            keys = ("backward",)
        return dist, keys

    def _hold_binding(self, inputs: ForegroundInput, binding: Binding, seconds: float) -> None:
        inputs._down(binding, restore=False)
        try:
            inputs.wait(max(0.03, float(seconds)), restore=False)
        finally:
            if not self.stopped:
                inputs._up(binding)
            else:
                inputs.release()

    def _hold_movement_keys(
        self,
        inputs: ForegroundInput,
        key_names: tuple[str, ...],
        seconds: float,
    ) -> None:
        bindings = [self.game_keys.get(name) for name in key_names]
        try:
            for binding in bindings:
                inputs._down(binding, restore=False)
            inputs.wait(max(0.04, float(seconds)), restore=False)
        finally:
            if not self.stopped:
                for binding in reversed(bindings):
                    inputs._up(binding)
            else:
                inputs.release()

    def _nudge_to_point(
        self,
        inputs: ForegroundInput,
        target_x: float,
        target_y: float,
        *,
        arrive_radius_px: float = ANCHOR_ARRIVE_RADIUS_PX,
        max_steps: int = STEER_MAX_STEPS,
    ) -> bool:
        """Close-range omnidirectional WASD positioning without rotating the camera."""
        best_dist: float | None = None
        stagnant_steps = 0
        for _ in range(max_steps):
            if self.stopped:
                return False
            pose = self._locate_camp(target_x, target_y, max_radius_px=CAMP_VERIFY_RADIUS_PX)
            if pose is None:
                return False
            dist = math.hypot(target_x - pose.x, target_y - pose.y)
            if dist <= arrive_radius_px:
                return True
            if best_dist is None or dist < best_dist - 0.35:
                best_dist = dist
                stagnant_steps = 0
            else:
                stagnant_steps += 1
                if stagnant_steps >= 2:
                    self.log(
                        f"微调站位未见位移进展（距目标点仍为 {dist:.1f}px），停止继续按方向键。",
                        detail=True,
                    )
                    return False
            step = self._steer_keys(pose, target_x, target_y)
            if step is None:
                return False
            _, keys = step
            # ~6.0 m/s ≈ 6.67 px/s; clamp each pulse to avoid overshooting.
            pulse = min(0.85, max(0.14, (dist * 0.90) / 6.0 * 0.85))
            self._hold_movement_keys(inputs, keys, pulse)
            if self.stopped:
                return False
            inputs.wait(0.12, restore=False)
        pose = self._locate_camp(target_x, target_y, max_radius_px=CAMP_VERIFY_RADIUS_PX)
        return bool(pose is not None and math.hypot(target_x - pose.x, target_y - pose.y) <= arrive_radius_px + 1.2)

    def _run_approach_route(self, route_name: str, *, setup=None, flying=False) -> bool:
        self.log("正在匹配巨森码头路线，前往刷怪营地…")
        # Release the 363 MB miraland Locator before RouteTest creates its own to avoid 726 MB peak.
        self._locator = None
        nav = _ApproachRoute(self.context, setup, flying=flying)
        nav.dev_only = False
        nav.label = "前往巨森码头刷怪营地"
        return bool(nav.run_test({"route": route_name, "mode": "full"}))

    def _enter_jihua_realm(self) -> str:
        """Open Material Escalation Realm via Whim Calendar and click 前往.

        Requires observing an actual loading-screen transition (>= REALM_ENTER_LOAD_MIN_SECONDS)
        before declaring 'entered'. Clicking 前往 occasionally closes the realm UI back to the
        overworld HUD for several seconds before the teleport loading screen begins (or drops
        the teleport altogether); returning early on that brief HUD flash would invert the
        enter/exit phases and cast combat skills inside the realm.

        Returns one of: 'entered', 'not_loaded', 'realm_blocked', 'map_redirect', 'failed', 'stopped'.
        """
        if self.stopped:
            return "stopped"
        if not self.ui.realm("jihua"):
            if self.stopped:
                return "stopped"
            if self.hit("MaaNikki_CalendarReady"):
                return "realm_blocked"
            return "failed"

        if not self.click_template(
            "MaaNikki_Jihua_Go",
            attempts=1,
            wait_seconds=0,
            verify=False,
        ):
            return "stopped" if self.stopped else "failed"

        click_at = time.monotonic()
        if not self.pause(0.15):
            return "stopped"

        deadline = click_at + REALM_LOAD_TIMEOUT_SECONDS
        page_closed = False
        retried_click = False
        loading_started_at: float | None = None
        hud_flashed_at: float | None = None
        notice = NetworkNoticeWatch(self, first_check=0)

        while not self.stopped and time.monotonic() < deadline:
            frame = self.capture()
            if frame is None:
                return "stopped" if self.stopped else "failed"
            now = time.monotonic()

            if self.hit("MaaNikki_Navigation_MapFeature", image=frame):
                return "map_redirect"

            if self.hit("MaaNikki_MainDetected", image=frame):
                page_closed = True
                if (
                    loading_started_at is not None
                    and (now - loading_started_at) >= REALM_ENTER_LOAD_MIN_SECONDS
                ):
                    if not self.pause(0.15):
                        return "stopped"
                    if self.hit("MaaNikki_Navigation_MapFeature"):
                        return "map_redirect"
                    return "entered"

                # Overworld HUD reappeared before a real loading screen completed.
                loading_started_at = None
                if hud_flashed_at is None:
                    hud_flashed_at = now
                    self.log(
                        "点击前往后暂回到大世界主界面，等待进入素材激化幻境的读图触发…",
                        detail=True,
                    )
                elif (now - hud_flashed_at) >= REALM_DELAYED_ENTER_WATCH_SECONDS:
                    self.log(
                        f"点击前往后超过 {int(REALM_DELAYED_ENTER_WATCH_SECONDS)} 秒仍未触发进境读图，本次未进入幻境。",
                        detail=True,
                    )
                    return "not_loaded"
            else:
                if not page_closed and self.hit("MaaNikki_Jihua_PageReady", image=frame):
                    if not retried_click and (now - click_at) >= 2.5:
                        retried_click = True
                        if self.click_template(
                            "MaaNikki_Jihua_Go",
                            attempts=1,
                            wait_seconds=0,
                            verify=False,
                        ):
                            click_at = time.monotonic()
                            deadline = max(deadline, click_at + REALM_LOAD_TIMEOUT_SECONDS)
                            if not self.pause(0.18):
                                return "stopped"
                            continue
                else:
                    spent = notice.dismiss(frame)
                    if spent:
                        deadline += spent
                        if not notice.loaded(loading_started_at, REALM_ENTER_LOAD_MIN_SECONDS):
                            loading_started_at = None
                        continue
                    page_closed = True
                    if loading_started_at is None:
                        loading_started_at = now
                        if hud_flashed_at is not None:
                            self.log(
                                "已检测到延迟触发进入素材激化幻境读图，等待加载完成…",
                                detail=True,
                            )
                            deadline = max(deadline, now + REALM_LOAD_TIMEOUT_SECONDS)

            if not self.pause(0.12):
                return "stopped"

        return "stopped" if self.stopped else "failed"

    def _try_click_exit_modal(self, frame) -> bool:
        """Click confirm if pressing Backspace opens an exit confirmation modal."""
        rows = _extract_ocr_rows(
            self.recognize("MaaNikki_Daily_OCR", {"roi": EXIT_MODAL_ROI}, image=frame),
            min_score=0.45,
        )
        if not rows:
            return False
        has_hint = any(_EXIT_MODAL_HINT_RE.search(text) for text, _ in rows)
        if not has_hint:
            return False
        for text, box in rows:
            if box is not None and _EXIT_MODAL_CONFIRM_RE.fullmatch(text):
                cx = box[0] + box[2] // 2
                cy = box[1] + box[3] // 2
                self.action("Click", target=[cx, cy])
                return True
        return False

    def _wait_exit_loading_finish(self, loading_started_at: float) -> bool:
        """Wait for an in-progress exit loading screen to finish and return to MainDetected."""
        deadline = time.monotonic() + REALM_LOAD_TIMEOUT_SECONDS
        modal_clicked = False
        notice = NetworkNoticeWatch(self, first_check=0)
        while not self.stopped and time.monotonic() < deadline:
            frame = self.capture()
            if frame is None:
                return False
            now = time.monotonic()
            if self.hit("MaaNikki_MainDetected", image=frame):
                return (now - loading_started_at) >= REALM_EXIT_LOAD_MIN_SECONDS
            spent = notice.dismiss(frame)
            if spent:
                deadline += spent
                if not notice.loaded(loading_started_at, REALM_EXIT_LOAD_MIN_SECONDS):
                    loading_started_at = time.monotonic()
                continue
            if not modal_clicked and (now - loading_started_at) < EXIT_CONFIRM_WAIT_SECONDS:
                if self._try_click_exit_modal(frame):
                    modal_clicked = True
                    loading_started_at = time.monotonic()
                    if not self.pause(0.18):
                        return False
                    continue
            if not self.pause(0.12):
                return False
        return False

    def _try_single_backspace_exit(self, inputs: ForegroundInput, *, watch_seconds: float = EXIT_CONFIRM_WAIT_SECONDS) -> bool:
        """Press Backspace once and return True only if a real exit loading transition completes."""
        inputs.hold("exit", 0.12, restore=False)
        if not self.pause(0.15):
            return False

        modal_clicked = False
        watch_deadline = time.monotonic() + watch_seconds
        while not self.stopped and time.monotonic() < watch_deadline:
            frame = self.capture()
            if frame is None:
                return False
            if not self.hit("MaaNikki_MainDetected", image=frame):
                if not modal_clicked and self._try_click_exit_modal(frame):
                    modal_clicked = True
                    watch_deadline = time.monotonic() + watch_seconds
                    if not self.pause(0.18):
                        return False
                    continue
                if self._wait_exit_loading_finish(time.monotonic()):
                    return bool(self.pause(0.15))
                return False
            if not self.pause(0.12):
                return False
        return False

    def _exit_jihua_to_camp(self, inputs: ForegroundInput) -> bool:
        """Exit Material Escalation Realm back to the Jusen Dock camp.

        Material Escalation Realm retains the overworld minimap before the exit
        loading screen begins, so camp minimap matching is only valid *after*
        observing MainDetected disappear into a real loading transition and return.
        """
        if not self.pause(0.25):
            return False

        for attempt in range(1, 4):
            if self.stopped:
                return False
            self.log(f"正在退出素材激化幻境返回巨森码头营地（第 {attempt} 次）…", detail=True)
            if self._try_single_backspace_exit(inputs, watch_seconds=EXIT_CONFIRM_WAIT_SECONDS):
                for _ in range(4):
                    if self.stopped:
                        return False
                    if self._locate_camp(max_radius_px=CAMP_VERIFY_RADIUS_PX) is not None:
                        return True
                    if not self.pause(0.18):
                        return False
                # A confirmed exit loading transition already returned to the overworld HUD;
                # do not press Backspace again or walk backward blindly off the cliff.
                self.log(
                    f"已完成离境读图回到主界面（小地图暂未确认：{self._describe_pose()}），继续执行攻击。",
                    detail=True,
                )
                return True

        # Fallback (only reachable after a confirmed enter-realm loading screen):
        # walk backward in short slices through the realm exit portal and require
        # observing an actual exit loading transition before returning True.
        if not self.stopped and self.main():
            self.log("快捷键离境未触发读图，尝试后退穿过传送门离开素材激化幻境…", detail=True)
            left_main_at: float | None = None
            for _ in range(6):
                if self.stopped:
                    return False
                self._hold_movement_keys(inputs, ("backward",), 0.5)
                if not self.hit("MaaNikki_MainDetected"):
                    left_main_at = time.monotonic()
                    break
            if left_main_at is None:
                watch_deadline = time.monotonic() + 3.0
                while not self.stopped and time.monotonic() < watch_deadline:
                    if not self.hit("MaaNikki_MainDetected"):
                        left_main_at = time.monotonic()
                        break
                    if not self.pause(0.2):
                        return False
            if left_main_at is not None and self._wait_exit_loading_finish(left_main_at):
                if self.pause(0.5):
                    return True
        return False

    def _recover_blocked_realm_entry(
        self,
        inputs: ForegroundInput,
        *,
        route_name: str,
        navigate: bool,
        stats: dict,
        attempt_num: int,
    ) -> bool:
        """Recover when 奇想日历 -> 幻境挑战 is blocked (trapped in realm or stuck in overworld)."""
        if self.stopped:
            return False
        if not self.main():
            return False
        # Pressing Backspace is a no-op in the overworld, but immediately exits
        # Material Escalation Realm if Nikki was somehow left inside it.
        self.log("检测到幻境挑战入口不可用，尝试先执行一次离境以确认是否滞留幻境内…", detail=True)
        if self._try_single_backspace_exit(inputs, watch_seconds=3.5):
            self.log("已通过离境返回大世界，准备继续刷怪。", detail=True)
            return True
        if self.stopped:
            return False
        # Otherwise we are in the overworld (e.g. stuck on slope/water/combat); wait briefly,
        # and on repeated failure re-run the approach route if automatic navigation is enabled.
        if not self.pause(1.2):
            return False
        if attempt_num >= 2 and navigate and stats["revive_recoveries"] < MAX_REVIVE_RECOVERIES:
            stats["revive_recoveries"] += 1
            self.log(
                f"幻境入口持续不可用，正在重新从「巨森码头」传送并跑回营地以重置状态"
                f"（第 {stats['revive_recoveries']}/{MAX_REVIVE_RECOVERIES} 次）…"
            )
            nav_ok = self._run_approach_route(route_name)
            focus_game(self, inputs)
            if self.stopped:
                return False
            pose = self._locate_camp(max_radius_px=POST_ROUTE_RADIUS_PX)
            if nav_ok or pose is not None:
                if pose is not None and math.hypot(CAMP_FIGHT_X - pose.x, CAMP_FIGHT_Y - pose.y) > ANCHOR_ARRIVE_RADIUS_PX:
                    self._nudge_to_point(inputs, CAMP_FIGHT_X, CAMP_FIGHT_Y)
                return True
        return False

    def _read_backpack_bling(self) -> int | None:
        """Open the standard backpack view briefly and read the top-bar Bling balance.

        Requires two consistent frames to prevent single-frame OCR digit drops from
        inflating delta calculations. Always returns to the overworld HUD afterwards.
        """
        if self.stopped:
            return None
        opened_here = False
        try:
            if not self.hit("MaaNikki_BackpackReady"):
                if not self.main():
                    return None
                if not self.ui.enter_page(
                    lambda: self.key("backpack"),
                    "MaaNikki_BackpackReady",
                    source="MaaNikki_MainDetected",
                    recover=self.ui.main,
                    attempts=2,
                ):
                    return None
                opened_here = True
            if not self.pause(0.2):
                return None

            readings: list[int] = []
            for _ in range(3):
                if self.stopped:
                    return None
                frame = self.capture()
                val = read_top_bling(self, frame) if frame is not None else None
                if val is not None:
                    if val in readings:
                        return val
                    readings.append(val)
                if not self.pause(0.15):
                    return None
            return readings[-1] if len(readings) == 1 else None
        except Exception:
            return None
        finally:
            if opened_here and not self.stopped:
                try:
                    self.main()
                except Exception:
                    pass

    def _sync_bling_balance(self, stats: dict, *, stage: str) -> None:
        """Read current Backpack Bling and accumulate sanity-bounded positive delta."""
        balance = self._read_backpack_bling()
        if balance is None:
            return
        rounds_now = int(stats["completed_rounds"])
        prev_balance = stats.get("last_bling_balance")
        if stats.get("bling_start") is None:
            stats["bling_start"] = balance
            stats["last_bling_balance"] = balance
            stats["last_bling_read_round"] = rounds_now
            stats["bling_toasts_since_read"] = 0
            self.log(f"已读取初始噗灵余额：{balance:,}。", detail=True)
            return

        prev_round = int(stats.get("last_bling_read_round") or 0)
        delta_rounds = max(1, rounds_now - prev_round)
        delta = balance - int(prev_balance)
        max_plausible = max(_MIN_BLING_DELTA_CEILING, delta_rounds * _MAX_BLING_PER_ROUND)
        if 0 <= delta <= max_plausible:
            stats["measured_bling_gain"] = int(stats.get("measured_bling_gain") or 0) + delta
            stats["last_bling_balance"] = balance
            stats["last_bling_read_round"] = rounds_now
            stats["bling_toasts_since_read"] = 0
            self.log(
                f"背包噗灵同步（{stage}）：本次 +{delta:,}，累计 +{stats['measured_bling_gain']:,}（余额 {balance:,}）。",
                detail=True,
            )
        elif delta < 0:
            # Player spent Bling manually while paused; rebase without subtracting past gains.
            stats["last_bling_balance"] = balance
            stats["last_bling_read_round"] = rounds_now
            stats["bling_toasts_since_read"] = 0
            self.log(
                f"背包噗灵余额减少（{prev_balance:,} -> {balance:,}），已重置基准继续累计收益。",
                detail=True,
            )
        else:
            self.log(
                f"背包噗灵读数异常跳变（{prev_balance:,} -> {balance:,}，间隔 {delta_rounds} 轮），已忽略本次读数。",
                detail=True,
            )

    @staticmethod
    def _effective_bling_gain(stats: dict) -> int:
        if stats.get("bling_start") is not None:
            measured = int(stats.get("measured_bling_gain") or 0)
            # Include deduplicated toasts from rounds after the most recent backpack sync.
            pending = (
                int(stats.get("bling_toasts_since_read") or 0)
                if int(stats.get("completed_rounds") or 0) > int(stats.get("last_bling_read_round") or 0)
                else 0
            )
            return max(0, measured + pending)
        return max(0, int(stats.get("observed_bling_sum") or 0))

    def _flush_adventure_report(
        self,
        stats: dict,
        *,
        upsert_key: str,
        report_day: str,
        final: bool,
    ) -> None:
        """Write or update this run's Adventure Daily Report entry."""
        if int(stats.get("completed_rounds") or 0) <= 0:
            return
        rounds = int(stats["completed_rounds"])
        mode = "龙骨争锋赛" if stats.get("suit") == "dragonbone" else "进出幻境"
        detail = f"完成 {rounds} 轮{mode}刷怪"
        if not final:
            detail += "（进行中）"
        cap_notes: list[str] = []
        if stats.get("bling_capped"):
            cap_notes.append("噗灵达上限")
        if stats.get("thread_capped"):
            cap_notes.append("丝线达上限")
        if not cap_notes and stats.get("generic_capped"):
            cap_notes.append("已达每日上限")
        if cap_notes:
            detail += " · " + " / ".join(cap_notes)

        items: dict[str, int] = {}
        bling_gain = self._effective_bling_gain(stats)
        if bling_gain > 0:
            items["噗灵"] = bling_gain
        for name, qty in (stats.get("observed_items") or {}).items():
            if int(qty or 0) > 0:
                items[str(name)] = int(qty)

        if not final:
            status = "partial"
        elif stats.get("stop_reason") in (None, "completed", "daily_cap_reached"):
            status = "completed"
        else:
            status = "partial"

        meta = {k: v for k, v in stats.items() if k != "observed_items"}
        meta["bling_gain"] = bling_gain
        meta["bling_source"] = "backpack_delta" if stats.get("bling_start") is not None else "toast_ocr"
        try_record_adventure_entry(
            ROOT,
            self,
            category="combat",
            task="jusen_dock_farm",
            title="巨森码头刷怪",
            detail=detail,
            runs=rounds,
            items=items,
            meta=meta,
            status=status,
            upsert_key=upsert_key,
            day=report_day,
        )

    def _inspect_drops_and_caps(
        self,
        frame,
        stats: dict,
        *,
        check_center_notice: bool = False,
    ) -> str | None:
        """Scan left pickup toast stack (and optionally center notices) for drops & daily caps."""
        if frame is None:
            return None
        toast_rows = _extract_ocr_rows(
            self.recognize("MaaNikki_Daily_OCR", {"roi": PICKUP_TOAST_ROI}, image=frame),
            min_score=0.45,
        )
        cap_kind = self._toast_tracker.process_toast_rows(toast_rows, stats)
        if check_center_notice:
            notice_rows = _extract_ocr_rows(
                self.recognize("MaaNikki_Daily_OCR", {"roi": CAP_NOTICE_ROI}, image=frame),
                min_score=0.45,
            )
            center_cap = _DropToastTracker.inspect_cap_rows(notice_rows, stats)
            if center_cap and not cap_kind:
                cap_kind = center_cap
        return cap_kind

    @staticmethod
    def _should_stop_on_cap(stop_mode: str, stats: dict) -> bool:
        if stop_mode == "rounds_only":
            return False
        if stop_mode == "both_cap":
            return bool(
                (stats["bling_capped"] and stats["thread_capped"])
                or stats["generic_capped"]
            )
        # Default 'bling_cap': stop on Bling cap or generic daily cap notice.
        return bool(stats["bling_capped"] or stats["generic_capped"])

    def _initial_caps(self, stop_mode, stats):
        """Read visible notices before opening the backpack or changing the suit."""
        if stop_mode == "rounds_only":
            return False
        frame = self.capture()
        lines = screen_text(self, frame)
        # Outside the usual toast area, require an explicit daily limit for
        # a named reward. A quest label or a combat EXP cap must not stop us.
        notices = [line for line in lines
                   if re.search(r"今日|每日|当天", line.text)
                   and re.search(r"(?:噗灵|丝线).*已达.*上限|无法获得更多(?:噗灵|丝线)", line.text)]
        if notices:
            _DropToastTracker.inspect_cap_rows(notices, stats)
        return self._should_stop_on_cap(stop_mode, stats)

    def _wait_and_poll_toasts(
        self,
        inputs: ForegroundInput,
        duration: float,
        stats: dict,
        *,
        last_poll_at: list[float],
        check_center_notice: bool = False,
    ) -> None:
        """Wait for `duration` seconds while polling left drop toasts without stretching cadence."""
        deadline = time.monotonic() + max(0.0, float(duration))
        did_center = False
        while not self.stopped:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0.02:
                break
            if (now - last_poll_at[0]) >= _TOAST_POLL_MIN_INTERVAL_S and remaining >= 0.08:
                last_poll_at[0] = now
                frame = self.capture()
                if frame is not None and not self.stopped:
                    self._inspect_drops_and_caps(
                        frame,
                        stats,
                        check_center_notice=check_center_notice and not did_center,
                    )
                    did_center = True
                continue
            sleep_for = min(remaining, max(0.03, _TOAST_POLL_MIN_INTERVAL_S - (now - last_poll_at[0])))
            inputs.wait(sleep_for, restore=False)

    def _execute_combat_burst(
        self,
        inputs: ForegroundInput,
        *,
        skill_binding: Binding,
        with_batch_tail: bool,
        stats: dict,
    ) -> None:
        self.log("已回到巨森码头营地，正在释放神女战技与弓箭攻击…", detail=True)
        self._toast_tracker.reset()
        last_poll_at = [0.0]

        if MAC_CAMERA_BEHAVIOR:
            # The first camera move after a loading screen is dropped on macOS; spend it on one pixel.
            # Do not also skip the page checks before the next calendar: leaving ~3 s sooner lost drops.
            relative_camera(inputs.controller, 1, 0)
        inputs.wait(0.12, restore=False)
        self._face_monsters(inputs)
        if self.stopped:
            return
        self._hold_binding(inputs, skill_binding, 0.11)
        self._wait_and_poll_toasts(inputs, 0.42, stats, last_poll_at=last_poll_at)

        clicks = _BURST_CLICKS + (_BATCH_TAIL_CLICKS if with_batch_tail else ())
        for idx, (hold_s, gap_s) in enumerate(clicks):
            if self.stopped:
                return
            inputs.hold("attack", hold_s, restore=False)
            if self.stopped:
                return
            self._wait_and_poll_toasts(
                inputs,
                gap_s,
                stats,
                last_poll_at=last_poll_at,
                check_center_notice=(idx == len(clicks) - 1),
            )
        # Compact trailing poll window (skipped immediately when daily cap is already detected).
        if not self.stopped and not self._should_stop_on_cap(stats.get("stop_mode", "bling_cap"), stats):
            self._wait_and_poll_toasts(inputs, 0.35, stats, last_poll_at=last_poll_at)

    def _face_monsters(self, inputs: ForegroundInput, *, bearing=MONSTER_BEARING_DEG,
                       read_heading=None, tolerance=FACE_MONSTERS_TOLERANCE_DEG) -> bool:
        """Refine pixels per degree using the observed rotation after each turn."""
        ratio = CAMERA_PIXELS_PER_DEGREE
        previous = None
        for attempt in range(4):
            if self.stopped:
                return False
            if read_heading is None:
                pose = self._locate_camp()
                heading = pose.heading if pose and pose.heading_confidence >= 0.45 else None
            else:
                heading = read_heading()
            if heading is None:
                self.log("未读到可靠的镜头朝向。")
                return False
            delta = heading_difference(bearing, heading)
            if abs(delta) <= tolerance:
                return True
            if attempt == 3:
                break
            if previous is not None:
                before, sent = previous
                turned = heading_difference(heading, before)
                if abs(turned) >= 8 and turned * sent > 0:
                    ratio = max(1.5, min(40.0, sent / turned))
            pixels = max(-MAX_CAMERA_PIXELS, min(MAX_CAMERA_PIXELS, round(delta * ratio)))
            self.log(f"镜头朝向 {heading:.1f}°，转向 {bearing:.1f}°。", detail=True)
            if not relative_camera(inputs.controller, pixels, 0):
                return False
            previous = (heading, pixels)
            inputs.wait(0.18, restore=False)
        return False

    def _shadow_previous_drops(self, stats):
        self._inspect_drops_and_caps(self.capture(), stats, check_center_notice=True)
        if self._should_stop_on_cap(stats["stop_mode"], stats):
            stats["stop_reason"] = "daily_cap_reached"
            return True
        return False

    def _execute_shadow_charge(self, inputs, q_binding, charge_ms, stats, *,
                               previous_drops=False, open_calendar=False):
        if self.stopped:
            return False
        generation = inputs.generation
        attack = inputs.bindings.get("attack")
        if (attack.kind, attack.code) == (q_binding.kind, q_binding.code):
            raise NavigationError("影套加盾与攻击不能使用相同按键。")

        def check_input():
            if self.stopped or inputs.generation != generation:
                raise NavigationError("影套加盾或蓄力期间前台输入中断，已停止。")

        # Both buttons belong to the foreground input session. Keep releases on
        # this thread, using independent deadlines rather than two serial holds.
        def release_at(binding, deadline):
            check_input()
            remaining = deadline - time.monotonic()
            if remaining > 0:
                inputs.wait(remaining, restore=False)
            check_input()
            inputs._up(binding)
            return time.monotonic()

        completed = False
        try:
            inputs._down(q_binding, restore=False)
            shield_start = time.monotonic()
            shield_end = shield_start + 1.0
            check_input()
            if not self._face_monsters(inputs):
                raise NavigationError("未能对准营地怪物，取消影套蓄力。")
            check_input()
            shield_up = None
            if time.monotonic() >= shield_end:
                shield_up = release_at(q_binding, shield_end)
            # Keep synchronous drop OCR out of very short charges.
            if previous_drops and charge_ms < 1000:
                if self._shadow_previous_drops(stats):
                    return False
                previous_drops = False
            check_input()
            inputs._down(attack, restore=False)
            start = time.monotonic()
            attack_end = start + charge_ms / 1000
            if previous_drops and self._shadow_previous_drops(stats):
                return False
            if shield_up is None and shield_end <= attack_end:
                shield_up = release_at(q_binding, shield_end)
            released = release_at(attack, attack_end)
            if shield_up is None:
                shield_up = release_at(q_binding, shield_end)
            check_input()
            completed = True
        finally:
            if not completed:
                inputs.release()
        self._toast_tracker.reset()
        if self.stopped:
            return False
        sent = False
        if open_calendar:
            inputs.wait(max(0.0, 0.4 - (time.monotonic() - released)), restore=False)
            if self.stopped:
                return False
            shortcut_at = time.monotonic()
            sent = self.key("calendar", 0)
            self.log(f"影套松键后 {(shortcut_at - released) * 1000:.0f} 毫秒尝试打开日历。", detail=True)
        else:
            # No next realm at a batch boundary or on the final attack.
            inputs.wait(0.5, restore=False)
        self.log(f"影套加盾 {(shield_up - shield_start) * 1000:.0f} 毫秒，按盾后 {(start - shield_start) * 1000:.0f} 毫秒开始蓄力，"
                 f"蓄力设定 {charge_ms} 毫秒，实际 {(released - start) * 1000:.0f} 毫秒。", detail=True)
        return bool(sent and self.ui.wait_page("MaaNikki_CalendarReady", seconds=2))

    def _open_farm_plan(self, inputs, plan):
        if not self.ui.ability_page():
            raise NavigationError("未能打开能力配置页面。")
        if plan:
            actions = SimpleNamespace(rt=self, inputs=inputs, event=lambda _: None)
            helper = Ability(actions, "刷怪", "", "", "farm", "farm")
            if not helper.change_plan(plan) or not helper.plan_selected():
                raise NavigationError(f"未能切换到能力方案 {plan}。")
            return helper
        return None

    def _apply_plan(self, inputs, plan, *, shadow=False):
        helper = self._open_farm_plan(inputs, plan)

        def selected():
            return (self.ui.ability_page_visible() and (not plan or helper.plan_selected())
                    and (not shadow or shadow_staff.staff_selected(self)))

        if shadow:
            self.check_focus()
            generation = self._focus_generation
            shadow_staff.select_staff(self)
            # Never retry a save on a different plan after a focus change.
            with self.observe(fresh=True):
                if not selected():
                    raise NavigationError("保存前未能确认所选能力方案和法杖，取消保存。")
                save_box = self.ui.asset("ButtonAbilitySave", image=self.frame())
            saved = save_box and self.ui.click_box(save_box, focus_generation=generation) and self.pause(0.3)
        else:
            saved = self.ui.click_asset("ButtonAbilitySave")
        if not saved or not self.ui.wait_page(selected):
            raise NavigationError("未能保存能力配置。")
        if not self.main():
            raise NavigationError("切换能力方案后未能返回大世界。")
        if plan:
            self.log(f"已启用能力方案 {plan}（{helper.plan_label}）。")
        if shadow:
            self.log("已保存影套法杖配置。")

    def _dragon_heading(self):
        """Read the camera cone without treating a local map match as a movement target."""
        locator = self._miraland_locator()
        if locator is None:
            raise NavigationError("缺少奇迹大陆地图，无法识别镜头朝向。")
        for _ in range(5):
            if self.stopped:
                break
            frame = self.capture()
            if frame is not None and self.hit("MaaNikki_MainDetected", image=frame):
                reference = reference_frame(frame)
                locator.sync_minimap_center(frame, reference)
                heading, confidence = locator.camera_heading(reference, *self._dragon_spot.point)
                if heading is not None and confidence >= 0.45:
                    return heading
            self.pause(0.25)
        raise NavigationError("无法从小地图读取镜头方向，请确认已回到大世界并显示完整小地图。")

    def _dragon_pose(self, radius, *, bearing=None):
        spot = self._dragon_spot
        reason = "未定位到龙骨站位"
        for _ in range(5):
            if self.stopped:
                break
            pose = self._locate_camp(*spot.point, max_radius_px=radius)
            if pose is None:
                reason = f"龙骨站位未通过复核，允许偏差 {radius:g}px"
            elif pose.heading is None or pose.heading_confidence < 0.45:
                reason = "无法可靠读取龙骨镜头方向"
            elif bearing is not None and abs(heading_difference(bearing, pose.heading)) > spot.tolerance:
                reason = f"龙骨镜头方向 {pose.heading:.1f}°，目标 {bearing:.1f}°，允许偏差 {spot.tolerance:g}°"
            else:
                return pose
            self.pause(0.25)
        raise NavigationError(f"{reason}（{self._describe_pose(*spot.point)}），目标点 {spot.point}。")

    def _start_dragon_flight(self, inputs, follow_key):
        """Refill at the dock, before the route navigator starts moving."""
        self.log("已到巨森码头，先进入一次争锋赛补充大招和浮空能量。")
        refresh_monsters(self)
        # Settlement briefly shows the old world HUD before the loading screen.
        self.pause(3.0)
        deadline = time.monotonic() + 60
        notice = NetworkNoticeWatch(self, first_check=0)
        stable = 0
        while not self.stopped and time.monotonic() < deadline:
            frame = self.capture()
            if frame is not None and self.hit("MaaNikki_MainDetected", image=frame) and burst_ready(frame):
                stable += 1
                if stable >= 2:
                    break
            else:
                stable = 0
                deadline += notice.dismiss(frame)
            self.pause(0.2)
        if self.stopped:
            return
        if stable < 2:
            raise NavigationError("争锋赛返回巨森码头后未确认大招就绪，停止跑图。")

        label = _binding_label(follow_key)
        self.log(f"已确认大招就绪，按 {label} 开启浮空。")
        self._hold_binding(inputs, follow_key, 0.12)
        if self.stopped:
            return
        inputs.wait(1.0, restore=False)
        # R toggles flight. Retry recognition only, never toggle it back on a missed frame.
        for attempt in range(9):
            if self.stopped:
                return
            frame = self.capture()
            if floating_icon(frame) and self.hit("MaaNikki_MainDetected", image=frame):
                self.log("已确认白色浮空图标，沿路线前往刷怪点。")
                return
            if attempt < 8:
                inputs.wait(0.25, restore=False)
        raise NavigationError(f"按 {label} 后未识别到白色浮空图标，停止跑图。")

    def _prepare_dragon(self, inputs, navigate, setup, follow_key):
        spot = self._dragon_spot
        flew = False

        def start_flight():
            nonlocal flew
            flew = False
            setup()
            if not self.stopped:
                self._start_dragon_flight(inputs, follow_key)
                flew = not self.stopped

        if navigate and self._locate_camp(*spot.point, max_radius_px=spot.verify_radius, min_score=0.45) is None:
            self.log(f"从巨森码头前往龙骨刷怪点 {spot.point}…")
            if not self._run_approach_route(spot.route, setup=start_flight, flying=True) or not flew or self.stopped:
                raise NavigationError("巨森码头至龙骨刷怪点的浮空跑图未完成。")
            focus_game(self, inputs)
            self._dragon_pose(SKIP_ROUTE_RADIUS_PX)
        else:
            self._dragon_pose(SKIP_ROUTE_RADIUS_PX)
            setup()
        heading = spot.bearing if spot.bearing is not None else self._dragon_heading()
        return heading, flew

    def _align_dragon(self, inputs, bearing):
        if not self._face_monsters(inputs, bearing=bearing, read_heading=self._dragon_heading,
                                   tolerance=self._dragon_spot.tolerance):
            raise NavigationError("镜头未回到开刷方向，已停止龙骨攻击。")
        self._dragon_pose(SKIP_ROUTE_RADIUS_PX, bearing=bearing)

    def _face_dragon_character(self, inputs, bearing):
        # Turn the character toward the camera heading in place, without WASD.
        inputs.mouse_down(0)
        try:
            inputs.wait(0.2, restore=False)
        finally:
            if self.stopped:
                inputs.release()
            else:
                inputs.mouse_up(0)
        if self.stopped:
            return
        self._dragon_pose(SKIP_ROUTE_RADIUS_PX, bearing=bearing)

    def _wait_dragon_return(self):
        """Ignore the transient HUD between leaving the selector and map loading."""
        self.log("已退出争锋赛，等待大世界加载并确认小地图定位…", detail=True)
        deadline = time.monotonic() + 60
        # The world HUD can appear for a second before the loading screen.
        # Do not send movement, camera, or combat input during this transition.
        self.pause(3.0)
        stable = 0
        last = frame = None
        notice = NetworkNoticeWatch(self, first_check=0)
        while not self.stopped and time.monotonic() < deadline:
            frame = self.capture()
            pose = self._locate_camp(*self._dragon_spot.point, max_radius_px=SKIP_ROUTE_RADIUS_PX,
                                     frame=frame) if frame is not None else None
            if pose is None or pose.heading is None or pose.heading_confidence < 0.45:
                last = None
                stable = 0
                spent = notice.dismiss(frame)
                if spent:
                    deadline += spent
                    continue
            else:
                if last is None or math.hypot(pose.x - last.x, pose.y - last.y) > 1.0:
                    stable = 0
                stable += 1
                last = pose
                if stable >= 3:
                    self.log(f"大世界定位已稳定：{self._describe_pose(*self._dragon_spot.point)}。", detail=True)
                    return
            self.pause(0.2)
        if self.stopped:
            return
        if frame is None or not self.hit("MaaNikki_MainDetected", image=frame):
            raise NavigationError("退出争锋赛后等待 60 秒仍未确认大世界主界面，请检查读图进度。")
        raise NavigationError(f"已返回大世界，但龙骨刷怪点附近的定位或朝向未稳定（{self._describe_pose(*self._dragon_spot.point)}）。")

    def _dragon_round(self, inputs, stats, *, burst_binding: Binding | None = None,
                      follow_binding: Binding | None = None):
        just_landed = stats.pop("just_landed", False)
        # After a successful attack, open the calendar immediately. Aim again after returning.
        if not just_landed and not MAC_CAMERA_BEHAVIOR:
            self._align_dragon(inputs, stats["initial_heading"])
            if self.stopped:
                return
        self.log("正在进入奇迹之冠争锋赛刷新怪物…", detail=True)
        if just_landed:
            refresh_monsters(self, just_landed=True)
        else:
            refresh_monsters(self)
        self._wait_dragon_return()
        if self.stopped:
            return
        self._dragon_attack(inputs, stats, burst_binding, follow_binding)

    def _opening_burst_ready(self):
        consecutive = 0
        for attempt in range(4):
            if attempt:
                self.pause(0.2)
            if self.stopped:
                return False
            frame = self.capture()
            if frame is not None and burst_ready(frame) and self.hit("MaaNikki_MainDetected", image=frame):
                consecutive += 1
                if consecutive == 2:
                    self.log("已确认龙骨大招就绪。", detail=True)
                    return True
            else:
                consecutive = 0
        self.log("开场未确认大招就绪，跳过攻击，进入争锋赛刷新。")
        return False

    def _dragon_attack(self, inputs, stats, burst_binding, follow_binding):
        bearing = stats["initial_heading"]
        self._align_dragon(inputs, bearing)
        if self.stopped:
            return
        self._face_dragon_character(inputs, bearing)
        if self.stopped:
            return
        burst_key = burst_binding or parse_key("Ctrl")
        follow_key = follow_binding or parse_key("R")
        self._toast_tracker.reset()
        burst_label = _binding_label(burst_key)
        follow_label = _binding_label(follow_key)
        self.log(f"已确认龙骨镜头方向，按 {burst_label} 释放大招。", detail=True)
        burst_at = time.monotonic()
        self._hold_binding(inputs, burst_key, 0.12)
        last_poll = [0.0]
        self._follow_dragon_by_screen(inputs, stats, last_poll, follow_key, follow_label, burst_at=burst_at)

        if self.stopped or self._should_stop_on_cap(stats["stop_mode"], stats):
            return
        self._wait_dragon_landing(inputs, stats, last_poll)

    def _wait_dragon_landing(self, inputs, stats, last_poll):
        """Wait for the jump icon: the contest refuses entry while she is still falling."""
        started = time.monotonic()
        deadline = started + DRAGON_LANDING_TIMEOUT_SECONDS
        now = started
        while not self.stopped and now < deadline:
            inputs.wait(min(DRAGON_LANDING_POLL_SECONDS, deadline - now), restore=False)
            if self.stopped:
                return
            frame = self.capture()
            now = time.monotonic()
            if frame is not None and now - last_poll[0] >= _TOAST_POLL_MIN_INTERVAL_S:
                last_poll[0] = now
                self._inspect_drops_and_caps(frame, stats, check_center_notice=True)
                if self._should_stop_on_cap(stats["stop_mode"], stats):
                    return
            if frame is not None and landed(frame):
                self.log(f"已确认角色落地（用时 {now - started:.1f} 秒）。", detail=True)
                stats["just_landed"] = True
                return
            now = time.monotonic()
        if not self.stopped:
            raise NavigationError("识别「心向万灵」后 5 秒内未确认落地，已停止，未打开下一轮日历。")

    def _sample_dragon_burst(self, inputs, stats, last_poll, burst_at):
        """Leave the last part of the wait free of potentially slow drop recognition."""
        deadline = burst_at + DRAGON_FOLLOW_EARLIEST_SECONDS
        first_float = None
        while not self.stopped:
            start = time.monotonic()
            if start >= deadline:
                break
            if deadline - start <= 0.4:
                inputs.wait(deadline - start, restore=False)
                break
            frame = self.capture()
            now = time.monotonic()
            if frame is not None and not self.stopped:
                if first_float is None and floating_icon(frame):
                    first_float = now
                    self.log(f"龙骨计时：首次观察到浮空图标 {(now - burst_at) * 1000:.0f} ms。", detail=True)
                if now - last_poll[0] >= _TOAST_POLL_MIN_INTERVAL_S:
                    last_poll[0] = now
                    self._inspect_drops_and_caps(frame, stats, check_center_notice=True)
            delay = min(deadline, start + 0.05) - time.monotonic()
            if delay > 0 and not self.stopped:
                inputs.wait(delay, restore=False)
        # An animation can hide the HUD during the final 400 ms.
        frame = None if self.stopped else self.capture()
        return bool(frame is not None and not self.stopped and self.hit("MaaNikki_MainDetected", image=frame))

    def _follow_dragon_by_screen(self, inputs, stats, last_poll, follow_key, follow_label, *, burst_at=None):
        """Check the banner through the full observation window before repeating R."""
        if burst_at is None:
            burst_at = time.monotonic()
        hud = self._sample_dragon_burst(inputs, stats, last_poll, burst_at)
        notice = NetworkNoticeWatch(self)
        deadline = time.monotonic() + DRAGON_BURST_HUD_TIMEOUT_SECONDS
        presses = 0
        observe_until = 0.0
        while not self.stopped:
            now = time.monotonic()
            if presses and now >= deadline:
                raise NavigationError(
                    f"按 {follow_label} 后 12 秒内未检测到右上角「心向万灵」，已停止，未打开下一轮日历。")
            if hud or (not presses and now >= deadline):
                pressed_at = now
                self._hold_binding(inputs, follow_key, 0.12)
                observe_until = time.monotonic() + DRAGON_FOLLOW_OBSERVE_SECONDS
                hud = False
                presses += 1
                if presses == 1:
                    deadline = pressed_at + DRAGON_SPIRIT_TIMEOUT_SECONDS
                self.log(f"龙骨计时：大招后 {(pressed_at - burst_at) * 1000:.0f} ms，第 {presses} 次"
                         f"按 {follow_label}，等待右上角「心向万灵」。", detail=True)
                if self.stopped or self._should_stop_on_cap(stats["stop_mode"], stats):
                    return

            capture_started = time.monotonic()
            frame = self.capture()
            now = time.monotonic()
            confirmed = presses and frame is not None and spirit_visible(self, frame)
            checked_at = time.monotonic()
            # Reserve the observation window for banner OCR. Sample once more at its boundary.
            if not confirmed and capture_started < observe_until:
                delay = min(observe_until, capture_started + DRAGON_FOLLOW_POLL_SECONDS) - checked_at
                if delay > 0 and not self.stopped:
                    inputs.wait(delay, restore=False)
                continue
            if frame is not None and now - last_poll[0] >= _TOAST_POLL_MIN_INTERVAL_S:
                last_poll[0] = now
                self._inspect_drops_and_caps(frame, stats, check_center_notice=True)
            if self.stopped or (presses and self._should_stop_on_cap(stats["stop_mode"], stats)):
                return
            if confirmed:
                self.log(f"龙骨计时：从大招按下到识别「心向万灵」{(checked_at - burst_at) * 1000:.0f} ms，"
                         f"距最后按下 {follow_label} {(checked_at - pressed_at) * 1000:.0f} ms，"
                         f"收尾键共按 {presses} 次。", detail=True)
                return
            hud = frame is not None and bool(self.hit("MaaNikki_MainDetected", image=frame))
            if not hud:
                deadline += notice.dismiss(frame)
                if not self.stopped:
                    inputs.wait(DRAGON_FOLLOW_POLL_SECONDS, restore=False)

    def _run_batch_reset(
        self,
        inputs: ForegroundInput,
        *,
        q_binding: Binding,
    ) -> None:
        """Walk to the camp reset anchor, press Q, and return to the combat anchor."""
        self.log("本批刷怪完成，回退至营地后点按 Q 并回正站位…", detail=True)
        reached_reset = self._nudge_to_point(inputs, CAMP_RESET_X, CAMP_RESET_Y, arrive_radius_px=2.2, max_steps=8)
        if self.stopped:
            return
        if not reached_reset:
            self.log("未能移动到营地回退点，跳过本次按 Q，下一轮将自动校准站位。", detail=True)
            return
        self._hold_binding(inputs, q_binding, 0.11)
        inputs.wait(0.35, restore=False)
        if self.stopped:
            return
        self._nudge_to_point(inputs, CAMP_FIGHT_X, CAMP_FIGHT_Y, arrive_radius_px=ANCHOR_ARRIVE_RADIUS_PX, max_steps=8)

    def _recover_camp_position(
        self,
        inputs: ForegroundInput,
        *,
        route_name: str,
        navigate: bool,
        stats: dict,
    ) -> bool:
        """Ensure Nikki is standing near CAMP_FIGHT; re-run approach route on revive or large drift."""
        if not self.main():
            return False
        revived = bool(self.ui.revived)
        pose = self._locate_camp(max_radius_px=CAMP_VERIFY_RADIUS_PX)
        if not revived and pose is not None:
            dist = math.hypot(CAMP_FIGHT_X - pose.x, CAMP_FIGHT_Y - pose.y)
            if dist <= DRIFT_REPOSITION_RADIUS_PX:
                return True
            self.log(f"检测到站位偏移 {dist:.1f}px，正在微调回正至刷怪点…", detail=True)
            if self._nudge_to_point(inputs, CAMP_FIGHT_X, CAMP_FIGHT_Y):
                return True

        if not navigate:
            self.log("角色已偏离巨森码头刷怪营地，且未启用自动传送前往，任务停止。")
            return False
        if stats["revive_recoveries"] >= MAX_REVIVE_RECOVERIES:
            self.log(f"自动重跑返回营地次数已达上限（{MAX_REVIVE_RECOVERIES} 次），任务停止。")
            return False
        stats["revive_recoveries"] += 1
        reason = "角色倒下复活" if revived else "角色偏离营地较远"
        self.log(f"检测到{reason}，正在重新从「巨森码头」跑回刷怪营地（第 {stats['revive_recoveries']}/{MAX_REVIVE_RECOVERIES} 次）…")
        nav_ok = self._run_approach_route(route_name)
        focus_game(self, inputs)
        if self.stopped:
            return False
        pose = self._locate_camp(max_radius_px=POST_ROUTE_RADIUS_PX)
        if not nav_ok and pose is None:
            return False
        if pose is not None and math.hypot(CAMP_FIGHT_X - pose.x, CAMP_FIGHT_Y - pose.y) > ANCHOR_ARRIVE_RADIUS_PX:
            self._nudge_to_point(inputs, CAMP_FIGHT_X, CAMP_FIGHT_Y)
        return self._locate_camp(max_radius_px=POST_ROUTE_RADIUS_PX) is not None

    def _log_summary(self, stats: dict, started_at: float) -> None:
        elapsed = max(0.0, time.monotonic() - started_at)
        mins, secs = divmod(int(elapsed), 60)
        rounds = int(stats["completed_rounds"])
        parts = [f"共完成 {rounds} 轮刷怪", f"耗时 {mins} 分 {secs} 秒"]
        bling_gain = self._effective_bling_gain(stats)
        if bling_gain > 0:
            parts.append(f"噗灵 +{bling_gain:,}")
        if stats["bling_capped"]:
            parts.append("已触发噗灵每日上限")
        if stats["thread_capped"]:
            parts.append("已触发纯真丝线每日上限")
        if stats["generic_capped"]:
            parts.append("已触发每日获取上限")
        self.log("巨森码头刷怪结束：" + "，".join(parts) + "。")

    def run(self, settings: dict) -> bool:
        try:
            max_rounds = max(1, min(600, int(settings.get("rounds", 300))))
        except (TypeError, ValueError):
            max_rounds = 300
        try:
            batch_size = max(1, min(50, int(settings.get("batch_size", 10))))
        except (TypeError, ValueError):
            batch_size = 10
        stop_mode = str(settings.get("stop_mode") or "bling_cap").strip()
        if stop_mode not in {"bling_cap", "both_cap", "rounds_only"}:
            stop_mode = "bling_cap"
        suit = settings.get("suit", "goddess")
        plan = settings.get("ability_plan", 0)
        if suit not in ("goddess", "dragonbone", "shadow") or type(plan) is not int or plan not in (0, *VALID_ABILITY_PLANS):
            self.log("刷怪套装或能力方案设置无效。")
            return False
        shadow = suit == "shadow"
        charge_ms = settings.get("charge_ms", 2500)
        if shadow and (type(charge_ms) is not int or not 100 <= charge_ms <= 8000):
            self.log("影套蓄力时长应为 100 至 8000 之间的整数毫秒。")
            return False
        dragon = suit == "dragonbone"
        navigate = bool(settings.get("navigate", True))
        dragon_burst_binding = None
        dragon_follow_binding = None
        if dragon:
            spot_name = settings.get("dragon_spot", "recorded")
            if not isinstance(spot_name, str) or spot_name not in DRAGON_SPOTS:
                self.log("龙骨刷怪点设置无效。")
                return False
            self._dragon_spot = DRAGON_SPOTS[spot_name]
            route_name = self._dragon_spot.route
            raw_burst = str(settings.get("burst_key") or "Ctrl").strip()
            try:
                dragon_burst_binding = parse_key(raw_burst)
            except ValueError as error:
                self.log(f"龙骨大招按键设置无效（{raw_burst}）：{error}")
                return False
            raw_follow = str(settings.get("dragon_r_key") or "").strip()
            if raw_follow:
                try:
                    dragon_follow_binding = parse_key(raw_follow)
                except ValueError as error:
                    self.log(f"龙骨收尾按键设置无效（{raw_follow}）：{error}")
                    return False
            else:
                configured = self.game_keys.get("sub_ability") if self.game_keys is not None else None
                dragon_follow_binding = configured if isinstance(configured, Binding) else parse_key("R")
        else:
            route_name = str(settings.get("route") or DEFAULT_ROUTE).strip()
            raw_skill = str(settings.get("skill_key") or "E").strip()
            try:
                skill_binding = parse_key(raw_skill)
            except ValueError as error:
                self.log(f"战技按键设置无效（{raw_skill}）：{error}")
                return False
            raw_q = str(settings.get("q_key") or "").strip()
            try:
                q_binding = parse_key(raw_q) if raw_q else self.game_keys.get("falling")
            except ValueError as error:
                self.log(f"Q 技能按键设置无效（{raw_q}）：{error}")
                return False

        if not inputs_allowed():
            self.log("巨森码头刷怪需要前台输入，请确认当前连接使用前台输入模式（Seize）。")
            return False

        stats = {
            "suit": suit,
            "ability_plan": plan,
            "stop_mode": stop_mode,
            "completed_rounds": 0,
            "failed_realm_cycles": 0,
            "revive_recoveries": 0,
            "bling_capped": False,
            "thread_capped": False,
            "exp_capped": False,
            "generic_capped": False,
            "observed_bling_toasts": 0,
            "observed_bling_sum": 0,
            "observed_thread_toasts": 0,
            "observed_thread_sum": 0,
            "observed_items": {},
            "bling_start": None,
            "last_bling_balance": None,
            "last_bling_read_round": 0,
            "measured_bling_gain": 0,
            "bling_toasts_since_read": 0,
            "stop_reason": "completed",
        }
        run_stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        report_upsert_key = f"jusen_dock_farm:{run_stamp}"
        report_day = game_day().isoformat()
        post_cap_bling_synced = False
        started_at = time.monotonic()
        fg_inputs: ForegroundInput | None = None
        previous_inputs = self.navigation_inputs
        fg_scope = (
            self.foreground_task("巨森码头刷怪需要前台执行战斗攻击")
            if self.background_mode()
            else nullcontext()
        )

        try:
            self.game_keys.movement()
            with fg_scope, ExitStack() as cleanup:
                fg_inputs = ForegroundInput(self.controller, lambda: self.stopped, bindings=self.game_keys)
                self.navigation_inputs = fg_inputs
                focus_game(self, fg_inputs)

                if not self.main():
                    stats["stop_reason"] = "main_unavailable"
                    self.log("未能确认大世界主界面，无法开始巨森码头刷怪。")
                    return False

                if self._initial_caps(stop_mode, stats):
                    stats["stop_reason"] = "daily_cap_reached"
                    self.log("开始刷怪前已确认今日奖励达到设定上限，结束任务。")
                    return not self.stopped
                if self.stopped:
                    stats["stop_reason"] = "stopped"
                    return False

                prepared = False

                def setup():
                    nonlocal prepared
                    if prepared:
                        return
                    self.invalidate_frame()
                    if self.stopped or not self.main():
                        raise NavigationError("未能确认主界面，无法准备刷怪。")
                    self.log("正在检查初始噗灵余额及刷怪套装…")
                    self._sync_bling_balance(stats, stage="初始")
                    if self.stopped:
                        raise NavigationError("刷怪准备已中断。")
                    if dragon:
                        animation = DragonAnimation(self, fg_inputs, plan)

                        def restore_animation(exc_type, exc, traceback):
                            try:
                                animation.restore()
                            except Exception as error:
                                if exc_type is None:
                                    raise
                                self.log(f"龙骨演出恢复失败，已保留记录：{error}")

                        cleanup.push(restore_animation)
                        animation.prepare()
                    elif shadow:
                        self._apply_plan(fg_inputs, plan, shadow=True)
                    elif plan:
                        self._apply_plan(fg_inputs, plan)
                    if self.stopped or not self.main():
                        raise NavigationError("刷怪准备后未能返回大世界，停止跑图。")
                    # Only after teleport and saving the staff, before walking into combat.
                    if shadow:
                        shadow_staff.ensure_element(self, fg_inputs, skill_binding)
                        if self.stopped:
                            raise NavigationError("影套属性检查中断，停止跑图。")
                    prepared = True

                if shadow:
                    stats["charge_ms"] = charge_ms

                clear_on_arrival = False
                if dragon:
                    stats["initial_heading"], flew = self._prepare_dragon(
                        fg_inputs, navigate, setup, dragon_follow_binding)
                    label = "神女营地" if spot_name == "camp" else "录制点位"
                    self.log(f"龙骨已到达{label}，攻击方向 {stats['initial_heading']:.1f}°。")
                    self.log(f"开场攻击不计入轮数，之后最多进行 {max_rounds} 轮争锋赛刷怪。", live=True)
                    if not self.stopped and (flew or self._opening_burst_ready()):
                        self._dragon_attack(fg_inputs, stats, dragon_burst_binding, dragon_follow_binding)
                        if not self.stopped and self._should_stop_on_cap(stop_mode, stats):
                            stats["stop_reason"] = "daily_cap_reached"
                            self.log("开场攻击已达到今日获取上限，自动结束。")
                else:
                    # Step 1: Reach the Jusen Dock camp (or verify player is already there).
                    already_at_camp = self._locate_camp(max_radius_px=SKIP_ROUTE_RADIUS_PX) is not None
                    if navigate:
                        if already_at_camp:
                            setup()
                            self.log("检测到已位于巨森码头刷怪营地，直接开始循环刷怪。")
                            self._nudge_to_point(fg_inputs, CAMP_FIGHT_X, CAMP_FIGHT_Y)
                        else:
                            self.log(f"当前不在巨森码头刷怪点（{self._describe_pose()}），准备跑图前往。", detail=True)
                            nav_ok = self._run_approach_route(route_name, setup=setup)
                            focus_game(self, fg_inputs)
                            if self.stopped:
                                stats["stop_reason"] = "stopped"
                                return False
                            pose = self._locate_camp(max_radius_px=POST_ROUTE_RADIUS_PX)
                            if not prepared or (not nav_ok and pose is None):
                                stats["stop_reason"] = "navigation_failed"
                                self.log("前往巨森码头刷怪营地失败，任务停止。")
                                return False
                            if pose is None:
                                stats["stop_reason"] = "post_route_not_at_camp"
                                self.log(f"路线结束但未确认抵达巨森码头刷怪点（{self._describe_pose()}），任务停止。")
                                return False
                            if math.hypot(CAMP_FIGHT_X - pose.x, CAMP_FIGHT_Y - pose.y) > ANCHOR_ARRIVE_RADIUS_PX:
                                self._nudge_to_point(fg_inputs, CAMP_FIGHT_X, CAMP_FIGHT_Y)
                            clear_on_arrival = True
                    else:
                        pose = self._locate_camp(max_radius_px=MANUAL_START_RADIUS_PX)
                        if pose is None:
                            stats["stop_reason"] = "not_near_camp"
                            self.log(
                                "未检测到角色位于巨森码头刷怪营地附近，已停止任务；"
                                "请将「起点方式」改为自动传送并前往营地，或手动走到营地后再试。"
                            )
                            return False
                        setup()
                        if math.hypot(CAMP_FIGHT_X - pose.x, CAMP_FIGHT_Y - pose.y) > ANCHOR_ARRIVE_RADIUS_PX:
                            self._nudge_to_point(fg_inputs, CAMP_FIGHT_X, CAMP_FIGHT_Y)

                    strategy = f"影套法杖蓄力 {charge_ms} 毫秒" if shadow else "需已装备神女套装「生于无瑕」"
                    self.log(
                        f"开始巨森码头刷怪（{strategy}；目标最多 {max_rounds} 轮，"
                        f"每 {batch_size} 轮回退按 Q 并回正站位）…",
                        live=True,
                    )

                consecutive_realm_failures = 0
                shadow_calendar_ready = False
                last_progress_round = 0
                while stats["completed_rounds"] < max_rounds and stats["stop_reason"] != "daily_cap_reached":
                    if self.stopped:
                        stats["stop_reason"] = "stopped"
                        break

                    next_round = stats["completed_rounds"] + 1
                    if next_round != last_progress_round and (
                        next_round == 1 or next_round % 5 == 0 or next_round == max_rounds
                    ):
                        last_progress_round = next_round
                        self.log(
                            f"巨森码头刷怪进度：第 {next_round}/{max_rounds} 轮"
                            f"（已完成 {stats['completed_rounds']} 轮）…",
                            live=True,
                        )

                    is_batch_end = (next_round % batch_size == 0) and (next_round < max_rounds)
                    if dragon:
                        self._dragon_round(
                            fg_inputs,
                            stats,
                            burst_binding=dragon_burst_binding,
                            follow_binding=dragon_follow_binding,
                        )
                    else:
                        if not shadow_calendar_ready and not self._recover_camp_position(
                            fg_inputs,
                            route_name=route_name,
                            navigate=navigate,
                            stats=stats,
                        ):
                            stats["stop_reason"] = "stopped" if self.stopped else "camp_position_lost"
                            return False

                        shadow_calendar_ready = False
                        if clear_on_arrival:
                            clear_on_arrival = False
                            self.log("已跑到营地，第 1 轮直接清怪，跳过幻境刷新。", live=True)
                        else:
                            enter_state = self._enter_jihua_realm()
                            if enter_state == "stopped":
                                stats["stop_reason"] = "stopped"
                                break
                            if enter_state == "map_redirect":
                                stats["stop_reason"] = "map_redirect"
                                self.log("前往素材激化幻境时跳转到大地图（当前可能不在奇迹大陆），任务停止。")
                                return False
                            if enter_state != "entered":
                                consecutive_realm_failures += 1
                                stats["failed_realm_cycles"] += 1
                                if enter_state == "not_loaded":
                                    self.log(
                                        f"点击前往后未触发进入素材激化幻境读图"
                                        f"（连续 {consecutive_realm_failures}/{MAX_CONSECUTIVE_REALM_FAILURES} 次），准备重试。"
                                    )
                                else:
                                    self.log(
                                        f"进入素材激化幻境失败（连续 {consecutive_realm_failures}/{MAX_CONSECUTIVE_REALM_FAILURES} 次）。"
                                    )
                                if consecutive_realm_failures >= MAX_CONSECUTIVE_REALM_FAILURES:
                                    stats["stop_reason"] = "realm_enter_failed"
                                    return False
                                if enter_state == "realm_blocked":
                                    self._recover_blocked_realm_entry(
                                        fg_inputs,
                                        route_name=route_name,
                                        navigate=navigate,
                                        stats=stats,
                                        attempt_num=consecutive_realm_failures,
                                    )
                                else:
                                    self.main()
                                    self.pause(1.0)
                                continue

                            if not self._exit_jihua_to_camp(fg_inputs):
                                if self.stopped:
                                    stats["stop_reason"] = "stopped"
                                    break
                                consecutive_realm_failures += 1
                                stats["failed_realm_cycles"] += 1
                                self.diagnostic("jusen_dock_exit_failed", "退出素材激化幻境后未能确认回到巨森码头营地")
                                self.log(
                                    f"退出素材激化幻境后未确认回到营地（连续 {consecutive_realm_failures}/{MAX_CONSECUTIVE_REALM_FAILURES} 次）。"
                                )
                                if consecutive_realm_failures >= MAX_CONSECUTIVE_REALM_FAILURES:
                                    stats["stop_reason"] = "realm_exit_failed"
                                    return False
                                continue

                        consecutive_realm_failures = 0
                        if shadow:
                            shadow_calendar_ready = self._execute_shadow_charge(
                                fg_inputs, q_binding, charge_ms, stats,
                                previous_drops=stats["completed_rounds"] % batch_size != 0,
                                open_calendar=not is_batch_end and next_round < max_rounds,
                            )
                            if stats["stop_reason"] == "daily_cap_reached":
                                self.log("上一轮已达到今日获取上限，停止影套刷怪。")
                                break
                            if not self.stopped and (is_batch_end or next_round == max_rounds):
                                # No immediate realm cycle before reset or settlement.
                                self._inspect_drops_and_caps(self.capture(), stats, check_center_notice=True)
                        else:
                            self._execute_combat_burst(
                                fg_inputs,
                                skill_binding=skill_binding,
                                with_batch_tail=is_batch_end,
                                stats=stats,
                            )
                    if self.stopped:
                        stats["stop_reason"] = "stopped"
                        break

                    stats["completed_rounds"] += 1
                    if stats["completed_rounds"] == 1:
                        self._flush_adventure_report(
                            stats,
                            upsert_key=report_upsert_key,
                            report_day=report_day,
                            final=False,
                        )

                    if self._should_stop_on_cap(stop_mode, stats):
                        stats["stop_reason"] = "daily_cap_reached"
                        self.log(
                            f"检测到今日获取已达上限（已完成 {stats['completed_rounds']} 轮），自动结束。"
                        )
                        break

                    if is_batch_end:
                        if not dragon:
                            self._run_batch_reset(fg_inputs, q_binding=q_binding)
                        if not self.stopped and not post_cap_bling_synced:
                            self._sync_bling_balance(stats, stage=f"第 {stats['completed_rounds']} 轮")
                            if stats["bling_capped"]:
                                post_cap_bling_synced = True
                        self._flush_adventure_report(
                            stats,
                            upsert_key=report_upsert_key,
                            report_day=report_day,
                            final=False,
                        )

                if (
                    not self.stopped
                    and stats["completed_rounds"] > int(stats.get("last_bling_read_round") or 0)
                    and not post_cap_bling_synced
                ):
                    self._sync_bling_balance(stats, stage="结束")
                self._log_summary(stats, started_at)
                return not self.stopped
        except (NavigationError, GameWindowClosed, OSError, RuntimeError, ValueError, cv2.error) as error:
            if self.stopped and not isinstance(error, GameWindowClosed):
                stats["stop_reason"] = "stopped"
            else:
                stats["stop_reason"] = f"error:{error}"
                self.log(f"巨森码头刷怪停止：{error}")
            return False
        finally:
            self._locator = None
            self.navigation_inputs = previous_inputs
            if fg_inputs is not None:
                try:
                    fg_inputs.release()
                except Exception:
                    pass
            try:
                folder = logs_dir(ROOT) / "jusen_dock_farm"
                folder.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                write_json(folder / f"{stamp}.json", {
                    **stats,
                    "bling_gain": self._effective_bling_gain(stats),
                    "target_rounds": max_rounds,
                    "batch_size": batch_size,
                    "navigate": navigate,
                    "route": route_name,
                })
                self._flush_adventure_report(
                    stats,
                    upsert_key=report_upsert_key,
                    report_day=report_day,
                    final=True,
                )
            except Exception:
                pass
