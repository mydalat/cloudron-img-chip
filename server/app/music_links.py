"""Import one public music source through a restricted, short-lived yt-dlp process."""
import asyncio
import ctypes
import http.client
import ipaddress
import json
import os
import resource
import shutil
import signal
import socket
import sys
import tempfile
import threading
import unicodedata
import urllib.request
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_BYTES = 100 * 1024 * 1024
TIMEOUT_S = 120
_HOSTS = {
    "facebook": {"facebook.com", "www.facebook.com", "m.facebook.com", "fb.watch"},
    "tiktok": {"tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"},
}
_UNAVAILABLE = "Không lấy được nhạc từ liên kết. Hãy thử lại hoặc tải tệp nhạc lên."
_NAMES = {"facebook": "Facebook", "tiktok": "TikTok"}
# Fixed Vietnamese text per failure; never echo yt-dlp output, which carries full URLs with parameters.
_FAILURES = {
    "music_link_login": "{name} bắt đăng nhập khi tải từ máy chủ nên không lấy được video này. "
                        "Hãy tải video về máy rồi chọn \"Tải file nhạc\".",
    "music_link_gone": "Video này đã bị xoá hoặc để riêng tư nên không lấy được nhạc. "
                       "Hãy chọn liên kết khác hoặc chọn \"Tải file nhạc\".",
    "music_link_rate_limited": "{name} đang tạm chặn tải từ máy chủ. Hãy thử lại sau ít phút hoặc chọn \"Tải file nhạc\".",
}
LINK_FAILURE_CODES = frozenset({"music_link_unavailable", *_FAILURES})
_EXIT_CLASSIFIED = 3


class LinkError(Exception):
    def __init__(self, code="music_link_unavailable", message=_UNAVAILABLE):
        super().__init__(message)
        self.code = code
        self.message = message


def validate_source(url: str) -> tuple[str, str]:
    """Keep the identity of the clip while discarding sharing/tracking parameters."""
    try:
        if not isinstance(url, str) or len(url) > 4096 or any(
            char.isspace() or ord(char) < 32 or char == "\\" for char in url
        ):
            raise ValueError
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.username is not None or parts.port not in (443, None):
            raise ValueError
        host = (parts.hostname or "").lower().rstrip(".")
        platform = next((name for name, hosts in _HOSTS.items() if host in hosts), None)
        if not platform or parts.path in ("", "/"):
            raise ValueError
        query = []
        if platform == "facebook":
            query = [(k, v) for k, v in parse_qsl(parts.query, max_num_fields=64)
                     if k in {"v", "video_id", "story_fbid", "id"} and v.isascii() and v.isalnum()]
        elif host in {"tiktok.com", "m.tiktok.com"}:
            host = "www.tiktok.com"
        return platform, urlunsplit(("https", host, parts.path, urlencode(query), ""))
    except ValueError:
        raise LinkError("music_link_unsupported", "Chỉ nhận liên kết HTTPS của Facebook hoặc TikTok.") from None


def _login_page(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    return host in _HOSTS["facebook"] and parts.path.rstrip("/").split("/")[1:2] in (["login"], ["login.php"], ["checkpoint"])


def classify_failure(error: str) -> str:
    """Map a yt-dlp error text to a failure code, so the user hears why the link did not work."""
    text = error.lower()
    _, marker, rest = error.partition("Unsupported URL: ")
    if marker and rest.split() and _login_page(rest.split()[0]):
        return "music_link_login"
    if ("registered users" in text or "logged-in" in text or "login required" in text
            or "requires authentication" in text or "log in" in text):
        return "music_link_login"
    if "429" in text or "too many requests" in text or "rate-limit" in text or "rate limit" in text:
        return "music_link_rate_limited"
    if any(sign in text for sign in ("private", "has been removed", "been deleted", "video unavailable",
                                     "content isn't available", "content is not available",
                                     "no longer available", "http error 404", "http error 410")):
        return "music_link_gone"
    return "music_link_unavailable"


def failure(code: str, platform: str) -> "LinkError":
    if code not in _FAILURES:
        return LinkError()
    return LinkError(code, _FAILURES[code].format(name=_NAMES.get(platform, "Nền tảng")))


def _public_peer(address):
    try:
        ip = ipaddress.ip_address(address[0])
        if ip.version == 6:
            if ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            elif (ip not in ipaddress.IPv6Network("2000::/3") or ip.sixtofour
                  or ip.teredo or ip in ipaddress.IPv6Network("2001:db8::/32")):
                return False
        return address[1] == 443 and ip.is_global and not ip.is_multicast
    except (ValueError, IndexError, TypeError):
        return False


def _restrict_process(event, args):
    # Check the *actual numeric sockaddr* after resolution, for every TCP connection.
    if event == "socket.connect":
        sock, address = args
        if sock.family not in (socket.AF_INET, socket.AF_INET6) or not _public_peer(address):
            raise OSError("destination rejected")
    if event in {"subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "os.fork", "os.forkpty"}:
        raise OSError("external downloader disabled")


class _Budget:
    def __init__(self, limit):
        self.remaining = limit
        self.lock = threading.Lock()

    def read(self, response, reader, size):
        with self.lock:
            if size == 0 or response.isclosed() or response.length == 0:
                return b""
            if self.remaining == 0:
                raise LinkError()
            full_read = size is None or size < 0
            count = self.remaining if full_read else min(size, self.remaining)
            data = reader(count)
            self.remaining -= len(data)
            if full_read and len(data) == count and not response.isclosed():
                raise LinkError()
            return data


def _downloader(work, budget):
    # Loaded only inside the isolated helper in production. Keep just one transport.
    from yt_dlp import YoutubeDL
    from yt_dlp.extractor.facebook import FacebookIE, FacebookReelIE
    from yt_dlp.extractor.tiktok import TikTokIE, TikTokVMIE
    from yt_dlp.networking._urllib import UrllibRH

    class BoundedResponse(http.client.HTTPResponse):
        def read(self, amt=None):
            return budget.read(self, super().read, amt)

    class HTTPSConnection(http.client.HTTPSConnection):
        response_class = BoundedResponse

    class HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, request):
            parsed = urlsplit(request.full_url)
            if (parsed.username is not None or parsed.port not in (None, 443)
                    or request.has_proxy()):
                raise OSError("destination rejected")
            request.add_unredirected_header("Accept-Encoding", "identity")
            response = self.do_open(HTTPSConnection, request, context=self._context)
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                response.close()
                raise OSError("unsupported response encoding")
            return response

    class PublicRH(UrllibRH):
        _SUPPORTED_URL_SCHEMES = ("https",)
        _SUPPORTED_PROXY_SCHEMES = ()

        def _create_instance(self, proxies, cookiejar, legacy_ssl_support=None):
            opener = urllib.request.OpenerDirector()
            for handler in (
                HTTPSHandler(context=self._make_sslcontext()),
                urllib.request.HTTPCookieProcessor(cookiejar),
                urllib.request.HTTPRedirectHandler(), urllib.request.HTTPErrorProcessor(),
                urllib.request.HTTPDefaultErrorHandler(), urllib.request.UnknownHandler(),
            ):
                opener.add_handler(handler)
            return opener

    class PublicDownloader(YoutubeDL):
        def build_request_director(self, handlers, preferences=None):
            return super().build_request_director([PublicRH])

        def get_info_extractor(self, ie_key):
            if ie_key not in self._ies:
                raise LinkError()
            return super().get_info_extractor(ie_key)

        def process_ie_result(self, ie_result, download=True, extra_info=None):
            if ie_result.get("_type", "video") not in {"video", "url", "url_transparent"} or ie_result.get("is_live"):
                raise LinkError()
            return super().process_ie_result(ie_result, download=download, extra_info=extra_info)

    options = {
        "outtmpl": str(work / "media"), "format": "bestaudio/best", "quiet": True,
        "noprogress": True, "noplaylist": True, "proxy": "", "cachedir": False,
        "socket_timeout": 12, "retries": 1, "fragment_retries": 1, "extractor_retries": 1,
        "concurrent_fragment_downloads": 1, "skip_unavailable_fragments": False,
        "hls_prefer_native": True, "fixup": "never", "max_filesize": MAX_BYTES,
    }
    client = PublicDownloader(options, auto_init=False)
    for extractor in (FacebookIE, FacebookReelIE, TikTokIE, TikTokVMIE):
        client.add_info_extractor(extractor())
    return client


def _fetch(url, work):
    platform, source = validate_source(url)
    with _downloader(work, _Budget(MAX_BYTES)) as client:
        if urlsplit(source).hostname == "fb.watch" or (
            platform == "facebook" and urlsplit(source).path.startswith("/share/")
        ):
            # These share links can redirect to a Reel/Watch URL before extraction.
            with client.urlopen(source) as response:
                if _login_page(response.url):
                    raise LinkError("music_link_login")
                redirected_platform, source = validate_source(response.url)
            if redirected_platform != platform:
                raise LinkError()
        info = client.extract_info(source, download=True)
    title = (info or {}).get("title") or ""
    return " ".join("".join(c for c in title if not unicodedata.category(c).startswith("C")).split())[:200]


async def download(url: str, work: Path) -> tuple[Path, str]:
    """Download into job-owned scratch; the queue owns the returned media file."""
    _, source = validate_source(url)
    scratch = Path(tempfile.mkdtemp(dir=work, prefix="link-")).resolve()
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(Path(__file__).resolve()), str(os.getpid()),
            cwd=scratch, env={"LANG": "C.UTF-8", "PATH": "/usr/bin:/bin", "YTDLP_NO_PLUGINS": "1"},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(source.encode()), TIMEOUT_S)
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()
        if process.returncode == _EXIT_CLASSIFIED:
            code = json.loads(stdout)
            raise failure(code if isinstance(code, str) else "", validate_source(source)[0])
        media = scratch / "media"
        if process.returncode or not media.is_file() or not 0 < media.stat().st_size <= MAX_BYTES:
            raise LinkError()
        title = json.loads(stdout)
        if not isinstance(title, str):
            raise LinkError()
        return media, title
    except BaseException as exc:
        shutil.rmtree(scratch, ignore_errors=True)
        if isinstance(exc, (OSError, ValueError, TimeoutError)) and not isinstance(exc, LinkError):
            raise LinkError() from None
        raise


if __name__ == "__main__":
    try:
        # The service runs on Linux. Close the race if the API died during spawn.
        if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != int(sys.argv[1]):
            sys.exit(1)
        os.nice(10)
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_BYTES, MAX_BYTES))
        sys.addaudithook(_restrict_process)
        title = _fetch(sys.stdin.buffer.read(4097).decode(), Path.cwd())
        print(json.dumps(title), flush=True)
    except LinkError as exc:
        print(json.dumps(exc.code), flush=True)
        sys.exit(_EXIT_CLASSIFIED if exc.code in _FAILURES else 1)
    except Exception as exc:
        code = classify_failure(str(exc))
        print(json.dumps(code), flush=True)
        sys.exit(_EXIT_CLASSIFIED if code in _FAILURES else 1)
