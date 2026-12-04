#!/bin/bash
# smoke.sh: run the image the way Cloudron does and check it. Fake S3 values only, never real keys.
#   test/smoke.sh <image>
# Read-only root filesystem, tmpfs /run and /tmp, /app/data as a volume. Every check fails the script when it is false.
set -euo pipefail
IMAGE="${1:?usage: test/smoke.sh <image>}"
WORK="$(mktemp -d)"
NAME="img-chip-smoke-${WORK##*.}"
PORT="${SMOKE_PORT:-${WT_PORT_9:-18000}}"
CID_FILE="${WORK}/container-id"

remove_owned() {
  if [[ -s "${CID_FILE}" ]]; then
    docker rm -f "$(cat "${CID_FILE}")" >/dev/null
    rm -f "${CID_FILE}"
  fi
}
cleanup() { remove_owned || true; sudo rm -rf "${WORK}" 2>/dev/null || true; }
trap cleanup EXIT

logs() { timeout 10 docker logs "${NAME}" 2>&1; }
check() {  # check <description> <command...>
  local what="$1"; shift
  if "$@"; then echo "ok: ${what}"; else echo "FAIL: ${what}"; logs | tail -40; exit 1; fi
}
run() {  # run <data dir> [extra docker args...]
  local data="$1"; shift
  remove_owned
  docker run -d --cidfile "${CID_FILE}" --name "${NAME}" --read-only \
    --tmpfs /run:rw,exec,mode=755 --tmpfs /tmp:rw,exec,mode=1777 \
    -v "${data}":/app/data "$@" \
    -e CLOUDRON_APP_ORIGIN=https://img.example.com -e CLOUDRON_APP_DOMAIN=img.example.com \
    -p 127.0.0.1:${PORT}:8000 "${IMAGE}" >/dev/null
}
wait_ready() {
  for i in $(seq 1 60); do
    if [[ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${PORT}/api/health")" == 200 ]]; then
      echo "ready after ${i}s"; return 0
    fi
    if ! docker ps -q -f name="^${NAME}$" | grep -q .; then echo "container exited"; logs | tail -50; return 1; fi
    sleep 1
  done
  echo "not ready after 60s"; logs | tail -80; return 1
}
no_log_match() {
  logs > "${WORK}/smoke.log" || return 1
  ! grep -iE "$1" "${WORK}/smoke.log"
}
no_errors() { no_log_match 'Traceback|read-only file system|permission denied'; }
status_field() { curl -s "http://127.0.0.1:${PORT}/api/status" | jq -r ".$1"; }
# The app runs as cloudron; root in the container lacks CAP_SYS_PTRACE and cannot read another user's environ.
app_env() { docker exec -u cloudron "${NAME}" sh -c 'tr "\0" "\n" < /proc/1/environ' | sed -n "s/^$1=//p"; }
expect_env() {  # expect_env <name> <value>: non-secret settings only
  local got; got="$(app_env "$1")"
  [[ "${got}" == "$2" ]] || { echo "  $1 is [${got}], expected [$2]"; return 1; }
}
http_code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

media_tools() {
  timeout 60 docker exec -i -u cloudron "${NAME}" /bin/sh -eu <<'MEDIA_CHECK'
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cd "$work"
ff=/usr/bin/ffmpeg
probe=/usr/bin/ffprobe
"$ff" -hide_banner -filters > filters
for filter in loudnorm showwavespic zscale tonemap blackdetect freezedetect volumedetect ssim; do
  grep -Eq "[[:space:]]${filter}[[:space:]]" filters || { echo "Missing FFmpeg filter: $filter"; exit 1; }
done

# Exercise the runtime codecs and muxers, including the PCM filters used before AAC encoding.
"$ff" -nostdin -hide_banner -loglevel error -f lavfi -i testsrc2=s=128x96:r=12:d=1 \
  -f lavfi -i sine=sample_rate=48000:duration=1 -map 0:v -map 1:a \
  -vf format=yuv420p -af 'loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000:resampler=soxr' \
  -c:v libx264 -threads 1 -c:a aac -ac 2 -ar 48000 -movflags +faststart clip.mp4
test "$("$probe" -v error -select_streams v:0 -show_entries stream=codec_name -of csv=p=0 clip.mp4)" = h264
test "$("$probe" -v error -select_streams a:0 -show_entries stream=codec_name -of csv=p=0 clip.mp4)" = aac
"$ff" -nostdin -v error -i clip.mp4 -map 0:a:0 -c:a copy clip.m4a
"$ff" -nostdin -v error -i clip.m4a -filter_complex 'showwavespic=s=480x120' -frames:v 1 -c:v libwebp wave.webp
test "$("$probe" -v error -select_streams v:0 -show_entries stream=width -of csv=p=0 wave.webp)" = 480
"$ff" -nostdin -v error -xerror -i clip.mp4 -vf blackdetect,freezedetect -af volumedetect -f null -
MEDIA_CHECK
}

echo "=== scenario 1: no S3 settings"
D1="${WORK}/data1"; mkdir -p "${D1}"
run "${D1}"
wait_ready
check "status reports s3_configured=false" test "$(status_field s3_configured)" = false
check "status reports gdrive_enabled=false without a key" test "$(status_field gdrive_enabled)" = false
check "UI / answers 200" test "$(http_code "http://127.0.0.1:${PORT}/")" = 200
check "sqlite file exists" docker exec "${NAME}" test -f /app/data/db/app.db
check "env.sh created" docker exec "${NAME}" test -f /app/data/env.sh
check "env.sh holds no key names" docker exec "${NAME}" sh -c '! grep -E "^(S3_(ACCESS|SECRET)_KEY|GDRIVE_API_KEY|GDRIVE_SA_JSON_B64)" /app/data/env.sh'
check "/tmp/aiimages writable by the app user" docker exec -u cloudron "${NAME}" sh -c 'echo x > /tmp/aiimages/probe && rm /tmp/aiimages/probe'
docker exec -u cloudron "${NAME}" sh -c 'df -h /tmp | tail -1'
check "MI-GAN loads offline as the app user" docker exec -u cloudron "${NAME}" /app/code/venv/bin/python -c "from remove_ai_watermarks.region_eraser import _MIGAN_REPO, _MIGAN_FILE; from huggingface_hub import hf_hub_download; import onnxruntime; onnxruntime.InferenceSession(hf_hub_download(_MIGAN_REPO, _MIGAN_FILE), providers=['CPUExecutionProvider'])"
check "FFmpeg encodes and probes H.264, AAC and WebP as the app user" media_tools
check "yt-dlp loads offline" docker exec -u cloudron "${NAME}" /app/code/venv/bin/python -m yt_dlp --version
docker stats --no-stream --format 'memory at rest: {{.MemUsage}}' "${NAME}"
check "no errors in the log" no_errors
sum_before=$(sudo sha256sum "${D1}/env.sh")
docker restart "${NAME}" >/dev/null
wait_ready
check "restart keeps env.sh" test "${sum_before}" = "$(sudo sha256sum "${D1}/env.sh")"

echo "=== scenario 2: S3 settings from the environment (cloudron env set) win over env.sh"
D2="${WORK}/data2"; mkdir -p "${D2}"
run "${D2}" -e S3_ENDPOINT=http://s3.invalid -e S3_BUCKET=smoke -e S3_ACCESS_KEY=smoke-fake-access -e S3_SECRET_KEY=smoke-fake-secret \
  -e GDRIVE_API_KEY=smoke-fake-gdrive -e MAX_UPLOAD_MB=99 -e SMOKE_ONE=smoke= -e SMOKE_MID=a=b=c -e SMOKE_PAD==pad==
wait_ready
check "status reports s3_configured=true" test "$(status_field s3_configured)" = true
check "status reports gdrive_enabled=true with a (fake) key" test "$(status_field gdrive_enabled)" = true
check "environment beats the empty env.sh line" expect_env S3_ENDPOINT http://s3.invalid
check "environment beats the env.sh default" expect_env MAX_UPLOAD_MB 99
# Values ending in "=" (base64 padding, as a secret key can) must reach the app unchanged; non-secret stand-ins here.
check "a value ending in one '=' keeps it" expect_env SMOKE_ONE smoke=
check "a value with inner '=' is kept whole" expect_env SMOKE_MID a=b=c
check "a value with leading and trailing '==' is kept whole" expect_env SMOKE_PAD =pad==
check "key values never reach the log" no_log_match smoke-fake-
check "database migrated" docker exec "${NAME}" test -s /app/data/db/app.db
check "POST without Origin is 403" test "$(http_code -X POST -H 'Content-Type: application/json' -d '{"name":"x"}' "http://127.0.0.1:${PORT}/api/folders")" = 403
check "POST with the app Origin is 201" test "$(http_code -X POST -H 'Origin: https://img.example.com' -H 'Content-Type: application/json' -d '{"name":"Smoke"}' "http://127.0.0.1:${PORT}/api/folders")" = 201
check "no errors in the log" no_errors

echo "=== scenario 3: settings only in env.sh still apply"
D3="${WORK}/data3"; mkdir -p "${D3}"
printf 'S3_ENDPOINT=http://s3.from-file.invalid\nS3_BUCKET=from-file\nMAX_UPLOAD_MB=12\n' > "${D3}/env.sh"
run "${D3}" -e S3_ACCESS_KEY=smoke-fake-access -e S3_SECRET_KEY=smoke-fake-secret
wait_ready
check "env.sh fills unset variables" expect_env S3_BUCKET from-file
check "env.sh value for an unset limit applies" expect_env MAX_UPLOAD_MB 12
check "status reports s3_configured=true" test "$(status_field s3_configured)" = true

echo "SMOKE OK"
