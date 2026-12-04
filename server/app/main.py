"""img.chip HTTP app: the API of plans' api-contract.md and the built web interface.

Cloudron's proxyAuth signs users in before any request reaches the app (the health check is called directly by the
platform). Requests that change data must carry the app's own Origin. Errors are {"error": code, "message": Vietnamese}.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import fcntl
import json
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
from typing import Any, Literal

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import gdrive, housekeeping, media_inputs as inputs
from .media_inputs import ApiError, CLIENT_ID
from .config import VERSION, Resources, Settings, job_weight
from .db import Database, FolderMissing, MusicConflict, OperationConflict, now
from .events import Broker
from .faces import face_for
from .jobqueue import JobQueue, default_executor
from .storage import CONTENT_TYPES, Storage
from .uploads import HEADER_ALLOWANCE, BadUpload, ClientGone, UploadTooLarge, receive_file
from .views import folder_view, item_view
from .zips import ZIP_MAX_ITEMS, Entry, ZipResponse, Zips, ZipUnavailable, unique_names, zip_chunks

log = logging.getLogger("img.api")

NAME_MAX = 120
BATCH_MAX = 500  # ids per rename/delete request; the interface sends larger selections in several requests
FOLDERS_MAX = 100  # folders per bulk delete request
S3_DELETE_WORKERS = 8  # parallel single-object deletes (each is one short S3 request)
S3_ERRORS_IN_A_ROW = 3  # this many failed image deletes in a row: the store is taken as unreachable
DELETE_CHUNK = 50  # images per chunk; a chunk's rows are removed in one transaction once its objects are gone
DELETE_BUDGET_S = 45.0  # a bulk delete answers within this, before the proxy cuts the request
PING_SECONDS = 15
GDRIVE_TIMEOUT_S = 1800.0  # one Drive file must arrive within this
EXPORT_TIMEOUT_S = 3600.0  # one file must reach Drive within this (resumed attempts get a new hour)
DEFAULT_BROKEN = "Thư mục mặc định không dùng được"
SHARED_READERS = 8  # Shared Drive files whose metadata one import reads at once
SEEN_MAX = 20_000  # Shared Drive ids remembered from listings (thumbnails are served for those only)
THUMB_TIMEOUT_S = 20.0
THUMB_TTL_S = 600.0
THUMB_CACHE_BYTES = 16 * 1024 * 1024
PAGE_TOKEN = re.compile(r"[!-~]{1,1024}")  # Drive's opaque page token: printable ASCII, no spaces

try:  # HEIC/HEIF decoding for uploads from phones
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover
    pass


NOT_FOUND = ApiError(404, "not_found", "Không tìm thấy.")
FOLDER_GONE = ApiError(404, "not_found", "Thư mục không còn, có thể vừa bị xoá.")
CLEANUP_PENDING = ApiError(409, "cleanup_pending", "Kho đang chờ dọn tệp chưa lưu xong, thử lại sau.")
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


class LinkIn(BaseModel):
    url: str = Field(max_length=2048)
    note: str = Field(max_length=1024)
    client_upload_id: str | None = Field(default=None, max_length=64)


class DriveIn(BaseModel):
    url: str = Field(max_length=2048)


class DriveImportIn(BaseModel):
    source: Literal["link", "shared"] = "link"  # shared: files the service account sees in a Shared Drive
    url: str = Field(default="", max_length=2048)
    file_ids: list[str] | None = Field(default=None, max_length=gdrive.LIST_MAX)
    music_item_id: str | None = Field(default=None, max_length=64)
    music_job_id: str | None = Field(default=None, max_length=64)
    music_start_s: float | None = None


class RetryIn(BaseModel):
    music_item_id: str | None = None
    music_job_id: str | None = None


class DriveExportIn(BaseModel):
    target_id: str | None = Field(default=None, max_length=200)  # None: each file to the default folder of its type
    drive_id: str | None = Field(default=None, max_length=200)  # the Shared Drive target_id was chosen in
    items: list[str] = Field(default_factory=list, max_length=BATCH_MAX)
    folder_ids: list[str] = Field(default_factory=list, max_length=FOLDERS_MAX)


class ZipIn(BaseModel):
    folder_id: str
    ids: list[str] = Field(min_length=1, max_length=ZIP_MAX_ITEMS)


def create_app(
    settings: Settings | None = None,
    resources: Resources | None = None,
    executor_factory: Callable[[], Executor] | None = None,
    gdrive_transport: gdrive.Transport | None = None,
) -> FastAPI:
    state: dict[str, Any] = {}
    receiving: collections.Counter[str] = collections.Counter()  # uploads whose body is arriving, per folder
    receiving_lock = threading.Lock()
    space_lock = threading.RLock()  # one lock and one total for every way a file comes in (upload, Drive, music link, retry)
    deleting_items: set[str] = set()
    reservations: dict[str, int] = {}
    deleting: set[str] = set()  # folders whose images are being removed: no new upload may start in them
    zips = Zips()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        s = settings or Settings.from_env()
        res = resources or Resources.detect(s)
        db = Database(s.db_path)
        db.migrate()
        failed = housekeeping.on_startup(db, s.tmp_dir)
        try:
            db.music_folder(s.music_folder_name)
        except MusicConflict:
            log.warning("music folder name conflict; choose another MUSIC_FOLDER_NAME")
        broker = Broker()
        storage = Storage(s) if s.s3_configured else None
        state["drive"] = gdrive.Drive(s.gdrive_api_key, gdrive_transport) if s.gdrive_enabled else None
        account = gdrive.ServiceAccount.from_b64(s.gdrive_sa_json_b64)
        state["drive_sa"] = gdrive.Drive(account, gdrive_transport) if account else None
        state.update(settings=s, resources=res, db=db, broker=broker, storage=storage, last_status=None)
        queue = JobQueue(
            db, broker, s.tmp_dir, res.slots,
            storage_factory=lambda: state["storage"],
            executor_factory=executor_factory or (lambda: default_executor(res.slots, res.onnx_threads)),
            on_status=publish_status, job_timeout=s.job_timeout_s, settings=s, threads=res.onnx_threads,
            fetch_fn=fetch_gdrive, export_fn=export_drive,
        )
        state["queue"] = queue
        await queue.kick()  # Drive files queued again by on_startup
        publish_status()
        log.info("img.chip %s: %d slots (%d MB, %d CPUs), s3 %s, %d unfinished jobs failed at start-up",
                 VERSION, res.slots, res.mem_mb, res.cpus, "configured" if storage else "not configured", failed)
        sweeper = asyncio.create_task(sweep_hourly())
        try:
            yield
        finally:
            broker.close()
            sweeper.cancel()
            await queue.close()
            with contextlib.suppress(asyncio.CancelledError):
                await sweeper

    async def reconcile_uploads() -> None:
        db, st = state["db"], state["storage"]
        if not st:
            return
        for pending in db.pending_uploads():
            job = db.get_job(pending["id"])
            if job and job["status"] == "error":
                cleanup = asyncio.create_task(asyncio.to_thread(JobQueue._forget, st, json.loads(pending["pending_keys"])))
                try:
                    removed = await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    await cleanup
                    raise
                if removed:
                    db.update_job(job["id"], pending_keys=None)

    async def sweep_hourly() -> None:
        while True:
            try:
                await reconcile_uploads()
                await asyncio.to_thread(housekeeping.sweep_unowned, state["db"], state["settings"].tmp_dir)
            except Exception as exc:  # noqa: BLE001 - keep sweeping next hour
                log.warning("hourly sweep failed: %s", type(exc).__name__)
            await asyncio.sleep(3600)

    def music_folder(create: bool = True) -> dict | None:
        try:
            return state["db"].music_folder(state["settings"].music_folder_name, create)
        except MusicConflict:
            if create:
                raise ApiError(409, "music_folder_conflict", "Tên thư mục nhạc đang chứa ảnh. Hãy đổi MUSIC_FOLDER_NAME.") from None
            return None

    def status() -> dict[str, Any]:
        s: Settings = state["settings"]
        res: Resources = state["resources"]
        counts = state["db"].count_jobs()
        return {
            "version": VERSION, "s3_configured": s.s3_configured, "slots": res.slots, "mem_mb": res.mem_mb,
            "music_folder_id": (music_folder(False) or {}).get("id"), "music_folder_name": s.music_folder_name,
            "ytdlp_enabled": s.ytdlp_enabled, "gdrive_enabled": s.gdrive_enabled, "gdrive_max_files": s.gdrive_max_files,
            "gdrive_sa_enabled": state.get("drive_sa") is not None,
            # Only whether a default folder is set: its id stays on the server.
            "gdrive_upload_default_image": bool(s.gdrive_upload_image_folder_id),
            "gdrive_upload_default_video": bool(s.gdrive_upload_video_folder_id),
            "max_video_mb": s.max_video_mb, "max_audio_mb": s.max_audio_mb,
            "cpus": res.cpus, "free_disk_gb": round(disk_free_gb(s.tmp_dir), 1), "max_upload_mb": s.max_upload_mb,
            "running": counts.get("processing", 0) + counts.get("uploading", 0), "queued": counts.get("queued", 0),
        }

    def publish_status() -> None:
        st = status()
        key = (st["running"], st["queued"], st["s3_configured"], st["music_folder_id"])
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

    def ensure_music() -> dict:
        with receiving_lock:
            previous = music_folder(False)
            if previous and previous["id"] in deleting:
                raise ApiError(409, "folder_busy", "Thư mục nhạc đang được xoá.")
            folder = music_folder()
        if not previous:
            state["broker"].publish("folder", folder_view(folder))
            publish_status()
        return folder

    @app.get("/api/music")
    async def get_music() -> dict:
        folder = ensure_music()
        return {"folder_id": folder["id"], "items": [
            {**item_view(i), "source_url": i["source_url"], "source_note": i["source_note"]}
            for i in state["db"].list_items(folder["id"]) if i["media"] == "audio"]}

    @app.post("/api/music/from-url", status_code=202, dependencies=mutating)
    async def from_url(body: LinkIn) -> dict:
        storage()
        folder = ensure_music()
        job = inputs.link_job(folder["id"], body.url, body.note, state["settings"], body.client_upload_id)
        try:
            check_space(job["params"]["reserve"], hold=job["id"])
            with contextlib.ExitStack() as scratch:
                new_job_dir(job, scratch)
                return await submit_checked(job, scratch)
        finally:
            reservations.pop(job["id"], None)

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
        retained: list[str] = []
        def delete() -> str:
            with receiving_lock:
                retained.extend(state["db"].retained_ids(folder_id))
                if folder_id in deleting:
                    return "deleting"
                return state["db"].delete_empty_folder(folder_id, receiving=receiving[folder_id] > 0 or folder_busy(folder_id))

        result = await run_in_threadpool(delete)
        if result == "missing":
            raise NOT_FOUND
        if result == "has_images":
            raise ApiError(409, "folder_not_empty", "Thư mục còn ảnh, xoá ảnh trước.")
        if result == "in_progress":
            raise ApiError(409, "folder_busy", "Thư mục đang có ảnh tải lên hoặc đang xử lý, thử lại sau.")
        if result == "deleting":
            raise ApiError(409, "folder_deleting", "Thư mục đang được xoá.")
        for jid in retained:
            state["queue"].expire_retry(jid)
        state["broker"].publish("folder_deleted", {"id": folder_id})
        publish_status()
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
        dropped_retries: list[str] = []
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
                    elif activity == "idle" and folder_busy(folder_id):
                        activity = "in_progress"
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
                    retained = db.retained_ids(folder_id)
                    result = db.delete_empty_folder(folder_id)
                    if result == "deleted":
                        deleted.append(folder_id)
                        dropped_retries.extend(retained)
                    else:
                        skipped.append({"id": folder_id, "reason": "not_found" if result == "missing" else "folder_busy"})
                finally:
                    with receiving_lock:
                        deleting.discard(folder_id)

        try:
            await run_in_threadpool(run)
        finally:
            for jid in dropped_retries:
                state["queue"].expire_retry(jid)
            for folder_id, group in by_folder(gone_items).items():
                state["broker"].publish("items_deleted", {"folder_id": folder_id, "ids": [i["id"] for i in group]})
            for folder_id in deleted:
                state["broker"].publish("folder_deleted", {"id": folder_id})
        if deleted:
            publish_status()
        if deleted or gone_items or failed:
            log.info("bulk delete: %d folders and %d images deleted, %d skipped, %d failed", len(deleted), len(gone_items),
                     len(skipped), len(failed))
        return {"deleted": deleted, "skipped": skipped, "failed": failed}

    # Google Drive: a public file or one level of a public folder, imported as if each file had been uploaded here.
    def drive_client() -> gdrive.Drive:
        if state.get("drive") is None:
            raise ApiError(503, "gdrive_disabled", "Chưa cấu hình Google Drive.")
        return state["drive"]

    def shared_client() -> gdrive.Drive:
        if state.get("drive_sa") is None:
            raise ApiError(503, "gdrive_sa_disabled", "Chưa cấu hình Shared Drive.")
        return state["drive_sa"]

    async def drive_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return await run_in_threadpool(lambda: fn(*args, **kwargs))
        except gdrive.DriveError as exc:
            raise ApiError(exc.status, exc.code, exc.message) from None

    def drive_ids(*values: str) -> None:
        if not all(gdrive._ID.fullmatch(v) for v in values):
            raise ApiError(422, "invalid", "Mã Google Drive không hợp lệ.")

    def in_music_folder(folder_id: str) -> bool:
        folder = folder_or_404(folder_id)
        music = music_folder(False)
        return music is not None and music["id"] == folder["id"]

    # Shared Drives through the service account: browse one level (or search a drive), see thumbnails, then import.
    # ids listed here (only those get thumbnails) -> the listing's thumbnailLink, None when Drive has no preview
    seen: collections.OrderedDict[str, str | None] = collections.OrderedDict()
    thumb_slots = asyncio.Semaphore(4)
    thumbs: collections.OrderedDict[str, tuple[float, bytes, str]] = collections.OrderedDict()

    def remember(file_id: str, thumb_link: str | None = None) -> None:
        seen[file_id] = thumb_link
        seen.move_to_end(file_id)
        while len(seen) > SEEN_MAX:
            seen.popitem(last=False)

    @app.get("/api/drive/drives")
    async def shared_drives() -> dict[str, Any]:
        drive = shared_client()
        drives = await drive_call(drive.drives, deadline=time.monotonic() + gdrive.LIST_TIMEOUT_S)
        return {"drives": sorted(drives, key=lambda d: d["name"].casefold()), "max_files": state["settings"].gdrive_max_files}

    @app.get("/api/drive/list")
    async def shared_list(drive: str, folder: str = "", q: str = Query("", max_length=100),
                          page: str = Query("", max_length=1024), into: str = "", folders_only: bool = False) -> dict[str, Any]:
        """One page of a Shared Drive folder (folder empty: the drive's root) or of a name search (q) across the drive.
        into: the app folder the files would land in (images are refused in the music folder)."""
        client = shared_client()
        folder = folder or drive
        drive_ids(drive, folder)
        if page and not PAGE_TOKEN.fullmatch(page):
            raise ApiError(422, "invalid", "Trang không hợp lệ.")
        in_music = in_music_folder(into) if into else False
        query = " ".join(q.split())
        deadline = time.monotonic() + gdrive.LIST_TIMEOUT_S
        listing = drive_call(client.level, drive, folder, query, page, deadline=deadline, folders_only=folders_only)
        if query or page:
            (entries, token), crumbs = await listing, []
        else:  # both at once: a deep folder's breadcrumb walks one call per level it does not know yet
            (entries, token), crumbs = await asyncio.gather(listing, drive_call(client.breadcrumb, drive, folder, deadline=deadline))
        items = []
        for entry in entries:
            row = gdrive.classify(entry, music_folder=in_music, limits=drive_limits())
            if not row["id"]:
                continue
            if row["media"] == "folder":  # a folder here is a place to open, not a file to import
                row.update(reason=None, code=None)
            link = entry.get("thumbnailLink")
            thumb = isinstance(link, str) and bool(entry.get("hasThumbnail")) and row["media"] in ("image", "video")
            remember(row["id"], link if thumb else None)
            items.append({**drive_view(row), "modified": entry.get("modifiedTime") if isinstance(entry.get("modifiedTime"), str) else None,
                          "thumb": thumb})
        return {"items": items, "next": token, "breadcrumb": crumbs}

    @app.get("/api/drive/thumb/{file_id}")
    async def shared_thumb(file_id: str) -> Response:
        client = shared_client()
        link = seen.get(file_id)
        if not link:  # never listed here, or Drive has no preview for it
            raise NOT_FOUND
        hit = thumbs.get(file_id)
        if not (hit and hit[0] > time.monotonic()):
            async with thumb_slots:  # a page of previews must not take every worker thread from the rest of the API
                try:
                    data, kind = await drive_call(client.thumbnail, link, deadline=time.monotonic() + THUMB_TIMEOUT_S)
                except ApiError as exc:
                    if exc.status != 404:
                        raise
                    data, kind = b"", ""  # no preview: remembered too, so a missing one is not asked for again
            hit = thumbs[file_id] = (time.monotonic() + THUMB_TTL_S, data, kind)
            thumbs.move_to_end(file_id)
            while sum(len(v[1]) for v in thumbs.values()) > THUMB_CACHE_BYTES or len(thumbs) > SEEN_MAX:
                thumbs.popitem(last=False)
        _, data, kind = hit
        if not data:
            raise NOT_FOUND
        return Response(data, media_type=kind, headers={"Cache-Control": f"private, max-age={int(THUMB_TTL_S)}",
                                                         "X-Content-Type-Options": "nosniff"})

    async def shared_rows(folder_id: str, file_ids: list[str]) -> tuple[list[dict], list[dict]]:
        """Each chosen Shared Drive file read again by the service account: the browser's list is only a choice."""
        client = shared_client()
        s: Settings = state["settings"]
        in_music = in_music_folder(folder_id)
        ids = list(dict.fromkeys(file_ids))
        if not ids:
            raise ApiError(422, "gdrive_nothing", "Chưa chọn tệp nào.")
        if len(ids) > s.gdrive_max_files:
            raise ApiError(422, "gdrive_too_many", f"Mỗi lần nhập tối đa {s.gdrive_max_files} tệp, hãy chọn bớt.")
        drive_ids(*ids)
        deadline = time.monotonic() + gdrive.LIST_TIMEOUT_S

        def one(file_id: str) -> dict | None:
            try:
                return client.metadata(file_id, deadline=deadline, fields="id,name,mimeType,size")
            except gdrive.DriveError as exc:
                if exc.code == gdrive.FORBIDDEN.code:
                    return None
                raise

        def read_all() -> list[dict | None]:
            pool = ThreadPoolExecutor(SHARED_READERS)
            try:
                return list(pool.map(one, ids))
            finally:  # after a hard error the reads not started yet are dropped, not waited for
                pool.shutdown(wait=True, cancel_futures=True)

        metas = await drive_call(read_all)
        rows, skipped = [], []
        for file_id, meta in zip(ids, metas):
            if meta is None:
                skipped.append({"id": file_id, "name": "", "reason": gdrive.FORBIDDEN.message})
                continue
            row = gdrive.classify({**meta, "id": file_id}, music_folder=in_music, limits=drive_limits())
            if row["media"] == "folder":
                row["reason"] = "Thư mục: mở thư mục rồi chọn tệp bên trong."
            rows.append(row)
        if skipped and not any(r["supported"] for r in rows):
            raise ApiError(403, "gdrive_forbidden", gdrive.FORBIDDEN.message)
        return rows, skipped

    def drive_limits() -> dict[str, int]:
        s = state["settings"]
        sizes = {"image": s.max_upload_mb, "video": s.max_video_mb, "audio": s.max_audio_mb}
        return {**{k: v * inputs.MIB for k, v in sizes.items()}, "file": max(sizes.values()) * inputs.MIB}

    async def drive_listing(folder_id: str, url: str) -> tuple[gdrive.Link, dict, list[dict], bool]:
        """(link, the linked entry, its importable candidates, truncated). A file link lists itself."""
        drive = drive_client()
        folder = folder_or_404(folder_id)
        music = music_folder(False)
        in_music = music is not None and music["id"] == folder["id"]
        try:
            link = gdrive.parse_link(url)
            deadline = time.monotonic() + gdrive.LIST_TIMEOUT_S  # metadata and every listing page together
            meta = await run_in_threadpool(drive.metadata, link.id, link.resource_key, deadline=deadline)
            truncated = False
            if meta.get("mimeType") == gdrive.FOLDER_MIME:
                entries, truncated = await run_in_threadpool(
                    lambda: drive.children(link.id, link.resource_key, deadline=deadline))
            else:
                entries = [meta]
        except gdrive.DriveError as exc:
            raise ApiError(exc.status, exc.code, exc.message) from None
        rows = [gdrive.classify(e, music_folder=in_music, limits=drive_limits()) for e in entries]
        return link, meta, [r for r in rows if r["id"]], truncated

    def drive_view(row: dict) -> dict:
        return {k: row[k] for k in ("id", "name", "size", "mime", "media", "supported", "reason", "to_music")}

    @app.post("/api/folders/{folder_id}/drive/inspect", dependencies=mutating)
    async def drive_inspect(folder_id: str, body: DriveIn) -> dict[str, Any]:
        link, meta, rows, truncated = await drive_listing(folder_id, body.url)
        kind = "folder" if meta.get("mimeType") == gdrive.FOLDER_MIME else "file"
        return {"kind": kind, "name": clean_name(str(meta.get("name") or "")), "items": [drive_view(r) for r in rows],
                "truncated": truncated, "max_files": state["settings"].gdrive_max_files}

    @app.post("/api/folders/{folder_id}/drive/import", status_code=202, dependencies=mutating)
    async def drive_import(folder_id: str, body: DriveImportIn) -> dict[str, Any]:
        storage()
        s: Settings = state["settings"]
        skipped: list[dict[str, Any]] = []
        if body.source == "shared":
            rows, skipped = await shared_rows(folder_id, body.file_ids or [])
            single = rows[0] if len(rows) == 1 and not skipped else None
            auth, view_url = "sa", lambda r: f"https://drive.google.com/file/d/{r['id']}/view"
        else:
            if not body.url.strip():
                raise ApiError(422, "invalid", "Thiếu link Google Drive.")
            link, meta, rows, _ = await drive_listing(folder_id, body.url)
            single = None
            if meta.get("mimeType") != gdrive.FOLDER_MIME:
                single = rows[0] if rows else None
                if single is None:
                    raise ApiError(404, "gdrive_not_public", gdrive.NOT_PUBLIC.message)
            if body.file_ids is not None:
                wanted = list(dict.fromkeys(body.file_ids))
                by_id = {r["id"]: r for r in rows}
                skipped += [{"id": i, "name": "", "reason": "Không còn trong thư mục Drive."} for i in wanted if i not in by_id]
                rows = [by_id[i] for i in wanted if i in by_id]
            auth, view_url = "key", lambda r: link.canonical
        if single is not None and not single["supported"]:
            status = {"gdrive_native_doc": 415, "too_large": 413}.get(single["code"], 415)
            raise ApiError(status, single["code"] or "unsupported_media", single["reason"])
        chosen = [r for r in rows if r["supported"]]
        skipped += [{"id": r["id"], "name": r["name"], "reason": r["reason"]} for r in rows if not r["supported"]]
        if not chosen:
            raise ApiError(422, "gdrive_nothing", "Không có tệp nào nhập được từ link này.")
        if len(chosen) > s.gdrive_max_files:
            raise ApiError(422, "gdrive_too_many", f"Mỗi lần nhập tối đa {s.gdrive_max_files} tệp, hãy chọn bớt.")
        music: dict[str, Any] = {k: v for k in ("music_item_id", "music_job_id") if (v := getattr(body, k))}
        music_folder_id = ensure_music()["id"] if music else None
        if music:
            start = inputs.music_start({"music_start_s": body.music_start_s or 0})
            inputs.choose_music(state["db"], music_folder_id, music, start)
            music["music_start_s"] = start
        jobs = []
        for row in chosen:
            # Queued in the open folder: the content read after the download decides where it lands (a track moves to
            # the music folder then); to_music is only the preview's guess from the MIME type or the file name.
            job = inputs.job_record(folder_id, clean_name(row["name"]) or "drive", row["size"])
            params = {"gdrive_id": row["id"], "resource_key": row["resource_key"], "gdrive_url": view_url(row),
                      "music": music, "reserve": int(2.5 * row["size"])}
            if auth == "sa":
                params["auth"] = "sa"
            job.update(kind="gdrive", params=params)
            jobs.append(job)
        db, q = state["db"], state["queue"]

        def register() -> None:
            with contextlib.ExitStack() as scratch:
                for job in jobs:
                    new_job_dir(job, scratch)
                # Same guards as submit_checked: the batch's music must not be deleted between the check and the queue.
                with receiving_lock, space_lock:
                    # Checked and committed under the space lock every intake shares (the rows' reserve counts once
                    # committed), so an import and an upload at once cannot both spend the same free space.
                    check_space(sum(j["params"]["reserve"] for j in jobs))
                    if folder_id in deleting:
                        raise FOLDER_GONE
                    if music_folder_id and music_folder_id in deleting:
                        raise ApiError(409, "folder_busy", "Thư mục nhạc đang được xoá.")
                    item_id = music.get("music_item_id")
                    if item_id and (item_id in deleting_items or not db.get_items([item_id])):
                        raise ApiError(404, "music_item_not_found", "Bài nhạc không còn.")
                    try:
                        db.register_batch(jobs)
                    except FolderMissing:
                        raise FOLDER_GONE from None
                scratch.pop_all()

        await run_in_threadpool(register)
        await q.kick()
        # One position pass for the whole batch, off the event loop; publishing stays on the loop (Broker).
        views = await run_in_threadpool(q.views, [j["id"] for j in jobs])
        for view in views:
            if view["status"] == "queued":
                state["broker"].publish("job", view)
        publish_status()
        log.info("drive import: %d files queued, %d skipped", len(jobs), len(skipped))
        return {"jobs": views, "skipped": skipped}

    async def fetch_gdrive(job: dict, work: Path, progress: Callable[[float], None]) -> dict[str, Any]:
        """Download one queued Drive file, then recognise it exactly as an upload (prepare_upload)."""
        s: Settings = state["settings"]
        params = json.loads(job["params"])
        drive = shared_client() if params.get("auth") == "sa" else drive_client()
        raw = work / "upload"
        expected = max(1, int(job["size"] or 1))
        received = [0]
        stop = gdrive.Stop()
        # The reservation was sized from Drive's byte count: a stream longer than that stops before writing past it.
        limit = min(drive_limits()["file"], expected)
        task = asyncio.create_task(asyncio.to_thread(
            drive.download, params["gdrive_id"], params.get("resource_key"), raw, limit, stop=stop,
            deadline=time.monotonic() + GDRIVE_TIMEOUT_S, progress=lambda n: received.__setitem__(0, n)))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=1)
                progress(received[0] * 100 / expected)
            size = task.result()
        except asyncio.CancelledError:
            stop.set()
            with contextlib.suppress(BaseException):
                await task
            raise
        fresh = inputs.job_record(job["folder_id"], job["name"], size)
        fresh["id"] = job["id"]
        await prepare_upload(fresh, raw, dict(params.get("music") or {}), True, ignore_music=True, audio_to_music=True)
        # As on the upload path: the file is known now, so its real reservation replaces the one guessed from Drive's size.
        check_space(max(0, fresh["params"].get("reserve", 0) - params.get("reserve", 0)))
        raw.rename(work / f"source.{fresh['ext']}")
        return {"folder_id": fresh["folder_id"], "kind": fresh.get("kind", "clean"), "ext": fresh["ext"], "weight": fresh["weight"],
                "megapixels": fresh["megapixels"], "size": size, "depends_on": fresh.get("depends_on"),
                "params": json.dumps({**fresh["params"], "source": "gdrive", "gdrive_url": params["gdrive_url"]},
                                     ensure_ascii=False)}

    # Up to Shared Drives: stored files (as shown in the app, from S3) go into a folder the service account may write to.
    def export_kind(item: dict) -> str:
        return "image" if item.get("media", "image") == "image" else "video"  # tracks follow videos

    def default_folder_id(kind: str) -> str:
        s: Settings = state["settings"]
        return s.gdrive_upload_image_folder_id if kind == "image" else s.gdrive_upload_video_folder_id

    async def default_targets(deadline: float) -> dict[str, dict | None]:
        """Each type's default folder checked on its own: {"image": {...} | {"error": …} | None, "video": …}."""
        client = shared_client()

        async def one(kind: str) -> dict | None:
            folder_id = default_folder_id(kind)
            if not folder_id:
                return None
            if not gdrive._ID.fullmatch(folder_id):
                return {"error": DEFAULT_BROKEN + ": mã thư mục không hợp lệ."}
            try:
                return await drive_call(client.write_target, folder_id, deadline=deadline)
            except ApiError as exc:
                log.warning("default %s upload folder unusable: %s", kind, exc.code)
                return {"error": f"{DEFAULT_BROKEN}: {exc.message}"}

        image, video = await asyncio.gather(one("image"), one("video"))
        return {"image": image, "video": video}

    @app.get("/api/drive/export-defaults")
    async def export_defaults() -> dict[str, Any]:
        """The names of the default folders (never their ids), or why one cannot be used."""
        targets = await default_targets(time.monotonic() + gdrive.LIST_TIMEOUT_S)
        return {k: (None if v is None else {"error": v["error"]} if "error" in v else {"name": v["name"]})
                for k, v in targets.items()}

    @app.post("/api/drive/exports", status_code=202, dependencies=mutating)
    async def drive_export(body: DriveExportIn) -> dict[str, Any]:
        storage()
        client = shared_client()
        s: Settings = state["settings"]
        db = state["db"]
        ids = list(dict.fromkeys(body.items))
        items = db.get_items(ids)
        if len(items) != len(ids):
            raise ApiError(404, "not_found", "Các tệp đã chọn không còn.")
        groups: list[tuple[dict | None, list[dict]]] = [(None, items)] if items else []
        for folder_id in dict.fromkeys(body.folder_ids):
            groups.append((folder_or_404(folder_id), db.list_items(folder_id)[::-1]))  # oldest first, as they arrived
        total = sum(len(rows) for _, rows in groups)
        if not total:
            raise ApiError(422, "gdrive_nothing", "Không có tệp nào để đưa lên Drive.")
        if total > s.gdrive_max_files:
            raise ApiError(422, "gdrive_too_many", f"Mỗi lượt đưa lên Drive tối đa {s.gdrive_max_files} tệp, hãy chọn bớt.")
        deadline = time.monotonic() + gdrive.LIST_TIMEOUT_S
        kinds = {export_kind(i) for _, rows in groups for i in rows}
        if body.target_id is not None:
            if body.drive_id is None:
                raise ApiError(422, "invalid", "Thiếu Shared Drive của thư mục đã chọn.")
            drive_ids(body.target_id, body.drive_id)
            chosen = await drive_call(client.write_target, body.target_id, deadline=deadline)
            if chosen["drive"] != body.drive_id:  # moved to another drive since the dialog listed it
                raise ApiError(gdrive.TARGET_CHANGED.status, gdrive.TARGET_CHANGED.code, gdrive.TARGET_CHANGED.message)
            targets = {k: chosen for k in kinds}
        else:
            defaults = await default_targets(deadline)
            label = {"image": "ảnh", "video": "video và nhạc"}
            for kind in sorted(kinds):
                found = defaults[kind]
                if found is None:
                    raise ApiError(422, "gdrive_no_default", f"Chưa có thư mục mặc định cho {label[kind]}; hãy chọn thư mục.")
                if "error" in found:
                    raise ApiError(422, "gdrive_default_broken", found["error"] + f" (thư mục cho {label[kind]}). Hãy chọn thư mục.")
            targets = {k: defaults[k] for k in kinds}
        jobs: list[dict] = []
        for folder, rows in groups:
            # A whole app folder goes into a folder of the same name inside the destination, made (or found) by the
            # jobs themselves: a refused request leaves nothing behind on Drive, and a retry finds it again.
            sub = (clean_name(folder["name"]) or "img.chip") if folder is not None else None
            for item in rows:
                target = targets[export_kind(item)]
                job = inputs.job_record(item["folder_id"], item["name"], item["size"])
                job.update(kind="drive_up", weight=0, ext=item["s3_key"].rpartition(".")[2],
                           params={"item_id": item["id"], "target": target["id"], "drive": target["drive"],
                                   "folder_name": sub})
                jobs.append(job)
        try:
            await run_in_threadpool(db.register_batch, jobs)
        except FolderMissing:
            raise FOLDER_GONE from None
        q = state["queue"]
        await q.kick()
        views = await run_in_threadpool(q.views, [j["id"] for j in jobs])
        for view in views:
            if view["status"] == "queued":
                state["broker"].publish("job", view)
        publish_status()
        log.info("drive export: %d files queued", len(jobs))
        return {"jobs": views}

    async def export_drive(job: dict, progress: Callable[[float], None]) -> dict[str, Any]:
        """Send one stored file to its Drive folder (see gdrive.Drive.put_file), resuming an earlier session if any."""
        params = json.loads(job["params"])
        client, st, db = shared_client(), storage(), state["db"]
        rows = db.get_items([params["item_id"]])
        if not rows:
            raise ApiError(404, "not_found", "Tệp không còn trong thư mục của app.")
        item = rows[0]
        ext = item["s3_key"].rpartition(".")[2].lower()
        mime = CONTENT_TYPES.get(ext, "application/octet-stream")

        def read(start: int, end: int) -> bytes:
            try:
                return st.read_range(item["s3_key"], start, end)
            except Exception as exc:  # noqa: BLE001 - S3's errors carry request details: name the failure only
                log.warning("job %s: S3 read failed: %s", job["id"], type(exc).__name__)
                raise ApiError(502, "s3_unavailable", "Không đọc được tệp từ kho S3, thử lại sau.") from None

        def remember(saved: dict) -> None:
            params.update(saved)
            db.update_job(job["id"], params=json.dumps(params, ensure_ascii=False))

        sent = [0]
        stop = gdrive.Stop()

        def run() -> dict:
            deadline = time.monotonic() + EXPORT_TIMEOUT_S
            # Checked again on every attempt: the folder may have moved to another drive, gone to the trash, or the
            # account's role changed since it was chosen.
            client.write_target(params["target"], drive_id=params["drive"], deadline=deadline)
            parent = params["target"]
            if params.get("folder_name"):
                parent = client.ensure_folder(parent, params["drive"], params["folder_name"], deadline=deadline)
            size = st.size(item["s3_key"])
            sent[1:] = [size]
            return client.put_file(parent, params["drive"], item["name"], size, mime, read, key=item["id"],
                                   under=params["target"] if params.get("folder_name") else None,
                                   reserved=lambda: db.drive_names(parent, job["id"]),
                                   saved={k: params.get(k) for k in ("session", "drive_name", "parent")},
                                   remember=remember, progress=lambda n: sent.__setitem__(0, n), stop=stop,
                                   deadline=deadline)

        task = asyncio.create_task(asyncio.to_thread(run))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=1)
                if len(sent) > 1 and sent[1]:
                    progress(sent[0] * 100 / sent[1])
            try:
                return task.result()
            except gdrive.DriveError as exc:
                if exc.code in (gdrive.MISMATCH.code, gdrive.TARGET_CHANGED.code):  # that session is spent
                    remember({"session": None, "drive_name": None, "parent": None})
                raise ApiError(exc.status, exc.code, exc.message) from None
        except asyncio.CancelledError:
            stop.set()
            with contextlib.suppress(BaseException):
                await task
            raise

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

    def folder_busy(folder_id: str) -> bool:
        if state["db"].folder_has_pending(folder_id):
            return True
        folder = music_folder(False)
        if not folder or folder["id"] != folder_id:
            return False
        with state["db"].connect() as conn:
            # A Drive file still downloading may turn out to be a video or a track, which needs the music folder.
            return conn.execute("""SELECT 1 FROM jobs WHERE kind IN ('video','extract','gdrive') AND
                                status IN ('queued','processing','uploading') LIMIT 1""").fetchone() is not None

    def check_space(extra: int = 0, hold: str | None = None) -> None:
        """Free scratch space against every hold: in-memory ones (files still arriving) and queued rows. With hold, extra
        is held under that key in the same step; release it with reservations.pop once the rows carry it."""
        s = state["settings"]
        with space_lock:
            available = (disk_free_gb(s.tmp_dir) - s.min_free_disk_gb) * 1024**3
            held = sum(v for k, v in reservations.items() if k != hold)
            if available < held + state["db"].reserved_bytes() + extra:
                raise ApiError(507, "disk_full", "Ổ đĩa tạm của app không đủ chỗ cho lượt này.")
            if hold is not None:
                reservations[hold] = extra

    def new_job_dir(job: dict, rollback: contextlib.ExitStack) -> Path:
        work = state["queue"].job_dir(job["id"])
        work.mkdir(parents=True)
        rollback.callback(shutil.rmtree, work, ignore_errors=True)
        return work

    async def submit_checked(job: dict, rollback: contextlib.ExitStack, parent: dict | None = None) -> dict:
        q = state["queue"]
        db = state["db"]
        with receiving_lock:
            if job["folder_id"] in deleting or (parent and parent["folder_id"] in deleting):
                raise FOLDER_GONE
            if job.get("kind") in {"video", "extract"}:
                folder = music_folder()
                if folder["id"] in deleting:
                    raise ApiError(409, "folder_busy", "Thư mục nhạc đang được xoá.")
                item_id = job["params"].get("music_item_id")
                if item_id and (item_id in deleting_items or not db.get_items([item_id])):
                    raise ApiError(404, "music_item_not_found", "Bài nhạc không còn.")
            try:
                actual = db.register_jobs(job, parent)
            except FolderMissing:
                raise FOLDER_GONE from None
            except OperationConflict:
                raise ApiError(409, "operation_conflict", "Mã lượt tải đã dùng cho tệp hoặc lựa chọn khác.") from None
        if actual == job["id"]:
            # SQLite now owns these paths, even if notifying the queue or HTTP client fails.
            rollback.pop_all()
        await q.kick()
        view = q.view(actual)
        if view["status"] == "queued":
            q._publish_job(actual)
            publish_status()
        return view

    async def read_parts(request: Request, raw: Path, limit: int, music_limit: int, too_large: ApiError):
        def minimum_space() -> None:
            s = state["settings"]
            if disk_free_gb(s.tmp_dir) < s.min_free_disk_gb:
                raise ApiError(507, "disk_full", "Ổ đĩa tạm không còn đủ chỗ.")

        try:
            if music_limit:
                return await receive_file(request, raw, limit, music_limit, minimum_space)
            return await receive_file(request, raw, limit)
        except UploadTooLarge:
            raise too_large from None
        except BadUpload:
            raise ApiError(422, "invalid", "Yêu cầu tải lên không hợp lệ hoặc thiếu tệp.") from None
        except ClientGone:
            raise ApiError(400, "invalid", "Kết nối bị ngắt khi đang tải tệp lên.") from None

    async def prepare_upload(job: dict, raw: Path, fields: dict, media_mode: bool, ignore_music: bool = False,
                             audio_to_music: bool = False) -> dict | None:
        """Recognise the file by its content and fill in the job. ignore_music: a Drive batch carries one music choice
        for its videos, so the images and tracks of the same batch drop it instead of being refused. audio_to_music: a
        track found in a Drive batch moves to the music folder instead of being refused (job["folder_id"] changes)."""
        s, slots = state["settings"], state["queue"].slots
        folder = music_folder(False)
        in_music = folder is not None and folder["id"] == job["folder_id"]
        image = await asyncio.to_thread(inputs.inspect_image, raw)
        if image is not None:
            if job["size"] > s.max_upload_mb * inputs.MIB:
                raise ApiError(413, "too_large", f"Ảnh vượt {s.max_upload_mb} MB.")
            if in_music:
                raise ApiError(415, "music_folder_audio_only", "Thư mục nhạc chỉ nhận tệp nhạc hoặc video.")
            if not ignore_music:
                inputs.reject_music_options(fields)
            ext, mp = image
            job.update(ext=ext, megapixels=round(mp, 2), weight=job_weight(mp, slots))
            return None
        if not media_mode:
            raise ApiError(415, "not_image", "Tệp không phải ảnh PNG, JPEG, WebP, HEIC hay AVIF.")
        info = await inputs.inspect_media(raw, s)
        if info["media"] == "audio":
            if not in_music and audio_to_music:
                job["folder_id"] = ensure_music()["id"]
            elif not in_music:
                raise ApiError(422, "audio_needs_music_folder", "Hãy tải tệp nhạc vào thư mục nhạc.")
            if not ignore_music:
                inputs.reject_music_options(fields)
            inputs.prepare_extract(job, info)
            return None
        if "music_filename" in fields:
            fields = {**fields, "music_filename": clean_name(fields["music_filename"])}
        return await inputs.prepare_video(job, info, fields, raw.parent / "music-upload", db=state["db"],
                                          music_id=ensure_music()["id"], settings=s, slots=slots)

    async def receive_upload(folder_id: str, request: Request) -> dict[str, Any]:
        s = state["settings"]
        storage()
        check_space()
        media_mode = request.query_params.get("media") == "1"
        limit_mb = max(s.max_video_mb, s.max_audio_mb, s.max_upload_mb) if media_mode else s.max_upload_mb
        limit = limit_mb * inputs.MIB
        music_limit = s.max_audio_mb * inputs.MIB if media_mode else 0
        total = limit + music_limit + HEADER_ALLOWANCE
        declared = request.headers.get("content-length", "")
        length = int(declared) if declared.isdigit() and len(declared) < 20 else total
        too_large = ApiError(413, "video_too_large" if media_mode else "too_large",
                             f"Tệp vượt dung lượng cho phép ({limit_mb} MiB).")
        if length > total:
            raise too_large
        reserve = int(2.5 * length) if media_mode else length
        job = inputs.job_record(folder_id, "")
        jid = job["id"]
        try:
            check_space(reserve, hold=jid)
            with contextlib.ExitStack() as scratch:
                work = new_job_dir(job, scratch)
                raw = work / "upload"
                with (work / ".receiving").open("wb") as lease:
                    fcntl.flock(lease, fcntl.LOCK_EX)
                    name, size, fields = await read_parts(request, raw, limit, music_limit, too_large)
                    job.update(name=clean_name(name) or "upload", size=size)
                    parent = await prepare_upload(job, raw, fields, media_mode)
                    if parent:
                        dest = new_job_dir(parent, scratch)
                        if fields.get("music_file_digest"):
                            (work / "music-upload").rename(dest / "source.media")
                    raw.rename(work / f"source.{job['ext']}")
                    inputs.operation(job, fields.get("client_upload_id"), fields)
                    # The real size replaces the guess in one step; the hold stays until the rows are committed.
                    check_space(job["params"].get("reserve", 0) + (parent["params"]["reserve"] if parent else 0), hold=jid)
                    return await submit_checked(job, scratch, parent)
        finally:
            reservations.pop(jid, None)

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
    async def dismiss_job(job_id: str) -> Response:
        job = state["db"].get_job(job_id)
        if job is None:
            raise NOT_FOUND
        if job["status"] != "error":
            raise ApiError(422, "invalid", "Chỉ bỏ được ảnh bị lỗi.")
        if job["pending_keys"]:
            raise CLEANUP_PENDING
        state["queue"].expire_retry(job_id)
        state["db"].delete_job(job_id)
        state["broker"].publish("job_deleted", {"id": job_id})
        return Response(status_code=204)

    @app.post("/api/jobs/{job_id}/retry", status_code=202, dependencies=mutating)
    async def retry(job_id: str, body: RetryIn) -> dict:
        db, q = state["db"], state["queue"]
        job = db.get_job(job_id)
        if not job:
            raise NOT_FOUND
        if job["kind"] == "drive_up":  # nothing kept on disk: the stored file is read again, the session resumed
            if job["status"] != "error":
                raise ApiError(409, "retry_unavailable", "Tệp này đang được đưa lên Drive.")
            db.update_job(job_id, status="queued", stage=None, error=None, error_code=None, started_at=None,
                          finished_at=None, progress=0)
            await q.kick()
            q._publish_job(job_id)
            return q.view(job_id)
        if job["pending_keys"]:
            raise CLEANUP_PENDING
        if (job["status"] != "error" or not job["retry_until"] or job["retry_until"] <= time.time()
                or not (q.job_dir(job_id) / "source.media").is_file()):
            raise ApiError(409, "retry_unavailable", "Nguồn đã hết hạn hoặc đang xử lý. Hãy chọn lại tệp.")
        folder = ensure_music()
        with receiving_lock:
            dependency, choice = inputs.choose_music(db, folder["id"], body.model_dump())
            if (choice.get("music_item_id") in deleting_items or folder["id"] in deleting
                    or job["folder_id"] in deleting):
                raise ApiError(409, "folder_busy", "Thư mục hoặc bài nhạc đang được xoá.")
            params = json.loads(job["params"])
            params.pop("music_item_id", None)
            params.update(link_dependency=False, music_start_s=0)
            params.update(choice)
            with space_lock:
                check_space(params.get("reserve", 0))
                db.update_job(job_id, params=json.dumps(params), depends_on=dependency, status="queued", stage=None,
                              retry_until=None, error=None, error_code=None, started_at=None, finished_at=None, progress=0)
        timer = q.retry_timers.pop(job_id, None)
        if timer:
            timer.cancel()
        await q.kick()
        q._publish_job(job_id)
        return q.view(job_id)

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

        with receiving_lock:
            if state["db"].pending_music(body.ids) or deleting_items.intersection(body.ids):
                raise ApiError(409, "music_busy", "Bài nhạc đang được dùng, thử lại sau.")
            deleting_items.update(body.ids)
        try:
            await run_in_threadpool(delete)
        finally:
            with receiving_lock:
                deleting_items.difference_update(body.ids)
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

    @app.get("/api/items/{item_id}/media")
    def media(item_id: str) -> RedirectResponse:
        item = items_or_404([item_id])[0]
        return redirect(storage().presign(item["s3_key"], inline=True), cache=False)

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
