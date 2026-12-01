from urllib.parse import unquote

import boto3
from moto import mock_aws

from app.storage import Storage, content_disposition
from tests.s3 import BUCKET, all_versions, make_bucket, settings


@mock_aws
def test_keys_metadata_and_delete_leave_nothing(tmp_path):
    make_bucket()
    st = Storage(settings(tmp_path))
    key, thumb = st.image_key("f_1", "i_1", "png"), st.thumb_key("f_1", "i_1")
    assert (key, thumb) == ("p/f_1/i_1.png", "p/f_1/i_1.thumb.webp")
    src = tmp_path / "a.png"
    src.write_bytes(b"png-bytes")
    st.put_file(src, key, "image/png", "Ảnh đẹp.png", "Thư mục")
    head = boto3.client("s3", region_name="us-east-1").head_object(Bucket=BUCKET, Key=key)
    assert unquote(head["Metadata"]["name"]) == "Ảnh đẹp.png"
    assert unquote(head["Metadata"]["folder"]) == "Thư mục"

    st.set_name(key, "tên mới.png", "Thư mục")
    head = boto3.client("s3", region_name="us-east-1").head_object(Bucket=BUCKET, Key=key)
    assert unquote(head["Metadata"]["name"]) == "tên mới.png" and head["ContentType"] == "image/png"

    st.delete(key)
    assert all_versions() == []


@mock_aws
def test_presigned_download_carries_current_name(tmp_path):
    make_bucket()
    st = Storage(settings(tmp_path))
    url = st.presign("p/f_1/i_1.png", "balo da nâu.png")
    assert "X-Amz-Expires=600" in url and "response-content-disposition" in url


def test_content_disposition_ascii_fallback_and_utf8():
    cd = content_disposition('ảnh "1".png')
    assert cd.startswith('attachment; filename="') and "filename*=UTF-8''%E1%BA%A3nh" in cd
