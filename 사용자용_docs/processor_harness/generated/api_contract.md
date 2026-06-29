# API contract 초안

## 출처

- source_of_truth: `사용자용_docs/plan_0_3.md`
- plan_step: API contract 초안 작성
- execution_layer: `사용자용_docs/processor_harness/`

## 실행 원칙

- 이 파일은 계획서 다음 단계를 Worker Runner가 안전하게 쪼개기 위한 중간 실행 문서다.
- 실제 코드/DB/GPU/배포 변경은 별도 task JSON과 검증을 거쳐 수행한다.
- 기존 문서와 충돌하면 `plan_0_3.md`를 우선하고 중단/보고한다.

<!-- AUTO-MENU-API-CONTRACT -->

## 관제 메뉴 API contract

- `GET /api/events`: 이벤트 목록 조회
- `POST /api/events/{event_id}/actions`: 관제사 조치 기록
- `GET /api/events/{event_id}/actions`: 관제사 조치 이력 조회
- `GET /api/cameras`: 카메라/sender 상태 조회
- `POST /api/cameras`: 실제 연결 전 카메라 메타데이터 등록
- `GET /api/camera/readiness`: 노트북 sender 연결 전 서버 수신 준비 상태 조회
- `GET /api/gpu/readiness`: AWS GPU/YOLO 실행 전 승인·비용·상태 준비 정보 조회

이 endpoint들은 GPU/실제 카메라 승인 없이 계속 구현 가능한 CPU API 안전 작업이다. 단, readiness endpoint는 “준비/보류”를 명확히 표시하고 실제 연결 또는 YOLO 실행 성공으로 표시하지 않는다.

<!-- SETTINGS-API-CONTRACT -->

## 설정 API contract

- `GET /api/settings/jurisdictions`: 관할 설정 조회
- `POST /api/settings/jurisdictions`: 관할 설정 추가
- `GET /api/workflow`: 관제 처리 흐름 조회
