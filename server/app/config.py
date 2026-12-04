"""Settings from the environment and resources from cgroups.

S3 keys and the Google Drive API key come only from the environment (`cloudron env set`); they are never logged or returned.
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VERSION = "0.6.1"
MAX_MEGAPIXELS = 25.0
HEAVY_MEGAPIXELS = 12.0
CGROUP_ROOT = Path("/sys/fs/cgroup")


def _number(name: str, default: float, kind: type) -> Any:
    """A wrong value in env.sh falls back to the default (logged by name, never by value) instead of stopping the app."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = kind(raw)
    except ValueError:
        value = None
    if value is None or not math.isfinite(value) or value <= 0:
        # 0 does not mean "off": every limit here needs a positive value.
        logging.getLogger("img.config").warning("%s must be a positive number; using the default %s", name, default)
        return default
    return value


def _int(name: str, default: int) -> int:
    return _number(name, default, int)


def _float(name: str, default: float) -> float:
    return _number(name, default, float)


def _preset() -> str:
    preset = os.getenv("VIDEO_PRESET", "fast").strip()
    return preset if preset in {"veryfast", "faster", "fast", "medium", "slow"} else "fast"


def _bitrate() -> str:
    bitrate = os.getenv("AUDIO_BITRATE", "256k").strip()
    return bitrate if bitrate in {"128k", "160k", "192k", "224k", "256k", "320k"} else "256k"


@dataclass(frozen=True)
class Settings:
    s3_endpoint: str = ""
    s3_region: str = ""
    s3_bucket: str = ""
    s3_prefix: str = ""
    s3_access_key: str = field(default="", repr=False)
    s3_secret_key: str = field(default="", repr=False)
    max_upload_mb: int = 30
    music_folder_name: str = "music"
    max_video_mb: int = 300
    max_audio_mb: int = 100
    max_video_s: float = 180
    max_audio_s: float = 600
    video_timeout_s: float = 0
    video_crf: int = 17
    video_preset: str = "fast"
    audio_bitrate: str = "256k"
    quality_min_ssim: float = 0.98
    retry_keep_min: float = 30
    ytdlp_enabled: bool = True
    gdrive_api_key: str = field(default="", repr=False)
    gdrive_max_files: int = 200
    gdrive_sa_json_b64: str = field(default="", repr=False)  # a service account for Shared Drives (main parses it)
    gdrive_upload_concurrency: int = 2  # files going up to Shared Drives at once (beside processing, never in its slots)
    # Where files go up when nobody picks a folder: images, and videos with tracks. Ids stay on the server.
    gdrive_upload_image_folder_id: str = field(default="", repr=False)
    gdrive_upload_video_folder_id: str = field(default="", repr=False)
    min_free_disk_gb: float = 3.0
    base_mb: int = 512
    slot_mb: int = 768
    slots_override: int | None = None
    job_timeout_s: float = 300.0
    app_origin: str = ""
    tmp_dir: Path = Path("/tmp/aiimages")
    db_path: Path = Path("/app/data/db/app.db")

    @property
    def s3_configured(self) -> bool:
        return all(v.strip() for v in (self.s3_endpoint, self.s3_bucket, self.s3_access_key, self.s3_secret_key))

    @property
    def gdrive_enabled(self) -> bool:
        return bool(self.gdrive_api_key.strip())

    @classmethod
    def from_env(cls) -> Settings:
        slots = _int("SLOTS", 0)
        prefix = os.environ.get("S3_PREFIX", "").strip().lstrip("/")
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        return cls(
            s3_endpoint=os.environ.get("S3_ENDPOINT", "").strip(),
            s3_region=os.environ.get("S3_REGION", "").strip(),
            s3_bucket=os.environ.get("S3_BUCKET", "").strip(),
            s3_prefix=prefix,
            s3_access_key=os.environ.get("S3_ACCESS_KEY", "").strip(),
            s3_secret_key=os.environ.get("S3_SECRET_KEY", "").strip(),
            max_upload_mb=_int("MAX_UPLOAD_MB", 30),
            music_folder_name=os.getenv("MUSIC_FOLDER_NAME", "").strip()[:120] or "music",
            max_video_mb=_int("MAX_VIDEO_MB", 300), max_audio_mb=_int("MAX_AUDIO_MB", 100),
            max_video_s=_float("MAX_VIDEO_S", 180), max_audio_s=_float("MAX_AUDIO_S", 600),
            video_timeout_s=_float("VIDEO_TIMEOUT_S", 0), video_crf=min(18, _int("VIDEO_CRF", 17)),
            video_preset=_preset(),
            audio_bitrate=_bitrate(), quality_min_ssim=min(1, _float("QUALITY_MIN_SSIM", 0.98)),
            retry_keep_min=_float("RETRY_KEEP_MIN", 30),
            ytdlp_enabled=os.getenv("YTDLP_ENABLED", "1").lower().strip() not in {"0","false","no","off"},
            gdrive_api_key=os.environ.get("GDRIVE_API_KEY", "").strip(),
            gdrive_max_files=_int("GDRIVE_MAX_FILES", 200),
            gdrive_sa_json_b64=os.environ.get("GDRIVE_SA_JSON_B64", "").strip(),
            gdrive_upload_concurrency=_int("GDRIVE_UPLOAD_CONCURRENCY", 2),
            gdrive_upload_image_folder_id=os.environ.get("GDRIVE_UPLOAD_IMAGE_FOLDER_ID", "").strip(),
            gdrive_upload_video_folder_id=os.environ.get("GDRIVE_UPLOAD_VIDEO_FOLDER_ID", "").strip(),
            min_free_disk_gb=_float("MIN_FREE_DISK_GB", 3.0),
            base_mb=_int("BASE_MB", 512),
            slot_mb=_int("SLOT_MB", 768),
            slots_override=slots or None,
            job_timeout_s=_float("JOB_TIMEOUT_S", 300.0),
            app_origin=os.environ.get("CLOUDRON_APP_ORIGIN", "").strip().rstrip("/"),
            tmp_dir=Path(os.environ.get("TMP_DIR", "/tmp/aiimages")),
            db_path=Path(os.environ.get("DB_PATH", "/app/data/db/app.db")),
        )


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def read_mem_mb(root: Path = CGROUP_ROOT) -> int:
    """Memory the container may use: cgroup v2, then v1, then the host total."""
    v2 = _read(root / "memory.max")
    if v2 and v2 != "max":
        return int(v2) // (1024 * 1024)
    v1 = _read(root / "memory" / "memory.limit_in_bytes")
    if v1 and int(v1) < 1 << 60:
        return int(v1) // (1024 * 1024)
    meminfo = _read(Path("/proc/meminfo")) or ""
    for line in meminfo.splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) // 1024
    return 0


def read_cpus(root: Path = CGROUP_ROOT, host_cpus: int | None = None) -> int:
    """CPUs the container may use: the cgroup quota rounded up, never more than the host has."""
    host = host_cpus or os.cpu_count() or 1
    quota: float | None = None
    v2 = _read(root / "cpu.max")
    if v2:
        q, _, period = v2.partition(" ")
        if q != "max":
            quota = int(q) / int(period or 100000)
    else:
        q1 = _read(root / "cpu" / "cpu.cfs_quota_us")
        p1 = _read(root / "cpu" / "cpu.cfs_period_us")
        if q1 and p1 and int(q1) > 0:
            quota = int(q1) / int(p1)
    if quota is None:
        return host
    return max(1, min(host, math.ceil(quota)))


def compute_slots(mem_mb: int, cpus: int, base_mb: int, slot_mb: int, override: int | None = None) -> int:
    """slots = clamp(floor((RAM - BASE_MB) / SLOT_MB), 1, CPUs); SLOTS in env.sh wins."""
    if override is not None:
        return max(1, override)
    return max(1, min(cpus, (mem_mb - base_mb) // slot_mb))


def job_weight(megapixels: float, slots: int) -> int:
    """Images above 12 MP take two slots, never more than the app has."""
    return min(slots, 2 if megapixels > HEAVY_MEGAPIXELS else 1)


@dataclass(frozen=True)
class Resources:
    mem_mb: int
    cpus: int
    slots: int

    @property
    def onnx_threads(self) -> int:
        return max(1, self.cpus // self.slots)

    @classmethod
    def detect(cls, settings: Settings, root: Path = CGROUP_ROOT) -> Resources:
        mem, cpus = read_mem_mb(root), read_cpus(root)
        return cls(mem, cpus, compute_slots(mem, cpus, settings.base_mb, settings.slot_mb, settings.slots_override))
