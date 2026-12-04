"""Exercise the browser's media API with generated sources, real FFmpeg, and moto."""
import asyncio
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from app import media_processor, music_links
from app.db import Database
from tests.s3 import all_versions
from tests.test_api import ORIGIN, client, folder, png  # noqa: F401 - shared fixture


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    work = tmp_path_factory.mktemp("media-api-fixtures")
    sound = work / "song.m4a"
    video = work / "source.mp4"
    common = ["/usr/bin/ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    subprocess.run(common + ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
                             "-c:a", "aac", str(sound)], check=True, timeout=15)
    subprocess.run(common + ["-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25:duration=2",
                             "-f", "lavfi", "-i", "sine=frequency=860:sample_rate=48000:duration=2",
                             "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
                             "-c:a", "aac", "-metadata", "title=Original voice", str(video)], check=True, timeout=15)
    return sound.read_bytes(), video.read_bytes()


def submit(client, fid, file, **params):
    return client.post(f"/api/folders/{fid}/uploads?media=1", files={"file": file}, data=params, headers=ORIGIN)


def accepted(response):
    assert response.status_code == 202, response.text
    return response.json()["id"]


def wait_job(client, job_id, status="done"):
    db = Database(client.settings.db_path)
    end = time.monotonic() + 35
    while time.monotonic() < end:
        job = db.get_job(job_id)
        if job and job["status"] in {"done", "error"}:
            assert job["status"] == status, (job["error_code"], job["error"])
            return job
        time.sleep(0.04)
    pytest.fail(f"Job {job_id} did not reach {status}")


def library(client):
    response = client.get("/api/music")
    assert response.status_code == 200, response.text
    return response.json()


def import_song(client, data):
    job_id = accepted(submit(client, library(client)["folder_id"], ("track.m4a", data, "audio/mp4")))
    return wait_job(client, job_id)["item_id"]


@pytest.mark.parametrize("in_music", [False, True])
def test_render_saves_video_and_its_original_sound_only_once(client, clips, in_music):
    song, video = clips
    music_id = import_song(client, song)
    fid = library(client)["folder_id"] if in_music else folder(client, "Clips")["id"]
    file = ("clip.mp4", video, "video/mp4")
    params = {"music_item_id": music_id, "client_upload_id": "render-replay"}
    jid = accepted(submit(client, fid, file, **params))
    assert accepted(submit(client, fid, file, **params)) == jid
    job = wait_job(client, jid)
    assert job["progress"] == 100
    assert accepted(submit(client, fid, file, **params)) == jid

    items = client.get(f"/api/folders/{fid}/items").json()["items"]
    assert len(items) == (3 if in_music else 1)
    rendered, = [item for item in items if item["media"] == "video"]
    assert rendered["id"] == job["item_id"] and rendered["name"] == "clip.mp4"
    tracks = library(client)["items"]
    assert {i["source"] for i in tracks} == {"upload", "video"} and len(tracks) == 2
    assert all(i["media"] == "audio" for i in tracks)
    keys = all_versions()
    assert len(keys) == 6 and sum(k.endswith(".mp4") for k in keys) == 1
    for item in [rendered, *tracks]:
        inline = client.get(item["media_url"], follow_redirects=False)
        assert inline.status_code == 302 and "no-store" in inline.headers["cache-control"]
        query = parse_qs(urlsplit(inline.headers["location"]).query)
        assert query["response-content-disposition"][0].startswith("inline")
    assert list(client.settings.tmp_dir.iterdir()) == []


def test_folder_routing_inspects_content(client, clips):
    song, _ = clips
    music = library(client)["folder_id"]
    normal = folder(client, "Clips")["id"]
    cases = [
        (music, ("wrong.mp4", png(), "video/mp4"), "music_folder_audio_only"),
        (normal, ("wrong.png", song, "image/png"), "audio_needs_music_folder"),
    ]
    for fid, file, code in cases:
        response = submit(client, fid, file)
        assert response.status_code in {400, 415, 422} and response.json()["error"] == code
    assert all_versions() == [] and list(client.settings.tmp_dir.iterdir()) == []


def test_failed_link_retry_reuses_source_and_blocks_deletion_of_selected_music(client, clips, monkeypatch):
    song, video = clips
    fid = folder(client, "Clips")["id"]
    music_id = import_song(client, song)
    downloaded = []

    async def unavailable(url, work):
        downloaded.append(True)
        raise music_links.LinkError()

    monkeypatch.setattr(music_links, "download", unavailable)
    file = ("clip.mp4", video, "video/mp4")
    jid = accepted(submit(client, fid, file, music_url="https://" + "fb.watch/sample/",
                          music_note="Đã duyệt", client_upload_id="retry-video"))
    failed = wait_job(client, jid, "error")
    assert failed["error_code"] == "music_link_unavailable" and failed["retry_until"] > time.time()
    scratch = client.settings.tmp_dir / jid
    assert any(path.read_bytes() == video for path in scratch.iterdir() if path.is_file())
    assert downloaded == [True]
    assert len(all_versions()) == 2

    original = media_processor.render
    running, release = threading.Event(), threading.Event()

    async def gate(*args, **kwargs):
        running.set()
        assert await asyncio.to_thread(release.wait, 10)
        return await original(*args, **kwargs)

    monkeypatch.setattr(media_processor, "render", gate)
    try:
        response = client.post(f"/api/jobs/{jid}/retry", json={"music_item_id": music_id}, headers=ORIGIN)
        assert accepted(response) == jid
        assert running.wait(5)
        assert client.post("/api/items/delete", json={"ids": [music_id]}, headers=ORIGIN).status_code == 409
        second = client.post(f"/api/jobs/{jid}/retry", json={"music_item_id": music_id}, headers=ORIGIN)
        assert second.status_code in {409, 422}
    finally:
        release.set()
    assert wait_job(client, jid)["client_upload_id"] == "retry-video"
    assert not scratch.exists() and len(all_versions()) == 6 and downloaded == [True]


def test_approved_link_only_downloads_once_and_keeps_provenance_out_of_jobs(client, clips, monkeypatch):
    song, _ = clips
    calls = []

    async def supply(url, work):
        calls.append(url)
        path = work / "anonymous-source"
        path.write_bytes(song)
        return path, "Bài đã duyệt"

    monkeypatch.setattr(music_links, "download", supply)
    source = "https://" + "www.facebook.com/watch/?v=123"
    body = {"url": source + "&tracking=discard", "note": "Ghi chú riêng", "client_upload_id": "link-replay"}
    assert client.post("/api/music/from-url", json=body).status_code == 403
    invalid = client.post("/api/music/from-url", json={**body, "note": "  "}, headers=ORIGIN)
    assert invalid.status_code == 422 and not calls

    jid = accepted(client.post("/api/music/from-url", json=body, headers=ORIGIN))
    assert accepted(client.post("/api/music/from-url", json=body, headers=ORIGIN)) == jid
    wait_job(client, jid)
    changed = client.post("/api/music/from-url", json={**body, "note": "khác"}, headers=ORIGIN)
    assert changed.status_code == 409 and changed.json()["error"] == "operation_conflict"
    track, = library(client)["items"]
    assert (track["source"], track["source_url"], track["source_note"]) == ("facebook", source, body["note"])
    assert track["name"] == "Bài đã duyệt.m4a"
    snapshot = client.get("/api/jobs", params={"client_upload_id": body["client_upload_id"]})
    assert source not in snapshot.text and body["note"] not in snapshot.text
    assert calls == [source] and len(all_versions()) == 2 and not list(client.settings.tmp_dir.iterdir())


@pytest.mark.parametrize("in_music", [False, True])
def test_no_selected_music_extracts_one_track_without_a_video(client, clips, in_music):
    _, video = clips
    old_music = library(client)["folder_id"]
    assert client.delete(f"/api/folders/{old_music}", headers=ORIGIN).status_code == 204
    # A regular-folder upload itself must recreate a deleted library.
    fid = library(client)["folder_id"] if in_music else folder(client, "Clips")["id"]
    file = ("wrong.jpg", video, "image/jpeg")
    cid = "extract-replay"
    job = wait_job(client, accepted(submit(client, fid, file, client_upload_id=cid)))
    assert job["kind"] == "extract" and job["folder_id"] == fid
    assert accepted(submit(client, fid, file, client_upload_id=cid)) == job["id"]

    catalog = library(client)
    assert catalog["folder_id"] != old_music
    track, = catalog["items"]
    assert track["id"] == job["item_id"] and track["media"] == "audio" and track["source"] == "video"
    assert track["name"] == "Original voice.m4a"
    visible = client.get(f"/api/folders/{fid}/items").json()["items"]
    assert [item["id"] for item in visible] == ([track["id"]] if in_music else [])
    keys = all_versions()
    assert len(keys) == 2 and all(k.endswith((".m4a", ".thumb.webp")) for k in keys)
    assert not list(client.settings.tmp_dir.iterdir())
    if not in_music:
        assert client.delete(f"/api/folders/{fid}", headers=ORIGIN).status_code == 204
        assert [i["id"] for i in library(client)["items"]] == [track["id"]]
    assert client.post("/api/items/delete", json={"ids": [track["id"]]}, headers=ORIGIN).status_code == 200
    assert not all_versions()


def test_no_selected_music_on_silent_video_fails_before_upload(client, tmp_path):
    video = tmp_path / "silent.mp4"
    subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=160x120:rate=10:duration=1", "-c:v", "libx264", "-threads", "1",
                    str(video)], check=True, timeout=15)
    for fid in [folder(client)["id"], library(client)["folder_id"]]:
        response = submit(client, fid, ("silent.mp4", video.read_bytes(), "video/mp4"))
        assert response.status_code == 422 and response.json()["error"] == "no_audio"
    assert not all_versions() and not list(client.settings.tmp_dir.iterdir())


def test_extract_outside_library_holds_origin_and_music_folders(client, clips, monkeypatch):
    _, video = clips
    normal = folder(client, "Clips")["id"]
    music = library(client)["folder_id"]
    started, release = threading.Event(), threading.Event()
    original = media_processor.render

    async def gate(*args, **kwargs):
        started.set()
        assert await asyncio.to_thread(release.wait, 10)
        return await original(*args, **kwargs)

    monkeypatch.setattr(media_processor, "render", gate)
    try:
        jid = accepted(submit(client, normal, ("voice.mp4", video, "video/mp4")))
        assert started.wait(5)
        for fid in (music, normal):
            response = client.delete(f"/api/folders/{fid}", headers=ORIGIN)
            assert response.status_code == 409 and response.json()["error"] == "folder_busy"
    finally:
        release.set()
    wait_job(client, jid)
    assert client.delete(f"/api/folders/{normal}", headers=ORIGIN).status_code == 204
    assert library(client)["folder_id"] == music


@pytest.mark.parametrize("source", ["attachment", "link"])
def test_new_music_source_builds_one_parent_for_replayed_mix_in_library(client, clips, monkeypatch, source):
    song, video = clips
    fid = library(client)["folder_id"]
    files = {"file": ("clip.mp4", video, "video/mp4")}
    params = {"client_upload_id": "library-mix"}
    calls = []

    async def supply(url, work):
        calls.append(url)
        path = work / "fetched"
        path.write_bytes(song)
        return path, "Example audio"

    if source == "attachment":
        files["music_file"] = ("selection.m4a", song, "audio/mp4")
    else:
        monkeypatch.setattr(music_links, "download", supply)
        params.update(music_url="https://" + "vm.tiktok.com/sample/", music_note="Đã duyệt")
    url = f"/api/folders/{fid}/uploads?media=1"
    jid = accepted(client.post(url, files=files, data=params, headers=ORIGIN))
    assert accepted(client.post(url, files=files, data=params, headers=ORIGIN)) == jid
    assert wait_job(client, jid)["kind"] == "video"

    tracks = library(client)["items"]
    assert len(tracks) == 2 and {i["source"] for i in tracks} == {"video", "upload" if source == "attachment" else "tiktok"}
    all_items = client.get(f"/api/folders/{fid}/items").json()["items"]
    assert len(all_items) == 3 and sum(i["media"] == "video" for i in all_items) == 1
    assert len(all_versions()) == 6 and not list(client.settings.tmp_dir.iterdir())
    assert len(calls) == (0 if source == "attachment" else 1)
