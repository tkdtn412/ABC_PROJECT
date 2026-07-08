#!/usr/bin/env bash
cd /home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4
set -a; source .env.local; set +a
export YOLO_CONFIG_DIR=/tmp/Ultralytics YOLO_MODEL_PATH=yolov8s-worldv2.pt YOLO_IMGSZ=960 YOLO_CONF=0.15 GPU_FRAME_PROCESS_CONCURRENCY=3 OBSTACLE_HEURISTIC_ENABLED=0 WORKER_DRAW_OVERLAY=1 FORWARD_INCLUDE_JPEG=1
export OVERLAY_MAX_WIDTH=960 OVERLAY_JPEG_QUALITY=70
export YOLO_WORLD_CLASSES='wild animal,deer,wild boar,dog,cat,bird,crashed car,overturned car,damaged car,car accident,debris on road,tire on road,cardboard box on road,fallen object on road,trash on road,pothole,road damage,hole in road'
exec /usr/bin/python3 tools/gpu_overlay_worker/abc_gpu_overlay_worker.py --host 0.0.0.0 --port 8775 --gpu-node-id aws-allinone-seoul \
  --cpu-forward-url http://127.0.0.1:8001/api/pipeline/overlay-ingest --cpu-token "$CPU_PIPELINE_INGEST_TOKEN" \
  --forward-workers 3
