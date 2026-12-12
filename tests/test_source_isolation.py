"""Fake-serial tests for source isolation, $BOOT reset handling, and RSSI validation."""

from __future__ import annotations

from backend import contracts
from backend.config import load_config
from backend.lines import LineParser
from backend.serial_reader import SerialReader
from backend.state import RuntimeState

TARGET_BSSID = "b4:3d:08:66:18:38"
OTHER_BSSID = "aa:bb:cc:dd:ee:ff"
TX_MAC = "8c:94:df:6d:a2:20"

BOOT_RX = "$BOOT,RX,2.1,10:20:30:40:50:60"
STATUS_ESPNOW = f"$STATUS,RX,2.1,ESPNOW,6,{TX_MAC},1,-50,10,5000,0,0"
STATUS_AP_TARGET = f"$STATUS,RX,2.1,AP,13,{TARGET_BSSID},1,-74,5,5000,0,0"
STATUS_AP_OTHER = f"$STATUS,RX,2.1,AP,6,{OTHER_BSSID},1,-52,5,5000,0,0"


def _feed_v2(
    reader: SerialReader, state: RuntimeState, lines: list[str], now: float
) -> None:
    """Simulate SerialReader receiving raw lines from the RX board."""
    parser = LineParser()
    payload = ("\n".join(lines) + "\n").encode("ascii")
    reader._observe_v2(payload)
    state.sync_v2_source(reader.v2_source_snapshot())
    items = parser.feed(payload)
    state.ingest_summaries(items, now, port="COM_FAKE")


def test_1_router_mode_never_displays_espnow_50dbm_rssi() -> None:
    cfg = load_config()
    reader = SerialReader(cfg)
    state = RuntimeState(cfg, contracts.SOURCE_LIVE)

    # Nearby ESP32 TX board is broadcasting at -50 dBm, auto-selected by DeviceTable.
    _feed_v2(
        reader,
        state,
        [
            BOOT_RX,
            STATUS_ESPNOW,
            f"$RX,1000,1,-50,{TX_MAC},1,-50",
            f"$SAMPLE,1,ESPNOW,6,{TX_MAC},10,-50.0,-51,-49,0,0.0,90,1,400,1000,OK",
        ],
        now=10.0,
    )
    assert state.devices.selected_source() is not None

    # User switches to Router/Wi-Fi mode for a far-away AP at -78 dBm.
    snap = reader.v2_set_source("AP", TARGET_BSSID, 13)
    state.clear_live_readings()
    state.set_measure_mode("router")
    state.sync_v2_source(snap)

    # Even if ESP-NOW $RX or ESPNOW $SAMPLE continues arriving, router mode must NOT show -50 dBm.
    _feed_v2(
        reader,
        state,
        [
            f"$RX,1500,1,-50,{TX_MAC},2,-50",
            f"$SAMPLE,2,ESPNOW,6,{TX_MAC},10,-50.0,-51,-49,0,0.0,90,1,400,1500,OK",
        ],
        now=10.5,
    )
    out = state.snapshot(10.6)
    assert out["link"]["rssi"] is None
    assert out["link"]["source_verified"] is False


def test_2_router_mode_displays_rssi_only_after_status_confirms_selected_ap() -> None:
    cfg = load_config()
    reader = SerialReader(cfg)
    state = RuntimeState(cfg, contracts.SOURCE_LIVE)
    snap = reader.v2_set_source("AP", TARGET_BSSID, 13)
    state.set_measure_mode("router")
    state.sync_v2_source(snap)

    # Before $STATUS confirms AP target, AP $SAMPLE is rejected.
    _feed_v2(
        reader,
        state,
        [f"$SAMPLE,1,AP,13,{TARGET_BSSID},5,-78.0,-80,-76,0,0.0,40,1,500,2000,OK"],
        now=20.0,
    )
    assert state.snapshot(20.1)["link"]["rssi"] is None

    # Wrong AP in $STATUS is rejected and triggers re-send.
    _feed_v2(reader, state, [BOOT_RX, STATUS_AP_OTHER], now=20.5)
    assert state.is_v2_source_verified() is False
    assert b"SOURCE AP b4:3d:08:66:18:38 13\n" in reader._v2.commands(21.0)

    # Correct $STATUS confirms selected AP; now $SAMPLE for target BSSID is displayed.
    _feed_v2(
        reader,
        state,
        [
            STATUS_AP_TARGET,
            f"$SAMPLE,2,AP,13,{TARGET_BSSID},5,-78.0,-80,-76,0,0.0,40,1,500,3000,OK",
        ],
        now=21.2,
    )
    out = state.snapshot(21.3)
    assert out["link"]["source_verified"] is True
    assert out["link"]["rssi"] == -78


def test_3_esp32_tx_mode_displays_only_tx_board_rssi() -> None:
    cfg = load_config()
    reader = SerialReader(cfg)
    state = RuntimeState(cfg, contracts.SOURCE_LIVE)
    snap = reader.v2_set_source("ESPNOW")
    state.set_measure_mode("link")
    state.sync_v2_source(snap)

    # Confirm ESPNOW mode via $STATUS; AP $SAMPLE must be ignored, $RX from TX is accepted.
    _feed_v2(
        reader,
        state,
        [
            BOOT_RX,
            STATUS_ESPNOW,
            f"$SAMPLE,1,AP,13,{TARGET_BSSID},5,-78.0,-80,-76,0,0.0,40,1,500,2000,OK",
            f"$RX,2100,1,-52,{TX_MAC},1,-52",
        ],
        now=30.0,
    )
    out = state.snapshot(30.1)
    assert out["link"]["source_verified"] is True
    assert out["link"]["rssi"] == -52


def test_4_boot_message_triggers_reconfiguration_and_clears_stale_readings() -> None:
    cfg = load_config()
    reader = SerialReader(cfg)
    state = RuntimeState(cfg, contracts.SOURCE_LIVE)
    snap = reader.v2_set_source("AP", TARGET_BSSID, 13)
    state.set_measure_mode("router")
    state.sync_v2_source(snap)

    _feed_v2(
        reader,
        state,
        [
            BOOT_RX,
            STATUS_AP_TARGET,
            f"$SAMPLE,1,AP,13,{TARGET_BSSID},5,-68.0,-70,-66,0,0.0,60,1,500,2000,OK",
        ],
        now=40.0,
    )
    assert state.snapshot(40.1)["link"]["rssi"] == -68

    # Mid-session $BOOT arrives (board reset!).
    _feed_v2(reader, state, [BOOT_RX], now=41.0)
    assert state.snapshot(41.0)["link"]["rssi"] is None
    assert state.snapshot(41.0)["link"]["source_verified"] is False
    assert b"SOURCE AP b4:3d:08:66:18:38 13\n" in reader._v2.commands(41.1)


def test_5_serial_reconnection_restores_selected_source() -> None:
    cfg = load_config()
    reader = SerialReader(cfg)
    reader.v2_set_source("AP", TARGET_BSSID, 13)

    # Simulate disconnect + reconnect in SerialReader._reader_thread
    reader._v2.reset()
    reader._restore_v2_source()
    reader._v2.observe(BOOT_RX)
    cmds = reader._v2.commands(0.0)
    assert b"SOURCE AP b4:3d:08:66:18:38 13\n" in cmds


def test_6_7_8_scan_ignores_malformed_lists_multiple_and_updates_source() -> None:
    cfg = load_config()
    reader = SerialReader(cfg)
    reader._v2.observe(BOOT_RX)
    assert reader.v2_start_scan()["started"] is True
    reader._v2.observe("$SCAN_BEGIN")
    reader._v2.observe("GARBAGE_WITHOUT_AP_PREFIX")
    reader._v2.observe("$AP,BadMac,NOT_A_MAC,-65,6,WPA2")
    reader._v2.observe(f"$AP,NetOne,{TARGET_BSSID},-74,13,WPA2")
    reader._v2.observe(f"$AP,,{OTHER_BSSID},-61,6,WPA2")
    reader._v2.observe("$SCAN_END,2,1200")

    scan = reader.v2_scan_snapshot()
    assert scan["networks"] == 2
    assert scan["rejected"] == 2
    assert reader.debug_snapshot()["malformed"] >= 2
    assert scan["rows"][0]["bssid"] == OTHER_BSSID.upper()
    assert scan["rows"][0]["ssid"] == ""
    assert scan["rows"][0]["hidden"] is True
    assert scan["rows"][1]["ssid"] == "NetOne"

    # Selecting a different network updates the desired source.
    snap = reader.v2_set_source("AP", OTHER_BSSID, 6)
    assert snap["desired"] == "AP"
    assert snap["desired_bssid"] == OTHER_BSSID
    assert snap["desired_channel"] == 6


def test_9_no_signal_displays_none_instead_of_rssi() -> None:
    cfg = load_config()
    reader = SerialReader(cfg)
    state = RuntimeState(cfg, contracts.SOURCE_LIVE)
    snap = reader.v2_set_source("AP", TARGET_BSSID, 13)
    state.set_measure_mode("router")
    state.sync_v2_source(snap)

    _feed_v2(
        reader,
        state,
        [
            BOOT_RX,
            STATUS_AP_TARGET,
            f"$SAMPLE,1,AP,13,{TARGET_BSSID},0,NA,NA,NA,10,100.0,0,0,2000,5000,NO_SIGNAL",
        ],
        now=50.0,
    )
    out = state.snapshot(50.1)
    assert out["link"]["no_signal"] is True
    assert out["link"]["rssi"] is None
    assert out["link"]["status"] == "NO SIGNAL"


def test_12_stale_readings_over_2s_never_displayed_as_live() -> None:
    cfg = load_config()
    reader = SerialReader(cfg)
    state = RuntimeState(cfg, contracts.SOURCE_LIVE)
    snap = reader.v2_set_source("AP", TARGET_BSSID, 13)
    state.set_measure_mode("router")
    state.sync_v2_source(snap)

    _feed_v2(
        reader,
        state,
        [
            BOOT_RX,
            STATUS_AP_TARGET,
            f"$SAMPLE,1,AP,13,{TARGET_BSSID},5,-67.0,-69,-65,0,0.0,60,1,500,2000,OK",
        ],
        now=60.0,
    )
    assert state.snapshot(61.0)["link"]["rssi"] == -67
    # After 2 seconds, the reading is stale and must not be displayed as live.
    assert state.snapshot(62.5)["link"]["rssi"] is None


def test_espnow_channel_sync_for_powerbank_tx() -> None:
    cfg = load_config()
    reader = SerialReader(cfg)
    reader.v2_set_source("ESPNOW", channel=1)
    reader._v2.observe(BOOT_RX)
    cmds = reader._v2.commands(0.0)
    assert any(b"CH 1\nSOURCE ESPNOW\n" in cmd for cmd in cmds)
    reader._v2.observe("$ACK,SOURCE,ESPNOW")
    # If RX is still on channel 11 from an earlier AP survey, $STATUS triggers re-sync.
    reader._v2.observe(f"$STATUS,RX,2.0,ESPNOW,11,{TX_MAC},0,-127,0,5000,1,0")
    assert reader.v2_source_snapshot()["status_verified"] is False
    cmds2 = reader._v2.commands(1.0)
    assert any(b"CH 1\nSOURCE ESPNOW\n" in cmd for cmd in cmds2)
