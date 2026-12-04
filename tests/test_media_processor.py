import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import media_processor as media

SETTINGS = SimpleNamespace(max_audio_s=600, max_video_s=180, audio_bitrate="256k", video_crf=17,
                           video_preset="slow", quality_min_ssim=.98)


def ffmpeg(args):
    subprocess.run(["/usr/bin/ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
                    "-filter_threads", "1", "-filter_complex_threads", "1", *args], check=True, timeout=60)


@pytest.fixture(scope="module")
def inputs(tmp_path_factory):
    base = tmp_path_factory.mktemp("media")
    src, song = base / "film.mp4", base / "music.m4a"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=2", "-f", "lavfi", "-i", "sine=f=220:d=2",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", "-metadata", "comment=fixture", str(src)])
    ffmpeg(["-f", "lavfi", "-i", "sine=f=880:d=0.75:r=48000", "-c:a", "aac", str(song)])
    return src, song


def reel(path, size):
    """The fields the Reel standard fixes, read back with ffprobe, plus the frame check (30/1, no gap)."""
    doc = json.loads(subprocess.check_output(["/usr/bin/ffprobe", "-v", "error", "-show_streams", "-show_format",
                                              "-of", "json", str(path)]))
    v, a = (next(s for s in doc["streams"] if s["codec_type"] == kind) for kind in ("video", "audio"))
    assert len(doc["streams"]) == 2 and doc["format"]["format_name"].startswith("mov")
    assert (v["codec_name"], v["profile"], v["level"], v["pix_fmt"]) == ("h264", "High", 42, "yuv420p")
    assert (v["color_space"], v["color_primaries"], v["color_transfer"], v["color_range"]) == ("bt709",) * 3 + ("tv",)
    assert v["r_frame_rate"] == v["avg_frame_rate"] == "30/1" and (v["width"], v["height"]) == size
    assert (a["codec_name"], a["sample_rate"], a["channels"]) == ("aac", "48000", 2)
    assert float(a["duration"]) <= float(v["duration"]) + .001
    assert set(doc["format"].get("tags", {})) <= {"major_brand", "minor_version", "compatible_brands"}
    pts = sorted(float(x) for x in subprocess.check_output(
        ["/usr/bin/ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=pts_time",
         "-of", "csv=p=0", str(path)], text=True).replace(",", " ").split())
    gaps = [b - a for a, b in zip(pts, pts[1:])]
    assert all(abs(g - 1/30) < .001 for g in gaps) and int(v["nb_frames"]) == len(pts)
    return v, a


def render(source, work, music, **params):
    async def execute():
        events = []
        output = await media.render(source, work, await media.probe(source), music, params, SETTINGS, 1,
                                    lambda stage, pct: events.append(pct))
        assert events == sorted(events) and events[-1] == 97
        assert all(Path(r["thumb"]).stat().st_size for r in output)
        return output
    return asyncio.run(execute())


def test_reel_output_and_source_audio(inputs, tmp_path):
    src, song = inputs
    video, track = render(src, tmp_path, song, music_start_s=.74)
    assert video["signals"]["reel"] and video["signals"]["peak_db"] <= -1 and "md5" not in video["signals"]
    assert video["duration"] == pytest.approx(2, abs=.04)
    v, a = reel(video["path"], (320, 180))
    assert int(v["nb_frames"]) == 60 and 150_000 <= int(a["bit_rate"]) <= 230_000
    assert track["media"] == "audio" and track["signals"]["copied"]


def test_vp9_transcodes_at_source_dimensions(inputs, tmp_path):
    source = tmp_path / "vp9.webm"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=256x128:r=24:d=1", "-c:v", "libvpx-vp9", "-threads", "1", str(source)])
    video, = render(source, tmp_path, inputs[1])
    assert video["signals"]["ssim"] >= .98
    assert video["codec"] == "h264" and (video["width"], video["height"]) == (256,128)
    reel(video["path"], (256, 128))
    with pytest.raises(media.MediaError, match="không có tiếng"):
        render(source, tmp_path, None)


@pytest.mark.parametrize("transfer", ["arib-std-b67", "smpte2084"])
def test_hdr_to_sdr_keeps_size_and_timing(inputs, tmp_path, transfer):
    source = tmp_path / "hdr.mp4"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=160x256:r=25:d=1", "-vf", "format=yuv420p10le",
            "-c:v", "libx265", "-threads", "1", "-x265-params", "pools=none:frame-threads=1:log-level=error",
            "-color_trc", transfer, "-color_primaries", "bt2020", "-colorspace", "bt2020nc", str(source)])
    video, = render(source, tmp_path, inputs[1])
    assert video["signals"]["hdr_converted"] and video["signals"]["ssim"] >= .98
    assert (video["width"], video["height"]) == (160, 256)
    reel(video["path"], (160, 256))


def test_hevc_rotation_is_encoded_upright(inputs, tmp_path):
    plain, source = tmp_path / "plain.mp4", tmp_path / "rotated.mov"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=256x144:r=30:d=1", "-c:v", "libx265", "-threads", "1",
            "-x265-params", "pools=none:frame-threads=1:log-level=error", str(plain)])
    ffmpeg(["-display_rotation", "90", "-i", str(plain), "-c", "copy", str(source)])
    video, = render(source, tmp_path, inputs[1])
    assert video["signals"]["ssim"] >= .98 and (video["width"], video["height"]) == (144, 256)
    info = asyncio.run(media.probe(Path(video["path"])))
    assert info["rotation"] == 0
    reel(video["path"], (144, 256))


def test_variable_frame_rate_becomes_constant_30(inputs, tmp_path):
    source = tmp_path / "variable.mkv"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=160x80:r=120:d=1", "-vf",
            "select='lt(t,0.4)+not(mod(n,4))'", "-fps_mode", "vfr", "-c:v", "libx264", "-threads", "1", str(source)])
    video, = render(source, tmp_path, inputs[1])
    assert video["signals"]["ssim"] >= .98
    reel(video["path"], (160, 80))


def test_high_fps_becomes_30_frames_a_second(inputs, tmp_path):
    source = tmp_path / "fast.mkv"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=128x80:r=120:d=1", "-c:v", "libx264", "-threads", "1", str(source)])
    video, = render(source, tmp_path, inputs[1])
    info = asyncio.run(media.probe(Path(video["path"])))
    assert int(info["video"]["nb_frames"]) == 30
    reel(video["path"], (128, 80))


@pytest.mark.parametrize("source_filter, message", [
    ("color=c=black:s=160x80:r=25:d=1", "đen"),
    ("testsrc2=s=160x80:r=25:d=0.04,tpad=stop_mode=clone:stop_duration=1", "đứng hình"),
])
def test_qc_rejects_black_or_frozen(inputs, tmp_path, source_filter, message):
    source = tmp_path / "bad.mp4"
    ffmpeg(["-f", "lavfi", "-i", source_filter, "-c:v", "libx264", "-threads", "1", str(source)])
    with pytest.raises(media.MediaError, match=message) as error:
        render(source, tmp_path, inputs[1])
    assert error.value.code == "quality_check_failed"


def test_wav_extract_and_silent_music_rejection(inputs, tmp_path):
    wav = tmp_path / "silence.wav"
    ffmpeg(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "1", str(wav)])
    track, = render(wav, tmp_path, None)
    assert track["media"] == "audio" and track["signals"]["copied"] is False
    with pytest.raises(media.MediaError, match="im lặng"):
        render(inputs[0], tmp_path, Path(track["path"]))


def test_quality_rejects_real_signed_mp4(inputs, tmp_path):
    """Build a signed fixture locally; keys and signed media never leave memory/tmp."""
    import c2pa
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from datetime import datetime, timedelta, timezone
    from app.media_quality import container_checks

    now = datetime.now(timezone.utc)
    root_key, leaf_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))

    def cert(name, key, issuer, issuer_key, ca):
        subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer or subject)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now-timedelta(days=1)).not_valid_after(now+timedelta(days=1))
                   .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                   .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
                   .add_extension(x509.KeyUsage(True, False, False, False, False, ca, ca, False, False), critical=True))
        if not ca:
            builder = builder.add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.EMAIL_PROTECTION]), critical=True)
        return builder.sign(issuer_key, hashes.SHA256())

    root = cert("Test root", root_key, None, root_key, True)
    leaf = cert("Test signer", leaf_key, root.subject, root_key, False)
    pem = serialization.Encoding.PEM
    info = c2pa.C2paSignerInfo("es256", leaf.public_bytes(pem)+root.public_bytes(pem),
                                leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()), None)
    clean = Path(render(inputs[0], tmp_path, inputs[1])[0]["path"])
    signed = tmp_path / "signed.mp4"
    with c2pa.Signer.from_info(info) as signer, c2pa.Builder({"title":"Test", "format":"video/mp4"}) as builder:
        builder.add_action({"action": "c2pa.created", "digitalSourceType":
                            "http://cv.iptc.org/newscodes/digitalsourcetype/digitalCreation"})
        builder.sign_file(clean, signed, signer)
    with pytest.raises(media.MediaError, match="manifest C2PA"):
        container_checks(signed, asyncio.run(media.probe(signed, include_tags=True)))


def test_failed_quality_on_wrong_audio_count_metadata_and_ssim(inputs, tmp_path):
    from app.media_quality import container_checks, verify_video

    src, song = inputs
    source_info = asyncio.run(media.probe(src))
    video = Path(render(src, tmp_path, song)[0]["path"])
    no_audio, tagged, degraded = (tmp_path / name for name in ("mute.mp4", "tagged.mp4", "degraded.mp4"))
    ffmpeg(["-i", str(video), "-an", "-c:v", "copy", "-movflags", "+faststart", str(no_audio)])
    ffmpeg(["-i", str(video), "-c", "copy", "-metadata", "title=retained", "-movflags", "+faststart", str(tagged)])
    ffmpeg(["-i", str(video), "-vf", media._color(source_info), "-c:v", "libx264", "-threads", "1", "-crf", "40",
            "-profile:v", "high", "-level:v", "4.2", "-g", "60", "-keyint_min", "60", "-sc_threshold", "0", "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709", "-color_range", "tv",
            "-c:a", "copy", "-fflags", "+bitexact","-movflags", "+faststart", str(degraded)])
    with pytest.raises(media.MediaError, match="một AAC"):
        asyncio.run(verify_video(src,no_audio,source_info,(320,180),"",.98,1,lambda seconds:None))
    with pytest.raises(media.MediaError, match="metadata"):
        container_checks(tagged, asyncio.run(media.probe(tagged,include_tags=True)))
    with pytest.raises(media.MediaError, match="SSIM"):
        asyncio.run(verify_video(src,degraded,source_info,(320,180),
                                 "setpts=PTS-STARTPTS,fps=30,"+media._color(source_info),.98,1,lambda seconds:None))


def test_cancellation_reaps_ffmpeg(tmp_path):
    from app.media_runner import FFMPEG, run

    async def cancel():
        ticket = tmp_path / "process.pid"
        # FFmpeg's progress file proves the subprocess is live. Identify this run by its private path.
        proc = asyncio.create_task(run(FFMPEG, ["-nostdin", "-hide_banner", "-re", "-f", "lavfi",
                                              "-i", "sine=duration=10", "-progress", str(ticket), "-f", "null", "-"]))
        for _ in range(100):
            if ticket.exists():
                break
            await asyncio.sleep(.025)
        pid = None
        for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                if str(ticket).encode() in cmdline.read_bytes().split(b"\0"):
                    pid = cmdline.parent
                    break
            except (FileNotFoundError, PermissionError):
                continue
        assert pid is not None
        proc.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(proc, 3)
        assert not pid.exists()
    asyncio.run(cancel())


def test_replacement_sound_is_the_selected_track(inputs, tmp_path):
    import numpy as np

    def tone(path):
        pcm = subprocess.check_output(["/usr/bin/ffmpeg", "-loglevel", "error", "-ss", "0.7", "-i", str(path),
                                       "-map", "0:a:0", "-t", "0.25", "-ac", "1", "-ar", "8000", "-f", "f32le", "-"])
        samples = np.frombuffer(pcm, np.float32)
        assert np.max(abs(samples)) > .001
        return int(np.argmax(abs(np.fft.rfft(samples))) * 8000 / len(samples))
    film, original = render(inputs[0], tmp_path, inputs[1], music_start_s=.74)
    assert abs(tone(film["path"]) - 880) <= 4
    assert abs(tone(original["path"]) - 220) <= 4


def test_short_clip_remains_playable_without_integrated_loudness(inputs, tmp_path):
    source = tmp_path / "short.mp4"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=160x80:r=25:d=0.16", "-c:v", "libx264", "-threads", "1", str(source)])
    video, = render(source, tmp_path, inputs[1])
    assert video["signals"]["normalization"] == "short_clip" and video["signals"]["lufs"] is None


def test_phone_mov_with_jittered_timestamps_becomes_reel(inputs, tmp_path):
    # Phone MOV: audio track first, microsecond timescale, slightly irregular frame times, 44.1 kHz AAC.
    source = tmp_path / "phone.mov"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=180x320:r=30:d=20", "-f", "lavfi", "-i", "sine=f=330:d=19.9677:r=44100",
            "-vf", "select='not(eq(n,40))',setpts='(N/30+0.000137*mod(N*7,11))/TB'", "-fps_mode", "passthrough", "-map", "1:a", "-map", "0:v",
            "-c:v", "libx264", "-threads", "1", "-c:a", "aac", "-video_track_timescale", "1000000", str(source)])
    info = asyncio.run(media.probe(source))
    assert info["video"]["index"] == 1 and info["video"]["avg_frame_rate"] != info["video"]["r_frame_rate"]
    video, track = render(source, tmp_path, inputs[1])
    assert video["signals"]["ssim"] >= .98 and "md5" not in video["signals"]
    reel(video["path"], (180, 320))
    assert track["media"] == "audio"


def test_phone_hevc_60fps_vfr_1080p(inputs, tmp_path):
    # Phone HEVC MOV at 60 fps with a dropped frame (variable rate), 1080p landscape.
    source = tmp_path / "phone60.mov"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=60:d=1", "-f", "lavfi", "-i", "sine=f=330:d=1:r=44100",
            "-vf", "select='not(eq(n,20))'", "-fps_mode", "vfr", "-c:v", "libx265", "-tag:v", "hvc1", "-threads", "1",
            "-x265-params", "pools=none:frame-threads=1:log-level=error", "-c:a", "aac", str(source)])
    video, track = render(source, tmp_path, inputs[1])
    reel(video["path"], (1920, 1080))
    assert not video["signals"]["scaled"] and track["media"] == "audio"


def test_4k_scales_to_level_42_without_crop(inputs, tmp_path):
    source = tmp_path / "uhd.mov"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=2160x3840:r=30:d=0.5", "-c:v", "libx265", "-tag:v", "hvc1", "-threads", "1",
            "-x265-params", "pools=none:frame-threads=1:log-level=error", str(source)])
    video, = render(source, tmp_path, inputs[1])
    assert video["signals"]["scaled"] and video["signals"]["ssim"] >= .98
    reel(video["path"], (1080, 1920))


@pytest.mark.parametrize("song_args, start", [
    (["sine=f=440:d=6:r=44100", "-ac", "1"], 1.5),   # longer than the video, 44.1 kHz mono
    (["sine=f=440:d=0.6:r=44100", "-ac", "1"], 0),   # shorter: loops, still cut at the video's end
])
def test_music_is_resampled_and_cut_to_the_video(inputs, tmp_path, song_args, start):
    song = tmp_path / "mono.m4a"
    ffmpeg(["-f", "lavfi", "-i", song_args[0], *song_args[1:], "-c:a", "aac", str(song)])
    video, _ = render(inputs[0], tmp_path, song, music_start_s=start)
    reel(video["path"], (320, 180))


@pytest.mark.parametrize("size, expected", [
    ((1080, 1920), (1080, 1920)), ((1920, 1080), (1920, 1080)), ((720, 1280), (720, 1280)),
    ((3840, 2160), (1920, 1080)), ((2160, 3840), (1080, 1920)), ((1440, 2560), (1080, 1920)),
    ((1440, 1920), (1284, 1710)), ((2160, 2160), (1486, 1486)), ((4096, 2160), (1920, 1012)),
])
def test_reel_size_never_enlarges_and_keeps_aspect(size, expected):
    w, h = media.reel_size(*size)
    assert (w, h) == expected and w <= size[0] and h <= size[1] and w % 2 == h % 2 == 0
    assert abs(w / h - size[0] / size[1]) < .01 and -(-w // 16) * -(-h // 16) <= 8704


def test_cadence_check_rejects_gaps_and_misplaced_keyframes():
    from app.media_quality import cadence_checks

    times = [n / 30 for n in range(120)]
    keys = [n % 60 == 0 for n in range(120)]
    cadence_checks(times, keys, 30, 1 / 15360)
    with pytest.raises(media.MediaError, match="cách đều"):
        cadence_checks(times[:50] + times[51:], keys[:50] + keys[51:], 30, 1 / 15360)
    with pytest.raises(media.MediaError, match="khoá"):
        cadence_checks(times, [n % 50 == 0 for n in range(120)], 30, 1 / 15360)
