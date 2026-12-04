"""Validate the completed file before the queue makes any object visible."""
from __future__ import annotations

import asyncio
import re
import struct
from pathlib import Path

from .media_runner import FFMPEG, FFPROBE, LOCAL, MediaError, ffargs, input_file, number, probe, ratio, run


def check(condition: bool, message: str) -> None:
    if not condition:
        raise MediaError("quality_check_failed", message)


def container_checks(path: Path, info: dict) -> None:
    import c2pa

    size = path.stat().st_size
    moov = False
    kind = b""
    with path.open("rb") as file:
        while file.tell() + 8 <= size:
            pos = file.tell()
            length, kind = struct.unpack(">I4s", file.read(8))
            header = 8
            if length == 1:
                extended = file.read(8)
                check(len(extended) == 8, "Cấu trúc MP4 không hợp lệ.")
                length = struct.unpack(">Q", extended)[0]
                header = 16
            length = length or size - pos
            check(header <= length <= size - pos, "Cấu trúc MP4 không hợp lệ.")
            if kind == b"moov":
                moov = True
            if kind == b"mdat":
                break
            file.seek(pos + length)
        check(moov and kind == b"mdat", "Tệp chưa sẵn sàng phát trực tuyến.")
    check(set(info["format"].get("tags", {})) <= {"major_brand", "minor_version", "compatible_brands"},
          "Tệp còn metadata ngoài danh sách cho phép.")
    for stream in info["streams"]:
        tags = dict(stream.get("tags", {}))
        # The MOV sample description has a compressor name written by this encoder.
        if tags.get("encoder") == "Lavc libx264":
            tags.pop("encoder")
        check(set(tags) <= {"language", "handler_name", "vendor_id"},
              "Luồng hình hoặc tiếng còn metadata nguồn.")
    check(not info["chapters"], "Tệp còn chương nguồn.")
    # Use video/mp4 for both variants, including M4A (ISO BMFF with an audio-only track).
    try:
        with c2pa.Context.from_dict({"verify": {"remote_manifest_fetch": False}}) as context:
            with path.open("rb") as stream, c2pa.Reader("video/mp4", stream, context=context):
                pass
    except c2pa.C2paError.ManifestNotFound:
        return
    except Exception as exc:
        raise MediaError("quality_check_failed", "Không kiểm được dấu C2PA trong kết quả.") from exc
    raise MediaError("quality_check_failed", "Tệp vẫn còn manifest C2PA.")


async def payload_hash(path: Path, index: int, threads: int, audio: bool = False) -> str:
    args = ffargs(threads) + input_file(path, threads) + ["-map", f"0:{index}", "-c", "copy"]
    if audio:
        # MOV has raw AAC access units; normalise ADTS-framed input before comparison.
        args.extend(["-bsf:a", "aac_adtstoasc"])
    data, _ = await run(FFMPEG, args + ["-f", "hash", "-hash", "md5", "-"])
    digest = re.search(r"MD5=([a-f0-9]{32})", data)
    check(digest is not None, "Không đo được MD5 của luồng.")
    return digest[1]


def metric(log: str, pattern: str, message: str) -> float:
    values = re.findall(pattern, log)
    check(bool(values), message)
    return float(values[-1])


def intervals(log: str, start_key: str, end_key: str, duration: float) -> list[tuple[float, float]]:
    events = re.findall(rf"({start_key}|{end_key})[=: ]+(-?[0-9.eE+-]+)", log)
    starts = None
    spans = []
    for name, seconds in events:
        if name == start_key:
            starts = max(0.0, float(seconds))
        elif starts is not None:
            spans.append((starts, float(seconds)))
            starts = None
    if starts is not None:
        spans.append((starts, duration))
    return spans


def audio_metrics(log: str) -> dict:
    mean = metric(log, r"mean_volume: ([-.0-9]+) dB", "Không đo được mức âm trung bình.")
    peak = metric(log, r"max_volume: ([-.0-9]+) dB", "Không đo được đỉnh âm.")
    return {"mean_db": mean, "peak_db": peak}


async def verify_audio(source: Path, output: Path, src: dict, copied: bool, threads: int) -> tuple[dict, dict]:
    out = await probe(output, include_tags=True)
    stream, original = out["audio"], src["audio"]
    check(len(out["streams"]) == 1 and stream.get("codec_name") == "aac", "Mục nhạc phải có đúng một luồng AAC.")
    expected_rate = original["sample_rate"] if copied else "48000"
    expected_channels = original["channels"] if copied else 2
    check(stream["sample_rate"] == expected_rate and stream["channels"] == expected_channels, "Mục nhạc sai định dạng.")
    audio_duration = number(original.get("duration"))
    if not audio_duration and src["media"] == "audio":
        audio_duration = src["duration"]
    if audio_duration:
        check(abs(out["duration"] - audio_duration) <= .1, "Thời lượng mục nhạc bị thay đổi.")
    signals = {"copied": copied}
    if copied:
        before = await payload_hash(source, original["index"], threads, True)
        after = await payload_hash(output, stream["index"], threads, True)
        check(before == after, "Dữ liệu tiếng thay đổi khi chép AAC.")
        signals["md5"] = after
    _, log = await run(FFMPEG, ffargs(threads) + input_file(output, threads) + ["-af", "volumedetect", "-f", "null", "-"])
    signals.update(audio_metrics(log))
    await asyncio.to_thread(container_checks, output, out)
    signals["c2pa"] = "absent"
    return out, signals


async def timestamps(path: Path, index: int) -> list[float]:
    # Packet PTS are display times; sorting accounts for B-frame decode order without a decode pass.
    raw, _ = await run(FFPROBE, ["-v", "error", *LOCAL, "-select_streams", str(index), "-show_packets",
                                 "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(path)])
    pts = sorted(float(cols[0]) for line in raw.splitlines() if (cols := line.split(",")) and
                 len(cols) >= 2 and cols[0] not in ("", "N/A") and "D" not in cols[1])
    check(bool(pts), "Không đọc được thời điểm khung hình.")
    return [t - pts[0] for t in pts]


async def verify_video(source: Path, output: Path, src: dict, copied: bool, dimensions: tuple[int, int],
                       fps, ref_filters: str, threshold: float, threads: int, progress) -> tuple[dict, dict]:
    out = await probe(output, include_tags=True)
    v, a, d = out["video"], out["audio"], src["duration"]
    check(len(out["streams"]) == 2 and bool(v) and a.get("codec_name") == "aac" and
          a.get("sample_rate") == "48000" and a.get("channels") == 2, "Video phải có một luồng hình và một AAC stereo 48 kHz.")
    check((out["width"], out["height"]) == dimensions, "Kích thước hiển thị video không đúng.")
    source_sar = ratio(src["video"].get("sample_aspect_ratio")) or 1
    expected_sar = 1/source_sar if not copied and src["rotation"] % 180 else source_sar
    check((ratio(v.get("sample_aspect_ratio")) or 1) == expected_sar and (copied or out["rotation"] == 0),
          "Tỉ lệ điểm ảnh hoặc hướng hiển thị sai.")
    tol = 1 / float(fps)
    for value in (out["duration"], number(a.get("duration")), number(out["format"].get("duration"))):
        check(abs(value - d) <= .100001, "Thời lượng video lệch quá 0,1 giây.")
    check(abs(number(a.get("duration")) - out["duration"]) <= max(tol, 1/48000) + .001, "Tiếng và hình lệch quá một khung.")
    check(v["pix_fmt"] in ("yuv420p", "yuvj420p"), "Video phải có điểm ảnh 4:2:0 8-bit.")
    check(v["codec_name"] == (src["codec"] if copied else "h264"), "Codec hình không đúng.")
    if copied:
        # avg_frame_rate is derived from container durations, which a remux may round differently; the cadence
        # itself is compared packet by packet below.
        check(out["rotation"] == src["rotation"], "Hướng quay của luồng hình chép đã thay đổi.")
        for key in ("color_space", "color_transfer", "color_primaries", "color_range"):
            check(v.get(key) == src["video"].get(key), "Nhãn màu luồng hình chép đã thay đổi.")
        check(v["codec_name"] != "hevc" or v["codec_tag_string"] == "hvc1", "Luồng HEVC thiếu nhãn hvc1.")
    else:
        check(all(v.get(k) == "bt709" for k in ("color_space", "color_transfer", "color_primaries")) and
              v.get("color_range") == "tv" and not out["hdr"], "Màu đầu ra chưa đạt SDR BT.709.")

    src_times = await timestamps(source, src["video"]["index"])
    out_times = await timestamps(output, v["index"])
    delta = max(float(ratio(src["video"]["time_base"])), float(ratio(v["time_base"])), .00001)
    check(len(src_times) == len(out_times) == int(v.get("nb_frames", 0)) and
          all(abs(left-right) <= delta+.000001 for left,right in zip(src_times, out_times)),
          "Nhịp hình hoặc số khung không còn giống nguồn.")
    await asyncio.to_thread(container_checks, output, out)
    signals = {"copied": copied, "hdr_converted": src["hdr"] and not copied, "c2pa": "absent",
               "bitrate": int(v.get("bit_rate", 0)), "warnings": []}
    if copied:
        before = await payload_hash(source, src["video"]["index"], threads)
        after = await payload_hash(output, v["index"], threads)
        check(before == after, "MD5 luồng hình không trùng nguồn.")
        signals["md5"] = after
    else:
        graph = f"[0:{src['video']['index']}]{ref_filters}[ref];[1:v]setpts=PTS-STARTPTS[enc];[ref][enc]ssim=shortest=1:repeatlast=0"
        data, log = await run(FFMPEG, ffargs(threads) + input_file(source, threads) + input_file(output, threads) +
                              ["-filter_complex", graph, "-an", "-progress", "pipe:1", "-f", "null", "-"],
                              lambda seconds: progress(seconds * .5))
        signals["ssim"] = metric(log, r"All:([\d.]+)", "Không đo được SSIM.")
        frames = metric(data, r"frame=(\d+)", "Không đếm được số khung đã kiểm.")
        check(frames == int(v.get("nb_frames", 0)), "SSIM chưa kiểm đủ số khung.")
        check(signals["ssim"] >= threshold, "Độ giống hình nguồn (SSIM) thấp hơn ngưỡng.")
    window = min(.08, d / 2)
    black_filter = f"blackdetect=d={window:.7f}"
    detect = f"{black_filter},freezedetect=n=-60dB:d={window:.7f}"
    vf = f"setpts=PTS-STARTPTS,{detect}"
    _, log = await run(FFMPEG, ffargs(threads) + input_file(output, threads) +
                       ["-vf", vf, "-af", "volumedetect,ebur128=peak=true:framelog=verbose",
                        "-progress", "pipe:1", "-nostats", "-f", "null", "-"],
                       lambda seconds: progress(seconds if copied else (d + seconds) / 2))
    signals.update(audio_metrics(log))
    true_peak = metric(log, r"Peak:\s+([-\d.]+) dBFS", "Không đo được true peak sau mã hoá.")
    signals["true_peak_db"] = true_peak
    loudness = metric(log, r"I:\s+([-\d.]+) LUFS", "Không đo được mức âm đầu ra.")
    signals["lufs"] = loudness if loudness > -70 else None
    check(signals["mean_db"] > -50 and signals["peak_db"] <= -1 and true_peak <= -1,
          "Nhạc trong video im lặng hoặc vượt trần âm lượng.")
    black = intervals(log, "black_start", "black_end", d)
    frozen = intervals(log, "freeze_start", "freeze_end", d)
    check(sum(end - start for start, end in black) < .95*d, "Video bị đen gần hết thời lượng.")
    check(not any(start <= .001 and end >= d-tol/2 for start, end in frozen), "Video đứng hình suốt thời lượng.")
    if black:
        _, ref_log = await run(FFMPEG, ffargs(threads) + input_file(source, threads) +
                               ["-map", f"0:{src['video']['index']}", "-vf", f"setpts=PTS-STARTPTS,{black_filter}",
                                "-an", "-f", "null", "-"])
        ref_black = intervals(ref_log, "black_start", "black_end", d)
        check(all(any(rs-tol <= s and e <= re_+tol for rs, re_ in ref_black) for s, e in black),
              "Video có đoạn đen ngoài nội dung nguồn.")
    signals.update({"black_seconds": sum(e-s for s, e in black), "frozen_seconds": sum(e-s for s, e in frozen)})
    return out, signals
