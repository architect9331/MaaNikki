"""Cooperative timed movement, jump/float state machine, and stepping mixins."""
from __future__ import annotations

import math
from statistics import median
from task_control import task_time as time

from .engine_steering import _pause_generation, angle_delta, distance
from .models import NavigationError, Route


class Motion:
    """Cooperative timers: only the navigation thread may call Maa APIs.

    Agent reverse calls share a receive channel. A timer thread must not query
    stopping or submit inputs while another thread is receiving a screenshot.
    """

    JUMP_HOLD = 0.3
    JUMP_GAP = 0.1
    FLOAT_PRESS = 0.08
    AIR_JUMP_GAP = 0.36
    LIGHTSPOT_WAIT_TIMEOUT = 2.2
    LIGHTSPOT_POLL_INTERVAL = 0.10
    JUMP_PENDING = {"first", "second_wait", "second_hold", "third_wait", "third_hold"}

    def __init__(self, inputs, event=lambda value: None, *, lightspot_cancel_probe=None):
        self.inputs = inputs
        self.event = event
        self.lightspot_cancel_probe = lightspot_cancel_probe
        self.until = 0
        self.steer_keys = set()
        self.base_keys = ()
        self.lead_keys = None
        self.lead_until = 0.0
        self.last_turn_at = 0.0
        self.jump_state = "idle"
        self.jump_mode = "float"
        self.needs_third_float_press = False
        self.jump_at = 0
        self.float_entered_at = 0.0
        self.float_canceled_at = 0.0
        self.forward_started = None
        self.forward_seconds = 0
        self.last_stop = None
        self.generation = _pause_generation(inputs)

    def jump_cycle_seconds(self, *, single: bool = False) -> float:
        if single:
            return self.JUMP_HOLD
        base = self.JUMP_HOLD + self.JUMP_GAP + self.FLOAT_PRESS
        if self.needs_third_float_press:
            return base + self.AIR_JUMP_GAP + self.FLOAT_PRESS
        return base

    def _apply_keys(self, wanted_keys, now=None):
        now = time.monotonic() if now is None else now
        wanted = set(wanted_keys)
        # Release discontinued keys before pressing newly added keys so opposing
        # directions (e.g. A -> D or W -> S) are never held at the same time.
        for key in list(self.steer_keys - wanted):
            self.steer_keys.discard(key)
            if key in {"left", "right", "backward"}:
                self.last_turn_at = now
            self.inputs.key_up(key)
        for key in ("forward", "backward", "left", "right"):
            if key in wanted and key not in self.steer_keys:
                self.steer_keys.add(key)
                if key in {"left", "right", "backward"}:
                    self.last_turn_at = now
                self.inputs.key_down(key)
        if self.steer_keys & {"left", "right", "backward"}:
            self.last_turn_at = now

    def _finish_lead(self):
        if self.lead_keys is None:
            return
        self.lead_keys = None
        self.lead_until = 0.0
        if self.until:
            self._apply_keys(self.base_keys)

    def steer(
        self,
        keys,
        seconds,
        *,
        lead_keys=None,
        lead_seconds=0.0,
        trim_key=None,
        trim_seconds=0.0,
    ):
        if not math.isfinite(seconds) or seconds <= 0:
            raise NavigationError("移动时长无效。")
        generation = self.generation
        self.tick()
        if self.generation != generation:
            return
        now = time.monotonic()
        base = tuple(keys)
        if lead_keys is None and trim_key and trim_seconds > 0 and trim_key not in base:
            lead_keys = base + (trim_key,)
            lead_seconds = trim_seconds
        self.base_keys = base
        if lead_keys and lead_seconds > 0 and set(lead_keys) != set(base):
            self.lead_keys = tuple(lead_keys)
            self.lead_until = now + min(seconds, lead_seconds)
            active = self.lead_keys
        else:
            self.lead_keys = None
            self.lead_until = 0.0
            active = base
        if active and self.forward_started is None:
            self.forward_started = now
        self.until = now + seconds
        self._apply_keys(active, now)
        self.tick()

    def forward(self, seconds):
        if not math.isfinite(seconds) or seconds <= 0:
            raise NavigationError("前进时长无效。")
        self.steer(("forward",), seconds)

    def stop(self):
        deadline = self.until
        had_steer = bool(self.steer_keys) or self.forward_started is not None
        self.until = 0
        self.base_keys = ()
        self.lead_keys = None
        self.lead_until = 0.0
        started = time.monotonic()
        try:
            if self.steer_keys & {"left", "right", "backward"}:
                self.last_turn_at = started
            for key in list(self.steer_keys) or ["forward"]:
                self.steer_keys.discard(key)
                self.inputs.key_up(key)
        finally:
            self.steer_keys.clear()
            completed = time.monotonic()
            if had_steer and self.forward_started is not None:
                self.forward_seconds += completed - self.forward_started
                self.forward_started = None
                elapsed = completed - started
                self.last_stop = {
                    "release_seconds": elapsed,
                    "deadline_lateness": max(0, started - deadline) if deadline else 0,
                }
                self.event({"type": "forward_stop", **self.last_stop})

    def forward_elapsed(self):
        return self.forward_seconds + (
            time.monotonic() - self.forward_started
            if self.forward_started is not None
            else 0
        )

    def jump_transition(self, state, reason, **details):
        now = time.monotonic()
        self.event({
            "type": "jump_transition",
            "before": self.jump_state,
            "after": state,
            "phase_seconds": now - self.jump_at if self.jump_state != "idle" else None,
            "reason": reason,
            **details,
        })
        self.jump_state, self.jump_at = state, now
        if state == "air":
            self.float_entered_at = now
        elif state in {"first", "second_hold"}:
            self.float_canceled_at = 0.0

    def _cancel_float_sequence(self, reason: str, float_age: float) -> None:
        generation = self.generation
        min_age = 0.30 if self.needs_third_float_press else 0.38
        max_wait = 0.18 if self.needs_third_float_press else 0.28
        if 0.0 <= float_age < min_age:
            self.wait(min(max_wait, min_age - float_age))
            if self.generation != generation:
                return
        if self.lightspot_cancel_probe is not None:
            lightspot_active, landed = self.lightspot_cancel_probe()
            if landed:
                self.float_canceled_at = 0.0
                return
            if lightspot_active:
                wait_start = time.monotonic()
                polls = 1
                timed_out = False
                while time.monotonic() - wait_start < self.LIGHTSPOT_WAIT_TIMEOUT:
                    self.wait(self.LIGHTSPOT_POLL_INTERVAL)
                    if self.generation != generation:
                        return
                    lightspot_active, landed = self.lightspot_cancel_probe()
                    polls += 1
                    if landed or not lightspot_active:
                        break
                else:
                    timed_out = bool(lightspot_active)
                self.event({
                    "type": "lightspot_cancel_wait",
                    "reason": reason,
                    "waited_seconds": round(time.monotonic() - wait_start, 3),
                    "polls": polls,
                    "landed_during_wait": landed,
                    "timed_out": timed_out,
                })
                if landed:
                    self.float_canceled_at = 0.0
                    return
                if not timed_out:
                    self.wait(0.05)
                    if self.generation != generation:
                        return
        self.inputs.key_down("jump")
        pressed_at = time.monotonic()
        try:
            self.wait(self.FLOAT_PRESS)
        finally:
            self.inputs.key_up("jump")
            self.event({
                "type": "jump_cancel_input",
                "reason": reason,
                "held_seconds": time.monotonic() - pressed_at,
            })
        self.float_canceled_at = time.monotonic()

    def jump(self, wanted, walking, *, reason="route", walking_reliable=True, allow_air_jump=True, single=False):
        if not wanted:
            if self.jump_state == "idle":
                return False
            prev_state = self.jump_state
            prev_mode = self.jump_mode
            self.inputs.key_up("jump")
            now = time.monotonic()
            airborne = (not walking) if walking_reliable else (
                self.float_entered_at > 0 and now - self.float_entered_at < 2.15
            )
            cancel_float = (
                prev_state in {"second_hold", "third_hold", "air"}
                and prev_mode != "single"
                and airborne
            )
            float_age = (
                now - self.float_entered_at
                if prev_state == "air" and self.float_entered_at > 0
                else 0.0
            )
            self.jump_transition(
                "idle", reason, walking=walking,
                walking_reliable=walking_reliable, cancel_float=cancel_float,
                jump_mode=prev_mode,
            )
            if cancel_float:
                self._cancel_float_sequence(reason, float_age)
            elif prev_state in {"second_hold", "third_hold", "air"} or (
                prev_state in {"first", "second_wait", "third_wait", "single_air"}
                and walking_reliable and not walking
            ):
                self.float_canceled_at = now
            return False
        self.tick()
        now = time.monotonic()
        desired_mode = "single" if single else "float"
        ground_ready = walking or not walking_reliable or not allow_air_jump
        if walking_reliable:
            rejump_ready = walking and now - self.jump_at > 0.2
        elif self.jump_mode == "single":
            rejump_ready = now - self.jump_at >= 1.15
        else:
            rejump_ready = self.float_entered_at > 0 and now - self.float_entered_at >= 2.7
        if (self.jump_state == "idle" and ground_ready) or (
            self.jump_state in {"air", "single_air"} and rejump_ready
        ):
            self.jump_mode = desired_mode
            self.inputs.key_down("jump")
            self.jump_transition(
                "first", "ground_jump_down", walking=walking,
                walking_reliable=walking_reliable, jump_mode=desired_mode,
            )
            return True
        if (
            self.jump_state in {"idle", "single_air"}
            and walking_reliable
            and not walking
            and desired_mode == "float"
            and (self.jump_state == "idle" or allow_air_jump)
        ):
            self.jump_mode = "float"
            self.inputs.key_down("jump")
            self.jump_transition(
                "second_hold", "air_jump_down", walking=walking,
                walking_reliable=walking_reliable, jump_mode="float",
            )
            return True
        return False

    def tick(self):
        self.inputs.check()
        generation = _pause_generation(self.inputs)
        if generation != self.generation:
            self.generation = generation
            # A key-down RPC may itself have waited for focus restoration.
            # Release that input too; the caller must obtain a fresh pose.
            self.close()
            return
        now = time.monotonic()
        if self.steer_keys & {"left", "right", "backward"}:
            self.last_turn_at = now
        if self.until and now >= self.until:
            self.stop()
        elif self.lead_keys is not None and now >= self.lead_until:
            self._finish_lead()
        if self.jump_state == "first" and now - self.jump_at >= self.JUMP_HOLD:
            self.inputs.key_up("jump")
            if self.jump_mode == "single":
                self.jump_transition("single_air", "single_jump_up")
            else:
                self.jump_transition("second_wait", "first_jump_up")
        elif self.jump_state == "second_wait" and now - self.jump_at >= self.JUMP_GAP:
            self.inputs.key_down("jump")
            self.jump_transition("second_hold", "second_jump_down")
        elif self.jump_state == "second_hold" and now - self.jump_at >= self.FLOAT_PRESS:
            self.inputs.key_up("jump")
            if self.needs_third_float_press:
                self.jump_transition("third_wait", "air_jump_up")
            else:
                self.jump_transition("air", "second_jump_up")
        elif self.jump_state == "third_wait" and now - self.jump_at >= self.AIR_JUMP_GAP:
            self.inputs.key_down("jump")
            self.jump_transition("third_hold", "third_jump_down")
        elif self.jump_state == "third_hold" and now - self.jump_at >= self.FLOAT_PRESS:
            self.inputs.key_up("jump")
            self.jump_transition("air", "third_jump_up")

    def guard(self, blocking_seconds):
        """Keep cruising unless the next blocking read could miss release."""
        self.tick()
        while self.jump_state in self.JUMP_PENDING:
            self.wait(0.01)
        if self.lead_keys is not None and self.lead_until - time.monotonic() <= blocking_seconds:
            while self.lead_keys is not None and self.until:
                self.wait(min(0.015, max(0, self.lead_until - time.monotonic())))
        if self.until and self.until - time.monotonic() <= blocking_seconds:
            while self.until:
                self.wait(min(0.02, max(0, self.until - time.monotonic())))

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while True:
            self.tick()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(0.02, remaining))

    def close(self):
        self.until = 0
        self.base_keys = ()
        self.lead_keys = None
        self.lead_until = 0.0
        self.steer_keys.clear()
        if self.jump_state != "idle":
            prev_state = self.jump_state
            self.jump_transition("idle", "motion_close")
            if prev_state in {"second_hold", "air"}:
                self.float_canceled_at = time.monotonic()
        if self.forward_started is not None:
            self.forward_seconds += time.monotonic() - self.forward_started
        self.forward_started = None
        self.inputs.release()


class MotionMixin:
    """Ground/airborne detectors, jump cushion probing, and WASD/camera forward stepping."""

    # World-map units per second (1 map unit = 0.90m). Unpacked ground Jog/Run
    # is 5.00..6.67 u/s; Floating suits span 4.33 u/s (Bubble/Fairy/Phoenix) up
    # to 5.67..6.56 u/s (Paper Crane Base / LV4). Separate floors prevent wall
    # contact from inflating hold durations while letting float speeds adapt.
    MIN_PLANNING_SPEED = 6.0
    MIN_TRAVEL_SPEED = 5.0
    DEFAULT_JUMP_SPEED = 5.0
    MIN_JUMP_SPEED = 4.2

    def walking(self, *, image=None):
        detector = (
            self.walking_detector if self.walking_detector is not None
            else (self.point_action.rt.ui.walking if self.point_action is not None else None)
        )
        if detector is None:
            val = True
        elif image is not None:
            def _eval_with_image():
                try:
                    return bool(detector(image=image))
                except TypeError:
                    return bool(detector())
            val = bool(self.read_state("walking", _eval_with_image))
        else:
            val = bool(self.read_state("walking", detector))
        if val and (self.motion is None or self.motion.jump_state == "idle"):
            self.walking_reliable = True
        return val

    def _step_walking(self, pose, pause_generation, jumping: bool, motion) -> bool:
        """Reuse this tick's capture for walking() or skip on flat ground once calibrated."""
        if (
            not jumping
            and self.walking_reliable
            and motion.jump_state == "idle"
            and not self._segment_from_air
            and motion.float_canceled_at <= 0
        ):
            return True
        fresh_frame = self._fresh_obs_frame(pose, pause_generation)
        return self.walking(image=fresh_frame)

    def _lightspot_detector_fn(self):
        if self.lightspot_detector is not None:
            return self.lightspot_detector
        if self.point_action is not None:
            return getattr(self.point_action.rt.ui, "lightspot_jump_ready", None)
        return None

    def _lightspot_cancel_probe(self):
        """Read LightSpot-bounce and walking HUD icons from one fresh frame."""
        ls_fn = self._lightspot_detector_fn()
        if ls_fn is None:
            return False, False
        walk_fn = self.walking_detector or (
            self.point_action.rt.ui.walking if self.point_action is not None else None
        )
        frame = self.capture() if self.capture is not None else None

        def _call(fn):
            if fn is None:
                return False
            if frame is not None:
                try:
                    return bool(fn(image=frame))
                except TypeError:
                    pass
            return bool(fn())

        landed = _call(walk_fn)
        if landed:
            return False, True
        return _call(ls_fn), False

    def _cached_float_press_mode(self, generation: int) -> bool | None:
        from task_control import active_session
        session = active_session()
        if session is not None:
            cached = getattr(session, "_nav_float_press_cache", None)
            if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == generation:
                return bool(cached[1])
            return None
        return self._needs_third_float_press

    def _store_float_press_mode(self, generation: int, needs_third: bool) -> None:
        self._needs_third_float_press = bool(needs_third)
        from task_control import active_session
        session = active_session()
        if session is not None:
            setattr(session, "_nav_float_press_cache", (generation, bool(needs_third)))

    def _ensure_float_press_mode(self, motion: Motion, route: Route, generation: int, deadline: float) -> bool:
        """Auto-detect whether Float requires a 3rd jump press (v3.0 non-autofloat cushions)."""
        if not any(p.jump and not p.single_jump for p in route.points[self.current_index:]):
            return False
        cached = self._cached_float_press_mode(generation)
        if cached is not None:
            motion.needs_third_float_press = cached
            return True
        if self.walking_detector is None or not self.walking():
            motion.needs_third_float_press = False
            return False
        motion.stop()
        started = time.monotonic()
        landed_at: float | None = None
        needs_third = False
        try:
            self.inputs.key_down("jump")
            if self.pause(motion.JUMP_HOLD) is False:
                raise NavigationError("已停止导航。")
            self.inputs.key_up("jump")
            if self.pause(motion.JUMP_GAP) is False:
                raise NavigationError("已停止导航。")
            self.inputs.key_down("jump")
            if self.pause(motion.FLOAT_PRESS) is False:
                raise NavigationError("已停止导航。")
            self.inputs.key_up("jump")
            wait_rem = started + 1.55 - time.monotonic()
            if wait_rem > 0 and self.pause(wait_rem) is False:
                raise NavigationError("已停止导航。")
            while time.monotonic() <= started + 2.95:
                if self.stopped() or time.monotonic() >= deadline:
                    raise NavigationError("导航已停止或超时。")
                if _pause_generation(self.inputs) != generation:
                    return False
                if self.walking():
                    landed_at = time.monotonic() - started
                    needs_third = True
                    break
                if self.pause(0.08) is False:
                    raise NavigationError("已停止导航。")
            if not needs_third:
                self.inputs.key_down("jump")
                try:
                    self.pause(motion.FLOAT_PRESS)
                finally:
                    self.inputs.key_up("jump")
                land_deadline = time.monotonic() + 1.25
                while time.monotonic() < land_deadline:
                    if self.stopped() or time.monotonic() >= deadline:
                        raise NavigationError("导航已停止或超时。")
                    if _pause_generation(self.inputs) != generation:
                        return False
                    if self.walking():
                        break
                    if self.pause(0.08) is False:
                        raise NavigationError("已停止导航。")
        finally:
            self.inputs.key_up("jump")
        motion.needs_third_float_press = needs_third
        self._store_float_press_mode(generation, needs_third)
        self.event({
            "type": "jump_cushion_probe",
            "needs_third_float_press": needs_third,
            "elapsed_s": round(time.monotonic() - started, 3),
            "landed_at_s": round(landed_at, 3) if landed_at is not None else None,
        })
        return True

    def _initial_speeds(self):
        return {"travel": [self.MIN_PLANNING_SPEED], "jump": [self.DEFAULT_JUMP_SPEED]}

    def _planning_speed(self, mode: str, samples):
        floor = self.MIN_JUMP_SPEED if mode == "jump" else self.MIN_TRAVEL_SPEED
        return max(floor, median(samples))

    def _air_brake_lead(self, jumping: bool, velocity: float, *, need_stop: bool = False) -> float:
        """Reserve extra release lead for fast floating suits (e.g. Paper Crane 5.67..6.56 u/s)."""
        if not jumping or not need_stop:
            return 0.06
        return 0.06 + max(0.0, min(0.16, (velocity - 4.4) * 0.07))

    def _pre_jump_align_seconds(self, bearing: float, walking: bool, remaining: float, radius: float) -> float:
        """Align body facing on the ground before takeoff so slow-turning float suits stay straight."""
        if self.motion is None or self.motion.jump_state != "idle":
            return 0.0
        if self.walking_reliable and not walking:
            return 0.0
        if remaining <= radius + 0.35:
            return 0.0
        now = time.monotonic()
        if self._last_move_bearing is not None and now - self._last_move_at <= 0.45:
            turn_deg = abs(angle_delta(bearing, self._last_move_bearing))
        else:
            arrow = self.locator.heading_diagnostics.get("player_arrow", {}).get("heading")
            turn_deg = abs(angle_delta(bearing, arrow)) if arrow is not None else 60.0
        if turn_deg < 25.0:
            return 0.0
        return min(0.15, max(0.07, turn_deg / 540.0 + 0.03))

    def _float_landed(self, timeout=0.80):
        motion = self.motion
        if motion is None or motion.float_canceled_at <= 0:
            return True
        if not self.walking_reliable:
            return time.monotonic() - motion.float_canceled_at >= min(0.35, timeout)
        if time.monotonic() - motion.float_canceled_at >= timeout:
            motion.float_canceled_at = 0.0
            return True
        if self.walking():
            motion.float_canceled_at = 0.0
            return True
        return False

    def _wait_for_landing(self, timeout=0.80, *, generation=None, pause_generation=None, deadline=None):
        motion = self.motion
        if motion is None or motion.float_canceled_at <= 0:
            return True
        for _ in range(12):
            if self._float_landed(timeout):
                motion.float_canceled_at = 0.0
                return True
            if self.stopped() or (deadline is not None and time.monotonic() >= deadline):
                raise NavigationError("导航已停止或超时。")
            if generation is not None and getattr(self.inputs, "generation", 0) != generation:
                return False
            if pause_generation is not None and _pause_generation(self.inputs) != pause_generation:
                return False
            self.pause(0.08)
        motion.float_canceled_at = 0.0
        return True

    def _finish_step_motion(self, recovery, duration, generation, *, max_recovery_wait=1.15):
        motion = self.motion
        if recovery:
            self.pause(min(max_recovery_wait, duration + 0.20))
            motion.stop()
            motion.jump(
                False,
                self.walking(),
                reason="unstuck_complete",
                walking_reliable=self.walking_reliable,
            )
            if self.overlay:
                self.overlay.notify_motion(0.0, 0.0, False, cancel_jump=True)
            if motion.float_canceled_at > 0:
                self._wait_for_landing(0.70, generation=generation)
            self._segment_from_air = False
        elif motion.jump_state in motion.JUMP_PENDING:
            while motion.jump_state in motion.JUMP_PENDING:
                self.pause(0.01)
        else:
            motion.tick()

    def advance(
        self,
        pose,
        target,
        radius,
        speeds,
        *,
        recovery=False,
        detour_deg=0.0,
        need_stop=False,
        brake_lead_override=None,
    ):
        """Update continuous forward travel using capture-aligned feedback."""
        motion = self.motion
        pause_generation = _pause_generation(self.inputs)
        generation = getattr(self.inputs, "generation", 0)
        remaining = distance(pose, target)
        before_at, before_input = self.pose_at, self.pose_input
        jumping = target.jump or (recovery and (self.active_route is None or self.active_route.allow_recovery_jump))
        walking = self._step_walking(pose, pause_generation, jumping, motion)
        single_jump = target.single_jump and not recovery
        mode = "jump" if (jumping and not single_jump) else "travel"
        samples = speeds[mode]
        velocity = self._planning_speed(mode, samples)
        self.inputs.check()
        if _pause_generation(self.inputs) != pause_generation:
            motion.close()
            return pose, False
        advanced_seconds = max(0, motion.forward_elapsed() - before_input)
        bearing = (math.degrees(math.atan2(target.x - pose.x, pose.y - target.y)) + detour_deg) % 360
        brake_lead = (
            self._air_brake_lead(jumping, velocity, need_stop=need_stop)
            if brake_lead_override is None
            else float(brake_lead_override)
        )
        duration = remaining / velocity - advanced_seconds - brake_lead
        if duration <= 0 and advanced_seconds > 0:
            motion.stop()
            return self.observe((pose.x, pose.y)), False
        duration = max(0.04, duration)
        if recovery:
            min_recovery = 0.50 if detour_deg == 0.0 else 0.85
            duration = max(min_recovery, min(1.05, duration))
        align_lead = self._pre_jump_align_seconds(bearing, walking, remaining, radius) if jumping else 0.0
        if align_lead > 0 and duration < align_lead + 0.06:
            duration = align_lead + 0.06
        motion.forward(duration)
        self._last_move_bearing = bearing
        self._last_move_at = time.monotonic()
        if align_lead > 0:
            self.pause(align_lead)
        if _pause_generation(self.inputs) != pause_generation:
            motion.close()
            return pose, False
        started_jump = motion.jump(
            jumping,
            walking,
            reason="unstuck" if recovery else "segment",
            walking_reliable=self.walking_reliable,
            allow_air_jump=(not recovery and self._segment_from_air),
            single=single_jump,
        )
        if self.overlay:
            self.overlay.notify_motion(
                velocity, duration, jumping,
                move_heading=bearing, new_jump=started_jump, cancel_jump=not jumping,
            )
        self._finish_step_motion(recovery, duration, generation, max_recovery_wait=1.15)
        observed_at = time.monotonic()
        after = self.observe((pose.x, pose.y))
        observation_seconds = time.monotonic() - observed_at
        input_seconds = max(0, self.pose_input - before_input)
        displacement = distance(pose, after)
        measured = displacement / input_seconds if input_seconds > 0 else 0
        trusted = (
            generation == getattr(self.inputs, "generation", 0)
            and after.heading is not None
            and input_seconds >= 0.08
        )
        learned = trusted and displacement >= 0.3 and 0.5 <= measured <= 50
        if learned:
            speeds[mode] = (samples + [measured])[-5:]
        self.event({
            "type": "forward",
            "index": self.current_index,
            "duration": duration,
            "movement_mode": mode,
            "bearing": bearing,
            "jump": jumping,
            "walking": walking,
            "jump_state": motion.jump_state,
            "recovery": recovery,
            "planning_speed": velocity,
            "input_seconds": input_seconds,
            "observation_seconds": observation_seconds,
            "capture_interval": self.pose_at - before_at,
            "compensated_input_seconds": advanced_seconds,
            "before": [pose.x, pose.y],
            "after": [after.x, after.y],
            "remaining_before": remaining,
            "remaining_after": distance(after, target),
            "measured_speed": measured,
            "feedback_valid": learned,
        })
        return after, recovery

    def _wasd_reset_state(self, *, reset_snap_cooldown=True, preserve_move_bearing=False):
        self._wasd_sector_idx = None
        self._wasd_regime = None
        if not preserve_move_bearing:
            self._last_move_bearing = None
            self._last_move_at = -math.inf
        if reset_snap_cooldown:
            self._last_wasd_snap_at = -math.inf

    def _wasd_steer_plan(
        self,
        bearing,
        pose,
        remaining,
        tolerance,
        *,
        velocity,
        advanced_seconds,
        brake_lead=0.06,
        extra_cycle=0.0,
    ):
        """Synthesize any 360-degree relative bearing from adjacent 45-degree WASD chords."""
        phi = angle_delta(bearing, pose.heading)
        best_idx = min(
            range(len(self._WASD_SECTORS)),
            key=lambda idx: abs(angle_delta(phi, self._WASD_SECTORS[idx][0])),
        )
        if self._wasd_sector_idx is not None and self._wasd_sector_idx != best_idx:
            prev_err = abs(angle_delta(phi, self._WASD_SECTORS[self._wasd_sector_idx][0]))
            if prev_err <= 24.5:
                best_idx = self._wasd_sector_idx
        self._wasd_sector_idx = best_idx
        sector_deg, base_keys = self._WASD_SECTORS[best_idx]
        delta = angle_delta(phi, sector_deg)
        deadband = max(3.5, min(7.0, float(tolerance)))
        base_duration = remaining / velocity - advanced_seconds - brake_lead
        lead_keys = None
        lead_seconds = 0.0
        if abs(delta) <= deadband:
            self._wasd_regime = "sector"
        else:
            adj_idx = (best_idx + (1 if delta > 0 else -1)) % len(self._WASD_SECTORS)
            _, adj_keys = self._WASD_SECTORS[adj_idx]
            tan_d = math.tan(math.radians(min(24.5, abs(delta))))
            c45 = math.sqrt(0.5)
            weight = min(0.54, tan_d / (c45 + (1.0 - c45) * tan_d))
            obs_cost = max(0.12, min(0.32, self.read_costs.get("observe", 0.20)))
            if extra_cycle > 0.0:
                cycle = obs_cost + extra_cycle
                lead_seconds = max(0.03, min(0.45, weight * cycle))
                if base_duration > 0 and base_duration < cycle:
                    lead_seconds = min(lead_seconds, base_duration * weight)
            else:
                ideal_lead = (weight / max(0.10, 1.0 - weight)) * obs_cost
                lead_seconds = max(0.03, min(0.28, ideal_lead))
                if base_duration > 0 and base_duration < lead_seconds + obs_cost:
                    lead_seconds = min(lead_seconds, base_duration * weight)
            if lead_seconds >= 0.025 and (base_duration <= 0 or base_duration > 0.06):
                lead_keys = adj_keys
                self._wasd_regime = "blend"
            else:
                lead_seconds = 0.0
                self._wasd_regime = "sector"
        return phi, base_keys, lead_keys, lead_seconds, base_duration

    def wasd_advance(
        self,
        pose,
        target,
        radius,
        speeds,
        *,
        tolerance=5.0,
        recovery=False,
        detour_deg=0.0,
        need_stop=False,
        brake_lead_override=None,
    ):
        """Drive unified 360-degree closed-loop WASD steering with live minimap cone feedback."""
        motion = self.motion
        pause_generation = _pause_generation(self.inputs)
        generation = getattr(self.inputs, "generation", 0)
        remaining = distance(pose, target)
        before_at, before_input = self.pose_at, self.pose_input
        jumping = target.jump or (recovery and (self.active_route is None or self.active_route.allow_recovery_jump))
        walking = self._step_walking(pose, pause_generation, jumping, motion)
        single_jump = target.single_jump and not recovery
        mode = "jump" if (jumping and not single_jump) else "travel"
        samples = speeds[mode]
        velocity = self._planning_speed(mode, samples)
        self.inputs.check()
        if _pause_generation(self.inputs) != pause_generation:
            motion.close()
            return pose, False, (), 0.0
        advanced_seconds = max(0, motion.forward_elapsed() - before_input)
        base_bearing = math.degrees(math.atan2(target.x - pose.x, pose.y - target.y)) % 360
        bearing = (base_bearing + detour_deg) % 360
        brake_lead = (
            self._air_brake_lead(jumping and not single_jump, velocity, need_stop=need_stop)
            if brake_lead_override is None
            else float(brake_lead_override)
        )
        align_lead = self._pre_jump_align_seconds(bearing, walking, remaining, radius) if jumping else 0.0
        starting_ground_jump = (
            jumping
            and motion.jump_state == "idle"
            and (walking or not self.walking_reliable or recovery or not self._segment_from_air)
        )
        jump_cycle = (
            align_lead + motion.jump_cycle_seconds(single=single_jump)
            if starting_ground_jump
            else 0.0
        )
        phi, base_keys, lead_keys, lead_seconds, duration = self._wasd_steer_plan(
            bearing, pose, remaining, tolerance,
            velocity=velocity, advanced_seconds=advanced_seconds,
            brake_lead=brake_lead, extra_cycle=jump_cycle,
        )
        if duration <= 0 and advanced_seconds > 0:
            motion.stop()
            return self.observe((pose.x, pose.y)), False, base_keys, phi
        duration = max(0.04, duration)
        if recovery:
            min_recovery = 0.48 if detour_deg == 0.0 else 0.82
            duration = max(min_recovery, min(0.95, duration))
        if align_lead > 0 and duration < align_lead + 0.06:
            duration = align_lead + 0.06
        motion.steer(base_keys, duration, lead_keys=lead_keys, lead_seconds=lead_seconds)
        self._last_move_bearing = bearing
        self._last_move_at = time.monotonic()
        active_set = set(base_keys) | set(lead_keys or ())
        if active_set & {"left", "right", "backward"}:
            self.heading_turn_at = time.monotonic()
            self.heading_turn_input = motion.forward_elapsed()
        if align_lead > 0:
            self.pause(align_lead)
        if _pause_generation(self.inputs) != pause_generation:
            motion.close()
            return pose, False, base_keys, phi
        started_jump = False
        if jumping:
            started_jump = motion.jump(
                True,
                walking,
                reason="unstuck" if recovery else "segment",
                walking_reliable=self.walking_reliable,
                allow_air_jump=(not recovery and self._segment_from_air),
                single=single_jump,
            )
        elif motion.jump_state != "idle":
            motion.jump(
                False,
                walking,
                reason="segment",
                walking_reliable=self.walking_reliable,
            )
        if self.overlay:
            self.overlay.notify_motion(
                velocity, duration, jumping,
                move_heading=bearing, new_jump=started_jump, cancel_jump=not jumping,
            )
        self._finish_step_motion(recovery, duration, generation, max_recovery_wait=1.05)
        observed_at = time.monotonic()
        after = self.observe((pose.x, pose.y))
        observation_seconds = time.monotonic() - observed_at
        input_seconds = max(0, self.pose_input - before_input)
        displacement = distance(pose, after)
        measured = displacement / input_seconds if input_seconds > 0 else 0
        cam_rot = (
            round(angle_delta(after.heading, pose.heading), 1)
            if after.heading is not None and pose.heading is not None
            else None
        )
        trusted = (
            generation == getattr(self.inputs, "generation", 0)
            and after.heading is not None
            and input_seconds >= 0.08
        )
        learned = (
            trusted
            and lead_keys is None
            and abs(cam_rot or 0.0) <= 12.0
            and displacement >= 0.3
            and 0.5 <= measured <= 50
        )
        if learned:
            speeds[mode] = (samples + [measured])[-5:]
        self.event({
            "type": "forward",
            "index": self.current_index,
            "control": "wasd",
            "regime": self._wasd_regime,
            "keys": list(base_keys),
            "lead_keys": list(lead_keys) if lead_keys else None,
            "lead_seconds": round(lead_seconds, 3) if lead_keys else 0.0,
            "align_lead_seconds": round(align_lead, 3) if align_lead > 0 else 0.0,
            "phi": round(phi, 1),
            "camera_rotation": cam_rot,
            "duration": duration,
            "movement_mode": mode,
            "bearing": bearing,
            "jump": jumping,
            "walking": walking,
            "jump_state": motion.jump_state,
            "recovery": recovery,
            "planning_speed": velocity,
            "input_seconds": input_seconds,
            "observation_seconds": observation_seconds,
            "capture_interval": self.pose_at - before_at,
            "compensated_input_seconds": advanced_seconds,
            "before": [pose.x, pose.y],
            "after": [after.x, after.y],
            "remaining_before": remaining,
            "remaining_after": distance(after, target),
            "measured_speed": measured,
            "feedback_valid": learned,
        })
        return after, recovery, base_keys, phi
