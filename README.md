# img.chip cho Cloudron

Gói [Cloudron](https://cloudron.io) cho một công cụ nội bộ gỡ dấu hiện (MI-GAN) và metadata AI (C2PA, EXIF/XMP, IPTC) khỏi ảnh, dùng
[remove-ai-watermarks](https://github.com/wiltodelta/remove-ai-watermarks) 0.78.0 (MIT). Đăng nhập bằng tài khoản Cloudron (`proxyAuth`).
Ảnh kết quả lưu ở bucket S3 do người cài chọn; ảnh gốc chỉ nằm trên đĩa tạm của app trong lúc xử lý.

- Nền `cloudron/base:5.1.0` (Ubuntu 24.04, Python 3.12), FastAPI + React 19, SQLite trong `/app/data/db`.
- Cài: dashboard Cloudron → *Install Community App* → dán URL raw của `CloudronVersions.json` trong repo này.
- Sau khi cài: điền `/app/data/env.sh` (endpoint, region, bucket, giới hạn) và đặt key bằng
  `cloudron env set --app <tên miền app> S3_ACCESS_KEY=… S3_SECRET_KEY=…`, rồi khởi động lại. Biến đặt bằng `cloudron env set` thắng
  `env.sh`. Thiếu key thì app vẫn chạy và báo «Chưa cấu hình S3».
- Repo và image là public: không secret nào trong repo, image hay CI. Bật hook gitleaks trước commit đầu tiên:
  `git config core.hooksPath .githooks`.

Phát triển, phát hành và rollback: xem [AGENTS.md](AGENTS.md).
