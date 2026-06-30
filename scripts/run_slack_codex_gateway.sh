#!/usr/bin/env bash
set -euo pipefail

ROOT="/home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4"
cd "$ROOT"

if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
  python3 -m venv "$ROOT/.venv"
fi

if ! "$ROOT/.venv/bin/python" -c 'import slack_sdk' >/dev/null 2>&1; then
  "$ROOT/.venv/bin/python" -m pip install slack_sdk
fi

exec "$ROOT/.venv/bin/python" "$ROOT/scripts/slack_codex_gateway.py" "$@"
