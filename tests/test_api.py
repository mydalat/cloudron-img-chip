"""API contract tests: TestClient + moto S3; the full flow runs the real library in a spawned worker."""

import io
import time

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws
from PIL import Image

import app.main as main
from app.config import Resources
from app.faces import FACES
from app.db import Database, now
from tests.s3 import BUCKET, all_versions, make_bucket, settings

ORIGIN = {"Origin": "https://img.example.test"}


def png(w=64, h=48, color=(200, 120, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def client(tmp_path):
    with mock_aws():
        make_bucket()
        s = settings(tmp_path, max_upload_mb=1)
        app = main.create_app(s, Resources(2048, 2, 1))
        with TestClient(app) as c:
            c.settings = s
            yield c


def folder(client, name="Ảnh GPT"):
    r = client.post("/api/folders", json={"name": name}, headers=ORIGIN)
    assert r.status_code == 201, r.text
    return r.json()


def wait_done(client, timeout=120):
    for _ in range(int(timeout / 0.25)):
        if not client.get("/api/jobs").json()["jobs"]:
            return
        jobs = client.get("/api/jobs").json()["jobs"]
        if any(j["status"] == "error" for j in jobs):
            raise AssertionError(jobs)
        time.sleep(0.25)
    raise AssertionError("jobs did not finish")


def test_health_and_status(client):
    assert client.get("/api/health").json() == {"ok": True}
    st = client.get("/api/status").json()
    assert st["s3_configured"] is True and st["slots"] == 1 and st["version"] == main.VERSION
    assert set(st) == {"version", "s3_configured", "slots", "mem_mb", "cpus", "free_disk_gb", "max_upload_mb", "running", "queued",
                       "music_folder_name", "music_folder_id", "max_audio_mb", "max_video_mb", "ytdlp_enabled",
                       "gdrive_enabled", "gdrive_max_files", "gdrive_sa_enabled",
                       "gdrive_upload_default_image", "gdrive_upload_default_video"}
    assert st["music_folder_id"] == client.get("/api/music").json()["folder_id"]


def test_manifest_version_matches():
    import json
    from pathlib import Path

    manifest = json.loads((Path(__file__).resolve().parents[1] / "CloudronManifest.json").read_text())
    assert manifest["version"] == main.VERSION


@pytest.mark.parametrize("headers", [{}, {"Origin": "https://evil.example"}])
def test_mutations_need_the_app_origin(client, headers):
    r = client.post("/api/folders", json={"name": "x"}, headers=headers)
    assert r.status_code == 403 and r.json()["error"] == "bad_origin"


def test_folders_create_list_and_errors(client):
    a = folder(client, "Ảnh GPT")
    b = folder(client, "Khác")
    assert a["face"] in FACES
    assert a["face"] != b["face"] and a["item_count"] == 0 and a["latest_at"] is None
    assert [f["name"] for f in client.get("/api/folders").json()["folders"]] == ["Khác", "Ảnh GPT", "music"]
    r = client.post("/api/folders", json={"name": "ảnh gpt"}, headers=ORIGIN)
    assert (r.status_code, r.json()["error"]) == (409, "name_taken")
    for bad in ({"name": "  "}, {"name": "x" * 121}, {}):
        r = client.post("/api/folders", json=bad, headers=ORIGIN)
        assert (r.status_code, r.json()["error"]) == (422, "invalid")
    r = client.get("/api/folders/f_missing/items")
    assert (r.status_code, r.json()["error"]) == (404, "not_found")
    assert client.get("/api/nothing").status_code == 404


def test_upload_rejections(client, monkeypatch):
    f = folder(client)
    url = f"/api/folders/{f['id']}/uploads"
    r = client.post(url, files={"file": ("a.png", b"not an image", "image/png")}, headers=ORIGIN)
    assert (r.status_code, r.json()["error"]) == (415, "not_image")
    big = Image.new("L", (5001, 5001))
    buf = io.BytesIO()
    big.save(buf, "PNG")
    r = client.post(url, files={"file": ("huge.png", buf.getvalue(), "image/png")}, headers=ORIGIN)
    assert (r.status_code, r.json()["error"]) == (415, "not_image")
    r = client.post(url, files={"file": ("a.png", b"x" * (1024 * 1024 + 1), "image/png")}, headers=ORIGIN)
    assert (r.status_code, r.json()["error"]) == (413, "too_large")
    monkeypatch.setattr(main, "disk_free_gb", lambda _: 0.5)
    r = client.post(url, files={"file": ("a.png", png(), "image/png")}, headers=ORIGIN)
    assert (r.status_code, r.json()["error"]) == (507, "disk_full")
    assert "đĩa" in r.json()["message"]
    assert client.post("/api/folders/f_missing/uploads", files={"file": ("a.png", png(), "image/png")}, headers=ORIGIN).status_code == 404
    assert list(client.settings.tmp_dir.iterdir()) == []


def test_upload_without_s3_is_503(tmp_path):
    s = settings(tmp_path)
    s = type(s)(**{**s.__dict__, "s3_secret_key": ""})
    with TestClient(main.create_app(s, Resources(2048, 2, 1))) as c:
        assert c.get("/api/status").json()["s3_configured"] is False
        f = c.post("/api/folders", json={"name": "A"}, headers=ORIGIN).json()
        r = c.post(f"/api/folders/{f['id']}/uploads", files={"file": ("a.png", png(), "image/png")}, headers=ORIGIN)
        assert (r.status_code, r.json()["error"]) == (503, "s3_not_configured")


def test_full_flow_upload_rename_download_delete(client):
    f = folder(client)
    r = client.post(f"/api/folders/{f['id']}/uploads", files={"file": ("../../etc/ảnh 1.png", png(), "image/png")}, headers=ORIGIN)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["name"] == "ảnh 1.png" and job["status"] in ("queued", "processing")
    wait_done(client)
    items = client.get(f"/api/folders/{f['id']}/items").json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["created_at"] == job["created_at"] and (item["width"], item["height"]) == (64, 48)
    assert item["thumb_url"] == f"/api/items/{item['id']}/thumb"
    assert client.get("/api/folders").json()["folders"][0]["item_count"] == 1
    assert list(client.settings.tmp_dir.iterdir()) == []

    r = client.get(item["thumb_url"], follow_redirects=False)
    assert r.status_code == 302 and r.headers["cache-control"] == "private, max-age=300"

    r = client.post("/api/items/rename", json={"items": [{"id": item["id"], "name": "balo da nâu.png"}]}, headers=ORIGIN)
    assert r.json()["items"][0]["name"] == "balo da nâu.png"
    s3 = boto3.client("s3", region_name="us-east-1")
    key = next(k for k in all_versions() if not k.endswith(".thumb.webp"))
    versions = s3.list_object_versions(Bucket=BUCKET, Prefix=key)
    assert len(versions.get("Versions", [])) == 1 and not versions.get("DeleteMarkers")
    r = client.get(item["download_url"], follow_redirects=False)
    from urllib.parse import parse_qs, urlparse

    assert r.status_code == 302
    disposition = parse_qs(urlparse(r.headers["location"]).query)["response-content-disposition"][0]
    assert "filename*=UTF-8''balo%20da%20n%C3%A2u_new.png" in disposition

    assert client.post("/api/items/rename", json={"items": [{"id": "i_missing", "name": "x"}]}, headers=ORIGIN).status_code == 404
    r = client.post("/api/items/delete", json={"ids": [item["id"]]}, headers=ORIGIN)
    assert r.json() == {"deleted": [item["id"]]}
    assert all_versions() == []
    assert client.get(f"/api/folders/{f['id']}/items").json()["items"] == []


def test_dismiss_only_error_jobs(client):
    f = folder(client)
    db = Database(client.settings.db_path)
    for jid, status in (("j_err", "error"), ("j_wait", "queued")):
        db.insert_job({"id": jid, "folder_id": f["id"], "name": "x.png", "size": 1, "megapixels": 1, "weight": 1,
                       "ext": "png", "created_at": now()})
        db.update_job(jid, status=status, error="lỗi" if status == "error" else None)
    jobs = client.get("/api/jobs").json()["jobs"]
    assert {j["id"]: j["position"] for j in jobs} == {"j_err": None, "j_wait": 1}
    assert client.delete("/api/jobs/j_wait", headers=ORIGIN).status_code == 422
    assert client.delete("/api/jobs/j_err").status_code == 403
    assert client.delete("/api/jobs/j_err", headers=ORIGIN).status_code == 204
    assert client.delete("/api/jobs/j_err", headers=ORIGIN).status_code == 404
