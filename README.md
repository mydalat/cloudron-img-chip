# img.chip cho Cloudron

Gói [Cloudron](https://cloudron.io) cho một công cụ nội bộ gỡ dấu hiện (MI-GAN) và metadata AI (C2PA, EXIF/XMP, IPTC) khỏi ảnh, dùng
[remove-ai-watermarks](https://github.com/wiltodelta/remove-ai-watermarks) 0.83.2 (MIT). Đăng nhập bằng tài khoản Cloudron (`proxyAuth`).
Ảnh kết quả lưu ở bucket S3 do người cài chọn; ảnh gốc chỉ nằm trên đĩa tạm của app trong lúc xử lý.

- Nền `cloudron/base:5.1.0` (Ubuntu 24.04, Python 3.12), FastAPI + React 19, SQLite trong `/app/data/db`.
- Cài: dashboard Cloudron → *Install Community App* → dán URL raw của `CloudronVersions.json` trong repo này.
- Sau khi cài: điền `/app/data/env.sh` (endpoint, region, bucket, giới hạn) và đặt key bằng
  `cloudron env set --app <tên miền app> S3_ACCESS_KEY=… S3_SECRET_KEY=…`, rồi khởi động lại. Biến đặt bằng `cloudron env set` thắng
  `env.sh`. Thiếu key thì app vẫn chạy và báo «Chưa cấu hình S3».
- Tải từ Google Drive (tuỳ chọn): đặt key Google Drive API bằng `cloudron env set --app <tên miền app> GDRIVE_API_KEY=…`. Thiếu key thì
  lựa chọn «Từ Google Drive» không hiện. `GDRIVE_MAX_FILES` trong `env.sh` giới hạn số tệp mỗi lần nhập (mặc định 200).
- Lên Drive (tuỳ chọn): khi có service account (`GDRIVE_SA_JSON_B64`), nút «Lên Drive» đưa tệp đã xử lý vào một thư mục của Shared Drive
  mà tài khoản đó có quyền **Người đóng góp** trở lên. Thư mục mặc định cho ảnh và cho video (nhạc theo video) đặt bằng
  `GDRIVE_UPLOAD_IMAGE_FOLDER_ID` và `GDRIVE_UPLOAD_VIDEO_FOLDER_ID`; để trống thì mỗi lần gửi phải chọn thư mục. App không sửa, không xoá
  gì đã có trên Drive: tệp trùng tên và trùng nội dung được bỏ qua, trùng tên khác nội dung thì thêm hậu tố ` (1)`.
- Repo và image là public: không secret nào trong repo, image hay CI. Bật hook gitleaks trước commit đầu tiên:
  `git config core.hooksPath .githooks`.

Phát triển, phát hành và rollback: xem [AGENTS.md](AGENTS.md).

## Lồng nhạc vào video

Tải video vào thư mục bất kỳ. Để lấy tiếng gốc, giữ lựa chọn «Không chọn nhạc». App lưu bài vào thư viện nhạc rồi xoá video tải lên. Để xuất video lồng nhạc trong thư mục đang mở, chọn bài từ thư viện, tệp nhạc trên máy hoặc link Facebook/TikTok công khai. App cũng lưu tiếng gốc vào thư viện nếu video có tiếng, rồi xoá tệp gốc sau khi xử lý.

Có thể nghe thử và chọn giây bắt đầu cho cả lô. Khi bài ngắn hơn video, app phát tới cuối bài rồi lặp từ đầu.

MP4 xuất theo chuẩn Reel của Meta để đăng không bị giật: H.264 High 4.2, 30 khung/giây cố định, khung khoá mỗi 2 giây, màu SDR BT.709, AAC 48 kHz stereo 192 kbps, phát trực tuyến được, không còn metadata. Hình chỉ được mã hoá một lần (mặc định `VIDEO_PRESET=slow`, `VIDEO_CRF=17`). App giữ kích thước và tỉ lệ gốc, không phóng to, không cắt khung; chỉ thu nhỏ khi nguồn vượt mức H.264 4.2 cho phép (4K về cạnh dài 1920). Video HDR được chuyển về SDR BT.709. Trước khi lưu, app kiểm độ tương đồng hình với nguồn và nhịp khung (30/1, các khung cách đều, không hở). Nhạc kết thúc cùng khung hình cuối. Có thể xem, đổi tên và tải các kết quả riêng lẻ hoặc chung một ZIP.

App tự tạo thư viện theo `MUSIC_FOLDER_NAME` (mặc định `music`). Nếu tên này đã thuộc về một thư mục ảnh, quản trị viên chọn tên trống trong cấu hình rồi khởi động lại. Mặc định video tối đa 300 MiB và 180 giây, nhạc tối đa 100 MiB và 600 giây. Khi nền tảng từ chối tải nhạc từ link, nhân viên có 30 phút để chọn bài thay thế cho video đã gửi. Có thể tắt nhập link bằng `YTDLP_ENABLED=0`. Thời hạn xử lý tự tính theo thời lượng và chi phí giải mã, mã hoá và kiểm hình. [Cấu hình ứng dụng](env.sh.template)
