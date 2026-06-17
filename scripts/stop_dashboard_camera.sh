#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

printf '[ABC_PROJECT] dashboard/camera/proxy 종료 중...\n'
ss -ltnp 2>/dev/null | awk '/:(9510)\b/ {print $NF}' | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | sort -u | xargs -r kill 2>/dev/null || true
if [[ -f /tmp/abc_project_dashboard_server.pid ]]; then
  kill "$(cat /tmp/abc_project_dashboard_server.pid)" 2>/dev/null || true
  rm -f /tmp/abc_project_dashboard_server.pid
fi
sleep 0.5
ss -ltnp 2>/dev/null | awk '/:(9510)\b/ {print $NF}' | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | sort -u | xargs -r kill -9 2>/dev/null || true
powershell.exe -NoProfile -Command "
  Get-CimInstance Win32_Process | Where-Object { \$_.CommandLine -match 'start_c920_windows_bridge_loop|abc_project_tcp_proxy_9511|ffmpeg' } | ForEach-Object { if (\$_.ProcessId -ne \$PID) { Stop-Process -Id \$_.ProcessId -Force -ErrorAction SilentlyContinue } }
  foreach (\$port in @(9511,8090)) {
    Get-NetTCPConnection -LocalPort \$port -State Listen,Established -ErrorAction SilentlyContinue |
      Where-Object { \$_.OwningProcess -and \$_.OwningProcess -ne 0 } |
      Select-Object -ExpandProperty OwningProcess -Unique |
      ForEach-Object { Stop-Process -Id \$_ -Force -ErrorAction SilentlyContinue }
  }
" >/dev/null 2>&1 || true
printf '[ABC_PROJECT] 종료 완료\n'
