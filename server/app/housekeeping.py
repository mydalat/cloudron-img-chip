"""Scratch-area cleanup.

At start-up nothing can still be running, so unfinished jobs become errors and the whole scratch area is emptied.
`python -m app.housekeeping` (Cloudron scheduler, hourly) and the app's own hourly task remove job directories older
than an hour, except those of jobs still queued or running according to the database: a long queue keeps its files.
"""

from __future__ import annotations

import shutil
import time
from collections.abc import Iterable
from pathlib import Path

from .config import Settings
from .db import Database

RESTART_MESSAGE = "App khởi động lại, vui lòng tải lại ảnh."
MAX_AGE_SECONDS = 3600


def on_startup(db: Database, tmp_dir: Path) -> int:
    failed = db.fail_active_jobs(RESTART_MESSAGE)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    for child in tmp_dir.iterdir():
        _remove(child)
    return failed


def sweep(tmp_dir: Path, keep: Iterable[str] = (), max_age: float = MAX_AGE_SECONDS) -> list[str]:
    removed: list[str] = []
    cutoff = time.time() - max_age
    keep = set(keep)
    if not tmp_dir.is_dir():
        return removed
    for child in tmp_dir.iterdir():
        try:
            if child.name in keep or child.stat().st_mtime >= cutoff:
                continue
        except FileNotFoundError:  # a job finished and removed its directory meanwhile
            continue
        _remove(child)
        removed.append(child.name)
    return removed


def sweep_unowned(db: Database, tmp_dir: Path) -> list[str]:
    """Sweep, keeping every directory whose job is still queued, processing or uploading."""
    return sweep(tmp_dir, keep=db.active_job_ids())


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    settings = Settings.from_env()
    db = Database(settings.db_path)
    removed = sweep_unowned(db, settings.tmp_dir) if settings.db_path.exists() else sweep(settings.tmp_dir)
    print(f"housekeeping: removed {len(removed)} stale scratch entries")
