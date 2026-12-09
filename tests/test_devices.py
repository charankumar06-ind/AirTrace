"""Device probing, 1-source auto-select vs multi-source select, and first-unmet gate tests."""

from __future__ import annotations

import re
from pathlib import Path

import serial

from backend import devices
from backend.devices import PORT_BUSY_MSG, DeviceTable, PortRecord, probe_port, scan_devices
from backend.lines import HelloLine, LinkSummary

RX_MAC = "02:00:00:00:00:a1"
TX_MAC = "02:00:00:00:00:20"
OTHER_MAC = "02:00:00:00:00:f3"


class FakeSerial:
    """In-memory serial.Serial double recording dtr/rts and open/close calls."""

    def __init__(self, responses: list[bytes], *, open_error: Exception | None = None) -> None:
        self.responses = list(responses)
        self.open_error = open_error
        self.port = ""
        self.baudrate = 0
        self.timeout = 0.0
        self.write_timeout = 0.0
        self.dsrdtr = True
        self.rtscts = True
        self.dtr = True
        self.rts = True
        self.dtr_before_open: bool | None = None
        self.rts_before_open: bool | None = None
        self.written: list[bytes] = []
        self.opened = False
        self.closed = False

    def open(self) -> None:
        self.dtr_before_open = self.dtr
        self.rts_before_open = self.rts
        if self.open_error is not None:
            raise self.open_error
        self.opened = True

    def reset_input_buffer(self) -> None:
        pass

    def write(self, data: bytes) -> int:
        self.written.append(data)
        return len(data)

    def flush(self) -> None:
        pass

    def read(self, _size: int) -> bytes:
        return self.responses.pop(0) if self.responses else b""

    def close(self) -> None:
        self.closed = True


def _rx_hello(channel: int = 6) -> HelloLine:
    return HelloLine(
        role="RX",
        identifier="rx-test",
        mac=RX_MAC,
        channel=channel,
        baud=115200,
        firmware="2.0.0",
    )


def _feed(table: DeviceTable, mac: str, *, now: float = 1.0, seq: int = 1, rssi: int = -48) -> None:
    table.observe_packet(
        LinkSummary(seq=seq, rssi=rssi, tx_ms=100, rx_ms=110, src_mac=mac),
        now,
    )


def test_probe_port_sets_dtr_rts_false_and_accepts_hello_rx(monkeypatch) -> None:
    created: list[FakeSerial] = []

    def factory() -> FakeSerial:
        inst = FakeSerial(
            [
                b"ets Jun  8 2016 00:22:57\r\nrst:0x1\r\n",
                b"HELLO,RX,rx-a1,02:00:00:00:00:a1,6,115200,2.0.0\r\n",
            ]
        )
        created.append(inst)
        return inst

    monkeypatch.setattr(devices.serial, "Serial", factory)
    result = probe_port("COM7", timeout_s=0.3, baud=115200)
    assert result.status == "rx"
    assert result.hello is not None
    assert result.hello.channel == 6
    assert created[0].dtr_before_open is False
    assert created[0].rts_before_open is False
    assert created[0].written[0] == b"?\n"
    assert created[0].closed is True


def test_probe_port_reports_port_busy_clearly(monkeypatch) -> None:
    def factory() -> FakeSerial:
        return FakeSerial([], open_error=serial.SerialException("Access is denied."))

    monkeypatch.setattr(devices.serial, "Serial", factory)
    result = probe_port("COM5", timeout_s=0.2)
    assert result.status == "error"
    assert result.error == PORT_BUSY_MSG
    assert "Arduino Serial Monitor" in PORT_BUSY_MSG


def test_scan_devices_auto_selects_first_rx_port(monkeypatch) -> None:
    ports = [
        PortRecord("COM3", "USB Serial", "VID:PID=10C4:EA60", 0x10C4, 0xEA60),
        PortRecord("COM5", "USB Serial", "VID:PID=1A86:7523", 0x1A86, 0x7523),
    ]
    monkeypatch.setattr(devices, "list_serial_ports", lambda: ports)
    monkeypatch.setattr(
        devices,
        "probe_port",
        lambda port, timeout_s=2.5, baud=115200: (
            devices.ProbeResult(port=port, status="rx", hello=_rx_hello(6))
            if port == "COM5"
            else devices.ProbeResult(port=port, status="unknown", detail="no HELLO,RX line")
        ),
    )
    scan = scan_devices(timeout_s=0.2)
    assert scan["selected_port"] == "COM5"
    assert scan["rx_ports"] == ["COM5"]
    assert scan["unknown_ports"] == ["COM3"]


def test_single_tx_source_auto_selects_and_second_source_is_tracked_separately() -> None:
    table = DeviceTable()
    table.observe_hello(_rx_hello(6), 0.1, "COM5")
    _feed(table, TX_MAC, now=0.5, seq=1)
    snap1 = table.snapshot(0.6)
    assert snap1["selected_tx"] == TX_MAC
    assert snap1["mapping_ready"] is True

    # Multiple sources heard later: current selection stays valid until cleared/changed.
    _feed(table, OTHER_MAC, now=0.7, seq=1, rssi=-75)
    snap2 = table.snapshot(0.8)
    assert len(snap2["sources"]) == 2
    assert snap2["selected_tx"] == TX_MAC


def test_first_unmet_gate_follows_specified_order() -> None:
    table = DeviceTable()
    assert (table.gate_reason(0.0) or "").startswith("RX not found")

    table.observe_hello(_rx_hello(6), 0.1, "COM5")
    assert (table.gate_reason(2.5) or "").startswith("RX not streaming")

    table.mark_line(2.6)
    assert (table.gate_reason(2.7) or "").startswith("No TX heard")

    _feed(table, TX_MAC, now=2.8, seq=1)
    _feed(table, OTHER_MAC, now=2.85, seq=1)
    table.select_tx(None)
    assert (table.gate_reason(2.9) or "").startswith("TX source not selected")

    table.select_tx(TX_MAC)
    table.mark_line(5.4)
    assert (table.gate_reason(5.5) or "").startswith("Data stale")
    _feed(table, TX_MAC, now=5.6, seq=2)
    assert table.gate_reason(5.7) is None


def test_scan_devices_reports_no_rx_found_message(monkeypatch) -> None:
    monkeypatch.setattr(devices, "list_serial_ports", lambda: [])
    scan = scan_devices(timeout_s=0.1)
    assert scan["selected_port"] is None
    assert "No RX found - check cable and port" in scan["message"]


def test_no_hard_coded_mac_addresses_in_devices_module() -> None:
    source = Path(devices.__file__).read_text(encoding="utf-8")
    literals = re.findall(r"\b(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}\b", source)
    assert literals == []


def test_hardware_states_b_through_g() -> None:
    table = DeviceTable()

    # (b) No serial ports -> no_ports
    assert table.hardware_state(1.0)["code"] == "no_ports"

    # (c) Ports exist, none answered HELLO -> lists port, description, VID:PID, result
    table.claim_scan(
        {
            "ports": [
                {
                    "port": "COM4",
                    "description": "CP210x UART",
                    "vid_pid": "10C4:EA60",
                    "result": "no reply",
                }
            ],
            "selected_port": None,
            "message": "No RX found",
        },
        now=1.5,
    )
    hw_c = table.hardware_state(1.5)
    assert hw_c["code"] == "no_hello"
    assert hw_c["ports"][0]["vid_pid"] == "10C4:EA60"
    assert hw_c["ports"][0]["result"] == "no reply"
    assert "v4 firmware" in hw_c["hint"] and "v2" not in hw_c["hint"]

    # (d) RX found, no packets yet
    table.observe_hello(_rx_hello(6), 2.0, "COM5")
    hw_d = table.hardware_state(2.1)
    assert hw_d["code"] == "no_packets"
    assert "COM5" in hw_d["message"] and "channel 6" in hw_d["message"]

    # (e) Only foreign traffic heard
    from backend.lines import DeviceStatsLine

    table.observe_stats(
        DeviceStatsLine(rx_ms=100, packets=0, foreign=5, queue_dropped=0),
        now=2.2,
    )
    assert table.hardware_state(2.3)["code"] == "foreign_only"

    # (g) TX packets arrive -> ok
    _feed(table, TX_MAC, now=2.5, seq=1)
    assert table.hardware_state(2.6)["code"] == "ok"

    # (f) TX goes stale (> 2 s) -> tx_stale
    hw_f = table.hardware_state(5.5)
    assert hw_f["code"] == "tx_stale"
    assert "TX lost" in hw_f["message"]


def test_scan_devices_tries_last_rx_port_first(monkeypatch) -> None:
    ports = [
        PortRecord("COM3", "USB-SERIAL", "VID:PID=10C4:EA60", 0x10C4, 0xEA60),
        PortRecord("COM7", "USB-SERIAL", "VID:PID=1A86:7523", 0x1A86, 0x7523),
    ]
    probed: list[str] = []

    def fake_probe(port: str, timeout_s: float = 6.0, baud: int = 115200):
        probed.append(port)
        if port == "COM7":
            return devices.ProbeResult(
                port=port, status="rx", hello=_rx_hello(6), result_label="RX found"
            )
        return devices.ProbeResult(port=port, status="unknown", result_label="silent for 6 s")

    monkeypatch.setattr(devices, "list_serial_ports", lambda: ports)
    monkeypatch.setattr(devices, "probe_port", fake_probe)
    scan = scan_devices(timeout_s=0.1, last_rx_port="COM7")
    assert set(probed) == {"COM7", "COM3"}
    assert scan["ports"][0]["port"] == "COM7"
    assert scan["selected_port"] == "COM7"


def test_probe_port_waits_for_board_silent_2_5s_and_polls_every_second(monkeypatch) -> None:
    import time as _time

    created: list[FakeSerial] = []

    class DelayedSerial(FakeSerial):
        def __init__(self) -> None:
            super().__init__([])
            self.opened_at: float | None = None
            self.sent_hello = False

        def open(self) -> None:
            super().open()
            self.opened_at = _time.monotonic()

        def read(self, _size: int) -> bytes:
            assert self.opened_at is not None
            elapsed = _time.monotonic() - self.opened_at
            if not self.sent_hello and elapsed >= 2.5:
                self.sent_hello = True
                return b"HELLO,RX,rx-a1,02:00:00:00:00:a1,6,115200,2.0.0\r\n"
            _time.sleep(0.05)
            return b""

    def factory() -> DelayedSerial:
        inst = DelayedSerial()
        created.append(inst)
        return inst

    monkeypatch.setattr(devices.serial, "Serial", factory)
    result = probe_port("COM4", baud=115200)
    assert result.status == "rx"
    assert result.result_label == "RX found"
    assert result.hello is not None
    assert result.hello.mac == RX_MAC
    assert result.bytes_received > 0
    assert result.first_line and result.first_line.startswith("HELLO,RX")
    assert created[0].dtr_before_open is False
    assert created[0].rts_before_open is False
    assert len(created[0].written) >= 3
    assert all(chunk == b"?\n" for chunk in created[0].written)
    assert created[0].closed is True


def test_probe_accepts_passive_rx_tx_v1_unrecognised_and_errors(monkeypatch) -> None:
    # P, S,RX, C, -> RX found without needing '?' reply
    for line in (
        b"P,1,-52,100,110,02:00:00:00:00:20\r\n",
        b"S,RX,5000,10,1,0\r\n",
        b"C,110,-52,128,02:00:00:00:00:20\r\n",
    ):
        monkeypatch.setattr(devices.serial, "Serial", lambda data=line: FakeSerial([data]))
        res = probe_port("COM3", timeout_s=0.6)
        assert res.status == "rx"
        assert res.result_label == "RX found"
        assert res.bytes_received == len(line)

    # HELLO,TX / S,TX -> TX found
    for line in (
        b"HELLO,TX,tx-20,02:00:00:00:00:20,6,115200,2.0.0\r\n",
        b"S,TX,5000,50,0,0\r\n",
    ):
        monkeypatch.setattr(devices.serial, "Serial", lambda data=line: FakeSerial([data]))
        res = probe_port("COM4", timeout_s=0.6)
        assert res.status == "tx"
        assert res.result_label == "TX found"

    # Old v1 banner / PACKET | FROM -> looks like v1 firmware
    for line in (b"PACKET | FROM | RSSI\r\n", b"==== AirTrace v1 ====\r\n"):
        monkeypatch.setattr(devices.serial, "Serial", lambda data=line: FakeSerial([data]))
        res = probe_port("COM6", timeout_s=0.25)
        assert res.status == "unknown"
        assert res.result_label == "looks like v1 firmware"
        assert res.first_line is not None

    # Data but unrecognised
    monkeypatch.setattr(devices.serial, "Serial", lambda: FakeSerial([b"AT+OK READY\r\n"]))
    res_unrec = probe_port("COM8", timeout_s=0.25)
    assert res_unrec.status == "unknown"
    assert res_unrec.result_label == "data but unrecognised: AT+OK READY"
    assert res_unrec.bytes_received == len(b"AT+OK READY\r\n")
    assert res_unrec.first_line == "AT+OK READY"

    # Silent -> silent for 6 s
    monkeypatch.setattr(devices.serial, "Serial", lambda: FakeSerial([]))
    res_silent = probe_port("COM9", timeout_s=0.25)
    assert res_silent.result_label == "silent for 6 s"
    assert res_silent.bytes_received == 0
    assert res_silent.first_line is None

    # Access denied
    monkeypatch.setattr(
        devices.serial,
        "Serial",
        lambda: FakeSerial([], open_error=serial.SerialException("Permission denied")),
    )
    res_perm = probe_port("COM10", timeout_s=0.25)
    assert res_perm.status == "error"
    assert res_perm.result_label == "access denied"


def test_scan_devices_probes_ports_in_parallel(monkeypatch) -> None:
    import time as _time

    ports = [
        PortRecord("COM3", "CP210x", "VID:PID=10C4:EA60", 0x10C4, 0xEA60),
        PortRecord("COM4", "CP210x", "VID:PID=10C4:EA60", 0x10C4, 0xEA60),
    ]

    def slow_probe(port: str, timeout_s: float = 6.0, baud: int = 115200):
        _time.sleep(0.25)
        if port == "COM4":
            return devices.ProbeResult(
                port=port, status="rx", hello=_rx_hello(6), result_label="RX found"
            )
        return devices.ProbeResult(port=port, status="tx", result_label="TX found")

    monkeypatch.setattr(devices, "list_serial_ports", lambda: ports)
    monkeypatch.setattr(devices, "probe_port", slow_probe)
    t0 = _time.monotonic()
    scan = scan_devices(timeout_s=0.5)
    elapsed = _time.monotonic() - t0
    assert scan["selected_port"] == "COM4"
    assert elapsed < 0.45
