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

import re
import threading
import time

STATUS_INTERVAL_S = 1.0
SAMPLE_INTERVAL_S = 0.0
SAMPLE_TIMEOUT_S = 4.0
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
            self._status_verified = False
            self.restarted = False
            self.boot_count = 0
            self.own_mac: str | None = None
            # Scan
            self._scan_requested = False
            self._scan_command_sent_at = _NEVER
            self._scanning = False
            self._scan_started_at: float | None = None
            self._scan_done_at: float | None = None
            self._scan_rows: list[dict[str, object]] = []
            self._scan_rejected = 0
            # Track
            self._track_requested = False
            self._track_command_sent_at = _NEVER
            self._tracking = False
            self._track_bssid: str | None = None
            self._track_channel: int | None = None
            self._track_count: int = 15
            self._track_started_at: float | None = None
            self._track_done_at: float | None = None
            self._track_samples: list[dict[str, object]] = []
            self._track_misses: list[int] = []
            self._track_error: str | None = None
            self.uptime_ms: int | None = None
            self.last_rssi_ms: int | None = None
            # Single source of truth keyed by UPPERCASE BSSID (newest always overwrites)
            self._bssid_store: dict[str, dict[str, object]] = {}
            self._seq_counter: int = 0
            self._track_supported: bool = True
            self.last_cmd: str | None = None
            self.last_cmd_at: float | None = None
            self.last_raw_line: str | None = None
            self.last_raw_at: float | None = None
            self.last_raw_bytes: int = 0
            self.last_parsed: dict[str, object] | None = None
            self.pipe_stats: dict[str, int] = {
                "lines_rx": 0,
                "parsed_ok": 0,
                "malformed": 0,
                "ignored": 0,
                "duplicates": 0,
            }

    # -- input ------------------------------------------------------------ #

    # [RX PROTOCOL INGEST]
    # Reads $-prefixed lines from the ESP32 RX: $BOOT detects resets, $STATUS verifies
    # the active mode/channel, $AP stores Wi-Fi scan results, and $RSSI/$SAMPLE carry data.
    def observe(self, line: str) -> None:
        """Read one raw line from the port; only ``$`` lines matter."""
        raw_bytes = len(line.encode("utf-8", errors="replace"))
        text = line.strip()
        if not text:
            return
        with self._lock:
            self.pipe_stats["lines_rx"] += 1
            self.last_raw_line = text
            self.last_raw_at = time.time()
            self.last_raw_bytes = raw_bytes
        if not text.startswith("$"):
            with self._lock:
                self.pipe_stats["ignored"] += 1
                if self._scanning:
                    self.pipe_stats["malformed"] += 1
                    self._scan_rejected += 1
            return
        fields = [part.strip() for part in text.split(",")]
        tag = fields[0].upper()
        with self._lock:
            self.seen = True
            if tag == "$BOOT":
                if len(fields) >= 4 and fields[1].upper() == "RX":
                    self.firmware = fields[2] or self.firmware
                    clean_own = fields[3].strip().lower().replace("-", ":")
                    if _MAC_RE.match(clean_own):
                        self.own_mac = clean_own
                self.boot_count += 1
                self.restarted = True
                self.source = None
                self.channel = None
                self._stream_on = False
                self._sample_open = False
                self._sample_sent_at = _NEVER
                self._scanning = False
                self._scan_requested = False
                self._tracking = False
                self._track_requested = False
                self._source_ack = None
                self._source_sent_at = _NEVER
                self._source_sends = 0
                self._source_resend_done = False
                self._status_verified = False
                self.source_warning = None
                self.source_error = None
                self._bssid_store.clear()
                self.last_parsed = None
            elif tag == "$STATUS" and len(fields) >= 6:
                firmware = fields[2] or self.firmware
                source = fields[3].upper() or self.source
                ch_val = _to_int(fields[4])
                mac_val = fields[5].strip().lower().replace("-", ":")
                bssid_mismatch = (
                    self.desired_source == SOURCE_AP
                    and self.desired_bssid is not None
                    and self.own_mac is not None
                    and mac_val != self.own_mac
                    and _MAC_RE.match(mac_val)
                    and mac_val != self.desired_bssid
                )
                ch_mismatch = (
                    self.desired_channel is not None
                    and ch_val is not None
                    and ch_val != self.desired_channel
                )
                src_mismatch = (
                    self.desired_source is not None
                    and bool(source)
                    and source != self.desired_source
                )
                if src_mismatch or bssid_mismatch or ch_mismatch:
                    self._status_verified = False
                    if not self._source_resend_done:
                        # The status field is the truth. Ask again once.
                        self.source_warning = (
                            f"The receiver reports source {source}, not {self.desired_source}. "
                            "Asking it to change again."
                        )
                        self._source_ack = None
                        self._source_sent_at = _NEVER
                        self._source_sends = 0
                        self._source_resend_done = True
                elif self.desired_source is not None and source == self.desired_source:
                    self._status_verified = True
                    self.restarted = False
                    self.source_warning = None
                    self.source_error = None
                self.firmware = firmware
                self.source = source
                if ch_val is not None:
                    self.channel = ch_val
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
                self._scan_rejected = 0
                self.scan_error = None
            elif tag == "$AP":
                if "," in text:
                    _, rest = text.split(",", 1)
                    parts = [p.strip() for p in rest.rsplit(",", 4)]
                    if len(parts) == 5:
                        rssi_val = _to_int(parts[2])
                        ch_val = _to_int(parts[3])
                        bssid_up = parts[1].upper()
                        valid_ap = (
                            _MAC_RE.match(bssid_up.lower())
                            and rssi_val is not None
                            and -95 <= rssi_val <= -20
                            and ch_val is not None
                            and 1 <= ch_val <= 14
                        )
                        if valid_ap:
                            self._seq_counter += 1
                            now_ts = time.time()
                            rec = {
                                "ssid": parts[0],
                                "bssid": bssid_up,
                                "rssi": rssi_val,
                                "channel": ch_val,
                                "auth": parts[4] or "unknown",
                                "security": parts[4] or "unknown",
                                "seq": self._seq_counter,
                                "rx_ts": now_ts,
                                "source": "SCAN",
                            }
                            self._scan_rows.append(rec)
                            self._bssid_store[bssid_up] = rec  # ALWAYS overwrite (never first-wins)
                            self.last_parsed = rec
                            self.pipe_stats["parsed_ok"] += 1
                        else:
                            self.pipe_stats["malformed"] += 1
                            if self._scanning:
                                self._scan_rejected += 1
                    else:
                        self.pipe_stats["malformed"] += 1
                        if self._scanning:
                            self._scan_rejected += 1
                else:
                    self.pipe_stats["malformed"] += 1
                    if self._scanning:
                        self._scan_rejected += 1
            elif tag == "$RSSI" and len(fields) == 6:
                rssi_val = _to_int(fields[2])
                ch_val = _to_int(fields[3])
                ms_val = _to_int(fields[4])
                seq_val = _to_int(fields[5])
                bssid_up = fields[1].upper()
                if (
                    _MAC_RE.match(bssid_up.lower())
                    and rssi_val is not None
                    and -95 <= rssi_val <= -20
                ):
                    self._seq_counter += 1
                    now_ts = time.time()
                    prev = self._bssid_store.get(bssid_up, {})
                    rec = {
                        "ssid": prev.get("ssid", ""),
                        "bssid": bssid_up,
                        "rssi": rssi_val,
                        "channel": ch_val,
                        "auth": prev.get("auth", ""),
                        "uptime_ms": ms_val,
                        "fw_seq": seq_val,
                        "seq": self._seq_counter,
                        "rx_ts": now_ts,
                        "source": "TRACK",
                    }
                    self._bssid_store[bssid_up] = rec  # ALWAYS overwrite
                    self._track_samples.append(rec)
                    self.last_parsed = rec
                    self.pipe_stats["parsed_ok"] += 1
                else:
                    self.pipe_stats["malformed"] += 1
            elif tag == "$MISS" and len(fields) == 2:
                seq_val = _to_int(fields[1])
                if seq_val is not None:
                    self._track_misses.append(seq_val)
            elif tag == "$TRACK_END":
                self._tracking = False
                self._track_done_at = time.monotonic()
                self._track_requested = False
            elif tag == "$STATUS_EXT" and len(fields) == 4:
                self.uptime_ms = _to_int(fields[2])
                self.last_rssi_ms = _to_int(fields[3])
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
                elif fields[1].upper() == "TRACK":
                    self._track_error = message
                    self._tracking = False
                    self._track_requested = False
                    if "unknown" in fields[2].lower():
                        self._track_supported = False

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
        elif channel is not None:
            try:
                clean_channel = int(channel)  # type: ignore[arg-type]
            except (TypeError, ValueError) as error:
                raise ValueError("The TX channel must be between 1 and 14.") from error
            if not 1 <= clean_channel <= 14:
                raise ValueError("The TX channel must be between 1 and 14.")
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
                self._status_verified = False
                self.source_error = None
                self.source_warning = None
                self._bssid_store.clear()
                self.last_parsed = None
                self._track_samples = []
                self._track_misses = []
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
                "status_verified": bool(self._status_verified),
                "restarted": bool(self.restarted),
                "boot_count": self.boot_count,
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
            self._scan_rejected = 0
            self.scan_error = None
            return {"started": True}

    def scan_snapshot(self) -> dict[str, object]:
        with self._lock:
            networks: dict[str, dict[str, object]] = {}
            for row in self._scan_rows:
                key = str(row["bssid"]).upper()
                ssid = str(row.get("ssid") or "")
                if key not in networks:
                    networks[key] = {
                        "bssid": key,
                        "ssid": ssid,
                        "hidden": not ssid,
                        "channels": [],
                        "rssi": row.get("rssi"),
                        "security": row.get("security"),
                    }
                entry = networks[key]
                entry["rssi"] = row.get("rssi")  # newest always overwrites
                if ssid:
                    entry["ssid"] = ssid
                    entry["hidden"] = False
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
                "rejected": self._scan_rejected,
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
        if self.desired_channel is not None:
            return f"CH {self.desired_channel}\nSOURCE ESPNOW\n".encode()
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

    def start_track(self, bssid: str, channel: int, count: int = 15) -> dict[str, object]:
        clean_bssid = str(bssid or "").strip().upper().replace("-", ":")
        if not _MAC_RE.match(clean_bssid.lower()):
            raise ValueError("Invalid BSSID for TRACK.")
        ch = int(channel)
        n = max(1, min(200, int(count)))
        with self._lock:
            if not self.seen:
                return {"started": False, "reason": "The receiver has not been heard yet."}
            if not self._track_supported:
                return {
                    "started": False,
                    "fallback": "scan",
                    "reason": "Firmware does not support TRACK; use SCAN fallback.",
                }
            if self._scanning or self._tracking:
                return {"started": False, "reason": "Receiver is busy scanning or tracking."}
            self._track_bssid = clean_bssid
            self._track_channel = ch
            self._track_count = n
            self._track_requested = True
            self._track_command_sent_at = _NEVER
            self._tracking = True
            self._track_started_at = time.monotonic()
            self._track_done_at = None
            self._track_samples = []
            self._track_misses = []
            self._track_error = None
            return {"started": True, "bssid": clean_bssid, "channel": ch, "count": n}

    def poll_selected(self, bssid: str, channel: int) -> dict[str, object]:
        """Targeted 1-2s live poll: prefers TRACK,<BSSID>,<ch>,3; falls back to SCAN."""
        clean_bssid = str(bssid or "").strip().upper().replace("-", ":")
        if not _MAC_RE.match(clean_bssid.lower()):
            return {"started": False, "reason": "Invalid BSSID"}
        with self._lock:
            if not self.seen:
                return {"started": False, "reason": "Receiver not heard yet."}
            if self._scanning or self._tracking:
                return {"started": False, "reason": "Busy"}
            if self._track_supported:
                return self.start_track(clean_bssid, channel, 3)
            return self.start_scan()

    def pipeline_snapshot(self, selected_bssid: str | None = None) -> dict[str, object]:
        with self._lock:
            key = str(selected_bssid or "").strip().upper().replace("-", ":")
            if key and key in self._bssid_store:
                selected_record = dict(self._bssid_store[key])
            else:
                selected_record = None
            matched = selected_record is not None
            return {
                "last_cmd": self.last_cmd,
                "last_cmd_at": self.last_cmd_at,
                "last_raw_line": self.last_raw_line,
                "last_raw_at": self.last_raw_at,
                "last_raw_bytes": self.last_raw_bytes,
                "last_parsed": dict(self.last_parsed) if self.last_parsed else None,
                "selected_bssid": key or None,
                "matched": matched,
                "selected_record": selected_record,
                "store_size": len(self._bssid_store),
                "track_supported": self._track_supported,
                "stats": {
                    **self.pipe_stats,
                    "matched_selected": 1 if matched else 0,
                },
            }

    def track_snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "tracking": bool(self._tracking),
                "bssid": self._track_bssid,
                "channel": self._track_channel,
                "target": self._track_count,
                "samples": list(self._track_samples),
                "misses": list(self._track_misses),
                "received": len(self._track_samples),
                "missed": len(self._track_misses),
                "error": self._track_error,
                "done": self._track_done_at is not None,
            }

    def _maybe_track(self, now: float, out: list[bytes]) -> None:
        if not self._track_requested:
            return
        if self._scanning and self._scan_command_sent_at != _NEVER:
            return  # single writer queue: wait for active SCAN to finish
        if self._track_command_sent_at == _NEVER:
            if self._sample_open:
                out.append(b"ABORT\n")
                self._sample_open = False
                self._sample_sent_at = _NEVER
            cmd = f"TRACK,{self._track_bssid},{self._track_channel},{self._track_count}"
            out.append(f"{cmd}\n".encode())
            self.last_cmd = cmd
            self.last_cmd_at = time.time()
            self._track_command_sent_at = now
            return
        if self._tracking and (now - self._track_command_sent_at) > 6.0:
            self._tracking = False
            self._track_requested = False
            self._track_error = "TRACK timed out after 6 s."

    def _maybe_scan(self, now: float, out: list[bytes]) -> None:
        if not self._scan_requested:
            return
        if self._tracking and self._track_command_sent_at != _NEVER:
            return  # single writer queue: wait for active TRACK to finish
        if self._scan_command_sent_at == _NEVER:
            if self._sample_open:
                out.append(b"ABORT\n")
                self._sample_open = False
                self._sample_sent_at = _NEVER
            out.append(b"SCAN\n")
            self.last_cmd = "SCAN"
            self.last_cmd_at = time.time()
            self._scan_command_sent_at = now
            return
        if self._scanning and (now - self._scan_command_sent_at) > 6.0:
            self._scanning = False
            self._scan_requested = False
            self.scan_error = (
                "The receiver did not finish the scan within 6 s. "
                "It may be busy; try again."
            )

    # [RX SCHEDULER]
    # Decides which commands to send to the RX board: polls STATUS every 1s, sends
    # SOURCE/CH on mismatch, sends ABORT before SCAN/TRACK, and requests SAMPLE windows.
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
            self._maybe_track(now, out)
            if self._scanning or self._tracking:
                # A scan/track blocks the radio: stop windows and the stream so the
                # rows are not mixed with measurement lines.
                if self._stream_on:
                    self._stream_on = False
                    out.append(b"STREAM 0\n")
                return out

            source = self.source
            if self.desired_source is not None and source != self.desired_source:
                # Wait for source switch confirmation before requesting samples or streaming.
                if self._stream_on:
                    self._stream_on = False
                    out.append(b"STREAM 0\n")
                return out
            if source == SOURCE_AP:
                if self._stream_on:
                    self._stream_on = False
                    out.append(b"STREAM 0\n")
                packets, timeout_ms = AP_SAMPLE_PACKETS, AP_SAMPLE_TIMEOUT_MS
            else:
                if (
                    source == SOURCE_ESPNOW
                    and not self._stream_on
                    and (self.desired_source is None or self.desired_source == SOURCE_ESPNOW)
                ):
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
