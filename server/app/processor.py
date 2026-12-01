"""Image processing, run in a worker process.

remove_visible_detailed (MI-GAN) removes registered visible marks, then strip_and_verify removes AI metadata and re-scans
the result; a surviving marker fails the job. remove_all is not used: without a GPU it exits with an error.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

THUMB_PX = 480
OUTPUT_EXTS = {"png", "jpg", "jpeg", "webp"}


class ProcessingError(Exception):
    """A failure the user can act on; the message is shown as is (Vietnamese)."""


@dataclass(frozen=True)
class Result:
    path: str
    thumb: str
    ext: str
    size: int
    width: int
    height: int
    signals: list[str]


def init_worker(threads: int) -> None:
    """Worker initializer: thread counts must be set before onnxruntime and OpenCV load."""
    for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[var] = str(threads)
    import cv2

    cv2.setNumThreads(threads)


def output_ext(source_ext: str) -> str:
    """Formats the library writes back as they came; HEIC and AVIF results are written as PNG."""
    return source_ext if source_ext in OUTPUT_EXTS else "png"


def metadata_signals(path: Path) -> list[str]:
    """Group the library's AI metadata findings into the labels the interface shows."""
    from remove_ai_watermarks.metadata import get_ai_metadata, iptc_ai_system

    found = get_ai_metadata(path)
    keys = {k.lower() for k in found}
    c2pa = any(k.startswith(("c2pa", "soft_binding", "synthid")) or k in {"claim_generator", "ai_tool", "issuer", "source_type", "actions"} for k in keys)
    iptc = iptc_ai_system(path) is not None or any("iptc" in k or "digitalsourcetype" in k for k in keys)
    other = {k for k in keys if not (k.startswith(("c2pa", "soft_binding", "synthid", "audio")) or "iptc" in k or "digitalsourcetype" in k)}
    other -= {"claim_generator", "ai_tool", "issuer", "source_type", "actions"}
    signals = []
    if c2pa:
        signals.append("C2PA")
    if other:
        signals.append("EXIF/XMP")
    if iptc:
        signals.append("IPTC")
    return signals


def process(source: str, workdir: str, source_ext: str) -> Result:
    import remove_ai_watermarks as raiw
    from PIL import Image
    from remove_ai_watermarks.metadata import strip_and_verify

    src, work = Path(source), Path(workdir)
    ext = output_ext(source_ext)
    mid, final, thumb = work / f"mid.{ext}", work / f"clean.{ext}", work / "thumb.webp"

    signals = metadata_signals(src)
    report = raiw.remove_visible_detailed(src, mid, backend="migan")
    if not mid.exists():
        shutil.copyfile(src, mid)
    _, surviving = strip_and_verify(mid, final)
    if surviving:
        raise ProcessingError("Ảnh vẫn còn metadata AI sau khi gỡ, chưa lưu.")
    signals += [label for label in report.labels if label not in signals]
    mid.unlink(missing_ok=True)

    with Image.open(final) as img:
        width, height = img.size
        img.thumbnail((THUMB_PX, THUMB_PX))
        img.convert("RGBA" if "A" in img.getbands() else "RGB").save(thumb, "WEBP", quality=80, method=4)
    return Result(str(final), str(thumb), ext, final.stat().st_size, width, height, signals)
