"""img.chip HTTP app. This skeleton serves the health and status endpoints and the built web UI."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

VERSION = "0.1.0"
WEB_DIR = Path(os.environ.get("WEB_DIR", "/app/code/web"))

app = FastAPI(title="img.chip", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None)


def s3_configured() -> bool:
    """True when every S3 setting is present. Values are never returned or logged."""
    names = ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY")
    return all(os.environ.get(n, "").strip() for n in names)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/status")
def status() -> dict[str, object]:
    return {"version": VERSION, "s3_configured": s3_configured()}


if WEB_DIR.is_dir():
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
