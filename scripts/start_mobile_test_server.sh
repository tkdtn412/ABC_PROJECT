#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PORT="${PORT:-9510}"
echo "Serving mobile_test on http://127.0.0.1:${PORT}/"
python3 -m http.server "$PORT" --bind 0.0.0.0 --directory mobile_test
