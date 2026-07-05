#!/usr/bin/env bash
# RunPod GPU 팟에서 YOLO 분석 워커를 구성·실행한다.
# 사용법 (팟 안에서):
#   export CPU_FORWARD_URL="http://54.87.186.216:8001/api/pipeline/overlay-ingest"   # 또는 터널 https URL
#   export CPU_PIPELINE_INGEST_TOKEN="<서버 .env.local과 동일 값>"
#   bash setup_runpod.sh
#
# 원칙: 원본 영상 저장 금지(메타데이터+오버레이 프레임만 CPU로), 영상은 소스→GPU 직행.
set -euo pipefail

: "${CPU_FORWARD_URL:?CPU_FORWARD_URL 필요 (예: http://CPU:8001/api/pipeline/overlay-ingest)}"
: "${CPU_PIPELINE_INGEST_TOKEN:?CPU_PIPELINE_INGEST_TOKEN 필요}"

HLS_JEONDONG="16=https://sejongn2.kr/weblive/live/20221118000000002008/index.m3u8"   # 전동삼거리

echo "[1/3] 의존성 설치"
pip install -q --upgrade ultralytics opencv-python-headless

echo "[2/3] YOLO 가중치 캐시 + GPU 확인"
python3 - <<'PY'
from ultralytics import YOLO
import torch
print('cuda available:', torch.cuda.is_available(), '| device:', torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'cpu')
YOLO('yolo11n.pt')  # 가중치 다운로드/캐시
print('model cached: yolo11n.pt')
PY

echo "[3/3] 워커 실행 (전동삼거리 HLS 30fps 직접 분석 + 테스트1 센더 수신 대기)"
export GPU_FRAME_PROCESS_CONCURRENCY="${GPU_FRAME_PROCESS_CONCURRENCY:-2}"   # 두 소스 병행
export YOLO_IMGSZ="${YOLO_IMGSZ:-640}"
export OBSTACLE_HEURISTIC_ENABLED="${OBSTACLE_HEURISTIC_ENABLED:-0}"          # GPU 모델 사용 시 휴리스틱 끔
# 원거리 HLS 수신 안정화 (재접속·지속연결) — 유럽 리전 기준 +2fps 효과
export OPENCV_FFMPEG_CAPTURE_OPTIONS="${OPENCV_FFMPEG_CAPTURE_OPTIONS:-reconnect;1|reconnect_streamed;1|reconnect_delay_max;2|http_persistent;1|multiple_requests;1|timeout;10000000}"
exec python3 abc_gpu_overlay_worker.py \
  --host 0.0.0.0 --port 8775 \
  --gpu-node-id runpod-rtx6000 \
  --cpu-forward-url "$CPU_FORWARD_URL" \
  --cpu-token "$CPU_PIPELINE_INGEST_TOKEN" \
  --hls-source "$HLS_JEONDONG" \
  --hls-fps 30 \
  --forward-workers 6
