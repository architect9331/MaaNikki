"""Resident exploration helpers with window-targeted keyboard interaction."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
import sys
import time

import cv2

from task_control import active_session

from navigation.controller import ForegroundInput
from navigation.models import GameWindowClosed, NavigationError
from performance import checkpoint, count, measure
from scheduling import PeriodicSchedule
from .runtime import Runtime, parameters


class ResourceReplaced(Exception):
    """Raised when an in-place update moves or replaces the bound resource tree."""


def _resource_signature(ui):
    resource = getattr(ui, "resource", None)
    if resource is None:
        return None
    try:
        stat = (Path(resource) / "image/game/catalog.json").stat()
    except OSError:
        return None
    return stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size


class AssistSchedule(PeriodicSchedule):
    """Wall-clock checks; fishing exclusively owns input during its session."""
    INTERVALS = {"Fishing": .3, "Clear": .3, "Dialogue": .5, "Pickup": .1, "MapMask": .05}
    # When the game is unfocused on desktop, relax helper cadence so background
    # assistance does not saturate WGC FramePool / GPU transfer at 10 Hz.
    BACKGROUND_INTERVALS = {"Clear": .6, "Dialogue": .8, "Pickup": .6}
    BACKGROUND_WAIT_CLEAR_INTERVAL = .35
    COOLDOWNS = {"Fishing": 5, "Clear": .3, "Dialogue": .25, "Pickup": .02}
    BACKGROUND_HELPERS = ("Clear", "Dialogue", "Pickup")

    def __init__(self, enabled, *, now=0.0):
        intervals = {name: value for name, value in self.INTERVALS.items() if enabled.get(name, False)}
        super().__init__(intervals, self.COOLDOWNS, now=now)

    def delay(self, now, *, clearing=False):
        deadline = self.deadline(["Clear"] if clearing else None)
        return min(.1, max(0, deadline-now))


class Exploration(Runtime):
    def run_assist(self):
        session = active_session()
        polling = session.coalesce_stop_queries() if session else nullcontext()
        observation = session.background_observation(manage_hud=False) if session else nullcontext()
        try:
            with self.ui.cache_assets(), polling, observation:
                return self._run_assist()
        except GameWindowClosed:
            # Resident assistance ends normally when its bound window closes.
            # Daily tasks still receive the NavigationError subtype as before.
            self.log("游戏已关闭，辅助功能已停止。")
            return True
        except ResourceReplaced:
            # An in-place client update moves resource/ to cache/old/ before
            # replacing files; end the resident helper cleanly instead of failing.
            self.log("程序资源已更新或移除，辅助功能已停止。")
            return True

    def _run_assist(self):
        enabled = {key: parameters(self.context, "MaaNikki_Assist_" + key).get("value", True)
                   for key in ("Pickup", "Clear", "Dialogue")}
        enabled["Fishing"] = parameters(self.context, "MaaNikki_Assist_Fishing").get("value", False)
        map_kinds = {kind for key, kind in (
            ("MapStar", "star"), ("MapDewdrop", "dewdrop"),
            ("MapChest", "chest"), ("MapBox", "box"),
        ) if parameters(self.context, "MaaNikki_Assist_" + key).get("value", False)}
        enabled["MapMask"] = bool(map_kinds)
        if map_kinds and sys.platform == "darwin":
            # The map overlay is a Windows layered window; there is no macOS version yet.
            self.log("地图标记暂不支持 macOS，已跳过；其他辅助功能照常运行。")
            enabled["MapMask"] = False
        if not any(enabled.values()):
            self.log("请至少开启一项辅助功能。")
            return False
        guard = ForegroundInput(self.controller, lambda: self.stopped, bindings=self.game_keys)
        binding = self.game_keys.get("interact")
        bg_helpers = [key for key in AssistSchedule.BACKGROUND_HELPERS if enabled.get(key)]
        can_background = binding.kind == "key" and not guard.capture_requires_foreground
        # macOS GlobalEvent keys go to the frontmost app, so there is no background helper.
        can_background = can_background and guard.mac is None
        has_bg_helper = bool(bg_helpers) and can_background
        self.log("辅助功能已启动：macOS 上仅在游戏前台运行，切出游戏后暂停，切回后继续。"
                 if guard.mac is not None else
                 "辅助功能已启动：当前使用前台截图，切出游戏或最小化后暂停。"
                 if guard.capture_requires_foreground else
                 ("辅助功能已启动：当前仅开启前台辅助功能（地图标记/钓鱼），切出游戏后自动暂停。"
                  if binding.kind == "key" and not bg_helpers else
                  "辅助功能已启动：键盘交互支持切出游戏后继续拾取、对白和跳过；鼠标交互及钓鱼仅在游戏前台执行。最小化后暂停。手动停止可结束辅助。"))
        schedule = AssistSchedule(enabled, now=time.monotonic())
        initial_resources = _resource_signature(self.ui)
        waiting_clear = False
        previous_mode = None
        bg_next_at = 0.0
        map_mask = None

        def resources_replaced(error):
            return (isinstance(error, FileNotFoundError)
                    and initial_resources is not None
                    and _resource_signature(self.ui) != initial_resources)

        def available():
            return (not self.stopped and guard.window_alive()
                    and not guard.minimized()
                    and (guard.foreground() or has_bg_helper))

        @measure("input.assist")
        def press():
            # Scene interaction must not reposition even to a sampled cursor:
            # capture scaling/rounding and user movement can change that point.
            session = active_session()
            if session and session.stopped(fresh=True):
                return False
            if not available():
                return False
            if binding.kind == "key":
                if self.check_focus():
                    return False
                self.invalidate_frame()
                result = guard.click_window_key(binding.code, self.pause)
                if result:
                    count("assist.window_key")
                    if not guard.foreground():
                        count("assist.background_key")
                return result
            if not available() or not guard.foreground():
                return False
            self.invalidate_frame()
            try:
                return guard.click_mouse(binding.code)
            except NavigationError:
                # The resident helper pauses on focus loss, including loss
                # during the short pulse; click_mouse has already released it.
                if not available() or not guard.foreground():
                    return False
                raise

        def found(name, frame=None):
            roi = self.ui.roi("AreaPickup") if name == "IconPickupFeature" else None
            return bool(self.ui.asset(name, image=frame, roi=roi, gray=(210, 255),
                                      scale=2/3 if name == "IconPickupFeature" else 1,
                                      threshold=.75 if name == "IconPickupFeature" else .73))

        try:
            session = active_session()
            hud = session.ensure_hud(guard.hwnd) if session is not None else None
            if enabled["MapMask"]:
                try:
                    from map_mask.service import MapMask
                    map_mask = MapMask(self, guard.hwnd, map_kinds, hud_sink=hud)
                    self.log("地图标记已启动，打开大地图后自动识别缩放并校准。")
                except GameWindowClosed:
                    raise
                except Exception as error:
                    if not guard.window_alive():
                        raise GameWindowClosed("连接的游戏窗口已经关闭，请重新连接。") from error
                    self.log(f"地图标记启动失败（{type(error).__name__}）。")
                    enabled["MapMask"] = False
                    if not any(enabled.values()):
                        return False
                    schedule = AssistSchedule(enabled, now=time.monotonic())
            while not self.stopped:
                checkpoint()
                if not guard.window_alive():
                    raise GameWindowClosed("连接的游戏窗口已经关闭，请重新连接。")
                foreground = guard.foreground()
                mode = ("minimized" if guard.minimized() else
                        "foreground" if foreground else
                        "background" if has_bg_helper
                        else "paused")
                if mode != previous_mode:
                    paused_detail = (
                        "当前使用前台截图，切出游戏后辅助功能暂停；切回后继续。"
                        if guard.capture_requires_foreground else
                        ("交互键设置为鼠标按键，切出游戏后暂停；切回后继续。"
                         if binding.kind != "key" else
                         "当前仅开启前台辅助功能，切出游戏后暂停；切回后继续。")
                    )
                    paused_step = (
                        "当前使用前台截图，切回游戏后继续"
                        if guard.capture_requires_foreground else
                        ("交互键为鼠标按键，切回游戏后继续"
                         if binding.kind != "key" else
                         "当前仅开启前台辅助，切回游戏后继续")
                    )
                    self.log({"foreground": ("辅助功能在游戏前台运行，键盘交互使用系统按键事件。" if sys.platform == "darwin"
                                             else "辅助功能在游戏前台运行，键盘交互使用 PostMessage。"),
                              "background": "辅助功能继续后台识别，交互键通过 PostMessage 发往游戏窗口。",
                              "minimized": "游戏已最小化，辅助功能暂停识别和输入。",
                              "paused": paused_detail}[mode],
                             # Alt-tabbing changes the mode constantly; the startup message explains it.
                             detail=True)
                    if hud is not None:
                        hud.set_context(
                            control_mode="background" if mode == "background" else "observation",
                            step_text={
                                "foreground": "前台监测中（拾取 · 对白 · 跳过）",
                                "background": "后台监测中（按键自动交互）",
                                "minimized": "游戏窗口已最小化，辅助已暂停",
                                "paused": paused_step,
                            }[mode],
                        )
                        hud.set_paused(
                            mode in ("paused", "minimized"),
                            reason=("游戏已最小化，恢复窗口后继续探索辅助"
                                    if mode == "minimized"
                                    else paused_step),
                        )
                    previous_mode = mode
                if not available():
                    if map_mask:
                        map_mask.hide()
                    bg_next_at = 0.0
                    self.pause(.25)
                    continue
                if foreground:
                    bg_next_at = 0.0
                    deadline = schedule.deadline(["Clear"] if waiting_clear else None)
                else:
                    if map_mask:
                        map_mask.hide()
                    helpers = ["Clear"] if waiting_clear else bg_helpers
                    bg_step = (
                        AssistSchedule.BACKGROUND_WAIT_CLEAR_INTERVAL
                        if waiting_clear
                        else min(AssistSchedule.BACKGROUND_INTERVALS.get(h, .6) for h in helpers)
                    )
                    deadline = max(schedule.deadline(helpers), bg_next_at)
                    wait_left = deadline - time.monotonic()
                    if wait_left > 0.14:
                        # Sleep in short bounded chunks before capturing so focus return wakes MapMask promptly.
                        self.pause(min(0.1, wait_left - 0.04))
                        continue
                # A single async Maa capture overlaps the last part of the idle
                # period. Inputs always finish before posting the next capture.
                frame = self.capture_at(deadline, available=available)
                if not foreground:
                    bg_next_at = time.monotonic() + bg_step
                if frame is None:
                    self.pause(.1)
                    continue
                if map_mask and guard.foreground():
                    try:
                        map_mask.observe(frame, foreground=True)
                    except GameWindowClosed:
                        raise
                    except Exception as error:
                        if not guard.window_alive():
                            raise GameWindowClosed("连接的游戏窗口已经关闭，请重新连接。") from error
                        if resources_replaced(error):
                            raise ResourceReplaced from error
                        self.log(f"地图标记已暂停（{type(error).__name__}），重新运行辅助功能可重试。")
                        map_mask.close()
                        map_mask = None
                        enabled["MapMask"] = False
                        if not any(enabled.values()):
                            return False
                        schedule = AssistSchedule(enabled, now=time.monotonic())
                elif map_mask:
                    map_mask.hide()
                # A map deadline must advance even when a higher-priority helper
                # handles this frame and exits the decision loop early.
                now = time.monotonic()
                if "MapMask" in schedule.next_check and now+.01 >= schedule.next_check["MapMask"]:
                    schedule.checked("MapMask", now)
                if waiting_clear:
                    if not found("IconSkip", frame):
                        waiting_clear = False
                    schedule.checked("Clear", time.monotonic())
                    continue
                icons = {"Clear": "IconSkip", "Dialogue": "IconSkipDialog", "Pickup": "IconPickupFeature"}
                # Share one frame with checks due within 10 ms; keep feature
                # priority and submit at most one input for this decision.
                due = schedule.due(time.monotonic()+.01)
                count("assist.decisions")
                count("assist.checks_due", len(due))
                for helper in due:
                    if helper == "MapMask":
                        schedule.checked(helper, time.monotonic())
                        continue
                    if helper == "Fishing":
                        from .fishing import fishing_opportunity, run_fishing
                        schedule.checked(helper, time.monotonic())
                        if not guard.foreground():
                            continue
                        try:
                            opportunity = fishing_opportunity(self, guard, frame)
                        except NavigationError:
                            if guard.foreground():
                                raise
                            break
                        if not opportunity:
                            continue
                        # A fishing session owns the inputs until it ends; the
                        # pickup/dialogue helpers must not act on its prompts.
                        if guard.foreground():
                            try:
                                run_fishing(self, guard, passive=True)
                                count("assist.Fishing")
                            except NavigationError:
                                if guard.foreground():
                                    raise
                            finally:
                                guard.release()
                                schedule.checked(helper, time.monotonic(), acted=True)
                        break
                    matched = found(icons[helper], frame)
                    schedule.checked(helper, time.monotonic())
                    if not matched:
                        continue
                    if available() and press():
                        count("assist."+helper)
                        schedule.checked(helper, time.monotonic(), acted=True)
                        waiting_clear = helper == "Clear"
                    # Submit at most one input for this frame, even on failure.
                    # Skips/dialogue precede pickup when multiple features match.
                    break
            return True
        except (NavigationError, OSError, RuntimeError, cv2.error) as error:
            # Closure can race a capture or PostMessage after its window check.
            # Recheck the bound HWND; focus loss and errors on a live window
            # retain their ordinary handling.
            if not guard.window_alive():
                raise GameWindowClosed("连接的游戏窗口已经关闭，请重新连接。") from error
            if resources_replaced(error):
                raise ResourceReplaced from error
            raise
        finally:
            try:
                if map_mask:
                    map_mask.close()
            finally:
                guard.release()
