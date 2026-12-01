from pathlib import Path

import pytest

from app.config import Resources, Settings, compute_slots, job_weight, read_cpus, read_mem_mb

GB = 1024


@pytest.mark.parametrize(
    ("mem_mb", "cpus", "slots"),
    [
        (int(1.5 * GB), 4, 1),
        (int(2.5 * GB), 4, 2),
        (int(4.5 * GB), 4, 4),  # capped by CPUs
        (8 * GB, 4, 4),
        (int(2.5 * GB), 1, 1),  # CPU limit caps too
        (600, 4, 1),  # never below one
    ],
)
def test_slot_formula(mem_mb, cpus, slots):
    assert compute_slots(mem_mb, cpus, 512, 768) == slots


def test_slots_override_wins():
    assert compute_slots(int(1.5 * GB), 4, 512, 768, override=3) == 3


def test_heavy_images_take_two_slots_but_never_more_than_exist():
    assert job_weight(12.0, 2) == 1
    assert job_weight(12.1, 2) == 2
    assert job_weight(20.0, 1) == 1


def test_cgroup_v2(tmp_path: Path):
    (tmp_path / "memory.max").write_text(str(2560 * 1024 * 1024))
    (tmp_path / "cpu.max").write_text("200000 100000")
    assert read_mem_mb(tmp_path) == 2560
    assert read_cpus(tmp_path, host_cpus=4) == 2
    res = Resources.detect(Settings(), tmp_path)
    assert (res.slots, res.onnx_threads) == (2, 1)


def test_cgroup_v2_unlimited_cpu_uses_host(tmp_path: Path):
    (tmp_path / "cpu.max").write_text("max 100000")
    assert read_cpus(tmp_path, host_cpus=4) == 4


def test_cgroup_v1(tmp_path: Path):
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "memory.limit_in_bytes").write_text(str(1536 * 1024 * 1024))
    (tmp_path / "cpu").mkdir()
    (tmp_path / "cpu" / "cpu.cfs_quota_us").write_text("150000")
    (tmp_path / "cpu" / "cpu.cfs_period_us").write_text("100000")
    assert read_mem_mb(tmp_path) == 1536
    assert read_cpus(tmp_path, host_cpus=4) == 2


def test_settings_from_env_never_exposes_keys(monkeypatch):
    monkeypatch.setenv("S3_ENDPOINT", "http://s3.test")
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setenv("S3_ACCESS_KEY", "fake-access")
    monkeypatch.setenv("S3_SECRET_KEY", "fake-secret")
    monkeypatch.setenv("S3_PREFIX", "/img")
    s = Settings.from_env()
    assert s.s3_configured and s.s3_prefix == "img/"
    assert "fake-secret" not in repr(s) and "fake-access" not in repr(s)
    monkeypatch.setenv("S3_SECRET_KEY", "")
    assert not Settings.from_env().s3_configured
