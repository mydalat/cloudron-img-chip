"""moto-backed S3 for tests: a bucket with versioning suspended, like production."""

from __future__ import annotations

import boto3

from app.config import Settings
from app.storage import Storage

BUCKET = "test-images"


def settings(tmp_path, **kw) -> Settings:
    return Settings(
        s3_endpoint="https://s3.us-east-1.amazonaws.com", s3_region="us-east-1", s3_bucket=BUCKET, s3_prefix="p/",
        s3_access_key="testing", s3_secret_key="testing", app_origin="https://img.example.test",
        tmp_dir=tmp_path / "scratch", db_path=tmp_path / "db" / "app.db", **kw,
    )


def make_bucket() -> None:
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket=BUCKET)
    s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Suspended"})


def all_versions() -> list[str]:
    s3 = boto3.client("s3", region_name="us-east-1")
    resp = s3.list_object_versions(Bucket=BUCKET)
    return [v["Key"] for v in resp.get("Versions", [])] + [m["Key"] for m in resp.get("DeleteMarkers", [])]


__all__ = ["BUCKET", "Storage", "all_versions", "make_bucket", "settings"]
