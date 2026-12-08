"""Raw serial log: every line of a survey, gzipped, with its laptop timestamp.

Kept so any survey can be replayed line for line, and so the ``C`` (CSI) lines
are preserved untouched for next semester's dataset work.

Format: one record per line,

    2026-12-08T19:45:55.123Z\tR,1024,-612,-640,-590,18,...

Tab separated: no line may contain a tab (the parser replaces control characters
on the board), and the timestamp is always the laptop's arrival time, so a
replay does not depend on either board's clock.
"""

from __future__ import annotations

import gzip
import hashlib
import threading
from datetime import UTC, datetime
from pathlib import Path


def _iso(epoch: float) -> str:
    return (
        datetime.fromtimestamp(epoch, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


class RawLogWriter:
    """Append-only gzipped log. Safe to call from the serial ingest path."""

    def __init__(self, path: Path, *, enabled: bool = True) -> None:
        self.path = Path(path)
        self.enabled = enabled
        self.lines = 0
        self.bytes = 0
        self._lock = threading.Lock()
        self._handle = None
        if self.enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Kept open for the whole survey; close() always closes it.
            self._handle = gzip.open(  # noqa: SIM115
                self.path, "at", encoding="utf-8", newline="\n"
            )

    def write(self, text: str, when: float) -> None:
        if not self.enabled or self._handle is None:
            return
        cleaned = text.replace("\t", " ").rstrip("\r\n")
        if not cleaned:
            return
        record = f"{_iso(when)}\t{cleaned}\n"
        with self._lock:
            assert self._handle is not None
            self._handle.write(record)
            self._handle.flush()
            self.lines += 1
            self.bytes += len(record.encode("utf-8"))

    def close(self) -> dict[str, object]:
        with self._lock:
            if self._handle is not None:
                self._handle.close()
                self._handle = None
        digest = ""
        size = 0
        if self.path.is_file():
            size = self.path.stat().st_size
            sha = hashlib.sha256()
            with self.path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    sha.update(chunk)
            digest = sha.hexdigest()
        return {
            "path": str(self.path),
            "sha256": digest,
            "bytes": size,
            "lines": self.lines,
        }


def read_log(path: Path) -> list[tuple[str, str]]:
    """Read a raw log back into ``(laptop_time, line)`` records."""
    rows: list[tuple[str, str]] = []
    with gzip.open(Path(path), "rt", encoding="utf-8") as handle:
        for record in handle:
            record = record.rstrip("\n")
            if not record:
                continue
            stamp, _, line = record.partition("\t")
            rows.append((stamp, line))
    return rows


__all__ = ["RawLogWriter", "read_log"]
