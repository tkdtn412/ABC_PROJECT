#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-9510}"
EVENT_FEED_MODE="${EVENT_FEED_MODE:-synthetic}"
ALLOW_PUBLIC_BIND="${ALLOW_PUBLIC_BIND:-0}"
ENABLE_LIVE_CAMERA="${ENABLE_LIVE_CAMERA:-0}"
CAMERA_INDEX="${CAMERA_INDEX:-0}"
REQUIRE_LIVE_CAMERA_READINESS="${REQUIRE_LIVE_CAMERA_READINESS:-1}"
if [[ "$HOST" != "127.0.0.1" && "$HOST" != "localhost" && "$ALLOW_PUBLIC_BIND" != "1" ]]; then
  echo "Refusing non-loopback bind without ALLOW_PUBLIC_BIND=1" >&2
  exit 1
fi
if [[ "$HOST" != "127.0.0.1" && "$HOST" != "localhost" && ( "$ENABLE_LIVE_CAMERA" == "1" || "$ENABLE_LIVE_CAMERA" == "true" ) ]]; then
  echo "Refusing live camera on non-loopback bind; keep real frames loopback-only" >&2
  exit 1
fi
echo "Serving ABC_PROJECT mobile dashboard + mock API on http://${HOST}:${PORT}/"
echo "Canonical API: http://${HOST}:${PORT}/api/v1/road-hazard-events"
echo "Private capture status API: http://${HOST}:${PORT}/api/v1/private-capture-status"
echo "Event feed mode: ${EVENT_FEED_MODE}"
args=(--host "$HOST" --port "$PORT" --event-feed-mode "$EVENT_FEED_MODE")
if [[ -n "${PRIVATE_CAPTURE_DIR:-}" ]]; then
  args+=(--private-capture-dir "$PRIVATE_CAPTURE_DIR")
fi
if [[ -n "${PRIVATE_AGGREGATE_EVENTS_PATH:-}" ]]; then
  args+=(--aggregate-events-path "$PRIVATE_AGGREGATE_EVENTS_PATH")
fi
if [[ "$ENABLE_LIVE_CAMERA" == "1" || "$ENABLE_LIVE_CAMERA" == "true" ]]; then
  if [[ "$REQUIRE_LIVE_CAMERA_READINESS" != "0" ]]; then
    python3 scripts/check_live_camera_readiness.py --camera-index "$CAMERA_INDEX" --probe-camera >/tmp/abc_project_live_camera_readiness.json
  fi
  args+=(--enable-live-camera --camera-index "$CAMERA_INDEX")
fi
python3 -m mock_api.server "${args[@]}"
