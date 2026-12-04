"""Validate upload choices and construct queue entries from bounded local media."""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

from .config import Settings
from .db import Database, new_id, now

MIB = 1024**2
CLIENT_ID = re.compile(r"[A-Za-z0-9-]{1,64}")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        self.status, self.code, self.message = status, code, message


def operation(job: dict, client_id: str | None, fields: dict) -> None:
    if not client_id:
        return
    if not CLIENT_ID.fullmatch(client_id):
        raise ApiError(422, "invalid", "Mã lượt tải không hợp lệ.")
    signature = json.dumps([job["folder_id"], job["name"], fields], sort_keys=True, ensure_ascii=False)
    job.update(client_upload_id=client_id, operation_id=client_id,
               fingerprint=hashlib.sha256(signature.encode()).hexdigest())


def job_record(folder_id: str, name: str, size: int = 0) -> dict:
    return {"id": new_id("j"), "folder_id": folder_id, "name": name, "size": size, "weight": 1,
            "ext": "media", "megapixels": 0, "created_at": now(), "params": {}}


async def inspect_media(path: Path, settings: Settings) -> dict:
    from .media_processor import MediaError, probe

    try:
        info = await probe(path)
    except MediaError as exc:
        raise ApiError(415, exc.code, exc.message) from None
    video = info["media"] == "video"
    limit = settings.max_video_mb if video else settings.max_audio_mb
    if path.stat().st_size > limit * MIB:
        raise ApiError(413, "video_too_large" if video else "audio_too_large", f"Tệp vượt {limit} MiB.")
    seconds = settings.max_video_s if video else settings.max_audio_s
    if info["duration"] > seconds:
        raise ApiError(422, "video_too_long" if video else "audio_too_long", f"Tệp dài quá {seconds:g} giây.")
    return info


def link_job(folder_id: str, url: str, note: str, settings: Settings, client_id: str | None = None) -> dict:
    from .music_links import LinkError, validate_source

    if not settings.ytdlp_enabled:
        raise ApiError(503, "ytdlp_disabled", "Chức năng nhập nhạc từ link đang tắt.")
    if not note.strip() or len(note) > 1024:
        raise ApiError(422, "invalid", "Cần ghi chú nguồn nhạc, tối đa 1024 ký tự.")
    try:
        platform, canonical = validate_source(url)
    except LinkError as exc:
        raise ApiError(422, exc.code, exc.message) from None
    job = job_record(folder_id, "Nhạc từ link")
    job.update(kind="extract", params={"source": platform, "source_url": canonical, "source_note": note.strip(),
                                      "reserve": 300*MIB})
    operation(job, client_id, {"url": canonical, "note": note.strip()})
    return job


def choose_music(db: Database, folder_id: str, fields: dict) -> tuple[str | None, dict]:
    item_id = fields.get("music_item_id")
    parent_id = fields.get("music_job_id")
    if bool(item_id) == bool(parent_id):
        raise ApiError(422, "music_choice_required", "Chọn một nguồn nhạc cho video.")
    if parent_id:
        parent = db.get_job(parent_id)
        if not parent or parent["kind"] != "extract" or parent["folder_id"] != folder_id:
            raise ApiError(404, "music_item_not_found", "Không tìm thấy việc nhập nhạc.")
        if parent["status"] != "done":
            return parent_id, {"link_dependency": bool(json.loads(parent["params"]).get("source_url"))}
        item_id = parent["item_id"]
    items = db.get_items([item_id])
    if not items or items[0]["media"] != "audio" or items[0]["folder_id"] != folder_id:
        raise ApiError(404, "music_item_not_found", "Không tìm thấy bài trong thư viện nhạc.")
    return None, {"music_item_id": item_id}


def music_start(fields: dict) -> float:
    try:
        seconds = float(fields.get("music_start_s", 0))
    except (TypeError, ValueError):
        seconds = math.nan
    if not math.isfinite(seconds) or seconds < 0:
        raise ApiError(422, "invalid", "Giây bắt đầu không hợp lệ.")
    return seconds


def prepare_extract(job: dict, info: dict) -> None:
    if not info["audio"]:
        raise ApiError(422, "no_audio", "Video không có tiếng để tách.")
    job.update(kind="extract", params={"info": info, "source": "upload",
                                      "reserve": max(job["size"], int(info["duration"] * 64000)) + 2*MIB})
