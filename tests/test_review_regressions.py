"""Regressions for the package code review: scratch sweep, slow SSE clients, event volume, orphans, pool, timeout."""

import asyncio
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

from moto import mock_aws

from app import processor
from app.db import Database, now
from app.events import Broker
from app.housekeeping import sweep_unowned
from app.jobqueue import MSG_BROKEN, MSG_UPLOAD, JobQueue
from app.storage import Storage
from tests.s3 import all_versions, make_bucket, settings
from tests.test_jobqueue import GATES, STARTED, drain, gated_process, make_job, setup, until


def test_hourly_sweep_keeps_queued_jobs(tmp_path):
    db = Database(tmp_path / "app.db")
    db.migrate()
    f = db.create_folder("A", "happy")
    scratch = tmp_path / "scratch"
    for jid, status in (("j_wait", "queued"), ("j_run", "processing"), ("j_old", "error")):
        db.insert_job({"id": jid, "folder_id": f["id"], "name": "x.png", "size": 1, "megapixels": 1, "weight": 1,
                       "ext": "png", "created_at": now()})
        db.update_job(jid, status=status)
        (scratch / jid).mkdir(parents=True)
        past = time.time() - 7200
        os.utime(scratch / jid, (past, past))
    assert sweep_unowned(db, scratch) == ["j_old"]
    assert sorted(p.name for p in scratch.iterdir()) == ["j_run", "j_wait"]


def test_slow_sse_client_is_ended_so_it_reconnects():
    async def scenario():
        b = Broker(max_backlog=2)
        q = b.subscribe()
        for n in range(3):
            b.publish("job", {"n": n})
        got = [q.get_nowait() for _ in range(q.qsize())]
        assert got[-1] is None  # the stream ends instead of idling on pings
        b.publish("job", {"n": 9})
        assert q.empty()  # and it no longer receives anything

    asyncio.run(scenario())


@mock_aws
def test_starting_a_job_does_not_rebroadcast_the_whole_queue(tmp_path):
    make_bucket()
    db, q, folder, events = setup(tmp_path, slots=1)

    async def scenario():
        jobs = [make_job(q, folder, name=f"{n}.png") for n in range(6)]
        for j in jobs:
            await q.submit(j)
        drain(events)
        GATES[jobs[0]["id"]].set()
        await until(lambda: len(STARTED) == 2)
        await asyncio.sleep(0.1)
        job_events = [m for m in drain(events) if m.startswith("event: job")]
        # first job: uploading + done; second job: processing. Not one event per waiting job.
        assert len(job_events) == 3, job_events
        for j in jobs:
            GATES[j["id"]].set()
        await until(lambda: db.count_jobs() == {"done": 6})
        await q.close()

    asyncio.run(scenario())


@mock_aws
def test_thumbnail_failure_removes_the_uploaded_image(tmp_path, monkeypatch):
    make_bucket()
    real = Storage.put_file

    def put_file(self, path, key, *a, **k):
        if key.endswith(".thumb.webp"):
            raise OSError("thumb upload failed")
        return real(self, path, key, *a, **k)

    monkeypatch.setattr(Storage, "put_file", put_file)
    db, q, folder, _ = setup(tmp_path, slots=1)

    async def scenario():
        j = make_job(q, folder)
        await q.submit(j)
        GATES[j["id"]].set()
        await until(lambda: db.get_job(j["id"])["status"] == "error")
        assert db.get_job(j["id"])["error"] == MSG_UPLOAD
        assert all_versions() == []
        await q.close()

    asyncio.run(scenario())


@mock_aws
def test_database_failure_after_upload_removes_objects(tmp_path, monkeypatch):
    make_bucket()
    db, q, folder, _ = setup(tmp_path, slots=1)

    def boom(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(db, "finish_job", boom)

    async def scenario():
        j = make_job(q, folder)
        await q.submit(j)
        GATES[j["id"]].set()
        await until(lambda: db.get_job(j["id"])["status"] == "error")
        assert all_versions() == [] and db.list_items(folder["id"]) == []
        await q.close()

    asyncio.run(scenario())


def broken_process(source, workdir, ext):
    time.sleep(0.05)
    raise BrokenProcessPool("worker killed")


def test_broken_pool_is_replaced_once_and_jobs_fail_cleanly(tmp_path):
    s = settings(tmp_path)
    db = Database(s.db_path)
    db.migrate()
    folder = db.create_folder("A", "happy")
    made = []

    def factory():
        made.append(ThreadPoolExecutor(2))
        return made[-1]

    async def scenario():
        q = JobQueue(db, Broker(), s.tmp_dir, 2, storage_factory=lambda: None, executor_factory=factory,
                     process_fn=broken_process, upload_delays=(0,))
        for n in range(2):
            j = make_job(q, folder, name=f"{n}.png")
            GATES[j["id"]].set()
            await q.submit(j)
        await until(lambda: db.count_jobs() == {"error": 2})
        assert len(made) == 2  # the first pool and one replacement, not one per failing job
        assert {db.get_job(j)["error"] for j in [r["id"] for r in db.visible_jobs()]} == {MSG_BROKEN}
        assert q.busy == 0
        await q.close()

    asyncio.run(scenario())


@mock_aws
def test_job_timeout_frees_the_slot(tmp_path):
    make_bucket()
    db, q, folder, _ = setup(tmp_path, slots=1, job_timeout=0.3)

    async def scenario():
        stuck, nxt = make_job(q, folder), make_job(q, folder)
        await q.submit(stuck)
        await q.submit(nxt)
        await until(lambda: db.get_job(stuck["id"])["status"] == "error")
        assert "quá" in db.get_job(stuck["id"])["error"]
        await until(lambda: db.get_job(nxt["id"])["status"] != "queued")  # the slot went to the next job
        GATES[stuck["id"]].set()
        GATES[nxt["id"]].set()
        await until(lambda: db.get_job(nxt["id"])["status"] in ("done", "error"))
        await q.close()

    asyncio.run(scenario())
