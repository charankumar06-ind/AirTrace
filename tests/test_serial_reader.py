"""SerialReader integration tests: dtr/rts kwargs, reconnect every 1 s, and LineParser bridge."""

from __future__ import annotations

import asyncio

import serial

from backend import serial_reader
from backend.config import get_config
from backend.lines import DeviceStatsLine, HelloLine, LinkSummary
from backend.serial_reader import RETRY_INTERVAL_S, SerialReader, serial_kwargs


def test_serial_kwargs_use_115200_and_non_reset_control_lines() -> None:
    kwargs = serial_kwargs("COM5", 115200)
    assert kwargs["port"] == "COM5"
    assert kwargs["baudrate"] == 115200
    assert kwargs["dsrdtr"] is False
    assert kwargs["rtscts"] is False
    assert RETRY_INTERVAL_S == 1.0


def test_reader_reconnects_after_serial_disconnect(monkeypatch) -> None:
    calls = {"opens": 0}

    class FakePortHandle:
        def __init__(self, fail_second_read: bool) -> None:
            self._reads = 0
            self._fail_second_read = fail_second_read
            self.closed = False

        def write(self, data: bytes) -> int:
            return len(data)

        def flush(self) -> None:
            pass

        def read(self, _size: int) -> bytes:
            self._reads += 1
            if self._reads == 1:
                return (
                    b"HELLO,RX,rx-1,02:00:00:00:00:a1,6,115200,2.0.0\r\n"
                    b"P,1,-48,10,20,02:00:00:00:00:20\r\n"
                    b"C,20,-48,128,02:00:00:00:00:20\r\n"
                    b"S,RX,5000,1,0,0\r\n"
                )
            if self._fail_second_read:
                raise serial.SerialException("USB device disconnected")
            return b"P,2,-49,30,40,02:00:00:00:00:20\r\n"

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(serial_reader, "RETRY_INTERVAL_S", 0.05)

    def fake_open(port: str, baud: int):
        calls["opens"] += 1
        return FakePortHandle(fail_second_read=(calls["opens"] == 1))

    monkeypatch.setattr(serial_reader, "open_serial", fake_open)

    config = get_config().model_copy(
        update={"serial": get_config().serial.model_copy(update={"port": "COM5", "baud": 115200})}
    )

    async def exercise() -> tuple[SerialReader, list[object], list[str | None]]:
        reader = SerialReader(config, port="COM5")
        parsed: list[object] = []
        disconnects: list[str | None] = []

        async def on_lines(items: list[object], _port: str) -> None:
            parsed.extend(items)
            if calls["opens"] >= 2 and sum(isinstance(x, LinkSummary) for x in parsed) >= 2:
                reader.stop()

        async def on_disconnect(error: str | None) -> None:
            disconnects.append(error)

        await asyncio.wait_for(reader.run(on_lines, on_disconnect), timeout=3.0)
        return reader, parsed, disconnects

    reader, parsed, disconnects = asyncio.run(exercise())
    assert calls["opens"] >= 2
    assert len(disconnects) >= 1
    assert sum(isinstance(item, HelloLine) for item in parsed) >= 1
    assert sum(isinstance(item, DeviceStatsLine) for item in parsed) >= 1
    assert sum(isinstance(item, LinkSummary) for item in parsed) >= 2
    debug = reader.debug_snapshot()
    assert debug["ignored"] >= 1


def test_manual_port_skips_handshake_and_listens_passively(monkeypatch) -> None:
    written: list[bytes] = []
    scan_calls = {"count": 0}

    class PassiveHandle:
        def __init__(self) -> None:
            self.reads = 0

        def write(self, data: bytes) -> int:
            written.append(data)
            return len(data)

        def flush(self) -> None:
            pass

        def read(self, _size: int) -> bytes:
            self.reads += 1
            if self.reads == 1:
                return b"C,20,-48,128,02:00:00:00:00:20\r\nP,1,-49,10,20,02:00:00:00:00:20\r\n"
            return b""

        def close(self) -> None:
            pass

    monkeypatch.setattr(serial_reader, "open_serial", lambda port, baud: PassiveHandle())
    monkeypatch.setattr(
        serial_reader,
        "scan_devices",
        lambda **kwargs: scan_calls.__setitem__("count", scan_calls["count"] + 1) or {},
    )

    config = get_config().model_copy(
        update={"serial": get_config().serial.model_copy(update={"port": "COM4", "baud": 115200})}
    )

    async def exercise() -> tuple[list[object], list[str]]:
        reader = SerialReader(config, port="COM4")
        parsed: list[object] = []
        rx_ports: list[str] = []

        async def on_lines(items: list[object], _port: str) -> None:
            parsed.extend(items)
            if parsed:
                reader.stop()

        async def on_rx_activity(port: str) -> None:
            rx_ports.append(port)

        await asyncio.wait_for(
            reader.run(on_lines, on_rx_activity=on_rx_activity),
            timeout=2.0,
        )
        return parsed, rx_ports

    parsed, rx_ports = asyncio.run(exercise())
    assert scan_calls["count"] == 0
    assert written == []
    assert rx_ports == ["COM4"]
    assert any(isinstance(item, LinkSummary) for item in parsed)
