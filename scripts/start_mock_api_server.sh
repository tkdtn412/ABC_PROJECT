#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8010}"
EVENT_FEED_MODE="${EVENT_FEED_MODE:-synthetic}"
ENABLE_LIVE_CAMERA="${ENABLE_LIVE_CAMERA:-0}"
CAMERA_INDEX="${CAMERA_INDEX:-0}"

if [[ "$HOST" != "127.0.0.1" && "$HOST" != "localhost" && ( "$ENABLE_LIVE_CAMERA" == "1" || "$ENABLE_LIVE_CAMERA" == "true" ) ]]; then
  echo "Refusing live camera on non-loopback bind; keep real frames loopback-only" >&2
  exit 1
fi

cd "$ROOT_DIR"
args=(--host "$HOST" --port "$PORT" --event-feed-mode "$EVENT_FEED_MODE")
if [[ -n "${PRIVATE_CAPTURE_DIR:-}" ]]; then
  args+=(--private-capture-dir "$PRIVATE_CAPTURE_DIR")
fi
if [[ -n "${PRIVATE_AGGREGATE_EVENTS_PATH:-}" ]]; then
  args+=(--aggregate-events-path "$PRIVATE_AGGREGATE_EVENTS_PATH")
fi
if [[ "$ENABLE_LIVE_CAMERA" == "1" || "$ENABLE_LIVE_CAMERA" == "true" ]]; then
  args+=(--enable-live-camera)
fi
if [[ -n "$CAMERA_INDEX" ]]; then
  args+=(--camera-index "$CAMERA_INDEX")
fi
echo "Event feed mode: ${EVENT_FEED_MODE}"
exec python3 -m mock_api.server "${args[@]}"
