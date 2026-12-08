"""The room plan: one polygon outline, optional obstacle polygons, optional sketch.

Coordinates are metres, origin at the lower-left corner of the outline bounding
box, x to the right and y along the room depth. This replaces the v5 bounding
box + grid mask: the room is a polygon and nothing else.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from backend import shapes

MIN_AREA_M2 = 0.5
MIN_SIDE_M = 0.3
MAX_SIDE_M = 200.0


def _pt(raw: Any) -> tuple[float, float]:
    if isinstance(raw, dict):
        return (float(raw["x"]), float(raw["y"]))
    return (float(raw[0]), float(raw[1]))


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _clean_polygon(raw: Any, *, what: str) -> list[list[float]]:
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{what} must be a list of [x, y] points.")
    points = [_pt(p) for p in raw]
    if len(points) < 3:
        raise ValueError(f"{what} needs at least 3 corners (got {len(points)}).")
    if shapes.has_consecutive_duplicates(points):
        raise ValueError(f"{what} has two corners in the same place — remove the duplicate.")
    if shapes.is_self_intersecting(points):
        raise ValueError(f"{what} crosses itself — drag the corners back into perimeter order.")
    if shapes.polygon_area(points) < MIN_AREA_M2:
        raise ValueError(f"{what} is smaller than {MIN_AREA_M2} m² — check the scale.")
    return [[round(x, 4), round(y, 4)] for x, y in points]


def _clean_obstacles(raw: Any, outline: list[list[float]]) -> list[list[list[float]]]:
    if raw in (None, []):
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("Obstacles must be a list of polygons.")
    cleaned: list[list[list[float]]] = []
    for index, item in enumerate(raw):
        polygon_raw = item.get("outline", item.get("vertices")) if isinstance(item, dict) else item
        polygon = _clean_polygon(polygon_raw, what=f"Obstacle {index + 1}")
        if not shapes.point_in_polygon(polygon[0][0], polygon[0][1], [_pt(p) for p in outline]):
            # allow polygons touching the outline: check the centroid instead
            cx = sum(p[0] for p in polygon) / len(polygon)
            cy = sum(p[1] for p in polygon) / len(polygon)
            if not shapes.point_in_polygon(cx, cy, [_pt(p) for p in outline]):
                raise ValueError(f"Obstacle {index + 1} is outside the room outline.")
        cleaned.append(polygon)
    return cleaned


@dataclass
class RoomPlan:
    outline: list[list[float]]
    obstacles: list[list[list[float]]] = field(default_factory=list)
    quality: str = "Measured room outline"
    source: str = "rectangle"
    sketch: dict[str, Any] | None = None
    created_at: str = field(default_factory=_now_iso)
    custom: bool = False

    # -- geometry --------------------------------------------------------- #

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        return shapes.polygon_bounds([_pt(p) for p in self.outline])

    @property
    def width_m(self) -> float:
        min_x, _, max_x, _ = self.bounds
        return max_x - min_x

    @property
    def depth_m(self) -> float:
        _, min_y, _, max_y = self.bounds
        return max_y - min_y

    @property
    def area_m2(self) -> float:
        gross = shapes.polygon_area([_pt(p) for p in self.outline])
        holes = sum(shapes.polygon_area([_pt(p) for p in obs]) for obs in self.obstacles)
        return max(0.0, gross - holes)

    def contains(self, x: float, y: float, *, ignore_obstacles: bool = False) -> bool:
        outline = [_pt(p) for p in self.outline]
        if not shapes.point_in_polygon(x, y, outline):
            return False
        if ignore_obstacles:
            return True
        for obstacle in self.obstacles:
            if shapes.point_in_polygon(x, y, [_pt(p) for p in obstacle]):
                return False
        return True

    # -- serialisation ---------------------------------------------------- #

    def to_dict(self) -> dict[str, Any]:
        min_x, min_y, max_x, max_y = self.bounds
        return {
            "outline": self.outline,
            "obstacles": self.obstacles,
            "quality": self.quality,
            "source": self.source,
            "sketch": self.sketch,
            "created_at": self.created_at,
            "custom": self.custom,
            "bounds": [round(min_x, 4), round(min_y, 4), round(max_x, 4), round(max_y, 4)],
            "width_m": round(self.width_m, 3),
            "depth_m": round(self.depth_m, 3),
            "area_m2": round(self.area_m2, 3),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RoomPlan:
        return cls(
            outline=_clean_polygon(raw.get("outline"), what="Room outline"),
            obstacles=_clean_obstacles(raw.get("obstacles"), raw.get("outline") or []),
            quality=str(raw.get("quality") or "Measured room outline"),
            source=str(raw.get("source") or "rectangle"),
            sketch=raw.get("sketch") if isinstance(raw.get("sketch"), dict) else None,
            created_at=str(raw.get("created_at") or _now_iso()),
            custom=bool(raw.get("custom", False)),
        )


def rectangle(width_m: float, depth_m: float, *, quality: str | None = None) -> RoomPlan:
    if not (MIN_SIDE_M <= width_m <= MAX_SIDE_M) or not (MIN_SIDE_M <= depth_m <= MAX_SIDE_M):
        raise ValueError(
            f"Width and depth must each be between {MIN_SIDE_M} and {MAX_SIDE_M:.0f} m."
        )
    return RoomPlan(
        outline=[
            [0.0, 0.0],
            [round(width_m, 4), 0.0],
            [round(width_m, 4), round(depth_m, 4)],
            [0.0, round(depth_m, 4)],
        ],
        quality=quality or "Rectangle from measured width and depth",
        source="rectangle",
    )


def from_preset(kind: str, params: dict[str, Any], *, quality: str | None = None) -> RoomPlan:
    outline = shapes.preset_outline(kind, params)
    return RoomPlan(
        outline=_clean_polygon(outline, what="Room outline"),
        quality=quality or f"{kind.replace('_', ' ').title()} preset",
        source=f"preset:{kind}",
    )


def normalize(raw: dict[str, Any]) -> RoomPlan:
    """Validate a client payload and normalise it to a lower-left origin."""
    outline = _clean_polygon(raw.get("outline"), what="Room outline")
    obstacles = _clean_obstacles(raw.get("obstacles"), outline)
    plan = RoomPlan(
        outline=outline,
        obstacles=obstacles,
        quality=str(raw.get("quality") or "Measured room outline"),
        source=str(raw.get("source") or "trace"),
        sketch=raw.get("sketch") if isinstance(raw.get("sketch"), dict) else None,
    )
    # Shift to a lower-left origin using the existing shape normaliser.
    norm = shapes.normalize_shape(
        {
            "outline": plan.outline,
            "obstacles": [{"vertices": obs} for obs in plan.obstacles],
        }
    )
    plan.outline = [[float(p[0]), float(p[1])] for p in norm["outline"]]
    plan.obstacles = [
        [[float(p[0]), float(p[1])] for p in item["vertices"]] for item in norm["obstacles"]
    ]
    return plan


def nice_scale_length(width_m: float) -> float:
    """A round scale-bar length (metres) that fits comfortably in a 6 m room."""
    target = max(0.5, width_m / 5.0)
    for candidate in (0.5, 1.0, 2.0, 5.0, 10.0, 20.0):
        if candidate >= target:
            return candidate
    return 20.0


def distance_to_polygon(x: float, y: float, polygon: list[list[float]]) -> float:
    """Shortest distance from a point to a polygon boundary (metres)."""
    best = math.inf
    n = len(polygon)
    for index in range(n):
        ax, ay = _pt(polygon[index])
        bx, by = _pt(polygon[(index + 1) % n])
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        t = (
            0.0
            if length_sq <= 1e-12
            else max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / length_sq))
        )
        px, py = ax + t * dx, ay + t * dy
        best = min(best, math.hypot(x - px, y - py))
    return best
