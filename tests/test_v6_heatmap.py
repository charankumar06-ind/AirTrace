"""Heatmap engine and coverage: geometry, models, LOO, gaps, confidence, suggestion."""

from __future__ import annotations

import math

import numpy as np
import pytest

from backend import coverage, heatmap
from backend.config import load_config
from backend.plan import RoomPlan, from_preset, rectangle


@pytest.fixture(scope="module")
def cfg():
    return load_config()


def make_points(coords: list[tuple[float, float]], values: list[float] | None = None):
    if values is None:
        values = [-55.0] * len(coords)
    return [
        {"x": float(x), "y": float(y), "median_dbm": float(v)}
        for (x, y), v in zip(coords, values, strict=True)
    ]


def _nearest(x: float, y: float, points: list[dict]) -> float:
    return min(math.hypot(x - p["x"], y - p["y"]) for p in points)


# -- interpolation primitives ---------------------------------------------- #


def test_idw_midpoint_is_the_mean_of_equal_weights():
    train_xy = np.array([[0.0, 0.0], [4.0, 0.0]])
    train_v = np.array([-40.0, -60.0])
    assert heatmap._idw(train_xy, train_v, np.array([[2.0, 0.0]]))[0] == pytest.approx(-50.0)


def test_idw_hand_value_off_centre():
    train_xy = np.array([[0.0, 0.0], [4.0, 0.0]])
    train_v = np.array([-40.0, -60.0])
    # distances 1 and 3 -> weights 1 and 1/9
    expected = (-40.0 + (-60.0) / 9.0) / (1.0 + 1.0 / 9.0)
    assert heatmap._idw(train_xy, train_v, np.array([[1.0, 0.0]]))[0] == pytest.approx(expected)


def test_knn_hand_value_uses_two_nearest():
    train_xy = np.array([[0.0, 0.0], [1.0, 0.0], [5.0, 0.0]])
    train_v = np.array([-40.0, -50.0, -90.0])
    expected = (-40.0 * 5.0 - 50.0 * 1.25) / 6.25
    value = heatmap._knn(train_xy, train_v, np.array([[0.2, 0.0]]), k=2)[0]
    assert value == pytest.approx(expected)


def test_knn_ignores_the_far_outlier():
    train_xy = np.array([[0.0, 0.0], [1.0, 0.0], [12.0, 0.0]])
    train_v = np.array([-40.0, -42.0, -110.0])
    value = heatmap._knn(train_xy, train_v, np.array([[0.5, 0.0]]), k=2)[0]
    assert -45.0 < value < -40.0


def test_gaussian_process_returns_finite_surface(cfg):
    train_xy = np.array([[0.0, 0.0], [2.0, 0.0], [4.0, 0.0], [0.0, 3.0], [2.0, 3.0], [4.0, 3.0]])
    train_v = np.array([-45.0, -55.0, -65.0, -48.0, -58.0, -68.0])
    query = np.array([[0.0, 0.0], [2.0, 1.5], [4.0, 3.0]])
    predicted = heatmap._gp(train_xy, train_v, query, cfg.spatial.random_state)
    assert predicted.shape == (3,)
    assert np.all(np.isfinite(predicted))
    # A Gaussian process with a tiny white-noise level honours its own samples.
    assert abs(predicted[0] - (-45.0)) < 4.0
    assert abs(predicted[2] - (-68.0)) < 4.0


# -- model selection -------------------------------------------------------- #


def test_below_eight_points_only_idw_without_scores(cfg):
    table, method, typical = heatmap.model_comparison(
        np.array([[0.0, 0.0], [2.0, 0.0], [1.0, 2.0]]),
        np.array([-50.0, -55.0, -60.0]),
        cfg,
    )
    assert method == "idw"
    assert typical is None
    assert len(table) == 1 and table[0]["chosen"] and table[0]["rmse_db"] is None


def test_loo_compares_models_and_picks_the_lowest_rmse(cfg):
    coords = [(0.5, 0.5), (2.5, 0.5), (4.5, 0.5), (0.5, 2.5), (2.5, 2.5), (4.5, 2.5),
              (0.5, 4.5), (2.5, 4.5), (4.5, 4.5)]
    values = [-48.0, -52.0, -57.0, -51.0, -55.0, -60.0, -55.0, -59.0, -64.0]
    table, chosen, typical = heatmap.model_comparison(
        np.array(coords, dtype=float), np.array(values, dtype=float), cfg
    )
    ids = {row["id"] for row in table}
    assert {"baseline", "idw", "knn", "gaussian_process"} <= ids
    scored = [row for row in table if row["id"] != "baseline"]
    best = min(scored, key=lambda row: row["rmse_db"])
    assert chosen == best["id"]
    assert typical == pytest.approx(best["rmse_db"])
    assert sum(1 for row in table if row["chosen"]) == 1


# -- honesty limits --------------------------------------------------------- #


def test_two_points_show_no_heatmap(cfg):
    result = heatmap.compute(make_points([(1.0, 1.0), (3.0, 3.0)]), rectangle(6.0, 5.0), cfg)
    assert result.ready is False
    assert result.values == [[None] * result.cols for _ in range(result.rows)]
    assert "at least 3" in result.messages[0]


def test_collinear_points_are_refused(cfg):
    points = make_points([(0.5, 1.0), (2.0, 1.0), (3.5, 1.0), (5.0, 1.0)])
    result = heatmap.compute(points, rectangle(6.0, 4.0), cfg)
    assert result.ready is False
    assert result.collinear is True
    assert "almost in a line" in result.messages[0]


def test_values_only_inside_the_outline(cfg):
    # L-shaped room: the top-left notch (x > 2, y > 2) is not part of the room.
    outline = [[0.0, 0.0], [6.0, 0.0], [6.0, 2.0], [2.0, 2.0], [2.0, 5.0], [0.0, 5.0]]
    room = RoomPlan(outline=outline)
    points = make_points([(0.6, 0.6), (0.6, 4.4), (5.4, 0.6), (1.0, 1.6)])
    result = heatmap.compute(points, room, cfg)
    assert result.ready is True
    outside_with_values = 0
    for row in range(result.rows):
        for col in range(result.cols):
            if result.values[row][col] is not None and not result.inside[row][col]:
                outside_with_values += 1
    assert outside_with_values == 0
    # Corner of the bounding box that falls in the notch is outside the room.
    assert any(not flag for row in result.inside for flag in row)
    assert any(flag for row in result.inside for flag in row)


def test_obstacles_are_excluded(cfg):
    room = RoomPlan(
        outline=[[0.0, 0.0], [6.0, 0.0], [6.0, 4.0], [0.0, 4.0]],
        obstacles=[[[2.0, 1.5], [4.0, 1.5], [4.0, 2.5], [2.0, 2.5]]],
    )
    assert room.contains(3.0, 2.0) is False
    assert room.contains(3.0, 0.5) is True
    points = make_points([(1.0, 1.0), (5.0, 1.0), (1.0, 3.0), (5.0, 3.0)])
    result = heatmap.compute(points, room, cfg)
    min_x, min_y, max_x, max_y = result.bounds
    step_x = (max_x - min_x) / (result.cols - 1)
    step_y = (max_y - min_y) / (result.rows - 1)
    col = round((3.0 - min_x) / step_x)
    row = round((2.0 - min_y) / step_y)
    assert result.inside[row][col] is False
    assert result.values[row][col] is None


def test_no_value_beyond_max_gap(cfg):
    points = make_points([(1.0, 1.0), (6.5, 1.0), (3.5, 5.0)])
    room = rectangle(8.0, 6.0)
    gap = 0.6
    result = heatmap.compute(points, room, cfg, max_gap_m=gap)
    assert result.ready is True
    assert result.max_gap_m == pytest.approx(gap)
    step_x = room.width_m / (result.cols - 1)
    step_y = room.depth_m / (result.rows - 1)
    unknown = 0
    for row in range(result.rows):
        for col in range(result.cols):
            x = result.bounds[0] + col * step_x
            y = result.bounds[1] + row * step_y
            if _nearest(x, y, points) > gap + 1e-6:
                assert result.values[row][col] is None
                unknown += 1
    assert unknown > 0
    assert any(value is not None for row in result.values for value in row)


def test_confidence_falls_with_distance_and_is_one_at_points(cfg):
    points = make_points([(1.0, 1.0), (5.0, 1.0), (3.0, 4.0)])
    room = rectangle(6.0, 5.0)
    gap = 2.0
    result = heatmap.compute(points, room, cfg, max_gap_m=gap)
    step_x = room.width_m / (result.cols - 1)
    step_y = room.depth_m / (result.rows - 1)
    pairs = []
    for row in range(result.rows):
        for col in range(result.cols):
            if not result.inside[row][col]:
                continue
            x = result.bounds[0] + col * step_x
            y = result.bounds[1] + row * step_y
            distance = _nearest(x, y, points)
            confidence = result.confidence[row][col]
            assert 0.0 <= confidence <= 1.0
            if result.values[row][col] is not None and distance > max(step_x, step_y) * 0.75:
                assert confidence <= 1.0 - distance / gap + 1e-3
            pairs.append((distance, confidence))
    assert pairs
    near = max(conf for dist, conf in pairs if dist < 0.2)
    far = max(conf for dist, conf in pairs if dist > 1.5)
    assert near > far
    assert near == pytest.approx(1.0, abs=1e-6)


def test_analysis_needs_enough_points(cfg):
    result = heatmap.compute(make_points([(1.0, 1.0), (3.0, 2.0)]), rectangle(6.0, 5.0), cfg)
    summary = coverage.analyse(
        result, strong_dbm=-60.0, weak_below_dbm=-70.0, min_points=8, room_area_m2=30.0
    )
    assert summary["ready"] is False
    assert summary["needed"] == 6
    assert summary["strong"] is None


def test_coverage_percentages_and_unknown_area(cfg):
    points = make_points(
        [(0.5, 0.5), (3.0, 0.5), (5.5, 0.5), (0.5, 4.0), (3.0, 4.0), (5.5, 4.0)],
        [-45.0, -55.0, -85.0, -50.0, -65.0, -88.0],
    )
    room = rectangle(6.0, 5.0)
    result = heatmap.compute(points, room, cfg)
    summary = coverage.analyse(
        result, strong_dbm=-60.0, weak_below_dbm=-70.0, min_points=8,
        room_area_m2=room.area_m2,
    )
    assert summary["ready"] is True
    total = summary["strong"]["pct"] + summary["fair"]["pct"] + summary["weak"]["pct"]
    assert total == pytest.approx(100.0, abs=0.6)
    assert summary["strong"]["pct"] > 0 and summary["weak"]["pct"] > 0
    assert summary["weak_zones"], "a -85 dBm point must produce a weak zone"
    assert summary["known_area_m2"] + summary["unknown_area_m2"] == pytest.approx(
        summary["room_area_m2"], abs=0.2
    )


def test_need_a_room_before_a_heatmap(cfg):
    with pytest.raises(ValueError):
        heatmap.compute(make_points([(1.0, 1.0)]), None, cfg)


# -- next-point suggestion -------------------------------------------------- #


def test_suggest_next_is_the_farthest_inside_point(cfg):
    room = rectangle(4.0, 4.0)
    points = make_points([(1.0, 1.0)])
    suggestion = heatmap.suggest_next(room, points)
    assert suggestion is not None
    assert room.contains(suggestion["x"], suggestion["y"])
    assert suggestion["distance_m"] > 3.5
    assert suggestion["x"] > 3.0 and suggestion["y"] > 3.0


def test_suggest_next_respects_the_polygon_and_obstacles():
    room = RoomPlan(
        outline=[[0.0, 0.0], [4.0, 0.0], [4.0, 4.0], [0.0, 4.0]],
        obstacles=[[[2.0, 2.0], [4.0, 2.0], [4.0, 4.0], [2.0, 4.0]]],
    )
    suggestion = heatmap.suggest_next(room, make_points([(0.5, 0.5)]))
    assert suggestion is not None
    assert not (suggestion["x"] > 2.0 and suggestion["y"] > 2.0)


def test_presets_are_valid_rooms():
    presets = {
        "l_shape": {"width_m": 6.0, "depth_m": 5.0, "cut_width_m": 2.0, "cut_depth_m": 1.5},
        "u_shape": {"width_m": 6.0, "depth_m": 5.0, "notch_width_m": 2.0, "notch_depth_m": 1.5},
        "t_shape": {"bar_width_m": 6.0, "bar_depth_m": 2.0, "stem_width_m": 2.0,
                    "stem_depth_m": 3.0},
    }
    for kind, params in presets.items():
        room = from_preset(kind, params)
        assert len(room.outline) >= 3
        assert room.area_m2 > 0.5
