# Manager Orchestration Policy

## 목적

CPU 대시보드 서버의 단일 Slack gateway/control 프로세서가 사용자 소통·승인·상태보고·제어 지시를 담당하고, 노트북·GPU 서버·카메라 송출 노드는 실행 전용으로 동작하게 한다.

## 현재 권한 구조

| 구분 | 역할 |
|---|---|
| 현재 노트북/개발 체크아웃 | 코드 작성, 테스트, `origin/main` 직접 push |
| GitHub `main` | 코드 source of truth |
| CPU 대시보드 서버 | main 자동 반영, 9620/9520 서비스, SQLite metadata DB, read-only ERD, 단일 Slack gateway/control 프로세서 |
| 노트북 / 카메라 sender | 노트북 내부 백그라운드 프로세서 없음. 카메라 캡처/송출, 서버 control/API polling, ACK/heartbeat/status 전송만 수행 |
| GPU 서버 | 비용 문제로 closed/stopped 상태 유지; 사용자가 열고 정보를 주면 YOLO/overlay/metadata 처리 시작 |

## 파일 수정 원칙

- 일반 개발 변경은 현재 노트북 체크아웃에서 수행하고 바로 `origin/main`에 반영한다.
- CPU 서버는 `origin/main`을 자동 pull/reset 후 서비스 재시작한다.
- CPU 서버 runtime 파일, SQLite DB, 로그, 모델, 영상/프레임 파일은 GitHub에 올리지 않는다.
- 노트북/GPU/카메라 송출 장비는 로컬에서 임의 수정하지 않고, GitHub main 또는 서버 control/API 지시를 받아 실행한다. 이 노트북 안에 상시 백그라운드 제어 프로세서를 두지 않는다.
- 비밀키, 토큰, 실제 영상 원본은 GitHub에 올리지 않는다.

## 소통/제어 루프

1. 단일 Slack gateway/control 프로세서가 CPU 서버에서 사용자 보고·승인 요청·상태 요약을 담당한다.
2. 코드 변경은 노트북에서 `origin/main`으로 push한다.
3. CPU 서버 deploy watcher가 `origin/main`을 감지해 코드 반영 및 서비스 재시작을 수행한다.
4. CPU 서버 control loop가 카메라/GPU 지시를 API 또는 runtime 파일로 갱신한다.
5. 노트북/GPU 노드는 별도 서버 control을 polling하고 ACK/heartbeat/status를 보낸다. 노트북 내부 상시 백그라운드 프로세서는 사용하지 않는다.
6. Slack은 인간 소통용이며, 서버↔노트북 기계 간 명령 버스로 사용하지 않는다.

## 카메라/GPU 품질 목표

- 최소 2대 카메라 동시 분석 구조를 준비한다.
- 목표 입력/표시 품질은 1920x1080, 25-30fps이다.
- 카메라는 DB/API로 계속 등록 가능해야 하며, camera_id/server URL/model path/threshold/ROI/FPS를 하드코딩하지 않는다.
- GPU offline 상태에서도 CPU 대시보드는 살아 있어야 하며, AI/GPU 상태를 offline/stopped/closed로 정직하게 표시한다.
- GPU가 열리면 영상 수신, 디코딩, YOLO 분석, overlay stream, metadata/event forwarding을 바로 시작할 수 있어야 한다.

## GitHub 사용 구조

- 이 프로젝트는 사용자가 직접-main 운영을 승인했다.
- 변경은 PR/feature branch 기본 흐름이 아니라 `main`에 바로 반영한다.
- push 전에는 diff/status를 확인하고 secrets, DB, runtime, logs, frames, model artifacts를 제외한다.
- CPU 서버는 `git fetch origin main --prune` + `git reset --hard origin/main` 방식으로 코드 반영한다.
- `git clean`은 code dirs에만 제한하고 runtime/log/local_storage/model/media 삭제는 별도 승인 없이는 금지한다.

## SQLite/ERD 원칙

- SQLite는 MVP metadata DB로 충분하다.
- SQLite에 저장할 것은 camera, heartbeat, stream health, detection metadata, events, users/sessions, operator action history이다.
- SQLite에 1080p raw frames, 25-30fps 연속 이미지, long video, model files, raw tensor를 넣지 않는다.
- 서버 대시보드는 SQLite schema를 읽어 read-only ERD/API로 보여준다.
- 운영 편집은 raw DB 편집이 아니라 앱 API/UI를 통해 수행한다.
- 카메라 10대 이상, 다중 app server/writer, 장기 analytics/권한/백업 요구가 커지면 PostgreSQL/Supabase 전환을 검토한다.
