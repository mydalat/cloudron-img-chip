"""Runs the real library (MI-GAN, metadata strip) in a spawned worker, as production does."""

import shutil
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

from app import processor
from tests.fixtures import sample


def run(name: str, tmp_path: Path) -> processor.Result:
    work = tmp_path / "job"
    work.mkdir()
    src = work / "source.png"
    shutil.copyfile(sample(name), src)
    with ProcessPoolExecutor(1, mp_context=get_context("spawn"), initializer=processor.init_worker, initargs=(2,)) as ex:
        return ex.submit(processor.process, str(src), str(work), "png").result(timeout=300)


def identify_clean(path: str) -> bool:
    from remove_ai_watermarks.metadata import get_ai_metadata, iptc_ai_system

    return not get_ai_metadata(Path(path)) and iptc_ai_system(Path(path)) is None


def test_chatgpt_c2pa_is_removed(tmp_path):
    r = run("chatgpt-1.png", tmp_path)
    assert r.signals == ["C2PA"]
    assert identify_clean(r.path)
    assert (r.width, r.height, r.ext) == (1024, 1536, "png")
    assert Path(r.thumb).stat().st_size > 0


def test_gemini_sparkle_is_cleaned(tmp_path):
    r = run("gemini-example.png", tmp_path)
    assert "Google Gemini visible watermark (sparkle)" in r.signals
    assert identify_clean(r.path)
    from PIL import Image

    with Image.open(r.thumb) as t:
        assert max(t.size) == processor.THUMB_PX and t.format == "WEBP"


def test_gemini_status_is_cleaned(tmp_path):
    import remove_ai_watermarks as raiw

    report = raiw.remove_visible_detailed(sample("gemini-example.png"), tmp_path / "o.png", backend="migan")
    assert report.status == "cleaned"
