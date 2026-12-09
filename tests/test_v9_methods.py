"""Measurement methods, survey reset isolation, dense grid and TX-RX distance."""

from __future__ import annotations

import math
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend import heatmap
from backend.api import create_app
from backend.config import load_config
from backend.plan import rectangle
from backend.survey_v6 import SurveyV6


def make_points(coords: list[tuple[float, float]], values: list[float] | None = None):
    if values is None:
        values = [-55.0] * len(coords)
    return [
        {"x": float(x), "y": float(y), "median_dbm": float(v)}
        for (x, y), v in zip(coords, values, strict=True)
    ]


GRID_COORDS = [
    (0.5, 0.5),
    (2.5, 0.5),
    (4.5, 0.5),
    (0.5, 2.5),
    (2.5, 2.5),
    (4.5, 2.5),
    (0.5, 4.5),
    (2.5, 4.5),
    (4.5, 4.5),
]
GRID_VALUES = [-48.0, -52.0, -57.0, -51.0, -55.0, -60.0, -55.0, -59.0, -64.0]


def add_point(survey: SurveyV6, x: float, y: float, dbm: float = -55.0) -> int:
    row = survey.store.save_point(
        {
            "source": survey.source,
            "x": x,
            "y": y,
            "median_dbm": dbm,
            "std_db": 1.0,
            "samples": 100,
            "loss_pct": 1.0,
            "rx_height_m": 1.0,
            "tx_mac": "AA:BB:CC:DD:EE:FF",
            "ts": time.time(),
            "timestamp": "2026-01-01T10:00:00Z",
            "duration_s": 30.0,
            "note": "",
            "migrated": 0,
            "survey_id": survey.active_survey_id,
            "source_type": "esp_now_link",
            "flags": {"channel": 6, "bssid": "11:22:33:44:55:66", "packet_count": 100},
        }
    )
    survey.reload_points()
    return int(row["id"])


@pytest.fixture()
def cfg():
    return load_config()


# -- direct measurement ------------------------------------------------------ #


def test_direct_mode_never_invents_values(cfg):
    points = make_points(GRID_COORDS, GRID_VALUES)
    result = heatmap.compute(points, rectangle(6.0, 5.0), cfg, method="direct")
    assert result.ready is True
    assert result.method == "direct"
    assert result.models == []
    assert result.uncertainty is None
    assert result.stats["estimated_cells"] == 0

    step_x = result.bounds[2] / (result.cols - 1)
    step_y = result.bounds[3] / (result.rows - 1)
    known = 0
    for row in range(result.rows):
        for col in range(result.cols):
            value = result.values[row][col]
            if value is None:
                continue
            known += 1
            x = result.bounds[0] + col * step_x
            y = result.bounds[1] + row * step_y
            nearest = min(math.hypot(x - p["x"], y - p["y"]) for p in points)
            assert nearest <= max(step_x, step_y) * 0.75 + 1e-9
            assert result.measured[row][col] is True
    assert known > 0
    # A corner of the room is far from every measured point: no value there.
    assert result.values[0][0] is None


def test_direct_mode_works_with_one_point(cfg):
    result = heatmap.compute(
        make_points([(1.0, 1.0)], [-60.0]), rectangle(4.0, 3.0), cfg, method="direct"
    )
    assert result.ready is True
    assert result.stats["measured_cells"] >= 1


# -- interpolation methods --------------------------------------------------- #


def test_rbf_produces_a_smooth_surface(cfg):
    points = make_points(GRID_COORDS, GRID_VALUES)
    result = heatmap.compute(
        points, rectangle(6.0, 5.0), cfg, method="rbf", method_params={"rbf_smoothing": 1.0}
    )
    assert result.ready is True
    assert result.method == "rbf"
    filled = [value for row in result.values for value in row if value is not None]
    assert len(filled) > len(points)
    assert result.stats["estimated_cells"] > 0
    # A thin-plate spline must not flatten every reading into one value.
    assert max(filled) - min(filled) > 2.0


def test_gaussian_process_returns_uncertainty_separately(cfg):
    points = make_points(GRID_COORDS, GRID_VALUES)
    result = heatmap.compute(points, rectangle(6.0, 5.0), cfg, method="gaussian_process")
    assert result.ready is True
    assert result.method == "gaussian_process"
    assert result.uncertainty is not None
    assert len(result.uncertainty) == result.rows
    assert result.meta()["uncertainty_available"] is True
    known = [
        value
        for row in result.uncertainty
        for value in row
        if value is not None
    ]
    assert known and all(value >= 0 for value in known)
    assert result.to_dict()["uncertainty_dbm"] is not None


def test_models_share_one_dataset_and_compare_fairly(cfg):
    xy = np.array(GRID_COORDS, dtype=float)
    values = np.array(GRID_VALUES, dtype=float)
    table, chosen, typical = heatmap.model_comparison(xy, values, cfg)
    ids = {row["id"] for row in table}
    assert {"idw", "rbf", "gaussian_process"} <= ids
    assert sum(1 for row in table if row["chosen"]) == 1
    assert chosen != "baseline"
    assert typical == pytest.approx(
        min(row["rmse_db"] for row in table if row["id"] != "baseline")
    )


def test_unknown_method_is_rejected(cfg):
    with pytest.raises(ValueError):
        heatmap.compute(
            make_points(GRID_COORDS, GRID_VALUES), rectangle(6.0, 5.0), cfg, method="magic"
        )


# -- survey reset ------------------------------------------------------------ #


def test_reset_clears_only_the_active_survey(make_survey):
    survey = make_survey
    first_id = survey.active_survey_id
    add_point(survey, 1.0, 1.0, -50.0)
    add_point(survey, 2.0, 2.0, -52.0)
    assert len(survey.points) == 2

    second = survey.new_survey("Second")
    assert second["id"] != first_id
    assert survey.points == []
    second_id = survey.active_survey_id
    add_point(survey, 3.0, 3.0, -60.0)

    survey.set_active_survey(first_id)
    assert len(survey.points) == 2

    payload = survey.reset_survey("Fresh")
    assert payload["removed_points"] == 2
    assert payload["points"] == 0
    assert survey.active_survey_id not in (first_id, second_id)

    survey.set_active_survey(second_id)
    assert len(survey.points) == 1, "a historical survey must keep its points"
    ids = {row["id"] for row in survey.list_survey_summaries()}
    assert {first_id, second_id}.issubset(ids)


def test_clear_points_is_scoped_to_the_active_survey(make_survey):
    survey = make_survey
    add_point(survey, 1.0, 1.0, -50.0)
    survey.new_survey("Keep me")
    add_point(survey, 2.0, 1.0, -55.0)
    keep_id = survey.active_survey_id
    old_id = [row["id"] for row in survey.store.list_surveys() if row["id"] != keep_id][0]

    survey.clear_points()
    assert survey.points == []
    assert len(survey.store.list_points(survey.source, keep_id)) == 0
    assert len(survey.store.list_points(survey.source, old_id)) == 1


def test_historical_survey_can_be_deleted_but_not_the_active_one(make_survey):
    survey = make_survey
    add_point(survey, 1.0, 1.0)
    old_id = survey.active_survey_id
    survey.new_survey("New")
    with pytest.raises(ValueError):
        survey.delete_survey(survey.active_survey_id)
    removed = survey.delete_survey(old_id)
    assert removed["surveys"] == 1
    assert removed["points"] == 1
    assert survey.store.get_survey(old_id) is None


# -- distance ---------------------------------------------------------------- #


def test_distance_uses_the_mapped_positions(make_survey):
    survey = make_survey
    assert survey.tx_placed is True
    assert survey.tx_x == pytest.approx(0.5) and survey.tx_y == pytest.approx(0.5)

    payload = survey.distance_payload()
    assert payload["available"] is False
    assert "RX" in (payload["reason"] or "")

    survey.set_rx(3.5, 4.5)
    payload = survey.distance_payload()
    assert payload["available"] is True
    assert payload["distance_m"] == pytest.approx(5.0)

    survey.set_tx(0.5, 4.5)
    assert survey.distance_payload()["distance_m"] == pytest.approx(3.0)


def test_distance_is_unavailable_without_a_transmitter(make_survey):
    survey = make_survey
    survey.tx_placed = False
    survey.set_rx(1.0, 1.0)
    payload = survey.distance_payload()
    assert payload["available"] is False
    assert payload["distance_m"] is None
    assert "TX" in payload["reason"]


def test_recording_sets_the_receiver_position(make_survey):
    survey = make_survey
    survey.start_recording(time.monotonic(), 2.0, 3.0, seconds=10)
    assert survey.distance_payload()["available"] is True
    assert survey.rx_payload()["x"] == pytest.approx(2.0)
    survey.cancel(time.monotonic())


# -- API --------------------------------------------------------------------- #


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRTRACE_DB", str(tmp_path / "methods.db"))
    app = create_app(load_config(), simulate=True)
    with TestClient(app) as test_client:
        yield test_client


def _seed(client, coords, values):
    survey = client.app.state.runtime.state.survey
    for (x, y), dbm in zip(coords, values, strict=True):
        survey.store.save_point(
            {
                "source": survey.source,
                "x": x,
                "y": y,
                "median_dbm": dbm,
                "std_db": 1.0,
                "samples": 100,
                "loss_pct": 1.0,
                "rx_height_m": 1.0,
                "tx_mac": None,
                "ts": time.time(),
                "timestamp": "2026-01-01T10:00:00Z",
                "duration_s": 30.0,
                "note": "",
                "migrated": 0,
                "survey_id": survey.active_survey_id,
            }
        )
    survey.reload_points()


def test_api_method_selection_and_direct_preview(client):
    client.put("/api/room", json={"width_m": 6.0, "depth_m": 5.0})
    client.put("/api/tx", json={"x": 0.5, "y": 0.5})
    _seed(client, GRID_COORDS, GRID_VALUES)

    assert client.get("/api/method").json()["method"] == "auto"
    saved = client.post("/api/method", json={"method": "rbf", "rbf_smoothing": 0.5})
    assert saved.status_code == 200
    assert saved.json()["method"] == "rbf"

    heat = client.get("/api/heatmap").json()
    assert heat["method"] == "rbf"
    assert heat["method_params"]["rbf_smoothing"] == pytest.approx(0.5)

    direct = client.get("/api/heatmap", params={"method": "direct"}).json()
    assert direct["method"] == "direct"
    assert direct["estimated_cells"] == 0

    bad = client.get("/api/heatmap", params={"method": "nope"})
    assert bad.status_code == 422


def test_api_survey_reset_keeps_history(client):
    client.put("/api/room", json={"width_m": 4.0, "depth_m": 3.0})
    client.put("/api/tx", json={"x": 0.5, "y": 0.5})
    _seed(client, [(1.0, 1.0), (2.0, 2.0), (3.0, 1.0)], [-50.0, -55.0, -60.0])
    first = client.get("/api/survey").json()["survey"]["id"]

    reset = client.post("/api/survey/reset", json={"label": "After reset"})
    assert reset.status_code == 200
    body = reset.json()
    assert body["survey"]["points"] == 0
    assert body["survey"]["removed_points"] == 3
    assert client.get("/api/points").json()["points"] == []

    summaries = client.get("/api/surveys").json()["surveys"]
    assert any(row["id"] == first for row in summaries)

    refused = client.delete(f"/api/surveys/{body['survey']['id']}")
    assert refused.status_code == 409


def test_api_distance_endpoint(client):
    client.put("/api/room", json={"width_m": 4.0, "depth_m": 3.0})
    client.put("/api/tx", json={"x": 0.5, "y": 0.5})
    assert client.get("/api/distance").json()["available"] is False
    marked = client.put("/api/rx", json={"x": 3.5, "y": 0.5}).json()
    assert marked["distance_m"] == pytest.approx(3.0, abs=1e-3)
    assert client.get("/api/distance").json()["distance_m"] == pytest.approx(3.0, abs=1e-3)

    moved = client.put("/api/tx", json={"x": 0.5, "y": 2.5}).json()
    assert moved["distance"]["distance_m"] == pytest.approx(math.hypot(3.0, 2.0), abs=1e-3)


def test_api_dense_grid_progress(client):
    client.put("/api/room", json={"width_m": 4.0, "depth_m": 3.0})
    client.put("/api/tx", json={"x": 0.5, "y": 0.5})
    grid = client.post("/api/grid", json={"spacing_m": 1.0}).json()
    assert grid["exists"] is True
    assert grid["total"] > 0
    assert grid["completed"] == 0
    target = grid["targets"][0]

    survey = client.app.state.runtime.state.survey
    survey.store.save_point(
        {
            "source": survey.source,
            "x": target["x"],
            "y": target["y"],
            "median_dbm": -55.0,
            "std_db": 1.0,
            "samples": 100,
            "loss_pct": 1.0,
            "rx_height_m": 1.0,
            "tx_mac": None,
            "ts": time.time(),
            "timestamp": "2026-01-01T10:00:00Z",
            "duration_s": 30.0,
            "note": "",
            "migrated": 0,
            "survey_id": survey.active_survey_id,
        }
    )
    survey.reload_points()
    later = client.get("/api/grid").json()
    assert later["completed"] == 1
    assert later["next"]["done"] is False or later["pending"] == 0
    assert client.delete("/api/grid").json()["exists"] is False


def test_snapshot_reports_survey_and_distance(client):
    snapshot = client.app.state.runtime.payload()
    assert snapshot["survey"]["id"] is not None
    assert "method" in snapshot["survey"]
    assert snapshot["distance"]["available"] in (True, False)
