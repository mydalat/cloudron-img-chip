"""Up to Shared Drives: stored files go into a folder the service account may write to, against a fake Drive."""

import hashlib
import json
import logging
import threading
import time
import tracemalloc

import boto3
import pytest
from moto import mock_aws

import app.main as main
from app import gdrive
from app.db import Database, new_id
from tests.s3 import BUCKET, make_bucket
from tests.test_api import ORIGIN, folder
from tests.test_gdrive import Resp, wait_jobs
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
    r = export(env, target_id="fold-target0001", drive_id=DRIVE_B, items=[loose["id"]], folder_ids=[one["id"], two["id"]])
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
    shared.add("fold-viewonly001", "Chỉ xem", gdrive.FOLDER_MIME, drive=DRIVE_B)
    shared.readonly.add(DRIVE_B)
    f = folder(env)
    item = add_item(env, f["id"], "a.png", b"a" * 10)
    for target in ("fold-viewonly001", DRIVE_B):  # refused when chosen, folder or drive root alike
        r = export(env, target_id=target, drive_id=DRIVE_B, items=[item["id"]])
        assert (r.status_code, r.json()["error"]) == (403, "gdrive_no_write")
    shared.chunk_faults = [500] * 4
    job, = wait_jobs(env, [export(env, items=[item["id"]]).json()["jobs"][0]["id"]])
    shared.readonly.add(DRIVE_A)  # the role was lowered before the retry
    assert env.post(f"/api/jobs/{job['id']}/retry", headers=ORIGIN, json={}).status_code == 202
    job, = wait_jobs(env, [job["id"]])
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
    db.update_job(job["id"], status="error", params=json.dumps({"item_id": item["id"], "target": IMAGES, "drive": DRIVE_A,
                                                                 "folder_name": None, "session": stale,
                                                                 "drive_name": "x.png", "parent": IMAGES}))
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
                r = export(c, target_id=target, drive_id=DRIVE_A, items=items[:1])
                assert (r.status_code, r.json()["error"]) == (422, "gdrive_bad_target")
            assert export(c, target_id="../x", drive_id=DRIVE_A, items=items[:1]).status_code in (400, 422)
            assert c.post("/api/drive/exports", json={"items": items[:1]}).status_code == 403  # Origin checked
            video = add_item(c, f["id"], "v.mp4", b"v", media="video")["id"]
            r = export(c, items=[video])
            assert (r.status_code, r.json()["error"]) == (422, "gdrive_default_broken")
            assert "Thư mục mặc định không dùng được" in r.json()["message"]
            defaults = c.get("/api/drive/export-defaults").json()
            assert defaults["image"] == {"name": "Ảnh mặc định"} and "error" in defaults["video"]
            assert export(c, items=items[:1]).status_code == 202  # the broken video default does not stop images
            r = export(c, target_id=DRIVE_A, drive_id=DRIVE_A, items=[video])  # a drive's root is a fine choice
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


def test_folders_list_their_files_by_type(env, shared):
    f = folder(env, "Đếm loại")
    add_item(env, f["id"], "a.png", b"a")
    add_item(env, f["id"], "b.mp4", b"b", media="video")
    add_item(env, f["id"], "c.m4a", b"c", media="audio")
    listed = {x["id"]: x for x in env.get("/api/folders").json()["folders"]}
    assert listed[f["id"]]["kinds"] == {"image": 1, "video": 1, "audio": 1}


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
    second = export(env, items=[b["id"]], target_id=[x for x in shared.files.values() if x["name"] == "Song song"][0]["id"],
                    drive_id=DRIVE_A)
    wait_jobs(env, [j["id"] for j in first.json()["jobs"] + second.json()["jobs"]])
    subs = [x for x in shared.files.values() if x["name"] == "Song song"]
    assert len(subs) == 1
    names = landed(shared, subs[0]["id"])
    assert set(names.values()) == {b"one", b"two"} and "a.png" in names


def test_retry_after_the_target_moved_to_another_drive_is_refused(env, shared):
    shared.add("fold-moving00001", "Đích", gdrive.FOLDER_MIME)
    shared.chunk_faults = [500] * 4
    f = folder(env)
    item = add_item(env, f["id"], "a.png", b"a" * 10)
    job, = wait_jobs(env, [export(env, target_id="fold-moving00001", drive_id=DRIVE_A, items=[item["id"]]).json()["jobs"][0]["id"]])
    assert job["status"] == "error"
    shared.files["fold-moving00001"].update(drive=DRIVE_B, parent=DRIVE_B)  # moved to another Shared Drive meanwhile
    assert env.post(f"/api/jobs/{job['id']}/retry", headers=ORIGIN, json={}).status_code == 202
    job, = wait_jobs(env, [job["id"]])
    assert (job["status"], job["error_code"]) == ("error", "gdrive_target_changed")
    assert landed(shared, "fold-moving00001") == {} and not [x for x in shared.files.values() if x["drive"] == DRIVE_B
                                                            and x["mimeType"] != gdrive.FOLDER_MIME]


def test_a_file_sent_again_while_an_earlier_attempt_waits_lands_once(env, shared):
    f = folder(env)
    item = add_item(env, f["id"], "a.png", b"a" * 10)
    shared.chunk_faults = [500] * 4
    first, = wait_jobs(env, [export(env, items=[item["id"]]).json()["jobs"][0]["id"]])
    assert first["status"] == "error"  # its upload session is still open on Drive
    second, = wait_jobs(env, [export(env, items=[item["id"]]).json()["jobs"][0]["id"]])
    assert second["status"] == "done"
    assert env.post(f"/api/jobs/{first['id']}/retry", headers=ORIGIN, json={}).status_code == 202
    first, = wait_jobs(env, [first["id"]])
    assert (first["status"], first["stage"]) == ("done", "drive_exists")
    assert list(landed(shared, IMAGES).values()) == [b"a" * 10]


def test_two_files_at_once_never_take_the_same_final_name(env, shared):
    shared.add("file-existing01", "a.png", "image/png", b"x", parent=IMAGES)
    f = folder(env)
    y = add_item(env, f["id"], "a.png", b"y" * 10)
    z = add_item(env, f["id"], "a (1).png", b"z" * 10)
    shared.chunk_faults = ["hold"]  # the first upload waits until both names are chosen
    r = export(env, items=[y["id"], z["id"]])
    end = time.monotonic() + 5
    while len(shared.sessions) < 2 and time.monotonic() < end:
        time.sleep(0.02)
    shared.release.set()
    wait_jobs(env, [j["id"] for j in r.json()["jobs"]])
    names = landed(shared, IMAGES)
    assert len(names) == 3 and sorted(names.values()) == [b"x", b"y" * 10, b"z" * 10]


def test_any_copy_with_the_same_content_counts_even_past_many_pages(env, shared):
    shared.add("file-same000001", "a.png", "image/png", b"same", parent=IMAGES)
    shared.add("file-other00001", "a.png", "image/png", b"other", parent=IMAGES)  # same name, listed after
    shared.page_size = 1
    for n in range(1, 22):
        shared.add(f"file-b{n:09d}", f"b ({n}).png", "image/png", b"same b" if n == 9 else f"b{n}".encode(), parent=IMAGES)
    shared.add("file-bplain0001", "b.png", "image/png", b"plain", parent=IMAGES)
    f = folder(env)
    a = add_item(env, f["id"], "a.png", b"same")
    b = add_item(env, f["id"], "b.png", b"same b")  # "b (9).png" sorts after twenty other pages
    jobs = wait_jobs(env, [j["id"] for j in export(env, items=[a["id"], b["id"]]).json()["jobs"]])
    assert [j["stage"] for j in jobs] == ["drive_exists", "drive_exists"] and not shared.sessions


def test_a_folder_holding_a_suffixed_name_is_skipped(env, shared):
    shared.add("file-c00000001", "c.png", "image/png", b"old", parent=IMAGES)
    shared.add("fold-c00000001", "c (1).png", gdrive.FOLDER_MIME, parent=IMAGES)
    f = folder(env)
    c = add_item(env, f["id"], "c.png", b"new")
    wait_jobs(env, [export(env, items=[c["id"]]).json()["jobs"][0]["id"]])
    assert landed(shared, IMAGES) == {"c.png": b"old", "c (2).png": b"new"}


def test_folder_ids_stay_out_of_the_app_log(tmp_path, shared, account, caplog):
    shared.add(IMAGES, "Ảnh mặc định", gdrive.FOLDER_MIME)
    with mock_aws():
        make_bucket()
        with make_client(tmp_path, shared, gdrive_sa_json_b64=account[2], gdrive_upload_image_folder_id=IMAGES,
                         gdrive_upload_video_folder_id="fold-missingvid01") as c:
            caplog.set_level(logging.INFO)
            assert "error" in c.get("/api/drive/export-defaults").json()["video"]
            f = folder(c)
            item = add_item(c, f["id"], "a.png", b"a")
            r = export(c, target_id="fold-notthere001", drive_id=DRIVE_A, items=[item["id"]])
            assert r.status_code >= 400
    app_lines = [r.getMessage() for r in caplog.records if r.name.startswith("img")]
    assert app_lines and not [line for line in app_lines if "fold-" in line or IMAGES in line]


def test_a_view_only_default_is_reported_and_blocks_nothing_else(env, shared):
    shared.readonly.add(DRIVE_B)
    defaults = env.get("/api/drive/export-defaults").json()
    assert defaults["image"] == {"name": "Ảnh mặc định"} and "Người đóng góp" in defaults["video"]["error"]
    f = folder(env, "Đợt hỗn hợp")
    add_item(env, f["id"], "a.png", b"a")
    add_item(env, f["id"], "b.mp4", b"b", media="video")
    r = export(env, folder_ids=[f["id"]])
    assert (r.status_code, r.json()["error"]) == (422, "gdrive_default_broken")
    assert not [x for x in shared.files.values() if x["name"] == "Đợt hỗn hợp"]  # no empty subfolder left behind


def test_subfolders_are_made_by_the_jobs_and_found_again_on_retry(env, shared):
    f = folder(env, "Đợt mới")
    item = add_item(env, f["id"], "a.png", b"a" * 10)
    shared.chunk_faults = [500] * 4
    r = export(env, folder_ids=[f["id"]])
    job, = wait_jobs(env, [r.json()["jobs"][0]["id"]])
    assert job["status"] == "error"
    assert env.post(f"/api/jobs/{job['id']}/retry", headers=ORIGIN, json={}).status_code == 202
    job, = wait_jobs(env, [job["id"]])
    subs = [x for x in shared.files.values() if x["name"] == "Đợt mới"]
    assert job["status"] == "done" and len(subs) == 1 and landed(shared, subs[0]["id"]) == {"a.png": item["data"]}


def test_a_session_that_makes_no_progress_uses_up_the_retries(env, shared):
    shared.chunk_faults = ["stall"] * 6
    f = folder(env)
    item = add_item(env, f["id"], "a.png", b"a" * 10)
    job, = wait_jobs(env, [export(env, items=[item["id"]]).json()["jobs"][0]["id"]])
    assert (job["status"], job["error_code"]) == ("error", "gdrive_unavailable") and shared.puts == 4


def test_a_passing_error_on_the_first_status_query_is_retried(env, shared):
    shared.status_faults = [503]
    f = folder(env)
    item = add_item(env, f["id"], "a.png", b"a" * 10)
    job, = wait_jobs(env, [export(env, items=[item["id"]]).json()["jobs"][0]["id"]])
    assert job["status"] == "done", job["error"]


def test_one_chunk_in_memory_at_a_time_even_when_resuming():
    size, chunk = 24 * 1024 * 1024, gdrive.UPLOAD_CHUNK
    for held_at_start in (0, chunk):
        held = [held_at_start]
        final_md5 = hashlib.md5(bytes(size)).hexdigest()

        def transport(url, headers, watch=None, body=None, method=None):
            span = headers["Content-Range"]
            if span != f"bytes */{size}":
                start, end = (int(x) for x in span[6:].split("/")[0].split("-"))
                assert start == held[0] and len(body) == end - start + 1
                held[0] = end + 1
            if held[0] == size:
                return Resp(200, json.dumps({"id": "x" * 12, "size": str(size), "md5Checksum": final_md5}).encode())
            return Resp(308, b"", {"Range": f"bytes=0-{held[0] - 1}"} if held[0] else {})

        client = gdrive.Drive("fake-api-key-0123456789", transport)
        session = f"https://{gdrive.API_HOST}{gdrive.UPLOAD_PATH}?uploadType=resumable&upload_id=s"
        tracemalloc.start()
        try:
            with gdrive._Deadline(None) as guard:
                client._transfer(session, size, lambda a, b: bytes(b - a + 1), guard, None, None)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert peak < chunk * 1.25, (held_at_start, peak)


def test_two_threads_making_the_same_folder_get_one(shared, account):
    shared.add(IMAGES, "Ảnh mặc định", gdrive.FOLDER_MIME)
    gate = threading.Barrier(2)

    def slow(url, headers, watch=None, body=None, method=None):
        answer = shared(url, headers, watch, body, method)
        if body is None and method is None and "/files" in url:
            time.sleep(0.2)  # the answer is read now and arrives late: both look before either makes it
        return answer

    client = gdrive.Drive(gdrive.ServiceAccount.from_b64(account[2]), slow)
    client.drives()  # a token first: both threads then reach the listing together
    got = []

    def make():
        gate.wait()
        got.append(client.ensure_folder(IMAGES, DRIVE_A, "Cùng tên"))

    threads = [threading.Thread(target=make) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(got) == 2 and got[0] == got[1] and shared.created == 1


def nothing_sent_to(shared, drive):
    return not [x for x in shared.files.values() if x["drive"] == drive and x["mimeType"] != gdrive.FOLDER_MIME] \
        and not [s for s in shared.sessions.values() if s["drive"] == drive]


def test_a_folder_moved_to_another_drive_after_the_dialog_opened_is_refused(env, shared):
    shared.add("fold-chosen00001", "Đã chọn", gdrive.FOLDER_MIME)  # opened in drive A
    shared.files["fold-chosen00001"].update(drive=DRIVE_B, parent=DRIVE_B)  # moved before «Đưa …» was pressed
    f = folder(env)
    item = add_item(env, f["id"], "a.png", b"a" * 10)
    r = export(env, target_id="fold-chosen00001", drive_id=DRIVE_A, items=[item["id"]])
    assert (r.status_code, r.json()["error"]) == (409, "gdrive_target_changed")
    assert nothing_sent_to(shared, DRIVE_B)
    r = export(env, target_id="fold-chosen00001", items=[item["id"]])  # the drive it was chosen in is required
    assert r.status_code == 422


def test_a_subfolder_moved_to_another_drive_while_the_file_is_hashed_gets_nothing(env, shared, monkeypatch):
    shared.add("fold-dest000001", "Đích", gdrive.FOLDER_MIME)
    shared.add("fold-sub0000001", "Đợt", gdrive.FOLDER_MIME, parent="fold-dest000001")
    shared.add("file-same-name01", "a.png", "image/png", b"older", parent="fold-sub0000001")  # same name: S3 is hashed
    f = folder(env, "Đợt")
    add_item(env, f["id"], "a.png", b"newer" * 10)
    real = main.Storage.read_range

    def read_range(self, key, start, end):  # someone moves the subfolder to drive B while S3 is read
        shared.files["fold-sub0000001"].update(drive=DRIVE_B, parent=DRIVE_B)
        return real(self, key, start, end)

    monkeypatch.setattr(main.Storage, "read_range", read_range)
    r = export(env, target_id="fold-dest000001", drive_id=DRIVE_A, folder_ids=[f["id"]])
    assert r.status_code == 202, r.text
    job, = wait_jobs(env, [r.json()["jobs"][0]["id"]])
    assert (job["status"], job["error_code"]) == ("error", "gdrive_target_changed")
    assert nothing_sent_to(shared, DRIVE_B) and shared.puts == 0


def test_two_stored_files_with_the_same_name_and_bytes_land_once(env, shared):
    one, two = folder(env, "Một"), folder(env, "Hai")
    a = add_item(env, one["id"], "hinh.png", b"same" * 10)
    b = add_item(env, two["id"], "hinh.png", b"same" * 10)
    shared.chunk_faults = ["hold"]  # the first upload waits while the second one decides
    r = export(env, items=[a["id"], b["id"]])
    end = time.monotonic() + 5
    while not shared.sessions and time.monotonic() < end:
        time.sleep(0.02)
    time.sleep(1)  # time for the second job to open its own session, if it would
    shared.release.set()
    jobs = wait_jobs(env, [j["id"] for j in r.json()["jobs"]])
    assert sorted(j["status"] for j in jobs) == ["done", "done"]
    assert landed(shared, IMAGES) == {"hinh.png": b"same" * 10}
    assert "drive_exists" in [j["stage"] for j in jobs]  # the second one found the first one's copy


def test_a_file_renamed_in_the_app_after_a_failed_send_takes_its_new_name(env, shared):
    f = folder(env)
    item = add_item(env, f["id"], "cu.png", b"mine" * 10)
    shared.chunk_faults = [503] * 4  # the session is opened as «cu.png», then the send fails
    job, = wait_jobs(env, [export(env, items=[item["id"]]).json()["jobs"][0]["id"]])
    assert job["status"] == "error"
    assert env.post("/api/items/rename", headers=ORIGIN, json={"items": [{"id": item["id"], "name": "moi.png"}]}).status_code == 200
    shared.add("file-someone001", "cu.png", "image/png", b"someone else", parent=IMAGES)
    assert env.post(f"/api/jobs/{job['id']}/retry", headers=ORIGIN, json={}).status_code == 202
    job, = wait_jobs(env, [job["id"]])
    names = sorted(x["name"] for x in shared.files.values() if x["parent"] == IMAGES and x["mimeType"] != gdrive.FOLDER_MIME)
    assert job["status"] == "done" and names == ["cu.png", "moi.png"]
