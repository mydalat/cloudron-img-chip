"""Deleting folders with every image in them: busy folders are skipped, S3 errors keep what is left."""

import asyncio
import threading
import time

import app.main as main
from app.db import Database, now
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
    assert [f["name"] for f in client.get("/api/folders").json()["folders"]] == ["music"]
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
    assert [f["id"] for f in client.get("/api/folders").json()["folders"]] == [busy["id"], client.get("/api/music").json()["folder_id"]]
    assert len(client.get(f"/api/folders/{busy['id']}/items").json()["items"]) == 1


def test_an_s3_error_keeps_the_images_left_and_their_folder(client, published, monkeypatch):
    f = fill(client, "Lỗi", 3)
    items = client.get(f"/api/folders/{f['id']}/items").json()["items"]
    stuck = Database(client.settings.db_path).get_items([items[1]["id"]])[0]["s3_key"]
    original = Storage.delete_quick

    def flaky(self, key):
        if key == stuck:
            raise OSError("S3 unavailable")
        original(self, key)

    monkeypatch.setattr(Storage, "delete_quick", flaky)
    published.clear()
    r = bulk(client, [f["id"]])
    assert r.json() == {"deleted": [], "skipped": [], "failed": [{"id": f["id"], "reason": "s3_error"}]}
    left = client.get(f"/api/folders/{f['id']}/items").json()["items"]
    assert [i["id"] for i in left] == [items[1]["id"]]
    assert sorted(next(d["ids"] for e, d, _ in published if e == "items_deleted")) == sorted([items[0]["id"], items[2]["id"]])
    assert not any(e == "folder_deleted" for e, _, _ in published)
    monkeypatch.setattr(Storage, "delete_quick", original)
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
    real_delete = Storage.delete_quick

    def held(self, key):
        started.set()
        go_on.wait(10)
        real_delete(self, key)

    monkeypatch.setattr(Storage, "delete_quick", held)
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


def fake_items(client, folder_id, n):
    """Rows without objects (deleting a missing key succeeds on S3): many images without running the library."""
    db = Database(client.settings.db_path)
    for i in range(n):
        db.insert_item({"id": f"i_fake{folder_id[-4:]}{i:04d}", "folder_id": folder_id, "name": f"{i}.png",
                        "s3_key": f"{folder_id}/k{i}.png", "thumb_key": f"{folder_id}/k{i}.thumb.webp", "size": 1, "width": 1,
                        "height": 1, "signals": [], "created_at": now()})
    return db


def count_items(client, folder_id):
    return len(client.get(f"/api/folders/{folder_id}/items").json()["items"])


def test_a_second_delete_of_the_same_folder_is_skipped_while_the_first_runs(client, monkeypatch):
    f = folder(client, "Chồng")
    fake_items(client, f["id"], 3)
    started, go_on = threading.Event(), threading.Event()
    real = Storage.delete_quick

    def held(self, key):
        started.set()
        go_on.wait(10)
        real(self, key)

    monkeypatch.setattr(Storage, "delete_quick", held)
    first = []
    t = threading.Thread(target=lambda: first.append(bulk(client, [f["id"]])))
    t.start()
    try:
        assert started.wait(10)
        assert bulk(client, [f["id"]]).json() == {"deleted": [], "failed": [], "skipped": [{"id": f["id"], "reason": "folder_deleting"}]}
        r = client.delete(f"/api/folders/{f['id']}", headers=ORIGIN)
        assert r.status_code == 409 and r.json() == {"error": "folder_deleting", "message": "Thư mục đang được xoá."}
    finally:
        go_on.set()
        t.join(10)
    assert first[0].json() == {"deleted": [f["id"]], "skipped": [], "failed": []}
    assert bulk(client, [f["id"]]).json()["skipped"] == [{"id": f["id"], "reason": "not_found"}]


def test_an_unreachable_store_stops_after_three_errors_in_a_row_and_keeps_everything_left(client, published, monkeypatch):
    a, b = folder(client, "Một"), folder(client, "Hai")
    fake_items(client, a["id"], 60)
    fake_items(client, b["id"], 5)
    calls = []
    real = Storage.delete_quick

    def down_after_first_chunk(self, key):
        calls.append(key)
        if len(calls) > 100:  # the first chunk (50 images, 2 objects each) goes through, then the store is down
            raise ConnectionError("unreachable")
        real(self, key)

    monkeypatch.setattr(Storage, "delete_quick", down_after_first_chunk)
    published.clear()
    r = bulk(client, [a["id"], b["id"]])
    assert r.json() == {"deleted": [], "skipped": [],
                        "failed": [{"id": a["id"], "reason": "s3_unavailable"}, {"id": b["id"], "reason": "s3_unavailable"}]}
    assert len(calls) <= 100 + 3 + 8  # three failures in a row stop it; at most the deletes already in flight run
    assert count_items(client, a["id"]) == 10 and count_items(client, b["id"]) == 5  # the first chunk's rows are gone
    assert len(next(d["ids"] for e, d, _ in published if e == "items_deleted")) == 50


def test_the_time_budget_answers_with_what_is_left(client, monkeypatch):
    f = folder(client, "Chậm")
    fake_items(client, f["id"], 120)
    real = Storage.delete_quick

    def slow(self, key):
        time.sleep(0.02)
        real(self, key)

    monkeypatch.setattr(Storage, "delete_quick", slow)
    monkeypatch.setattr(main, "DELETE_BUDGET_S", 0.3)
    started = time.monotonic()
    r = bulk(client, [f["id"], "f_after"])
    assert time.monotonic() - started < 3
    assert r.json() == {"deleted": [], "skipped": [], "failed": [{"id": f["id"], "reason": "timeout"}, {"id": "f_after", "reason": "timeout"}]}
    left = count_items(client, f["id"])
    assert 0 < left < 120
    monkeypatch.setattr(main, "DELETE_BUDGET_S", 45.0)
    monkeypatch.setattr(Storage, "delete_quick", real)
    assert bulk(client, [f["id"]]).json()["deleted"] == [f["id"]]
