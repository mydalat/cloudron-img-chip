"""Dev only: the API with a fake Google Drive (no network, no key) for interface work.

    DEV_FAKE_DRIVE=1 server/dev.sh

Links that work in the dialog:
    https://drive.google.com/drive/folders/devFolderMixed     ảnh, video, Google Docs, thư mục con, GIF
    https://drive.google.com/file/d/devFileImage01/view       one image
    https://drive.google.com/file/d/devFilePrivate/view       "not public"

The «Shared Drive» tab browses two fake Shared Drives through a service account whose key is generated at start-up
(never a real key): folders, a long folder that loads page by page, thumbnails, a Google Doc and a file no longer shared.

«Lên Drive» writes into the same fake drives (kept in memory until the server stops). Default folders: «Ảnh đã xử lý»
in Drive mẫu A for images, «Video đã xử lý» in Drive mẫu B for videos and music; DEV_DRIVE_NO_DEFAULTS=1 starts without
them. «Drive chỉ xem» answers uploads with the viewer-role error, and every upload goes in slow 256 KiB chunks so the
queue shows progress; the first chunk of every third upload fails once and is resumed.
"""

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from PIL import Image  # noqa: E402

import app.main as main  # noqa: E402
from app import gdrive  # noqa: E402
from tests.test_gdrive import FakeDrive  # noqa: E402
from tests.test_gdrive_shared import SA_EMAIL, FakeSharedDrive  # noqa: E402

os.environ.setdefault("GDRIVE_API_KEY", "fake-gdrive-test-key-never-real-0123456789")
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)  # made at start-up, never a real key
os.environ.setdefault("GDRIVE_SA_JSON_B64", base64.b64encode(json.dumps({
    "type": "service_account", "client_email": SA_EMAIL,
    "private_key": KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()).decode()}).encode()).decode())


def picture(color, size=(640, 480)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def clip() -> bytes:
    with tempfile.TemporaryDirectory() as work:
        out = Path(work) / "clip.mp4"
        subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=320x240:rate=25:duration=3", "-f", "lavfi", "-i", "sine=frequency=500:duration=3",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out)], check=True, timeout=60)
        return out.read_bytes()


drive = FakeDrive()
folder = "devFolderMixed"
drive.add(folder, "Ảnh sản phẩm tháng 12", "application/vnd.google-apps.folder")
for n, color in enumerate([(220, 80, 60), (60, 140, 220), (90, 180, 90)], start=1):
    drive.add(f"devImage{n:04d}", f"san-pham-{n}.png", "image/png", picture(color), folder)
drive.add("devVideo0001", "quay-cua-hang.mp4", "video/mp4", clip(), folder)
drive.add("devDocument1", "Mô tả sản phẩm", "application/vnd.google-apps.document", parent=folder)
drive.add("devSubFolder", "Ảnh cũ", "application/vnd.google-apps.folder", parent=folder)
drive.add("devGifImage1", "banner.gif", "image/gif", b"GIF89a", folder)
drive.add("devLongName01", "anh-san-pham-balo-da-bo-sap-mau-nau-dam-chup-tai-cua-hang-thang-12-ban-cuoi-cung-da-duyet.png",
          "image/png", picture((120, 90, 60)), folder)
drive.add("devFileImage01", "anh-don.png", "image/png", picture((240, 200, 40)))

FOLDER = gdrive.FOLDER_MIME
shared = FakeSharedDrive(KEY.public_key())
shared.page_size = 25
A, B = "0AdevSampleDrvA0", "0AdevSampleDrvB01"
shared.add_drive(A, "Drive mẫu A")
shared.add_drive(B, "Drive mẫu B")
shared.add("devSharedProducts", "Sản phẩm tháng 12", FOLDER, drive=A)
shared.add("devSharedVideos", "Video cửa hàng", FOLDER, drive=A)
shared.add("devSharedMany", "Ảnh chụp hàng loạt (80 tệp)", FOLDER, parent="devSharedProducts", drive=A)
palette = [(220, 80, 60), (60, 140, 220), (90, 180, 90), (230, 170, 40), (140, 90, 200)]
for n in range(1, 9):
    color = palette[n % len(palette)]
    shared.add(f"devSharedImg{n:04d}", f"balo-da-{n}.png", "image/png", picture(color), "devSharedProducts", drive=A,
               thumb=picture(color, (96, 96)))
for n in range(1, 81):
    color = palette[n % len(palette)]
    shared.add(f"devSharedBulk{n:04d}", f"IMG_{4000 + n}.png", "image/png", picture(color, (320, 240)), "devSharedMany",
               drive=A, thumb=picture(color, (96, 96)))
shared.add("devSharedLongName", "anh-san-pham-balo-da-bo-sap-mau-nau-dam-chup-tai-cua-hang-thang-12-ban-cuoi-cung-da-duyet.png",
           "image/png", picture((120, 90, 60)), "devSharedProducts", drive=A)
shared.add("devSharedDoc01", "Mô tả sản phẩm", "application/vnd.google-apps.document", parent="devSharedProducts", drive=A)
shared.add("devSharedClip01", "quay-cua-hang.mp4", "video/mp4", clip(), "devSharedVideos", drive=A)
shared.add("devSharedGone01", "da-bo-chia-se.png", "image/png", picture((200, 200, 200)), "devSharedVideos", drive=A,
           unshared=True)
shared.add("devSharedLogo01", "logo-mau.png", "image/png", picture((30, 30, 30)), drive=B, thumb=picture((30, 30, 30), (96, 96)))


def transport(url, headers, watch=None, body=None):
    """Service-account calls (token, Bearer) go to the fake Shared Drives; API-key calls to the public-link fake."""
    if "Authorization" in headers or gdrive.TOKEN_HOST in url:
        return shared(url, headers, watch, body)
    return drive(url, headers, watch)


A_READONLY = "0AdevSampleDrvRO"
shared.add_drive(A_READONLY, "Drive chỉ xem")
shared.readonly.add(A_READONLY)
shared.add("devSharedViewOnly", "Thư mục chỉ xem", FOLDER, drive=A_READONLY)
shared.add("devUploadImages", "Ảnh đã xử lý", FOLDER, drive=A)
shared.add("devUploadVideos", "Video đã xử lý", FOLDER, drive=B)
if os.environ.get("DEV_DRIVE_NO_DEFAULTS") != "1":
    os.environ.setdefault("GDRIVE_UPLOAD_IMAGE_FOLDER_ID", "devUploadImages")
    os.environ.setdefault("GDRIVE_UPLOAD_VIDEO_FOLDER_ID", "devUploadVideos")
gdrive.UPLOAD_CHUNK = 256 * 1024
gdrive.UPLOAD_BACKOFF = (0.5, 1.0, 2.0)
_started = [0]


def slow_writes(url, headers, watch=None, body=None, method=None):
    if method == "PUT" and not headers.get("Content-Range", "").startswith("bytes */"):
        time.sleep(0.4)
        if headers.get("Content-Range", "").startswith("bytes 0-"):
            _started[0] += 1
            if _started[0] % 3 == 0:
                shared.chunk_faults.append(503)
    if method:
        return shared(url, headers, watch, body, method)
    return transport(url, headers, watch, body)


app = main.create_app(gdrive_transport=slow_writes)
