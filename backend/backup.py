"""Project backup and restore as one zip.

A backup holds the database, the settings and the floor-plan sketches. Restore
is deliberately two-step: the first call says what would change, and only a
second call with ``confirm=true`` writes it.

Daily backups live in ``data/backups`` and the newest seven are kept.
"""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend import contracts
from backend.store import COUNTED_TABLES, Store

MAX_BACKUP_BYTES = 200 * 1024 * 1024
KEEP_BACKUPS = 7


def export_zip(store: Store, *, note: str | None = None) -> bytes:
    """One zip with the database, its settings and every sketch image."""
    manifest = {
        "name": "AirTrace",
        "app_version": contracts.APP_VERSION,
        "schema_version": contracts.WS_SCHEMA_VERSION,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "note": note,
        "tables": store.table_counts(),
    }
    with tempfile.TemporaryDirectory() as folder:
        db_path = Path(folder) / "airtrace.db"
        store.backup_to(db_path)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(db_path, "airtrace.db")
            archive.writestr("manifest.json", json.dumps(manifest, indent=2))
            sketches = store.sketches_dir()
            if sketches.is_dir():
                for file in sorted(sketches.iterdir()):
                    if file.is_file():
                        archive.write(file, f"sketches/{file.name}")
    return buffer.getvalue()


def _check_archive(raw: bytes) -> tuple[dict[str, Any], list[zipfile.ZipInfo], bytes]:
    if len(raw) > MAX_BACKUP_BYTES:
        raise ValueError("The backup is larger than 200 MB.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as error:
        raise ValueError("That file is not an AirTrace backup (not a zip).") from error
    names = archive.namelist()
    if "manifest.json" not in names or "airtrace.db" not in names:
        raise ValueError("The zip has no manifest.json or airtrace.db.")
    try:
        manifest = json.loads(archive.read("manifest.json"))
    except (json.JSONDecodeError, KeyError) as error:
        raise ValueError("The backup manifest is unreadable.") from error
    version = int(manifest.get("schema_version") or 0)
    if version > contracts.WS_SCHEMA_VERSION:
        raise ValueError(
            f"That backup uses data schema {version}; this app reads schema "
            f"{contracts.WS_SCHEMA_VERSION} or older."
        )
    members = [entry for entry in archive.infolist() if entry.filename.startswith("sketches/")]
    return manifest, members, raw


def inspect_zip(store: Store, raw: bytes) -> dict[str, Any]:
    """Say what a restore would change. Writes nothing."""
    manifest, members, _ = _check_archive(raw)
    with tempfile.TemporaryDirectory() as folder:
        db_path = Path(folder) / "incoming.db"
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            db_path.write_bytes(archive.read("airtrace.db"))
        counts = _counts(db_path)
    return {
        "confirmed": False,
        "manifest": manifest,
        "incoming": counts,
        "current": store.table_counts(),
        "sketches": len([entry for entry in members if entry.filename != "sketches/"]),
        "message": (
            "This backup would replace the current project. "
            "Call restore again with confirm=true to apply it."
        ),
    }


def _counts(db_path: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    try:
        connection = sqlite3.connect(str(db_path))
        try:
            for table in COUNTED_TABLES:
                try:
                    row = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                except sqlite3.DatabaseError:
                    continue
                counts[table] = int(row[0]) if row else 0
        finally:
            connection.close()
    except sqlite3.DatabaseError as error:
        raise ValueError(f"The backup database is unreadable: {error}") from error
    return counts


def restore_zip(store: Store, raw: bytes, *, confirm: bool = False) -> dict[str, Any]:
    """Validate, then (only with ``confirm``) replace the project."""
    summary = inspect_zip(store, raw)
    if not confirm:
        return summary

    sketches = store.sketches_dir()
    sketches.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        db_path = Path(folder) / "incoming.db"
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            db_path.write_bytes(archive.read("airtrace.db"))
            for entry in archive.infolist():
                if not entry.filename.startswith("sketches/") or entry.is_dir():
                    continue
                name = Path(entry.filename).name
                if not name:
                    continue
                (sketches / name).write_bytes(archive.read(entry))
        store.restore_from(db_path)
    return {
        **summary,
        "confirmed": True,
        "restored": summary["incoming"],
        "message": "Project restored. The page reloads the restored survey.",
    }


# -- automatic daily backups ------------------------------------------------ #


def backup_dir(store: Store) -> Path:
    return store.sketches_dir().parent / "backups"


def write_daily_backup(store: Store) -> Path:
    """Write today's backup once and prune old ones. Safe to call often."""
    folder = backup_dir(store)
    folder.mkdir(parents=True, exist_ok=True)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    target = folder / f"airtrace-{today}.zip"
    if target.exists():
        _prune(folder)
        return target
    target.write_bytes(export_zip(store, note="automatic daily backup"))
    _prune(folder)
    return target


def _prune(folder: Path) -> None:
    files = sorted(folder.glob("airtrace-*.zip"), key=lambda path: path.name)
    for old in files[:-KEEP_BACKUPS]:
        old.unlink(missing_ok=True)


def list_backups(store: Store) -> list[dict[str, Any]]:
    folder = backup_dir(store)
    if not folder.is_dir():
        return []
    rows = []
    for path in sorted(folder.glob("airtrace-*.zip"), reverse=True):
        info = path.stat()
        rows.append(
            {
                "name": path.name,
                "bytes": info.st_size,
                "at": datetime.fromtimestamp(info.st_mtime, UTC).isoformat(timespec="seconds"),
            }
        )
    return rows


__all__ = [
    "export_zip",
    "inspect_zip",
    "restore_zip",
    "write_daily_backup",
    "list_backups",
    "backup_dir",
    "KEEP_BACKUPS",
]
