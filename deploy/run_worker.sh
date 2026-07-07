#!/usr/bin/env bash
cd /home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4
set -a; source .env.local; set +a
export YOLO_CONFIG_DIR=/tmp/Ultralytics YOLO_MODEL_PATH=yolo11s.pt YOLO_IMGSZ=960 YOLO_CONF=0.30 GPU_FRAME_PROCESS_CONCURRENCY=2 OBSTACLE_HEURISTIC_ENABLED=0 WORKER_DRAW_OVERLAY=1 FORWARD_INCLUDE_JPEG=1
export OVERLAY_MAX_WIDTH=960 OVERLAY_JPEG_QUALITY=70
exec /usr/bin/python3 tools/gpu_overlay_worker/abc_gpu_overlay_worker.py --host 0.0.0.0 --port 8775 --gpu-node-id aws-allinone-seoul \
  --cpu-forward-url http://127.0.0.1:8001/api/pipeline/overlay-ingest --cpu-token "$CPU_PIPELINE_INGEST_TOKEN" \
  --hls-source '1=https://sejongn2.kr/weblive/live/20220727000000000008/index.m3u8' --hls-fps 15 \
  --forward-workers 3
