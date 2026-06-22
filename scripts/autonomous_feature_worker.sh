#!/usr/bin/env bash
set -u
PROJECT="${PROJECT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
SESSION_NAME="${SESSION_NAME:-abc_road_feature_dev}"
PROMPT_FILE="$PROJECT/runtime/autonomous_feature_worker_prompt.md"
STOP_FILE="$PROJECT/runtime/${SESSION_NAME}.stop"
DEADLINE_FILE="$PROJECT/runtime/${SESSION_NAME}.deadline_epoch"
LOCK_FILE="$PROJECT/runtime/${SESSION_NAME}.lock"
STATUS_FILE="$PROJECT/runtime/${SESSION_NAME}_status.json"
ITERATION_SECONDS="${ITERATION_SECONDS:-2700}"
TOTAL_HOURS="${TOTAL_HOURS:-6}"
# AWS t3.small user namespaces/bubblewrap can fail with
# `bwrap: loopback: Failed RTM_NEWADDR`, which makes Codex spin quickly without
# editing. Default the server worker to full filesystem access so the autonomous
# loop can actually inspect/edit/test in this isolated project checkout.
CODEX_SANDBOX="${CODEX_SANDBOX:-danger-full-access}"

cd "$PROJECT" || exit 1
mkdir -p logs runtime

if [ ! -f "$DEADLINE_FILE" ]; then
  echo $(( $(date +%s) + TOTAL_HOURS * 3600 )) > "$DEADLINE_FILE"
fi

write_status() {
  local state="$1"; shift
  local msg="$*"
  python3 - "$STATUS_FILE" "$state" "$msg" <<'PY'
import json, sys
from datetime import datetime, timezone
path, state, msg = sys.argv[1:4]
data = {"state": state, "message": msg, "updated_at": datetime.now(timezone.utc).isoformat()}
open(path, 'w', encoding='utf-8').write(json.dumps(data, ensure_ascii=False, indent=2))
PY
}

restart_live_server_if_safe() {
  local reason="$1"
  echo "=== live restart check: $reason $(date) ===" | tee -a "$LOG"
  if python3 -m py_compile app/server.py app/db.py app/detector.py app/event_policy.py scripts/camera_sender.py 2>&1 | tee -a "$LOG"; then
    echo "py_compile ok; restarting live app server on :9620" | tee -a "$LOG"
    if systemctl --user list-unit-files abc-road-app-server.service >/dev/null 2>&1; then
      pkill -f 'python3 -m app.server --host 0.0.0.0 --port 9620' 2>/dev/null || true
      systemctl --user restart abc-road-app-server.service 2>&1 | tee -a "$LOG" || true
    else
      pkill -f 'python3 -m app.server --host 0.0.0.0 --port 9620' 2>/dev/null || true
      sleep 1
      python3 -m app.server --host 0.0.0.0 --port 9620 >> logs/local_mvp_server_restart.log 2>&1 &
    fi
    sleep 3
    for url in \
      http://127.0.0.1:9620/api/health \
      http://127.0.0.1:9620/api/summary \
      http://127.0.0.1:9620/api/dashboard-state \
      http://127.0.0.1:9520/api/status; do
      echo "live smoke $url" | tee -a "$LOG"
      timeout 5 curl -sS -o /tmp/abc_live_smoke_body -w 'http_code=%{http_code} time=%{time_total}\n' "$url" 2>&1 | tee -a "$LOG"
    done
    write_status running "live server restarted after $reason"
  else
    echo "py_compile failed; live server not restarted" | tee -a "$LOG"
    write_status running "live restart skipped: py_compile failed after $reason"
  fi
}

if ! command -v codex >/dev/null 2>&1; then
  write_status failed "codex CLI not found"
  echo "codex CLI not found" >&2
  exit 127
fi

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  write_status blocked "another autonomous feature worker is already running"
  echo "Another autonomous feature worker is already running" >&2
  exit 1
fi

LOG="logs/${SESSION_NAME}_$(date +%Y%m%d_%H%M%S).log"
echo "=== ${SESSION_NAME} started $(date) ===" | tee -a "$LOG"
write_status running "started; log=$LOG"

iter=0
while [ "$(date +%s)" -lt "$(cat "$DEADLINE_FILE")" ]; do
  if [ -f "$STOP_FILE" ]; then
    echo "STOP file found: $STOP_FILE" | tee -a "$LOG"
    write_status stopped "stop file found"
    break
  fi
  iter=$((iter + 1))
  echo "\n=== iteration $iter start $(date) ===" | tee -a "$LOG"
  write_status running "iteration $iter coding"

  timeout "${ITERATION_SECONDS}"s codex exec \
    --cd "$PROJECT" \
    --sandbox "$CODEX_SANDBOX" \
    --skip-git-repo-check \
    - < "$PROMPT_FILE" 2>&1 | tee -a "$LOG"
  CODEX_STATUS=${PIPESTATUS[0]}
  echo "=== iteration $iter codex exit=$CODEX_STATUS $(date) ===" | tee -a "$LOG"

  if [ "$CODEX_STATUS" -eq 0 ]; then
    # Reflect newly implemented dashboard/API features quickly. Full tests still
    # gate commit/push below, but syntax-safe code can be live-smoked immediately.
    restart_live_server_if_safe "iteration $iter codex changes"
  fi

  echo "=== verification iteration $iter $(date) ===" | tee -a "$LOG"
  python3 -m unittest discover -s tests -v 2>&1 | tee -a "$LOG"
  TEST_STATUS=${PIPESTATUS[0]}
  echo "=== tests exit=$TEST_STATUS $(date) ===" | tee -a "$LOG"
  git status -sb --untracked-files=all 2>&1 | tee -a "$LOG"
  git diff --stat 2>&1 | tee -a "$LOG"

  if [ "$TEST_STATUS" -eq 0 ]; then
    restart_live_server_if_safe "iteration $iter tests passed"
    echo "=== safe commit/push iteration $iter $(date) ===" | tee -a "$LOG"
    CURRENT_BRANCH="$(git branch --show-current 2>/dev/null || true)"
    if [ "$CURRENT_BRANCH" != "auto/abc-road-cctv-feature-dev" ]; then
      git switch -c auto/abc-road-cctv-feature-dev 2>/dev/null || git switch auto/abc-road-cctv-feature-dev 2>&1 | tee -a "$LOG"
    fi

    # Stage only repo-safe source/docs/tests/scripts. Never stage logs, local_storage,
    # runtime status files, DBs, frames/videos, model artifacts, .env, or credentials.
    git add \
      .env.example \
      AGENTS.md \
      ai_docs \
      app \
      scripts \
      tests \
      하네스계획.MD 하네스_요약.md 사용자용_하네스_요약본.md \
      2>&1 | tee -a "$LOG" || true

    if git diff --cached --quiet; then
      echo "No safe staged changes to commit." | tee -a "$LOG"
    else
      git commit -m "feat: advance local CCTV MVP automation" 2>&1 | tee -a "$LOG"
      COMMIT_STATUS=${PIPESTATUS[0]}
      if [ "$COMMIT_STATUS" -eq 0 ]; then
        git push -u origin auto/abc-road-cctv-feature-dev 2>&1 | tee -a "$LOG"
        PUSH_STATUS=${PIPESTATUS[0]}
        echo "push exit=$PUSH_STATUS" | tee -a "$LOG"
      else
        echo "commit exit=$COMMIT_STATUS; skipping push" | tee -a "$LOG"
      fi
    fi
  else
    echo "Tests failed; skipping auto commit/push for iteration $iter." | tee -a "$LOG"
  fi
  write_status running "iteration $iter done; codex=$CODEX_STATUS tests=$TEST_STATUS"

  # Short pause prevents tight restart loops while keeping work continuous.
  sleep 20
done

echo "=== ${SESSION_NAME} ended $(date) ===" | tee -a "$LOG"
write_status ended "ended; log=$LOG"
