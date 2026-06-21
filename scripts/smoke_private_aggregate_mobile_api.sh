#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

MIN_CONFIDENCE="${MIN_CONFIDENCE:-0.70}"
QUERY_MIN_CONFIDENCE="${QUERY_MIN_CONFIDENCE:-0.75}"
PORT="${PORT:-}"
TMP_DIR="$(mktemp -d)"
SERVER_PID=""

cleanup() {
  if [[ -n "$SERVER_PID" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

if [[ -z "$PORT" ]]; then
  PORT="$(python3 - <<'PY'
import socket
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
    sock.bind(("127.0.0.1", 0))
    print(sock.getsockname()[1])
PY
)"
fi

INPUT_PATH="${PRIVATE_AGGREGATE_INPUT:-$TMP_DIR/private_aggregate_sample.json}"
OUTPUT_PATH="$TMP_DIR/road_hazard_events.private_aggregate.json"
SERVER_LOG="$TMP_DIR/server.log"
HEALTH_JSON="$TMP_DIR/health.json"
STATUS_JSON="$TMP_DIR/private_capture_status.json"
EVENTS_JSON="$TMP_DIR/events.json"

if [[ -z "${PRIVATE_AGGREGATE_INPUT:-}" ]]; then
  python3 - "$INPUT_PATH" <<'PY'
import json
import sys
from pathlib import Path
sample = {
    "schema_version": "private-aggregate.v1",
    "generated_at": "2026-06-14T00:00:00+00:00",
    "privacy_mode": "private_aggregate_only",
    "incidents": [
        {"hazard_type": "pothole", "confidence": 0.92, "timestamp_ms": 1000, "road_segment_id": "redacted-segment-001"},
        {"hazard_type": "pothole", "confidence": 0.76, "timestamp_ms": 1450, "road_segment_id": "redacted-segment-001"},
        {"hazard_type": "fallen_object", "confidence": 0.83, "timestamp_ms": 2600, "road_segment_id": "redacted-segment-002"},
        {"hazard_type": "stopped_vehicle", "confidence": 0.68, "timestamp_ms": 4200, "road_segment_id": "redacted-segment-003"},
    ],
}
Path(sys.argv[1]).write_text(json.dumps(sample, ensure_ascii=False, indent=2), encoding="utf-8")
PY
fi

python3 scripts/adapt_private_aggregate_to_events.py \
  --input "$INPUT_PATH" \
  --output "$OUTPUT_PATH" \
  --min-confidence "$MIN_CONFIDENCE" \
  --merge-duplicates >/dev/null

python3 scripts/validate_api_contract.py --input "$OUTPUT_PATH" --skip-public-scan >/dev/null

EVENT_FEED_MODE=private_aggregate \
PRIVATE_AGGREGATE_EVENTS_PATH="$OUTPUT_PATH" \
PRIVATE_CAPTURE_DIR="${PRIVATE_CAPTURE_DIR:-}" \
HOST=127.0.0.1 \
PORT="$PORT" \
./scripts/start_mock_api_server.sh >"$SERVER_LOG" 2>&1 &
SERVER_PID="$!"

python3 - "$PORT" "$HEALTH_JSON" <<'PY'
import json
import sys
import time
import urllib.error
import urllib.request
port, output = sys.argv[1], sys.argv[2]
url = f"http://127.0.0.1:{port}/healthz"
last_error = None
for _ in range(80):
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if payload.get("status") == "ok":
            open(output, "w", encoding="utf-8").write(json.dumps(payload, ensure_ascii=False))
            raise SystemExit(0)
    except Exception as exc:  # noqa: BLE001 - retry startup probe
        last_error = exc
        time.sleep(0.1)
raise SystemExit("local-only server did not become ready") from last_error
PY

python3 - "$PORT" "$STATUS_JSON" "$EVENTS_JSON" <<'PY'
import json
import re
import sys
import urllib.request
from pathlib import Path

port, status_path, events_path = sys.argv[1:4]
base = f"http://127.0.0.1:{port}"
for url, output in [
    (f"{base}/api/v1/private-capture-status", status_path),
    (f"{base}/api/v1/road-hazard-events?min_confidence=0.75&merge_duplicates=true", events_path),
]:
    with urllib.request.urlopen(url, timeout=5) as response:
        body = response.read().decode("utf-8")
    Path(output).write_text(body, encoding="utf-8")

status = json.loads(Path(status_path).read_text(encoding="utf-8"))
events = json.loads(Path(events_path).read_text(encoding="utf-8"))
body = json.dumps({"status": status, "events": events}, ensure_ascii=False)
forbidden = re.compile(r"/home/|/mnt/|C:\\\\Users|ABC_PROJECT_PRIVATE|\.jpg|\.jpeg|\.png|\.bmp|\.webp|\.mp4|\.avi|\.mov|\.mkv|\.webm|file://|data:image/|Bearer\s+|ffmpeg\s+-f\s+dshow|v4l2|avfoundation", re.IGNORECASE)
if forbidden.search(body):
    raise SystemExit("public response leak check failed")
if status.get("schema_version") != "private-capture-status.v1":
    raise SystemExit("private capture status schema mismatch")
cap = status.get("capture_status", {})
if cap.get("published_pixels") != 0 or cap.get("path_redacted") is not True:
    raise SystemExit("private capture status is not aggregate/redacted only")
privacy = events.get("privacy", {})
if events.get("contract_version") != "road-hazard-events.v1":
    raise SystemExit("contract version mismatch")
if privacy.get("mode") != "private_aggregate_only":
    raise SystemExit("privacy mode mismatch")
if privacy.get("synthetic_or_aggregate_only") is not True or privacy.get("contains_real_camera_pixels") is not False or privacy.get("contains_private_paths") is not False or privacy.get("publishable") is not True:
    raise SystemExit("privacy flags mismatch")
if not events.get("events"):
    raise SystemExit("no publishable aggregate events returned")
for event in events["events"]:
    if event.get("source") != "private_aggregate_adapter":
        raise SystemExit("unexpected event source")
    if not re.fullmatch(r"agg-[0-9]{4}", event.get("event_id", "")):
        raise SystemExit("unexpected event id format")
    if event.get("confidence", -1) < 0.75:
        raise SystemExit("threshold filter did not apply")
if events.get("risk_summary", {}).get("incident_count") != len(events["events"]):
    raise SystemExit("risk summary count mismatch")
PY

if grep -Eqi '/home/|/mnt/|C:\\Users|ABC_PROJECT_PRIVATE|\.jpg|\.jpeg|\.png|\.bmp|\.webp|\.mp4|\.avi|\.mov|\.mkv|\.webm|file://|data:image/|Bearer[[:space:]]+|ffmpeg[[:space:]]+-f[[:space:]]+dshow|v4l2|avfoundation' "$SERVER_LOG"; then
  echo "FAIL smoke private aggregate mobile API: server log leak check failed" >&2
  exit 1
fi

printf 'PASS smoke private aggregate mobile API: local-only 127.0.0.1:%s returned private_aggregate_only events and redacted capture status\n' "$PORT"
