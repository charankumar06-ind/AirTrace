"""Measurement windows: the summary, loss, liveness and dense-grid failures.

The v4 serial contract is authoritative: ``R`` windows and ``P`` packets carry
the sequence numbers the host uses. Nothing here introduces a ``$`` protocol.
"""

from __future__ import annotations

import time

import pytest

from backend import points as points_mod
from backend.config import load_config
from backend.lines import (
    AckLine,
    ApScanLine,
    DeviceStatsLine,
    HelloLine,
    LineParser,
    LinkSummary,
    RouterWindow,
    TxStatsLine,
    TxStatusLine,
    parse_line,
)
from backend.points import PointRecorder, summarize
from backend.state import RuntimeState
from backend.store import Store

TX_MAC = "58:2a:bd:6f:c5:14"


# -- the real v4 line types -------------------------------------------------- #


def test_every_v4_line_type_parses() -> None:
    assert isinstance(parse_line(f"HELLO,RX,0,{TX_MAC},6,115200,4.0.0"), HelloLine)
    assert isinstance(parse_line("S,RX,900,10,0,2"), DeviceStatsLine)
    assert isinstance(parse_line("S,RX,900,10,0,0,2"), DeviceStatsLine)
    assert isinstance(parse_line("S,TX,900,10,0,42"), TxStatsLine)
    assert isinstance(parse_line(f"T,41230,{TX_MAC},1,7,6,LOCKED,ROUTER,60,-58"), TxStatusLine)
    assert isinstance(
        parse_line(f"R,1024,-612,-64,-59,18,{TX_MAC},6,88120,88340,-58,{TX_MAC}"),
        RouterWindow,
    )
    assert isinstance(parse_line(f"P,8412,-67,120040,120058,{TX_MAC}"), LinkSummary)
    scan = parse_line(f"A,{TX_MAC},1,-73,Cafe, Guest — 日本語")
    assert isinstance(scan, ApScanLine)
    assert scan.ssid == "Cafe, Guest — 日本語"
    assert isinstance(parse_line("A,de:ad:be:ef:00:01,6,-82,"), ApScanLine)
    assert isinstance(parse_line("ACK,SCAN,start"), AckLine)
    assert isinstance(parse_line("ACK,SCAN,done"), AckLine)


def test_bad_short_and_empty_lines_never_raise_from_the_parser() -> None:
    parser = LineParser()
    parser.feed(b"\n\r\n   \n")
    parser.feed(b"R,1,-612\n")  # truncated
    parser.feed(b"T,1,2,3\n")
    parser.feed(b"\xff\xfe\x00garbage\n")
    parser.feed(b"ets Jun  8 2016 00:22:57\n")
    parser.feed(f"P,1,-60,1,1,{TX_MAC}\n".encode())
    assert parser.stats.malformed == 3
    assert parser.stats.link == 1
    assert parser.stats.ignored >= 4


# -- one complete point summary ---------------------------------------------- #


def make_recorder(**overrides) -> PointRecorder:
    fields = {
        "x": 1.5,
        "y": 2.0,
        "started": 100.0,
        "duration": 30.0,
        "discard": 2.0,
        "channel": 6,
        "bssid": TX_MAC,
        "source_type": "esp_now_link",
    }
    fields.update(overrides)
    return PointRecorder(**fields)


def summarize_with(rec: PointRecorder, **overrides):
    fields = {
        "now": 131.0,
        "expected": 0,
        "received": 0,
        "min_samples": 20,
        "max_loss_pct": 15.0,
        "unstable_std_db": 6.0,
        "rerecord_warn_db": 5.0,
        "strong_dbm": -60.0,
        "weak_below_dbm": -70.0,
        "alive": {"tx": True, "rx": True},
    }
    fields.update(overrides)
    return summarize(rec, **fields)


def test_window_summary_has_mean_min_max_loss_and_alive() -> None:
    rec = make_recorder()
    values = [-62.0, -64.0, -66.0, -64.0, -63.0] * 4
    for index, value in enumerate(values):
        rec.add(103.0 + index * 0.1, value, TX_MAC, seq=1000 + index)
    result = summarize_with(rec)
    assert result["accepted"] is True
    assert result["samples"] == len(values)
    assert result["mean_dbm"] == pytest.approx(-63.8)
    assert result["min_dbm"] == pytest.approx(-66.0)
    assert result["max_dbm"] == pytest.approx(-62.0)
    assert result["loss_pct"] == 0.0
    assert result["loss_estimated"] is False
    assert result["tx_alive"] is True and result["rx_alive"] is True
    assert result["quality"] == "fair"
    assert result["channel"] == 6
    assert result["bssid"] == TX_MAC
    assert result["source_type"] == "esp_now_link"
    assert result["flags"]["mean_dbm"] == pytest.approx(-63.8)


def test_sequence_gap_gives_the_right_loss() -> None:
    rec = make_recorder()
    for index, seq in enumerate([1, 2, 3, 7, 8]):
        rec.add(103.0 + index * 0.1, -60.0, TX_MAC, seq=seq)
    accounting = points_mod.loss_accounting(rec, now=104.0, expected=0, received=0)
    assert accounting["expected"] == 8
    assert accounting["received"] == 5
    assert accounting["lost"] == 3
    assert accounting["loss_pct"] == pytest.approx(37.5)
    assert accounting["estimated"] is False


def test_tx_reboot_does_not_produce_negative_or_huge_loss() -> None:
    rec = make_recorder()
    for index, seq in enumerate([10, 11, 12, 1, 2]):
        rec.add(103.0 + index * 0.1, -60.0, TX_MAC, seq=seq)
    accounting = points_mod.loss_accounting(rec, now=104.0, expected=0, received=0)
    assert accounting["lost"] == 0
    assert accounting["loss_pct"] == 0.0
    assert accounting["reboots"] == 1
    assert 0 <= accounting["loss_pct"] <= 100


def test_duplicate_sequence_number_is_not_a_new_packet() -> None:
    rec = make_recorder()
    for index, seq in enumerate([5, 5, 6, 6, 7]):
        rec.add(103.0 + index * 0.1, -60.0, TX_MAC, seq=seq)
    accounting = points_mod.loss_accounting(rec, now=104.0, expected=0, received=0)
    assert accounting["expected"] == 3
    assert accounting["received"] == 3
    assert accounting["lost"] == 0


def test_router_mode_loss_is_estimated_from_102_4_ms_beacons() -> None:
    rec = make_recorder(source_type="tx_probe_router")
    for index in range(4):
        rec.add(103.0 + index * 0.25, -60.0, TX_MAC, count=2)
    accounting = points_mod.loss_accounting(rec, now=104.0, expected=0, received=0)
    assert accounting["mode"] == "router"
    assert accounting["estimated"] is True
    assert "102.4 ms" in accounting["basis"]
    assert accounting["expected"] == 7  # 0.75 s span at 102.4 ms, rounded
    assert accounting["received"] == 8
    assert accounting["lost"] == 0


def test_target_samples_never_go_below_the_survey_minimum(make_survey) -> None:
    survey = make_survey
    survey.start_recording(time.monotonic(), 1.0, 1.0, seconds=10, target_samples=1)
    assert survey.recorder is not None
    assert survey.recorder.target_samples == survey.config.survey.min_samples
    survey.cancel(time.monotonic())


def test_zero_reading_window_is_no_signal_and_stores_nothing(make_survey) -> None:
    survey = make_survey
    now = time.monotonic()
    survey.start_recording(now, 1.0, 1.0, seconds=5)
    result = survey.finish(now + 5.0, expected=0, received=0, alive={"tx": True, "rx": True})
    assert result["accepted"] is False
    assert result["no_signal"] is True
    assert "No signal at this spot" in result["message"]
    assert survey.points == []
    assert make_survey.store.list_points("simulated") == []


def test_port_drop_mid_window_aborts_and_stores_nothing() -> None:
    cfg = load_config()
    store = Store(":memory:")
    state = RuntimeState(cfg, "simulated", store)
    state.survey.tx_placed = True
    state.survey.recorder = make_recorder()
    state.mark_serial_disconnected("cable pulled")
    assert state.survey.recorder is None
    assert state.survey.last_result is not None
    assert state.survey.last_result["aborted"] is True
    assert "disconnected" in state.survey.last_result["message"]
    assert state.survey.points == []
    store.close()


def test_simulated_mode_is_alive_and_keeps_its_recording() -> None:
    store = Store(":memory:")
    state = RuntimeState(load_config(), "simulated", store)
    assert state.alive_flags(time.monotonic()) == {"tx": True, "rx": True}
    state.survey.recorder = make_recorder(started=time.monotonic())
    state.tick(time.monotonic())
    assert state.survey.recorder is not None
    state.survey.recorder = None
    store.close()


# -- dense grid: a failed cell stays retryable ------------------------------ #


def test_no_signal_cell_is_failed_retryable_and_next_moves_on(make_survey) -> None:
    survey = make_survey
    grid = survey.set_grid(spacing_m=1.0)
    assert grid["exists"] is True and grid["total"] > 1
    first = grid["targets"][0]

    now = time.monotonic()
    survey.start_recording(now, first["x"], first["y"], seconds=5)
    result = survey.finish(now + 5.0, expected=0, received=0, alive={"tx": True, "rx": True})
    assert result["no_signal"] is True

    after = survey.grid_payload()
    target = next(item for item in after["targets"] if item["index"] == first["index"])
    assert target["done"] is False
    assert target["failed"] is True
    assert target["retryable"] is True
    assert after["failed"] == 1
    assert after["completed"] == 0
    assert after["next"] is not None
    assert after["next"]["index"] != first["index"]
    assert survey.points == []


def test_retried_cell_becomes_done_and_is_not_failed(make_survey) -> None:
    survey = make_survey
    grid = survey.set_grid(spacing_m=1.0)
    first = grid["targets"][0]

    now = time.monotonic()
    survey.start_recording(now, first["x"], first["y"], seconds=5)
    survey.finish(now + 5.0, expected=0, received=0, alive={"tx": True, "rx": True})
    assert survey.grid_payload()["failed"] == 1

    now2 = time.monotonic()
    survey.start_recording(now2, first["x"], first["y"], seconds=5)
    for index in range(30):
        survey.add(now2 + 2.5 + index * 0.05, -60.0, None, seq=index + 1)
    saved = survey.finish(now2 + 6.0, expected=0, received=0, alive={"tx": True, "rx": True})
    assert saved["accepted"] is True

    after = survey.grid_payload()
    target = next(item for item in after["targets"] if item["index"] == first["index"])
    assert target["done"] is True
    assert target["failed"] is False
    assert after["failed"] == 0
    assert after["completed"] == 1
