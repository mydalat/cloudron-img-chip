#!/bin/bash
# smoke.sh: run the image the way Cloudron does and check it. Fake S3 values only, never real keys.
#   test/smoke.sh <image>
# Read-only root filesystem, tmpfs /run and /tmp, /app/data as a volume.
set -euo pipefail
IMAGE="${1:?usage: test/smoke.sh <image>}"
NAME=img-chip-smoke
PORT=18000
WORK="$(mktemp -d)"
cleanup() { docker rm -f "${NAME}" >/dev/null 2>&1 || true; sudo rm -rf "${WORK}" 2>/dev/null || true; }
trap cleanup EXIT

run() {  # run <data dir> [extra docker args...]
  local data="$1"; shift
  docker rm -f "${NAME}" >/dev/null 2>&1 || true
  docker run -d --name "${NAME}" --read-only \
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
    if ! docker ps -q -f name="^${NAME}$" | grep -q .; then echo "container exited"; docker logs "${NAME}" | tail -50; return 1; fi
    sleep 1
  done
  echo "not ready after 60s"; docker logs "${NAME}" | tail -80; return 1
}
no_errors() {
  docker logs "${NAME}" 2>&1 | grep -iE 'Traceback|read-only file system|permission denied' && return 1 || echo "no errors"
}
status_field() { curl -s "http://127.0.0.1:${PORT}/api/status" | jq -r ".$1"; }

echo "=== scenario 1: no S3 keys"
D1="${WORK}/data1"; mkdir -p "${D1}"
run "${D1}"
wait_ready
[[ "$(status_field s3_configured)" == false ]] && echo "status reports s3_configured=false"
ui=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${PORT}/")
echo "UI /: ${ui}"; [[ "${ui}" == 200 ]]
docker exec "${NAME}" test -f /app/data/db/app.db && echo "sqlite file exists"
docker exec "${NAME}" test -f /app/data/env.sh && echo "env.sh created"
docker exec "${NAME}" sh -c '! grep -E "^S3_(ACCESS|SECRET)_KEY" /app/data/env.sh' && echo "env.sh holds no key names"
docker exec -u cloudron "${NAME}" sh -c 'echo x > /tmp/aiimages/probe && rm /tmp/aiimages/probe' && echo "/tmp/aiimages writable"
docker exec -u cloudron "${NAME}" sh -c 'df -h /tmp | tail -1'
# The MI-GAN model loads offline from the read-only image as the app user.
docker exec -u cloudron "${NAME}" /app/code/venv/bin/python -c "from remove_ai_watermarks.region_eraser import _MIGAN_REPO, _MIGAN_FILE; from huggingface_hub import hf_hub_download; import onnxruntime; onnxruntime.InferenceSession(hf_hub_download(_MIGAN_REPO, _MIGAN_FILE), providers=['CPUExecutionProvider']); print('MI-GAN loads offline')"
docker stats --no-stream --format 'memory at rest: {{.MemUsage}}' "${NAME}"
no_errors
sum_before=$(sudo sha256sum "${D1}/env.sh")
docker restart "${NAME}" >/dev/null
wait_ready
[[ "${sum_before}" == "$(sudo sha256sum "${D1}/env.sh")" ]] && echo "restart keeps env.sh"

echo "=== scenario 2: fake S3 keys from the environment"
D2="${WORK}/data2"; mkdir -p "${D2}"
run "${D2}" -e S3_ENDPOINT=http://s3.invalid -e S3_BUCKET=smoke -e S3_ACCESS_KEY=smoke-fake-access -e S3_SECRET_KEY=smoke-fake-secret
wait_ready
[[ "$(status_field s3_configured)" == true ]] && echo "status reports s3_configured=true"
docker exec "${NAME}" test -s /app/data/db/app.db && echo "database migrated"
code=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{"name":"x"}' "http://127.0.0.1:${PORT}/api/folders")
echo "POST without Origin: ${code}"; [[ "${code}" == 403 ]]
code=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Origin: https://img.example.com' -H 'Content-Type: application/json' -d '{"name":"Smoke"}' "http://127.0.0.1:${PORT}/api/folders")
echo "POST with the app Origin: ${code}"; [[ "${code}" == 201 ]]
if docker logs "${NAME}" 2>&1 | grep -F 'smoke-fake-'; then echo "key value leaked to logs"; exit 1; fi
no_errors

echo "SMOKE OK"
