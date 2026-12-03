"""ZIP downloads of a folder's images: tickets kept in memory, the archive built while it is sent.

Each image is copied from S3 in 1 MiB chunks into a ZIP_STORED entry (the images are already compressed) and the bytes go out
at once: nothing is written to disk and the archive is never held whole. The response is not seekable, so entries carry a
data descriptor; ZIP64 records are added when the archive passes 4 GB.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
import zipfile
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from datetime import datetime

from botocore.exceptions import ClientError
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from .db import name_key
from .storage import Storage, content_disposition

log = logging.getLogger("img.zip")

ZIP_MAX_ITEMS = 2000
ZIP_CONCURRENT = 2  # archives being sent at once
TICKET_SECONDS = 600
CHUNK = 1024 * 1024
MISSING = {"NoSuchKey", "404", "NotFound"}

clock = time.monotonic  # tests move time forward through this


@dataclass(frozen=True)
class Entry:
    item_id: str
    key: str
    name: str  # name inside the archive, already unique
    created_at: str


@dataclass(frozen=True)
class Ticket:
    filename: str
    entries: list[Entry]
    expires: float


class ZipUnavailable(Exception):
    """S3 failed before the archive's first byte: no header has gone out, so the request can still answer with an error."""


class ZipStopped(Exception):
    """The archive stopped partway. Carries no detail of the S3 error: uvicorn prints the traceback of what ends a response."""


class Zips:
    """The ZIP slots, in memory (the app is one process). A ticket holds a slot from the moment it is made, so the download it
    promises cannot be refused as busy; the download takes the ticket (one use) and keeps its slot until the archive is sent,
    fails, or the browser leaves. A ticket not used within 10 minutes expires and gives its slot back."""

    def __init__(self, concurrent: int = ZIP_CONCURRENT) -> None:
        self.concurrent = concurrent
        self.active = 0  # archives being sent
        self._tickets: dict[str, Ticket] = {}  # made, not yet used
        self._lock = threading.Lock()

    def _drop_expired(self) -> None:
        t = clock()
        for old in [k for k, v in self._tickets.items() if v.expires <= t]:
            del self._tickets[old]

    def create(self, filename: str, entries: list[Entry]) -> str | None:
        """A new ticket, or None when every slot is taken by an archive being sent or a ticket not yet used."""
        with self._lock:
            self._drop_expired()
            if self.active + len(self._tickets) >= self.concurrent:
                return None
            token = secrets.token_urlsafe(24)
            self._tickets[token] = Ticket(filename, entries, clock() + TICKET_SECONDS)
            return token

    def claim(self, token: str) -> Ticket | None:
        """Takes the ticket and turns its slot into an archive being sent; call release() when that ends."""
        with self._lock:
            self._drop_expired()
            ticket = self._tickets.pop(token, None)
            if ticket is not None:
                self.active += 1
            return ticket

    def release(self) -> None:
        with self._lock:
            self.active = max(0, self.active - 1)


def unique_names(names: list[str]) -> list[str]:
    """Same name twice (ignoring case and Unicode normalization): "a.png", "a (2).png", "a (3).png"…"""
    used: set[str] = set()
    out: list[str] = []
    for name in names:
        stem, dot, ext = name.rpartition(".")
        if not (dot and stem and ext):
            stem, dot, ext = name, "", ""
        candidate, n = name, 1
        while name_key(candidate) in used:
            n += 1
            candidate = f"{stem} ({n}){dot}{ext}"
        used.add(name_key(candidate))
        out.append(candidate)
    return out


def zip_time(created_at: str) -> tuple[int, int, int, int, int, int]:
    try:
        d = datetime.fromisoformat(created_at)
    except ValueError:
        return (1980, 1, 1, 0, 0, 0)
    return (d.year, d.month, d.day, d.hour, d.minute, d.second) if d.year >= 1980 else (1980, 1, 1, 0, 0, 0)


class _Sink:
    """Write-only target for ZipFile; no tell(), so zipfile writes data descriptors instead of seeking back."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data: bytes) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        data, self._parts = b"".join(self._parts), []
        return data


def zip_chunks(storage: Storage, entries: list[Entry]) -> Iterator[bytes]:
    """The archive's bytes, about a chunk at a time. An image gone from S3 is left out; any other S3 error stops the archive."""
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        for entry in entries:
            try:
                body = storage.open(entry.key)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in MISSING:
                    log.info("zip: item %s is gone from S3, left out", entry.item_id)
                    continue
                raise
            try:
                info = zipfile.ZipInfo(entry.name, date_time=zip_time(entry.created_at))
                info.compress_type = zipfile.ZIP_STORED
                with zf.open(info, "w") as dst:
                    for chunk in body.iter_chunks(CHUNK):
                        dst.write(chunk)
                        data = sink.take()
                        if data:
                            yield data
            finally:
                body.close()
            data = sink.take()
            if data:
                yield data
    yield sink.take()  # central directory


class ZipResponse(StreamingResponse):
    """Streams zip_chunks from the threadpool. Whatever ends the response (done, S3 error, the browser leaving), the S3 body
    is closed and on_close runs: Starlette does not close the body iterator itself.

    The first chunk is read before the response exists (the endpoint runs in the threadpool): it opens the first image, so
    S3 being down before anything is sent raises ZipUnavailable, after on_close, instead of sending an empty 200."""

    def __init__(self, chunks: Iterator[bytes], filename: str, on_close: Callable[[], None]) -> None:
        self._chunks, self._on_close = chunks, on_close
        try:
            self._first = next(chunks, b"")
        except Exception as exc:
            log.warning("zip not started: %s", type(exc).__name__)  # the type only, as below
            try:
                chunks.close()
            finally:
                on_close()
            raise ZipUnavailable from None
        super().__init__(self._body(), media_type="application/zip", headers={
            "Content-Disposition": content_disposition(filename), "Cache-Control": "no-store", "X-Accel-Buffering": "no",
        })

    async def _body(self) -> AsyncIterator[bytes]:
        if self._first:
            yield self._first
        while True:
            try:
                chunk = await run_in_threadpool(next, self._chunks, None)
            except Exception as exc:
                log.warning("zip stopped: %s", type(exc).__name__)  # the type only: S3 messages name the bucket and key
                raise ZipStopped from None
            if chunk is None:
                return
            yield chunk

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                self._chunks.close()
            finally:
                self._on_close()
