"""RSSI heatmap over the room polygon, with honest confidence limits.

The heatmap is a raster over the room's bounding box, at most 200 x 200 values.
Only cells inside the outline (minus obstacles) get a value, and only within
``max_gap`` metres of a recorded point. Beyond that the value is ``None``.

Four measurement methods are supported:

* ``direct``          - measured cells only, never an estimate between points;
* ``idw``             - inverse-distance weighting, configurable power;
* ``rbf``             - thin-plate spline through the measured points;
* ``gaussian_process``- predicted value plus a separate uncertainty grid.

``auto`` picks the method with the lowest leave-one-out RMSE. Every method uses
the same measured dataset, so the comparison is fair.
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

MODEL_LABELS: dict[str, str] = {
    "auto": "Automatic (best leave-one-out)",
    "baseline": "Mean baseline",
    "direct": "Direct (measured only)",
    "idw": "IDW interpolation",
    "knn": "k-NN (k = 3)",
    "rbf": "RBF (thin-plate spline)",
    "gaussian_process": "Gaussian process",
}

#: Methods the user can select for the map. ``auto`` is not an interpolator.
SELECTABLE_METHODS: tuple[str, ...] = (
    "auto",
    "direct",
    "idw",
    "rbf",
    "gaussian_process",
)

METHOD_ALIASES: dict[str, str] = {
    "gp": "gaussian_process",
    "gaussian": "gaussian_process",
    "gaussian-process": "gaussian_process",
    "inverse_distance": "idw",
    "inverse-distance": "idw",
    "measured": "direct",
    "raw": "direct",
    "radial_basis": "rbf",
    "radial-basis": "rbf",
    "best": "auto",
    "": "auto",
}

DEFAULT_PARAMS: dict[str, Any] = {
    "idw_power": 2.0,
    "rbf_smoothing": 1.0,
    "rbf_neighbours": None,
    "gp_length_scale": None,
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
    method_params: dict[str, Any] = field(default_factory=dict)
    uncertainty: list[list[float | None]] | None = None
    stats: dict[str, Any] = field(default_factory=dict)

    def meta(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "collinear": self.collinear,
            "points": self.points_count,
            "method": self.method,
            "method_label": MODEL_LABELS.get(self.method, self.method),
            "method_params": self.method_params,
            "typical_error_db": self.typical_error_db,
            "models": self.models,
            "messages": self.messages,
            "max_gap_m": self.max_gap_m,
            "cols": self.cols,
            "rows": self.rows,
            "res_m": self.res_m,
            "bounds": [round(v, 4) for v in self.bounds],
            "uncertainty_available": bool(
                self.uncertainty
                and any(value is not None for row in self.uncertainty for value in row)
            ),
            **self.stats,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.meta(),
            "values_dbm": self.values,
            "inside": self.inside,
            "confidence": self.confidence,
            "measured": self.measured,
            "uncertainty_dbm": self.uncertainty,
        }


def normalise_method(method: str | None) -> str:
    """Map a user string to a supported method, or raise a clear error."""
    key = str(method or "auto").strip().lower().replace(" ", "_")
    key = METHOD_ALIASES.get(key, key)
    if key not in SELECTABLE_METHODS:
        raise ValueError(
            f"Unknown measurement method '{method}'. "
            f"Choose one of: {', '.join(SELECTABLE_METHODS)}."
        )
    return key


def normalise_params(raw: dict[str, Any] | None, cfg: AppConfig) -> dict[str, Any]:
    """Clamp method parameters into safe ranges; missing values use the config."""

    def number(key: str, default: float, low: float, high: float) -> float:
        value = (raw or {}).get(key)
        try:
            parsed = float(value) if value is not None else float(default)
        except (TypeError, ValueError):
            parsed = float(default)
        if not math.isfinite(parsed):
            parsed = float(default)
        return max(low, min(high, parsed))

    params: dict[str, Any] = {
        "idw_power": number("idw_power", cfg.spatial.idw_power, 0.5, 6.0),
        "rbf_smoothing": number("rbf_smoothing", 1.0, 0.0, 1.0e4),
        "gp_length_scale": None,
    }
    neighbours = (raw or {}).get("rbf_neighbours")
    if neighbours not in (None, "", 0, "0"):
        try:
            count = int(float(neighbours))
        except (TypeError, ValueError):
            count = 0
        params["rbf_neighbours"] = max(3, min(64, count)) if count > 0 else None
    else:
        params["rbf_neighbours"] = None
    length = (raw or {}).get("gp_length_scale")
    if length not in (None, "", 0, "0"):
        try:
            scale = float(length)
        except (TypeError, ValueError):
            scale = 0.0
        if math.isfinite(scale) and scale > 0:
            params["gp_length_scale"] = max(0.1, min(50.0, scale))
    return params


def _empty(
    plan: RoomPlan,
    *,
    message: str,
    points_count: int,
    collinear: bool = False,
    ready: bool = False,
    max_gap_m: float = 2.0,
    method: str = "auto",
    method_params: dict[str, Any] | None = None,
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
        method=method,
        typical_error_db=None,
        models=[],
        messages=[message],
        ready=ready,
        collinear=collinear,
        points_count=points_count,
        max_gap_m=max_gap_m,
        method_params=method_params or {},
        uncertainty=None,
        stats={
            "measured_range_dbm": None,
            "estimated_range_dbm": None,
            "measured_cells": 0,
            "estimated_cells": 0,
        },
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


# -- interpolation primitives ---------------------------------------------- #


# [INTERPOLATION]
# Spatial math kernels: Inverse-Distance Weighting (IDW), k-NN, Thin-Plate
# Spline RBF, and scikit-learn Gaussian Process (which also gives uncertainty).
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


def _rbf(
    train_xy: np.ndarray,
    train_v: np.ndarray,
    query: np.ndarray,
    *,
    smoothing: float = 1.0,
    neighbours: int | None = None,
) -> np.ndarray:
    """Thin-plate spline through the measured points (needs scipy)."""
    try:
        from scipy.interpolate import RBFInterpolator
    except ImportError as error:  # pragma: no cover - scipy is a project dependency
        raise RuntimeError("RBF interpolation needs scipy.") from error
    if len(train_xy) < 4:
        raise RuntimeError("RBF interpolation needs at least 4 measured points.")
    kwargs: dict[str, Any] = {
        "kernel": "thin_plate_spline",
        "smoothing": max(0.0, float(smoothing)),
    }
    if neighbours is not None and 0 < int(neighbours) < len(train_xy):
        kwargs["neighbors"] = int(neighbours)
    try:
        model = RBFInterpolator(train_xy, train_v, **kwargs)
    except Exception as error:  # noqa: BLE001 - duplicate points can break the solver
        raise RuntimeError(f"RBF interpolation failed: {error}") from error
    return np.asarray(model(query), dtype=float)


def _gp_model(
    train_xy: np.ndarray, train_v: np.ndarray, seed: int, length_scale: float | None = None
) -> GaussianProcessRegressor:
    kernel = ConstantKernel(1.0, (1e-2, 1e4)) * RBF(
        length_scale=float(length_scale) if length_scale else 1.0,
        length_scale_bounds=(0.1, 50.0),
    )
    kernel += WhiteKernel(noise_level=1.0, noise_level_bounds=(1e-2, 1e2))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return GaussianProcessRegressor(
            kernel=kernel,
            normalize_y=True,
            random_state=seed,
            n_restarts_optimizer=0,
        ).fit(train_xy, train_v)


def _gp(
    train_xy: np.ndarray,
    train_v: np.ndarray,
    query: np.ndarray,
    seed: int,
    length_scale: float | None = None,
) -> np.ndarray:
    model = _gp_model(train_xy, train_v, seed, length_scale)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return np.asarray(model.predict(query), dtype=float)


def _gp_std(
    train_xy: np.ndarray,
    train_v: np.ndarray,
    query: np.ndarray,
    seed: int,
    length_scale: float | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Predictive mean and standard deviation of the Gaussian process."""
    model = _gp_model(train_xy, train_v, seed, length_scale)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        mean, std = model.predict(query, return_std=True)
    return np.asarray(mean, dtype=float), np.asarray(std, dtype=float)


def _predict(
    method: str,
    train_xy: np.ndarray,
    train_v: np.ndarray,
    query: np.ndarray,
    cfg: AppConfig,
    params: dict[str, Any] | None = None,
) -> np.ndarray:
    options = params or normalise_params(None, cfg)
    if method == "baseline":
        return np.full(len(query), float(np.mean(train_v)))
    if method == "direct":
        raise RuntimeError("Direct mode has no interpolator: use the measured cells.")
    if method == "knn":
        return _knn(train_xy, train_v, query, cfg.spatial.k_neighbours)
    if method == "rbf":
        return _rbf(
            train_xy,
            train_v,
            query,
            smoothing=float(options.get("rbf_smoothing", 1.0)),
            neighbours=options.get("rbf_neighbours"),
        )
    if method == "gaussian_process":
        return _gp(
            train_xy,
            train_v,
            query,
            cfg.spatial.random_state,
            options.get("gp_length_scale"),
        )
    return _idw(train_xy, train_v, query, float(options.get("idw_power", cfg.spatial.idw_power)))


def _scores(actual: np.ndarray, predicted: np.ndarray) -> tuple[float, float]:
    error = predicted - actual
    return float(np.mean(np.abs(error))), float(math.sqrt(float(np.mean(error**2))))


def model_comparison(
    xy: np.ndarray,
    values: np.ndarray,
    cfg: AppConfig,
    *,
    methods: tuple[str, ...] | None = None,
    params: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str, float | None]:
    """Leave-one-out comparison; the best model minimises RMSE (baseline excluded).

    Every candidate is trained and tested on the same measured points, so the
    scores in the table are directly comparable. ``direct`` is not a model and
    never appears here.
    """
    n = len(values)
    requested = tuple(
        method for method in (methods or ("baseline", "idw", "knn", "rbf", "gaussian_process"))
        if method != "direct"
    )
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

    options = normalise_params(params, cfg)
    results: dict[str, tuple[float, float]] = {}
    for method in requested:
        predicted = np.zeros(n, dtype=float)
        failed = False
        for index in range(n):
            mask = np.ones(n, dtype=bool)
            mask[index] = False
            try:
                out = _predict(
                    method, xy[mask], values[mask], xy[index : index + 1], cfg, options
                )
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
        for method in ("baseline", "idw", "knn", "rbf", "gaussian_process")
        if method in results
    ]
    return table, chosen, round(results[chosen][1], 2)


def _measured_mask(
    query: np.ndarray, xy: np.ndarray, step_x: float, step_y: float
) -> tuple[np.ndarray, np.ndarray]:
    dist = np.linalg.norm(query[:, None, :] - xy[None, :, :], axis=2)
    nearest = dist.min(axis=1)
    tolerance = max(step_x, step_y) * 0.75
    return nearest <= tolerance, nearest


def _cell_indices(
    xy: np.ndarray,
    bounds: tuple[float, float, float, float],
    cols: int,
    rows: int,
    step_x: float,
    step_y: float,
) -> list[int]:
    """Flat index of the raster cell that holds each measured point."""
    min_x, min_y, _, _ = bounds
    out: list[int] = []
    for px, py in xy:
        col = int(round((float(px) - min_x) / max(step_x, 1e-9)))
        row = int(round((float(py) - min_y) / max(step_y, 1e-9)))
        col = max(0, min(cols - 1, col))
        row = max(0, min(rows - 1, row))
        out.append(row * cols + col)
    return out


# [HEATMAP ENGINE]
# Generates a 2D signal grid inside the room polygon (masking walls/gaps).
# In "auto" mode, runs leave-one-out cross-validation and picks the lowest-RMSE model.
def compute(
    points: list[dict[str, Any]],
    plan: RoomPlan | None,
    cfg: AppConfig,
    *,
    max_gap_m: float | None = None,
    method: str | None = None,
    method_params: dict[str, Any] | None = None,
) -> HeatResult:
    n = len(points)
    if plan is None:
        raise ValueError("Draw the room before computing a heatmap.")
    choice = normalise_method(method)
    params = normalise_params(method_params, cfg)
    gap_limit = float(max_gap_m if max_gap_m is not None else cfg.survey.max_gap_m)
    need = 1 if choice == "direct" else 3
    if n < need:
        return _empty(
            plan,
            message=(
                "Record at least 1 point to see measured values."
                if choice == "direct"
                else f"Record at least 3 points to see a heatmap ({3 - n} more)."
            ),
            points_count=n,
            max_gap_m=gap_limit,
            method=choice,
            method_params=params,
        )

    xy = np.asarray([[float(p["x"]), float(p["y"])] for p in points], dtype=float)
    values = np.asarray([float(p["median_dbm"]) for p in points], dtype=float)
    if choice != "direct" and _collinear(xy):
        return _empty(
            plan,
            message="Points are almost in a line — add points elsewhere in the room.",
            points_count=n,
            collinear=True,
            max_gap_m=gap_limit,
            method=choice,
            method_params=params,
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

    measured_raw, nearest = _measured_mask(query, xy, step_x, step_y)
    # Every measurement must be visible, even when it sits between raster cells.
    for index in _cell_indices(xy, plan.bounds, cols, rows, step_x, step_y):
        measured_raw[index] = True
    measured = measured_raw & inside_mask

    messages: list[str] = []
    table: list[dict[str, Any]] = []
    typical_error: float | None = None
    uncertainty_flat: np.ndarray | None = None

    if choice == "direct":
        method_used = "direct"
        predicted = np.full(len(query), np.nan)
        for index in np.flatnonzero(measured_raw):
            predicted[index] = _nearest_value(query[index], xy, values)
        messages.append(
            "Direct mode: only measured cells are coloured. No value is estimated between points."
        )
        table = []
    else:
        raw_table, best, _ = model_comparison(xy, values, cfg, params=params)
        method_used = best if choice == "auto" else choice
        table = raw_table
        for row in table:
            row["chosen"] = row["id"] == method_used
        typical_error = next(
            (row["rmse_db"] for row in table if row["id"] == method_used), None
        )
        try:
            if method_used == "gaussian_process":
                predicted, std = _gp_std(
                    xy,
                    values,
                    query,
                    cfg.spatial.random_state,
                    params.get("gp_length_scale"),
                )
                uncertainty_flat = np.asarray(std, dtype=float)
            else:
                predicted = _predict(method_used, xy, values, query, cfg, params)
                uncertainty_flat = None
        except Exception as error:  # noqa: BLE001
            if method_used == "rbf":
                messages.append(f"RBF was not usable here ({error}). Showing IDW instead.")
            elif method_used == "gaussian_process":
                messages.append("The Gaussian process did not fit. Showing IDW instead.")
            method_used = "idw"
            typical_error = next(
                (row["rmse_db"] for row in table if row["id"] == "idw"), None
            )
            predicted = _idw(xy, values, query, float(params["idw_power"]))
            uncertainty_flat = None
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

    hull = _convex_hull(xy)
    in_hull = _in_hull(hull, query[:, 0], query[:, 1])
    close = nearest <= max(gap_limit, 1e-9)
    confidence = np.clip(1.0 - nearest / max(gap_limit, 1e-9), 0.0, 1.0)

    if choice == "direct":
        confidence = np.where(measured, 1.0, 0.0)
        valid = measured & np.isfinite(predicted)
    else:
        # Soften confidence outside the hull instead of a hard step at its edge.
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
        confidence = np.where(measured, 1.0, confidence)
        valid = inside_mask & close & np.isfinite(predicted)
    confidence = np.where(inside_mask, confidence, 0.0)

    values_grid: list[list[float | None]] = []
    conf_grid: list[list[float]] = []
    inside_grid: list[list[bool]] = []
    measured_grid: list[list[bool]] = []
    uncertainty_grid: list[list[float | None]] | None = [] if uncertainty_flat is not None else None
    estimated_values: list[float] = []
    measured_cells = 0
    for row in range(rows):
        offset = row * cols
        row_values: list[float | None] = []
        row_unc: list[float | None] = []
        for col in range(cols):
            index = offset + col
            value = round(float(predicted[index]), 2) if valid[index] else None
            row_values.append(value)
            if value is not None and not measured[index]:
                estimated_values.append(value)
            if measured[index] and valid[index]:
                measured_cells += 1
            if uncertainty_grid is not None:
                row_unc.append(
                    round(float(uncertainty_flat[index]), 2)
                    if valid[index] and uncertainty_flat is not None
                    else None
                )
        values_grid.append(row_values)
        if uncertainty_grid is not None:
            uncertainty_grid.append(row_unc)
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

    if n < cfg.spatial.min_points_for_model and choice != "direct":
        messages.append(
            f"Using IDW with {n} points. The model comparison starts at "
            f"{cfg.spatial.min_points_for_model} points."
        )
    if choice != "direct" and not bool(in_hull.all()):
        messages.append("Outside the area enclosed by your points, confidence is lower.")
    if not inside_mask.any():
        messages.append("No raster cell falls inside the room outline.")
    if method_used == "idw" and choice == "idw":
        messages.append(f"IDW power {params['idw_power']:.1f}.")
    if method_used == "rbf" and choice in ("rbf", "auto"):
        neighbours = params.get("rbf_neighbours")
        messages.append(
            "RBF thin-plate spline"
            + (f", {neighbours} neighbours" if neighbours else ", all points")
            + f", smoothing {params['rbf_smoothing']:g}."
        )
    if method_used == "gaussian_process":
        messages.append(
            "Gaussian process: the map shows predicted values, the uncertainty layer is separate."
        )

    stats = {
        "measured_range_dbm": [round(float(values.min()), 1), round(float(values.max()), 1)]
        if n
        else None,
        "estimated_range_dbm": [
            round(min(estimated_values), 1),
            round(max(estimated_values), 1),
        ]
        if estimated_values
        else None,
        "measured_cells": int(measured_cells),
        "estimated_cells": int(len(estimated_values)),
    }

    return HeatResult(
        bounds=(min_x, min_y, max_x, max_y),
        cols=cols,
        rows=rows,
        res_m=max(step_x, step_y),
        values=values_grid,
        inside=inside_grid,
        confidence=conf_grid,
        measured=measured_grid,
        method=method_used,
        typical_error_db=typical_error,
        models=table,
        messages=messages,
        ready=True,
        collinear=False,
        points_count=n,
        max_gap_m=gap_limit,
        hull=hull,
        method_params=params,
        uncertainty=uncertainty_grid,
        stats=stats,
    )


def _nearest_value(query_point: np.ndarray, xy: np.ndarray, values: np.ndarray) -> float:
    distances = np.linalg.norm(xy - query_point[None, :], axis=1)
    return float(values[int(np.argmin(distances))])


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
