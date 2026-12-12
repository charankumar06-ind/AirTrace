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

# [SQLITE STORE]
# Persistent SQLite database in WAL mode. Safely stores raw RSSI samples,
# recorded survey points, room layouts, and saved source/port settings.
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

-- Schema 8: a survey is the unit of comparison. One survey = one source and one
-- network (BSSID) or one link. The room is shared by every survey in it.
CREATE TABLE IF NOT EXISTS surveys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'esp_now_link',
    ssid TEXT NOT NULL DEFAULT '',
    bssid TEXT NOT NULL DEFAULT 'all',
    channel INTEGER,
    band TEXT NOT NULL DEFAULT '2.4',
    anchor_known INTEGER NOT NULL DEFAULT 0,
    anchor_x REAL,
    anchor_y REAL,
    anchor_height_m REAL,
    rx_mac TEXT,
    tx_mac TEXT,
    tx_power_qdbm INTEGER,
    rx_firmware TEXT,
    tx_firmware TEXT,
    tx_height_m REAL,
    room_length_m REAL,
    room_breadth_m REAL,
    room_json TEXT,
    cfg_history TEXT NOT NULL DEFAULT '[]',
    model TEXT NOT NULL DEFAULT '',
    model_params TEXT NOT NULL DEFAULT '{}',
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS models (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    survey_id INTEGER NOT NULL,
    type TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    trained_at REAL NOT NULL,
    n_spots INTEGER NOT NULL DEFAULT 0,
    dataset_hash TEXT NOT NULL DEFAULT '',
    metrics TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_models_survey ON models(survey_id, trained_at);

CREATE TABLE IF NOT EXISTS raw_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    survey_id INTEGER,
    created_at REAL NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL DEFAULT '',
    bytes INTEGER NOT NULL DEFAULT 0,
    lines INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_raw_logs_survey ON raw_logs(survey_id);

-- One row per window (ROUTER) or per packet (LINK): the tidy training dataset.
CREATE TABLE IF NOT EXISTS measurements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    survey_id INTEGER NOT NULL,
    spot_id INTEGER,
    ts REAL NOT NULL,
    laptop_time TEXT NOT NULL DEFAULT '',
    rx_ms INTEGER,
    tx_ms INTEGER,
    mean_dbm REAL,
    min_dbm REAL,
    max_dbm REAL,
    count INTEGER,
    link_rssi INTEGER,
    seq INTEGER,
    flags TEXT NOT NULL DEFAULT '[]',
    mode TEXT,
    channel INTEGER,
    tx_power_qdbm INTEGER,
    cfg_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_measurements_survey ON measurements(survey_id, ts);
CREATE INDEX IF NOT EXISTS idx_measurements_spot ON measurements(spot_id);
"""

# Tables a backup reports. The v6 points live in ``survey_points``.
COUNTED_TABLES = ("survey_points", "surveys", "settings", "shape_sketches")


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
            self._migrate_surveys()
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

        point_cols = {
            row["name"]
            for row in self._connection.execute("PRAGMA table_info(survey_points)").fetchall()
        }
        if "survey_id" not in point_cols:
            self._connection.execute("ALTER TABLE survey_points ADD COLUMN survey_id INTEGER")
        if "source_type" not in point_cols:
            self._connection.execute(
                "ALTER TABLE survey_points ADD COLUMN source_type TEXT NOT NULL"
                " DEFAULT 'esp_now_link'"
            )
        if "flags" not in point_cols:
            self._connection.execute(
                "ALTER TABLE survey_points ADD COLUMN flags TEXT NOT NULL DEFAULT '[]'"
            )

    def _migrate_surveys(self) -> int:
        """v7 -> v8: existing single-survey data becomes the first survey.

        Runs from ``__init__`` while the lock is already held, so it must not
        take it again (``threading.Lock`` is not reentrant).
        Nothing is deleted: points keep their rows and gain the survey id.
        """
        orphans = int(
            self._connection.execute(
                "SELECT COUNT(*) FROM survey_points WHERE survey_id IS NULL"
            ).fetchone()[0]
        )
        if orphans == 0:
            return 0
        existing = self._connection.execute(
            "SELECT id FROM surveys ORDER BY id LIMIT 1"
        ).fetchone()
        now = time.time()
        if existing is None:
            room_row = self._connection.execute(
                "SELECT payload FROM room_shapes WHERE source = 'live'"
            ).fetchone()
            room_json = room_row[0] if room_row is not None else None
            cur = self._connection.execute(
                "INSERT INTO surveys (created_at, updated_at, label, source_type, ssid,"
                " bssid, band, notes, room_json)"
                " VALUES (?, ?, ?, 'esp_now_link', '', 'all', '2.4', ?, ?)",
                (
                    now,
                    now,
                    "Existing ESP-NOW survey",
                    "Migrated from the single-survey database (schema 7).",
                    room_json,
                ),
            )
            survey_id = int(cur.lastrowid or 1)
        else:
            survey_id = int(existing[0])
        self._connection.execute(
            "UPDATE survey_points SET survey_id = ? WHERE survey_id IS NULL", (survey_id,)
        )
        self._connection.commit()
        return orphans

    # -- surveys ----------------------------------------------------------- #

    SURVEY_FIELDS: tuple[str, ...] = (
        "label",
        "source_type",
        "ssid",
        "bssid",
        "channel",
        "band",
        "anchor_known",
        "anchor_x",
        "anchor_y",
        "anchor_height_m",
        "rx_mac",
        "tx_mac",
        "tx_power_qdbm",
        "rx_firmware",
        "tx_firmware",
        "tx_height_m",
        "room_length_m",
        "room_breadth_m",
        "room_json",
        "cfg_history",
        "model",
        "model_params",
        "notes",
    )

    def create_survey(self, fields: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        payload: dict[str, Any] = {name: fields.get(name) for name in self.SURVEY_FIELDS}
        for key in ("cfg_history", "model_params"):
            value = payload.get(key)
            default: Any = [] if key == "cfg_history" else {}
            payload[key] = json.dumps(value if value is not None else default)
        # room_json may arrive as a dict from the API; store it as JSON text.
        if isinstance(payload.get("room_json"), (dict, list)):
            payload["room_json"] = json.dumps(payload["room_json"])
        for key, default in (
            ("label", ""),
            ("source_type", "esp_now_link"),
            ("ssid", ""),
            ("bssid", "all"),
            ("band", "2.4"),
            ("model", ""),
            ("notes", ""),
        ):
            if payload.get(key) is None:
                payload[key] = default
        if payload.get("anchor_known") is None:
            payload["anchor_known"] = 0
        names = ["created_at", "updated_at", *self.SURVEY_FIELDS]
        values = [now, now, *[payload[name] for name in self.SURVEY_FIELDS]]
        columns = ", ".join(names)
        marks = ", ".join("?" for _ in names)
        with self._lock:
            cur = self._connection.execute(
                f"INSERT INTO surveys ({columns}) VALUES ({marks})", values
            )
            self._connection.commit()
            survey_id = int(cur.lastrowid or 0)
        return self.get_survey(survey_id) or {"id": survey_id, **payload}

    def update_survey(self, survey_id: int, patch: dict[str, Any]) -> dict[str, Any] | None:
        updates = {name: patch[name] for name in self.SURVEY_FIELDS if name in patch}
        if not updates:
            return self.get_survey(survey_id)
        for key in ("cfg_history", "model_params", "room_json"):
            if key in updates and updates[key] is not None and not isinstance(updates[key], str):
                updates[key] = json.dumps(updates[key])
        assignments = ", ".join(f"{name} = ?" for name in updates)
        with self._lock:
            self._connection.execute(
                f"UPDATE surveys SET {assignments}, updated_at = ? WHERE id = ?",
                (*updates.values(), time.time(), int(survey_id)),
            )
            self._connection.commit()
        return self.get_survey(survey_id)

    def get_survey(self, survey_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM surveys WHERE id = ?", (int(survey_id),)
            ).fetchone()
        return None if row is None else self._survey_row(dict(row))

    def list_surveys(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute("SELECT * FROM surveys ORDER BY id").fetchall()
        return [self._survey_row(dict(row)) for row in rows]

    def latest_survey(self) -> dict[str, Any] | None:
        surveys = self.list_surveys()
        return surveys[-1] if surveys else None

    @staticmethod
    def _survey_row(row: dict[str, Any]) -> dict[str, Any]:
        for key in ("cfg_history", "model_params", "room_json"):
            raw = row.get(key)
            if isinstance(raw, str) and raw:
                try:
                    row[key] = json.loads(raw)
                except json.JSONDecodeError:
                    row[key] = None
            elif raw is None:
                row[key] = [] if key == "cfg_history" else ({} if key == "model_params" else None)
        row["anchor_known"] = bool(row.get("anchor_known"))
        return row

    # -- models ------------------------------------------------------------ #

    def save_model(self, row: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cur = self._connection.execute(
                "INSERT INTO models (survey_id, type, params, trained_at, n_spots,"
                " dataset_hash, metrics) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    int(row["survey_id"]),
                    str(row["type"]),
                    json.dumps(row.get("params") or {}),
                    float(row.get("trained_at", time.time())),
                    int(row.get("n_spots", 0)),
                    str(row.get("dataset_hash", "")),
                    json.dumps(row.get("metrics") or {}),
                ),
            )
            self._connection.commit()
            model_id = int(cur.lastrowid or 0)
        return self.get_model(model_id) or {"id": model_id, **row}

    def get_model(self, model_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM models WHERE id = ?", (int(model_id),)
            ).fetchone()
        return None if row is None else self._model_row(dict(row))

    def list_models(self, survey_id: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if survey_id is None:
                rows = self._connection.execute(
                    "SELECT * FROM models ORDER BY trained_at DESC"
                ).fetchall()
            else:
                rows = self._connection.execute(
                    "SELECT * FROM models WHERE survey_id = ? ORDER BY trained_at DESC",
                    (int(survey_id),),
                ).fetchall()
        return [self._model_row(dict(row)) for row in rows]

    @staticmethod
    def _model_row(row: dict[str, Any]) -> dict[str, Any]:
        for key in ("params", "metrics"):
            raw = row.get(key)
            if isinstance(raw, str) and raw:
                try:
                    row[key] = json.loads(raw)
                except json.JSONDecodeError:
                    row[key] = {}
        return row

    # -- raw serial logs --------------------------------------------------- #

    def record_raw_log(self, row: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cur = self._connection.execute(
                "INSERT INTO raw_logs (survey_id, created_at, path, sha256, bytes, lines)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    row.get("survey_id"),
                    float(row.get("created_at", time.time())),
                    str(row["path"]),
                    str(row.get("sha256", "")),
                    int(row.get("bytes", 0)),
                    int(row.get("lines", 0)),
                ),
            )
            self._connection.commit()
            log_id = int(cur.lastrowid or 0)
        return {"id": log_id, **row}

    def list_raw_logs(self, survey_id: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if survey_id is None:
                rows = self._connection.execute(
                    "SELECT * FROM raw_logs ORDER BY id DESC"
                ).fetchall()
            else:
                rows = self._connection.execute(
                    "SELECT * FROM raw_logs WHERE survey_id = ? ORDER BY id DESC",
                    (int(survey_id),),
                ).fetchall()
        return [dict(row) for row in rows]

    # -- measurements (tidy training dataset) ------------------------------- #

    MEASUREMENT_FIELDS: tuple[str, ...] = (
        "survey_id",
        "spot_id",
        "ts",
        "laptop_time",
        "rx_ms",
        "tx_ms",
        "mean_dbm",
        "min_dbm",
        "max_dbm",
        "count",
        "link_rssi",
        "seq",
        "flags",
        "mode",
        "channel",
        "tx_power_qdbm",
        "cfg_id",
    )

    def add_measurements(self, rows: Iterable[dict[str, Any]]) -> int:
        payload = []
        for row in rows:
            flags = row.get("flags") or []
            payload.append(
                (
                    int(row["survey_id"]),
                    row.get("spot_id"),
                    float(row.get("ts", time.time())),
                    str(row.get("laptop_time", "")),
                    row.get("rx_ms"),
                    row.get("tx_ms"),
                    row.get("mean_dbm"),
                    row.get("min_dbm"),
                    row.get("max_dbm"),
                    row.get("count"),
                    row.get("link_rssi"),
                    row.get("seq"),
                    json.dumps(flags if not isinstance(flags, str) else json.loads(flags)),
                    row.get("mode"),
                    row.get("channel"),
                    row.get("tx_power_qdbm"),
                    row.get("cfg_id"),
                )
            )
        if not payload:
            return 0
        with self._lock:
            self._connection.executemany(
                f"INSERT INTO measurements ({', '.join(self.MEASUREMENT_FIELDS)})"
                f" VALUES ({', '.join('?' for _ in self.MEASUREMENT_FIELDS)})",
                payload,
            )
            self._connection.commit()
        return len(payload)

    def list_measurements(self, survey_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM measurements WHERE survey_id = ? ORDER BY ts, id",
                (int(survey_id),),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            raw = item.get("flags")
            if isinstance(raw, str) and raw:
                try:
                    item["flags"] = json.loads(raw)
                except json.JSONDecodeError:
                    item["flags"] = []
            out.append(item)
        return out

    def clear_measurements(self, survey_id: int) -> int:
        with self._lock:
            cur = self._connection.execute(
                "DELETE FROM measurements WHERE survey_id = ?", (int(survey_id),)
            )
            self._connection.commit()
        return int(cur.rowcount or 0)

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

    def list_points(self, source: str, survey_id: int | None = None) -> list[dict[str, Any]]:
        """Points of one survey (or of every survey when ``survey_id`` is None)."""
        with self._lock:
            if survey_id is None:
                rows = self._connection.execute(
                    "SELECT * FROM survey_points WHERE source = ? ORDER BY ts, id", (source,)
                ).fetchall()
            else:
                rows = self._connection.execute(
                    "SELECT * FROM survey_points WHERE source = ? AND survey_id = ?"
                    " ORDER BY ts, id",
                    (source, int(survey_id)),
                ).fetchall()
        return [dict(row) for row in rows]

    def count_points_by_survey(self, source: str | None = None) -> dict[int, int]:
        """Number of points per survey id, in one query."""
        sql = "SELECT survey_id, COUNT(*) AS n FROM survey_points"
        args: tuple[Any, ...] = ()
        if source is not None:
            sql += " WHERE source = ?"
            args = (source,)
        sql += " GROUP BY survey_id"
        with self._lock:
            rows = self._connection.execute(sql, args).fetchall()
        return {
            int(row["survey_id"]): int(row["n"])
            for row in rows
            if row["survey_id"] is not None
        }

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
            "survey_id",
            "source_type",
            "flags",
        )
        survey_id = row.get("survey_id")
        if survey_id is None:
            latest = self.latest_survey()
            survey_id = latest["id"] if latest is not None else None
        flags = row.get("flags") or []
        payload: list[Any] = []
        for name in columns:
            if name == "survey_id":
                payload.append(survey_id)
            elif name == "source_type":
                payload.append(row.get("source_type") or "esp_now_link")
            elif name == "flags":
                payload.append(flags if isinstance(flags, str) else json.dumps(flags))
            elif name in ("note", "timestamp", "source"):
                payload.append(row.get(name, ""))
            else:
                payload.append(row.get(name))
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

    def clear_points(self, source: str, survey_id: int | None = None) -> int:
        """Delete points of one survey only; other surveys keep their data."""
        with self._lock:
            if survey_id is None:
                cur = self._connection.execute(
                    "DELETE FROM survey_points WHERE source = ?", (source,)
                )
            else:
                cur = self._connection.execute(
                    "DELETE FROM survey_points WHERE source = ? AND survey_id = ?",
                    (source, int(survey_id)),
                )
            self._connection.commit()
        return int(cur.rowcount or 0)

    def delete_survey(self, survey_id: int) -> dict[str, int]:
        """Delete one survey and its rows. Other surveys stay untouched."""
        with self._lock:
            points = self._connection.execute(
                "DELETE FROM survey_points WHERE survey_id = ?", (int(survey_id),)
            ).rowcount
            measurements = self._connection.execute(
                "DELETE FROM measurements WHERE survey_id = ?", (int(survey_id),)
            ).rowcount
            models = self._connection.execute(
                "DELETE FROM models WHERE survey_id = ?", (int(survey_id),)
            ).rowcount
            survey = self._connection.execute(
                "DELETE FROM surveys WHERE id = ?", (int(survey_id),)
            ).rowcount
            self._connection.commit()
        return {
            "surveys": int(survey or 0),
            "points": int(points or 0),
            "measurements": int(measurements or 0),
            "models": int(models or 0),
        }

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

    # -- backup and restore ------------------------------------------------ #

    def backup_to(self, path: Path | str) -> None:
        """Write a consistent copy of the live database to ``path``."""
        with self._lock:
            target = sqlite3.connect(str(path))
            try:
                self._connection.backup(target)
            finally:
                target.close()

    def restore_from(self, path: Path | str) -> None:
        """Replace every row with the rows of the database at ``path``."""
        with self._lock:
            source = sqlite3.connect(str(path))
            try:
                source.backup(self._connection)
                self._connection.commit()
            finally:
                source.close()

    def settings_dump(self) -> dict[str, Any]:
        with self._lock:
            rows = self._connection.execute("SELECT key, value FROM settings").fetchall()
        return {
            row[0]: json.loads(row[1]) if row[1] else None
            for row in rows
        }

    def table_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        with self._lock:
            for table in COUNTED_TABLES:
                try:
                    row = self._connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                except sqlite3.DatabaseError:
                    continue
                counts[table] = int(row[0]) if row else 0
        return counts

    def close(self) -> None:
        with self._lock:
            self._connection.close()
