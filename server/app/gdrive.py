"""Public Google Drive links: parse them, read metadata and download through the official Drive API v3.

Only www.googleapis.com is called with the API key, which travels in the X-Goog-Api-Key header and never in a URL. A
download may be redirected to a Google content host; every hop is checked (HTTPS, port 443, allowed host) and every
connection is made to a vetted public address (music_links._public_peer), so a redirect cannot reach the internal
network. Nothing here logs a URL with its query string, a header or a response body.
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from .music_links import _public_peer

log = logging.getLogger("img.gdrive")

API_HOST = "www.googleapis.com"
API = "/drive/v3/files"
CONTENT_SUFFIX = ".googleusercontent.com"
FOLDER_MIME = "application/vnd.google-apps.folder"
NATIVE_PREFIX = "application/vnd.google-apps."
FIELDS = "id,name,mimeType,size,resourceKey"
LIST_MAX = 1000  # items one listing returns at most (shown in the dialog); GDRIVE_MAX_FILES caps one import
PAGE_SIZE = 1000
MAX_REDIRECTS = 3
SOCKET_TIMEOUT_S = 30
CHUNK = 256 * 1024
LIST_TIMEOUT_S = 60.0  # metadata plus every files.list page of one inspect or import
# Generic MIME types Drive gives files it did not recognise: the extension decides what the dialog shows; the content is
# still checked after download, exactly as for an upload.
GENERIC_MIMES = {"", "application/octet-stream", "binary/octet-stream", "application/binary", "application/x-binary"}
EXT_MEDIA = {**dict.fromkeys(("png", "jpg", "jpeg", "webp", "heic", "heif", "avif"), "image"),
             **dict.fromkeys(("mp4", "mov", "m4v", "webm", "mkv", "avi", "3gp", "mts", "m2ts"), "video"),
             **dict.fromkeys(("mp3", "m4a", "aac", "wav", "flac", "ogg", "oga", "opus", "wma"), "audio")}
IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp", "image/heic", "image/heif", "image/avif"}
_ID = re.compile(r"[A-Za-z0-9_-]{10,200}")
_RESOURCE_KEY = re.compile(r"[A-Za-z0-9_-]{1,200}")
_QUOTA_REASONS = {"downloadQuotaExceeded", "rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded",
                  "sharingRateLimitExceeded", "dailyLimitExceeded", "RATE_LIMIT_EXCEEDED", "RESOURCE_EXHAUSTED"}
_KEY_REASONS = {"keyInvalid", "keyExpired", "accessNotConfigured", "API_KEY_INVALID", "SERVICE_DISABLED",
                "API_KEY_SERVICE_BLOCKED", "API_KEY_IP_ADDRESS_BLOCKED", "ipRefererBlocked", "forbidden_key"}


class DriveError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message

    def fresh(self) -> "DriveError":
        """A new instance to raise: re-raising a shared module-level exception chains tracebacks across requests."""
        return DriveError(self.status, self.code, self.message)


UNSUPPORTED = DriveError(422, "gdrive_link_unsupported",
                         "Chỉ nhận link tệp hoặc thư mục Google Drive (drive.google.com) đặt «Bất kỳ ai có đường liên kết».")
NOT_PUBLIC = DriveError(404, "gdrive_not_public", "File chưa để công khai hoặc không tồn tại.")
QUOTA = DriveError(429, "gdrive_quota", "Google tạm chặn tải, thử lại sau.")
UNAVAILABLE = DriveError(502, "gdrive_unavailable", "Không kết nối được Google Drive, thử lại sau.")
KEY_REFUSED = DriveError(502, "gdrive_unavailable", "Google Drive từ chối key của app. Quản trị viên cần kiểm tra GDRIVE_API_KEY.")
NATIVE = DriveError(415, "gdrive_native_doc", "Tệp Google Docs, Sheets hay Slides không tải được. Hãy tải bản ảnh hoặc video lên Drive.")
TOO_LARGE = DriveError(413, "too_large", "Tệp vượt dung lượng cho phép.")
TIMEOUT = DriveError(504, "gdrive_timeout", "Tải từ Google Drive quá lâu, thử lại sau.")


@dataclass(frozen=True)
class Link:
    kind: str  # "file" or "folder"
    id: str
    resource_key: str | None
    canonical: str  # the link as stored on items: no tracking or sharing parameters


def parse_link(url: Any) -> Link:
    """drive.google.com/file/d/{id}/…, open?id=, uc?id=, drive/folders/{id}, drive/u/N/folders/{id}; resourcekey kept."""
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() or ord(c) < 32 or c == "\\" for c in url.strip()):
        raise UNSUPPORTED.fresh()
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        raise UNSUPPORTED.fresh() from None
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme not in ("https", "http") or parts.username is not None or port not in (None, 443) or host != "drive.google.com":
        raise UNSUPPORTED.fresh()
    try:
        query = dict(parse_qsl(parts.query, max_num_fields=32))
    except ValueError:  # more than 32 fields
        raise UNSUPPORTED.fresh() from None
    segments = [s for s in parts.path.split("/") if s]
    kind = file_id = None
    if len(segments) >= 3 and segments[0] == "file" and segments[1] == "d":
        kind, file_id = "file", segments[2]
    elif segments in (["open"], ["uc"]) and "id" in query:
        kind, file_id = "file", query["id"]
    else:
        rest = segments[1:]
        if rest[:1] == ["u"] and len(rest) >= 2 and rest[1].isdigit():
            rest = rest[2:]
        if segments[:1] == ["drive"] and len(rest) >= 2 and rest[0] == "folders":
            kind, file_id = "folder", rest[1]
    if not kind or not file_id or not _ID.fullmatch(file_id):
        raise UNSUPPORTED.fresh()
    key = query.get("resourcekey")
    if key is not None and not _RESOURCE_KEY.fullmatch(key):
        raise UNSUPPORTED.fresh()
    path = f"/file/d/{file_id}/view" if kind == "file" else f"/drive/folders/{file_id}"
    return Link(kind, file_id, key, "https://drive.google.com" + path + (f"?resourcekey={key}" if key else ""))


def safe_url(url: str) -> str:
    """A URL fit for a log line: scheme, host and path, never the query (keys, signatures) or fragment."""
    try:
        p = urlsplit(url)
        return f"{p.scheme}://{p.hostname or ''}{p.path}"
    except ValueError:
        return "<url>"


def classify(entry: dict, *, music_folder: bool, limits: dict[str, int]) -> dict:
    """What the dialog shows for one Drive entry: media kind, whether it can be imported here, and why not.
    Images and videos land in the open folder; tracks always land in the music folder (to_music when that differs)."""
    mime = str(entry.get("mimeType") or "")
    try:
        size = int(entry.get("size")) if entry.get("size") is not None else None
    except (TypeError, ValueError):
        size = None
    media = ("folder" if mime == FOLDER_MIME else "native" if mime.startswith(NATIVE_PREFIX)
             else "image" if mime in IMAGE_MIMES else "video" if mime.startswith("video/")
             else "audio" if mime.startswith("audio/")
             else EXT_MEDIA.get(str(entry.get("name") or "").rpartition(".")[2].lower(), "file") if mime in GENERIC_MIMES
             else "other")
    reason = code = None
    if media == "folder":
        reason, code = "Thư mục con không được nhập (chỉ nhập một cấp).", "gdrive_link_unsupported"
    elif media == "native":
        reason, code = NATIVE.message, NATIVE.code
    elif media == "other":
        reason = "Ảnh GIF, TIFF hay tệp khác ảnh, video, nhạc không được hỗ trợ." if mime.startswith("image/") \
            else "Không phải ảnh, video hay nhạc."
    elif media == "image" and music_folder:
        reason = "Thư mục nhạc chỉ nhận tệp nhạc hoặc video."
    elif size is None:
        reason = "Google Drive không cho biết dung lượng tệp."
    else:
        limit = limits.get(media, limits["file"])
        if size > limit:
            reason, code = f"Tệp vượt {limit // 1024**2} MiB.", "too_large"
        elif size == 0:
            reason = "Tệp rỗng."
    return {"id": str(entry.get("id") or ""), "name": str(entry.get("name") or ""), "size": size, "mime": mime,
            "media": media, "resource_key": rk if isinstance(rk := entry.get("resourceKey"), str) and _RESOURCE_KEY.fullmatch(rk) else None, "supported": reason is None,
            "to_music": media == "audio" and not music_folder,  # tracks of a batch always go to the music folder
            "reason": reason, "code": code or ("unsupported_media" if reason else None)}


class Response(Protocol):
    status: int

    def getheader(self, name: str, default: str | None = None) -> str | None: ...
    def read(self, amt: int | None = None) -> bytes: ...
    def close(self) -> None: ...


# transport(url, headers, watch=...): watch(abort) registers how to cut the request from another thread.
Transport = Callable[..., Response]


class _Deadline:
    """A whole-call time limit: a timer aborts the request in flight, so a read that hangs is cut too."""

    def __init__(self, deadline: float | None) -> None:
        self.deadline, self.fired, self._cut = deadline, False, False
        self._abort: Callable[[], None] | None = None
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None

    def watch(self, abort: Callable[[], None]) -> None:
        with self._lock:
            self._abort = abort
            cut = self.fired or self._cut
        if cut:
            abort()

    def cut(self) -> None:
        """Abort the request in flight now without counting it as a timeout (the app is stopping)."""
        with self._lock:
            self._cut, abort = True, self._abort
        if abort:
            try:
                abort()
            except OSError:
                pass

    def _fire(self) -> None:
        with self._lock:
            self.fired, abort = True, self._abort
        if abort:
            try:
                abort()
            except OSError:
                pass

    def __enter__(self) -> "_Deadline":
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TIMEOUT.fresh()
            self._timer = threading.Timer(remaining, self._fire)
            self._timer.daemon = True
            self._timer.start()
        return self

    def __exit__(self, kind, exc, tb) -> None:
        if self._timer:
            self._timer.cancel()
        if self.fired and kind is not None:
            raise TIMEOUT.fresh() from None


class Stop(threading.Event):
    """A download's stop signal: set() also cuts the read in flight, not only the next one."""

    def __init__(self) -> None:
        super().__init__()
        self._guard: _Deadline | None = None

    def bind(self, guard: _Deadline) -> None:
        self._guard = guard
        if self.is_set():
            guard.cut()

    def set(self) -> None:
        super().set()
        if self._guard is not None:
            self._guard.cut()


class _VettedHTTPS(http.client.HTTPSConnection):
    """Connects only to a public address on port 443 (the numeric address actually used is checked)."""

    def connect(self) -> None:
        last: Exception = OSError("no public address")
        for family, kind, proto, _, address in socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM):
            if family not in (socket.AF_INET, socket.AF_INET6) or not _public_peer(address):
                last = OSError("destination rejected")
                continue
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(self.timeout)
                sock.connect(address)
            except OSError as exc:
                sock.close()
                last = exc
                continue
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
            return
        raise last


def https_transport(url: str, headers: dict[str, str], watch: Callable[[Callable[[], None]], None] | None = None) -> Response:
    """Each socket operation is bounded by SOCKET_TIMEOUT_S; watch() lets the caller's deadline cut the rest."""
    parts = urlsplit(url)
    conn = _VettedHTTPS(parts.hostname or "", 443, timeout=SOCKET_TIMEOUT_S, context=ssl.create_default_context())

    held: list[socket.socket] = []

    def abort() -> None:
        for sock in held or [conn.sock]:
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)

    if watch:
        watch(abort)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    conn.request("GET", target, headers={**headers, "Accept-Encoding": "identity", "User-Agent": "img.chip"})
    if conn.sock is not None:
        # With Connection: close, getresponse() hands the socket to the response and clears conn.sock; the abort must
        # still reach the socket the body is read from.
        held.append(conn.sock)
    response = conn.getresponse()
    original_close = response.close

    def close() -> None:
        original_close()
        conn.close()

    response.close = close  # type: ignore[method-assign]
    return response


def _allowed(url: str) -> bool:
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        return (p.scheme == "https" and p.port in (None, 443) and p.username is None
                and (host == API_HOST or (host.endswith(CONTENT_SUFFIX) and len(host) > len(CONTENT_SUFFIX))))
    except ValueError:
        return False


class Drive:
    def __init__(self, api_key: str, transport: Transport | None = None) -> None:
        self._key = api_key
        self._transport = transport or https_transport

    def redact(self, text: str) -> str:
        return text.replace(self._key, "***") if self._key else text

    def _open(self, path: str, params: dict[str, str], keys: dict[str, str | None], guard: _Deadline) -> Response:
        """GET an API path; follows redirects to Google content hosts only. Returns a 200 response or raises."""
        url = f"https://{API_HOST}{path}?{urlencode({**params, 'supportsAllDrives': 'true'})}"
        resource_keys = ",".join(f"{i}/{k}" for i, k in keys.items() if k)
        for _ in range(MAX_REDIRECTS + 1):
            if not _allowed(url):
                log.warning("gdrive redirect refused: %s", safe_url(url))
                raise UNAVAILABLE.fresh()
            headers = {"X-Goog-Api-Key": self._key} if urlsplit(url).hostname == API_HOST else {}
            if resource_keys:
                headers["X-Goog-Drive-Resource-Keys"] = resource_keys
            if guard.fired:
                raise TIMEOUT.fresh()
            try:
                response = self._transport(url, headers, watch=guard.watch)
            except (OSError, http.client.HTTPException) as exc:
                if guard.fired:
                    raise TIMEOUT.fresh() from None
                log.warning("gdrive request failed: %s %s", safe_url(url), type(exc).__name__)
                raise UNAVAILABLE.fresh() from None
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location") or ""
                response.close()
                url = location if location.startswith("https://") else ""
                continue
            if response.status == 200:
                return response
            raise self._error(response, url)
        log.warning("gdrive: too many redirects")
        raise UNAVAILABLE.fresh()

    def _error(self, response: Response, url: str) -> DriveError:
        try:
            body = json.loads(response.read(64 * 1024) or b"{}")
        except (ValueError, OSError, http.client.HTTPException):
            body = {}
        finally:
            response.close()
        error = body.get("error") if isinstance(body, dict) else None
        error = error if isinstance(error, dict) else {}
        reasons = {str(e.get("reason")) for e in error.get("errors") or [] if isinstance(e, dict)}
        reasons |= {str(d.get("reason")) for d in error.get("details") or [] if isinstance(d, dict) and d.get("reason")}
        reasons.add(str(error.get("status") or ""))
        log.warning("gdrive %s: HTTP %d %s", safe_url(url), response.status, self.redact(",".join(sorted(r for r in reasons if r))))
        if response.status == 429 or reasons & _QUOTA_REASONS:
            return QUOTA.fresh()
        if reasons & _KEY_REASONS or (response.status == 400 and "badRequest" not in reasons):
            return KEY_REFUSED.fresh()
        if response.status in (401, 403, 404):
            return NOT_PUBLIC.fresh()
        return UNAVAILABLE.fresh()

    def _json(self, path: str, params: dict[str, str], keys: dict[str, str | None], guard: _Deadline) -> dict:
        response = self._open(path, params, keys, guard)
        try:
            data = json.loads(response.read(8 * 1024 * 1024))
        except (ValueError, OSError, http.client.HTTPException):
            raise (TIMEOUT if guard.fired else UNAVAILABLE).fresh() from None
        finally:
            response.close()
        if not isinstance(data, dict):
            raise UNAVAILABLE.fresh()
        return data

    def metadata(self, file_id: str, resource_key: str | None = None, *, deadline: float | None = None) -> dict:
        with _Deadline(deadline) as guard:
            return self._json(f"{API}/{quote(file_id)}", {"fields": FIELDS}, {file_id: resource_key}, guard)

    def children(self, folder_id: str, resource_key: str | None = None, limit: int = LIST_MAX, *,
                 deadline: float | None = None) -> tuple[list[dict], bool]:
        """One level of a folder, in name order; (entries, truncated). deadline covers every page."""
        with _Deadline(deadline) as guard:
            return self._children(folder_id, resource_key, limit, guard)

    def _children(self, folder_id: str, resource_key: str | None, limit: int, guard: _Deadline) -> tuple[list[dict], bool]:
        entries: list[dict] = []
        token = ""
        while True:
            params = {"q": f"'{folder_id}' in parents and trashed=false", "includeItemsFromAllDrives": "true",
                      "fields": f"nextPageToken,files({FIELDS})", "pageSize": str(PAGE_SIZE), "orderBy": "folder,name"}
            if token:
                params["pageToken"] = token
            page = self._json(API, params, {folder_id: resource_key}, guard)
            files = page.get("files")
            entries.extend(f for f in (files if isinstance(files, list) else []) if isinstance(f, dict))
            token = page.get("nextPageToken") or ""
            if len(entries) >= limit:
                return entries[:limit], bool(token) or len(entries) > limit
            if not token:
                return entries, False

    def download(self, file_id: str, resource_key: str | None, dest: Path, limit: int, *,
                 stop: threading.Event | None = None, deadline: float | None = None,
                 progress: Callable[[int], None] | None = None) -> int:
        """Stream the file into dest; cut at limit bytes whatever the metadata said, and at deadline even mid-read."""
        with _Deadline(deadline) as guard:
            if isinstance(stop, Stop):
                stop.bind(guard)
            count = self._download(file_id, resource_key, dest, limit, stop, guard, progress)
            if guard.fired:  # an aborted socket can look like a clean end of file
                raise TIMEOUT.fresh()
        if count == 0:
            raise DriveError(422, "invalid", "Tệp trên Google Drive rỗng.")
        return count

    def _download(self, file_id: str, resource_key: str | None, dest: Path, limit: int,
                  stop: threading.Event | None, guard: _Deadline, progress: Callable[[int], None] | None) -> int:
        response = self._open(f"{API}/{quote(file_id)}", {"alt": "media"}, {file_id: resource_key}, guard)
        count = 0
        try:
            with dest.open("wb") as out:
                while True:
                    if stop is not None and stop.is_set():
                        raise UNAVAILABLE.fresh()
                    if guard.fired:
                        raise TIMEOUT.fresh()
                    try:
                        chunk = response.read(CHUNK)
                    except (OSError, http.client.HTTPException) as exc:
                        if guard.fired:
                            raise TIMEOUT.fresh() from None
                        log.warning("gdrive download interrupted: %s", type(exc).__name__)
                        raise UNAVAILABLE.fresh() from None
                    if not chunk:
                        break
                    count += len(chunk)
                    if count > limit:
                        raise TOO_LARGE.fresh()
                    out.write(chunk)
                    if progress:
                        progress(count)
        finally:
            response.close()
        return count
