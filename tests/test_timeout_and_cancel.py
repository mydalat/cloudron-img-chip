"""A timed-out job must not take innocent jobs down with it; cancellation paths leave no stuck job and no object."""

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor

from moto import mock_aws

from app.db import Database
from app.events import Broker
from app.jobqueue import MSG_BROKEN, MSG_TIMEOUT, JobQueue, default_executor
from app.storage import Storage
from tests import workers
from tests.s3 import all_versions, make_bucket, settings
from tests.test_jobqueue import GATES, gated_process, make_job, setup, until


@mock_aws
def test_timeout_requeues_the_other_jobs_of_the_killed_pool(tmp_path, caplog):
    caplog.set_level("INFO", logger="img.queue")
    make_bucket()
    s = settings(tmp_path)
    db = Database(s.db_path)
    db.migrate()
    folder = db.create_folder("A", "happy")

    async def scenario():
        q = JobQueue(db, Broker(), s.tmp_dir, 2, storage_factory=lambda: Storage(s),
                     executor_factory=lambda: default_executor(2, 1), process_fn=workers.timed,
                     upload_delays=(0,), job_timeout=4.0)
        loop = asyncio.get_running_loop()
        await asyncio.gather(*(loop.run_in_executor(q.executor, os.getpid) for _ in range(2)))  # warm both workers
        stuck, innocent = make_job(q, folder, name="stuck.png"), make_job(q, folder, name="innocent.png")
        (q.job_dir(stuck["id"]) / "hang").write_text("1")
        (q.job_dir(innocent["id"]) / "once").write_text("1")
        await q.submit(stuck)
        await asyncio.sleep(2)
        await q.submit(innocent)  # still running when the stuck job times out at 4 s
        await until(lambda: db.get_job(stuck["id"])["status"] == "error", timeout=15)
        assert db.get_job(stuck["id"])["error"] == MSG_TIMEOUT
        await until(lambda: db.get_job(innocent["id"])["status"] == "done", timeout=20)
        assert db.get_job(innocent["id"])["error"] is None
        assert "requeued: pool killed after another job's timeout" in caplog.text
        assert q.busy == 0 and not q.job_dir(innocent["id"]).exists()
        await q.close()

    asyncio.run(scenario())


@mock_aws
def test_a_real_crash_after_a_timeout_still_replaces_the_pool(tmp_path):
    """The replacement of a timed-out pool must not be mistaken for it: when it breaks, it is replaced again."""
    make_bucket()
    s = settings(tmp_path)
    db = Database(s.db_path)
    db.migrate()
    folder = db.create_folder("A", "happy")

    async def scenario():
        q = JobQueue(db, Broker(), s.tmp_dir, 1, storage_factory=lambda: Storage(s),
                     executor_factory=lambda: default_executor(1, 1), process_fn=workers.timed,
                     upload_delays=(0,), job_timeout=4.0)
        await asyncio.get_running_loop().run_in_executor(q.executor, os.getpid)
        stuck, crash, healthy = (make_job(q, folder, name=n) for n in ("stuck.png", "crash.png", "healthy.png"))
        (q.job_dir(stuck["id"]) / "hang").write_text("1")
        (q.job_dir(crash["id"]) / "crash").write_text("1")
        for j in (stuck, crash, healthy):
            await q.submit(j)
        await until(lambda: db.get_job(stuck["id"])["status"] == "error", timeout=20)
        await until(lambda: db.get_job(crash["id"])["status"] == "error", timeout=30)
        assert db.get_job(crash["id"])["error"] == MSG_BROKEN
        await until(lambda: db.get_job(healthy["id"])["status"] == "done", timeout=30)
        assert q.busy == 0
        await q.close()

    asyncio.run(scenario())


@mock_aws
def test_a_job_waiting_inside_a_timed_out_pool_is_requeued(tmp_path):
    make_bucket()
    s = settings(tmp_path)
    db = Database(s.db_path)
    db.migrate()
    folder = db.create_folder("A", "happy")

    async def scenario():
        # Two slots but one worker: the second job waits inside the pool when the first one times out.
        q = JobQueue(db, Broker(), s.tmp_dir, 2, storage_factory=lambda: Storage(s),
                     executor_factory=lambda: default_executor(1, 1), process_fn=workers.timed,
                     upload_delays=(0,), job_timeout=4.0)
        await asyncio.get_running_loop().run_in_executor(q.executor, os.getpid)
        stuck, waiting = make_job(q, folder, name="stuck.png"), make_job(q, folder, name="waiting.png")
        (q.job_dir(stuck["id"]) / "hang").write_text("1")
        await q.submit(stuck)
        await asyncio.sleep(2)  # its own time limit is still running when the stuck job's pool is killed
        await q.submit(waiting)
        await until(lambda: db.get_job(stuck["id"])["status"] == "error", timeout=20)
        await until(lambda: db.get_job(waiting["id"])["status"] == "done", timeout=30)
        assert db.get_job(waiting["id"])["error"] is None
        await q.close()

    asyncio.run(scenario())


def test_job_cancelled_by_a_pool_swap_is_failed_not_stuck(tmp_path):
    s = settings(tmp_path)
    db = Database(s.db_path)
    db.migrate()
    folder = db.create_folder("A", "happy")

    async def scenario():
        # One worker thread, two slots: the second job waits inside the pool and is cancelled when the pool is replaced.
        q = JobQueue(db, Broker(), s.tmp_dir, 2, storage_factory=lambda: None,
                     executor_factory=lambda: ThreadPoolExecutor(1), process_fn=gated_process, upload_delays=(0,))
        first, second = make_job(q, folder), make_job(q, folder)
        await q.submit(first)
        await q.submit(second)
        await asyncio.sleep(0.2)
        q._replace_executor(q.executor)
        await until(lambda: db.get_job(second["id"])["status"] == "error")
        assert db.get_job(second["id"])["error"] == MSG_BROKEN
        GATES[first["id"]].set()
        await until(lambda: db.get_job(first["id"])["status"] in ("done", "error"))
        await q.close()

    asyncio.run(scenario())


@mock_aws
def test_shutdown_during_upload_removes_what_was_written(tmp_path, monkeypatch):
    make_bucket()
    real = Storage.put_file
    release = threading.Event()

    def slow_thumb(self, path, key, *a, **k):
        if key.endswith(".thumb.webp"):
            release.wait(10)  # the image is already stored; the thumbnail is still travelling
        return real(self, path, key, *a, **k)

    monkeypatch.setattr(Storage, "put_file", slow_thumb)
    db, q, folder, _ = setup(tmp_path, slots=1)

    async def scenario():
        j = make_job(q, folder)
        await q.submit(j)
        GATES[j["id"]].set()
        await until(lambda: db.get_job(j["id"])["status"] == "uploading")
        await asyncio.sleep(0.2)
        closing = asyncio.create_task(q.close())
        await asyncio.sleep(0.2)
        release.set()
        await closing
        assert all_versions() == []

    asyncio.run(scenario())


@mock_aws
def test_shutdown_between_upload_attempts_removes_what_was_written(tmp_path, monkeypatch):
    make_bucket()
    real = Storage.put_file

    def thumb_fails(self, path, key, *a, **k):
        if key.endswith(".thumb.webp"):
            raise OSError("thumb upload failed")
        return real(self, path, key, *a, **k)

    monkeypatch.setattr(Storage, "put_file", thumb_fails)
    db, q, folder, _ = setup(tmp_path, slots=1)
    q.upload_delays = (5.0,)  # long pause before the retry

    async def scenario():
        j = make_job(q, folder)
        await q.submit(j)
        GATES[j["id"]].set()
        await until(lambda: db.get_job(j["id"])["status"] == "uploading")
        await asyncio.sleep(0.5)  # first attempt failed: the image is stored, the queue sleeps before retrying
        await q.close()
        assert all_versions() == []

    asyncio.run(scenario())
