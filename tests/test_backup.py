"""Project backup and restore: one zip, two-step restore, seven daily files."""

from __future__ import annotations

import io
import time
import zipfile

from backend import backup
from backend.store import Store


def _point(store: Store, x: float = 1.0) -> None:
    store.save_point(
        {
            "source": "live",
            "x": x,
            "y": 1.0,
            "median_dbm": -55.0,
            "std_db": 1.0,
            "samples": 100,
            "loss_pct": 1.0,
            "rx_height_m": 1.0,
            "tx_mac": None,
            "ts": time.time(),
            "timestamp": "2026-01-01T10:00:00Z",
            "duration_s": 30.0,
            "note": "",
            "migrated": 0,
        }
    )


def test_export_is_a_zip_with_a_manifest(tmp_path):
    store = Store(tmp_path / "air.db")
    _point(store)
    raw = backup.export_zip(store)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = archive.namelist()
        assert "manifest.json" in names
        assert "airtrace.db" in names
    store.close()


def test_restore_needs_confirmation_before_it_writes(tmp_path):
    store = Store(tmp_path / "air.db")
    _point(store)
    raw = backup.export_zip(store)
    store.clear_points("live")
    assert store.table_counts()["survey_points"] == 0

    preview = backup.restore_zip(store, raw)
    assert preview["confirmed"] is False
    assert preview["incoming"]["survey_points"] == 1
    assert store.table_counts()["survey_points"] == 0  # nothing written yet

    done = backup.restore_zip(store, raw, confirm=True)
    assert done["confirmed"] is True
    assert store.table_counts()["survey_points"] == 1
    store.close()


def test_a_plain_zip_is_refused_plainly(tmp_path):
    store = Store(tmp_path / "air.db")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("notes.txt", "hello")
    try:
        backup.restore_zip(store, buffer.getvalue())
    except ValueError as error:
        assert "manifest.json" in str(error)
    else:  # pragma: no cover
        raise AssertionError("a zip without a manifest must be refused")
    store.close()


def test_daily_backup_keeps_seven_files(tmp_path):
    store = Store(tmp_path / "air.db")
    first = backup.write_daily_backup(store)
    assert first.is_file()
    folder = backup.backup_dir(store)
    for index in range(9):
        (folder / f"airtrace-2025-01-{index + 1:02d}.zip").write_bytes(b"old")
    backup.write_daily_backup(store)
    files = sorted(folder.glob("airtrace-*.zip"))
    assert len(files) == backup.KEEP_BACKUPS
    assert len(backup.list_backups(store)) == backup.KEEP_BACKUPS
    store.close()
