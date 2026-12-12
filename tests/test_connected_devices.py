"""Tests for Connected devices discovery, parsers, privacy masking, and API."""

from __future__ import annotations

import ipaddress
from pathlib import Path

from fastapi.testclient import TestClient

from backend.api import create_app
from backend.config import load_config
from backend.connected_devices import (
    MINE_GATE_MSG,
    NO_ADAPTER_MSG,
    ConnectedDevicesService,
    CurrentNetwork,
    is_private_mac,
    lookup_vendor,
    mask_mac,
    matches_target_network,
    parse_linux_ip_info,
    parse_linux_ip_neigh,
    parse_netsh_interfaces,
    parse_nmcli_active,
    parse_windows_arp,
    parse_windows_ipconfig,
    validate_subnet_size,
)
from backend.store import Store
from backend.wifi_networks import WifiNetworkService

NETSH_CONNECTED_FIXTURE = """
There is 1 interface on the system:

    Name                   : Wi-Fi
    Description            : Intel(R) Wi-Fi 6 AX201 160MHz
    GUID                   : 11111111-2222-3333-4444-555555555555
    Physical address       : 94:b9:7e:12:34:56
    State                  : connected
    SSID                   : HomeLab-5G
    BSSID                  : aa:bb:cc:dd:ee:01
    Network type           : Infrastructure
    Radio type             : 802.11ax
    Channel                : 36
    Signal                 : 88%
"""

NETSH_NO_ADAPTER_FIXTURE = "There is no wireless interface on the system.\n"

NMCLI_FIXTURE = r"""
no:CoffeeShop:11\:22\:33\:44\:55\:66
yes:Home\:Lab:AA\:BB\:CC\:DD\:EE\:01
"""

ARP_WINDOWS_FIXTURE = """
Interface: 192.168.1.42 --- 0x10
  Internet Address      Physical Address      Type
  192.168.1.1           14-cc-20-11-22-33     dynamic
  192.168.1.105         02-aa-bb-cc-dd-ee     dynamic
  192.168.1.255         ff-ff-ff-ff-ff-ff     static
  224.0.0.22            01-00-5e-00-00-16     static
  239.255.255.250       01-00-5e-7f-ff-fa     static
  255.255.255.255       ff-ff-ff-ff-ff-ff     static
  192.168.1.99          00-00-00-00-00-00     incomplete

Interface: 10.0.0.5 --- 0x12
  Internet Address      Physical Address      Type
  10.0.0.1              00-50-56-aa-bb-cc     dynamic
"""

IP_NEIGH_LINUX_FIXTURE = """
192.168.1.1 dev wlan0 lladdr 14:cc:20:11:22:33 REACHABLE
192.168.1.105 dev wlan0 lladdr 02:aa:bb:cc:dd:ee STALE
192.168.1.110 dev wlan0  FAILED
192.168.1.111 dev wlan0 lladdr 00:00:00:00:00:00 INCOMPLETE
224.0.0.251 dev wlan0 lladdr 01:00:5e:00:00:fb PERMANENT
192.168.1.255 dev wlan0 lladdr ff:ff:ff:ff:ff:ff PERMANENT
"""

IPCONFIG_WINDOWS_FIXTURE = """
Windows IP Configuration

Wireless LAN adapter Wi-Fi:

   Connection-specific DNS Suffix  . : home
   Physical Address. . . . . . . . . : 94-B9-7E-12-34-56
   IPv4 Address. . . . . . . . . . . : 192.168.1.42(Preferred)
   Subnet Mask . . . . . . . . . . . : 255.255.255.0
   Default Gateway . . . . . . . . . : 192.168.1.1
"""


def test_parse_netsh_and_nmcli_fixtures() -> None:
    cur = parse_netsh_interfaces(NETSH_CONNECTED_FIXTURE)
    assert cur.adapter_present is True
    assert cur.state == "connected"
    assert cur.ssid == "HomeLab-5G"
    assert cur.bssid == "AA:BB:CC:DD:EE:01"
    assert cur.signal_pct == 88
    assert matches_target_network(cur, "HomeLab-5G", "aa:bb:cc:dd:ee:01")

    no_iface = parse_netsh_interfaces(NETSH_NO_ADAPTER_FIXTURE)
    assert no_iface.adapter_present is False
    assert no_iface.error == NO_ADAPTER_MSG

    nm = parse_nmcli_active(NMCLI_FIXTURE)
    assert nm.state == "connected"
    assert nm.ssid == "Home:Lab"
    assert nm.bssid == "AA:BB:CC:DD:EE:01"


def test_parse_arp_and_ip_neigh_filter_multicast_broadcast_incomplete() -> None:
    net = ipaddress.IPv4Network("192.168.1.0/24")
    win_rows = parse_windows_arp(ARP_WINDOWS_FIXTURE, net, local_ip="192.168.1.42")
    assert [(r.ip, r.mac) for r in win_rows] == [
        ("192.168.1.1", "14:CC:20:11:22:33"),
        ("192.168.1.105", "02:AA:BB:CC:DD:EE"),
    ]

    linux_rows = parse_linux_ip_neigh(IP_NEIGH_LINUX_FIXTURE, net)
    assert [(r.ip, r.mac) for r in linux_rows] == [
        ("192.168.1.1", "14:CC:20:11:22:33"),
        ("192.168.1.105", "02:AA:BB:CC:DD:EE"),
    ]


def test_mac_masking_private_bit_and_oui() -> None:
    assert mask_mac("14:cc:20:11:22:33") == "14:CC:20:xx:xx:xx"
    assert is_private_mac("02:AA:BB:CC:DD:EE") is True
    assert is_private_mac("14:CC:20:11:22:33") is False
    assert lookup_vendor("14:CC:20:11:22:33").lower().startswith("tp-link")
    assert lookup_vendor("02:AA:BB:CC:DD:EE") == "Unknown vendor"


def test_subnet_size_refusal_and_ip_parsers() -> None:
    assert validate_subnet_size(ipaddress.IPv4Network("192.168.1.0/24")) is None
    assert validate_subnet_size(ipaddress.IPv4Network("192.168.0.0/22")) is None
    err = validate_subnet_size(ipaddress.IPv4Network("10.0.0.0/16"))
    assert err is not None and "/22" in err

    win_iface = parse_windows_ipconfig(IPCONFIG_WINDOWS_FIXTURE)
    assert win_iface is not None
    assert win_iface.ip == "192.168.1.42"
    assert win_iface.gateway == "192.168.1.1"
    assert win_iface.prefixlen == 24

    multiline_gw_ipconfig = """
Wireless LAN adapter Wi-Fi:
   IPv4 Address. . . . . . . . . . . : 192.168.1.7(Preferred)
   Subnet Mask . . . . . . . . . . . : 255.255.255.0
   Default Gateway . . . . . . . . . : fe80::1%6
                                       192.168.1.1
"""
    gw_iface = parse_windows_ipconfig(multiline_gw_ipconfig)
    assert gw_iface is not None
    assert gw_iface.gateway == "192.168.1.1"

    lin_iface = parse_linux_ip_info(
        "2: wlan0    inet 192.168.1.42/24 brd 192.168.1.255 scope global wlan0",
        "default via 192.168.1.1 dev wlan0 proto dhcp",
    )
    assert lin_iface is not None
    assert lin_iface.ip == "192.168.1.42"
    assert lin_iface.gateway == "192.168.1.1"


def test_service_mine_gate_not_connected_and_online_offline(tmp_path: Path) -> None:
    store = Store(tmp_path / "test.db")
    wifi = WifiNetworkService(store=store)
    net = ipaddress.IPv4Network("192.168.1.0/24")
    sweeps_called = 0
    current_net = CurrentNetwork("OtherNet", "99:88:77:66:55:44", "connected")
    neigh_batch: list[list] = [
        parse_windows_arp(ARP_WINDOWS_FIXTURE, net, local_ip="192.168.1.42"),
        # Second sweep: 192.168.1.105 went offline
        [parse_windows_arp(ARP_WINDOWS_FIXTURE, net, local_ip="192.168.1.42")[0]],
    ]
    stamps = iter(["2026-12-12T10:00:00Z", "2026-12-12T10:01:00Z"])

    def fake_sweep(*_args, **_kwargs) -> None:
        nonlocal sweeps_called
        sweeps_called += 1

    svc = ConnectedDevicesService(
        store=store,
        wifi_service=wifi,
        detect_network_fn=lambda: current_net,
        detect_iface_fn=lambda: parse_windows_ipconfig(IPCONFIG_WINDOWS_FIXTURE),
        sweep_fn=fake_sweep,
        read_neigh_fn=lambda *_args, **_kwargs: neigh_batch.pop(0),
        rdns_fn=lambda ip: "my-phone.local" if ip == "192.168.1.105" else "",
        now_fn=lambda: next(stamps),
    )

    # 1. Not marked Mine -> blocked
    res_not_mine = svc.scan(survey_id=1, ssid="HomeLab-5G", bssid="AA:BB:CC:DD:EE:01")
    assert res_not_mine["allowed"] is False
    assert res_not_mine["message"] == MINE_GATE_MSG
    assert sweeps_called == 0

    # 2. Mark Mine, but not connected to target -> instruction shown, no sweep
    wifi.set_mine("HomeLab-5G", "aa:bb:cc:dd:ee:01", True)
    res_wrong_net = svc.scan(survey_id=1, ssid="HomeLab-5G", bssid="AA:BB:CC:DD:EE:01")
    assert res_wrong_net["state"] == "not_connected"
    assert (
        res_wrong_net["message"]
        == "Connect this laptop to HomeLab-5G in your Wi-Fi menu, then press Find devices."
    )
    assert sweeps_called == 0

    # 3. Connect to target -> sweep runs, devices returned masked by default
    current_net = CurrentNetwork("HomeLab-5G", "AA:BB:CC:DD:EE:01", "connected")
    res1 = svc.scan(survey_id=1, ssid="HomeLab-5G", bssid="AA:BB:CC:DD:EE:01")
    assert sweeps_called == 1
    assert res1["online_count"] == 3  # router + phone + this laptop (from ipconfig MAC)
    phone = next(d for d in res1["devices"] if d["ip"] == "192.168.1.105")
    assert phone["device"] == "my-phone.local"
    assert phone["mac"] == "02:AA:BB:xx:xx:xx"
    assert phone["private_address"] is True
    assert phone["status"] == "Online"

    router = next(d for d in res1["devices"] if d["ip"] == "192.168.1.1")
    assert router["is_router"] is True
    assert router["device"].lower().startswith("tp-link")

    laptop = next(d for d in res1["devices"] if d["ip"] == "192.168.1.42")
    assert laptop["is_this_laptop"] is True

    # CSV export is masked by default, unmasked when full_mac=True
    csv_masked = svc.export_csv(survey_id=1, ssid="HomeLab-5G", bssid="AA:BB:CC:DD:EE:01")
    assert "02:AA:BB:xx:xx:xx" in csv_masked
    assert "02:AA:BB:CC:DD:EE" not in csv_masked

    csv_full = svc.export_csv(
        survey_id=1, ssid="HomeLab-5G", bssid="AA:BB:CC:DD:EE:01", full_mac=True
    )
    assert "02:AA:BB:CC:DD:EE" in csv_full

    # 4. Second sweep: phone disappears -> status becomes Offline with preserved last_seen
    res2 = svc.scan(survey_id=1, ssid="HomeLab-5G", bssid="AA:BB:CC:DD:EE:01")
    assert res2["online_count"] == 2
    phone2 = next(d for d in res2["devices"] if d["ip"] == "192.168.1.105")
    assert phone2["status"] == "Offline"
    assert phone2["first_seen"] == "2026-12-12T10:00:00Z"
    assert phone2["last_seen"] == "2026-12-12T10:00:00Z"


def test_api_connected_devices_endpoints(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AIRTRACE_DB", str(tmp_path / "api.db"))
    app = create_app(load_config(), simulate=True)
    with TestClient(app) as client:
        resp = client.get(
            "/api/connected-devices",
            params={"ssid": "Home", "bssid": "AA:BB:CC:DD:EE:01"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["allowed"] is False
        assert body["message"] == MINE_GATE_MSG

        csv_resp = client.get(
            "/api/connected-devices/export",
            params={"ssid": "Home", "bssid": "AA:BB:CC:DD:EE:01"},
        )
        assert csv_resp.status_code == 200
        assert "Device,IP,MAC" in csv_resp.text
