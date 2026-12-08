"""Wi-Fi network parsing and the current serial line grammar.

The parser fixtures are the reference text for each OS tool, including a hidden
network, a multi-BSSID SSID, an open network and escaped colons in an nmcli BSSID.
No test opens a real adapter: parsing is a pure function.
"""

from __future__ import annotations

from pathlib import Path

from backend.lines import DeviceStatsLine, LineParser, LinkSummary, parse_line
from backend.wifi_networks import (
    WifiNetworkService,
    band_for_channel,
    channel_from_freq,
    parse_iw,
    parse_netsh,
    parse_nmcli,
    percent_to_dbm,
)

FIXTURES = Path(__file__).parent / "fixtures"


def test_netsh_parses_every_bssid_and_hidden_ssid() -> None:
    rows = parse_netsh((FIXTURES / "netsh_networks.txt").read_text())
    assert len(rows) == 5
    # One SSID on two bands is two BSSIDs, not one merged row.
    home = [row for row in rows if row.ssid == "HomeNet"]
    assert [row.channel for row in home] == [6, 44]
    assert [row.band for row in home] == ["2.4 GHz", "5 GHz"]
    hidden = [row for row in rows if row.ssid is None]
    assert len(hidden) == 1 and hidden[0].bssid == "66:77:88:99:aa:bb"
    cafe = next(row for row in rows if row.ssid == "CafeOpen")
    assert cafe.security == "open"
    assert cafe.signal_pct == 40
    assert cafe.signal_dbm == percent_to_dbm(40) == -80
    assert cafe.approximate is True


def test_netsh_signal_percentage_maps_to_the_documented_dbm() -> None:
    assert percent_to_dbm(100) == -50
    assert percent_to_dbm(50) == -75
    assert percent_to_dbm(0) == -100


def test_nmcli_handles_escaped_colons_and_security() -> None:
    rows = parse_nmcli((FIXTURES / "nmcli_networks.txt").read_text())
    assert len(rows) == 5
    home = rows[0]
    assert home.bssid == "aa:bb:cc:dd:ee:ff"
    assert home.channel == 6 and home.band == "2.4 GHz"
    assert home.signal_dbm == percent_to_dbm(91) == -54
    hidden = next(row for row in rows if row.bssid == "aa:bb:cc:dd:ee:03")
    assert hidden.ssid is None
    open_row = next(row for row in rows if row.ssid == "CafeOpen")
    assert open_row.security == "open"
    office = next(row for row in rows if row.ssid == "Office")
    assert office.band == "5 GHz" and office.channel == 149


def test_iw_parses_frequency_signal_and_security() -> None:
    rows = parse_iw((FIXTURES / "iw_scan.txt").read_text())
    assert len(rows) == 3
    assert rows[0].bssid == "aa:bb:cc:dd:ee:ff"
    assert rows[0].channel == 6
    assert rows[0].signal_dbm == -48
    assert rows[0].approximate is False
    assert rows[0].security == "wpa2"
    assert rows[2].channel == 36 and rows[2].band == "5 GHz"
    assert rows[2].ssid is None


def test_channel_and_band_helpers() -> None:
    assert band_for_channel(6) == "2.4 GHz"
    assert band_for_channel(44) == "5 GHz"
    assert channel_from_freq(2437) == 6
    assert channel_from_freq(5220) == 44
    assert channel_from_freq(2484) == 14


def test_service_merges_first_and_last_seen_per_bssid() -> None:
    service = WifiNetworkService(auto_scan_s=10)
    first = {
        "at": "2026-01-01T00:00:00Z",
        "host": "host",
        "os": "Windows 11",
        "tool": "netsh",
        "networks": [{"ssid": "A", "bssid": "aa:bb:cc:dd:ee:ff", "channel": 6, "band": "2.4 GHz"}],
    }
    service.remember(first)
    second = {
        **first,
        "at": "2026-01-01T00:00:10Z",
        "networks": [{"ssid": "A", "bssid": "AA:BB:CC:DD:EE:FF", "channel": 6, "band": "2.4 GHz"}],
    }
    latest = service.remember(second)
    row = latest["networks"][0]
    assert row["first_seen"] == "2026-01-01T00:00:00Z"
    assert row["last_seen"] == "2026-01-01T00:00:10Z"
    assert latest["count"] == 1
    assert latest["scanned_by"] == "host · Windows 11"


def test_empty_service_reports_no_scan_instead_of_inventing_rows() -> None:
    empty = WifiNetworkService().snapshot()
    assert empty["networks"] == []
    assert empty["count"] == 0
    assert "no scan yet" in empty["error"]


# --------------------------------------------------------------------------- #
# Backend Wi-Fi mine persistence, alerts, ack, channel overlap, & contract lines
# --------------------------------------------------------------------------- #


def test_wifi_mine_persistence_alerts_and_acknowledgement() -> None:
    from backend.store import Store

    store = Store(":memory:")
    service = WifiNetworkService(store=store)
    rows = parse_netsh((FIXTURES / "netsh_networks.txt").read_text())
    fake_scan = {
        "at": "2026-01-01T00:00:00Z",
        "host": "test-host",
        "os": "Windows",
        "tool": "netsh",
        "command": "netsh wlan show networks mode=bssid",
        "networks": [row.to_dict() for row in rows],
        "error": None,
        "raw": None,
        "location_hint": None,
        "elapsed_s": 0.1,
        "approximate": True,
    }
    service.remember(fake_scan)

    # No alerts until at least one network is marked "mine"
    before = service.snapshot(esp_channel=6)
    assert before["alerts"] == []
    assert before["overlap_count"] is not None
    assert before["router_clear"] is False

    # Mark HomeNet (channel 6) as mine -> evil-twin/open alerts evaluate
    home_6 = next(r for r in rows if r.ssid == "HomeNet" and r.channel == 6)
    marked = service.set_mine(home_6.ssid, home_6.bssid, True, esp_channel=6)
    assert f"HomeNet|{home_6.bssid}" in marked["mine"]
    assert len(marked["alerts"]) >= 1
    first_alert = marked["alerts"][0]
    assert first_alert["acknowledged"] is False

    # Acknowledge the alert and verify persistence across reloads
    acked = service.acknowledge_alert(first_alert["id"], esp_channel=6)
    assert next(a for a in acked["alerts"] if a["id"] == first_alert["id"])["acknowledged"] is True

    reloaded = WifiNetworkService(store=store)
    reloaded.remember(fake_scan)
    snap2 = reloaded.snapshot(esp_channel=None)
    assert f"HomeNet|{home_6.bssid}" in snap2["mine"]
    assert snap2["esp_channel"] is None
    assert snap2["overlap_count"] is None
    assert next(a for a in snap2["alerts"] if a["id"] == first_alert["id"])["acknowledged"] is True


def test_windows_parse_error_and_macos_unsupported(monkeypatch) -> None:
    from backend import wifi_networks

    monkeypatch.setattr(wifi_networks.platform, "system", lambda: "Darwin")
    mac_res = wifi_networks.scan()
    assert "not supported" in (mac_res["error"] or "").lower()

    monkeypatch.setattr(wifi_networks.platform, "system", lambda: "Windows")
    monkeypatch.setattr(wifi_networks, "trigger_windows_scan", lambda: False)
    monkeypatch.setattr(
        wifi_networks, "_run", lambda cmd, timeout: ("garbage unparseable text", None)
    )
    win_res = wifi_networks.scan()
    assert win_res["networks"] == []
    assert win_res["raw"] == "garbage unparseable text"
    assert "no network rows could be parsed" in (win_res["error"] or "")


def test_parses_contract_lines_and_counts_c_as_ignored() -> None:
    record = parse_line("P,1523,-48,30460,30512,24:6F:28:AA:BB:CC")
    assert isinstance(record, LinkSummary)
    assert record.seq == 1523
    assert record.rssi == -48
    assert record.src_mac == "24:6f:28:aa:bb:cc"

    # C, lines are silently ignored (even if trailing text looks strange)
    assert parse_line("C,30512,-47,128,24:6F:28:AA:BB:CC") is None
    assert parse_line("C,30512,-47,128,zz:zz:zz:zz:zz:zz") is None

    s6 = parse_line("S,RX,30520,1523,2,1")
    assert isinstance(s6, DeviceStatsLine)
    assert (s6.rx_ms, s6.packets, s6.foreign, s6.queue_dropped) == (30520, 1523, 2, 1)

    parser = LineParser()
    records = parser.feed(
        b"P,1,-50,10,20,24:6F:28:AA:BB:CC\nP,oops\nC,1,-50,128,24:6F:28:AA:BB:CC\nS,RX,20,1,0,0\n"
    )
    assert len(records) == 2
    assert parser.stats.malformed == 1
    assert parser.stats.ignored == 1
    assert [kind for kind, _ in parser.recent] == ["ok", "malformed", "ignored", "ok"]
