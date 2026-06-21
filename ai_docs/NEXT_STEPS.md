# NEXT_STEPS.md — 아직 실행하지 않은 다음 단계

이 문서는 이번 세션에서 실제로 시작하지 않은 다음 작업 목록이다.

## 1. 이번 세션에서 완료한 것

- `docs/요약본.md`를 비전문가도 이해하기 쉬운 버전으로 재작성
- `docs/plan.md`를 Hermes manager-worker 자동화 방향을 포함한 개발 계획서로 재작성
- `project_file/AGENTS.md` 생성
- `project_file/ai_docs/` 아래 AI 작업용 문서 생성
  - PROJECT_BRIEF.md
  - HERMES_AUTOMATION_SYSTEM.md
  - WORKER_ROLES.md
  - TOKEN_BUDGET.md
  - QUOTA_RECOVERY_SYSTEM.md
  - SLACK_REQUEST_PROTOCOL.md
  - TASK_BOARD_TEMPLATE.md
- worker Hermes profile 생성 완료
  - backendworker
  - visionworker
  - dashboardworker
  - devopsworker
  - qaworker
  - docsworker
- GitHub SSH 연결 확인 완료
  - repo: `git@github.com:wjswpdbs7-code/ABC_PROJECT.git`
  - HEAD: `34e21f4a519c543e7069a785cdfbdc602a9f5fcb`

## 2. 현재 상태 업데이트 — 2026-06-14

- 실제 개발/검증을 시작할 수 있도록 사용자가 자동 진행을 승인함
- 개인정보 관련이 아니면 항상 허용한다고 사용자 지시 확인
- `project_file`은 Git 저장소이며 remote는 `git@github.com:wjswpdbs7-code/ABC_PROJECT.git`
- Windows Camera 앱에서 C920 정상 동작 확인
- Windows FFmpeg DirectShow 기준 C920 1280x720 MJPEG 30fps 캡처 성공
- WSL OpenCV 분석 테스트에서 151프레임 처리, 약 41.69fps 확인
- 권장 구조는 “Windows 카메라 캡처 + WSL 모델 분석” 하이브리드
- Kanban board는 아직 초기화 안 함
- 유료 GPU/클라우드 사용 안 함

## 3. 아직 사용자 결정이 필요한 것

1. 비용 한도
   - 클라우드 GPU 사용 가능 여부
   - 1회 사용 한도
   - 월 사용 한도

2. 외부 공개 링크 정책
   - 실제 영상이 없는 데모 화면은 공개 터널 허용 여부
   - 실제 영상/번호판/얼굴 포함 시 공개 금지 원칙 유지

3. 하드웨어 준비
   - 장시간 테스트 시 카메라 몇 대를 동시에 사용할지
   - 전원 공급형 USB 허브 구매 여부
   - 외장 SSD 필요 여부

## 4. 다음 작업 순서

1. Windows 캡처 → WSL 분석 파이프라인을 작은 데모로 구성하되, 공개 JSON에는 로컬 경로/캡처 명령을 노출하지 않는다. ✅ 진행 중: synthetic/aggregate-only 공개 산출물과 private aggregate-only 옵션 구현 완료
2. 모바일 이벤트 대시보드의 필터/상세 화면을 실제 API 계약 형태로 확장한다. ✅ 완료: `road-hazard-events.v1` 계약 문서/schema/fixture/검증 스크립트, 로컬 mock API endpoint, same-origin 모바일 대시보드+API 서버 추가 완료
3. private 캡처 폴더가 있을 때 frame count/처리 상태를 redacted aggregate-only 방식으로 대시보드에 표시한다. ✅ 완료: `/api/v1/private-capture-status` endpoint와 모바일 집계 카드, 검증/링크 체크 추가
4. confidence threshold/중복 이벤트 병합 규칙을 mock API/파이프라인에 추가한다. ✅ 완료: `min_confidence`, `merge_duplicates` query와 모바일 서버 필터 UI/검증 추가
5. private pipeline aggregate를 `road-hazard-events.v1` 계약으로 변환하는 adapter를 추가한다. ✅ 완료: strict aggregate JSON 입력 → `private_aggregate_only` v1 payload 변환 CLI/테스트/validator 확장 완료
6. 모바일 mock API에서 synthetic fixture와 adapter 산출물을 운영 모드별로 선택하는 로더를 추가한다. ✅ 완료: `EVENT_FEED_MODE=synthetic|private_aggregate`와 adapter output path 로더/테스트/문서 추가
7. Windows 캡처 → WSL 분석 파이프라인을 adapter output mode로 연결하는 로컬-only smoke script를 추가한다. ✅ 완료: `scripts/smoke_private_aggregate_mobile_api.sh`가 redacted aggregate 샘플/입력 → adapter output → `private_aggregate` mock API → local-only HTTP/privacy check를 검증
8. 모바일 대시보드가 synthetic fixture와 private aggregate adapter output을 모두 개인정보 안전 모드로 표시하도록 UI 정책을 개선한다. ✅ 완료: `app.js`가 `synthetic_public_demo`/`private_aggregate_only` privacy mode와 대응 source를 allowlist로 검증하고, 요약/상세/상태 문구에 “합성 데모 모드” 또는 “집계 이벤트 모드”를 표시
9. 작업 PC C920 실제 스트림 활성화 전 OpenCV 의존성/로컬 전용 실행 경로를 점검한다. ✅ 완료: `scripts/check_live_camera_readiness.py` aggregate-only preflight 추가, 모바일 서버 기본 loopback bind로 변경, `/api/v1/cctv-stream` 기본 비활성/privacy-safe 링크 검증 추가
10. 로컬 venv 기반 OpenCV 설치 절차와 loopback-only live camera startup guard를 추가한다. ✅ 완료: `requirements-local-camera.txt`, `scripts/setup_local_camera_env.sh`, non-loopback live camera 거부, native camera backend stderr suppress, startup guard 테스트 추가
11. Windows-to-WSL 카메라 passthrough/bridge를 로컬 전용으로 점검한다. ✅ 완료: bridge URL 안전 validator, aggregate-only readiness checker, loopback-only live camera bridge source guard, 공개 문서의 private path/캡처 명령 비노출 정리, `/hermes`의 redacted aggregate-only 2대 카메라 readiness 카드 추가 완료
12. 도로관리 기관/내비게이션 업체용 partner alert feed를 canonical event API에서 파생한다. ✅ 완료: `/api/v1/partner-road-alerts` read-only endpoint, TTL/priority/navigation_action/authority_action 변환, synthetic/private aggregate privacy 검증, 모바일 링크 smoke check, `/project` 파트너 알림 미리보기 패널 및 hazard/severity/confidence API 쿼리 연동 추가
13. 카메라/모델/대시보드 작업을 작은 단위로 계속 진행 ✅ 진행 중: `/api/v1/project-status`와 `/hermes`에 모델/라이브 탐지 redacted aggregate summary 추가, `road-hazard-events.v1`에 privacy-safe 도로 ROI preset 필터(`road_roi=all|lower_road|center_lane`) 추가 완료
14. ROI preset을 실제 live detection adapter 앞단의 로컬-only metadata 필터와 연결한다. ✅ 완료: 내부 `bbox_norm`은 local overlay/필터에만 사용하고 `/api/v1/live-detections?road_roi=...`는 redacted `roi_filter` summary만 추가 노출하도록 구현, 모바일 live polling도 현재 ROI 버튼 상태를 전달
15. public/mobile live-detections 계약에서 bbox/ROI geometry/fine model class를 구조적으로 차단한다. ✅ 완료: `/api/v1/live-detections` detections를 hazard/action/confidence summary로 redaction하고, public JSON guard와 mobile artifact validator에 forbidden key 검사를 추가
16. stale한 모바일 링크를 재발급하기 위한 Cloudflare Quick Tunnel PowerShell helper를 추가한다. ✅ 완료: `scripts/start_cloudflared_mobile.ps1`가 `http://127.0.0.1:9510`만 터널링하고 local/public privacy smoke check를 실행하도록 구현
17. 모바일 테스트 사용자/운영자 체크리스트를 API 문서에 추가한다. ✅ 완료: `docs/api/road_hazard_events_v1.md`에 loopback 서버 실행, local/public smoke check, privacy flag, `/api/v1/cctv-stream` 기본 403, 공개 금지 항목을 한 번에 확인하는 체크리스트 추가
18. `/api/v1/project-status`의 task 상태를 automation overall 상태와 계속 일관되게 유지한다. ✅ 완료: cron이 paused이면 `next-pipeline`도 `paused`, working이면 `in_progress`, idle/unknown이면 `queued`로 표시하고 회귀 테스트 추가
19. 각 단위마다 검증 → 진행일지 갱신 → Git commit

## 5. 자동 진행 주의

- 개인정보 관련이 아닌 무료/로컬/민감정보 비노출 범위에서는 계속 진행한다.
- 유료 리소스, 실제 개인정보 영상 공개, 인증 문제, 하드웨어 조정은 사용자에게 묻는다.
- 테스트 링크는 가능하면 매 보고마다 포함한다.
