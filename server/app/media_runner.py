"""Bounded system FFmpeg subprocesses and local-file media inspection."""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import signal
from collections.abc import Callable
from fractions import Fraction
from pathlib import Path

FFMPEG = "/usr/bin/ffmpeg"
FFPROBE = "/usr/bin/ffprobe"
# No playlists, external references, capture devices or network protocols.
FORMATS = "mov,matroska,avi,asf,flv,mpeg,mpegts,aac,ac3,eac3,flac,mp3,ogg,wav,aiff,amr,caf,ape,m4v"
LOCAL = ["-protocol_whitelist", "file", "-format_whitelist", FORMATS]


class MediaError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


async def run(binary: str, args: list[str], progress: Callable[[float], None] | None = None) -> tuple[str, str]:
    """Consume both pipes while running; retain bounded diagnostics locally, never log them."""
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/setpriv", "--pdeathsig", "KILL", "/usr/bin/nice", "-n", "10", binary, *args,
        start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )

    async def read(pipe: asyncio.StreamReader, limit: int) -> bytes:
        tail = bytearray()
        while chunk := await pipe.read(32768):
            tail.extend(chunk)
            if len(tail) > limit:
                del tail[:-limit]
        return bytes(tail)

    async def stdout() -> bytes:
        if progress is None:
            return await read(proc.stdout, 2 * 1024 * 1024)
        last_frame = b""
        while line := await proc.stdout.readline():
            if line.startswith(b"frame="):
                last_frame = line
            if line.startswith(b"out_time_us="):
                value = line.partition(b"=")[2].strip()
                if value.isdigit():
                    progress(int(value) / 1_000_000)
        return last_frame

    tasks = [asyncio.create_task(stdout()), asyncio.create_task(read(proc.stderr, 256 * 1024))]
    try:
        data, log = await asyncio.shield(asyncio.gather(*tasks))
        if await proc.wait():
            raise MediaError("processing_failed", "Không đọc hoặc xử lý được tệp phương tiện.")
        return data.decode("utf-8", "replace"), log.decode("utf-8", "replace")
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), 1)
                except TimeoutError:
                    os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def ffargs(threads: int) -> list[str]:
    return ["-hide_banner", "-nostdin", "-y", "-xerror", "-filter_threads", str(threads),
            "-filter_complex_threads", str(threads)]


def input_file(path: Path, threads: int = 1) -> list[str]:
    return [*LOCAL, "-threads", str(threads), "-i", str(path)]


def number(value, default=0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def ratio(value, default=Fraction(0)) -> Fraction:
    try:
        return Fraction(str(value).replace(":", "/"))
    except (ZeroDivisionError, ValueError):
        return default


async def probe(path: Path, *, include_tags: bool = False) -> dict:
    """Expose only bounded facts required by the queue, encoder and quality checks."""
    try:
        metadata = ["-export_all", "1", "-export_xmp", "1"] if include_tags else []
        async with asyncio.timeout(15):
            raw, _ = await run(FFPROBE, ["-v", "error", *LOCAL, "-max_alloc", "134217728", "-max_streams", "16",
                "-probesize", "8388608", "-analyzeduration", "6000000", "-show_streams", "-show_format",
                "-show_chapters", "-of", "json", *metadata, str(path)])
        doc = json.loads(raw)
        streams = doc["streams"]
        fmt = doc["format"]
        video = next((s for s in streams if s["codec_type"] == "video" and not s["disposition"].get("attached_pic")), {})
        audio = next((s for s in streams if s["codec_type"] == "audio"), {})
        primary = video or audio
        for stream in streams:
            # Matroska commonly stores the presentation end as a stream tag.
            tagged = stream.get("tags", {}).get("DURATION", "")
            if not stream.get("duration") and re.fullmatch(r"\d+:\d{2}:\d{2}(?:\.\d+)?", tagged):
                hours, minutes, seconds = tagged.split(":")
                stream["duration"] = int(hours)*3600 + int(minutes)*60 + float(seconds) - number(stream.get("start_time"))
        duration = number(primary.get("duration")) or number(fmt.get("duration"))
        title = str(fmt.get("tags", {}).get("title", ""))[:256]
        # Job params are durable. Do not retain embedded GPS, author, comments or filesystem paths.
        fmt.pop("filename", None)
        if not include_tags:
            fmt.pop("tags", None)
            for stream in streams:
                stream.pop("tags", None)

        if not primary or duration <= 0:
            raise ValueError
        w, h = video.get("width", 0), video.get("height", 0)
        fps = ratio(video.get("avg_frame_rate")) or ratio(video.get("r_frame_rate"))
        if video and (not 0 < fps <= 240 or not 0 < w <= 8192 or not 0 < h <= 8192 or w*h > 4096*2304):
            raise ValueError
        side = video.get("side_data_list", [])
        rotation = next((int(d["rotation"]) % 360 for d in side if "rotation" in d), 0)
        if rotation not in (0, 90, 180, 270):
            raise ValueError
        dovi = next((d for d in side if "dovi" in d.get("side_data_type", "").lower()), None)
        hdr = video.get("color_transfer") in ("arib-std-b67", "smpte2084") or dovi is not None
        return {"media": "video" if video else "audio", "codec": primary["codec_name"], "duration": duration,
                "width": h if rotation % 180 else w, "height": w if rotation % 180 else h,
                "rotation": rotation, "fps": str(fps), "hdr": hdr, "dovi": dovi, "video": video, "audio": audio,
                "streams": streams, "format": fmt, "chapters": doc.get("chapters", []) if include_tags else [], "title": title}
    except (MediaError, ValueError, KeyError, TypeError, TimeoutError) as exc:
        raise MediaError("unsupported_media", "Không nhận diện được tệp hoặc thông số vượt giới hạn xử lý.") from exc
