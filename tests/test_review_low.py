"""Cheap low-severity fixes from the package review."""

import io

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws
from PIL import Image

import app.main as main
from app import processor
from app.config import Resources, Settings
from tests.s3 import make_bucket, settings

ORIGIN = {"Origin": "https://img.example.test"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html><title>t</title>")
    monkeypatch.setenv("WEB_DIR", str(web))
    with mock_aws():
        make_bucket()
        with TestClient(main.create_app(settings(tmp_path), Resources(2048, 2, 1))) as c:
            yield c


def test_index_is_never_cached(client):
    for path in ("/", "/index.html"):
        assert client.get(path).headers["cache-control"] == "no-cache"


def test_batch_size_is_limited(client):
    r = client.post("/api/items/delete", json={"ids": [f"i_{n}" for n in range(501)]}, headers=ORIGIN)
    assert (r.status_code, r.json()["error"]) == (422, "invalid")


def test_bad_number_in_env_falls_back_to_default(monkeypatch, caplog):
    monkeypatch.setenv("MAX_UPLOAD_MB", "30MB")
    monkeypatch.setenv("SLOTS", "hai")
    s = Settings.from_env()
    assert (s.max_upload_mb, s.slots_override) == (30, None)
    assert "MAX_UPLOAD_MB" in caplog.text and "30MB" not in caplog.text


@pytest.mark.parametrize("raw", ["0", "-5", "nan", "inf"])
def test_non_positive_or_non_finite_numbers_fall_back(monkeypatch, raw):
    monkeypatch.setenv("JOB_TIMEOUT_S", raw)
    monkeypatch.setenv("MAX_UPLOAD_MB", raw if raw != "nan" else "0")
    s = Settings.from_env()
    assert (s.job_timeout_s, s.max_upload_mb) == (300.0, 30)


def test_thumbnail_follows_exif_orientation(tmp_path):
    work = tmp_path / "job"
    work.mkdir()
    src = work / "source.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90°: stored landscape, viewed portrait
    Image.new("RGB", (640, 480), (90, 140, 200)).save(src, "JPEG", exif=exif.tobytes())
    r = processor.process(str(src), str(work), "jpg")
    assert (r.width, r.height) == (480, 640)
    with Image.open(r.thumb) as t:
        assert t.height > t.width
