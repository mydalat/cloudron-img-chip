"""Other tabs learn about folder creation, renames and deletions through server-sent events published on the loop."""

import asyncio
import sqlite3

import pytest

from app.db import Database
from app.events import Broker
from app.storage import Storage
from tests.test_api import ORIGIN, client, folder, png, wait_done  # noqa: F401 - client is a fixture


@pytest.fixture
def published(monkeypatch):
    """Every published event, and whether it ran on the event loop (Broker.publish must not run in a worker thread)."""
    seen: list[tuple[str, dict, bool]] = []
    original = Broker.publish

    def record(self, event, data):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        seen.append((event, data, on_loop))
        original(self, event, data)

    monkeypatch.setattr(Broker, "publish", record)
    return seen


def library_events(seen):
    return [(e, d, loop) for e, d, loop in seen if e in ("folder", "items_renamed", "items_deleted")]


def upload_two(client):
    f = folder(client)
    for color in ((10, 20, 30), (40, 50, 60)):
        r = client.post(f"/api/folders/{f['id']}/uploads", files={"file": ("a.png", png(color=color), "image/png")}, headers=ORIGIN)
        assert r.status_code == 202, r.text
    wait_done(client)
    return f, client.get(f"/api/folders/{f['id']}/items").json()["items"]


def test_creating_a_folder_publishes_it(client, published):
    f = folder(client, "Banner")
    assert library_events(published) == [("folder", f, True)]


def test_rename_publishes_the_renamed_items_of_each_folder(client, published):
    f, items = upload_two(client)
    published.clear()
    r = client.post("/api/items/rename", json={"items": [{"id": items[0]["id"], "name": "mới.png"}]}, headers=ORIGIN)
    assert r.status_code == 200
    events = library_events(published)
    assert events == [("items_renamed", {"folder_id": f["id"], "items": r.json()["items"]}, True)]
    assert events[0][1]["items"][0]["name"] == "mới.png"


def test_delete_publishes_only_the_ids_that_were_deleted(client, published, monkeypatch):
    f, items = upload_two(client)
    keep, gone = items
    keep_key = Database(client.settings.db_path).get_items([keep["id"]])[0]["s3_key"]
    original = Storage.delete

    def failing(self, key):
        if key == keep_key:
            raise OSError("S3 unavailable")
        original(self, key)

    monkeypatch.setattr(Storage, "delete", failing)
    published.clear()
    r = client.post("/api/items/delete", json={"ids": [keep["id"], gone["id"]]}, headers=ORIGIN)
    assert r.json() == {"deleted": [gone["id"]]}
    assert library_events(published) == [("items_deleted", {"folder_id": f["id"], "ids": [gone["id"]]}, True)]


def test_a_delete_that_removes_nothing_publishes_nothing(client, published, monkeypatch):
    f, items = upload_two(client)

    def failing(self, key):
        raise OSError("S3 unavailable")

    monkeypatch.setattr(Storage, "delete", failing)
    published.clear()
    r = client.post("/api/items/delete", json={"ids": [items[0]["id"]]}, headers=ORIGIN)
    assert r.json() == {"deleted": []}
    assert library_events(published) == []


def fail_on_second_call(monkeypatch, method):
    original = getattr(Database, method)
    calls = []

    def flaky(self, *args):
        calls.append(args)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database is locked")
        return original(self, *args)

    monkeypatch.setattr(Database, method, flaky)


def test_an_error_part_way_through_a_delete_still_announces_what_was_deleted(client, published, monkeypatch):
    f, items = upload_two(client)
    fail_on_second_call(monkeypatch, "delete_item")
    published.clear()
    with pytest.raises(sqlite3.OperationalError):
        client.post("/api/items/delete", json={"ids": [it["id"] for it in items]}, headers=ORIGIN)
    assert library_events(published) == [("items_deleted", {"folder_id": f["id"], "ids": [items[0]["id"]]}, True)]


def test_an_error_part_way_through_a_rename_still_announces_what_was_renamed(client, published, monkeypatch):
    f, items = upload_two(client)
    fail_on_second_call(monkeypatch, "rename_item")
    published.clear()
    with pytest.raises(sqlite3.OperationalError):
        client.post("/api/items/rename", json={"items": [{"id": it["id"], "name": f"{n}.png"} for n, it in enumerate(items)]},
                    headers=ORIGIN)
    events = library_events(published)
    assert [(e, d["folder_id"], [(i["id"], i["name"]) for i in d["items"]], loop) for e, d, loop in events] == [
        ("items_renamed", f["id"], [(items[0]["id"], "0.png")], True)]
