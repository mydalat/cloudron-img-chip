"""Deleting folders with every image in them: busy folders are skipped, S3 errors keep what is left."""

import asyncio
import threading

import app.main as main
from app.db import Database
from app.storage import Storage
from tests.s3 import BUCKET, all_versions
from tests.test_api import ORIGIN, client, folder, png, wait_done  # noqa: F401 - client is a fixture
from tests.test_delete_folder import queued_job
from tests.test_library_events import published  # noqa: F401 - published is a fixture


def bulk(client, ids):
    return client.post("/api/folders/delete", json={"ids": ids}, headers=ORIGIN)


def fill(client, name, n):
    f = folder(client, name)
    for i in range(n):
        r = client.post(f"/api/folders/{f['id']}/uploads", files={"file": (f"{i}.png", png(color=(i * 20, 40, 90)), "image/png")},
                        headers=ORIGIN)
        assert r.status_code == 202, r.text
    wait_done(client)
    return f


def test_several_folders_go_with_every_image_and_version(client, published):
    a, b, empty = fill(client, "A", 3), fill(client, "B", 2), folder(client, "Trống")
    a_items = [i["id"] for i in client.get(f"/api/folders/{a['id']}/items").json()["items"]]
    assert len(all_versions()) == 10  # image + thumbnail per item
    published.clear()
    r = bulk(client, [a["id"], b["id"], empty["id"], a["id"]])
    assert r.status_code == 200
    assert r.json() == {"deleted": [a["id"], b["id"], empty["id"]], "skipped": [], "failed": []}
    assert client.get("/api/folders").json()["folders"] == []
    assert all_versions() == []  # no object, no version, no delete marker left
    events = [(e, d) for e, d, _ in published if e in ("items_deleted", "folder_deleted")]
    assert sorted(next(d["ids"] for e, d in events if e == "items_deleted" and d["folder_id"] == a["id"])) == sorted(a_items)
    assert [d["id"] for e, d in events if e == "folder_deleted"] == [a["id"], b["id"], empty["id"]]
    assert all(on_loop for _, _, on_loop in published)


def test_busy_and_unknown_folders_are_skipped_and_kept(client):
    busy, idle = fill(client, "Bận", 1), folder(client, "Rảnh")
    queued_job(Database(client.settings.db_path), busy["id"])
    r = bulk(client, [busy["id"], idle["id"], "f_missing"])
    assert r.json() == {"deleted": [idle["id"]], "failed": [],
                        "skipped": [{"id": busy["id"], "reason": "folder_busy"}, {"id": "f_missing", "reason": "not_found"}]}
    assert [f["id"] for f in client.get("/api/folders").json()["folders"]] == [busy["id"]]
    assert len(client.get(f"/api/folders/{busy['id']}/items").json()["items"]) == 1


def test_an_s3_error_keeps_the_images_left_and_their_folder(client, published, monkeypatch):
    f = fill(client, "Lỗi", 3)
    items = client.get(f"/api/folders/{f['id']}/items").json()["items"]
    stuck = Database(client.settings.db_path).get_items([items[1]["id"]])[0]["s3_key"]
    original = Storage.delete

    def flaky(self, key):
        if key == stuck:
            raise OSError("S3 unavailable")
        original(self, key)

    monkeypatch.setattr(Storage, "delete", flaky)
    published.clear()
    r = bulk(client, [f["id"]])
    assert r.json() == {"deleted": [], "skipped": [], "failed": [{"id": f["id"], "reason": "s3_error"}]}
    left = client.get(f"/api/folders/{f['id']}/items").json()["items"]
    assert [i["id"] for i in left] == [items[1]["id"]]
    assert sorted(next(d["ids"] for e, d, _ in published if e == "items_deleted")) == sorted([items[0]["id"], items[2]["id"]])
    assert not any(e == "folder_deleted" for e, _, _ in published)
    monkeypatch.setattr(Storage, "delete", original)
    assert bulk(client, [f["id"]]).json()["deleted"] == [f["id"]]
    assert all_versions() == []


def test_a_file_arriving_skips_the_folder_and_an_upload_cannot_start_while_it_is_emptied(client, monkeypatch):
    f = fill(client, "Đang nhận", 1)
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
        assert bulk(client, [f["id"]]).json()["skipped"] == [{"id": f["id"], "reason": "folder_busy"}]
    finally:
        release.set()
        upload.join(10)
    monkeypatch.setattr(main, "receive_file", original)

    # While its images are being removed, an upload into it is refused before any byte is read.
    started, go_on = threading.Event(), threading.Event()
    real_delete = Storage.delete

    def held(self, key):
        started.set()
        go_on.wait(10)
        real_delete(self, key)

    monkeypatch.setattr(Storage, "delete", held)
    result = []
    deleter = threading.Thread(target=lambda: result.append(bulk(client, [f["id"]])))
    deleter.start()
    try:
        assert started.wait(10)
        r = client.post(f"/api/folders/{f['id']}/uploads", files={"file": ("b.png", png(), "image/png")}, headers=ORIGIN)
        assert r.status_code == 404 and r.json()["message"] == "Thư mục không còn, có thể vừa bị xoá."
    finally:
        go_on.set()
        deleter.join(10)
    assert result[0].json()["deleted"] == [f["id"]]
    assert client.get("/api/jobs").json()["jobs"] == []


def test_limits_and_origin(client):
    assert bulk(client, []).status_code == 422
    assert bulk(client, [f"f_{i}" for i in range(101)]).status_code == 422
    assert client.post("/api/folders/delete", json={"ids": ["f_x"]}, headers={"Origin": "https://evil.example"}).status_code == 403
