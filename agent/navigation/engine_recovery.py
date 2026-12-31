"""Stuck detection, detour strategy, scene recovery, and position reacquisition."""
from __future__ import annotations

from dataclasses import replace
import inspect
import math
from task_control import task_time as time

from .engine_steering import (
    HeadingUncertain,
    SceneUnavailable,
    _pause_generation,
    angle_delta,
    crossed_waypoint,
    distance,
)
from .geometry import project_segment, segment_distance
from .models import NavigationError, NavigationStuckError, Point
from .vision import Pose


class RecoveryMixin:
    """Scene recovery, map relocalization, stuck detection, and detour planning."""

    _UNSTUCK_DETOURS = (42.0, -42.0, 68.0, -68.0, 95.0, -95.0)

    def save_heading_evidence(self, frame):
        if self.heading_evidence_saved or not self.point_action:
            return
        self.heading_evidence_saved = True
        rt = self.point_action.rt
        if self.heading_last_frame is not None:
            rt.diagnostic("navigation_heading_reference", "方向复核前的可信画面",
                          image=self.heading_last_frame)
        rt.diagnostic("navigation_heading", "小地图方向需要复核", image=frame,
                      details=dict(self.locator.heading_diagnostics))

    def reacquire_position(self, anchor, deadline, *, force_map=False):
        self.motion.close()
        self.relocalized = False
        reason = (
            "page_unavailable" if not self.inputs.ready()
            else self.locator.heading_diagnostics.get("method", "camera_unavailable")
        )
        self.event({"type": "position_recheck_started", "reason": reason})
        end = min(deadline, time.monotonic() + 15)
        previous = None
        steady_since = None
        page_ready = False
        failures = 0
        waited_for_page = False
        first_poll = True
        while time.monotonic() < end:
            self.inputs.check()
            if self.stopped():
                raise NavigationError("已停止导航。")
            if not first_poll:
                self.pause(0.08 if page_ready else 0.15)
            first_poll = False
            if time.monotonic() >= end:
                break
            page_ready = self.inputs.ready()
            if page_ready and waited_for_page:
                waited_for_page = False
                # A reconnect banner or reward layer can hold the page for most
                # of the window; give the position checks their own time once
                # the main page returns (minimap reads take ~1s on macOS).
                end = min(deadline, max(end, time.monotonic() + 15))
            if not page_ready:
                waited_for_page = True
                if self.point_action and self.point_action.rt.ui.dismiss_reward() is False:
                    raise NavigationError("未能跳过获取提示。")
                if self.scene_recovery:
                    revived = self.scene_recovery()
                    if revived is not None:
                        if revived:
                            # Respawn may change height or location. Let the
                            # route owner restart from its teleport checkpoint.
                            raise NavigationStuckError("角色倒下后已复活，需要从起点重新运行路线。")
                        raise NavigationError("角色倒下后未能完成复活，本条路线停止。")
                if self.point_action and self.point_action.rt.hit("MaaNikki_Energy_SkipReward"):
                    if not self.point_action.rt.key("skip", 0.5):
                        raise NavigationError("未能跳过获取提示。")
                previous = None
                steady_since = None
                continue
            # Waiting on unchanged terrain cannot repair a lost local search.
            # Use a freshly opened, player-centered map as an independent anchor.
            if self.relocalize and not self.relocalized and (force_map or failures >= 2):
                if self.map_recoveries >= 3:
                    raise NavigationError("本路线已多次打开地图恢复位置，仍未能稳定前进。")
                self.map_recoveries += 1
                expected = (anchor.x, anchor.y) if anchor is not None else None
                params = inspect.signature(self.relocalize).parameters.values()
                accepts_hint = any(
                    p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
                    for p in params
                )
                x, y = self.relocalize(expected) if accepts_hint else self.relocalize()
                anchor = Pose(x, y, 0.0, 0.0, None, 0.0)
                self.relocalized = True
                previous = None
                steady_since = None
                end = min(deadline, time.monotonic() + 15)
                self.event({"type": "map_position_anchor", "x": x, "y": y,
                            "attempt": self.map_recoveries})
                if self.stopped() or time.monotonic() >= deadline:
                    raise NavigationError("导航已停止或超时。")
            pose = self.observe((anchor.x, anchor.y), commit=False,
                                reset_continuity=self.relocalized, verify_heading=False)
            if pose.heading is not None:
                now = time.monotonic()
                if (
                    previous is None
                    or distance(pose, previous) >= 2
                    or abs(angle_delta(pose.heading, previous.heading)) >= 5
                ):
                    steady_since = now
                if steady_since is not None and now - steady_since >= 0.2:
                    anchor_distance = distance(pose, anchor)
                    if not self.relocalized and anchor_distance > 4:
                        self.event({
                            "type": "scene_anchor_conflict",
                            "anchor": [anchor.x, anchor.y],
                            "candidate": [pose.x, pose.y],
                            "distance": anchor_distance,
                            "verification": "bigmap" if self.relocalize else "unavailable",
                        })
                        if not self.relocalize:
                            raise NavigationError("小地图恢复位置与中断前不一致，缺少大地图复核入口。")
                        force_map = True
                        previous = None
                        steady_since = None
                        continue
                    if self.relocalized and anchor_distance > 6:
                        raise NavigationError("大地图角色位置与小地图定位不一致，未继续移动。")
                    self.locator.accept(pose)
                    self.heading_state.accept(pose.heading)
                    self.heading_last_frame = self.locator.last_frame
                    self.heading_evidence_saved = False
                    self.event({
                        "type": "position_confirmed",
                        **pose.dict(),
                        "verification": "bigmap" if self.relocalized else "local_continuity",
                        "anchor_distance": anchor_distance,
                    })
                    return pose
                previous = pose
            else:
                previous = None
                steady_since = None
                failures += int(not pose.position_reliable)
        if not page_ready:
            raise NavigationError("等待返回可移动的主界面超时。")
        diagnostics = self.locator.heading_diagnostics
        if diagnostics.get("method") == "position_unavailable":
            matches = diagnostics.get("position_matches", {})
            cone = matches.get("outside_camera_cone", {})
            cone_score = cone.get("score")
            cone_message = f"，光锥外 {cone_score:.4f}" if cone_score is not None else ""
            raise NavigationError(
                "主界面已恢复，但小地图位置匹配未通过校验"
                f"（灰度相似度 {matches.get('luma', {}).get('score', 0):.4f}，"
                f"地形边缘 {matches.get('known_terrain_edges', {}).get('score', 0):.4f}{cone_message}）。"
            )
        if diagnostics.get("method") == "heading_uncertain":
            raise NavigationError("主界面已恢复，但小地图视角方向识别置信度不足。")
        raise NavigationError("主界面已恢复，但小地图位置或视角方向未能恢复稳定。")

    def rejoin_point(self, route, index, pose):
        """Return to the current segment without crediting or skipping a task."""
        a, b = route.points[max(0, index - 1)], route.points[index]
        # Teleport endpoints do not describe a walkable segment from the
        # preceding point; once prepared, return directly to that endpoint.
        if b.action == "teleport":
            a = b
        x, y = project_segment(pose, a, b)
        point = Point(x, y, min(b.radius, 2), b.jump, jump_mode=b.jump_mode)
        self.event({
            "type": "route_rejoin",
            "index": index,
            "from": [pose.x, pose.y],
            "target": [point.x, point.y],
            "distance": distance(pose, point),
        })
        return point

    def _handle_generation_reset(self, state, route, current_generation) -> None:
        """Reset continuity and tracking clocks after a focus/pause generation bump."""
        state.generation = current_generation
        self._wasd_reset_state()
        self._cursor_released = False
        self.locator.reset()
        state.pose = self.observe((state.last_good.x, state.last_good.y))
        state.last_good = state.stuck_anchor = state.pose
        state.stuck_since, state.detour_hold_until = time.monotonic(), 0.0
        state.best_distance = distance(state.pose, state.rejoin or route.points[state.index])
        state.map_checked = False
        state.last = None
        state.speeds = self._initial_speeds()
        self.heading_recheck_count = 0
        self._segment_from_air = False
        self._needs_third_float_press = None
        state.probed_cushion = False
        state.scene_interrupted = False
        state.heading_rechecks = 0

    def _recover_heading_in_follow(self, state, deadline: float) -> None:
        """Locally reconfirm camera heading without penalizing the stuck timer."""
        began = time.monotonic()
        try:
            state.pose = self.recheck_heading(state.pose, deadline)
        except HeadingUncertain:
            state.pose = replace(state.pose, heading=None)
        except SceneUnavailable:
            state.scene_interrupted = True
        state.stuck_since += time.monotonic() - began
        state.last = None

    def _recover_scene_in_follow(self, state, route, deadline: float) -> None:
        """Reacquire world position after scene interruption or lost minimap tracking."""
        state.scene_retries += 1
        if state.scene_retries > 3:
            raise NavigationError("路线多次中断，已停止，请检查当前位置。")
        state.pose = self.reacquire_position(state.last_good, deadline)
        if self.relocalized:
            pending_transport = (
                route.points[state.index].action == "teleport"
                and state.prepared_index != state.index
            )
            state.rejoin = (
                None if pending_transport
                else self.rejoin_point(route, state.index, state.pose)
            )
            state.map_checked = True
        state.last_good = state.stuck_anchor = state.pose
        state.stuck_since, state.detour_hold_until = time.monotonic(), 0.0
        self._wasd_reset_state()
        state.best_distance = distance(state.pose, state.rejoin or route.points[state.index])
        state.scene_interrupted, state.last = False, None
        self._segment_from_air = False
        state.heading_rechecks = 0
        state.speeds = self._initial_speeds()

    def _evaluate_stuck_and_detour(self, state, route, target, radius: float, deadline: float):
        """Update progress clocks, check stuck timeout, and choose detour or map relocalize.

        Returns ``(relocalized_continue, recovery, detour_deg, remaining_distance)``.
        """
        remaining_distance = distance(state.pose, target)
        progress = max(0.15, min(0.75, radius * 0.5))
        if distance(state.pose, state.stuck_anchor) > progress and remaining_distance < state.best_distance - progress:
            state.scene_retries = 0
            state.heading_rechecks = 0
            state.stuck_anchor, state.stuck_since, state.detour_hold_until = state.pose, time.monotonic(), 0.0
            state.blocked_steps, state.unstuck_attempts = 0, 0
            state.best_distance = remaining_distance
            state.map_checked = False
        now = time.monotonic()
        stuck_time = now - state.stuck_since
        if stuck_time > 30:
            raise NavigationStuckError("原地卡住超过 30 秒，停止路线。")
        recovery = (state.blocked_steps >= 2) or (stuck_time > 2.2 and now >= state.detour_hold_until)
        detour_deg = 0.0
        if recovery:
            detour_deg = (
                0.0 if state.unstuck_attempts == 0
                else self._UNSTUCK_DETOURS[(state.unstuck_attempts - 1) % len(self._UNSTUCK_DETOURS)]
            )
            self.event({
                "type": "unstuck",
                "seconds": round(stuck_time, 3),
                "index": state.index,
                "attempt": state.unstuck_attempts + 1,
                "blocked_steps": state.blocked_steps,
                "detour_deg": detour_deg,
                "remaining": remaining_distance,
                "best_remaining": state.best_distance,
            })
            if (
                self.relocalize
                and not state.map_checked
                and self.map_recoveries < 3
                and state.unstuck_attempts >= 4
                and stuck_time > 8.0
            ):
                state.pose = self.reacquire_position(state.last_good, deadline, force_map=True)
                state.rejoin = self.rejoin_point(route, state.index, state.pose)
                state.map_checked = True
                state.last_good = state.stuck_anchor = state.pose
                state.stuck_since, state.detour_hold_until = time.monotonic(), 0.0
                self._wasd_reset_state()
                state.blocked_steps, state.unstuck_attempts = 0, 0
                state.best_distance = distance(state.pose, state.rejoin)
                state.last = None
                state.speeds = self._initial_speeds()
                return True, False, 0.0, remaining_distance
        return False, recovery, detour_deg, remaining_distance

    def _check_pass_miss(self, state, target, radius, pass_radius, precise, bearing, tolerance, remaining_distance):
        """Log a turnback diagnostic when a step straddles past a waypoint outside its radius."""
        if state.last is None or state.rejoin is not None:
            return
        step_dx, step_dy = state.pose.x - state.last.x, state.pose.y - state.last.y
        straddled = (
            (target.x - state.last.x) * step_dx + (target.y - state.last.y) * step_dy > 0
            and (target.x - state.pose.x) * step_dx + (target.y - state.pose.y) * step_dy <= 0
        )
        closest_pass = segment_distance(target, state.last, state.pose)
        if straddled and closest_pass <= max(pass_radius * 2.5, radius + 2.0):
            if state.turnback_since is None:
                state.turnback_since = time.monotonic()
            self.event({
                "type": "turnback",
                "index": state.index,
                "reason": "pass_miss",
                "closest_dist": round(closest_pass, 3),
                "remaining": round(remaining_distance, 3),
                "configured_radius": round(target.radius, 3),
                "radius": round(radius, 3),
                "pass_radius": round(pass_radius, 3),
                "precise": bool(precise),
                "turn_angle": (
                    round(abs(angle_delta(bearing, state.pose.heading)), 1)
                    if state.pose.heading is not None
                    else None
                ),
                "tolerance": round(tolerance, 2),
                "pose": [round(state.pose.x, 3), round(state.pose.y, 3)],
            })

    def _record_move_progress(
        self,
        state,
        before_move,
        target,
        radius: float,
        pose_input_before: float,
        recovery: bool,
        detour_deg: float,
        recovery_done: bool,
    ) -> None:
        move_input = max(0.0, self.pose_input - pose_input_before)
        move_disp = distance(before_move, state.pose)
        move_speed = move_disp / move_input if move_input > 0 else 0.0
        if state.pose.heading is not None and state.pose.position_reliable and move_input >= 0.08:
            self.heading_recheck_count = 0
        state.last = None if (recovery and detour_deg != 0.0) else before_move
        if recovery_done:
            state.unstuck_attempts += 1
            state.blocked_steps = 1 if move_disp < 0.8 else 0
            state.detour_hold_until = time.monotonic() + (1.5 if move_disp >= 0.8 else 0.0)
        elif move_input >= 0.14 and move_speed < 0.95 and distance(state.pose, target) > radius + 0.35:
            state.blocked_steps += 1
        elif move_speed >= 2.2:
            state.blocked_steps = 0

    def _step_wasd_follow(
        self,
        state,
        target,
        radius: float,
        tolerance: float,
        recovery: bool,
        detour_deg: float,
        need_stop: bool,
        runup_to_jump: bool,
        deadline: float,
    ) -> None:
        motion = self.motion
        state.heading_rechecks = 0
        before_move = state.pose
        pose_input_before = self.pose_input
        forward_before = motion.forward_elapsed()
        step_began = time.monotonic()
        try:
            state.pose, recovery_done, _, _ = self.wasd_advance(
                state.pose,
                target,
                radius,
                state.speeds,
                tolerance=tolerance,
                recovery=recovery,
                detour_deg=detour_deg,
                need_stop=need_stop,
                brake_lead_override=0.0 if runup_to_jump else None,
            )
        except HeadingUncertain:
            try:
                state.pose = self.recheck_heading(state.pose, deadline)
            except HeadingUncertain:
                state.pose = replace(state.pose, heading=None)
            except SceneUnavailable:
                state.scene_interrupted = True
            state.stuck_since += max(
                0.0,
                time.monotonic() - step_began - max(0.0, motion.forward_elapsed() - forward_before),
            )
            state.last = None
            return
        except SceneUnavailable:
            state.scene_interrupted = True
            return
        self._record_move_progress(
            state, before_move, target, radius, pose_input_before, recovery, detour_deg, recovery_done,
        )

    def _step_camera_follow(
        self,
        state,
        target,
        radius: float,
        pass_radius: float,
        precise: bool,
        bearing: float,
        tolerance: float,
        remaining_distance: float,
        recovery: bool,
        detour_deg: float,
        need_stop: bool,
        runup_to_jump: bool,
        deadline: float,
    ) -> None:
        motion = self.motion
        turn_begin = time.monotonic()
        turn_input = motion.forward_elapsed()
        before_turn = state.pose
        try:
            state.pose = self.turn(bearing, state.pose, tolerance=tolerance)
        except HeadingUncertain:
            try:
                state.pose = self.recheck_heading(state.pose, deadline)
            except HeadingUncertain:
                state.pose = replace(state.pose, heading=None)
            except SceneUnavailable:
                state.scene_interrupted = True
            state.stuck_since += max(
                0,
                time.monotonic() - turn_begin - max(0, motion.forward_elapsed() - turn_input),
            )
            state.last = None
            return
        except SceneUnavailable:
            state.scene_interrupted = True
            return
        turn_forward = max(0, motion.forward_elapsed() - turn_input)
        turn_stop_seconds = max(0.0, time.monotonic() - turn_begin - turn_forward)
        state.stuck_since += turn_stop_seconds
        if turn_stop_seconds >= 0.02:
            self.event({
                "type": "turn_stop",
                "index": state.index,
                "stop_seconds": round(turn_stop_seconds, 3),
                "remaining": round(remaining_distance, 3),
                "tolerance": round(tolerance, 2),
            })
        if self.stopped() or time.monotonic() >= deadline:
            raise NavigationError("导航已停止或超时。")
        if _pause_generation(self.inputs) != state.generation:
            return
        if (
            distance(state.pose, target) <= radius
            or (not precise and crossed_waypoint(target, before_turn, state.pose, radius, pass_radius))
        ):
            state.last = before_turn
            return
        bearing = (math.degrees(math.atan2(target.x - state.pose.x, state.pose.y - target.y)) + detour_deg) % 360
        tolerance = self.travel_tolerance(distance(state.pose, target), radius)
        coasted = turn_forward > 0.02 or distance(before_turn, state.pose) > 0.15
        if coasted and abs(angle_delta(bearing, state.pose.heading)) > tolerance:
            state.heading_rechecks = 0 if turn_forward > 0.02 else state.heading_rechecks + 1
            action = (
                ("advance" if abs(angle_delta(bearing, state.pose.heading)) <= 45 else "relocalize")
                if state.heading_rechecks >= 3
                else None
            )
            self.event({
                "type": "heading_recheck",
                "index": state.index,
                "attempt": state.heading_rechecks,
                "target": [target.x, target.y],
                "bearing": bearing,
                "heading": state.pose.heading,
                "tolerance": tolerance,
                "displacement": distance(before_turn, state.pose),
                "forward_seconds": turn_forward,
                "recovery": action is not None,
                **({"action": action} if action is not None else {}),
            })
            state.last = None
            if action is not None:
                state.heading_rechecks = 0
            if action == "relocalize":
                motion.stop()
                state.scene_interrupted = True
            if action != "advance":
                return
        state.heading_rechecks = 0
        before_move = state.pose
        pose_input_before = self.pose_input
        state.pose, recovery_done = self.advance(
            state.pose,
            target,
            radius,
            state.speeds,
            recovery=recovery,
            detour_deg=detour_deg,
            need_stop=need_stop,
            brake_lead_override=0.0 if runup_to_jump else None,
        )
        self._record_move_progress(
            state, before_move, target, radius, pose_input_before, recovery, detour_deg, recovery_done,
        )
