# Slack / Hermes Reporting Protocol

## Regular report

Send every 3 hours during active project work.

## Required fields

```text
[ABC_PROJECT 진행 보고]

상태: 진행 / 완료 / 확인필요 / 주의 / 긴급 / 비용
전체 진행률: 약 __%

Codex 남은 사용량:
- 5시간 기준: __ 남음
- 주간 기준: __ 남음

이번에 한 일:
-

확인한 결과:
-

다음에 할 일:
-

사용자가 해야 할 일:
- 없으면: 없음
- 있으면: 클릭/연결/승인처럼 쉽게 적기

비용/보안 주의:
- 없으면: 없음
- 있으면: AWS 비용, GPU 실행, 실제 영상 저장, 토큰 주의 적기

서버별 비용/상태:
- abc-hermes-server: running/stopped/unknown, 예상 비용 __
- abc-yolo-gpu-worker: running/stopped/unknown, 예상 비용 __

작업별/프로세스별 상태:
- 작업: __ / 상태: 진행중·완료·오류 / 프로세스: __
```

## Immediate reports

Report immediately, not waiting 3 hours, when:

- camera offline / camera permission needed
- dashboard cannot be reached
- server health check fails
- repeated tests fail
- Codex 5-hour or weekly usage is low
- AWS/GPU server is running or starts/stops
- budget/cost alert appears
- login/2FA/firewall/user click is required
- real video storage/external sharing is needed
- GitHub push/deploy is needed
- user must choose between options

## User-choice message

Use this when user action or decision is required.

```text
[ABC_PROJECT 확인 필요]

상황: __ 때문에 사용자의 선택이 필요합니다.
왜 필요한가: 쉬운 말로 한 줄 설명

선택지:
1) 진행한다: __
2) 건너뛴다: __
3) 3시간 뒤 다시 묻는다: __
4) 중단한다: __

추천: __번
이유: 비용/보안/시연 영향 기준으로 짧게 설명

답하는 방법:
- Slack 버튼이 있으면 버튼 클릭
- 버튼이 없으면 1, 2, 3, 4 중 하나로 답장

절대 보내면 안 되는 것:
- 비밀번호, 2FA 코드, 토큰, .env 내용, .pem 내용
```

## Do not report repeatedly

- Single internal file reads.
- Meaningless repeated logs.
- Normal state with no change; bundle into the 3-hour report.
