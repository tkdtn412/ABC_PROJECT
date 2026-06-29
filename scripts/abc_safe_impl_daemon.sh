#!/usr/bin/env bash
set -u

ROOT="/home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4"
PROMPT_FILE="$ROOT/scripts/abc_safe_impl_daemon_prompt.md"
LOG_DIR="$ROOT/logs/daemon"
LOCK_FILE="$ROOT/runtime/abc_safe_impl_daemon.lock"
STOP_FILE="$ROOT/runtime/abc_safe_impl_daemon.stop"
SLEEP_SECONDS="${ABC_SAFE_IMPL_DAEMON_SLEEP:-120}"
RUN_TIMEOUT_SECONDS="${ABC_SAFE_IMPL_DAEMON_RUN_TIMEOUT:-900}"

mkdir -p "$LOG_DIR" "$ROOT/runtime"
cd "$ROOT"

printf '%s daemon_start sleep=%s timeout=%s\n' "$(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M:%S KST')" "$SLEEP_SECONDS" "$RUN_TIMEOUT_SECONDS" | tee -a "$LOG_DIR/daemon.log"

while true; do
  if [[ -f "$STOP_FILE" ]]; then
    printf '%s stop_file_seen exiting\n' "$(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M:%S KST')" | tee -a "$LOG_DIR/daemon.log"
    exit 0
  fi

  stamp="$(TZ=Asia/Seoul date '+%Y%m%d_%H%M%S_KST')"
  run_log="$LOG_DIR/run_${stamp}.log"
  printf '%s cycle_start log=%s\n' "$(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M:%S KST')" "$run_log" | tee -a "$LOG_DIR/daemon.log"

  (
    flock -n 9 || { echo "another cycle is already running; skip"; exit 0; }
    timeout "$RUN_TIMEOUT_SECONDS" hermes chat \
      --profile manager \
      --source abc-road-cctv-daemon \
      --skills background-processor-harness \
      --toolsets terminal,file,skills \
      --max-turns 60 \
      --quiet \
      --query "$(cat "$PROMPT_FILE")"
  ) 9>"$LOCK_FILE" >"$run_log" 2>&1
  rc=$?

  printf '%s cycle_end rc=%s log=%s\n' "$(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M:%S KST')" "$rc" "$run_log" | tee -a "$LOG_DIR/daemon.log"
  sleep "$SLEEP_SECONDS"
done
