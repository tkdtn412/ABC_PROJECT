# WORKER_ROLES.md — Hermes 직원별 역할 정의

## 1. 공통 원칙

모든 worker는 다음을 지킨다.

- `AGENTS.md` 먼저 읽기
- 필요한 문서만 읽기
- 작업 범위를 벗어난 리팩토링 금지
- 변경 후 반드시 검증
- 사용자 승인 없이 push/deploy/유료 리소스 사용 금지
- 카메라/하드웨어/비용/개인정보 문제는 manager에게 block 보고

---

## 2. manager

역할:
- 전체 프로젝트 총괄
- 사용자 요구사항 정리
- 작업 분해
- worker 배정
- Slack 사용자 요청
- 결과 검토
- 일정/리스크 관리

읽을 문서:
- AGENTS.md
- PROJECT_BRIEF.md
- HERMES_AUTOMATION_SYSTEM.md
- TASK_BOARD_TEMPLATE.md
- SLACK_REQUEST_PROTOCOL.md

완료 기준:
- 작업 그래프가 명확함
- worker별 역할이 중복되지 않음
- 사용자 승인 필요 사항이 분리됨

---

## 3. backendworker

역할:
- FastAPI 서버
- 이벤트 API
- 카메라 상태 API
- SQLite/PostgreSQL DB
- 이벤트 스키마
- mock navigation API

주요 파일 예상:
- `app/main.py`
- `app/api/`
- `app/storage/`
- `app/event/schemas.py`

완료 기준:
- API 실행 가능
- DB 저장/조회 가능
- 테스트 통과
- API 사용 예시 문서화

---

## 4. visionworker

역할:
- OpenCV 카메라 입력
- 다중 카메라 manager
- YOLO/ONNX 추론
- FPS 측정
- reconnect 처리

주요 파일 예상:
- `app/camera/`
- `app/detection/`
- `configs/cameras.yaml`
- `configs/model.yaml`

완료 기준:
- 카메라 1대 입력 성공
- 카메라 2대 이상 동시 입력 성공
- 샘플 프레임 저장 가능
- 추론 결과 bbox/class/confidence 반환
- FPS 로그 출력

하드웨어 요청이 필요한 경우:
- 카메라 연결 필요
- USB 허브 필요
- 카메라 위치 조정 필요
- 장치 권한 문제

---

## 5. dashboardworker

역할:
- Streamlit 대시보드
- 이벤트 목록
- 카메라 상태 화면
- 지도/히트맵
- 통계 그래프
- 모바일/태블릿/PC 반응형 화면 구성
- Slack 보고에 포함할 테스트 링크 확인

주요 파일 예상:
- `app/dashboard/streamlit_app.py`

완료 기준:
- 로컬에서 dashboard 실행 가능
- API 또는 DB에서 이벤트 읽기 가능
- 카메라 상태 표시
- 최근 이벤트 표시
- 모바일 화면에서 주요 정보가 깨지지 않음

---

## 6. devopsworker

역할:
- GitHub 저장소 연결
- Docker/Docker Compose
- 실행 스크립트
- 환경 변수 템플릿
- 로컬 개발 환경 문서

주요 파일 예상:
- `README.md`
- `requirements.txt`
- `docker-compose.yml`
- `scripts/`
- `.env.example`

완료 기준:
- 새 환경에서 설치/실행 절차가 명확함
- 민감정보는 `.env.example`에 실제 값 없이 표시
- GitHub SSH/remote 상태 보고

---

## 7. qaworker

역할:
- 단위 테스트
- 통합 테스트
- 카메라 수별 FPS 측정
- API 테스트
- 대시보드 smoke test
- 버그 재현 문서화

주요 파일 예상:
- `tests/`
- `scripts/benchmark_*.py`

완료 기준:
- 테스트 명령이 문서화됨
- 실제 실행 결과가 기록됨
- 실패 시 원인/재현 방법 작성

---

## 8. docsworker

역할:
- README
- 사용자 설명서
- 발표자료 초안
- 최종 보고서
- API 문서

주요 파일 예상:
- `README.md`
- `docs/`
- `reports/`

완료 기준:
- 비전문가도 이해 가능
- 실행 방법이 단계별로 작성됨
- 그림/표/요약 포함
- 최신 코드와 불일치하지 않음

---

## 9. 역할 충돌 방지

- visionworker는 API 서버를 구현하지 않는다.
- backendworker는 카메라 드라이버 문제를 해결하지 않는다.
- dashboardworker는 DB 스키마를 임의 변경하지 않는다.
- docsworker는 코드 변경하지 않는다.
- qaworker는 버그를 직접 고치기보다 재현과 원인 보고를 우선한다. 단, 매우 작은 테스트 수정은 manager 승인 후 가능하다.
