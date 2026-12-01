#!/bin/bash
# Hourly scheduler task: remove scratch job directories older than one hour.
set -euo pipefail
cd /app/code/server
exec gosu cloudron:cloudron /app/code/venv/bin/python -m app.housekeeping
