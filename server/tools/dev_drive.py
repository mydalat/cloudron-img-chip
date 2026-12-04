"""Dev only: the API with a fake Google Drive (no network, no key) for interface work.

    DEV_FAKE_DRIVE=1 server/dev.sh

Links that work in the dialog:
    https://drive.google.com/drive/folders/devFolderMixed     ảnh, video, Google Docs, thư mục con, GIF
    https://drive.google.com/file/d/devFileImage01/view       one image
    https://drive.google.com/file/d/devFilePrivate/view       "not public"
"""

import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))

from PIL import Image  # noqa: E402

import app.main as main  # noqa: E402
from tests.test_gdrive import FakeDrive  # noqa: E402

os.environ.setdefault("GDRIVE_API_KEY", "fake-gdrive-test-key-never-real-0123456789")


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

app = main.create_app(gdrive_transport=drive)
