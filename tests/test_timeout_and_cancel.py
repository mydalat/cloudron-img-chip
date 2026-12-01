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
def test_timeout_requeues_the_other_jobs_of_the_killed_pool(tmp_path):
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
        assert q.busy == 0 and not q.job_dir(innocent["id"]).exists()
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
