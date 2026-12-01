import os
import time

from app.db import Database, now
from app.housekeeping import RESTART_MESSAGE, on_startup, sweep


def test_startup_fails_unfinished_jobs_and_empties_scratch(tmp_path):
    db = Database(tmp_path / "app.db")
    db.migrate()
    f = db.create_folder("A", "happy")
    for jid, status in (("j_1", "queued"), ("j_2", "processing"), ("j_3", "uploading"), ("j_4", "done")):
        db.insert_job({"id": jid, "folder_id": f["id"], "name": "x.png", "size": 1, "megapixels": 1, "weight": 1,
                       "ext": "png", "created_at": now()})
        db.update_job(jid, status=status)
    scratch = tmp_path / "scratch"
    (scratch / "j_2").mkdir(parents=True)
    (scratch / "j_2" / "source.png").write_bytes(b"x")
    assert on_startup(db, scratch) == 3
    assert {db.get_job(j)["status"] for j in ("j_1", "j_2", "j_3")} == {"error"}
    assert db.get_job("j_1")["error"] == RESTART_MESSAGE and db.get_job("j_4")["status"] == "done"
    assert list(scratch.iterdir()) == []


def test_sweep_removes_only_old_unowned_dirs(tmp_path):
    for name in ("old", "old_running", "new"):
        (tmp_path / name).mkdir()
    past = time.time() - 7200
    for name in ("old", "old_running"):
        os.utime(tmp_path / name, (past, past))
    assert sweep(tmp_path, keep={"old_running"}) == ["old"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["new", "old_running"]
