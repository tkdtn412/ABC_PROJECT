#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON_BIN:-python3}"
VENV_DIR="${VENV_DIR:-.venv}"

if [[ "$VENV_DIR" == /* || "$VENV_DIR" == *..* ]]; then
  echo "Refusing unsafe virtual environment location" >&2
  exit 1
fi

if [[ ! -d "$VENV_DIR" ]]; then
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

"$VENV_DIR/bin/python" -m pip install --upgrade pip
"$VENV_DIR/bin/python" -m pip install -r requirements-local-camera.txt

READINESS_JSON="$($VENV_DIR/bin/python scripts/check_live_camera_readiness.py)"
READINESS_JSON="$READINESS_JSON" "$VENV_DIR/bin/python" - <<'PY'
import json
import os
payload = json.loads(os.environ["READINESS_JSON"])
checks = payload.get("checks", {})
privacy = payload.get("privacy", {})
if payload.get("status") != "opencv_ready_probe_not_requested":
    raise SystemExit(f"unexpected readiness status: {payload.get('status')}")
if privacy.get("contains_real_camera_pixels") is not False or privacy.get("contains_private_paths") is not False or privacy.get("publishes_frame_files") is not False:
    raise SystemExit("readiness output privacy flags are unsafe")
print(json.dumps({
    "status": payload["status"],
    "opencv_available": checks.get("opencv_available"),
    "camera_probe_requested": checks.get("camera_probe_requested"),
    "privacy": {
        "contains_real_camera_pixels": privacy.get("contains_real_camera_pixels"),
        "contains_private_paths": privacy.get("contains_private_paths"),
        "publishes_frame_files": privacy.get("publishes_frame_files"),
        "publishable": privacy.get("publishable"),
    },
}, ensure_ascii=False, sort_keys=True))
PY

echo "Local camera environment ready. For private loopback startup probing only: ${VENV_DIR}/bin/python scripts/check_live_camera_frames.py --camera-index 0 --min-frames 20 --target-frames 30"
