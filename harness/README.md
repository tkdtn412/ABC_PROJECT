# ver0.4 Harness

> 현황 (2026-07-03): 이 하네스(Manager/Worker/Watcher/Auditor 자동 루프)는 **더 이상 실행 제어 주체가 아니다.** 구현/서버 제어는 **Claude 사용자 지시형**으로 대체됨. 아래 state/manifest 파일 형식은 참고·보관용으로만 유지한다.

Machine execution layer derived from the canonical plan. (현재 미사용/보관 — 위 현황 참조.)

- `harness/state.template.json`: committed state schema.
- `harness/state.json`: local runtime state, gitignored.
- `harness/runtime_nodes.template.json`: committed server/node schema.
- `harness/runtime_nodes.json`: local runtime node facts, gitignored.
- `harness/backlog.json`: safe starter backlog.
- `scripts/harness_status.py`: conservative status validator.

Runtime files must never contain API tokens, raw private keys, DB passwords, Kakao keys, or employee plaintext passwords.
