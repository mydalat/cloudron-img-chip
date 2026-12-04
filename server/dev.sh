#!/bin/bash
# Local backend for interface work: moto S3 server (in memory) + the API with auto-reload. Never uses real keys.
#   server/dev.sh            API on 127.0.0.1:8000, S3 on 127.0.0.1:9000, Origin http://localhost:5173 (Vite)
#   S3_OFF=1 server/dev.sh   no S3 at all: /api/status reports s3_configured=false (the "S3 not configured" screen)
#   DEV_FAKE_DRIVE=1 server/dev.sh   Google Drive import against a fake Drive (server/tools/dev_drive.py lists the links)
#   DEV_RELOAD=1 server/dev.sh   restart the API when server/app changes (off by default: a reload waits on open
#                                event streams; shutdown is capped at 3 s either way)
# Env overrides: API_PORT, S3_PORT, ORIGIN, SLOTS, VENV. State lives in .dev-<API_PORT>/; the S3 server keeps objects in
# memory only, so that stack's database is reset on every start to stay consistent with it. Other ports are untouched.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VENV="${VENV:-${ROOT}/.venv}"
API_PORT="${API_PORT:-8000}"
# State per API port: several dev stacks (people, agents, test runs) never touch each other's database or scratch.
DEV="${ROOT}/.dev-${API_PORT}"
S3_PORT="${S3_PORT:-9000}"

S3_OFF="${S3_OFF:-0}"
PORTS=("${API_PORT}")
[[ "${S3_OFF}" == 1 ]] || PORTS+=("${S3_PORT}")
for port in "${PORTS[@]}"; do
  if ss -ltnH "sport = :${port}" | grep -q .; then
    echo "port ${port} is already in use; stop the old dev server first (ss -ltnp 'sport = :${port}')" >&2
    exit 1
  fi
done

if [[ ! -x "${VENV}/bin/moto_server" ]]; then
  echo "==> creating ${VENV}"
  python3 -m venv "${VENV}"
  "${VENV}/bin/pip" install -q --no-deps -r "${ROOT}/server/requirements.lock" -r "${ROOT}/server/requirements-dev.lock"
fi

rm -rf "${DEV}"
mkdir -p "${DEV}/tmp"
export CLOUDRON_APP_ORIGIN="${ORIGIN:-http://localhost:5173}"
export TMP_DIR="${DEV}/tmp" DB_PATH="${DEV}/app.db" WEB_DIR="${ROOT}/web/dist" SLOTS="${SLOTS:-2}"

if [[ "${S3_OFF}" == 1 ]]; then
  export S3_ENDPOINT= S3_REGION= S3_BUCKET= S3_PREFIX= S3_ACCESS_KEY= S3_SECRET_KEY=
  echo "==> S3_OFF=1: no S3 server, the app reports s3_configured=false"
else
  "${VENV}/bin/moto_server" -H 127.0.0.1 -p "${S3_PORT}" > "${DEV}/moto.log" 2>&1 &
  MOTO_PID=$!
  trap 'kill ${MOTO_PID} 2>/dev/null || true' EXIT INT TERM
  export S3_ENDPOINT="http://127.0.0.1:${S3_PORT}" S3_REGION=us-east-1 S3_BUCKET=dev-images S3_PREFIX=
  export S3_ACCESS_KEY=dev-local S3_SECRET_KEY=dev-local
  for _ in $(seq 1 50); do
    curl -s -o /dev/null "${S3_ENDPOINT}" && break
    sleep 0.2
  done
  "${VENV}/bin/python" - <<'EOF'
import os, boto3
s3 = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT"], region_name="us-east-1",
                  aws_access_key_id="dev-local", aws_secret_access_key="dev-local")
s3.create_bucket(Bucket="dev-images")
s3.put_bucket_versioning(Bucket="dev-images", VersioningConfiguration={"Status": "Suspended"})
print("==> moto S3 ready, bucket dev-images (versioning suspended)")
EOF
fi

echo "==> API http://127.0.0.1:${API_PORT}  (Origin ${CLOUDRON_APP_ORIGIN}, ${SLOTS} slots)"
cd "${ROOT}/server"
RELOAD=()
[[ "${DEV_RELOAD:-0}" == 1 ]] && RELOAD=(--reload --reload-dir "${ROOT}/server/app")
APP=app.main:app
[[ "${DEV_FAKE_DRIVE:-0}" == 1 ]] && APP=tools.dev_drive:app
"${VENV}/bin/uvicorn" "${APP}" --host 127.0.0.1 --port "${API_PORT}" --timeout-graceful-shutdown 3 "${RELOAD[@]}"
