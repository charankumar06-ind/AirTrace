"""Source adapters, health vocabulary, the config handshake and the fake board (P1, test 2)."""

from __future__ import annotations

import pytest

from backend.fake_board import DEFAULT_NETWORKS, FakeRxBoard
from backend.lines import RouterWindow, parse_line
from backend.sources import (
    SOURCE_ESP_NOW,
    SOURCE_TX_ROUTER,
    ConfigSession,
    EspNowLinkAdapter,
    LaptopScanAdapter,
    MixedSourceError,
    RouterProbeAdapter,
    TxMonitor,
    assert_compatible,
)

TX_LOCKED = "T,41230,58:2a:bd:6f:c5:14,1,7,6,LOCKED,ROUTER,60,-58"
TX_SEARCH = "T,41230,58:2a:bd:6f:c5:14,1,7,11,SEARCH,LINK,60,-70"
MAC = "58:2a:bd:6f:c5:14"
BSSID = "58:2a:bd:6f:c5:14"


def window(seq: int, count: int, mean_x10: int = -612) -> str:
    # mean is tenths of a dB; min/max are whole dBm, as the TX sends them.
    if mean_x10 == 0:
        lo = hi = 0  # a window that heard nothing
    else:
        lo = round(mean_x10 / 10.0) - 3
        hi = round(mean_x10 / 10.0) + 2
    return f"R,{seq},{mean_x10},{lo},{hi},{count},{BSSID},6,1,2,-58,{MAC}"


# -- adapters --------------------------------------------------------------- #


def test_router_window_is_weighted_by_count() -> None:
    adapter = RouterProbeAdapter()
    samples = adapter.feed(parse_line(window(1, 18)), 1.0)
    assert len(samples) == 1
    assert samples[0].weight == 18.0
    assert samples[0].rssi_dbm == -61.2
    assert samples[0].meta["count"] == 18


def test_zero_count_window_is_not_a_sample() -> None:
    adapter = RouterProbeAdapter()
    assert adapter.feed(parse_line(window(1, 0, 0)), 1.0) == []
    assert adapter.health(1.1)["zero_count_windows"] == 1


def test_router_health_reports_router_not_heard() -> None:
    adapter = RouterProbeAdapter()
    adapter.feed(parse_line(TX_LOCKED), 1.0)
    for index in range(8):
        adapter.feed(parse_line(window(index + 1, 0, 0)), 1.05 + index * 0.25)
    health = adapter.health(3.0)
    assert health["state"] == "router_not_heard"
    assert health["state_label"] == "Router not heard at this spot"
    assert health["ok"] is False


def test_router_health_reports_tx_searching() -> None:
    adapter = RouterProbeAdapter()
    adapter.feed(parse_line(TX_SEARCH), 1.0)
    assert adapter.health(1.2)["state"] == "tx_searching"


def test_router_health_reports_a_missing_tx() -> None:
    adapter = RouterProbeAdapter()
    adapter.feed(parse_line(TX_LOCKED), 1.0)
    adapter.feed(parse_line(window(1, 12)), 1.1)
    health = adapter.health(30.0)
    assert health["state"] == "tx_missing"
    assert "switch it on" in health["state_label"]


def test_router_health_reports_a_lock_with_the_link_rssi() -> None:
    adapter = RouterProbeAdapter()
    adapter.feed(parse_line(TX_LOCKED), 10.0)
    adapter.feed(parse_line(window(1, 12)), 10.1)
    health = adapter.health(10.2)
    assert health["state"] == "tx_locked"
    assert "-58 dBm" in health["state_label"]


def test_router_health_reports_a_lost_relay() -> None:
    adapter = RouterProbeAdapter()
    adapter.feed(parse_line(TX_LOCKED), 10.0)
    adapter.feed(parse_line(window(1, 12)), 10.1)
    assert adapter.health(12.5)["state"] == "tx_link_lost"


def test_link_loss_comes_from_sequence_gaps() -> None:
    adapter = EspNowLinkAdapter()
    for seq in (1, 2, 5, 6):
        adapter.feed(parse_line(f"P,{seq},-61,1,2,{MAC}"), 1.0)
    assert adapter.packets == 4
    assert adapter.loss_pct() == pytest.approx(33.33, abs=0.01)


def test_link_health_reports_a_lost_link() -> None:
    adapter = EspNowLinkAdapter()
    adapter.feed(parse_line(f"P,1,-61,1,2,{MAC}"), 1.0)
    assert adapter.health(1.1)["state"] == "tx_locked"
    assert adapter.health(10.0)["state"] == "tx_link_lost"


def test_laptop_scan_dedupes_by_bssid_keeping_the_strongest() -> None:
    adapter = LaptopScanAdapter()
    adapter.begin(0.0)
    adapter.feed(parse_line(f"A,{BSSID},6,-70,HomeNet"), 0.1)
    adapter.feed(parse_line(f"A,{BSSID},6,-52,HomeNet"), 0.2)
    networks = adapter.as_list()
    assert len(networks) == 1
    assert networks[0]["rssi"] == -52


def test_laptop_scan_health_says_scan_running() -> None:
    adapter = LaptopScanAdapter()
    adapter.begin(0.0)
    assert adapter.health(0.5)["state"] == "scan_running"
    adapter.finish(1.0)
    assert adapter.health(1.1)["state"] == "scan_done"
    assert adapter.mappable is False


def test_mixing_sources_is_refused() -> None:
    assert_compatible(SOURCE_TX_ROUTER, SOURCE_TX_ROUTER)
    assert_compatible(None, SOURCE_ESP_NOW)
    with pytest.raises(MixedSourceError) as error:
        assert_compatible(SOURCE_TX_ROUTER, SOURCE_ESP_NOW)
    assert "Start a new survey" in str(error.value)


# -- config handshake ------------------------------------------------------- #


def test_config_handshake_reaches_applied() -> None:
    session = ConfigSession()
    sent = session.start([("MODE", "ROUTER"), ("CH", "6")], mode="ROUTER", now=0.0)
    assert sent == ["MODE,ROUTER", "CH,6"]

    session.on_line(parse_line("ACK,MODE,ROUTER"), 0.1)
    assert session.phase == "ack"
    session.on_line(parse_line("ACK,CH,6"), 0.2)
    assert session.phase == "tx"

    session.on_line(parse_line(f"CFG,RX,ROUTER,6,{BSSID},9,1"), 0.3)
    assert session.cfg_id == 9
    session.on_line(parse_line(f"T,1,{MAC},1,9,6,LOCKED,ROUTER,60,-58"), 0.4)
    assert session.phase == "window"

    session.on_line(parse_line(window(1, 12)), 0.5)
    assert session.applied
    assert session.failed is False


def test_config_handshake_retries_then_fails_without_an_ack() -> None:
    session = ConfigSession()
    session.start([("MODE", "ROUTER")], mode="ROUTER", now=0.0)
    assert session.step(2.1) == ["MODE,ROUTER"]
    assert session.attempt == 1
    assert session.step(4.3) == ["MODE,ROUTER"]
    assert session.attempt == 2
    session.step(6.5)
    assert session.failed
    assert session.error == "Config not acknowledged"
    assert "USB" in (session.fix or "")


def test_config_handshake_fails_when_the_tx_never_echoes() -> None:
    session = ConfigSession()
    session.start([("MODE", "ROUTER")], mode="ROUTER", now=0.0)
    session.on_line(parse_line("ACK,MODE,ROUTER"), 0.0)
    assert session.phase == "tx"
    session.step(11.0)
    assert session.failed
    assert "near the RX" in (session.fix or "")


def test_link_mode_handshake_needs_no_window() -> None:
    session = ConfigSession()
    session.start([("MODE", "LINK")], mode="LINK", now=0.0)
    session.on_line(parse_line("ACK,MODE,LINK"), 0.0)
    session.on_line(parse_line(f"T,1,{MAC},1,4,6,LOCKED,LINK,60,-58"), 0.1)
    assert session.applied


# -- fake board ------------------------------------------------------------- #


def lines_of(board: FakeRxBoard, now: float) -> list[str]:
    return board.poll(now).decode("utf-8").splitlines()


def test_fake_board_identifies_itself() -> None:
    board = FakeRxBoard()
    out = lines_of(board, 0.0)
    assert any(line.startswith("HELLO,RX,") for line in out)
    assert any(line.startswith("CFG,RX,") for line in out)


def test_mode_command_is_acked_and_bumps_the_cfg_id() -> None:
    board = FakeRxBoard()
    lines_of(board, 0.0)
    before = board.cfg_id
    board.write("MODE,LINK\n")
    out = lines_of(board, 0.1)
    assert "ACK,MODE,LINK" in out
    assert board.cfg_id == before + 1
    assert board.mode == "LINK"


def test_resending_the_same_mode_does_not_bump_the_cfg_id() -> None:
    board = FakeRxBoard()
    lines_of(board, 0.0)
    before = board.cfg_id
    board.write(f"MODE,{board.mode}\n")
    lines_of(board, 0.1)
    assert board.cfg_id == before


def test_bad_commands_reply_with_an_error_and_no_bump() -> None:
    board = FakeRxBoard()
    lines_of(board, 0.0)
    before = board.cfg_id
    board.write("CH,99\n")
    assert "ERR,RX,bad CH value" in lines_of(board, 0.1)
    board.write("BSSID,nonsense\n")
    assert "ERR,RX,bad BSSID value" in lines_of(board, 0.2)
    assert board.cfg_id == before


def test_scan_lists_networks_then_finishes() -> None:
    board = FakeRxBoard()
    collected: list[str] = lines_of(board, 0.0)
    board.write("SCAN\n")
    collected += lines_of(board, 0.1)
    assert "ACK,SCAN,start" in collected

    board.write("SCAN\n")
    collected += lines_of(board, 0.2)
    assert "ERR,RX,scan running" in collected

    for step in range(1, 20):
        collected += lines_of(board, 0.2 + step * 0.1)
    assert "ACK,SCAN,done" in collected

    entries = [line for line in collected if line.startswith("A,")]
    assert len(entries) == len(DEFAULT_NETWORKS)
    assert any("HomeNet" in line for line in entries)
    assert any("日本語" in line for line in entries)
    assert any(line.endswith(",") for line in entries)  # hidden network


def test_fake_board_emits_status_and_windows_at_the_right_rate() -> None:
    board = FakeRxBoard(search_seconds=0.0)
    collected: list[str] = []
    for step in range(17):
        collected += lines_of(board, step * 0.25)
    statuses = [line for line in collected if line.startswith("T,")]
    windows = [line for line in collected if line.startswith("R,")]
    assert 3 <= len(statuses) <= 6, statuses
    assert 14 <= len(windows) <= 18, len(windows)
    assert "LOCKED" in statuses[-1]
    parsed = parse_line(windows[0])
    assert isinstance(parsed, RouterWindow)


def test_fake_board_tx_searching_episode_sends_no_windows() -> None:
    board = FakeRxBoard(search_seconds=5.0)
    collected: list[str] = []
    for step in range(6):
        collected += lines_of(board, step * 0.25)
    assert [line for line in collected if line.startswith("R,")] == []
    assert any("SEARCH" in line for line in collected if line.startswith("T,"))


def test_fake_board_link_lost_episode_stops_everything() -> None:
    board = FakeRxBoard(search_seconds=0.0)
    lines_of(board, 0.0)
    board.start_episode("link_lost", 1.0, 3.0)
    collected: list[str] = []
    for step in range(8):
        collected += lines_of(board, 1.0 + step * 0.25)
    assert [line for line in collected if line.startswith(("T,", "R,"))] == []


def test_fake_board_config_not_acked_echoes_a_stale_cfg_id() -> None:
    board = FakeRxBoard(search_seconds=0.0)
    lines_of(board, 0.0)
    board.start_episode("config_not_ack", 1.0, 3.0)
    out = lines_of(board, 1.1)
    statuses = [line for line in out if line.startswith("T,")]
    assert statuses
    echoed = int(statuses[0].split(",")[4])
    assert echoed != board.cfg_id


def test_fake_board_router_not_heard_sends_zero_windows() -> None:
    board = FakeRxBoard(search_seconds=0.0)
    lines_of(board, 0.0)
    board.start_episode("router_not_heard", 1.0, 3.0)
    out: list[str] = []
    for step in range(4):
        out += lines_of(board, 1.0 + step * 0.25)
    windows = [parse_line(line) for line in out if line.startswith("R,")]
    assert windows
    assert all(isinstance(item, RouterWindow) and item.count == 0 for item in windows)


def test_fake_board_link_mode_emits_packets() -> None:
    board = FakeRxBoard(search_seconds=0.0, mode="LINK")
    collected: list[str] = []
    for step in range(6):
        collected += lines_of(board, step * 0.05)
    assert len([line for line in collected if line.startswith("P,")]) >= 8


def test_a_legacy_v3_tx_stream_still_feeds_the_link_adapter() -> None:
    adapter = EspNowLinkAdapter()
    incoming = [
        parse_line("HELLO,TX,1,58:2A:BD:6F:C5:14,6,115200,3.0"),
        parse_line("P,101,-63,900,901,58:2a:bd:6f:c5:14"),
        parse_line("P,102,-64,920,921,58:2a:bd:6f:c5:14"),
        parse_line("S,TX,1000,50,0,102"),
    ]
    samples = []
    for line in incoming:
        samples += adapter.feed(line, 1.0)
    assert len(samples) == 2
    assert samples[0].rssi_dbm == -63


def test_tx_monitor_tracks_the_link_trend() -> None:
    monitor = TxMonitor()
    for index, rssi in enumerate([-50, -52, -55, -62, -70]):
        monitor.feed(parse_line(f"T,{index},{MAC},1,7,6,LOCKED,ROUTER,60,{rssi}"), 1.0)
    assert monitor.link_trend() == "falling"
