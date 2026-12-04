"""JSON shapes of the API contract (Folder, Item, Job)."""

from __future__ import annotations

import json
from typing import Any


def folder_view(f: dict[str, Any]) -> dict[str, Any]:
    out = {k: f[k] for k in ("id", "name", "face", "created_at", "item_count", "latest_at")}
    video, audio = f.get("video_count") or 0, f.get("audio_count") or 0
    out["kinds"] = {"image": (f["item_count"] or 0) - video - audio, "video": video, "audio": audio}  # «Lên Drive» per type
    return out


def item_view(i: dict[str, Any]) -> dict[str, Any]:
    return {
        **{k: i[k] for k in ("id", "folder_id", "name", "size", "width", "height", "signals", "created_at")},
        "media": i.get("media", "image"), "duration": i.get("duration"), "codec": i.get("codec"),
        "source": i.get("source"), "job_id": i.get("job_id"),
        "media_url": f"/api/items/{i['id']}/media",
        "thumb_url": f"/api/items/{i['id']}/thumb",
        "download_url": f"/api/items/{i['id']}/download",
    }


def job_view(j: dict[str, Any], position: int | None = None) -> dict[str, Any]:
    return {
        **{k: j[k] for k in ("id", "folder_id", "name", "size", "status", "error", "item_id", "created_at", "started_at", "finished_at")},
        **{k: j.get(k) for k in ("kind", "progress", "stage", "error_code", "retry_until", "revision")},
        "hdr": bool(json.loads(j.get("params") or "{}").get("info", {}).get("hdr")),
        "seq": j["seq"],  # arrival order on the server: clients order the queue by it (created_at can tie)
        "client_upload_id": j.get("client_upload_id"),  # the browser's id for this upload, when it sent one
        "position": position if j["status"] == "queued" else None,
    }
