#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8010}"

cd "$ROOT_DIR"
exec python3 -m mock_api.server --host "$HOST" --port "$PORT"
