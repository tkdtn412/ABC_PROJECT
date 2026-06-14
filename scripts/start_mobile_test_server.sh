#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-9510}"
echo "Serving ABC_PROJECT mobile dashboard + mock API on http://${HOST}:${PORT}/"
echo "Canonical API: http://${HOST}:${PORT}/api/v1/road-hazard-events"
echo "Private capture status API: http://${HOST}:${PORT}/api/v1/private-capture-status"
args=(--host "$HOST" --port "$PORT")
if [[ -n "${PRIVATE_CAPTURE_DIR:-}" ]]; then
  args+=(--private-capture-dir "$PRIVATE_CAPTURE_DIR")
fi
python3 -m mock_api.server "${args[@]}"
