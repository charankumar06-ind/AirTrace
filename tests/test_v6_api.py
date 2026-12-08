"""REST endpoints: room, transmitter, points, heatmap, analysis, exports, settings."""

from __future__ import annotations

import csv
import io
import time

import pytest
from fastapi.testclient import TestClient

from backend.api import create_app
from backend.config import load_config


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRTRACE_DB", str(tmp_path / "api.db"))
    app = create_app(load_config(), simulate=True)
    with TestClient(app) as test_client:
        yield test_client


def test_room_and_transmitter_round_trip(client):
    response = client.put("/api/room", json={"width_m": 4.0, "depth_m": 3.0})
    assert response.status_code == 200
    room = response.json()["room"]
    assert room["width_m"] == pytest.approx(4.0)
    assert room["depth_m"] == pytest.approx(3.0)
    assert room["area_m2"] == pytest.approx(12.0)

    assert client.put("/api/tx", json={"x": 1.0, "y": 1.0}).status_code == 200
    outside = client.put("/api/tx", json={"x": 50.0, "y": 1.0})
    assert outside.status_code == 422


def test_invalid_polygon_is_rejected(client):
    response = client.put("/api/room", json={"outline": [[0, 0], [2, 0]]})
    assert response.status_code == 422
    assert "3 corners" in response.json()["detail"]


def test_recording_outside_the_room_returns_409(client):
    client.put("/api/room", json={"width_m": 4.0, "depth_m": 3.0})
    client.put("/api/tx", json={"x": 1.0, "y": 1.0})
    response = client.post("/api/points/record", json={"x": 20.0, "y": 20.0})
    assert response.status_code == 409
    assert "outside the room" in response.json()["detail"]


def test_empty_survey_is_honest(client):
    client.put("/api/room", json={"width_m": 4.0, "depth_m": 3.0})
    heat = client.get("/api/heatmap").json()
    assert heat["ready"] is False
    assert heat["points"] == 0
    assert "at least 3" in heat["messages"][0]

    analysis = client.get("/api/analysis").json()["analysis"]
    assert analysis["ready"] is False
    assert analysis["strong"] is None

    suggestion = client.get("/api/points/suggest").json()
    assert suggestion["available"] is True
    assert 0 <= suggestion["x"] <= 4.0 and 0 <= suggestion["y"] <= 3.0

    points = client.get("/api/points").json()
    assert points["points"] == []


def test_points_drive_heatmap_and_analysis(client):
    client.put("/api/room", json={"width_m": 4.0, "depth_m": 3.0})
    client.put("/api/tx", json={"x": 0.5, "y": 0.5})
    runtime = client.app.state.runtime
    survey = runtime.state.survey
    now = time.time()
    for index, (x, y) in enumerate(
        [(0.5, 0.5), (2.0, 0.5), (3.5, 0.5), (0.5, 1.5), (2.0, 1.5), (3.5, 1.5),
         (0.5, 2.5), (3.5, 2.5), (2.0, 2.5)]
    ):
        survey.store.save_point(
            {
                "source": "simulated",
                "x": x,
                "y": y,
                "median_dbm": -48.0 - index * 2.0,
                "std_db": 1.0,
                "samples": 100,
                "loss_pct": 1.0,
                "rx_height_m": 1.0,
                "tx_mac": "AA:BB:CC:DD:EE:FF",
                "ts": now + index,
                "timestamp": "2026-01-01T10:00:00Z",
                "duration_s": 30.0,
                "note": "",
                "migrated": 0,
            }
        )
    survey.reload_points()

    heat = client.get("/api/heatmap").json()
    assert heat["ready"] is True
    assert heat["points"] == 9
    assert len(heat["values_dbm"]) == heat["rows"]
    assert heat["point_list"][0]["quality"] in {"strong", "fair", "weak"}

    analysis = client.get("/api/analysis").json()["analysis"]
    assert analysis["ready"] is True
    assert analysis["strong"]["pct"] > 0
    assert analysis["known_area_m2"] > 0

    png = client.get("/api/export/png")
    assert png.status_code == 200
    assert png.headers["content-type"] == "image/png"
    assert png.content[:8] == b"\x89PNG\r\n\x1a\n"

    text = client.get("/api/export/csv").text
    rows = list(csv.DictReader(io.StringIO("\n".join(
        line for line in text.splitlines() if not line.startswith("#")
    ))))
    assert len(rows) == 9
    assert rows[0]["x_m"] == "0.500"


def test_point_note_and_delete(client):
    client.put("/api/room", json={"width_m": 4.0, "depth_m": 3.0})
    runtime = client.app.state.runtime
    survey = runtime.state.survey
    survey.store.save_point(
        {
            "source": "simulated",
            "x": 1.0,
            "y": 1.0,
            "median_dbm": -50.0,
            "std_db": 1.0,
            "samples": 100,
            "loss_pct": 0.0,
            "rx_height_m": 1.0,
            "tx_mac": None,
            "ts": time.time(),
            "timestamp": "2026-01-01T10:00:00Z",
            "duration_s": 30.0,
            "note": "",
            "migrated": 0,
        }
    )
    survey.reload_points()
    point_id = survey.points[0]["id"]

    patched = client.patch(f"/api/points/{point_id}", json={"note": "by the door"})
    assert patched.status_code == 200
    assert patched.json()["note"] == "by the door"

    assert client.delete(f"/api/points/{point_id}").status_code == 200
    assert client.get("/api/points").json()["points"] == []
    assert client.delete(f"/api/points/{point_id}").status_code == 404


def test_settings_update_max_gap_and_thresholds(client):
    response = client.post("/api/settings", json={"max_gap_m": 1.5, "strong_dbm": -58})
    assert response.status_code == 200
    payload = response.json()
    assert payload["max_gap_m"] == pytest.approx(1.5)
    assert payload["strong_dbm"] == pytest.approx(-58.0)

    bad = client.post("/api/settings", json={"strong_dbm": -80, "weak_below_dbm": -70})
    assert bad.status_code == 422


def test_snapshot_has_every_documented_key(client):
    runtime = client.app.state.runtime
    snapshot = runtime.payload()
    from backend.contracts import WS_TOP_LEVEL_KEYS

    assert set(snapshot) == set(WS_TOP_LEVEL_KEYS)
    assert snapshot["schema_version"] == 8  # bumped by schema 8 (surveys)
    assert snapshot["source"] == "simulated"
