#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-9510}"
echo "Serving ABC_PROJECT mobile dashboard + mock API on http://${HOST}:${PORT}/"
echo "Canonical API: http://${HOST}:${PORT}/api/v1/road-hazard-events"
python3 -m mock_api.server --host "$HOST" --port "$PORT"
