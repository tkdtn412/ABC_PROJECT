# ABC_PROJECT 자동 작업 시간대별 이력

작성 시각: 2026-06-14 18:44:09 KST
작성 목적: 자동 cron 작업을 잠시 중단한 뒤, 지금까지 자동 작업들이 시간대별로 어떤 일을 했는지 운영자가 확인할 수 있게 요약한다.

## 1. 현재 자동 작업 중단 상태

2026-06-14 18:43 KST 기준으로 manager 프로필의 자동 작업 3개를 모두 일시중단했다.

| Job ID | 이름 | 기존 주기 | 현재 상태 | 마지막 실행 결과 |
|---|---|---:|---|---|
| `88493b860347` | ABC_PROJECT autonomous manager loop | every 1m | paused | 2026-06-14 18:38 KST, HTTP 429 usage limit |
| `8081ecfbe00a` | ABC_PROJECT watchdog alert | every 5m | paused | 2026-06-14 18:37 KST, ok |
| `8808e4b747ae` | abc-project-5min-dm-status | every 5m | paused | 2026-06-14 18:37 KST, HTTP 429 usage limit |

참고:
- gateway 자체는 실행 중이며, Slack 연결도 유지되어 있다.
- 중단한 것은 반복 cron 자동 작업이다.
- 재개하려면 `hermes --profile manager cron resume <job_id>`를 사용한다.

## 2. 시간대별 자동 작업 통계

Hermes manager profile의 session DB 기준으로 2026-06-14 자동 cron 및 cron에서 파생된 세션을 집계했다.

| 시간대 | 세션 수 | 메시지 | Tool calls | API calls | 총 토큰 | 비고 |
|---|---:|---:|---:|---:|---:|---|
| 15:00 | 21 | 885 | 503 | 361 | 16,729,189 | 자동 개발 루프 본격 시작, 모바일/API MVP 확장 |
| 16:00 | 16 | 815 | 449 | 350 | 24,843,558 | 가장 많은 토큰 사용, 대시보드/브라우저/상태 API/카메라 안전장치 구현 |
| 17:00 | 27 | 698 | 397 | 274 | 14,216,151 | live camera 준비, OpenCV 설치, Windows-WSL bridge 점검까지 진행 |
| 18:00 | 32 | 89 | 41 | 28 | 1,011,283 | 대부분 1-message/0-token성 실행. 사용량 제한 HTTP 429 발생 후 생산 작업 거의 중단 |

해석:
- 16시대가 가장 큰 작업량과 토큰 사용량을 기록했다.
- 18시대는 세션 수는 많지만 실제 작업량은 낮다. 이는 cron이 계속 실행을 시도했으나 usage limit/HTTP 429 상태가 발생했기 때문이다.
- worker profile 자체에는 별도 세션이 거의 없고, manager cron이 delegate/internal worker 형태로 병렬 점검을 수행한 기록이 많다.

## 3. 시간대별 작업 내용

### 08:00대 — 자동화 준비 단계

주요 작업:
- Hermes worker 프로필 생성:
  - `backendworker`
  - `visionworker`
  - `dashboardworker`
  - `devopsworker`
  - `qaworker`
  - `docsworker`
- GitHub SSH 연결 확인.
- `/home/jjy_laptop/hrd/ABC_PROJECT/project_file` Git 저장소 초기화.
- 초기 자동화 문서 작성 및 push.
- Slack 보고/하드웨어 요청 규칙 문서화.
- 모바일 테스트 링크/반응형/피드백 규칙 문서 반영.

이 시점 상태:
- 자동 코딩은 아직 본격 시작 전.
- Kanban board와 cron은 아직 활성화 전.
- 카메라 2대는 Windows 환경에 연결되어 있는 것으로 기록됨.

### 14:00대 — 자동 진행 허용 및 개인정보 안전 데모 시작

주요 작업:
- 사용자가 “개인정보 관련이 아니면 항상 허용”, “조건에 따라 멈춤 없이 자동 진행”을 승인.
- Windows Camera 앱 및 FFmpeg DirectShow에서 Logitech C920 캡처 성공 기록.
- WSL OpenCV 분석 테스트 결과 기록.
- `AGENTS.md`의 상태를 “자동 진행 허용”으로 변경.
- 공개 가능한 합성 도로 위험 감지 데모 생성 도구 추가.
- `mobile_test/`에 공개 가능한 합성 SVG와 집계 JSON 생성.
- 실제 카메라 프레임은 private 경로에만 두도록 `.gitignore` 보강.

검증:
- `vision_demo/privacy_safe_pipeline.py` 실행 성공.
- 공개 산출물에 실제 카메라 픽셀이 없음을 확인.

### 15:00대 — 모바일 대시보드/API MVP 구축 시작

자동 작업이 본격적으로 진행된 시간대다.

주요 작업:
- Cloudflare Quick Tunnel 공개 테스트 링크 검증.
- 모바일 테스트 UI 개선 및 링크 점검 스크립트 추가.
- 반복 자동 진행 cron 생성:
  - `ABC_PROJECT autonomous manager loop` (`88493b860347`)
- 개인정보 보호 데모 섹션 추가.
- JSON 기반 도로 위험 이벤트 대시보드 구현.
- 합성 분석 JSON schema를 확장하고 publishable incidents 추가.
- 위험 유형/위험도 필터와 상세 패널 구현.
- public JSON에서 로컬 사용자 경로/private path/capture command 노출 제거.
- `scripts/validate_mobile_artifacts.py` 추가.
- watchdog cron 추가:
  - `ABC_PROJECT watchdog alert` (`8081ecfbe00a`)
- `road-hazard-events.v1` API 계약 문서, JSON schema, sample fixture 추가.
- 외부 의존성 없는 로컬 mock API 서버 구현.
- `/api/v1/road-hazard-events`, `/healthz` endpoint 추가.
- query filter 지원: `hazard_type`, `severity`, `limit`.
- 모바일 대시보드와 canonical mock API를 same-origin으로 통합.

대표 검증:
- Python compile 성공.
- API contract validator 성공.
- mobile artifact validator 성공.
- `node --check mobile_test/app.js` 성공.
- mock API unittest 성공.
- 로컬/공개 모바일 링크 check 성공.

15시대 결론:
- 프로젝트가 문서 중심 준비 상태에서 실제 모바일 MVP/API 구현 상태로 넘어갔다.
- 개인정보 안전 원칙을 유지하면서 synthetic/aggregate-only 공개 대시보드를 만들었다.

### 16:00대 — 상태 대시보드, 브라우저 분리, private aggregate 연동

가장 많은 토큰과 작업량이 발생한 시간대다.

주요 작업:
- 모바일 대시보드에 `작업 상태 표시창` 추가.
- `/api/v1/project-status` 추가:
  - 현재 작업 상태
  - Git 상태
  - 서비스 상태
  - 작업 목록
- private capture aggregate 상태 API 추가:
  - `/api/v1/private-capture-status`
  - 실제 frame/path/filename 없이 count/status만 반환.
- road-hazard API에 confidence threshold와 duplicate merge 규칙 추가.
- 모바일 UI에 최소 신뢰도 필터와 중복 병합 toggle 추가.
- 공개 진입점 `/`을 브라우저 선택 화면으로 분리:
  - `/project`: 프로젝트 브라우저
  - `/hermes`: Hermes 확인용 챗봇
- Hermes 확인용 챗봇 API 추가:
  - `/api/v1/hermes-chatbot?q=...`
  - 토큰/비밀번호/인증 파일/개인 영상 원본 요청은 거절하도록 설계.
- private pipeline aggregate를 `road-hazard-events.v1` 계약으로 변환하는 adapter 추가:
  - `scripts/adapt_private_aggregate_to_events.py`
- event feed safe loader 추가:
  - `synthetic` mode
  - `private_aggregate` mode
- local-only private aggregate smoke script 추가:
  - `scripts/smoke_private_aggregate_mobile_api.sh`
- 실제 CCTV 스트림 endpoint `/api/v1/cctv-stream`은 기본 비활성화 `403` 상태로 유지.

대표 검증:
- mock API unittest가 20개 → 27개 → 31개 → 37개 → 45개 → 47개까지 확장되며 통과.
- local/private aggregate smoke 성공.
- public link check 성공.
- secret/privacy/media scan 성공.
- 실제 카메라 프레임이 공개 산출물에 들어가지 않음을 반복 검증.

16시대 결론:
- 대시보드가 단순 화면에서 프로젝트 상태/API/브라우저 분리/집계 데이터 모드까지 포함하는 운영 UI로 확장되었다.
- 단, 사용자 관점에서 “누가 작업 중인지/휴식 중인지”까지는 아직 연결되지 않았다. 이 문제는 별도 worker heartbeat/Kanban 상태가 필요하다.

### 17:00대 — CCTV 스트림 구조 정리, OpenCV 준비, Windows-WSL bridge 안전 경로

주요 작업:
- 사용자 지적 반영:
  - 모바일 카메라를 여는 구조 제거.
  - 작업 PC Logitech C920을 CCTV로 가정하는 서버 스트림 구조로 변경.
- `/project`, `/hermes`, `/` 브라우저 역할 분리 유지.
- Linear 스타일 다크 UI 토큰 적용.
- `/api/v1/cctv-stream` MJPEG endpoint 추가.
  - 기본 비활성화.
  - 실제 카메라는 `--enable-live-camera` 실행 옵션에서만 허용.
- private aggregate mode 표시 정책 개선.
  - synthetic demo와 private aggregate 데이터 출처를 UI에서 구분.
- live camera readiness preflight 추가:
  - `scripts/check_live_camera_readiness.py`
  - OpenCV import/probe 결과를 aggregate-only JSON으로 출력.
- 서버 기본 bind를 `127.0.0.1`로 변경.
- non-loopback bind에서 live camera 활성화를 거부하도록 guard 추가.
- OpenCV 로컬 venv 설치 절차 추가:
  - `requirements-local-camera.txt`
  - `scripts/setup_local_camera_env.sh`
- `.venv`에 `opencv-python-headless` 설치 성공.
- 실제 WSL 카메라 probe 결과는 `camera_unavailable`로 확인됨.
- Windows-to-WSL 카메라 bridge readiness check 추가:
  - `scripts/check_windows_wsl_camera_bridge_readiness.py`
  - local/private URL만 허용.
  - URL/path/frame/filename/capture command는 출력하지 않음.
- mock API와 start script에 `CAMERA_SOURCE=index|bridge_url` 옵션 추가.
- `docs/local_windows_wsl_camera_bridge.md` 작성.

대표 검증:
- mock API unittest가 40개 → 47개 → 51개 → 54개 → 58개까지 확장되며 통과.
- OpenCV 설치 후 readiness JSON 확인.
- camera probe는 `camera_unavailable`.
- bridge readiness는 `bridge_unconfigured`.
- unsafe bridge URL redaction check 성공.
- public/mobile link check 성공.

17시대 결론:
- 실제 CCTV 스트림을 공개 링크에 노출하지 않는 안전장치를 강화했다.
- OpenCV 환경은 준비했지만 WSL에서 직접 카메라 장치는 아직 열리지 않는다.
- 다음 단계는 Windows 측 local bridge URL을 환경 변수로 전달해 `bridge_ready_local_only`까지 확인하는 것이다.

### 18:00대 — 사용량 제한/자동 작업 정지 필요 상태

주요 관찰:
- 18시대에는 cron 세션 수가 많지만 대부분 메시지 1개, tool call 0개, token 0개에 가까운 실행이 반복되었다.
- 이는 의미 있는 개발 작업이라기보다 자동 루프가 계속 깨어나 실행을 시도한 흔적으로 보인다.
- 마지막 cron list 기준으로 다음 오류가 확인되었다:
  - `ABC_PROJECT autonomous manager loop`: `RuntimeError: HTTP 429: The usage limit has been reached`
  - `abc-project-5min-dm-status`: `RuntimeError: HTTP 429: The usage limit has been reached`
- 이에 따라 18:43 KST에 자동 작업 3개를 모두 paused 처리했다.

18시대 결론:
- 자동 작업이 정상 산출물을 만드는 상태가 아니라 사용량 제한에 걸려 반복 실패하는 상태였다.
- 중단 조치는 적절하다.
- 재개 전에는 자동 루프 주기를 줄이고, worker heartbeat/상태 대시보드와 토큰 사용 제한 조건을 추가하는 것이 필요하다.

## 4. 자동 작업별 역할 정리

### `ABC_PROJECT autonomous manager loop` (`88493b860347`)

역할:
- 프로젝트의 다음 우선순위 작업을 선택하고 구현.
- 내부 worker/delegate 방식으로 QA, privacy, API 설계 검토를 병렬 수행.
- 코드/문서/테스트 수정.
- 검증 명령 실행.
- 진행일지 갱신.
- 모바일/공개 링크 검증.

문제점:
- 1분 주기로 변경된 뒤 너무 자주 실행되어 토큰과 API 사용량이 급증했다.
- usage limit에 걸린 뒤에도 반복 실행을 시도했다.

권장 변경:
- 재개 시 `every 30m` 또는 수동 승인 기반으로 되돌릴 것.
- 한 번 실행할 때 “새 작업이 없으면 종료” 조건을 강화할 것.
- 토큰 사용량/HTTP 429 감지 시 자동 pause하도록 watchdog과 연동할 것.

### `ABC_PROJECT watchdog alert` (`8081ecfbe00a`)

역할:
- gateway 실행 상태.
- cron scheduler 상태.
- manager loop stale 여부.
- 프로젝트 git 상태 조회 가능 여부.
- 이상 시 Slack DM 알림.

현재 상태:
- 마지막 실행은 ok.
- 하지만 gateway 자체가 죽으면 Hermes cron도 같이 멈추므로 외부 watchdog은 별도 필요하다.

권장 변경:
- 유지 가능.
- 다만 manager loop를 pause한 동안에는 loop paused 상태를 정상으로 인식하도록 조건 조정 필요.

### `abc-project-5min-dm-status` (`8808e4b747ae`)

역할:
- 5분 간격으로 DM 상태 보고를 수행하는 용도.

문제점:
- 5분마다 LLM을 사용해 토큰을 계속 소모할 가능성이 있다.
- 18:37 마지막 실행에서 HTTP 429 usage limit 발생.

권장 변경:
- no-agent script 방식으로 바꾸거나, 보고 주기를 30~60분으로 늘릴 것.
- 변경사항이 있을 때만 보고하도록 설계할 것.

## 5. 지금까지의 주요 산출물

대표 산출물:
- `mobile_test/` 모바일 프로젝트 대시보드.
- `mock_api/server.py` same-origin mock API 서버.
- `/api/v1/road-hazard-events` 도로 위험 이벤트 API.
- `/api/v1/project-status` 프로젝트 상태 API.
- `/api/v1/private-capture-status` private capture aggregate status API.
- `/api/v1/hermes-chatbot` Hermes 확인용 챗봇 API.
- `/api/v1/cctv-stream` 기본 비활성화 CCTV stream endpoint.
- `scripts/validate_mobile_artifacts.py`.
- `scripts/validate_api_contract.py`.
- `scripts/adapt_private_aggregate_to_events.py`.
- `scripts/smoke_private_aggregate_mobile_api.sh`.
- `scripts/check_live_camera_readiness.py`.
- `scripts/setup_local_camera_env.sh`.
- `scripts/check_windows_wsl_camera_bridge_readiness.py`.
- `docs/local_windows_wsl_camera_bridge.md`.

## 6. 남은 문제

1. 작업자별 실시간 상태 부재
   - 현재 dashboard는 worker별 working/idle/blocked를 신뢰성 있게 판단하지 못한다.
   - 해결책: Kanban 또는 `runtime/worker_status.json` 기반 heartbeat 필요.

2. 자동 루프 주기 과도
   - `every 1m` manager loop는 너무 공격적이다.
   - HTTP 429 발생 후 반복 실행으로 비생산적인 세션이 늘었다.

3. 실제 카메라 연결 미완료
   - OpenCV는 설치됐지만 WSL 직접 카메라 probe는 `camera_unavailable`.
   - Windows-to-WSL bridge URL은 아직 `bridge_unconfigured`.

4. 공개 CCTV 스트림 금지 유지 필요
   - 실제 영상은 개인정보/번호판/얼굴 위험 때문에 public tunnel로 열면 안 된다.
   - 현재 기본 403 및 loopback-only guard는 적절하다.

## 7. 재개 전 권장 조치

자동 작업 재개 전 권장 순서:

1. manager loop 주기를 `every 30m` 이상으로 낮춘다.
2. 5분 DM status job은 no-agent script 또는 변경사항 있을 때만 보고하는 방식으로 바꾼다.
3. HTTP 429 또는 usage limit 감지 시 자동 pause하는 보호장치를 추가한다.
4. worker heartbeat/Kanban 상태를 dashboard에 연결한다.
5. `project-status` API에 다음 항목을 추가한다:
   - active cron job 수
   - paused cron job 수
   - 최근 실패 job
   - worker별 상태: idle/working/blocked/offline
   - 현재 task title
   - last heartbeat
6. 그 후 사용자가 승인하면 cron을 순차적으로 resume한다.

## 8. 운영자용 빠른 명령

현재 cron 상태 확인:

```bash
hermes --profile manager cron list --all
```

자동 작업 재개:

```bash
hermes --profile manager cron resume 88493b860347
hermes --profile manager cron resume 8081ecfbe00a
hermes --profile manager cron resume 8808e4b747ae
```

자동 작업 다시 중단:

```bash
hermes --profile manager cron pause 88493b860347
hermes --profile manager cron pause 8081ecfbe00a
hermes --profile manager cron pause 8808e4b747ae
```

토큰 사용량 확인:

```bash
hermes --profile manager insights --days 1
hermes insights --days 1
```

## 9. 결론

오늘 자동 작업은 15:00~17:40 사이에 실제 MVP 기능을 많이 구현했다.
특히 16:00대에 가장 많은 작업과 토큰 사용이 집중되었다.
18:00대부터는 usage limit/HTTP 429 때문에 의미 있는 개발보다 반복 실행 흔적이 많아졌고, 이에 따라 모든 자동 cron 작업을 일시중단했다.

현재 상태는 “자동 작업 중단, gateway는 실행, 산출물은 유지, 재개 전 운영 안전장치 필요”로 보는 것이 맞다.
