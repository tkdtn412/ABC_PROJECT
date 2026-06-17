#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
mkdir -p logs/live_server

PORT_SERVER=9510
PORT_PROXY=9511
PORT_BRIDGE=8090
CAMERA_NAME="${CAMERA_NAME:-HD Pro Webcam C920}"
WIDTH="${WIDTH:-640}"
HEIGHT="${HEIGHT:-480}"
FPS="${FPS:-30}"

log() { printf '[ABC_PROJECT] %s\n' "$*"; }

wifi_ip="$(powershell.exe -NoProfile -Command 'Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -eq "Wi-Fi" -and $_.IPAddress -notlike "169.254*" } | Select-Object -First 1 -ExpandProperty IPAddress' 2>/dev/null | tr -d '\r' | tail -n 1)"
if [[ -z "$wifi_ip" ]]; then
  wifi_ip="$(powershell.exe -NoProfile -Command 'Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike "169.254*" -and $_.IPAddress -ne "127.0.0.1" } | Select-Object -First 1 -ExpandProperty IPAddress' 2>/dev/null | tr -d '\r' | tail -n 1)"
fi
if [[ -z "$wifi_ip" ]]; then
  echo 'Windows Wi-Fi IPv4 주소를 찾지 못했습니다.' >&2
  exit 1
fi

wsl_ip="$(hostname -I | awk '{print $1}')"
win_wsl_ip="$(ip route | awk '/default/ {print $3; exit}')"
bridge_url="http://${win_wsl_ip}:${PORT_BRIDGE}/feed.mjpg"
url="http://${wifi_ip}:${PORT_PROXY}/project?autostart=1"

log "기존 9510/9511/8090 서버와 카메라 브리지를 정리합니다."
ss -ltnp 2>/dev/null | awk -v p=":${PORT_SERVER}" '$4 ~ p {print $NF}' | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | sort -u | xargs -r kill 2>/dev/null || true
sleep 0.5
ss -ltnp 2>/dev/null | awk -v p=":${PORT_SERVER}" '$4 ~ p {print $NF}' | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | sort -u | xargs -r kill -9 2>/dev/null || true
powershell.exe -NoProfile -Command "
  Get-CimInstance Win32_Process | Where-Object { \$_.CommandLine -match 'start_c920_windows_bridge_loop|abc_project_tcp_proxy_9511|ffmpeg' } | ForEach-Object { if (\$_.ProcessId -ne \$PID) { Stop-Process -Id \$_.ProcessId -Force -ErrorAction SilentlyContinue } }
  foreach (\$port in @(${PORT_PROXY},${PORT_BRIDGE})) {
    Get-NetTCPConnection -LocalPort \$port -State Listen,Established -ErrorAction SilentlyContinue |
      Where-Object { \$_.OwningProcess -and \$_.OwningProcess -ne 0 } |
      Select-Object -ExpandProperty OwningProcess -Unique |
      ForEach-Object { Stop-Process -Id \$_ -Force -ErrorAction SilentlyContinue }
  }
" >/dev/null 2>&1 || true
sleep 1

log "Windows C920 MJPEG 브리지를 시작합니다."
bridge_script_win="$(wslpath -w scripts/start_c920_windows_bridge_loop.ps1)"
bridge_log="logs/live_server/oneclick_bridge_$(date +%Y%m%d_%H%M%S).log"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$bridge_script_win" -CameraName "$CAMERA_NAME" -Port "$PORT_BRIDGE" -Width "$WIDTH" -Height "$HEIGHT" -Fps "$FPS" -BindAddress "0.0.0.0" >"$bridge_log" 2>&1 &
echo $! > /tmp/abc_project_camera_bridge.pid

log "카메라 브리지 프레임을 확인합니다."
ready=0
for i in {1..12}; do
  if .venv/bin/python scripts/check_windows_wsl_camera_bridge_readiness.py --bridge-url "$bridge_url" --frames 3 >/tmp/abc_project_bridge_ready.json 2>/tmp/abc_project_bridge_ready.err; then
    ready=1
    break
  fi
  sleep 1
 done
if [[ "$ready" != "1" ]]; then
  echo '카메라 브리지가 프레임을 읽지 못했습니다. Windows에서 카메라를 쓰는 앱을 닫거나 USB를 다시 연결하세요.' >&2
  cat /tmp/abc_project_bridge_ready.json 2>/dev/null || true
  exit 2
fi

model_path="runs/cpu_road_hazard/combined_20k_balanced_candidate30_img320_b1_from_candidate10/weights/best.onnx"
model_input="320"
model_conf="0.25"
model_class_names="crack,pothole,road_obstacle,wildlife_gorani,wildlife_boar,manhole,barrier,traffic_safety_facility,road_facility_damage"
target_fps="0.7"
if [[ ! -f "$model_path" ]]; then
  model_path="models/yolo11n.onnx"
  model_input="640"
  model_conf="0.40"
  model_class_names=""
  target_fps="1.0"
fi

log "WSL 대시보드 서버를 시작합니다."
server_log="logs/live_server/oneclick_server_$(date +%Y%m%d_%H%M%S).log"
nohup env \
  HOST=0.0.0.0 \
  PORT=${PORT_SERVER} \
  ALLOW_PUBLIC_BIND=1 \
  ALLOW_PUBLIC_LIVE_CAMERA=1 \
  EVENT_FEED_MODE=synthetic \
  ENABLE_LIVE_CAMERA=1 \
  CAMERA_SOURCE=bridge_url \
  CAMERA_BRIDGE_URL="$bridge_url" \
  CAMERA_BRIDGE_FRAMES=3 \
  MODEL_PATH="$model_path" \
  MODEL_INPUT_SIZE="$model_input" \
  MODEL_CONFIDENCE_THRESHOLD="$model_conf" \
  MODEL_CLASS_NAMES="$model_class_names" \
  LIVE_DETECTOR_TARGET_FPS="$target_fps" \
  ./scripts/start_mobile_test_server.sh >"$server_log" 2>&1 &
echo $! > /tmp/abc_project_dashboard_server.pid

for i in {1..20}; do
  if curl -fsS --max-time 2 "http://127.0.0.1:${PORT_SERVER}/healthz" >/dev/null; then
    break
  fi
  sleep 1
  if [[ "$i" == "20" ]]; then
    echo "WSL 서버 시작 실패. 로그: $server_log" >&2
    tail -80 "$server_log" >&2 || true
    exit 3
  fi
 done

log "현재 PC와 다른 기기 공통 접속 프록시를 시작합니다."
cp scripts/abc_project_tcp_proxy_9511.ps1 /mnt/c/Users/Public/abc_project_tcp_proxy_9511.ps1
proxy_log="logs/live_server/oneclick_proxy_$(date +%Y%m%d_%H%M%S).log"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File 'C:\Users\Public\abc_project_tcp_proxy_9511.ps1' -TargetHost "$wsl_ip" -ListenPort "$PORT_PROXY" -TargetPort "$PORT_SERVER" >"$proxy_log" 2>&1 &
echo $! > /tmp/abc_project_proxy.pid

for i in {1..20}; do
  if curl -fsS --max-time 2 "http://${wifi_ip}:${PORT_PROXY}/healthz" >/dev/null; then
    break
  fi
  sleep 1
  if [[ "$i" == "20" ]]; then
    echo "Windows 프록시 시작 실패: http://${wifi_ip}:${PORT_PROXY}/healthz" >&2
    exit 4
  fi
 done

log "브라우저를 엽니다: ${url}"
powershell.exe -NoProfile -Command "Start-Process '${url}'" >/dev/null 2>&1 || true
printf '\n대시보드 링크(현재 PC/다른 기기 공통):\n%s\n\n' "$url"
printf '카메라가 자동으로 열립니다. 테스트가 끝나면 종료 명령:\ncd %s && bash scripts/stop_dashboard_camera.sh\n' "$ROOT"
