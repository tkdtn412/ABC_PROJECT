# AGENTS.md — ABC_PROJECT Hermes 작업 지침

이 파일은 Hermes Agent가 `/home/jjy_laptop/hrd/ABC_PROJECT/project_file`를 작업 디렉터리로 사용할 때 가장 먼저 읽어야 하는 프로젝트 운영 지침이다.

## 1. 현재 단계

현재 단계는 “자동 진행 허용 + 모바일 테스트 링크 중심 MVP 구축” 단계다.

2026-06-14 사용자가 다음 운영을 명시 승인했다.
- md 문서를 최신 상태로 수정할 것
- 프로젝트를 지속적으로 진행할 것
- 테스트 가능한 결과는 모바일 환경에서 바로 열 수 있는 링크로 보낼 것
- 조건에 따라 멈춤 없이 자동적으로 다음 작업을 이어갈 것
- 중간중간 GitHub에 커밋할 것
- 개인정보 관련이 아니면 항상 허용할 것

금지:
- 사용자의 명시 승인 없이 유료 클라우드/GPU 사용 금지
- 개인정보/번호판/얼굴이 포함된 실제 영상을 공개 링크로 노출 금지
- 민감 정보(.env, 토큰, OAuth 파일, 인증 파일) 읽기/출력/커밋 금지
- 실패한 검증을 성공한 것처럼 보고 금지

허용/필수:
- 개인정보 관련이 아닌 로컬/무료 작업은 사용자 추가 확인 없이 진행
- 실제 feature 구현 진행
- 필요한 문서/코드/테스트 파일 수정
- 모바일 테스트 링크 제공을 위한 로컬 서버/터널/프록시 구성
- 반복 자동 점검/보고 작업 구성
- 의미 있는 변경 단위마다 Git commit 수행
- push는 인증/네트워크가 정상이고 민감정보가 포함되지 않았음을 확인한 뒤 수행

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

GitHub SSH 원격 접근은 확인 완료되었다. `project_file` 폴더는 Git 저장소로 초기화되어 있으며 `main` 브랜치가 `git@github.com:wjswpdbs7-code/ABC_PROJECT.git`의 `origin/main`을 추적한다.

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
- 보고 시 테스트 가능한 화면이 있으면 현재 PC와 다른 기기에서 모두 열리는 단일 브라우저 링크만 보낸다. ABC_PROJECT 대시보드는 `http://<Windows-WiFi-IP>:9511/project` 형식만 사용자에게 안내하고, `127.0.0.1:9510` 같은 내부 점검용 링크는 최종 안내에서 숨긴다.

- 추가 카메라 연결이 필요할 때
- 카메라 위치/각도 조정이 필요할 때
- USB 허브, 케이블, 저장장치 등 하드웨어 구매가 필요할 때
- GitHub SSH 인증/권한 문제가 있을 때
- 유료 GPU/클라우드 비용 사용이 필요할 때
- 개인정보가 포함된 실제 영상 사용 여부를 결정해야 할 때
- 외부 기관/내비게이션 업체 연동 정보가 필요할 때

요청 형식은 `ai_docs/SLACK_REQUEST_PROTOCOL.md`를 따른다.

## 7. GitHub 커밋 운영 규칙

사용자가 “중간중간 깃허브에 커밋”을 요청했으므로 다음을 따른다.

- 작업 시작 전 `git status --short --branch` 확인
- 문서/코드/테스트가 의미 있게 바뀌면 즉시 작은 단위로 커밋
- 커밋 메시지는 Conventional Commit 사용
  - 예: `docs: update autonomous mobile testing workflow`
  - 예: `feat: add mobile test dashboard`
  - 예: `test: add camera pipeline smoke test`
- 커밋 전 검증 명령을 실행하고 결과를 진행일지에 기록
- `.env`, 토큰, 개인 영상/이미지 원본, 대용량 산출물은 커밋하지 않음
- push 실패 시 원인과 재시도 방법을 Slack에 보고

## 8. 자동 진행 조건

다음 조건을 만족하면 사용자 추가 확인 없이 다음 작업으로 넘어간다.

1. 개인정보/민감정보를 다루지 않는다.
2. 무료/로컬 리소스만 사용한다.
3. 실제 개인정보 영상이 외부 공개되지 않는다.
4. 테스트 실패 또는 인증 실패 등 명확한 차단 사유가 없다.
5. 모바일 테스트 링크는 가능한 범위에서 제공한다.
6. 변경사항은 검증 후 커밋한다.

다음 경우에는 멈추고 사용자에게 묻는다.

- 유료 클라우드/GPU 필요
- 외부 공개 터널에 실제 영상/개인정보가 노출될 가능성
- GitHub/Slack 인증 오류
- 하드웨어 구매/교체 필요
- 카메라 위치 조정 등 물리 작업 필요

## 9. 진행일지

중요한 변경, 사용자 결정, 차단사항, Slack 보고 내용은 `진행일지.md`에 기록한다.

## 10. 작업 완료 기준

각 작업은 다음을 포함해야 완료로 본다.

- 무엇을 변경했는지 요약
- 변경 파일 목록
- 실행한 검증 명령
- 검증 결과
- 남은 리스크 또는 사용자에게 필요한 결정

## 11. 보안/개인정보 원칙

- `.env`, 토큰, OAuth 파일, 인증 파일은 읽거나 출력하지 않는다.
- 번호판/얼굴이 포함된 영상은 원본 저장을 최소화한다.
- 실제 영상 사용 전 사용자 승인을 받는다.
- GitHub push/배포/유료 리소스 사용은 사용자 승인 후 진행한다.
