"""Uploads are refused before the body is read, and a body over the limit stops as soon as it passes it."""

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

import app.main as main
from app.config import Resources
from tests.s3 import make_bucket, settings

ORIGIN = (b"origin", b"https://img.example.test")
CTYPE = (b"content-type", b"multipart/form-data; boundary=xyz")
CHUNK = 64 * 1024


@pytest.fixture
def client(tmp_path):
    with mock_aws():
        make_bucket()
        app = main.create_app(settings(tmp_path, max_upload_mb=1), Resources(2048, 2, 1))
        with TestClient(app) as c:
            c.fid = c.post("/api/folders", json={"name": "A"}, headers={"Origin": "https://img.example.test"}).json()["id"]
            c.tmp = tmp_path / "scratch"
            yield c


def post(client, headers, body_chunks=200):
    """Call the app at ASGI level; return (status, number of body chunks it read)."""
    reads = []
    sent = []
    head = b"--xyz\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.png\"\r\n\r\n"

    async def receive():
        reads.append(1)
        if len(reads) > body_chunks:
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.request", "body": head if len(reads) == 1 else b"x" * CHUNK, "more_body": True}

    async def send(message):
        sent.append(message)

    path = f"/api/folders/{client.fid}/uploads"
    scope = {"type": "http", "method": "POST", "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": headers, "http_version": "1.1", "scheme": "http", "server": ("test", 80),
             "client": ("test", 1), "root_path": "", "app": client.app}
    client.portal.call(client.app, scope, receive, send)
    return next(m["status"] for m in sent if m["type"] == "http.response.start"), len(reads)


def test_missing_origin_reads_nothing(client):
    assert post(client, [CTYPE]) == (403, 0)


def test_declared_size_over_limit_reads_nothing(client):
    assert post(client, [ORIGIN, CTYPE, (b"content-length", str(50 * 1024 * 1024).encode())]) == (413, 0)


def test_full_disk_reads_nothing(client, monkeypatch):
    monkeypatch.setattr(main, "disk_free_gb", lambda _: 0.1)
    assert post(client, [ORIGIN, CTYPE]) == (507, 0)


def test_undeclared_size_stops_right_after_the_limit(client):
    status, reads = post(client, [ORIGIN, CTYPE])
    assert status == 413
    assert reads <= (1024 * 1024) // CHUNK + 2  # 1 MB limit: stops within one chunk of it, not after 200 chunks
    assert list(client.tmp.iterdir()) == []
