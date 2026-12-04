"""Google Drive through the official Drive API v3: public links (API key) and Shared Drives (service account).

Only www.googleapis.com is called with the API key, which travels in the X-Goog-Api-Key header and never in a URL. A
service account signs a JWT (RS256, scope drive) for oauth2.googleapis.com and gets an access token that lives
in memory only; it travels as a Bearer header to Google hosts. A
download may be redirected to a Google content host; every hop is checked (HTTPS, port 443, allowed host) and every
connection is made to a vetted public address (music_links._public_peer), so a redirect cannot reach the internal
network. Nothing here logs a URL with its query string, a header or a response body.

Writing (Shared Drives only) creates folders and new files through a resumable upload. It never changes, renames, moves
or deletes a file that is already on Drive: a name taken by other content gets a " (1)" suffix, the same content is
left alone.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import logging
import re
import socket
import ssl
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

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
_OAUTH_ERRORS = {"invalid_request", "invalid_client", "invalid_grant", "unauthorized_client", "unsupported_grant_type",
                 "invalid_scope", "access_denied", "rate_limit_exceeded", "temporarily_unavailable", "server_error"}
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
FORBIDDEN = DriveError(403, "gdrive_forbidden", "Tệp không còn được chia sẻ cho app.")
SA_REFUSED = DriveError(502, "gdrive_unavailable",
                        "Google từ chối service account của app. Quản trị viên cần kiểm tra GDRIVE_SA_JSON_B64.")
BAD_REQUEST = DriveError(422, "gdrive_bad_request", "Google Drive không nhận yêu cầu này. Mở lại thư mục rồi thử lại.")
NO_THUMB = DriveError(404, "gdrive_no_thumbnail", "Tệp không có ảnh thu nhỏ.")
NO_WRITE = DriveError(403, "gdrive_no_write", "Tài khoản app chỉ có quyền xem drive này; cần quyền Người đóng góp.")
BAD_TARGET = DriveError(422, "gdrive_bad_target", "Chỉ đưa lên được thư mục trong Shared Drive đã chia sẻ cho app.")
MISMATCH = DriveError(502, "gdrive_mismatch", "Bản trên Google Drive không khớp với bản trong kho, hãy thử lại.")
TARGET_CHANGED = DriveError(409, "gdrive_target_changed",
                            "Thư mục đích đã bị chuyển, xoá hoặc không còn trong Shared Drive đã chọn; hãy gửi lại và chọn thư mục.")
NAME_PAGES_MAX = 500  # pages of names looked through in one folder before giving up (never a guess on a partial list)

UPLOAD_PATH = "/upload/drive/v3/files"
UPLOAD_CHUNK = 8 * 1024 * 1024  # a multiple of 256 KiB, as resumable uploads require (all but the last chunk)
UPLOAD_BACKOFF = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)  # waits between failed chunks in a row; then the upload fails
UPLOAD_FIELDS = "id,name,md5Checksum,size"
_WRITE_DENIED = {"insufficientFilePermissions", "insufficientPermissions", "cannotAddChild", "forbidden",
                 "teamDrivePermissionNotSupported", "PERMISSION_DENIED"}

TOKEN_HOST = "oauth2.googleapis.com"
TOKEN_URL = f"https://{TOKEN_HOST}/token"
# Full Drive scope: drive.file cannot add files to folders the app did not create. What the app may write is still bounded
# by the service account's role on each Shared Drive (Contributor or above to upload), and the app only ever adds files.
SCOPE = "https://www.googleapis.com/auth/drive"
TOKEN_EARLY_S = 300  # a token is renewed this long before it expires
SHARED_FIELDS = "id,name,mimeType,size,modifiedTime,hasThumbnail,thumbnailLink,parents"
FOLDER_TTL_S, FOLDER_CACHE_MAX = 300.0, 2000  # folder names and parents, for breadcrumbs without a call per level
SHARED_PAGE = 100
THUMB_MAX = 512 * 1024
THUMB_TYPES = {"image/jpeg", "image/png", "image/webp"}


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


_ID_RUN = re.compile(r"[A-Za-z0-9_-]{10,}")


def safe_url(url: str) -> str:
    """A URL fit for a log line: scheme, host and path, never the query (keys, signatures) or fragment, with anything
    shaped like a Drive id in the path masked (file and folder ids stay out of the log)."""
    try:
        p = urlsplit(url)
        return f"{p.scheme}://{p.hostname or ''}{_ID_RUN.sub('…', p.path)}"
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
# (url, headers, watch=None, body=None, method=None): body given means POST; method is passed only for PUT.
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


def https_transport(url: str, headers: dict[str, str], watch: Callable[[Callable[[], None]], None] | None = None,
                    body: bytes | None = None, method: str | None = None) -> Response:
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
    conn.request(method or ("GET" if body is None else "POST"), target, body=body,
                 headers={**headers, "Accept-Encoding": "identity", "User-Agent": "img.chip"})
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


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class ServiceAccount:
    """A service account's signing key and the access token it earns. The token lives in memory only and is renewed
    TOKEN_EARLY_S before it expires; neither the key nor the token is ever logged or returned."""

    def __init__(self, email: str, private_key: rsa.RSAPrivateKey) -> None:
        self.email, self._private = email, private_key
        self._token, self._renew_at, self._expires_at = "", 0.0, 0.0
        self._lock = threading.Lock()
        self._renewing: threading.Event | None = None  # set when the renewal in flight ends

    def __repr__(self) -> str:
        return "ServiceAccount(***)"

    @classmethod
    def from_b64(cls, value: str) -> ServiceAccount | None:
        """The service account JSON, base64 encoded (GDRIVE_SA_JSON_B64); None when empty or unusable."""
        if not value.strip():
            return None
        try:
            info = json.loads(base64.b64decode(value.strip()))
            key = serialization.load_pem_private_key(str(info["private_key"]).encode(), password=None)
            email = str(info["client_email"])
            if not isinstance(key, rsa.RSAPrivateKey) or "@" not in email:
                raise ValueError
        except Exception:  # noqa: BLE001 — the parser's message may quote the key: never echo it
            log.warning("GDRIVE_SA_JSON_B64 is not a usable service account JSON in base64; Shared Drive stays off")
            return None
        return cls(email, key)

    def assertion(self, now: float) -> str:
        head = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims = _b64url(json.dumps({"iss": self.email, "scope": SCOPE, "aud": TOKEN_URL,
                                     "iat": int(now), "exp": int(now) + 3600}).encode())
        signature = self._private.sign(f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{head}.{claims}.{_b64url(signature)}"

    def current(self) -> str:
        return self._token

    def invalidate(self, token: str) -> None:
        with self._lock:
            if self._token == token:
                self._token, self._renew_at, self._expires_at = "", 0.0, 0.0

    def token(self, transport: Transport, guard: _Deadline) -> str:
        """A valid access token. One caller at a time asks Google for a new one, outside the lock: the others use the
        old token while it is still valid, or wait for the new one no longer than their own deadline."""
        while True:
            with self._lock:
                now = time.monotonic()
                if self._token and now < self._renew_at:
                    return self._token
                stale = self._token if self._token and now < self._expires_at else ""
                event = self._renewing
                if event is None:
                    event = self._renewing = threading.Event()
                    break
            if stale:
                return stale
            wait = None if guard.deadline is None else guard.deadline - time.monotonic()
            if (wait is not None and wait <= 0) or not event.wait(wait):
                raise TIMEOUT.fresh()
            if guard.fired:
                raise TIMEOUT.fresh()
        token, lifetime = "", 0.0
        try:
            token, lifetime = self._fetch(transport, guard)
            return token
        finally:
            with self._lock:
                if token:
                    start = time.monotonic()
                    # Renewed 5 minutes before expiry; a lifetime shorter than twice that is renewed half-way instead.
                    self._token, self._expires_at = token, start + lifetime
                    self._renew_at = start + lifetime - min(TOKEN_EARLY_S, lifetime / 2)
                self._renewing = None
            event.set()

    def _fetch(self, transport: Transport, guard: _Deadline) -> tuple[str, float]:
        """Trade a signed JWT for an access token: (token, lifetime in seconds)."""
        now = time.time()
        body = urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                          "assertion": self.assertion(now)}).encode()
        if guard.fired:
            raise TIMEOUT.fresh()
        try:
            response = transport(TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"},
                                 watch=guard.watch, body=body)
        except (OSError, http.client.HTTPException) as exc:
            if guard.fired:
                raise TIMEOUT.fresh() from None
            log.warning("gdrive token request failed: %s", type(exc).__name__)
            raise UNAVAILABLE.fresh() from None
        try:
            data = json.loads(response.read(64 * 1024) or b"{}")
        except (ValueError, OSError, http.client.HTTPException):
            if guard.fired:
                raise TIMEOUT.fresh() from None
            data = {}
        finally:
            response.close()
        token = data.get("access_token") if isinstance(data, dict) else None
        if response.status != 200 or not isinstance(token, str) or not token:
            reason = data.get("error") if isinstance(data, dict) else None
            # Only OAuth's own error codes reach the log: any other text in the field could echo something secret.
            log.warning("gdrive service account token refused: HTTP %d %s", response.status,
                        reason if isinstance(reason, str) and reason in _OAUTH_ERRORS else "")
            if response.status == 429:
                raise QUOTA.fresh()
            raise (SA_REFUSED if response.status in (400, 401, 403) else UNAVAILABLE).fresh()
        try:
            lifetime = max(0.0, float(data.get("expires_in") or 3600))
        except (TypeError, ValueError):
            lifetime = 3600.0
        return token, lifetime

def _query_text(text: str) -> str:
    """A string literal for a Drive search query (q): backslashes and quotes escaped."""
    return text.replace("\\", "\\\\").replace("'", "\\'")


class Drive:
    def __init__(self, auth: str | ServiceAccount, transport: Transport | None = None) -> None:
        self._sa = auth if isinstance(auth, ServiceAccount) else None
        self._key = "" if self._sa else str(auth)
        self._transport = transport or https_transport
        self._folders: OrderedDict[str, tuple[float, dict]] = OrderedDict()  # id -> (expiry, name/parent/drive)
        self._folders_lock = threading.Lock()

    @property
    def shared(self) -> bool:
        return self._sa is not None

    def redact(self, text: str) -> str:
        for secret in (self._key, self._sa.current() if self._sa else ""):
            if secret:
                text = text.replace(secret, "***")
        return text

    def _auth(self, host: str, guard: _Deadline) -> dict[str, str]:
        """The credential for one hop: the API key to the API host only; a service account's token to Google hosts
        (a private file's content or thumbnail on a content host needs it too)."""
        if self._sa is not None:
            if host == API_HOST or host.endswith(CONTENT_SUFFIX):
                return {"Authorization": "Bearer " + self._sa.token(self._transport, guard)}
            return {}
        return {"X-Goog-Api-Key": self._key} if host == API_HOST else {}

    def _open(self, path: str, params: dict[str, str], keys: dict[str, str | None], guard: _Deadline,
              url: str | None = None) -> Response:
        """GET an API path (or a Google URL); follows redirects to Google content hosts only. Returns a 200 response or
        raises. A service account's rejected token is renewed once."""
        if url is None:
            extra = {"supportsAllDrives": "true"} if path.startswith(API) else {}
            url = f"https://{API_HOST}{path}?{urlencode({**params, **extra})}"
        resource_keys = ",".join(f"{i}/{k}" for i, k in keys.items() if k)
        renewed = False
        hops = 0
        while hops <= MAX_REDIRECTS:
            if not _allowed(url):
                log.warning("gdrive redirect refused: %s", safe_url(url))
                raise UNAVAILABLE.fresh()
            headers = self._auth(urlsplit(url).hostname or "", guard)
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
                hops += 1
                continue
            if response.status == 200:
                return response
            if response.status == 401 and self._sa is not None and not renewed:
                response.close()
                self._sa.invalidate(headers.get("Authorization", "")[7:])
                renewed = True
                continue
            raise self._error(response, url)
        log.warning("gdrive: too many redirects")
        raise UNAVAILABLE.fresh()

    def _error(self, response: Response, url: str, writing: bool = False) -> DriveError:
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
        if self._sa is not None:
            if reasons & _KEY_REASONS:  # Drive API off in the account's project, or the account refused
                return SA_REFUSED.fresh()
            if response.status == 400:  # a stale page token or a query Drive does not take
                return BAD_REQUEST.fresh()
            if writing and response.status == 403 and (reasons & _WRITE_DENIED or not reasons - {""}):
                return NO_WRITE.fresh()  # the drive is shared with the account, but as a viewer
            # not shared with the service account (any more), or gone
            return FORBIDDEN.fresh() if response.status in (401, 403, 404) else UNAVAILABLE.fresh()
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

    def metadata(self, file_id: str, resource_key: str | None = None, *, deadline: float | None = None,
                 fields: str = FIELDS) -> dict:
        with _Deadline(deadline) as guard:
            return self._json(f"{API}/{quote(file_id)}", {"fields": fields}, {file_id: resource_key}, guard)

    def drives(self, *, deadline: float | None = None) -> list[dict[str, str]]:
        """The Shared Drives the service account is a member of."""
        out: list[dict[str, str]] = []
        token = ""
        with _Deadline(deadline) as guard:
            for _ in range(20):
                params = {"pageSize": "100", "fields": "nextPageToken,drives(id,name,capabilities/canAddChildren)"}
                if token:
                    params["pageToken"] = token
                page = self._json("/drive/v3/drives", params, {}, guard)
                for d in page.get("drives") or []:
                    if isinstance(d, dict) and _ID.fullmatch(str(d.get("id") or "")):
                        caps = d.get("capabilities") if isinstance(d.get("capabilities"), dict) else {}
                        out.append({"id": str(d["id"]), "name": str(d.get("name") or ""),
                                    "write": caps.get("canAddChildren") is True})
                token = page.get("nextPageToken") or ""
                if not token:
                    break
        return out

    def level(self, drive_id: str, folder_id: str, query: str = "", page_token: str = "", *,
              deadline: float | None = None, folders_only: bool = False) -> tuple[list[dict], str]:
        """One page of a Shared Drive folder, or of a name search across the whole drive: folders first, then by name.
        (entries, next page token). folders_only: the folders alone (choosing where files go)."""
        where = f"name contains '{_query_text(query)}'" if query else f"'{folder_id}' in parents"
        if folders_only:
            where += f" and mimeType = '{FOLDER_MIME}'"
        params = {"corpora": "drive", "driveId": drive_id, "includeItemsFromAllDrives": "true",
                  "q": f"{where} and trashed=false", "orderBy": "folder,name", "pageSize": str(SHARED_PAGE),
                  "fields": f"nextPageToken,files({SHARED_FIELDS})"}
        if page_token:
            params["pageToken"] = page_token
        with _Deadline(deadline) as guard:
            page = self._json(API, params, {}, guard)
        files = page.get("files")
        entries = [f for f in (files if isinstance(files, list) else []) if isinstance(f, dict)]
        for entry in entries:  # the folders listed here are known: opening one needs no call for its breadcrumb
            if entry.get("mimeType") == FOLDER_MIME and isinstance(entry.get("id"), str):
                self._keep_folder(entry["id"], {**entry, "driveId": drive_id})
        token = page.get("nextPageToken")
        return entries, token if isinstance(token, str) else ""

    def _keep_folder(self, folder_id: str, meta: dict) -> None:
        with self._folders_lock:
            self._folders[folder_id] = (time.monotonic() + FOLDER_TTL_S, meta)
            self._folders.move_to_end(folder_id)
            while len(self._folders) > FOLDER_CACHE_MAX:
                self._folders.popitem(last=False)

    def _folder(self, folder_id: str, guard: _Deadline) -> dict:
        with self._folders_lock:
            hit = self._folders.get(folder_id)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        meta = self._json(f"{API}/{quote(folder_id)}", {"fields": "id,name,mimeType,parents,driveId"}, {}, guard)
        self._keep_folder(folder_id, meta)
        return meta

    def breadcrumb(self, drive_id: str, folder_id: str, *, deadline: float | None = None) -> list[dict[str, str]]:
        """The folders from the drive's root down to folder_id (the root itself excluded); refuses another drive's.
        Folders seen in a listing in the last few minutes cost no call."""
        chain: list[dict[str, str]] = []
        current = folder_id
        with _Deadline(deadline) as guard:
            while current != drive_id and len(chain) < 30:
                meta = self._folder(current, guard)
                if meta.get("driveId") != drive_id or meta.get("mimeType") != FOLDER_MIME:
                    raise FORBIDDEN.fresh()
                chain.append({"id": current, "name": str(meta.get("name") or "")})
                parents = meta.get("parents")
                current = str(parents[0]) if isinstance(parents, list) and parents else drive_id
        return chain[::-1]

    def thumbnail(self, link: str, *, deadline: float | None = None) -> tuple[bytes, str]:
        """Drive's small preview of a file from the thumbnailLink of a listing: (bytes, content type). The link needs
        the token, so the app proxies it."""
        if not isinstance(link, str) or not _allowed(link):
            raise NO_THUMB.fresh()
        with _Deadline(deadline) as guard:
            try:
                response = self._open("", {}, {}, guard, url=link)
            except DriveError as exc:  # a preview gone or refused is just no preview (remembered as such by the app)
                if exc.code == FORBIDDEN.code:
                    raise NO_THUMB.fresh() from None
                raise
            try:
                kind = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
                data = response.read(THUMB_MAX + 1)
            except (OSError, http.client.HTTPException):
                raise (TIMEOUT if guard.fired else UNAVAILABLE).fresh() from None
            finally:
                response.close()
        if kind not in THUMB_TYPES or not data or len(data) > THUMB_MAX:
            raise NO_THUMB.fresh()
        return data, kind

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

    # Writing: Shared Drives only (service account). Nothing on Drive is ever changed or deleted, only added.
    def _send(self, method: str, url: str, guard: _Deadline, body: bytes | None = None,
              headers: dict[str, str] | None = None) -> Response:
        """One request whatever its status (a rejected token is renewed once); network errors raise UNAVAILABLE."""
        renewed = False
        while True:
            if not _allowed(url):
                raise UNAVAILABLE.fresh()
            sent = {**(headers or {}), **self._auth(urlsplit(url).hostname or "", guard)}
            if guard.fired:
                raise TIMEOUT.fresh()
            try:
                response = self._transport(url, sent, watch=guard.watch, body=body,
                                           **({"method": method} if method not in ("GET", "POST") else {}))
            except (OSError, http.client.HTTPException) as exc:
                if guard.fired:
                    raise TIMEOUT.fresh() from None
                log.warning("gdrive %s failed: %s %s", method, safe_url(url), type(exc).__name__)
                raise UNAVAILABLE.fresh() from None
            if response.status == 401 and self._sa is not None and not renewed:
                response.close()
                self._sa.invalidate(sent.get("Authorization", "")[7:])
                renewed = True
                continue
            return response

    def _write_json(self, method: str, url: str, guard: _Deadline, payload: dict | None = None,
                    headers: dict[str, str] | None = None, ok: tuple[int, ...] = (200,)) -> tuple[Response, dict]:
        body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
        sent = {"Content-Type": "application/json; charset=UTF-8", **(headers or {})} if body is not None else headers
        response = self._send(method, url, guard, body, sent)
        if response.status not in ok:
            raise self._error(response, url, writing=True)
        try:
            data = json.loads(response.read(1024 * 1024) or b"{}")
        except (ValueError, OSError, http.client.HTTPException):
            data = {}
        finally:
            response.close()
        return response, data if isinstance(data, dict) else {}

    def write_target(self, folder_id: str, *, drive_id: str | None = None, deadline: float | None = None) -> dict[str, str]:
        """A place the app may put files: the root of a Shared Drive the account is a member of, or a folder (not in the
        trash) inside one, where the account may add files (Contributor or above). {"id", "drive", "name"}; anything
        else (My Drive, a file, another drive) is refused. drive_id: the drive it was chosen in (a job checking again
        before it sends); a folder since moved elsewhere or trashed is TARGET_CHANGED."""
        drives = {d["id"]: d for d in self.drives(deadline=deadline)}
        changed = TARGET_CHANGED if drive_id is not None else BAD_TARGET
        if folder_id in drives:
            if drive_id is not None and drive_id != folder_id:
                raise TARGET_CHANGED.fresh()
            if not drives[folder_id]["write"]:
                raise NO_WRITE.fresh()
            return {"id": folder_id, "drive": folder_id, "name": drives[folder_id]["name"]}
        with _Deadline(deadline) as guard:
            meta = self._json(f"{API}/{quote(folder_id)}",
                              {"fields": "id,name,mimeType,driveId,trashed,capabilities/canAddChildren"}, {}, guard)
        if meta.get("mimeType") != FOLDER_MIME or meta.get("trashed") or meta.get("driveId") not in drives:
            raise changed.fresh()
        if drive_id is not None and meta.get("driveId") != drive_id:
            raise TARGET_CHANGED.fresh()
        caps = meta.get("capabilities") if isinstance(meta.get("capabilities"), dict) else {}
        if caps.get("canAddChildren") is not True:
            raise NO_WRITE.fresh()
        return {"id": folder_id, "drive": str(meta["driveId"]), "name": str(meta.get("name") or "")}

    def _named(self, parent: str, drive_id: str, prefix: str, guard: _Deadline, folders: bool = False) -> list[dict]:
        """Entries of parent (not trashed) whose name starts with prefix, as Drive matches it (callers compare exactly)."""
        where = f"'{parent}' in parents and trashed=false and name contains '{_query_text(prefix)}'"
        if folders:
            where += f" and mimeType = '{FOLDER_MIME}'"
        out: list[dict] = []
        token = ""
        for _ in range(NAME_PAGES_MAX):
            params = {"corpora": "drive", "driveId": drive_id, "includeItemsFromAllDrives": "true", "q": where,
                      "orderBy": "folder,name", "pageSize": str(PAGE_SIZE),
                      "fields": "nextPageToken,files(id,name,mimeType,md5Checksum,size)"}
            if token:
                params["pageToken"] = token
            page = self._json(API, params, {}, guard)
            files = page.get("files")
            out += [f for f in (files if isinstance(files, list) else []) if isinstance(f, dict)]
            token = page.get("nextPageToken") or ""
            if not token:
                return out
        log.warning("gdrive: too many names to look through in one folder")
        raise UNAVAILABLE.fresh()

    def ensure_folder(self, parent: str, drive_id: str, name: str, *, deadline: float | None = None) -> str:
        """The id of the folder called name (exactly) in parent; created when there is none. One at a time per parent,
        so two exports at once do not make two folders of the same name."""
        with _lock_for(("folder", parent)), _Deadline(deadline) as guard:
            for entry in self._named(parent, drive_id, name, guard, folders=True):
                if entry.get("name") == name and entry.get("mimeType") == FOLDER_MIME and _ID.fullmatch(str(entry.get("id"))):
                    return str(entry["id"])
            _, data = self._write_json("POST", f"https://{API_HOST}{API}?{urlencode({'supportsAllDrives': 'true', 'fields': 'id'})}",
                                       guard, {"name": name, "mimeType": FOLDER_MIME, "parents": [parent]})
        if not _ID.fullmatch(str(data.get("id") or "")):
            raise UNAVAILABLE.fresh()
        return str(data["id"])

    def put_file(self, parent: str, drive_id: str, name: str, size: int, mime: str, read: Callable[[int, int], bytes], *,
                 key: str = "", under: str | None = None, reserved: Callable[[], set[str]] = set, saved: dict | None = None,
                 remember: Callable[[dict], None] = lambda _: None, progress: Callable[[int], None] | None = None,
                 stop: threading.Event | None = None, deadline: float | None = None) -> dict:
        """Put size bytes (read(start, end) gives bytes start..end inclusive) into parent as a new file called name.
        A file of that name (or a suffixed one) with the same MD5 already there: nothing is sent ({"exists": True}).
        The name taken by other content, a folder, or another upload still under way (reserved(): the names other
        unfinished uploads into parent hold): "name (1).ext", "(2)"…. saved: the session, name and parent of an earlier
        attempt, resumed where Drive stopped unless a copy has landed since or the name is now taken; remember(...) is
        told each new one, and is dropped when name has changed since (the file was renamed in the app). Another
        upload under way in this process into parent under name or a suffixed one, with the same content: wait for
        it, then look again (its copy then counts as already there). key: the stored file (one upload of it into a
        folder at a time). under: the folder parent
        must sit directly in (a subfolder made for an app folder). Right before a session is opened or resumed, parent
        is checked to be still in drive_id (and under): else TARGET_CHANGED and no byte is sent. Returns {"id", "name",
        "exists"}."""
        if size <= 0:
            raise DriveError(422, "invalid", "Tệp rỗng.")
        saved = dict(saved or {})
        if not saved.get("session") or saved.get("parent") != parent:
            saved = {}
        content: list[str] = []

        def digest() -> str:
            if not content:
                content.append(_md5(read, size, stop))
            return content[0]

        with _lock_for(("send", parent, key or name)), _Deadline(deadline) as guard:
            if isinstance(stop, Stop):
                stop.bind(guard)
            tries = 0
            while tries < 3:
                with _lock_for(("names", parent)):  # one naming decision at a time per folder, kept until written down
                    twin = self._twin(parent, name, digest)
                    if twin is None:
                        final = self._free_name(parent, drive_id, name, digest, guard, reserved(), saved.get("drive_name"))
                        if final is None:
                            if saved:
                                remember({"session": None, "drive_name": None, "parent": None})
                            return {"id": "", "name": name, "exists": True}
                        # After waiting for the locks, listing names and hashing: the folder may have moved meanwhile.
                        self._check_parent(parent, drive_id, under, guard)
                        if final != saved.get("drive_name"):
                            saved = {"session": self._start_upload(parent, final, size, mime, guard),
                                     "drive_name": final, "parent": parent}
                            remember(saved)
                        sending = _Sending(digest)
                        with _SENDING_LOCK:
                            _SENDING[(parent, final)] = sending
                if twin is not None:  # the same content is being sent into this folder: wait for it, then look again
                    while not twin.done.wait(0.2):
                        if (stop is not None and stop.is_set()) or guard.fired:
                            raise UNAVAILABLE.fresh()
                    continue
                try:
                    meta = self._transfer(saved["session"], size, read, guard, stop, progress)
                except _SessionGone:
                    tries += 1
                    saved = {}
                    remember({"session": None, "drive_name": None, "parent": None})
                    continue
                finally:
                    with _SENDING_LOCK:
                        if _SENDING.get((parent, final)) is sending:
                            del _SENDING[(parent, final)]
                    sending.done.set()
                return {"id": str(meta.get("id") or ""), "name": str(meta.get("name") or final), "exists": False}
        raise UNAVAILABLE.fresh()

    def _check_parent(self, parent: str, drive_id: str, under: str | None, guard: _Deadline) -> None:
        """The folder about to receive a file is still a folder (not trashed) in drive_id, directly inside under."""
        if parent == drive_id and under is None:
            return  # a Shared Drive's root does not move
        meta = self._json(f"{API}/{quote(parent)}", {"fields": "id,mimeType,driveId,trashed,parents"}, {}, guard)
        parents = meta.get("parents") if isinstance(meta.get("parents"), list) else []
        if (meta.get("mimeType") != FOLDER_MIME or meta.get("trashed") or meta.get("driveId") != drive_id
                or (under is not None and under not in parents)):
            log.warning("gdrive upload target moved, trashed or left the chosen drive")
            raise TARGET_CHANGED.fresh()

    @staticmethod
    def _twin(parent: str, name: str, md5: Callable[[], str]) -> _Sending | None:
        """An upload under way in this process into parent, under name or a suffixed form of it, with the same content
        (MD5s are worked out only when such an upload exists)."""
        pattern = _family(name)[0]
        with _SENDING_LOCK:
            near = [s for (folder, final), s in _SENDING.items() if folder == parent and pattern.fullmatch(final)]
        return next((s for s in near if s.digest() == md5()), None)

    def _free_name(self, parent: str, drive_id: str, name: str, md5: Callable[[], str], guard: _Deadline,
                   reserved: set[str], current: str | None = None) -> str | None:
        """The name to send under: None when a copy with the same content is there (any file called name or a
        suffixed name), else current (the name an earlier attempt holds) if still free, else the first free one."""
        pattern, stem, suffix = _family(name)
        occupied: set[str] = set()
        sums: set[str] = set()
        entries = [(str(e.get("name") or ""), e.get("mimeType") == FOLDER_MIME, str(e.get("md5Checksum") or ""))
                   for e in self._named(parent, drive_id, stem, guard)]
        for entry_name, is_folder, checksum in entries:
            occupied.add(entry_name)  # files and folders alike: a name in use is never given again
            if not is_folder and checksum and pattern.fullmatch(entry_name):
                sums.add(checksum)
        if sums and md5() in sums:
            return None
        taken = occupied | reserved
        if current and current not in taken and pattern.fullmatch(current):  # not when the file was renamed since
            return current
        n = 0
        while (candidate := name if n == 0 else f"{stem} ({n}){suffix}") in taken:
            n += 1
        return candidate

    def _start_upload(self, parent: str, name: str, size: int, mime: str, guard: _Deadline) -> str:
        url = f"https://{API_HOST}{UPLOAD_PATH}?" + urlencode({"uploadType": "resumable", "supportsAllDrives": "true",
                                                               "fields": UPLOAD_FIELDS})
        response, _ = self._write_json("POST", url, guard, {"name": name, "parents": [parent]},
                                       {"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)})
        location = response.getheader("Location") or ""
        if not _allowed(location) or urlsplit(location).path != UPLOAD_PATH:
            log.warning("gdrive upload session refused: %s", safe_url(location))
            raise UNAVAILABLE.fresh()
        return location

    def _transfer(self, session: str, size: int, read: Callable[[int, int], bytes], guard: _Deadline,
                  stop: threading.Event | None, progress: Callable[[int], None] | None) -> dict:
        """Send the bytes Drive does not have yet, chunk by chunk; after a failed chunk ask Drive where it stands and go on
        from there. The MD5 of what was sent is checked against Drive's own at the end."""
        digest, hashed = hashlib.md5(), 0

        def catch_up(upto: int) -> None:  # hash bytes Drive already holds (an earlier attempt sent them)
            nonlocal digest, hashed
            if hashed > upto:
                digest, hashed = hashlib.md5(), 0
            while hashed < upto:
                end = min(upto, hashed + UPLOAD_CHUNK)
                digest.update(read(hashed, end - 1))
                hashed = end

        failures = 0

        def pause() -> None:  # a failure, or Drive taking nothing: wait, unless the retries are used up
            nonlocal failures
            if failures >= len(UPLOAD_BACKOFF):
                raise UNAVAILABLE.fresh()
            wait = UPLOAD_BACKOFF[failures]
            failures += 1
            if (stop.wait(wait) if stop is not None else time.sleep(wait)) or guard.fired:
                raise (TIMEOUT if guard.fired else UNAVAILABLE).fresh()

        def where() -> tuple[int, dict | None]:
            while True:
                try:
                    return self._status(session, size, guard)
                except DriveError as exc:
                    if exc.code != UNAVAILABLE.code:
                        raise
                pause()

        offset, done = where()
        while done is None:
            if stop is not None and stop.is_set():
                raise UNAVAILABLE.fresh()
            if progress:
                progress(offset)
            end = min(size, offset + UPLOAD_CHUNK)
            chunk: bytes | None = read(offset, end - 1)
            if len(chunk) != end - offset:
                raise UNAVAILABLE.fresh()
            try:
                response = self._send("PUT", session, guard, chunk,
                                      {"Content-Range": f"bytes {offset}-{end - 1}/{size}"})
            except DriveError as exc:
                if exc.code != UNAVAILABLE.code:
                    raise
                response = None
            if response is not None and response.status in (200, 201, 308):
                accepted, done = self._outcome(response, session, size)
                if accepted > offset and hashed == offset:
                    digest.update(memoryview(chunk)[:accepted - offset])  # no copy of the chunk
                    hashed = accepted
                chunk = None  # one chunk in memory at a time: dropped before anything else is read
                if accepted > offset:
                    failures = 0  # only progress earns the retries back
                elif done is None:
                    pause()
                offset = accepted
                continue
            chunk = None
            if response is not None:
                if response.status in (404, 410):
                    response.close()
                    raise _SessionGone()
                if response.status != 429 and response.status < 500:
                    raise self._error(response, session, writing=True)
                response.close()
            pause()
            offset, done = where()
        catch_up(size)
        if str(done.get("md5Checksum") or "") != digest.hexdigest() or str(done.get("size") or size) != str(size):
            log.warning("gdrive upload landed with another checksum")
            raise MISMATCH.fresh()
        return done

    def _status(self, session: str, size: int, guard: _Deadline) -> tuple[int, dict | None]:
        """Where an upload session stands: (bytes Drive holds, the file's metadata once complete)."""
        response = self._send("PUT", session, guard, b"", {"Content-Range": f"bytes */{size}"})
        if response.status in (404, 410):
            response.close()
            raise _SessionGone()
        if response.status not in (200, 201, 308):
            if response.status == 429 or response.status >= 500:
                response.close()
                raise UNAVAILABLE.fresh()
            raise self._error(response, session, writing=True)
        return self._outcome(response, session, size)

    @staticmethod
    def _outcome(response: Response, session: str, size: int) -> tuple[int, dict | None]:
        try:
            if response.status == 308:
                match = re.fullmatch(r"bytes=0-(\d+)", (response.getheader("Range") or "").strip())
                return (int(match.group(1)) + 1 if match else 0), None
            try:
                data = json.loads(response.read(64 * 1024) or b"{}")
            except (ValueError, OSError, http.client.HTTPException):
                raise UNAVAILABLE.fresh() from None
            return size, data if isinstance(data, dict) else {}
        finally:
            response.close()


class _SessionGone(Exception):
    """Drive no longer knows the upload session (expired or never finished): start a new one."""


_locks: dict[tuple, list] = {}
_locks_guard = threading.Lock()


class _lock_for:
    """A lock per key (a parent folder, a file name in a folder), dropped when nobody holds or waits for it."""

    def __init__(self, key: tuple) -> None:
        self.key = key

    def __enter__(self) -> None:
        with _locks_guard:
            entry = _locks.get(self.key)
            if entry is None:
                entry = _locks[self.key] = [threading.Lock(), 0]
            entry[1] += 1
        entry[0].acquire()

    def __exit__(self, *exc: object) -> None:
        with _locks_guard:
            entry = _locks[self.key]
            entry[0].release()
            entry[1] -= 1
            if not entry[1]:
                del _locks[self.key]


class _Sending:
    """An upload under way in this process: its folder, final name, content (MD5, worked out only when asked) and
    whether it has ended. Another upload of the same content into the same folder waits for it instead of making a
    second copy under a suffixed name."""

    def __init__(self, digest: Callable[[], str]) -> None:
        self.digest, self.done = digest, threading.Event()


_SENDING: dict[tuple[str, str], _Sending] = {}  # (folder, final name) → upload under way
_SENDING_LOCK = threading.Lock()


def _family(name: str) -> tuple[re.Pattern[str], str, str]:
    """name and its suffixed forms ("a.png", "a (1).png"…) as a pattern, with the stem and the ".ext" part."""
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    suffix = f".{ext}" if ext else ""
    return re.compile(re.escape(stem) + r"(?: \((\d+)\))?" + re.escape(suffix)), stem, suffix


def _md5(read: Callable[[int, int], bytes], size: int, stop: threading.Event | None) -> str:
    digest = hashlib.md5()
    for start in range(0, size, UPLOAD_CHUNK):
        if stop is not None and stop.is_set():
            raise UNAVAILABLE.fresh()
        digest.update(read(start, min(size, start + UPLOAD_CHUNK) - 1))
    return digest.hexdigest()
