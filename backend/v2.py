"""Command driver for the v2.0 RX sketch (``$`` protocol).

The v4 receiver talks on its own: it sends ``HELLO`` every second and router
windows four times a second. The v2.0 receiver is silent until it is asked, so
the host must drive it:

* ``STATUS`` once a second keeps the RX online and reports its source and channel.
* ``STREAM 1`` makes it send ``$RX`` lines, which the parser turns into ``P``.
* In AP mode it sends nothing by itself, so the host asks for one ``SAMPLE``
  after another; each reply becomes one ``R`` window.

The driver only produces command bytes. ``SerialReader`` writes them and feeds
the received lines back with :meth:`V2Driver.observe`.
"""

from __future__ import annotations

import contextlib

STATUS_INTERVAL_S = 1.0
SAMPLE_INTERVAL_S = 0.0
SAMPLE_TIMEOUT_S = 3.0
#: Packets per sample, and the sample timeout. Five beacons at 102.4 ms is
#: about half a second, so a window closes quickly and often.
SAMPLE_PACKETS = 10
SAMPLE_TIMEOUT_MS = 2000
#: A v2 board says nothing until asked. After this long with no line at all,
#: send one HELLO. A v4 board speaks first, so it never sees this probe.
SILENCE_PROBE_S = 2.0
#: A monotonic clock starts near zero, so "never sent" must be far in the past.
_NEVER = -1e9


class V2Driver:
    """Tracks one v2.0 board and returns the commands it needs."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.seen = False
        self.firmware: str | None = None
        self.mac: str | None = None
        self.channel: int | None = None
        self.source: str | None = None
        self._hello_sent = False
        self._first_tick: float | None = None
        self._last_status = _NEVER
        self._stream_on = False
        self._sample_id = 0
        self._sample_open = False
        self._sample_sent_at = _NEVER

    # -- input ------------------------------------------------------------ #

    def observe(self, line: str) -> None:
        """Read one raw line from the port; only ``$`` lines matter."""
        text = line.strip()
        if not text.startswith("$"):
            return
        self.seen = True
        fields = [part.strip() for part in text.split(",")]
        tag = fields[0].upper()
        if tag == "$STATUS" and len(fields) >= 6:
            self.firmware = fields[2] or self.firmware
            self.source = fields[3].upper() or self.source
            with contextlib.suppress(ValueError):
                self.channel = int(fields[4])
            self.mac = fields[5] or self.mac
        elif tag == "$ACK" and len(fields) >= 3:
            if fields[1].upper() == "STREAM":
                self._stream_on = fields[2].strip() == "1"
        elif tag == "$SAMPLE":
            # Ask for the next window at once: a gap would look like lost beacons.
            self._sample_open = False
            self._sample_sent_at = _NEVER

    # -- output ----------------------------------------------------------- #

    def commands(self, now: float) -> list[bytes]:
        """Commands to write now, in order. Empty when the board is not v2."""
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

        if self.source == "AP":
            if self._stream_on:
                self._stream_on = False
                out.append(b"STREAM 0\n")
            if self._sample_open and (now - self._sample_sent_at) > SAMPLE_TIMEOUT_S:
                self._sample_open = False
            if not self._sample_open and (now - self._sample_sent_at) >= SAMPLE_INTERVAL_S:
                self._sample_open = True
                self._sample_sent_at = now
                self._sample_id += 1
                out.append(
                    f"SAMPLE {self._sample_id} {SAMPLE_PACKETS} {SAMPLE_TIMEOUT_MS}\n".encode()
                )
        elif self.source == "ESPNOW" and not self._stream_on:
            self._stream_on = True
            out.append(b"STREAM 1\n")
        return out


__all__ = ["V2Driver"]
