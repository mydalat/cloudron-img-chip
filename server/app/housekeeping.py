"""Scratch-area cleanup.

At start-up nothing can still be running, so unfinished jobs become errors and the whole scratch area is emptied.
`python -m app.housekeeping` (Cloudron scheduler, hourly) and the app's own hourly task remove job directories older
than an hour that no running job owns.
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
    removed = []
    cutoff = time.time() - max_age
    keep = set(keep)
    if not tmp_dir.is_dir():
        return removed
    for child in tmp_dir.iterdir():
        if child.name not in keep and child.stat().st_mtime < cutoff:
            _remove(child)
            removed.append(child.name)
    return removed


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    removed = sweep(Settings.from_env().tmp_dir)
    print(f"housekeeping: removed {len(removed)} stale scratch entries")
