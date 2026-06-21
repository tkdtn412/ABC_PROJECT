# TOKEN_BUDGET.md — Hermes 토큰 효율 운영 규칙

목적: Hermes manager와 worker가 같은 내용을 반복해서 읽지 않고, 필요한 정보만 읽어 토큰을 아끼면서 프로젝트를 진행하기 위한 규칙이다.

## 1. 문서 읽기 우선순위

모든 Hermes는 작업 시작 시 다음 순서를 따른다.

1. `AGENTS.md`
2. 자기 역할에 필요한 문서 1~2개만 선택
3. 필요한 파일의 필요한 섹션만 읽기
4. 전체 문서 덤프 금지

권장 문서:
- 전체 프로젝트 이해: `ai_docs/PROJECT_BRIEF.md`
- 역할 확인: `ai_docs/WORKER_ROLES.md`
- 자동화 구조 확인: `ai_docs/HERMES_AUTOMATION_SYSTEM.md`
- Slack 요청 기준: `ai_docs/SLACK_REQUEST_PROTOCOL.md`
- 작업 큐 템플릿: `ai_docs/TASK_BOARD_TEMPLATE.md`

## 2. 작업별 읽을 문서

| 작업 종류 | 읽을 문서 |
|---|---|
| 전체 계획/분해 | AGENTS.md, PROJECT_BRIEF.md, HERMES_AUTOMATION_SYSTEM.md |
| 백엔드/API | AGENTS.md, PROJECT_BRIEF.md, WORKER_ROLES.md 중 backend 부분 |
| 카메라/AI | AGENTS.md, PROJECT_BRIEF.md, WORKER_ROLES.md 중 vision 부분 |
| 대시보드 | AGENTS.md, PROJECT_BRIEF.md, WORKER_ROLES.md 중 dashboard 부분 |
| 테스트/검증 | AGENTS.md, TASK_BOARD_TEMPLATE.md, 관련 코드 파일 |
| 사용자 요청 | AGENTS.md, SLACK_REQUEST_PROTOCOL.md |

## 3. 요약 우선 원칙

긴 문서를 읽은 worker는 결과를 다음 형식으로 10줄 이내 요약한다.

```text
[요약]
- 읽은 문서:
- 이번 작업과 관련된 핵심:
- 결정해야 할 사항:
- 다음 행동:
```

## 4. 파일 탐색 규칙

- 코드 변경 전 `search_files`로 관련 파일을 찾는다.
- 큰 파일은 `read_file` offset/limit로 필요한 부분만 읽는다.
- 같은 파일을 반복해서 읽지 않는다.
- 이미 읽은 문서가 충분하면 추가 탐색하지 않는다.

## 5. worker 응답 길이 제한

worker의 중간 보고는 짧게 한다.

권장 길이:
- 진행 보고: 5줄 이내
- 완료 보고: 10~20줄
- 차단 보고: 필요한 정보만 명확히

## 6. manager 요약 규칙

manager는 worker 결과를 모두 그대로 붙여넣지 않는다.

manager 최종 요약 형식:

```text
완료:
- ...
검증:
- ...
남은 문제:
- ...
사용자 결정 필요:
- ...
```

## 7. 비용/토큰 낭비 방지

금지:
- 동일한 웹 검색 반복
- 전체 파일 통째 재출력
- worker에게 같은 작업 중복 배정
- 실제 개발 전 과도한 설계 문서 재작성
- 불필요한 이미지/영상 분석 반복

권장:
- 작은 작업 단위
- 명확한 완료 기준
- 파일 경로와 줄 번호 중심 보고
- 필요한 경우에만 사용자에게 질문
