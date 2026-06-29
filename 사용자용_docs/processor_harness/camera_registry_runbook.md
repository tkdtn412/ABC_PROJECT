# 카메라 Registry / GPU 준비 운영 기준

## 현재 구현 완료 범위

- 카메라 목록은 CPU API에서 조회 가능해야 한다.
- 카메라 메타데이터는 `POST /api/cameras`로 등록하고 `GET /api/cameras`에서 다시 조회한다.
- sender 상태는 `/api/camera/status`와 `/api/cameras` 기준으로 표시한다.
- `/api/camera/readiness`는 실제 노트북 sender 연결 전에도 서버 수신 endpoint와 gate 기준을 보여준다.
- synthetic은 모의통과이며 실제 gate 통과로 보지 않는다.
- 관제사 이벤트 조치는 `POST /api/events/{event_id}/actions`로 기록하고 `GET /api/events/{event_id}/actions`에서 확인한다.

## 아직 시작하지 않는 범위

- 실제 노트북 카메라 sender 실행/연결은 보류한다.
- GPU 서버 시작, `nvidia-smi` 확인, YOLO 분석 실행은 사용자 승인 전까지 보류한다.
- 대시보드가 “영상 수신 성공” 또는 “YOLO 실행 중”이라고 표시하려면 실제 반복 검증이 먼저 필요하다.

## 준비 상태 endpoint

- `GET /api/camera/readiness`
  - 서버 수신 endpoint: `/api/camera/frame`
  - 상태 확인 endpoint: `/api/camera/status`
  - Gate 기준: `1920x1080 30fps duplicate 0 latency <=100ms`
- `GET /api/gpu/readiness`
  - AWS instance: `i-0c3f2f455c206e6ae`
  - type: `g5.2xlarge`
  - 상태: `stopped`
  - YOLO 분석: 사용자 승인 전 보류
  - 최대 세션 기준: 60분

## 다음 실제 연결 때 해야 할 일

1. 사용자에게 GPU 시작 승인을 받는다.
2. AWS GPU instance를 켜고 public IP/SSH/nvidia-smi를 확인한다.
3. 노트북 sender를 실행해 `/api/camera/frame`으로 실제 프레임 메타데이터를 보낸다.
4. `/api/camera/status`와 `/api/ops/summary`에서 Gate가 실제 기준으로 반복 통과하는지 확인한다.
5. 그 전까지는 모든 화면/보고에서 “실제 연결 전/보류”로 표시한다.
