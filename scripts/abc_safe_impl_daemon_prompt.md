ABC ROAD CCTV PROJECT ver0.4 안전 구현 데몬 1회 사이클을 수행한다.

작업 디렉터리: /home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4
반드시 AGENTS.md와 사용자 정책을 따른다.

목표: 사용자가 매번 지시하지 않아도 안전한 구현 작업을 계속 전진시킨다. 이 1회 사이클에서는 현재 상태를 확인하고, 가장 안전하고 작은 다음 작업 1개를 실제로 구현/검증/커밋/푸시한다. 작업할 것이 없으면 그 이유를 상태 파일에 정확히 남긴다.

절대 금지:
- GPU 실행 또는 비용 발생
- unauthenticated public access 추가
- backup tag 없는 force push
- 제품 DB에 fake/sample CCTV, event, jurisdiction, operator log 삽입
- raw video 저장
- secret/API key/password를 git/문서/Slack/출력에 노출
- 관제사용 화면에 Worker/git/test/harness/processor 같은 내부 개발 용어 노출

우선순위:
1. harness/state.json, harness/backlog.json, README, 계획서의 상태 불일치를 정리한다.
2. 내부 작업현황 화면과 관제사용 제품 화면을 분리 유지한다.
3. fake 데이터 없이 빈 상태의 관제사용 기능을 확장한다: 지도, CCTV 관리, 이벤트, 조치 로그, 관할/연락처, 보고서, 설정 메뉴/route/API skeleton/schema/test.
4. product-db-schema-001이 pending이면 fake 데이터 없이 제품 DB/PostGIS 스키마 문서와 빈 상태 API 계약을 먼저 정리한다.
5. Kakao/PostGIS/WebRTC/카메라/GPU 중 secret·비용·실기기 승인이 필요 없는 코드/문서/test 골격만 진행한다.
6. 테스트를 실행한다. pytest가 없으면 tests/run_baseline_tests.py 또는 무의존 검증을 사용한다.
7. 검증 통과한 변경만 git commit하고 origin main에 push한다. force push가 필요하면 중단하고 사용자 조치로 기록한다.
8. harness/state.json에 current_task, completed_tasks, next_task, last_check_result, updated_at_kst를 사실대로 갱신한다. 데몬 사이클 시작/종료도 사실대로 반영한다.
9. 안전 작업이 더 없고 GPU/실제 카메라/비용/외부 계정 승인만 남으면 needs_user_action=true와 blocked_items를 구체적으로 기록한다.

보고는 한국어로 짧게 한다. 실제 수행한 변경/검증/커밋/푸시/차단 사유만 말한다. 과장하지 않는다.
