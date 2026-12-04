"""Durable migration and cleanup contracts for media jobs with two outputs."""
import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from moto import mock_aws

from app.db import MIGRATIONS, Database, now
from app.events import Broker
from app.jobqueue import JobQueue
from app.media_processor import probe
from app.storage import Storage
from tests.s3 import all_versions, make_bucket, settings
from tests.test_media_api import clips  # noqa: F401 - real, generated source files


def test_migration_keeps_v3_rows_and_produces_restorable_wal_backup(tmp_path):
    db = Database(tmp_path / "app.db")
    with db.connect() as old:
        old.execute("PRAGMA journal_mode=WAL")
        for version, script in enumerate(MIGRATIONS[:3], start=1):
            old.executescript(script)
            old.execute(f"PRAGMA user_version={version}")
        old.execute("INSERT INTO folders VALUES ('f_1','Ảnh','ảnh','happy','today')")
        old.execute("INSERT INTO items VALUES ('i_1','f_1','mẫu.png','key','thumb',5,1,2,'[\"C2PA\"]','today')")
        old.execute("""INSERT INTO jobs (id,folder_id,name,size,megapixels,weight,ext,status,created_at)
                       VALUES ('j_1','f_1','cũ.png',5,1,1,'png','queued','today')""")
        db.migrate()
        backup = db.path.with_suffix(".v3.backup")
        with sqlite3.connect(backup) as saved:
            assert saved.execute("PRAGMA user_version").fetchone() == (3,)
            assert saved.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert saved.execute("SELECT s3_key, signals FROM items").fetchone() == ("key", '["C2PA"]')
            assert saved.execute("SELECT id,status FROM jobs").fetchone() == ("j_1", "queued")
    snapshot = backup.read_bytes()
    db.migrate()
    assert backup.read_bytes() == snapshot
    assert db.get_job("j_1")["kind"] == "clean"
    item, = db.list_items("f_1")
    assert (item["media"], item["width"], item["height"], item["signals"]) == ("image", 1, 2, ["C2PA"])


@pytest.mark.parametrize("fault", ["s3_second_result", "db_second_insert"])
@mock_aws
def test_two_output_failure_rolls_back_both_items_objects_and_job_scratch(tmp_path, clips, monkeypatch, fault):
    make_bucket()
    s = settings(tmp_path)
    db = Database(s.db_path)
    db.migrate()
    music = db.music_folder("music")
    video_folder = db.create_folder("Clips", "happy")
    storage = Storage(s)
    track_id = "i_track"
    track_key = storage.image_key(music["id"], track_id, "m4a")
    song, video = clips
    track = tmp_path / "library.m4a"
    track.write_bytes(song)
    storage.put_file(track, track_key, "audio/mp4", "track.m4a", "music")
    existing = {"id": track_id, "folder_id": music["id"], "media": "audio", "name": "track.m4a",
                "s3_key": track_key, "thumb_key": "unrelated", "size": len(song), "width": 0, "height": 0,
                "duration": 2.0, "codec": "aac", "signals": {}, "created_at": now()}
    db.insert_item(existing)
    failed_writes = []
    if fault == "s3_second_result":
        normal_put = storage.put_file

        def fail_audio(path, key, *args):
            if key.endswith(".m4a"):
                failed_writes.append(key)
                raise OSError("injected write failure")
            return normal_put(path, key, *args)

        monkeypatch.setattr(storage, "put_file", fail_audio)
    else:
        with db.connect() as conn:
            conn.execute("""CREATE TRIGGER fail_audio BEFORE INSERT ON items WHEN NEW.source='video'
                            BEGIN SELECT RAISE(ABORT,'injected second insert failure'); END""")

    async def run():
        queue = JobQueue(db, Broker(), s.tmp_dir, 1, lambda: storage, lambda: ThreadPoolExecutor(1),
                         upload_delays=(), settings=s)
        jid = "j_video"
        work = queue.job_dir(jid)
        work.mkdir(parents=True)
        source = work / "source.mp4"
        source.write_bytes(video)
        try:
            job = {"id": jid, "folder_id": video_folder["id"], "kind": "video", "ext": "mp4",
                   "weight": 1, "name": "clip.mp4", "size": len(video), "megapixels": 0.1, "created_at": now(),
                   "params": {"info": await probe(source), "music_item_id": track_id, "music_start_s": 0,
                              "source": "upload"}}
            await queue.submit(job)
            await asyncio.wait_for(queue.running[jid], 40)
            row = db.get_job(jid)
            assert row["status"] == "error" and row["item_id"] is None
            if fault == "s3_second_result":
                assert failed_writes and row["error_code"] == "upload"
            else:
                assert row["error_code"] == "IntegrityError"
            assert not db.pending_uploads()
            assert queue.busy == 0 and not work.exists()
        finally:
            await queue.close()

    asyncio.run(run())
    assert db.list_items(video_folder["id"]) == []
    assert [i["id"] for i in db.list_items(music["id"])] == [track_id]
    assert all_versions() == [track_key]


@pytest.mark.parametrize("parent_error", ["music_link_unavailable", "no_audio"])
def test_dependency_retains_raw_only_when_fetch_failed_and_expires_it(tmp_path, parent_error):
    s = settings(tmp_path, retry_keep_min=0.002)
    db = Database(s.db_path)
    db.migrate()
    target = db.create_folder("Clips", "happy")
    music = db.music_folder("music")
    common = {"size": 5, "weight": 1, "ext": "media", "megapixels": 0, "created_at": now()}
    parent = {**common, "id": "j_parent", "folder_id": music["id"], "name": "link", "kind": "extract"}
    db.insert_job(parent)
    db.update_job(parent["id"], status="error", error_code=parent_error, error="Nguồn nhạc lỗi")

    async def run():
        queue = JobQueue(db, Broker(), s.tmp_dir, 1, lambda: None, lambda: ThreadPoolExecutor(1), settings=s)
        child = {**common, "id": "j_child", "folder_id": target["id"], "kind": "video", "name": "clip.mp4",
                 "depends_on": parent["id"], "params": {"link_dependency": True}}
        work = queue.job_dir(child["id"])
        work.mkdir(parents=True)
        source = work / "source.media"
        source.write_bytes(b"video")
        try:
            result = await queue.submit(child)
            assert result["status"] == "error" and result["error_code"] == parent_error
            if parent_error == "music_link_unavailable":
                assert result["retry_until"] and source.is_file()
                async with asyncio.timeout(3):
                    while work.exists():
                        await asyncio.sleep(0.03)
            assert db.get_job(child["id"])["retry_until"] is None and not work.exists()
            assert queue.busy == 0
        finally:
            await queue.close()

    asyncio.run(run())
