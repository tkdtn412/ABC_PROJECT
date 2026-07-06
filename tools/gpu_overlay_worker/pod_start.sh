#!/usr/bin/env bash
# 팟 부팅 스크립트: 워커 다운로드·의존성·cloudflared 스트림 터널·CPU 등록·워커 실행.
# 팟 dockerStartCmd가 env(TUN·CPU_FWD·CPU_REG·CPU_TOKEN·U217)를 설정하고 이 스크립트를 받아 실행한다.
# RunPod HTTP 프록시가 불안정(런타임 미등록 403)하므로 팟이 자체 cloudflared로 HTTPS 스트림을 공개하고 CPU에 등록한다.
cd /workspace
echo "[pod] 의존성 설치"
pip install -q ultralytics opencv-python-headless 2>&1 | tail -1
echo "[pod] 워커 다운로드"
curl -sL "$TUN/downloads/gpu-worker.py" -o worker.py

echo "[pod] cloudflared 설치 + 8775 스트림 터널"
curl -sL https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -o /usr/local/bin/cloudflared
chmod +x /usr/local/bin/cloudflared
nohup cloudflared tunnel --url http://127.0.0.1:8775 --no-autoupdate > /workspace/cf.log 2>&1 &

echo "[pod] 워커 실행(백그라운드)"
export YOLO_MODEL_PATH=yolo11s.pt YOLO_IMGSZ=960 YOLO_CONF=0.30 GPU_FRAME_PROCESS_CONCURRENCY=3 OBSTACLE_HEURISTIC_ENABLED=0
export OVERLAY_MAX_WIDTH=720 OVERLAY_JPEG_QUALITY=60
export OPENCV_FFMPEG_CAPTURE_OPTIONS='reconnect;1|reconnect_streamed;1|reconnect_delay_max;2|http_persistent;1|multiple_requests;1|timeout;10000000'
nohup python worker.py --host 0.0.0.0 --port 8775 --gpu-node-id runpod-h100-jp \
  --cpu-forward-url "$CPU_FWD" --cpu-token "$CPU_TOKEN" \
  --hls-source '20=https://sejongn2.kr/weblive/live/20221118000000002006/index.m3u8' \
  --hls-source '34=https://sejongn2.kr/weblive/live/20220727000000000028/index.m3u8' \
  --hls-source "217=$U217" \
  --hls-fps 30 --forward-workers 3 > /workspace/worker.log 2>&1 &

echo "[pod] cloudflared URL 확보 대기"
SU=""
for i in $(seq 1 40); do
  SU=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' /workspace/cf.log | tail -1)
  [ -n "$SU" ] && break
  sleep 3
done
echo "[pod] stream url: $SU"

echo "[pod] CPU에 스트림 URL 등록"
for i in $(seq 1 12); do
  R=$(curl -s -X POST "$CPU_REG" -H "Authorization: Bearer $CPU_TOKEN" -H "Content-Type: application/json" --data "{\"stream_base_url\":\"$SU\"}")
  echo "[pod] register: $R"
  echo "$R" | grep -q '"accepted": *true' && break
  sleep 5
done

echo "[pod] 부팅 완료 — 워커 로그 추적(컨테이너 유지)"
tail -f /workspace/worker.log
