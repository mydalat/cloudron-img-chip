"""Upstream sample images, downloaded on demand by pinned commit and checked by SHA-256. Never committed here."""

from __future__ import annotations

import hashlib
import urllib.request
from pathlib import Path

UPSTREAM = "https://raw.githubusercontent.com/wiltodelta/remove-ai-watermarks"
COMMIT = "dcae6885dfdf1d91aa91905517bdad9248dd6609"  # tag v0.78.0
CACHE = Path(__file__).resolve().parent / ".cache"

SAMPLES = {
    "chatgpt-1.png": ("data/fixtures/provenance/chatgpt-1.png", "11509a36db9075dc4229fa6d4966b20290d5c55908d4b4293bc068a760880b97"),
    "gemini-example.png": ("data/fixtures/visible/gemini/example.png", "767bb3c6278a07d4a1d7f5e5608348e54cfe3a74b4c5beb1a9a07a39ca5e3ba9"),
}


def sample(name: str) -> Path:
    path, sha = SAMPLES[name]
    target = CACHE / name
    if not target.exists() or hashlib.sha256(target.read_bytes()).hexdigest() != sha:
        CACHE.mkdir(exist_ok=True)
        with urllib.request.urlopen(f"{UPSTREAM}/{COMMIT}/{path}", timeout=60) as resp:  # noqa: S310 - pinned https URL
            data = resp.read()
        if hashlib.sha256(data).hexdigest() != sha:
            raise RuntimeError(f"checksum mismatch for {name}")
        target.write_bytes(data)
    return target
