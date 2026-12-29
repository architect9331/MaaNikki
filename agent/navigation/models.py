from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path


class NavigationError(ValueError):
    pass


class GameWindowClosed(NavigationError):
    """The controller's game window no longer exists."""


class NavigationStuckError(NavigationError):
    """Movement made no progress for the route's stuck timeout."""


class NavigationMapMismatchError(NavigationError):
    """Big-map relocalization found the player on a different map than the route."""

    def __init__(self, message, *, actual_header="", expected_map="", expected_title=""):
        super().__init__(message)
        self.actual_header = actual_header
        self.expected_map = expected_map
        self.expected_title = expected_title


class NavigationLockedError(NavigationError):
    """Target map region or teleport spire is not yet unlocked on this account."""

    def __init__(self, message, *, kind="", map_id="", region="", name=""):
        super().__init__(message)
        self.kind = str(kind or "")
        self.map_id = str(map_id or "")
        self.region = str(region or "")
        self.name = str(name or "")


MINIMAP_POSITION_SCORE = .55
# Coordinates use pixel edges, shared by native sampling and reference crops.
# Paired player-centered maps place the minimap arrow pivot at (181, 124) in 1080p.
MINIMAP_CENTER = (181/1.5, 124/1.5)
MINIMAP_RADIUS = 100/1.5


@dataclass(frozen=True)
class MapSpec:
    id: str
    title: str
    image: Path
    scale: float
    width: int
    height: int
    bigmap_scale: float = 0.465
    center: tuple[float, float] = MINIMAP_CENTER
    radius: float = MINIMAP_RADIUS
    position_score_floor: float | None = MINIMAP_POSITION_SCORE
    transit_radius_scale: float = 1.0
    heading_tolerance_far: float = 5.0
    heading_tolerance_near: float = 3.0
    heading_position_slack: float = 0.1
    transit_pass_radius_scale: float = 1.0


def maps(resource: Path) -> dict[str, MapSpec]:
    catalog = resource / "navigation" / "maps.json"
    try:
        items = json.loads(catalog.read_text(encoding="utf-8"))["maps"]
        return {
            item["id"]: MapSpec(
                item["id"], item["title"], catalog.parent / item["image"],
                float(item["scale_720"]), int(item["width"]), int(item["height"]),
                float(item.get("bigmap_scale_720", 0.465)),
                position_score_floor=(float(item.get("position_score_floor", MINIMAP_POSITION_SCORE))
                                      if item.get("position_score_floor", MINIMAP_POSITION_SCORE) is not None else None),
                transit_radius_scale=float(item.get("transit_radius_scale", 1.0)),
                heading_tolerance_far=float(item.get("heading_tolerance_far", 5.0)),
                heading_tolerance_near=float(item.get("heading_tolerance_near", 3.0)),
                heading_position_slack=float(item.get("heading_position_slack", 0.1)),
                transit_pass_radius_scale=float(item.get("transit_pass_radius_scale",
                                                        item.get("transit_radius_scale", 1.0))),
            ) for item in items
        }
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise NavigationError("地图配置无法读取。") from error


@dataclass(frozen=True)
class Point:
    x: float
    y: float
    radius: float = 3
    jump: bool = False
    action: str = ""
    params: dict | None = None
    jump_mode: str = ""

    @property
    def single_jump(self) -> bool:
        return bool(self.jump and self.jump_mode == "single")


@dataclass(frozen=True)
class Route:
    id: str
    map_id: str
    points: tuple[Point, ...]
    start_radius: float
    timeout: float
    capacity: int | None
    document: dict
    allow_recovery_jump: bool = True


def parse_route(value: dict, name: str | None = None) -> Route:
    if value.get("schema_version") not in (2, 3):
        raise NavigationError("路线格式不支持。")
    parsed = []
    for point in value["points"]:
        jump = bool(point.get("jump", False))
        raw_mode = str(point.get("jump_mode") or "").strip().lower()
        jump_mode = raw_mode if (jump and raw_mode in {"single", "float"}) else ("float" if jump else "")
        parsed.append(Point(
            float(point["x"]), float(point["y"]), float(point.get("radius", 3)),
            jump, point.get("action", ""), point.get("params", {}), jump_mode=jump_mode,
        ))
    points = tuple(parsed)
    if not points:
        raise NavigationError("路线没有途经点。")
    return Route(value["id"], value["map"], points,
                 float(value.get("start_radius", 6)), float(value.get("timeout", 120)),
                 value.get("capacity"), value)


def load_route(resource: Path, name: str) -> Route | None:
    for folder in ("daily", "gingerbread"):
        path = resource / "routes" / folder / f"{name}.json"
        if path.is_file():
            try:
                return parse_route(json.loads(path.read_text(encoding="utf-8")), name)
            except (OSError, KeyError, TypeError, ValueError):
                return None
    return None
