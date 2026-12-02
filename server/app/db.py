"""SQLite index of folders, items and jobs. S3 holds the images; this file holds names, order and job state.

One short-lived connection per operation (WAL, busy timeout), so request threads and the scheduler never share one.
Migrations are numbered and only ever appended.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MIGRATIONS: list[str] = [
    """
    CREATE TABLE folders (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        name_key TEXT NOT NULL UNIQUE,
        face TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE items (
        id TEXT PRIMARY KEY,
        folder_id TEXT NOT NULL REFERENCES folders(id),
        name TEXT NOT NULL,
        s3_key TEXT NOT NULL,
        thumb_key TEXT NOT NULL,
        size INTEGER NOT NULL,
        width INTEGER NOT NULL,
        height INTEGER NOT NULL,
        signals TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL
    );
    CREATE INDEX items_folder ON items(folder_id, created_at);
    CREATE TABLE jobs (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL UNIQUE,
        folder_id TEXT NOT NULL REFERENCES folders(id),
        name TEXT NOT NULL,
        size INTEGER NOT NULL,
        megapixels REAL NOT NULL,
        weight INTEGER NOT NULL,
        ext TEXT NOT NULL,
        status TEXT NOT NULL,
        error TEXT,
        item_id TEXT,
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT
    );
    CREATE INDEX jobs_status ON jobs(status, seq);
    """,
    """
    CREATE INDEX jobs_open ON jobs(seq) WHERE status != 'done';
    """,
    """
    ALTER TABLE jobs ADD COLUMN client_upload_id TEXT;
    CREATE INDEX jobs_client_upload ON jobs(client_upload_id) WHERE client_upload_id IS NOT NULL;
    """,
]

ACTIVE = ("queued", "processing", "uploading")


class FolderMissing(LookupError):
    """The folder a job was uploaded into no longer exists (deleted while the file was arriving)."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def name_key(name: str) -> str:
    """Folder names are unique ignoring case and Unicode normalization (SQLite NOCASE folds ASCII only)."""
    return unicodedata.normalize("NFC", name).casefold()


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def migrate(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
                conn.executescript(f"BEGIN; {script}; PRAGMA user_version = {i}; COMMIT;")

    # folders
    def list_folders(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT f.*, COUNT(i.id) AS item_count, MAX(i.created_at) AS latest_at
                   FROM folders f LEFT JOIN items i ON i.folder_id = f.id
                   GROUP BY f.id ORDER BY f.created_at DESC, f.rowid DESC"""
            ).fetchall()
        return [dict(r) for r in rows]

    def get_folder(self, folder_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT f.*, COUNT(i.id) AS item_count, MAX(i.created_at) AS latest_at
                   FROM folders f LEFT JOIN items i ON i.folder_id = f.id WHERE f.id = ? GROUP BY f.id""",
                (folder_id,),
            ).fetchone()
        return dict(row) if row else None

    def create_folder(self, name: str, face: str) -> dict[str, Any]:
        """Raises sqlite3.IntegrityError when the name is taken (case-insensitive)."""
        fid = new_id("f")
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO folders (id, name, name_key, face, created_at) VALUES (?, ?, ?, ?, ?)",
                (fid, name, name_key(name), face, now()),
            )
        folder = self.get_folder(fid)
        assert folder is not None
        return folder

    def delete_empty_folder(self, folder_id: str, receiving: bool = False) -> str:
        """'deleted', 'missing', 'has_images', or 'in_progress' when a job is unfinished or a file is arriving (receiving).

        One immediate transaction, so an upload registering its job (insert_job) runs entirely before or after it:
        either the job makes the folder busy, or the job finds the folder gone. Finished and failed jobs of the folder go
        with it (their rows reference it)."""
        with self.tx() as conn:
            if conn.execute("SELECT 1 FROM folders WHERE id = ?", (folder_id,)).fetchone() is None:
                return "missing"
            if conn.execute("SELECT 1 FROM items WHERE folder_id = ? LIMIT 1", (folder_id,)).fetchone():
                return "has_images"
            active = conn.execute(
                f"SELECT 1 FROM jobs WHERE folder_id = ? AND status IN ({','.join('?' * len(ACTIVE))}) LIMIT 1",
                (folder_id, *ACTIVE),
            ).fetchone()
            if active or receiving:
                return "in_progress"
            conn.execute("DELETE FROM jobs WHERE folder_id = ?", (folder_id,))
            conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
            return "deleted"

    def folder_activity(self, folder_id: str) -> str:
        """'missing', 'in_progress' (an unfinished job points at it) or 'idle'."""
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM folders WHERE id = ?", (folder_id,)).fetchone() is None:
                return "missing"
            active = conn.execute(
                f"SELECT 1 FROM jobs WHERE folder_id = ? AND status IN ({','.join('?' * len(ACTIVE))}) LIMIT 1",
                (folder_id, *ACTIVE),
            ).fetchone()
        return "in_progress" if active else "idle"

    def used_faces(self) -> list[str]:
        with self.connect() as conn:
            return [r[0] for r in conn.execute("SELECT face FROM folders")]

    # items
    def list_items(self, folder_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM items WHERE folder_id = ? ORDER BY created_at DESC, rowid DESC", (folder_id,)
            ).fetchall()
        return [_item(r) for r in rows]

    def get_items(self, ids: list[str]) -> list[dict[str, Any]]:
        if not ids:
            return []
        with self.connect() as conn:
            rows = conn.execute(f"SELECT * FROM items WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        by_id = {r["id"]: _item(r) for r in rows}
        return [by_id[i] for i in ids if i in by_id]

    def insert_item(self, item: dict[str, Any]) -> None:
        with self.tx() as conn:
            conn.execute(
                """INSERT INTO items (id, folder_id, name, s3_key, thumb_key, size, width, height, signals, created_at)
                   VALUES (:id, :folder_id, :name, :s3_key, :thumb_key, :size, :width, :height, :signals, :created_at)""",
                {**item, "signals": json.dumps(item["signals"], ensure_ascii=False)},
            )

    def rename_item(self, item_id: str, name: str) -> None:
        with self.tx() as conn:
            conn.execute("UPDATE items SET name = ? WHERE id = ?", (name, item_id))

    def delete_items(self, item_ids: list[str]) -> None:
        if not item_ids:
            return
        with self.tx() as conn:
            conn.execute(f"DELETE FROM items WHERE id IN ({','.join('?' * len(item_ids))})", item_ids)

    def delete_item(self, item_id: str) -> None:
        with self.tx() as conn:
            conn.execute("DELETE FROM items WHERE id = ?", (item_id,))

    # jobs
    def insert_job(self, job: dict[str, Any]) -> None:
        """Raises FolderMissing when the folder was deleted after the upload started."""
        with self.tx() as conn:
            if conn.execute("SELECT 1 FROM folders WHERE id = ?", (job["folder_id"],)).fetchone() is None:
                raise FolderMissing(job["folder_id"])
            conn.execute(
                """INSERT INTO jobs (id, folder_id, name, size, megapixels, weight, ext, status, created_at, client_upload_id)
                   VALUES (:id, :folder_id, :name, :size, :megapixels, :weight, :ext, 'queued', :created_at, :client_upload_id)""",
                {"client_upload_id": None, **job},
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def update_job(self, job_id: str, **fields: Any) -> None:
        cols = ", ".join(f"{k} = :{k}" for k in fields)
        with self.tx() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE id = :id", {**fields, "id": job_id})

    def delete_job(self, job_id: str) -> None:
        with self.tx() as conn:
            conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))

    def queued_jobs(self) -> list[dict[str, Any]]:
        """FIFO order: insertion sequence."""
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM jobs WHERE status = 'queued' ORDER BY seq")]

    def visible_jobs(self) -> list[dict[str, Any]]:
        """Every unfinished job and every error not dismissed, oldest first."""
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE status != 'done' ORDER BY seq").fetchall()
        return [dict(r) for r in rows]

    def jobs_by_client_ids(self, ids: list[str]) -> list[dict[str, Any]]:
        """Every job (any status) uploaded with one of these browser-side upload ids."""
        if not ids:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM jobs WHERE client_upload_id IN ({','.join('?' * len(ids))}) ORDER BY seq", ids
            ).fetchall()
        return [dict(r) for r in rows]

    def count_jobs(self) -> dict[str, int]:
        with self.connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall()
        return {r[0]: r[1] for r in rows}

    def active_job_ids(self) -> list[str]:
        with self.connect() as conn:
            return [r[0] for r in conn.execute(
                f"SELECT id FROM jobs WHERE status IN ({','.join('?' * len(ACTIVE))})", ACTIVE)]

    def finish_job(self, job_id: str, item: dict[str, Any]) -> None:
        """Insert the item and mark its job done in one transaction: never an item without a done job, or the reverse."""
        with self.tx() as conn:
            conn.execute(
                """INSERT INTO items (id, folder_id, name, s3_key, thumb_key, size, width, height, signals, created_at)
                   VALUES (:id, :folder_id, :name, :s3_key, :thumb_key, :size, :width, :height, :signals, :created_at)""",
                {**item, "signals": json.dumps(item["signals"], ensure_ascii=False)},
            )
            conn.execute("UPDATE jobs SET status = 'done', item_id = ?, finished_at = ? WHERE id = ?", (item["id"], now(), job_id))

    def fail_active_jobs(self, message: str) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                f"UPDATE jobs SET status = 'error', error = ?, finished_at = ? WHERE status IN ({','.join('?' * len(ACTIVE))})",
                (message, now(), *ACTIVE),
            )
            return cur.rowcount


def _item(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["signals"] = json.loads(d["signals"] or "[]")
    return d
