#!/usr/bin/env bash
set -euo pipefail

# Start only the current ABC_PROJECT harness. This script intentionally excludes
# the legacy /home/jjy_laptop/hrd/ABC_ROAD_CCTV_PROJECT harness tree.
ROOT="/home/jjy_laptop/hrd/ABC_PROJECT/project_file"
LEGACY_ROOT="/home/jjy_laptop/hrd/ABC_ROAD_CCTV_PROJECT"
cd "$ROOT"

mkdir -p logs runtime

# Stop legacy harness processes and duplicate current local servers/tunnels.
pkill -f "${LEGACY_ROOT}.*/scripts/status_dashboard.py" 2>/dev/null || true
pkill -f "${LEGACY_ROOT}.*/scripts/background_processor.py" 2>/dev/null || true
pkill -f "cloudflared tunnel.*127.0.0.1:9520" 2>/dev/null || true
pkill -f "mock_api.server --host 127.0.0.1 --port 9510" 2>/dev/null || true
pkill -f "mock_api.server --host 0.0.0.0 --port 9510" 2>/dev/null || true
pkill -f "cloudflared tunnel.*127.0.0.1:9510" 2>/dev/null || true
pkill -f "scripts/status_dashboard.py --host 0.0.0.0 --port 9520" 2>/dev/null || true
pkill -f "scripts/background_processor.py --interval 60" 2>/dev/null || true
sleep 1

# Start current-project-only processes. The mock API remains synthetic/aggregate-only.
python3 scripts/status_dashboard.py --host 0.0.0.0 --port 9520 > logs/current_status_dashboard.log 2>&1 &
python3 scripts/background_processor.py --interval 60 > logs/current_background_processor.log 2>&1 &
.venv/bin/python -m mock_api.server --host 127.0.0.1 --port 9510 --event-feed-mode synthetic --model-path models/yolo11n.onnx --model-confidence-threshold 0.40 --model-input-size 640 --live-detector-target-fps 1.0 > logs/current_mock_api_9510.log 2>&1 &

cat <<MSG
ABC_PROJECT current-only harness started.
root=$ROOT
legacy_excluded=$LEGACY_ROOT
local_app=http://127.0.0.1:9510/project
local_hermes=http://127.0.0.1:9510/hermes
local_harness=http://127.0.0.1:9520/
MSG
