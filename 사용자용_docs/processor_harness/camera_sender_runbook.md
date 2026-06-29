# 노트북 Camera Sender 실행 가이드

## 현재 구현 상태

- CPU API 수신 endpoint: `POST /api/camera/frame`
- 상태 확인 endpoint: `GET /api/camera/status`
- 노트북 sender: `scripts/camera_sender.py`
- 원본 영상 업로드 없음: sender는 프레임 메타데이터와 gate 지표만 전송한다.

## 노트북에서 실행

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install opencv-python
python scripts/camera_sender.py \
  --server https://yamaha-challenging-substantial-comparing.trycloudflare.com \
  --source 0 \
  --camera-id CAM-001
```

RTSP를 쓸 경우:

```bash
python scripts/camera_sender.py \
  --server https://yamaha-challenging-substantial-comparing.trycloudflare.com \
  --source 'rtsp://USER:PASS@HOST:PORT/PATH' \
  --camera-id CAM-001
```

## 사전 smoke test

카메라 없이 endpoint만 확인한다. 이 결과는 `모의통과`로 표시되며 실제 카메라 gate 통과가 아니다.

```bash
python scripts/camera_sender.py \
  --server https://yamaha-challenging-substantial-comparing.trycloudflare.com \
  --synthetic \
  --frames 3
```

## Gate 통과 기준

- 해상도: 1920×1080
- FPS: 29 이상
- 지연: 100ms 이하
- duplicate_count: 0

이 기준을 통과하지 못하면 `/api/camera/status`와 `/api/ops/summary`의 `camera_gate.status`가 `미통과`로 표시된다.
