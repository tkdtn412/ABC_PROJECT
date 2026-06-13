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

## 2. 아직 하지 않은 것

- 실제 개발 시작 안 함
- GitHub repo clone/push 안 함
- `project_file`은 아직 Git 저장소가 아님
- Kanban board 초기화 안 함
- cron job 생성 안 함
- 카메라 테스트 안 함
- 유료 GPU/클라우드 사용 안 함

## 3. 사용자가 결정해야 할 것

1. project_file 처리 방식
   - 빈 폴더에 repo clone
   - 현재 폴더를 git init 후 remote 연결
   - 별도 임시 clone 후 파일 이동

2. Slack 운영 방식
   - manager DM으로만 받을지
   - 특정 Slack 채널을 home으로 쓸지
   - worker 결과를 manager가 요약해서 보낼지

3. 자동화 시작 방식
   - Kanban만 먼저 사용할지
   - Cron 일일 보고도 같이 사용할지
   - 완전 자동은 어느 범위까지 허용할지

4. 비용 한도
   - 클라우드 GPU 사용 가능 여부
   - 1회 사용 한도
   - 월 사용 한도

5. 하드웨어 준비
   - 카메라 몇 대를 동시에 테스트할지
   - 전원 공급형 USB 허브 구매 여부
   - 외장 SSD 필요 여부

## 4. 다음 세션에서 추천하는 시작 순서

사용자가 승인하면 다음 순서로 시작한다.

1. project_file을 GitHub repo와 연결
2. Kanban board 초기화
3. 첫 작업 카드 생성
   - devopsworker: 저장소/환경 준비
   - visionworker: 카메라 장치 조사
   - backendworker: 이벤트 스키마 초안
4. manager가 Slack으로 진행 상황 보고

## 5. 주의

이 문서는 실행 계획이 아니라 대기 목록이다. 사용자 승인 전에는 자동 작업을 시작하지 않는다.
