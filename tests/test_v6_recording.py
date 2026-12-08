"""Recording rules, point storage, migration and the CSV contract."""

from __future__ import annotations

import csv
import io
import time

import pytest

from backend import export_v6, plan
from backend.config import load_config
from backend.points import PointRecorder, summarize
from backend.store import Store


@pytest.fixture()
def store(tmp_path):
    db = Store(tmp_path / "test.db")
    yield db
    db.close()


@pytest.fixture(scope="module")
def cfg():
    return load_config()


def recorder(*, previous=None, point_id=None, discard=2.0, duration=30.0) -> PointRecorder:
    return PointRecorder(
        x=1.5,
        y=2.0,
        started=100.0,
        duration=duration,
        discard=discard,
        rx_height_m=1.0,
        previous=previous,
        point_id=point_id,
    )


def feed(rec: PointRecorder, values: list[float], start: float = 103.0, step: float = 0.1) -> None:
    for index, value in enumerate(values):
        rec.add(start + index * step, value, "AA:BB:CC:DD:EE:FF")


def summarize_with(rec: PointRecorder, *, now: float = 131.0, expected=400, received=398):
    return summarize(
        rec,
        now=now,
        expected=expected,
        received=received,
        min_samples=20,
        max_loss_pct=15.0,
        unstable_std_db=6.0,
        rerecord_warn_db=5.0,
    )


# -- the recording window --------------------------------------------------- #


def test_first_two_seconds_are_discarded():
    rec = recorder()
    rec.add(100.5, -40.0, "AA:BB:CC:DD:EE:FF")  # inside the discard window
    rec.add(101.9, -41.0, "AA:BB:CC:DD:EE:FF")
    rec.add(103.0, -60.0, "AA:BB:CC:DD:EE:FF")
    assert rec.rssi == [-60.0]


def test_packets_from_another_transmitter_are_ignored():
    rec = recorder()
    rec.add(103.0, -50.0, "AA:BB:CC:DD:EE:FF")
    rec.add(103.1, -20.0, "11:22:33:44:55:66")
    assert rec.rssi == [-50.0]


def test_packets_after_the_window_are_ignored():
    rec = recorder(duration=30.0)
    rec.add(103.0, -55.0, None)
    rec.add(135.0, -55.0, None)
    assert len(rec.rssi) == 1


def test_progress_reports_median_and_elapsed():
    rec = recorder()
    feed(rec, [-50.0, -60.0, -70.0])
    progress = rec.progress(115.0)
    assert progress["samples"] == 3
    assert progress["median_dbm"] == pytest.approx(-60.0)
    assert progress["elapsed_s"] == pytest.approx(15.0)
    assert 0.0 <= progress["progress"] <= 1.0


# -- accepting, refusing, warning ------------------------------------------ #


def test_accepted_point_stores_the_median_of_the_raw_values():
    rec = recorder()
    values = [-51.0] * 40 + [-47.0, -99.0, -50.0, -52.0]
    feed(rec, values)
    result = summarize_with(rec)
    assert result["accepted"] is True
    assert result["samples"] == len(values)
    assert result["median_dbm"] == pytest.approx(-51.0)
    assert result["std_db"] > 0
    assert result["x"] == 1.5 and result["y"] == 2.0


def test_too_few_samples_is_refused_with_a_reason():
    rec = recorder()
    feed(rec, [-50.0] * 5)
    result = summarize_with(rec)
    assert result["accepted"] is False
    assert "5 samples" in result["message"]
    assert result["reasons"]


def test_high_loss_is_refused():
    rec = recorder()
    feed(rec, [-50.0] * 100)
    result = summarize_with(rec, expected=400, received=200)  # 50 % loss
    assert result["accepted"] is False
    assert "loss" in result["message"]


def test_unstable_reading_is_kept_but_warns():
    rec = recorder()
    # wide spread: std well above 6 dB
    feed(rec, [-40.0, -80.0] * 15)
    result = summarize_with(rec)
    assert result["accepted"] is True
    assert any("Unstable" in warning for warning in result["warnings"])


def test_rerecord_reports_previous_to_new_delta():
    previous = {"median_dbm": -52.0}
    rec = recorder(previous=previous, point_id=7)
    feed(rec, [-58.0] * 40)
    result = summarize_with(rec)
    assert result["accepted"] is True
    assert result["previous_dbm"] == pytest.approx(-52.0)
    assert result["delta_db"] == pytest.approx(6.0)
    assert "Previous -52.0 dBm" in result["message"]
    assert "→ new -58.0 dBm" in result["message"]
    assert any("differs" in warning for warning in result["warnings"])


# -- survey rules ----------------------------------------------------------- #


def test_recording_outside_the_room_is_refused(make_survey):
    survey = make_survey
    with pytest.raises(ValueError, match="outside the room"):
        survey.start_recording(time.monotonic(), 99.0, 2.0)


def test_recording_without_a_transmitter_is_refused(make_survey):
    survey = make_survey
    survey.tx_placed = False
    with pytest.raises(ValueError, match="transmitter"):
        survey.start_recording(time.monotonic(), 1.0, 1.0)


def test_finish_saves_the_point_and_can_re_record_it(make_survey):
    survey = make_survey
    now = time.monotonic()
    survey.start_recording(now, 1.0, 1.0, seconds=5, rx_height_m=1.2)
    for offset, value in enumerate([-52.0] * 30):
        survey.add(now + 2.5 + offset * 0.05, value)
    result = survey.finish(now + 6.0, expected=300, received=299)
    assert result["accepted"] is True
    assert len(survey.points) == 1
    point = survey.points[0]
    assert point["median_dbm"] == pytest.approx(-52.0)
    assert point["rx_height_m"] == pytest.approx(1.2)
    assert make_survey.store.list_points("simulated")[0]["id"] == point["id"]

    now2 = time.monotonic()
    survey.start_recording(now2, 1.0, 1.0, seconds=5, point_id=point["id"])
    for offset, value in enumerate([-55.0] * 30):
        survey.add(now2 + 2.5 + offset * 0.05, value)
    second = survey.finish(now2 + 6.0, expected=300, received=300)
    assert second["accepted"] is True
    assert len(survey.points) == 1, "re-recording replaces the point, it does not duplicate it"
    assert second["delta_db"] == pytest.approx(3.0)
    assert survey.points[0]["median_dbm"] == pytest.approx(-55.0)


def test_stale_data_aborts_the_recording(make_survey):
    survey = make_survey
    now = time.monotonic()
    survey.start_recording(now, 1.5, 1.5, seconds=30)
    survey.tick(now + 1.0, expected=50, received=50, stale=True)
    assert survey.recorder is None
    assert survey.last_result["aborted"] is True
    assert "no packets" in survey.last_result["message"]


# -- migration and the CSV contract ----------------------------------------- #


def _insert_old_cell(
    store: Store, *, cell_index: int, x: float, y: float, median: float, ts: float
):
    with store._lock:
        store._connection.execute(
            """
            INSERT INTO cell_measurements
            (ts, source, room_w, room_d, grid_m, cell_index, row, col, x, y,
             rssi_median, rssi_std, samples, loss_pct, duration_s, src_mac, rx_height_m)
            VALUES (?, 'live', 6.0, 5.0, 1.0, ?, 0, 0, ?, ?, ?, 1.5, 100, 2.0, 30.0,
                    'AA:BB:CC:DD:EE:FF', 1.0)
            """,
            (ts, cell_index, x, y, median),
        )
        store._connection.commit()


def test_old_cell_measurements_become_points_once(store):
    _insert_old_cell(store, cell_index=0, x=0.5, y=0.5, median=-50.0, ts=1000.0)
    _insert_old_cell(store, cell_index=0, x=0.5, y=0.5, median=-53.0, ts=2000.0)  # newer wins
    _insert_old_cell(store, cell_index=1, x=1.5, y=0.5, median=-58.0, ts=1500.0)

    moved = store.migrate_cells_to_points("live")
    assert moved == 2
    points = sorted(store.list_points("live"), key=lambda p: p["x"])
    assert [(p["x"], p["y"]) for p in points] == [(0.5, 0.5), (1.5, 0.5)]
    assert points[0]["median_dbm"] == pytest.approx(-53.0)
    assert all(p["migrated"] == 1 for p in points)
    assert store.migrate_cells_to_points("live") == 0, "migration must be idempotent"


def test_csv_header_and_rows(cfg):
    room = plan.rectangle(6.0, 5.0)
    points = [
        {
            "id": 1,
            "x": 1.5,
            "y": 2.25,
            "median_dbm": -54.4,
            "std_db": 1.7,
            "samples": 120,
            "loss_pct": 1.2,
            "rx_height_m": 1.0,
            "tx_mac": "AA:BB:CC:DD:EE:FF",
            "timestamp": "2026-01-01T10:00:00Z",
        }
    ]
    text = export_v6.points_csv(
        plan=room, points=points, tx={"x": 0.5, "y": 0.5}, simulated=False
    )
    lines = [line for line in text.splitlines() if line.strip()]
    assert lines[0].startswith("# Room: 6.00 x 5.00 m")
    assert "# TX position: 0.50, 0.50 m" in lines[1]
    header = next(index for index, line in enumerate(lines) if line.startswith("id,"))
    rows = list(csv.DictReader(io.StringIO("\n".join(lines[header:]))))
    assert list(rows[0].keys()) == [
        "id", "x_m", "y_m", "median_dbm", "std_db", "samples",
        "loss_pct", "rx_height_m", "tx_mac", "timestamp",
    ]
    assert rows[0]["median_dbm"] == "-54.40"
    assert rows[0]["timestamp"] == "2026-01-01T10:00:00Z"
