"""Streaming multipart reader for image uploads.

FastAPI's UploadFile buffers the whole body before the endpoint runs, so size, disk and Origin checks would come too late.
This reader runs only after those checks, writes the single `file` part straight into the job directory and stops as
soon as the size limit is passed.
"""

from __future__ import annotations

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


SMALL_FIELDS = {b"client_upload_id"}
SMALL_FIELD_MAX = 64


async def receive_file(request: Request, dest: Path, limit: int) -> tuple[str, int, dict[str, str]]:
    """Write the `file` part to `dest`; return (client file name, bytes written, small text fields)."""
    ctype, params = parse_options_header(request.headers.get("content-type"))
    boundary = params.get(b"boundary")
    if ctype != b"multipart/form-data" or not boundary:
        raise BadUpload
    state = {"field": b"", "value": b"", "headers": {}, "out": None, "done": False, "name": "", "written": 0,
             "part": None, "fields": {}}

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
        state["part"] = None
        if disp.get(b"name") == b"file" and not state["done"] and state["out"] is None:
            state["name"] = disp.get(b"filename", b"").decode("utf-8", "replace")
            state["out"] = dest.open("wb")
        elif disp.get(b"name") in SMALL_FIELDS:
            state["part"] = disp[b"name"].decode()
            state["fields"][state["part"]] = b""

    def on_part_data(data: bytes, start: int, end: int) -> None:
        if state["part"] is not None:
            state["fields"][state["part"]] += data[start:end]
            if len(state["fields"][state["part"]]) > SMALL_FIELD_MAX:
                raise BadUpload
            return
        if state["out"] is None:
            return
        state["written"] += end - start
        if state["written"] > limit:
            raise UploadTooLarge
        state["out"].write(data[start:end])

    def on_part_end() -> None:
        if state["out"] is not None:
            state["out"].close()
            state["out"] = None
            state["done"] = True

    parser = MultipartParser(boundary, {
        "on_part_begin": on_part_begin, "on_header_field": on_header_field, "on_header_value": on_header_value,
        "on_header_end": on_header_end, "on_headers_finished": on_headers_finished,
        "on_part_data": on_part_data, "on_part_end": on_part_end,
    }, max_header_count=PART_HEADER_COUNT, max_header_size=PART_HEADER_MAX)
    total = 0
    try:
        # The whole body counts, not only the file: a chunked request has no Content-Length to check beforehand.
        async for chunk in request.stream():
            total += len(chunk)
            if total > limit + HEADER_ALLOWANCE:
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
    if not state["done"]:
        raise BadUpload
    fields = {k: v.decode("utf-8", "replace") for k, v in state["fields"].items()}
    return state["name"], state["written"], fields
