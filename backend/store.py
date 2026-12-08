"""SQLite persistence for samples, survey cells, analysis and settings.

One connection, one lock, WAL mode: the FastAPI loop, the serial thread and the
export endpoints all touch this store safely.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from backend.points import iso_from_epoch

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    source TEXT NOT NULL,
    seq INTEGER,
    rssi INTEGER,
    tx_ms INTEGER,
    rx_ms INTEGER,
    src_mac TEXT
);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);

CREATE TABLE IF NOT EXISTS cell_measurements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    source TEXT NOT NULL,
    room_w REAL NOT NULL,
    room_d REAL NOT NULL,
    grid_m REAL NOT NULL,
    cell_index INTEGER NOT NULL,
    row INTEGER NOT NULL,
    col INTEGER NOT NULL,
    x REAL NOT NULL,
    y REAL NOT NULL,
    pos_source TEXT NOT NULL DEFAULT 'grid',
    rssi_median REAL NOT NULL,
    rssi_std REAL NOT NULL,
    csi_var REAL NOT NULL DEFAULT 0.0,
    samples INTEGER NOT NULL,
    loss_pct REAL NOT NULL,
    duration_s REAL NOT NULL,
    src_mac TEXT,
    rx_height_m REAL
);
CREATE INDEX IF NOT EXISTS idx_cells_index ON cell_measurements(cell_index);

CREATE TABLE IF NOT EXISTS cell_layout (
    source TEXT NOT NULL,
    room_w REAL NOT NULL,
    room_d REAL NOT NULL,
    grid_m REAL NOT NULL,
    cell_index INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'room',
    access TEXT NOT NULL DEFAULT 'reachable',
    x REAL,
    y REAL,
    pos_source TEXT NOT NULL DEFAULT 'grid',
    PRIMARY KEY (source, room_w, room_d, grid_m, cell_index)
);

CREATE TABLE IF NOT EXISTS analysis (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS room_shapes (
    source TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shape_sketches (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    source_format TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS floor_plans (
    source TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    payload TEXT NOT NULL
);

-- Schema 6: free survey points. The v5 cell tables above are kept untouched
-- (never deleted) but are no longer read or written.
CREATE TABLE IF NOT EXISTS survey_points (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    x REAL NOT NULL,
    y REAL NOT NULL,
    median_dbm REAL NOT NULL,
    std_db REAL NOT NULL,
    samples INTEGER NOT NULL,
    loss_pct REAL NOT NULL,
    rx_height_m REAL,
    tx_mac TEXT,
    ts REAL NOT NULL,
    timestamp TEXT NOT NULL,
    duration_s REAL NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    migrated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_points_source ON survey_points(source, ts);
"""


class Store:
    """Thread-safe SQLite wrapper; every method is safe to call from any thread."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._connection = sqlite3.connect(str(self.path), check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            self._connection.executescript(SCHEMA)
            self._migrate()
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.commit()

    def _migrate(self) -> None:
        sample_cols = {
            row["name"] for row in self._connection.execute("PRAGMA table_info(samples)").fetchall()
        }
        if "src_mac" not in sample_cols:
            self._connection.execute("ALTER TABLE samples ADD COLUMN src_mac TEXT")

        cell_cols = {
            row["name"]
            for row in self._connection.execute("PRAGMA table_info(cell_measurements)").fetchall()
        }
        if "src_mac" not in cell_cols:
            self._connection.execute("ALTER TABLE cell_measurements ADD COLUMN src_mac TEXT")
        if "pos_source" not in cell_cols:
            self._connection.execute(
                "ALTER TABLE cell_measurements ADD COLUMN pos_source TEXT NOT NULL DEFAULT 'grid'"
            )
        if "rx_height_m" not in cell_cols:
            self._connection.execute("ALTER TABLE cell_measurements ADD COLUMN rx_height_m REAL")
        extra_cols = {
            "tx_x": "REAL",
            "tx_y": "REAL",
            "tx_z": "REAL",
            "tx_orientation_deg": "REAL",
            "rx_orientation_deg": "REAL",
            "distance_m": "REAL",
            "distance_override_m": "REAL",
            "rssi_mean": "REAL",
            "rssi_min": "REAL",
            "rssi_max": "REAL",
            "session_id": "TEXT",
            "raw_rssi_json": "TEXT",
        }
        for col_name, col_type in extra_cols.items():
            if col_name not in cell_cols:
                self._connection.execute(
                    f"ALTER TABLE cell_measurements ADD COLUMN {col_name} {col_type}"
                )

    # -- samples ---------------------------------------------------------- #

    def add_samples(self, rows: Iterable[dict[str, Any]]) -> int:
        payload = [
            (
                row.get("ts", time.time()),
                row.get("source", "live"),
                row.get("seq"),
                row.get("rssi"),
                row.get("tx_ms"),
                row.get("rx_ms"),
                row.get("src_mac"),
            )
            for row in rows
        ]
        if not payload:
            return 0
        with self._lock:
            self._connection.executemany(
                "INSERT INTO samples (ts, source, seq, rssi, tx_ms, rx_ms, src_mac)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                payload,
            )
            self._connection.commit()
        return len(payload)

    def sample_count(self) -> int:
        with self._lock:
            return int(self._connection.execute("SELECT COUNT(*) FROM samples").fetchone()[0])

    # -- v6 survey points ------------------------------------------------- #

    def list_points(self, source: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM survey_points WHERE source = ? ORDER BY ts, id", (source,)
            ).fetchall()
        return [dict(row) for row in rows]

    def save_point(self, row: dict[str, Any], *, replace_id: int | None = None) -> dict[str, Any]:
        columns = (
            "source",
            "x",
            "y",
            "median_dbm",
            "std_db",
            "samples",
            "loss_pct",
            "rx_height_m",
            "tx_mac",
            "ts",
            "timestamp",
            "duration_s",
            "note",
            "migrated",
        )
        payload = [
            row.get(name, "" if name in ("note", "timestamp", "source") else None)
            for name in columns
        ]
        with self._lock:
            if replace_id is not None:
                placeholders = ", ".join(f"{name} = ?" for name in columns)
                self._connection.execute(
                    f"UPDATE survey_points SET {placeholders} WHERE id = ? AND source = ?",
                    (*payload, int(replace_id), row["source"]),
                )
                point_id = int(replace_id)
            else:
                names = ", ".join(columns)
                marks = ", ".join("?" for _ in columns)
                cur = self._connection.execute(
                    f"INSERT INTO survey_points ({names}) VALUES ({marks})", payload
                )
                point_id = int(cur.lastrowid or 0)
            self._connection.commit()
            saved = self._connection.execute(
                "SELECT * FROM survey_points WHERE id = ?", (point_id,)
            ).fetchone()
        return dict(saved) if saved is not None else {**row, "id": point_id}

    def update_point_note(self, source: str, point_id: int, note: str) -> None:
        with self._lock:
            self._connection.execute(
                "UPDATE survey_points SET note = ? WHERE id = ? AND source = ?",
                (str(note)[:500], int(point_id), source),
            )
            self._connection.commit()

    def delete_point(self, source: str, point_id: int) -> None:
        with self._lock:
            self._connection.execute(
                "DELETE FROM survey_points WHERE id = ? AND source = ?", (int(point_id), source)
            )
            self._connection.commit()

    def clear_points(self, source: str) -> None:
        with self._lock:
            self._connection.execute("DELETE FROM survey_points WHERE source = ?", (source,))
            self._connection.commit()

    def migrate_cells_to_points(self, source: str) -> int:
        """One-off v5 -> v6 migration: each saved cell becomes a point at its centre."""
        flag = f"points_migrated_v6_{source}"
        if self.get_setting(flag):
            return 0
        if self.list_points(source):
            self.set_setting(flag, True)
            return 0
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT c.* FROM cell_measurements c
                JOIN (
                    SELECT cell_index, MAX(ts) AS ts
                    FROM cell_measurements WHERE source = ?
                    GROUP BY cell_index
                ) latest
                ON c.cell_index = latest.cell_index AND c.ts = latest.ts
                WHERE c.source = ?
                ORDER BY c.cell_index
                """,
                (source, source),
            ).fetchall()
        moved = 0
        for row in rows:
            item = dict(row)
            self.save_point(
                {
                    "source": source,
                    "x": float(item["x"]),
                    "y": float(item["y"]),
                    "median_dbm": float(item["rssi_median"]),
                    "std_db": float(item["rssi_std"]),
                    "samples": int(item["samples"]),
                    "loss_pct": float(item["loss_pct"]),
                    "rx_height_m": item.get("rx_height_m"),
                    "tx_mac": item.get("src_mac"),
                    "ts": float(item["ts"]),
                    "timestamp": iso_from_epoch(float(item["ts"])),
                    "duration_s": float(item.get("duration_s") or 0.0),
                    "note": "Migrated from the v5 cell survey",
                    "migrated": 1,
                }
            )
            moved += 1
        self.set_setting(flag, True)
        return moved

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._connection.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )
            self._connection.commit()

    def get_setting(self, key: str) -> Any | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return None if row is None else json.loads(row[0])

    # -- room shapes & sketch images -------------------------------------- #

    def sketches_dir(self) -> Path:
        if str(self.path) == ":memory:":
            return Path(__file__).resolve().parent.parent / "data" / "sketches"
        return self.path.parent / "sketches"

    def record_sketch(self, sketch_id: str, width: int, height: int, source_format: str) -> None:
        with self._lock:
            self._connection.execute(
                "INSERT INTO shape_sketches (id, ts, width, height, source_format)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET ts = excluded.ts, width = excluded.width,"
                " height = excluded.height, source_format = excluded.source_format",
                (sketch_id, time.time(), width, height, source_format),
            )
            self._connection.commit()

    def get_sketch(self, sketch_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM shape_sketches WHERE id = ?", (sketch_id,)
            ).fetchone()
        return None if row is None else dict(row)

    def close(self) -> None:
        with self._lock:
            self._connection.close()
