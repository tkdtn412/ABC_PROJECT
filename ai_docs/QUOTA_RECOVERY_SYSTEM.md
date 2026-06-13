# QUOTA_RECOVERY_SYSTEM.md — Codex 토큰 할당량 소진/회복 대응 설계

## 1. 아주 쉽게 설명

Codex Pro에는 일정 시간마다 쓸 수 있는 작업량이 있다.

예를 들어:
- 5시간 단위 할당량
- 1주일 단위 할당량

이 할당량을 다 쓰면 Hermes worker는 더 이상 코딩을 계속할 수 없다. 이때는 직원들이 잠깐 일을 멈춘 상태라고 보면 된다.

토큰이 다시 들어오면 다시 일할 수 있다. 하지만 아무 준비가 없으면 자동으로 다시 시작되지 않을 수 있다.

그래서 다음 구조가 필요하다.

```text
토큰 부족 발생
   ↓
worker 작업 중단/block 처리
   ↓
manager가 Slack으로 보고
   ↓
cron 감시 작업이 주기적으로 회복 확인
   ↓
토큰 회복 확인
   ↓
Kanban 작업을 다시 ready 상태로 변경
   ↓
worker가 이어서 작업
```

## 2. 결론

자동 재시작은 가능하다.

하지만 조건이 있다.

필요 조건:
1. manager gateway가 계속 실행 중이어야 한다.
2. 작업이 Kanban task로 저장되어 있어야 한다.
3. worker가 실패한 작업을 block 상태로 남겨야 한다.
4. quota 회복을 확인하는 cron job이 있어야 한다.
5. 회복되면 manager 또는 cron이 task를 다시 ready 상태로 돌려야 한다.

## 3. 토큰 부족 시 worker 행동

worker가 모델 호출 실패, quota exceeded, rate limit, usage limit 같은 오류를 만나면 다음처럼 처리한다.

```text
[BLOCKED: CODEX_QUOTA]
작업:
오류 종류:
마지막으로 완료한 것:
다시 시작할 위치:
사용자 조치 필요 여부:
```

중요:
- 작업 내용을 잃지 않도록 현재 상태를 요약한다.
- 중간 변경 파일이 있으면 저장한다.
- 테스트가 끝나지 않았으면 “검증 미완료”라고 적는다.

## 4. manager 행동

manager는 Slack에 짧게 보고한다.

예시:

```text
[ABC_PROJECT 자동화 일시정지]
이유: Codex 할당량 소진으로 worker가 작업을 멈췄습니다.
현재 상태: backendworker가 API 작업 중 block되었습니다.
자동 재개: 할당량 회복 확인 후 다시 시작하도록 대기합니다.
사용자 조치: 지금은 필요 없습니다.
```

회복 후:

```text
[ABC_PROJECT 자동화 재개]
Codex 할당량 사용 가능 상태가 확인되어 중단된 작업을 다시 시작합니다.
재개 작업: backendworker API 작업
```

## 5. Cron 감시 작업 설계

나중에 자동화를 시작할 때 다음 cron job을 만들 수 있다.

주기:
- 30분 또는 1시간마다

역할:
1. Kanban에서 CODEX_QUOTA로 block된 작업 확인
2. 간단한 Hermes/Codex 모델 호출 테스트
3. 성공하면 block된 작업을 ready로 변경
4. Slack에 재개 보고

주의:
- 지금은 cron job을 생성하지 않는다.
- 사용자가 자동화 시작을 승인한 뒤에만 생성한다.

## 6. 완전 자동 재개의 한계

다음 경우에는 자동 재개가 어려울 수 있다.

- 1주일 할당량까지 완전히 소진된 경우
- OpenAI/Codex 인증이 만료된 경우
- gateway가 꺼진 경우
- WSL/PC가 꺼진 경우
- worker 프로필 설정이 깨진 경우
- Git 충돌이 발생한 경우
- 사용자 승인이 필요한 작업에서 멈춘 경우

이 경우 manager가 Slack으로 사용자에게 요청해야 한다.

## 7. 추천 운영 방식

초기에는 너무 복잡하게 하지 않는다.

추천 1단계:
- Kanban으로 작업 상태 저장
- worker가 quota 부족 시 block 보고
- manager가 Slack 보고

추천 2단계:
- 1시간마다 quota 회복 확인 cron 추가
- 회복되면 자동으로 Kanban task 재개

추천 3단계:
- 매일 진행상황 요약 cron 추가
- 장시간 멈춘 worker 자동 감지

## 8. 사용자에게 쉬운 비유

- Kanban: 작업 노트
- worker: 직원 AI
- manager: 팀장 AI
- Cron: 알람 시계
- Codex 토큰: 직원들이 일할 수 있는 체력

체력이 다 떨어지면 직원은 작업 노트에 어디까지 했는지 적고 쉰다. 알람 시계가 주기적으로 체력이 돌아왔는지 확인한다. 체력이 돌아오면 팀장이 다시 직원을 깨워서 이어서 일하게 한다.
