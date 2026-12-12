"""Free survey points: the recording window and a point's measured result.

A point is a place in the room, not a grid cell. Each recording produces one
point with the median RSSI of the raw packets received while standing there.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import numpy as np

RECORD_CHOICES: dict[str, float] = {"quick": 15.0, "standard": 30.0, "careful": 60.0}

#: A heartbeat (R, T or S) within this many seconds means the board is alive.
ALIVE_WINDOW_S = 2.0
#: One 802.11 beacon per 102.4 ms: the router-mode loss estimate uses this.
BEACON_INTERVAL_S = 0.1024
#: Default recording timeout when a target number of readings is set.
DEFAULT_WINDOW_TIMEOUT_S = 8.0


def iso_from_epoch(epoch_s: float) -> str:
    return (
        datetime.fromtimestamp(float(epoch_s), UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


# [POINT RECORDER]
# Opens a timed window when the user clicks Record on the map, discards initial
# settling samples, and computes the spot's median RSSI, std dev, and loss %.
@dataclass
class PointRecorder:
    """One active recording: discards the first seconds, then collects RSSI."""

    x: float
    y: float
    started: float
    duration: float
    discard: float
    started_expected: int = 0
    started_received: int = 0
    src_mac: str | None = None
    rx_height_m: float | None = None
    point_id: int | None = None
    previous: dict[str, Any] | None = None
    channel: int | None = None
    bssid: str | None = None
    source_type: str = "esp_now_link"
    wall_started: float = field(default_factory=time.time)
    rssi: list[float] = field(default_factory=list)
    #: Repeats wanted for this point (dense grid or Record action), optional.
    target_samples: int | None = None
    #: Hard stop for the window; never longer than ``duration``.
    timeout_s: float | None = None
    #: Link-mode sequence numbers seen inside the window (gaps give the loss).
    seqs: list[int] = field(default_factory=list)
    #: Router-mode windows and their beacon counts.
    router_windows: int = 0
    router_beacons: int = 0
    #: Beacons the receiver itself counted as lost (v2 samples only).
    router_lost: int = 0
    router_lost_known: bool = False
    #: Packets or beacons inside the windows; the honest sample count.
    window_n: int = 0
    #: Where the loss figure comes from, when the board measured it itself.
    loss_basis_hint: str | None = None
    first_at: float | None = None
    last_at: float | None = None

    @property
    def window_s(self) -> float:
        """The window closes at this many seconds, counted from ``started``."""
        if self.timeout_s is None:
            return float(self.duration)
        return max(0.0, min(float(self.duration), float(self.timeout_s)))

    def add(
        self,
        now: float,
        rssi: float,
        src_mac: str | None = None,
        *,
        seq: int | None = None,
        count: int | None = None,
        lost: int | None = None,
        basis: str | None = None,
    ) -> None:
        if src_mac is not None:
            if self.src_mac is None:
                self.src_mac = src_mac
            elif src_mac != self.src_mac:
                return
        elapsed = now - self.started
        if elapsed < self.discard or elapsed > self.window_s + 1.0:
            return
        self.rssi.append(float(rssi))
        if self.first_at is None:
            self.first_at = now
        self.last_at = now
        if seq is not None:
            self.seqs.append(int(seq))
        if count is not None:
            self.router_windows += 1
            self.router_beacons += max(0, int(count))
            self.window_n += max(0, int(count))
        if lost is not None:
            self.router_lost_known = True
            self.router_lost += max(0, int(lost))
        if basis:
            self.loss_basis_hint = basis

    @property
    def window_mode(self) -> bool:
        """True when this recording is a series of windows, not single packets."""
        return self.router_windows > 0 and not self.seqs

    @property
    def sample_count(self) -> int:
        """Packets or beacons received: the sum of the window counts."""
        return self.window_n if self.window_mode else len(self.rssi)

    @property
    def elapsed_s(self) -> float:
        return max(0.0, float(self.started))

    def progress(self, now: float) -> dict[str, Any]:
        elapsed = max(0.0, now - self.started)
        samples = self.sample_count
        window = self.window_s
        return {
            "active": True,
            "x": round(self.x, 3),
            "y": round(self.y, 3),
            "elapsed_s": round(elapsed, 2),
            "duration_s": round(window, 1),
            "discard_s": round(self.discard, 1),
            "remaining_s": round(max(0.0, window - elapsed), 1),
            "progress": round(min(1.0, elapsed / window), 3) if window else 0.0,
            "samples": samples,
            "target_samples": self.target_samples,
            "median_dbm": round(float(np.median(self.rssi)), 1) if samples else None,
            "point_id": self.point_id,
        }


def loss_accounting(
    recorder: PointRecorder,
    *,
    now: float,
    expected: int,
    received: int,
) -> dict[str, Any]:
    """Lost packets (or beacons) inside the window, and how they were counted.

    Link mode uses the gaps between ``P`` sequence numbers. A large backwards
    jump is a TX or RX reboot: the old run is closed and a new one starts, so it
    never produces a negative or huge loss. Router mode has no sequence number
    on the beacons, so the expected count is estimated from the window length at
    one beacon per 102.4 ms and marked as an estimate. If neither is available
    the link counters from the devices table are used, as in v6.
    """
    if recorder.router_windows and not recorder.seqs:
        if recorder.router_lost_known:
            # The receiver counted the beacons itself, so no estimate is needed.
            received = int(recorder.router_beacons)
            lost = int(recorder.router_lost)
            expected = received + lost
            pct = 0.0 if expected == 0 else 100.0 * lost / expected
            return {
                "mode": "router",
                "expected": expected,
                "received": received,
                "lost": lost,
                "loss_pct": round(max(0.0, min(100.0, pct)), 2),
                "estimated": False,
                "basis": recorder.loss_basis_hint or "receiver beacon count",
            }
        span = 0.0
        if recorder.first_at is not None and recorder.last_at is not None:
            span = max(0.0, float(recorder.last_at) - float(recorder.first_at))
        span = max(span, 0.25)
        expected_beacons = int(round(span / BEACON_INTERVAL_S))
        lost = max(0, expected_beacons - recorder.router_beacons)
        pct = 0.0 if expected_beacons == 0 else 100.0 * lost / expected_beacons
        return {
            "mode": "router",
            "expected": expected_beacons,
            "received": int(recorder.router_beacons),
            "lost": lost,
            "loss_pct": round(max(0.0, min(100.0, pct)), 2),
            "estimated": True,
            "basis": "estimated from 102.4 ms beacons",
        }

    if recorder.seqs:
        expected_seq = 1
        received_seq = 1
        reboots = 0
        previous = recorder.seqs[0]
        for value in recorder.seqs[1:]:
            if value == previous:
                continue  # a duplicate is a re-send, not a new packet
            if value > previous:
                expected_seq += value - previous
            else:
                reboots += 1  # TX or RX restart: close the run, start a new one
                expected_seq += 1
            previous = value
            received_seq += 1
        lost = max(0, expected_seq - received_seq)
        pct = 0.0 if expected_seq == 0 else 100.0 * lost / expected_seq
        return {
            "mode": "link",
            "expected": expected_seq,
            "received": received_seq,
            "lost": lost,
            "loss_pct": round(max(0.0, min(100.0, pct)), 2),
            "estimated": False,
            "reboots": reboots,
            "basis": "link sequence numbers",
        }

    expected_delta = max(0, expected - recorder.started_expected)
    received_delta = max(0, received - recorder.started_received)
    lost = max(0, expected_delta - received_delta)
    pct = 0.0 if expected_delta == 0 else 100.0 * lost / expected_delta
    return {
        "mode": "link",
        "expected": expected_delta,
        "received": received_delta,
        "lost": lost,
        "loss_pct": round(max(0.0, min(100.0, pct)), 2),
        "estimated": True,
        "basis": "link packet counters",
    }


def summarize(
    recorder: PointRecorder,
    *,
    now: float,
    expected: int,
    received: int,
    min_samples: int,
    max_loss_pct: float,
    unstable_std_db: float,
    rerecord_warn_db: float,
    strong_dbm: float = -60.0,
    weak_below_dbm: float = -70.0,
    alive: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Turn a finished recording into a point dict, or a rejection with reasons."""
    samples = recorder.sample_count
    value_basis = (
        "median of window means" if recorder.window_mode else "median of packets"
    )
    accounting = loss_accounting(recorder, now=now, expected=expected, received=received)
    loss_pct = float(accounting["loss_pct"])
    duration = min(recorder.window_s, max(0.0, now - recorder.started))
    alive = alive or {}
    tx_alive = None if "tx" not in alive else bool(alive.get("tx"))
    rx_alive = None if "rx" not in alive else bool(alive.get("rx"))

    reasons: list[str] = []
    if samples < min_samples:
        reasons.append(f"only {samples} samples (need {min_samples})")
    if loss_pct > max_loss_pct:
        reasons.append(f"loss {loss_pct:.0f}% is above {max_loss_pct:.0f}%")

    base = {
        "x": round(recorder.x, 3),
        "y": round(recorder.y, 3),
        "samples": samples,
        "value_basis": value_basis,
        "loss_pct": round(loss_pct, 2),
        "loss_count": int(accounting["lost"]),
        "loss_estimated": bool(accounting["estimated"]),
        "loss_basis": accounting["basis"],
        "duration_s": round(duration, 2),
        "rx_height_m": recorder.rx_height_m,
        "tx_mac": recorder.src_mac,
        "point_id": recorder.point_id,
        "source_type": recorder.source_type,
        "channel": recorder.channel,
        "bssid": recorder.bssid,
        "tx_alive": tx_alive,
        "rx_alive": rx_alive,
        "flags": {
            "source_type": recorder.source_type,
            "channel": recorder.channel,
            "bssid": recorder.bssid,
            "packet_count": samples,
            "value_basis": value_basis,
            "loss_pct": round(loss_pct, 2),
            "loss_count": int(accounting["lost"]),
            "loss_estimated": bool(accounting["estimated"]),
            "loss_basis": accounting["basis"],
            "tx_alive": tx_alive,
            "rx_alive": rx_alive,
            "tx_status": "ok" if loss_pct <= max_loss_pct else "lossy",
            "rx_status": "ok" if samples >= min_samples else "too_few_samples",
        },
    }
    if samples == 0:
        # No valid reading at all: never store a point, never invent an RSSI.
        return {
            "accepted": False,
            "no_signal": True,
            **base,
            "reasons": ["no signal"],
            "message": (
                "No signal at this spot — nothing was saved. Move a little and "
                "record again, or skip this position."
            ),
        }
    if reasons:
        return {
            "accepted": False,
            **base,
            "reasons": reasons,
            "message": "Not saved: " + "; ".join(reasons) + ". Stand still and record again.",
        }

    values = np.asarray(recorder.rssi, dtype=float)
    median = float(np.median(values))
    std = float(np.std(values))
    ts = float(recorder.wall_started + min(duration, recorder.duration))
    warnings: list[str] = []
    if std > unstable_std_db:
        warnings.append(
            f"Unstable reading (std {std:.1f} dB) — keep the receiver still and away from people."
        )

    previous = recorder.previous
    delta_db: float | None = None
    if previous is not None and previous.get("median_dbm") is not None:
        delta_db = abs(median - float(previous["median_dbm"]))
        if delta_db > rerecord_warn_db:
            warnings.append(
                f"New value differs from the previous recording by {delta_db:.1f} dB "
                f"(more than {rerecord_warn_db:.0f} dB). Check the receiver height and position."
            )

    point = {
        "accepted": True,
        **base,
        "median_dbm": round(median, 2),
        "std_db": round(std, 2),
        "mean_dbm": round(float(np.mean(values)), 2),
        "min_dbm": round(float(np.min(values)), 1),
        "max_dbm": round(float(np.max(values)), 1),
        "quality": quality_band(median, strong_dbm, weak_below_dbm),
        "flags": {
            **base["flags"],
            "quality": quality_band(median, strong_dbm, weak_below_dbm),
            "mean_dbm": round(float(np.mean(values)), 2),
            "min_dbm": round(float(np.min(values)), 1),
            "max_dbm": round(float(np.max(values)), 1),
            "std_db": round(std, 2),
        },
        "ts": ts,
        "timestamp": iso_from_epoch(ts),
        "previous_dbm": None
        if previous is None or previous.get("median_dbm") is None
        else round(float(previous["median_dbm"]), 1),
        "delta_db": None if delta_db is None else round(delta_db, 1),
        "warnings": warnings,
        "message": (
            f"Saved {median:.1f} dBm at ({recorder.x:.1f}, {recorder.y:.1f}) m."
            if delta_db is None
            else (
                f"Saved {median:.1f} dBm at ({recorder.x:.1f}, {recorder.y:.1f}) m. "
                f"Previous {float(previous['median_dbm']):.1f} dBm → new {median:.1f} dBm "
                f"(Δ {delta_db:.1f} dB)."
            )
        ),
    }
    return point


def quality_band(median_dbm: float, strong_dbm: float, weak_below_dbm: float) -> str:
    if median_dbm >= strong_dbm:
        return "strong"
    if median_dbm >= weak_below_dbm:
        return "fair"
    return "weak"


def point_payload(
    row: dict[str, Any], *, strong_dbm: float, weak_below_dbm: float
) -> dict[str, Any]:
    median = float(row["median_dbm"])
    flags_raw = row.get("flags") or []
    if isinstance(flags_raw, str):
        try:
            flags = json.loads(flags_raw)
        except json.JSONDecodeError:
            flags = []
    else:
        flags = flags_raw
    flags = flags if isinstance(flags, dict) else {}
    return {
        "id": int(row["id"]),
        "x": round(float(row["x"]), 3),
        "y": round(float(row["y"]), 3),
        "median_dbm": round(median, 2),
        "std_db": round(float(row["std_db"]), 2),
        "samples": int(row["samples"]),
        "loss_pct": round(float(row["loss_pct"]), 2),
        "rx_height_m": None
        if row.get("rx_height_m") is None
        else round(float(row["rx_height_m"]), 2),
        "tx_mac": row.get("tx_mac"),
        "timestamp": row.get("timestamp") or iso_from_epoch(float(row["ts"])),
        "note": row.get("note") or "",
        "quality": quality_band(median, strong_dbm, weak_below_dbm),
        "migrated": bool(row.get("migrated")),
        "survey_id": row.get("survey_id"),
        "source_type": row.get("source_type") or flags.get("source_type"),
        "channel": flags.get("channel"),
        "bssid": flags.get("bssid"),
        "packet_count": flags.get("packet_count", int(row["samples"])),
        "mean_dbm": flags.get("mean_dbm"),
        "min_dbm": flags.get("min_dbm"),
        "max_dbm": flags.get("max_dbm"),
        "loss_count": flags.get("loss_count"),
        "loss_estimated": bool(flags.get("loss_estimated")),
        "loss_basis": flags.get("loss_basis"),
        "value_basis": flags.get("value_basis"),
        "tx_alive": flags.get("tx_alive"),
        "rx_alive": flags.get("rx_alive"),
        "flags": flags,
    }


def polyline_distance(x: float, y: float, points: list[tuple[float, float]]) -> float:
    if not points:
        return math.inf
    return min(math.hypot(x - px, y - py) for px, py in points)
