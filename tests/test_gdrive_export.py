"""Up to Shared Drives: stored files go into a folder the service account may write to, against a fake Drive."""

import hashlib
import json
import threading
import time

import boto3
import pytest
from moto import mock_aws

from app import gdrive
from app.db import Database
from app.db import Database, new_id
from tests.s3 import BUCKET, make_bucket
from tests.test_api import ORIGIN, folder
from tests.test_gdrive import wait_jobs
from tests.test_gdrive_shared import DRIVE_A, DRIVE_B, account, make_client, shared  # noqa: F401 - fixtures

IMAGES, VIDEOS = "fold-imgdefault1", "fold-viddefault1"


def add_item(client, folder_id, name, data, media="image"):
    ext = name.rpartition(".")[2]
    item_id = new_id("i")
    key = f"p/{folder_id}/{item_id}.{ext}"
    boto3.client("s3", region_name="us-east-1").put_object(Bucket=BUCKET, Key=key, Body=data)
    Database(client.settings.db_path).insert_item({
        "id": item_id, "folder_id": folder_id, "name": name, "s3_key": key, "thumb_key": key + ".thumb",
        "size": len(data), "width": 1, "height": 1, "signals": "[]", "media": media,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())})
    return {"id": item_id, "name": name, "data": data}


def export(client, **body):
    return client.post("/api/drive/exports", headers=ORIGIN, json=body)


def landed(shared, parent):
    return {f["name"]: f["body"] for f in shared.files.values() if f["parent"] == parent
            and f["mimeType"] != gdrive.FOLDER_MIME}


@pytest.fixture
def small_chunks(monkeypatch):
    monkeypatch.setattr(gdrive, "UPLOAD_CHUNK", 256 * 1024)
    monkeypatch.setattr(gdrive, "UPLOAD_BACKOFF", (0.01, 0.01, 0.01))


@pytest.fixture
def env(tmp_path, shared, account, small_chunks):
    shared.add(IMAGES, "Ảnh mặc định", gdrive.FOLDER_MIME)
    shared.add(VIDEOS, "Video mặc định", gdrive.FOLDER_MIME, drive=DRIVE_B)
    with mock_aws():
        make_bucket()
        with make_client(tmp_path, shared, gdrive_sa_json_b64=account[2], gdrive_upload_image_folder_id=IMAGES,
                         gdrive_upload_video_folder_id=VIDEOS) as c:
            yield c


def test_status_says_only_whether_defaults_exist_and_names_them(env, shared):
    status = env.get("/api/status").json()
    assert (status["gdrive_upload_default_image"], status["gdrive_upload_default_video"]) == (True, True)
    assert IMAGES not in env.get("/api/status").text
    r = env.get("/api/drive/export-defaults")
    assert r.json() == {"image": {"name": "Ảnh mặc định"}, "video": {"name": "Video mặc định"}}
    assert IMAGES not in r.text and VIDEOS not in r.text


def test_each_type_goes_to_its_default_byte_for_byte(env, shared):
    f = folder(env)
    image = add_item(env, f["id"], "Ảnh bìa.png", b"\x89PNG" + bytes(range(256)) * 3000)
    video = add_item(env, f["id"], "quay.mp4", b"mp4" * 200_000, media="video")
    track = add_item(env, f["id"], "nhạc.m4a", b"m4a" * 1000, media="audio")
    r = export(env, items=[image["id"], video["id"], track["id"]])
    assert r.status_code == 202, r.text
    jobs = wait_jobs(env, [j["id"] for j in r.json()["jobs"]])
    assert [(j["status"], j["stage"], j["kind"]) for j in jobs] == [("done", "done", "drive_up")] * 3
    assert all(j["params"] == "{}" for j in jobs)  # no session or Drive id kept once done
    assert landed(shared, IMAGES) == {"Ảnh bìa.png": image["data"]}
    assert landed(shared, VIDEOS) == {"quay.mp4": video["data"], "nhạc.m4a": track["data"]}
    up = [s for s in shared.sessions.values() if s["name"] == "quay.mp4"]
    assert up[0]["mime"] == "video/mp4"
    assert env.get(f"/api/folders/{f['id']}/items").json()["items"]  # nothing in the app changed


def test_chosen_folder_takes_every_file_and_whole_folders_get_a_subfolder(env, shared):
    shared.add("fold-target0001", "Đích", gdrive.FOLDER_MIME, drive=DRIVE_B)
    shared.add("fold-old000001", "Bộ ảnh", gdrive.FOLDER_MIME, parent="fold-target0001", drive=DRIVE_B)
    shared.add("fold-trash00001", "Bộ khác", gdrive.FOLDER_MIME, parent="fold-target0001", drive=DRIVE_B, trashed=True)
    one, two = folder(env, "Bộ ảnh"), folder(env, "Bộ khác")
    a = add_item(env, one["id"], "a.png", b"a" * 10)
    b = add_item(env, two["id"], "b.mp4", b"b" * 10, media="video")
    loose = add_item(env, one["id"], "c.png", b"c" * 10)
    r = export(env, target_id="fold-target0001", items=[loose["id"]], folder_ids=[one["id"], two["id"]])
    assert r.status_code == 202, r.text
    assert {j["status"] for j in wait_jobs(env, [j["id"] for j in r.json()["jobs"]])} == {"done"}
    assert landed(shared, "fold-target0001") == {"c.png": b"c" * 10}
    assert landed(shared, "fold-old000001") == {"a.png": a["data"], "c.png": loose["data"]}  # reused, exact name
    made = [f for f in shared.files.values() if f["name"] == "Bộ khác" and not f.get("trashed")]
    assert len(made) == 1 and landed(shared, made[0]["id"]) == {"b.mp4": b["data"]}  # trashed one not reused


def test_whole_folder_without_a_choice_gets_a_subfolder_in_each_default(env, shared):
    f = folder(env, "Đợt 12")
    add_item(env, f["id"], "a.png", b"a" * 10)
    add_item(env, f["id"], "b.mp4", b"b" * 10, media="video")
    r = export(env, folder_ids=[f["id"]])
    wait_jobs(env, [j["id"] for j in r.json()["jobs"]])
    subs = {f2["parent"]: f2["id"] for f2 in shared.files.values() if f2["name"] == "Đợt 12"}
    assert set(subs) == {IMAGES, VIDEOS}
    assert landed(shared, subs[IMAGES]) == {"a.png": b"a" * 10}
    assert landed(shared, subs[VIDEOS]) == {"b.mp4": b"b" * 10}


def test_same_name_same_content_is_left_alone_other_content_gets_a_suffix(env, shared):
    shared.add("file-existing01", "a.png", "image/png", b"same", parent=IMAGES)
    shared.add("file-existing02", "b.png", "image/png", b"older", parent=IMAGES)
    shared.add("file-existing03", "b (1).png", "image/png", b"older too", parent=IMAGES)
    f = folder(env)
    same = add_item(env, f["id"], "a.png", b"same")
    other = add_item(env, f["id"], "b.png", b"newer")
    r = export(env, items=[same["id"], other["id"]])
    jobs = wait_jobs(env, [j["id"] for j in r.json()["jobs"]])
    assert [(j["status"], j["stage"]) for j in jobs] == [("done", "drive_exists"), ("done", "done")]
    assert landed(shared, IMAGES) == {"a.png": b"same", "b.png": b"older", "b (1).png": b"older too",
                                      "b (2).png": b"newer"}
    again = export(env, items=[other["id"]])  # now "b (2).png" holds it: nothing sent again
    job, = wait_jobs(env, [again.json()["jobs"][0]["id"]])
    assert job["stage"] == "drive_exists" and len(shared.sessions) == 1


def test_viewer_role_is_named_and_retry_works_once_allowed(env, shared):
    shared.readonly.add(DRIVE_A)
    f = folder(env)
    item = add_item(env, f["id"], "a.png", b"a" * 10)
    r = export(env, items=[item["id"]])
    job, = wait_jobs(env, [r.json()["jobs"][0]["id"]])
    assert (job["status"], job["error_code"]) == ("error", "gdrive_no_write")
    assert "Người đóng góp" in job["error"]
    shared.readonly.clear()
    assert env.post(f"/api/jobs/{job['id']}/retry", headers=ORIGIN, json={}).status_code == 202
    job, = wait_jobs(env, [job["id"]])
    assert job["status"] == "done" and landed(shared, IMAGES) == {"a.png": b"a" * 10}


def test_failed_chunks_resume_where_drive_stopped(env, shared):
    data = bytes(range(256)) * 3000  # three chunks of 256 KiB
    shared.chunk_faults = [None, 503, "drop", 429]
    f = folder(env)
    item = add_item(env, f["id"], "lớn.png", data)
    job, = wait_jobs(env, [export(env, items=[item["id"]]).json()["jobs"][0]["id"]])
    assert job["status"] == "done", job["error"]
    assert landed(shared, IMAGES) == {"lớn.png": data} and len(shared.sessions) == 1
    assert shared.puts == 5  # three chunks plus the 503 and the 429; the dropped chunk was kept by Drive


def test_too_many_failures_in_a_row_fail_the_file_only(env, shared):
    shared.chunk_faults = [500] * 10
    f = folder(env)
    item = add_item(env, f["id"], "a.png", b"a" * 10)
    job, = wait_jobs(env, [export(env, items=[item["id"]]).json()["jobs"][0]["id"]])
    assert (job["status"], job["error_code"]) == ("error", "gdrive_unavailable")


def test_restart_mid_upload_resumes_the_same_session(tmp_path, shared, account, small_chunks):
    shared.add(IMAGES, "Ảnh mặc định", gdrive.FOLDER_MIME)
    data = bytes(range(256)) * 2048  # two chunks
    shared.chunk_faults = [None, "hold"]
    opts = dict(gdrive_sa_json_b64=account[2], gdrive_upload_image_folder_id=IMAGES)
    with mock_aws():
        make_bucket()
        with make_client(tmp_path, shared, **opts) as c:
            f = folder(c)
            item = add_item(c, f["id"], "a.png", data)
            job_id = export(c, items=[item["id"]]).json()["jobs"][0]["id"]
            end = time.monotonic() + 30
            while shared.puts < 2 and time.monotonic() < end:
                time.sleep(0.02)
            assert shared.puts == 2
        row = Database(c.settings.db_path).get_job(job_id)
        assert row["status"] == "processing" and json.loads(row["params"])["session"]
        with make_client(tmp_path, shared, **opts) as c:
            job, = wait_jobs(c, [job_id])
    assert job["status"] == "done", job["error"]
    assert landed(shared, IMAGES) == {"a.png": data} and len(shared.sessions) == 1


def test_an_expired_session_starts_over(env, shared):
    f = folder(env)
    item = add_item(env, f["id"], "a.png", b"a" * 10)
    db = Database(env.settings.db_path)
    stale = f"https://{gdrive.API_HOST}{gdrive.UPLOAD_PATH}?uploadType=resumable&upload_id=gone"
    r = export(env, items=[item["id"]])
    job, = wait_jobs(env, [r.json()["jobs"][0]["id"]])
    db.update_job(job["id"], status="error", params=json.dumps({"item_id": item["id"], "parent": IMAGES, "drive": DRIVE_A,
                                                                 "session": stale, "drive_name": "x.png"}))
    shared.files = {k: v for k, v in shared.files.items() if v["name"] != "a.png"}
    assert env.post(f"/api/jobs/{job['id']}/retry", headers=ORIGIN, json={}).status_code == 202
    job, = wait_jobs(env, [job["id"]])
    assert job["status"] == "done" and landed(shared, IMAGES) == {"a.png": b"a" * 10}


def test_limits_targets_and_defaults_are_checked(tmp_path, shared, account):
    shared.add(IMAGES, "Ảnh mặc định", gdrive.FOLDER_MIME)
    shared.add("fold-mydrive001", "Của tôi", gdrive.FOLDER_MIME, my_drive=True)
    shared.add("file-plain00001", "a.png", "image/png", b"x", parent=IMAGES)
    with mock_aws():
        make_bucket()
        with make_client(tmp_path, shared, gdrive_sa_json_b64=account[2], gdrive_upload_image_folder_id=IMAGES,
                         gdrive_upload_video_folder_id="fold-missing0001") as c:
            f = folder(c)
            items = [add_item(c, f["id"], f"{n}.png", b"x")["id"] for n in range(6)]
            r = export(c, items=items)
            assert (r.status_code, r.json()["error"]) == (422, "gdrive_too_many")
            for target in ("fold-mydrive001", "file-plain00001"):
                r = export(c, target_id=target, items=items[:1])
                assert (r.status_code, r.json()["error"]) == (422, "gdrive_bad_target")
            assert export(c, target_id="../x", items=items[:1]).status_code in (400, 422)
            assert c.post("/api/drive/exports", json={"items": items[:1]}).status_code == 403  # Origin checked
            video = add_item(c, f["id"], "v.mp4", b"v", media="video")["id"]
            r = export(c, items=[video])
            assert (r.status_code, r.json()["error"]) == (422, "gdrive_default_broken")
            assert "Thư mục mặc định không dùng được" in r.json()["message"]
            defaults = c.get("/api/drive/export-defaults").json()
            assert defaults["image"] == {"name": "Ảnh mặc định"} and "error" in defaults["video"]
            assert export(c, items=items[:1]).status_code == 202  # the broken video default does not stop images
            r = export(c, target_id=DRIVE_A, items=[video])  # a drive's root is a fine choice
            assert r.status_code == 202
            job, = wait_jobs(c, [r.json()["jobs"][0]["id"]])
            assert job["status"] == "done" and landed(shared, DRIVE_A) == {"v.mp4": b"v"}


def test_without_defaults_a_folder_must_be_chosen(tmp_path, shared, account):
    with mock_aws():
        make_bucket()
        with make_client(tmp_path, shared, gdrive_sa_json_b64=account[2]) as c:
            status = c.get("/api/status").json()
            assert (status["gdrive_upload_default_image"], status["gdrive_upload_default_video"]) == (False, False)
            f = folder(c)
            item = add_item(c, f["id"], "a.png", b"x")
            r = export(c, items=[item["id"]])
            assert (r.status_code, r.json()["error"]) == (422, "gdrive_no_default")


def test_folders_only_listing(env, shared):
    shared.add("fold-sub0000001", "Con", gdrive.FOLDER_MIME, parent=IMAGES)
    shared.add("file-inside0001", "a.png", "image/png", b"x", parent=IMAGES)
    r = env.get("/api/drive/list", params={"drive": DRIVE_A, "folder": IMAGES, "folders_only": 1})
    assert [i["name"] for i in r.json()["items"]] == ["Con"]


def test_two_exports_at_once_make_one_subfolder_and_distinct_names(env, shared):
    f = folder(env, "Song song")
    a = add_item(env, f["id"], "a.png", b"one")
    first = export(env, folder_ids=[f["id"]])
    b = add_item(env, f["id"], "a.png", b"two")
    second = export(env, items=[b["id"]], target_id=[x for x in shared.files.values() if x["name"] == "Song song"][0]["id"])
    wait_jobs(env, [j["id"] for j in first.json()["jobs"] + second.json()["jobs"]])
    subs = [x for x in shared.files.values() if x["name"] == "Song song"]
    assert len(subs) == 1
    names = landed(shared, subs[0]["id"])
    assert set(names.values()) == {b"one", b"two"} and "a.png" in names
