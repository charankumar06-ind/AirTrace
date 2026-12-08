"""Serial ASCII contract parser tests (HELLO / P / S / C-ignored / malformed)."""

from __future__ import annotations

import pytest

from backend.lines import DeviceStatsLine, HelloLine, LineParser, LinkSummary, parse_line


def test_parses_hello_rx_and_tx() -> None:
    rx = parse_line("HELLO,RX,rx-a1b2,24:6F:28:AA:BB:CC,6,115200,2.0.0\r\n")
    assert isinstance(rx, HelloLine)
    assert rx.role == "RX"
    assert rx.identifier == "rx-a1b2"
    assert rx.mac == "24:6f:28:aa:bb:cc"
    assert rx.channel == 6
    assert rx.baud == 115200
    assert rx.firmware == "2.0.0"

    tx = parse_line("HELLO,TX,tx-1122,24-6F-28-11-22-33,11,115200,2.0.0")
    assert isinstance(tx, HelloLine)
    assert tx.role == "TX"
    assert tx.mac == "24:6f:28:11:22:33"
    assert tx.channel == 11


def test_parses_valid_packet_lines() -> None:
    pkt = parse_line("P,1523,-48,30460,30512,24:6F:28:AA:BB:CC\r\n")
    assert isinstance(pkt, LinkSummary)
    assert pkt.seq == 1523
    assert pkt.rssi == -48
    assert pkt.tx_ms == 30460
    assert pkt.rx_ms == 30512
    assert pkt.src_mac == "24:6f:28:aa:bb:cc"


def test_parses_stats_line_six_and_legacy_seven_fields() -> None:
    s6 = parse_line("S,RX,30520,1523,2,1")
    assert isinstance(s6, DeviceStatsLine)
    assert (s6.rx_ms, s6.packets, s6.foreign, s6.queue_dropped) == (30520, 1523, 2, 1)

    s7 = parse_line("S,RX,30520,1523,0,2,1")
    assert isinstance(s7, DeviceStatsLine)
    assert (s7.rx_ms, s7.packets, s7.foreign, s7.queue_dropped) == (30520, 1523, 2, 1)


def test_boot_rom_banner_and_c_lines_are_ignored() -> None:
    parser = LineParser()
    records = parser.feed(
        b"ets Jun  8 2016 00:22:57\r\n"
        b"rst:0x1 (POWERON_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)\r\n"
        b"C,30512,-47,128,24:6F:28:AA:BB:CC\r\n"
        b"C,anything-even-broken\r\n"
        b"P,1,-52,100,120,24:6F:28:AA:BB:CC\r\n"
    )
    assert len(records) == 1
    assert isinstance(records[0], LinkSummary)
    assert parser.stats.ignored == 4
    assert parser.stats.malformed == 0
    assert parser.stats.parsed == 1


@pytest.mark.parametrize(
    "bad_line",
    [
        "P,1,-50",  # truncated
        "P,abc,-50,10,20,24:6F:28:AA:BB:CC",  # non-numeric seq
        "P,1,5,10,20,24:6F:28:AA:BB:CC",  # RSSI > 0
        "P,1,-125,10,20,24:6F:28:AA:BB:CC",  # RSSI < -120
        "P,99999999999999,-50,10,20,24:6F:28:AA:BB:CC",  # huge number
        "P,1,-50,10,20,zz:zz:zz:zz:zz:zz",  # bad MAC
        "P,1,-50,10,20,24:6F:28:AA:BB",  # short MAC
        "S,ZZ,100,1,0,0",  # wrong role
        "S,RX,100,1,0",  # truncated S
        "HELLO,RX,id,24:6F:28:AA:BB:CC,15,115200,2.0.0",  # channel 15 out of bounds
        "HELLO,RX,id,24:6F:28:AA:BB:CC,6,115200",  # truncated HELLO
    ],
)
def test_rejects_malformed_lines(bad_line: str) -> None:
    with pytest.raises(ValueError):
        parse_line(bad_line)


def test_parser_handles_binary_noise_and_partial_buffers() -> None:
    parser = LineParser()
    out1 = parser.feed(b"\xff\x00\xfe\x80\n")
    assert out1 == []
    assert parser.stats.malformed == 1

    # Partial write split across chunks with CRLF
    assert parser.feed(b"P,10,-61,200,") == []
    out2 = parser.feed(b"250,02:aa:00:00:00:01\r\n")
    assert len(out2) == 1
    assert isinstance(out2[0], LinkSummary)
    assert out2[0].rssi == -61
    assert parser.stats.lines == 2
