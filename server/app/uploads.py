"""Streaming multipart reader for image uploads.

FastAPI's UploadFile buffers the whole body before the endpoint runs, so size, disk and Origin checks would come too late.
This reader runs only after those checks, writes the single `file` part straight into the job directory and stops as
soon as the size limit is passed.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path

from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.requests import ClientDisconnect, Request

HEADER_ALLOWANCE = 64 * 1024  # multipart boundaries, part headers and small fields on top of the file itself
PART_HEADER_MAX = 8 * 1024  # one part header line
PART_HEADER_COUNT = 8  # header lines per part (Content-Disposition, Content-Type, a few more)


class UploadTooLarge(Exception):
    pass


class BadUpload(Exception):
    pass


class ClientGone(Exception):
    """The browser closed the connection before the upload finished."""


MEDIA_FIELDS = {
    "client_upload_id": 64, "music_item_id": 64, "music_job_id": 64, "music_url": 2048,
    "music_note": 1024, "music_start_s": 32,
}


async def receive_file(request: Request, dest: Path, limit: int, music_limit: int = 0,
                       check_disk: Callable[[], None] | None = None) -> tuple[str, int, dict[str, str]]:
    """Write the `file` part to `dest`; return (client file name, bytes written, small text fields)."""
    ctype, params = parse_options_header(request.headers.get("content-type"))
    boundary = params.get(b"boundary")
    if ctype != b"multipart/form-data" or not boundary:
        raise BadUpload
    state = {"field": b"", "value": b"", "headers": {}, "out": None, "name": "", "fields": {},
             "part": None, "ended": False}
    counts: dict[str, int] = {}
    hashes = {}
    field_caps = MEDIA_FIELDS if music_limit else {"client_upload_id": 64}

    def on_part_begin() -> None:
        state["headers"] = {}

    def on_header_field(data: bytes, start: int, end: int) -> None:
        state["field"] += data[start:end]
        if len(state["field"]) > PART_HEADER_MAX:
            raise BadUpload

    def on_header_value(data: bytes, start: int, end: int) -> None:
        state["value"] += data[start:end]
        if len(state["value"]) > PART_HEADER_MAX:
            raise BadUpload

    def on_header_end() -> None:
        state["headers"][state["field"].lower()] = state["value"]
        state["field"] = state["value"] = b""

    def on_headers_finished() -> None:
        _, disp = parse_options_header(state["headers"].get(b"content-disposition"))
        name = disp.get(b"name", b"").decode("ascii", "replace")
        state["part"] = name
        if name == "file" or (music_limit and name == "music_file"):
            if name in counts:
                raise BadUpload
            counts[name] = 0
            hashes[name] = hashlib.sha256()
            location = dest if name == "file" else dest.parent / "music-upload"
            state["out"] = location.open("xb")
            filename = disp.get(b"filename", b"").decode("utf-8", "replace")
            if name == "file":
                state["name"] = filename
            else:
                state["fields"]["music_filename"] = filename.encode()
        elif name in field_caps:
            if name in state["fields"]:
                raise BadUpload
            state["fields"][name] = b""

    def on_part_data(data: bytes, start: int, end: int) -> None:
        part = state["part"]
        if state["out"] is not None:
            counts[part] += end - start
            if counts[part] > (limit if part == "file" else music_limit):
                raise UploadTooLarge
            chunk = memoryview(data)[start:end]
            hashes[part].update(chunk)
            state["out"].write(chunk)
        elif part in field_caps:
            if len(state["fields"][part]) + end - start > field_caps[part]:
                raise BadUpload
            state["fields"][part] += data[start:end]

    def on_part_end() -> None:
        if state["out"] is not None:
            state["out"].close()
            state["out"] = None

    def on_end() -> None:
        state["ended"] = True

    parser = MultipartParser(boundary, {
        "on_part_begin": on_part_begin, "on_header_field": on_header_field, "on_header_value": on_header_value,
        "on_header_end": on_header_end, "on_headers_finished": on_headers_finished,
        "on_part_data": on_part_data, "on_part_end": on_part_end, "on_end": on_end,
    }, max_header_count=PART_HEADER_COUNT, max_header_size=PART_HEADER_MAX)
    total = 0
    try:
        # The whole body counts, not only the file: a chunked request has no Content-Length to check beforehand.
        async for chunk in request.stream():
            total += len(chunk)
            if check_disk is not None:
                check_disk()
            if total > limit + music_limit + HEADER_ALLOWANCE:
                raise UploadTooLarge
            parser.write(chunk)
        parser.finalize()
    except MultipartParseError:
        raise BadUpload from None
    except ClientDisconnect:
        raise ClientGone from None
    finally:
        if state["out"] is not None:
            state["out"].close()
    if not state["ended"] or "file" not in counts:
        raise BadUpload
    fields = {k: v.decode("utf-8", "replace") for k, v in state["fields"].items()}
    fields.update({f"{key}_digest": digest.hexdigest() for key, digest in hashes.items()})
    return state["name"], counts["file"], fields
