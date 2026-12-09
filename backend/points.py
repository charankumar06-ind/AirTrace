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


def iso_from_epoch(epoch_s: float) -> str:
    return (
        datetime.fromtimestamp(float(epoch_s), UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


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

    def add(self, now: float, rssi: float, src_mac: str | None = None) -> None:
        if src_mac is not None:
            if self.src_mac is None:
                self.src_mac = src_mac
            elif src_mac != self.src_mac:
                return
        elapsed = now - self.started
        if elapsed < self.discard or elapsed > self.duration + 1.0:
            return
        self.rssi.append(float(rssi))

    @property
    def elapsed_s(self) -> float:
        return max(0.0, float(self.started))

    def progress(self, now: float) -> dict[str, Any]:
        elapsed = max(0.0, now - self.started)
        samples = len(self.rssi)
        return {
            "active": True,
            "x": round(self.x, 3),
            "y": round(self.y, 3),
            "elapsed_s": round(elapsed, 2),
            "duration_s": round(self.duration, 1),
            "discard_s": round(self.discard, 1),
            "progress": round(min(1.0, elapsed / self.duration), 3) if self.duration else 0.0,
            "samples": samples,
            "median_dbm": round(float(np.median(self.rssi)), 1) if samples else None,
            "point_id": self.point_id,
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
) -> dict[str, Any]:
    """Turn a finished recording into a point dict, or a rejection with reasons."""
    samples = len(recorder.rssi)
    expected_delta = max(0, expected - recorder.started_expected)
    received_delta = max(0, received - recorder.started_received)
    loss_pct = (
        0.0
        if expected_delta == 0
        else max(0.0, min(100.0, 100.0 * (expected_delta - received_delta) / expected_delta))
    )
    duration = min(recorder.duration, max(0.0, now - recorder.started))

    reasons: list[str] = []
    if samples < min_samples:
        reasons.append(f"only {samples} samples (need {min_samples})")
    if loss_pct > max_loss_pct:
        reasons.append(f"loss {loss_pct:.0f}% is above {max_loss_pct:.0f}%")

    base = {
        "x": round(recorder.x, 3),
        "y": round(recorder.y, 3),
        "samples": samples,
        "loss_pct": round(loss_pct, 2),
        "duration_s": round(duration, 2),
        "rx_height_m": recorder.rx_height_m,
        "tx_mac": recorder.src_mac,
        "point_id": recorder.point_id,
        "flags": {
            "source_type": recorder.source_type,
            "channel": recorder.channel,
            "bssid": recorder.bssid,
            "packet_count": samples,
            "loss_pct": round(loss_pct, 2),
            "tx_status": "ok" if loss_pct <= max_loss_pct else "lossy",
            "rx_status": "ok" if samples >= min_samples else "too_few_samples",
        },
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
        "flags": flags,
    }


def polyline_distance(x: float, y: float, points: list[tuple[float, float]]) -> float:
    if not points:
        return math.inf
    return min(math.hypot(x - px, y - py) for px, py in points)
