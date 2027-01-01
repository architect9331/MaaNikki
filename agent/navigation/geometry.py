"""Route geometry shared by movement, recovery and crystal-marker selection."""
from __future__ import annotations

import math
from typing import NamedTuple


class RouteProjection(NamedTuple):
    index: int  # Original index of the waypoint at the forward end of the segment.
    x: float
    y: float
    distance: float


def project_segment(point, start, end):
    dx, dy = end.x-start.x, end.y-start.y
    length = dx*dx+dy*dy
    fraction = max(0, min(1, ((point.x-start.x)*dx+(point.y-start.y)*dy)/length)) if length else 0
    if fraction == 1:
        return end.x, end.y
    return start.x+fraction*dx, start.y+fraction*dy


def segment_distance(point, start, end):
    x, y = project_segment(point, start, end)
    return math.hypot(point.x-x, point.y-y)


def nearest_route_point(point, points) -> RouteProjection | None:
    """Project onto walkable segments. At a shared vertex keep the earlier waypoint."""
    best = None
    for index, end in enumerate(points):
        # A teleport destination is a candidate, but the gap leading to it isn't.
        start = points[index - 1] if index and end.action != "teleport" else end
        x, y = project_segment(point, start, end)
        distance = math.hypot(point.x - x, point.y - y)
        if best is None or distance < best.distance:
            best = RouteProjection(index, x, y, distance)
    return best


def route_distance(point, points):
    projection = nearest_route_point(point, points)
    return projection.distance if projection is not None else math.inf
