"""Bench control for a v2 TX board on its own USB port.

The RX board is the measuring device; the TX is optional and only needed in
link mode. When a v2 TX is on USB it accepts ``CH``, ``RATE``, ``PWR``,
``PAUSE`` and ``RESUME`` and prints ``$TXSTAT``, so the dashboard can tune it
without the Arduino Serial Monitor.

Nothing here is required for a survey: with no TX port open, the panel says
that the readout comes from the radio only.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import deque

import serial

from backend.lines import TxStatsLine, parse_line
from backend.serial_reader import open_serial

LOG = logging.getLogger("airtrace.v2tx")

RETRY_INTERVAL_S = 2.0
#: The v2 sketches use this rate on both boards.
BAUD = 115200

CHANNEL_RANGE = (1, 14)
RATE_RANGE_MS = (20, 2000)
POWER_RANGE_DBM = (2, 20)


def validate_command(command: str) -> str:
    """Return the exact line to write, or raise ``ValueError`` with a reason."""
    parts = str(command).strip().split()
    if not parts:
        raise ValueError("Type a command: CH, RATE, PWR, PAUSE or RESUME.")
    verb = parts[0].upper()
    if verb in ("PAUSE", "RESUME") and len(parts) == 1:
        return verb
    if verb in ("CH", "RATE", "PWR") and len(parts) == 2:
        try:
            value = int(parts[1])
        except ValueError as error:
            raise ValueError(f"{verb} needs a whole number, not {parts[1]!r}.") from error
        low, high = {
            "CH": CHANNEL_RANGE,
            "RATE": RATE_RANGE_MS,
            "PWR": POWER_RANGE_DBM,
        }[verb]
        if not low <= value <= high:
            raise ValueError(f"{verb} must be between {low} and {high}.")
        return f"{verb} {value}"
    raise ValueError(
        "The transmitter accepts CH 1-14, RATE 20-2000, PWR 2-20, PAUSE or RESUME."
    )


class V2TxPort:
    """One TX serial port: reads ``$TXSTAT`` and writes bench commands."""

    def __init__(self, port: str) -> None:
        self.port = port
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._handle: serial.Serial | None = None
        self._queue: deque[str] = deque()
        self.connected = False
        self.sent_ok: int | None = None
        self.failed: int | None = None
        self.seq: int | None = None
        self.tx_ms: int | None = None
        self.last_line_at: float | None = None
        self.last_error: str | None = None
        self.last_ack: str | None = None
        self.lines: deque[str] = deque(maxlen=20)
        self.commands: deque[str] = deque(maxlen=10)

    # -- lifecycle -------------------------------------------------------- #

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="v2-tx", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            handle = self._handle
        if handle is not None:
            with contextlib.suppress(Exception):
                handle.close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        while not self._stop.is_set():
            handle = None
            try:
                handle = open_serial(self.port, BAUD)
                with self._lock:
                    self._handle = handle
                    self.connected = True
                buffer = b""
                while not self._stop.is_set():
                    data = handle.read(1024)
                    if data:
                        buffer += data
                        while b"\n" in buffer:
                            raw, _, buffer = buffer.partition(b"\n")
                            self._observe(raw.decode("ascii", errors="replace"))
                    self._flush(handle)
            except (serial.SerialException, OSError) as error:
                self.last_error = str(error)
                LOG.warning("TX port %s: %s", self.port, error)
            finally:
                with self._lock:
                    self.connected = False
                    self._handle = None
                if handle is not None:
                    with contextlib.suppress(Exception):
                        handle.close()
            self._stop.wait(RETRY_INTERVAL_S)

    def _observe(self, line: str) -> None:
        text = line.strip()
        if not text:
            return
        self.last_line_at = time.monotonic()
        self.lines.append(text[:120])
        if text.startswith("$TXSTAT"):
            with contextlib.suppress(ValueError):
                record = parse_line(text)
                if isinstance(record, TxStatsLine):
                    self.sent_ok = record.sent_ok
                    self.failed = record.failed
                    self.seq = record.seq
                    self.tx_ms = record.tx_ms
        elif text.startswith("$ACK"):
            self.last_ack = text
        elif text.startswith("$ERR"):
            self.last_error = text

    def _flush(self, handle: serial.Serial) -> None:
        with self._lock:
            pending = list(self._queue)
            self._queue.clear()
        for command in pending:
            with contextlib.suppress(Exception):
                handle.write(f"{command}\n".encode())
                handle.flush()
                self.commands.append(command)

    # -- control ---------------------------------------------------------- #

    def send(self, command: str) -> dict[str, object]:
        line = validate_command(command)
        with self._lock:
            connected = self.connected
            if connected:
                self._queue.append(line)
        if not connected:
            return {
                "sent": False,
                "reason": (
                    "The transmitter is not connected on USB. "
                    "Plug it in, or use the radio only."
                ),
                "command": line,
            }
        return {"sent": True, "command": line}

    def snapshot(self) -> dict[str, object]:
        now = time.monotonic()
        age = None if self.last_line_at is None else round(now - self.last_line_at, 1)
        with self._lock:
            connected = self.connected
            commands = list(self.commands)
        return {
            "port": self.port,
            "connected": connected,
            "age_s": age,
            "sent_ok": self.sent_ok,
            "failed": self.failed,
            "seq": self.seq,
            "tx_ms": self.tx_ms,
            "last_ack": self.last_ack,
            "last_error": self.last_error,
            "lines": list(self.lines),
            "commands": commands,
        }


__all__ = ["V2TxPort", "validate_command", "CHANNEL_RANGE", "RATE_RANGE_MS", "POWER_RANGE_DBM"]
