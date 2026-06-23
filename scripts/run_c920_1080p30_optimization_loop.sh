#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p runtime logs
SERVER_HOST="${ABC_C920_SERVER_HOST:-32.192.196.129}"
SERVER_PORT="${ABC_C920_SERVER_PORT:-9620}"
TARGET_FPS="${ABC_C920_TARGET_FPS:-29.0}"
STATUS=runtime/c920_optimization_loop_status.json

write_status() {
  python3 - "$STATUS" "$1" "$2" "$3" "$4" <<'PY'
import json, sys, datetime
path, state, candidate, fps, note = sys.argv[1:]
payload={"updated_at":datetime.datetime.now(datetime.timezone.utc).isoformat(),"state":state,"candidate":candidate,"measured_fps":float(fps or 0),"target_fps":29.0,"note":note}
open(path,"w",encoding="utf-8").write(json.dumps(payload,ensure_ascii=False,indent=2)+"\n")
PY
}

best_candidate=""
best_fps="0"
while true; do
  write_status testing json_base64_q10 "$best_fps" "testing existing stable JSON/base64 parallel sender"
  timeout 35s python3 scripts/c920_frame_uploader.py --server-url "http://${SERVER_HOST}:${SERVER_PORT}" --workers 24 --max-inflight 48 --log-every 300 --jpeg-quality 10 || true
  fps=$(python3 - <<'PY'
import json
from pathlib import Path
p=Path('runtime/c920_frame_uploader_status.json')
try: print(json.loads(p.read_text()).get('effective_upload_fps',0))
except Exception: print(0)
PY
)
  python3 - "$fps" "$best_fps" <<'PY' >/tmp/abc_c920_better
import sys
print('1' if float(sys.argv[1]) > float(sys.argv[2]) else '0')
PY
  if [ "$(cat /tmp/abc_c920_better)" = "1" ]; then best_fps="$fps"; best_candidate="json_base64_q10"; fi
  awk "BEGIN{exit !($fps >= $TARGET_FPS)}" && break || true

  write_status testing binary_copy "$best_fps" "testing binary JPEG POST sender"
  timeout 35s python3 scripts/c920_binary_sender.py --server-host "$SERVER_HOST" --server-port "$SERVER_PORT" --workers 32 --max-inflight 64 --status-every 300 --copy-camera-mjpeg || true
  fps=$(python3 - <<'PY'
import json
from pathlib import Path
p=Path('runtime/c920_binary_sender_status.json')
try: print(json.loads(p.read_text()).get('effective_upload_fps',0))
except Exception: print(0)
PY
)
  python3 - "$fps" "$best_fps" <<'PY' >/tmp/abc_c920_better
import sys
print('1' if float(sys.argv[1]) > float(sys.argv[2]) else '0')
PY
  if [ "$(cat /tmp/abc_c920_better)" = "1" ]; then best_fps="$fps"; best_candidate="binary_copy"; fi
  awk "BEGIN{exit !($fps >= $TARGET_FPS)}" && break || true

  write_status looping "$best_candidate" "$best_fps" "target not met; cooling down then retrying best-known candidates"
  sleep 10
done

write_status target_met "$best_candidate" "$best_fps" "target met; starting final dedicated sender"
if [ "$best_candidate" = "binary_copy" ]; then
  exec python3 scripts/c920_binary_sender.py --server-host "$SERVER_HOST" --server-port "$SERVER_PORT" --workers 32 --max-inflight 64 --status-every 300 --copy-camera-mjpeg
else
  exec python3 scripts/c920_frame_uploader.py --server-url "http://${SERVER_HOST}:${SERVER_PORT}" --workers 24 --max-inflight 48 --log-every 300 --jpeg-quality 10
fi
