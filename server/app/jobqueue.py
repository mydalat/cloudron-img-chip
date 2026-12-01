"""FIFO job queue with weighted slots.

Jobs wait in SQLite in arrival order. A job starts when the head of the queue fits in the free slots (images above 12 MP
weigh two); the head is never overtaken. Processing runs in a process pool, with a time limit; upload runs in a thread.
Whatever happens, the job's scratch directory is removed when the job ends, and objects uploaded for a job that did not
finish are deleted again.

Events: a `job` event is sent when a job is created, starts, uploads, finishes or fails. Queue positions are not
re-sent to every client each time the head moves: clients derive them from FIFO order (GET /api/jobs gives them too).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import weakref
from collections.abc import Callable
from concurrent.futures import Executor, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context
from pathlib import Path
from typing import Any

from . import processor
from .db import Database, new_id, now
from .events import Broker
from .views import item_view, job_view

log = logging.getLogger("img.queue")

MSG_FAILED = "Xử lý ảnh lỗi, vui lòng tải lại ảnh."
MSG_BROKEN = "Tiến trình xử lý bị dừng (thường do thiếu RAM), vui lòng tải lại ảnh."
MSG_UPLOAD = "Không lưu được ảnh lên kho S3, vui lòng tải lại ảnh."
MSG_TIMEOUT = "Ảnh quá thời gian xử lý, vui lòng tải lại ảnh."
CONTENT_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}


def default_executor(slots: int, threads: int) -> ProcessPoolExecutor:
    return ProcessPoolExecutor(
        max_workers=slots, mp_context=get_context("spawn"), max_tasks_per_child=50,
        initializer=processor.init_worker, initargs=(threads,),
    )


def stop_executor(ex: Executor) -> None:
    """Shut a pool down and end its worker processes now; shutdown(wait=False) alone leaves them running."""
    procs = list((getattr(ex, "_processes", None) or {}).values())  # ProcessPoolExecutor's workers; none for threads
    for proc in procs:
        with contextlib.suppress(Exception):
            proc.terminate()
    ex.shutdown(wait=False, cancel_futures=True)
    for proc in procs:
        with contextlib.suppress(Exception):
            proc.join(3)
            if proc.is_alive():
                proc.kill()


class _UploadFailed(Exception):
    pass


class _Requeue(Exception):
    """The job could not run through no fault of its own; the message says why (logged, never shown)."""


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
        job_timeout: float = 300.0,
    ) -> None:
        self.db, self.broker, self.tmp_dir, self.slots = db, broker, tmp_dir, slots
        self.storage_factory, self.executor_factory, self.process_fn = storage_factory, executor_factory, process_fn
        self.upload_delays = upload_delays
        self.on_status = on_status or (lambda: None)
        self.job_timeout = job_timeout
        self.executor = executor_factory()
        # Pools killed because one of their jobs ran out of time. Held weakly on the pool objects themselves: an id() can be
        # reused by a new pool, which would then be mistaken for a killed one and never replaced when it breaks.
        self._timed_out: weakref.WeakSet[Executor] = weakref.WeakSet()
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
        assert view is not None
        if view["status"] == "queued":  # kick() announces the jobs it starts; a job that waits is announced here
            self.broker.publish("job", view)
            self.on_status()
        return view

    def view(self, job_id: str) -> dict[str, Any] | None:
        job = self.db.get_job(job_id)
        if job is None:
            return None
        return job_view(job, self.positions().get(job_id) if job["status"] == "queued" else None)

    def positions(self) -> dict[str, int]:
        return {j["id"]: n for n, j in enumerate(self.db.queued_jobs(), start=1)}

    async def kick(self) -> None:
        async with self._lock:
            started = []
            for job in self.db.queued_jobs():
                if job["weight"] > self.slots - self.busy:
                    break
                self.busy += job["weight"]
                self.db.update_job(job["id"], status="processing", started_at=now())
                self.running[job["id"]] = asyncio.create_task(self._run(job))
                started.append(job["id"])
            for job_id in started:
                self._publish_job(job_id)
            if started:
                self.on_status()

    async def close(self) -> None:
        for task in list(self.running.values()):
            task.cancel()
        await asyncio.gather(*self.running.values(), return_exceptions=True)
        stop_executor(self.executor)

    # internals
    def _publish_job(self, job_id: str) -> None:
        if (view := self.view(job_id)) is not None:
            self.broker.publish("job", view)

    def _replace_executor(self, broken: Executor, kill: bool = False) -> None:
        """Swap a broken pool once: a second job failing with the same pool must not shut down its replacement."""
        if self.executor is not broken:
            return
        if kill:
            self._timed_out.add(broken)
            stop_executor(broken)
        else:
            broken.shutdown(wait=False, cancel_futures=True)
        self.executor = self.executor_factory()

    async def _process(self, job: dict[str, Any], source: Path, work: Path) -> processor.Result:
        ex = self.executor
        try:
            future = asyncio.get_running_loop().run_in_executor(ex, self.process_fn, str(source), str(work), job["ext"])
        except (BrokenProcessPool, RuntimeError):
            # The pool broke before this job reached it (shutdown or a dead worker): not this job's fault.
            self._replace_executor(ex)
            raise _Requeue("pool broke before the job started") from None
        try:
            return await asyncio.wait_for(future, self.job_timeout)
        except TimeoutError:
            # A stuck worker holds a slot for ever: kill the pool's processes and start a fresh pool. Other jobs that
            # were running in that pool go back to the queue (see _Requeue); only this one is reported.
            self._replace_executor(ex, kill=True)
            raise processor.ProcessingError(MSG_TIMEOUT) from None
        except BrokenProcessPool:
            if ex in self._timed_out:
                raise _Requeue("pool killed after another job's timeout") from None
            self._replace_executor(ex)
            raise processor.ProcessingError(MSG_BROKEN) from None
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():  # type: ignore[union-attr]
                raise  # the app is shutting down
            if ex in self._timed_out:
                raise _Requeue("pool killed after another job's timeout") from None
            # The pool was shut down under this job (replaced after another job broke it).
            raise processor.ProcessingError(MSG_BROKEN) from None

    async def _run(self, job: dict[str, Any]) -> None:
        job_id, work = job["id"], self.job_dir(job["id"])
        source = work / f"source.{job['ext']}"
        requeued = False
        try:
            result = await self._process(job, source, work)
            self.db.update_job(job_id, status="uploading")
            self._publish_job(job_id)
            item = await self._upload(job, result)
            self.broker.publish("item", item_view(item))
            self._publish_job(job_id)
            log.info("job %s done", job_id)
        except asyncio.CancelledError:
            raise
        except _Requeue as why:
            # Back to the queue with its file and its place (seq is unchanged, so it is first again).
            requeued = True
            self.db.update_job(job_id, status="queued", started_at=None)
            self._publish_job(job_id)
            log.info("job %s requeued: %s", job_id, why)
        except processor.ProcessingError as exc:
            self._fail(job_id, str(exc), "processing")
        except _UploadFailed:
            self._fail(job_id, MSG_UPLOAD, "upload")
        except Exception as exc:  # noqa: BLE001 - any library failure becomes a job error, never a crash
            self._fail(job_id, MSG_FAILED, type(exc).__name__)
        finally:
            if not requeued:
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

    @staticmethod
    def _forget(storage: Any, keys: list[str]) -> None:
        """Best-effort removal of objects uploaded for a job that did not finish."""
        for key in keys:
            try:
                storage.delete(key)
            except Exception as exc:  # noqa: BLE001
                log.warning("orphan object not removed: %s", type(exc).__name__)

    async def _upload(self, job: dict[str, Any], result: processor.Result) -> dict[str, Any]:
        folder = self.db.get_folder(job["folder_id"])
        item_id = new_id("i")
        name = _rename_ext(job["name"], result.ext)
        storage = self.storage_factory()
        key = storage.image_key(job["folder_id"], item_id, result.ext)
        thumb_key = storage.thumb_key(job["folder_id"], item_id)
        folder_name = folder["name"] if folder else ""
        keys = [key, thumb_key]

        def put() -> None:
            storage.put_file(Path(result.path), key, CONTENT_TYPES[result.ext], name, folder_name)
            storage.put_file(Path(result.thumb), thumb_key, "image/webp", name, folder_name)

        for attempt, delay in enumerate((*self.upload_delays, None)):
            transfer = asyncio.ensure_future(asyncio.to_thread(put))
            try:
                try:
                    await asyncio.shield(transfer)
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.warning("job %s upload attempt %d failed: %s", job["id"], attempt + 1, type(exc).__name__)
                    if delay is None:
                        await asyncio.to_thread(self._forget, storage, keys)  # the image may be stored without its thumbnail
                        raise _UploadFailed from None
                    await asyncio.sleep(delay)
            except asyncio.CancelledError:
                # Shutting down mid-transfer or between attempts: let the thread finish, then remove what it wrote.
                with contextlib.suppress(BaseException):
                    await transfer
                await asyncio.to_thread(self._forget, storage, keys)
                raise
        item = {
            "id": item_id, "folder_id": job["folder_id"], "name": name, "s3_key": key, "thumb_key": thumb_key,
            "size": result.size, "width": result.width, "height": result.height, "signals": result.signals,
            # same sort key as the job, so the finished card takes the job card's place
            "created_at": job["created_at"],
        }
        try:
            self.db.finish_job(job["id"], item)
        except Exception:
            await asyncio.to_thread(self._forget, storage, keys)
            raise
        return item


def _rename_ext(name: str, ext: str) -> str:
    stem, dot, old = name.rpartition(".")
    if not dot:
        return f"{name}.{ext}"
    return name if old.lower() == ext or (old.lower() in {"jpg", "jpeg"} and ext in {"jpg", "jpeg"}) else f"{stem}.{ext}"
