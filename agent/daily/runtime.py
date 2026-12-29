from __future__ import annotations

from contextlib import contextmanager, nullcontext
import json
import math
import re
import time as wall_time
import weakref

import cv2

from account_state import AccountState
from client_config import logs_dir, node_action_params as parameters
from diagnostics import FailureEvidence
from file_io import write_json
from game_keys import Binding, GameKeys
from game_view import ALLOWED_FRAME_SIZES, is_clipped_game_frame, require_game_frame
from message_log import write_message
import navigation.controller as _nav_controller
from navigation.models import NavigationError, load_route
from performance import count, measure
from tall_window import (
    BASE_CAPTURE_HEIGHT,
    BASE_CAPTURE_WIDTH,
    TALL_CAPTURE_HEIGHT,
    TALL_CAPTURE_WIDTH,
    clamp_capture_park_point,
    ensure_16_9_window,
    is_auto_adjust_resolution_enabled,
    is_capture_point_safe,
)
from task_control import ForegroundChanged, active_session, task_time as time

from .planner import Card
from .runtime_energy import run_energy_supplement
from .runtime_interactions import (
    CHAT_FRIENDS_BUTTON_ROI,
    CHAT_LIST_ROI,
    GRAMOPHONE_ALBUM_SLOTS,
    GRAMOPHONE_CENTER_TRACK_ROI,
    GRAMOPHONE_MAIN_ACTION_ROI,
    GRAMOPHONE_MODAL_ACTION_ROI,
    GRAMOPHONE_MODAL_ALBUM_BADGE_ROI,
    GRAMOPHONE_MODAL_TITLE_ROI,
    GRAMOPHONE_SWITCH_BTN_ROI,
    GRAMOPHONE_TITLE_ROI,
    GRAMOPHONE_TRACK_CANDIDATE_YS,
    GRAMOPHONE_TRACK_CLICK_X,
    INTERACTION_ROI,
    PROMPTS,
    RuntimeInteractionsMixin,
)
from .runtime_navigation import (
    execute_navigate as _execute_navigate,
    flush_route_telemetry as _flush_route_telemetry,
    is_usable_route as _is_usable_route,
)
from .settings import ROOT, foreground_inputs


RESOURCE = ROOT / "resource"


class Runtime:
    OBSERVATION_MAX_AGE = .25

    def __init__(self, context):
        self.context = context
        session = active_session()
        self.controller = session.controller if session else context.tasker.controller
        self.navigation_inputs = None
        self._bg_adapter = None
        self.navigation_halted = False
        self.game_keys = GameKeys(context)
        self._observations = []
        self._focus_generation = 0
        self._pause_generation = 0
        self._stale_images = []
        self._frame_validated = False
        self._capture_size = None
        self._evidence = None
        self._account_uid = None
        self._account_generation = None
        self._account_pause_generation = None
        self._account_mismatch = False
        self._frame_incomplete = False
        self._work_area_warned = False
        self._pending_route_telemetry = None
        if session is not None:
            session.ensure_hud()
        from .ui import GameUI
        self.ui = GameUI(self, RESOURCE)

    @property
    def stopped(self):
        if self.navigation_halted:
            return True
        session = active_session()
        return session.stopped() if session else self.context.tasker.stopping

    def background_mode(self):
        session = active_session()
        if session is not None and session.context is self.context:
            return session._background_mode()
        try:
            return parameters(self.context, "MaaNikki_FocusLost").get("mode") == "background"
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return False

    def _active_inputs(self):
        if self.navigation_inputs is not None:
            return self.navigation_inputs
        session = active_session()
        if session is not None:
            return session.adapter
        if self.background_mode():
            if self._bg_adapter is None:
                self._bg_adapter = _nav_controller.BackgroundInput(
                    self.controller, lambda: self.stopped, bindings=self.game_keys
                )
            return self._bg_adapter
        return None

    @staticmethod
    def _use_window_input(inputs):
        return bool(
            getattr(inputs, "window_only", False)
            and (not inputs.foreground() or not foreground_inputs())
        )

    @contextmanager
    def foreground_task(self, reason="当前操作需要使用前台鼠标或视角控制"):
        """Grab and auto-refocus game foreground until this mouse-dependent phase finishes."""
        session = active_session()
        if not self.background_mode() or session is None:
            with (session.foreground_required() if session is not None else nullcontext()):
                yield
            return
        outermost = session._foreground_required_depth == 0
        inputs = self._active_inputs()
        was_background = outermost and inputs is not None and not inputs.foreground()
        if outermost:
            self.log(
                f"{reason}，正在抢占并将游戏保持在前台，完成后自动恢复后台模式。",
                detail=not was_background,
                ui_text=f"{reason}：临时切回游戏前台",
                live=True,
            )
        with session.foreground_required(message=f"{reason}，正在自动拉回游戏前台并保持至本阶段结束。"):
            active = self._active_inputs()
            if active is not None:
                active.check(require_foreground=True)
            else:
                session.wait(require_foreground=True)
            try:
                yield
            finally:
                if outermost and not self.stopped:
                    self.log("前台鼠标操作阶段已结束，恢复后台运行模式。", detail=True)

    def _seamless_background(self):
        session = active_session()
        if session is None or not session._background_active() or session._foreground_required_depth > 0:
            return False
        inputs = self._active_inputs()
        if inputs is not None:
            return bool(getattr(inputs, "window_only", False) and inputs.capturable())
        return bool(session._background_observation)

    def observation_generation(self):
        return self._pause_generation if self._seamless_background() else self._focus_generation

    def check_focus(self):
        session = active_session()
        if session is None or self.stopped:
            return False
        session.wait(self.navigation_inputs)
        pause_generation = getattr(session, "pause_generation", session.generation)
        if self._pause_generation != pause_generation:
            self._pause_generation = pause_generation
        resumed = self._focus_generation != session.generation
        if resumed:
            self._focus_generation = session.generation
            self.invalidate_frame()
        return resumed

    def image_current(self, image):
        before_obs = self.observation_generation()
        resumed = self.check_focus()
        if image is None:
            return True
        self._stale_images = [ref for ref in self._stale_images if ref() is not None]
        if resumed and (self.observation_generation() != before_obs or not self._seamless_background()):
            self._stale_images.append(weakref.ref(image))
        return not any(ref() is image for ref in self._stale_images)

    @staticmethod
    def _check_inputs(inputs, session):
        """Check input readiness while honoring non-intrusive background observation."""
        if session is not None and session._background_observation:
            inputs.check(require_foreground=False)
        else:
            inputs.check()

    def pause(self, seconds):
        self.invalidate_frame()
        if self.stopped:
            return False
        session = active_session()

        def check_gate():
            if self.navigation_halted:
                return
            inputs = self._active_inputs()
            if inputs is not None:
                self._check_inputs(inputs, session)
            elif session is not None:
                session.wait()

        with measure("wait"):
            if session is None:
                if seconds > 0:
                    wall_time.sleep(seconds)
            else:
                time.sleep_for(seconds, check=check_gate, aborted=lambda: self.navigation_halted)
        return not self.stopped

    @contextmanager
    def observe(self, *, fresh=False):
        """Share pixels only within one explicit, read-only decision."""
        if self._observations and not fresh:
            yield
            return
        state = {"image": None, "captured": False, "captured_at": 0.0}
        self._observations.append(state)
        try:
            yield
        finally:
            self._observations.pop()

    def invalidate_frame(self):
        for state in self._observations:
            state.update(image=None, captured=False)

    def frame(self):
        if self.stopped:
            return None
        self.check_focus()
        if not self._observations:
            return self.capture()
        state = self._observations[-1]
        expired = state["captured"] and time.monotonic()-state["captured_at"] > self.OBSERVATION_MAX_AGE
        if not state["captured"] or expired:
            if expired:
                count("capture.expired")
            state["image"] = self.capture()
            state["captured"] = True
            state["captured_at"] = time.monotonic()
        else:
            count("capture.reused")
        return state["image"]

    def log(self, text, *, detail=False, ui_text=None, live=False):
        stopped = self.stopped
        display = None if detail or stopped else (text if ui_text is None else ui_text)
        saved = write_message(text, display)
        # A failed detail file must not silently swallow diagnostic messages.
        if not stopped and (display or not saved):
            payload = display if saved else text
            if live and saved and display:
                payload = f"[[LIVE]]{display}"
            self.context.run_task("MaaNikki_Daily_Message", {
                "MaaNikki_Daily_Message": {"focus": {
                    "Node.Action.Starting": payload}}})
        session = active_session()
        if session is not None and not detail and not stopped and display:
            clean = display.strip()
            if (clean
                    and not clean.startswith(("游戏已", "游戏窗口已", "当前操作需要使用前台", "前台鼠标操作阶段已结束"))
                    and "正在抢占并将游戏保持在前台" not in clean):
                session.set_step_text(clean)

    @property
    def evidence(self):
        session = active_session()
        if session:
            return session.evidence
        if self._evidence is None:
            self._evidence = FailureEvidence()
        return self._evidence

    def diagnostic(self, stage, reason, *, image=None, details=None):
        return self.evidence.save(stage, reason, image=image, details=details,
                                  generation=self._focus_generation)

    @staticmethod
    def _target_point(target, label):
        if not isinstance(target, (list, tuple)) or len(target) not in (2, 4):
            raise ValueError(f"{label}必须是坐标或矩形。")
        point = list(target[:2])
        if len(target) == 4:
            point = [target[0]+target[2]/2, target[1]+target[3]/2]
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in point):
            raise ValueError(f"{label}无效。")
        return [round(value) for value in point]

    def set_capture_size(self, size):
        if size is None:
            self._capture_size = None
        else:
            self._capture_size = (int(size[0]), int(size[1]))

    def _pointer_guard_context(self, inputs=None):
        hwnd = getattr(inputs, "hwnd", None)
        if not hwnd:
            try:
                info = self.controller.info
                if isinstance(info, dict):
                    hwnd = info.get("hwnd") or info.get("handle")
            except Exception:
                hwnd = None
        cap_size = self._capture_size
        if cap_size is None:
            if (TALL_CAPTURE_WIDTH, TALL_CAPTURE_HEIGHT) in ALLOWED_FRAME_SIZES:
                cap_size = (TALL_CAPTURE_WIDTH, TALL_CAPTURE_HEIGHT)
            else:
                cap_size = (BASE_CAPTURE_WIDTH, BASE_CAPTURE_HEIGHT)
        return hwnd, cap_size

    def _validate_pointer_targets(self, action, fields, inputs=None, *, require_work_area=None):
        hwnd, cap_size = self._pointer_guard_context(inputs)
        if action in {"Click", "TouchMove", "Scroll"}:
            candidates = [("target", fields.get("target"))]
        elif action == "Swipe":
            candidates = [("begin", fields.get("begin")), ("end", fields.get("end"))]
        else:
            return cap_size
        tried_adjust = False
        for label, raw in candidates:
            safe = is_capture_point_safe(
                hwnd,
                raw,
                capture_size=cap_size,
                margin_px=4,
                require_work_area=require_work_area,
            )
            if (
                not safe
                and not tried_adjust
                and cap_size == (BASE_CAPTURE_WIDTH, BASE_CAPTURE_HEIGHT)
                and is_auto_adjust_resolution_enabled(self.context)
            ):
                tried_adjust = True
                ensure_16_9_window(
                    self.controller,
                    context=self.context,
                    hwnd=hwnd,
                    notify=self.log,
                    write_log=False,
                    fit_work_area=True,
                )
                self.invalidate_frame()
                hwnd, cap_size = self._pointer_guard_context(inputs)
                safe = is_capture_point_safe(
                    hwnd,
                    raw,
                    capture_size=cap_size,
                    margin_px=4,
                    require_work_area=require_work_area,
                )
            if not safe:
                write_message(
                    f"已拦截超出安全可点击工作区的输入：action={action}, field={label}, target={raw}, cap_size={cap_size}",
                    None,
                )
                if not self._work_area_warned:
                    self._work_area_warned = True
                    self.log("游戏窗口部分区域被系统任务栏遮挡或超出屏幕可用边界，已拦截边缘点击以避免误触桌面；请将游戏窗口移至屏幕可用区域内，或在设置中开启自动调整游戏窗口。")
                return None
        return cap_size

    def _dispatch_window_action(self, inputs, action, fields, *, cap_size, window_cursor_pos):
        if action == "Click":
            point = self._target_point(fields.get("target"), "界面点击目标")
            with measure("input.action"):
                succeeded = bool(inputs.click_window_point(
                    point[0], point[1], self.pause, with_cursor_pos=window_cursor_pos, capture_size=cap_size))
            if succeeded and fields.get("_ui_click", True):
                return self.pause(.05) and self.ui.unhover()
            return succeeded
        if action == "TouchMove":
            point = self._target_point(fields.get("target"), "界面移动坐标")
            with measure("input.action"):
                return bool(inputs.move_window_point(
                    point[0], point[1], capture_size=cap_size, with_cursor_pos=window_cursor_pos))
        if action == "Scroll":
            point = self._target_point(fields.get("target"), "界面滚动目标")
            with measure("input.action"):
                return bool(inputs.scroll_window_point(
                    point[0], point[1], fields.get("dx", 0), fields.get("dy", 0), capture_size=cap_size))
        if action == "Swipe":
            with measure("input.action"):
                return bool(inputs.swipe_window_points(
                    fields.get("begin"), fields.get("end"), fields.get("duration", 300), capture_size=cap_size))
        return None

    def action(self, action, *, ui_click=True, focus_generation=None, **fields):
        if self.stopped:
            return False
        self.check_focus()
        if not self.ensure_frame():
            return False
        if focus_generation is not None and self._focus_generation != focus_generation:
            raise ForegroundChanged("前台切换后已取消本次输入，等待重新核对")
        self.invalidate_frame()
        self.evidence.observe("input", action=action, fields={
            name: value for name, value in fields.items()
            if name in {"target", "begin", "end", "key", "duration", "dx", "dy"}})
        inputs = self._active_inputs()
        if inputs is not None:
            inputs.check()
        window_only = bool(getattr(inputs, "window_only", False))
        use_window = self._use_window_input(inputs)
        window_cursor_pos = bool(fields.pop("window_cursor_pos", True))
        cap_size = None
        if action in {"Click", "TouchMove", "Scroll", "Swipe"}:
            cap_size = self._validate_pointer_targets(action, fields, inputs)
            if cap_size is None:
                return False
        if action in {"KeyDown", "KeyUp"}:
            if inputs is not None:
                if action == "KeyDown":
                    inputs._down(Binding("key", fields["key"]))
                else:
                    inputs._up(Binding("key", fields["key"]))
                return True
        if action == "ClickKey" and window_only:
            with measure("input.action"):
                return bool(inputs.click_window_key(fields["key"], self.pause))
        if action in {"TouchMove", "Scroll", "Swipe"} and use_window:
            dispatched = self._dispatch_window_action(
                inputs, action, fields, cap_size=cap_size, window_cursor_pos=window_cursor_pos)
            if dispatched is not None:
                return dispatched
        if action == "Click" and use_window:
            point = self._target_point(fields.get("target"), "界面点击目标")
            # click_window_point already sends WM_MOUSEMOVE + 80ms Slate hover settle when
            # borrowing the cursor; only pre-hover when window_cursor_pos is disabled.
            if ui_click and not window_cursor_pos:
                with measure("input.action"):
                    moved = bool(inputs.move_window_point(
                        point[0], point[1], capture_size=cap_size, with_cursor_pos=False))
                if not moved or not self.pause(.06):
                    return False
                if focus_generation is not None:
                    self.check_focus()
                    if self._focus_generation != focus_generation:
                        raise ForegroundChanged("前台切换后已取消本次输入，等待重新核对")
            window_fields = {**fields, "target": point, "_ui_click": ui_click}
            dispatched = self._dispatch_window_action(
                inputs, action, window_fields, cap_size=cap_size, window_cursor_pos=window_cursor_pos)
            if dispatched is not None:
                return dispatched
        if action == "Click" and ui_click:
            point = self._target_point(fields.get("target"), "界面点击目标")
            # Maa's rectangular Click target is random inside the box. UI
            # icons can have dead edges, and Seize must settle after moving.
            # Perform the hover move directly to avoid re-running pointer/focus validation.
            if window_only and not inputs.foreground():
                inputs.check(require_foreground=True)
            with measure("input.action"):
                hover_result = self.context.run_action("MaaNikki_Daily_Action", pipeline_override={
                    "MaaNikki_Daily_Action": {"action": "TouchMove", "target": point}})
            if hover_result is None or not hover_result.success or not self.pause(.3):
                return False
            fields = {**fields, "target": point}
            if focus_generation is not None:
                self.check_focus()
                if self._focus_generation != focus_generation:
                    raise ForegroundChanged("前台切换后已取消本次输入，等待重新核对")
            inputs = self._active_inputs()
            if inputs is not None:
                inputs.check()
            window_only = bool(getattr(inputs, "window_only", False))
            use_window = self._use_window_input(inputs)
            if use_window:
                window_fields = {**fields, "_ui_click": ui_click}
                dispatched = self._dispatch_window_action(
                    inputs, action, window_fields, cap_size=cap_size, window_cursor_pos=window_cursor_pos)
                if dispatched is not None:
                    return dispatched
        if window_only and not inputs.foreground():
            # Never dispatch fallback Seize actions when the game is unfocused.
            inputs.check(require_foreground=True)
        with measure("input.action"):
            result = self.context.run_action("MaaNikki_Daily_Action", pipeline_override={
                "MaaNikki_Daily_Action": {"action": action, **fields}})
        succeeded = result is not None and result.success
        if succeeded and action == "Click" and ui_click:
            return self.pause(.1) and self.ui.unhover()
        return succeeded

    def key(self, value, delay=0.35):
        # Integer keys are physical UI shortcuts / legacy physical recordings.
        # Never remap Ctrl+A to the configured left-movement key.
        if self.stopped:
            return False
        if isinstance(value, str):
            try:
                binding = self.game_keys.get(value)
            except ValueError as error:
                self.log(str(error))
                return False
            if binding.kind == "mouse":
                self.invalidate_frame()
                with self.foreground_task("执行鼠标按键动作"):
                    with self.input_guard() as inputs:
                        clicked = inputs.click_mouse(binding.code)
                    return clicked and self.pause(delay)
            value = binding.code
        return self.action("ClickKey", key=value) and self.pause(delay)

    def hold(self, key, seconds):
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or not 0 <= seconds <= 8 or self.stopped:
            return False
        self.invalidate_frame()
        binding = self.game_keys.get(key) if isinstance(key, str) else None
        is_mouse = binding is not None and binding.kind == "mouse"
        with (self.foreground_task("执行鼠标按键动作") if is_mouse else nullcontext()):
            if active_session() is not None or self.background_mode() or binding and (is_mouse or foreground_inputs()):
                if binding is None:
                    binding = Binding("key", key)
                with self.input_guard() as inputs:
                    if key in {"forward", "left", "backward", "right"}:
                        self.game_keys.movement()
                    try:
                        inputs._down(binding)
                        inputs.wait(seconds)
                        return not self.stopped
                    finally:
                        inputs.release()
            key = binding.code if binding else key
            if not self.action("KeyDown", key=key):
                return False
            try:
                return self.pause(seconds)
            finally:
                # Release even when the user presses Stop.
                self.release_key(key)

    def capture(self):
        return self._capture()

    def capture_parked(self, park_point, *, settle_s: float = 0.08):
        """Capture one frame while temporarily holding the cursor at ``park_point`` in window-input mode."""
        self.invalidate_frame()
        if self.stopped:
            return None
        session = active_session()
        self.check_focus()
        inputs = self._active_inputs()
        if inputs is not None:
            self._check_inputs(inputs, session)
        hwnd, cap_size = self._pointer_guard_context(inputs)
        if self._use_window_input(inputs) and hasattr(inputs, "run_with_window_point"):
            park = clamp_capture_park_point(hwnd, park_point, capture_size=cap_size)

            def _capture_once():
                with measure("capture"):
                    with measure("capture.post"):
                        result = self.controller.post_screencap()
                    with measure("capture.wait"):
                        result.wait()
                    if self.stopped:
                        return None
                    with measure("capture.transfer"):
                        return result.get() if result.succeeded else None

            deadline = wall_time.monotonic() + 3.0
            while not self.stopped:
                generation = self._focus_generation
                image = inputs.run_with_window_point(
                    park[0],
                    park[1],
                    _capture_once,
                    capture_size=cap_size,
                    settle_s=settle_s,
                    lease_ms=max(450, round(settle_s * 1000) + 350),
                )
                self.check_focus()
                if (image is not None and image.size > 0
                        and (generation == self._focus_generation
                             or (self._seamless_background() and not inputs.foreground()))
                        and (image.shape[1], image.shape[0]) in ALLOWED_FRAME_SIZES
                        and not is_clipped_game_frame(image)):
                    self.evidence.remember_frame(image, self._focus_generation)
                    self.validate_frame(image)
                    return image
                if generation == self._focus_generation or wall_time.monotonic() >= deadline:
                    break
                inputs = self._active_inputs()
                if not self._use_window_input(inputs) or not hasattr(inputs, "run_with_window_point"):
                    break
        return self.capture()

    def ensure_frame(self):
        """Reuse an existing geometry check; capture only before the first input."""
        session = active_session()
        validated = session.frame_validated if session else self._frame_validated
        if validated:
            return True
        return self.capture() is not None

    def validate_frame(self, image):
        session = active_session()
        if session:
            session.validate_frame(image)
        else:
            require_game_frame(image)
        self._frame_validated = True
        self.set_capture_size((image.shape[1], image.shape[0]))

    def capture_at(self, deadline, *, available, lead=.03):
        """Overlap native capture with a resident check's remaining idle time.

        Deadlines use the wall monotonic clock. There is one in-flight job and
        no worker thread or image queue. Call only between completed decisions.
        Ordinary capture() still requests a fresh frame immediately.
        """
        if not math.isfinite(deadline) or not math.isfinite(lead) or not 0 <= lead <= .05:
            raise ValueError("截图调度时间无效。")
        delay = deadline-wall_time.monotonic()-lead
        if delay > 0 and not self.pause(delay):
            return None
        return self._capture(deadline=deadline, available=available)

    def _capture(self, *, deadline=None, available=None):
        self.invalidate_frame()
        if self.stopped:
            return None
        session = active_session()
        self.check_focus()
        inputs = self._active_inputs()
        if inputs is not None:
            self._check_inputs(inputs, session)
        while not self.stopped:
            if available is not None and not available():
                return None
            self.check_focus()
            obs_gen = self.observation_generation()
            with measure("capture"):
                with measure("capture.post"):
                    result = self.controller.post_screencap()
                submitted_at = wall_time.monotonic()
                expired = False
                try:
                    idle = 0 if deadline is None else deadline-wall_time.monotonic()
                    if idle > 0:
                        count("capture.prefetched")
                        with measure("capture.overlap_idle"):
                            self.pause(idle)
                        # A delayed wake-up must not act on a prefetched frame
                        # which could have completed long before this decision.
                        expired = wall_time.monotonic()-submitted_at > .1
                finally:
                    # Drain the one native job even on Stop/focus exceptions;
                    # never leave a capture queued for the next task to inherit.
                    with measure("capture.wait"):
                        result.wait()
                if self.stopped or available is not None and not available():
                    return None
                self.check_focus()
                if expired or obs_gen != self.observation_generation():
                    count("capture.discarded")
                    continue
                with measure("capture.transfer"):
                    image = result.get() if result.succeeded else None
            self.check_focus()
            if obs_gen != self.observation_generation():
                count("capture.discarded")
                continue
            if image is None or image.size == 0:
                inputs = self._active_inputs()
                if getattr(inputs, "window_only", False) and not inputs.capturable():
                    inputs.check()
                    continue
                count("capture.failed")
                return None
            if (image.shape[1], image.shape[0]) not in ALLOWED_FRAME_SIZES or is_clipped_game_frame(image):
                adjusted = ensure_16_9_window(
                    self.controller, context=self.context, notify=self.log, write_log=False
                )
                if adjusted is not None:
                    image = adjusted
            self.evidence.remember_frame(image, self._focus_generation)
            self.validate_frame(image)
            return image

    def recognize(self, node, fields=None, image=None):
        if not self.image_current(image):
            return None
        before_obs = self.observation_generation()
        image = self.frame() if image is None else image
        if image is None or image.size == 0:
            return None
        with measure("recognition.native"):
            result = self.context.run_recognition(node, image, {node: fields} if fields else None)
        if not node.startswith("MaaNikki_Asset_"):
            rows = ((getattr(result, "filtered_results", None) or getattr(result, "all_results", None) or
                     [getattr(result, "best_result", None)]) if result else [])
            self.evidence.observe("recognition", node=node, fields=fields,
                hit=bool(result and result.hit),
                results=[{key: getattr(row, key, None) for key in ("text", "score", "box")}
                         for row in rows[:6] if row is not None],
                detail=getattr(result, "detail", None))
        self.check_focus()
        if self.observation_generation() != before_obs:
            self._stale_images.append(weakref.ref(image))
            return None
        return result

    def release_key(self, key):
        session = active_session()
        if session is None:
            self.controller.post_key_up(key).wait()
        else:
            for inputs in list(session.inputs):
                inputs.release_key(key)

    def hit(self, node, *, image=None):
        if callable(node):
            if image is not None:
                raise TypeError("页面检查函数不能与 image 参数同时传入 hit()")
            return bool(node())
        result = self.recognize(node, image=image)
        return bool(result and result.hit)

    def input_text(self, content):
        if self.stopped:
            return False
        self.check_focus()
        if not self.ensure_frame():
            return False
        self.invalidate_frame()
        inputs = self._active_inputs()
        if inputs is not None:
            inputs.check()
        # Match ClickKey's window_only dispatch: mixing foreground SendInput
        # (hardware queue) with window-only PostMessageW(Enter) lets Enter jump
        # ahead of the typed character in Win32's message priority order.
        if getattr(inputs, "window_only", False):
            with measure("input.text"):
                return bool(inputs.input_window_text(content))
        with measure("input.text"):
            return self.controller.post_input_text(content).wait().succeeded

    def text(self, roi, expected=".+", image=None):
        result = self.recognize("MaaNikki_Daily_OCR", {"roi": roi, "expected": expected}, image)
        if not result or not result.hit:
            return ""
        results = getattr(result, "filtered_results", []) or [result.best_result]
        return " ".join(getattr(item, "text", "") for item in results)

    def click_text(self, words, roi=None):
        fields = {"expected": words, "roi": roi or [0, 0, 1280, 720]}
        misses = 0
        while not self.stopped and misses < 2:
            self.check_focus()
            before = self._focus_generation
            frame = self.frame()
            if frame is None:
                break
            result = self.recognize("MaaNikki_Daily_OCR", fields, image=frame)
            if self.stopped:
                break
            if result is None:
                if self._focus_generation == before:
                    misses += 1
                self.invalidate_frame()
                continue
            if not result.hit:
                if self._focus_generation != before:
                    self.invalidate_frame()
                    continue
                return False
            try:
                return bool(self.ui.click_box(list(result.box), focus_generation=before) and self.pause(0.25))
            except ForegroundChanged:
                self.invalidate_frame()
        return False

    def click_template(self, node, attempts=3, wait_seconds=None, *, ready=None, verify=True):
        config = parameters(self.context, node)
        ready = ready or config.get("ready")
        if ready and verify:
            return self.ui.enter_page(lambda: self.click_template(
                node, attempts=1, wait_seconds=0, verify=False), ready,
                source=config.get("source"), attempts=attempts,
                seconds=config.get("ready_timeout", 5),
                recover=(lambda: self.ui.recover_page(config["source"]))
                if config.get("source") else None)
        if wait_seconds is None:
            delay = (self.context.get_node_data(node) or {}).get("post_delay", 200)
            if isinstance(delay, (list, tuple)) and delay:
                delay = max(delay)
            wait_seconds = delay / 1000 if type(delay) in (int, float) else .2
        if not math.isfinite(wait_seconds) or not 0 <= wait_seconds <= 60:
            raise ValueError("按钮等待时间无效。")
        misses = 0
        while not self.stopped and misses < attempts:
            self.check_focus()
            before = self._focus_generation
            frame = self.frame()
            result = self.recognize(node, image=frame) if frame is not None else None
            if self.stopped:
                break
            if result is None:
                if self._focus_generation == before:
                    misses += 1
                    if misses < attempts and not self.pause(1):
                        break
                self.invalidate_frame()
                continue
            if result.hit:
                target = config.get("target", True)
                box = list(result.box) if target is True else target
                try:
                    return self.action("Click", target=box, focus_generation=before) and self.pause(wait_seconds)
                except ForegroundChanged:
                    self.invalidate_frame()
                    continue
            if self._focus_generation != before:
                self.invalidate_frame()
                continue
            misses += 1
            if misses < attempts and not self.pause(1):
                break
        return False

    def wait_hit(self, node, seconds=5):
        """Compatibility entry point for the shared feature confirmation."""
        return self.ui.wait_page(node, seconds=seconds)

    def main(self, event=lambda value: None):
        return self.ui.main(event)

    def account_uid(self):
        """Confirm identity from the game, never from the desktop selection/login."""
        session = active_session()
        if self._account_mismatch or getattr(session, "account_mismatch", False):
            raise ValueError("游戏 UID 已变化，请重新运行任务")
        uid = self._account_uid or (getattr(session, "account_uid", None) if session else None)
        if uid:
            self._account_uid = uid
            self.verify_account_uid()
            return uid
        image = self.frame()
        observed = self.read_account_uid(image)
        if observed is None:
            if not self.main():
                raise ValueError("未能打开游戏主界面确认 UID")
            for attempt in range(4):
                observed = self.read_account_uid(self.capture())
                if observed is not None or attempt == 3 or not self.pause(.25):
                    break
        if observed is None and not self.stopped:
            # Bright sunlit overworld scenes (e.g. Star Sea beach sand) can wash
            # out the translucent white footer UID. Opening a dimmed full-screen
            # UI overlay restores contrast behind the same bottom-left watermark.
            opened_overlay = False
            try:
                for opener in (self.ui.menu, self.ui.calendar):
                    if self.stopped or not opener():
                        continue
                    opened_overlay = True
                    for attempt in range(2):
                        observed = self.read_account_uid(self.capture())
                        if observed is not None or attempt == 1 or not self.pause(.25):
                            break
                    if observed is not None:
                        break
            finally:
                if opened_overlay and not self.stopped:
                    self.main()
        if observed is None:
            self._frame_incomplete = True
            raise ValueError("未能识别左下角 UID，请确认游戏画面完整")
        AccountState.bind(ROOT, observed)
        self._account_uid = observed
        self._account_generation = self._focus_generation
        self._account_pause_generation = self._pause_generation
        if session:
            session.account_uid = observed
            session.account_generation = session.generation
            session.account_pause_generation = session.pause_generation
        return observed

    def _node_recognition_fields(self, node):
        data = self.context.get_node_data(node) or {}
        recognition = data.get("recognition", {})
        value = recognition.get("param", {}) if isinstance(recognition, dict) else data
        custom = value.get("custom_recognition_param")
        if isinstance(custom, str):
            custom = json.loads(custom or "{}")
        return {**value, **custom} if isinstance(custom, dict) else value

    def read_account_uid(self, image):
        if (
            image is None
            or image.shape[:2] not in ((720, 1280), (TALL_CAPTURE_HEIGHT, TALL_CAPTURE_WIDTH))
            or not self.image_current(image)
        ):
            return None
        generation = self.observation_generation()
        node = "MaaNikki_Asset_AccountUid"
        # This fixed footer crop contains only the UID digits, excluding the
        # Latin label on its left and status/artwork on its right. Diagnostic
        # masking intentionally covers a wider area than recognition.
        x, y, w, h = self._node_recognition_fields(node)["roi"]
        y += image.shape[0] - 720
        crop = image[y:y+h, x:x+w]
        if crop.size == 0:
            return None
        # The entire crop is one known text line. Recognition-only OCR avoids
        # detecting separate text blocks in its tiny margins/background.
        crop = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        result = self.recognize(node, {
            "roi": [0, 0, w*3, h*3], "only_rec": True,
            "expected": r"^[0-9\s]+$"}, image=crop)
        if self.observation_generation() != generation:
            return None
        candidates = self.account_uid_candidates(result)
        return next(iter(candidates)) if len(candidates) == 1 else None

    @staticmethod
    def account_uid_candidates(result):
        if not result or not result.hit:
            return set()
        rows = list(getattr(result, "filtered_results", []) or [result.best_result])
        candidates = set()
        for row in rows:
            score = getattr(row, "score", None)
            if isinstance(score, (int, float)) and score < .8:
                continue
            text = re.sub(r"\s+", "", str(getattr(row, "text", "")))
            # The cropped line contains digits only. Reject a mixed result
            # instead of extracting a shorter numeric suffix after a letter.
            match = re.fullmatch(r"[0-9]{6,32}", text)
            if match:
                candidates.add(match[0])
        return candidates

    def verify_account_uid(self):
        """Recheck visible identity before saving; hidden UID keeps only this task's binding."""
        session = active_session()
        generation = (getattr(session, "account_generation", None) if session else self._account_generation)
        pause_generation = (
            getattr(session, "account_pause_generation", None) if session else self._account_pause_generation
        )
        if self._account_mismatch or getattr(session, "account_mismatch", False):
            raise ValueError("游戏 UID 已变化，请重新运行任务")
        # Bind session UID onto fresh sub-task runtimes before comparing OCR reads.
        expected = self._account_uid or (getattr(session, "account_uid", None) if session else None)
        if expected is not None and self._account_uid is None:
            self._account_uid = expected
        # Stop still publishes the interrupted journal for its already-bound
        # owner, without requesting new game captures after cancellation.
        if self.stopped and generation == self._focus_generation:
            return
        tall_allowed = (TALL_CAPTURE_WIDTH, TALL_CAPTURE_HEIGHT) in ALLOWED_FRAME_SIZES
        if tall_allowed and generation == self._focus_generation:
            return
        image = self.frame()
        observed = self.read_account_uid(image)
        if observed is not None and self._account_uid is not None and observed != self._account_uid:
            same_focus = generation == self._focus_generation
            if same_focus:
                # Without a foreground focus change the player cannot log out
                # and switch accounts; a conflicting read comes from scene/UI
                # glow bleeding through the translucent footer.
                self.evidence.observe("account_uid", method="same_focus_noise_ignored")
                observed = self._account_uid
            elif (len(observed) == len(self._account_uid)
                    and sum(left != right for left, right in zip(observed, self._account_uid)) == 1):
                self.evidence.observe("account_uid", method="bound_uid_reuse", differing_digits=1)
                observed = self._account_uid
            else:
                for _ in range(2):
                    if not self.pause(.2):
                        break
                    retry_uid = self.read_account_uid(self.capture())
                    if retry_uid == self._account_uid or (
                            retry_uid is not None and len(retry_uid) == len(self._account_uid)
                            and sum(l != r for l, r in zip(retry_uid, self._account_uid)) == 1):
                        observed = self._account_uid
                        break
        if observed is not None and self._account_uid is not None and observed != self._account_uid:
            self._account_mismatch = True
            if session:
                session.account_mismatch = True
            raise ValueError("游戏账号已切换，本次处理记录仍保留在原 UID，请重新运行任务")
        if (
            observed is None
            and tall_allowed
            and image is not None
            and image.shape[:2] == (TALL_CAPTURE_HEIGHT, TALL_CAPTURE_WIDTH)
        ):
            return
        paused_since_bind = (
            not self._seamless_background()
            or pause_generation is None
            or pause_generation != self._pause_generation
        )
        if observed is None and (image is None or generation != self._focus_generation):
            for _ in range(3):
                if self.stopped or not self.pause(.25):
                    break
                image = self.capture()
                observed = self.read_account_uid(image)
                if observed is not None:
                    if self._account_uid is not None and observed != self._account_uid:
                        if (
                            len(observed) == len(self._account_uid)
                            and sum(l != r for l, r in zip(observed, self._account_uid)) == 1
                        ):
                            self.evidence.observe("account_uid", method="bound_uid_reuse", differing_digits=1)
                            observed = self._account_uid
                        else:
                            self._account_mismatch = True
                            if session:
                                session.account_mismatch = True
                            raise ValueError("游戏账号已切换，本次处理记录仍保留在原 UID，请重新运行任务")
                    break
        if observed is None and paused_since_bind and (image is None or generation != self._focus_generation):
            raise ValueError("切回游戏后未能确认 UID，本次账号记录暂未更新")
        if observed is not None:
            if self._account_uid is None:
                self._account_uid = observed
                if session and getattr(session, "account_uid", None) is None:
                    session.account_uid = observed
            self._account_generation = self._focus_generation
            self._account_pause_generation = self._pause_generation
            if session:
                session.account_generation = session.generation
                session.account_pause_generation = session.pause_generation

    def finish(self, entry):
        """Leave a verified page suited to the next submitted task."""
        if self.stopped or self._frame_incomplete or self._account_mismatch:
            return None, False
        from .run_state import next_page
        page = next_page(entry)
        ok = self.ui.calendar() if page == "calendar" else self.main()
        if ok and page == "calendar":
            self.log("任务衔接：已保留奇想日历，下一项可直接继续。", detail=True)
        return page, ok

    @contextmanager
    def input_guard(self):
        """Guard all nested page operations as well as movement; never refocus on loss."""
        if not self.ensure_frame():
            raise NavigationError("未获取到游戏画面，未执行输入。")
        previous = self.navigation_inputs
        inputs = previous or (
            _nav_controller.BackgroundInput(self.controller, lambda: self.stopped, bindings=self.game_keys)
            if self.background_mode()
            else _nav_controller.ForegroundInput(self.controller, lambda: self.stopped, bindings=self.game_keys)
        )
        self.navigation_inputs = inputs
        try:
            inputs.check()
            yield inputs
        finally:
            self.navigation_inputs = previous
            if previous is None:
                inputs.release()

    def run(self, entry, overrides=None):
        if self.stopped:
            return False
        self.invalidate_frame()
        with measure("task.child"):
            result = self.context.clone().run_task(entry, overrides or {})
        return result is not None and result.status.succeeded and not self.stopped

    def setting(self, mode):
        if mode == "fishing":
            return {"ability_plan": parameters(self.context, "MaaNikki_Fishing_AbilityPlan").get("value", 3),
                    "use_rhythms": parameters(self.context, "MaaNikki_Fishing_Rhythms").get("value", False)}
        if mode == "home":
            return {"ability_plan": parameters(self.context, "MaaNikki_Home_DailyAbilityPlan").get("value", 3),
                    "auto_complete": True}
        prefix = f"MaaNikki_{mode.capitalize()}_Daily"
        result = dict(parameters(self.context, prefix + "Settings"))
        # Maa replaces custom_action_param rather than deep-merging it. Keep
        # independently selectable options in separate parameter-only nodes.
        flags = [("Photo", "delete_photo")]
        if mode == "xinghai":
            flags += [("ChatText", "chat_text")]
        else:
            flags += [("AbilityPlan", "ability_plan"), ("Energy", "allow_energy")]
        for suffix, key in flags:
            value = parameters(self.context, prefix + suffix)
            if "value" in value:
                result[key] = value["value"]
        result["auto_complete"] = True
        if mode == "xinghai":
            result.update(bubble_equipped=True, allow_chat=True)
        return result

    def task_selected(self, mode, key):
        if mode != "xinghai":
            return True
        # Retain the original node name so existing crystal choices survive
        # the split into a standalone collector and an on-demand daily card.
        node = ("MaaNikki_Xinghai_DailyForceCrystal" if key == "crystal"
                else "MaaNikki_Xinghai_Selected_" + key)
        return parameters(self.context, node).get("value", True)

    def routes(self, name):
        route = load_route(RESOURCE, name)
        return route.document if route else None

    def navigate(self, name, mode=None, card=None, progress=None, *, meteor_travel=False,
                 crystal_map_open=False, defer_telemetry=False):
        return _execute_navigate(
            self,
            name,
            mode=mode,
            card=card,
            progress=progress,
            meteor_travel=meteor_travel,
            crystal_map_open=crystal_map_open,
            defer_telemetry=defer_telemetry,
            root=ROOT,
            resource=RESOURCE,
            foreground_inputs_fn=foreground_inputs,
        )

    def flush_route_telemetry(self, *, crystal=None):
        return _flush_route_telemetry(self, crystal=crystal, root=ROOT)


class Executors(RuntimeInteractionsMixin, Runtime):
    @staticmethod
    def _meteor_module():
        from . import meteor
        return meteor

    def _starsea(self):
        from .starsea import Starsea
        return Starsea(self, RESOURCE)

    def available(self, mode: str, card: Card) -> bool:
        rule = card.rule
        if not rule or not rule.executor or not self.task_selected(mode, rule.key):
            return False
        options = self.setting(mode)
        if not options.get("auto_complete", True):
            return False
        if rule.energy:
            return options.get("allow_energy", True)
        if rule.key == "chat" and not options.get("allow_chat", False):
            return False
        if rule.key == "bubble" and not options.get("bubble_equipped", False):
            return False
        if rule.executor == "crystal":
            return any(self.usable_route(self.routes(f"xinghai_crystal_{index}"), "crystal") for index in range(1, 9))
        if rule.executor == "meteor":
            try:
                return mode == "xinghai" and bool(self._meteor_module().meteor_routes(RESOURCE))
            except (ValueError, KeyError, TypeError, OSError):
                return False
        if rule.route:
            route = self.routes(rule.route)
            if route:
                if route.get("schema_version") == 3 and not self.usable_route(route, rule.executor):
                    return False
                if rule.executor in ("plant", "insect", "fight", "bubble"):
                    if route.get("schema_version") == 2:
                        # A coordinate walking route alone must not pretend to
                        # collect, fight or use an ability.
                        return False
                    capacity = route.get("capacity")
                    needed = card.remaining if card.remaining is not None else {"plant": 5, "insect": 3, "fight": 1, "bubble": 1}[rule.executor]
                    return (rule.executor == "bubble" and route.get("schema_version") == 3 or
                            type(capacity) is int and capacity >= needed)
                return True
            prompt = PROMPTS.get(rule.executor)
            return bool(prompt and self.main() and self.text(INTERACTION_ROI, prompt))
        return True

    @staticmethod
    def usable_route(value, executor):
        return _is_usable_route(value, executor, resource=RESOURCE)

    def execute(self, mode: str, card: Card):
        rule = card.rule
        if not rule or not self.task_selected(mode, rule.key):
            return False
        if not self.main() or self.stopped:
            return False
        if rule.executor == "crystal":
            return self.crystals(mode, card)
        if rule.executor == "bell":
            return self.ring_bell()
        if rule.executor == "meteor":
            return self._meteor_module().Meteor(self, RESOURCE).run(mode, card)
        if rule.executor == "bottle":
            return self._starsea().bottles(mode, card)
        if rule.route and (route := self.routes(rule.route)):
            if route.get("schema_version") == 3:
                return self.navigate(rule.route, mode, card)
            if not self.navigate(rule.route):
                self.log(f"{rule.label}的路线起点或途经画面不匹配，停止本项。")
                return False
        elif rule.route and rule.executor not in PROMPTS:
            return False
        if rule.executor in ("plant", "insect", "fight", "bubble"):
            # Their calibrated route includes collection/ability/combat inputs.
            return self.main()
        if rule.executor == "photo":
            result = self.photo(mode)
        elif rule.executor == "like":
            result = self.run("MaaNikki_Xinghai_OpenEscMenu")
        elif rule.executor == "dig":
            result = self.run("MaaNikki_Dig")
        elif rule.executor == "place":
            result = self.place()
        elif rule.executor == "music":
            result = self.interaction("music")
        elif rule.executor == "delivery":
            result = self.interaction("delivery")
        elif rule.executor == "chat":
            result = self.chat(mode)
        elif rule.executor == "animal":
            result = self.animal(card)
        elif rule.executor == "upgrade":
            from collection.daily_upgrade import upgrade_once
            try:
                self.daily_upgrade_result = upgrade_once(self)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, cv2.error) as error:
                if self.stopped or self._account_mismatch:
                    raise
                self.daily_upgrade_result = {"status": "failed", "reason": str(error)}
                self.log(f"朝夕心愿：升级祝福闪光未完成（{error}）。")
                result = False
            else:
                result = self.daily_upgrade_result["status"] == "upgraded"
        else:
            return False
        return self.main() and result

    def hub(self):
        return self._starsea().hub()

    def crystals(self, mode, card):
        return self._starsea().crystals(mode, card)

    def ring_bell(self):
        return self._starsea().ring()

    def spawn(self, context):
        """Create a fresh Executors wrapper around a cloned Maa context."""
        return Executors(context)

    def energy(self, card, preferred, overrides, *, cache=None):
        return run_energy_supplement(
            self,
            card,
            preferred,
            overrides,
            cache=cache,
            executors_cls=Executors,
        )
