import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from botocore.exceptions import ClientError
from moto import mock_aws

from app import processor
from app.db import Database, new_id, now
from app.events import Broker
from app.jobqueue import MSG_UPLOAD, JobQueue
from app.storage import Storage
from tests.s3 import all_versions, make_bucket, settings

GATES: dict[str, threading.Event] = {}
STARTED: list[str] = []


def gated_process(source: str, workdir: str, ext: str) -> processor.Result:
    job_id = Path(workdir).name
    STARTED.append(job_id)
    GATES[job_id].wait(10)
    if Path(workdir, "fail").exists():
        raise processor.ProcessingError("hỏng")
    final, thumb = Path(workdir, f"clean.{ext}"), Path(workdir, "thumb.webp")
    final.write_bytes(b"clean")
    thumb.write_bytes(b"thumb")
    return processor.Result(str(final), str(thumb), ext, 5, 10, 10, ["C2PA"])


def setup(tmp_path, slots, **kw):
    GATES.clear()
    STARTED.clear()
    s = settings(tmp_path)
    db = Database(s.db_path)
    db.migrate()
    folder = db.create_folder("Thử", "happy")
    broker = Broker()
    events = broker.subscribe()
    q = JobQueue(
        db, broker, s.tmp_dir, slots, storage_factory=lambda: Storage(s),
        executor_factory=lambda: ThreadPoolExecutor(slots), process_fn=gated_process, upload_delays=(0, 0, 0), **kw,
    )
    return db, q, folder, events


def make_job(q, folder, mp=1.0, weight=1, name="a.png"):
    jid = new_id("j")
    d = q.job_dir(jid)
    d.mkdir(parents=True)
    (d / "source.png").write_bytes(b"src")
    GATES[jid] = threading.Event()
    return {"id": jid, "folder_id": folder["id"], "name": name, "size": 3, "megapixels": mp, "weight": weight,
            "ext": "png", "created_at": now()}


async def until(cond, timeout=5.0):
    for _ in range(int(timeout / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def drain(events):
    out = []
    while not events.empty():
        out.append(events.get_nowait())
    return out


def test_broker_close_ends_every_stream():
    from app.events import Broker

    async def scenario():
        b = Broker()
        q = b.subscribe()
        b.publish("job", {"id": "j_1"})
        b.close()
        assert q.get_nowait().startswith("event: job") and q.get_nowait() is None
        assert b.subscribe().get_nowait() is None  # a stream opened during shutdown ends at once

    asyncio.run(scenario())


@mock_aws
def test_fifo_runs_exactly_slots_and_reports_positions(tmp_path):
    make_bucket()
    db, q, folder, events = setup(tmp_path, slots=2)

    async def scenario():
        jobs = [make_job(q, folder, name=f"{n}.png") for n in range(5)]
        views = [await q.submit(j) for j in jobs]
        assert [v["status"] for v in views] == ["processing", "processing", "queued", "queued", "queued"]
        assert [v["position"] for v in views[2:]] == [1, 2, 3]
        queued_events = [m for m in drain(events) if '"queued"' in m]
        assert len(queued_events) == 3 and all(m.startswith("event: job") for m in queued_events)
        await until(lambda: len(STARTED) == 2)
        assert STARTED == [jobs[0]["id"], jobs[1]["id"]]
        GATES[jobs[0]["id"]].set()
        await until(lambda: len(STARTED) == 3)
        assert STARTED[2] == jobs[2]["id"]
        assert q.view(jobs[3]["id"])["position"] == 1
        for j in jobs:
            GATES[j["id"]].set()
        await until(lambda: db.count_jobs() == {"done": 5})
        assert not any(q.tmp_dir.iterdir())
        await q.close()

    asyncio.run(scenario())


@mock_aws
def test_heavy_head_is_not_overtaken(tmp_path):
    make_bucket()
    db, q, folder, _ = setup(tmp_path, slots=2)

    async def scenario():
        a = make_job(q, folder)
        heavy = make_job(q, folder, mp=20, weight=2)
        small = make_job(q, folder)
        for j in (a, heavy, small):
            await q.submit(j)
        await until(lambda: len(STARTED) == 1)
        await asyncio.sleep(0.1)
        assert STARTED == [a["id"]] and q.busy == 1
        GATES[a["id"]].set()
        await until(lambda: len(STARTED) == 2)
        assert STARTED[1] == heavy["id"] and q.busy == 2
        GATES[heavy["id"]].set()
        GATES[small["id"]].set()
        await until(lambda: db.count_jobs() == {"done": 3})
        await q.close()

    asyncio.run(scenario())


@mock_aws
def test_done_job_stores_item_and_emits_item_before_done(tmp_path):
    make_bucket()
    db, q, folder, events = setup(tmp_path, slots=1)

    async def scenario():
        j = make_job(q, folder, name="ảnh.png")
        await q.submit(j)
        GATES[j["id"]].set()
        await until(lambda: db.get_job(j["id"])["status"] == "done")
        items = db.list_items(folder["id"])
        assert len(items) == 1 and items[0]["created_at"] == j["created_at"] and items[0]["signals"] == ["C2PA"]
        assert sorted(all_versions()) == sorted([items[0]["s3_key"], items[0]["thumb_key"]])
        msgs = drain(events)
        item_at = next(i for i, m in enumerate(msgs) if m.startswith("event: item"))
        done_at = next(i for i, m in enumerate(msgs) if m.startswith("event: job") and '"done"' in m)
        assert item_at < done_at
        assert not q.job_dir(j["id"]).exists()
        await q.close()

    asyncio.run(scenario())


@mock_aws
def test_processing_error_cleans_scratch(tmp_path):
    make_bucket()
    db, q, folder, _ = setup(tmp_path, slots=1)

    async def scenario():
        j = make_job(q, folder)
        (q.job_dir(j["id"]) / "fail").write_text("1")
        await q.submit(j)
        GATES[j["id"]].set()
        await until(lambda: db.get_job(j["id"])["status"] == "error")
        assert db.get_job(j["id"])["error"] == "hỏng"
        assert not q.job_dir(j["id"]).exists() and q.busy == 0
        await q.close()

    asyncio.run(scenario())


@mock_aws
def test_s3_500_retries_then_errors_and_cleans_scratch(tmp_path, monkeypatch):
    make_bucket()
    calls = []

    def boom(self, *a, **k):
        calls.append(1)
        raise ClientError({"Error": {"Code": "InternalError", "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": 500}}, "PutObject")

    monkeypatch.setattr(Storage, "put_file", boom)
    db, q, folder, _ = setup(tmp_path, slots=1)

    async def scenario():
        j = make_job(q, folder)
        await q.submit(j)
        GATES[j["id"]].set()
        await until(lambda: db.get_job(j["id"])["status"] == "error")
        assert db.get_job(j["id"])["error"] == MSG_UPLOAD
        assert len(calls) == 4  # first try plus three retries
        assert not q.job_dir(j["id"]).exists()
        assert db.list_items(folder["id"]) == [] and all_versions() == []
        await q.close()

    asyncio.run(scenario())
