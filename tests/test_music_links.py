import asyncio
import http.client
import io
import socket
import sys

import pytest

from app import music_links as links


@pytest.mark.parametrize(("host", "path", "platform", "result_path"), [
    ("www.facebook.com", "/watch/?v=123&tracking=remove", "facebook", "/watch/?v=123"),
    ("m.facebook.com", "/story.php?story_fbid=456&id=123#extra", "facebook", "/story.php?story_fbid=456&id=123"),
    ("fb.watch", "/sample/?share=value", "facebook", "/sample/"),
    ("vm.tiktok.com", "/sample/?share=value", "tiktok", "/sample/"),
    ("tiktok.com", "/@example/video/123", "tiktok", "/@example/video/123"),
])
def test_canonical_source(host, path, platform, result_path):
    kind, normalized = links.validate_source("https://" + host + path)
    assert kind == platform
    assert normalized == "https://" + ("www.tiktok.com" if host == "tiktok.com" else host) + result_path


@pytest.mark.parametrize("url", ["http://fb.watch/example", "https://other.invalid/video",
                                "https://user@fb.watch/example", "https://fb.watch:8443/example",
                                "https://127.0.0.1/example", "https://fb.watch/"])
def test_reject_unsupported_source(url):
    with pytest.raises(links.LinkError) as error:
        links.validate_source(url)
    assert error.value.code == "music_link_unsupported"


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.8", "169.254.1.1", "100.64.0.1",
                                     "::1", "fc00::1", "::ffff:127.0.0.1", "ff02::1", "hostname.invalid"])
def test_policy_checks_actual_resolved_peer(address):
    with socket.socket() as sock, pytest.raises(OSError):
        links._restrict_process("socket.connect", (sock, (address, 443)))
    assert links._public_peer(("1.1.1.1", 443))
    assert not links._public_peer(("1.1.1.1", 80))
    with pytest.raises(OSError):
        links._restrict_process("subprocess.Popen", ())


class MemorySocket:
    """Supply HTTP bytes through the normal opener without a network connection."""
    def __init__(self, data):
        self.data = data

    def sendall(self, data):
        pass

    def makefile(self, mode):
        return io.BytesIO(self.data)

    def close(self):
        pass


def memory_https(monkeypatch, messages):
    hosts = []

    def connect(conn):
        hosts.append(conn.host)
        conn.sock = MemorySocket(next(messages))

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", connect)
    return hosts


def test_redirects_and_media_share_a_single_response_body_budget(monkeypatch, tmp_path):
    hosts = memory_https(monkeypatch, iter([
        b"HTTP/1.1 302 Found\r\nLocation: https://second.invalid/asset\r\nContent-Length: 3\r\n\r\nabc",
        b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\n123456",
    ]))
    budget = links._Budget(8)
    with links._downloader(tmp_path, budget) as client, client.urlopen("https://first.invalid/clip") as response:
        assert response.read(4) == b"1234"
        with pytest.raises(links.LinkError):
            response.read()
    assert hosts == ["first.invalid", "second.invalid"]
    assert budget.remaining == 0


def test_foreign_protocol_and_redirect_are_rejected_by_only_transport(monkeypatch, tmp_path):
    hosts = memory_https(monkeypatch, iter([
        b"HTTP/1.1 302 Found\r\nLocation: http://second.invalid/public\r\nContent-Length: 0\r\n\r\n",
    ]))
    from yt_dlp.networking.exceptions import RequestError
    with links._downloader(tmp_path, links._Budget(1024)) as client:
        with pytest.raises(RequestError):
            client.urlopen("https://first.invalid/source")
        with pytest.raises(RequestError):
            client.urlopen("file:///sample")
        with pytest.raises(links.LinkError):
            client.get_info_extractor("Generic")
        with pytest.raises(links.LinkError):
            client.process_ie_result({"_type": "playlist", "entries": []})
    assert hosts == ["first.invalid"]


def test_native_download_writes_only_fixed_path(monkeypatch, tmp_path):
    body = b"fixture audio"
    memory_https(monkeypatch, iter([
        b"HTTP/1.1 200 OK\r\nContent-Length: 13\r\n\r\n" + body,
    ]))
    with links._downloader(tmp_path, links._Budget(1024)) as client:
        client.process_ie_result({
            "id": "fixture", "title": "../../unsafe", "extractor": "fixture", "extractor_key": "fixture",
            "url": "https://fixture.invalid/clip.m4a", "ext": "m4a", "acodec": "aac", "vcodec": "none",
            "webpage_url": "https://fixture.invalid/clip",
        })
    assert [file.name for file in tmp_path.iterdir()] == ["media"]
    assert (tmp_path / "media").read_bytes() == body


def test_isolated_helper_fails_quietly_and_cleans_scratch(tmp_path):
    # A permitted host with a path that no enabled extractor accepts. No network needed.
    with pytest.raises(links.LinkError) as error:
        asyncio.run(links.download("https://" + "www.facebook.com/unsupported", tmp_path))
    assert error.value.code == "music_link_unavailable"
    assert not list(tmp_path.iterdir())


def test_timeout_reaps_process_and_cleans_scratch(monkeypatch, tmp_path):
    create = asyncio.create_subprocess_exec
    children = []

    async def slow_helper(*argv, **kwargs):
        proc = await create(sys.executable, "-c", "import time; time.sleep(30)", **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", slow_helper)
    monkeypatch.setattr(links, "TIMEOUT_S", 0.05)
    with pytest.raises(links.LinkError):
        asyncio.run(links.download("https://" + "fb.watch/sample", tmp_path))
    assert len(children) == 1 and children[0].returncode is not None
    assert not list(tmp_path.iterdir())


def test_native_hls_counts_manifest_and_all_segments(monkeypatch, tmp_path):
    manifest = (b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-VERSION:3\n"
                b"#EXTINF:1,\na.ts\n#EXTINF:1,\nb.ts\n#EXT-X-ENDLIST\n")
    messages = [manifest, b"aaa", b"bbb"]
    hosts = memory_https(monkeypatch, iter(
        b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data
        for data in messages
    ))
    budget = links._Budget(sum(map(len, messages)))
    with links._downloader(tmp_path, budget) as client:
        client.process_ie_result({
            "id": "fixture", "title": "clip", "extractor": "fixture", "extractor_key": "fixture",
            "url": "https://fixture.invalid/clip.m3u8", "ext": "mp4", "protocol": "m3u8_native",
            "webpage_url": "https://fixture.invalid/clip",
        })
    assert budget.remaining == 0
    assert hosts == ["fixture.invalid"] * 3
    assert (tmp_path / "media").read_bytes() == b"aaabbb"


@pytest.mark.parametrize(("error", "code"), [
    ("ERROR: Unsupported URL: https://www.facebook.com/login/?next=https%3A%2F%2Fm.facebook.com%2Fstory.php%3Fid%3D1",
     "music_link_login"),
    ("ERROR: [facebook] 123: This video is only available for registered users. Use --cookies", "music_link_login"),
    ("ERROR: [facebook] 123: No video found. Check if this post is accessible in your browser without being logged-in.",
     "music_link_login"),
    ("ERROR: [facebook] 123: This video is age-restricted and requires authentication", "music_link_login"),
    ("ERROR: [TikTok] 7: This post may not be comfortable for some audiences. Log in for access", "music_link_login"),
    ("ERROR: [facebook] 123: Video unavailable. This content isn't available right now", "music_link_gone"),
    ("ERROR: [TikTok] 7: This video is private", "music_link_gone"),
    ("ERROR: Unable to download webpage: HTTP Error 404: Not Found", "music_link_gone"),
    ("ERROR: Unable to download webpage: HTTP Error 429: Too Many Requests", "music_link_rate_limited"),
    ("ERROR: Unsupported URL: https://www.facebook.com/unsupported", "music_link_unavailable"),
    ("ERROR: [facebook] 123: Cannot parse data", "music_link_unavailable"),
])
def test_classify_failure(error, code):
    assert links.classify_failure(error) == code


def test_failure_messages_are_fixed_and_name_the_platform():
    login = links.failure("music_link_login", "facebook")
    assert login.code == "music_link_login"
    assert login.message == ("Facebook bắt đăng nhập khi tải từ máy chủ nên không lấy được video này. "
                             'Hãy tải video về máy rồi chọn "Tải file nhạc".')
    assert "TikTok" in links.failure("music_link_rate_limited", "tiktok").message
    assert links.failure("music_link_gone", "facebook").code == "music_link_gone"
    assert links.failure("anything else", "facebook").code == "music_link_unavailable"
    for code in links.LINK_FAILURE_CODES - {"music_link_unavailable"}:
        assert "http" not in links.failure(code, "facebook").message


@pytest.mark.parametrize(("url", "login"), [
    ("https://www.facebook.com/login/?next=x", True), ("https://m.facebook.com/login.php?next=x", True),
    ("https://www.facebook.com/checkpoint/1", True), ("https://www.facebook.com/loginpage/video", False),
    ("https://m.facebook.com/story.php?story_fbid=1&id=2", False), ("https://other.invalid/login", False),
])
def test_login_page(url, login):
    assert links._login_page(url) is login


def test_share_link_redirected_to_login_reports_login(monkeypatch, tmp_path):
    memory_https(monkeypatch, iter([
        b"HTTP/1.1 302 Found\r\nLocation: https://m.facebook.com/story.php?story_fbid=1&id=2\r\nContent-Length: 0\r\n\r\n",
        b"HTTP/1.1 302 Found\r\nLocation: https://www.facebook.com/login/?next=x\r\nContent-Length: 0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok",
    ]))
    with pytest.raises(links.LinkError) as error:
        links._fetch("https://www.facebook.com/share/r/sample/", tmp_path)
    assert error.value.code == "music_link_login"


def test_classified_helper_exit_becomes_specific_error(monkeypatch, tmp_path):
    create = asyncio.create_subprocess_exec

    async def login_helper(*argv, **kwargs):
        return await create(sys.executable, "-c", "print('\"music_link_login\"'); raise SystemExit(3)", **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", login_helper)
    with pytest.raises(links.LinkError) as error:
        asyncio.run(links.download("https://" + "www.facebook.com/share/r/sample/", tmp_path))
    assert error.value.code == "music_link_login"
    assert error.value.message.startswith("Facebook bắt đăng nhập")
    assert not list(tmp_path.iterdir())
