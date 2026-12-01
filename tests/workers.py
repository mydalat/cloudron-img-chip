"""Process functions for tests that need real worker processes (importable from a spawned worker)."""

import time
from pathlib import Path

from app import processor


def timed(source: str, workdir: str, ext: str) -> processor.Result:
    """'hang' marker: never finish. 'once' marker: slow the first time only (removed when read)."""
    work = Path(workdir)
    if (work / "hang").exists():
        time.sleep(600)
    once = work / "once"
    if once.exists():
        once.unlink()
        time.sleep(3)
    else:
        time.sleep(0.2)
    final, thumb = work / f"clean.{ext}", work / "thumb.webp"
    final.write_bytes(b"clean")
    thumb.write_bytes(b"thumb")
    return processor.Result(str(final), str(thumb), ext, 5, 10, 10, [])
