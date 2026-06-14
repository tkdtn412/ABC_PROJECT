#!/usr/bin/env bash
set -euo pipefail
LOCAL_URL="${LOCAL_URL:-http://127.0.0.1:9510/}"
PUBLIC_URL="${1:-${PUBLIC_URL:-}}"

echo "== local mobile page =="
curl -fsS --max-time 5 "$LOCAL_URL" >/tmp/abc_mobile_local.html
if grep -q 'ABC_PROJECT 모바일 테스트' /tmp/abc_mobile_local.html; then
  echo "PASS local: $LOCAL_URL"
else
  echo "FAIL local content check: $LOCAL_URL" >&2
  exit 1
fi

if [ -n "$PUBLIC_URL" ]; then
  echo "== public mobile page =="
  curl -fsS --max-time 15 "$PUBLIC_URL" >/tmp/abc_mobile_public.html
  if grep -q 'ABC_PROJECT 모바일 테스트' /tmp/abc_mobile_public.html; then
    echo "PASS public: $PUBLIC_URL"
  else
    echo "FAIL public content check: $PUBLIC_URL" >&2
    exit 1
  fi
fi

echo "privacy_check=PASS static page check only; no camera pixels inspected or uploaded"
