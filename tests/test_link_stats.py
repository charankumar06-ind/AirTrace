"""Link statistics must come from sequence numbers, never from two clocks."""

from __future__ import annotations

from backend.link_stats import LinkTracker


def test_contiguous_sequence_has_no_loss() -> None:
    tracker = LinkTracker(window_s=2.0)
    for index in range(101):
        tracker.observe(index, now=index * 0.02)
    assert tracker.loss_pct() == 0.0
    assert tracker.reboots == 0


def test_gap_counts_as_loss() -> None:
    tracker = LinkTracker(window_s=2.0)
    for seq in (0, 1, 2, 5, 6, 7, 8, 9):
        tracker.observe(seq, now=0.0)
    # 0..9 expected = 10, received 8, so 2 missing = 20 %.
    assert tracker.loss_pct() == 20.0


def test_tx_reboot_is_not_massive_loss() -> None:
    tracker = LinkTracker(window_s=2.0)
    for seq in range(0, 500):
        tracker.observe(seq, now=seq * 0.02)
    assert tracker.loss_pct() == 0.0

    # The TX board reboots: sequence restarts at 1.
    tracker.observe(1, now=10.0)
    assert tracker.reboots == 1
    assert tracker.loss_pct() == 0.0

    tracker.observe(2, now=10.02)
    assert tracker.loss_pct() == 0.0


def test_reordered_frame_does_not_count_as_loss() -> None:
    tracker = LinkTracker(window_s=2.0)
    for seq in (10, 11, 13, 12, 14):
        tracker.observe(seq, now=0.0)
    # Backwards jumps under the reboot threshold are treated as reordering.
    assert tracker.reboots == 0
    assert tracker.loss_pct() == 0.0


def test_pps_uses_the_receive_clock_only() -> None:
    tracker = LinkTracker(window_s=1.0)
    # 50 frames over one second of arrival time -> 50 pps.
    for index in range(51):
        tracker.observe(index, now=index * 0.02)
    assert 45.0 <= tracker.pps(now=1.0) <= 55.0


def test_snapshot_reports_counters() -> None:
    tracker = LinkTracker(window_s=1.0)
    tracker.observe(0, now=0.0)
    tracker.observe(1, now=0.02)
    snapshot = tracker.snapshot(now=0.02)
    assert snapshot.received == 2
    assert snapshot.expected == 2
    assert snapshot.reboots == 0


def test_seq_rollover_resets_without_loss() -> None:
    tracker = LinkTracker(window_s=2.0)
    for seq in (65533, 65534, 65535):
        tracker.observe(seq, now=0.02)
    assert tracker.loss_pct() == 0.0
    tracker.observe(0, now=0.04)
    tracker.observe(1, now=0.06)
    assert tracker.reboots == 1
    assert tracker.loss_pct() == 0.0
