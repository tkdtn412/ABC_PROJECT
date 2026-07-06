#!/usr/bin/env bash
# ABC ROAD GPU 워커 기동 (AWS 서울 올인원 g4dn.2xlarge, systemd abc-worker.service가 실행).
# 웹캠(101) 번인 모드: YOLO+박스 그린 프레임을 :8775 보관 + localhost로 CPU(:8001) forward.
#  - WORKER_DRAW_OVERLAY=1 : 번인(박스를 프레임에 새김)
#  - FORWARD_INCLUDE_JPEG=1 : 번인 JPEG를 CPU로 전달 → 대시보드가 :8001 동일출처로 서빙(브라우저는 :8775 미사용)
# 인스턴스의 /home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4/run_worker.sh 와 동일해야 함(이 파일은 버전관리용 사본).
cd /home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4
set -a; source .env.local; set +a
export YOLO_CONFIG_DIR=/tmp/Ultralytics YOLO_MODEL_PATH=yolo11s.pt YOLO_IMGSZ=960 YOLO_CONF=0.30 GPU_FRAME_PROCESS_CONCURRENCY=2 OBSTACLE_HEURISTIC_ENABLED=0 WORKER_DRAW_OVERLAY=1 FORWARD_INCLUDE_JPEG=1
export OVERLAY_MAX_WIDTH=960 OVERLAY_JPEG_QUALITY=70
exec /usr/bin/python3 tools/gpu_overlay_worker/abc_gpu_overlay_worker.py --host 0.0.0.0 --port 8775 --gpu-node-id aws-allinone-seoul \
  --cpu-forward-url http://127.0.0.1:8001/api/pipeline/overlay-ingest --cpu-token "$CPU_PIPELINE_INGEST_TOKEN" \
  --forward-workers 3
