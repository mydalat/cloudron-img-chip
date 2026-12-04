"""Google Drive through the official Drive API v3: public links (API key) and Shared Drives (service account).

Only www.googleapis.com is called with the API key, which travels in the X-Goog-Api-Key header and never in a URL. A
service account signs a JWT (RS256, scope drive.readonly) for oauth2.googleapis.com and gets an access token that lives
in memory only; it travels as a Bearer header to Google hosts. A
download may be redirected to a Google content host; every hop is checked (HTTPS, port 443, allowed host) and every
connection is made to a vetted public address (music_links._public_peer), so a redirect cannot reach the internal
network. Nothing here logs a URL with its query string, a header or a response body.
"""

from __future__ import annotations

import base64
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

TOKEN_HOST = "oauth2.googleapis.com"
TOKEN_URL = f"https://{TOKEN_HOST}/token"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"  # read only: the app never writes to or deletes from Drive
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
Transport = Callable[..., Response]  # (url, headers, watch=None, body=None): body given means POST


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
                    body: bytes | None = None) -> Response:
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
    conn.request("GET" if body is None else "POST", target, body=body,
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
        if self._sa is not None:
            if reasons & _KEY_REASONS:  # Drive API off in the account's project, or the account refused
                return SA_REFUSED.fresh()
            if response.status == 400:  # a stale page token or a query Drive does not take
                return BAD_REQUEST.fresh()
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
                params = {"pageSize": "100", "fields": "nextPageToken,drives(id,name)"}
                if token:
                    params["pageToken"] = token
                page = self._json("/drive/v3/drives", params, {}, guard)
                for d in page.get("drives") or []:
                    if isinstance(d, dict) and _ID.fullmatch(str(d.get("id") or "")):
                        out.append({"id": str(d["id"]), "name": str(d.get("name") or "")})
                token = page.get("nextPageToken") or ""
                if not token:
                    break
        return out

    def level(self, drive_id: str, folder_id: str, query: str = "", page_token: str = "", *,
              deadline: float | None = None) -> tuple[list[dict], str]:
        """One page of a Shared Drive folder, or of a name search across the whole drive: folders first, then by name.
        (entries, next page token)."""
        where = f"name contains '{_query_text(query)}'" if query else f"'{folder_id}' in parents"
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
