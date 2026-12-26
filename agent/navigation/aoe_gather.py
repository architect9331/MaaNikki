"""Multi-suit range-gathering execution controller for open-world collection routes.

Supports Tier 1 range-gathering abilities alongside Gingerbread Man:
- ``firefly_elf`` (森之涟 · 芳间巡游): 15m 2D instant plant AOE collect + optional
  daily plant re-mature (``ability_derive_1``) for 2x yield on dense clusters.
- ``clean_animal`` (仙踪绮遇 · 洁净魔法·动物清洁): 26.5m instant animal AOE groom
  with convenient cast-on-move support.
- ``catch_insect`` (栖骨生花 · 璨花捕影·捕虫): 40m cube instant insect AOE catch
  (1.5s simplified animation, zero escape, no vertical limit).
- ``forest_light_harvest`` (花影心期 · 栖林沐光 聚虫收网): harvests up to 6 trailing
  butterfly containers (30 insects max) using either 栖骨生花 (1 cast) or basic
  insect net (spaced swings), and guards against teleport wipe before leaving a route.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from task_control import task_time as time

from .models import NavigationError
from .startup_abilities import (
    GROUPS,
    _configure_wheel_groups,
    _parse_plan,
    _select_equipped_group,
    ensure_persistent_abilities,
    hud_ability_matches,
)

AOE_POINT_ABILITIES = frozenset({
    "firefly_elf",
    "clean_animal",
    "catch_insect",
    "forest_light_harvest",
})

# Verified ability timings from v3.0.17 Blueprint CDOs & AnimSequences:
FIREFLY_COLLECT_CD = 1.15       # CollectCD = 1.0s + 0.15s input margin
FIREFLY_RESET_CD = 5.15         # ResetCD = 5.0s + 0.15s input margin
FIREFLY_BLOOM_FIRST_WAIT = 7.6  # First regrow plays full bloom animation (~7.5s)
FIREFLY_BLOOM_FAST_WAIT = 4.5   # Subsequent regrows within 180s use simplified anim (~4.2s)
CLEAN_ANIMAL_CD = 5.0           # Upper-body move cast 4.7s / standard 5.6s
CATCH_INSECT_CD = 1.65          # Simplified BoneBloom anim 1.50s + margin
BASIC_NET_SWING_INTERVAL = 0.95 # Interval between basic net swings on butterfly containers

ABILITY_TO_WHEEL_GROUP = {
    "firefly_elf": "firefly_elf",
    "clean_animal": "clean_animal",
    "catch_insect": "catch_insect",
    "forest_light_harvest": "catch_insect",
}

ABILITY_LABELS = {
    "firefly_elf": "芳间巡游（植物范围采）",
    "clean_animal": "洁净魔法（动物范围清）",
    "catch_insect": "璨花捕影（昆虫范围捕）",
    "forest_light_harvest": "栖林沐光·蝶影收网",
}


@dataclass(frozen=True)
class RouteAoeRequirements:
    gather_profile: str
    uses_gingerbread: bool
    uses_forest_light: bool
    active_groups: tuple[str, ...]
    has_aoe_points: bool


def inspect_route_requirements(route_doc: dict | None) -> RouteAoeRequirements:
    """Inspect a route document to determine which abilities must be prepared."""
    doc = route_doc if isinstance(route_doc, dict) else {}
    profile = str(doc.get("gather_profile") or "").strip().lower()
    points = doc.get("points") if isinstance(doc.get("points"), list) else []

    aoe_abilities: list[str] = []
    for pt in points:
        if not isinstance(pt, dict) or pt.get("action") != "aoe_gather":
            continue
        params = pt.get("params") if isinstance(pt.get("params"), dict) else {}
        ab = str(params.get("ability") or "").strip()
        if ab in AOE_POINT_ABILITIES:
            aoe_abilities.append(ab)

    has_aoe_points = bool(aoe_abilities)
    uses_forest_light = (
        profile.startswith("forest_light")
        or any(ab == "forest_light_harvest" for ab in aoe_abilities)
    )
    active_groups: list[str] = []
    for ab in aoe_abilities:
        grp = ABILITY_TO_WHEEL_GROUP.get(ab)
        if grp and grp not in active_groups:
            active_groups.append(grp)
    if uses_forest_light and "catch_insect" not in active_groups:
        active_groups.append("catch_insect")

    uses_gingerbread = (
        profile == "gingerbread"
        or (not profile and not has_aoe_points and not uses_forest_light)
    )
    return RouteAoeRequirements(
        gather_profile=profile or ("gingerbread" if uses_gingerbread else "aoe"),
        uses_gingerbread=uses_gingerbread,
        uses_forest_light=uses_forest_light,
        active_groups=tuple(active_groups),
        has_aoe_points=has_aoe_points,
    )


def validate_aoe_params(params: dict | None) -> str | None:
    """Validate ``aoe_gather`` point params; return an error message or None if valid."""
    if not isinstance(params, dict):
        return "范围采集点位参数格式无效。"
    ability = params.get("ability")
    if not isinstance(ability, str) or ability not in AOE_POINT_ABILITIES:
        return "范围采集点位未指定有效的能力类型。"
    regrow = params.get("regrow", False)
    if not isinstance(regrow, bool):
        return "范围采集点位的二次催熟参数必须为布尔值。"
    swings = params.get("swings", 1)
    if type(swings) is not int or not 1 <= swings <= 12:
        return "范围采集点位的收网次数须为 1–12 的整数。"
    wait_s = params.get("wait_s")
    if wait_s is not None and (type(wait_s) not in (int, float) or not 0.0 <= float(wait_s) <= 30.0):
        return "范围采集点位的等待时长须为 0–30 秒。"
    return None


class AoeGatherController:
    """Manages wheel slots, cooldowns, toast pickup counting, and harvest guards."""

    def __init__(self, runtime, inputs, event, settings: dict | None = None):
        self.rt = runtime
        self.inputs = inputs
        self.event = event
        self.settings: dict[str, Any] = dict(settings or {})
        self.gather_profile: str = ""
        self.slot_by_group: dict[str, int] = {}
        self.last_cast_at: dict[str, float] = {}
        self.last_regrow_at: float = 0.0
        self.first_bloom_done: bool = False
        self.forest_light_active: bool = False
        self.dirty_butterfly_bag: bool = False
        self.casts: int = 0
        self.regrow_casts: int = 0
        self.harvest_stops: int = 0
        self.total_picked: int = 0
        self.picked_by_name: dict[str, int] = {}
        self.waypoint_logs: list[dict] = []

    def _ability_plan(self) -> int:
        raw = self.settings.get("aoe_ability_plan", self.settings.get("gingerbread_ability_plan", 3))
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return 3
        return _parse_plan(raw, fallback=0)

    def prepare(self, route_doc: dict, actions=None) -> RouteAoeRequirements:
        """Configure and verify the abilities needed for ``route_doc`` before walking."""
        reqs = inspect_route_requirements(route_doc)
        self.gather_profile = reqs.gather_profile

        if reqs.uses_gingerbread:
            if self.settings.get("gingerbread_summon", True):
                from .gingerbread_companion import ensure_companion
                if hasattr(self.rt, "phase"):
                    self.rt.phase("gingerbread_companion", "正在确认小姜饼人随行。")
                ensure_companion(
                    self.rt,
                    self.inputs,
                    self.event,
                    self.settings.get("gingerbread_ability_plan", 3),
                    actions=actions,
                )
            return reqs

        auto_setup = self.settings.get("aoe_auto_setup", True)
        plan = self._ability_plan()

        if reqs.uses_forest_light:
            if auto_setup:
                if hasattr(self.rt, "phase"):
                    self.rt.phase("aoe_forest_light", "正在确认「栖林沐光」聚虫能力已开启。")
                ensure_persistent_abilities(
                    self.rt,
                    {"abilities": {"forest_light": True}, "ability_plan": plan},
                )
            self.forest_light_active = True
            self.dirty_butterfly_bag = True

        if reqs.active_groups and auto_setup:
            if hasattr(self.rt, "phase"):
                labels = "、".join(GROUPS[k].label for k in reqs.active_groups)
                self.rt.phase("aoe_ability_setup", f"正在配置范围采集能力：{labels}。")
            groups = [GROUPS[k] for k in reqs.active_groups]
            slots = _configure_wheel_groups(self.rt, self.inputs, self.event, groups, plan)
            self.slot_by_group.update(slots)
            missing = [GROUPS[k] for k in reqs.active_groups if k not in self.slot_by_group]
            if missing:
                names = "、".join(f"「{g.label}」（{g.suit}）" for g in missing)
                raise NavigationError(f"当前账号未识别到本路线所需的范围采集能力：{names}，已停止本条路线。")
            primary_key = reqs.active_groups[0]
            _select_equipped_group(self.rt, GROUPS[primary_key], self.slot_by_group[primary_key], self.event)

        if actions is not None and getattr(actions, "gb_toast_reader", None) is not None:
            expected = list(getattr(actions, "count_materials", ()) or ())
            doc_mats = route_doc.get("count_materials") if isinstance(route_doc, dict) else None
            if isinstance(doc_mats, list):
                for nm in doc_mats:
                    if isinstance(nm, str) and nm.strip() and nm not in expected:
                        expected.append(nm)
            if expected:
                actions.gb_toast_reader.set_expected_names(expected)
            actions.gb_toast_reader.reset_baseline()

        return reqs

    def _ensure_group_equipped(self, group_key: str) -> None:
        group = GROUPS[group_key]
        if hud_ability_matches(self.rt, group, self.rt.capture()):
            return
        slot = self.slot_by_group.get(group_key)
        if slot is None:
            # Standalone execution (e.g. Route Studio trial without OpenWorldCollectRun.prepare_route)
            slots = _configure_wheel_groups(self.rt, self.inputs, self.event, [group], self._ability_plan())
            self.slot_by_group.update(slots)
            slot = self.slot_by_group.get(group_key)
            if slot is None:
                raise NavigationError(f"未能识别到「{group.label}」（{group.suit}）能力图标，无法执行范围采集。")
        _select_equipped_group(self.rt, group, slot, self.event)

    def _wait_cooldown(self, key: str, min_interval: float, *, ref_time: float | None = None) -> None:
        last = self.last_cast_at.get(key, 0.0) if ref_time is None else ref_time
        if last <= 0.0:
            return
        rem = min_interval - (time.monotonic() - last)
        if rem > 0.02:
            self.inputs.wait(rem)

    def _poll_toasts(self, actions, duration_s: float, *, poll_interval: float = 0.22) -> list[tuple[str, int]]:
        """Poll left-side material toasts during/after a cast to count harvested materials."""
        picked: list[tuple[str, int]] = []
        reader = getattr(actions, "gb_toast_reader", None) if actions is not None else None
        deadline = time.monotonic() + max(0.0, duration_s)
        while not self.rt.stopped:
            self.inputs.check()
            if reader is not None:
                new_mats, _ = reader.poll()
                for obs in new_mats:
                    self.total_picked += obs.amount
                    self.picked_by_name[obs.name] = self.picked_by_name.get(obs.name, 0) + obs.amount
                    picked.append((obs.name, obs.amount))
                    if actions is not None:
                        actions.count += obs.amount
                    self.event({
                        "type": "aoe_pickup",
                        "ability": self.gather_profile,
                        "material": obs.name,
                        "amount": obs.amount,
                        "total": self.total_picked,
                    })
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            self.inputs.wait(min(poll_interval, rem))
        return picked

    def execute_point(self, point, actions) -> bool:
        """Execute one ``aoe_gather`` route waypoint."""
        params = point.params if isinstance(point.params, dict) else {}
        ability = str(params.get("ability") or "").strip()
        if ability not in AOE_POINT_ABILITIES:
            raise NavigationError(f"不支持的范围采集动作类型：{ability}")

        group_key = ABILITY_TO_WHEEL_GROUP[ability]
        self._ensure_group_equipped(group_key)
        started = time.monotonic()
        picked_here: list[tuple[str, int]] = []

        if ability == "firefly_elf":
            self._wait_cooldown("firefly_elf", FIREFLY_COLLECT_CD)
            self.inputs.hold("ability_use", 0.15)
            self.last_cast_at["firefly_elf"] = time.monotonic()
            self.casts += 1
            first_wait = float(params.get("wait_s") or 1.35)
            picked_here.extend(self._poll_toasts(actions, first_wait))

            want_regrow = bool(params.get("regrow", False)) and bool(self.settings.get("firefly_regrow", True))
            if want_regrow and not self.rt.stopped:
                self._wait_cooldown("firefly_regrow", FIREFLY_RESET_CD, ref_time=self.last_regrow_at)
                self.inputs.hold("ability_derive_1", 0.15)
                self.last_regrow_at = time.monotonic()
                self.regrow_casts += 1
                bloom_wait = FIREFLY_BLOOM_FAST_WAIT if self.first_bloom_done else FIREFLY_BLOOM_FIRST_WAIT
                self.first_bloom_done = True
                picked_here.extend(self._poll_toasts(actions, bloom_wait, poll_interval=0.35))
                if not self.rt.stopped:
                    self._wait_cooldown("firefly_elf", FIREFLY_COLLECT_CD)
                    self.inputs.hold("ability_use", 0.15)
                    self.last_cast_at["firefly_elf"] = time.monotonic()
                    self.casts += 1
                    picked_here.extend(self._poll_toasts(actions, 1.55))

        elif ability == "clean_animal":
            self._wait_cooldown("clean_animal", CLEAN_ANIMAL_CD)
            self.inputs.hold("ability_use", 0.15)
            self.last_cast_at["clean_animal"] = time.monotonic()
            self.casts += 1
            wait_s = float(params.get("wait_s") if params.get("wait_s") is not None else 0.9)
            picked_here.extend(self._poll_toasts(actions, wait_s))

        elif ability == "catch_insect":
            self._wait_cooldown("catch_insect", CATCH_INSECT_CD)
            self.inputs.hold("ability_use", 0.15)
            self.last_cast_at["catch_insect"] = time.monotonic()
            self.casts += 1
            wait_s = float(params.get("wait_s") if params.get("wait_s") is not None else 1.65)
            picked_here.extend(self._poll_toasts(actions, wait_s))

        elif ability == "forest_light_harvest":
            picked_here.extend(self._execute_forest_light_harvest(params, actions))

        elapsed = round(time.monotonic() - started, 2)
        picked_count = sum(amt for _, amt in picked_here)
        self.waypoint_logs.append({
            "x": point.x,
            "y": point.y,
            "ability": ability,
            "regrow": bool(params.get("regrow", False)),
            "picked": picked_count,
            "elapsed_s": elapsed,
        })
        self.event({
            "type": "aoe_gather_done",
            "ability": ability,
            "x": point.x,
            "y": point.y,
            "picked": picked_count,
            "elapsed_s": elapsed,
        })
        if ability != "forest_light_harvest" and self.forest_light_active:
            self.dirty_butterfly_bag = True
        return True

    def _execute_forest_light_harvest(self, params: dict, actions) -> list[tuple[str, int]]:
        mode = str(self.settings.get("insect_harvest_mode") or "auto").strip().lower()
        param_swings = int(params.get("swings") or 6)
        if mode == "bonebloom":
            swings = 1
        elif mode == "basic_net":
            swings = max(6, param_swings)
        else:
            swings = max(1, min(12, param_swings))

        picked_all: list[tuple[str, int]] = []
        if swings == 1:
            self._wait_cooldown("catch_insect", CATCH_INSECT_CD)
            self.inputs.hold("ability_use", 0.15)
            self.last_cast_at["catch_insect"] = time.monotonic()
            self.casts += 1
            wait_s = float(params.get("wait_s") if params.get("wait_s") is not None else 2.0)
            picked_all.extend(self._poll_toasts(actions, wait_s))
        else:
            empty_streak = 0
            for idx in range(swings):
                if self.rt.stopped:
                    break
                self.inputs.hold("ability_use", 0.15)
                self.last_cast_at["catch_insect"] = time.monotonic()
                self.casts += 1
                got = self._poll_toasts(actions, BASIC_NET_SWING_INTERVAL)
                picked_all.extend(got)
                if got:
                    empty_streak = 0
                else:
                    empty_streak += 1
                # Stop early once butterfly containers are empty (after at least 2 swings)
                if idx >= 1 and empty_streak >= 2:
                    break
            picked_all.extend(self._poll_toasts(actions, 0.85))

        self.harvest_stops += 1
        self.dirty_butterfly_bag = False
        return picked_all

    def finalize_before_teleport(self, actions) -> None:
        """Safety harvest if Forest Light gathered butterflies and route ended before final harvest."""
        if not self.forest_light_active or not self.dirty_butterfly_bag:
            return
        if self.rt.stopped:
            return
        try:
            if not self.rt.hit("MaaNikki_MainDetected"):
                return
            self.rt.log("【栖林沐光】传送前安全收网，防止随行蝶影容器被传送清空。", detail=True)
            self._ensure_group_equipped("catch_insect")
            self._execute_forest_light_harvest({"swings": 6}, actions)
        except Exception as exc:
            self.rt.log(f"【栖林沐光】传送前安全收网跳过：{exc}", detail=True)

    def summary(self) -> dict | None:
        if not self.casts and not self.total_picked:
            return None
        return {
            "gather_profile": self.gather_profile,
            "casts": self.casts,
            "regrow_casts": self.regrow_casts,
            "harvest_stops": self.harvest_stops,
            "total_picked": self.total_picked,
            "picked_by_name": dict(self.picked_by_name),
            "waypoints_count": len(self.waypoint_logs),
        }
