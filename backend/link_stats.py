"""Link statistics from sequence numbers over a sliding 5 s window.

Two ESP32 boards have independent clocks, so ``tx_ms`` and ``rx_ms`` are never
subtracted. Loss comes from sequence-number gaps over the 5 s window, and a
decreasing sequence number (TX reboot) resets that source's loss counters.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

#: A backwards jump larger than this (or seq == 0) is a TX reboot, not reordering.
REBOOT_JUMP = 4
#: How many recent sequence numbers are remembered for duplicate/late detection.
RECENT_LIMIT = 4096


@dataclass(frozen=True)
class LinkSnapshot:
    pps: float
    loss_pct: float
    reboots: int
    received: int
    expected: int


class LinkTracker:
    """Windowed pps and loss with TX reboot awareness."""

    def __init__(self, window_s: float = 5.0) -> None:
        self._window_s = window_s
        self._samples: deque[tuple[float, int]] = deque(maxlen=20000)
        self._recent: set[int] = set()
        self._recent_order: deque[int] = deque()
        self._missing_seqs: set[int] = set()
        self._max_seq: int | None = None
        self._received = 0
        self._missing = 0
        self.reboots = 0

    def _remember(self, seq: int) -> None:
        self._recent.add(seq)
        self._recent_order.append(seq)
        if len(self._recent_order) > RECENT_LIMIT:
            self._recent.discard(self._recent_order.popleft())

    def _restart(self, seq: int, now: float) -> None:
        self._recent.clear()
        self._recent_order.clear()
        self._missing_seqs.clear()
        self._samples.clear()
        self._samples.append((now, seq))
        self._max_seq = seq
        self._received = 1
        self._missing = 0
        self._remember(seq)

    def observe(self, seq: int, now: float) -> None:
        """Record one received frame using computer arrival time ``now``."""
        if self._max_seq is None:
            self._restart(seq, now)
            return

        rebooted = seq == 0 or (self._max_seq - seq) > REBOOT_JUMP or seq in self._recent
        if rebooted and seq < self._max_seq and seq not in self._missing_seqs:
            # TX rebooted: reset this source's loss counters instead of booking loss.
            self.reboots += 1
            self._restart(seq, now)
            return

        if seq in self._recent:
            return  # duplicate delivery

        self._samples.append((now, seq))
        if seq > self._max_seq:
            gap = seq - self._max_seq - 1
            if gap > 0:
                self._missing += gap
                if gap <= 1024:
                    for skipped in range(self._max_seq + 1, seq):
                        self._missing_seqs.add(skipped)
            self._max_seq = seq
        else:
            # Late arrival fills a hole that was counted as missing.
            self._missing_seqs.discard(seq)
            if self._missing > 0:
                self._missing -= 1
        self._received += 1
        self._remember(seq)

    def _prune(self, now: float) -> None:
        cutoff = now - self._window_s
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()

    def pps(self, now: float) -> float:
        self._prune(now)
        if len(self._samples) < 2:
            return 0.0
        span = min(self._window_s, now - self._samples[0][0])
        if span <= 0:
            return 0.0
        return round(len(self._samples) / span, 1)

    def loss_pct(self, now: float | None = None) -> float:
        """Percentage of frames missing from sequence gaps over the 5 s window."""
        if now is not None:
            self._prune(now)
        if not self._samples:
            expected = self._missing + self._received
            if expected <= 0:
                return 0.0
            return round(100.0 * self._missing / expected, 2)

        seqs = [seq for _, seq in self._samples]
        min_seq = min(seqs)
        max_seq = max(seqs)
        expected = max_seq - min_seq + 1
        if expected <= 0:
            return 0.0
        unique_received = len(set(seqs))
        missing = max(0, expected - unique_received)
        return round(100.0 * missing / expected, 2)

    def snapshot(self, now: float) -> LinkSnapshot:
        return LinkSnapshot(
            pps=self.pps(now),
            loss_pct=self.loss_pct(now),
            reboots=self.reboots,
            received=self._received,
            expected=self._missing + self._received,
        )

    def reset(self) -> None:
        self._samples.clear()
        self._recent.clear()
        self._recent_order.clear()
        self._missing_seqs.clear()
        self._max_seq = None
        self._received = 0
        self._missing = 0
