"""Wire-protocol fixtures for firmware v4 (P1, test 1)."""

from __future__ import annotations

import pytest

from backend.lines import (
    AckLine,
    ApScanLine,
    CfgRxLine,
    CfgTxLine,
    DeviceStatsLine,
    HelloLine,
    LineParser,
    LinkSummary,
    RouterWindow,
    TxStatsLine,
    TxStatusLine,
    parse_line,
)

ROUTER_WINDOW = (
    "R,1024,-612,-64,-59,18,58:2a:bd:6f:c5:14,6,88120,88340,-58,58:2a:bd:6f:c5:14"
)
TX_LOCKED = "T,41230,58:2a:bd:6f:c5:14,1,7,6,LOCKED,ROUTER,60,-58"
TX_SEARCH = "T,41230,58:2a:bd:6f:c5:14,1,7,11,SEARCH,LINK,60,-70"
ZERO_WINDOW = "R,7,0,0,0,0,58:2a:bd:6f:c5:14,6,1,2,-60,58:2a:bd:6f:c5:14"


def test_rx_hello_is_unchanged_from_v3() -> None:
    line = parse_line("HELLO,RX,0,8C:94:DF:6D:A2:20,6,115200,4.0.0")
    assert isinstance(line, HelloLine)
    assert line.role == "RX"
    assert line.mac == "8c:94:df:6d:a2:20"
    assert line.firmware == "4.0.0"


def test_router_window_mean_is_in_tenths_of_a_db() -> None:
    line = parse_line(ROUTER_WINDOW)
    assert isinstance(line, RouterWindow)
    assert line.mean_dbm == -61.2
    assert (line.min_dbm, line.max_dbm) == (-64, -59)  # whole dBm, not tenths
    assert line.count == 18
    assert line.bssid == "58:2a:bd:6f:c5:14"
    assert line.channel == 6
    assert line.link_rssi == -58


def test_zero_count_window_is_valid() -> None:
    line = parse_line(ZERO_WINDOW)
    assert isinstance(line, RouterWindow)
    assert line.count == 0


def test_tx_status_carries_the_cfg_ack() -> None:
    line = parse_line(TX_LOCKED)
    assert isinstance(line, TxStatusLine)
    assert line.cfg_id == 7
    assert line.state == "LOCKED"
    assert line.mode == "ROUTER"
    assert line.tx_power_qdbm == 60
    assert line.link_rssi == -58
    assert line.tx_id == "1"


def test_cfg_rx_and_cfg_tx() -> None:
    rx = parse_line("CFG,RX,ROUTER,6,58:2a:bd:6f:c5:14,7,1")
    assert isinstance(rx, CfgRxLine)
    assert (rx.mode, rx.channel, rx.cfg_id, rx.tx_heard) == ("ROUTER", 6, 7, True)

    all_target = parse_line("CFG,RX,LINK,11,ALL,8,0")
    assert isinstance(all_target, CfgRxLine)
    assert all_target.bssid == "all"
    assert all_target.tx_heard is False

    tx = parse_line("CFG,TX,SEARCH,11,LINK,8")
    assert isinstance(tx, CfgTxLine)
    assert (tx.state, tx.channel, tx.mode, tx.cfg_id) == ("SEARCH", 11, "LINK", 8)


def test_ack() -> None:
    line = parse_line("ACK,SCAN,start")
    assert isinstance(line, AckLine)
    assert line.command == "SCAN"
    assert line.value == "start"


def test_scan_entry_keeps_commas_and_utf8_in_the_ssid() -> None:
    line = parse_line("A,a4:2b:8c:11:03:7e,1,-73,Cafe, Guest — 日本語")
    assert isinstance(line, ApScanLine)
    assert line.ssid == "Cafe, Guest — 日本語"
    assert line.bssid == "a4:2b:8c:11:03:7e"
    assert line.channel == 1
    assert line.rssi == -73


def test_hidden_network_has_an_empty_ssid() -> None:
    line = parse_line("A,de:ad:be:ef:00:01,6,-82,")
    assert isinstance(line, ApScanLine)
    assert line.ssid == ""


def test_legacy_v3_lines_still_parse() -> None:
    p_line = parse_line("P,8412,-67,120040,120058,58:2a:bd:6f:c5:14")
    assert isinstance(p_line, LinkSummary)
    assert p_line.rssi == -67
    assert isinstance(parse_line("S,RX,900,10,0,2,0"), DeviceStatsLine)
    assert isinstance(parse_line("S,TX,900,10,0,42"), TxStatsLine)
    assert isinstance(parse_line("HELLO,TX,1,58:2A:BD:6F:C5:14,6,115200,3.0"), HelloLine)


def test_boot_rom_banners_and_ready_markers_are_ignored() -> None:
    for text in (
        "",
        "   ",
        "ets Jun  8 2016 00:22:57",
        "rst:0x1 (POWERON_RESET),boot:0x13",
        "RX_READY",
        "TX_READY",
    ):
        assert parse_line(text) is None


def test_csi_lines_are_ignored_but_kept_in_the_raw_log() -> None:
    parser = LineParser()
    parser.feed(b"C,900,-60,128,58:2a:bd:6f:c5:14\n")
    assert parser.stats.ignored == 1
    assert parser.stats.c_lines == 1
    assert parser.recent[-1][1].startswith("C,")


@pytest.mark.parametrize(
    "text",
    [
        "R,1,2,3",
        "T,1,2,3,4,5,6,7,8",
        "CFG,RX,ROUTER,99,58:2a:bd:6f:c5:14,7,1",
        "CFG,RX,BLUETOOTH,6,ALL,7,1",
        "A,not-a-mac,6,-47,Net",
        "P,1,-999,1,1,58:2a:bd:6f:c5:14",
        "HELLO,RX,0,zz:94:df:6d:a2:20,6,115200,4.0.0",
        "ACK,MODE",
        "T,1,58:2a:bd:6f:c5:14,1,7,6,DANCING,ROUTER,60,-58",
    ],
)
def test_malformed_lines_raise(text: str) -> None:
    with pytest.raises(ValueError):
        parse_line(text)


def test_truncated_huge_and_binary_lines_are_counted_not_raised() -> None:
    parser = LineParser()
    parser.feed(b"R,1,-612\n")
    parser.feed(
        b"R,999999999999999999999,-1,0,0,1,58:2a:bd:6f:c5:14,6,1,2,-1,"
        b"58:2a:bd:6f:c5:14\n"
    )
    parser.feed(b"\xff\xfe\x00garbage\n")
    assert parser.stats.malformed == 3
    parser.feed(b"P,1,-60,1,1,58:2a:bd:6f:c5:14\n")
    assert parser.stats.link == 1
    assert parser.stats.malformed == 3


def test_a_line_split_across_reads_is_reassembled() -> None:
    parser = LineParser()
    assert parser.feed(b"HELLO,RX,0,8C:94:DF:6D:A2") == []
    items = parser.feed(b":20,6,115200,4.0.0\r\n")
    assert len(items) == 1
    assert isinstance(items[0], HelloLine)
