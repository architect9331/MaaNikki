"""Camera-aligned forward movement coordinator and compatibility facade."""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from task_control import task_time as time

from .engine_motion import Motion, MotionMixin
from .engine_recovery import RecoveryMixin
from .engine_steering import (
    HeadingUncertain,
    SceneUnavailable,
    SteeringMixin,
    _pause_generation,
    angle_delta,
    crossed_waypoint,
    distance,
)
from .heading import HeadingContinuity
from .geometry import nearest_route_point
from .models import NavigationError, NavigationStuckError, Point, Route
from .vision import Locator, Pose

__all__ = [
    "SceneUnavailable",
    "HeadingUncertain",
    "distance",
    "angle_delta",
    "_pause_generation",
    "crossed_waypoint",
    "Motion",
    "Navigator",
]


@dataclass
class _FollowState:
    pose: Pose
    last_good: Pose
    stuck_anchor: Pose
    stuck_since: float
    detour_hold_until: float
    best_distance: float
    speeds: dict
    generation: int
    index: int = 0
    last: Pose | None = None
    blocked_steps: int = 0
    unstuck_attempts: int = 0
    prepared_index: int | None = None
    scene_interrupted: bool = False
    scene_retries: int = 0
    heading_rechecks: int = 0
    rejoin: Point | None = None
    map_checked: bool = False
    turnback_since: float | None = None
    probed_cushion: bool = False


class Navigator(SteeringMixin, MotionMixin, RecoveryMixin):
    """Coordinates minimap observation, steering, motion timers, and route following."""

    def __init__(
        self,
        locator: Locator,
        inputs,
        capture,
        stopped,
        pause,
        event=lambda value: None,
        point_action=None,
        waypoint=None,
        walking=None,
        lightspot_ready=None,
        page_detector=None,
        point_prepare=None,
        route_branch=None,
        relocalize=None,
        scene_recovery=None,
        overlay=None,
        wasd_mode: bool | None = None,
    ):
        self.locator, self.inputs, self.capture, self.stopped, self._pause, self.event = (
            locator, inputs, capture, stopped, pause, event,
        )
        self.point_action, self.waypoint = point_action, waypoint
        self.point_prepare = point_prepare
        self.route_branch = route_branch
        self.walking_detector = walking
        self.lightspot_detector = lightspot_ready
        self.page_detector = page_detector
        self.overlay = overlay
        self.wasd_mode = bool(getattr(inputs, "window_only", False)) if wasd_mode is None else bool(wasd_mode)
        self.turn_ratio = None
        self.camera_probe_pixels = self.CAMERA_PROBE_PIXELS
        self.motion = None
        self.walking_reliable = False
        self._needs_third_float_press: bool | None = None
        self._segment_from_air = False
        self.next_skip_check = 0
        self.next_toast_check = 0
        self.relocalize = relocalize
        self.scene_recovery = scene_recovery
        self.map_recoveries = 0
        self.relocalized = False
        self.read_costs = {}
        self.pose_at = time.monotonic()
        self.pose_input = 0.0
        self.heading_state = HeadingContinuity()
        self.heading_turn_at = -math.inf
        self.heading_turn_input = 0.0
        self.heading_ref_at = -math.inf
        self.heading_last_frame = None
        self.heading_evidence_saved = False
        self.heading_recheck_count = 0
        self.current_index = 0
        self.active_route = None
        self._wasd_sector_idx: int | None = None
        self._wasd_regime = None
        self._last_move_bearing: float | None = None
        self._last_move_at = -math.inf
        self._middle_cursor_pos = False
        self._middle_consecutive_failures = 0
        self._middle_disabled_until = -math.inf
        self._last_wasd_snap_at = -math.inf
        self._cursor_released = False
        self._last_obs_frame = None
        self._last_obs_page_ready: bool | None = None
        self._last_obs_at = -math.inf
        self._last_obs_pose = None
        self._last_obs_gen = None
        self._last_obs_ready_consumed = True

    def close(self):
        """Release overlay window/thread and cached reference frames idempotently."""
        overlay = self.overlay
        if overlay is not None:
            self.overlay = None
            overlay.close()
        self.heading_last_frame = None
        self._last_obs_frame = None
        self._last_obs_pose = None
        self._last_obs_ready_consumed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    @property
    def use_wasd_steering(self):
        """Use WASD steering only while no foreground mouse/camera phase is active."""
        if not self.wasd_mode:
            return False
        from task_control import active_session
        session = active_session()
        return not (session is not None and session._foreground_required_depth > 0)

    def pause(self, seconds):
        return self.motion.wait(seconds) if self.motion else self._pause(seconds)

    def read_state(self, name, callback):
        """Budget blocking recognition while retaining continuous travel."""
        if self.motion:
            self.motion.guard(self.read_costs.get(name, 0.2) * 1.25 + 0.03)
        begin = time.monotonic()
        try:
            return callback()
        finally:
            self.read_costs[name] = max(self.read_costs.get(name, 0) * 0.8, time.monotonic() - begin)
            if self.motion:
                self.motion.tick()

    def _verify_observed_heading(self, pose: Pose, frame, input_begin: float) -> Pose:
        evidence = self.heading_state.evidence(pose.heading)
        arrow = self.locator.heading_diagnostics.get("player_arrow", {}).get("heading")
        wasd_steering = self.use_wasd_steering
        straight_motion = (not wasd_steering) or (
            self.motion is not None
            and self.motion.steer_keys == {"forward"}
            and self.pose_at - self.motion.last_turn_at >= 0.35
        )
        arrow_ready = bool(
            straight_motion
            and self.motion
            and self.motion.forward_started is not None
            and self.pose_at - self.motion.forward_started >= 0.25
            and self.pose_at - self.heading_turn_at >= 0.25
            and input_begin - self.heading_turn_input >= 0.25
        )
        corroborated = arrow_ready and arrow is not None and abs(angle_delta(arrow, pose.heading)) <= 8
        wasd_camera_active = bool(
            wasd_steering
            and self.motion is not None
            and (
                bool(self.motion.steer_keys & {"left", "right", "backward"})
                or self.pose_at - self.motion.last_turn_at <= 0.85
            )
        )
        wasd_ref_at = self.heading_ref_at if self.heading_ref_at > -math.inf else self.heading_turn_at
        wasd_tol = (
            max(18.0, min(68.0, 200.0 * max(0.05, self.pose_at - wasd_ref_at) + 12.0))
            if wasd_camera_active
            else None
        )
        wasd_agrees = bool(
            wasd_tol is not None
            and self.heading_state.reference is not None
            and abs(angle_delta(pose.heading, self.heading_state.reference)) <= wasd_tol
        )
        self.locator.heading_diagnostics["continuity"] = {
            **evidence,
            "arrow_ready": arrow_ready,
            "arrow_corroborated": corroborated,
            **({"wasd_tol": round(wasd_tol, 1), "wasd_agrees": wasd_agrees} if wasd_tol is not None else {}),
        }
        if not evidence["agrees"] and not corroborated and not wasd_agrees:
            self.locator.heading_diagnostics.update(method="heading_discontinuity", raw_heading=pose.heading)
            return replace(pose, heading=None)
        self.heading_state.accept(pose.heading)
        self.heading_ref_at = self.pose_at
        self.heading_last_frame = frame
        return pose

    def observe(self, hint, *, commit=True, reset_continuity=False, verify_heading=True):
        self.inputs.check()
        if self.heading_state.pending:
            remaining = self.heading_turn_at + self.CAMERA_SETTLE_SECONDS - time.monotonic()
            if remaining > 0 and self.pause(remaining) is False:
                raise NavigationError("已停止导航。")
        if self.motion:
            self.motion.guard(self.read_costs.get("observe", 0.3) * 1.25 + 0.03)
        begin = time.monotonic()
        input_begin = self.motion.forward_elapsed() if self.motion else 0
        frame = self.capture()
        if (
            frame is not None
            and self.overlay is not None
            and getattr(self.overlay, "is_presenting", lambda: False)()
            and int(frame.max()) == 0
        ):
            self.overlay.hide()
            self.pause(0.08)
            begin = time.monotonic()
            retry = self.capture()
            if retry is not None and int(retry.max()) > 0:
                self.overlay.disable_for_capture()
                frame = retry
            elif retry is not None:
                frame = retry
        self.pose_at = (begin + time.monotonic()) / 2
        self.pose_input = (input_begin + self.motion.forward_elapsed()) / 2 if self.motion else 0
        if self.motion:
            self.motion.tick()
        if self.motion and self.point_action and time.monotonic() >= self.next_skip_check:
            self.next_skip_check = time.monotonic() + 0.2
            result = self.point_action.rt.recognize("MaaNikki_Energy_SkipReward", image=frame) if frame is not None else None
            self.motion.tick()
            if result and result.hit:
                self.motion.close()
                self.inputs.check()
                if not self.point_action.rt.key("skip", 0.5):
                    raise NavigationError("未能跳过获取提示。")
                self.event({"type": "route_reward_skipped"})
                self.locator.heading_diagnostics = {"method": "reward_overlay"}
                anchor = hint if hint is not None else ((self.locator.previous.x, self.locator.previous.y)
                                                       if self.locator.previous else (0.0, 0.0))
                self._last_obs_frame = None
                self._last_obs_page_ready = False
                self._last_obs_pose = None
                self._last_obs_ready_consumed = True
                return Pose(anchor[0], anchor[1], 0.0, 0.0, None, 0.0, False)
        page_ready = self.page_detector(frame) if self.page_detector else self.inputs.ready()
        if not page_ready:
            if self.motion:
                self.motion.close()
            self.locator.last_frame = frame
            self.locator.heading_diagnostics = {"method": "page_unavailable"}
            previous = self.locator.previous
            anchor = (previous.x, previous.y) if previous else (hint or (0.0, 0.0))
            pose = Pose(anchor[0], anchor[1], 0.0, 0.0, None, 0.0, False)
        else:
            if self.locator.previous is None or reset_continuity:
                self.heading_state.reset()
                self.heading_last_frame = None
                self.heading_turn_at = self.heading_ref_at = self.pose_at
                self.heading_turn_input = input_begin
            pose = self.locator.locate(
                frame,
                hint,
                search_radius=26,
                commit=commit,
                reset_continuity=reset_continuity,
                progress=self.motion.tick if self.motion else None,
            )
            if pose.heading is not None and verify_heading:
                pose = self._verify_observed_heading(pose, frame, input_begin)
            if pose.heading is None:
                if self.motion:
                    self.motion.close()
                if pose.position_reliable:
                    self.save_heading_evidence(frame)
        if self.motion:
            self.motion.tick()
        if (
            page_ready
            and frame is not None
            and self.point_action is not None
            and hasattr(self.point_action, "poll_gingerbread_transit")
            and time.monotonic() >= self.next_toast_check
        ):
            self.next_toast_check = time.monotonic() + 0.45
            self.point_action.poll_gingerbread_transit(frame, pose)
            if self.motion:
                self.motion.tick()
        if self.overlay:
            if page_ready and pose.position_reliable and self.active_route is not None:
                self.overlay.publish_route(self.active_route, self.current_index, pose)
            else:
                self.overlay.hide()
        self.event({
            "type": "pose",
            **pose.dict(),
            "capture_age_seconds": time.monotonic() - self.pose_at,
            "input_since_capture": max(0, self.motion.forward_elapsed() - self.pose_input) if self.motion else 0,
        })
        obs_done = time.monotonic()
        self.read_costs["observe"] = max(self.read_costs.get("observe", 0) * 0.8, obs_done - begin)
        self._last_obs_frame = frame
        self._last_obs_page_ready = bool(page_ready)
        self._last_obs_at = obs_done
        self._last_obs_pose = pose
        self._last_obs_gen = _pause_generation(self.inputs)
        self._last_obs_ready_consumed = False
        return pose

    def _fresh_obs_frame(self, pose, generation, *, max_age: float = 0.35):
        if (
            self._last_obs_frame is not None
            and self._last_obs_pose is pose
            and self._last_obs_gen == generation
            and time.monotonic() - self._last_obs_at <= max_age
        ):
            return self._last_obs_frame
        return None

    def _consume_ready_state(self, pose, generation, *, max_age: float = 0.35) -> bool:
        """Reuse page readiness verified by this tick's observe() to avoid a 2nd capture."""
        if (
            self._last_obs_page_ready is not None
            and self._last_obs_pose is pose
            and self._last_obs_gen == generation
            and time.monotonic() - self._last_obs_at <= max_age
        ):
            if self._last_obs_page_ready:
                return True
            if not self._last_obs_ready_consumed:
                self._last_obs_ready_consumed = True
                return False
        return bool(self.read_state("ready", self.inputs.ready))

    def _validate_route(self, route: Route) -> None:
        if route.map_id != self.locator.spec.id:
            raise NavigationError("路线使用的地图不匹配。")
        if any(p.action for p in route.points) and self.point_action is None:
            raise NavigationError("本路线包含任务动作，请从对应日常任务执行。")
        movement = self.inputs.bindings.movement()
        jump = self.inputs.bindings.get("jump")
        if any(p.jump for p in route.points) and jump.kind == "key" and jump.code in movement:
            raise NavigationError("跳跃按键不能与移动方向相同，请检查游戏键位设置。")

    def _quota_reached_in_transit(self, state: _FollowState) -> bool:
        if not (
            self.point_action is not None
            and getattr(self.point_action, "gingerbread_proximity", False)
            and hasattr(self.point_action, "quota_reached")
            and self.point_action.quota_reached()
        ):
            return False
        self.motion.stop()
        if self.motion.jump_state != "idle":
            self.motion.jump(
                False,
                self.walking(image=self._fresh_obs_frame(state.pose, state.generation)),
                reason="quota_reached",
                walking_reliable=self.walking_reliable,
            )
        if self.overlay:
            self.overlay.notify_motion(0.0, 0.0, False, cancel_jump=True)
        self.event({
            "type": "quota_reached_in_transit",
            "index": state.index,
            "count": self.point_action.count,
            "quota": self.point_action.quota,
        })
        return True

    def _prepare_waypoint_if_needed(self, state: _FollowState, target: Point) -> bool:
        """Run optional point_prepare hook (e.g. mid-route teleport) and report whether to re-loop."""
        if state.rejoin is not None or not self.point_prepare or state.prepared_index == state.index:
            return False
        if self.point_prepare(target, state.pose):
            self.locator.reset()
            state.pose = self.observe((target.x, target.y))
            state.last_good = state.pose
            state.stuck_anchor, state.stuck_since, state.detour_hold_until = state.pose, time.monotonic(), 0.0
            self._wasd_reset_state()
            self._cursor_released = False
            self._segment_from_air = False
            self.motion.float_canceled_at = 0.0
            state.best_distance = distance(state.pose, target)
            state.map_checked = False
            state.last = None
            state.heading_rechecks = 0
            state.speeds = self._initial_speeds()
        state.prepared_index = state.index
        return state.pose.heading is None or _pause_generation(self.inputs) != state.generation

    def _waypoint_radii(self, state: _FollowState, target: Point, route: Route):
        spec = self.locator.spec
        proximity_action = bool(
            state.rejoin is None
            and self.point_action is not None
            and hasattr(self.point_action, "is_gingerbread_proximity_point")
            and self.point_action.is_gingerbread_proximity_point(target)
        )
        if proximity_action:
            radius = max(target.radius, 4.5)
        else:
            radius = min(target.radius, 1) if target.action == "bottle" else target.radius
        pass_radius = radius
        precise = bool(target.action) or state.rejoin is not None or state.index == len(route.points) - 1
        if not precise and radius <= 1:
            pass_radius *= max(spec.transit_radius_scale, spec.transit_pass_radius_scale)
            radius *= spec.transit_radius_scale
        crossed = (
            not precise
            and state.last is not None
            and crossed_waypoint(target, state.last, state.pose, radius, pass_radius)
        )
        return radius, pass_radius, precise, crossed, proximity_action

    def _settle_precise_arrival(
        self,
        state: _FollowState,
        target: Point,
        radius: float,
        pass_radius: float,
        proximity_action: bool,
    ) -> bool:
        """Stop motion and wait for pose stability/landing at precise waypoints."""
        motion = self.motion
        arrival_pose = state.pose
        is_wait = (
            state.rejoin is None
            and target.action == "wait"
            and not (target.params or {}).get("compare_map_positions")
        )
        broad_wait = (is_wait and radius >= 2.8) or proximity_action
        accept_radius = (
            radius + 1.5 if proximity_action
            else (radius + 1.1 if broad_wait else (radius + 0.25 if is_wait else radius))
        )
        motion.stop()
        if motion.jump_state != "idle":
            motion.jump(
                False,
                self.walking(image=self._fresh_obs_frame(state.pose, state.generation)),
                reason="waypoint_arrival",
                walking_reliable=self.walking_reliable,
            )
        if self.overlay:
            self.overlay.notify_motion(0.0, 0.0, False, cancel_jump=True)
        settle_tol = 1.0 if broad_wait else (0.8 if is_wait else max(0.15, min(0.4, radius * 0.25)))
        # Quick initial settle check (0.04s) followed by 0.08s steps up to
        # ~0.28s (or ~0.68s after canceling Float) so stationary arrivals
        # do not stall behind a fixed 0.12s blind sleep.
        prev_pose = state.pose
        settle_steps = 9 if motion.float_canceled_at > 0 else 4
        landed = True
        confirmed = state.pose
        step_drift = 0.0
        settled = False
        for settle_i in range(settle_steps):
            self.pause(0.04 if settle_i == 0 else 0.08)
            confirmed = self.observe((prev_pose.x, prev_pose.y))
            step_drift = distance(prev_pose, confirmed)
            settled = step_drift <= settle_tol
            landed = self._float_landed(0.80)
            if (
                confirmed.heading is None
                or distance(confirmed, target) > accept_radius
                or (settled and landed)
                or _pause_generation(self.inputs) != state.generation
            ):
                break
            prev_pose = confirmed
        settled = settled and landed
        if settled:
            motion.float_canceled_at = 0.0
            self._segment_from_air = False
        self.event({
            "type": "arrival_check",
            "index": state.index,
            "target": [target.x, target.y],
            "radius": radius,
            "accept_radius": accept_radius,
            "before_stop": [arrival_pose.x, arrival_pose.y],
            "after_stop": [confirmed.x, confirmed.y],
            "drift": distance(arrival_pose, confirmed),
            "step_drift": step_drift,
            "settled": settled,
            "landed": landed,
            "remaining": distance(confirmed, target),
            "stop": motion.last_stop,
        })
        state.pose = confirmed
        state.last = None
        if (
            state.pose.heading is None
            or distance(state.pose, target) > accept_radius
            or not settled
            or _pause_generation(self.inputs) != state.generation
        ):
            if _pause_generation(self.inputs) == state.generation and (
                distance(state.pose, target) > accept_radius or not settled
            ):
                if state.turnback_since is None:
                    state.turnback_since = time.monotonic()
                self.event({
                    "type": "turnback",
                    "index": state.index,
                    "reason": "braking_overshoot",
                    "closest_dist": round(distance(arrival_pose, target), 3),
                    "remaining": round(distance(state.pose, target), 3),
                    "configured_radius": round(target.radius, 3),
                    "radius": round(radius, 3),
                    "pass_radius": round(pass_radius, 3),
                    "precise": True,
                    "pose": [round(state.pose.x, 3), round(state.pose.y, 3)],
                })
            return False
        return True

    def _transition_to_next_waypoint(
        self,
        state: _FollowState,
        route: Route,
        target: Point,
        crossed: bool,
        deadline: float,
    ) -> None:
        motion = self.motion
        next_point = route.points[state.index + 1]
        next_bearing = math.degrees(math.atan2(next_point.x - state.pose.x, state.pose.y - next_point.y)) % 360
        had_motion = bool(motion.until or motion.steer_keys)
        aligned_runup = False
        if target.jump != next_point.jump or (target.jump and target.single_jump != next_point.single_jump):
            if not next_point.jump or (not target.single_jump and next_point.single_jump):
                motion.stop()
                if motion.jump_state != "idle":
                    motion.jump(
                        False,
                        self.walking(image=self._fresh_obs_frame(state.pose, state.generation)),
                        reason="segment_end",
                        walking_reliable=self.walking_reliable,
                    )
                if self.overlay:
                    self.overlay.notify_motion(0.0, 0.0, False, cancel_jump=True)
                waited = motion.float_canceled_at > 0
                self._wait_for_landing(0.80, pause_generation=state.generation, deadline=deadline)
                self._segment_from_air = False
                if had_motion and not waited:
                    self.pause(0.2)
            else:
                if had_motion and distance(state.pose, next_point) >= 4.0:
                    if self.use_wasd_steering:
                        aligned_runup = (
                            self._last_move_bearing is not None
                            and abs(angle_delta(next_bearing, self._last_move_bearing)) <= 25.0
                        )
                    elif state.pose.heading is not None:
                        aligned_runup = abs(angle_delta(next_bearing, state.pose.heading)) <= 16.0
                self._segment_from_air = False
                if not aligned_runup:
                    motion.stop()
                    if had_motion:
                        self.pause(0.22)
        else:
            if had_motion and not self.use_wasd_steering and state.pose.heading is not None:
                if abs(angle_delta(next_bearing, state.pose.heading)) >= 45:
                    motion.stop()
            elif (
                had_motion
                and self.use_wasd_steering
                and target.jump
                and next_point.jump
                and self._last_move_bearing is not None
                and abs(angle_delta(next_bearing, self._last_move_bearing)) >= 55
            ):
                motion.stop()
            self._segment_from_air = bool(
                target.jump
                and motion.float_canceled_at <= 0
                and (
                    motion.jump_state != "idle"
                    or (
                        crossed
                        and self.walking_reliable
                        and not self.walking(image=self._fresh_obs_frame(state.pose, state.generation))
                    )
                )
            )

    def _handle_waypoint_arrival(
        self,
        state: _FollowState,
        route: Route,
        target: Point,
        radius: float,
        pass_radius: float,
        precise: bool,
        crossed: bool,
        proximity_action: bool,
        deadline: float,
    ) -> tuple[bool, Route]:
        """Process arrival at ``target``. Returns ``(done, route)``."""
        motion = self.motion
        state.heading_rechecks = 0
        if precise and not self._settle_precise_arrival(state, target, radius, pass_radius, proximity_action):
            return False, route
        if state.rejoin is not None:
            motion.close()
            state.rejoin = None
            state.last = None
            state.turnback_since = None
            state.stuck_anchor, state.stuck_since, state.detour_hold_until = state.pose, time.monotonic(), 0.0
            self._wasd_reset_state()
            self._segment_from_air = False
            state.blocked_steps, state.unstuck_attempts = 0, 0
            state.best_distance = distance(state.pose, route.points[state.index])
            self.event({"type": "route_rejoined", "index": state.index, **state.pose.dict()})
            return False, route
        state.scene_retries = 0
        self.heading_recheck_count = 0
        turnback_elapsed = (
            round(time.monotonic() - state.turnback_since, 3)
            if state.turnback_since is not None
            else 0.0
        )
        state.turnback_since = None
        self.event({
            "type": "waypoint",
            "index": state.index,
            "total": len(route.points) - 1,
            "pose": state.pose.dict(),
            "target": [target.x, target.y],
            "configured_radius": target.radius,
            "radius": radius,
            "pass_radius": pass_radius,
            "precise": precise,
            "remaining": distance(state.pose, target),
            "crossed": crossed,
            "turnback_seconds": turnback_elapsed,
        })
        if self.waypoint and self.waypoint(target) == "done":
            return True, route
        if target.action:
            motion.stop()
            if motion.jump_state != "idle":
                motion.jump(
                    False,
                    self.walking(image=self._fresh_obs_frame(state.pose, state.generation)),
                    reason="point_action",
                    walking_reliable=self.walking_reliable,
                )
            if self.overlay:
                self.overlay.notify_motion(0.0, 0.0, False, cancel_jump=True)
            outcome = self.point_action(target)
            if outcome == "done":
                return True, route
            self.locator.reset()
            state.pose = self.observe((target.x, target.y))
            state.stuck_anchor, state.stuck_since, state.detour_hold_until = state.pose, time.monotonic(), 0.0
            self._wasd_reset_state()
            self._cursor_released = False
            self._segment_from_air = False
            motion.float_canceled_at = 0.0
            if self.route_branch:
                replacement = self.route_branch(route, state.index)
                if replacement is not None:
                    self.event({
                        "type": "route_branch",
                        "source": route.id,
                        "destination": replacement.id,
                        "index": state.index,
                    })
                    route = replacement
                    self.active_route = route
        elif state.index + 1 < len(route.points):
            self._transition_to_next_waypoint(state, route, target, crossed, deadline)
        state.index += 1
        self.current_index = state.index
        if self.overlay and state.pose.position_reliable:
            self.overlay.publish_route(route, state.index, state.pose)
        if state.index < len(route.points):
            state.stuck_anchor, state.stuck_since, state.detour_hold_until = state.pose, time.monotonic(), 0.0
            self._wasd_reset_state(
                reset_snap_cooldown=False,
                preserve_move_bearing=not target.action,
            )
            state.blocked_steps, state.unstuck_attempts = 0, 0
            state.best_distance = distance(state.pose, route.points[state.index])
            state.map_checked = False
        state.last = None
        return False, route

    def _compute_stop_and_runup(self, state: _FollowState, route: Route, target: Point, base_bearing: float, precise: bool):
        need_stop = precise
        runup_to_jump = False
        if not need_stop and state.rejoin is None and state.index + 1 < len(route.points):
            nxt = route.points[state.index + 1]
            if target.jump != nxt.jump or (target.jump and target.single_jump != nxt.single_jump):
                if (not target.jump or target.single_jump) and nxt.jump and distance(target, nxt) >= 4.0:
                    nxt_bearing = math.degrees(math.atan2(nxt.x - target.x, target.y - nxt.y)) % 360
                    runup_tol = 25.0 if self.use_wasd_steering else 16.0
                    if abs(angle_delta(nxt_bearing, base_bearing)) <= runup_tol:
                        runup_to_jump = True
                        need_stop = False
                    else:
                        need_stop = True
                else:
                    need_stop = True
            elif target.jump:
                nxt_bearing = math.degrees(math.atan2(nxt.x - target.x, target.y - nxt.y)) % 360
                need_stop = abs(angle_delta(nxt_bearing, base_bearing)) >= 45.0
        return need_stop, runup_to_jump

    def _follow_iteration(self, state: _FollowState, route: Route, origin: Point, deadline: float) -> tuple[bool, Route]:
        """Run one iteration of the route-following state machine. Returns ``(done, route)``."""
        motion = self.motion
        self.current_index = state.index
        if self.stopped() or time.monotonic() >= deadline:
            raise NavigationError("导航已停止或超时。")
        if self._quota_reached_in_transit(state):
            return True, route
        motion.tick()
        current_generation = _pause_generation(self.inputs)
        if current_generation != state.generation:
            self._handle_generation_reset(state, route, current_generation)
            return False, route
        target = state.rejoin or route.points[state.index]
        page_ready = None
        if not state.scene_interrupted and state.pose.heading is None and state.pose.position_reliable:
            page_ready = self._consume_ready_state(state.pose, state.generation)
            if page_ready:
                self._recover_heading_in_follow(state, deadline)
                return False, route
        if state.scene_interrupted or state.pose.heading is None or not (
            page_ready if page_ready is not None else self._consume_ready_state(state.pose, state.generation)
        ):
            self._recover_scene_in_follow(state, route, deadline)
            return False, route
        if _pause_generation(self.inputs) != state.generation:
            return False, route
        if not motion.until and motion.forward_elapsed() - self.pose_input > 0.02:
            state.last, state.pose = state.pose, self.observe((state.pose.x, state.pose.y))
            return False, route
        state.last_good = state.pose
        if self._prepare_waypoint_if_needed(state, target):
            return False, route
        if state.rejoin is None and state.index == 0 and distance(state.pose, origin) > route.start_radius:
            raise NavigationError("当前位置不在路线起点附近，未开始移动，请先传送或手动到达起点。")
        if not state.probed_cushion:
            state.probed_cushion = True
            if self._ensure_float_press_mode(motion, route, state.generation, deadline):
                state.stuck_since = time.monotonic()
                if _pause_generation(self.inputs) != state.generation:
                    return False, route
        radius, pass_radius, precise, crossed, proximity_action = self._waypoint_radii(state, target, route)
        if distance(state.pose, target) <= radius or crossed:
            return self._handle_waypoint_arrival(
                state, route, target, radius, pass_radius, precise, crossed, proximity_action, deadline,
            )
        if target.jump and motion.jump_state == "idle" and motion.float_canceled_at > 0 and not self._float_landed(0.80):
            if self._wait_for_landing(0.80, pause_generation=state.generation, deadline=deadline):
                self._segment_from_air = False
                state.pose = self.observe((state.pose.x, state.pose.y))
                state.last = None
            return False, route
        relocalized, recovery, detour_deg, remaining_distance = self._evaluate_stuck_and_detour(
            state, route, target, radius, deadline,
        )
        if relocalized:
            return False, route
        base_bearing = math.degrees(math.atan2(target.x - state.pose.x, state.pose.y - target.y)) % 360
        bearing = (base_bearing + detour_deg) % 360
        tolerance = self.travel_tolerance(remaining_distance, radius)
        need_stop, runup_to_jump = self._compute_stop_and_runup(state, route, target, base_bearing, precise)
        self._check_pass_miss(state, target, radius, pass_radius, precise, bearing, tolerance, remaining_distance)
        if self.use_wasd_steering:
            self._step_wasd_follow(
                state, target, radius, tolerance, recovery, detour_deg, need_stop, runup_to_jump, deadline,
            )
        else:
            self._step_camera_follow(
                state, target, radius, pass_radius, precise, bearing, tolerance,
                remaining_distance, recovery, detour_deg, need_stop, runup_to_jump, deadline,
            )
        return False, route

    def _route_entry(self, route: Route, pose: Pose) -> tuple[int, Point | None]:
        match = nearest_route_point(pose, route.points)
        if not pose.position_reliable or match is None or match.distance > route.start_radius:
            raise NavigationError("准备后未能确认角色仍在路线附近，未开始移动。")
        # At the start of a lap, small errors towards the final segment must
        # not make a closed loop finish immediately.
        origin = route.points[0]
        at_start = distance(pose, origin) <= min(origin.radius, route.start_radius)
        index = 0 if at_start else match.index
        # A small amount of localization noise past a turn must not skip an
        # interaction (including multiple commands recorded at that same point).
        # Only the start guard above may select point zero.
        while index > 1 and route.points[index].action != "teleport":
            previous = route.points[index - 1]
            if not previous.action or distance(pose, previous) > previous.radius:
                break
            index -= 1
        target = route.points[index]
        radius = min(target.radius, 2.0)
        rejoin = None
        if (index == match.index and match.distance > radius
                and distance(match, target) > radius):
            # Walk to the projection without firing the next point's jump or action.
            rejoin = Point(match.x, match.y, radius)
        self.event({"type": "route_entry", "index": index, "distance": match.distance,
                    "projection": [match.x, match.y], "via_projection": rejoin is not None})
        return index, rejoin

    def follow(self, route: Route, *, entry_pose: Pose | None = None):
        self._validate_route(route)
        deadline = time.monotonic() + route.timeout
        origin = route.points[0]
        spec = self.locator.spec
        self.event({
            "type": "navigation_profile",
            "map": route.map_id,
            "steering": "wasd" if self.use_wasd_steering else "camera",
            "transit_radius_scale": spec.transit_radius_scale,
            "transit_pass_radius_scale": spec.transit_pass_radius_scale,
            "heading_tolerance_far": spec.heading_tolerance_far,
            "heading_tolerance_near": spec.heading_tolerance_near,
            "heading_position_slack": spec.heading_position_slack,
        })
        self._wasd_reset_state()
        self._cursor_released = False
        anchor = entry_pose or origin
        pose = self.observe((anchor.x, anchor.y))
        motion = Motion(
            self.inputs,
            self.event,
            lightspot_cancel_probe=(
                self._lightspot_cancel_probe if self._lightspot_detector_fn() is not None else None
            ),
        )
        self.motion = motion
        if self.point_action:
            self.point_action.motion = motion
            self.point_action.navigator = self
        try:
            index, rejoin = 0, None
            if entry_pose is not None:
                # Opening a map or configuring equipment can separate prepare
                # from movement by several seconds. Recheck the actual position.
                if not pose.position_reliable:
                    pose = self.reacquire_position(entry_pose, deadline)
                index, rejoin = self._route_entry(route, pose)
            self.current_index = index
            self.active_route = route
            if self.overlay and pose.position_reliable:
                self.overlay.publish_route(route, index, pose)
            self.heading_recheck_count = 0
            self._segment_from_air = False
            state = _FollowState(
                index=index,
                rejoin=rejoin,
                pose=pose,
                last_good=pose,
                stuck_anchor=pose,
                stuck_since=time.monotonic(),
                detour_hold_until=0.0,
                best_distance=distance(pose, rejoin or route.points[index]),
                speeds=self._initial_speeds(),
                generation=_pause_generation(self.inputs),
            )
            self.inputs.check()
            if not self.use_wasd_steering:
                self._ensure_cursor_released()
            while state.index < len(route.points):
                done, route = self._follow_iteration(state, route, origin, deadline)
                if done:
                    break
            self.event({"type": "arrived", **state.pose.dict()})
            return state.pose
        finally:
            self.close()
            try:
                motion.close()
            finally:
                self.motion = None
                if self.point_action:
                    self.point_action.motion = None
                    self.point_action.navigator = None
