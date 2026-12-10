"""Tests for the v2.0 (``$``) firmware support."""

from __future__ import annotations

import pytest

from backend.lines import (
    ApScanLine,
    ErrorLine,
    HelloLine,
    LineParser,
    LinkSummary,
    RouterWindow,
    TxStatsLine,
    parse_line,
    reset_v2_state,
)
from backend.v2 import V2Driver


@pytest.fixture(autouse=True)
def _fresh_v2_state() -> None:
    reset_v2_state()

STATUS = "$STATUS,RX,2.0,ESPNOW,6,8C:94:DF:6D:A2:20,0,-127,0,394,0,0"
STATUS_AP = "$STATUS,RX,2.0,AP,6,8C:94:DF:6D:A2:20,1,-58,120,9000,1,0"
RX = "$RX,394,ESPNOW,6,58:2A:BD:6F:C5:14,42,-61"
SAMPLE = (
    "$SAMPLE,7,AP,6,58:2A:BD:6F:C5:14,5,-61.4,-65,-58,2,28.6,72,1,990,10500,OK"
)
SAMPLE_NONE = "$SAMPLE,8,AP,6,58:2A:BD:6F:C5:14,0,NA,NA,NA,24,100.0,0,0,1000,12000,NO_SIGNAL"
SAMPLE_LINK = (
    "$SAMPLE,9,ESPNOW,6,58:2A:BD:6F:C5:14,5,-61.0,-64,-58,0,0.0,80,1,400,13000,OK"
)


def test_status_becomes_hello() -> None:
    line = parse_line(STATUS)
    assert isinstance(line, HelloLine)
    assert line.role == "RX"
    assert line.firmware == "2.0"
    assert line.mac == "8c:94:df:6d:a2:20"
    assert line.channel == 6
    assert line.baud == 115200


def test_rx_line_becomes_link_summary() -> None:
    line = parse_line(RX)
    assert isinstance(line, LinkSummary)
    assert line.seq == 42
    assert line.rssi == -61
    assert line.rx_ms == 394
    assert line.src_mac == "58:2a:bd:6f:c5:14"
    # The 5 Hz stream skips packets, so this line must not feed loss.
    assert line.source == "v2"


def test_ap_sample_carries_the_receiver_lost_count() -> None:
    line = parse_line(SAMPLE)
    assert isinstance(line, RouterWindow)
    assert line.count == 5
    assert line.lost == 2


def test_v2_sample_loss_is_used_for_the_recording() -> None:
    from backend.points import PointRecorder, loss_accounting

    recorder = PointRecorder(x=1.0, y=1.0, started=0.0, duration=10.0, discard=0.0)
    recorder.add(1.0, -61.4, "58:2a:bd:6f:c5:14", count=5, lost=2)
    accounting = loss_accounting(recorder, now=2.0, expected=0, received=0)
    assert accounting["received"] == 5
    assert accounting["lost"] == 2
    assert accounting["estimated"] is False
    assert accounting["loss_pct"] == 28.57


def test_v2_stream_reports_no_loss() -> None:
    from backend.devices import DeviceTable

    table = DeviceTable()
    for index, seq in enumerate((2, 4, 6, 8)):
        table.observe_packet(parse_line(RX.replace(",42,", f",{seq},")), 1.0 + index * 0.2)
    snapshot = table.snapshot(2.0)
    assert snapshot["sources"][0]["packets"] == 4
    assert snapshot["sources"][0]["loss_pct"] is None


def test_ap_sample_becomes_router_window() -> None:
    line = parse_line(SAMPLE)
    assert isinstance(line, RouterWindow)
    assert line.count == 5
    assert line.mean_dbm == -61.4
    assert line.min_dbm == -65
    assert line.max_dbm == -58
    assert line.bssid == "58:2a:bd:6f:c5:14"
    assert line.channel == 6


def test_sample_without_signal_is_a_zero_count_window() -> None:
    line = parse_line(SAMPLE_NONE)
    assert isinstance(line, RouterWindow)
    assert line.count == 0
    assert line.mean_dbm == 0.0


def test_espnow_sample_is_not_a_router_window() -> None:
    assert parse_line(SAMPLE_LINK) is None


def test_scan_and_error_and_tx_lines() -> None:
    ap = parse_line("$AP,My Net,58:2A:BD:6F:C5:14,-55,6,3")
    assert isinstance(ap, ApScanLine)
    assert ap.ssid == "My Net"
    assert ap.channel == 6
    assert ap.rssi == -55

    err = parse_line("$ERR,?,unknown command")
    assert isinstance(err, ErrorLine)
    assert err.role == "RX"
    assert "unknown command" in err.message

    tx = parse_line("$TXSTAT,1000,6,1,100,20,5,0,1")
    assert isinstance(tx, TxStatsLine)
    assert tx.seq == 6
    assert tx.sent_ok == 5
    assert tx.failed == 0


def test_boot_mac_is_used_by_the_next_status() -> None:
    assert parse_line("$BOOT,RX,2.0,8C:94:DF:6D:A2:20") is None
    line = parse_line(STATUS)
    assert isinstance(line, HelloLine)
    assert line.mac == "8c:94:df:6d:a2:20"


def test_boot_and_scan_markers_are_ignored() -> None:
    assert parse_line("$BOOT,RX,2.0,8C:94:DF:6D:A2:20") is None
    assert parse_line("$SCAN_BEGIN") is None
    assert parse_line("$SCAN_END,4,2100") is None


def test_parser_feed_translates_a_v2_chunk() -> None:
    parser = LineParser()
    items = parser.feed((STATUS + "\n" + RX + "\n" + SAMPLE + "\n").encode())
    assert [type(item).__name__ for item in items] == [
        "HelloLine",
        "LinkSummary",
        "RouterWindow",
    ]
    assert parser.stats.malformed == 0


def test_driver_is_silent_until_a_dollar_line_arrives() -> None:
    driver = V2Driver()
    assert driver.commands(0.0) == []
    # A silent port gets one HELLO after 2 s, so a quiet v2 board answers.
    assert driver.commands(1.0) == []
    assert driver.commands(2.5) == [b"HELLO\n"]
    assert driver.commands(3.0) == []


def test_driver_starts_status_and_stream_in_espnow_mode() -> None:
    driver = V2Driver()
    driver.observe(STATUS)
    commands = driver.commands(0.0)
    assert commands == [b"HELLO\n", b"STATUS\n", b"STREAM 1\n"]
    # Stream is on, so the next tick only refreshes STATUS.
    assert driver.commands(0.5) == []


def test_driver_asks_for_samples_in_ap_mode() -> None:
    driver = V2Driver()
    driver.observe(STATUS_AP)
    first = driver.commands(0.0)
    assert b"STREAM 1\n" not in first
    sample = [command for command in first if command.startswith(b"SAMPLE")]
    assert len(sample) == 1
    # One sample is open: no second request until the reply arrives.
    assert driver.commands(1.1) == [b"STATUS\n"]
    driver.observe(SAMPLE)
    later = driver.commands(2.2)
    assert any(command.startswith(b"SAMPLE 2 ") for command in later)


def test_driver_stops_streaming_when_the_source_switches_to_ap() -> None:
    driver = V2Driver()
    driver.observe(STATUS)
    driver.commands(0.0)
    driver.observe(STATUS_AP)
    commands = driver.commands(2.0)
    assert b"STREAM 0\n" in commands
