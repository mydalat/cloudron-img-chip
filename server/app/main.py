"""img.chip HTTP app: the API of plans' api-contract.md and the built web interface.

Cloudron's proxyAuth signs users in before any request reaches the app (the health check is called directly by the
platform). Requests that change data must carry the app's own Origin. Errors are {"error": code, "message": Vietnamese}.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import re
import shutil
import sqlite3
import threading
import time
import unicodedata
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import housekeeping
from .config import MAX_MEGAPIXELS, VERSION, Resources, Settings, job_weight
from .db import Database, FolderMissing, new_id, now
from .events import Broker
from .faces import face_for
from .jobqueue import JobQueue, default_executor
from .storage import Storage
from .uploads import HEADER_ALLOWANCE, BadUpload, ClientGone, UploadTooLarge, receive_file
from .views import folder_view, item_view
from .zips import ZIP_MAX_ITEMS, Entry, ZipResponse, Zips, ZipUnavailable, unique_names, zip_chunks

log = logging.getLogger("img.api")

NAME_MAX = 120
CLIENT_ID = re.compile(r"[A-Za-z0-9-]{1,64}")  # browser-side upload id (a UUID)
BATCH_MAX = 500  # ids per rename/delete request; the interface sends larger selections in several requests
FOLDERS_MAX = 100  # folders per bulk delete request
S3_DELETE_WORKERS = 8  # parallel single-object deletes (each is one short S3 request)
S3_ERRORS_IN_A_ROW = 3  # this many failed image deletes in a row: the store is taken as unreachable
DELETE_CHUNK = 50  # images per chunk; a chunk's rows are removed in one transaction once its objects are gone
DELETE_BUDGET_S = 45.0  # a bulk delete answers within this, before the proxy cuts the request
PING_SECONDS = 15
FORMATS = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp", "HEIF": "heic", "AVIF": "avif"}

try:  # HEIC/HEIF decoding for uploads from phones
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover
    pass


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        self.status, self.code, self.message = status, code, message


NOT_FOUND = ApiError(404, "not_found", "Không tìm thấy.")
FOLDER_GONE = ApiError(404, "not_found", "Thư mục không còn, có thể vừa bị xoá.")
ZIP_BUSY = ApiError(429, "busy", "Đang có lượt tải ZIP khác, thử lại sau ít phút.")
ZIP_S3_DOWN = ApiError(502, "s3_unavailable", "Kho ảnh không phản hồi, thử lại sau.")
S3_MISSING = ApiError(503, "s3_not_configured", "Chưa cấu hình S3: đặt S3_ENDPOINT, S3_BUCKET trong env.sh và key bằng cloudron env set.")


def clean_name(raw: str) -> str:
    """Display name: no path parts, no control characters, NFC, at most 120 characters (extension kept)."""
    name = unicodedata.normalize("NFC", raw.replace("\\", "/").rsplit("/", 1)[-1])
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    if len(name) > NAME_MAX:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: NAME_MAX - len(ext) - 1] + "." + ext) if dot and len(ext) <= 10 else name[:NAME_MAX]
    return name


def download_name(name: str) -> str:
    """Name a downloaded file gets: "_new" before the extension ("chip.png" -> "chip_new.png"), or at the end without one."""
    stem, dot, ext = name.rpartition(".")
    if dot and stem and ext and len(ext) <= 10:
        return f"{stem}_new.{ext}"
    return f"{name}_new"


def valid_name(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ApiError(422, "invalid", "Tên không hợp lệ.")
    if len(raw.strip()) > NAME_MAX:
        raise ApiError(422, "invalid", f"Tên dài quá {NAME_MAX} ký tự.")
    name = clean_name(raw)
    if not name:
        raise ApiError(422, "invalid", "Tên không được để trống.")
    return name


def disk_free_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / 1024**3


class FolderIn(BaseModel):
    name: str


class RenameEntry(BaseModel):
    id: str
    name: str


class RenameIn(BaseModel):
    items: list[RenameEntry] = Field(max_length=BATCH_MAX)


class DeleteIn(BaseModel):
    ids: list[str] = Field(max_length=BATCH_MAX)


class FoldersDeleteIn(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=FOLDERS_MAX)


class ZipIn(BaseModel):
    folder_id: str
    ids: list[str] = Field(min_length=1, max_length=ZIP_MAX_ITEMS)


def create_app(
    settings: Settings | None = None,
    resources: Resources | None = None,
    executor_factory: Callable[[], Executor] | None = None,
) -> FastAPI:
    state: dict[str, Any] = {}
    receiving: collections.Counter[str] = collections.Counter()  # uploads whose body is arriving, per folder
    receiving_lock = threading.Lock()
    deleting: set[str] = set()  # folders whose images are being removed: no new upload may start in them
    zips = Zips()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        s = settings or Settings.from_env()
        res = resources or Resources.detect(s)
        db = Database(s.db_path)
        db.migrate()
        failed = housekeeping.on_startup(db, s.tmp_dir)
        broker = Broker()
        storage = Storage(s) if s.s3_configured else None
        state.update(settings=s, resources=res, db=db, broker=broker, storage=storage, last_status=None)
        queue = JobQueue(
            db, broker, s.tmp_dir, res.slots,
            storage_factory=lambda: state["storage"],
            executor_factory=executor_factory or (lambda: default_executor(res.slots, res.onnx_threads)),
            on_status=publish_status, job_timeout=s.job_timeout_s,
        )
        state["queue"] = queue
        log.info("img.chip %s: %d slots (%d MB, %d CPUs), s3 %s, %d unfinished jobs failed at start-up",
                 VERSION, res.slots, res.mem_mb, res.cpus, "configured" if storage else "not configured", failed)
        sweeper = asyncio.create_task(sweep_hourly())
        try:
            yield
        finally:
            broker.close()
            sweeper.cancel()
            await queue.close()

    async def sweep_hourly() -> None:
        while True:
            await asyncio.sleep(3600)
            try:
                housekeeping.sweep_unowned(state["db"], state["settings"].tmp_dir)
            except Exception as exc:  # noqa: BLE001 - keep sweeping next hour
                log.warning("hourly sweep failed: %s", type(exc).__name__)

    def status() -> dict[str, Any]:
        s: Settings = state["settings"]
        res: Resources = state["resources"]
        counts = state["db"].count_jobs()
        return {
            "version": VERSION, "s3_configured": s.s3_configured, "slots": res.slots, "mem_mb": res.mem_mb,
            "cpus": res.cpus, "free_disk_gb": round(disk_free_gb(s.tmp_dir), 1), "max_upload_mb": s.max_upload_mb,
            "running": counts.get("processing", 0) + counts.get("uploading", 0), "queued": counts.get("queued", 0),
        }

    def publish_status() -> None:
        st = status()
        key = (st["running"], st["queued"], st["s3_configured"])
        if key != state["last_status"]:
            state["last_status"] = key
            state["broker"].publish("status", st)

    def require_origin(request: Request) -> None:
        origin = state["settings"].app_origin
        if not origin or request.headers.get("origin", "").rstrip("/") != origin:
            raise ApiError(403, "bad_origin", "Yêu cầu không đến từ trang của app.")

    def storage() -> Storage:
        if state["storage"] is None:
            raise S3_MISSING
        return state["storage"]

    def folder_or_404(folder_id: str) -> dict[str, Any]:
        folder = state["db"].get_folder(folder_id)
        if folder is None:
            raise NOT_FOUND
        return folder

    def items_or_404(ids: list[str]) -> list[dict[str, Any]]:
        items = state["db"].get_items(ids)
        if len(items) != len(set(ids)):
            raise NOT_FOUND
        return items

    app = FastAPI(title="img.chip", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.zips = zips
    mutating = [Depends(require_origin)]

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse({"error": exc.code, "message": exc.message}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, __: RequestValidationError) -> JSONResponse:
        return JSONResponse({"error": "invalid", "message": "Dữ liệu gửi lên không hợp lệ."}, status_code=422)

    @app.get("/api/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/status")
    def get_status() -> dict[str, Any]:
        return status()

    @app.get("/api/folders")
    def list_folders() -> dict[str, Any]:
        return {"folders": [folder_view(f) for f in state["db"].list_folders()]}

    # Mutations other tabs must see: the blocking work (SQLite, S3) runs in the request threadpool, the event is published
    # on the loop afterwards (Broker.publish is not thread-safe).
    @app.post("/api/folders", status_code=201, dependencies=mutating)
    async def create_folder(body: FolderIn) -> dict[str, Any]:
        name = valid_name(body.name)
        db: Database = state["db"]

        def create() -> dict[str, Any]:
            try:
                return folder_view(db.create_folder(name, face_for(name, db.used_faces())))
            except sqlite3.IntegrityError:
                raise ApiError(409, "name_taken", f"Đã có thư mục «{name}».") from None

        view = await run_in_threadpool(create)
        state["broker"].publish("folder", view)
        return view

    @app.delete("/api/folders/{folder_id}", status_code=204, dependencies=mutating)
    async def delete_folder(folder_id: str) -> Response:
        """Only an empty folder: no image and no unfinished job. Nothing to remove from S3."""
        def delete() -> str:
            with receiving_lock:
                if folder_id in deleting:
                    return "deleting"
                return state["db"].delete_empty_folder(folder_id, receiving=receiving[folder_id] > 0)

        result = await run_in_threadpool(delete)
        if result == "missing":
            raise NOT_FOUND
        if result == "has_images":
            raise ApiError(409, "folder_not_empty", "Thư mục còn ảnh, xoá ảnh trước.")
        if result == "in_progress":
            raise ApiError(409, "folder_busy", "Thư mục đang có ảnh tải lên hoặc đang xử lý, thử lại sau.")
        if result == "deleting":
            raise ApiError(409, "folder_deleting", "Thư mục đang được xoá.")
        state["broker"].publish("folder_deleted", {"id": folder_id})
        return Response(status_code=204)

    @app.post("/api/folders/delete", dependencies=mutating)
    async def delete_folders(body: FoldersDeleteIn) -> dict[str, Any]:
        """Folders with every image in them.

        Skipped, never cancelled: a folder with an unfinished job or a file arriving (folder_busy), one another request
        is deleting (folder_deleting), an unknown id (not_found). Failed, with what is left kept for another try: S3
        refusing images (s3_error), S3 unreachable (s3_unavailable: 3 errors in a row stop the folder and the request),
        or the time budget spent (timeout), so the answer always comes before the proxy gives up."""
        deleted: list[str] = []
        skipped: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []
        gone_items: list[dict[str, Any]] = []  # kept here: an error part-way still announces what was removed
        deadline = time.monotonic() + DELETE_BUDGET_S

        def remove_images(st: Storage, db: Database, items: list[dict[str, Any]]) -> tuple[str, int, str]:
            """Delete images in chunks; each chunk's rows go in one transaction once its objects are gone.
            Returns (outcome, errors, first error name); outcome is ok, s3_error, s3_unavailable or timeout."""
            guard = threading.Lock()
            errors = {"n": 0, "row": 0, "first": ""}
            stop = threading.Event()

            def one(item: dict[str, Any]) -> bool:
                if stop.is_set() or time.monotonic() > deadline:
                    return False
                try:
                    st.delete_quick(item["s3_key"])
                    st.delete_quick(item["thumb_key"])
                except Exception as exc:  # noqa: BLE001 - the row stays so the folder can be deleted again later
                    with guard:
                        errors["n"] += 1
                        errors["row"] += 1
                        errors["first"] = errors["first"] or type(exc).__name__
                        if errors["row"] >= S3_ERRORS_IN_A_ROW:
                            stop.set()
                    return False
                with guard:
                    errors["row"] = 0
                return True

            with ThreadPoolExecutor(max_workers=S3_DELETE_WORKERS) as pool:
                for start in range(0, len(items), DELETE_CHUNK):
                    chunk = items[start:start + DELETE_CHUNK]
                    done = [item for item, ok in zip(chunk, pool.map(one, chunk)) if ok]
                    db.delete_items([i["id"] for i in done])
                    gone_items.extend(done)
                    if stop.is_set():
                        return "s3_unavailable", errors["n"], errors["first"]
                    if time.monotonic() > deadline:
                        return "timeout", errors["n"], errors["first"]
            return ("s3_error" if errors["n"] else "ok"), errors["n"], errors["first"]

        def run() -> None:
            st, db = storage(), state["db"]
            ids = list(dict.fromkeys(body.ids))
            for n, folder_id in enumerate(ids):
                if time.monotonic() > deadline:
                    failed.extend({"id": rest, "reason": "timeout"} for rest in ids[n:])
                    return
                with receiving_lock:
                    activity = db.folder_activity(folder_id)
                    if activity != "missing" and folder_id in deleting:
                        activity = "deleting"
                    elif activity == "idle" and receiving[folder_id] > 0:
                        activity = "in_progress"
                    if activity == "idle":
                        deleting.add(folder_id)  # this request's mark: only this request removes it
                if activity != "idle":
                    reason = {"missing": "not_found", "deleting": "folder_deleting", "in_progress": "folder_busy"}[activity]
                    skipped.append({"id": folder_id, "reason": reason})
                    continue
                try:
                    outcome, errors, first = remove_images(st, db, db.list_items(folder_id))
                    if errors:
                        log.warning("folder %s: %d image deletes failed (%s), outcome %s", folder_id, errors, first, outcome)
                    if outcome != "ok":
                        failed.append({"id": folder_id, "reason": outcome})
                        if outcome == "s3_unavailable":  # the store is down: do not try the next folders
                            failed.extend({"id": rest, "reason": "s3_unavailable"} for rest in ids[n + 1:])
                            return
                        continue
                    # Marked and idle: no job could start meanwhile, nor another delete, so this is "deleted".
                    result = db.delete_empty_folder(folder_id)
                    if result == "deleted":
                        deleted.append(folder_id)
                    else:
                        skipped.append({"id": folder_id, "reason": "not_found" if result == "missing" else "folder_busy"})
                finally:
                    with receiving_lock:
                        deleting.discard(folder_id)

        try:
            await run_in_threadpool(run)
        finally:
            for folder_id, group in by_folder(gone_items).items():
                state["broker"].publish("items_deleted", {"folder_id": folder_id, "ids": [i["id"] for i in group]})
            for folder_id in deleted:
                state["broker"].publish("folder_deleted", {"id": folder_id})
        if deleted or gone_items or failed:
            log.info("bulk delete: %d folders and %d images deleted, %d skipped, %d failed", len(deleted), len(gone_items),
                     len(skipped), len(failed))
        return {"deleted": deleted, "skipped": skipped, "failed": failed}

    @app.get("/api/folders/{folder_id}/items")
    def list_items(folder_id: str) -> dict[str, Any]:
        folder_or_404(folder_id)
        return {"items": [item_view(i) for i in state["db"].list_items(folder_id)]}

    @app.post("/api/folders/{folder_id}/uploads", status_code=202, dependencies=mutating)
    async def upload(folder_id: str, request: Request) -> dict[str, Any]:
        # A folder receiving a file cannot be deleted (delete_folder): counted from before its existence check until the
        # job is registered (or the upload is refused), under the same lock the deletion holds through its transaction.
        await run_in_threadpool(begin_receiving, folder_id)
        try:
            return await receive_upload(folder_id, request)
        finally:
            await run_in_threadpool(end_receiving, folder_id)

    def begin_receiving(folder_id: str) -> None:
        with receiving_lock:
            if folder_id in deleting:
                raise FOLDER_GONE
            receiving[folder_id] += 1
        try:
            folder_or_404(folder_id)
        except BaseException:
            end_receiving(folder_id)
            raise

    def end_receiving(folder_id: str) -> None:
        with receiving_lock:
            receiving[folder_id] -= 1
            if receiving[folder_id] <= 0:
                del receiving[folder_id]

    async def receive_upload(folder_id: str, request: Request) -> dict[str, Any]:
        # Every check runs before the body is read: nothing reaches the disk for a request that will be refused.
        s: Settings = state["settings"]
        storage()
        if disk_free_gb(s.tmp_dir) < s.min_free_disk_gb:
            raise ApiError(507, "disk_full", "Ổ đĩa tạm của app sắp đầy, thử lại sau ít phút.")
        limit = s.max_upload_mb * 1024 * 1024
        too_large = ApiError(413, "too_large", f"Ảnh vượt {s.max_upload_mb} MB.")
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit + HEADER_ALLOWANCE:
            raise too_large
        job_id = new_id("j")
        work = s.tmp_dir / job_id
        work.mkdir(parents=True)
        raw = work / "upload"
        try:
            try:
                filename, written, fields = await receive_file(request, raw, limit)
            except UploadTooLarge:
                raise too_large from None
            except BadUpload:
                raise ApiError(422, "invalid", "Yêu cầu tải lên không hợp lệ hoặc thiếu tệp ảnh.") from None
            except ClientGone:
                log.info("upload %s: client disconnected", job_id)
                raise ApiError(400, "invalid", "Kết nối bị ngắt khi đang tải ảnh lên.") from None
            ext, megapixels = await asyncio.to_thread(inspect_image, raw)
            raw.rename(work / f"source.{ext}")
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
        name = clean_name(filename) or f"anh.{ext}"
        client_upload_id = fields.get("client_upload_id") or None
        if client_upload_id is not None and not CLIENT_ID.fullmatch(client_upload_id):
            shutil.rmtree(work, ignore_errors=True)
            raise ApiError(422, "invalid", "Mã lượt tải không hợp lệ.")
        res: Resources = state["resources"]
        job = {"id": job_id, "folder_id": folder_id, "name": name, "size": written, "megapixels": round(megapixels, 2),
               "weight": job_weight(megapixels, res.slots), "ext": ext, "created_at": now(), "client_upload_id": client_upload_id}
        try:
            view = await state["queue"].submit(job)
        except FolderMissing:
            shutil.rmtree(work, ignore_errors=True)
            raise FOLDER_GONE from None
        log.info("job %s queued (%.1f MP)", job_id, megapixels)
        return view

    def inspect_image(path: Path) -> tuple[str, float]:
        """Trust the bytes, not the browser: Pillow must recognise one of the supported formats."""
        not_image = ApiError(415, "not_image", "Tệp không phải ảnh PNG, JPEG, WebP, HEIC hay AVIF.")
        try:
            with Image.open(path) as img:
                fmt, (w, h) = img.format, img.size
        except Exception:  # noqa: BLE001
            raise not_image from None
        if fmt not in FORMATS:
            raise not_image
        megapixels = w * h / 1e6
        if megapixels > MAX_MEGAPIXELS:
            raise ApiError(415, "not_image", f"Ảnh {megapixels:.0f} MP vượt giới hạn {MAX_MEGAPIXELS:.0f} MP.")
        return FORMATS[fmt], megapixels

    @app.get("/api/jobs")
    def list_jobs(client_upload_id: str | None = None) -> dict[str, Any]:
        """Unfinished jobs and errors; with ?client_upload_id=a,b: the jobs (any status, done included) of those uploads."""
        q: JobQueue = state["queue"]
        positions = q.positions()
        from .views import job_view

        if client_upload_id is not None:
            ids = [i for i in client_upload_id.split(",") if i]
            if len(ids) > BATCH_MAX or not all(CLIENT_ID.fullmatch(i) for i in ids):
                raise ApiError(422, "invalid", "Danh sách mã lượt tải không hợp lệ.")
            rows = state["db"].jobs_by_client_ids(ids)
        else:
            rows = state["db"].visible_jobs()
        return {"jobs": [job_view(j, positions.get(j["id"])) for j in rows]}

    @app.delete("/api/jobs/{job_id}", status_code=204, dependencies=mutating)
    def dismiss_job(job_id: str) -> Response:
        job = state["db"].get_job(job_id)
        if job is None:
            raise NOT_FOUND
        if job["status"] != "error":
            raise ApiError(422, "invalid", "Chỉ bỏ được ảnh bị lỗi.")
        state["db"].delete_job(job_id)
        return Response(status_code=204)

    def by_folder(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault(row["folder_id"], []).append(row)
        return groups

    @app.post("/api/items/rename", dependencies=mutating)
    async def rename_items(body: RenameIn) -> dict[str, Any]:
        names = {e.id: valid_name(e.name) for e in body.items}

        # Each image is written on its own: an error part-way (a locked database) leaves the earlier ones renamed, so
        # those are announced anyway before the error goes on.
        renamed: list[dict[str, Any]] = []

        def rename() -> None:
            items = items_or_404(list(names))
            st, db = storage(), state["db"]
            for item in items:
                folder = db.get_folder(item["folder_id"]) or {"name": ""}
                try:
                    st.set_name(item["s3_key"], names[item["id"]], folder["name"])
                except Exception as exc:  # noqa: BLE001 - the index is the source of the shown name; S3 metadata is the backup
                    log.warning("item %s: name metadata not updated: %s", item["id"], type(exc).__name__)
                db.rename_item(item["id"], names[item["id"]])
                renamed.append(item_view({**item, "name": names[item["id"]]}))

        try:
            await run_in_threadpool(rename)
        finally:
            for folder_id, group in by_folder(renamed).items():
                state["broker"].publish("items_renamed", {"folder_id": folder_id, "items": group})
        return {"items": renamed}

    @app.post("/api/items/delete", dependencies=mutating)
    async def delete_items(body: DeleteIn) -> dict[str, Any]:
        deleted: list[dict[str, Any]] = []  # kept here: an error part-way still announces the images already deleted

        def delete() -> None:
            items = items_or_404(body.ids)
            st, db = storage(), state["db"]
            for item in items:
                try:
                    st.delete(item["s3_key"])
                    st.delete(item["thumb_key"])
                except Exception as exc:  # noqa: BLE001 - keep the row so the user can retry
                    log.warning("item %s: delete failed: %s", item["id"], type(exc).__name__)
                    continue
                db.delete_item(item["id"])
                deleted.append(item)

        try:
            await run_in_threadpool(delete)
        finally:
            for folder_id, group in by_folder(deleted).items():
                state["broker"].publish("items_deleted", {"folder_id": folder_id, "ids": [i["id"] for i in group]})
        return {"deleted": [i["id"] for i in deleted]}

    def redirect(url: str, cache: bool) -> RedirectResponse:
        headers = {"Cache-Control": "private, max-age=300"} if cache else {"Cache-Control": "no-store"}
        return RedirectResponse(url, status_code=302, headers=headers)

    @app.get("/api/items/{item_id}/thumb")
    def thumb(item_id: str) -> RedirectResponse:
        item = items_or_404([item_id])[0]
        return redirect(storage().presign(item["thumb_key"]), cache=True)

    @app.get("/api/items/{item_id}/download")
    def download(item_id: str) -> RedirectResponse:
        item = items_or_404([item_id])[0]
        return redirect(storage().presign(item["s3_key"], download_name(item["name"])), cache=False)

    @app.post("/api/zips", status_code=201, dependencies=mutating)
    def create_zip(body: ZipIn) -> dict[str, Any]:
        """A ticket for one archive of images of one folder; ids of other folders are left out. Sends nothing yet."""
        storage()
        folder = folder_or_404(body.folder_id)
        by_id = {i["id"]: i for i in state["db"].list_items(folder["id"])}
        items = [by_id[i] for i in dict.fromkeys(body.ids) if i in by_id]  # the order the client shows them in
        if not items:
            raise ApiError(404, "not_found", "Các ảnh đã chọn không còn.")
        names = unique_names([download_name(i["name"]) for i in items])
        entries = [Entry(i["id"], i["s3_key"], n, i["created_at"]) for i, n in zip(items, names, strict=True)]
        token = zips.create(f"{folder['name']}_new.zip", entries)
        if token is None:
            raise ZIP_BUSY
        return {"url": f"/api/zips/{token}", "count": len(items), "size": sum(i["size"] for i in items)}

    @app.get("/api/zips/{token}")
    def get_zip(token: str) -> ZipResponse:
        st = storage()  # before the ticket is taken: without S3 it stays usable
        ticket = zips.claim(token)
        if ticket is None:
            raise NOT_FOUND
        try:
            return ZipResponse(zip_chunks(st, ticket.entries), ticket.filename, zips.release)
        except ZipUnavailable:
            raise ZIP_S3_DOWN from None  # the slot is back; the hidden frame shows this message

    @app.get("/api/events")
    async def events(request: Request) -> StreamingResponse:
        broker: Broker = state["broker"]
        q = broker.subscribe()

        async def stream() -> AsyncIterator[str]:
            try:
                yield ": connected\n\n"
                while not await request.is_disconnected():
                    try:
                        message = await asyncio.wait_for(q.get(), PING_SECONDS)
                    except TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if message is None:  # app shutting down
                        return
                    yield message
            finally:
                broker.unsubscribe(q)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def api_unknown(path: str) -> None:
        raise NOT_FOUND

    @app.middleware("http")
    async def fresh_index(request: Request, call_next: Callable[[Request], Any]) -> Response:
        # index.html names the hashed asset files of one build: never serve a stale copy after an update.
        response = await call_next(request)
        if request.url.path in ("/", "/index.html"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    web = Path(__import__("os").environ.get("WEB_DIR", "/app/code/web"))
    if web.is_dir():
        app.mount("/", StaticFiles(directory=web, html=True), name="web")
    return app


app = create_app()
