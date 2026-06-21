#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PYTHON_BIN="${PYTHON_BIN:-python3}"
if [[ -x ".venv/bin/python" && "${PYTHON_BIN:-python3}" == "python3" ]]; then
  PYTHON_BIN=".venv/bin/python"
fi
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-9510}"
EVENT_FEED_MODE="${EVENT_FEED_MODE:-synthetic}"
ALLOW_PUBLIC_BIND="${ALLOW_PUBLIC_BIND:-0}"
ALLOW_PUBLIC_LIVE_CAMERA="${ALLOW_PUBLIC_LIVE_CAMERA:-0}"
ENABLE_LIVE_CAMERA="${ENABLE_LIVE_CAMERA:-0}"
CAMERA_INDEX="${CAMERA_INDEX:-0}"
CAMERA_SOURCE="${CAMERA_SOURCE:-index}"
CAMERA_BRIDGE_URL="${CAMERA_BRIDGE_URL:-}"
MODEL_PATH="${MODEL_PATH:-models/yolo11n.onnx}"
MODEL_CONFIDENCE_THRESHOLD="${MODEL_CONFIDENCE_THRESHOLD:-0.40}"
MODEL_INPUT_SIZE="${MODEL_INPUT_SIZE:-640}"
MODEL_CLASS_NAMES="${MODEL_CLASS_NAMES:-}"
LIVE_DETECTOR_TARGET_FPS="${LIVE_DETECTOR_TARGET_FPS:-1.0}"
REQUIRE_LIVE_CAMERA_READINESS="${REQUIRE_LIVE_CAMERA_READINESS:-1}"
REQUIRE_CAMERA_BRIDGE_READINESS="${REQUIRE_CAMERA_BRIDGE_READINESS:-1}"
CAMERA_MIN_FRAMES="${CAMERA_MIN_FRAMES:-20}"
CAMERA_TARGET_FRAMES="${CAMERA_TARGET_FRAMES:-30}"
if [[ "$HOST" != "127.0.0.1" && "$HOST" != "localhost" && "$ALLOW_PUBLIC_BIND" != "1" ]]; then
  echo "Refusing non-loopback bind without ALLOW_PUBLIC_BIND=1" >&2
  exit 1
fi
if [[ "$HOST" != "127.0.0.1" && "$HOST" != "localhost" && ( "$ENABLE_LIVE_CAMERA" == "1" || "$ENABLE_LIVE_CAMERA" == "true" ) && "$ALLOW_PUBLIC_LIVE_CAMERA" != "1" ]]; then
  echo "Refusing live camera on non-loopback bind; set ALLOW_PUBLIC_LIVE_CAMERA=1 only for trusted LAN testing" >&2
  exit 1
fi
echo "Serving ABC_PROJECT mobile dashboard + mock API on http://${HOST}:${PORT}/"
echo "Canonical API: http://${HOST}:${PORT}/api/v1/road-hazard-events"
echo "Private capture status API: http://${HOST}:${PORT}/api/v1/private-capture-status"
echo "Event feed mode: ${EVENT_FEED_MODE}"
args=(--host "$HOST" --port "$PORT" --event-feed-mode "$EVENT_FEED_MODE")
if [[ "$ALLOW_PUBLIC_LIVE_CAMERA" == "1" ]]; then
  args+=(--allow-public-live-camera)
fi
if [[ -n "${PRIVATE_CAPTURE_DIR:-}" ]]; then
  args+=(--private-capture-dir "$PRIVATE_CAPTURE_DIR")
fi
if [[ -n "${PRIVATE_AGGREGATE_EVENTS_PATH:-}" ]]; then
  args+=(--aggregate-events-path "$PRIVATE_AGGREGATE_EVENTS_PATH")
fi
if [[ -n "$MODEL_PATH" ]]; then
  args+=(--model-path "$MODEL_PATH" --model-confidence-threshold "$MODEL_CONFIDENCE_THRESHOLD" --model-input-size "$MODEL_INPUT_SIZE" --live-detector-target-fps "$LIVE_DETECTOR_TARGET_FPS")
  if [[ -n "$MODEL_CLASS_NAMES" ]]; then
    args+=(--model-class-names "$MODEL_CLASS_NAMES")
  fi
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
    if [[ "$REQUIRE_LIVE_CAMERA_READINESS" != "0" ]]; then
      "$PYTHON_BIN" scripts/check_live_camera_frames.py \
        --camera-index "$CAMERA_INDEX" \
        --min-frames "$CAMERA_MIN_FRAMES" \
        --target-frames "$CAMERA_TARGET_FRAMES" \
        >/tmp/abc_project_live_camera_readiness.json
    fi
    args+=(--enable-live-camera --camera-source index --camera-index "$CAMERA_INDEX")
  fi
fi
"$PYTHON_BIN" -m mock_api.server "${args[@]}"
