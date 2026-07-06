#!/usr/bin/env bash
# RunPod 일본(AP-JP-1) H100 팟에서 YOLO 분석 워커를 구성·실행한다. (조합 C)
#   - CPU(대시보드+DB)는 AWS 서울에 유지, 이 워커는 GPU 분석만 하고 결과를 서울 CPU로 전송.
#   - 영상은 소스(sejongn2.kr)→GPU 직행. 원본 영상 저장 금지(메타데이터+오버레이 프레임만 CPU로).
#
# 사용법 (H100 팟 안에서):
#   export CPU_FORWARD_URL="http://3.34.177.26:8001/api/pipeline/overlay-ingest"   # 서울 CPU (또는 터널 https URL)
#   export CPU_PIPELINE_INGEST_TOKEN="<서울 서버 .env.local의 CPU_PIPELINE_INGEST_TOKEN 과 동일 값>"
#   bash setup_runpod.sh
#
# 선행 조건: 서울 CPU 보안그룹(8001)에 이 팟의 아웃바운드 IP 허용(또는 터널 경유).
set -euo pipefail

: "${CPU_FORWARD_URL:?CPU_FORWARD_URL 필요 (예: http://3.34.177.26:8001/api/pipeline/overlay-ingest)}"
: "${CPU_PIPELINE_INGEST_TOKEN:?CPU_PIPELINE_INGEST_TOKEN 필요}"

# ── 분석 대상 (단계 1: 전동삼거리 HLS 1대. 테스트1은 노트북 센더가 이 팟 8775로 push) ──
# camera_id 는 서울 CPU DB의 해당 카메라 id 와 반드시 일치해야 오버레이가 매핑됨.
HLS_JEONDONG="${HLS_JEONDONG:-16=https://sejongn2.kr/weblive/live/20221118000000002008/index.m3u8}"  # 전동삼거리
# 단계 2 확장 예시(주석 해제·추가): --hls-source "<camera_id>=<m3u8>" 를 exec 줄에 반복 추가

echo "[1/3] 의존성 설치"
pip install -q --upgrade ultralytics opencv-python-headless

echo "[2/3] YOLO11s 가중치 캐시 + GPU 확인"
python3 - <<'PY'
from ultralytics import YOLO
import torch
print('cuda available:', torch.cuda.is_available(), '| device:', torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'cpu')
YOLO('yolo11s.pt')  # 권장 모델 가중치 다운로드/캐시
print('model cached: yolo11s.pt')
PY

echo "[3/3] 워커 실행 (전동삼거리 HLS 10fps 분석 + 테스트1 센더 수신 대기 :8775)"
# ── 권장 분석 파라미터 ──
export YOLO_MODEL_PATH="${YOLO_MODEL_PATH:-yolo11s.pt}"   # 원거리 소형 위험 인식·속도 균형
export YOLO_IMGSZ="${YOLO_IMGSZ:-960}"                    # 원거리 소형 객체 포착
export YOLO_CONF="${YOLO_CONF:-0.30}"
export GPU_FRAME_PROCESS_CONCURRENCY="${GPU_FRAME_PROCESS_CONCURRENCY:-2}"  # HLS + 센더 병행
export OBSTACLE_HEURISTIC_ENABLED="${OBSTACLE_HEURISTIC_ENABLED:-0}"        # GPU 모델 사용 시 휴리스틱 끔
# HLS 수신 안정화(재접속·지속연결) — 도쿄→세종 근거리라 30fps도 가능하나 탐지엔 10fps로 충분
export OPENCV_FFMPEG_CAPTURE_OPTIONS="${OPENCV_FFMPEG_CAPTURE_OPTIONS:-reconnect;1|reconnect_streamed;1|reconnect_delay_max;2|http_persistent;1|multiple_requests;1|timeout;10000000}"
exec python3 abc_gpu_overlay_worker.py \
  --host 0.0.0.0 --port 8775 \
  --gpu-node-id runpod-h100-jp \
  --cpu-forward-url "$CPU_FORWARD_URL" \
  --cpu-token "$CPU_PIPELINE_INGEST_TOKEN" \
  --hls-source "$HLS_JEONDONG" \
  --hls-fps "${HLS_ANALYSIS_FPS:-10}" \
  --forward-workers 6
