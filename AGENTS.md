# AGENTS.md

Gói Cloudron cho **img.chip**: công cụ nội bộ gỡ dấu hiện (MI-GAN) và metadata AI (C2PA, EXIF/XMP, IPTC) khỏi ảnh bằng thư viện
[`remove-ai-watermarks`](https://github.com/wiltodelta/remove-ai-watermarks) 0.83.2. Ảnh kết quả lưu ở một bucket S3; ảnh gốc chỉ nằm ở
`/tmp/aiimages/<việc>/` trong lúc xử lý rồi bị xoá. Đọc trước khi sửa.

Repo này và image trên GHCR là **public**: không secret, không dữ liệu khách, không tên miền, IP, tên bucket, endpoint hay đường dẫn hạ tầng
nội bộ nào được vào repo, image, CI hay log.

## Bố cục

| Đường dẫn | Việc |
|---|---|
| `server/app/` | FastAPI: API `/api/*`, SSE, hàng chờ (`jobqueue.py`), xử lý ảnh trong tiến trình con (`processor.py`), S3 (`storage.py`), SQLite (`db.py`), nhận tải lên theo luồng (`uploads.py`), dọn tạm (`housekeeping.py`), Google Drive: link công khai bằng API key và Shared Drive bằng service account `GDRIVE_SA_JSON_B64`: đọc để nhập, ghi để «Lên Drive» (upload resumable, kiểm MD5, không sửa hay xoá gì đã có trên Drive) (`gdrive.py`) |
| `server/requirements.lock`, `requirements-dev.lock` | Phụ thuộc ghim đủ (image cài bằng `--no-deps`); bản dev thêm pytest và moto |
| `server/dev.sh` | Chạy API cục bộ với S3 giả (moto), xem mục Phát triển |
| `server/tools/bench.py` | Đo thời gian và RSS đỉnh mỗi ảnh để chỉnh `BASE_MB`/`SLOT_MB` |
| `web/` | Giao diện React 19 + Vite; `npm test` chạy test `node:test` của `src/*.test.js` |
| `start.sh` | Entrypoint: tạo `/app/data/db` và `env.sh` lần đầu, nạp `env.sh` (môi trường thắng), `chown`, chạy uvicorn bằng `gosu cloudron` |
| `cleanup-tmp.sh` | Addon `scheduler` (phút 17 mỗi giờ): xoá thư mục tạm cũ hơn 1 giờ không thuộc việc đang chờ hay đang chạy |
| `env.sh.template` | Thiết lập không bí mật, giá trị riêng để trống |
| `tests/` | pytest (moto S3, thư viện thật trên ảnh mẫu upstream ghim theo commit) |
| `test/` | `smoke.sh` (chạy image như Cloudron: root chỉ đọc, tmpfs), `check-image-secrets.sh` (cổng tên secret, có `--self-test`), `version-tag.sh` (có đẩy tag phiên bản hay không) |
| `.githooks/` | `pre-commit` và `pre-push` chạy gitleaks |
| `screenshots/` | Ảnh cho `mediaLinks` của manifest (dữ liệu mẫu) |

## Luật secret (bắt buộc)

1. Không key nào trong repo, `Dockerfile` (`ENV`, `ARG`, `--build-arg`), layer image, `CloudronManifest.json`, `CloudronVersions.json`,
   fixture test hay log CI. Key S3 chỉ đến từ `cloudron env set` sau khi cài. Smoke và test chỉ dùng giá trị giả.
2. Mỗi bản clone bật hook trước commit đầu tiên: `git config core.hooksPath .githooks`. Cần `gitleaks` đúng bản ghim trong
   `.github/workflows/build.yml` (`GITLEAKS_VERSION`, có checksum). CI chạy sau khi mã đã lên GitHub, nên hook ở máy là chốt chặn trước khi lộ.
3. CI chặn việc đẩy image khi một cổng hỏng: gitleaks quét toàn bộ lịch sử; trufflehog quét toàn image (kết quả verified/unknown) và quét
   chặt tệp của gói; `check-image-secrets.sh` kiểm tên biến kiểu `*KEY*`, `*SECRET*`, `*TOKEN*`, `*PASSWORD*` trong lịch sử và cấu
   hình image, sau khi tự kiểm và chứng minh nó chặn được một image thử có `ENV S3_SECRET_KEY`.
4. Lỡ lộ: thu hồi key ở nhà cung cấp S3 ngay, tạo key mới, chạy lại `cloudron env set`. Viết lại lịch sử git không đủ vì image public có thể
   đã bị kéo về.

## Phát triển

- `server/dev.sh`: API ở `127.0.0.1:${API_PORT:-8000}`, moto S3 ở `127.0.0.1:${S3_PORT:-9000}`, Origin `${ORIGIN:-http://localhost:5173}`
  (Vite proxy `/api` sang API; chạy Vite với cùng `API_PORT` khi API không ở 8000). Lần đầu tự tạo `.venv`. Trạng thái nằm ở `.dev-<API_PORT>/` và được làm mới mỗi lần chạy; stack ở cổng khác
  không bị đụng. Cổng bận thì script dừng, không tự đổi cổng.
- `DEV_FAKE_DRIVE=1 server/dev.sh`: Google Drive giả (không mạng, không key thật; tab «Shared Drive» có các drive giả với key sinh lúc chạy, một drive chỉ xem) để thử hộp «Từ Google Drive» và «Lên Drive» (hai thư mục
  mặc định giả cho ảnh và video, tắt bằng `DEV_DRIVE_NO_DEFAULTS=1`); link mẫu ghi trong `server/tools/dev_drive.py`.
- `S3_OFF=1 server/dev.sh`: không có S3, để thử màn «Chưa cấu hình S3». `DEV_RELOAD=1`: tự khởi động lại khi `server/app` đổi (mặc định
  tắt; tắt máy chủ luôn giới hạn 3 giây).
- Một stack dev mỗi checkout và mỗi người dùng. Cần thử song song thì dùng bản chép hoặc worktree riêng với cổng riêng, và tắt sạch sau đó
  (`ss -ltnp 'sport = :<cổng>'` để tìm tiến trình).
- Test: `flock -n /tmp/imgchip-pytest.lock timeout 600 .venv/bin/python -m pytest -q tests` (không chạy chồng nhiều lượt); `cd web &&
  npm test && npm run build`.
- Đích trình duyệt: **iOS 15.4+** (thuộc tính `inert` chỉ có từ 15.5: thanh chọn nhiều ẩn còn đặt `aria-hidden` và bỏ focus khi bị Tab vào) (Safari 15.4+; iPhone cũ nhất đang dùng chạy iOS 15.5). `<dialog>`/`showModal`, `dvh`, `:has`, Web Locks
  đều có từ 15.4, nên không polyfill. `web/vite.config.js` đặt `build.target` và `build.cssTarget` cho Safari/iOS 15.4, Chrome/Edge/Firefox 100. Không bỏ hai dòng này: đích mặc định của Vite 8 là Safari 16.4, khi đó bộ nén CSS viết lại
  `(max-width: …)` thành dạng range `(width <= …)` mà Safari cũ bỏ qua. `web/src/build-css.test.js` (trong `npm test`) build thử và hỏng
  nếu CSS có media/container query dạng range, `@container`, nesting chưa hạ, `color-mix()`, `:has()`, hoặc `dvh`/`svh`/`lvh` không có giá trị
  `vh` dự phòng ngay trước trong cùng luật; và nếu JS có regex lookbehind (Safari 16.4).
- Không để worker mồ côi: worker xử lý ảnh tự thoát khi tiến trình cha chết, và `JobQueue.close()` dừng hẳn chúng. Sau một lượt test, kiểm
  không còn tiến trình `multiprocessing.spawn` có PPID 1: `ps -eo pid,ppid,args | awk '$2==1 && /spawn_main/'`.

## Phát hành

1. Một commit `chore: release X.Y.Z` nâng `version` trong `CloudronManifest.json`, `VERSION` trong `server/app/config.py` (test giữ hai
   số khớp nhau) và thêm mục đầu `CHANGELOG`.
   Từ bản 0.2.7, mục `CHANGELOG` của mỗi bản viết **tiếng Việt, câu đầy đủ**, vì Cloudron hiện nguyên đoạn này trong hộp «Update» cho người
   bấm cập nhật. Kể cho nhân viên thấy bản đó sửa lỗi gì và tối ưu gì (giao diện, chuyển động, tốc độ, xử lý ảnh, hàng chờ…). Dòng CI hay
   thay đổi kỹ thuật thuần gom ngắn ở cuối mục. Không sửa mục của các bản cũ.
2. Push `main`. CI chạy đủ cổng rồi đẩy `ghcr.io/mydalat/cloudron-img-chip:X.Y.Z-<sha>`. Tag `X.Y.Z` chỉ do lượt push làm đổi phiên bản
   đẩy (`test/version-tag.sh` so với `github.event.before`), và không bao giờ bị dời. Digest in ở Summary của lượt CI.
3. Ghi bản mới vào `CloudronVersions.json` bằng CLI, không viết tay:
   `cloudron versions add --image ghcr.io/mydalat/cloudron-img-chip@sha256:<digest> --state published` (hoặc `--state testing` để thử trước),
   rồi `cloudron versions verify` **phải đạt**.
4. Trước khi commit, xem `git status` và `git diff`: `cloudron versions add` chèn `mediaLinks` giả vào manifest nếu manifest thiếu trường
   này. Chỉ commit `CloudronVersions.json` (`chore: publish X.Y.Z in CloudronVersions.json`).
5. Gói image trên GHCR phải ở chế độ public để Cloudron kéo được.

## Cài, cập nhật, rollback trên Cloudron

- Cài: dashboard Cloudron → *Install Community App* → URL raw của `CloudronVersions.json` trên nhánh `main` của repo này. Đặt Access cho
  người dùng Cloudron (addon `proxyAuth` chặn trước mọi đường dẫn trừ health check). RAM tối thiểu 1,5 GB, chỉnh trên Cloudron; số ảnh xử lý
  song song tính lại từ RAM và CPU mỗi lần khởi động.
- Cấu hình sau khi cài: điền `/app/data/env.sh` (endpoint, region, bucket, giới hạn), đặt key bằng
  `cloudron env set --app <tên miền hoặc id app> S3_ACCESS_KEY=… S3_SECRET_KEY=…`, rồi khởi động lại app. Biến đặt bằng `cloudron env set`
  thắng dòng cùng tên trong `env.sh`, kể cả dòng trống. Thiếu key thì app vẫn chạy và báo «Chưa cấu hình S3».
- Cập nhật: Cloudron đọc `CloudronVersions.json`, tự sao lưu trước khi cập nhật.
- Rollback: khôi phục bản sao lưu Cloudron tạo trước lần cập nhật (Backups của app). Một bản hỏng đã đăng thì
  `cloudron versions revoke --version X.Y.Z` (mặc định là bản mới nhất), `cloudron versions verify`, commit, rồi phát hành bản sửa với số mới.

## Git

Conventional commits, không dòng attribution AI. Danh tính commit đặt repo-local. Chỉ `git add` đúng đường dẫn mình sửa. Commit và push sau
mỗi lượt đã kiểm.
