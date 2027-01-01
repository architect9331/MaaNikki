"""File-based navigation trials with optional home or bottle actions."""
from __future__ import annotations

from client_config import config_dir, logs_dir
from file_io import write_json

import ctypes
from copy import deepcopy
from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
import re
from types import SimpleNamespace
from task_control import task_time as time

import cv2

from .runtime import Runtime, RESOURCE
from .settings import ROOT, foreground_inputs as inputs_allowed
from .startup import focus_game
from account_state import AccountState, LOCKED_TELEPORT_TTL_DAYS
from navigation.controller import BackgroundInput, ForegroundInput
from navigation.session import create_navigator
from navigation.models import NavigationError, NavigationLockedError, NavigationMapMismatchError, maps, parse_route
from navigation.telemetry import record_route_telemetry
from navigation.teleport import Teleporter
from navigation.vision import Locator
from adventure_report import try_record_adventure_entry


def _route_teleport_targets(model) -> list[tuple[str, str, str]]:
    """Collect deduplicated (map_id, region, spire_name) checkpoints required by a route."""
    targets: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    checkpoints = []
    start_tp = model.document.get("teleport") if isinstance(model.document, dict) else None
    if isinstance(start_tp, dict):
        checkpoints.append(start_tp)
    for point in getattr(model, "points", ()) or ():
        if getattr(point, "action", "") == "teleport":
            cp = (point.params or {}).get("checkpoint")
            if isinstance(cp, dict):
                checkpoints.append(cp)
    for cp in checkpoints:
        region = str(cp.get("region") or "").strip()
        name = str(cp.get("name") or "").strip()
        if region or name:
            key = (model.map_id, region, name)
            if key not in seen:
                seen.add(key)
                targets.append(key)
    return targets


NAVIGATION_ACTIONS = {"", "teleport", "wait"}
# Actions a user route may run. Others need task-specific setup from their daily task.
USER_ACTIONS = NAVIGATION_ACTIONS | {"collect", "insect", "fishing", "fishing_coin", "face", "bottle", "macro", "key", "aoe_gather"}
USER_MACROS = {"starsea_fall", "zhaoxi_attack"}
MAX_COLLECTION_ROUTES = 1024
TRIAL_FILE = config_dir(ROOT) / "route_trial.json"
TRIAL_PUBLISH_INTERVAL = 0.35
EVENTS_FLUSH_BATCH = 32
EVENTS_FLUSH_INTERVAL = 0.5
EVENTS_IMMEDIATE_FLUSH_TYPES = frozenset({
    "waypoint",
    "phase",
    "stopped",
    "inputs_released",
    "bottle_arrival",
    "bottle_result",
    "collection_recovery",
    "collection_entry",
    "window_ready",
})


def _write_json_optional_durable(path, data, *, durable: bool = True):
    if durable:
        write_json(path, data)
        return
    try:
        write_json(path, data, durable=False)
    except TypeError:
        write_json(path, data)


def build_trial_suggestions(waypoints: list[dict], start_offset: int = 0) -> list[dict]:
    """Build bounded coordinate & radius tuning suggestions from a trial telemetry summary."""
    suggestions = []
    for wp in waypoints:
        local_idx = int(wp.get("index", 0))
        route_idx = local_idx + start_offset
        outcome = wp.get("outcome") or "clean"
        if outcome == "clean":
            continue
        target = wp.get("target") or [0.0, 0.0]
        actual = wp.get("actual")
        cfg_rad = float(wp.get("configured_radius") or 1.0)
        precise = bool(wp.get("precise"))
        dx, dy = float(wp.get("dx") or 0.0), float(wp.get("dy") or 0.0)
        drift_dx, drift_dy = float(wp.get("drift_dx") or 0.0), float(wp.get("drift_dy") or 0.0)
        miss_dist = wp.get("closest_miss_dist")
        nudge_x = nudge_y = 0.0
        next_rad = cfg_rad
        reason = ""
        if outcome == "turnback":
            if precise and math.hypot(drift_dx, drift_dy) >= 0.12:
                nudge_x = round(max(-0.6, min(0.6, -drift_dx * 0.5)), 2)
                nudge_y = round(max(-0.6, min(0.6, -drift_dy * 0.5)), 2)
                reason = "刹车滑行折返，建议向进入方向微调点位"
            else:
                cand = max(cfg_rad + 0.35, float(miss_dist) * 1.15 if isinstance(miss_dist, (int, float)) else cfg_rad * 1.25)
                next_rad = round(min(max(3.0, cfg_rad + 0.2), cand, cfg_rad * 1.4), 2)
                if math.hypot(dx, dy) >= 0.2 and actual is not None:
                    nudge_x = round(max(-0.6, min(0.6, dx * 0.4)), 2)
                    nudge_y = round(max(-0.6, min(0.6, dy * 0.4)), 2)
                reason = "途经擦边折返，建议放宽到达范围或靠拢实测轨迹"
        elif outcome in ("recovered", "failed"):
            if actual is not None and math.hypot(dx, dy) >= 0.15 and math.hypot(dx, dy) <= max(cfg_rad * 2.5, 4.0):
                mag = math.hypot(dx, dy)
                scale = min(0.6, mag * 0.35)
                nudge_x = round(-dx / mag * scale, 2)
                nudge_y = round(-dy / mag * scale, 2)
            if not precise:
                next_rad = round(min(3.5, cfg_rad + 0.35), 2)
            reason = "此处发生卡地形或脱困，建议微调避开受阻侧"
        elif outcome == "action_missed":
            if actual is not None and math.hypot(dx, dy) >= 0.15 and math.hypot(dx, dy) <= 2.5:
                nudge_x = round(max(-0.5, min(0.5, -dx * 0.4)), 2)
                nudge_y = round(max(-0.5, min(0.5, -dy * 0.4)), 2)
            next_rad = round(max(0.3, min(cfg_rad, 0.5)), 2)
            reason = "交互或采集未确认，建议收紧范围或调整站位"
        if abs(nudge_x) >= 0.02 or abs(nudge_y) >= 0.02 or abs(next_rad - cfg_rad) >= 0.05:
            suggestions.append({
                "index": route_idx,
                "outcome": outcome,
                "reason": reason,
                "x": round(float(target[0]) + nudge_x, 2),
                "y": round(float(target[1]) + nudge_y, 2),
                "radius": next_rad,
                "actual": actual,
            })
    return suggestions


_LOGGER = logging.getLogger(__name__)


def _default_allowed_route_roots(resource: Path) -> list[Path]:
    return [
        (config_dir(ROOT) / "routes").resolve(),
        (ROOT / "resource" / "routes").resolve(),
        (resource / "routes").resolve(),
    ]


def _ensure_allowed_route_path(path: Path, allowed_roots: list[Path]) -> Path:
    if path.is_symlink():
        raise ValueError(f"路线文件路径不允许符号链接：{path}")
    resolved = path.resolve()
    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise ValueError(f"路线文件路径超出允许目录范围：{path}")
    return resolved


def _resolve_route_file_path(resource: Path, filename: str, *, allowed_roots=None) -> Path:
    if not isinstance(filename, str) or not filename.strip():
        raise NavigationError("路线文件路径无效。")
    raw_name = filename.strip()
    raw_path = Path(raw_name).expanduser()
    roots = (
        [Path(r).resolve() for r in allowed_roots]
        if allowed_roots is not None
        else _default_allowed_route_roots(resource)
    )
    path = raw_path if raw_path.is_absolute() else (ROOT / raw_path)
    is_bare_filename = (
        not raw_path.is_absolute()
        and ".." not in raw_path.parts
        and raw_path.name == raw_name
    )
    if is_bare_filename and not path.is_file() and path.suffix.lower() == ".json":
        for candidate in (
            config_dir(ROOT) / "routes" / path.name,
            resource / "routes/collections" / path.name,
            resource / "routes/aoe" / path.name,
            resource / "routes/gingerbread" / path.name,
            resource / "routes/daily" / path.name,
        ):
            if candidate.is_file():
                path = candidate
                break
    return _ensure_allowed_route_path(path, roots)


def read_test_document(resource: Path, settings: dict, *, allowed_roots=None):
    """Read a single file snapshot, including optional collection manifests."""
    filename, name = settings.get("file", ""), settings.get("route", "")
    if isinstance(filename, str) and not name and re.fullmatch(r"[a-zA-Z0-9_-]+", filename.strip()):
        name = filename.strip()
        filename = ""
    roots = (
        [Path(r).resolve() for r in allowed_roots]
        if allowed_roots is not None
        else _default_allowed_route_roots(resource)
    )
    if filename:
        path = _resolve_route_file_path(resource, filename, allowed_roots=roots)
    else:
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
            raise NavigationError("请先选择要运行的路线。")
        path = resource / "routes" / "daily" / (name+".json")
        if not path.is_file():
            path = resource / "routes" / "collections" / (name+".json")
        if not path.is_file():
            path = resource / "routes" / "aoe" / (name+".json")
        if not path.is_file():
            path = resource / "routes" / "gingerbread" / (name+".json")
        if not path.is_file():
            path = config_dir(ROOT) / "routes" / (name+".json")
        path = _ensure_allowed_route_path(path, roots)
    if path.suffix.lower() != ".json" or not path.is_file() or path.stat().st_size > 1024*1024:
        raise NavigationError("路线文件不存在、不是 JSON 或超过 1 MB。")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def resolve_multi_route_document(resource: Path, settings: dict):
    """Resolve single or multi-selected routes into a route document or route_collection."""
    selected_crystals = [i for i in range(1, 9) if settings.get(f"crystal_r{i}")]
    if selected_crystals:
        label = "全部 1–8" if len(selected_crystals) == 8 else "、".join(str(i) for i in selected_crystals)
        return {
            "schema_version": 1,
            "kind": "route_collection",
            "id": "starsea_crystals",
            "title": f"星海星光结晶合集（路线 {label}）",
            "map": "starsea",
            "continue_on_failure": True,
            "routes": [
                {"route": f"xinghai_crystal_{i}", "title": f"结晶路线 {i}"}
                for i in selected_crystals
            ],
        }
    raw_files = settings.get("files")
    items: list[str] = []
    if isinstance(raw_files, list):
        items = [str(x).strip() for x in raw_files if str(x).strip()]
    elif isinstance(raw_files, str) and raw_files.strip():
        items = [p.strip() for p in re.split(r"[,;\n]+", raw_files) if p.strip()]
    else:
        f_val = settings.get("file", "")
        if isinstance(f_val, str) and any(sep in f_val for sep in (",", ";", "\n")):
            items = [p.strip() for p in re.split(r"[,;\n]+", f_val) if p.strip()]

    if not items:
        return read_test_document(resource, settings)
    if len(items) == 1:
        return read_test_document(resource, {**settings, "file": items[0], "route": ""})

    routes_list: list[dict] = []
    seen_ids: set[str] = set()
    for token in items:
        doc = read_test_document(resource, {"file": token})
        if isinstance(doc, dict) and doc.get("kind") == "route_collection":
            for entry in doc.get("routes") or []:
                if isinstance(entry, dict) and isinstance(entry.get("route"), str):
                    rid = entry["route"].strip()
                    if rid and rid not in seen_ids:
                        seen_ids.add(rid)
                        routes_list.append(dict(entry))
        elif isinstance(doc, dict) and isinstance(doc.get("id"), str):
            rid = doc["id"].strip()
            if rid and rid not in seen_ids:
                seen_ids.add(rid)
                entry_obj = {"route": rid, "title": str(doc.get("title") or rid)}
                if not re.fullmatch(r"[a-zA-Z0-9_-]+", token):
                    entry_obj["file"] = token
                routes_list.append(entry_obj)
    if not routes_list:
        raise NavigationError("请先选择至少一条要执行的采集路线。")
    return {
        "schema_version": 1,
        "kind": "route_collection",
        "id": "multi_selected_routes",
        "title": f"多选采集队列（共 {len(routes_list)} 条）",
        "continue_on_failure": True,
        "routes": routes_list,
    }


def from_point(document, start):
    """Trial a route from a chosen point; the start teleport no longer applies."""
    if not start:
        return document
    points = document.get("points") if isinstance(document, dict) else None
    if type(start) is not int or not isinstance(points, list) or not 0 < start < len(points):
        raise NavigationError("试跑的起始点无效。")
    document = {**document, "points": points[start:]}
    document.pop("teleport", None)
    return document


def test_document(resource: Path, settings: dict, *, document=None, allowed_roots=None):
    """Validate one fixed snapshot before connecting or sending input."""
    mode = settings.get("mode", "movement")
    if mode not in {"movement", "home", "bottle", "full"}:
        raise NavigationError("路线测试模式无效。")
    home = mode == "home"
    bottle = mode == "bottle"
    if document is None:
        document = read_test_document(resource, settings, allowed_roots=allowed_roots)
    if not isinstance(document, dict) or not isinstance(document.get("points"), list):
        raise NavigationError("路线必须包含 points 点位列表。")
    if not isinstance(document.get("id"), str) or not document["id"].strip():
        raise NavigationError("路线需要有效的 id。")
    if not 1 <= len(document["points"]) <= 1000:
        raise NavigationError("路线点位数量必须在 1 到 1000 之间。")
    spec = maps(resource).get(document.get("map"))
    if spec is None:
        raise NavigationError("路线地图不受支持。")
    if home and document.get("map") != "home":
        raise NavigationError("家园测试路线必须使用家园地图。")
    if bottle and document.get("map") != "starsea":
        raise NavigationError("漂流瓶测试路线必须使用星海地图。")

    def number(value, minimum, maximum):
        return type(value) in (int, float) and math.isfinite(value) and minimum <= value <= maximum

    maximum_timeout = 900
    if not number(document.get("timeout", 120), 1, maximum_timeout) or not number(document.get("start_radius", 6), .1, 30):
        raise NavigationError(f"路线超时须为 1–{maximum_timeout} 秒，起点误差须为 0.1–30。")
    for index, point in enumerate(document["points"]):
        if not isinstance(point, dict):
            raise NavigationError(f"第 {index+1} 点格式无效。")
        action, param = point.get("action", ""), point.get("params", {})
        if not isinstance(action, str) or not isinstance(param, dict):
            raise NavigationError(f"第 {index+1} 点的动作或参数格式无效。")
        if action == "wait" and not number(param.get("seconds"), 0, 180):
            raise NavigationError(f"第 {index+1} 点的等待时间须为 0–180 秒。")
        if action == "aoe_gather":
            from navigation.aoe_gather import validate_aoe_params
            aoe_err = validate_aoe_params(param)
            if aoe_err:
                raise NavigationError(f"第 {index+1} 点：{aoe_err}")
        if mode == "full" and (action not in USER_ACTIONS
                               or action == "macro" and param.get("id") not in USER_MACROS):
            raise NavigationError(f"第 {index+1} 点的动作不能用于自定义路线。")
        if bottle and action not in NAVIGATION_ACTIONS | {"bottle"}:
            raise NavigationError(f"第 {index+1} 点不是支持的漂流瓶测试动作。")
        if home:
            if action not in {"", "teleport", "fishing_star", "macro", "wait"}:
                raise NavigationError(f"第 {index+1} 点不是支持的家园动作。")
            if action == "macro" and param.get("id") != "starsea_fall":
                raise NavigationError("家园测试仅支持原地下落攻击宏。")
        if (not number(point.get("x"), 0, spec.width) or not number(point.get("y"), 0, spec.height)
                or not number(point.get("radius", 3), .1, 30) or type(point.get("jump", False)) is not bool):
            raise NavigationError(f"第 {index+1} 点的坐标、半径或跳跃设置无效。")
    if bottle and not any(point.get("action") == "bottle" for point in document["points"]):
        raise NavigationError("漂流瓶测试路线缺少拾取点位。")
    checkpoints = [document.get("teleport")]
    checkpoints += [point.get("params", {}).get("checkpoint") for point in document["points"]
                    if point.get("action") == "teleport"]
    if any(checkpoint is None for checkpoint in checkpoints[1:]):
        raise NavigationError("路线的传送动作缺少传送点。")
    for checkpoint in checkpoints:
        if checkpoint is None:
            continue
        if (not isinstance(checkpoint, dict)
                or any(not isinstance(checkpoint.get(key), str) or not checkpoint[key].strip()
                       for key in ("name", "province", "region"))
                or not number(checkpoint.get("x"), 0, spec.width)
                or not number(checkpoint.get("y"), 0, spec.height)):
            raise NavigationError("传送点名称、区域或坐标无效。")
    model = parse_route(document)
    return model, spec


def navigation_route(model):
    """Keep the source snapshot intact and build the navigation-only plan."""
    document = deepcopy(model.document)
    skipped = []
    for index, point in enumerate(document["points"]):
        # Falling is part of traversing the bubble route, rather than a task
        # interaction. Keep that movement macro in navigation-only runs.
        falling = (point.get("action") == "macro"
                   and point.get("params", {}).get("id") == "starsea_fall")
        if point.get("action", "") not in NAVIGATION_ACTIONS and not falling:
            action = point.pop("action")
            skipped.append({"index": index, "action": action})
            point.pop("params", None)
            if action == "bottle":
                # Compare the same settled pickup position in navigation mode,
                # while leaving the bottle interaction disabled.
                point.update(action="wait", params={"seconds": 0})
    return parse_route(document), skipped


class TestInputs(ForegroundInput):
    def focus_details(self):
        if self.mac is not None:
            return super().focus_details()
        hwnd = self.user32.GetForegroundWindow()
        text = ctypes.create_unicode_buffer(1024)
        if hwnd:
            self.user32.GetWindowTextW(hwnd, text, len(text))
        return {"game_hwnd": self.hwnd, "foreground_hwnd": int(hwnd or 0), "foreground_title": text.value}


class TestTeleporter(Teleporter):
    def nearby(self, route):
        self.rt.phase("nearby", "正在确认角色到路线的最短距离。")
        return super().nearby(route)

    def transport(self, checkpoint, *, on_map_ready=None, reuse_map=False):
        self.rt.phase("teleport", "正在打开地图并选择传送点："+checkpoint["name"]+"。")
        return super().transport(checkpoint, on_map_ready=on_map_ready, reuse_map=reuse_map)

    def region(self, checkpoint):
        self.rt.phase("region", "正在确认地图区域："+checkpoint["region"]+"。")
        return super().region(checkpoint)

    def center(self, x, y, force=False, *, allow_visible=False):
        self.rt.phase("checkpoint", "正在定位地图中的传送点。")
        return super().center(x, y, force, allow_visible=allow_visible)

    def confirm_transport(self, checkpoint):
        self.rt.phase("arrival", "正在确认传送并等待落地。")
        return super().confirm_transport(checkpoint)


class RouteTest(Runtime):
    dev_only = True
    label = "路线测试"
    default_mode = "movement"
    teleporter_type = None

    def telemetry_mode(self, mode):
        return f"test_{mode}"

    def __init__(self, context):
        super().__init__(context)
        self.directory = None
        self.stage = "preflight"
        self.last_capture = None
        self.progress_message = None
        self.bottle_results = []
        self.review_points = []
        self.last_pose = None
        self.arrival_evidence = {}
        self.last_result = None
        self.collection_entry = None
        self.telemetry_events = []
        self.start_offset = 0
        self.current_local_index = 0
        self.trial_document = None
        self.trial_published_at = 0.0
        self._events_stream = None
        self._events_path = None
        self._events_last_flush = 0.0
        self._events_pending = 0

    def _close_events_stream(self):
        stream = self._events_stream
        self._events_stream = None
        self._events_path = None
        self._events_pending = 0
        if stream is not None:
            try:
                stream.flush()
            except OSError:
                pass
            try:
                stream.close()
            except OSError:
                pass

    def _append_event_jsonl(self, value: dict):
        if not self.directory:
            return
        target = self.directory / "events.jsonl"
        if self._events_stream is None or self._events_path != target:
            self._close_events_stream()
            self._events_stream = target.open("a", encoding="utf-8", buffering=8192)
            self._events_path = target
            self._events_last_flush = time.monotonic()
            self._events_pending = 0
        self._events_stream.write(json.dumps({"time": time.time(), **value}, ensure_ascii=False) + "\n")
        self._events_pending += 1
        now = time.monotonic()
        ev_type = value.get("type")
        if (
            ev_type in EVENTS_IMMEDIATE_FLUSH_TYPES
            or self._events_pending >= EVENTS_FLUSH_BATCH
            or (now - self._events_last_flush) >= EVENTS_FLUSH_INTERVAL
        ):
            self._events_stream.flush()
            self._events_last_flush = now
            self._events_pending = 0

    def __del__(self):
        try:
            self._close_events_stream()
        except Exception:
            pass

    def publish_trial(self, *, force=False):
        if self.trial_document is None:
            return
        now = time.monotonic()
        if not force and now - self.trial_published_at < TRIAL_PUBLISH_INTERVAL:
            return
        self.trial_published_at = now
        is_terminal = force and self.trial_document.get("state") in ("finished", "failed")
        try:
            _write_json_optional_durable(TRIAL_FILE, self.trial_document, durable=is_terminal)
        except OSError:
            pass

    def capture(self):
        frame = super().capture()
        if frame is not None:
            self.last_capture = frame
        return frame

    def event(self, value):
        self.telemetry_events.append(value)
        if value.get("type") == "route_entry":
            self.current_local_index = value["index"]
            number = self.start_offset + self.current_local_index + 1
            self.progress_message = f"距路线 {value['distance']:.1f} 地图像素，就近接入并前往第 {number} 点。"
            if self.trial_document is not None:
                self.trial_document.update(current_index=number - 1, message=self.progress_message)
                self.publish_trial(force=True)
        if value.get("type") == "pose":
            self.last_pose = value
            if self.trial_document is not None and value.get("position_reliable", True):
                self.trial_document["pose"] = {
                    "x": round(float(value["x"]), 2),
                    "y": round(float(value["y"]), 2),
                    "heading": value.get("heading"),
                }
                self.trial_document["current_index"] = self.start_offset + self.current_local_index
                self.publish_trial()
        if value.get("type") == "waypoint":
            self.current_local_index = int(value["index"]) + 1
            if self.trial_document is not None:
                self.trial_document["current_index"] = self.start_offset + self.current_local_index
                self.trial_document["message"] = f"已到达第 {self.start_offset + int(value['index']) + 1} 点"
                self.publish_trial(force=True)
        if value.get("type") == "waypoint" and self.review_points:
            index = value["index"]
            point = self.review_points[index]
            if point.get("action") == "bottle":
                # Bottle arrivals (including navigation-only waits) are settled
                # with movement released by Navigator.
                # Reuse its observation, without another capture or input pulse.
                evidence = {"index": index, "sample": point.get("params", {}).get("sample"),
                            "target": {key: point[key] for key in ("x", "y")},
                            "sample_position": point.get("params", {}).get("sample_position"),
                            "pose": self.last_pose, "frame": None}
                if self.directory and self.last_capture is not None:
                    try:
                        filename = f"point-{index+1:03d}.png"
                        from diagnostics import save_image
                        save_image(self.directory / filename, self.last_capture)
                        evidence["frame"] = filename
                    except (OSError, ValueError, cv2.error):
                        pass
                self.arrival_evidence = evidence
                self.event({"type": "bottle_arrival", **evidence})
        if value.get("type") == "bottle_result":
            value = {**value, "arrival": self.arrival_evidence}
            self.bottle_results.append(value)
            label = value.get("sample") or str(len(self.bottle_results))
            status = "已拾取" if value["success"] else "未确认拾取"
            self.progress_message = f"漂流瓶点位 {label}：{status}，继续下一个点位。"
        if self.directory:
            try:
                self._append_event_jsonl(value)
            except OSError as exc:
                self._close_events_stream()
                _LOGGER.warning("写入路线事件日志失败：%s", exc)
        if value.get("type") == "waypoint" and self.collection_entry is None:
            self.progress_message = f"{self.label}：已到达第 {value['index']+1} 点，共 {value['total']+1} 点。"
        # UI log callbacks can block on a pipeline RPC. Defer them while
        # movement is held so logging cannot extend a pulse past its waypoint.
        inputs = self.navigation_inputs
        if self.progress_message and (inputs is None or not inputs.held and not inputs.buttons):
            self.log(self.progress_message, live=True)
            self.progress_message = None

    def phase(self, stage, message):
        self.stage = stage
        self.event({"type": "phase", "phase": stage})
        if self.trial_document is not None:
            self.trial_document["state"] = "running"
            self.trial_document["message"] = message
            self.publish_trial(force=True)
        self.log(f"{self.label}：{message}", live=True)

    def after_route_reteleport(self):
        """Restore temporary movement abilities lost on a map-mismatch retry."""

    def prepare_route(self, settings, actions, inputs):
        """Task-specific setup after arriving at the route start, before walking."""
        route_doc = getattr(getattr(actions, "route", None), "document", None)
        if not isinstance(route_doc, dict):
            return
        from navigation.aoe_gather import AoeGatherController, inspect_route_requirements
        reqs = inspect_route_requirements(route_doc)
        if reqs.has_aoe_points or reqs.uses_forest_light:
            ctrl = AoeGatherController(self, inputs, self.event, settings=settings)
            if actions is not None:
                actions.aoe_gather = ctrl
            ctrl.prepare(route_doc, actions=actions)

    def _resolve_locked_teleport_account(self, *, allow_focus=False):
        """Resolve UID-scoped account state from live pixels; never guess from saved index."""
        if self.dev_only:
            return None, False
        from task_control import active_session
        session = active_session()
        known_uid = self._account_uid or (getattr(session, "account_uid", None) if session else None)
        did_focus = False
        if not known_uid:
            if not allow_focus or self.stopped:
                return None, False
            bg = self.background_mode()
            if not bg:
                if not inputs_allowed():
                    return None, False
                temp_inputs = TestInputs(
                    self.controller, lambda: self.stopped,
                    lambda: self.hit("MaaNikki_MainDetected"), bindings=self.game_keys,
                )
                try:
                    focus_game(self, temp_inputs)
                    did_focus = True
                except NavigationError:
                    return None, False
        try:
            return AccountState.for_runtime(ROOT, self), did_focus
        except (OSError, ValueError, RuntimeError) as error:
            self.log(f"未获取到当前账号 UID，未解锁传送点跳过仅在本次运行内生效：{error}", detail=True)
            return None, did_focus

    def _sync_locked_teleport_memory(self, account, *, confirmed_regions=(), confirmed_spires=(),
                                     locked_target=None):
        """Best-effort update of UID-scoped locked region/spire memory."""
        if account is None or self.dev_only:
            return
        if confirmed_regions or confirmed_spires:
            try:
                if account.clear_locked_teleport(regions=confirmed_regions, spires=confirmed_spires):
                    self.log("检测到曾跳过未解锁的区域或流转之柱现已解锁，已清除跳过记忆。")
            except (OSError, ValueError, RuntimeError) as error:
                self.log(f"清除未解锁传送点记忆失败：{error}", detail=True)
        if isinstance(locked_target, dict) and locked_target.get("kind") in {"region", "spire"}:
            try:
                account.record_locked_teleport(
                    kind=locked_target["kind"],
                    map_id=locked_target.get("map") or "",
                    region=locked_target.get("region") or "",
                    name=locked_target.get("name") or "",
                )
            except (OSError, ValueError, RuntimeError) as error:
                self.log(f"保存未解锁传送点记忆失败：{error}", detail=True)

    def run_test(self, settings):
        try:
            if self.dev_only and os.environ.get("PI_MAANIKKI_DEV_MODE") != "1":
                raise NavigationError("请开启客户端设置中的开发模式后再测试路线。")
            settings = {"mode": self.default_mode, **settings}
            self.start_offset = int(settings.get("start", 0) or 0)
            source = resolve_multi_route_document(RESOURCE, settings)
            if isinstance(source, dict) and source.get("kind") == "route_collection":
                return self.run_collection(settings, source)
            source = from_point(source, self.start_offset)
            prepared = test_document(RESOURCE, settings, document=source)
        except (NavigationError, OSError, KeyError, TypeError, ValueError) as error:
            self.log(f"{self.label}停止：{error}")
            return False
        return self.run_single(settings, prepared=prepared)

    def run_collection(self, settings, source):
        """Freeze every route before input; record each run independently."""
        mode = settings.get("mode", self.default_mode)
        if self.dev_only and mode != "movement":
            raise NavigationError("路线合集请使用“路线导航”模式。")
        if mode not in {"movement", "full"}:
            raise NavigationError("路线合集模式无效。")
        entries = source.get("routes")
        if (source.get("schema_version") != 1
                or (self.dev_only and source.get("map") != "starsea")
                or not isinstance(source.get("id"), str) or not source["id"].strip()
                or not isinstance(entries, list) or not entries
                or type(source.get("continue_on_failure", True)) is not bool):
            raise NavigationError("路线合集格式无效。")
        if len(entries) > MAX_COLLECTION_ROUTES:
            raise NavigationError(f"路线合集最多支持 {MAX_COLLECTION_ROUTES} 条路线（当前 {len(entries)} 条）。")
        prepared = []
        names = set()
        for index, entry in enumerate(entries, 1):
            if not isinstance(entry, dict) or not isinstance(entry.get("route"), str):
                raise NavigationError(f"合集第 {index} 条需要指定路线名。")
            name = entry["route"]
            if name in names:
                raise NavigationError("路线合集中存在重复路线："+name)
            entry_file = entry.get("file", "")
            if entry_file:
                if not isinstance(entry_file, str):
                    raise ValueError(f"合集第 {index} 条路线文件路径无效。")
                entry_file = str(_resolve_route_file_path(RESOURCE, entry_file))
            elif not self.dev_only:
                user_candidate = config_dir(ROOT) / "routes" / f"{name}.json"
                if user_candidate.is_file():
                    entry_file = str(_ensure_allowed_route_path(user_candidate, _default_allowed_route_roots(RESOURCE)))
            child_settings = {"file": entry_file, "mode": mode} if entry_file else {"route": name, "mode": mode}
            model, spec = test_document(RESOURCE, child_settings)
            if self.dev_only and (model.map_id != "starsea" or not model.document.get("teleport")):
                raise NavigationError("合集路线需要星海地图和起始传送点："+name)
            execution = navigation_route(model)[0] if mode == "movement" else model
            from navigation.daily_route import preflight
            preflight(RESOURCE, execution, "navigation")
            title = entry.get("title") or model.document.get("title") or name
            if not isinstance(title, str) or not title.strip():
                raise NavigationError(f"合集第 {index} 条名称无效。")
            prepared.append((model, spec, title))
            names.add(name)

        directory = logs_dir(ROOT) / "navigation" / (datetime.now().strftime("%Y%m%d-%H%M%S-%f")+"-route-collection")
        directory.mkdir(parents=True)
        write_json(directory / "collection.json", source)
        summary = {"collection": source["id"], "success": False, "planned": len(prepared),
                   "started_at": datetime.now().astimezone().isoformat(), "routes": []}
        _write_json_optional_durable(directory / "result.json", summary, durable=False)
        collection_title = str(source.get("title") or "路线清单").strip()
        self.log(f"{collection_title}：共 {len(prepared)} 条路线，开始逐条运行。")
        try:
            consecutive_empty_routes = 0
            session_total_picked = 0
            locked_memory_mode = str(settings.get("locked_teleport_memory") or "remember")
            locked_regions: set[tuple[str, str]] = set()
            locked_spires: set[tuple[str, str, str]] = set()
            remembered_regions: set[tuple[str, str]] = set()
            remembered_spires: set[tuple[str, str, str]] = set()
            account, did_focus = self._resolve_locked_teleport_account(allow_focus=True)
            needs_refocus = not did_focus
            if account is not None and locked_memory_mode != "recheck":
                try:
                    remembered_regions, remembered_spires = account.locked_teleports()
                except (OSError, ValueError, RuntimeError) as error:
                    self.log(f"读取未解锁传送点记忆失败：{error}", detail=True)
                if remembered_regions or remembered_spires:
                    parts = []
                    if remembered_regions:
                        parts.append(f"{len(remembered_regions)} 个区域")
                    if remembered_spires:
                        parts.append(f"{len(remembered_spires)} 个流转之柱")
                    self.log(f"已载入本账号未解锁跳过记忆：{'、'.join(parts)}（{LOCKED_TELEPORT_TTL_DAYS} 天内免重复尝试）。")
            for index, (model, spec, title) in enumerate(prepared, 1):
                if self.stopped:
                    summary["stopped"] = True
                    break
                skip_reason = None
                skip_stage = "region"
                skip_from_memory = False
                for t_map, t_region, t_name in _route_teleport_targets(model):
                    if t_region and (t_map, t_region) in (locked_regions | remembered_regions):
                        skip_from_memory = (t_map, t_region) not in locked_regions
                        skip_stage = "region"
                        skip_reason = f"地图区域「{t_region}」尚未解锁。"
                        break
                    if t_region and t_name and (t_map, t_region, t_name) in (locked_spires | remembered_spires):
                        skip_from_memory = (t_map, t_region, t_name) not in locked_spires
                        skip_stage = "selection"
                        skip_reason = f"传送点「{t_name}」尚未解锁。"
                        break
                if skip_reason is not None:
                    summary["routes"].append({
                        "index": index,
                        "route": model.id,
                        "title": title,
                        "directory": None,
                        "active_seconds": 0.0,
                        "success": False,
                        "skipped_locked": True,
                        "skipped_from_memory": skip_from_memory,
                        "stage": skip_stage,
                        "error_type": "NavigationLockedError",
                        "error": skip_reason,
                    })
                    _write_json_optional_durable(directory / "result.json", summary, durable=False)
                    mem_tag = "（按账号记忆直接跳过）" if skip_from_memory else "直接跳过。"
                    self.log(f"{collection_title} {index}/{len(prepared)}：{title}，{skip_reason}{mem_tag}")
                    continue
                self.log(f"{collection_title} {index}/{len(prepared)}：{title}。")
                runner = type(self)(self.context)
                runner.collection_entry = {"collection": source["id"], "index": index,
                                           "total": len(prepared), "title": title}
                child = directory / f"route-{index:02d}"
                started = time.monotonic()
                child_run_settings = {
                    "mode": mode,
                    "empty_streak": consecutive_empty_routes,
                    **({k: settings[k] for k in ("adaptive_exit", "quiet_seconds", "initial_wait_seconds",
                                                 "gingerbread_summon", "gingerbread_ability_plan",
                                                 "aoe_auto_setup", "aoe_ability_plan",
                                                 "firefly_regrow", "insect_harvest_mode")
                        if k in settings}),
                }
                ok = runner.run_single(child_run_settings, prepared=(model, spec),
                                       directory=child, refocus=needs_refocus)
                needs_refocus = False
                details = runner.last_result or {"success": False, "error": "执行结果未保存"}
                if account is None and not self.dev_only:
                    account, _ = self._resolve_locked_teleport_account(allow_focus=False)
                confirmed_regions = [tuple(item) for item in details.get("confirmed_regions", []) if len(item) == 2]
                confirmed_spires = [tuple(item) for item in details.get("confirmed_spires", []) if len(item) == 3]
                for reg_key in confirmed_regions:
                    locked_regions.discard(reg_key)
                    remembered_regions.discard(reg_key)
                for sp_key in confirmed_spires:
                    locked_spires.discard(sp_key)
                    remembered_spires.discard(sp_key)
                    locked_regions.discard((sp_key[0], sp_key[1]))
                    remembered_regions.discard((sp_key[0], sp_key[1]))
                err_text = str(details.get("error") or "")
                locked_target = details.get("locked_target") if isinstance(details.get("locked_target"), dict) else None
                locked_match = re.search(r"地图区域「(.+?)」尚未解锁", err_text)
                if not ok and (details.get("skipped_locked") or locked_match or err_text == "传送点尚未解锁。"):
                    details["skipped_locked"] = True
                    if locked_target is None:
                        start_tp = model.document.get("teleport") if isinstance(model.document.get("teleport"), dict) else {}
                        if locked_match:
                            locked_target = {
                                "kind": "region",
                                "map": model.map_id,
                                "region": locked_match.group(1),
                                "name": "",
                            }
                        elif start_tp.get("region") and start_tp.get("name"):
                            locked_target = {
                                "kind": "spire",
                                "map": model.map_id,
                                "region": str(start_tp["region"]),
                                "name": str(start_tp["name"]),
                            }
                    if isinstance(locked_target, dict):
                        l_map = str(locked_target.get("map") or model.map_id)
                        l_region = str(locked_target.get("region") or "")
                        l_name = str(locked_target.get("name") or "")
                        if locked_target.get("kind") == "region" and l_region:
                            locked_regions.add((l_map, l_region))
                        elif locked_target.get("kind") == "spire" and l_region and l_name:
                            locked_spires.add((l_map, l_region, l_name))
                self._sync_locked_teleport_memory(
                    account,
                    confirmed_regions=confirmed_regions,
                    confirmed_spires=confirmed_spires,
                    locked_target=locked_target if details.get("skipped_locked") else None,
                )
                gb_info = details.get("gingerbread") if isinstance(details.get("gingerbread"), dict) else None
                if gb_info is not None:
                    picked_now = int(gb_info.get("total_picked") or 0)
                    session_total_picked += picked_now
                    if int(gb_info.get("expected_0_15m") or 0) >= 4 and picked_now == 0:
                        consecutive_empty_routes += 1
                        if consecutive_empty_routes == 1 and session_total_picked == 0:
                            hint = "提示：首条路线未读取到新材料拾取提示，请确认已召唤小姜饼人随行，或该区域材料尚在冷却中。"
                            self.log(hint, ui_text=hint)
                        elif consecutive_empty_routes == 3 and session_total_picked == 0:
                            hint = "注意：已连续 3 条路线未读取到拾取提示，请确认右下角已切换并召唤小姜饼人随行。"
                            self.log(hint, ui_text=hint)
                    elif picked_now > 0:
                        consecutive_empty_routes = 0
                compact_details = dict(details)
                if isinstance(compact_details.get("telemetry"), dict):
                    compact_details["telemetry"] = {
                        k: v for k, v in compact_details["telemetry"].items() if k != "waypoints"
                    }
                if isinstance(compact_details.get("gingerbread"), dict):
                    compact_details["gingerbread"] = {
                        k: v for k, v in compact_details["gingerbread"].items() if k != "waypoints"
                    }
                summary["routes"].append({"index": index, "route": model.id, "title": title,
                                          "directory": child.name,
                                          "active_seconds": round(time.monotonic()-started, 3),
                                          **compact_details})
                _write_json_optional_durable(directory / "result.json", summary, durable=False)
                if not ok and any(token in err_text for token in (
                    "未能识别幸福雪未融图标",
                    "小姜饼人能力方案设置无效",
                    "幸福雪未融能力方案设置无效",
                    "常驻能力方案设置无效",
                    "能力方案名称重复或无法读取",
                    "未能读取第 5 个能力方案",
                    "未能切换到第 5 个能力方案",
                )):
                    summary["stopped_reason"] = err_text
                    _write_json_optional_durable(directory / "result.json", summary, durable=False)
                    self.log(f"{collection_title}已停止：{err_text}")
                    break
                route_outcome = (
                    "完成。" if ok
                    else "对应区域或传送点尚未解锁，本次跳过。" if details.get("skipped_locked")
                    else "中断，已记录现场。"
                )
                self.log(f"{collection_title} {index}/{len(prepared)}：{title}，{route_outcome}")
                if runner.navigation_halted:
                    self.navigation_halted = True
                if self.stopped or details.get("stopped") or runner.navigation_halted:
                    summary["stopped"] = True
                    break
                if details.get("fatal"):
                    summary.update(error=details["error"], error_type=details["error_type"],
                                   fatal=True)
                    self.log(f"{collection_title}遇到程序异常，已停止后续路线。")
                    break
                if not ok and not source.get("continue_on_failure", True):
                    break
                if not ok and index < len(prepared):
                    # A failed route can leave a death screen or another
                    # blocking page. Restore it before attempting another map.
                    ready = runner.main()
                    summary["routes"][-1]["recovered_to_main"] = bool(ready)
                    runner.event({"type": "collection_recovery", "success": bool(ready)})
                    runner._close_events_stream()
                    _write_json_optional_durable(directory / "result.json", summary, durable=False)
                    if self.stopped:
                        summary["stopped"] = True
                        break
                    if not ready:
                        summary.update(error=f"游戏页面未恢复，{collection_title}已停止。",
                                       error_type="NavigationError", interrupted=True)
                        self.log(f"游戏页面未恢复，{collection_title}已停止。")
                        break
        except (NavigationError, OSError, KeyError, TypeError, AttributeError, ValueError, RuntimeError, cv2.error) as error:
            if self.stopped:
                summary["stopped"] = True
            else:
                summary.update(error=str(error), error_type=type(error).__name__)
                self.log(f"{collection_title}停止：{error}")
        finally:
            summary["completed"] = len(summary["routes"])
            summary["passed"] = sum(bool(item["success"]) for item in summary["routes"])
            summary["skipped_locked"] = sum(bool(item.get("skipped_locked")) for item in summary["routes"])
            summary["skipped_from_memory"] = sum(bool(item.get("skipped_from_memory")) for item in summary["routes"])
            summary["success"] = (
                summary["completed"] == summary["planned"]
                and (
                    summary["passed"] == summary["planned"]
                    or (
                        not self.dev_only
                        and summary["passed"] + summary["skipped_locked"] == summary["planned"]
                    )
                )
            )
            summary["finished_at"] = datetime.now().astimezone().isoformat()
            gb_list = [item["gingerbread"] for item in summary["routes"] if isinstance(item.get("gingerbread"), dict)]
            if gb_list:
                tot_picked = sum(int(g.get("total_picked", 0)) for g in gb_list)
                tot_exp15 = sum(int(g.get("expected_0_15m", 0)) for g in gb_list)
                tot_cfg_w = round(sum(float(g.get("configured_wait_total_s", 0.0)) for g in gb_list), 1)
                tot_eff_w = round(sum(float(g.get("effective_pickup_finish_total_s", 0.0)) for g in gb_list), 1)
                tot_act_w = round(sum(float(g.get("actual_waited_total_s", 0.0)) for g in gb_list), 1)
                short_wps = sum(int(g.get("too_short_waypoints", 0)) for g in gb_list)
                long_wps = sum(int(g.get("too_long_waypoints", 0)) for g in gb_list)
                merged_items: dict[str, int] = {}
                for g in gb_list:
                    for nm, cnt in (g.get("picked_by_name") or {}).items():
                        merged_items[nm] = merged_items.get(nm, 0) + int(cnt)
                summary["gingerbread_collection_summary"] = {
                    "routes_count": len(gb_list),
                    "total_picked": tot_picked,
                    "expected_0_15m": tot_exp15,
                    "configured_wait_total_s": tot_cfg_w,
                    "effective_pickup_finish_total_s": tot_eff_w,
                    "actual_waited_total_s": tot_act_w,
                    "too_short_waypoints": short_wps,
                    "too_long_waypoints": long_wps,
                    "picked_by_name": merged_items,
                }
                top_items_str = "、".join(
                    f"{k}×{v}" for k, v in sorted(merged_items.items(), key=lambda kv: -kv[1])[:10]
                ) or "无"
                self.log(
                    f"【姜饼人采集汇总】共 {len(gb_list)} 条路线：实测拾取 {tot_picked} 个（地图15m预计 {tot_exp15} 个），"
                    f"有效拾取耗时 {tot_eff_w}s / 实际驻留 {tot_act_w}s / 路线原设 {tot_cfg_w}s "
                    f"（原设偏短 {short_wps} 处，保守富余 {long_wps} 处）。明细：{top_items_str}"
                )
            write_json(directory / "result.json", summary)
            if summary["passed"] == 0 and summary["skipped_locked"] == summary["planned"] > 0 and not self.dev_only:
                finish_ui = (
                    f"{collection_title}结束：所选 {summary['planned']} 条路线对应的区域或传送点均尚未解锁，"
                    f"已全部跳过（{LOCKED_TELEPORT_TTL_DAYS} 天内免重复尝试）。"
                )
            else:
                mem_detail = (
                    f"，其中 {summary['skipped_from_memory']} 条按记忆直接跳过"
                    if summary["skipped_from_memory"] else ""
                )
                skip_note = (
                    f"（另有 {summary['skipped_locked']} 条因区域或传送点尚未解锁跳过{mem_detail}）"
                    if summary["skipped_locked"] else ""
                )
                finish_ui = f"{collection_title}结束：完成 {summary['passed']}/{summary['planned']} 条{skip_note}。"
            self.log(finish_ui + "日志：" + str(directory), ui_text=finish_ui)
        return summary["success"]

    def run_single(self, settings, *, prepared, directory=None, refocus=True, force_teleport=False):
        inputs = model = navigator = actions = teleporter = None
        previous_inputs = self.navigation_inputs
        self.telemetry_events = []
        self.current_local_index = 0
        mode = settings.get("mode", self.default_mode)
        result = {"success": False, "mode": mode}
        try:
            if self.dev_only and os.environ.get("PI_MAANIKKI_DEV_MODE") != "1":
                raise NavigationError("请开启客户端设置中的开发模式后再测试路线。")
            if self.stopped:
                raise NavigationError(f"{self.label}已停止。")
            model, spec = prepared
            source_document = model.document
            self.review_points = source_document["points"]
            self.trial_document = {
                "schema_version": 1,
                "started_at": datetime.now().astimezone().isoformat(),
                "state": "starting",
                "mode": mode,
                "map": model.map_id,
                "route": model.id,
                "start_index": self.start_offset,
                "current_index": self.start_offset,
                "pose": None,
                "message": "正在准备…",
                "telemetry": None,
                "suggestions": [],
            }
            self.publish_trial(force=True)
            skipped = []
            if mode == "movement":
                model, skipped = navigation_route(model)
            result.update(route=model.id, skipped_actions=skipped)
            actions = None
            if mode == "home" or any(point.action for point in model.points):
                from navigation.daily_route import RouteActions, preflight
                executor = {"home": "home", "bottle": "bottle"}.get(mode, "navigation")
                preflight(RESOURCE, model, executor)
            bg = self.background_mode()
            if not bg and not inputs_allowed():
                raise NavigationError(f"{self.label}需要当前连接使用前台鼠标和键盘（Seize）。")
            self.directory = directory or logs_dir(ROOT) / "navigation" / (datetime.now().strftime("%Y%m%d-%H%M%S-%f")+"-route-test")
            self.directory.mkdir(parents=True)
            _write_json_optional_durable(self.directory / "route.json", source_document, durable=False)
            _write_json_optional_durable(self.directory / "execution.json", model.document, durable=False)
            result["navigation_profile"] = {"transit_radius_scale": spec.transit_radius_scale,
                                            "transit_pass_radius_scale": spec.transit_pass_radius_scale,
                                            "heading_tolerance_far": spec.heading_tolerance_far,
                                            "heading_tolerance_near": spec.heading_tolerance_near,
                                            "heading_position_slack": spec.heading_position_slack}
            if self.collection_entry:
                result["collection_entry"] = self.collection_entry
                self.event({"type": "collection_entry", **self.collection_entry})
            if skipped:
                self.log(f"导航模式跳过任务动作：{skipped}。",
                         ui_text=f"本轮验证路线导航，跳过 {len(skipped)} 个任务动作。")
            locator = Locator(spec)
            inputs = (
                BackgroundInput(self.controller, lambda: self.stopped,
                                lambda: self.hit("MaaNikki_MainDetected"), bindings=self.game_keys)
                if bg else
                TestInputs(self.controller, lambda: self.stopped,
                           lambda: self.hit("MaaNikki_MainDetected"), bindings=self.game_keys)
            )
            if refocus and not bg:
                self.phase("focus_game", "正在自动聚焦游戏。")
                focus_game(self, inputs)
            else:
                inputs.check()
            self.navigation_inputs = inputs
            self.event({"type": "window_ready", **inputs.focus_details()})
            teleporter = (self.teleporter_type or TestTeleporter)(self, locator, self.event, inputs)
            if mode == "home" or any(point.action for point in model.points):
                # The trial has no daily quota: every bottle stop must run.
                executor = {"home": "home", "bottle": "bottle_test"}.get(mode, "navigation")
                card = SimpleNamespace(rule=SimpleNamespace(executor=executor), remaining=None)
                actions = RouteActions(self, RESOURCE, model, executor, card, inputs, self.event)
                actions.teleporter = teleporter
                actions.gb_config = {
                    k: settings[k]
                    for k in ("adaptive_exit", "quiet_seconds", "initial_wait_seconds", "empty_streak")
                    if k in settings
                }
            if mode == "home":
                self.phase("ability_selection", "正在准备采星能力。")
                if not self.main() or not actions.fishing.configure():
                    raise NavigationError("家园测试的采星能力配置未完成。")
            self.phase("prepare", "正在准备路线："+str(model.document.get("title", model.id))+"。")
            if mode == "bottle":
                planned = sum(point.action == "bottle" for point in model.points)
                result["bottle_points_planned"] = planned
                self.log(f"漂流瓶全点位：共 {planned} 个拾取点，拾取成功后继续跑完整条路线。")
            entry_pose = None
            if force_teleport:
                teleporter.transport(model.document["teleport"])
            elif self.start_offset:
                teleporter.check_start(model)
            else:
                entry_pose = teleporter.prepare(model)
            self.prepare_route(settings, actions, inputs)
            if (actions is not None
                    and any(point.action in {"collect", "insect"} for point in model.points)):
                from navigation.gingerbread_companion import is_gingerbread_active
                if is_gingerbread_active(self):
                    actions.enable_gingerbread_proximity(reset_baseline=False)
                    self.log("已开启小姜饼人随行，路线中的采集与捕虫点位改为靠近自动完成。", detail=True)
            self.phase("follow", "正在确认当前位置并沿路线行走。")
            map_mismatch_retries = 2 if model.document.get("teleport") else 0
            mismatch_attempts = 0
            while True:
                try:
                    with create_navigator(self, teleporter, actions=actions, event=self.event) as navigator:
                        pose = navigator.follow(model, entry_pose=entry_pose)
                    break
                except NavigationMapMismatchError as error:
                    if self.stopped or not map_mismatch_retries:
                        raise
                    mismatch_attempts += 1
                    entry_pose = None
                    teleporter.retry_after_map_mismatch(
                        model.document["teleport"],
                        error,
                        retry=mismatch_attempts,
                        max_retries=map_mismatch_retries,
                    )
                    if not self.stopped:
                        self.after_route_reteleport()
            success = actions.complete() if mode == "home" else True
            result.update(success=success, final=pose.dict())
            if not success:
                result["error"] = "家园路线已走完，但有任务动作未确认完成。"
                self.log(result["error"])
        except (NavigationError, OSError, KeyError, TypeError, AttributeError, ValueError, RuntimeError, cv2.error) as error:
            self.telemetry_events.append({"type": "stopped", "stage": self.stage,
                                          "error_type": type(error).__name__, "reason": str(error)})
            result.update(success=False, stage=self.stage, error_type=type(error).__name__,
                          error=str(error), stopped=self.stopped,
                          fatal=isinstance(error, (TypeError, KeyError, AttributeError)))
            if isinstance(error, NavigationLockedError):
                result["skipped_locked"] = True
                result["locked_target"] = {
                    "kind": error.kind,
                    "map": error.map_id,
                    "region": error.region,
                    "name": error.name,
                }
            if inputs:
                result.update(inputs.focus_details())
            self.log(f"{self.label}停止：{error}")
            if self.directory and self.last_capture is not None:
                try:
                    from diagnostics import save_image
                    save_image(self.directory / "failure.png", self.last_capture)
                except (OSError, ValueError, cv2.error):
                    pass
        finally:
            if teleporter is not None:
                if teleporter.confirmed_regions:
                    result["confirmed_regions"] = [list(item) for item in teleporter.confirmed_regions]
                if teleporter.confirmed_spires:
                    result["confirmed_spires"] = [list(item) for item in teleporter.confirmed_spires]
            active_route = getattr(navigator, "active_route", None) or model
            if actions is not None and getattr(actions, "aoe_gather", None) is not None:
                actions.aoe_gather.finalize_before_teleport(actions)
                aoe_sum = actions.aoe_summary()
                if aoe_sum:
                    result["aoe_gather"] = aoe_sum
                    self.log(
                        f"【范围采集汇总】施放 {aoe_sum['casts']} 次"
                        + (f"（含催熟 {aoe_sum['regrow_casts']} 次）" if aoe_sum.get("regrow_casts") else "")
                        + (f"（收网 {aoe_sum['harvest_stops']} 次）" if aoe_sum.get("harvest_stops") else "")
                        + f"，实测拾取 {aoe_sum['total_picked']} 个材料。",
                        detail=True,
                    )
            if actions is not None and hasattr(actions, "gingerbread_summary"):
                gb_summary = actions.gingerbread_summary()
                if gb_summary and gb_summary.get("waypoints_analyzed", 0) > 0:
                    from navigation.gingerbread_pickup import save_gingerbread_telemetry
                    save_gingerbread_telemetry(ROOT, gb_summary, self.directory)
                    result["gingerbread"] = gb_summary
                    self.log(f"【姜饼人实测推断】{gb_summary['overall_diagnosis']}", detail=True)
            if not self.dev_only:
                route_title = str(model.document.get("title") or model.id)
                gb = result.get("gingerbread")
                aoe = result.get("aoe_gather")
                if isinstance(gb, dict) and gb.get("picked_by_name") and int(gb.get("total_picked", 0)) > 0:
                    try_record_adventure_entry(
                        ROOT,
                        self,
                        category="open_world",
                        task=self.telemetry_mode(mode),
                        title=f"{self.label} · {route_title}",
                        detail=f"实测拾取 {gb['total_picked']} 个材料",
                        runs=1,
                        items=dict(gb["picked_by_name"]),
                        status="completed" if result.get("success") else "partial",
                    )
                elif isinstance(aoe, dict) and aoe.get("picked_by_name") and int(aoe.get("total_picked", 0)) > 0:
                    try_record_adventure_entry(
                        ROOT,
                        self,
                        category="open_world",
                        task=self.telemetry_mode(mode),
                        title=f"{self.label} · {route_title}",
                        detail=f"范围采集实测拾取 {aoe['total_picked']} 个材料",
                        runs=1,
                        items=dict(aoe["picked_by_name"]),
                        status="completed" if result.get("success") else "partial",
                    )
                elif result.get("success") and actions is not None and getattr(actions, "count", 0) > 0:
                    try_record_adventure_entry(
                        ROOT,
                        self,
                        category="open_world",
                        task=self.telemetry_mode(mode),
                        title=f"{self.label} · {route_title}",
                        detail=f"完成 {actions.count} 次采集/交互",
                        runs=1,
                    )
            if active_route is not None and not self.stopped and not result.get("skipped_locked"):
                telemetry = record_route_telemetry(
                    ROOT, active_route, self.telemetry_events,
                    executor=actions.executor if actions else mode,
                    mode=self.telemetry_mode(mode), success=bool(result.get("success")), stage=self.stage)
                result["telemetry"] = telemetry
                if self.trial_document is not None:
                    shifted_wps = [
                        {**wp, "index": int(wp.get("index", 0)) + self.start_offset}
                        for wp in telemetry.get("waypoints", [])
                    ]
                    self.trial_document["telemetry"] = {
                        **telemetry,
                        "failed_index": (
                            int(telemetry["failed_index"]) + self.start_offset
                            if telemetry.get("failed_index") is not None else None
                        ),
                        "waypoints": shifted_wps,
                    }
                    self.trial_document["suggestions"] = build_trial_suggestions(
                        telemetry.get("waypoints", []), self.start_offset)
            if self.trial_document is not None:
                self.trial_document["state"] = "finished" if result.get("success") else "failed"
                if result.get("error"):
                    self.trial_document["message"] = str(result["error"])
                elif result.get("success"):
                    self.trial_document["message"] = "试跑完成"
                self.publish_trial(force=True)
            if mode == "bottle":
                result.update(bottle_points_attempted=len(self.bottle_results),
                              bottles_collected=sum(item["success"] for item in self.bottle_results),
                              bottle_results=self.bottle_results)
            if inputs:
                try:
                    inputs.release()
                    self.event({"type": "inputs_released"})
                except (OSError, ValueError, RuntimeError) as error:
                    result.update(success=False, release_error=str(error))
                    self.log(f"{self.label}无法确认按键已全部释放，请检查游戏状态。")
                    self.navigation_halted = True
            self._close_events_stream()
            self.navigation_inputs = previous_inputs
            if not self.dev_only and self.collection_entry is None and not self.stopped:
                confirmed_regions = [tuple(item) for item in result.get("confirmed_regions", []) if len(item) == 2]
                confirmed_spires = [tuple(item) for item in result.get("confirmed_spires", []) if len(item) == 3]
                locked_target = result.get("locked_target") if result.get("skipped_locked") else None
                if confirmed_regions or confirmed_spires or locked_target:
                    standalone_account = None
                    try:
                        standalone_account = AccountState.for_runtime(ROOT, self)
                    except (OSError, ValueError, RuntimeError):
                        standalone_account = None
                    self._sync_locked_teleport_memory(
                        standalone_account,
                        confirmed_regions=confirmed_regions,
                        confirmed_spires=confirmed_spires,
                        locked_target=locked_target,
                    )
            self.last_result = result
            if self.directory:
                try:
                    write_json(self.directory / "result.json", result)
                    gb = result.get("gingerbread")
                    aoe = result.get("aoe_gather")
                    picked_n = (
                        (int(gb.get("total_picked", 0)) if isinstance(gb, dict) else 0)
                        + (int(aoe.get("total_picked", 0)) if isinstance(aoe, dict) else 0)
                    )
                    if result["success"]:
                        status = (
                            f"{self.label}完成（拾取 {picked_n} 个材料）。"
                            if picked_n > 0
                            else f"{self.label}完成。"
                        )
                    else:
                        status = f"{self.label}结束，请查看异常提示。"
                    if mode == "bottle":
                        status += (f"已尝试 {len(self.bottle_results)} 个漂流瓶点，"
                                   f"确认拾取 {result['bottles_collected']} 次。")
                    self.log(status+"日志："+str(self.directory), ui_text=status,
                             detail=bool(result["success"] and self.collection_entry is not None and picked_n == 0))
                except (OSError, ValueError):
                    self.log(f"{self.label}日志保存失败。")
        return result["success"]
