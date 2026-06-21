#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8010}"
EVENT_FEED_MODE="${EVENT_FEED_MODE:-synthetic}"
ENABLE_LIVE_CAMERA="${ENABLE_LIVE_CAMERA:-0}"
CAMERA_INDEX="${CAMERA_INDEX:-0}"
CAMERA_SOURCE="${CAMERA_SOURCE:-index}"
CAMERA_BRIDGE_URL="${CAMERA_BRIDGE_URL:-}"
MODEL_PATH="${MODEL_PATH:-models/yolo11n.onnx}"
MODEL_CONFIDENCE_THRESHOLD="${MODEL_CONFIDENCE_THRESHOLD:-0.40}"
MODEL_INPUT_SIZE="${MODEL_INPUT_SIZE:-640}"
LIVE_DETECTOR_TARGET_FPS="${LIVE_DETECTOR_TARGET_FPS:-1.0}"
REQUIRE_CAMERA_BRIDGE_READINESS="${REQUIRE_CAMERA_BRIDGE_READINESS:-1}"

if [[ "$HOST" != "127.0.0.1" && "$HOST" != "localhost" && ( "$ENABLE_LIVE_CAMERA" == "1" || "$ENABLE_LIVE_CAMERA" == "true" ) ]]; then
  echo "Refusing live camera on non-loopback bind; keep real frames loopback-only" >&2
  exit 1
fi

cd "$ROOT_DIR"
if [[ -x ".venv/bin/python" && "${PYTHON_BIN:-python3}" == "python3" ]]; then
  PYTHON_BIN=".venv/bin/python"
fi
args=(--host "$HOST" --port "$PORT" --event-feed-mode "$EVENT_FEED_MODE")
if [[ -n "${PRIVATE_CAPTURE_DIR:-}" ]]; then
  args+=(--private-capture-dir "$PRIVATE_CAPTURE_DIR")
fi
if [[ -n "${PRIVATE_AGGREGATE_EVENTS_PATH:-}" ]]; then
  args+=(--aggregate-events-path "$PRIVATE_AGGREGATE_EVENTS_PATH")
fi
if [[ -n "$MODEL_PATH" ]]; then
  args+=(--model-path "$MODEL_PATH" --model-confidence-threshold "$MODEL_CONFIDENCE_THRESHOLD" --model-input-size "$MODEL_INPUT_SIZE" --live-detector-target-fps "$LIVE_DETECTOR_TARGET_FPS")
fi
if [[ "$ENABLE_LIVE_CAMERA" == "1" || "$ENABLE_LIVE_CAMERA" == "true" ]]; then
  if [[ "$CAMERA_SOURCE" != "index" && "$CAMERA_SOURCE" != "bridge_url" ]]; then
    echo "Refusing unsupported live camera source" >&2
    exit 1
  fi
  if [[ "$CAMERA_SOURCE" == "bridge_url" ]]; then
    if [[ -z "$CAMERA_BRIDGE_URL" ]]; then
      echo "Refusing bridge camera source without local bridge readiness configuration" >&2
      exit 1
    fi
    if [[ "$REQUIRE_CAMERA_BRIDGE_READINESS" != "0" ]]; then
      "$PYTHON_BIN" scripts/check_windows_wsl_camera_bridge_readiness.py --bridge-url "$CAMERA_BRIDGE_URL" --frames "${CAMERA_BRIDGE_FRAMES:-3}" >/tmp/abc_project_camera_bridge_readiness.json
    fi
    args+=(--enable-live-camera --camera-source bridge_url --camera-bridge-url "$CAMERA_BRIDGE_URL")
  else
    args+=(--enable-live-camera --camera-source index)
  fi
fi
if [[ -n "$CAMERA_INDEX" ]]; then
  args+=(--camera-index "$CAMERA_INDEX")
fi
echo "Event feed mode: ${EVENT_FEED_MODE}"
exec "$PYTHON_BIN" -m mock_api.server "${args[@]}"
