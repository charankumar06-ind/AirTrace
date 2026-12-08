"""Coverage by room area and connected weak zones, from the heatmap raster."""

from __future__ import annotations

from collections import deque
from typing import Any

from backend.heatmap import HeatResult

MIN_ZONE_M2 = 0.15


def _label(x: float, y: float, bounds: tuple[float, float, float, float]) -> str:
    min_x, min_y, max_x, max_y = bounds
    width = max(1e-6, max_x - min_x)
    depth = max(1e-6, max_y - min_y)
    fx = (x - min_x) / width
    fy = (y - min_y) / depth
    horizontal = "west" if fx < 0.33 else "east" if fx > 0.67 else "centre"
    vertical = "south" if fy < 0.33 else "north" if fy > 0.67 else "middle"
    if horizontal == "centre" and vertical == "middle":
        return "room centre"
    if horizontal == "centre":
        return f"{vertical} side"
    if vertical == "middle":
        return f"{horizontal} side"
    return f"{horizontal}-{vertical}"


def analyse(
    heat: HeatResult,
    *,
    strong_dbm: float,
    weak_below_dbm: float,
    min_points: int,
    room_area_m2: float | None = None,
) -> dict[str, Any]:
    if not heat.ready:
        return {
            "ready": False,
            "message": heat.messages[0] if heat.messages else "Not enough points yet.",
            "points": heat.points_count,
            "needed": max(0, min_points - heat.points_count),
            "strong": None,
            "fair": None,
            "weak": None,
            "unknown_area_m2": None,
            "known_area_m2": None,
            "room_area_m2": None,
            "weak_zones": [],
        }

    cell_area = heat.res_m * heat.res_m
    inside_cells = 0
    known_cells = 0
    counts = {"strong": 0, "fair": 0, "weak": 0}
    weak_cells: set[tuple[int, int]] = set()

    for row in range(heat.rows):
        for col in range(heat.cols):
            if not heat.inside[row][col]:
                continue
            inside_cells += 1
            value = heat.values[row][col]
            if value is None:
                continue
            known_cells += 1
            if value >= strong_dbm:
                counts["strong"] += 1
            elif value >= weak_below_dbm:
                counts["fair"] += 1
            else:
                counts["weak"] += 1
                weak_cells.add((row, col))

    # Raster cells on the boundary over-count; normalise to the polygon area.
    raster_area = inside_cells * cell_area
    scale = (room_area_m2 / raster_area) if room_area_m2 and raster_area > 0 else 1.0

    inside_area = inside_cells * cell_area * scale
    known_area = known_cells * cell_area * scale
    areas = {key: value * cell_area * scale for key, value in counts.items()}
    unknown_area = max(0.0, inside_area - known_area)
    min_x, min_y, max_x, max_y = heat.bounds

    def percent(area: float) -> float:
        return round(100.0 * area / known_area, 1) if known_area > 0 else 0.0

    zones: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    for start in weak_cells:
        if start in seen:
            continue
        queue = deque([start])
        seen.add(start)
        cells: list[tuple[int, int]] = []
        while queue:
            row, col = queue.popleft()
            cells.append((row, col))
            for dr, dc in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nxt = (row + dr, col + dc)
                if nxt in weak_cells and nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        area = len(cells) * cell_area * scale
        if area < MIN_ZONE_M2:
            continue
        cx = sum(min_x + col * heat.res_m for _, col in cells) / len(cells)
        cy = sum(min_y + row * heat.res_m for row, _ in cells) / len(cells)
        values = [float(heat.values[r][c]) for r, c in cells if heat.values[r][c] is not None]
        zones.append(
            {
                "area_m2": round(area, 2),
                "x": round(cx, 2),
                "y": round(cy, 2),
                "label": _label(cx, cy, heat.bounds),
                "worst_dbm": round(min(values), 1) if values else None,
            }
        )
    zones.sort(key=lambda zone: zone["area_m2"], reverse=True)

    return {
        "ready": True,
        "message": None,
        "points": heat.points_count,
        "needed": 0,
        "thresholds": {"strong_dbm": strong_dbm, "weak_below_dbm": weak_below_dbm},
        "strong": {"pct": percent(areas["strong"]), "area_m2": round(areas["strong"], 2)},
        "fair": {"pct": percent(areas["fair"]), "area_m2": round(areas["fair"], 2)},
        "weak": {"pct": percent(areas["weak"]), "area_m2": round(areas["weak"], 2)},
        "known_area_m2": round(known_area, 2),
        "unknown_area_m2": round(unknown_area, 2),
        "room_area_m2": round(inside_area, 2),
        "unknown_pct": round(100.0 * unknown_area / inside_area, 1) if inside_area else 0.0,
        "weak_zones": zones[:8],
        "models": heat.models,
        "method": heat.method,
        "method_label": heat.meta()["method_label"],
        "typical_error_db": heat.typical_error_db,
    }
