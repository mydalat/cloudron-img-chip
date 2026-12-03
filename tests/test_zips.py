"""ZIP downloads: "_new" names, one archive per folder selection streamed from S3, two archives at a time."""

import asyncio
import contextlib
import io
import json
import logging
import traceback
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from botocore.exceptions import ClientError

import app.main as main
import app.zips as zips
from app.db import Database, new_id
from app.storage import Storage
from tests.s3 import BUCKET
from tests.test_api import ORIGIN, client, folder  # noqa: F401 - client is a fixture


# shared with web/src/folder-cleanup.test.js, so the name of a single download matches what the browser expects
@pytest.mark.parametrize(("name", "expected"), json.loads((Path(__file__).parent / "download-name-cases.json").read_text("utf-8")))
def test_download_name(name, expected):
    assert main.download_name(name) == expected


def test_unique_names_ignore_case_and_normalization():
    names = ["chip_new.png", "CHIP_new.png", "chip_new.png", "chip_new (2).png", "Ảnh_new", "A\u0309nh_new"]
    assert zips.unique_names(names) == [
        "chip_new.png", "CHIP_new (2).png", "chip_new (3).png", "chip_new (2) (2).png", "Ảnh_new", "A\u0309nh_new (2)"]


def add_item(client, folder_id, name, data, created_at):
    db = Database(client.settings.db_path)
    item_id = new_id("i")
    key = f"p/{folder_id}/{item_id}.png"
    boto3.client("s3", region_name="us-east-1").put_object(Bucket=BUCKET, Key=key, Body=data)
    db.insert_item({"id": item_id, "folder_id": folder_id, "name": name, "s3_key": key, "thumb_key": key + ".thumb",
                    "size": len(data), "width": 1, "height": 1, "signals": "[]", "created_at": created_at})
    return {"id": item_id, "key": key, "data": data}


def three(client, name="Bộ ảnh"):
    f = folder(client, name)
    items = [add_item(client, f["id"], n, bytes([i]) * (1000 + i), f"2026-12-0{i + 1}T10:00:00.000Z")
             for i, n in enumerate(["chip.png", "Chip.PNG", "khác.png"])]
    return f, items


def post(client, folder_id, ids, headers=ORIGIN):
    return client.post("/api/zips", json={"folder_id": folder_id, "ids": ids}, headers=headers)


def test_single_download_gets_the_new_name(client):
    f = folder(client)
    item = add_item(client, f["id"], "balo da nâu.png", b"x", "2026-12-01T10:00:00.000Z")
    r = client.get(f"/api/items/{item['id']}/download", follow_redirects=False)
    disposition = parse_qs(urlparse(r.headers["location"]).query)["response-content-disposition"][0]
    assert "filename*=UTF-8''balo%20da%20n%C3%A2u_new.png" in disposition
    assert Database(client.settings.db_path).get_items([item["id"]])[0]["name"] == "balo da nâu.png"


def test_zip_has_every_image_byte_for_byte_with_unique_new_names(client):
    f, items = three(client)
    other = folder(client, "Khác")
    stranger = add_item(client, other["id"], "lạ.png", b"z", "2026-12-05T10:00:00.000Z")
    r = post(client, f["id"], [i["id"] for i in reversed(items)] + [stranger["id"], "i_missing", items[0]["id"]])
    assert r.status_code == 201, r.text
    ticket = r.json()
    assert ticket["count"] == 3 and ticket["size"] == sum(len(i["data"]) for i in items)
    assert ticket["url"].startswith("/api/zips/")
    r = client.get(ticket["url"])
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip" and r.headers["cache-control"] == "no-store"
    assert r.headers["x-accel-buffering"] == "no"
    assert "filename*=UTF-8''B%E1%BB%99%20%E1%BA%A3nh_new.zip" in r.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.testzip() is None
        infos = zf.infolist()
        # the order the ids came in (a repeat ignored); "Chip.PNG" and "chip.png" collide ignoring case
        assert [i.filename for i in infos] == ["khác_new.png", "Chip_new.PNG", "chip_new (2).png"]
        assert all(i.compress_type == zipfile.ZIP_STORED for i in infos)
        assert infos[0].date_time == (2026, 12, 3, 10, 0, 0)
        by_name = dict(zip([i.filename for i in infos], reversed(items), strict=True))
        for name, item in by_name.items():
            assert zf.read(name) == item["data"]
    assert client.app.state.zips.active == 0


def test_zip_entries_follow_the_order_of_the_ids(client):
    f, items = three(client)
    order = [items[1], items[0], items[2]]
    url = post(client, f["id"], [i["id"] for i in order]).json()["url"]
    with zipfile.ZipFile(io.BytesIO(client.get(url).content)) as zf:
        assert [i.filename for i in zf.infolist()] == ["Chip_new.PNG", "chip_new (2).png", "khác_new.png"]
        assert [zf.read(i) for i in zf.namelist()] == [i["data"] for i in order]


def test_zip_requests_are_checked(client):
    f, items = three(client)
    ids = [i["id"] for i in items]
    assert post(client, f["id"], ids, headers={}).status_code == 403
    r = post(client, "f_missing", ids)
    assert (r.status_code, r.json()["error"]) == (404, "not_found")
    r = post(client, f["id"], ["i_missing"])
    assert (r.status_code, r.json()["message"]) == (404, "Các ảnh đã chọn không còn.")
    for bad in ([], ["i_x"] * 2001):
        r = post(client, f["id"], bad)
        assert (r.status_code, r.json()["error"]) == (422, "invalid")
    assert post(client, f["id"], ["i_x"] * 2000).status_code == 404  # 2000 is allowed
    assert client.get("/api/zips/unknown").status_code == 404


def test_a_ticket_holds_its_slot_so_its_download_is_never_busy(client):
    f, items = three(client)
    ids = [items[0]["id"]]
    first, second = (post(client, f["id"], ids).json()["url"] for _ in range(2))
    r = post(client, f["id"], ids)  # both slots held by tickets not yet used
    assert (r.status_code, r.json()["error"]) == (429, "busy")
    assert "thử lại" in r.json()["message"]
    assert client.get(second).status_code == 200  # the third request did not take its slot
    assert client.get(first).status_code == 200
    assert client.app.state.zips.active == 0
    assert post(client, f["id"], ids).status_code == 201  # sent archives gave their slots back


def test_a_slot_is_held_while_an_archive_is_sent(client):
    f, items = three(client)
    ids = [items[0]["id"]]
    state = client.app.state.zips
    url = post(client, f["id"], ids).json()["url"]
    assert state.claim(url.rsplit("/", 1)[1]) is not None  # as GET does: the archive is now being sent
    try:
        assert post(client, f["id"], ids).status_code == 201
        assert post(client, f["id"], ids).status_code == 429
    finally:
        state.release()
    assert post(client, f["id"], ids).status_code == 201


def test_a_ticket_is_used_once(client):
    f, items = three(client)
    url = post(client, f["id"], [items[0]["id"]]).json()["url"]
    assert client.get(url).status_code == 200
    r = client.get(url)
    assert (r.status_code, r.json()["error"]) == (404, "not_found")


def test_an_unused_ticket_expires_after_ten_minutes_and_frees_its_slot(client, monkeypatch):
    f, items = three(client)
    ids = [items[0]["id"]]
    url = post(client, f["id"], ids).json()["url"]
    assert post(client, f["id"], ids).status_code == 201
    assert post(client, f["id"], ids).status_code == 429
    t = zips.clock()
    monkeypatch.setattr(zips, "clock", lambda: t + zips.TICKET_SECONDS + 1)
    assert client.get(url).status_code == 404
    assert post(client, f["id"], ids).status_code == 201
    assert client.app.state.zips.active == 0


def test_an_image_deleted_meanwhile_is_left_out(client):
    f, items = three(client)
    url = post(client, f["id"], [i["id"] for i in reversed(items)]).json()["url"]
    boto3.client("s3", region_name="us-east-1").delete_object(Bucket=BUCKET, Key=items[1]["key"])
    with zipfile.ZipFile(io.BytesIO(client.get(url).content)) as zf:
        assert [i.filename for i in zf.infolist()] == ["khác_new.png", "chip_new (2).png"]  # names fixed with the ticket


def test_a_browser_leaving_midway_frees_the_slot_and_closes_s3(client, monkeypatch):
    f, items = three(client)
    url = post(client, f["id"], [i["id"] for i in items]).json()["url"]
    opened, closed = [], []
    original = Storage.open

    def tracked(self, key):
        body = original(self, key)
        opened.append(key)
        real_close = body.close
        body.close = lambda: (closed.append(key), real_close())
        return body

    monkeypatch.setattr(Storage, "open", tracked)
    sent = []

    async def receive():
        if not sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.sleep(0.05)
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            if sent:
                raise OSError("browser gone")
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": url, "raw_path": url.encode(), "query_string": b"", "root_path": "",
             "headers": [(b"host", b"testserver")], "client": ("127.0.0.1", 1), "server": ("testserver", 80)}
    with contextlib.suppress(Exception):
        asyncio.run(client.app(scope, receive, send))
    assert sent and sent[0]["status"] == 200
    assert opened and len(opened) < 3  # stopped before the end
    assert closed == opened
    assert client.app.state.zips.active == 0


def denied(self, k):
    raise ClientError({"Error": {"Code": "AccessDenied", "Message": f"denied on {BUCKET}/{k}", "BucketName": BUCKET}}, "GetObject")


def test_s3_down_before_the_first_image_answers_an_error_not_an_empty_file(client, monkeypatch, caplog):
    f, items = three(client)
    ids = [i["id"] for i in items]
    url = post(client, f["id"], ids).json()["url"]
    assert post(client, f["id"], ids).status_code == 201  # both slots taken
    monkeypatch.setattr(Storage, "open", denied)
    caplog.set_level(logging.DEBUG)
    r = client.get(url)
    assert (r.status_code, r.json()) == (502, {"error": "s3_unavailable", "message": "Kho ảnh không phản hồi, thử lại sau."})
    assert "zip not started: ClientError" in caplog.text
    assert BUCKET not in caplog.text and items[0]["key"] not in caplog.text and "denied" not in caplog.text
    assert client.app.state.zips.active == 0
    assert post(client, f["id"], ids).status_code == 201  # the failed download gave its slot back


def test_an_s3_failure_after_the_first_image_stops_the_archive_without_naming_bucket_or_key(client, monkeypatch, caplog):
    f, items = three(client)
    url = post(client, f["id"], [i["id"] for i in items]).json()["url"]
    key = items[1]["key"]
    original = Storage.open
    monkeypatch.setattr(Storage, "open", lambda self, k: original(self, k) if k == items[0]["key"] else denied(self, k))
    caplog.set_level(logging.DEBUG, logger="img")  # botocore's own debug log of the first image is off in the app
    with pytest.raises(zips.ZipStopped) as info:
        client.get(url)
    shown = caplog.text + "".join(traceback.format_exception(info.value))  # what uvicorn would print
    assert "zip stopped: ClientError" in caplog.text
    assert BUCKET not in shown and key not in shown and "denied" not in shown
    assert client.app.state.zips.active == 0
