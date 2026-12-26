"""Steering, camera calibration, heading confirmation, and WASD turning helpers."""
from __future__ import annotations

import math
from statistics import median
from task_control import task_time as time

from .geometry import segment_distance
from .models import NavigationError


class SceneUnavailable(NavigationError):
    """A temporary scene/map interruption, recoverable by the route loop."""


class HeadingUncertain(NavigationError):
    """Position is usable; confirm camera direction locally without opening a map."""


def distance(a, b):
    return math.hypot(a.x - b.x, a.y - b.y)


def angle_delta(target, current):
    return (target - current + 180) % 360 - 180


def _pause_generation(inputs):
    return getattr(inputs, "pause_generation", getattr(inputs, "generation", 0))


def crossed_waypoint(target, start, end, radius, pass_radius):
    """Use a wider pass margin only after crossing the target's closest point."""
    if start is None:
        return False
    closest = segment_distance(target, start, end)
    if closest <= radius:
        return True
    if closest > pass_radius:
        return False
    dx, dy = end.x - start.x, end.y - start.y
    # Both endpoints must straddle the perpendicular through the target. This
    # excludes standing still or merely approaching inside the wider margin.
    return (
        (target.x - start.x) * dx + (target.y - start.y) * dy > 0
        and (target.x - end.x) * dx + (target.y - end.y) * dy <= 0
    )


class SteeringMixin:
    """Camera calibration, heading confirmation, and WASD/mouse turning behavior."""

    CAMERA_SETTLE_SECONDS = 0.15
    CAMERA_PROBE_PIXELS = 180
    _WASD_SECTORS = (
        (0.0, ("forward",)),
        (45.0, ("forward", "right")),
        (90.0, ("right",)),
        (135.0, ("backward", "right")),
        (180.0, ("backward",)),
        (-135.0, ("backward", "left")),
        (-90.0, ("left",)),
        (-45.0, ("forward", "left")),
    )

    @staticmethod
    def require_heading(pose):
        if pose.heading is None:
            if pose.position_reliable:
                raise HeadingUncertain("小地图方向需要重新确认。")
            raise SceneUnavailable("小地图位置或主界面需要重新确认。")

    def _ensure_cursor_released(self):
        if self._cursor_released or getattr(self.inputs, "window_only", False):
            return
        if not self.inputs.controller.post_click_key(18).wait().succeeded:
            raise NavigationError("未能解除游戏光标模式，尚未开始移动。")
        self._cursor_released = True

    def camera(self, pixels):
        from .controller import MAX_CAMERA_PIXELS, relative_camera
        # Send the calibrated displacement, then verify the actual heading.
        # Keep an input bound for unusual sensitivity/calibration results.
        part = max(-MAX_CAMERA_PIXELS, min(MAX_CAMERA_PIXELS, round(pixels)))
        generation = getattr(self.inputs, "generation", 0)
        self.inputs.check()
        if getattr(self.inputs, "generation", 0) != generation:
            raise SceneUnavailable("游戏已恢复前台，重新确认位置和方向。")
        if part:
            self._ensure_cursor_released()
            if not relative_camera(self.inputs.controller, part, 0):
                raise NavigationError("转动镜头失败。")
        if part:
            self.heading_state.command(part, self.turn_ratio)
            self.heading_turn_at = time.monotonic()
            self.heading_turn_input = self.motion.forward_elapsed() if self.motion else 0
            if self.overlay and self.turn_ratio:
                self.overlay.notify_camera_turn(part / self.turn_ratio)
        return part

    def stable_heading(self, pose, *, deadline=None):
        gen_fn = (
            (lambda: _pause_generation(self.inputs))
            if self.use_wasd_steering
            else (lambda: getattr(self.inputs, "generation", 0))
        )
        generation = gen_fn()
        deadline = min(deadline, time.monotonic() + 2) if deadline is not None else time.monotonic() + 2
        stable_since = None
        origin = None
        lower = upper = 0.0
        first_poll = True
        while time.monotonic() < deadline:
            self.inputs.check()
            if self.stopped():
                raise NavigationError("已停止导航。")
            if not first_poll and self.pause(0.02) is False:
                raise NavigationError("已停止导航。")
            first_poll = False
            pose = self.observe((pose.x, pose.y), verify_heading=False)
            if gen_fn() != generation:
                raise SceneUnavailable("游戏已恢复前台，重新确认位置和方向。")
            if not pose.position_reliable:
                raise SceneUnavailable("小地图位置或主界面需要重新确认。")
            if pose.heading is None:
                stable_since = origin = None
                if time.monotonic() >= deadline:
                    break
                continue
            late = time.monotonic() >= deadline
            if late and stable_since is None:
                break
            now = self.pose_at
            offset = angle_delta(pose.heading, origin) if origin is not None else 0
            lower, upper = min(lower, offset), max(upper, offset)
            if stable_since is None or upper - lower >= 5:
                stable_since, origin, lower, upper = now, pose.heading, 0.0, 0.0
            if now - stable_since >= 0.2:
                evidence = self.heading_state.accept(pose.heading)
                self.event({
                    "type": "heading_confirmed",
                    **evidence,
                    "heading": pose.heading,
                    "stable_seconds": now - stable_since,
                })
                self.heading_last_frame = self.locator.last_frame
                self.heading_evidence_saved = False
                return pose
            if late:
                break
        self.event({"type": "heading_unstable", "diagnostics": dict(self.locator.heading_diagnostics)})
        raise HeadingUncertain("小地图方向未能稳定，已停止移动。")

    def recheck_heading(self, pose, deadline):
        """Keep the current position; reacquire a possibly user-changed camera."""
        if self.motion:
            self.motion.close()
        else:
            self.inputs.release()
        self.heading_recheck_count += 1
        if self.heading_recheck_count > 3:
            raise NavigationError("多次复核方向后仍无法继续前进，已停止路线。")
        self.event({"type": "heading_recheck_started", "attempt": self.heading_recheck_count})
        try:
            return self.stable_heading(pose, deadline=deadline)
        except HeadingUncertain:
            diagnostics = self.locator.heading_diagnostics
            method = diagnostics.get("method")
            probe_eligible = (
                (method == "cone_boundaries" and diagnostics.get("edges_supported") is False)
                or method == "heading_uncertain"
            )
            if (
                time.monotonic() >= deadline
                or not diagnostics.get("position_reliable")
                or not probe_eligible
            ):
                raise
            if not self.inputs.ready():
                raise SceneUnavailable("方向复核时主界面已变化。")
            probe_scale = 2 if self.heading_recheck_count >= 3 else 1
            if self.use_wasd_steering:
                direction = "left" if self.heading_recheck_count % 2 == 0 else "right"
                if self._can_middle_align():
                    hold_seconds = 0.15 if probe_scale == 1 else 0.22
                    self.event({
                        "type": "heading_visibility_probe",
                        "attempt": self.heading_recheck_count,
                        "key": direction,
                        "seconds": hold_seconds,
                        "middle_align": True,
                        "diagnostics": dict(diagnostics),
                    })
                    self._hold_wasd_chord((direction,), hold_seconds)
                    clicked = self._press_middle_align(with_cursor_pos=bool(self._middle_cursor_pos))
                    if not clicked and not self._middle_cursor_pos:
                        clicked = self._press_middle_align(with_cursor_pos=True)
                        if clicked:
                            self._middle_cursor_pos = True
                    self.heading_state.pending = False
                    self.heading_turn_at = time.monotonic()
                    self.heading_turn_input = self.motion.forward_elapsed() if self.motion else 0.0
                    if self.pause(0.18) is False:
                        raise NavigationError("已停止导航。")
                    confirmed = self.stable_heading(pose, deadline=deadline)
                    self.heading_ref_at = self.pose_at
                    self.heading_turn_at = self.pose_at
                    return confirmed
                hold_seconds = 0.22 * probe_scale
                self.event({
                    "type": "heading_visibility_probe",
                    "attempt": self.heading_recheck_count,
                    "key": direction,
                    "seconds": hold_seconds,
                    "diagnostics": dict(diagnostics),
                })
                self.inputs.hold(direction, hold_seconds, restore=False)
                self.heading_turn_at = time.monotonic()
                self.heading_turn_input = self.motion.forward_elapsed() if self.motion else 0.0
                return self.stable_heading(pose, deadline=deadline)
            probe = self.camera_probe_pixels * probe_scale * (-1 if self.heading_recheck_count % 2 == 0 else 1)
            self.event({
                "type": "heading_visibility_probe",
                "attempt": self.heading_recheck_count,
                "pixels": probe,
                "diagnostics": dict(diagnostics),
            })
            self.camera(probe)
            return self.stable_heading(pose, deadline=deadline)

    def calibrate(self, pose):
        ratios = []
        probe_pixels = self.CAMERA_PROBE_PIXELS
        for _ in range(6):
            before = pose.heading
            pixels = self.camera(probe_pixels)
            self.pause(0.3)
            pose = self.stable_heading(pose)
            delta = angle_delta(pose.heading, before)
            self.event({"type": "camera_probe", "pixels": pixels, "rotation": delta})
            if not 8 <= abs(delta) <= 90:
                ratios.clear()
                probe_pixels = (
                    min(1440, probe_pixels * 2)
                    if abs(delta) < 8
                    else max(22, probe_pixels // 2)
                )
                continue
            ratio = pixels / delta
            if ratios and (ratio * median(ratios) <= 0 or not 0.75 <= abs(ratio / median(ratios)) <= 1.33):
                ratios.clear()
            ratios.append(ratio)
            if len(ratios) >= 3 or (
                len(ratios) == 2 and max(map(abs, ratios)) / min(map(abs, ratios)) <= 1.15
            ):
                self.turn_ratio = median(ratios)
                self.camera_probe_pixels = probe_pixels
                self.event({"type": "camera_calibrated", "pixels_per_degree": self.turn_ratio})
                return pose
        raise NavigationError("镜头校准结果不稳定，请检查游戏前台和小地图显示。")

    def travel_tolerance(self, remaining, radius):
        """Account for small position changes in the near-point bearing."""
        spec = self.locator.spec
        if remaining > radius + 2:
            return spec.heading_tolerance_far
        slack = min(spec.heading_position_slack, radius * 0.25)
        uncertainty = math.degrees(math.atan2(slack, max(remaining, 0.01)))
        return max(spec.heading_tolerance_near, min(5.0, uncertainty))

    def _can_middle_align(self):
        """Return whether middle-click camera alignment is supported and not in cooldown."""
        if time.monotonic() < self._middle_disabled_until:
            return False
        if hasattr(self.inputs, "click_window_middle"):
            return True
        fg = getattr(self.inputs, "foreground", None)
        return bool(hasattr(self.inputs, "click_mouse") and callable(fg) and fg())

    def _press_middle_align(self, *, with_cursor_pos: bool) -> bool:
        """Click the middle mouse button without stealing OS focus."""
        if hasattr(self.inputs, "click_window_middle"):
            return bool(self.inputs.click_window_middle(self.pause, with_cursor_pos=with_cursor_pos))
        fg = getattr(self.inputs, "foreground", None)
        if hasattr(self.inputs, "click_mouse") and callable(fg) and fg():
            return bool(self.inputs.click_mouse(2))
        return False

    @classmethod
    def _nearest_wasd_sector(cls, delta: float):
        """Pick the closest 45-degree WASD chord for relative bearing `delta`."""
        return min(cls._WASD_SECTORS, key=lambda item: abs(angle_delta(delta, item[0])))

    def _hold_wasd_chord(self, chord, seconds: float):
        """Hold a 1- or 2-key WASD direction chord cleanly and release all movement keys afterward."""
        if not math.isfinite(seconds) or seconds <= 0:
            return
        if self.motion is not None:
            self.motion.steer(chord, seconds + 0.05)
            try:
                self.motion.wait(seconds)
            finally:
                self.motion.stop()
            return
        self.inputs.release()
        if hasattr(self.inputs, "_down") and hasattr(self.inputs, "bindings"):
            try:
                for key in chord:
                    self.inputs._down(self.inputs.bindings.get(key), restore=False)
                self.pause(seconds)
            finally:
                self.inputs.release()
            return
        self.inputs.hold(chord[0], seconds, restore=False)

    def _wasd_snap_camera(
        self,
        target_heading,
        pose,
        *,
        sector_deg=None,
        chord=None,
        pulse=None,
        stationary=False,
        deadline=None,
    ):
        """Orient the character with WASD, then middle-click to align the camera to character facing."""
        self.require_heading(pose)
        before_heading = pose.heading
        delta = angle_delta(target_heading, before_heading)
        if sector_deg is None or chord is None:
            sector_deg, chord = self._nearest_wasd_sector(delta)
        if pulse is None:
            pulse = 0.10 + 0.00083 * abs(sector_deg)
        generation = _pause_generation(self.inputs)
        self._hold_wasd_chord(chord, pulse)
        if _pause_generation(self.inputs) != generation:
            raise SceneUnavailable("游戏窗口状态已变化，重新确认位置和方向。")
        fg = getattr(self.inputs, "foreground", None)
        before_fg = bool(callable(fg) and fg())
        major_snap = abs(sector_deg) >= 35.0
        after = pose
        snapped = False
        for attempt in range(2):
            use_cursor = bool(self._middle_cursor_pos)
            clicked = self._press_middle_align(with_cursor_pos=use_cursor)
            if not clicked:
                if attempt == 0 and not before_fg and not use_cursor and major_snap:
                    self._middle_cursor_pos = True
                    continue
                if major_snap:
                    self._middle_consecutive_failures += 1
                    if self._middle_consecutive_failures >= 2:
                        self._middle_disabled_until = time.monotonic() + 20.0
                return after, False
            self.heading_state.pending = False
            self.heading_turn_at = time.monotonic()
            self.heading_turn_input = self.motion.forward_elapsed() if self.motion else 0.0
            if self.pause(0.18) is False:
                raise NavigationError("已停止导航。")
            after = self.stable_heading(pose, deadline=deadline)
            if _pause_generation(self.inputs) != generation:
                raise SceneUnavailable("游戏窗口状态已变化，重新确认位置和方向。")
            actual_rot = angle_delta(after.heading, before_heading)
            err_before = abs(delta)
            err_after = abs(angle_delta(target_heading, after.heading))
            if major_snap:
                rotated_enough = (
                    err_after <= err_before - 15.0
                    or (abs(actual_rot) >= 18.0 and (actual_rot * sector_deg > 0 or abs(sector_deg) >= 150.0))
                )
            else:
                rotated_enough = abs(actual_rot) >= 3.0 or err_after <= err_before - 2.0
            if rotated_enough:
                snapped = True
                break
            if major_snap and attempt == 0 and not before_fg and not use_cursor:
                self._middle_cursor_pos = True
                self._hold_wasd_chord(chord, min(pulse, 0.12))
                if _pause_generation(self.inputs) != generation:
                    raise SceneUnavailable("游戏窗口状态已变化，重新确认位置和方向。")
                continue
            if major_snap:
                self._middle_consecutive_failures += 1
                if self._middle_consecutive_failures >= 2:
                    self._middle_disabled_until = time.monotonic() + 20.0
            return after, False
        if snapped:
            if major_snap:
                self._middle_consecutive_failures = 0
            self.heading_ref_at = self.pose_at
            self.heading_turn_at = self.pose_at
            self.heading_turn_input = self.motion.forward_elapsed() if self.motion else 0.0
            if not stationary:
                self._last_wasd_snap_at = time.monotonic()
            actual_rot = angle_delta(after.heading, before_heading)
            if self.overlay:
                self.overlay.notify_camera_turn(actual_rot)
            self.event({
                "type": "wasd_middle_snap",
                "index": self.current_index,
                "target": target_heading,
                "before": before_heading,
                "after": after.heading,
                "sector": sector_deg,
                "chord": list(chord),
                "pulse": round(pulse, 3),
                "rotation": round(actual_rot, 1),
                "remaining_error": round(abs(angle_delta(target_heading, after.heading)), 1),
                "cursor_pos": bool(self._middle_cursor_pos),
                "stationary": stationary,
            })
        return after, snapped

    def _wasd_turn_stationary(self, target_heading, pose, *, tolerance=5):
        if self.motion:
            self.motion.stop()
        else:
            self.inputs.release()
        pose = self.stable_heading(pose)
        anchor = (pose.x, pose.y)
        turn_sign = None
        deadline = time.monotonic() + 15
        arrow = self.locator.heading_diagnostics.get("player_arrow", {}).get("heading")
        body_aligned = arrow is not None and abs(angle_delta(arrow, pose.heading)) <= 18.0
        micro_gain = 1.0
        prev_micro_delta = None
        sign_flips = 0
        micro_attempts = 0
        no_assist_pulses = 0
        try:
            for _ in range(16):
                self.inputs.check()
                delta = angle_delta(target_heading, pose.heading)
                if abs(delta) <= tolerance:
                    return pose
                if time.monotonic() >= deadline:
                    break
                if self._can_middle_align():
                    if abs(delta) > 22.5:
                        sector_deg, chord = self._nearest_wasd_sector(delta)
                        after, ok = self._wasd_snap_camera(
                            target_heading,
                            pose,
                            sector_deg=sector_deg,
                            chord=chord,
                            stationary=True,
                            deadline=deadline,
                        )
                        pose = after
                        if math.hypot(pose.x - anchor[0], pose.y - anchor[1]) > 2.2:
                            raise SceneUnavailable("原地按键转向时位置偏移过大，重新确认路线。")
                        if ok:
                            body_aligned = True
                            prev_micro_delta = None
                            if abs(angle_delta(target_heading, pose.heading)) <= tolerance:
                                return pose
                            continue
                    else:
                        if abs(delta) <= max(tolerance, 12.0) and (sign_flips >= 2 or micro_attempts >= 3):
                            return pose
                        if not body_aligned:
                            self._hold_wasd_chord(("forward",), 0.12)
                            body_aligned = True
                        if (
                            prev_micro_delta is not None
                            and delta * prev_micro_delta < 0
                            and abs(delta) + abs(prev_micro_delta) < 180
                        ):
                            sign_flips += 1
                            micro_gain = max(0.35, micro_gain * 0.6)
                        prev_micro_delta = delta
                        micro_attempts += 1
                        side = "right" if delta > 0 else "left"
                        pulse = max(0.028, min(0.08, abs(delta) / 360.0 * micro_gain))
                        after, ok = self._wasd_snap_camera(
                            target_heading,
                            pose,
                            sector_deg=delta,
                            chord=("forward", side),
                            pulse=pulse,
                            stationary=True,
                            deadline=deadline,
                        )
                        pose = after
                        if math.hypot(pose.x - anchor[0], pose.y - anchor[1]) > 2.2:
                            raise SceneUnavailable("原地按键转向时位置偏移过大，重新确认路线。")
                        if abs(angle_delta(target_heading, pose.heading)) <= tolerance:
                            return pose
                        if ok:
                            continue
                        if abs(angle_delta(target_heading, pose.heading)) <= max(tolerance, 12.0):
                            return pose
                        if micro_gain < 1.5:
                            micro_gain *= 1.35
                            continue
                tol = max(tolerance, 15.0)
                if abs(delta) <= tol:
                    return pose
                if abs(delta) >= 145.0:
                    if turn_sign is None:
                        turn_sign = 1 if delta >= 0 else -1
                elif abs(delta) < 120.0:
                    turn_sign = None
                effective_sign = turn_sign if turn_sign is not None else (1 if delta >= 0 else -1)
                side = "right" if effective_sign > 0 else "left"
                pulse = max(0.06, min(0.26, abs(delta) / 140.0))
                before = pose.heading
                self.inputs.hold(side, pulse, restore=False)
                self.heading_turn_at = time.monotonic()
                self.heading_turn_input = self.motion.forward_elapsed() if self.motion else 0.0
                self.pause(0.16)
                pose = self.stable_heading(pose, deadline=deadline)
                actual_rot = angle_delta(pose.heading, before)
                if math.hypot(pose.x - anchor[0], pose.y - anchor[1]) > 2.2:
                    raise SceneUnavailable("原地按键转向时位置偏移过大，重新确认路线。")
                self.event({
                    "type": "wasd_turn",
                    "index": self.current_index,
                    "target": target_heading,
                    "before": before,
                    "after": pose.heading,
                    "rotation": actual_rot,
                    "key": side,
                    "seconds": pulse,
                    "stationary": True,
                    "remaining_error": abs(angle_delta(target_heading, pose.heading)),
                    "tolerance": tol,
                })
                if abs(angle_delta(target_heading, pose.heading)) <= tol:
                    return pose
                if abs(actual_rot) < 1.5:
                    no_assist_pulses += 1
                    if no_assist_pulses >= 2:
                        if (
                            not getattr(self.inputs, "window_only", False)
                            and callable(getattr(self.inputs, "foreground", None))
                            and self.inputs.foreground()
                        ):
                            return self.turn(target_heading, pose, stationary=True, tolerance=tolerance, _allow_wasd=False)
                        raise NavigationError("后台对齐动作朝向需要鼠标中键重置视角，当前镜头水平辅助已关闭或未响应。")
                else:
                    no_assist_pulses = 0
            if abs(angle_delta(target_heading, pose.heading)) <= max(tolerance, 15.0):
                return pose
            raise NavigationError("WASD 未能调整至目标朝向，已停止移动。")
        except BaseException:
            self.inputs.release()
            raise

    def turn(self, target_heading, pose, *, stationary=False, tolerance=5, _allow_wasd=True):
        if _allow_wasd and self.use_wasd_steering:
            return self._wasd_turn_stationary(target_heading, pose, tolerance=tolerance)
        generation = getattr(self.inputs, "generation", 0)
        previous_delta = None
        correction_gain = 1.0
        self.require_heading(pose)
        if abs(angle_delta(target_heading, pose.heading)) <= tolerance:
            return pose
        if (
            not stationary
            and self.turn_ratio is not None
            and self.motion
            and self.motion.until
            and abs(angle_delta(target_heading, pose.heading)) < 45
        ):
            self.motion.guard(self.read_costs.get("observe", 0.3) * 1.25 + 0.15)
        if (
            not stationary
            and self.turn_ratio is not None
            and self.motion
            and self.motion.until
            and abs(angle_delta(target_heading, pose.heading)) < 45
        ):
            if getattr(self.inputs, "generation", 0) != generation:
                raise SceneUnavailable("游戏已恢复前台，重新确认位置和方向。")
            delta = angle_delta(target_heading, pose.heading)
            previous_delta = delta
            pixels = self.camera(delta * self.turn_ratio)
            expected_rotation = pixels / self.turn_ratio
            after = self.observe((pose.x, pose.y))
            if getattr(self.inputs, "generation", 0) != generation:
                raise SceneUnavailable("游戏已恢复前台，重新确认位置和方向。")
            if (
                after.heading is None
                and after.position_reliable
                and self.heading_state.pending
                and self.locator.heading_diagnostics.get("method") == "heading_discontinuity"
            ):
                after = self.stable_heading(after)
            self.require_heading(after)
            self.event({
                "type": "camera_turn",
                "index": self.current_index,
                "target": target_heading,
                "before": pose.heading,
                "after": after.heading,
                "pixels": pixels,
                "rotation": angle_delta(after.heading, pose.heading),
                "gain": correction_gain,
                "expected_rotation": expected_rotation,
                "feedback_valid": self.heading_state.feedback_valid,
                "stationary": False,
                "tolerance": tolerance,
            })
            if abs(angle_delta(target_heading, after.heading)) <= tolerance:
                return after
            pose = after
        if self.motion:
            self.motion.stop()
        else:
            self.inputs.key_up("forward")
        try:
            pose = self.stable_heading(pose)
            if self.turn_ratio is None:
                pose = self.calibrate(pose)
            deadline = time.monotonic() + 25
            unresponsive = 0
            for _ in range(24):
                self.inputs.check()
                delta = angle_delta(target_heading, pose.heading)
                if abs(delta) <= tolerance:
                    return pose
                if time.monotonic() >= deadline:
                    break
                if previous_delta is not None and delta * previous_delta < 0 and abs(delta) + abs(previous_delta) < 180:
                    correction_gain = max(0.125, correction_gain * 0.5)
                elif previous_delta is not None and delta * previous_delta > 0 and abs(delta) < abs(previous_delta):
                    correction_gain = min(1.0, correction_gain * 1.5)
                previous_delta = delta
                before = pose.heading
                step_deg = max(-90.0, min(90.0, delta * correction_gain))
                pixels = self.camera(step_deg * self.turn_ratio)
                expected_rotation = pixels / self.turn_ratio
                pose = self.stable_heading(pose)
                actual = angle_delta(pose.heading, before)
                self.event({
                    "type": "camera_turn",
                    "index": self.current_index,
                    "target": target_heading,
                    "before": before,
                    "after": pose.heading,
                    "pixels": pixels,
                    "rotation": actual,
                    "gain": correction_gain,
                    "stationary": True,
                    "expected_rotation": expected_rotation,
                    "feedback_valid": self.heading_state.feedback_valid,
                    "remaining_error": abs(angle_delta(target_heading, pose.heading)),
                    "tolerance": tolerance,
                })
                if abs(angle_delta(target_heading, pose.heading)) <= tolerance:
                    return pose
                if abs(actual) < 0.5:
                    unresponsive += 1
                    if unresponsive >= 3:
                        raise NavigationError("镜头连续没有响应转向，已停止移动。")
                else:
                    unresponsive = 0
                    measured = pixels / actual
                    if (
                        self.heading_state.feedback_valid
                        and measured * self.turn_ratio > 0
                        and 8 <= abs(actual) <= 90
                        and 0.75 <= abs(measured / self.turn_ratio) <= 1.33
                    ):
                        self.turn_ratio = 0.8 * self.turn_ratio + 0.2 * measured
            raise NavigationError("镜头未能稳定朝向路线，已停止移动。")
        except BaseException:
            self.inputs.release()
            raise

    def face_heading(self, heading, *, tolerance=5):
        """Turn the camera, then align the stationary character for an action."""
        if type(heading) not in (int, float) or not math.isfinite(heading) or not 0 <= heading < 360:
            raise NavigationError("动作朝向须为 0–360 度范围内的有效角度（不含 360）。")
        self.inputs.check()
        gen_fn = (
            (lambda: _pause_generation(self.inputs))
            if self.use_wasd_steering
            else (lambda: getattr(self.inputs, "generation", 0))
        )
        generation = gen_fn()
        if self.motion:
            self.motion.stop()
            if self.motion.jump_state != "idle":
                self.motion.jump(
                    False,
                    self.walking(),
                    reason="point_facing",
                    walking_reliable=self.walking_reliable,
                )
            if self.overlay:
                self.overlay.notify_motion(0.0, 0.0, False, cancel_jump=True)
        else:
            self.inputs.release()
        previous = self.locator.previous
        if previous is None:
            raise NavigationError("缺少已确认的位置，未调整动作朝向。")
        pose = self.observe((previous.x, previous.y))
        pose = self.turn(heading, pose, stationary=True, tolerance=tolerance)
        if gen_fn() != generation:
            raise SceneUnavailable("游戏已恢复前台，重新确认位置和方向。")
        timing = self.inputs.face_camera()
        after = self.observe((pose.x, pose.y))
        error = abs(angle_delta(heading, after.heading)) if after.heading is not None else None
        effective_tol = (
            max(tolerance, 12.0 if self._can_middle_align() else 15.0)
            if self.use_wasd_steering
            else tolerance
        )
        confirmed = gen_fn() == generation and error is not None and error <= effective_tol
        self.event({
            "type": "character_facing",
            "source": "route_heading",
            "target": heading,
            "camera_heading": after.heading,
            "camera_error": error,
            "before": [pose.x, pose.y],
            "after": [after.x, after.y],
            "displacement": distance(pose, after),
            "camera_confirmed": confirmed,
            **timing,
        })
        if not confirmed:
            raise SceneUnavailable("动作前的镜头朝向未能保持稳定，未开始交互。")
        return after
