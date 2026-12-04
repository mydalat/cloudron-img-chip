"""Google Drive import against a fake Drive API transport: no network, no real key."""

import http.client
import json
import socket
import sqlite3
import threading
import logging
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

import app.main as main
from app import gdrive
from app.config import Resources
from app.db import Database
from tests.s3 import make_bucket, settings
from tests.test_api import ORIGIN, folder, png

FAKE_KEY = "fake-gdrive-test-key-never-real-0123456789"
MIB = 1024 * 1024


class Resp:
    def __init__(self, status, body=b"", headers=None):
        self.status, self._body, self._headers, self.closed = status, body, headers or {}, False

    def getheader(self, name, default=None):
        return self._headers.get(name, default)

    def read(self, amt=None):
        if amt is None:
            amt = len(self._body)
        chunk, self._body = self._body[:amt], self._body[amt:]
        return chunk

    def close(self):
        self.closed = True


class HangingResp(Resp):
    """A read that never gets its data: only the caller's deadline (abort) ends it."""

    def __init__(self):
        super().__init__(200)
        self.aborted = threading.Event()

    def abort(self):
        self.aborted.set()

    def read(self, amt=None):
        assert self.aborted.wait(30)
        raise OSError("connection shut down")


def error(status, reason):
    return Resp(status, json.dumps({"error": {"code": status, "message": "x", "errors": [{"reason": reason}]}}).encode())


class FakeDrive:
    """Files by id: {"name", "mimeType", "body", "size"?, "parents"?, "resourceKey"?, "error"?, "redirect"?}."""

    def __init__(self):
        self.files, self.calls = {}, []

    def add(self, fid, name, mime, body=b"", parent=None, **extra):
        self.files[fid] = {"id": fid, "name": name, "mimeType": mime, "body": body, "parent": parent, **extra}

    def __call__(self, url, headers, watch=None):
        self.calls.append((url, dict(headers)))
        p = urlsplit(url)
        q = {k: v[0] for k, v in parse_qs(p.query).items()}
        if p.hostname != gdrive.API_HOST:
            return Resp(200, self.files[p.path.rsplit("/", 1)[-1]]["body"])
        assert headers.get("X-Goog-Api-Key") == FAKE_KEY and "key" not in q and q.get("supportsAllDrives") == "true"
        if p.path == gdrive.API:
            folder_id = q["q"].split("'")[1]
            kids = [f for f in self.files.values() if f["parent"] == folder_id]
            start = int(q.get("pageToken") or 0)
            page = kids[start:start + 2]  # small pages: pagination is exercised
            out = {"files": [self.meta(f) for f in page]}
            if start + 2 < len(kids):
                out["nextPageToken"] = str(start + 2)
            return Resp(200, json.dumps(out).encode())
        fid = p.path.rsplit("/", 1)[-1]
        f = self.files.get(fid)
        if f is None:
            return error(404, "notFound")
        if f.get("hang") == ("media" if q.get("alt") == "media" else "meta"):
            response = HangingResp()
            watch(response.abort)
            return response
        if f.get("resourceKey") and f"{fid}/{f['resourceKey']}" not in headers.get("X-Goog-Drive-Resource-Keys", ""):
            return error(404, "notFound")
        if q.get("alt") == "media":
            if f.get("hold"):
                assert f["hold"].wait(30)
            if f.get("error"):
                return error(*f["error"])
            if f.get("redirect"):
                return Resp(302, headers={"Location": f["redirect"]})
            return Resp(200, f["body"])
        return Resp(200, json.dumps(self.meta(f)).encode())

    @staticmethod
    def meta(f):
        out = {k: f[k] for k in ("id", "name", "mimeType") if k in f}
        if not f["mimeType"].startswith("application/vnd.google-apps."):
            out["size"] = str(f.get("size", len(f["body"])))
        if f.get("resourceKey"):
            out["resourceKey"] = f["resourceKey"]
        return out


@pytest.fixture(scope="module")
def video_bytes(tmp_path_factory):
    out = tmp_path_factory.mktemp("gdrive-video") / "clip.mp4"
    subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x120:rate=25:duration=2", "-f", "lavfi", "-i", "sine=frequency=500:duration=2",
                    "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out)],
                   check=True, timeout=30)
    return out.read_bytes()


@pytest.fixture
def drive():
    return FakeDrive()


@pytest.fixture
def client(tmp_path, drive):
    with mock_aws():
        make_bucket()
        s = settings(tmp_path, max_upload_mb=1, max_video_mb=2, max_audio_mb=2, gdrive_api_key=FAKE_KEY, gdrive_max_files=3)
        with TestClient(main.create_app(s, Resources(2048, 2, 1), gdrive_transport=drive)) as c:
            c.settings = s
            yield c


FOLDER = "fold-AAAAAAAAAA"
FOLDER_URL = f"https://drive.google.com/drive/u/1/folders/{FOLDER}?usp=sharing"


def file_url(fid):
    return f"https://drive.google.com/file/d/{fid}/view?usp=drive_link"


def wait_jobs(client, ids, timeout=120):
    db = Database(client.settings.db_path)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        jobs = [db.get_job(i) for i in ids]
        if all(j["status"] in {"done", "error"} for j in jobs):
            return jobs
        time.sleep(0.05)
    pytest.fail("Drive jobs did not finish")


@pytest.mark.parametrize("url, kind, fid, rk", [
    ("https://drive.google.com/file/d/1AbCdEfGhIjK_lm-n/view?usp=sharing", "file", "1AbCdEfGhIjK_lm-n", None),
    ("https://drive.google.com/file/d/1AbCdEfGhIjK/view?resourcekey=0-abc_D&usp=x", "file", "1AbCdEfGhIjK", "0-abc_D"),
    ("https://drive.google.com/open?id=1AbCdEfGhIjK", "file", "1AbCdEfGhIjK", None),
    ("https://drive.google.com/uc?id=1AbCdEfGhIjK&export=download", "file", "1AbCdEfGhIjK", None),
    ("https://drive.google.com/drive/folders/1FoLdErIdXyZ?usp=sharing", "folder", "1FoLdErIdXyZ", None),
    ("https://drive.google.com/drive/u/2/folders/1FoLdErIdXyZ?resourcekey=0-k", "folder", "1FoLdErIdXyZ", "0-k"),
])
def test_parse_link(url, kind, fid, rk):
    link = gdrive.parse_link(url)
    assert (link.kind, link.id, link.resource_key) == (kind, fid, rk)
    assert "usp" not in link.canonical and "export" not in link.canonical and link.canonical.startswith("https://drive.google.com/")


@pytest.mark.parametrize("url", [
    "https://evil.example/file/d/1AbCdEfGhIjK/view", "https://drive.google.com.evil.example/file/d/1AbCdEfGhIjK/view",
    "https://docs.google.com/document/d/1AbCdEfGhIjK/edit", "https://drive.google.com/file/d/short/view",
    "https://user@drive.google.com/file/d/1AbCdEfGhIjK/view", "https://drive.google.com:8443/file/d/1AbCdEfGhIjK/view",
    "ftp://drive.google.com/file/d/1AbCdEfGhIjK/view", "https://drive.google.com/drive/my-drive", "", 42,
    "https://drive.google.com/file/d/1AbCdEfGhIjK/view?resourcekey=bad'key",
])
def test_parse_link_rejects(url):
    with pytest.raises(gdrive.DriveError) as caught:
        gdrive.parse_link(url)
    assert caught.value.code == "gdrive_link_unsupported"


def test_status_and_disabled_without_key(tmp_path):
    with mock_aws():
        make_bucket()
        with TestClient(main.create_app(settings(tmp_path), Resources(2048, 2, 1))) as c:
            assert c.get("/api/status").json()["gdrive_enabled"] is False
            f = folder(c)
            r = c.post(f"/api/folders/{f['id']}/drive/inspect", json={"url": FOLDER_URL}, headers=ORIGIN)
            assert (r.status_code, r.json()["error"]) == (503, "gdrive_disabled")


def test_inspect_needs_origin(client):
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/inspect", json={"url": FOLDER_URL})
    assert r.status_code == 403


def mixed_folder(drive, video_bytes):
    drive.add(FOLDER, "Ảnh và video", gdrive.FOLDER_MIME)
    drive.add("img-AAAAAAAAAA", "anh.png", "image/png", png(), FOLDER)
    drive.add("vid-AAAAAAAAAA", "clip.mp4", "video/mp4", video_bytes, FOLDER)
    drive.add("doc-AAAAAAAAAA", "ghi chú", "application/vnd.google-apps.document", parent=FOLDER)
    drive.add("sub-AAAAAAAAAA", "con", gdrive.FOLDER_MIME, parent=FOLDER)
    drive.add("big-AAAAAAAAAA", "to.png", "image/png", b"x", FOLDER, size=5 * MIB)
    drive.add("gif-AAAAAAAAAA", "a.gif", "image/gif", b"GIF89a", FOLDER)


def test_inspect_folder_lists_one_level_with_reasons(client, drive, video_bytes):
    mixed_folder(drive, video_bytes)
    drive.add("deep-AAAAAAAAA", "sâu.png", "image/png", png(), "sub-AAAAAAAAAA")
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/inspect", json={"url": FOLDER_URL}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kind"] == "folder" and body["name"] == "Ảnh và video" and body["max_files"] == 3
    rows = {i["id"]: i for i in body["items"]}
    assert set(rows) == {"img-AAAAAAAAAA", "vid-AAAAAAAAAA", "doc-AAAAAAAAAA", "sub-AAAAAAAAAA", "big-AAAAAAAAAA",
                         "gif-AAAAAAAAAA"}  # three pages; the subfolder's file is not listed
    assert rows["img-AAAAAAAAAA"]["supported"] and rows["img-AAAAAAAAAA"]["media"] == "image"
    assert rows["vid-AAAAAAAAAA"]["supported"] and rows["vid-AAAAAAAAAA"]["media"] == "video"
    for fid in ("doc-AAAAAAAAAA", "sub-AAAAAAAAAA", "big-AAAAAAAAAA", "gif-AAAAAAAAAA"):
        assert rows[fid]["supported"] is False and rows[fid]["reason"]
    assert "resource_key" not in rows["img-AAAAAAAAAA"]


def test_mixed_folder_imports_image_and_extracts_video_sound(client, drive, video_bytes, caplog):
    caplog.set_level(logging.DEBUG)
    mixed_folder(drive, video_bytes)
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": FOLDER_URL}, headers=ORIGIN)
    assert r.status_code == 202, r.text
    body = r.json()
    assert {j["name"] for j in body["jobs"]} == {"anh.png", "clip.mp4"}
    assert {s["id"] for s in body["skipped"]} == {"doc-AAAAAAAAAA", "sub-AAAAAAAAAA", "big-AAAAAAAAAA", "gif-AAAAAAAAAA"}
    jobs = wait_jobs(client, [j["id"] for j in body["jobs"]])
    assert [j["status"] for j in jobs] == ["done", "done"], [(j["error_code"], j["error"]) for j in jobs]
    assert {j["kind"] for j in jobs} == {"clean", "extract"}  # no music chosen: the video's sound goes to music
    items = client.get(f"/api/folders/{f['id']}/items").json()["items"]
    assert [i["media"] for i in items] == ["image"] and items[0]["source"] == "gdrive"
    tracks = client.get("/api/music").json()["items"]
    assert len(tracks) == 1 and tracks[0]["source"] == "gdrive"
    assert tracks[0]["source_url"] == f"https://drive.google.com/drive/folders/{FOLDER}"
    assert list(client.settings.tmp_dir.iterdir()) == []
    assert FAKE_KEY not in caplog.text and FAKE_KEY not in r.text
    assert FAKE_KEY not in Database(client.settings.db_path).path.read_bytes().decode("latin-1")


def test_video_with_library_music_is_rendered(client, drive, video_bytes, tmp_path):
    song = tmp_path / "song.m4a"
    subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-c:a", "aac", str(song)], check=True, timeout=15)
    music = client.get("/api/music").json()["folder_id"]
    r = client.post(f"/api/folders/{music}/uploads?media=1", files={"file": ("song.m4a", song.read_bytes(), "audio/mp4")},
                    headers=ORIGIN)
    track = wait_jobs(client, [r.json()["id"]])[0]["item_id"]
    mixed_folder(drive, video_bytes)
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/import", headers=ORIGIN, json={
        "url": FOLDER_URL, "file_ids": ["img-AAAAAAAAAA", "vid-AAAAAAAAAA"], "music_item_id": track, "music_start_s": 0.5})
    assert r.status_code == 202, r.text
    jobs = wait_jobs(client, [j["id"] for j in r.json()["jobs"]])
    assert {j["kind"]: j["status"] for j in jobs} == {"clean": "done", "video": "done"}, [j["error"] for j in jobs]
    media = sorted(i["media"] for i in client.get(f"/api/folders/{f['id']}/items").json()["items"])
    assert media == ["image", "video"]


def test_audio_file_link_into_music_folder(client, drive, tmp_path):
    song = tmp_path / "s.m4a"
    subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=2",
                    "-c:a", "aac", str(song)], check=True, timeout=15)
    drive.add("aud-AAAAAAAAAA", "bài hát.m4a", "audio/mp4", song.read_bytes())
    music = client.get("/api/music").json()["folder_id"]
    r = client.post(f"/api/folders/{music}/drive/import", json={"url": file_url("aud-AAAAAAAAAA")}, headers=ORIGIN)
    assert r.status_code == 202, r.text
    job, = wait_jobs(client, [r.json()["jobs"][0]["id"]])
    assert (job["status"], job["kind"]) == ("done", "extract")



def test_mixed_batch_in_ordinary_folder_sends_tracks_to_music(client, drive, video_bytes, tmp_path):
    song = tmp_path / "s.m4a"
    subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=2",
                    "-c:a", "aac", str(song)], check=True, timeout=15)
    mixed_folder(drive, video_bytes)
    drive.add("aud-AAAAAAAAAA", "bài hát.m4a", "audio/mp4", song.read_bytes(), FOLDER)
    drive.add("bin-AAAAAAAAAA", "khong-duoi", "application/octet-stream", song.read_bytes(), FOLDER)  # a track by content
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/inspect", json={"url": FOLDER_URL}, headers=ORIGIN)
    rows = {i["id"]: i for i in r.json()["items"]}
    assert rows["aud-AAAAAAAAAA"]["supported"] and rows["aud-AAAAAAAAAA"]["to_music"]
    assert rows["img-AAAAAAAAAA"]["supported"] and not rows["img-AAAAAAAAAA"]["to_music"]
    r = client.post(f"/api/folders/{f['id']}/drive/import", headers=ORIGIN, json={
        "url": FOLDER_URL, "file_ids": ["img-AAAAAAAAAA", "vid-AAAAAAAAAA", "bin-AAAAAAAAAA"]})  # at most 3 per batch here
    assert r.status_code == 202, r.text
    jobs = wait_jobs(client, [j["id"] for j in r.json()["jobs"]])
    assert all(j["status"] == "done" for j in jobs), [j["error"] for j in jobs]
    music = client.get("/api/music").json()
    assert {j["name"]: j["folder_id"] for j in jobs} == {"anh.png": f["id"], "clip.mp4": f["id"],
                                                         "khong-duoi": music["folder_id"]}
    here = client.get(f"/api/folders/{f['id']}/items").json()["items"]
    assert [i["media"] for i in here] == ["image"]  # the video gave its sound to music, nothing else stays here
    assert len(music["items"]) == 2  # the track and the video's sound


def test_audio_link_opened_in_ordinary_folder_goes_to_music(client, drive, tmp_path):
    song = tmp_path / "s.m4a"
    subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=2",
                    "-c:a", "aac", str(song)], check=True, timeout=15)
    drive.add("aud-AAAAAAAAAA", "bài hát.m4a", "audio/mp4", song.read_bytes())
    other = folder(client)
    r = client.post(f"/api/folders/{other['id']}/drive/import", json={"url": file_url("aud-AAAAAAAAAA")}, headers=ORIGIN)
    assert r.status_code == 202, r.text
    job, = wait_jobs(client, [r.json()["jobs"][0]["id"]])
    assert (job["status"], job["folder_id"]) == ("done", client.get("/api/music").json()["folder_id"])


@pytest.mark.parametrize("setup, status, code", [
    (lambda d: None, 404, "gdrive_not_public"),
    (lambda d: d.add("doc-AAAAAAAAAA", "x", "application/vnd.google-apps.spreadsheet"), 415, "gdrive_native_doc"),
    (lambda d: d.add("doc-AAAAAAAAAA", "x.png", "image/png", b"x", size=9 * MIB), 413, "too_large"),
])
def test_single_file_errors(client, drive, setup, status, code):
    setup(drive)
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": file_url("doc-AAAAAAAAAA")}, headers=ORIGIN)
    assert (r.status_code, r.json()["error"]) == (status, code)
    assert list(client.settings.tmp_dir.iterdir()) == []


def test_resource_key_header(client, drive):
    drive.add("rkf-AAAAAAAAAA", "a.png", "image/png", png(), resourceKey="0-secretish")
    f = folder(client)
    url = f"https://drive.google.com/file/d/rkf-AAAAAAAAAA/view?resourcekey=0-secretish"
    assert client.post(f"/api/folders/{f['id']}/drive/inspect", json={"url": file_url("rkf-AAAAAAAAAA")},
                       headers=ORIGIN).status_code == 404
    r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": url}, headers=ORIGIN)
    assert r.status_code == 202, r.text
    job, = wait_jobs(client, [r.json()["jobs"][0]["id"]])
    assert job["status"] == "done", job["error"]
    assert drive.calls[-1][1]["X-Goog-Drive-Resource-Keys"] == "rkf-AAAAAAAAAA/0-secretish"


@pytest.mark.parametrize("err, code", [((403, "downloadQuotaExceeded"), "gdrive_quota"), ((429, "rateLimitExceeded"), "gdrive_quota"),
                                       ((403, "cannotDownloadFile"), "gdrive_not_public"), ((500, "backendError"), "gdrive_unavailable")])
def test_download_errors_fail_only_that_file(client, drive, err, code):
    drive.add(FOLDER, "F", gdrive.FOLDER_MIME)
    drive.add("bad-AAAAAAAAAA", "a.png", "image/png", png(), FOLDER, error=err)
    drive.add("img-AAAAAAAAAA", "b.png", "image/png", png(color=(1, 2, 3)), FOLDER)
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": FOLDER_URL}, headers=ORIGIN)
    jobs = {j["name"]: j for j in wait_jobs(client, [j["id"] for j in r.json()["jobs"]])}
    assert (jobs["a.png"]["status"], jobs["a.png"]["error_code"]) == ("error", code)
    assert jobs["b.png"]["status"] == "done"


def test_stream_cut_at_byte_limit_despite_metadata(client, drive):
    drive.add("lie-AAAAAAAAAA", "a.mp4", "video/mp4", b"\0" * (2 * MIB + 10), size=100)
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": file_url("lie-AAAAAAAAAA")}, headers=ORIGIN)
    job, = wait_jobs(client, [r.json()["jobs"][0]["id"]])
    assert (job["status"], job["error_code"]) == ("error", "too_large")
    assert list(client.settings.tmp_dir.iterdir()) == []


@pytest.mark.parametrize("location, ok", [
    ("https://doc-0s-ab.googleusercontent.com/x/y?sig=1", True), ("https://evil.example/x", False),
    ("http://doc-0.googleusercontent.com/x", False), ("https://googleusercontent.com.evil.example/x", False),
    ("https://doc-0.googleusercontent.com:8443/x", False),
])
def test_redirects_only_to_google_content_hosts(client, drive, location, ok):
    drive.add("red-AAAAAAAAAA", "a.png", "image/png", png(), redirect=location)
    drive.files[location.rsplit("/", 1)[-1].split("?")[0]] = {"body": png(), "parent": None, "mimeType": "image/png"}
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": file_url("red-AAAAAAAAAA")}, headers=ORIGIN)
    job, = wait_jobs(client, [r.json()["jobs"][0]["id"]])
    assert job["status"] == ("done" if ok else "error"), job["error"]
    if ok:
        url, headers = drive.calls[-1]
        assert urlsplit(url).hostname.endswith(".googleusercontent.com") and "X-Goog-Api-Key" not in headers
    else:
        assert job["error_code"] == "gdrive_unavailable"
        assert all(urlsplit(u).hostname != "evil.example" for u, _ in drive.calls)


def test_too_many_files(client, drive):
    drive.add(FOLDER, "F", gdrive.FOLDER_MIME)
    for n in range(4):
        drive.add(f"img-{n}AAAAAAAAA", f"{n}.png", "image/png", png(), FOLDER)
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": FOLDER_URL}, headers=ORIGIN)
    assert (r.status_code, r.json()["error"]) == (422, "gdrive_too_many")
    r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": FOLDER_URL, "file_ids": ["img-0AAAAAAAAA"]},
                    headers=ORIGIN)
    assert r.status_code == 202 and len(r.json()["jobs"]) == 1
    wait_jobs(client, [r.json()["jobs"][0]["id"]])


def test_key_never_leaks_in_errors_or_logs(drive, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    d = gdrive.Drive(FAKE_KEY, lambda url, headers, watch=None: error(400, f"keyInvalid {FAKE_KEY}"))
    with pytest.raises(gdrive.DriveError) as caught:
        d.metadata("abcdefghijkl")
    assert caught.value.code == "gdrive_unavailable" and FAKE_KEY not in str(caught.value)
    assert FAKE_KEY not in caplog.text and "***" in caplog.text
    assert gdrive.safe_url(f"https://www.googleapis.com/x?key={FAKE_KEY}") == "https://www.googleapis.com/x"
    assert FAKE_KEY not in repr(settings(tmp_path, gdrive_api_key=FAKE_KEY))


def test_vetted_connection_refuses_internal_addresses(monkeypatch):
    monkeypatch.setattr(gdrive.socket, "getaddrinfo",
                        lambda *a, **k: [(gdrive.socket.AF_INET, gdrive.socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443)),
                                         (gdrive.socket.AF_INET, gdrive.socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))])
    conn = gdrive._VettedHTTPS("www.googleapis.com", 443, timeout=1)
    with pytest.raises(OSError, match="destination rejected"):
        conn.connect()


def test_drive_errors_are_raised_as_new_instances():
    drive = gdrive.Drive(FAKE_KEY, lambda url, headers, watch=None: error(500, "backendError"))
    caught = []
    for _ in range(3):
        with pytest.raises(gdrive.DriveError) as info:
            drive.metadata("abcdefghij12")
        caught.append(info.value)
    assert len({id(e) for e in caught}) == 3 and gdrive.UNAVAILABLE.__traceback__ is None
    assert all(e.code == "gdrive_unavailable" for e in caught)


def drive_row(db, folder_id, status="queued", music=None):
    from app.db import now
    job = {"id": f"j_{status}_{len(music or {})}", "folder_id": folder_id, "name": "v.mp4", "size": 1, "megapixels": 0,
           "weight": 1, "ext": "media", "created_at": now(), "kind": "gdrive",
           "params": {"gdrive_id": "vid-AAAAAAAAAA", "gdrive_url": FOLDER_URL, "music": music or {}}}
    db.insert_job(job)
    db.update_job(job["id"], status=status)
    return job["id"]


def test_queued_drive_files_hold_their_music(tmp_path):
    db = Database(tmp_path / "app.db")
    db.migrate()
    f = db.create_folder("A", "happy")
    drive_row(db, f["id"], music={"music_item_id": "i_track"})
    assert db.pending_music(["i_track"]) and not db.pending_music(["i_other"])


def test_restart_queues_drive_downloads_again(tmp_path):
    from app.housekeeping import on_startup
    db = Database(tmp_path / "app.db")
    db.migrate()
    f = db.create_folder("A", "happy")
    waiting, downloading = drive_row(db, f["id"]), drive_row(db, f["id"], "processing", {"music_item_id": "i_t"})
    scratch = tmp_path / "scratch"
    (scratch / downloading).mkdir(parents=True)
    (scratch / downloading / "upload").write_bytes(b"partial")
    assert on_startup(db, scratch) == 0
    assert {db.get_job(j)["status"] for j in (waiting, downloading)} == {"queued"}
    assert sorted(p.name for p in scratch.iterdir()) == sorted([waiting, downloading])
    assert not any((scratch / downloading).iterdir())


def test_drive_file_refused_when_scratch_fills_up_after_download(client, drive, video_bytes, monkeypatch):
    hold = threading.Event()
    drive.add("vid-AAAAAAAAAA", "clip.mp4", "video/mp4", video_bytes, hold=hold)
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": file_url("vid-AAAAAAAAAA")}, headers=ORIGIN)
    assert r.status_code == 202, r.text
    monkeypatch.setattr(main, "disk_free_gb", lambda _: 0.1)
    hold.set()
    job, = wait_jobs(client, [r.json()["jobs"][0]["id"]])
    assert (job["status"], job["error_code"]) == ("error", "disk_full")
    assert not (client.settings.tmp_dir / job["id"]).exists()


def test_music_folder_busy_while_drive_files_wait(client, drive, video_bytes):
    hold = threading.Event()
    drive.add("vid-AAAAAAAAAA", "clip.mp4", "video/mp4", video_bytes, hold=hold)
    music = client.get("/api/music").json()["folder_id"]
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": file_url("vid-AAAAAAAAAA")}, headers=ORIGIN)
    assert r.status_code == 202, r.text
    try:
        busy = client.delete(f"/api/folders/{music}", headers=ORIGIN)
        assert (busy.status_code, busy.json()["error"]) == (409, "folder_busy")
        bulk = client.post("/api/folders/delete", json={"ids": [music]}, headers=ORIGIN).json()
        assert bulk["skipped"] == [{"id": music, "reason": "folder_busy"}]
    finally:
        hold.set()
    job, = wait_jobs(client, [r.json()["jobs"][0]["id"]])
    assert job["status"] == "done", job["error"]


def test_link_with_too_many_query_fields_is_refused():
    with pytest.raises(gdrive.DriveError) as info:
        gdrive.parse_link("https://drive.google.com/file/d/1AbCdEfGhIjK/view?" + "&".join(f"a{i}=1" for i in range(40)))
    assert info.value.code == "gdrive_link_unsupported"


@pytest.mark.parametrize("hang", ["media", "meta"])
def test_whole_call_deadline_cuts_a_hanging_read(drive, tmp_path, hang):
    drive.add("vid-AAAAAAAAAA", "clip.mp4", "video/mp4", b"x" * 100, hang=hang)
    client = gdrive.Drive(FAKE_KEY, drive)
    start = time.monotonic()
    with pytest.raises(gdrive.DriveError) as info:
        if hang == "meta":
            client.metadata("vid-AAAAAAAAAA", deadline=time.monotonic() + 0.3)
        else:
            client.download("vid-AAAAAAAAAA", None, tmp_path / "out", 1000, deadline=time.monotonic() + 0.3)
    assert info.value.code == "gdrive_timeout" and time.monotonic() - start < 5


def test_listing_deadline_covers_every_page(drive):
    drive.add(FOLDER, "f", gdrive.FOLDER_MIME)
    for n in range(12):  # six pages of two
        drive.add(f"img-{n:010d}", f"{n}.png", "image/png", b"x", FOLDER)

    def slow(url, headers, watch=None):
        time.sleep(0.2)  # each page answers in time; together they outlast the deadline
        return drive(url, headers, watch)

    with pytest.raises(gdrive.DriveError) as info:
        gdrive.Drive(FAKE_KEY, slow).children(FOLDER, deadline=time.monotonic() + 0.5)
    assert info.value.code == "gdrive_timeout"


def test_generic_mime_mp4_is_a_video_that_takes_music(client, drive, video_bytes, tmp_path):
    song = tmp_path / "song.m4a"
    subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-c:a", "aac", str(song)], check=True, timeout=15)
    music = client.get("/api/music").json()["folder_id"]
    r = client.post(f"/api/folders/{music}/uploads?media=1", files={"file": ("song.m4a", song.read_bytes(), "audio/mp4")},
                    headers=ORIGIN)
    track = wait_jobs(client, [r.json()["id"]])[0]["item_id"]
    drive.add("bin-AAAAAAAAAA", "quay.MP4", "application/octet-stream", video_bytes)
    f = folder(client)
    item, = client.post(f"/api/folders/{f['id']}/drive/inspect", json={"url": file_url("bin-AAAAAAAAAA")},
                        headers=ORIGIN).json()["items"]
    assert (item["media"], item["supported"]) == ("video", True)
    r = client.post(f"/api/folders/{f['id']}/drive/import", headers=ORIGIN,
                    json={"url": file_url("bin-AAAAAAAAAA"), "music_item_id": track})
    assert r.status_code == 202, r.text
    job, = wait_jobs(client, [r.json()["jobs"][0]["id"]])
    assert (job["kind"], job["status"]) == ("video", "done"), job["error"]


def test_batch_is_registered_all_or_nothing(client, drive, monkeypatch):
    for n in range(3):
        drive.add(f"img-{n:010d}", f"{n}.png", "image/png", png(), FOLDER)
    drive.add(FOLDER, "f", gdrive.FOLDER_MIME)
    real, calls = Database._insert_job, []

    def failing(conn, entry):
        calls.append(entry["id"])
        if len(calls) == 2:
            raise sqlite3.OperationalError("disk I/O error")
        real(conn, entry)

    monkeypatch.setattr(Database, "_insert_job", staticmethod(failing))
    f = folder(client)
    with pytest.raises(sqlite3.OperationalError):
        client.post(f"/api/folders/{f['id']}/drive/import", json={"url": FOLDER_URL}, headers=ORIGIN)
    db = Database(client.settings.db_path)
    assert [db.get_job(i) for i in calls] == [None, None]
    assert not any((client.settings.tmp_dir / i).exists() for i in calls)


def test_batch_views_use_one_position_pass(client, drive, monkeypatch):
    hold = threading.Event()
    drive.add(FOLDER, "f", gdrive.FOLDER_MIME)
    for n in range(3):
        drive.add(f"img-{n:010d}", f"{n}.png", "image/png", png(), FOLDER, hold=hold)
    from app.jobqueue import JobQueue
    passes = []
    real = JobQueue.views

    def counted(self, ids):
        reads = []
        original = self.db.queued_jobs
        self.db.queued_jobs = lambda: reads.append(1) or original()
        try:
            return real(self, ids)
        finally:
            del self.db.queued_jobs
            passes.append(len(reads))

    monkeypatch.setattr(JobQueue, "views", counted)
    f = folder(client)
    try:
        r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": FOLDER_URL}, headers=ORIGIN)
        assert r.status_code == 202 and len(r.json()["jobs"]) == 3
        assert passes == [1]
    finally:
        hold.set()
    wait_jobs(client, [j["id"] for j in r.json()["jobs"]])


def test_concurrent_imports_cannot_share_free_space(client, drive, video_bytes, monkeypatch):
    hold = threading.Event()
    drive.add("vid-AAAAAAAAAA", "a.mp4", "video/mp4", video_bytes, hold=hold)
    drive.add("vid-BBBBBBBBBB", "b.mp4", "video/mp4", video_bytes, hold=hold)
    reserve = 2.5 * len(video_bytes)
    monkeypatch.setattr(main, "disk_free_gb", lambda _: client.settings.min_free_disk_gb + 1.5 * reserve / 1024**3)
    folders = [folder(client, "A"), folder(client, "B")]
    barrier, results = threading.Barrier(2), []

    def run(f, fid):
        barrier.wait()
        results.append(client.post(f"/api/folders/{f['id']}/drive/import", json={"url": file_url(fid)}, headers=ORIGIN))

    threads = [threading.Thread(target=run, args=(f, fid)) for f, fid in zip(folders, ["vid-AAAAAAAAAA", "vid-BBBBBBBBBB"])]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    hold.set()
    assert sorted(r.status_code for r in results) == [202, 507]
    accepted = next(r for r in results if r.status_code == 202)
    wait_jobs(client, [accepted.json()["jobs"][0]["id"]])


@pytest.mark.parametrize("call", ["download", "metadata", "stop"])
def test_real_response_with_connection_close_is_cut_mid_body(monkeypatch, tmp_path, call):
    """http.client hands the socket to the response on Connection: close; the deadline and stop must still reach it."""
    server = socket.create_server(("127.0.0.1", 0))
    release = threading.Event()

    def serve():
        conn, _ = server.accept()
        with conn:
            while b"\r\n\r\n" not in conn.recv(65536):
                pass
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n"
                         b"Connection: close\r\n\r\n{\"id\": \"")
            release.wait(20)  # the rest of the body never comes

    port = server.getsockname()[1]

    class Local(http.client.HTTPConnection):  # the real transport, minus TLS and the public-address check
        def __init__(self, host, _port, timeout, context):
            super().__init__("127.0.0.1", port, timeout=timeout)

    monkeypatch.setattr(gdrive, "_VettedHTTPS", Local)
    threading.Thread(target=serve, daemon=True).start()
    client = gdrive.Drive(FAKE_KEY)
    start = time.monotonic()
    try:
        with pytest.raises(gdrive.DriveError) as info:
            if call == "metadata":
                client.metadata("vid-AAAAAAAAAA", deadline=time.monotonic() + 0.5)
            elif call == "download":
                client.download("vid-AAAAAAAAAA", None, tmp_path / "out", 10_000, deadline=time.monotonic() + 0.5)
            else:
                stop = gdrive.Stop()
                threading.Timer(0.5, stop.set).start()
                client.download("vid-AAAAAAAAAA", None, tmp_path / "out", 10_000, stop=stop)
    finally:
        release.set()
        server.close()
    assert info.value.code == ("gdrive_unavailable" if call == "stop" else "gdrive_timeout")
    assert time.monotonic() - start < 5


def test_drive_file_lands_where_its_content_belongs(client, drive):
    drive.add("bin-AAAAAAAAAA", "sample.mp3", "application/octet-stream", png())
    f = folder(client)
    item, = client.post(f"/api/folders/{f['id']}/drive/inspect", json={"url": file_url("bin-AAAAAAAAAA")},
                        headers=ORIGIN).json()["items"]
    assert (item["media"], item["to_music"]) == ("audio", True)  # the preview guesses from the name only
    r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": file_url("bin-AAAAAAAAAA")}, headers=ORIGIN)
    assert r.status_code == 202, r.text
    job, = wait_jobs(client, [r.json()["jobs"][0]["id"]])
    assert (job["status"], job["kind"], job["folder_id"]) == ("done", "clean", f["id"]), job["error"]
    assert len(client.get(f"/api/folders/{f['id']}/items").json()["items"]) == 1


def test_upload_and_drive_import_share_one_space_hold(client, drive, monkeypatch):
    hold, ready, go = threading.Event(), threading.Event(), threading.Event()
    body = png() + bytes(20_000)
    drive.add("img-AAAAAAAAAA", "big.png", "image/png", body, hold=hold)
    reserve = int(2.5 * len(body))  # the import's hold; the upload's (its body) fits only without it
    monkeypatch.setattr(main, "disk_free_gb", lambda _: client.settings.min_free_disk_gb + (reserve + 100) / 1024**3)
    f = folder(client)
    real_pool, real_batch, upload = main.run_in_threadpool, Database.register_batch, {}

    async def pool(func, *args, **kwargs):
        if getattr(func, "__name__", "") == "begin_receiving":  # the upload is let in, then waits off the loop
            def step():
                func(*args, **kwargs)
                ready.set()
                go.wait(10)
            return await real_pool(step)
        return await real_pool(func, *args, **kwargs)

    def batch(self, jobs):
        go.set()  # the upload checks for space between the import's check and its commit
        upload["t"].join(2)
        real_batch(self, jobs)

    monkeypatch.setattr(main, "run_in_threadpool", pool)
    monkeypatch.setattr(Database, "register_batch", batch)

    def send():
        upload["r"] = client.post(f"/api/folders/{f['id']}/uploads", files={"file": ("a.png", png(), "image/png")},
                                  headers=ORIGIN)

    upload["t"] = threading.Thread(target=send)
    upload["t"].start()
    try:
        assert ready.wait(10)
        r = client.post(f"/api/folders/{f['id']}/drive/import", json={"url": file_url("img-AAAAAAAAAA")}, headers=ORIGIN)
        upload["t"].join(30)
    finally:
        go.set()
        hold.set()
    assert sorted([r.status_code, upload["r"].status_code]) == [202, 507], (r.text, upload["r"].text)
