"""Measure wall time and peak RSS of one image job, to tune BASE_MB and SLOT_MB.

Each image runs in a fresh process, the way a worker does. Run inside the app (Cloudron web terminal):
    cd /app/code/server && /app/code/venv/bin/python -m tools.bench /path/a.png /path/b.jpg
"""

from __future__ import annotations

import resource
import shutil
import sys
import tempfile
import time
from multiprocessing import get_context
from pathlib import Path


def _one(src: str, work: str, ext: str, q) -> None:  # noqa: ANN001
    from app import processor

    processor.init_worker(1)
    t = time.monotonic()
    r = processor.process(src, work, ext)
    q.put((time.monotonic() - t, r.signals, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024))


def main(paths: list[str]) -> None:
    ctx = get_context("spawn")
    print(f"{'image':40} {'MP':>5} {'seconds':>8} {'peak MB':>8}  signals")
    for p in paths:
        src = Path(p)
        from PIL import Image

        with Image.open(src) as img:
            mp = img.width * img.height / 1e6
        with tempfile.TemporaryDirectory() as work:
            ext = src.suffix.lstrip(".").lower()
            copy = Path(work) / f"source.{ext}"
            shutil.copyfile(src, copy)
            q = ctx.Queue()
            proc = ctx.Process(target=_one, args=(str(copy), work, ext, q))
            proc.start()
            proc.join()
            if proc.exitcode != 0:
                print(f"{src.name[:40]:40} {mp:5.1f} failed (exit {proc.exitcode})")
                continue
            secs, signals, peak = q.get()
            print(f"{src.name[:40]:40} {mp:5.1f} {secs:8.1f} {peak:8d}  {', '.join(signals) or '-'}")


if __name__ == "__main__":
    main(sys.argv[1:])
