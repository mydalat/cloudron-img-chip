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
import json
import logging
import shutil
import time
import weakref
from collections.abc import Callable
from concurrent.futures import Executor, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context
from pathlib import Path
from typing import Any

from . import processor
from .config import Settings
from .db import Database, MusicConflict, new_id, now
from .storage import CONTENT_TYPES
from .events import Broker
from .music_links import LINK_FAILURE_CODES
from .views import item_view, job_view

log = logging.getLogger("img.queue")

MSG_FAILED = "Xử lý ảnh lỗi, vui lòng tải lại ảnh."
MSG_BROKEN = "Tiến trình xử lý bị dừng (thường do thiếu RAM), vui lòng tải lại ảnh."
MSG_UPLOAD = "Không lưu được ảnh lên kho S3, vui lòng tải lại ảnh."
MSG_TIMEOUT = "Ảnh quá thời gian xử lý, vui lòng tải lại ảnh."
GDRIVE_PARALLEL = 2  # Google Drive files downloading at once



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
        settings: Settings | None = None, threads: int = 1,
        fetch_fn: Callable[..., Any] | None = None,
        export_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.db, self.broker, self.tmp_dir, self.slots = db, broker, tmp_dir, slots
        self.storage_factory, self.executor_factory, self.process_fn = storage_factory, executor_factory, process_fn
        self.upload_delays = upload_delays
        self.on_status = on_status or (lambda: None)
        self.job_timeout = job_timeout
        self.settings = settings or Settings()
        self.threads = threads
        self.retry_timers: dict[str, asyncio.TimerHandle] = {}
        self.executor = executor_factory()
        # Pools killed because one of their jobs ran out of time. Held weakly on the pool objects themselves: an id() can be
        # reused by a new pool, which would then be mistaken for a killed one and never replaced when it breaks.
        self._timed_out: weakref.WeakSet[Executor] = weakref.WeakSet()
        self.busy = 0
        # Google Drive downloads run beside processing, never in its slots: fetch_fn(job, work, progress) downloads the
        # file and returns the columns that turn the row into an ordinary job, which then waits in the queue again.
        self.fetch_fn = fetch_fn
        self.fetching = 0
        # Files going up to a Shared Drive also run beside processing: export_fn(job, progress) reads the stored file
        # from S3 and sends it; it returns {"exists": bool} (True: the same file was already there, nothing sent).
        self.export_fn = export_fn
        self.exporting = 0
        self.running: dict[str, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()

    def job_dir(self, job_id: str) -> Path:
        return self.tmp_dir / job_id

    # public
    async def submit(self, job: dict[str, Any], parent: dict[str, Any] | None = None) -> dict[str, Any]:
        """Register an uploaded job (its source file already in job_dir) and start what fits."""
        job_id = self.db.register_jobs(job, parent)
        if job_id != job["id"]:
            shutil.rmtree(self.job_dir(job["id"]), ignore_errors=True)
            if parent:
                shutil.rmtree(self.job_dir(parent["id"]), ignore_errors=True)
        await self.kick()
        view = self.view(job_id)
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

    def views(self, job_ids: list[str]) -> list[dict[str, Any]]:
        """Several job views with one queue-position pass (view() recomputes positions on every call)."""
        queued = self.db.queued_jobs()  # one read gives both the rows still waiting and every position
        positions = {j["id"]: n for n, j in enumerate(queued, start=1)}
        rows = {j["id"]: j for j in queued}
        jobs = [j for i in job_ids if (j := rows.get(i) or self.db.get_job(i)) is not None]
        return [job_view(j, positions.get(j["id"]) if j["status"] == "queued" else None) for j in jobs]

    def positions(self) -> dict[str, int]:
        return {j["id"]: n for n, j in enumerate(self.db.queued_jobs(), start=1)}

    async def kick(self) -> None:
        async with self._lock:
            started = []
            blocked = False  # the head does not fit: later jobs wait (FIFO), but Drive downloads may still start
            for job in self.db.queued_jobs():
                if job.get("kind") == "drive_up":
                    if self.export_fn and self.exporting < max(1, self.settings.gdrive_upload_concurrency):
                        self.exporting += 1
                        self.db.update_job(job["id"], status="processing", stage="drive_up", progress=0, started_at=now(),
                                           error=None, error_code=None)
                        self.running[job["id"]] = asyncio.create_task(self._run_export(job))
                        started.append(job["id"])
                    continue
                if job.get("kind") == "gdrive":
                    if self.fetch_fn and self.fetching < GDRIVE_PARALLEL:
                        self.fetching += 1
                        self.db.update_job(job["id"], status="processing", stage="gdrive", progress=0, started_at=now())
                        self.running[job["id"]] = asyncio.create_task(self._run_fetch(job))
                        started.append(job["id"])
                    continue
                if blocked:
                    continue
                if job.get("depends_on"):
                    parent = self.db.get_job(job["depends_on"])
                    if parent and parent["status"] in {"queued", "processing", "uploading"}:
                        if job["stage"] != "waiting_music":
                            self.db.update_job(job["id"], stage="waiting_music")
                            self._publish_job(job["id"])
                        continue
                    if not parent or parent["status"] != "done":
                        params = json.loads(job["params"])
                        code = (parent or {}).get("error_code") or "music_item_not_found"
                        keep = bool(params.get("link_dependency") and code in LINK_FAILURE_CODES)
                        self._dependency_failed(job, keep, code, (parent or {}).get("error"))
                        continue
                    params = json.loads(job["params"])
                    params["music_item_id"] = parent["item_id"]
                    job["params"] = json.dumps(params)
                    self.db.update_job(job["id"], depends_on=None, params=job["params"])
                if job["weight"] > self.slots - self.busy:
                    blocked = True
                    continue
                self.busy += job["weight"]
                self.db.update_job(job["id"], status="processing", started_at=now())
                self.running[job["id"]] = asyncio.create_task(self._run(job))
                started.append(job["id"])
            for job_id in started:
                self._publish_job(job_id)
            if started:
                self.on_status()

    def _dependency_failed(self, job: dict, keep: bool, code: str, message: str | None) -> None:
        jid = job["id"]
        if keep:
            seconds = self.settings.retry_keep_min * 60
            self.db.update_job(jid, retry_until=time.time() + seconds)
            self.retry_timers[jid] = asyncio.get_running_loop().call_later(seconds, self.expire_retry, jid)
        else:
            shutil.rmtree(self.job_dir(jid), ignore_errors=True)
        self._fail(jid, message or "Không lấy được nhạc. Hãy chọn lại nguồn nhạc.", code)

    def expire_retry(self, jid: str) -> None:
        timer = self.retry_timers.pop(jid, None)
        if timer:
            timer.cancel()
        job = self.db.get_job(jid)
        if job is None or job["status"] == "error":
            shutil.rmtree(self.job_dir(jid), ignore_errors=True)
            if job:
                self.db.update_job(jid, retry_until=None)
                self._publish_job(jid)

    async def close(self) -> None:
        for timer in self.retry_timers.values():
            timer.cancel()
        self.retry_timers.clear()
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
            if job.get("kind", "clean") != "clean":
                await self._run_media(job, source, work)
                return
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
        except MusicConflict:
            self._fail(job_id, "Tên thư mục nhạc đang dùng cho ảnh. Hãy đổi MUSIC_FOLDER_NAME.", "music_folder_conflict")
        except TimeoutError:
            self._fail(job_id, "Xử lý media quá thời gian cho phép.", "media_timeout")
        except processor.ProcessingError as exc:
            self._fail(job_id, str(exc), "processing")
        except _UploadFailed:
            self._fail(job_id, MSG_UPLOAD, "upload")
        except Exception as exc:  # noqa: BLE001 - any library failure becomes a job error, never a crash
            if hasattr(exc, "code") and hasattr(exc, "message"):
                self._fail(job_id, exc.message, exc.code)
            else:
                self._fail(job_id, "Xử lý tệp lỗi, vui lòng tải lại.", type(exc).__name__)
        finally:
            if not requeued:
                shutil.rmtree(work, ignore_errors=True)
            self.running.pop(job_id, None)
            self.busy -= job["weight"]
            if not asyncio.current_task().cancelling():  # type: ignore[union-attr]
                await self.kick()
                self.on_status()

    async def _run_fetch(self, job: dict[str, Any]) -> None:
        job_id, work = job["id"], self.job_dir(job["id"])
        last = [0.0, -1]

        def progress(percent: float) -> None:
            value = min(99, max(0, int(percent)))
            stamp = time.monotonic()
            if value != last[1] and stamp - last[0] >= 1:
                self.db.update_job(job_id, progress=value)
                self._publish_job(job_id)
                last[:] = [stamp, value]

        ready = False
        try:
            columns = await self.fetch_fn(job, work, progress)
            self.db.update_job(job_id, status="queued", stage=None, progress=None, started_at=None, **columns)
            ready = True
            self._publish_job(job_id)
            log.info("job %s fetched from Google Drive", job_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a failed file fails alone, never the batch
            if hasattr(exc, "code") and hasattr(exc, "message"):
                self._fail(job_id, exc.message, exc.code)
            else:
                log.warning("job %s: Drive import failed: %s", job_id, type(exc).__name__)
                self._fail(job_id, "Không nhập được tệp từ Google Drive, thử lại sau.", "gdrive_failed")
        finally:
            if not ready:
                shutil.rmtree(work, ignore_errors=True)
            self.running.pop(job_id, None)
            self.fetching -= 1
            if not asyncio.current_task().cancelling():  # type: ignore[union-attr]
                await self.kick()
                self.on_status()

    async def _run_export(self, job: dict[str, Any]) -> None:
        job_id = job["id"]
        last = [0.0, -1]

        def progress(percent: float) -> None:
            value = min(99, max(0, int(percent)))
            stamp = time.monotonic()
            if value != last[1] and stamp - last[0] >= 1:
                self.db.update_job(job_id, progress=value)
                self._publish_job(job_id)
                last[:] = [stamp, value]

        try:
            result = await self.export_fn(job, progress)
            # Done rows keep no parameters (session, Drive ids); the stage tells whether the file was already there.
            self.db.update_job(job_id, status="done", stage="drive_exists" if result.get("exists") else "done",
                               progress=100, finished_at=now(), params="{}")
            self._publish_job(job_id)
            log.info("job %s: %s", job_id, "already on Drive" if result.get("exists") else "sent to Drive")
        except asyncio.CancelledError:
            raise  # the app is stopping: the row stays active and is queued again at start-up
        except Exception as exc:  # noqa: BLE001 - a failed file fails alone, never the batch
            if hasattr(exc, "code") and hasattr(exc, "message"):
                self._fail(job_id, exc.message, exc.code)
            else:
                log.warning("job %s: Drive upload failed: %s", job_id, type(exc).__name__)
                self._fail(job_id, "Không đưa được tệp lên Google Drive, thử lại sau.", "gdrive_up_failed")
        finally:
            self.running.pop(job_id, None)
            self.exporting -= 1
            if not asyncio.current_task().cancelling():  # type: ignore[union-attr]
                await self.kick()
                self.on_status()

    async def _run_media(self, job: dict, source: Path, work: Path) -> None:
        from . import media_processor as media

        params = json.loads(job["params"])
        jid = job["id"]
        last = [0.0, "", -1]

        def progress(stage: str, percent: float | None = None) -> None:
            value = min(99, max(last[2], 0, int(percent or 0)))
            stamp = time.monotonic()
            if stage != last[1] or (stamp - last[0] >= 1 and value != last[2]):
                self.db.update_job(jid, stage=stage, progress=value)
                self._publish_job(jid)
                last[:] = [stamp, stage, value]

        if params.get("source_url"):
            from .music_links import download
            progress("downloading")
            source, title = await download(params["source_url"], work)
            job["name"] = _music_name(title)
            info = await media.probe(source)
        else:
            info = params["info"]
        duration = info["duration"]
        extract = job["kind"] == "extract"
        limit = self.settings.max_video_s if info["media"] == "video" else self.settings.max_audio_s
        if duration > limit:
            raise media.MediaError("video_too_long" if info["media"] == "video" else "audio_too_long",
                                   "Tệp vượt thời lượng cho phép.")
        threads = max(1, self.threads * job["weight"])
        seconds_per_second = 2.0
        if not extract:
            megapixels = info["width"] * info["height"] / 1_000_000
            width, height = media.reel_size(info["width"], info["height"])
            # Every video with music is encoded once with x264 preset slow at 30 fps, then decoded twice more for the
            # SSIM reference. Measured on 4 CPUs: 4.3 s per second of 1080p SDR, 7 s per second of 4K HLG; this
            # allows 2-4x that.
            encode = width * height / 1_000_000 * media.REEL_FPS / 25
            decode = megapixels * float(media.ratio(info["fps"])) / 25 * (2 if info.get("hdr") else 1)
            seconds_per_second = max(3.0, 3 * encode + decode)
            if megapixels > 2.1:
                # Large videos acquire every slot. Release RAM retained by idle image workers.
                stop_executor(self.executor)
                self.executor = self.executor_factory()
                threads = 1
        deadline = self.settings.video_timeout_s or 60 + seconds_per_second * duration
        async with asyncio.timeout(deadline):
            music = None
            if not extract:
                rows = self.db.get_items([params["music_item_id"]])
                if not rows or rows[0]["media"] != "audio":
                    raise media.MediaError("music_item_not_found", "Bài nhạc không còn trong thư viện.")
                if params["music_start_s"] >= rows[0]["duration"]:
                    raise media.MediaError("invalid", "Điểm bắt đầu phải nằm trong bài nhạc.")
                music = work / "selected.m4a"
                await self._read_music(rows[0], music)
            progress("extracting" if extract else "measuring")
            results = await media.render(source, work, info, music, params, self.settings,
                                         threads, progress)
        self.db.update_job(jid, status="uploading", stage="uploading", progress=99)
        self._publish_job(jid)
        items, files = [], []
        storage = self.storage_factory()
        for index, result in enumerate(results):
            audio = result["media"] == "audio"
            folder = (self.db.music_folder(self.settings.music_folder_name) if audio
                      else self.db.get_folder(job["folder_id"]))
            if not folder:
                raise media.MediaError("not_found", "Thư mục đích không còn.")
            item_id = new_id("i")
            title = job["name"]
            if audio and not params.get("source_url"):
                title = _music_name(info.get("title") or info.get("format", {}).get("tags", {}).get("title", ""))
            name = _rename_ext(title, result["ext"])
            key = storage.image_key(folder["id"], item_id, result["ext"])
            thumb = storage.thumb_key(folder["id"], item_id)
            provenance = params.get("source", "upload")
            if audio and info["media"] == "video" and provenance == "upload":
                provenance = "video"
            item = dict(result, id=item_id, name=name, folder_id=folder["id"], s3_key=key, thumb_key=thumb,
                        source=provenance, source_url=params.get("source_url") or params.get("gdrive_url"), source_note=params.get("source_note"),
                        created_at=job["created_at"], job_id=jid if index == 0 else None)
            items.append(item)
            files.extend([(result["path"], key, CONTENT_TYPES[result["ext"]], name, folder["name"]),
                          (result["thumb"], thumb, "image/webp", name, folder["name"])])
        keys = [entry[1] for entry in files]
        self.db.update_job(jid, pending_keys=json.dumps(keys))

        def put() -> None:
            for path, key, mime, name, folder_name in files:
                storage.put_file(Path(path), key, mime, name, folder_name)

        try:
            for delay in (*self.upload_delays, None):
                transfer = asyncio.create_task(asyncio.to_thread(put))
                try:
                    await asyncio.shield(transfer)
                    break
                except asyncio.CancelledError:
                    with contextlib.suppress(Exception):
                        await transfer
                    raise
                except Exception:
                    if delay is None:
                        raise _UploadFailed from None
                    await asyncio.sleep(delay)
            self.db.finish_items(jid, items)
        except BaseException:
            if await asyncio.to_thread(self._forget, storage, keys):
                self.db.update_job(jid, pending_keys=None)
            raise
        for item in items:
            self.broker.publish("item", item_view(item))
        self._publish_job(jid)

    async def _read_music(self, item: dict, dest: Path) -> None:
        def fetch() -> None:
            with contextlib.closing(self.storage_factory().open(item["s3_key"])) as body, dest.open("wb") as out:
                count = 0
                for chunk in body.iter_chunks(chunk_size=256 * 1024):
                    count += len(chunk)
                    if count > item["size"]:
                        raise ValueError("stored audio size changed")
                    out.write(chunk)
                if count != item["size"]:
                    raise ValueError("incomplete music")
        task = asyncio.create_task(asyncio.to_thread(fetch))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await task
            raise

    def _fail(self, job_id: str, message: str, code: str) -> None:
        log.warning("job %s failed: %s", job_id, code)
        self.db.update_job(job_id, status="error", error=message, error_code=code, finished_at=now())
        self._publish_job(job_id)

    @staticmethod
    def _forget(storage: Any, keys: list[str]) -> bool:
        """Best-effort removal of objects uploaded for a job that did not finish."""
        removed = True
        for key in keys:
            try:
                storage.delete(key)
            except Exception as exc:  # noqa: BLE001
                removed = False
                log.warning("orphan object not removed: %s", type(exc).__name__)
        return removed

    async def _upload(self, job: dict[str, Any], result: processor.Result) -> dict[str, Any]:
        folder = self.db.get_folder(job["folder_id"])
        item_id = new_id("i")
        name = _rename_ext(job["name"], result.ext)
        storage = self.storage_factory()
        key = storage.image_key(job["folder_id"], item_id, result.ext)
        thumb_key = storage.thumb_key(job["folder_id"], item_id)
        folder_name = folder["name"] if folder else ""
        keys = [key, thumb_key]
        raw_params = job.get("params") or "{}"
        params = raw_params if isinstance(raw_params, dict) else json.loads(raw_params)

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
            "source": params.get("source"), "source_url": params.get("gdrive_url"),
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


def _music_name(title: str) -> str:
    from datetime import UTC, datetime
    import re

    cleaned = re.sub(r"[\x00-\x1f\x7f/\\]", " ", str(title or "")).strip()[:110]
    return (cleaned or datetime.now(UTC).strftime("nhac-%y%m%d-%H%M")) + ".m4a"
