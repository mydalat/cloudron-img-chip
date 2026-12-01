"""Uploads can carry a browser-side id; jobs of those ids can be looked up in any status."""

import io

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws
from PIL import Image

import app.main as main
from app.config import Resources
from app.db import Database
from tests.s3 import make_bucket, settings

ORIGIN = {"Origin": "https://img.example.test"}


def png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (10, 20, 30)).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def client(tmp_path):
    with mock_aws():
        make_bucket()
        with TestClient(main.create_app(settings(tmp_path), Resources(2048, 2, 1))) as c:
            c.fid = c.post("/api/folders", json={"name": "A"}, headers=ORIGIN).json()["id"]
            c.db = Database(settings(tmp_path).db_path)
            yield c


def test_upload_keeps_the_client_id_and_jobs_can_be_found_by_it(client):
    cid = "6f1c2a9e-1b2c-4d5e-8f90-aabbccddeeff"
    r = client.post(f"/api/folders/{client.fid}/uploads", data={"client_upload_id": cid}, files={"file": ("a.png", png(), "image/png")}, headers=ORIGIN)
    assert r.status_code == 202 and r.json()["client_upload_id"] == cid
    client.db.update_job(r.json()["id"], status="done")  # finished jobs are still found
    found = client.get("/api/jobs", params={"client_upload_id": f"{cid},other-id"}).json()["jobs"]
    assert [(j["id"], j["status"]) for j in found] == [(r.json()["id"], "done")]
    assert client.get("/api/jobs").json()["jobs"] == []  # the plain list still hides finished jobs


def test_the_client_id_is_optional(client):
    r = client.post(f"/api/folders/{client.fid}/uploads", files={"file": ("a.png", png(), "image/png")}, headers=ORIGIN)
    assert r.status_code == 202 and r.json()["client_upload_id"] is None


@pytest.mark.parametrize("bad", ["has space", "x" * 65, "ảnh"])
def test_a_malformed_client_id_is_refused(client, bad):
    r = client.post(f"/api/folders/{client.fid}/uploads", data={"client_upload_id": bad}, files={"file": ("a.png", png(), "image/png")}, headers=ORIGIN)
    assert (r.status_code, r.json()["error"]) == (422, "invalid")
    assert client.get("/api/jobs", params={"client_upload_id": "bad id"}).status_code == 422
