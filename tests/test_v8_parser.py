"""Phase 1 & Phase 3 unit tests for v8 parser, TRACK protocol, and RSSI bounds."""

import pytest

from backend.lines import (
    ApScanLine,
    LineParser,
    TrackEndLine,
    TrackMissLine,
    TrackRssiLine,
    parse_line,
)
from backend.v2 import V2Driver


def test_ap_ganeshkrupa_exact_values() -> None:
    line1 = parse_line("$AP,Ganeshkrupa,B4:3D:08:66:18:38,-32,13,4\r\n")
    line2 = parse_line("$AP,Ganeshkrupa,B4:3D:08:66:18:38,-78,13,4\r\n")
    assert isinstance(line1, ApScanLine)
    assert isinstance(line2, ApScanLine)
    assert line1.ssid == "Ganeshkrupa"
    assert line1.bssid == "b4:3d:08:66:18:38"
    assert float(line1.rssi) == -32.0
    assert line1.channel == 13
    assert float(line2.rssi) == -78.0


def test_ap_ssid_with_commas_parsed_from_right() -> None:
    parsed = parse_line("$AP,My, Lab, WiFi,B4:3D:08:66:18:38,-61,6,3\n")
    assert isinstance(parsed, ApScanLine)
    assert parsed.ssid == "My, Lab, WiFi"
    assert parsed.bssid == "b4:3d:08:66:18:38"
    assert parsed.rssi == -61
    assert parsed.channel == 6


def test_ap_rejects_out_of_range_rssi_and_malformed_lines() -> None:
    with pytest.raises(ValueError):
        parse_line("$AP,Ganeshkrupa,B4:3D:08:66:18:38,-10,13,4")
    with pytest.raises(ValueError):
        parse_line("$AP,Ganeshkrupa,B4:3D:08:66:18:38,-105,13,4")
    with pytest.raises(ValueError):
        parse_line("$AP,OnlyThree,Fields")


def test_track_lines_and_driver_replay() -> None:
    r = parse_line("$RSSI,B4:3D:08:66:18:38,-49,13,1200,1\n")
    m = parse_line("$MISS,2\n")
    e = parse_line("$TRACK_END,1,1,300\n")
    assert isinstance(r, TrackRssiLine) and r.rssi == -49 and r.seq == 1
    assert isinstance(m, TrackMissLine) and m.seq == 2
    assert isinstance(e, TrackEndLine) and e.received == 1 and e.missed == 1

    drv = V2Driver()
    drv.observe("$STATUS,RX,2.1,AP,13,b4:3d:08:66:18:38,1,-32,5,5000,0,0")
    res = drv.start_track("B4:3D:08:66:18:38", 13, 2)
    assert res["started"] is True
    drv.observe("$RSSI,B4:3D:08:66:18:38,-32,13,5100,1")
    drv.observe("$MISS,2")
    drv.observe("$TRACK_END,1,1,280")
    snap = drv.track_snapshot()
    assert snap["tracking"] is False
    assert snap["received"] == 1
    assert snap["missed"] == 1
    assert snap["samples"][0]["rssi"] == -32


def test_line_parser_counts_malformed_lines() -> None:
    lp = LineParser()
    lines = lp.feed(b"$AP,Ganeshkrupa,B4:3D:08:66:18:38,-32,13,4\n$AP,Broken\n")
    assert len(lines) == 1
    assert lp.stats.malformed == 1
