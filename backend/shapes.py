"""Room polygon geometry, normalisation, wall solver and presets.

All coordinates are in metres in the map frame (x right, y along depth),
normalised so the outline bounding box starts at (0, 0).
"""

from __future__ import annotations

import math
from typing import Any

SHAPE_FILE_VERSION = 1

Point2D = tuple[float, float]


def _pt(raw: Any) -> Point2D:
    if isinstance(raw, dict):
        return (float(raw["x"]), float(raw["y"]))
    return (float(raw[0]), float(raw[1]))


def polygon_signed_area(pts: list[Point2D]) -> float:
    if len(pts) < 3:
        return 0.0
    total = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        total += x1 * y2 - x2 * y1
    return 0.5 * total


def polygon_area(pts: list[Point2D]) -> float:
    return abs(polygon_signed_area(pts))


def polygon_bounds(pts: list[Point2D]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def has_consecutive_duplicates(pts: list[Point2D], eps: float = 1e-6) -> bool:
    if len(pts) < 2:
        return False
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        if math.hypot(x2 - x1, y2 - y1) <= eps:
            return True
    return False


def _orient(a: Point2D, b: Point2D, c: Point2D) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on_segment(a: Point2D, b: Point2D, p: Point2D, eps: float = 1e-9) -> bool:
    return (
        min(a[0], b[0]) - eps <= p[0] <= max(a[0], b[0]) + eps
        and min(a[1], b[1]) - eps <= p[1] <= max(a[1], b[1]) + eps
        and abs(_orient(a, b, p)) <= eps
    )


def segments_intersect(
    a1: Point2D, a2: Point2D, b1: Point2D, b2: Point2D, eps: float = 1e-9
) -> bool:
    o1 = _orient(a1, a2, b1)
    o2 = _orient(a1, a2, b2)
    o3 = _orient(b1, b2, a1)
    o4 = _orient(b1, b2, a2)

    if ((o1 > eps and o2 < -eps) or (o1 < -eps and o2 > eps)) and (
        (o3 > eps and o4 < -eps) or (o3 < -eps and o4 > eps)
    ):
        return True
    if abs(o1) <= eps and _on_segment(a1, a2, b1, eps):
        return True
    if abs(o2) <= eps and _on_segment(a1, a2, b2, eps):
        return True
    if abs(o3) <= eps and _on_segment(b1, b2, a1, eps):
        return True
    return bool(abs(o4) <= eps and _on_segment(b1, b2, a2, eps))


def is_self_intersecting(pts: list[Point2D]) -> bool:
    n = len(pts)
    if n < 4:
        return False
    for i in range(n):
        a1, a2 = pts[i], pts[(i + 1) % n]
        for j in range(i + 1, n):
            if j == i or (j + 1) % n == i or (i + 1) % n == j:
                continue
            b1, b2 = pts[j], pts[(j + 1) % n]
            if segments_intersect(a1, a2, b1, b2):
                return True
    return False


def point_in_polygon(x: float, y: float, pts: list[Point2D], eps: float = 1e-9) -> bool:
    n = len(pts)
    if n < 3:
        return False
    p = (x, y)
    for i in range(n):
        if _on_segment(pts[i], pts[(i + 1) % n], p, eps):
            return True
    inside = False
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            x_cross = (x2 - x1) * (y - y1) / (y2 - y1) + x1
            if x < x_cross:
                inside = not inside
    return inside


def obstacle_vertices(obs: dict[str, Any]) -> list[Point2D]:
    if obs.get("vertices"):
        return [_pt(p) for p in obs["vertices"]]
    x = float(obs["x"])
    y = float(obs["y"])
    w = float(obs["width"])
    d = float(obs["depth"])
    return [(x, y), (x + w, y), (x + w, y + d), (x, y + d)]


def normalize_shape(raw: dict[str, Any]) -> dict[str, Any]:
    """Shift outline & obstacles so the outline bounding box begins at (0, 0)."""
    outline_raw = [_pt(p) for p in raw.get("outline", [])]
    if not outline_raw:
        raise ValueError("outline must have at least 3 vertices")
    min_x, min_y, max_x, max_y = polygon_bounds(outline_raw)
    outline = [[round(x - min_x, 4), round(y - min_y, 4)] for x, y in outline_raw]

    obstacles_out: list[dict[str, Any]] = []
    for idx, obs in enumerate(raw.get("obstacles") or []):
        effect = str(obs.get("effect", "blocked"))
        if effect not in ("blocked", "outside"):
            raise ValueError(f"obstacle {idx + 1} effect must be 'blocked' or 'outside'")
        pts = obstacle_vertices(obs)
        shifted = [[round(x - min_x, 4), round(y - min_y, 4)] for x, y in pts]
        item: dict[str, Any] = {
            "id": str(obs.get("id") or f"obs-{idx + 1}"),
            "kind": "polygon" if obs.get("vertices") else "rect",
            "effect": effect,
            "vertices": shifted,
        }
        if item["kind"] == "rect":
            item["x"] = round(float(obs["x"]) - min_x, 4)
            item["y"] = round(float(obs["y"]) - min_y, 4)
            item["width"] = round(float(obs["width"]), 4)
            item["depth"] = round(float(obs["depth"]), 4)
        obstacles_out.append(item)

    return {
        "schema_version": SHAPE_FILE_VERSION,
        "source": str(raw.get("source") or "preset"),
        "outline": outline,
        "obstacles": obstacles_out,
        "scale_note": raw.get("scale_note"),
        "all_walls_measured": bool(raw.get("all_walls_measured", False)),
        "tolerance_m": raw.get("tolerance_m"),
        "sketch": raw.get("sketch"),
        "walls": raw.get("walls"),
        "preset": raw.get("preset"),
        "notes": raw.get("notes"),
    }


# --------------------------------------------------------------------------- #
# Method B: Wall-by-wall perimeter solver
# --------------------------------------------------------------------------- #


def preset_outline(kind: str, params: dict[str, Any]) -> list[list[float]]:
    """Build a normalized polygon outline in metres for Rectangle, L, U or T shapes."""
    if kind == "rectangle":
        w = float(params["width_m"])
        d = float(params["depth_m"])
        if w <= 0 or d <= 0:
            raise ValueError("Width and depth must be positive.")
        return [[0.0, 0.0], [w, 0.0], [w, d], [0.0, d]]

    if kind == "l_shape":
        w = float(params["width_m"])
        d = float(params["depth_m"])
        cw = float(params["cut_width_m"])
        cd = float(params["cut_depth_m"])
        corner = str(params.get("corner", "bottom_right"))
        if not (0 < cw < w and 0 < cd < d):
            raise ValueError("Cut-out width and depth must be smaller than total size.")
        if corner == "top_right":
            return [[0.0, 0.0], [w - cw, 0.0], [w - cw, cd], [w, cd], [w, d], [0.0, d]]
        if corner == "top_left":
            return [[cw, 0.0], [w, 0.0], [w, d], [0.0, d], [0.0, cd], [cw, cd]]
        if corner == "bottom_left":
            return [[0.0, 0.0], [w, 0.0], [w, d], [cw, d], [cw, d - cd], [0.0, d - cd]]
        return [[0.0, 0.0], [w, 0.0], [w, d - cd], [w - cw, d - cd], [w - cw, d], [0.0, d]]

    if kind == "u_shape":
        w = float(params["width_m"])
        d = float(params["depth_m"])
        nw = float(params["notch_width_m"])
        nd = float(params["notch_depth_m"])
        side = str(params.get("side", "top"))
        if side in ("top", "bottom"):
            if not (0 < nw < w and 0 < nd < d):
                raise ValueError("Notch dimensions must fit inside total width and depth.")
            x0 = round(0.5 * (w - nw), 4)
            x1 = round(0.5 * (w + nw), 4)
            if side == "top":
                return [
                    [0.0, 0.0],
                    [x0, 0.0],
                    [x0, nd],
                    [x1, nd],
                    [x1, 0.0],
                    [w, 0.0],
                    [w, d],
                    [0.0, d],
                ]
            return [
                [0.0, 0.0],
                [w, 0.0],
                [w, d],
                [x1, d],
                [x1, d - nd],
                [x0, d - nd],
                [x0, d],
                [0.0, d],
            ]
        if not (0 < nw < d and 0 < nd < w):
            raise ValueError("Notch dimensions must fit inside total width and depth.")
        y0 = round(0.5 * (d - nw), 4)
        y1 = round(0.5 * (d + nw), 4)
        if side == "left":
            return [
                [0.0, 0.0],
                [w, 0.0],
                [w, d],
                [0.0, d],
                [0.0, y1],
                [nd, y1],
                [nd, y0],
                [0.0, y0],
            ]
        return [
            [0.0, 0.0],
            [w, 0.0],
            [w, y0],
            [w - nd, y0],
            [w - nd, y1],
            [w, y1],
            [w, d],
            [0.0, d],
        ]

    if kind == "t_shape":
        bw = float(params["bar_width_m"])
        bd = float(params["bar_depth_m"])
        sw = float(params["stem_width_m"])
        sd = float(params["stem_depth_m"])
        if not (0 < sw < bw and bd > 0 and sd > 0):
            raise ValueError("Stem width must be narrower than bar width and depths positive.")
        x0 = round(0.5 * (bw - sw), 4)
        x1 = round(0.5 * (bw + sw), 4)
        return [
            [0.0, 0.0],
            [bw, 0.0],
            [bw, bd],
            [x1, bd],
            [x1, bd + sd],
            [x0, bd + sd],
            [x0, bd],
            [0.0, bd],
        ]

    raise ValueError(f"Unknown preset kind {kind!r}")
