"""Extract reusable audio and replace a video's soundtrack with a selected piece of music."""
from __future__ import annotations

import asyncio
import json
import math
import re
import subprocess
from functools import cache
from pathlib import Path

from . import media_quality as quality
from .media_runner import FFMPEG, MediaError, ffargs, input_file, number, probe, ratio, run

MUX = ["-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1",
       "-fflags", "+bitexact", "-movflags", "+faststart"]
PROGRESS = ["-progress", "pipe:1", "-nostats"]


@cache
def _resampler() -> str:
    # Both supported paths keep the output at 48 kHz. Check the installed system build only once.
    version = subprocess.check_output([FFMPEG, "-version"], timeout=3)
    return "aresample=48000:resampler=soxr" if b"--enable-libsoxr" in version else "aresample=48000"


# The Meta Reel standard for every video with replacement music: H.264 High 4.2, 30 fps constant, closed 2 s GOP, AAC 48 kHz.
REEL_FPS = 30
REEL_AUDIO_BITRATE = "192k"
# H.264 level 4.2 allows 8704 macroblocks per frame and no side longer than sqrt(8 * 8704) macroblocks.
MAX_MACROBLOCKS, MAX_SIDE_MACROBLOCKS = 8704, 263
REEL_LONG_SIDE = 1920


def _fits_level(width: int, height: int) -> bool:
    mw, mh = -(-width // 16), -(-height // 16)
    return mw * mh <= MAX_MACROBLOCKS and max(mw, mh) <= MAX_SIDE_MACROBLOCKS


def reel_size(width: int, height: int) -> tuple[int, int]:
    """The source display size when level 4.2 allows it. Otherwise the largest even size with the same aspect ratio,
    the long side at most 1920 (4K becomes 1920x1080): never enlarged, never cropped."""
    if _fits_level(width, height):
        return width, height
    scale = min(1, REEL_LONG_SIDE / max(width, height))
    while True:
        size = (max(2, 2 * round(width * scale / 2)), max(2, 2 * round(height * scale / 2)))
        if _fits_level(*size):
            return size
        scale *= .995


def _invalid(message):
    return MediaError("unsupported_media", message)


def _color(info):
    if info["hdr"]:
        if info["video"].get("color_transfer") not in ("arib-std-b67", "smpte2084"):
            raise _invalid("Thiếu thông tin để chuyển đúng màu Dolby Vision.")
        if info.get("dovi") and info["dovi"].get("dv_profile") == 5:
            raise _invalid("Chưa thể chuyển đúng màu video Dolby Vision này.")
        return ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
                "zscale=t=bt709:m=bt709:r=tv,format=yuv420p,"
                "sidedata=delete:type=MASTERING_DISPLAY_METADATA,sidedata=delete:type=CONTENT_LIGHT_LEVEL,"
                "sidedata=delete:type=DYNAMIC_HDR_PLUS")
    v = info["video"]
    # The SDR fallback for untagged SD YUV is BT.601, for HD it is BT.709.
    default = "smpte170m" if v["height"] <= 576 else "bt709"
    controls = ["all=bt709", "range=tv", "format=yuv420p"]
    for field, option in (("color_space", "ispace"), ("color_primaries", "iprimaries"), ("color_transfer", "itrc")):
        if v.get(field) in (None, "unknown", "reserved", "unspecified"):
            controls.append(f"{option}={default}")
    return "colorspace=" + ":".join(controls)


def _part(progress, stage, low, high, duration):
    progress(stage, low)
    last = low

    def tick(seconds):
        nonlocal last
        pct = min(high, low + int((high-low)*max(0, seconds)/duration))
        if pct > last:
            progress(stage, pct)
            last = pct
    return tick


def _result(path, thumb, info, signals):
    return {"path": str(path), "thumb": str(thumb), "ext": path.suffix[1:], "media": info["media"],
            "codec": info["codec"], "duration": info["duration"], "size": path.stat().st_size,
            "width": info["width"], "height": info["height"], "signals": signals}


async def _extract(source, work, info, settings, threads, progress, low, high):
    a = info["audio"]
    if not a:
        raise MediaError("no_audio", "Video không có tiếng để tách.")
    duration = number(a.get("duration")) or info["duration"]
    if duration > settings.max_audio_s:
        raise MediaError("audio_too_long", "Tiếng nguồn vượt thời lượng cho phép.")
    output, thumb = work / "extract.m4a", work / "wave.webp"
    copied = a["codec_name"] == "aac"
    codec = ["-c:a", "copy"] if copied else ["-c:a", "aac", "-b:a", settings.audio_bitrate, "-ar", "48000", "-ac", "2"]
    await run(FFMPEG, ffargs(threads) + input_file(source, threads) +
              ["-map", f"0:{a['index']}", *codec, "-threads", str(threads), *MUX, *PROGRESS, str(output)],
              _part(progress, "extracting", low, (low+high)//2, duration))
    out, signals = await _verify(quality.verify_audio(source, output, info, copied, threads))
    await run(FFMPEG, ffargs(threads) + input_file(output, threads) +
              ["-filter_complex", "aformat=channel_layouts=mono,aresample=8000,showwavespic=s=480x160:colors=0x144C99",
               "-frames:v", "1", "-threads", str(threads), str(thumb)])
    quality.check(thumb.is_file() and thumb.stat().st_size > 0, "Không tạo được ảnh sóng âm.")
    progress("extracting", high)
    return _result(output, thumb, out, signals)


async def _verify(check):
    try:
        return await check
    except MediaError as exc:
        if exc.code == "quality_check_failed":
            raise
        raise MediaError("quality_check_failed", "Không đọc được kết quả khi kiểm chất lượng.") from exc


async def _loudness(music, segment, duration, threads, progress):
    base = "loudnorm=I=-14:TP=-1.5:LRA=11"
    graph = f"[0:a:0]{segment},asplit[measure][peak];[peak]volumedetect,anullsink;[measure]{base}:print_format=json[a]"
    _, log = await run(FFMPEG, ffargs(threads) + ["-stream_loop", "-1"] + input_file(music, threads) +
                       ["-filter_complex", graph, "-map", "[a]",
                        *PROGRESS, "-f", "null", "-"], _part(progress, "measuring", 0, 12, duration))
    match = re.search(r'\{\s*"input_i".*?\}', log, re.S)
    if not match:
        raise MediaError("quality_check_failed", "Không đo được âm lượng nhạc.")
    data = json.loads(match.group())
    i, tp, lra, thresh, offset = [float(data[k]) for k in ("input_i","input_tp","input_lra","input_thresh","target_offset")]
    measured_peak = quality.metric(log, r"max_volume: ([-.0-9]+) dB", "Không đo được đỉnh âm.")
    if not math.isfinite(tp):
        tp = measured_peak
    quality.check(tp > -90, "Đoạn nhạc đã chọn im lặng.")
    gain = -14-i if math.isfinite(i) else 0
    # loudnorm falls back to dynamic when these criteria fail. Preserve dynamics in that case.
    if all(map(math.isfinite, (i,tp,lra,thresh,offset))) and i < 0 and thresh > -70 and 0 < lra <= 11 and tp + gain + offset <= -1.5:
        options = f":measured_I={i}:measured_TP={tp}:measured_LRA={lra}:measured_thresh={thresh}:offset={offset}:linear=true:print_format=json"
        return base + options, "linear"
    return f"volume={min(gain, -1.5-tp):.4f}dB", "peak_limited" if math.isfinite(i) else "short_clip"


async def render(source: Path, work: Path, info: dict, music: Path | None, params: dict, settings,
                 threads: int, progress) -> list[dict]:
    threads = max(1, int(threads))
    if music is None:
        return [await _extract(source, work, info, settings, threads, progress, 0, 97)]
    if info["media"] != "video":
        raise _invalid("Tệp được chọn không có luồng hình.")
    duration = info["duration"]
    if duration > settings.max_video_s:
        raise MediaError("video_too_long", "Video vượt thời lượng cho phép.")
    mi = await probe(music)
    start = number(params.get("music_start_s", 0), -1)
    if not mi["audio"] or not 0 <= start < mi["duration"]:
        raise MediaError("invalid_music_start", "Thời điểm bắt đầu nằm ngoài bài nhạc.")
    # The 30 fps video holds whole frames; the music ends with the last one, never after it.
    frames = max(1, round(duration * REEL_FPS))
    length = frames / REEL_FPS
    first, count = round(start*48000), frames * 48000 // REEL_FPS
    fade = min(1, length/1.5)
    segment = (f"aresample=48000,aformat=channel_layouts=stereo,atrim=start_sample={first}:end_sample={first+count},"
               f"asetpts=N/SR/TB,afade=t=in:d={.5*fade:.8f},afade=t=out:st={length-fade:.8f}:d={fade:.8f}")
    normalizer, mode = await _loudness(music, segment, duration, threads, progress)
    target, thumb = work / "video.mp4", work / "video.webp"
    source_size = (info["width"], info["height"])
    dimensions = reel_size(*source_size)
    if dimensions == source_size and any(n % 2 for n in dimensions):
        raise _invalid("Không thể mã hoá H.264 4:2:0 mà giữ nguyên kích thước lẻ của nguồn.")
    if info["width"] * info["height"] > 4_194_304:
        # Decoding a 4K source holds large frames in every decoder thread: 2 threads measured 0.86 GB peak, 4 threads 1 GB.
        threads = min(threads, 2)
    scale = ""
    if dimensions != source_size:
        # Autorotation runs before this filter, so the pixel aspect it sees is inverted for a quarter turn.
        sar = ratio(info["video"].get("sample_aspect_ratio")) or 1
        sar = 1 / sar if info["rotation"] % 180 else sar
        scale = f"scale={dimensions[0]}:{dimensions[1]}:flags=lanczos,setsar={sar.numerator}/{sar.denominator},"
    # One encode: constant 30 fps, the size above, HDR tone-mapped to BT.709 before the final 4:2:0 conversion.
    ref = f"setpts=PTS-STARTPTS,fps={REEL_FPS},{scale}" + _color(info)
    resampler = await asyncio.to_thread(_resampler)
    graph = f"[1:a:0]{segment},{normalizer},{resampler}[aout];[0:{info['video']['index']}]{ref}[vout]"
    codec = ["-c:v", "libx264", "-preset", settings.video_preset, "-crf", str(settings.video_crf),
             "-profile:v", "high", "-level:v", "4.2", "-pix_fmt", "yuv420p", "-fps_mode", "cfr",
             "-g", str(2 * REEL_FPS), "-keyint_min", str(2 * REEL_FPS), "-sc_threshold", "0", "-x264-params", "open-gop=0",
             "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]
    origin = number(info["format"].get("start_time")) - number(info["video"].get("start_time"))
    _, log = await run(FFMPEG, ffargs(threads) + ["-itsoffset", str(origin)] + input_file(source, threads) + ["-stream_loop", "-1"] + input_file(music, threads) +
                       ["-filter_complex", graph, "-map", "[vout]", "-map", "[aout]", *codec, "-threads:v", str(threads),
                        "-c:a", "aac", "-threads:a", "1", "-b:a", REEL_AUDIO_BITRATE, "-ac", "2", "-ar", "48000",
                        "-frames:v", str(frames), "-t", str(length), *MUX, "-metadata:s:v:0", "encoder=", *PROGRESS, str(target)], _part(progress, "encoding", 12, 63, duration))
    if mode == "linear":
        quality.check(bool(re.search(r'"normalization_type"\s*:\s*"linear"', log)), "Không giữ được độ động khi chuẩn hoá nhạc.")
    out, signals = await _verify(quality.verify_video(source, target, info, dimensions, ref,
                                settings.quality_min_ssim, threads, _part(progress, "checking", 63, 88, duration)))
    signals["normalization"] = mode
    # Seeking beyond the last timestamp of a one-frame clip yields no image.
    last_frame = max(0, duration - 1 / REEL_FPS)
    await run(FFMPEG, ffargs(threads) + ["-ss", str(min(1, duration/2, last_frame))] + input_file(target, threads) +
              ["-map", "0:v:0", "-frames:v", "1", "-vf", "scale=480:480:force_original_aspect_ratio=decrease",
               "-threads", str(threads), str(thumb)])
    quality.check(thumb.is_file() and thumb.stat().st_size > 0, "Không tạo được ảnh thu nhỏ video.")
    results = [_result(target, thumb, out, signals)]
    if info["audio"]:
        results.append(await _extract(source, work, info, settings, threads, progress, 88, 97))
    progress("checking", 97)
    return results
