#!/bin/bash
# Hourly scheduler task: remove job directories older than one hour from the scratch area.
set -euo pipefail
find /tmp/aiimages -mindepth 1 -maxdepth 1 -mmin +60 -exec rm -rf {} + 2>/dev/null || true
