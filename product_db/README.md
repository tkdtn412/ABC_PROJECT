# ver0.4 제품 DB 마이그레이션

> 현황 (2026-07-03): 아래 PostgreSQL+PostGIS 마이그레이션은 **아직 적용되지 않은 목표 스키마**다. 현재 런타임 저장소는 로컬 **SQLite** (`data/product.db`, `operator_records` 단일 테이블)이며, **DB 방향은 Supabase(관리형 PostgreSQL/PostGIS)로 통일**한다. 자체 호스팅 Postgres 서술은 Supabase 기준으로 읽는다.

이 디렉터리는 관제사용 제품 DB의 (목표) 스키마 골격만 관리한다.

## 현재 파일

- `migrations/001_initial_empty_product_schema.sql`: (목표) PostgreSQL + PostGIS용 초기 빈 DB 스키마 — 미적용, Supabase 이관 시 참고용
- `scripts/validate_product_migration.py`: DB 접속 없이 migration 정적 안전 검사를 수행한다.

## Migration 안전 검사 현재 범위

- `python3 scripts/validate_product_migration.py --json`으로 제품 DB migration을 검사한다.
- 검사 항목은 제품 DB seed 없음, secret 값 힌트 없음, 원본 영상 저장 컬럼 힌트 없음, CCTV status 계약 일치다.
- 이 검사는 PostgreSQL/PostGIS에 연결하지 않고 제품 DB 행을 만들거나 수정하지 않는다.

## 관제 메뉴 이동 현재 범위

- 관제 화면에는 지도, CCTV 관리, 이벤트, 조치 로그, 관할/연락처, 보고서, 설정으로 이동하는 화면 안 바로가기를 표시한다.
- `/api/product/operator-menus` 계약은 메뉴 라벨과 `/operator/product#...` 경로만 반환한다.
- 현재 응답은 `items: []`, `writes_enabled: false`, `reads_product_row: false`이며 제품 DB 행을 조회하거나 만들지 않는다.
- `/api/product/map-markers`는 지도 표시 항목 API 계약이며 `cctv_markers: []`, `event_markers: []`를 반환한다.
- 지도 표시 항목도 `reads_product_row: false`, `external_call_attempted: false`이며 제품 DB 조회, Kakao 외부 호출, 임의 마커 생성을 하지 않는다.

## CCTV 등록 폼 현재 범위

- 관제 화면에는 CCTV 등록 폼 골격을 표시한다.
- 저장 비활성 상태이며 실제 PostgreSQL/PostGIS 연결 전에는 행을 만들지 않는다.
- 저장 전 preview 계약은 필수값·좌표 범위·문자 길이를 확인하지만 제품 DB에 쓰지 않는다.
- 저장 API도 비활성 상태로 두며 조건 충족 전에는 요청이 와도 제품 DB 행을 만들지 않는다.
- 관제사 입력 전까지 행 생성 없음이 정상 상태다.

## CCTV 수정/비활성화 현재 범위

- 관제 화면에는 CCTV 수정 준비 영역을 표시한다.
- 실제 등록된 CCTV가 없으면 선택한 CCTV 없음 상태를 보여준다.
- `/api/product/cctv-edit` 계약은 입력 검증만 수행하고 제품 DB 행을 수정하거나 비활성화하지 않는다.
- 실제 PostgreSQL/PostGIS 연결과 기존 실제 CCTV 선택 전까지 수정 저장과 비활성화는 비활성 상태다.

## CCTV 상세 조회 현재 범위

- 관제 화면에는 CCTV 상세 확인 준비 영역을 표시한다.
- `/api/product/cctv-detail` 계약은 `camera_id` 조회값만 검증하고 `item: null`, `found: false`를 반환한다.
- 상세 확인은 `reads_product_row: false`이며 실제 CCTV 행을 조회하거나 만들지 않는다.
- `/api/product/cctv-statistics`는 CCTV 통계 API 계약이며 실제 CCTV 등록 전에는 통계가 모두 0이다.
- CCTV 통계도 `reads_product_row: false`이며 제품 DB 행 조회나 CCTV 행 생성을 하지 않는다.
- 실제 CCTV 상세 조회는 제품 DB 연결과 관제사가 등록한 실제 CCTV가 준비된 뒤 별도 범위에서 켠다.

## 실시간 영상 연결 현재 범위

- 관제 화면에는 실시간 영상 연결 준비 영역을 표시한다.
- `/api/product/camera-connections` 계약은 실제 연결 행 없이 `items: []`, `total_count: 0`을 반환한다.
- 현재 응답은 `external_call_attempted: false`, `raw_video_storage_enabled: false`이며 카메라 sender 호출, 제품 DB 쓰기, 원본 영상 저장을 하지 않는다.
- `/api/product/camera-nodes`는 카메라 장치 등록/상태 API 계약이며 현재 `items: []`, `total_count: 0`만 반환한다.
- 카메라 장치 계약도 `external_call_attempted: false`, `raw_video_storage_enabled: false`이며 제품 DB 행을 조회하거나 만들지 않는다.
- `/api/product/camera-node-registration-save`는 카메라 장치 등록 저장 API 비활성 계약이며 장치 식별자, 표시명, 연결 방식, 연결 참조 입력만 검증한다.
- 카메라 장치 등록 저장도 `external_call_attempted: false`, `raw_video_storage_enabled: false`이며 제품 DB 행을 만들거나 수정하지 않는다.
- `/api/product/camera-sender-readiness`는 카메라 sender 준비상태 API 계약이며 실제 카메라를 열지 않는다.
- 현재 응답은 `camera_attempted: false`, `sender_started: false`, `network_attempted: false`, `raw_video_storage_enabled: false`이며 런타임 설정 이름만 확인하고 실제 카메라를 열지 않는다.
- `/api/product/webrtc-signaling-readiness`는 실시간 연결 중계 준비상태 API 계약이며 외부 중계 서버에 연결하지 않는다.
- 현재 응답은 `network_attempted: false`, `camera_attempted: false`, `sender_started: false`, `raw_video_storage_enabled: false`이며 런타임 설정 이름만 확인한다.
- `/api/product/webrtc-session-preview`는 실시간 연결 세션 preview API 계약이며 연결 대상 CCTV, 중계 방 식별자, 확인 방식만 검증한다.
- 세션 preview도 `network_attempted: false`, `sender_started: false`, `raw_video_storage_enabled: false`이며 제품 DB에 연결 세션을 만들지 않는다.
- `/api/product/live-view-quality-gate`는 실시간 영상 품질 확인 기준 API 계약이며 실제 카메라 품질 확인 전 통과/목표 기준만 제공한다.
- 품질 기준 응답은 `video_pass_fps: 25`, `video_target_fps: 30`, `camera_attempted: false`, `gpu_attempted: false`, `raw_video_storage_enabled: false`이며 실제 카메라/GPU를 실행하지 않는다.
- `/api/product/live-view-quality-evidence-preview`는 실시간 영상 품질 확인 결과 preview API 계약이며 확인 수치 입력 형태만 검증한다.
- 결과 preview도 `real_gate_passed: false`, `camera_attempted: false`, `gpu_attempted: false`, `raw_video_storage_enabled: false`이며 실제 통과 판정, 카메라 실행, 제품 DB 쓰기를 하지 않는다.
- `/api/product/live-view-gate-approval-checklist`는 실제 카메라 확인 전 필요 조건 API 계약이며 실제 CCTV 등록, 카메라 장치 승인, 송신 설정 준비, 반복 확인 증거가 필요함을 표시한다.
- 필요 조건 응답은 `camera_attempted: false`, `sender_started: false`, `gpu_attempted: false`, `raw_video_storage_enabled: false`이며 실제 카메라 품질 통과 판정을 하지 않는다.
- `/api/product/live-view-storage-policy`는 영상 저장 정책 API 계약이며 원본 저장, 프레임 캡처, 클립 내보내기, 보관 기간 정책을 모두 비활성으로 표시한다.
- 저장 정책 응답은 `raw_video_storage_enabled: false`, `frame_snapshot_storage_enabled: false`, `clip_export_enabled: false`, `retention_policy_enabled: false`이며 별도 승인 전에는 영상 저장 기능을 켜지 않는다.
- `/api/product/event-clip-request-save`는 이벤트 클립 요청 저장 API 비활성 계약이며 이벤트, CCTV, 요청자, 요청 범위 입력 형태만 검증한다.
- 클립 요청도 `raw_video_storage_enabled: false`, `clip_export_enabled: false`, `writes_enabled: false`이며 원본 영상/클립을 저장하지 않고 제품 DB 행을 만들지 않는다.
- `/api/product/camera-connection-preview` 계약은 연결 대상 CCTV, 연결 참조, 방식, 표시명만 검증한다.
- 연결 확인 preview도 `external_call_attempted: false`, `raw_video_storage_enabled: false`이며 실제 sender 호출이나 제품 DB 쓰기를 하지 않는다.
- 실제 영상 보기는 실제 CCTV 등록, 승인된 카메라 sender, 관제사 확인 후 별도 범위에서 켠다.

## 이벤트 목록/상태 필터 현재 범위

- 관제 화면에는 실제 이벤트가 없을 때 빈 목록과 상태/유형별 보기 준비 문구를 표시한다.
- `/api/product/events` 계약은 `event_status`, `event_type`, `camera_id`, `occurred_from`, `occurred_to` 필터 형태만 고정한다.
- 현재 응답은 `items: []`, `total_count: 0`이며 제품 DB 조회, 제품 DB 쓰기, 이벤트 행 생성은 하지 않는다.
- `/api/product/event-statistics`는 이벤트 통계 API 계약이며 실제 이벤트 수신 전에는 통계가 모두 0이다.
- 이벤트 통계도 `reads_product_row: false`, `gpu_attempted: false`이며 제품 DB 행 조회나 GPU 분석을 하지 않는다.
- `/api/product/events-status-update` 계약은 `event_id`, `event_status`, `operator_id`, `status_note` 입력 검증만 수행한다.
- 상태 변경은 `writes_enabled: false`, `updates_product_row: false`이며 실제 이벤트 행을 수정하지 않는다.
- `/api/product/events-assignment-save` 계약은 `event_id`, `assignee_operator_id`, `assigned_by`, 선택 관할/메모 입력 검증만 수행한다.
- 담당 배정은 `writes_enabled: false`, `updates_product_row: false`이며 담당 배정이나 조치 기록을 저장하지 않는다.
- `/api/product/events-escalation-save` 계약은 `event_id`, `escalation_target`, `requested_by`, 선택 이관 메모 입력 검증만 수행한다.
- 관할 이관은 `writes_enabled: false`, `updates_product_row: false`이며 이벤트 행이나 조치 기록을 저장하지 않는다.
- `/api/product/events-review-note-save`는 이벤트 검토 메모 저장 API 비활성 계약이며 `event_id`, `reviewed_by`, `review_note`, 선택 검토 상태 입력 형태만 검증한다.
- 검토 메모도 `writes_enabled: false`, `updates_product_row: false`이며 이벤트 행을 수정하거나 조치 기록을 만들지 않는다.
- `/api/product/events-follow-up-save`는 이벤트 후속 확인 저장 API 비활성 계약이며 `event_id`, `follow_up_at`, `requested_by`, 선택 후속 확인 메모 입력 형태만 검증한다.
- 후속 확인도 `writes_enabled: false`, `updates_product_row: false`이며 이벤트 행을 수정하거나 조치 기록을 만들지 않는다.
- `/api/product/events-detail` 계약은 `event_id` 조회값만 검증하고 `item: null`, `found: false`를 반환한다.
- 상세 확인은 `reads_product_row: false`이며 실제 이벤트 행을 조회하거나 만들지 않는다.
- 실제 이벤트 수신/저장은 카메라 sender, 분석 파이프라인, 제품 DB 연결이 준비된 뒤 별도 승인 범위에서 켠다.

## 조치 로그 현재 범위

- 관제 화면에는 실제 조치 기록이 없을 때 빈 목록과 조치 유형별 보기 준비 문구를 표시한다.
- `/api/product/action-logs` 계약은 `action_type`, `event_id`, `operator_id`, `created_from`, `created_to` 필터 형태만 고정한다.
- 현재 응답은 `items: []`, `total_count: 0`이며 제품 DB 조회, 제품 DB 쓰기, 조치 로그 행 생성은 하지 않는다.
- `/api/product/action-log-statistics`는 조치 로그 통계 API 계약이며 실제 조치 기록 생성 전에는 통계가 모두 0이다.
- 조치 통계도 `reads_product_row: false`이며 제품 DB 행 조회나 조치 로그 행 생성을 하지 않는다.
- `/api/product/action-log-detail` 계약은 `action_log_id` 조회값만 검증하고 `item: null`, `found: false`를 반환한다.
- 상세 확인은 `reads_product_row: false`이며 실제 조치 로그 행을 조회하거나 만들지 않는다.
- `/api/product/action-log-save` 계약은 조치 작성 입력 검증만 수행하고 제품 DB 행 생성/수정을 하지 않는다.
- 실제 조치 로그 저장/조회는 제품 DB 연결과 운영자 입력 흐름이 준비된 뒤 별도 범위에서 켠다.

## 관할/연락처 등록 현재 범위

- 관제 화면에는 관할 등록 준비 영역을 표시한다.
- `/api/product/jurisdictions-registration-save` 계약은 관할명, 관할 유형, 담당 지역, 주소, 연락처 참조 입력 형태만 고정한다.
- 현재 응답은 `writes_enabled: false`, `creates_product_row: false`, `updates_product_row: false`이며 제품 DB 행을 생성/수정하지 않는다.
- `/api/product/jurisdiction-statistics`는 관할 통계 API 계약이며 실제 관할 등록 전에는 관할 유형별/활성 상태별 통계가 모두 0이다.
- 관할 통계도 `reads_product_row: false`이며 제품 DB 행 조회나 관할 행 생성을 하지 않는다.
- `/api/product/jurisdictions-edit`는 관할/연락처 수정 API 비활성 계약이며 기존 관할 식별자, 관할명, 유형, 담당 지역, 주소, 연락처 참조, 활성 여부 입력만 검증한다.
- 수정 요청도 `updates_product_row: false`, `deactivates_product_row: false`이며 제품 DB 행을 수정하거나 비활성화하지 않는다.
- 실제 관할/연락처 저장은 제품 DB 연결과 관제사가 확인한 실제 관할 정보가 준비된 뒤 별도 범위에서 켠다.

## 설정 메뉴/항목 필터 현재 범위

- 관제 화면에는 실제 설정이 없을 때 빈 목록과 설정 항목별 보기 준비 문구를 표시한다.
- `/api/product/settings` 계약은 `operator_id`, `setting_key`, `scope` 필터 형태만 고정한다.
- 현재 응답은 `items: []`, `total_count: 0`이며 제품 DB 조회, 제품 DB 쓰기, 설정 행 생성/수정은 하지 않는다.
- `/api/product/settings-detail` 계약은 `setting_id` 조회값만 검증하고 `item: null`, `found: false`를 반환한다.
- 상세 확인은 `reads_product_row: false`이며 실제 설정 행을 조회하거나 만들지 않는다.
- `/api/product/settings-save` 계약은 설정 저장 입력 검증만 수행하고 제품 DB 행 생성/수정을 하지 않는다.
- `/api/product/settings-reset`은 설정 초기화 API 비활성 계약이며 초기화 대상 사원, 설정 항목, 범위, 요청자 입력만 검증한다.
- 초기화 요청도 `updates_product_row: false`, `deletes_product_row: false`이며 제품 DB 설정 행을 수정하거나 삭제하지 않는다.
- 실제 설정 저장/조회/초기화는 제품 DB 연결과 운영자 입력 흐름이 준비된 뒤 별도 범위에서 켠다.

## 보고서 상세 현재 범위

- 관제 화면에는 실제 보고서가 없을 때 보고서 상세 확인 준비 문구를 표시한다.
- `/api/product/reports-detail` 계약은 `report_id` 조회값만 검증하고 `item: null`, `found: false`를 반환한다.
- 상세 확인은 `reads_product_row: false`이며 실제 보고서 행을 조회하거나 만들지 않는다.
- `/api/product/report-statistics`는 보고서 통계 API 계약이며 실제 보고서 생성 전에는 통계가 모두 0이다.
- 보고서 통계는 `reads_product_row: false`, `export_file_created: false`이며 제품 DB 조회와 파일 생성을 하지 않는다.
- `/api/product/reports-request-save` 계약은 보고서 유형, 기간, 요청자 입력 검증만 수행하고 제품 DB 보고서 요청 행을 만들지 않는다.
- `/api/product/reports-export-request`는 보고서 내보내기 요청 API 비활성 계약이며 보고서 식별자, 내보내기 형식, 요청자 입력만 검증한다.
- 내보내기 요청도 `reads_product_row: false`, `export_file_created: false`이며 제품 DB 행을 조회하거나 파일을 만들지 않는다.
- 실제 보고서 생성 요청 저장/조회/내보내기는 제품 DB 연결과 실제 운영 데이터가 준비된 뒤 별도 범위에서 켠다.

## 운영 요약 지표 현재 범위

- `/api/product/operational-summary` 계약은 관제 화면과 보고서 첫 화면용 핵심 수치를 모두 0으로 반환한다.
- 현재 응답은 `items: []`, `total_count: 0`, `writes_enabled: false`, `reads_product_row: false`이며 제품 DB 행을 조회하거나 만들지 않는다.
- 포함 지표는 등록 CCTV 수, 정상/오프라인/비활성 CCTV 수, 이벤트 수, 조치 수, 미처리 수, 관할 미등록 수다.
- 실제 요약 지표 계산은 제품 DB 연결과 실제 운영 데이터가 준비된 뒤 별도 범위에서 켠다.

## 실제 DB 런타임 설정 이름

실제 PostgreSQL/PostGIS 값은 git에 넣지 않고 서버 런타임에만 둔다.

- `PRODUCT_DB_DSN`: 실제 접속 문자열 이름만 정의, 값은 `.env.local` 또는 서버 secret에 저장
- `PRODUCT_DB_SSLMODE`: SSL 동작 모드
- `PRODUCT_DB_SCHEMA`: 기본 `public`
- `PRODUCT_DB_CONNECT_TIMEOUT_SECONDS`: 선택 연결 대기 시간

현재 코드는 이 이름들을 계약으로만 노출하며 실제 DB 연결이나 제품 DB 쓰기는 하지 않는다.

## DB 준비상태 API 현재 범위

- `/api/product-db/readiness`는 로그인 후 접근 가능한 준비상태 계약이다.
- 필수 런타임 설정 이름별 존재 여부만 반환하고 실제 값은 반환하지 않는다.
- 연결 시도, 제품 DB 쓰기, 제품 행 생성은 모두 비활성 상태다.
- 필수 값이 준비돼도 별도 승인된 연결 확인 전에는 저장 기능을 켜지 않는다.

## Kakao 준비상태 API 현재 범위

- `/api/kakao/readiness`는 로그인 후 접근 가능한 준비상태 계약이다.
- `KAKAO_JAVASCRIPT_KEY`, `KAKAO_REST_API_KEY` 이름별 존재 여부만 반환하고 실제 키 값은 반환하지 않는다.
- Kakao 외부 호출, 제품 DB 쓰기, 제품 행 생성은 모두 비활성 상태다.
- 필수 값이 준비돼도 허용 도메인 확인과 별도 승인된 연결 확인 전에는 지도/주소 호출을 켜지 않는다.

## 로그인/권한 정책 현재 범위

- `/api/auth/policy`는 로그인 후 접근 가능한 정책 상태 계약이다.
- `/api/auth/session`은 현재 로그인 사원 확인 계약이다.
- `/logout`은 현재 사원 세션 종료 경로이며 쿠키 만료와 서버 메모리 세션 토큰 제거만 수행한다.
- `scripts/show_login_accounts.py`는 로컬 로그인 DB에 등록된 사원 아이디/표시명/권한/활성 상태와 접속 주소만 확인한다.
- 회원가입과 외부 로그인은 비활성 상태다.
- 계정은 사전 등록된 사원 계정만 사용하고 비밀번호 원문 저장은 허용하지 않는다.
- 현재 응답은 제품 DB 행을 만들거나 수정하지 않는다.
- secret 값을 반환하지 않는다.
- `/api/auth/session`은 비밀번호/API key/secret 값을 반환하지 않는다.
- `/logout`은 비밀번호/API key/secret 값을 반환하지 않는다.
- `scripts/show_login_accounts.py`도 비밀번호/hash/salt/API key/secret 값을 반환하지 않는다.

## 운영 원칙

- 제품 DB는 처음에 빈 DB 상태로 시작한다.
- 제품 데이터 seed 금지: CCTV, 이벤트, 관할, 조치 로그 행을 자동 생성하지 않는다.
- 관제사가 직접 입력하거나 실제 관제 과정에서 생성된 데이터만 저장한다.
- 원본 영상은 저장하지 않는다.
- 실제 연결 문자열과 키 값은 런타임 환경에만 둔다.

## 적용 전 필요 조건

1. 사용자가 승인한 PostgreSQL/PostGIS 실행 환경
2. 서버 로컬 환경변수에 저장된 DB 접속 정보
3. 운영자가 입력한 실제 CCTV/관할 데이터

현재 안전 구현 범위는 파일 골격과 검증까지이며, 실제 DB 접속 또는 비용이 발생하는 실행은 하지 않는다.
