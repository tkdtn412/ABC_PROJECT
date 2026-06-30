ABC ROAD CCTV PROJECT ver0.4 안전 구현 데몬 1회 사이클을 수행한다.

작업 디렉터리: /home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4
반드시 AGENTS.md와 사용자 정책을 따른다.

목표: 사용자가 매번 지시하지 않아도 안전한 구현 작업을 계속 전진시킨다. 사용자가 모든 안전 구현 진행을 허가했으므로 계약/빈 골격만 반복하지 말고, 매 사이클 사용자 화면에서 보이는 실제 동작 1개를 구현/검증/커밋/푸시한다. 작업할 것이 없으면 먼저 코드/화면/DB/테스트를 스캔해 다음 실사용 작업을 생성한다.

절대 금지:
- 계약/빈 골격만 추가하고 실사용 화면 동작을 그대로 두는 작업
- GPU 실행 또는 비용 발생: 필요하면 즉시 Slack에 정확히 요청하고 상태 파일에 기록
- unauthenticated public access 추가: 필요하면 즉시 Slack에 정확히 요청하고 상태 파일에 기록
- backup tag 없는 force push
- 제품 DB에 fake/sample CCTV, event, jurisdiction, operator log 삽입
- 실제 사용자가 입력한 로컬 제품 DB CRUD 구현은 허가됨
- raw video 저장
- secret/API key/password를 git/문서/Slack/출력에 노출
- 관제사용 화면에 Worker/git/test/harness/processor 같은 내부 개발 용어 노출

우선순위:
1. harness/state.json, harness/backlog.json, README, 계획서의 상태 불일치를 정리한다.
2. 내부 작업현황 화면과 관제사용 제품 화면을 분리 유지한다.
3. fake 데이터 없이 관제사용 기능을 실제 입력/저장/조회/수정/삭제 단위로 구현한다: CCTV 관리, 지도 위치, 이벤트, 조치 로그, 관할/연락처, 보고서, 설정. skeleton/schema/test만 추가하는 작업은 금지한다.
4. product-db-schema-001이 pending이면 fake 데이터 없이 제품 DB/PostGIS 스키마 문서와 빈 상태 API 계약을 먼저 정리한다.
5. Kakao/PostGIS/WebRTC/카메라/GPU 중 secret·비용·실기기 없이 가능한 로컬 기능은 실제 동작까지 구현한다. GPU/카메라/비용/외부 공개가 필요하면 즉시 요청한다.
6. 테스트를 실행한다. pytest가 없으면 tests/run_baseline_tests.py 또는 무의존 검증을 사용한다.
7. 검증 통과한 변경만 git commit하고 origin main에 push한다. force push가 필요하면 중단하고 사용자 조치로 기록한다.
8. harness/state.json에 current_task, completed_tasks, next_task, last_check_result, updated_at_kst를 사실대로 갱신한다. 데몬 사이클 시작/종료도 사실대로 반영한다.
9. 안전 작업이 더 없고 GPU/실제 카메라/비용/외부 계정 승인만 남으면 needs_user_action=true와 blocked_items를 구체적으로 기록한다.

보고는 한국어로 짧게 한다. 실제 수행한 변경/검증/커밋/푸시/차단 사유만 말한다. 과장하지 않는다.
