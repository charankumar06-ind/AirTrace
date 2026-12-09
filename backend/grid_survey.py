"""Dense grid survey: a fixed set of measured positions and their progress.

The grid is a guide, not a measurement. Each target position is completed only
when real points were recorded near it. The data stays in ``survey_points``;
the grid specification lives in the settings table, keyed by survey id.
"""

from __future__ import annotations

import math
from typing import Any

from backend.plan import RoomPlan, distance_to_polygon

DEFAULT_SPACING_M = 1.0
MIN_SPACING_M = 0.25
MAX_SIDE_POSITIONS = 40
MAX_POSITIONS = 400


def _clamp_side(value: Any, fallback: int) -> int:
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        parsed = fallback
    return max(2, min(MAX_SIDE_POSITIONS, parsed))


def build_spec(
    plan: RoomPlan,
    *,
    spacing_m: float | None = None,
    cols: int | None = None,
    rows: int | None = None,
    samples_per_point: int = 1,
    label: str = "Dense grid",
) -> dict[str, Any]:
    """Describe a grid over the room: spacing, counts and the target positions."""
    width = max(1e-6, plan.width_m)
    depth = max(1e-6, plan.depth_m)
    spacing = float(spacing_m) if spacing_m else DEFAULT_SPACING_M
    spacing = max(MIN_SPACING_M, min(max(width, depth), spacing))
    col_count = _clamp_side(cols, max(2, int(round(width / spacing))))
    row_count = _clamp_side(rows, max(2, int(round(depth / spacing))))
    while col_count * row_count > MAX_POSITIONS:
        if col_count >= row_count and col_count > 2:
            col_count -= 1
        elif row_count > 2:
            row_count -= 1
        else:
            break

    min_x, min_y, max_x, max_y = plan.bounds
    step_x = width / col_count
    step_y = depth / row_count
    targets: list[dict[str, Any]] = []
    for row in range(row_count):
        for col in range(col_count):
            x = round(min_x + (col + 0.5) * step_x, 3)
            y = round(min_y + (row + 0.5) * step_y, 3)
            if not plan.contains(x, y):
                continue
            if distance_to_polygon(x, y, plan.outline) < min(0.2, step_x * 0.3):
                continue
            targets.append({"index": len(targets), "row": row, "col": col, "x": x, "y": y})

    return {
        "label": label[:120],
        "spacing_m": round(max(step_x, step_y), 3),
        "cols": col_count,
        "rows": row_count,
        "samples_per_point": max(1, min(20, int(samples_per_point or 1))),
        "targets": targets,
    }


def progress(
    spec: dict[str, Any] | None,
    points: list[dict[str, Any]],
    *,
    tolerance_m: float | None = None,
    failures: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Match recorded points to grid targets and report done/pending/next.

    A target with no stored point stays pending. If the window ended with no
    signal, the target is marked ``failed`` and ``retryable``: it never counts
    as completed, and the next spot moves on to the next fresh target. When only
    failed targets remain, the first of them is offered again.
    """
    if not spec:
        return {
            "exists": False,
            "targets": [],
            "total": 0,
            "completed": 0,
            "pending": 0,
            "failed": 0,
            "next": None,
            "resume": False,
        }
    failures = failures or {}
    targets = spec.get("targets") or []
    tol = float(tolerance_m) if tolerance_m else max(0.2, float(spec.get("spacing_m") or 1.0) * 0.3)
    out: list[dict[str, Any]] = []
    completed = 0
    failed = 0
    for target in targets:
        near = [
            point
            for point in points
            if math.hypot(float(point["x"]) - target["x"], float(point["y"]) - target["y"])
            <= tol
        ]
        values = [float(point["median_dbm"]) for point in near]
        done = bool(near)
        if done:
            completed += 1
        failure = failures.get(str(target["index"])) or failures.get(target["index"])
        is_failed = bool(failure) and not done
        if is_failed:
            failed += 1
        out.append(
            {
                **target,
                "done": done,
                "failed": is_failed,
                "retryable": is_failed,
                "failure_reason": failure.get("reason") if isinstance(failure, dict) else None,
                "measurements": len(near),
                "median_dbm": round(sum(values) / len(values), 1) if values else None,
            }
        )
    pending_targets = [item for item in out if not item["done"]]
    fresh = [item for item in pending_targets if not item["failed"]]
    next_target = fresh[0] if fresh else (pending_targets[0] if pending_targets else None)
    return {
        "exists": True,
        "label": spec.get("label") or "Dense grid",
        "spacing_m": spec.get("spacing_m"),
        "cols": spec.get("cols"),
        "rows": spec.get("rows"),
        "samples_per_point": spec.get("samples_per_point", 1),
        "tolerance_m": round(tol, 3),
        "targets": out,
        "total": len(out),
        "completed": completed,
        "pending": len(pending_targets),
        "failed": failed,
        "next": next_target,
        "resume": 0 < completed < len(out),
    }
