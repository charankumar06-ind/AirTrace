"""Schema 8: surveys, measurements, models, raw logs and the v7 migration (P1, test 7)."""

from __future__ import annotations

import sqlite3

from backend.rawlog import RawLogWriter, read_log
from backend.store import Store

MAC = "58:2a:bd:6f:c5:14"


def test_a_survey_stores_its_full_metadata(tmp_path) -> None:
    store = Store(tmp_path / "a.db")
    survey = store.create_survey(
        {
            "source_type": "tx_probe_router",
            "ssid": "HomeNet",
            "bssid": MAC,
            "channel": 6,
            "band": "2.4",
            "anchor_known": False,
            "rx_mac": "8c:94:df:6d:a2:20",
            "tx_mac": MAC,
            "tx_power_qdbm": 60,
            "rx_firmware": "4.0.0",
            "tx_firmware": "4.0.0",
            "tx_height_m": 1.2,
            "room_length_m": 6.0,
            "room_breadth_m": 4.0,
            "cfg_history": [1, 2, 3],
        }
    )
    assert survey["id"] > 0
    assert survey["anchor_known"] is False
    assert survey["cfg_history"] == [1, 2, 3]
    assert survey["ssid"] == "HomeNet"
    assert [row["id"] for row in store.list_surveys()] == [survey["id"]]
    store.close()


def test_an_unknown_anchor_is_stored_without_a_position(tmp_path) -> None:
    store = Store(tmp_path / "b.db")
    survey = store.create_survey({"source_type": "tx_probe_router", "anchor_known": False})
    assert survey["anchor_x"] is None and survey["anchor_y"] is None
    assert store.get_survey(survey["id"])["anchor_known"] is False
    store.close()


def test_measurements_roundtrip_with_flags(tmp_path) -> None:
    store = Store(tmp_path / "c.db")
    survey = store.create_survey({"source_type": "tx_probe_router"})
    written = store.add_measurements(
        [
            {
                "survey_id": survey["id"],
                "spot_id": 1,
                "ts": 10.0,
                "laptop_time": "2026-12-08T19:45:55.123Z",
                "rx_ms": 900,
                "tx_ms": 880,
                "mean_dbm": -61.2,
                "min_dbm": -64,
                "max_dbm": -59,
                "count": 18,
                "link_rssi": -58,
                "seq": 1024,
                "flags": ["few_samples"],
                "mode": "ROUTER",
                "channel": 6,
                "tx_power_qdbm": 60,
                "cfg_id": 7,
            }
        ]
    )
    assert written == 1
    rows = store.list_measurements(survey["id"])
    assert rows[0]["mean_dbm"] == -61.2
    assert rows[0]["flags"] == ["few_samples"]
    assert rows[0]["mode"] == "ROUTER"
    store.close()


def test_models_are_stored_without_pickles(tmp_path) -> None:
    store = Store(tmp_path / "d.db")
    survey = store.create_survey({"source_type": "tx_probe_router"})
    model = store.save_model(
        {
            "survey_id": survey["id"],
            "type": "rbf",
            "params": {"smoothing": 0.1},
            "n_spots": 8,
            "dataset_hash": "abc123",
            "metrics": {"rmse": 4.2},
        }
    )
    assert model["id"] > 0
    latest = store.list_models(survey["id"])[0]
    assert latest["params"] == {"smoothing": 0.1}
    assert latest["metrics"] == {"rmse": 4.2}
    store.close()


def test_points_join_the_latest_survey(tmp_path) -> None:
    store = Store(tmp_path / "e.db")
    survey = store.create_survey({"source_type": "tx_probe_router"})
    point = store.save_point(
        {
            "source": "live",
            "x": 1.0,
            "y": 2.0,
            "median_dbm": -60.0,
            "std_db": 1.0,
            "samples": 20,
            "loss_pct": 0.0,
            "ts": 1.0,
            "timestamp": "2026-12-08T00:00:00Z",
            "duration_s": 15.0,
            "note": "",
            "migrated": 0,
        }
    )
    assert point["survey_id"] == survey["id"]
    store.close()


def test_v7_points_are_migrated_into_a_survey(tmp_path) -> None:
    path = tmp_path / "m.db"
    store = Store(path)
    store.save_point(
        {
            "source": "live",
            "x": 1.0,
            "y": 1.0,
            "median_dbm": -55.0,
            "std_db": 1.2,
            "samples": 30,
            "loss_pct": 0.0,
            "ts": 1.0,
            "timestamp": "2026-12-08T00:00:00Z",
            "duration_s": 15.0,
            "note": "",
            "migrated": 0,
        }
    )
    store.close()

    # Simulate a schema-7 database: points with no survey, no surveys at all.
    connection = sqlite3.connect(path)
    connection.execute("UPDATE survey_points SET survey_id = NULL")
    connection.execute("DELETE FROM surveys")
    connection.commit()
    connection.close()

    reopened = Store(path)
    surveys = reopened.list_surveys()
    assert len(surveys) == 1
    assert surveys[0]["source_type"] == "esp_now_link"
    points = reopened.list_points("live")
    assert len(points) == 1
    assert points[0]["survey_id"] == surveys[0]["id"]
    assert points[0]["median_dbm"] == -55.0
    reopened.close()


def test_raw_log_roundtrips_every_line(tmp_path) -> None:
    writer = RawLogWriter(tmp_path / "raw" / "survey.log.gz")
    writer.write("R,1,-612,-640,-590,18,58:2a:bd:6f:c5:14,6,1,2,-58,58:2a:bd:6f:c5:14", 10.0)
    writer.write("C,900,-60,128,58:2a:bd:6f:c5:14", 10.5)
    result = writer.close()

    assert result["lines"] == 2
    assert result["bytes"] > 0
    assert result["sha256"]

    rows = read_log(tmp_path / "raw" / "survey.log.gz")
    assert [line for _, line in rows][0].startswith("R,")
    assert rows[1][1].startswith("C,")
    assert rows[0][0].endswith("Z")


def test_raw_log_can_be_disabled(tmp_path) -> None:
    writer = RawLogWriter(tmp_path / "off.log.gz", enabled=False)
    writer.write("R,1,0,0,0,0,58:2a:bd:6f:c5:14,6,1,2,-58,58:2a:bd:6f:c5:14", 1.0)
    result = writer.close()
    assert result["lines"] == 0
    assert not (tmp_path / "off.log.gz").exists()
