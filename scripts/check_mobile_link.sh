#!/usr/bin/env bash
set -euo pipefail
LOCAL_URL="${LOCAL_URL:-http://127.0.0.1:9510/}"
PUBLIC_URL="${1:-${PUBLIC_URL:-}}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

FORBIDDEN_PATTERN='/home/|/mnt/|C:\\Users|ABC_PROJECT_PRIVATE|file://|Bearer |ffmpeg -f dshow|\.jpg|\.jpeg|\.png|\.bmp|\.webp|\.mp4|\.avi|\.mov|\.mkv|\.webm'

check_forbidden_patterns() {
  local file="$1"
  local label="$2"
  if grep -Eiq "$FORBIDDEN_PATTERN" "$file"; then
    echo "FAIL ${label}: public response contains forbidden private/media pattern" >&2
    exit 1
  fi
}

check_html() {
  local url="$1"
  local label="$2"
  local out="$TMP_DIR/${label}.html"
  curl -fsS --max-time 15 "$url" >"$out"
  grep -q 'ABC_PROJECT 브라우저 선택' "$out"
  grep -q '프로젝트 브라우저' "$out"
  grep -q '헤르메스 프로젝트 현황' "$out"
  grep -q '/project' "$out"
  grep -q '/hermes' "$out"
  grep -q '/api/v1/road-hazard-events' "$out"
  check_forbidden_patterns "$out" "${label} html"
  echo "PASS ${label}: ${url}"
}

check_api() {
  local base_url="$1"
  local label="$2"
  local out="$TMP_DIR/${label}.api.json"
  curl -fsS --max-time 15 "${base_url%/}/api/v1/road-hazard-events" >"$out"
  python3 -m json.tool "$out" >"$TMP_DIR/${label}.api.pretty.json"
  python3 - "$out" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert data["contract_version"] == "road-hazard-events.v1"
assert data["privacy"]["mode"] == "synthetic_public_demo"
assert data["privacy"]["synthetic_or_aggregate_only"] is True
assert data["privacy"]["contains_real_camera_pixels"] is False
assert data["privacy"]["contains_private_paths"] is False
assert data["privacy"]["publishable"] is True
assert data["events"], "expected at least one event"
assert data["risk_summary"]["incident_count"] == len(data["events"])
assert all(item["source"] == "synthetic_public_demo" for item in data["events"])
print("PASS canonical API privacy contract checks")
PY
  check_forbidden_patterns "$out" "${label} api"

  local filtered="$TMP_DIR/${label}.api.filtered.json"
  curl -fsS --max-time 15 "${base_url%/}/api/v1/road-hazard-events?severity=high&limit=3" >"$filtered"
  python3 - "$filtered" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert 1 <= len(data["events"]) <= 3
assert data["risk_summary"]["incident_count"] == len(data["events"])
assert all(item["severity"] == "high" for item in data["events"])
print("PASS canonical API filtered query checks")
PY
  check_forbidden_patterns "$filtered" "${label} filtered api"

  local thresholded="$TMP_DIR/${label}.api.thresholded.json"
  curl -fsS --max-time 15 "${base_url%/}/api/v1/road-hazard-events?min_confidence=0.75&merge_duplicates=true" >"$thresholded"
  python3 - "$thresholded" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert data["contract_version"] == "road-hazard-events.v1"
assert data["risk_summary"]["incident_count"] == len(data["events"])
assert all(item["confidence"] >= 0.75 for item in data["events"])
assert all(item["source"] == "synthetic_public_demo" for item in data["events"])
assert len({item["event_id"] for item in data["events"]}) == len(data["events"])
print("PASS confidence threshold + duplicate merge API checks")
PY
  check_forbidden_patterns "$thresholded" "${label} thresholded api"
}

check_project_status_api() {
  local base_url="$1"
  local label="$2"
  local out="$TMP_DIR/${label}.project_status.json"
  curl -fsS --max-time 15 "${base_url%/}/api/v1/project-status" >"$out"
  python3 -m json.tool "$out" >"$TMP_DIR/${label}.project_status.pretty.json"
  python3 - "$out" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert data["schema_version"] == "project-status.v1"
assert data["project"] == "ABC_PROJECT"
assert data["overall_status"] in {"working", "paused", "idle", "unknown"}
assert data["privacy"]["contains_real_camera_pixels"] is False
assert data["privacy"]["contains_private_paths"] is False
assert data["privacy"]["publishable"] is True
assert "automation" in data
assert "active_count" in data["automation"]
assert "paused_count" in data["automation"]
if data["overall_status"] == "paused":
    assert not any(task["status"] == "in_progress" for task in data["tasks"])
assert any(service["endpoint"] == "/api/v1/partner-road-alerts" for service in data["services"])
assert data["git"]["branch"]
print("PASS project status API checks")
PY
  check_forbidden_patterns "$out" "${label} project status api"
}

check_partner_alerts_api() {
  local base_url="$1"
  local label="$2"
  local out="$TMP_DIR/${label}.partner_alerts.json"
  curl -fsS --max-time 15 "${base_url%/}/api/v1/partner-road-alerts?audience=all&min_severity=medium&min_confidence=0.70&merge_duplicates=true&limit=5" >"$out"
  python3 -m json.tool "$out" >"$TMP_DIR/${label}.partner_alerts.pretty.json"
  python3 - "$out" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert data["contract_version"] == "partner-road-alerts.v1"
assert data["schema_version"] == "0.1.0"
assert data["feed_type"] == "partner_road_alerts"
assert data["audience"] == "all"
privacy = data["privacy"]
assert privacy["synthetic_or_aggregate_only"] is True
assert privacy["contains_real_camera_pixels"] is False
assert privacy["contains_private_paths"] is False
assert privacy["contains_private_filenames"] is False
assert privacy["contains_private_media_urls"] is False
assert privacy["contains_precise_gps"] is False
assert privacy["publishable"] is True
alerts = data["alerts"]
assert 1 <= len(alerts) <= 5
assert data["summary"]["alert_count"] == len(alerts)
assert all(item["severity"] in {"medium", "high"} for item in alerts)
assert all(item["confidence"] >= 0.70 for item in alerts)
assert all(item["source_event_ids"][0].startswith("syn-") for item in alerts)
assert all(item["status"] == "active" for item in alerts)
print("PASS partner road alerts API checks")
PY
  check_forbidden_patterns "$out" "${label} partner alerts api"
}

check_private_capture_status_api() {
  local base_url="$1"
  local label="$2"
  local out="$TMP_DIR/${label}.private_capture_status.json"
  curl -fsS --max-time 15 "${base_url%/}/api/v1/private-capture-status" >"$out"
  python3 -m json.tool "$out" >"$TMP_DIR/${label}.private_capture_status.pretty.json"
  python3 - "$out" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert data["schema_version"] == "private-capture-status.v1"
assert data["privacy"]["synthetic_or_aggregate_only"] is True
assert data["privacy"]["contains_real_camera_pixels"] is False
assert data["privacy"]["contains_private_paths"] is False
assert data["privacy"]["contains_private_filenames"] is False
assert data["privacy"]["contains_private_media_urls"] is False
assert data["privacy"]["contains_commands"] is False
assert data["privacy"]["publishes_frame_files"] is False
assert data["privacy"]["publishable"] is True
status = data["capture_status"]
assert status["path_redacted"] is True
assert status["published_pixels"] == 0
assert status["public_media_files"] == 0
assert isinstance(status["frame_count"], int) and status["frame_count"] >= 0
print("PASS private capture status aggregate privacy checks")
PY
  check_forbidden_patterns "$out" "${label} private capture status api"
}

check_assets() {
  local base_url="$1"
  local label="$2"
  curl -fsS --max-time 15 "${base_url%/}/app.js" >"$TMP_DIR/${label}.js"
  curl -fsS --max-time 15 "${base_url%/}/hermes-dashboard.js" >"$TMP_DIR/${label}.hermes_dashboard.js"
  curl -fsS --max-time 15 "${base_url%/}/synthetic_road_preview.svg" >"$TMP_DIR/${label}.svg"
  grep -q '/api/v1/road-hazard-events' "$TMP_DIR/${label}.js"
  grep -q '/api/v1/project-status' "$TMP_DIR/${label}.hermes_dashboard.js"
  grep -q '/api/v1/private-capture-status' "$TMP_DIR/${label}.js"
  grep -q '/api/v1/partner-road-alerts' "$TMP_DIR/${label}.js"
  grep -q 'assertPartnerAlertsPrivacySafe' "$TMP_DIR/${label}.js"
  grep -q 'buildPartnerAlertsEndpoint' "$TMP_DIR/${label}.js"
  grep -q 'hazard_type' "$TMP_DIR/${label}.js"
  grep -q 'severity' "$TMP_DIR/${label}.js"
  grep -q 'min_severity' "$TMP_DIR/${label}.js"
  grep -q 'min_confidence' "$TMP_DIR/${label}.js"
  grep -q 'merge_duplicates' "$TMP_DIR/${label}.js"
  grep -q 'renderStatus' "$TMP_DIR/${label}.hermes_dashboard.js"
  grep -q 'assertCaptureStatusPrivacySafe' "$TMP_DIR/${label}.js"
  grep -q 'PRIVACY-SAFE SYNTHETIC DEMO' "$TMP_DIR/${label}.svg"
  check_forbidden_patterns "$TMP_DIR/${label}.js" "${label} app.js"
  check_forbidden_patterns "$TMP_DIR/${label}.hermes_dashboard.js" "${label} hermes-dashboard.js"
  check_forbidden_patterns "$TMP_DIR/${label}.svg" "${label} svg"
  echo "PASS ${label} assets: app.js + synthetic SVG"
}

check_private_paths_blocked() {
  local base_url="$1"
  local label="$2"
  for path in '/../mock_api/server.py' '/.env' '/scripts/start_mock_api_server.sh'; do
    if curl -fsS --max-time 10 "${base_url%/}${path}" >"$TMP_DIR/${label}.blocked" 2>/dev/null; then
      echo "FAIL ${label}: private/static traversal path unexpectedly served: ${path}" >&2
      exit 1
    fi
  done
  echo "PASS ${label}: private/static traversal paths blocked"
}

check_cctv_stream_disabled() {
  local base_url="$1"
  local label="$2"
  local body="$TMP_DIR/${label}.cctv_stream.json"
  local headers="$TMP_DIR/${label}.cctv_stream.headers"
  local code
  code=$(curl -sS --max-time 15 -D "$headers" -o "$body" -w '%{http_code}' "${base_url%/}/api/v1/cctv-stream" || true)
  if [[ "$code" != "403" ]]; then
    echo "FAIL ${label}: cctv stream expected HTTP 403 while disabled, got ${code}" >&2
    exit 1
  fi
  if grep -Eiq 'multipart/x-mixed-replace|image/jpeg' "$headers" "$body"; then
    echo "FAIL ${label}: disabled cctv stream exposed MJPEG/image response markers" >&2
    exit 1
  fi
  python3 -m json.tool "$body" >"$TMP_DIR/${label}.cctv_stream.pretty.json"
  grep -q 'live camera stream is disabled' "$body"
  check_forbidden_patterns "$body" "${label} cctv disabled body"
  echo "PASS ${label}: cctv stream disabled by default and privacy-safe"
}

check_no_public_media_files() {
  if find mobile_test -maxdepth 1 -type f \( \
    -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.png' -o -iname '*.bmp' -o -iname '*.webp' -o \
    -iname '*.mp4' -o -iname '*.avi' -o -iname '*.mov' -o -iname '*.mkv' -o -iname '*.webm' \
  \) -print -quit | grep -q .; then
    echo "FAIL public camera/media file found in mobile_test" >&2
    exit 1
  fi
  python3 scripts/validate_mobile_artifacts.py
  echo "PASS no raster/video camera media files in mobile_test"
}

check_site() {
  local base_url="$1"
  local label="$2"
  check_html "$base_url" "$label"
  check_api "$base_url" "$label"
  check_project_status_api "$base_url" "$label"
  check_partner_alerts_api "$base_url" "$label"
  check_private_capture_status_api "$base_url" "$label"
  check_assets "$base_url" "$label"
  check_private_paths_blocked "$base_url" "$label"
  check_cctv_stream_disabled "$base_url" "$label"
}

echo "== local mobile page =="
check_site "$LOCAL_URL" "local"
check_no_public_media_files

if [ -n "$PUBLIC_URL" ]; then
  echo "== public mobile page =="
  check_site "$PUBLIC_URL" "public"
fi

echo "privacy_check=PASS same-origin synthetic/aggregate-only mobile API; no camera pixels inspected or uploaded"
