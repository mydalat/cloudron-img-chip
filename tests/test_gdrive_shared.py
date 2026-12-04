"""Shared Drives through a service account: token, browsing, thumbnails and imports, against a fake Drive."""

import base64
import hashlib
import json
import re
import logging
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from moto import mock_aws

import app.main as main
from app import gdrive
from app.config import Resources
from tests.s3 import make_bucket, settings
from tests.test_api import ORIGIN, folder, png
from tests.test_gdrive import FakeDrive, Resp, error, wait_jobs

SA_EMAIL = "reader@fake-project.iam.gserviceaccount.com"
DRIVE_A, DRIVE_B = "0AdriveAAAAAAAAA", "0AdriveBBBBBBBBB"


def b64d(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class FakeSharedDrive(FakeDrive):
    """A Drive that only answers a service account: a token endpoint that checks the JWT's signature, Shared Drives,
    listing by parent or by name, breadcrumbs (parents, driveId) and thumbnails on a content host."""

    def __init__(self, public_key):
        super().__init__()
        self.public_key, self.valid, self.issued, self.lifetime = public_key, set(), 0, 3600
        self.drives, self.thumb_calls, self.page_size = {}, 0, 3
        # Writing: drives where the account is only a viewer, upload sessions by id, and what the next chunks meet:
        # a status code (nothing stored), "drop" (stored, then the connection breaks) or "hold" (waits for release
        # or the caller's abort).
        # "stall" answers 308 without keeping the bytes; status_faults: what the next "where do we stand" queries meet.
        self.readonly, self.sessions, self.chunk_faults, self.puts, self.created = set(), {}, [], 0, 0
        self.status_faults = []
        self.release = threading.Event()

    def add_drive(self, drive_id, name):
        self.drives[drive_id] = name

    def add(self, fid, name, mime, body=b"", parent=None, *, drive=DRIVE_A, **extra):
        super().add(fid, name, mime, body, parent or drive, drive=drive, **extra)

    def token(self, body):
        form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
        assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
        head, claims, signature = form["assertion"].split(".")
        self.public_key.verify(b64d(signature), f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
        claims = json.loads(b64d(claims))
        assert json.loads(b64d(head)) == {"alg": "RS256", "typ": "JWT"}
        assert (claims["iss"], claims["scope"], claims["aud"]) == (SA_EMAIL, gdrive.SCOPE, gdrive.TOKEN_URL)
        assert 0 < claims["exp"] - claims["iat"] <= 3600
        self.issued += 1
        token = f"ya29.fake-access-token-{self.issued}-0123456789"
        self.valid.add(token)
        return Resp(200, json.dumps({"access_token": token, "expires_in": self.lifetime, "token_type": "Bearer"}).encode())

    def entry(self, f):
        out = self.meta(f)
        if f["mimeType"] != gdrive.FOLDER_MIME and not f["mimeType"].startswith(gdrive.NATIVE_PREFIX):
            out["md5Checksum"] = hashlib.md5(f["body"]).hexdigest()
        out.update(driveId=f["drive"], parents=[f["parent"]], modifiedTime="2026-12-01T08:00:00.000Z",
                   hasThumbnail=bool(f.get("thumb")))
        if f.get("thumb"):
            out["thumbnailLink"] = f"https://lh3.googleusercontent.com/thumb/{f['id']}=s220"
        return out

    def drive_of(self, parent):
        if parent in self.drives:
            return parent
        f = self.files.get(parent)
        return f["drive"] if f and f["mimeType"] == gdrive.FOLDER_MIME else None

    def write(self, url, headers, body, method, watch):
        p = urlsplit(url)
        q = {k: v[0] for k, v in parse_qs(p.query).items()}
        if method == "PUT":
            session = self.sessions.get(q.get("upload_id"))
            if session is None:
                return error(404, "notFound")
            data, size = session["data"], session["size"]
            span = headers["Content-Range"]
            if span == f"bytes */{size}" and self.status_faults:
                return error(self.status_faults.pop(0), "backendError")
            if span != f"bytes */{size}":
                self.puts += 1
                start, end = (int(x) for x in re.fullmatch(r"bytes (\d+)-(\d+)/\d+", span).groups())
                assert len(body) == end - start + 1 and (end + 1 == size or len(body) % (256 * 1024) == 0)
                fault = self.chunk_faults.pop(0) if self.chunk_faults else None
                if fault == "hold":
                    cut = threading.Event()
                    watch(cut.set)
                    while not (self.release.is_set() or cut.is_set()):
                        time.sleep(0.01)
                    if cut.is_set():
                        raise OSError("connection shut down")
                elif isinstance(fault, int):
                    return error(fault, "backendError")
                elif fault == "stall":
                    return Resp(308, b"", {"Range": f"bytes=0-{len(data) - 1}"} if data else {})
                if start == len(data):
                    data.extend(body)
                if fault == "drop":
                    raise OSError("connection reset")
            if len(data) == size:
                if session.get("file") is None:
                    fid = f"up-{len(self.files):010d}"
                    super(FakeSharedDrive, self).add(fid, session["name"], session["mime"], bytes(data), session["parent"],
                                                     drive=session["drive"])
                    session["file"] = fid
                f = self.files[session["file"]]
                return Resp(200, json.dumps({"id": f["id"], "name": f["name"], "size": str(size),
                                             "md5Checksum": hashlib.md5(f["body"]).hexdigest()}).encode())
            return Resp(308, b"", {"Range": f"bytes=0-{len(data) - 1}"} if data else {})
        meta = json.loads(body)
        drive = self.drive_of(meta["parents"][0])
        if drive is None:
            return error(404, "notFound")
        if drive in self.readonly:
            return error(403, "insufficientFilePermissions")
        assert q["supportsAllDrives"] == "true"
        if p.path == gdrive.UPLOAD_PATH:
            assert q["uploadType"] == "resumable" and int(headers["X-Upload-Content-Length"]) > 0
            uid = f"sess{len(self.sessions)}"
            self.sessions[uid] = {"name": meta["name"], "parent": meta["parents"][0], "drive": drive, "data": bytearray(),
                                  "size": int(headers["X-Upload-Content-Length"]), "mime": headers["X-Upload-Content-Type"]}
            return Resp(200, b"", {"Location": f"https://{gdrive.API_HOST}{gdrive.UPLOAD_PATH}?uploadType=resumable&upload_id={uid}"})
        assert meta["mimeType"] == gdrive.FOLDER_MIME
        self.created += 1
        fid = f"fold-new{self.created:06d}"
        self.add(fid, meta["name"], gdrive.FOLDER_MIME, parent=meta["parents"][0], drive=drive)
        return Resp(200, json.dumps({"id": fid}).encode())

    def __call__(self, url, headers, watch=None, body=None, method=None):
        p = urlsplit(url)
        if p.hostname == gdrive.TOKEN_HOST:
            return self.token(body)
        assert "X-Goog-Api-Key" not in headers
        if headers.get("Authorization", "")[7:] not in self.valid:
            return error(401, "authError")
        self.calls.append((url, dict(headers)))
        if body is not None or method:
            return self.write(url, headers, body, method, watch)
        q = {k: v[0] for k, v in parse_qs(p.query).items()}
        if p.hostname != gdrive.API_HOST:
            self.thumb_calls += 1
            fid = p.path.split("/")[-1].split("=")[0]
            if self.files[fid].get("thumb_status"):
                return error(self.files[fid]["thumb_status"], "notFound")
            return Resp(200, self.files[fid]["thumb"], {"Content-Type": self.files[fid].get("thumb_type", "image/png")})
        if p.path == "/drive/v3/drives":
            ids = sorted(self.drives)
            start = int(q.get("pageToken") or 0)
            out = {"drives": [{"id": i, "name": self.drives[i],
                               **({"capabilities": {"canAddChildren": i not in self.readonly}}
                                  if "capabilities" in q.get("fields", "") else {})} for i in ids[start:start + 1]]}
            if start + 1 < len(ids):
                out["nextPageToken"] = str(start + 1)
            return Resp(200, json.dumps(out).encode())
        if p.path == gdrive.API:
            assert q["corpora"] == "drive" and q["supportsAllDrives"] == "true" and q["orderBy"] == "folder,name"
            where = q["q"]
            kids = [f for f in self.files.values() if f["drive"] == q["driveId"] and not f.get("trashed")]
            if name := re.search(r"name contains '((?:[^'\\]|\\.)*)'", where):
                needle = name.group(1).replace("\\'", "'").replace("\\\\", "\\").lower()
                kids = [f for f in kids if needle in f["name"].lower()]
            if parent := re.search(r"'([^']+)' in parents", where):
                kids = [f for f in kids if f["parent"] == parent.group(1)]
            if f"mimeType = '{gdrive.FOLDER_MIME}'" in where:
                kids = [f for f in kids if f["mimeType"] == gdrive.FOLDER_MIME]
            kids.sort(key=lambda f: (f["mimeType"] != gdrive.FOLDER_MIME, f["name"]))
            start = int(q.get("pageToken") or 0)
            end = start + self.page_size
            out = {"files": [self.entry(f) for f in kids[start:end]]}
            if end < len(kids):
                out["nextPageToken"] = str(end)
            return Resp(200, json.dumps(out).encode())
        f = self.files.get(p.path.rsplit("/", 1)[-1])
        if f is None or f.get("unshared"):
            return error(404, "notFound")
        if "trashed" in q.get("fields", ""):
            extra = {"capabilities": {"canAddChildren": f["mimeType"] == gdrive.FOLDER_MIME
                                      and f["drive"] not in self.readonly}} if "capabilities" in q["fields"] else {}
            return Resp(200, json.dumps({**self.entry(f), "trashed": bool(f.get("trashed")), **extra,
                                         **({"driveId": None} if f.get("my_drive") else {})}).encode())
        if q.get("alt") == "media":
            if f.get("hold"):
                assert f["hold"].wait(30)
                if f.get("unshared"):
                    return error(404, "notFound")
            return Resp(200, f["body"])
        return Resp(200, json.dumps(self.entry(f)).encode())


@pytest.fixture(scope="module")
def account():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)  # made for this run, never a real key
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    info = {"type": "service_account", "client_email": SA_EMAIL, "private_key": pem, "private_key_id": "test"}
    return key, pem, base64.b64encode(json.dumps(info).encode()).decode()


@pytest.fixture
def shared(account):
    drive = FakeSharedDrive(account[0].public_key())
    drive.add_drive(DRIVE_A, "Drive mẫu A")
    drive.add_drive(DRIVE_B, "Drive mẫu B")
    return drive


def make_client(tmp_path, transport, **extra):
    s = settings(tmp_path, max_upload_mb=1, max_video_mb=2, max_audio_mb=2, gdrive_max_files=5, **extra)
    client = TestClient(main.create_app(s, Resources(2048, 2, 1), gdrive_transport=transport))
    client.settings = s
    return client


@pytest.fixture
def client(tmp_path, shared, account):
    with mock_aws():
        make_bucket()
        with make_client(tmp_path, shared, gdrive_sa_json_b64=account[2]) as c:
            yield c


def listing(client, drive=DRIVE_A, **params):
    r = client.get("/api/drive/list", params={"drive": drive, **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_token_is_signed_kept_in_memory_and_renewed_before_expiry(account, shared, monkeypatch):
    sa = gdrive.ServiceAccount.from_b64(account[2])
    assert sa is not None and "PRIVATE" not in repr(sa)
    client = gdrive.Drive(sa, shared)
    clock = [1000.0]
    monkeypatch.setattr(gdrive.time, "monotonic", lambda: clock[0])
    client.drives()
    clock[0] += 3600 - gdrive.TOKEN_EARLY_S - 1
    client.drives()
    assert shared.issued == 1  # one token while it has more than 5 minutes left
    clock[0] += 2
    client.drives()
    assert shared.issued == 2  # renewed 5 minutes before expiry
    shared.lifetime = 60  # a short-lived token is renewed half-way, not on every call
    sa.invalidate(sa.current())
    client.drives()
    client.drives()
    assert shared.issued == 3
    clock[0] += 31
    client.drives()
    assert shared.issued == 4
    shared.valid.clear()  # Google revoked the token: one 401, a new token, the call goes through
    assert len(client.drives()) == 2 and shared.issued == 5


def test_a_slow_renewal_does_not_hold_other_callers(account):
    sa = gdrive.ServiceAccount.from_b64(account[2])
    started, release, tokens = threading.Event(), threading.Event(), iter(range(1, 10))

    def slow_google(url, headers, watch=None, body=None):
        started.set()
        release.wait(5)
        return Resp(200, json.dumps({"access_token": f"ya29.slow-token-{next(tokens)}-0123456789", "expires_in": 3600}).encode())

    def renew_in_background():
        with gdrive._Deadline(None) as guard:
            sa.token(slow_google, guard)

    # No token yet: a caller with a 50 ms deadline gives up at its own deadline, not when the renewal ends.
    worker = threading.Thread(target=renew_in_background)
    worker.start()
    assert started.wait(5)
    begin = time.monotonic()
    with pytest.raises(gdrive.DriveError) as caught, gdrive._Deadline(time.monotonic() + 0.05) as guard:
        sa.token(slow_google, guard)
    assert caught.value.code == gdrive.TIMEOUT.code and time.monotonic() - begin < 0.25
    release.set()
    worker.join(5)
    first = sa.current()
    assert first.startswith("ya29.slow-token-1")
    # A token inside its renewal margin but not expired: one caller renews, the others keep using it meanwhile.
    started.clear()
    release.clear()
    sa._renew_at = 0.0
    worker = threading.Thread(target=renew_in_background)
    worker.start()
    assert started.wait(5)
    begin = time.monotonic()
    with gdrive._Deadline(time.monotonic() + 0.05) as guard:
        assert sa.token(slow_google, guard) == first
    assert time.monotonic() - begin < 0.05
    release.set()
    worker.join(5)
    assert sa.current().startswith("ya29.slow-token-2")


def test_odd_oauth_errors_stay_out_of_the_log(account, caplog):
    sa = gdrive.ServiceAccount.from_b64(account[2])
    marker = "ya29.leaked-marker-0123456789"
    refuse = lambda url, headers, watch=None, body=None: Resp(400, json.dumps({"error": marker}).encode())  # noqa: E731
    with caplog.at_level(logging.DEBUG), pytest.raises(gdrive.DriveError) as caught, gdrive._Deadline(None) as guard:
        sa.token(refuse, guard)
    assert caught.value.code == "gdrive_unavailable" and marker not in caplog.text and "HTTP 400" in caplog.text
    known = lambda url, headers, watch=None, body=None: Resp(400, json.dumps({"error": "invalid_grant"}).encode())  # noqa: E731
    with caplog.at_level(logging.DEBUG), pytest.raises(gdrive.DriveError), gdrive._Deadline(None) as guard:
        sa.token(known, guard)
    assert "invalid_grant" in caplog.text
    odd = lambda url, headers, watch=None, body=None: Resp(403, json.dumps({"error": {"marker": marker}}).encode())  # noqa: E731
    with caplog.at_level(logging.DEBUG), pytest.raises(gdrive.DriveError) as caught, gdrive._Deadline(None) as guard:
        sa.token(odd, guard)
    assert caught.value.code == gdrive.SA_REFUSED.code and marker not in caplog.text


def test_account_problems_are_named(account, shared, tmp_path):
    from tests.test_gdrive import error as drive_error
    client = gdrive.Drive(gdrive.ServiceAccount.from_b64(account[2]), shared)
    real = shared.__call__

    def api_off(url, headers, watch=None, body=None):
        if gdrive.TOKEN_HOST in url:
            return real(url, headers, watch, body)
        return drive_error(403, "accessNotConfigured")
    with pytest.raises(gdrive.DriveError) as caught:
        gdrive.Drive(client._sa, api_off).drives()
    assert caught.value.code == "gdrive_unavailable" and "GDRIVE_SA_JSON_B64" in caught.value.message
    with pytest.raises(gdrive.DriveError) as caught:
        gdrive.Drive(client._sa, lambda url, headers, watch=None, body=None:
                     real(url, headers, watch, body) if gdrive.TOKEN_HOST in url else drive_error(400, "invalid")).drives()
    assert (caught.value.status, caught.value.code) == (422, "gdrive_bad_request")


def test_missing_or_broken_account_keeps_shared_drive_off(tmp_path, shared, caplog):
    with mock_aws():
        make_bucket()
        with make_client(tmp_path / "a", shared) as c:
            assert c.get("/api/status").json()["gdrive_sa_enabled"] is False
            r = c.get("/api/drive/drives")
            assert (r.status_code, r.json()["error"]) == (503, "gdrive_sa_disabled")
        broken = base64.b64encode(b'{"client_email": "x@y", "private_key": "not-a-pem-value-zz"}').decode()
        with caplog.at_level(logging.DEBUG), make_client(tmp_path / "b", shared, gdrive_sa_json_b64=broken) as c:
            assert c.get("/api/status").json()["gdrive_sa_enabled"] is False
        assert "not-a-pem-value-zz" not in caplog.text and broken not in caplog.text


def test_browse_drives_folders_pages_and_search(client, shared):
    shared.add("fold-Products", "Sản phẩm", gdrive.FOLDER_MIME)
    shared.add("fold-Old00001", "Cũ", gdrive.FOLDER_MIME, parent="fold-Products")
    for n in range(5):
        shared.add(f"img-{n:010d}", f"anh-{n}.png", "image/png", png(), "fold-Products", thumb=png(8, 8))
    shared.add("doc-AAAAAAAAAA", "tài liệu", "application/vnd.google-apps.document", parent="fold-Products")
    shared.add("img-otherDrive", "anh-khac.png", "image/png", png(), drive=DRIVE_B)
    assert client.get("/api/status").json()["gdrive_sa_enabled"] is True
    assert [d["name"] for d in client.get("/api/drive/drives").json()["drives"]] == ["Drive mẫu A", "Drive mẫu B"]
    root = listing(client)
    assert [(i["name"], i["media"]) for i in root["items"]] == [("Sản phẩm", "folder")] and root["breadcrumb"] == []
    first = listing(client, folder="fold-Products")
    assert first["breadcrumb"] == [{"id": "fold-Products", "name": "Sản phẩm"}]
    assert [i["name"] for i in first["items"]] == ["Cũ", "anh-0.png", "anh-1.png"] and first["next"]
    rest = listing(client, folder="fold-Products", page=first["next"])
    names = [i["name"] for i in rest["items"]]
    rest2 = listing(client, folder="fold-Products", page=rest["next"])
    names += [i["name"] for i in rest2["items"]]
    assert names == ["anh-2.png", "anh-3.png", "anh-4.png", "tài liệu"] and not rest2["next"]
    doc = rest2["items"][-1]
    assert (doc["media"], doc["supported"]) == ("native", False) and doc["reason"]
    assert first["items"][1]["thumb"] is True and first["items"][1]["supported"] is True
    calls = len(shared.calls)
    deep = listing(client, folder="fold-Old00001")
    assert [c["name"] for c in deep["breadcrumb"]] == ["Sản phẩm", "Cũ"]
    assert len(shared.calls) == calls + 1  # both folders were listed before: only the listing itself goes to Drive
    found = listing(client, q="ANH-3")
    assert [i["name"] for i in found["items"]] == ["anh-3.png"]  # a search covers the whole drive, not other drives
    assert listing(client, q="it's")["items"] == []  # a quote in the search is escaped, not a broken query
    r = client.get("/api/drive/list", params={"drive": DRIVE_A, "folder": "img-otherDrive"})
    assert (r.status_code, r.json()["error"]) == (403, "gdrive_forbidden")
    assert client.get("/api/drive/list", params={"drive": "../x"}).status_code == 422


def test_music_folder_listing_marks_images_unsupported(client, shared):
    shared.add("img-AAAAAAAAAA", "a.png", "image/png", png())
    music = client.get("/api/music").json()["folder_id"]
    item, = listing(client, into=music)["items"]
    assert item["supported"] is False


def test_thumbnail_is_proxied_only_for_listed_files_and_cached(client, shared):
    shared.add("img-AAAAAAAAAA", "a.png", "image/png", png(), thumb=png(8, 8))
    assert client.get("/api/drive/thumb/img-AAAAAAAAAA").status_code == 404  # never listed here
    listing(client)
    for _ in range(2):
        r = client.get("/api/drive/thumb/img-AAAAAAAAAA")
        assert r.status_code == 200 and r.content == png(8, 8) and r.headers["content-type"] == "image/png"
        assert "private" in r.headers["cache-control"]
    assert shared.thumb_calls == 1
    thumb_call = next(h for u, h in shared.calls if "lh3.googleusercontent.com" in u)
    assert thumb_call["Authorization"].startswith("Bearer ")
    shared.add("img-BBBBBBBBBB", "b.png", "image/png", png(), thumb=b"<svg/>", thumb_type="image/svg+xml")  # not a preview type
    listing(client)
    for _ in range(2):
        assert client.get("/api/drive/thumb/img-BBBBBBBBBB").status_code == 404
    assert shared.thumb_calls == 2  # a preview that failed is remembered too
    shared.add("img-CCCCCCCCCC", "c.png", "image/png", png(), thumb=b"x", thumb_status=404)  # Google lost the preview
    listing(client)
    for _ in range(2):
        r = client.get("/api/drive/thumb/img-CCCCCCCCCC")
        assert (r.status_code, r.json()["error"]) == (404, "not_found")
    assert shared.thumb_calls == 3


def test_import_mixed_files_from_several_folders(client, shared, tmp_path):
    song = tmp_path / "song.m4a"
    subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-c:a", "aac", str(song)], check=True, timeout=15)
    clip = tmp_path / "clip.mp4"
    subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x120:rate=25:duration=2", "-f", "lavfi", "-i", "sine=frequency=500:duration=2",
                    "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", "-c:a", "aac", str(clip)], check=True, timeout=30)
    shared.add("fold-A0000001", "A", gdrive.FOLDER_MIME)
    shared.add("fold-B0000001", "B", gdrive.FOLDER_MIME, drive=DRIVE_B)
    shared.add("img-AAAAAAAAAA", "anh.png", "image/png", png(), "fold-A0000001")
    shared.add("vid-AAAAAAAAAA", "quay.mp4", "video/mp4", clip.read_bytes(), "fold-B0000001", drive=DRIVE_B)
    shared.add("aud-AAAAAAAAAA", "nhac.m4a", "audio/mp4", song.read_bytes(), "fold-A0000001")
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/import", headers=ORIGIN,
                    json={"source": "shared", "file_ids": ["img-AAAAAAAAAA", "vid-AAAAAAAAAA", "aud-AAAAAAAAAA"]})
    assert r.status_code == 202, r.text
    jobs = {j["name"]: j for j in wait_jobs(client, [j["id"] for j in r.json()["jobs"]])}
    music = client.get("/api/music").json()["folder_id"]
    assert all(j["status"] == "done" for j in jobs.values()), [j["error"] for j in jobs.values()]
    assert (jobs["anh.png"]["kind"], jobs["anh.png"]["folder_id"]) == ("clean", f["id"])
    assert jobs["quay.mp4"]["kind"] == "extract"  # no music chosen: the video's sound goes to the music folder
    assert jobs["nhac.m4a"]["folder_id"] == music
    tracks = client.get("/api/music").json()["items"]
    assert {t["source_url"] for t in tracks} >= {"https://drive.google.com/file/d/aud-AAAAAAAAAA/view"}
    assert all("token" not in (t["source_url"] or "") for t in tracks)


def test_unshared_files_are_skipped_or_refused(client, shared):
    shared.add("img-AAAAAAAAAA", "a.png", "image/png", png())
    shared.add("img-BBBBBBBBBB", "b.png", "image/png", png(), unshared=True)
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/drive/import", headers=ORIGIN,
                    json={"source": "shared", "file_ids": ["img-AAAAAAAAAA", "img-BBBBBBBBBB"]})
    assert r.status_code == 202 and [s["id"] for s in r.json()["skipped"]] == ["img-BBBBBBBBBB"]
    wait_jobs(client, [r.json()["jobs"][0]["id"]])
    r = client.post(f"/api/folders/{f['id']}/drive/import", headers=ORIGIN,
                    json={"source": "shared", "file_ids": ["img-BBBBBBBBBB"]})
    assert (r.status_code, r.json()["error"]) == (403, "gdrive_forbidden")
    hold = threading.Event()
    shared.add("img-CCCCCCCCCC", "c.png", "image/png", png(), hold=hold)
    r = client.post(f"/api/folders/{f['id']}/drive/import", headers=ORIGIN,
                    json={"source": "shared", "file_ids": ["img-CCCCCCCCCC"]})
    shared.files["img-CCCCCCCCCC"]["unshared"] = True  # unshared between the import and the download
    hold.set()
    job, = wait_jobs(client, [r.json()["jobs"][0]["id"]])
    assert (job["status"], job["error_code"]) == ("error", "gdrive_forbidden")


def test_import_limits_and_origin(client, shared):
    f = folder(client)
    url = f"/api/folders/{f['id']}/drive/import"
    ids = [f"img-{n:010d}" for n in range(6)]
    r = client.post(url, headers=ORIGIN, json={"source": "shared", "file_ids": ids})
    assert (r.status_code, r.json()["error"]) == (422, "gdrive_too_many")
    assert client.post(url, json={"source": "shared", "file_ids": ids[:1]}).status_code == 403  # Origin checked
    shared.add("doc-AAAAAAAAAA", "Mô tả", "application/vnd.google-apps.document")
    r = client.post(url, headers=ORIGIN, json={"source": "shared", "file_ids": ["doc-AAAAAAAAAA"]})
    assert (r.status_code, r.json()["error"]) == (415, "gdrive_native_doc")


def test_secrets_never_leave_the_process(client, shared, account, caplog):
    shared.add("img-AAAAAAAAAA", "a.png", "image/png", png(), thumb=png(8, 8))
    shared.add("img-BBBBBBBBBB", "b.png", "image/png", png(), unshared=True)
    f = folder(client)
    with caplog.at_level(logging.DEBUG):
        texts = [client.get("/api/status").text, client.get("/api/drive/drives").text, json.dumps(listing(client)),
                 client.get("/api/drive/thumb/img-AAAAAAAAAA").headers.get("cache-control", "")]
        r = client.post(f"/api/folders/{f['id']}/drive/import", headers=ORIGIN,
                        json={"source": "shared", "file_ids": ["img-AAAAAAAAAA", "img-BBBBBBBBBB"]})
        texts.append(r.text)
        job, = wait_jobs(client, [r.json()["jobs"][0]["id"]])
        texts.append(json.dumps(job))
        texts.append(json.dumps(client.get(f"/api/folders/{f['id']}/items").json()))
        shared.valid.clear()
        shared.files["img-AAAAAAAAAA"]["unshared"] = True
        texts.append(client.get("/api/drive/list", params={"drive": DRIVE_A, "folder": "img-AAAAAAAAAA"}).text)
    texts += [caplog.text, repr(client.settings)]
    with open(client.settings.db_path, "rb") as db:
        texts.append(db.read().decode("latin-1"))
    tokens = [f"ya29.fake-access-token-{n}-0123456789" for n in range(1, shared.issued + 1)]
    pem_body = account[1].splitlines()[5]
    for text in texts:
        assert account[2] not in text and pem_body not in text
        assert not any(t in text for t in tokens)
