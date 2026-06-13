# HERMES_AUTOMATION_SYSTEM.md — Manager/Worker 자동화 시스템 설계

## 1. 목적

Hermes Agent를 하나의 manager와 여러 worker로 나누어 ABC_PROJECT를 장기적으로 자동 진행하기 위한 운영 설계다.

현재 단계에서는 실제 자동 실행을 시작하지 않는다. 이 문서는 나중에 worker 프로필, Kanban, Cron을 설정할 때 기준 문서로 사용한다.

## 2. 현재 확인된 상태

확인 결과:
- `default` 프로필 존재
- `manager` 프로필 존재
- `manager` gateway 실행 중
- `manager` 프로필은 Slack configured
- OpenAI Codex 인증 정상
- worker 프로필 생성 완료: `backendworker`, `visionworker`, `dashboardworker`, `devopsworker`, `qaworker`, `docsworker`
- GitHub SSH remote 연결 확인 완료: `git@github.com:wjswpdbs7-code/ABC_PROJECT.git` HEAD `34e21f4a519c543e7069a785cdfbdc602a9f5fcb`
- `project_file`은 아직 Git 저장소가 아니므로 clone/init 방식 결정 필요

## 3. 권장 Hermes 프로필

| 프로필 | 목적 | 권장 toolset |
|---|---|---|
| manager | 전체 계획, 작업 분해, Slack 요청, 결과 검토 | kanban, cronjob, terminal, file, session_search |
| backendworker | FastAPI, DB, 이벤트 API | terminal, file, coding |
| visionworker | OpenCV, 카메라, YOLO 추론 | terminal, file, vision |
| dashboardworker | Streamlit, 지도, UI | terminal, file, browser |
| devopsworker | GitHub, Docker, scripts, 환경 | terminal, file |
| qaworker | 테스트, 성능 측정, 버그 검증 | terminal, file, browser |
| docsworker | README, 보고서, 발표자료 | file, web |

실제 프로필 이름은 위 표와 같이 하이픈 없이 생성되었다. Kanban assignee에는 반드시 `backendworker`, `visionworker`, `dashboardworker`, `devopsworker`, `qaworker`, `docsworker`처럼 실제 이름을 사용한다. 존재하지 않는 프로필명을 Kanban assignee로 쓰면 작업이 대기 상태에 남을 수 있다.

## 4. Manager 역할

manager는 직접 구현하지 않고 조율한다.

주요 책임:
1. 사용자 요구를 작업 단위로 분해
2. worker별 작업 배정
3. 작업 의존성 관리
4. Slack으로 사용자 승인/리소스 요청
5. worker 결과 검토
6. 다음 작업 생성
7. 일일/주간 요약 보고

manager 금지사항:
- worker가 해야 할 구현을 직접 진행하지 않기
- 사용자 승인 없이 유료 리소스 사용하지 않기
- 사용자 승인 없이 push/deploy 하지 않기
- 실제 개인정보 영상 사용 결정하지 않기

## 5. Worker 공통 규칙

모든 worker는 다음을 따른다.

1. `AGENTS.md` 먼저 읽기
2. `TOKEN_BUDGET.md`의 토큰 절약 규칙 따르기
3. 자기 역할 문서만 읽기
4. 작업 전 관련 파일 검색
5. 작업 완료 후 검증
6. 막히면 manager에게 block 보고
7. 하드웨어/비용/인증/개인정보 문제는 사용자에게 직접 결정 요구

완료 보고 형식:

```text
완료:
- ...
변경 파일:
- ...
검증:
- ...
남은 문제:
- ...
사용자 필요 결정:
- ...
```

## 6. Kanban 운영 설계

개발 작업은 Kanban으로 관리한다.

권장 흐름:

```text
사용자 요청
  ↓
manager 작업 분해
  ↓
Kanban task 생성
  ↓
worker profile이 task 처리
  ↓
worker 완료/차단 보고
  ↓
manager 검토
  ↓
다음 task 생성 또는 사용자 보고
```

작업 분해 예시:

1. visionworker: 카메라 2대 동시 입력 테스트
2. backendworker: 이벤트 DB 스키마와 API 작성
3. dashboardworker: 이벤트 목록 화면 작성
4. qaworker: 통합 테스트 작성
5. docsworker: 실행 방법 문서화

의존성 예시:
- API 문서는 backendworker 완료 후 docsworker가 작성
- 통합 테스트는 camera + backend + dashboard 기본 기능 이후 qaworker가 수행

## 7. Cron 운영 설계

Cron은 반복 점검/보고에만 사용한다.

권장 Cron 후보:

| 주기 | 작업 |
|---|---|
| 매일 오전 | 전일 진행상황 요약 Slack 보고 |
| 매일 저녁 | git status, 테스트 상태, 미완료 task 요약 |
| 2시간마다 | 장시간 task stuck 여부 확인 |
| 주 1회 | 문서/계획 최신화 점검 |

현재는 cron job을 생성하지 않는다. 사용자가 승인한 뒤 생성한다.

## 8. Slack 요청 시스템

worker가 직접 사용자에게 장황하게 묻지 않는다. 원칙적으로 manager가 Slack 요청을 정리해 보낸다.

기본 운영:
- 리소스/하드웨어 요청은 Slack에서 전제윤에게 보낸다.
- 중간 진행 보고는 Slack `보고서` 채널에 보낸다.
- 보고 후 핵심 내용은 `진행일지.md`에도 남긴다.
- 테스트 가능한 기능이 있으면 모바일에서 바로 열 수 있는 브라우저 링크를 포함한다.
- UI/대시보드는 모바일, 태블릿, PC를 고려한 반응형 디자인을 기본으로 한다.

요청이 필요한 경우:
- 카메라 연결/위치 조정
- USB 장치 권한 문제
- GitHub SSH 인증 문제
- 유료 GPU 사용
- 하드웨어 구매
- 실제 영상 사용 승인
- 개인정보 포함 데이터 처리

요청 양식은 `SLACK_REQUEST_PROTOCOL.md`를 따른다.

## 9. 프로젝트 시작 전 체크리스트

- [ ] GitHub SSH 접근 확인
- [ ] project_file을 Git 저장소로 초기화/clone할 방식 결정
- [ ] worker 프로필 생성 여부 결정
- [ ] 각 worker의 provider/model 확인
- [ ] Kanban board 초기화 여부 결정
- [ ] Cron 자동 보고 사용 여부 결정
- [ ] Slack 알림 채널/DM 확인
- [ ] 카메라 테스트 시작 승인
- [ ] 유료 GPU 예산 한도 확인

## 10. 시작 명령은 아직 실행하지 말 것

이 문서는 설계 문서다. 다음 작업은 사용자 승인 후 별도로 수행한다.

예상되는 다음 단계:
1. worker 프로필 생성
2. GitHub repo clone 또는 remote 연결
3. Kanban board 초기화
4. 첫 작업 카드를 생성
5. manager가 Slack에서 진행상황 보고
