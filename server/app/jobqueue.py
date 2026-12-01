"""FIFO job queue with weighted slots.

Jobs wait in SQLite in arrival order. A job starts when the head of the queue fits in the free slots (images above 12 MP
weigh two); the head is never overtaken. Processing runs in a process pool; upload runs in a thread. Whatever happens,
the job's scratch directory is removed when the job ends.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections.abc import Callable
from concurrent.futures import Executor, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context
from pathlib import Path
from typing import Any

from . import processor
from .db import Database, now
from .events import Broker
from .views import item_view, job_view

log = logging.getLogger("img.queue")

MSG_FAILED = "Xử lý ảnh lỗi, vui lòng tải lại ảnh."
MSG_MEMORY = "Ảnh quá nặng so với RAM của app, vui lòng tải lại ảnh hoặc tăng RAM."
MSG_UPLOAD = "Không lưu được ảnh lên kho S3, vui lòng tải lại ảnh."


def default_executor(slots: int, threads: int) -> ProcessPoolExecutor:
    return ProcessPoolExecutor(
        max_workers=slots, mp_context=get_context("spawn"), max_tasks_per_child=50,
        initializer=processor.init_worker, initargs=(threads,),
    )


class JobQueue:
    def __init__(
        self,
        db: Database,
        broker: Broker,
        tmp_dir: Path,
        slots: int,
        storage_factory: Callable[[], Any],
        executor_factory: Callable[[], Executor],
        process_fn: Callable[..., processor.Result] = processor.process,
        upload_delays: tuple[float, ...] = (1.0, 3.0, 9.0),
        on_status: Callable[[], None] | None = None,
    ) -> None:
        self.db, self.broker, self.tmp_dir, self.slots = db, broker, tmp_dir, slots
        self.storage_factory, self.executor_factory, self.process_fn = storage_factory, executor_factory, process_fn
        self.upload_delays = upload_delays
        self.on_status = on_status or (lambda: None)
        self.executor = executor_factory()
        self.busy = 0
        self.running: dict[str, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()

    def job_dir(self, job_id: str) -> Path:
        return self.tmp_dir / job_id

    # public
    async def submit(self, job: dict[str, Any]) -> dict[str, Any]:
        """Register an uploaded job (its source file already in job_dir) and start what fits."""
        self.db.insert_job(job)
        await self.kick()
        view = self.view(job["id"])
        if view is not None and view["status"] == "queued":
            # kick() announces jobs it starts; a job that waits is announced here, with its position.
            self.broker.publish("job", view)
            self.on_status()
        assert view is not None
        return view

    def view(self, job_id: str) -> dict[str, Any] | None:
        job = self.db.get_job(job_id)
        if job is None:
            return None
        return job_view(job, self.positions().get(job_id))

    def positions(self) -> dict[str, int]:
        return {j["id"]: n for n, j in enumerate(self.db.queued_jobs(), start=1)}

    async def kick(self) -> None:
        async with self._lock:
            started = False
            for job in self.db.queued_jobs():
                if job["weight"] > self.slots - self.busy:
                    break
                self.busy += job["weight"]
                self.db.update_job(job["id"], status="processing", started_at=now())
                self.running[job["id"]] = asyncio.create_task(self._run(job))
                started = True
            if started:
                self._publish_queue()

    async def close(self) -> None:
        for task in list(self.running.values()):
            task.cancel()
        await asyncio.gather(*self.running.values(), return_exceptions=True)
        self.executor.shutdown(wait=False, cancel_futures=True)

    # internals
    def _publish_job(self, job_id: str) -> None:
        if (view := self.view(job_id)) is not None:
            self.broker.publish("job", view)

    def _publish_queue(self) -> None:
        """Every queued job's position and every running job's state, then the status counters."""
        positions = self.positions()
        for job in self.db.visible_jobs():
            if job["status"] != "error":
                self.broker.publish("job", job_view(job, positions.get(job["id"])))
        self.on_status()

    async def _run(self, job: dict[str, Any]) -> None:
        job_id, work = job["id"], self.job_dir(job["id"])
        source = work / f"source.{job['ext']}"
        try:
            loop = asyncio.get_running_loop()
            try:
                result = await loop.run_in_executor(self.executor, self.process_fn, str(source), str(work), job["ext"])
            except BrokenProcessPool:
                self.executor.shutdown(wait=False, cancel_futures=True)
                self.executor = self.executor_factory()
                raise processor.ProcessingError(MSG_MEMORY) from None
            self.db.update_job(job_id, status="uploading")
            self._publish_job(job_id)
            item = await self._upload(job, result)
            self.db.insert_item(item)
            self.db.update_job(job_id, status="done", item_id=item["id"], finished_at=now())
            self.broker.publish("item", item_view(item))
            self._publish_job(job_id)
            log.info("job %s done", job_id)
        except asyncio.CancelledError:
            raise
        except processor.ProcessingError as exc:
            self._fail(job_id, str(exc), "processing")
        except _UploadFailed:
            self._fail(job_id, MSG_UPLOAD, "upload")
        except Exception as exc:  # noqa: BLE001 - any library failure becomes a job error, never a crash
            self._fail(job_id, MSG_FAILED, type(exc).__name__)
        finally:
            shutil.rmtree(work, ignore_errors=True)
            self.running.pop(job_id, None)
            self.busy -= job["weight"]
            if not asyncio.current_task().cancelling():  # type: ignore[union-attr]
                await self.kick()
                self.on_status()

    def _fail(self, job_id: str, message: str, code: str) -> None:
        log.warning("job %s failed: %s", job_id, code)
        self.db.update_job(job_id, status="error", error=message, finished_at=now())
        self._publish_job(job_id)

    async def _upload(self, job: dict[str, Any], result: processor.Result) -> dict[str, Any]:
        from .db import new_id

        folder = self.db.get_folder(job["folder_id"])
        item_id = new_id("i")
        name = _rename_ext(job["name"], result.ext)
        storage = self.storage_factory()
        key = storage.image_key(job["folder_id"], item_id, result.ext)
        thumb_key = storage.thumb_key(job["folder_id"], item_id)
        content_type = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}[result.ext]
        folder_name = folder["name"] if folder else ""

        def put() -> None:
            storage.put_file(Path(result.path), key, content_type, name, folder_name)
            storage.put_file(Path(result.thumb), thumb_key, "image/webp", name, folder_name)

        for attempt, delay in enumerate((*self.upload_delays, None)):
            try:
                await asyncio.to_thread(put)
                break
            except Exception as exc:  # noqa: BLE001
                log.warning("job %s upload attempt %d failed: %s", job["id"], attempt + 1, type(exc).__name__)
                if delay is None:
                    raise _UploadFailed from None
                await asyncio.sleep(delay)
        return {
            "id": item_id, "folder_id": job["folder_id"], "name": name, "s3_key": key, "thumb_key": thumb_key,
            "size": result.size, "width": result.width, "height": result.height, "signals": result.signals,
            # same sort key as the job, so the finished card takes the job card's place
            "created_at": job["created_at"],
        }


class _UploadFailed(Exception):
    pass


def _rename_ext(name: str, ext: str) -> str:
    stem, dot, old = name.rpartition(".")
    if not dot:
        return f"{name}.{ext}"
    return name if old.lower() == ext or (old.lower() in {"jpg", "jpeg"} and ext in {"jpg", "jpeg"}) else f"{stem}.{ext}"
