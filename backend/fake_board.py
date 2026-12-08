"""A fake RX board: a test fixture and the Demo signal source.

It speaks exactly the v4 serial contract (``docs/PROTOCOL.md``): ``?``,
``MODE``/``CH``/``BSSID`` with ``ACK``/``ERR``, an asynchronous ``SCAN`` with
awkward SSIDs, ``T`` status with the ``cfg_id`` echo, ``R`` router windows and
``P`` link packets.

Time is always passed in (``poll(now)``), so every test is deterministic. The
class holds no hardware and no wall clock.

Episodes let a test drive the failure states the dashboard has to show:

* ``"tx_searching"`` — the TX reports ``SEARCH`` and sends no windows
* ``"link_lost"`` — no ``T`` and no ``R``/``P`` at all
* ``"router_not_heard"`` — windows keep arriving with ``count=0``
* ``"config_not_ack"`` — ``T`` echoes a stale ``cfg_id``
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: Networks a scan reports when the caller supplies none. Deliberately awkward:
#: a duplicate SSID on two neighbouring channels, a hidden network, an SSID with
#: commas and non-ASCII text, and a weak far-away AP.
DEFAULT_NETWORKS: tuple[dict[str, Any], ...] = (
    {
        "bssid": "58:2a:bd:6f:c5:14",
        "ssid": "HomeNet",
        "channel": 6,
        "rssi": -47,
    },
    {
        "bssid": "58:2a:bd:6f:c5:15",
        "ssid": "HomeNet",
        "channel": 11,
        "rssi": -61,
    },
    {
        "bssid": "a4:2b:8c:11:03:7e",
        "ssid": "Cafe, Guest — 日本語",
        "channel": 1,
        "rssi": -73,
    },
    {
        "bssid": "de:ad:be:ef:00:01",
        "ssid": "",
        "channel": 6,
        "rssi": -82,
    },
    {
        "bssid": "00:11:22:33:44:55",
        "ssid": "FarLab",
        "channel": 13,
        "rssi": -91,
    },
)

MAX_COMMANDS_PER_POLL = 32


@dataclass
class FakeRxBoard:
    """A scripted RX board over a byte stream."""

    mac: str = "8c:94:df:6d:a2:20"
    firmware: str = "4.0.0"
    baud: int = 115200
    identifier: str = "0"
    mode: str = "ROUTER"
    channel: int = 6
    bssid: str = "58:2a:bd:6f:c5:14"
    networks: tuple[dict[str, Any], ...] = DEFAULT_NETWORKS
    tx_mac: str = "58:2a:bd:6f:c5:14"
    tx_id: str = "1"
    tx_power_qdbm: int = 60
    router_dbm: float = -61.0
    link_rssi: int = -58
    window_count: int = 18
    search_seconds: float = 1.5
    scan_seconds: float = 0.8
    episode: str | None = None
    episode_until: float | None = None

    cfg_id: int = 1
    scanning_until: float | None = None
    _scan_queue: list[str] = field(default_factory=list)
    _scan_next: float = 0.0
    _started: float | None = None
    _next_hello: float = 0.0
    _next_status: float = 0.0
    _next_window: float = 0.0
    _next_packet: float = 0.0
    _inbox: str = ""
    _out: list[str] = field(default_factory=list)
    _last_now: float = 0.0
    seq: int = 0
    window_seq: int = 0
    packet_seq: int = 0
    malformed_commands: int = 0

    # -- host -> board ---------------------------------------------------- #

    def write(self, data: bytes | str) -> None:
        text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
        self._inbox += text
        while "\n" in self._inbox:
            line, self._inbox = self._inbox.split("\n", 1)
            self._handle(line.strip().lstrip("\ufeff"))
        if "?" in self._inbox:
            self._inbox = self._inbox.replace("?", "")
            self._emit_hello()

    # -- board -> host ---------------------------------------------------- #

    def poll(self, now: float) -> bytes:
        self._last_now = now
        if self._started is None:
            self._started = now
            self._next_hello = now
            self._next_status = now
            self._next_window = now
            self._next_packet = now
            self._emit_hello()

        if self.episode_until is not None and now >= self.episode_until:
            self.episode = None
            self.episode_until = None

        if self.scanning_until is not None:
            self._drain_scan(now)
            if now >= self.scanning_until:
                self.scanning_until = None
                self._out.append("ACK,SCAN,done")

        if now >= self._next_hello:
            self._next_hello = now + 2.0
            self._emit_hello()

        linked = self.episode != "link_lost"

        # Accumulate the schedules so a long gap between polls still produces the
        # right rate, capped so a paused test cannot emit thousands of lines.
        if linked:
            emitted = 0
            while now >= self._next_status and emitted < 3:
                self._emit_status(self._next_status)
                self._next_status += 1.0
                emitted += 1

        if linked and self.mode == "ROUTER":
            emitted = 0
            while now >= self._next_window and emitted < 6:
                self._emit_window(self._next_window)
                self._next_window += 0.25
                emitted += 1

        if linked and self.mode == "LINK":
            emitted = 0
            while now >= self._next_packet and emitted < 5:
                self._emit_packet(self._next_packet)
                self._next_packet += 0.02
                emitted += 1

        return self._flush()

    def queued(self) -> list[str]:
        return list(self._out)

    def _flush(self) -> bytes:
        if not self._out:
            return b""
        text = "".join(line + "\r\n" for line in self._out)
        self._out.clear()
        return text.encode("utf-8")

    # -- command handling ------------------------------------------------- #

    def _handle(self, line: str) -> None:
        if not line:
            return
        if line == "?":
            self._emit_hello()
            return
        upper = line.upper()
        if upper.startswith("MODE,"):
            value = upper.split(",", 1)[1].strip()
            if value not in ("LINK", "ROUTER"):
                self._error("bad MODE value")
                return
            if value != self.mode:
                self.mode = value
                self._bump()
            self._out.append(f"ACK,MODE,{self.mode}")
            self._emit_cfg()
            return
        if upper.startswith("CH,"):
            raw = upper.split(",", 1)[1].strip()
            try:
                channel = int(raw)
            except ValueError:
                self._error("bad CH value")
                return
            if not 1 <= channel <= 13:
                self._error("bad CH value")
                return
            if channel != self.channel:
                self.channel = channel
                self._bump()
            self._out.append(f"ACK,CH,{self.channel}")
            self._emit_cfg()
            return
        if upper.startswith("BSSID,"):
            raw = line.split(",", 1)[1].strip()
            target = "ALL" if raw.upper() == "ALL" else raw.lower()
            if target != "ALL" and not _looks_like_mac(target):
                self._error("bad BSSID value")
                return
            if target != self.bssid:
                self.bssid = target
                self._bump()
            self._out.append(f"ACK,BSSID,{self.bssid}")
            self._emit_cfg()
            return
        if upper == "SCAN":
            if self.scanning_until is not None:
                self._error("scan running")
                return
            self._start_scan()
            return
        if upper == "STATUS":
            self._out.append(f"ACK,STATUS,{self.mode}")
            self._emit_cfg()
            return
        self.malformed_commands += 1
        self._error(f"unknown command {line[:24]}")

    def _bump(self) -> None:
        self.cfg_id = (self.cfg_id + 1) % 2**32

    def _error(self, what: str) -> None:
        self._out.append(f"ERR,RX,{what}")

    # -- emitted lines ---------------------------------------------------- #

    def _emit_hello(self) -> None:
        self._out.append(
            f"HELLO,RX,{self.identifier},{self.mac.upper()},{self.channel},{self.baud},{self.firmware}"
        )
        self._emit_cfg()

    def _emit_cfg(self) -> None:
        heard = 1 if self._tx_state() == "LOCKED" else 0
        self._out.append(
            f"CFG,RX,{self.mode},{self.channel},{self.bssid},{self.cfg_id},{heard}"
        )

    def _tx_state(self) -> str:
        if self.episode == "tx_searching":
            return "SEARCH"
        if self._started is not None and self._last_now - self._started < self.search_seconds:
            return "SEARCH"
        return "LOCKED"

    def _now_hint(self) -> float:
        return self._last_now

    def _emit_status(self, now: float) -> None:
        cfg = self.cfg_id
        if self.episode == "config_not_ack":
            cfg = (self.cfg_id - 1) % 2**32
        state = "SEARCH" if self.episode == "tx_searching" else "LOCKED"
        if self._started is not None and now - self._started < self.search_seconds:
            state = "SEARCH"
        self.seq += 1
        ms = int(now * 1000) % 2**32
        self._out.append(
            f"T,{ms},{self.tx_mac},{self.tx_id},{cfg},{self.channel},{state},"
            f"{self.mode},{self.tx_power_qdbm},{self.link_rssi}"
        )

    def _emit_window(self, now: float) -> None:
        # A searching TX sends no measurement windows at all.
        if self.episode == "tx_searching":
            return
        if self._started is not None and now - self._started < self.search_seconds:
            return
        count = 0 if self.episode == "router_not_heard" else self.window_count
        self.window_seq += 1
        mean_x10 = int(round(self.router_dbm * 10))
        # mean is tenths of a dB; min/max are whole dBm, as the TX sends them.
        ms = int(now * 1000) % 2**32
        base = int(round(self.router_dbm))
        self._out.append(
            f"R,{self.window_seq},{mean_x10},{base - 3},{base + 2},{count},"
            f"{self.bssid},{self.channel},{ms},{ms + 3},{self.link_rssi},{self.tx_mac}"
        )

    def _emit_packet(self, now: float) -> None:
        self.packet_seq += 1
        self._out.append(
            f"P,{self.packet_seq},{-self.window_count - 40},{int(now * 1000) % 2**32},"
            f"{int(now * 1000) % 2**32 + 2},{self.tx_mac}"
        )

    def _start_scan(self) -> None:
        self.scanning_until = self._now_hint() + self.scan_seconds
        self._scan_queue = [
            f"A,{net['bssid']},{net['channel']},{net['rssi']},{net['ssid']}"
            for net in self.networks
        ]
        self._scan_next = self._now_hint()
        self._out.append("ACK,SCAN,start")

    def _drain_scan(self, now: float) -> None:
        while self._scan_queue and now >= self._scan_next:
            self._out.append(self._scan_queue.pop(0))
            self._scan_next += max(0.01, self.scan_seconds / max(1, len(self.networks) + 1))

    # -- episodes --------------------------------------------------------- #

    def start_episode(self, kind: str, now: float, seconds: float) -> None:
        self.episode = kind
        self.episode_until = now + max(0.1, float(seconds))


def _looks_like_mac(value: str) -> bool:
    compact = value.replace(":", "").replace("-", "")
    return len(compact) == 12 and all(ch in "0123456789abcdef" for ch in compact.lower())


__all__ = ["DEFAULT_NETWORKS", "FakeRxBoard"]
