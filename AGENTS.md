# AGENTS.md — ABC_PROJECT Hermes 작업 지침

이 파일은 Hermes Agent가 `/home/jjy_laptop/hrd/ABC_PROJECT/project_file`를 작업 디렉터리로 사용할 때 가장 먼저 읽어야 하는 프로젝트 운영 지침이다.

## 1. 현재 단계

현재 단계는 “프로젝트 자동화 시스템 구성 및 문서화” 단계다.

아직 실제 개발 작업을 시작하지 않는다.

금지:
- 실제 feature 구현 시작 금지
- 장시간 자동 실행 금지
- cron/kanban 작업을 실제로 생성해 무한 실행시키기 금지
- GitHub에 push 금지
- 사용자의 명시 승인 없이 유료 클라우드/GPU 사용 금지

허용:
- 문서 작성
- 폴더 구조 제안
- 작업 분해안 작성
- Hermes manager/worker 운영 설계
- 테스트용 명령 제안

## 2. 프로젝트 핵심 목표

도로 CCTV 또는 다중 카메라 영상을 AI로 분석하여 도로 위험 요소를 감지하고, 도로 관리 당국과 내비게이션 업체에 실시간 위험 이벤트 데이터를 제공하는 MVP를 만든다.

초기 감지 대상:
- 포트홀/도로 파손
- 장애물/낙하물/쓰레기
- 사고 차량/정차 차량

확장 감지 대상:
- 야생동물
- 공사 구간
- 침수/결빙

## 3. 실제 프로젝트 파일 위치

실제 개발 파일은 이 폴더 아래에 생성한다.

- 작업 루트: `/home/jjy_laptop/hrd/ABC_PROJECT/project_file`
- 사용할 GitHub 저장소: `git@github.com:wjswpdbs7-code/ABC_PROJECT.git`

GitHub SSH 원격 접근은 확인 완료되었다. `git@github.com:wjswpdbs7-code/ABC_PROJECT.git`의 HEAD는 `34e21f4a519c543e7069a785cdfbdc602a9f5fcb`로 확인되었다. 단, `project_file` 폴더는 아직 Git 저장소로 초기화/clone되지 않았다.

## 4. 토큰 절약 원칙

Hermes는 항상 다음 순서로 작업한다.

1. 이 `AGENTS.md`를 먼저 확인한다.
2. 필요한 경우에만 `ai_docs/PROJECT_BRIEF.md`를 읽는다.
3. 역할별 작업이면 `ai_docs/WORKER_ROLES.md`에서 자기 역할 부분만 읽는다.
4. 토큰 관리 기준은 `ai_docs/TOKEN_BUDGET.md`를 따른다.
5. Codex 할당량 소진/회복 대응은 `ai_docs/QUOTA_RECOVERY_SYSTEM.md`를 따른다.
6. Slack 요청/사용자 확인은 `ai_docs/SLACK_REQUEST_PROTOCOL.md`를 따른다.
7. 모바일 테스트 링크/피드백/반응형 디자인은 `ai_docs/MOBILE_FEEDBACK_PROTOCOL.md`를 따른다.
8. 전체 문서를 한 번에 모두 읽지 않는다.
9. 큰 파일은 필요한 섹션만 읽는다.
10. 작업 전후에는 짧은 요약을 남긴다.

## 5. 매니저-직원 구조

권장 구조:
- manager: 전체 조율, 작업 분해, Slack 사용자 요청, PR/결과 검토
- backendworker: FastAPI, DB, 이벤트 API
- visionworker: OpenCV, 카메라, YOLO 추론
- dashboardworker: Streamlit, 지도, 통계 화면
- devopsworker: GitHub, Docker, 실행 스크립트, 환경 구성
- qaworker: 테스트, 성능 측정, 버그 검증
- docsworker: 문서, 보고서, 발표자료, 사용자 설명서

현재 실제 Hermes 프로필은 `default`, `manager`, `backendworker`, `visionworker`, `dashboardworker`, `devopsworker`, `qaworker`, `docsworker`가 생성되어 있다.

## 6. Slack으로 사용자에게 요청해야 하는 경우

다음 경우에는 작업을 멈추고 manager가 Slack으로 사용자에게 요청한다.

기본 Slack 운영 규칙:
- 리소스/하드웨어/사용자 결정 요청 대상: 전제윤
- 중간 진행 보고 대상: `보고서` 채널
- worker가 직접 장황하게 보고하지 않고 manager가 요약해서 보고한다.
- 보고 시 테스트 가능한 화면이 있으면 모바일에서 바로 열 수 있는 브라우저 링크를 함께 보낸다.

- 추가 카메라 연결이 필요할 때
- 카메라 위치/각도 조정이 필요할 때
- USB 허브, 케이블, 저장장치 등 하드웨어 구매가 필요할 때
- GitHub SSH 인증/권한 문제가 있을 때
- 유료 GPU/클라우드 비용 사용이 필요할 때
- 개인정보가 포함된 실제 영상 사용 여부를 결정해야 할 때
- 외부 기관/내비게이션 업체 연동 정보가 필요할 때

요청 형식은 `ai_docs/SLACK_REQUEST_PROTOCOL.md`를 따른다.

## 7. 진행일지

중요한 변경, 사용자 결정, 차단사항, Slack 보고 내용은 `진행일지.md`에 기록한다.

## 8. 작업 완료 기준

각 작업은 다음을 포함해야 완료로 본다.

- 무엇을 변경했는지 요약
- 변경 파일 목록
- 실행한 검증 명령
- 검증 결과
- 남은 리스크 또는 사용자에게 필요한 결정

## 9. 보안/개인정보 원칙

- `.env`, 토큰, OAuth 파일, 인증 파일은 읽거나 출력하지 않는다.
- 번호판/얼굴이 포함된 영상은 원본 저장을 최소화한다.
- 실제 영상 사용 전 사용자 승인을 받는다.
- GitHub push/배포/유료 리소스 사용은 사용자 승인 후 진행한다.
