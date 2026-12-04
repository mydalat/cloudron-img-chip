"""Scratch and S3 ownership survive job failure until the appropriate cleanup path claims them."""
import os
import time

from app import housekeeping
from app.db import Database, now


def error_job(tmp_path):
    db = Database(tmp_path / "library.db")
    db.migrate()
    folder = db.create_folder("Video", "happy")
    jid = "j_retained"
    db.insert_job({"id": jid, "folder_id": folder["id"], "name": "video.mp4", "size": 3,
                   "megapixels": 0, "weight": 1, "ext": "media", "created_at": now()})
    db.update_job(jid, status="error", retry_until=time.time() + 60)
    work = tmp_path / "scratch" / jid
    work.mkdir(parents=True)
    (work / "source.media").write_bytes(b"raw")
    (work / ".receiving").touch()
    return db, folder["id"], work


def test_restart_removes_retained_raw_and_requires_new_upload(tmp_path):
    db, fid, work = error_job(tmp_path)
    assert db.retained_ids(fid) == [work.name]
    assert housekeeping.on_startup(db, work.parent) == 0
    assert not work.exists() and db.retained_ids(fid) == []
    failed = db.get_job(work.name)
    assert failed["retry_until"] is None and failed["error"] == housekeeping.RESTART_MESSAGE


def test_folder_cannot_forget_s3_journal_until_compensation_succeeds(tmp_path):
    db, fid, work = error_job(tmp_path)
    db.update_job(work.name, pending_keys='["unfinished-object"]')
    assert db.folder_has_pending(fid)
    assert db.delete_empty_folder(fid) == "in_progress"
    assert db.pending_uploads()[0]["id"] == work.name
    db.update_job(work.name, pending_keys=None)
    assert not db.folder_has_pending(fid)
    assert db.delete_empty_folder(fid) == "deleted"


def test_sweep_keeps_current_retry_even_if_receiving_snapshot_precedes_registration(tmp_path, monkeypatch):
    db, _, work = error_job(tmp_path)
    old = time.time() - 7300
    os.utime(work, (old, old))
    assert housekeeping.sweep_unowned(db, work.parent) == []
    real_keep = db.sweep_keep_ids
    monkeypatch.setattr(db, "sweep_keep_ids", lambda jid=None: [] if jid is None else real_keep(jid))
    assert housekeeping.sweep_unowned(db, work.parent) == []
    db.update_job(work.name, retry_until=time.time() - 1)
    assert housekeeping.sweep_unowned(db, work.parent) == [work.name]
