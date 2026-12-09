"""Serial port discovery and the ESP-NOW radio table.

The receiver is a USB serial device:
* A port is opened with ``dtr=False, rts=False`` before open where the driver
  allows, listened on for up to 6 s while sending ``?\\n`` once per second.
* Accepts ``HELLO,RX``, ``P,``, ``S,RX``, or ``C,`` as RX, and ``HELLO,TX`` or
  ``S,TX`` as TX without requiring a reply to ``?``.
* Every ``P`` line names the transmitter MAC that sent the packet. If one source
  is heard it is auto-selected; if more than one is heard the user picks the TX
  source from the selector. Unselected sources are ignored for the map.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import serial

from backend.contracts import signal_pct
from backend.lines import (
    DeviceStatsLine,
    ErrorLine,
    HelloLine,
    LinkSummary,
    TxStatsLine,
    normalise_mac,
    parse_line,
)
from backend.link_stats import LinkTracker

#: Default serial rate; config.serial.baud is authoritative at runtime.
BAUD = 115200
#: How long a probe waits per port (ESP32 reset + setup delay tolerance).
HELLO_TIMEOUT_S = 6.0
#: Heard within 2 s = ONLINE, 10 s = STALE, else LOST.
ONLINE_AFTER_S = 2.0
STALE_AFTER_S = 10.0
#: Rate and loss window (5 s per spec).
LINK_WINDOW_S = 5.0

PORT_BUSY_MSG = "Port busy — close Arduino Serial Monitor"
_SCAN_LOCK = threading.Lock()

_CHIPS: tuple[tuple[tuple[int, int], str], ...] = (
    ((0x10C4, 0xEA60), "CP210x"),
    ((0x10C4, 0xEA70), "CP2105"),
    ((0x1A86, 0x7523), "CH340"),
    ((0x1A86, 0x55D4), "CH9102"),
    ((0x1A86, 0x5523), "CH341"),
    ((0x0403, 0x6001), "FTDI"),
    ((0x0403, 0x6015), "FTDI"),
    ((0x303A, 0x1001), "ESP32-S2 native USB"),
    ((0x303A, 0x0002), "ESP32-S3 native USB"),
)


def _iso(stamp: float | None) -> str | None:
    if stamp is None:
        return None
    return (
        datetime.fromtimestamp(stamp, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def chip_name(vid: int | None, pid: int | None) -> str | None:
    if vid is None or pid is None:
        return None
    for (known_vid, known_pid), name in _CHIPS:
        if vid == known_vid and pid == known_pid:
            return name
    return None


def is_port_busy_error(error: BaseException | str) -> bool:
    text = str(error).lower()
    return any(
        token in text
        for token in (
            "access is denied",
            "resource temporarily unavailable",
            "device or resource busy",
            "busy",
            "in use",
        )
    )


def _is_access_denied_error(error: BaseException | str) -> bool:
    text = str(error).lower()
    if is_port_busy_error(text):
        return False
    return any(token in text for token in ("permission denied", "access denied", "eacces"))


def _looks_like_v1_line(text: str) -> bool:
    low = text.lower()
    if "packet | from" in low or "packet|from" in low:
        return True
    if any(
        token in low
        for token in ("airtrace v1", "airtrace-v1", "airtrace_v1", "firmware v1", "receiver v1")
    ):
        return True
    return "====" in low and "airtrace" in low and "v2" not in low


@dataclass(frozen=True)
class PortRecord:
    """One listed serial port, as the OS reports it."""

    device: str
    description: str
    hwid: str
    vid: int | None = None
    pid: int | None = None
    manufacturer: str | None = None
    product: str | None = None
    serial_number: str | None = None

    @property
    def chip(self) -> str | None:
        return chip_name(self.vid, self.pid)

    def to_dict(self) -> dict[str, Any]:
        vid_pid = (
            f"{self.vid:04x}:{self.pid:04x}"
            if self.vid is not None and self.pid is not None
            else None
        )
        return {
            "port": self.device,
            "description": self.description,
            "hwid": self.hwid,
            "vid": None if self.vid is None else f"{self.vid:04x}",
            "pid": None if self.pid is None else f"{self.pid:04x}",
            "vid_pid": vid_pid,
            "manufacturer": self.manufacturer,
            "product": self.product,
            "serial_number": self.serial_number,
            "chip": self.chip,
        }


def list_serial_ports() -> list[PortRecord]:
    try:
        from serial.tools import list_ports
    except ImportError:  # pragma: no cover - pyserial is a hard dependency
        return []

    records: list[PortRecord] = []
    for info in list_ports.comports():
        records.append(
            PortRecord(
                device=info.device,
                description=info.description or "",
                hwid=info.hwid or "",
                vid=getattr(info, "vid", None),
                pid=getattr(info, "pid", None),
                manufacturer=getattr(info, "manufacturer", None),
                product=getattr(info, "product", None),
                serial_number=getattr(info, "serial_number", None),
            )
        )
    return sorted(records, key=lambda record: record.device)


@dataclass
class ProbeResult:
    """Outcome of probing one serial port."""

    port: str
    status: str  # rx | tx | unknown | error
    hello: HelloLine | None = None
    error: str | None = None
    detail: str | None = None
    result_label: str = ""
    bytes_received: int = 0
    first_line: str | None = None

    def to_dict(self) -> dict[str, Any]:
        hello = self.hello
        label = self.result_label or {
            "rx": "RX found",
            "tx": "TX found",
            "unknown": "silent for 6 s",
            "error": "error",
        }.get(self.status, self.status)
        return {
            "port": self.port,
            "status": self.status,
            "error": self.error,
            "detail": self.detail,
            "result": label,
            "bytes_received": self.bytes_received,
            "first_line": self.first_line,
            "hello": None
            if hello is None
            else {
                "role": hello.role,
                "identifier": hello.identifier,
                "mac": hello.mac,
                "channel": hello.channel,
                "baud": hello.baud,
                "firmware": hello.firmware,
            },
        }


def _safe_preview(raw_bytes: bytes | bytearray, first_line: str | None) -> str:
    if first_line:
        return first_line[:60]
    text = bytes(raw_bytes).decode("ascii", errors="replace").replace("\r", " ").replace("\n", " ")
    cleaned = " ".join(ch for ch in text if 0x20 <= ord(ch) < 0x7F).strip()
    if cleaned:
        return cleaned[:60]
    return f"non-ASCII bytes ({len(raw_bytes)} B)"


def probe_port(
    port: str,
    timeout_s: float = HELLO_TIMEOUT_S,
    baud: int = BAUD,
    *,
    stop_event: threading.Event | None = None,
) -> ProbeResult:
    """Open ``port`` with DTR/RTS false, listen up to ``timeout_s`` s, probe with ``?\\n``.

    Does not require a reply to ``?``: accepts ``HELLO,RX``, ``P,``, ``S,RX``, or ``C,``
    as RX, and ``HELLO,TX`` or ``S,TX`` as TX. Closes the handle in ``finally``.
    """
    handle = None
    try:
        handle = serial.Serial()
        handle.port = port
        handle.baudrate = baud
        handle.timeout = 0.05
        handle.write_timeout = 0.2
        handle.dsrdtr = False
        handle.rtscts = False
        with contextlib.suppress(Exception):
            handle.dtr = False
            handle.rts = False
        handle.open()
        with contextlib.suppress(Exception):
            handle.write(b"?\n")
            handle.flush()

        started = time.monotonic()
        wait_s = max(0.2, float(timeout_s))
        deadline = started + wait_s
        next_probe = started + 1.0
        buffer = b""
        raw_seen = bytearray()
        bytes_received = 0
        first_line: str | None = None
        v1_seen = False
        v2_asked = False
        rx_evidence = False
        first_rx_at: float | None = None
        rx_hello: HelloLine | None = None
        tx_hello: HelloLine | None = None
        tx_evidence = False

        while time.monotonic() < deadline and rx_hello is None:
            if stop_event is not None and stop_event.is_set():
                break
            now = time.monotonic()
            if rx_evidence and first_rx_at is not None and (now - first_rx_at) >= 0.4:
                break
            if now >= next_probe:
                next_probe = now + 1.0
                with contextlib.suppress(Exception):
                    handle.write(b"?\n")
                    handle.flush()

            read_t = time.monotonic()
            chunk = handle.read(512)
            if not chunk:
                if (time.monotonic() - read_t) < 0.005:
                    time.sleep(0.01)
                continue

            bytes_received += len(chunk)
            if len(raw_seen) < 512:
                raw_seen.extend(chunk[: 512 - len(raw_seen)])
            buffer += chunk

            while b"\n" in buffer:
                raw, buffer = buffer.split(b"\n", 1)
                text = raw.rstrip(b"\r").decode("ascii", errors="replace").strip()
                if not text:
                    continue
                if first_line is None:
                    first_line = text[:80]
                if _looks_like_v1_line(text):
                    v1_seen = True

                # A v2.0 board answers '?' with $ERR; ask it properly once.
                if text.startswith("$") and not v2_asked:
                    v2_asked = True
                    with contextlib.suppress(Exception):
                        handle.write(b"HELLO\n")
                        handle.flush()
                if text.startswith("$BOOT,TX") or text.startswith("$TXSTAT"):
                    tx_evidence = True
                    break

                # Accept C, and S,TX lines even though LineParser ignores C, / rejects S,TX.
                if text.startswith("C,"):
                    if not rx_evidence:
                        rx_evidence = True
                        first_rx_at = time.monotonic()
                    continue
                if text.upper().startswith("S,TX,"):
                    tx_evidence = True
                    break

                try:
                    record = parse_line(text)
                except ValueError:
                    continue
                if isinstance(record, HelloLine):
                    if record.role == "RX":
                        rx_hello = record
                        rx_evidence = True
                        break
                    tx_hello = record
                    tx_evidence = True
                    break
                if isinstance(record, (LinkSummary, DeviceStatsLine)) and not rx_evidence:
                    rx_evidence = True
                    first_rx_at = time.monotonic()

            if tx_evidence and not rx_evidence:
                break

        # Handle final line if stream stopped without trailing newline before timeout.
        if buffer and first_line is None:
            tail = buffer.decode("ascii", errors="replace").strip()
            if tail:
                first_line = tail[:80]
                if _looks_like_v1_line(tail):
                    v1_seen = True

        if rx_hello is not None or rx_evidence:
            return ProbeResult(
                port=port,
                status="rx",
                hello=rx_hello,
                detail=None if rx_hello is not None else "passive stream (no HELLO yet)",
                result_label="RX found",
                bytes_received=bytes_received,
                first_line=first_line,
            )
        if tx_hello is not None or tx_evidence:
            return ProbeResult(
                port=port,
                status="tx",
                hello=tx_hello,
                detail="TX board (not RX)",
                result_label="TX found",
                bytes_received=bytes_received,
                first_line=first_line,
            )
        if bytes_received == 0:
            return ProbeResult(
                port=port,
                status="unknown",
                detail="no bytes received",
                result_label="silent for 6 s",
                bytes_received=0,
                first_line=None,
            )
        if v1_seen:
            return ProbeResult(
                port=port,
                status="unknown",
                detail="old v1 banner or PACKET | FROM lines detected",
                result_label="looks like v1 firmware",
                bytes_received=bytes_received,
                first_line=first_line,
            )
        preview = _safe_preview(raw_seen, first_line)
        return ProbeResult(
            port=port,
            status="unknown",
            detail=f"{bytes_received} B received",
            result_label=f"data but unrecognised: {preview}",
            bytes_received=bytes_received,
            first_line=first_line,
        )
    except (serial.SerialException, OSError, ValueError) as error:
        if _is_access_denied_error(error):
            return ProbeResult(
                port=port,
                status="error",
                error=str(error),
                result_label="access denied",
            )
        busy = is_port_busy_error(error)
        msg = PORT_BUSY_MSG if busy else str(error)
        label = "port busy" if busy else "error"
        return ProbeResult(port=port, status="error", error=msg, result_label=label)
    finally:
        if handle is not None:
            with contextlib.suppress(Exception):
                handle.close()


def order_ports_last_first(ports: list[PortRecord], last_rx_port: str | None) -> list[PortRecord]:
    if not last_rx_port:
        return ports
    return sorted(ports, key=lambda rec: (rec.device != last_rx_port, rec.device))


def _call_probe(
    port: str,
    timeout_s: float,
    baud: int,
    stop_event: threading.Event | None,
) -> ProbeResult:
    if stop_event is not None:
        try:
            return probe_port(port, timeout_s, baud, stop_event=stop_event)
        except TypeError:
            pass
    return probe_port(port, timeout_s, baud)


def scan_devices(
    timeout_s: float = HELLO_TIMEOUT_S,
    baud: int = BAUD,
    *,
    active_rx_port: str | None = None,
    active_rx_hello: dict[str, Any] | None = None,
    last_rx_port: str | None = None,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    """List every serial port and probe all candidate ports in parallel."""
    started = time.monotonic()
    with _SCAN_LOCK:
        ports = order_ports_last_first(list_serial_ports(), last_rx_port or active_rx_port)
        results_by_port: dict[str, ProbeResult] = {}
        to_probe: list[PortRecord] = []

        for record in ports:
            if active_rx_port and record.device == active_rx_port:
                hello_obj: HelloLine | None = None
                if isinstance(active_rx_hello, dict) and active_rx_hello.get("mac"):
                    with contextlib.suppress(TypeError, ValueError):
                        hello_obj = HelloLine(
                            role=str(active_rx_hello.get("role") or "RX"),
                            identifier=str(active_rx_hello.get("identifier") or "rx"),
                            mac=str(active_rx_hello["mac"]),
                            channel=int(active_rx_hello["channel"]),
                            baud=int(active_rx_hello.get("baud") or baud),
                            firmware=str(active_rx_hello.get("firmware") or "unknown"),
                        )
                results_by_port[record.device] = ProbeResult(
                    port=record.device,
                    status="rx",
                    detail="active RX connection",
                    result_label="RX found",
                    hello=hello_obj,
                )
            else:
                to_probe.append(record)

        if len(to_probe) == 1:
            rec = to_probe[0]
            results_by_port[rec.device] = _call_probe(rec.device, timeout_s, baud, stop_event)
        elif len(to_probe) > 1:
            with ThreadPoolExecutor(max_workers=len(to_probe)) as pool:
                futures = [
                    (rec.device, pool.submit(_call_probe, rec.device, timeout_s, baud, stop_event))
                    for rec in to_probe
                ]
                for dev, fut in futures:
                    results_by_port[dev] = fut.result()

        rows = [
            {**record.to_dict(), **results_by_port[record.device].to_dict()} for record in ports
        ]

    receivers = [row for row in rows if row["status"] == "rx"]
    transmitters = [row for row in rows if row["status"] == "tx"]
    unknown = [row for row in rows if row["status"] in ("unknown", "error")]
    selected_port = receivers[0]["port"] if receivers else None

    if not rows:
        message = "No RX found - check cable and port (no serial ports listed)."
    elif any(row.get("error") == PORT_BUSY_MSG for row in rows) and not receivers:
        message = f"No RX found - check cable and port ({PORT_BUSY_MSG})."
    elif not receivers and not transmitters:
        message = "No RX found - check cable and port."
    elif not receivers:
        message = "No RX found - check cable and port (only TX or unknown port answered)."
    else:
        message = f"RX auto-selected on {selected_port}."

    return {
        "at": _iso(time.time()),
        "baud": baud,
        "elapsed_s": round(time.monotonic() - started, 2),
        "ports": rows,
        "rx_ports": [row["port"] for row in receivers],
        "selected_port": selected_port,
        "tx_ports": [row["port"] for row in transmitters],
        "unknown_ports": [row["port"] for row in unknown],
        "message": message,
    }


# --------------------------------------------------------------------------- #
# Radio table
# --------------------------------------------------------------------------- #


@dataclass
class _Source:
    mac: str
    tx_id: str | None = None
    first_seen: float = 0.0
    last_seen: float = 0.0
    packets: int = 0
    #: True when the packets come from a v2 stream, which skips packets on
    #: purpose, so sequence gaps say nothing about loss.
    thinned: bool = False
    rssi: deque[int] = field(default_factory=lambda: deque(maxlen=400))
    tracker: LinkTracker = field(default_factory=lambda: LinkTracker(window_s=LINK_WINDOW_S))


class DeviceTable:
    """The RX identity plus one row per transmitter MAC heard on the link."""

    def __init__(self, *, simulated: bool = False) -> None:
        self.simulated = simulated
        self.rx: dict[str, Any] | None = None
        self.rx_port: str | None = None
        self.rx_hello_at: float | None = None
        self.last_line_at: float | None = None
        self.last_stats: DeviceStatsLine | None = None
        self.port_error: str | None = None
        self.sources: dict[str, _Source] = {}
        self.selected_tx: str | None = None
        self._explicit_selection: bool = False
        self.scan_result: dict[str, Any] | None = None
        self._foreign_times: deque[float] = deque(maxlen=2000)
        self.tx_usb: dict[str, Any] | None = None
        self.recent_packets: deque[dict[str, Any]] = deque(maxlen=20)
        self.recent_errors: deque[dict[str, Any]] = deque(maxlen=10)

    def restore(self, *, selected_tx: str | None) -> None:
        self.selected_tx = normalise_mac(selected_tx) if selected_tx else None
        self._explicit_selection = self.selected_tx is not None

    def select_tx(self, mac: str | None) -> str | None:
        if mac is None or mac == "":
            self.selected_tx = None
            self._explicit_selection = False
            return None
        normalised = normalise_mac(mac)
        self.selected_tx = normalised
        self._explicit_selection = True
        return normalised

    def mark_disconnected(self, error: str | None = None) -> None:
        """Called on SerialException / cable unplug so RX reflects offline immediately."""
        self.port_error = error
        self.last_line_at = None
        if self.rx is not None:
            # Keep last known channel/mac? No: if cable pulled, RX is disconnected until re-HELLO.
            self.rx = None
            self.rx_port = None
            self.rx_hello_at = None

    def set_port_error(self, error: str | None) -> None:
        self.port_error = error

    def mark_line(self, now: float) -> None:
        self.last_line_at = now
        self.port_error = None

    def observe_rx_activity(self, port: str | None, now: float) -> None:
        """Mark RX connected on ``port`` from passive ``P`` / ``S,RX`` / ``C,`` traffic."""
        self.mark_line(now)
        if self.rx is None:
            self.rx = {
                "role": "RX",
                "identifier": None,
                "mac": None,
                "channel": None,
                "baud": BAUD,
                "firmware": None,
            }
        if port is not None and port != "SIMULATED":
            self.rx_port = port

    def claim_scan(self, scan: dict[str, Any], now: float) -> None:
        """Record scan results without faking streaming data."""
        self.scan_result = scan
        if self.rx is not None:
            return
        for row in scan.get("ports", []):
            if row.get("status") != "rx":
                continue
            hello = row.get("hello")
            if isinstance(hello, dict) and hello.get("mac"):
                try:
                    self.rx = {
                        "role": hello.get("role") or "RX",
                        "identifier": hello.get("identifier"),
                        "mac": normalise_mac(str(hello.get("mac"))),
                        "channel": int(hello["channel"]),
                        "baud": int(hello.get("baud") or BAUD),
                        "firmware": hello.get("firmware"),
                    }
                    self.rx_hello_at = now
                except (TypeError, ValueError):
                    continue
            else:
                self.rx = {
                    "role": "RX",
                    "identifier": None,
                    "mac": None,
                    "channel": None,
                    "baud": BAUD,
                    "firmware": None,
                }
            self.rx_port = row.get("port")
            return

    def observe_hello(self, hello: HelloLine, now: float, port: str | None = None) -> None:
        self.mark_line(now)
        if hello.role == "TX":
            existing = self.tx_usb or {}
            self.tx_usb = {
                **existing,
                "role": "TX",
                "identifier": hello.identifier,
                "mac": hello.mac,
                "channel": hello.channel,
                "baud": hello.baud,
                "firmware": hello.firmware,
                "port": port or existing.get("port"),
                "last_seen": now,
            }
            return
        if hello.role != "RX":
            return
        self.rx = {
            "role": hello.role,
            "identifier": hello.identifier,
            "mac": hello.mac,
            "channel": hello.channel,
            "baud": hello.baud,
            "firmware": hello.firmware,
        }
        if port is not None:
            self.rx_port = port
        self.rx_hello_at = now

    def observe_stats(self, line: DeviceStatsLine, now: float) -> None:
        self.mark_line(now)
        self.last_stats = line

    def observe_tx_stats(self, line: TxStatsLine, now: float, port: str | None = None) -> None:
        self.mark_line(now)
        existing = self.tx_usb or {}
        self.tx_usb = {
            **existing,
            "port": port or existing.get("port"),
            "tx_ms": line.tx_ms,
            "sent_ok": line.sent_ok,
            "failed": line.failed,
            "seq": line.seq,
            "last_seen": now,
        }

    def observe_error(self, line: ErrorLine, now: float) -> None:
        self.mark_line(now)
        self.recent_errors.append(
            {
                "role": line.role,
                "message": line.message,
                "ts": _iso(time.time()),
            }
        )

    def observe_packet(self, line: LinkSummary, now: float) -> _Source:
        self.mark_line(now)
        mac = normalise_mac(line.src_mac)
        is_new = mac not in self.sources
        source = self._source(mac, now, line.tx_id)
        if line.tx_id and not source.tx_id:
            source.tx_id = line.tx_id
        source.packets += 1
        source.last_seen = now
        source.rssi.append(int(line.rssi))
        if line.source == "v2":
            source.thinned = True
        else:
            source.tracker.observe(line.seq, now)
        self.recent_packets.append(
            {
                "ts": _iso(time.time()),
                "seq": int(line.seq),
                "rssi": int(line.rssi),
                "pct": signal_pct(line.rssi),
                "src_mac": mac,
            }
        )

        # Auto-select when only one source is heard; keep an active selection if more appear.
        if (
            is_new
            and not self._explicit_selection
            and len(self.sources) == 1
            and self.selected_tx is None
        ):
            self.selected_tx = mac

        if not self.is_selected(mac):
            self._foreign_times.append(now)
        return source

    def _source(self, mac: str, now: float, tx_id: str | None = None) -> _Source:
        source = self.sources.get(mac)
        if source is None:
            source = _Source(mac=mac, tx_id=tx_id, first_seen=now, last_seen=now)
            self.sources[mac] = source
        return source

    def is_selected(self, mac: str | None) -> bool:
        if mac is None or self.selected_tx is None:
            return False
        return normalise_mac(mac) == self.selected_tx

    def selected_source(self) -> _Source | None:
        if self.selected_tx is None:
            return None
        return self.sources.get(self.selected_tx)

    def _status(self, source: _Source, now: float) -> str:
        age = now - source.last_seen
        if age <= ONLINE_AFTER_S:
            return "ONLINE"
        if age <= STALE_AFTER_S:
            return "STALE"
        return "LOST"

    def foreign_pps(self, now: float) -> float:
        cutoff = now - LINK_WINDOW_S
        recent = [stamp for stamp in self._foreign_times if stamp >= cutoff]
        return round(len(recent) / LINK_WINDOW_S, 1)

    def is_streaming(self, now: float) -> bool:
        if self.last_line_at is None:
            return False
        return (now - self.last_line_at) <= ONLINE_AFTER_S

    # -- hardware states -------------------------------------------------- #

    def hardware_state(self, now: float) -> dict[str, Any]:
        """Mutually exclusive hardware status (b..g in real mode, or demo)."""
        if self.simulated:
            selected = self.selected_source()
            rx = self.rx or {}
            return {
                "code": "demo",
                "title": "SIMULATED DATA - not real measurements",
                "message": "Demo mode active (simulated ESP32 serial stream).",
                "hint": "Switch back to Real hardware from the banner or Settings.",
                "ports": [],
                "rx_port": self.rx_port,
                "rx_mac": rx.get("mac"),
                "channel": rx.get("channel"),
                "tx_mac": selected.mac if selected else None,
            }

        rx = self.rx or {}
        rx_found = self.rx is not None
        scan_ports = (self.scan_result or {}).get("ports") or []

        if not rx_found:
            if not scan_ports:
                return {
                    "code": "no_ports",
                    "title": "No USB serial device found",
                    "message": (
                        "No USB serial device found. Plug in the RX ESP32 with a DATA cable. "
                        "If nothing appears, install the CP210x or CH340 driver."
                    ),
                    "hint": "Connect the RX board by USB and click Rescan.",
                    "ports": [],
                }
            has_v1 = any(
                "v1 firmware" in str(row.get("result") or "").lower() for row in scan_ports
            )
            no_hello_hint = (
                "One or more ports look like v1 firmware — flash the v4 RX sketch (115200 baud)."
                if has_v1
                else "Close the Arduino Serial Monitor; check the RX has the v4 firmware; "
                "baud 115200."
            )
            return {
                "code": "no_hello",
                "title": "Ports found, none identified as RX",
                "message": no_hello_hint,
                "hint": no_hello_hint,
                "ports": [
                    {
                        "port": row.get("port"),
                        "description": row.get("description") or "Serial port",
                        "vid_pid": row.get("vid_pid") or "—",
                        "bytes_received": row.get("bytes_received", 0),
                        "first_line": row.get("first_line"),
                        "result": (
                            row.get("result")
                            or row.get("error")
                            or row.get("detail")
                            or "silent for 6 s"
                        ),
                    }
                    for row in scan_ports
                ],
            }

        rx_port = self.rx_port or "unknown"
        rx_mac = rx.get("mac") or "—"
        rx_ch = rx.get("channel")
        rx_fw = rx.get("firmware") or "—"
        heard = [source for source in self.sources.values() if source.packets > 0]
        selected = self.selected_source()

        if selected is not None and (now - selected.last_seen) <= ONLINE_AFTER_S:
            pps = selected.tracker.pps(now)
            # A v2 stream is 5 lines/s, so its gaps are not loss and no loss can
            # be measured from it.
            loss_text = (
                "" if selected.thinned else f" · {selected.tracker.loss_pct(now):.1f}% loss"
            )
            return {
                "code": "ok",
                "title": "Hardware OK",
                "message": (
                    f"RX {rx_port} (MAC {rx_mac}, fw {rx_fw}, ch {rx_ch}) · "
                    f"TX {selected.mac} · {pps:.1f} pkt/s{loss_text}"
                ),
                "hint": None,
                "ports": scan_ports,
            }

        if selected is not None and (now - selected.last_seen) > ONLINE_AFTER_S:
            return {
                "code": "tx_stale",
                "title": "TX lost",
                "message": "TX lost. Check its power.",
                "hint": "Verify TX power and channel.",
                "ports": scan_ports,
            }

        if len(heard) > 1 and selected is None:
            return {
                "code": "select_tx",
                "title": "Select TX source",
                "message": (
                    "Multiple TX boards heard. Choose your TX MAC from the TX source dropdown."
                ),
                "hint": "Select the target TX MAC.",
                "ports": scan_ports,
            }

        foreign_seen = bool(self.last_stats and self.last_stats.foreign > 0)
        if foreign_seen and not heard:
            return {
                "code": "foreign_only",
                "title": "Foreign ESP-NOW only",
                "message": "Other ESP-NOW devices nearby; your TX is not heard.",
                "hint": f"Power your TX on channel {rx_ch if rx_ch is not None else '?'}.",
                "ports": scan_ports,
            }

        ch_label = str(rx_ch) if rx_ch is not None else "?"
        return {
            "code": "no_packets",
            "title": "RX connected, no packets",
            "message": (
                f"RX connected on {rx_port} (MAC {rx_mac}). "
                f"No packets yet. Power the TX and check both boards use channel {ch_label}."
            ),
            "hint": f"Power the TX and verify channel {ch_label}.",
            "ports": scan_ports,
        }

    def gate_reason(self, now: float) -> str | None:
        """First unmet survey gate condition in exact priority order, or ``None``."""
        if self.rx is None:
            return self.port_error or "RX not found — connect the receiver board"
        if not self.is_streaming(now):
            return "RX not streaming — no lines in the last 2 s"
        heard = [source for source in self.sources.values() if source.packets > 0]
        if not heard:
            return "No TX heard — power on the transmitter"
        selected = self.selected_source()
        if selected is None:
            return "TX source not selected — choose a MAC in Devices"
        if (now - selected.last_seen) > ONLINE_AFTER_S:
            return f"Data stale — no P line from {selected.mac} in 2 s"
        return None

    def snapshot(
        self,
        now: float,
    ) -> dict[str, Any]:
        rx = self.rx or {}
        rx_found = self.rx is not None
        streaming = self.is_streaming(now)
        if self.simulated and rx_found and streaming:
            rx_status = "SIMULATED"
        elif not rx_found:
            rx_status = "NOT FOUND"
        elif streaming:
            rx_status = "ONLINE"
        elif self.last_line_at is not None and now - self.last_line_at <= STALE_AFTER_S:
            rx_status = "STALE"
        else:
            rx_status = "LOST"

        rows: list[dict[str, Any]] = []
        for mac, source in self.sources.items():
            status = self._status(source, now)
            median = (
                round(float(sorted(source.rssi)[len(source.rssi) // 2]), 1) if source.rssi else None
            )
            last_rssi = int(source.rssi[-1]) if source.rssi else None
            rows.append(
                {
                    "mac": mac,
                    "tx_id": source.tx_id,
                    "status": status,
                    "packets": source.packets,
                    "pps": source.tracker.pps(now),
                    "loss_pct": None if source.thinned else source.tracker.loss_pct(now),
                    "rssi": last_rssi,
                    "rssi_median": median,
                    "first_seen_age_s": round(max(0.0, now - source.first_seen), 1),
                    "last_seen_age_s": round(max(0.0, now - source.last_seen), 2),
                    "selected": mac == self.selected_tx,
                    "foreign": not self.is_selected(mac),
                }
            )
        rows.sort(
            key=lambda row: (
                not row["selected"],
                row["status"] != "ONLINE",
                -(row["rssi_median"] if row["rssi_median"] is not None else -999),
            )
        )

        gate = self.gate_reason(now)
        stats = self.last_stats

        tx_usb_out = None
        if (
            self.tx_usb is not None
            and (now - float(self.tx_usb.get("last_seen", 0))) <= STALE_AFTER_S
        ):
            tx_usb_out = {k: v for k, v in self.tx_usb.items() if k != "last_seen"}
        return {
            "rx": {
                "found": rx_found,
                "role": rx.get("role"),
                "port": self.rx_port,
                "mac": rx.get("mac"),
                "identifier": rx.get("identifier"),
                "firmware": rx.get("firmware"),
                "channel": rx.get("channel"),
                "baud": rx.get("baud") if rx_found else None,
                "status": rx_status,
                "streaming": streaming,
                "hello_age_s": None
                if self.rx_hello_at is None
                else round(max(0.0, now - self.rx_hello_at), 1),
                "last_line_age_s": None
                if self.last_line_at is None
                else round(max(0.0, now - self.last_line_at), 2),
                "packets": None if stats is None else stats.packets,
                "foreign_packets": None if stats is None else stats.foreign,
                "dropped": None if stats is None else stats.queue_dropped,
                "port_error": self.port_error,
            },
            "tx_usb": tx_usb_out,
            "recent_packets": list(self.recent_packets),
            "hardware_errors": list(self.recent_errors),
            "sources": rows,
            "selected_tx": self.selected_tx,
            "foreign_pps": self.foreign_pps(now),
            "foreign_packets": sum(
                source.packets for mac, source in self.sources.items() if not self.is_selected(mac)
            ),
            "hardware": self.hardware_state(now),
            "gate_reason": gate,
            "mapping_ready": gate is None,
            "scan": self.scan_result
            or {
                "ports": [],
                "message": "no scan run yet; press Scan devices",
                "at": None,
            },
        }


__all__ = [
    "BAUD",
    "HELLO_TIMEOUT_S",
    "PORT_BUSY_MSG",
    "DeviceTable",
    "PortRecord",
    "ProbeResult",
    "chip_name",
    "is_port_busy_error",
    "list_serial_ports",
    "probe_port",
    "scan_devices",
]
