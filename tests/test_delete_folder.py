"""Deleting a folder: only an empty one, atomically against an upload arriving into it."""

import asyncio
import threading

import app.main as main
from app.db import Database, now
from tests.test_api import ORIGIN, client, folder, png, wait_done  # noqa: F401 - client is a fixture
from tests.test_library_events import library_events, published  # noqa: F401 - published is a fixture


def delete(client, folder_id, headers=ORIGIN):
    return client.delete(f"/api/folders/{folder_id}", headers=headers)


def queued_job(db, folder_id, status="queued"):
    job = {"id": "j_test" + status, "folder_id": folder_id, "name": "a.png", "size": 1, "megapixels": 0.1, "weight": 1,
           "ext": "png", "created_at": now()}
    db.insert_job(job)
    if status != "queued":
        db.update_job(job["id"], status=status)
    return job


def test_an_empty_folder_is_deleted_and_announced(client, published):
    f = folder(client)
    published.clear()
    r = delete(client, f["id"])
    assert r.status_code == 204 and r.content == b""
    assert [f["name"] for f in client.get("/api/folders").json()["folders"]] == ["music"]
    assert published == [("folder_deleted", {"id": f["id"]}, True)]
    assert delete(client, f["id"]).status_code == 404


def test_unknown_folder_and_foreign_origin(client):
    assert delete(client, "f_missing").json()["error"] == "not_found"
    f = folder(client)
    assert delete(client, f["id"], headers={"Origin": "https://evil.example"}).status_code == 403
    assert [f["id"] for f in client.get("/api/folders").json()["folders"]] == [f["id"], client.get("/api/music").json()["folder_id"]]


def test_a_folder_with_an_image_is_kept(client, published):
    f = folder(client)
    assert client.post(f"/api/folders/{f['id']}/uploads", files={"file": ("a.png", png(), "image/png")}, headers=ORIGIN).status_code == 202
    wait_done(client)
    published.clear()
    r = delete(client, f["id"])
    assert r.status_code == 409 and r.json() == {"error": "folder_not_empty", "message": "Thư mục còn ảnh, xoá ảnh trước."}
    assert client.get("/api/folders").json()["folders"][0]["item_count"] == 1
    assert library_events(published) == [] and not any(e == "folder_deleted" for e, _, _ in published)


def test_a_folder_with_an_unfinished_job_is_kept_and_failed_jobs_go_with_it(client):
    f = folder(client)
    db = Database(client.settings.db_path)
    for status in ("queued", "processing", "uploading"):
        job = queued_job(db, f["id"], status)
        r = delete(client, f["id"])
        assert r.status_code == 409, status
        assert r.json() == {"error": "folder_busy", "message": "Thư mục đang có ảnh tải lên hoặc đang xử lý, thử lại sau."}
        db.delete_job(job["id"])
    failed = queued_job(db, f["id"], "error")
    assert delete(client, f["id"]).status_code == 204
    assert db.get_job(failed["id"]) is None


def test_an_upload_whose_folder_is_deleted_while_it_arrives_gets_a_clear_404(client, monkeypatch):
    f = folder(client)
    original = main.receive_file

    async def delete_meanwhile(request, path, limit):
        result = await original(request, path, limit)
        assert Database(client.settings.db_path).delete_empty_folder(f["id"]) == "deleted"
        return result

    monkeypatch.setattr(main, "receive_file", delete_meanwhile)
    r = client.post(f"/api/folders/{f['id']}/uploads", files={"file": ("a.png", png(), "image/png")}, headers=ORIGIN)
    assert r.status_code == 404 and r.json()["message"] == "Thư mục không còn, có thể vừa bị xoá."
    assert client.get("/api/jobs").json()["jobs"] == []
    assert list(client.settings.tmp_dir.iterdir()) == []


def test_a_file_still_arriving_blocks_the_deletion_until_its_upload_ends(client, monkeypatch):
    f = folder(client)
    original = main.receive_file
    arriving, release = threading.Event(), threading.Event()

    async def slow(request, path, limit):
        result = await original(request, path, limit)
        arriving.set()
        await asyncio.to_thread(release.wait, 10)
        return result

    monkeypatch.setattr(main, "receive_file", slow)
    answers = []
    upload = threading.Thread(target=lambda: answers.append(client.post(
        f"/api/folders/{f['id']}/uploads", files={"file": ("a.png", b"not an image", "image/png")}, headers=ORIGIN)))
    upload.start()
    try:
        assert arriving.wait(10)
        r = delete(client, f["id"])
        assert r.status_code == 409 and r.json()["error"] == "folder_busy"
    finally:
        release.set()
        upload.join(10)
    assert answers[0].status_code == 415  # refused once received: no job, so the folder is empty again
    assert delete(client, f["id"]).status_code == 204
