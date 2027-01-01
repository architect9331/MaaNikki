"""Task-aware route actions. Movement never grants daily-task credit by itself."""
from __future__ import annotations

from contextlib import nullcontext
import json
import math
from pathlib import Path
import re
from task_control import task_time as time

import cv2

from .models import NavigationError, NavigationStuckError, load_route


def material_amount(text, material, interaction=False):
    """Count exact obtained-item lines, never essence, insight or seed byproducts."""
    amount = 0
    for line in text.splitlines():
        line = re.sub(r"\s+", "", line)
        if any(word in line for word in ("精粹", "心得", "种子")):
            continue
        match = re.fullmatch(r"(?:获得[:：]?)?" + re.escape(material) + r"(?:[xX×+](\d+(?:\.\d+)?))?", line)
        if match:
            value = 1 if interaction or not match.group(1) else float(match.group(1))
            if value == int(value) and 1 <= value <= 20:
                amount += int(value)
    return amount


def load_macro(resource: Path, name):
    try:
        path = resource / "routes" / "macros" / f"{name}.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        if value.get("schema_version") not in (1, 2) or not value.get("steps"):
            raise ValueError("Invalid macro format")
        return value
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise NavigationError("宏资源无法读取。") from error


# Game actions a user route can press directly; UI and movement keys stay out.
ROUTE_KEYS = {"interact", "jump", "falling", "attack", "capture", "bell", "ability_use", "sub_ability",
              "ability_derive_1", "ability_derive_2",
              *(f"ability_{index}" for index in range(1, 9))}


def preflight(resource, route, executor):
    actions = {p.action for p in route.points if p.action}
    required = {"plant": "collect", "insect": "insect", "fishing": "fishing", "fight": "macro", "bubble": "macro", "photo": "photo",
                "place": "place", "music": "music", "bottle": "bottle", "delivery": "delivery", "chat": "chat"}.get(executor)
    if executor == "home" and "fishing_star" not in actions:
        raise NavigationError("家园日常路线缺少钓星动作。")
    if required and required not in actions:
        raise NavigationError("路线没有包含此任务所需的动作。")
    if executor in {"plant", "insect"} and not route.document.get("material"):
        raise NavigationError("采集路线未指定可确认的素材名称。")
    extra_materials = route.document.get("count_materials", [])
    if (not isinstance(extra_materials, list)
            or any(not isinstance(name, str) or not name.strip() for name in extra_materials)):
        raise NavigationError("采集路线的计数素材列表无效。")
    for point in route.points:
        if point.action == "teleport" and not point.params.get("checkpoint"):
            raise NavigationError("路线内的传送动作未指定传送点。")
        if point.action in {"fishing_star", "fishing", "fishing_coin", "macro", "key", "face"}:
            heading = (point.params or {}).get("facing_heading")
            if heading is not None and (type(heading) not in (int, float)
                    or not math.isfinite(heading) or not 0 <= heading < 360):
                raise NavigationError("动作朝向须为 0–360 度范围内的有效角度（不含 360）。")
        if point.action == "fishing":
            from .fishing import cast_count
            cast_count((point.params or {}).get("cast_count"), 3)
        if point.action == "minigame":
            raise NavigationError("小游戏入场与结束页面尚未适配。")
        if point.action == "macro":
            load_macro(resource, point.params["id"])
        if point.action == "key":
            params = point.params or {}
            hold, times = params.get("hold", .1), params.get("times", 1)
            if (params.get("key") not in ROUTE_KEYS or type(hold) not in (int, float) or not 0 <= hold <= 10
                    or type(times) is not int or not 1 <= times <= 50):
                raise NavigationError("按键动作的按键、时长或次数无效。")
        if point.action == "aoe_gather":
            from .aoe_gather import validate_aoe_params
            err = validate_aoe_params(point.params)
            if err:
                raise NavigationError(err)


class RouteActions:
    def __init__(self, runtime, resource, route, mode, card, inputs, event):
        self.rt, self.resource, self.route = runtime, resource, route
        self.mode, self.card, self.inputs, self.event = mode, card, inputs, event
        self.count, self.successes, self.attempts = 0, 0, 0
        self.executor = card.rule.executor
        self.quota = card.remaining if card.remaining is not None else {"plant": 5, "insect": 3, "bottle": 1, "crystal": 10}.get(self.executor)
        if self.quota is not None and (type(self.quota) is not int or not 1 <= self.quota <= 500):
            raise NavigationError("任务剩余数量无法可靠读取。")
        self.material = route.document.get("material", "")
        self.count_materials = tuple(dict.fromkeys(
            [self.material] + route.document.get("count_materials", []))) if self.material else ()
        self.last_notice = ""
        self.motion = None
        self.navigator = None
        self.action_failed = False
        self.fishing = None
        if self.executor == "home":
            from .fishing import StarFishing
            self.fishing = StarFishing(self)
        elif any(point.action in {"fishing", "fishing_coin"} for point in route.points):
            from .fishing import Fishing
            kind = "coin" if any(point.action == "fishing_coin" for point in route.points) else "fish"
            self.fishing = Fishing(self, kind)
        from .insect import Insect
        self.insect = Insect(self)
        self.home_shortcut = None
        self.home_branch_index = None
        self.gb_analyzer = None
        self.gb_toast_reader = None
        self.gb_config = {}
        self.gb_pending_approach_pickups = []
        self.gb_empty_stop_streak = 0
        self.gingerbread_proximity = False
        self.aoe_gather = None
        if self.executor == "navigation" and route.map_id not in {"starsea", "home"}:
            from .gingerbread_pickup import GingerbreadRouteAnalyzer, LeftMaterialToastReader
            root_dir = self.resource.parent
            self.gb_analyzer = GingerbreadRouteAnalyzer(root_dir, route.map_id)
            self.gb_toast_reader = LeftMaterialToastReader(
                self.rt, self.gb_analyzer.resolver, list(self.count_materials)
            )
        if self.executor == "home":
            self.configure_home_shortcut()

    def enable_gingerbread_proximity(self, *, reset_baseline: bool = False) -> None:
        """Use Gingerbread proximity pickup/catching instead of exact F-key or net tracking."""
        self.gingerbread_proximity = True
        if self.gb_analyzer is None or self.gb_toast_reader is None:
            from .gingerbread_pickup import GingerbreadRouteAnalyzer, LeftMaterialToastReader
            root_dir = self.resource.parent
            self.gb_analyzer = GingerbreadRouteAnalyzer(root_dir, self.route.map_id)
            self.gb_toast_reader = LeftMaterialToastReader(
                self.rt, self.gb_analyzer.resolver, list(self.count_materials)
            )
        expected = list(self.count_materials)
        for pt in self.route.points:
            if pt.action in {"collect", "insect"}:
                nearby = self.gb_analyzer.query_nearby_spawners(
                    pt.x, pt.y, max_radius_m=18.0, claim_within_m=0.0, target_names=self.count_materials
                )
                for spawner in nearby:
                    if spawner.name not in expected:
                        expected.append(spawner.name)
        self.gb_toast_reader.set_expected_names(expected)
        if reset_baseline:
            self.gb_toast_reader.reset_baseline()

    def is_gingerbread_proximity_point(self, point) -> bool:
        return bool(self.gingerbread_proximity and point.action in {"collect", "insect"})

    def quota_reached(self) -> bool:
        return (
            self.executor != "crystal"
            and self.quota is not None
            and self.count >= self.quota
        )

    def _gingerbread_target_kind(self, action_kind: str | None = None) -> str | None:
        if self.executor == "plant":
            return "plant"
        if self.executor == "insect":
            return "insect"
        if action_kind == "collect":
            return "plant"
        if action_kind == "insect":
            return "insect"
        return None

    def _counts_for_task(self, obs, *, action_kind: str | None = None) -> bool:
        target_kind = self._gingerbread_target_kind(action_kind)
        if target_kind is None:
            return True
        if obs.name in self.count_materials:
            return True
        if self.gb_analyzer is not None:
            kind = self.gb_analyzer.resolver.name_to_kind.get(obs.name)
            if kind is not None:
                return kind == target_kind
        return False

    def configure_home_shortcut(self):
        name = self.route.document.get("fishing_shortcut")
        if name is None:
            return
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
            raise NavigationError("家园钓星后捷径名称无效。")
        shortcut = load_route(self.resource, name)
        if shortcut is None or shortcut.map_id != self.route.map_id:
            raise NavigationError("家园钓星后捷径无法读取或地图不一致。")
        preflight(self.resource, shortcut, "home")
        index = next((i for i, point in enumerate(self.route.points)
                      if point.action == "fishing_star"), None)
        # Keep the already visited prefix identical so switching can retain the
        # current index, position, fishing result, and navigation time budget.
        if (index is None or len(shortcut.points) <= index+1
                or shortcut.points[:index+1] != self.route.points[:index+1]
                or any(point.action == "fishing_star" for point in shortcut.points[index+1:])):
            raise NavigationError("家园捷径必须与首个钓星点前的路线一致，且不再包含钓星点。")
        self.home_shortcut = shortcut
        self.home_branch_index = index

    def branch_route(self, route, index):
        if (self.home_shortcut is None or route.id != self.route.id
                or index != self.home_branch_index or self.action_failed):
            return None
        # Use exactly the same gate as prepare_home's second-point skip,
        # including confirmed exhaustion and a completed zero-catch attempt.
        if "陨星" not in self.fishing.materials:
            self.rt.log("首个点位尚未执行钓星，继续前往第二个钓星点。", detail=True)
            return None
        self.rt.log("钓星已执行或陨星已耗尽，沿捷径前往点赞位置。", detail=True)
        return self.home_shortcut

    def notification(self):
        result = self.rt.recognize("MaaNikki_Daily_OCR", {"roi": self.rt.ui.roi("AreaMaterialGetText")})
        if not result or not result.hit:
            return ""
        rows = getattr(result, "filtered_results", []) or [result.best_result]
        return "\n".join(getattr(row, "text", "") for row in rows)

    def obtained(self, baseline, seconds=3, interaction=False, single=False):
        deadline = time.monotonic()+seconds
        while not self.rt.stopped and time.monotonic() < deadline:
            self.inputs.check()
            if self.motion:
                self.motion.tick()
            text = self.notification()
            if self.motion:
                self.motion.tick()
            compact = re.sub(r"\s+", "", text)
            amounts = {name: amount for name in self.count_materials
                       if (amount := material_amount(text, name, interaction))}
            if (amounts
                    and (interaction or compact != re.sub(r"\s+", "", baseline) and compact != self.last_notice)):
                self.last_notice = compact
                for name, amount in amounts.items():
                    self.count += amount
                    ev = {"type": "obtained", "material": name, "amount": amount, "total": self.count, "text": text}
                    idx = getattr(self.navigator, "current_index", None)
                    if isinstance(idx, int):
                        ev["index"] = idx
                    self.event(ev)
                    self.rt.log(f"已识别获得{name}，本次累计 {self.count}。", detail=True)
                return True
            if not any(name in compact for name in self.count_materials):
                self.last_notice = ""
            if single:
                break
            if self.motion:
                self.motion.wait(.2)
            else:
                self.inputs.wait(.2)
        return False

    def ability(self, node):
        from .ability import ability_matches
        return ability_matches(self.rt, node)

    def select_insect(self):
        return self.insect.select()

    def prepare_point(self, point, pose):
        """Resolve route teleports before attempting to walk to their coordinates."""
        if point.action != "teleport":
            return False
        self.motion.stop()
        self.motion.jump(False, self.rt.ui.walking())
        checkpoint = point.params["checkpoint"]
        moved = math.hypot(pose.x-point.x, pose.y-point.y) >= 15
        if moved:
            self.teleporter.transport(checkpoint)
        else:
            self.event({"type": "teleport_skipped_nearby", "checkpoint": checkpoint})
        # Upstream recalibrates at every TELEPORT point, even if transport is skipped.
        self.navigator.turn_ratio = None
        return True

    def _macro_uses_mouse(self, value):
        for step in value.get("steps", ()):
            kind = step.get("type", "")
            if kind.startswith("game_"):
                key = step.get("key")
            elif kind.startswith("attack_"):
                key = "attack"
            else:
                continue
            if key and self.rt.game_keys.get(key).kind == "mouse":
                return True
        return False

    def collect(self):
        initial = self.count
        # One location may expose several pickup prompts. Continue until the
        # prompt disappears, rather than leaving after the first interaction.
        for index in range(40):
            if self.rt.stopped:
                return False
            if not self.rt.ui.wait_pickup(2 if index == 0 else 1):
                break
            baseline = self.notification()
            if not self.rt.key("interact", .5):
                return False
            self.obtained(baseline, seconds=.5, interaction=True)
            if self.quota is not None and self.count >= self.quota:
                break
        return self.count > initial

    def macro(self, name):
        value = load_macro(self.resource, name)
        if not self.rt.ui.wait_page("MaaNikki_MainDetected", seconds=2):
            raise NavigationError("宏动作要求处于可移动主界面。")
        self.event({"type": "macro", "id": name})
        semantic = {"jump", "falling"} if name == "starsea_fall" else {"attack"}
        # Resolve the complete input set before the first down event.
        if len({self.rt.game_keys.get(key) for key in semantic}) != len(semantic):
            raise NavigationError("宏动作的跳跃与急坠按键不能相同。")
        try:
            for step in value["steps"]:
                self.inputs.check()
                kind = step["type"]
                if kind == "wait":
                    self.inputs.wait(step["seconds"])
                else:
                    key = step["key"] if kind.startswith("game_") else ({32: "jump", 81: "falling"}[step["key"]] if kind.startswith("key_") else "attack")
                    method = self.inputs.key_down if kind.endswith("_down") else self.inputs.key_up
                    method(key)
        finally:
            self.inputs.release()
        return True

    def poll_gingerbread_transit(self, frame, pose):
        """Read left-side material toasts while walking between waypoints."""
        if self.gb_analyzer is None or self.gb_toast_reader is None or frame is None:
            return
        new_obs, _ = self.gb_toast_reader.poll(image=frame)
        if not new_obs:
            return
        now = time.monotonic()
        wp_index = int(getattr(self.navigator, "current_index", 0) or 0)
        px = float(getattr(pose, "x", 0.0) or 0.0)
        py = float(getattr(pose, "y", 0.0) or 0.0)
        for obs in new_obs:
            counts = self._counts_for_task(obs)
            ev_item = {
                "material": obs.name,
                "amount": obs.amount,
                "x": round(px, 2),
                "y": round(py, 2),
                "wp_index": wp_index,
                "ts": now,
                "t_s": 0.0,
                "phase": "approach",
                "raw_text": obs.raw_text,
            }
            if not counts:
                self.rt.log(
                    f"左侧提示（途中非目标类型，不计入任务进度）：+{obs.amount} {obs.name}",
                    detail=True,
                )
                continue
            self.count += obs.amount
            self.gb_analyzer.in_stride_pickups.append(ev_item)
            self.gb_pending_approach_pickups.append(ev_item)
            self.event({
                "type": "obtained",
                "material": obs.name,
                "amount": obs.amount,
                "total": self.count,
                "phase": "transit",
                "text": obs.raw_text,
            })
            self.rt.log(
                f"左侧提示（途中自动拾取）：+{obs.amount} {obs.name}（前往第 {wp_index + 1} 点途中，累计 {self.count}）",
                detail=True,
            )

    def wait_gingerbread_proximity(self, point, action_kind: str) -> bool:
        """Dwell briefly near a collect/insect waypoint for Gingerbread to auto-harvest."""
        if self.quota_reached():
            return True
        from .gingerbread_pickup import M_PER_MAP_PX
        wp_index = int(getattr(self.navigator, "current_index", 0) or 0)
        prev_pose = getattr(getattr(self.navigator, "locator", None), "previous", None)
        actual_x = float(getattr(prev_pose, "x", point.x) or point.x)
        actual_y = float(getattr(prev_pose, "y", point.y) or point.y)
        nearby = self.gb_analyzer.query_nearby_spawners(
            actual_x, actual_y, max_radius_m=18.0, claim_within_m=0.0, target_names=self.count_materials
        )
        expected_names = list(dict.fromkeys(list(self.count_materials) + [s.name for s in nearby]))
        self.gb_toast_reader.set_expected_names(expected_names)

        arrived_at = time.monotonic()
        picked_here = 0
        remaining_pending = []
        for ev in self.gb_pending_approach_pickups:
            dist_m = math.hypot(float(ev.get("x", actual_x)) - actual_x, float(ev.get("y", actual_y)) - actual_y) * M_PER_MAP_PX
            if dist_m <= 22.0 or (arrived_at - float(ev.get("ts", 0.0))) <= 7.0:
                picked_here += int(ev.get("amount") or 1)
            else:
                remaining_pending.append(ev)
        self.gb_pending_approach_pickups = remaining_pending

        quiet_s = 5.5 if action_kind == "insect" else 4.5
        initial_no_match_s = 6.5 if action_kind == "insect" else 5.5
        max_wait_s = 18.0 if action_kind == "insect" else 15.0
        last_match_at = arrived_at
        last_activity_at = (
            arrived_at
            if self.gb_toast_reader.last_toast_activity_at > 0
            and (arrived_at - self.gb_toast_reader.last_toast_activity_at) <= 2.5
            else -math.inf
        )
        verb = "捕捉" if action_kind == "insect" else "拾取"
        exit_reason = "max_wait_reached"

        while not self.rt.stopped:
            now = time.monotonic()
            elapsed = now - arrived_at
            if elapsed >= max_wait_s:
                exit_reason = "max_wait_reached"
                break
            self.inputs.check()
            if self.motion:
                self.motion.tick()
            new_obs, any_activity = self.gb_toast_reader.poll()
            now = time.monotonic()
            elapsed = now - arrived_at
            if any_activity:
                last_activity_at = now
            for obs in new_obs:
                if not self._counts_for_task(obs, action_kind=action_kind):
                    self.rt.log(
                        f"姜饼人附近拾取非目标类型材料：+{obs.amount} {obs.name}（不计入{verb}进度）",
                        detail=True,
                    )
                    continue
                self.count += obs.amount
                picked_here += obs.amount
                last_match_at = now
                self.event({
                    "type": "obtained",
                    "material": obs.name,
                    "amount": obs.amount,
                    "total": self.count,
                    "phase": "gingerbread_proximity",
                    "elapsed_s": round(elapsed, 2),
                    "text": obs.raw_text,
                })
                quota_suffix = f"/{self.quota}" if self.quota is not None else ""
                self.rt.log(
                    f"姜饼人附近自动{verb}：+{obs.amount} {obs.name}（累计 {self.count}{quota_suffix}）。",
                    detail=True,
                )
                if self.quota_reached():
                    exit_reason = "quota_reached"
                    break
            if exit_reason == "quota_reached":
                break
            if picked_here > 0:
                if (now - last_match_at) >= quiet_s:
                    exit_reason = "quiet_after_pickup"
                    break
            else:
                activity_grace = 4.0 if (now - last_activity_at) <= 3.0 else 0.0
                if elapsed >= min(max_wait_s, initial_no_match_s + activity_grace):
                    exit_reason = "no_target_timeout"
                    break
            step_sleep = min(0.25, max(0.05, max_wait_s - (time.monotonic() - arrived_at)))
            if self.motion:
                self.motion.wait(step_sleep)
            else:
                self.inputs.wait(step_sleep)

        self.event({
            "type": "gingerbread_proximity_stop",
            "index": wp_index,
            "action": action_kind,
            "picked": picked_here,
            "total": self.count,
            "quota": self.quota,
            "waited_s": round(time.monotonic() - arrived_at, 2),
            "exit_reason": exit_reason,
        })
        return picked_here > 0

    def wait_gingerbread(self, point, wait_sec: float):
        from .gingerbread_pickup import M_PER_MAP_PX
        wp_index = int(getattr(self.navigator, "current_index", 0) or 0)
        prev_pose = getattr(getattr(self.navigator, "locator", None), "previous", None)
        actual_x = float(getattr(prev_pose, "x", point.x) or point.x)
        actual_y = float(getattr(prev_pose, "y", point.y) or point.y)
        nearby = self.gb_analyzer.query_nearby_spawners(
            actual_x, actual_y, target_names=self.count_materials
        )
        extra_species = [sp for s in nearby for sp in getattr(s, "fish_species", ())]
        expected_names = list(dict.fromkeys(list(self.count_materials) + [s.name for s in nearby] + extra_species))
        self.gb_toast_reader.set_expected_names(expected_names)

        adaptive_exit = bool(self.gb_config.get("adaptive_exit", True))
        min_dwell_s, default_quiet_s, ceiling_s = self.gb_analyzer.conservative_budget_seconds(nearby, wait_sec)
        user_quiet = self.gb_config.get("quiet_seconds")
        has_custom_quiet = isinstance(user_quiet, (int, float)) and user_quiet > 0
        quiet_s = float(user_quiet) if has_custom_quiet else default_quiet_s
        user_init = self.gb_config.get("initial_wait_seconds")
        if isinstance(user_init, (int, float)) and user_init > 0:
            initial_no_toast_s = max(float(user_init), quiet_s)
        else:
            initial_no_toast_s = max(min_dwell_s + 2.8, quiet_s + 1.5)
            prior_empty_routes = int(self.gb_config.get("empty_streak") or 0)
            if (self.gb_empty_stop_streak >= 3 or (prior_empty_routes >= 1 and self.count == 0)) and not has_custom_quiet:
                initial_no_toast_s = min(initial_no_toast_s, 5.8)
        max_wait_s = (
            max(wait_sec, ceiling_s, min_dwell_s + quiet_s + 4.0, initial_no_toast_s + 2.5)
            if adaptive_exit
            else wait_sec
        )
        hard_max_wait_s = min(155.0, max_wait_s + 28.0) if adaptive_exit else max_wait_s

        arrived_at = time.monotonic()
        recent_material_toast = self.gb_toast_reader.last_material_pickup_at
        last_material_at = arrived_at
        first_pickup_s = None
        last_pickup_s = None
        picked_events = []
        remaining_pending = []
        for ev in self.gb_pending_approach_pickups:
            dist_m = math.hypot(float(ev.get("x", actual_x)) - actual_x, float(ev.get("y", actual_y)) - actual_y) * M_PER_MAP_PX
            if dist_m <= 24.0 or (arrived_at - float(ev.get("ts", 0.0))) <= 8.0:
                picked_events.append(ev)
                if ev in self.gb_analyzer.in_stride_pickups:
                    self.gb_analyzer.in_stride_pickups.remove(ev)
                if first_pickup_s is None:
                    first_pickup_s = 0.0
                last_pickup_s = 0.0
            else:
                remaining_pending.append(ev)
        self.gb_pending_approach_pickups = remaining_pending
        if recent_material_toast > 0 and (arrived_at - recent_material_toast) <= 2.5:
            last_material_at = arrived_at
        if picked_events:
            self.gb_empty_stop_streak = 0
        exit_reason = "configured_timeout"

        while not self.rt.stopped:
            now = time.monotonic()
            elapsed = now - arrived_at
            if elapsed >= max_wait_s:
                if adaptive_exit and picked_events and (now - last_material_at) < quiet_s and max_wait_s < hard_max_wait_s:
                    max_wait_s = min(hard_max_wait_s, elapsed + quiet_s + 1.0)
                else:
                    exit_reason = "ceiling_reached" if adaptive_exit else "fixed_wait_complete"
                    break
            self.inputs.check()
            if self.motion:
                self.motion.tick()
            new_obs, _ = self.gb_toast_reader.poll()
            now = time.monotonic()
            elapsed = now - arrived_at
            if new_obs:
                last_material_at = now
                self.gb_empty_stop_streak = 0
                t_rel = round(elapsed, 2)
                if first_pickup_s is None:
                    first_pickup_s = t_rel
                last_pickup_s = t_rel
                for obs in new_obs:
                    self.count += obs.amount
                    ev_item = {
                        "material": obs.name,
                        "amount": obs.amount,
                        "t_s": t_rel,
                        "raw_text": obs.raw_text,
                    }
                    picked_events.append(ev_item)
                    self.event({
                        "type": "obtained",
                        "material": obs.name,
                        "amount": obs.amount,
                        "total": self.count,
                        "elapsed_s": t_rel,
                        "text": obs.raw_text,
                    })
                    self.rt.log(
                        f"左侧提示：+{obs.amount} {obs.name}（第 {wp_index + 1} 点驻留 {t_rel:.1f}s，累计 {self.count}）",
                        detail=True,
                    )
                if self.quota is not None and self.count >= self.quota:
                    exit_reason = "quota_reached"
                    break

            if adaptive_exit:
                quiet_elapsed = now - last_material_at
                if picked_events:
                    if elapsed >= min_dwell_s and quiet_elapsed >= quiet_s:
                        exit_reason = "toast_quiet_after_pickup"
                        break
                else:
                    if elapsed >= min(max_wait_s, initial_no_toast_s):
                        exit_reason = "no_toast_timeout"
                        break

            step_sleep = min(0.28, max(0.05, max_wait_s - (time.monotonic() - arrived_at)))
            if self.motion:
                self.motion.wait(step_sleep)
            else:
                self.inputs.wait(step_sleep)

        waited_s = time.monotonic() - arrived_at
        report = self.gb_analyzer.evaluate_waypoint(
            wp_index=wp_index,
            x=actual_x,
            y=actual_y,
            configured_wait_s=wait_sec,
            waited_s=waited_s,
            first_pickup_s=first_pickup_s,
            last_pickup_s=last_pickup_s,
            exit_reason=exit_reason,
            picked_events=picked_events,
            nearby=nearby,
        )
        if report["picked_total"] == 0 and report["expected_0_15m"] >= 2:
            self.gb_empty_stop_streak += 1
        elif report["picked_total"] > 0:
            self.gb_empty_stop_streak = 0
        self.event({"type": "gingerbread_waypoint_report", **report})
        items_str = "、".join(f"{k}×{v}" for k, v in report["picked_by_name"].items()) or "无"
        finish_str = f"{report['last_pickup_s']:.1f}s" if report["last_pickup_s"] is not None else "0.0s"
        self.rt.log(
            f"第 {wp_index + 1} 点驻留统计：拾取完毕耗时 {finish_str}（总驻留 {waited_s:.1f}s / 设定 {wait_sec:.1f}s），"
            f"实测拾取 {report['picked_total']} 个（{items_str}），地图15m内预计 {report['expected_0_15m']} 个 → "
            f"{report['time_verdict']}；{report['range_verdict']}",
            detail=True,
        )

    def gingerbread_summary(self) -> dict | None:
        if self.gb_analyzer is None:
            return None
        title = str(self.route.document.get("title") or self.route.id)
        return self.gb_analyzer.build_route_summary(self.route.id, title)

    def aoe_summary(self) -> dict | None:
        if self.aoe_gather is None:
            return None
        return self.aoe_gather.summary()

    def __call__(self, point):
        self.inputs.check()
        kind = point.action
        self.attempts += 1
        ok = False
        if kind == "wait":
            wait_sec = float(point.params["seconds"])
            if point.params.get("compare_map_positions") is True:
                self.inputs.wait(wait_sec)
                from .position_review import compare_map_positions
                compare_map_positions(self.rt, self.teleporter, point, self.event)
            elif point.params.get("fixed_wait") is True:
                # 金灯交互后镜头拉远、金币掉落没有左侧拾取 toast，姜饼人自适应
                # 会按“无 toast”提前结束（实测只等 8.36s / 设定 16s）。这类点
                # 固定等满设定秒数，确保金币全部掉落后才跑同心圆。
                # inputs.wait() 单次上限 8 秒（controller.py），16s 必须分批，
                # 否则直接抛“动作等待时间超出限制”中断整条路线。
                remaining = wait_sec
                while remaining > 0 and not self.rt.stopped:
                    step = min(8.0, remaining)
                    self.inputs.wait(step)
                    remaining -= step
            elif self.gb_analyzer is not None and self.gb_toast_reader is not None and wait_sec >= 1.5:
                self.wait_gingerbread(point, wait_sec)
            elif self.count_materials and wait_sec > 0:
                deadline = time.monotonic() + wait_sec
                baseline = self.notification()
                while not self.rt.stopped and time.monotonic() < deadline:
                    rem = max(0.05, min(0.4, deadline - time.monotonic()))
                    if self.obtained(baseline, seconds=rem):
                        baseline = self.last_notice
                        if self.quota is not None and self.count >= self.quota:
                            break
            else:
                self.inputs.wait(wait_sec)
            ok = True
        elif kind == "teleport":
            # Navigation's preparation hook already handled this point.
            ok = True
        elif kind in {"fishing_star", "fishing", "fishing_coin"}:
            label = {"fishing_star": "钓星", "fishing_coin": "钓金币"}.get(kind, "钓鱼")
            try:
                heading = (point.params or {}).get("facing_heading")
                with self.rt.foreground_task(label):
                    if kind == "fishing_star":
                        ok = self.fishing.run(facing_heading=heading)
                    elif kind == "fishing_coin":
                        # 金币钓获没有鱼名/重量提示，由独立模式记录固定材料名。
                        ok = self.fishing.run(max_cast_count=(point.params or {}).get("cast_count"),
                                              facing_heading=heading)
                    else:
                        settings = self.rt.setting("fishing")
                        limit = settings.get("route_cast_count")
                        if limit is None or limit == "":
                            limit = (point.params or {}).get("cast_count")
                        ok = self.fishing.run(max_cast_count=limit,
                                              use_rhythms=settings.get("use_rhythms", False),
                                              facing_heading=heading)
                    if kind != "fishing_star":
                        names = self.count_materials or list(self.fishing.materials)
                        self.count = sum(self.fishing.materials.get(name, 0) for name in names)
            except NavigationError as error:
                # Input interruption still stops the route; ordinary task
                # failures retain upstream's continue-to-next-point behavior.
                self.inputs.check()
                self.event({"type": "fishing_failed", "reason": str(error)})
                self.rt.log(f"此{label}点未完成：{error}")
                ok = False
            if not ok:
                # Record a failed action and continue the remaining points.
                self.action_failed = True
            elif kind == "fishing_star" and "陨星" in self.fishing.materials:
                self.action_failed = False
        elif kind in {"collect", "insect"}:
            if self.gingerbread_proximity:
                ok = self.wait_gingerbread_proximity(point, kind)
            elif kind == "collect":
                scope = (
                    self.rt.foreground_task("鼠标交互采集")
                    if self.rt.game_keys.get("interact").kind == "mouse" else nullcontext()
                )
                with scope:
                    ok = self.collect()
            else:
                if not self.ability("MaaNikki_Navigation_InsectAbility"):
                    raise NavigationError("捕虫能力未装备或图标识别失败，已停止。")
                count = point.params.get("count", 1)
                if self.quota is not None:
                    count = min(count, max(1, self.quota-self.count))
                ok = self.insect.catch(count)
            if not ok:
                self.event({"type": "resource_unconfirmed", "action": kind, "x": point.x, "y": point.y})
        elif kind == "aoe_gather":
            if self.aoe_gather is None:
                from .aoe_gather import AoeGatherController
                self.aoe_gather = AoeGatherController(self.rt, self.inputs, self.event)
                self.aoe_gather.gather_profile = str(self.route.document.get("gather_profile") or "aoe")
            uses_mouse = self.rt.game_keys.get("ability_use").kind == "mouse"
            scope = self.rt.foreground_task("执行范围采集能力") if uses_mouse else nullcontext()
            with scope:
                ok = self.aoe_gather.execute_point(point, self)
        elif kind == "macro":
            macro_id = point.params["id"]
            macro_data = load_macro(self.resource, macro_id)
            heading = (point.params or {}).get("facing_heading")
            uses_mouse = self._macro_uses_mouse(macro_data)
            needs_fg = uses_mouse or (heading is not None and macro_id != "starsea_fall")
            scope = (
                self.rt.foreground_task("执行鼠标战斗或宏动作" if uses_mouse else "调整视角并执行路线动作")
                if needs_fg else nullcontext()
            )
            with scope:
                if heading is not None and macro_id != "starsea_fall":
                    if self.navigator is None:
                        raise NavigationError("指定宏动作朝向需要路线导航器。")
                    self.navigator.face_heading(heading, tolerance=10)
                ok = self.macro(macro_id)
        elif kind == "key":
            key_name = point.params["key"]
            heading = (point.params or {}).get("facing_heading")
            key_uses_mouse = self.rt.game_keys.get(key_name).kind == "mouse"
            target = point.params.get("face_target") if key_name == "interact" else None
            needs_fg = key_uses_mouse or target is not None or (heading is not None and key_name == "attack")
            scope = (
                self.rt.foreground_task("执行鼠标按键动作" if key_uses_mouse else "调整朝向并执行按键动作")
                if needs_fg else nullcontext()
            )
            with scope:
                if target is not None:
                    # 以停稳后的实际位置为准，避免最后一步回调使角色背对交互点。
                    pose = self.navigator.locator.previous if self.navigator is not None else None
                    if (pose is None or not isinstance(target, (list, tuple)) or len(target) != 2
                            or not all(type(v) in (int, float) and math.isfinite(v) for v in target)):
                        raise NavigationError("无法确认交互点朝向。")
                    heading = math.degrees(math.atan2(target[0] - pose.x, pose.y - target[1])) % 360
                    self.navigator.face_heading(heading, tolerance=10)
                elif heading is not None and key_name == "attack":
                    if self.navigator is None:
                        raise NavigationError("指定攻击朝向需要路线导航器。")
                    self.navigator.face_heading(heading, tolerance=10)
                for index in range(point.params.get("times", 1)):
                    if index:
                        self.inputs.wait(.2)
                    self.inputs.hold(key_name, max(.05, point.params.get("hold", .1)))
            # 金灯当天已领过金币时，按 F 不会触发掉币，2 秒后“交互”提示仍在。
            # 这时跳过本段后续等待与同心圆，交给上层直接进入钓鱼阶段。
            prompt = (point.params or {}).get("no_response_prompt")
            if prompt:
                self.inputs.wait(float((point.params or {}).get("no_response_delay", 2)))
                frame = self.rt.capture()
                result = self.rt.recognize(prompt, image=frame) if frame is not None else None
                hit = bool(result and getattr(result, "hit", False))
                self.event({"type": "key_no_response_check", "node": prompt, "prompt_still_visible": hit})
                if hit:
                    self.rt.log("交互后提示仍在，判定今日已领过金币，跳过本段后续动作。", detail=True)
                    return "done"
            ok = True
        elif kind == "face":
            heading = (point.params or {}).get("facing_heading")
            if heading is None or self.navigator is None:
                raise NavigationError("转向动作缺少朝向或路线导航器。")
            try:
                with self.rt.foreground_task("调整朝向"):
                    self.navigator.face_heading(heading, tolerance=10)
                ok = True
            except NavigationError as error:
                if point.params.get("required") is True:
                    raise
                # 到店转向失败不能中断路线，否则后面的购买流程接不上。
                self.event({"type": "face_failed", "heading": heading, "reason": str(error)})
                self.rt.log(f"转向 {heading} 度未完成，继续路线：{error}", detail=True)
                ok = True
        elif kind == "photo":
            ok = self.rt.photo(self.mode)
        elif kind == "place":
            ok = self.rt.place()
        elif kind == "music":
            ok = self.rt.interaction("music")
        elif kind == "chat":
            ok = self.rt.chat(self.mode)
        elif kind == "bottle":
            found = self.rt.ui.wait_pickup(2)
            interacted = found and self.rt.key("interact", .5)
            ok = (interacted and self.rt.ui.wait_page("MaaNikki_Daily_BottleClose")
                  and self.rt.click_template("MaaNikki_Daily_BottleClose"))
            if ok:
                self.count += 1
            else:
                # These are candidate spawn locations, not mandatory pickups.
                # The common main-page check below still guards further movement.
                evidence = None
                frame = getattr(self.rt.ui, "last_pickup_frame", None)
                diagnostics = getattr(self.rt.ui, "last_pickup_diagnostics", {})
                if frame is not None:
                    from datetime import datetime
                    from daily.settings import ROOT
                    try:
                        from client_config import logs_dir
                        folder = logs_dir(ROOT) / "navigation"
                        folder.mkdir(parents=True, exist_ok=True)
                        file = folder / (datetime.now().strftime("%Y%m%d-%H%M%S-%f")+"-pickup.png")
                        x, y, w, h = diagnostics["roi"]
                        from diagnostics import save_image
                        if save_image(file, frame, roi=[x, y, w, h]):
                            evidence = file.name
                    except (OSError, cv2.error):
                        pass
                self.event({"type": "bottle_unconfirmed", "x": point.x, "y": point.y,
                            "pickup_detected": bool(found), "interacted": bool(interacted),
                            "recognition": diagnostics, "frame": evidence})
                self.rt.log("此点未确认拾取漂流瓶，继续沿路线查找。", detail=True)
            idx = getattr(self.navigator, "current_index", None)
            bottle_ev = {"type": "bottle_result", "x": point.x, "y": point.y,
                         "sample": point.params.get("sample"), "success": bool(ok),
                         "pickup_detected": bool(found), "interacted": bool(interacted),
                         "count": self.count}
            if isinstance(idx, int):
                bottle_ev["index"] = idx
            self.event(bottle_ev)
        elif kind == "delivery":
            ok = self.rt.interaction("delivery")
        elif kind == "animal":
            ok = self.rt.animal(self.card, times=point.params.get("times", 1))
        else:
            raise NavigationError("路线动作尚未适配。")
        self.inputs.check()
        main_ok = self.rt.main(self.event)
        idx = getattr(self.navigator, "current_index", None)
        idx_field = {"index": idx} if isinstance(idx, int) else {}
        if self.rt.ui.revived:
            self.event({"type": "action_result", "action": kind, "success": False,
                        "interrupted": "revived", **idx_field,
                        **({"count": self.count} if self.executor != "crystal" else {})})
            if main_ok:
                raise NavigationStuckError("角色倒下后已复活，需要从起点重新运行路线。")
            raise NavigationError("角色倒下后未能完成复活，本条路线停止。")
        self.event({"type": "action_result", "action": kind, "success": bool(ok), **idx_field,
                    **({"count": self.count} if self.executor != "crystal" else {})})
        if ok and kind != "wait":
            self.successes += 1
        if kind not in {"wait", "collect", "insect", "bottle", "fishing_star", "fishing", "fishing_coin", "aoe_gather"} and not ok:
            raise NavigationError("点位动作未确认成功，已停止本项。")
        if not main_ok:
            raise NavigationError("动作后未能回到可移动主界面。")
        if kind == "fishing_coin" and self.fishing.materials.get("菲狄斯金币", 0) >= 3:
            self.rt.log("已成功钓获菲狄斯金币 3 次，结束钓鱼。")
            return "done"
        if self.executor != "crystal" and self.quota is not None and self.count >= self.quota:
            return "done"
        return "continue"

    def complete(self):
        if self.executor == "home":
            return not self.action_failed
        if self.executor in {"crystal", "animal"}:
            # Passive collection/animal entry is completed by traversal itself.
            # This is only an execution estimate until the daily-score read.
            return True
        if self.executor == "fishing" and self.quota is None:
            # Route capacity is descriptive. Exhausted ponds still finish
            # normally; only an interrupted/failed point makes the run fail.
            return self.successes > 0 and not self.action_failed
        if self.executor in {"plant", "insect", "bottle", "fishing"}:
            return self.quota is not None and self.count >= self.quota
        # Macro completion is only an execution estimate, never confirmed kills/points.
        return self.successes > 0
