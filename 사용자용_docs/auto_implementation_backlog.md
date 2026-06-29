# 자동 구현 Backlog

## 즉시 자동 처리 가능

1. 운영 대시보드 표현 정확성 개선
2. API 상태 계약 테스트 추가
3. 사용자용 문서 보강
4. Worker Runner 안전 작업 타입 확장

## 승인 후 처리

1. GPU 가동
2. 실제 카메라 루프 검증
3. 외부 배포/터널 고정화
4. 대규모 UI 리팩터링

## 상태 표현 원칙

- 작업 없음은 작업 없음으로 표시한다.
- 검증 루프와 실제 구현을 분리해서 표시한다.
- 완료 표시는 테스트/API/화면 근거가 있을 때만 사용한다.

<!-- CONTINUOUS-MENU-BACKLOG -->

## 계속 자동 진행할 안전 구현 후보

1. operator-web 계획 메뉴 모델/표시/스타일 구현
2. 이벤트 mock API와 이벤트 상세 패널 구현
3. 카메라 sender 상태를 관제 화면 카드에 연결
4. 처리 이력 mock 저장/조회 API 구현
5. 관리자 설정 화면 초안 구현

위 항목은 GPU/실제 카메라/외부 배포 승인 없이도 계속 진행 가능한 안전 작업이다.

<!-- CONTINUOUS-API-DB-BACKLOG -->

## 다음 CPU/API/DB 안전 구현 후보

1. `/api/events` mock 조회 endpoint
2. `/api/events/{id}/actions` 관제사 조치 기록 endpoint
3. `/api/cameras` camera/sender 상태 조회 endpoint
4. `/api/settings/jurisdictions` 관할 설정 mock endpoint
5. SQLite/PostgreSQL 호환 schema 파일 추가

이 항목들은 실제 카메라/GPU 승인 없이도 계속 진행 가능한 서버 측 안전 구현이다.
