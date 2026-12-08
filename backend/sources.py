"""Signal sources: one survey uses one source and one network or link.

Every adapter turns parsed serial records into samples of the shape

    {laptop arrival time, rssi_dbm, weight, meta}

and reports its own health. Nothing here invents a signal value: a sample only
exists when a parsed line carried one.

Sources
-------
``tx_probe_router``
    ROUTER mode. ``R`` windows from the TX: the target access point's beacons as
    heard at the TX spot. Each window is one sample weighted by ``count`` — a
    window where the router was not heard carries no value and is not a sample.
``esp_now_link``
    LINK mode. ``P`` packets, unchanged from v3. One sample per packet, weight 1.
``laptop_scan``
    The laptop's own Wi-Fi scan. Lists networks and gives a stationary check; it
    cannot produce a room map because the laptop does not move.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from backend.lines import (
    ApScanLine,
    LinkSummary,
    RouterWindow,
    TxStatusLine,
)

#: Source identifiers stored per survey.
SOURCE_TX_ROUTER = "tx_probe_router"
SOURCE_ESP_NOW = "esp_now_link"
SOURCE_LAPTOP_SCAN = "laptop_scan"

SOURCE_TYPES: tuple[str, ...] = (SOURCE_TX_ROUTER, SOURCE_ESP_NOW, SOURCE_LAPTOP_SCAN)

SOURCE_LABELS: dict[str, str] = {
    SOURCE_TX_ROUTER: "Wi-Fi router signal (TX listens to the router)",
    SOURCE_ESP_NOW: "ESP32 link (TX to RX)",
    SOURCE_LAPTOP_SCAN: "Laptop Wi-Fi scan",
}

#: Sources that can produce a room map.
MAPPABLE_SOURCES: tuple[str, ...] = (SOURCE_TX_ROUTER, SOURCE_ESP_NOW)

#: Expected router window rate, Hz (one per 250 ms).
ROUTER_WINDOW_HZ = 4.0
#: A TX status line arrives at 1 Hz; 6 s of silence means it is gone.
TX_STATUS_TIMEOUT_S = 6.0
#: A window older than this means the TX relay stopped.
WINDOW_STALE_S = 1.5


@dataclass(frozen=True, slots=True)
class Sample:
    """One measurement as it reaches the map/model layer."""

    t: float  # laptop arrival time, seconds since epoch
    rssi_dbm: float
    weight: float = 1.0
    meta: dict[str, Any] = field(default_factory=dict)


class MixedSourceError(ValueError):
    """Raised when a survey is asked to mix two sources or two networks."""


def assert_compatible(existing: str | None, wanted: str) -> None:
    """One survey = one source. Refuse to mix with a clear message."""
    if existing is None or existing == wanted:
        return
    raise MixedSourceError(
        f"This survey is already mapping {SOURCE_LABELS.get(existing, existing)}. "
        f"Start a new survey to map {SOURCE_LABELS.get(wanted, wanted)} — "
        "one survey maps one source, so the colours stay comparable."
    )


@dataclass
class TxMonitor:
    """Latest ``T`` status from the TX, shared by both live adapters."""

    state: str = "UNKNOWN"
    mode: str | None = None
    channel: int | None = None
    cfg_id: int | None = None
    tx_power_qdbm: int | None = None
    link_rssi: int | None = None
    tx_id: str | None = None
    src_mac: str | None = None
    last_seen: float | None = None
    _link_history: deque[tuple[float, int]] = field(default_factory=lambda: deque(maxlen=12))

    def feed(self, line: TxStatusLine, now: float) -> None:
        self.state = line.state
        self.mode = line.mode
        self.channel = line.channel
        self.cfg_id = line.cfg_id
        self.tx_power_qdbm = line.tx_power_qdbm
        self.link_rssi = line.link_rssi
        self.tx_id = line.tx_id
        self.src_mac = line.src_mac
        self.last_seen = now
        self._link_history.append((now, line.link_rssi))

    def age_s(self, now: float) -> float | None:
        return None if self.last_seen is None else max(0.0, now - self.last_seen)

    def heard(self, now: float, timeout_s: float = TX_STATUS_TIMEOUT_S) -> bool:
        age = self.age_s(now)
        return age is not None and age <= timeout_s

    def link_trend(self) -> str:
        """``falling``, ``rising`` or ``steady`` over the last few seconds."""
        if len(self._link_history) < 4:
            return "steady"
        values = [value for _, value in self._link_history]
        head = sum(values[: len(values) // 2]) / max(1, len(values) // 2)
        tail = sum(values[len(values) // 2 :]) / max(1, len(values) - len(values) // 2)
        if tail - head <= -4:
            return "falling"
        if tail - head >= 4:
            return "rising"
        return "steady"

    def reset(self) -> None:
        self.state = "UNKNOWN"
        self.last_seen = None
        self.link_rssi = None
        self._link_history.clear()


class SourceAdapter:
    """Base class: turn parsed lines into samples and report health."""

    source_type: str = ""
    label: str = ""
    mappable: bool = True

    def feed(self, line: object, now: float) -> list[Sample]:  # pragma: no cover
        return []

    def health(self, now: float) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def reset(self) -> None:  # pragma: no cover
        pass

    def describe(self) -> dict[str, Any]:
        return {
            "source_type": self.source_type,
            "label": self.label,
            "mappable": self.mappable,
        }


class RouterProbeAdapter(SourceAdapter):
    """ROUTER mode: weighted router windows from the TX."""

    source_type = SOURCE_TX_ROUTER
    label = SOURCE_LABELS[SOURCE_TX_ROUTER]

    def __init__(self, tx: TxMonitor | None = None) -> None:
        self.tx = tx or TxMonitor()
        self.windows: list[dict[str, Any]] = []
        self.samples: list[Sample] = []
        self.zero_count = 0
        self._recent: deque[float] = deque(maxlen=24)
        self._link: deque[int] = deque(maxlen=16)
        self.bssid: str | None = None
        self.channel: int | None = None
        self.last_window: float | None = None
        self.dropped_windows = 0
        self.last_seq: int | None = None
        self.sequence_gaps = 0

    def feed(self, line: object, now: float) -> list[Sample]:
        if isinstance(line, TxStatusLine):
            self.tx.feed(line, now)
            return []
        if not isinstance(line, RouterWindow):
            return []

        self.last_window = now
        self.bssid = line.bssid
        self.channel = line.channel
        self._recent.append(now)
        self._link.append(line.link_rssi)
        if self.last_seq is not None and line.seq != self.last_seq + 1:
            self.sequence_gaps += max(0, line.seq - self.last_seq - 1)
        self.last_seq = line.seq

        window = {
            "t": now,
            "seq": line.seq,
            "mean_dbm": round(line.mean_dbm, 1),
            "min_dbm": line.min_dbm,
            "max_dbm": line.max_dbm,
            "count": line.count,
            "bssid": line.bssid,
            "channel": line.channel,
            "tx_ms": line.tx_ms,
            "rx_ms": line.rx_ms,
            "link_rssi": line.link_rssi,
            "src_mac": line.src_mac,
        }
        self.windows.append(window)
        if len(self.windows) > 4000:
            del self.windows[:1000]

        if line.count <= 0:
            self.zero_count += 1
            return []

        sample = Sample(
            t=now,
            rssi_dbm=round(line.mean_dbm, 1),
            weight=float(line.count),
            meta={
                "source_type": self.source_type,
                "seq": line.seq,
                "count": line.count,
                "min_dbm": line.min_dbm,
                "max_dbm": line.max_dbm,
                "bssid": line.bssid,
                "channel": line.channel,
                "tx_ms": line.tx_ms,
                "rx_ms": line.rx_ms,
                "link_rssi": line.link_rssi,
                "tx_mac": line.src_mac,
            },
        )
        self.samples.append(sample)
        return [sample]

    def window_rate(self, now: float) -> float:
        stamps = [t for t in self._recent if now - t <= 4.0]
        if len(stamps) < 2:
            return 0.0
        span = max(0.25, stamps[-1] - stamps[0])
        return round((len(stamps) - 1) / span, 2)

    def health(self, now: float) -> dict[str, Any]:
        rate = self.window_rate(now)
        age = None if self.last_window is None else round(max(0.0, now - self.last_window), 2)
        link = self._link[-1] if self._link else None
        state, state_label = self._state(now, rate, age)
        return {
            **self.describe(),
            "state": state,
            "state_label": state_label,
            "windows_per_s": rate,
            "expected_windows_per_s": ROUTER_WINDOW_HZ,
            "window_age_s": age,
            "windows": len(self.windows),
            "zero_count_windows": self.zero_count,
            "samples": len(self.samples),
            "sequence_gaps": self.sequence_gaps,
            "link_rssi": link,
            "link_trend": self.tx.link_trend(),
            "tx_state": self.tx.state,
            "tx_age_s": self.tx.age_s(now),
            "bssid": self.bssid,
            "channel": self.channel,
            "ok": state in ("rx_connected", "tx_locked"),
        }

    def _state(self, now: float, rate: float, age: float | None) -> tuple[str, str]:
        if not self.tx.heard(now) and self.last_window is None:
            return "rx_connected", "RX connected"
        if not self.tx.heard(now):
            return (
                "tx_missing",
                "TX not heard — switch it on and keep it near the RX",
            )
        if self.tx.state == "SEARCH":
            return "tx_searching", "TX searching"
        if age is not None and age > WINDOW_STALE_S:
            return "tx_link_lost", "TX link lost"
        if self.windows and self._all_recent_zero(now):
            return "router_not_heard", "Router not heard at this spot"
        link = self.tx.link_rssi
        suffix = f": link {link} dBm" if link is not None else ""
        return "tx_locked", f"TX locked{suffix}"

    def _all_recent_zero(self, now: float) -> bool:
        recent = [w for w in self.windows[-8:] if now - float(w["t"]) <= 3.0]
        return bool(recent) and all(int(w["count"]) <= 0 for w in recent)

    def reset(self) -> None:
        self.windows.clear()
        self.samples.clear()
        self._recent.clear()
        self._link.clear()
        self.zero_count = 0
        self.last_window = None
        self.last_seq = None
        self.sequence_gaps = 0
        self.tx.reset()


class EspNowLinkAdapter(SourceAdapter):
    """LINK mode: one sample per ``P`` packet, as v3."""

    source_type = SOURCE_ESP_NOW
    label = SOURCE_LABELS[SOURCE_ESP_NOW]

    def __init__(self, tx: TxMonitor | None = None) -> None:
        self.tx = tx or TxMonitor()
        self.samples: list[Sample] = []
        self.packets = 0
        self.expected = 0
        self.last_seq: int | None = None
        self.last_seen: float | None = None
        self._recent: deque[float] = deque(maxlen=300)

    def feed(self, line: object, now: float) -> list[Sample]:
        if isinstance(line, TxStatusLine):
            self.tx.feed(line, now)
            return []
        if not isinstance(line, LinkSummary):
            return []

        self.packets += 1
        self.last_seen = now
        self._recent.append(now)
        if self.last_seq is None:
            self.expected += 1
        elif line.seq > self.last_seq:
            step = line.seq - self.last_seq
            self.expected += step
        else:  # TX restarted, sequence wrapped
            self.expected += 1
        self.last_seq = line.seq

        sample = Sample(
            t=now,
            rssi_dbm=float(line.rssi),
            weight=1.0,
            meta={
                "source_type": self.source_type,
                "seq": line.seq,
                "tx_ms": line.tx_ms,
                "rx_ms": line.rx_ms,
                "tx_mac": line.src_mac,
            },
        )
        self.samples.append(sample)
        if len(self.samples) > 4000:
            del self.samples[:1000]
        return [sample]

    def loss_pct(self) -> float:
        if self.expected <= 0:
            return 0.0
        return round(max(0.0, 100.0 * (self.expected - self.packets) / self.expected), 2)

    def pps(self, now: float) -> float:
        stamps = [t for t in self._recent if now - t <= 2.0]
        if len(stamps) < 2:
            return 0.0
        span = max(0.25, stamps[-1] - stamps[0])
        return round((len(stamps) - 1) / span, 1)

    def health(self, now: float) -> dict[str, Any]:
        age = None if self.last_seen is None else round(max(0.0, now - self.last_seen), 2)
        lost = age is not None and age > 2.0
        if self.last_seen is None:
            state, state_label = "rx_connected", "RX connected"
        elif lost:
            state, state_label = "tx_link_lost", "TX link lost"
        else:
            link = self.tx.link_rssi
            state, state_label = "tx_locked", (
                f"TX locked: link {link} dBm" if link is not None else "TX locked"
            )
        return {
            **self.describe(),
            "state": state,
            "state_label": state_label,
            "packets": self.packets,
            "pps": self.pps(now),
            "loss_pct": self.loss_pct(),
            "packet_age_s": age,
            "samples": len(self.samples),
            "link_rssi": self.tx.link_rssi,
            "link_trend": self.tx.link_trend(),
            "tx_state": self.tx.state,
            "tx_age_s": self.tx.age_s(now),
            "ok": state == "tx_locked",
        }

    def reset(self) -> None:
        self.samples.clear()
        self.packets = 0
        self.expected = 0
        self.last_seq = None
        self.last_seen = None
        self._recent.clear()
        self.tx.reset()


class LaptopScanAdapter(SourceAdapter):
    """The laptop's scan: network list and a stationary check, never a map."""

    source_type = SOURCE_LAPTOP_SCAN
    label = SOURCE_LABELS[SOURCE_LAPTOP_SCAN]
    mappable = False

    def __init__(self) -> None:
        self.networks: dict[str, dict[str, Any]] = {}
        self.running = False
        self.started: float | None = None
        self.finished: float | None = None
        self.entries = 0

    def begin(self, now: float) -> None:
        self.running = True
        self.started = now
        self.entries = 0
        self.networks.clear()

    def finish(self, now: float) -> None:
        self.running = False
        self.finished = now

    def feed(self, line: object, now: float) -> list[Sample]:
        if not isinstance(line, ApScanLine):
            return []
        self.entries += 1
        # Dedupe by BSSID, keep the strongest.
        current = self.networks.get(line.bssid)
        if current is None or line.rssi > int(current["rssi"]):
            self.networks[line.bssid] = {
                "bssid": line.bssid,
                "ssid": line.ssid,
                "channel": line.channel,
                "rssi": line.rssi,
                "hidden": line.ssid == "",
                "t": now,
            }
        return []

    def as_list(self) -> list[dict[str, Any]]:
        return sorted(self.networks.values(), key=lambda row: -int(row["rssi"]))

    def health(self, now: float) -> dict[str, Any]:
        age = None if self.finished is None else round(max(0.0, now - self.finished), 2)
        if self.running:
            state, state_label = "scan_running", "Scan running"
        elif self.finished is None:
            state, state_label = "rx_connected", "RX connected"
        else:
            state, state_label = "scan_done", f"{self.entries} networks found"
        return {
            **self.describe(),
            "state": state,
            "state_label": state_label,
            "running": self.running,
            "entries": self.entries,
            "networks": len(self.networks),
            "scan_age_s": age,
            "ok": not self.running,
        }

    def reset(self) -> None:
        self.networks.clear()
        self.running = False
        self.started = None
        self.finished = None
        self.entries = 0


def adapter_for(source_type: str, tx: TxMonitor | None = None) -> SourceAdapter:
    if source_type == SOURCE_TX_ROUTER:
        return RouterProbeAdapter(tx)
    if source_type == SOURCE_ESP_NOW:
        return EspNowLinkAdapter(tx)
    if source_type == SOURCE_LAPTOP_SCAN:
        return LaptopScanAdapter()
    raise ValueError(f"unknown source type: {source_type}")


# --------------------------------------------------------------------------- #
# Config handshake
# --------------------------------------------------------------------------- #

ACK_TIMEOUT_S = 2.0
ACK_RETRIES = 2
TX_MATCH_TIMEOUT_S = 10.0
FIRST_WINDOW_TIMEOUT_S = 3.0


@dataclass
class ConfigSession:
    """The MODE/CH/BSSID handshake, as a pure state machine.

    Steps: ``ack`` (RX accepted the command) → ``tx`` (the TX echoed our
    ``cfg_id``) → ``window`` (first ``R`` line, ROUTER only) → ``applied``.

    ``step()`` is called on every tick; ``on_line()`` on every parsed record.
    Nothing here touches hardware, so it is fully testable with a fake clock.
    """

    commands: list[tuple[str, str]] = field(default_factory=list)
    mode: str = "ROUTER"
    cfg_id: int | None = None
    request_window: bool = True
    phase: str = "idle"
    started: float = 0.0
    attempt: int = 0
    last_reply: float = 0.0
    acknowledged: set[str] = field(default_factory=set)
    error: str | None = None
    detail: str | None = None
    fix: str | None = None
    tx_seen: bool = False
    window_seen: bool = False

    def start(
        self,
        commands: list[tuple[str, str]],
        *,
        mode: str,
        now: float,
        request_window: bool | None = None,
    ) -> list[str]:
        self.commands = list(commands)
        self.mode = mode.upper()
        self.request_window = (
            self.mode == "ROUTER" if request_window is None else bool(request_window)
        )
        self.phase = "ack" if self.commands else "tx"
        self.started = now
        self.last_reply = now
        self.attempt = 0
        self.acknowledged = set()
        self.error = None
        self.detail = None
        self.fix = None
        self.tx_seen = False
        self.window_seen = False
        self.cfg_id = None
        return [f"{name},{value}" for name, value in self.commands]

    @property
    def active(self) -> bool:
        return self.phase in ("ack", "tx", "window")

    @property
    def applied(self) -> bool:
        return self.phase == "applied"

    @property
    def failed(self) -> bool:
        return self.phase == "failed"

    def on_line(self, line: object, now: float) -> None:
        from backend.lines import AckLine, CfgRxLine, RouterWindow

        if isinstance(line, AckLine) and self.phase == "ack":
            name = line.command
            if any(name == command for command, _ in self.commands):
                self.acknowledged.add(name)
                self.last_reply = now
            if self.acknowledged >= {command for command, _ in self.commands}:
                self.phase = "tx"
                self.last_reply = now
            return

        if isinstance(line, CfgRxLine) and self.phase in ("ack", "tx"):
            # The RX's own view of the config also carries the new cfg_id.
            if self.cfg_id is None:
                self.cfg_id = line.cfg_id
            if self.phase == "ack" and self.acknowledged >= {
                command for command, _ in self.commands
            }:
                self.phase = "tx"
            return

        if isinstance(line, TxStatusLine) and self.phase == "tx":
            if self.cfg_id is None or line.cfg_id == self.cfg_id:
                self.cfg_id = line.cfg_id
                self.tx_seen = True
                if self.request_window:
                    self.phase = "window"
                    self.last_reply = now
                else:
                    self.phase = "applied"
            return

        if (
            isinstance(line, RouterWindow)
            and self.phase in ("window", "tx")
            and self.request_window
        ):
            self.window_seen = True
            self.phase = "applied"

    def step(self, now: float) -> list[str]:
        """Advance timers. Returns command lines to (re)send."""
        if not self.active:
            return []
        if self.phase == "ack":
            if now - self.last_reply >= ACK_TIMEOUT_S:
                if self.attempt < ACK_RETRIES:
                    self.attempt += 1
                    self.last_reply = now
                    return [f"{name},{value}" for name, value in self.commands]
                return self._fail(
                    "Config not acknowledged",
                    "The RX did not reply to MODE/CH/BSSID.",
                    "Check the RX USB cable and press Retry.",
                )
            return []
        if self.phase == "tx":
            if now - self.last_reply >= TX_MATCH_TIMEOUT_S:
                return self._fail(
                    "Config not acknowledged",
                    "The TX never echoed the new configuration.",
                    "Switch the TX on and keep it near the RX, then press Retry.",
                )
            return []
        if self.phase == "window":
            if now - self.last_reply >= FIRST_WINDOW_TIMEOUT_S:
                self.phase = "applied"
            return []
        return []

    def _fail(self, error: str, detail: str, fix: str) -> list[str]:
        self.phase = "failed"
        self.error = error
        self.detail = detail
        self.fix = fix
        return []

    def as_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "active": self.active,
            "applied": self.applied,
            "failed": self.failed,
            "mode": self.mode,
            "cfg_id": self.cfg_id,
            "attempt": self.attempt,
            "acknowledged": sorted(self.acknowledged),
            "tx_seen": self.tx_seen,
            "window_seen": self.window_seen,
            "error": self.error,
            "detail": self.detail,
            "fix": self.fix,
        }


__all__ = [
    "ACK_RETRIES",
    "ACK_TIMEOUT_S",
    "ConfigSession",
    "EspNowLinkAdapter",
    "FIRST_WINDOW_TIMEOUT_S",
    "LaptopScanAdapter",
    "MAPPABLE_SOURCES",
    "MixedSourceError",
    "ROUTER_WINDOW_HZ",
    "RouterProbeAdapter",
    "SOURCE_ESP_NOW",
    "SOURCE_LABELS",
    "SOURCE_LAPTOP_SCAN",
    "SOURCE_TX_ROUTER",
    "SOURCE_TYPES",
    "Sample",
    "SourceAdapter",
    "TX_MATCH_TIMEOUT_S",
    "TX_STATUS_TIMEOUT_S",
    "TxMonitor",
    "adapter_for",
    "assert_compatible",
]
