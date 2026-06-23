# Manager Orchestration Policy

## 목적

서버 매니저 백그라운드 프로세서가 전체 작업 지휘권을 갖고, 노트북·GPU 서버·카메라 송출 노트북은 실행/송출 노드로만 동작하게 한다.

## 권한 구조

| 구분 | 역할 |
|---|---|
| 백그라운드 서버 manager | 전체 진행상황 관제, 작업 지시, 파일 수정/생성, 테스트, GitHub 반영, Slack 보고 |
| 노트북 processor | 카메라 캡처/송출, 서버 control 파일 또는 GitHub 최신 코드 수신 후 실행 |
| GPU 서버 | 승인된 경우에만 추론 실행, 서버 control/GitHub 코드 수신 후 실행 |
| 카메라 송출 노트북들 | 카메라 프레임 송출 전용, 코드 작성/파일 수정/정책 결정 금지 |

## 파일 수정 원칙

- 코드, 문서, 설정, 테스트, 런타임 지시 파일의 수정/생성은 항상 백그라운드 서버에서 수행한다.
- 노트북/GPU/카메라 송출 장비는 로컬에서 임의 수정하지 않고, 백그라운드 서버가 GitHub에 올린 버전 또는 서버 control 지시를 받아 사용한다.
- 노트북 쪽 임시 조치는 카메라 하드웨어 접근이 필요한 실행 명령에 한정한다.
- 비밀키, 토큰, 실제 영상 원본은 GitHub에 올리지 않는다.

## 관제/제어 루프

1. manager가 서버 상태, 9620 제품 서버, 9520 작업현황, 카메라 live-state, 노트북 sender 통신 상태를 주기적으로 확인한다.
2. 카메라가 stale/offline이면 `runtime/c920_sender_control.json`에 다음 실행 지시를 갱신한다.
3. 노트북 processor는 이 지시 또는 GitHub 최신 코드를 받아 실행한다.
4. 목표 조건은 `1920×1080 / 30fps / 중복 0 / 지연 100ms 이하`이며, 3회 연속 통과 전에는 완료로 표시하지 않는다.
5. 목표 카메라 루프가 통과되면 manager는 다음 작업을 시작하고 Slack에 작업 시작을 알린다.

## GitHub 사용 구조

- 백그라운드 서버가 변경을 만들고 검증한 뒤 GitHub에 반영한다.
- 노트북, GPU 서버, 카메라 송출 노트북은 GitHub 또는 서버 배포 지시에서 최신 코드를 받아 실행한다.
- GitHub push/deploy는 저장소/인증/승인 상태를 확인한 뒤 실행하며, secrets와 실제 영상은 제외한다.

## 현재 카메라 작업 기준

- 현재 요구 sender: `scripts/c920_sender_processor.py` 또는 동등한 `/api/cctv/mjpeg-upload` 장기 연결 sender
- 기존 `frame_upload` sender는 중지 대상
- 서버가 기다리는 ingest path: `/api/cctv/mjpeg-upload`
- 상태 파일: `runtime/c920_sender_control.json`, `runtime/manager_orchestration_status.json`
