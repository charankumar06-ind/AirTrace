"""Serial reader for the RX board.

Three hardware facts drive this module:
1. Opening the port can reset a DevKit V1 (DTR/RTS toggling). ``dtr=False`` and
   ``rts=False`` are set before ``open()`` where the driver allows, and ``?\\n``
   is sent so the board responds with ``HELLO,RX,...``.
2. UART0 is the console, so bootloader text arrives before lines. The line
   parser discards boot-ROM banners and counts malformed lines without crashing.
3. The cable can be pulled. On ``SerialException``, RX is marked disconnected
   and the reader retries every 1 s, resuming without a page reload.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field

import serial

from backend.config import AppConfig
from backend.devices import (
    PORT_BUSY_MSG,
    is_port_busy_error,
    scan_devices,
)
from backend.lines import LineParser
from backend.v2 import V2Driver

LOG = logging.getLogger("airtrace.serial")
RETRY_INTERVAL_S = 1.0
RESCAN_INTERVAL_S = 2.5


@dataclass
class ReaderStats:
    bytes_read: int = 0
    lines: int = 0
    connects: int = 0
    reconnects: int = 0
    queue_overflows: int = 0
    parser_errors: int = 0
    errors: list[str] = field(default_factory=list)


def serial_kwargs(port: str, baud: int) -> dict[str, object]:
    """Parameters used when opening the RX board (DTR/RTS false before open)."""
    return {
        "port": port,
        "baudrate": baud,
        "timeout": 0.05,
        "write_timeout": 0.2,
        "dsrdtr": False,
        "rtscts": False,
        "dtr": False,
        "rts": False,
    }


def open_serial(port: str, baud: int) -> serial.Serial:
    """Open the port without asserting DTR/RTS where the driver allows."""
    handle = serial.Serial()
    kwargs = serial_kwargs(port, baud)
    for key, value in kwargs.items():
        if key in ("dtr", "rts"):
            with suppress(Exception):
                setattr(handle, key, value)
        else:
            setattr(handle, key, value)
    handle.open()
    return handle


# [SERIAL THREAD]
# Runs a background thread so USB serial reads never block FastAPI. It opens
# COM ports with DTR/RTS off (no board reset), feeds V2Driver, and auto-reconnects.
class SerialReader:
    """Threaded reader that hands parsed line batches back on the asyncio loop."""

    def __init__(
        self, config: AppConfig, port: str | None = None, *, last_rx_port: str | None = None
    ) -> None:
        self._config = config
        self._configured_port: str | None = port or config.serial.port
        self._selected_port: str | None = self._configured_port
        self._last_rx_port: str | None = last_rx_port or self._configured_port
        self._baud = config.serial.baud
        self.stats = ReaderStats()
        self._stop = threading.Event()
        self._queue: asyncio.Queue[tuple[str, str, object]] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._handle: serial.Serial | None = None
        self._active_port: str | None = None
        self._lock = threading.Lock()
        self._parser: LineParser = LineParser()
        self._debug_window: deque[tuple[float, int]] = deque(maxlen=40)
        #: v2.0 boards are silent until asked, so the reader drives them.
        self._v2 = V2Driver()
        self._v2_buffer = bytearray()
        self._raw_log: deque[dict[str, object]] = deque(maxlen=50)
        #: The source the user chose. It survives a reconnect and a board reset,
        #: and it is sent again as soon as the port opens.
        self._v2_saved_source: dict[str, object] | None = None

    # -- v2 source control ------------------------------------------------ #

    def v2_set_source(
        self, mode: str, bssid: str | None = None, channel: int | None = None
    ) -> dict[str, object]:
        """Choose the v2 source now and remember it for every reconnect."""
        snapshot = self._v2.set_source(mode, bssid, channel)
        self._v2_saved_source = {
            "mode": snapshot["desired"],
            "bssid": snapshot["desired_bssid"],
            "channel": snapshot["desired_channel"],
        }
        return snapshot

    def v2_source_snapshot(self) -> dict[str, object]:
        return self._v2.source_snapshot()

    def v2_start_scan(self) -> dict[str, object]:
        return self._v2.start_scan()

    def v2_scan_snapshot(self) -> dict[str, object]:
        return self._v2.scan_snapshot()

    def v2_start_track(self, bssid: str, channel: int, count: int = 15) -> dict[str, object]:
        return self._v2.start_track(bssid, channel, count)

    def v2_track_snapshot(self) -> dict[str, object]:
        return self._v2.track_snapshot()

    def v2_poll_selected(self, bssid: str, channel: int) -> dict[str, object]:
        return self._v2.poll_selected(bssid, channel)

    def v2_pipeline_snapshot(self, selected_bssid: str | None = None) -> dict[str, object]:
        return self._v2.pipeline_snapshot(selected_bssid)

    def raw_log_snapshot(self) -> dict[str, object]:
        stats = self._parser.stats
        return {
            "lines": list(self._raw_log),
            "malformed": max(int(stats.malformed), int(self._v2.pipe_stats.get("malformed", 0))),
            "total_lines": int(stats.lines),
            "last_error": stats.last_error,
            "firmware": self._v2.firmware,
            "uptime_ms": self._v2.uptime_ms,
            "last_rssi_ms": self._v2.last_rssi_ms,
        }

    def _restore_v2_source(self) -> None:
        saved = self._v2_saved_source
        if not saved or not saved.get("mode"):
            return
        with suppress(ValueError):
            self._v2.set_source(
                str(saved["mode"]),
                None if saved.get("bssid") is None else str(saved["bssid"]),
                None if saved.get("channel") is None else int(saved["channel"]),
            )

    @property
    def active_port(self) -> str | None:
        return self._active_port

    @property
    def configured_port(self) -> str | None:
        with self._lock:
            return self._configured_port

    @property
    def baud(self) -> int:
        with self._lock:
            return self._baud

    def set_port(self, port: str | None) -> None:
        """Select a port discovered by scan_devices() without blocking."""
        with self._lock:
            if self._configured_port is None:
                self._selected_port = port

    def set_serial_settings(self, port: str | None, baud: int) -> None:
        """Update port/baud settings at runtime and trigger a clean reconnect."""
        clean_port = port.strip() if isinstance(port, str) and port.strip() else None
        with self._lock:
            changed = (clean_port != self._configured_port) or (int(baud) != self._baud)
            self._configured_port = clean_port
            self._selected_port = clean_port
            self._baud = int(baud)
            handle = self._handle
        if changed and handle is not None:
            with suppress(Exception):
                handle.close()

    def _find_rx_port(self) -> tuple[str | None, str | None]:
        """Return manual port directly, or probe all ports in parallel."""
        with self._lock:
            explicit = self._selected_port or self._configured_port
            baud = self._baud
            last_port = self._last_rx_port
        if explicit is not None:
            return explicit, None

        scan = scan_devices(baud=baud, last_rx_port=last_port, stop_event=self._stop)
        self._emit_event("scan", scan)
        selected = scan.get("selected_port")
        if selected:
            with self._lock:
                self._selected_port = str(selected)
                self._last_rx_port = str(selected)
            return str(selected), None
        rows = scan.get("ports") or []
        if any(row.get("error") == PORT_BUSY_MSG for row in rows):
            return None, PORT_BUSY_MSG
        return None, None

    def _emit_event(self, kind: str, detail: object = None) -> None:
        if self._loop is not None and self._queue is not None:
            with suppress(Exception):
                self._loop.call_soon_threadsafe(self._push_item, "event", kind, detail)

    def _reader_thread(self) -> None:
        assert self._loop is not None and self._queue is not None
        while not self._stop.is_set():
            port, probe_error = self._find_rx_port()
            if port is None:
                if probe_error:
                    self._emit_event("port_error", probe_error)
                self._stop.wait(RESCAN_INTERVAL_S if probe_error else RETRY_INTERVAL_S)
                continue

            handle = None
            with self._lock:
                baud = self._baud
            try:
                handle = open_serial(port, baud)
                self._handle = handle
                self._active_port = port
                with self._lock:
                    self._last_rx_port = port
                self.stats.connects += 1
                if self.stats.connects > 1:
                    self.stats.reconnects += 1
                LOG.info("opened %s at %d baud", port, baud)
                self._emit_event("connected", port)
                self._v2.reset()
                self._v2_buffer.clear()
                # The board may have restarted with its flash setting; ask again.
                self._restore_v2_source()
                with self._lock:
                    is_manual = self._configured_port is not None
                if not is_manual:
                    with suppress(Exception):
                        handle.write(b"?\n")
                        handle.flush()

                while not self._stop.is_set():
                    with self._lock:
                        wanted = self._selected_port or self._configured_port
                        wanted_baud = self._baud
                    if (wanted and wanted != port) or wanted_baud != baud:
                        break
                    data = handle.read(4096)
                    if data:
                        self.stats.bytes_read += len(data)
                        self._observe_v2(data)
                        self._loop.call_soon_threadsafe(self._push, port, data)
                    for command in self._v2.commands(time.monotonic()):
                        with suppress(Exception):
                            handle.write(command)
                            handle.flush()
            except (serial.SerialException, OSError) as error:
                message = PORT_BUSY_MSG if is_port_busy_error(error) else str(error)
                self.stats.errors.append(message)
                LOG.warning("serial error on %s: %s", port, message)
                if self._configured_port is None:
                    # Allow re-probing in case COM port number changed on replug.
                    with self._lock:
                        if self._selected_port == port:
                            self._selected_port = None
                self._emit_event("disconnected", message)
            finally:
                self._handle = None
                self._active_port = None
                if handle is not None:
                    with suppress(Exception):
                        handle.close()
            self._stop.wait(RETRY_INTERVAL_S)

    def _observe_v2(self, data: bytes) -> None:
        """Feed raw lines to the v2 driver; it ignores everything but ``$`` lines."""
        self._v2_buffer.extend(data)
        while b"\n" in self._v2_buffer:
            raw, _, rest = self._v2_buffer.partition(b"\n")
            self._v2_buffer = bytearray(rest)
            text = raw.decode("ascii", errors="replace").strip()
            if text:
                self._raw_log.append({"ts": time.time(), "raw": text})
            self._v2.observe(text)
        if len(self._v2_buffer) > 4096:
            del self._v2_buffer[:-512]

    def debug_snapshot(self, now: float | None = None) -> dict[str, object]:
        """Last raw lines plus malformed/ignored counts and parse rate."""
        parser = self._parser
        stamp = time.monotonic() if now is None else now
        stats = parser.stats
        parsed = int(stats.parsed)
        self._debug_window.append((stamp, parsed))
        while len(self._debug_window) > 1 and stamp - self._debug_window[0][0] > 5.0:
            self._debug_window.popleft()
        first_t, first_count = self._debug_window[0]
        span = stamp - first_t
        rate = (parsed - first_count) / span if span > 0.25 else 0.0
        recent = list(parser.recent)
        return {
            "available": True,
            "lines": [{"kind": kind, "text": text} for kind, text in recent[-20:]],
            "line_count": int(stats.lines),
            "parsed": parsed,
            "malformed": max(int(stats.malformed), int(self._v2.pipe_stats.get("malformed", 0))),
            "ignored": int(stats.ignored),
            "rate_hz": round(rate, 1),
            "last_error": stats.last_error,
        }

    def _push_item(self, msg_type: str, key: str, value: object) -> None:
        assert self._queue is not None
        try:
            self._queue.put_nowait((msg_type, key, value))
        except asyncio.QueueFull:
            self.stats.queue_overflows += 1

    def _push(self, port: str, data: bytes) -> None:
        self._push_item("data", port, data)

    async def run(
        self, on_lines, on_disconnect=None, on_scan=None, on_rx_activity=None
    ) -> None:
        """Read until stopped, calling ``on_lines(items, port)`` per chunk."""
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue(maxsize=512)
        self._thread = threading.Thread(target=self._reader_thread, name="serial", daemon=True)
        self._thread.start()

        try:
            while not self._stop.is_set():
                try:
                    msg_type, key, value = await asyncio.wait_for(self._queue.get(), timeout=0.5)
                except TimeoutError:
                    continue

                if msg_type == "event":
                    if key == "disconnected" and on_disconnect is not None:
                        self._parser.reset()
                        await on_disconnect(value)
                    elif key == "port_error" and on_disconnect is not None:
                        await on_disconnect(value)
                    elif key == "scan" and on_scan is not None and isinstance(value, dict):
                        await on_scan(value)
                    continue

                port = key
                data = value
                assert isinstance(data, bytes)
                prev_c = self._parser.stats.c_lines
                items = self._parser.feed(data)
                self.stats.parser_errors = self._parser.stats.malformed
                if self._parser.stats.c_lines > prev_c and on_rx_activity is not None:
                    await on_rx_activity(port)
                if items:
                    self.stats.lines += len(items)
                await on_lines(items, port)
        finally:
            self._stop.set()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)


__all__ = [
    "RETRY_INTERVAL_S",
    "ReaderStats",
    "SerialReader",
    "open_serial",
    "serial_kwargs",
]
