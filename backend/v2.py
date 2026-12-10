"""Command driver for the v2.0/v2.1 RX sketch (``$`` protocol).

The v4 receiver talks on its own: it sends ``HELLO`` every second and router
windows four times a second. The v2 receiver is silent until it is asked, so the
host must drive it:

* ``STATUS`` once a second keeps the RX online and reports its source and channel.
* ``SOURCE ESPNOW`` or ``SOURCE AP <bssid> <ch>`` chooses what the RX measures.
  The board saves it in flash, so the host sends it again after every reconnect.
* ``STREAM 1`` makes it send ``$RX`` lines for the live readout.
* ``SAMPLE <id> <n> <ms>`` measures one window. The host asks for one window
  after another, in both sources, so the window is the unit of a measurement.
* ``SCAN`` blocks the board for 2-4 s and lists every 2.4 GHz network it hears.

The driver only produces command bytes. ``SerialReader`` writes them and feeds
the received lines back with :meth:`V2Driver.observe`.
"""

from __future__ import annotations

import contextlib
import re
import threading
import time

STATUS_INTERVAL_S = 1.0
SAMPLE_INTERVAL_S = 0.0
SAMPLE_TIMEOUT_S = 3.0
#: AP mode counts beacons: five beacons at 102.4 ms is half a second.
AP_SAMPLE_PACKETS = 10
AP_SAMPLE_TIMEOUT_MS = 2000
#: Link mode counts ESP-NOW packets: 20 packets at 50 Hz is 0.4 s.
LINK_SAMPLE_PACKETS = 20
LINK_SAMPLE_TIMEOUT_MS = 3000
#: Wait this long for ``$ACK,SOURCE`` before the one retry.
SOURCE_ACK_TIMEOUT_S = 2.0
#: A v2 board says nothing until asked. After this long with no line at all,
#: send one HELLO. A v4 board speaks first, so it never sees this probe.
SILENCE_PROBE_S = 2.0
#: A scan blocks the board; give up after this long and say why.
SCAN_TIMEOUT_S = 8.0
#: A monotonic clock starts near zero, so "never sent" must be far in the past.
_NEVER = -1e9

SOURCE_ESPNOW = "ESPNOW"
SOURCE_AP = "AP"
SOURCES = (SOURCE_AP, SOURCE_ESPNOW)

_MAC_RE = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")


class V2Driver:
    """Tracks one v2 board and returns the commands it needs.

    Every method may be called from another thread than the serial thread; one
    lock protects the whole state.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.seen = False
            self.firmware: str | None = None
            self.mac: str | None = None
            self.channel: int | None = None
            self.source: str | None = None
            self.last_error: str | None = None
            self.source_warning: str | None = None
            self.source_error: str | None = None
            self.scan_error: str | None = None
            self.desired_source: str | None = None
            self.desired_bssid: str | None = None
            self.desired_channel: int | None = None
            self._hello_sent = False
            self._first_tick: float | None = None
            self._last_status = _NEVER
            self._stream_on = False
            self._sample_id = 0
            self._sample_open = False
            self._sample_sent_at = _NEVER
            # Source handshake
            self._source_sent_at = _NEVER
            self._source_sends = 0
            self._source_ack: str | None = None
            self._source_resend_done = False
            # Scan
            self._scan_requested = False
            self._scan_command_sent_at = _NEVER
            self._scanning = False
            self._scan_started_at: float | None = None
            self._scan_done_at: float | None = None
            self._scan_rows: list[dict[str, object]] = []

    # -- input ------------------------------------------------------------ #

    def observe(self, line: str) -> None:
        """Read one raw line from the port; only ``$`` lines matter."""
        text = line.strip()
        if not text.startswith("$"):
            return
        fields = [part.strip() for part in text.split(",")]
        tag = fields[0].upper()
        with self._lock:
            self.seen = True
            if tag == "$STATUS" and len(fields) >= 6:
                firmware = fields[2] or self.firmware
                source = fields[3].upper() or self.source
                if (
                    self.desired_source is not None
                    and source
                    and source != self.desired_source
                    and not self._source_resend_done
                ):
                    # The status field is the truth. Ask again once.
                    self.source_warning = (
                        f"The receiver reports source {source}, not {self.desired_source}. "
                        "Asking it to change again."
                    )
                    self._source_ack = None
                    self._source_sent_at = _NEVER
                    self._source_sends = 0
                    self._source_resend_done = True
                self.firmware = firmware
                self.source = source
                with contextlib.suppress(ValueError):
                    self.channel = int(fields[4])
                self.mac = fields[5] or self.mac
            elif tag == "$ACK" and len(fields) >= 3:
                command = fields[1].upper()
                value = fields[2]
                if command == "SOURCE":
                    self._source_ack = value.upper()
                    if self.desired_source and self._source_ack == self.desired_source:
                        self.source_error = None
                    elif self.desired_source and self._source_ack != self.desired_source:
                        self.source_error = (
                            f"The receiver acknowledged {value}, not {self.desired_source}."
                        )
                elif command == "STREAM":
                    self._stream_on = value.strip() == "1"
                elif command == "SCAN":
                    self._scanning = value.strip().lower() not in ("done", "end")
            elif tag == "$SCAN_BEGIN":
                self._scanning = True
                self._scan_started_at = time.monotonic()
                self._scan_done_at = None
                self._scan_rows = []
                self.scan_error = None
            elif tag == "$AP":
                if len(fields) >= 6:
                    self._scan_rows.append(
                        {
                            "ssid": fields[1],
                            "bssid": fields[2].lower(),
                            "rssi": _to_int(fields[3]),
                            "channel": _to_int(fields[4]),
                            "security": fields[5] or "unknown",
                        }
                    )
            elif tag == "$SCAN_END":
                self._scanning = False
                self._scan_done_at = time.monotonic()
                self._scan_requested = False
            elif tag == "$SAMPLE":
                # Ask for the next window at once: a gap would look like loss.
                self._sample_open = False
                self._sample_sent_at = _NEVER
            elif tag == "$ERR" and len(fields) >= 3:
                message = f"{fields[1]}: {fields[2]}"
                self.last_error = message
                if fields[1].upper() == "SOURCE":
                    self.source_error = message
                elif fields[1].upper() == "SCAN":
                    self.scan_error = message
                    self._scanning = False
                    self._scan_requested = False

    # -- source control --------------------------------------------------- #

    def set_source(
        self, mode: str, bssid: str | None = None, channel: int | None = None
    ) -> dict[str, object]:
        """Ask the board to use ``SOURCE ESPNOW`` or ``SOURCE AP <bssid> <ch>``."""
        wanted = str(mode).strip().upper()
        if wanted not in SOURCES:
            raise ValueError("Source must be ESPNOW or AP.")
        clean_bssid: str | None = None
        clean_channel: int | None = None
        if wanted == SOURCE_AP:
            clean_bssid = str(bssid or "").strip().lower().replace("-", ":")
            if not _MAC_RE.match(clean_bssid):
                raise ValueError("Choose a router BSSID (twelve hex digits) for AP mode.")
            try:
                clean_channel = int(channel)  # type: ignore[arg-type]
            except (TypeError, ValueError) as error:
                raise ValueError("Choose the router channel (1-14) for AP mode.") from error
            if not 1 <= clean_channel <= 14:
                raise ValueError("The router channel must be between 1 and 14.")
        with self._lock:
            changed = (
                wanted != self.desired_source
                or clean_bssid != self.desired_bssid
                or clean_channel != self.desired_channel
            )
            self.desired_source = wanted
            self.desired_bssid = clean_bssid
            self.desired_channel = clean_channel
            if changed:
                self._source_sent_at = _NEVER
                self._source_sends = 0
                self._source_ack = None
                self._source_resend_done = False
                self.source_error = None
                self.source_warning = None
            return self.source_snapshot()

    def source_snapshot(self) -> dict[str, object]:
        with self._lock:
            confirmed = (
                self.desired_source is not None and self._source_ack == self.desired_source
            )
            return {
                "desired": self.desired_source,
                "desired_bssid": self.desired_bssid,
                "desired_channel": self.desired_channel,
                "reported": self.source,
                "channel": self.channel,
                "confirmed": confirmed,
                "warning": self.source_warning,
                "error": self.source_error,
                "last_error": self.last_error,
            }

    # -- scan ------------------------------------------------------------- #

    def start_scan(self) -> dict[str, object]:
        """Ask the board for ``SCAN``; the rows arrive over 2-4 s."""
        with self._lock:
            if not self.seen:
                return {
                    "started": False,
                    "reason": "The receiver has not been heard yet. Wait for it, then scan again.",
                }
            if self._scanning:
                return {"started": False, "reason": "A scan is already running."}
            self._scan_requested = True
            self._scan_command_sent_at = _NEVER
            self._scanning = True
            self._scan_started_at = time.monotonic()
            self._scan_done_at = None
            self._scan_rows = []
            self.scan_error = None
            return {"started": True}

    def scan_snapshot(self) -> dict[str, object]:
        with self._lock:
            networks: dict[str, dict[str, object]] = {}
            for row in self._scan_rows:
                key = str(row["bssid"])
                ssid = str(row.get("ssid") or "")
                entry = networks.setdefault(
                    key,
                    {
                        "bssid": key,
                        "ssid": ssid,
                        "hidden": not ssid,
                        "channels": [],
                        "rssi": row.get("rssi"),
                        "security": row.get("security"),
                    },
                )
                channel = row.get("channel")
                if channel is not None and channel not in entry["channels"]:
                    entry["channels"].append(channel)
            rows = sorted(
                networks.values(), key=lambda item: int(item["rssi"] or -999), reverse=True
            )
            elapsed = None
            if self._scan_started_at is not None:
                end = self._scan_done_at or time.monotonic()
                elapsed = round(end - self._scan_started_at, 1)
            return {
                "scanning": bool(self._scanning),
                "rows": rows,
                "networks": len(rows),
                "elapsed_s": elapsed,
                "error": self.scan_error,
                "done": self._scan_done_at is not None,
            }

    # -- output ----------------------------------------------------------- #

    def _source_line(self) -> bytes:
        assert self.desired_source is not None
        if self.desired_source == SOURCE_AP:
            return (
                f"SOURCE AP {self.desired_bssid} {self.desired_channel}\n".encode()
            )
        return b"SOURCE ESPNOW\n"

    def _maybe_source(self, now: float, out: list[bytes]) -> None:
        desired = self.desired_source
        if desired is None:
            return
        if self._source_ack == desired and self.source == desired:
            return
        if self._source_ack == desired and self.source != desired:
            return  # the status warning above already queued one re-send
        if self._source_sent_at == _NEVER or (now - self._source_sent_at) >= SOURCE_ACK_TIMEOUT_S:
            if self._source_sends < 2:
                out.append(self._source_line())
                self._source_sends += 1
                self._source_sent_at = now
            elif self.source_error is None:
                self.source_error = (
                    "The receiver did not answer SOURCE with $ACK,SOURCE within 4 s. "
                    "Check the board and try again."
                )

    def _maybe_scan(self, now: float, out: list[bytes]) -> None:
        if not self._scan_requested:
            return
        if self._scan_command_sent_at == _NEVER:
            out.append(b"SCAN\n")
            self._scan_command_sent_at = now
            return
        if self._scanning and (now - self._scan_command_sent_at) > SCAN_TIMEOUT_S:
            self._scanning = False
            self._scan_requested = False
            self.scan_error = (
                "The receiver did not finish the scan within 8 s. "
                "It may be busy; try again."
            )

    def commands(self, now: float) -> list[bytes]:
        """Commands to write now, in order. Empty when the board is not v2."""
        with self._lock:
            if not self.seen:
                if self._first_tick is None:
                    self._first_tick = now
                if (now - self._first_tick) >= SILENCE_PROBE_S and not self._hello_sent:
                    self._hello_sent = True
                    return [b"HELLO\n"]
                return []
            out: list[bytes] = []
            if not self._hello_sent:
                self._hello_sent = True
                out.append(b"HELLO\n")
            if (now - self._last_status) >= STATUS_INTERVAL_S:
                self._last_status = now
                out.append(b"STATUS\n")

            self._maybe_source(now, out)
            self._maybe_scan(now, out)
            if self._scanning:
                # A scan blocks the radio: stop windows and the stream so the
                # rows are not mixed with measurement lines.
                if self._stream_on:
                    self._stream_on = False
                    out.append(b"STREAM 0\n")
                return out

            source = self.source
            if source == SOURCE_AP:
                if self._stream_on:
                    self._stream_on = False
                    out.append(b"STREAM 0\n")
                packets, timeout_ms = AP_SAMPLE_PACKETS, AP_SAMPLE_TIMEOUT_MS
            else:
                if source == SOURCE_ESPNOW and not self._stream_on:
                    self._stream_on = True
                    out.append(b"STREAM 1\n")
                packets, timeout_ms = LINK_SAMPLE_PACKETS, LINK_SAMPLE_TIMEOUT_MS

            if self._sample_open and (now - self._sample_sent_at) > SAMPLE_TIMEOUT_S:
                self._sample_open = False
            if not self._sample_open and (now - self._sample_sent_at) >= SAMPLE_INTERVAL_S:
                self._sample_open = True
                self._sample_sent_at = now
                self._sample_id += 1
                out.append(
                    f"SAMPLE {self._sample_id} {packets} {timeout_ms}\n".encode()
                )
            return out


def _to_int(value: str) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


__all__ = [
    "SOURCE_AP",
    "SOURCE_ESPNOW",
    "V2Driver",
    "AP_SAMPLE_PACKETS",
    "AP_SAMPLE_TIMEOUT_MS",
    "LINK_SAMPLE_PACKETS",
    "LINK_SAMPLE_TIMEOUT_MS",
    "SOURCE_ACK_TIMEOUT_S",
]
