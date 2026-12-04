"""S3 storage for clean images and thumbnails. Originals never come here.

Keys: {S3_PREFIX}{folder_id}/{item_id}.{ext} and {S3_PREFIX}{folder_id}/{item_id}.thumb.webp. Each object carries its
display name and folder name as metadata (percent-encoded: S3 metadata is ASCII), so names survive the loss of the database.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote

import boto3
from botocore.config import Config

from .config import Settings

PRESIGN_SECONDS = 600

CONTENT_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
                 "mp4": "video/mp4", "m4a": "audio/mp4"}


def content_disposition(name: str) -> str:
    """attachment with an ASCII fallback and the exact UTF-8 name (RFC 6266 / 5987)."""
    ascii_name = name.encode("ascii", "replace").decode().replace('"', "'").replace("?", "_")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


class Storage:
    def __init__(self, settings: Settings) -> None:
        self.bucket = settings.s3_bucket
        self.prefix = settings.s3_prefix
        self.client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint,
            region_name=settings.s3_region or None,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                # S3-compatible stores that reject the default CRC checksums answer 411; send them only when required.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=10,
                read_timeout=60,
            ),
        )
        # Deleting folders goes through its own client that gives up quickly: an unreachable store must stop a bulk
        # delete within seconds (see delete_quick), not hold the request until the proxy cuts it.
        self.delete_client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint,
            region_name=settings.s3_region or None,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                retries={"max_attempts": 2, "mode": "standard"},
                connect_timeout=5,
                read_timeout=15,
            ),
        )

    def image_key(self, folder_id: str, item_id: str, ext: str) -> str:
        return f"{self.prefix}{folder_id}/{item_id}.{ext}"

    def thumb_key(self, folder_id: str, item_id: str) -> str:
        return f"{self.prefix}{folder_id}/{item_id}.thumb.webp"

    @staticmethod
    def _meta(name: str, folder: str) -> dict[str, str]:
        return {"name": quote(name, safe=""), "folder": quote(folder, safe="")}

    def put_file(self, path: Path, key: str, content_type: str, name: str, folder: str) -> None:
        self.client.upload_file(
            str(path), self.bucket, key,
            ExtraArgs={"ContentType": content_type, "Metadata": self._meta(name, folder)},
        )

    def set_name(self, key: str, name: str, folder: str) -> None:
        """Rewrite the object's name metadata in place (same key, server-side)."""
        head = self.client.head_object(Bucket=self.bucket, Key=key)
        self.client.copy_object(
            Bucket=self.bucket, Key=key, CopySource={"Bucket": self.bucket, "Key": key},
            MetadataDirective="REPLACE", ContentType=head.get("ContentType", "application/octet-stream"),
            Metadata=self._meta(name, folder),
        )

    def delete(self, key: str) -> None:
        """Delete the "null" version: with versioning suspended this removes the object without leaving a delete marker."""
        self.client.delete_object(Bucket=self.bucket, Key=key, VersionId="null")

    def delete_quick(self, key: str) -> None:
        """delete() with short timeouts and one retry, for bulk deletes."""
        self.delete_client.delete_object(Bucket=self.bucket, Key=key, VersionId="null")

    def open(self, key: str) -> Any:
        """The object's body, to read in chunks (iter_chunks) and close."""
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"]

    def read_range(self, key: str, start: int, end: int) -> bytes:
        """Bytes start..end (inclusive) of an object: one ranged GET, so a large file is never held whole."""
        body = self.client.get_object(Bucket=self.bucket, Key=key, Range=f"bytes={start}-{end}")["Body"]
        try:
            return body.read()
        finally:
            body.close()

    def size(self, key: str) -> int:
        return int(self.client.head_object(Bucket=self.bucket, Key=key)["ContentLength"])

    def presign(self, key: str, download_name: str | None = None, *, inline: bool = False) -> str:
        params = {"Bucket": self.bucket, "Key": key}
        if inline:
            params["ResponseContentDisposition"] = "inline"
        if download_name is not None:
            params["ResponseContentDisposition"] = content_disposition(download_name)
        return self.client.generate_presigned_url("get_object", Params=params, ExpiresIn=PRESIGN_SECONDS)
