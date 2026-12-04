"""Scratch-area cleanup.

At start-up nothing can still be running, so unfinished jobs become errors and the whole scratch area is emptied;
Google Drive files not yet downloaded are queued again instead, with an empty job directory.
`python -m app.housekeeping` (Cloudron scheduler, hourly) and the app's own hourly task remove job directories older
than an hour, except active jobs, incoming uploads and failed link imports whose retry window remains open.
"""

from __future__ import annotations

import fcntl
import shutil
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from .config import Settings
from .db import Database

RESTART_MESSAGE = "App khởi động lại, vui lòng tải lại tệp."
MAX_AGE_SECONDS = 3600


def on_startup(db: Database, tmp_dir: Path) -> int:
    drive = db.requeue_drive_jobs()
    failed = db.fail_active_jobs(RESTART_MESSAGE)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    for child in tmp_dir.iterdir():
        _remove(child)
    for job_id in drive:
        (tmp_dir / job_id).mkdir()
    return failed


def sweep(tmp_dir: Path, keep: Iterable[str] = (), max_age: float = MAX_AGE_SECONDS,
          still_owned: Callable[[str], bool] | None = None) -> list[str]:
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
        lease = child / ".receiving"
        if lease.is_file():
            try:
                with lease.open("rb") as fd:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    # The upload may have committed its job after the initial snapshot.
                    if still_owned and still_owned(child.name):
                        continue
                    _remove(child)
            except (BlockingIOError, FileNotFoundError):
                continue
        else:
            if still_owned and still_owned(child.name):
                continue
            _remove(child)
        removed.append(child.name)
    return removed


def sweep_unowned(db: Database, tmp_dir: Path) -> list[str]:
    """Consult ownership again before unlinking any candidate selected by the first snapshot."""
    return sweep(tmp_dir, keep=db.sweep_keep_ids(), still_owned=lambda jid: bool(db.sweep_keep_ids(jid)))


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
