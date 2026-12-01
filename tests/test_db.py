import sqlite3

import pytest

from app.db import MIGRATIONS, Database


def test_migrate_is_idempotent_and_versioned(tmp_path):
    db = Database(tmp_path / "x" / "app.db")
    db.migrate()
    db.migrate()
    with db.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_folder_names_unique_ignoring_case_and_newest_first(tmp_path):
    db = Database(tmp_path / "app.db")
    db.migrate()
    db.create_folder("Ảnh GPT", "happy")
    db.create_folder("Khác", "wink")
    with pytest.raises(sqlite3.IntegrityError):
        db.create_folder("ảnh gpt", "love")
    assert [f["name"] for f in db.list_folders()] == ["Khác", "Ảnh GPT"]
