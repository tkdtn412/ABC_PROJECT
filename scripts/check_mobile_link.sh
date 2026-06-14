#!/usr/bin/env bash
set -euo pipefail
LOCAL_URL="${LOCAL_URL:-http://127.0.0.1:9510/}"
PUBLIC_URL="${1:-${PUBLIC_URL:-}}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

check_html() {
  local url="$1"
  local label="$2"
  local out="$TMP_DIR/${label}.html"
  curl -fsS --max-time 15 "$url" >"$out"
  grep -q 'ABC_PROJECT 모바일 테스트' "$out"
  grep -q 'app.js' "$out"
  grep -q '도로 위험 이벤트 대시보드' "$out"
  grep -q 'hazard-filters' "$out"
  grep -q 'event-detail' "$out"
  echo "PASS ${label}: ${url}"
}

check_json() {
  local base_url="$1"
  local label="$2"
  local out="$TMP_DIR/${label}.json"
  curl -fsS --max-time 15 "${base_url%/}/privacy_safe_analysis.json" >"$out"
  python3 -m json.tool "$out" >"$TMP_DIR/${label}.pretty.json"
  python3 - "$out" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert data["privacy_mode"] == "synthetic_public_demo"
assert data["public_artifacts_contain_real_camera_frames"] is False
assert data["risk_summary"]["events_publishable"] is True
assert data["risk_summary"]["contains_real_camera_pixels"] is False
assert data["incidents"], "expected at least one incident"
assert all(item["publishable"] is True for item in data["incidents"])
assert all(item["contains_real_camera_pixels"] is False for item in data["incidents"])
print("PASS json privacy aggregate checks")
PY
}

check_assets() {
  local base_url="$1"
  local label="$2"
  curl -fsS --max-time 15 "${base_url%/}/app.js" >"$TMP_DIR/${label}.js"
  curl -fsS --max-time 15 "${base_url%/}/synthetic_road_preview.svg" >"$TMP_DIR/${label}.svg"
  grep -q 'PRIVACY-SAFE SYNTHETIC DEMO' "$TMP_DIR/${label}.svg"
  echo "PASS ${label} assets: app.js + synthetic SVG"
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

echo "== local mobile page =="
check_html "$LOCAL_URL" "local"
check_json "$LOCAL_URL" "local"
check_assets "$LOCAL_URL" "local"
check_no_public_media_files

if [ -n "$PUBLIC_URL" ]; then
  echo "== public mobile page =="
  check_html "$PUBLIC_URL" "public"
  check_json "$PUBLIC_URL" "public"
  check_assets "$PUBLIC_URL" "public"
fi

echo "privacy_check=PASS synthetic/aggregate-only mobile artifacts; no camera pixels inspected or uploaded"
