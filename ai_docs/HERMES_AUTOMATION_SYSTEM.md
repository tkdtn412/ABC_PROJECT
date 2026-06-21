# HERMES_AUTOMATION_SYSTEM.md — Manager/Worker 자동화 시스템 설계

## 1. 목적

Hermes Agent를 하나의 manager와 여러 worker로 나누어 ABC_PROJECT를 장기적으로 자동 진행하기 위한 운영 설계다.

현재 단계에서는 사용자가 자동 진행을 승인했다. 이 문서는 manager/worker가 실제 작업을 계속 이어가기 위한 운영 기준 문서로 사용한다.

## 2. 현재 확인된 상태

확인 결과:
- `default` 프로필 존재
- `manager` 프로필 존재
- `manager` gateway 실행 중
- `manager` 프로필은 Slack configured
- OpenAI Codex 인증 정상
- worker 프로필 생성 완료: `backendworker`, `visionworker`, `dashboardworker`, `devopsworker`, `qaworker`, `docsworker`
- GitHub SSH remote 연결 확인 완료: `git@github.com:wjswpdbs7-code/ABC_PROJECT.git` HEAD `34e21f4a519c543e7069a785cdfbdc602a9f5fcb`
- `/home/jjy_laptop/hrd/ABC_PROJECT/project_file`은 Git 저장소이며 remote는 `git@github.com:wjswpdbs7-code/ABC_PROJECT.git`이다.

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
- 사용자 승인 없이 유료 리소스 사용하지 않기
- 실제 개인정보 영상 사용 결정하지 않기
- 민감정보/실제 개인정보 영상이 포함된 산출물을 공개 링크나 GitHub에 올리지 않기

manager 필수사항:
- 개인정보 관련이 아닌 작업은 사용자 추가 확인 없이 자동 진행하기
- 사용자가 승인한 범위 안에서 자동으로 다음 작업을 선택하고 진행하기
- 의미 있는 변경 단위마다 Git commit 수행하기
- 테스트 가능한 화면/서버가 있으면 모바일 링크를 Slack에 같이 보내기
- worker 결과는 직접 검증한 뒤 보고하기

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

사용자가 자동 진행을 승인했으므로 무료/로컬 범위의 반복 점검·보고 cron은 생성 가능하다. 단 cron job은 자기 자신이 새 cron을 재귀적으로 만들지 않는다.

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

## 9. 현재 체크리스트

- [X] GitHub SSH 접근 확인
- [X] project_file Git 저장소/remote 확인
- [X] worker 프로필 생성
- [ ] 각 worker의 provider/model 확인
- [ ] Kanban board 초기화 또는 대체 작업목록 운영
- [X] Cron/자동 진행 사용 승인
- [ ] Slack `보고서` 채널 resolve 재확인
- [X] 카메라 1차 테스트 완료
- [ ] 유료 GPU 예산 한도 확인

## 10. 자동 진행 루프

manager는 다음 루프를 반복한다.

1. `AGENTS.md`, `진행일지.md`, `ai_docs/NEXT_STEPS.md`에서 현재 상태 확인
2. 개인정보 관련이 아닌 무료/로컬/민감정보 비노출 조건 안에서 다음 작업 선택
3. 필요한 worker 또는 직접 도구로 구현/문서화/검증
4. 테스트 가능한 결과가 있으면 모바일 링크 또는 MEDIA 산출물 생성
5. `진행일지.md`와 관련 md 문서 갱신
6. `git status` 확인 후 작은 단위로 commit
7. 가능하면 push
8. Slack에 요약과 테스트 링크 보고
9. 차단 조건이 없으면 다음 작업으로 계속 진행


## 11. 활성 자동 진행 Cron

2026-06-14 15:00 KST 기준 활성화된 반복 작업:

| job_id | 이름 | 주기 | 역할 |
|---|---|---|---|
| `88493b860347` | ABC_PROJECT autonomous manager loop | every 30m | 개인정보 비관련/무료/로컬 작업을 자동 선택·구현·검증·커밋·푸시하고 모바일 테스트 링크를 보고 |

운영 원칙:
- cron 실행 세션은 새 cron job을 만들지 않는다.
- 실제 카메라 프레임은 공개 링크/GitHub에 올리지 않는다.
- 각 실행은 `AGENTS.md`를 기준으로 진행하고, 완료 시 Slack 원본 스레드에 요약을 전달한다.
