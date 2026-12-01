#!/bin/bash
# Entrypoint. Runs as root for setup, then starts the app as the cloudron user.
# Writable state lives only in /app/data (backed up by Cloudron) and /tmp (scratch); the rest is read-only.
set -euo pipefail

DATA=/app/data
mkdir -p "${DATA}/db" /tmp/aiimages

# Operator settings, created once and never overwritten. S3 keys are not in this file: they come from `cloudron env set`.
if [[ ! -f "${DATA}/env.sh" ]]; then
  cp /app/pkg/env.sh.template "${DATA}/env.sh"
fi
set -a
# shellcheck source=/dev/null
source "${DATA}/env.sh"
set +a

# Cloudron backs up the SQLite file listed in the manifest and requires it to exist.
if [[ ! -f "${DATA}/db/app.db" ]]; then
  "${VENV}/bin/python" -c "import sqlite3; sqlite3.connect('${DATA}/db/app.db').close()"
fi

# Leftovers from a crash or a restart: images never stay on disk.
rm -rf /tmp/aiimages/* 2>/dev/null || true

# Cloudron does not preserve ownership across restarts or restores: assert it on every boot.
chown -R cloudron:cloudron "${DATA}" /tmp/aiimages

exec gosu cloudron:cloudron "${VENV}/bin/uvicorn" app.main:app \
  --app-dir /app/code/server --host 0.0.0.0 --port 8000 \
  --proxy-headers --forwarded-allow-ips '*' --no-server-header --timeout-graceful-shutdown 3
