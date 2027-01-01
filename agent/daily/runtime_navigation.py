"""Route navigation orchestration and telemetry flushing for daily.runtime."""
from __future__ import annotations

from datetime import datetime

import cv2

from client_config import logs_dir
from diagnostics import save_image
from file_io import write_json
import navigation.controller as _nav_controller
import navigation.models as _nav_models
from navigation.models import (
    NavigationError,
    NavigationMapMismatchError,
    NavigationStuckError,
)
import navigation.session as _nav_session
import navigation.teleport as _nav_teleport
import navigation.vision as _nav_vision
from navigation.telemetry import record_route_telemetry, summarize_route_telemetry

from . import startup as _startup
from .settings import ROOT as _DEFAULT_ROOT, foreground_inputs as _default_foreground_inputs


def is_usable_route(value, executor, *, resource=None) -> bool:
    if not value:
        return False
    if value.get("schema_version") != 3:
        return False
    from navigation.daily_route import preflight

    resolved_resource = resource or (_DEFAULT_ROOT / "resource")
    try:
        preflight(resolved_resource, _nav_models.parse_route(value), executor)
        return True
    except (NavigationError, KeyError, TypeError):
        return False


def flush_route_telemetry(rt, *, crystal=None, root=None):
    pending = getattr(rt, "_pending_route_telemetry", None)
    if not pending:
        return None
    rt._pending_route_telemetry = None
    active_route = pending["active_route"]
    resolved_root = root or _DEFAULT_ROOT
    telemetry = None
    if active_route is not None:
        telemetry = record_route_telemetry(
            resolved_root,
            active_route,
            pending["events"],
            executor=pending["executor"],
            mode=pending["mode"],
            success=pending["success"],
            stage=pending["stage"],
            crystal=crystal,
        )
    folder = logs_dir(resolved_root) / "navigation"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        write_json(
            folder / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".json"),
            {"route": pending["name"], **({"telemetry": telemetry} if telemetry else {}), "events": pending["events"]},
        )
    except (OSError, ValueError):
        rt.log("导航日志保存失败，请检查日志目录权限和磁盘空间。")
    return telemetry


def execute_navigate(
    rt,
    name,
    mode=None,
    card=None,
    progress=None,
    *,
    meteor_travel=False,
    crystal_map_open=False,
    defer_telemetry=False,
    root=None,
    resource=None,
    foreground_inputs_fn=None,
):
    resolved_root = root or _DEFAULT_ROOT
    resolved_resource = resource or (_DEFAULT_ROOT / "resource")
    check_fg = foreground_inputs_fn or _default_foreground_inputs
    bg = rt.background_mode()
    if not bg and not check_fg():
        rt.log("路线导航需要前台鼠标和键盘输入，请将两者设置为 Seize。")
        return False
    route = rt.routes(name)
    if route is None:
        rt.log(f"路线无法读取：{name}。")
        return False
    inputs = actions = locator = teleporter = model = navigator = None
    nav_succeeded = False
    stage = "map_loading"
    events = [{"type": "initializing", "stage": stage}]
    previous_inputs = rt.navigation_inputs
    try:
        model = _nav_models.parse_route(route, name)
        if meteor_travel and route["schema_version"] != 3:
            raise NavigationError("流星移动路线必须使用已验证的坐标路线格式。")
        locator = _nav_vision.Locator(_nav_models.maps(resolved_resource)[model.map_id])
        stage = "window_binding"
        inputs = (
            _nav_controller.BackgroundInput(rt.controller, lambda: rt.stopped,
                            lambda: rt.hit("MaaNikki_MainDetected"), bindings=rt.game_keys)
            if bg else
            _nav_controller.ForegroundInput(rt.controller, lambda: rt.stopped,
                            lambda: rt.hit("MaaNikki_MainDetected"), bindings=rt.game_keys)
        )
        stage = "focus_game"
        if bg or previous_inputs:
            # Never steal foreground in background mode; parent guard stops cleanly on loss.
            if previous_inputs:
                previous_inputs.check()
            inputs.check()
        else:
            _startup.focus_game(rt, inputs)
        rt.navigation_inputs = inputs
        events.append({"type": "window_ready", "hwnd": inputs.hwnd, "foreground": inputs.foreground()})
        teleporter = _nav_teleport.Teleporter(rt, locator, events.append, inputs)
        entry_pose = None
        if route["schema_version"] == 3:
            from navigation.daily_route import RouteActions, preflight
            from navigation.gingerbread_companion import is_gingerbread_active

            if mode is None or card is None:
                raise NavigationError("此路线需要从相应日常任务执行。")
            stage = "action_validation"
            preflight(resolved_resource, model, card.rule.executor)
            if meteor_travel:
                if (mode != "xinghai" or card.rule.executor != "meteor" or model.map_id != "starsea"
                        or any(point.action for point in model.points) or not route.get("teleport")):
                    raise NavigationError("流星移动路线配置无效。")
            else:
                actions = RouteActions(rt, resolved_resource, model, mode, card, inputs, events.append)
                if progress is not None:
                    actions.count = progress
            if card.rule.executor == "bubble" and not rt.setting(mode).get("bubble_equipped", False):
                raise NavigationError("请先装备泡泡漂浮套装，并在星海任务设置中确认。")
            stage = "teleport"
            if actions:
                actions.teleporter = teleporter
            if actions and card.rule.executor in {"home", "fishing"}:
                stage = "ability_selection"
                if not actions.fishing.configure():
                    raise NavigationError(f"{actions.fishing.label}能力配置未完成，本项尚未开始。")
                stage = "teleport"
            if actions and card.rule.executor in {"plant", "insect"}:
                if is_gingerbread_active(rt):
                    actions.enable_gingerbread_proximity(reset_baseline=True)
            if meteor_travel:
                teleporter.transport(route["teleport"])
            elif crystal_map_open and actions.executor == "crystal" and model.map_id == "starsea":
                teleporter.transport(route["teleport"], reuse_map=True)
            else:
                entry_pose = teleporter.prepare(model)
            if actions and card.rule.executor in {"plant", "insect"} and not actions.gingerbread_proximity:
                if is_gingerbread_active(rt):
                    actions.enable_gingerbread_proximity(reset_baseline=False)
            if actions and actions.gingerbread_proximity and card.rule.executor in {"plant", "insect"}:
                rt.log(
                    "已开启小姜饼人随行，采集与捕虫改为靠近附近自动完成，无需切换能力或精确操作。"
                )
            stage = "ability_selection"
            if (card.rule.executor == "insect"
                    and not (actions and actions.gingerbread_proximity)
                    and not actions.select_insect()):
                raise NavigationError("捕虫能力配置未完成，本项尚未开始。")
        else:
            entry_pose = teleporter.prepare(model)
        crystal_retries = (3 if actions and actions.executor == "crystal"
                           and model.map_id == "starsea" and route.get("teleport") else 0)
        map_mismatch_retries = 2 if route.get("teleport") else 0
        crystal_attempts = 0
        mismatch_attempts = 0
        logged_start = False

        def set_teleport_stage():
            nonlocal stage
            stage = "teleport"

        while True:
            try:
                with _nav_session.create_navigator(rt, teleporter, actions=actions, event=events.append) as navigator:
                    if crystal_retries:
                        events.append({"type": "crystal_route_attempt", "attempt": crystal_attempts + 1,
                                       "max_attempts": crystal_retries + 1})
                    if not logged_start:
                        logged_start = True
                        rt.log(
                            "正在后台沿路线自动寻路（WASD 控向）；最小化窗口后暂停，恢复后自动继续。"
                            if bg else (
                                "正在沿路线前往任务位置（WASD 全向寻路）；切出游戏会暂停，切回后自动继续。"
                                if navigator.wasd_mode
                                else "正在沿路线前往任务位置（鼠标转视角寻路）；切出游戏会暂停，切回后自动继续。"
                            ),
                            detail=True,
                        )
                    stage = "route_execution"
                    navigator.follow(model, entry_pose=entry_pose)
                break
            except NavigationMapMismatchError as error:
                if rt.stopped or not map_mismatch_retries:
                    raise
                mismatch_attempts += 1
                entry_pose = None
                teleporter.retry_after_map_mismatch(
                    route["teleport"],
                    error,
                    retry=mismatch_attempts,
                    max_retries=map_mismatch_retries,
                    on_transport=set_teleport_stage,
                )
            except NavigationStuckError as error:
                if rt.stopped or not crystal_retries:
                    raise
                if crystal_attempts >= crystal_retries:
                    raise NavigationStuckError(
                        f"星光结晶路线已重试 {crystal_retries} 次，仍卡住，本轮停止。") from error
                crystal_attempts += 1
                entry_pose = None
                events.append({"type": "crystal_route_retry", "retry": crystal_attempts,
                               "max_retries": crystal_retries, "reason": str(error),
                               "pose": locator.previous.dict() if locator.previous else None})
                rt.log(f"星光结晶路线卡住，返回起点重试（{crystal_attempts}/{crystal_retries}）。")
                inputs.release()
                inputs.check()
                stage = "teleport"
                teleporter.transport(route["teleport"])
        result = actions.complete() if actions else True
        nav_succeeded = bool(result)
        if actions and not result:
            rt.log(f"路线动作结束，获得 {actions.count}，目标 {actions.quota}。")
        rt.navigation_count = actions.count if actions else 0
        events.append({"type": "execution_result", "success": result,
                       **({"count": rt.navigation_count}
                          if actions is None or actions.executor != "crystal" else {})})
        if actions and not result and not rt.stopped and model is not None:
            active_route = getattr(navigator, "active_route", None) or model
            summary = summarize_route_telemetry(
                active_route, events, executor=actions.executor,
                mode=mode or "daily", success=False, stage=stage)
            rt.diagnostic("navigation_action_incomplete",
                          f"路线动作未达标（获得 {actions.count}，目标 {actions.quota}）",
                          details={"route": name, "stage": stage, "route_telemetry": summary,
                                   "events": events[-8:]})
        return result
    except (NavigationError, KeyError, OSError, TypeError, ValueError, RuntimeError, cv2.error) as error:
        if actions:
            rt.navigation_count = actions.count
        events.append({"type": "stopped", "stage": stage, "error_type": type(error).__name__, "reason": str(error)})
        if not rt.stopped:
            active_route = getattr(navigator, "active_route", None) or model
            summary = (summarize_route_telemetry(
                active_route, events,
                executor=actions.executor if actions else ("meteor" if meteor_travel else "navigation"),
                mode=mode or "daily", success=False, stage=stage)
                if active_route is not None else None)
            rt.diagnostic("navigation_" + stage, str(error),
                          details={"route": name, "stage": stage,
                                   **({"route_telemetry": summary} if summary else {}),
                                   "events": events[-8:]})
        selection_view = (stage == "teleport" and teleporter is not None
                          and teleporter.last_selection_frame is not None)
        map_view = (
            (stage == "teleport" or isinstance(error, NavigationMapMismatchError))
            and teleporter is not None and teleporter.last_frame is not None
        )
        frame = (
            teleporter.last_selection_frame if selection_view
            else teleporter.last_frame if map_view
            else (locator.last_frame if locator else None)
        )
        if frame is not None and frame.shape[:2] == (720, 1280):
            try:
                folder = logs_dir(resolved_root) / "navigation"
                folder.mkdir(parents=True, exist_ok=True)
                roi = ([830, 105, 440, 600] if selection_view else
                       [240, 180, 590, 365] if map_view else [54, 14, 134, 134])
                filename = datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-" + (
                    "map-details" if selection_view else "bigmap" if map_view else "minimap") + ".png"
                if save_image(folder / filename, frame, roi=roi):
                    events.append({"type": "failure_frame", "file": filename, "roi": roi,
                                   "heading_diagnostics": dict(locator.heading_diagnostics) if locator else {}})
                if stage == "route_execution":
                    scene_file = filename.replace("-minimap.png", "-scene.png")
                    if save_image(folder / scene_file, frame):
                        events.append({"type": "failure_scene", "file": scene_file,
                                       "roi": [0, 0, 1280, 720]})
            except (OSError, ValueError, cv2.error):
                rt.log("导航失败时的地图裁图未能保存。")
        if isinstance(error, NavigationError):
            rt.log(f"导航停止：{error}")
        else:
            rt.log("导航未能完成，本项已停止；具体原因已记录在导航日志中。")
        return False
    finally:
        rt.navigation_inputs = previous_inputs
        if inputs:
            try:
                inputs.release()
            except (OSError, RuntimeError, ValueError) as error:
                events.append({"type": "release_failed", "error_type": type(error).__name__, "reason": str(error)})
                rt.log("无法确认导航按键已全部释放，本轮停止，请检查游戏状态。")
                rt.navigation_halted = True
        active_route = getattr(navigator, "active_route", None) or model
        rt._pending_route_telemetry = {
            "name": name,
            "active_route": active_route,
            "events": events,
            "executor": actions.executor if actions else ("meteor" if meteor_travel else "navigation"),
            "mode": mode or "daily",
            "success": nav_succeeded,
            "stage": stage,
        }
        if not defer_telemetry:
            rt.flush_route_telemetry()
