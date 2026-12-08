"""Smooth RSSI heatmap over the room polygon, with honest confidence limits.

The heatmap is a raster over the room's bounding box, at most 200 x 200 values.
Only cells inside the outline (minus obstacles) get a value, and only within
``max_gap`` metres of a recorded point. Beyond that the value is ``None``.
"""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from sklearn.gaussian_process import GaussianProcessRegressor
from sklearn.gaussian_process.kernels import RBF, ConstantKernel, WhiteKernel

from backend.config import AppConfig
from backend.plan import RoomPlan, distance_to_polygon

MAX_RASTER_SIDE = 200
BASE_RESOLUTION_M = 0.1

MODEL_LABELS = {
    "baseline": "Mean baseline",
    "idw": "IDW (power 2)",
    "knn": "k-NN (k = 3)",
    "gaussian_process": "Gaussian process",
}


@dataclass
class HeatResult:
    bounds: tuple[float, float, float, float]
    cols: int
    rows: int
    res_m: float
    values: list[list[float | None]]
    inside: list[list[bool]]
    confidence: list[list[float]]
    measured: list[list[bool]]
    method: str
    typical_error_db: float | None
    models: list[dict[str, Any]]
    messages: list[str]
    ready: bool
    collinear: bool
    points_count: int
    max_gap_m: float
    hull: list[tuple[float, float]] = field(default_factory=list)

    def meta(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "collinear": self.collinear,
            "points": self.points_count,
            "method": self.method,
            "method_label": MODEL_LABELS.get(self.method, self.method),
            "typical_error_db": self.typical_error_db,
            "models": self.models,
            "messages": self.messages,
            "max_gap_m": self.max_gap_m,
            "cols": self.cols,
            "rows": self.rows,
            "res_m": self.res_m,
            "bounds": [round(v, 4) for v in self.bounds],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.meta(),
            "values_dbm": self.values,
            "inside": self.inside,
            "confidence": self.confidence,
            "measured": self.measured,
        }


def _empty(
    plan: RoomPlan,
    *,
    message: str,
    points_count: int,
    collinear: bool = False,
    ready: bool = False,
    max_gap_m: float = 2.0,
) -> HeatResult:
    bounds = plan.bounds
    cols = max(1, min(MAX_RASTER_SIDE, int(math.ceil(plan.width_m / BASE_RESOLUTION_M)) + 1))
    rows = max(1, min(MAX_RASTER_SIDE, int(math.ceil(plan.depth_m / BASE_RESOLUTION_M)) + 1))
    return HeatResult(
        bounds=bounds,
        cols=cols,
        rows=rows,
        res_m=max(plan.width_m / max(1, cols - 1), plan.depth_m / max(1, rows - 1)),
        values=[[None] * cols for _ in range(rows)],
        inside=[[False] * cols for _ in range(rows)],
        confidence=[[0.0] * cols for _ in range(rows)],
        measured=[[False] * cols for _ in range(rows)],
        method="idw",
        typical_error_db=None,
        models=[],
        messages=[message],
        ready=ready,
        collinear=collinear,
        points_count=points_count,
        max_gap_m=max_gap_m,
    )


def _grid(plan: RoomPlan) -> tuple[int, int, float, float, float]:
    width = max(1e-6, plan.width_m)
    depth = max(1e-6, plan.depth_m)
    res = max(BASE_RESOLUTION_M, width / MAX_RASTER_SIDE, depth / MAX_RASTER_SIDE)
    cols = max(2, min(MAX_RASTER_SIDE, int(math.ceil(width / res)) + 1))
    rows = max(2, min(MAX_RASTER_SIDE, int(math.ceil(depth / res)) + 1))
    return cols, rows, width / (cols - 1), depth / (rows - 1)


def _convex_hull(points: np.ndarray) -> list[tuple[float, float]]:
    pts = sorted({(round(float(x), 6), round(float(y), 6)) for x, y in points})
    if len(pts) <= 2:
        return pts

    def cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _in_hull(hull: list[tuple[float, float]], xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    if len(hull) < 3:
        return np.zeros(xs.shape, dtype=bool)
    inside = np.ones(xs.shape, dtype=bool)
    n = len(hull)
    for index in range(n):
        ax, ay = hull[index]
        bx, by = hull[(index + 1) % n]
        edge = (bx - ax) * (ys - ay) - (by - ay) * (xs - ax)
        inside &= edge >= -1e-9
    return inside


def _collinear(points: np.ndarray) -> bool:
    if len(points) < 3:
        return False
    centred = points - points.mean(axis=0, keepdims=True)
    try:
        _, singular, _ = np.linalg.svd(centred, full_matrices=False)
    except np.linalg.LinAlgError:
        return True
    if singular[0] <= 0:
        return True
    spread = float(singular[0] / math.sqrt(len(points)))
    across = float(singular[-1] / math.sqrt(len(points)))
    return across < 0.25 or spread < 0.5


def _idw(
    train_xy: np.ndarray, train_v: np.ndarray, query: np.ndarray, power: float = 2.0
) -> np.ndarray:
    dist = np.linalg.norm(query[:, None, :] - train_xy[None, :, :], axis=2)
    weights = 1.0 / np.maximum(dist, 1e-3) ** power
    return (weights * train_v[None, :]).sum(axis=1) / weights.sum(axis=1)


def _knn(train_xy: np.ndarray, train_v: np.ndarray, query: np.ndarray, k: int = 3) -> np.ndarray:
    k = max(1, min(k, len(train_xy)))
    dist = np.linalg.norm(query[:, None, :] - train_xy[None, :, :], axis=2)
    order = np.argsort(dist, axis=1)[:, :k]
    near_dist = np.take_along_axis(dist, order, axis=1)
    near_vals = train_v[order]
    weights = 1.0 / np.maximum(near_dist, 1e-3)
    return (weights * near_vals).sum(axis=1) / weights.sum(axis=1)


def _gp(train_xy: np.ndarray, train_v: np.ndarray, query: np.ndarray, seed: int) -> np.ndarray:
    kernel = ConstantKernel(1.0, (1e-2, 1e4)) * RBF(
        length_scale=1.0, length_scale_bounds=(0.1, 50.0)
    )
    kernel += WhiteKernel(noise_level=1.0, noise_level_bounds=(1e-2, 1e2))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model = GaussianProcessRegressor(
            kernel=kernel,
            normalize_y=True,
            random_state=seed,
            n_restarts_optimizer=0,
        ).fit(train_xy, train_v)
    return np.asarray(model.predict(query), dtype=float)


def _predict(
    method: str, train_xy: np.ndarray, train_v: np.ndarray, query: np.ndarray, cfg: AppConfig
) -> np.ndarray:
    if method == "baseline":
        return np.full(len(query), float(np.mean(train_v)))
    if method == "knn":
        return _knn(train_xy, train_v, query, cfg.spatial.k_neighbours)
    if method == "gaussian_process":
        return _gp(train_xy, train_v, query, cfg.spatial.random_state)
    return _idw(train_xy, train_v, query, cfg.spatial.idw_power)


def _scores(actual: np.ndarray, predicted: np.ndarray) -> tuple[float, float]:
    error = predicted - actual
    return float(np.mean(np.abs(error))), float(math.sqrt(float(np.mean(error**2))))


def model_comparison(
    xy: np.ndarray, values: np.ndarray, cfg: AppConfig
) -> tuple[list[dict[str, Any]], str, float | None]:
    """Leave-one-out comparison; the chosen model minimises RMSE (baseline excluded)."""
    n = len(values)
    if n < cfg.spatial.min_points_for_model:
        return (
            [
                {
                    "id": "idw",
                    "label": MODEL_LABELS["idw"],
                    "mae_db": None,
                    "rmse_db": None,
                    "chosen": True,
                }
            ],
            "idw",
            None,
        )

    results: dict[str, tuple[float, float]] = {}
    for method in ("baseline", "idw", "knn", "gaussian_process"):
        predicted = np.zeros(n, dtype=float)
        failed = False
        for index in range(n):
            mask = np.ones(n, dtype=bool)
            mask[index] = False
            try:
                out = _predict(method, xy[mask], values[mask], xy[index : index + 1], cfg)
                predicted[index] = float(out[0])
            except Exception:  # noqa: BLE001 - a failing candidate must not break the map
                failed = True
                break
        if failed or not np.all(np.isfinite(predicted)):
            continue
        results[method] = _scores(values, predicted)

    if not results:
        return (
            [
                {
                    "id": "idw",
                    "label": MODEL_LABELS["idw"],
                    "mae_db": None,
                    "rmse_db": None,
                    "chosen": True,
                }
            ],
            "idw",
            None,
        )

    candidates = [name for name in results if name != "baseline"]
    chosen = min(candidates, key=lambda name: results[name][1]) if candidates else "idw"
    table = [
        {
            "id": method,
            "label": MODEL_LABELS[method],
            "mae_db": round(results[method][0], 2),
            "rmse_db": round(results[method][1], 2),
            "chosen": method == chosen,
        }
        for method in ("baseline", "idw", "knn", "gaussian_process")
        if method in results
    ]
    return table, chosen, round(results[chosen][1], 2)


def compute(
    points: list[dict[str, Any]],
    plan: RoomPlan | None,
    cfg: AppConfig,
    *,
    max_gap_m: float | None = None,
) -> HeatResult:
    n = len(points)
    gap_limit = float(max_gap_m if max_gap_m is not None else cfg.survey.max_gap_m)
    if plan is None:
        raise ValueError("Draw the room before computing a heatmap.")
    if n < 3:
        need = 3 - n
        return _empty(
            plan,
            message=f"Record at least 3 points to see a heatmap ({need} more).",
            points_count=n,
            max_gap_m=gap_limit,
        )

    xy = np.asarray([[float(p["x"]), float(p["y"])] for p in points], dtype=float)
    values = np.asarray([float(p["median_dbm"]) for p in points], dtype=float)
    if _collinear(xy):
        return _empty(
            plan,
            message="Points are almost in a line — add points elsewhere in the room.",
            points_count=n,
            collinear=True,
            max_gap_m=gap_limit,
        )

    min_x, min_y, max_x, max_y = plan.bounds
    cols, rows, step_x, step_y = _grid(plan)
    xs = min_x + np.arange(cols) * step_x
    ys = min_y + np.arange(rows) * step_y
    gx, gy = np.meshgrid(xs, ys)
    query = np.column_stack([gx.ravel(), gy.ravel()])

    inside_mask = np.zeros(len(query), dtype=bool)
    for index, (qx, qy) in enumerate(query):
        inside_mask[index] = plan.contains(float(qx), float(qy))

    table, method, typical_error = model_comparison(xy, values, cfg)
    try:
        predicted = _predict(method, xy, values, query, cfg)
    except Exception:  # noqa: BLE001
        method = "idw"
        typical_error = None
        predicted = _idw(xy, values, query, cfg.spatial.idw_power)
        table = [
            {
                "id": "idw",
                "label": MODEL_LABELS["idw"],
                "mae_db": None,
                "rmse_db": None,
                "chosen": True,
            }
        ]
    predicted = np.where(np.isfinite(predicted), predicted, np.nan)

    dist = np.linalg.norm(query[:, None, :] - xy[None, :, :], axis=2)
    nearest = dist.min(axis=1)
    hull = _convex_hull(xy)
    in_hull = _in_hull(hull, query[:, 0], query[:, 1])
    close = nearest <= max(gap_limit, 1e-9)
    confidence = np.clip(1.0 - nearest / max(gap_limit, 1e-9), 0.0, 1.0)
    # Soften confidence outside the hull instead of a hard 0.55 step at its edge.
    outside = np.zeros(len(query))
    hull_n = len(hull)
    for index in range(hull_n):
        ax, ay = hull[index]
        bx, by = hull[(index + 1) % hull_n]
        length = math.hypot(bx - ax, by - ay)
        if length < 1e-9:
            continue
        signed = ((bx - ax) * (query[:, 1] - ay) - (by - ay) * (query[:, 0] - ax)) / length
        outside = np.maximum(outside, -signed)
    confidence = confidence * (1.0 - 0.45 * np.clip(outside / 1.0, 0.0, 1.0))
    measured = nearest <= max(step_x, step_y) * 0.75
    confidence = np.where(measured, 1.0, confidence)
    valid = inside_mask & close & np.isfinite(predicted)
    confidence = np.where(inside_mask, confidence, 0.0)

    values_grid: list[list[float | None]] = []
    conf_grid: list[list[float]] = []
    inside_grid: list[list[bool]] = []
    measured_grid: list[list[bool]] = []
    for row in range(rows):
        offset = row * cols
        values_grid.append(
            [
                round(float(predicted[offset + col]), 2) if valid[offset + col] else None
                for col in range(cols)
            ]
        )
        conf_grid.append(
            [
                round(float(min(1.0, confidence[offset + col])), 3)
                if inside_mask[offset + col]
                else 0.0
                for col in range(cols)
            ]
        )
        inside_grid.append([bool(inside_mask[offset + col]) for col in range(cols)])
        measured_grid.append([bool(measured[offset + col]) for col in range(cols)])

    messages: list[str] = []
    if n < cfg.spatial.min_points_for_model:
        messages.append(
            f"Using IDW with {n} points. The model comparison starts at "
            f"{cfg.spatial.min_points_for_model} points."
        )
    if not bool(in_hull.all()):
        messages.append("Outside the area enclosed by your points, confidence is lower.")

    return HeatResult(
        bounds=(min_x, min_y, max_x, max_y),
        cols=cols,
        rows=rows,
        res_m=max(step_x, step_y),
        values=values_grid,
        inside=inside_grid,
        confidence=conf_grid,
        measured=measured_grid,
        method=method,
        typical_error_db=typical_error,
        models=table,
        messages=messages,
        ready=True,
        collinear=False,
        points_count=n,
        max_gap_m=gap_limit,
        hull=hull,
    )


def suggest_next(
    plan: RoomPlan, points: list[dict[str, Any]], *, step_m: float = 0.1
) -> dict[str, Any] | None:
    """Return the inside position farthest from every recorded point (maximin)."""
    if plan is None:
        return None
    min_x, min_y, max_x, max_y = plan.bounds
    cols = max(2, min(150, int(math.ceil(plan.width_m / step_m)) + 1))
    rows = max(2, min(150, int(math.ceil(plan.depth_m / step_m)) + 1))
    xs = np.linspace(min_x, max_x, cols)
    ys = np.linspace(min_y, max_y, rows)
    best: tuple[float, float, float] | None = None
    known = [(float(p["x"]), float(p["y"])) for p in points]
    outline = plan.outline
    for y in ys:
        for x in xs:
            if not plan.contains(float(x), float(y)):
                continue
            if distance_to_polygon(float(x), float(y), outline) < 0.25:
                continue
            distance = (
                min(math.hypot(x - px, y - py) for px, py in known) if known else 0.0
            )
            if best is None or distance > best[0]:
                best = (distance, float(x), float(y))
    if best is None:
        return None
    return {
        "x": round(best[1], 3),
        "y": round(best[2], 3),
        "distance_m": round(best[0], 2),
    }
