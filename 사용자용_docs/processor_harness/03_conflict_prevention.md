# Conflict Prevention

## Priority order

1. `사용자용_docs/plan_0_3.md` — planning source of truth.
2. `사용자용_docs/processor_harness/` — processor execution layer derived from the plan.
3. Runtime status files under `runtime/` — live facts only, not design truth.
4. Logs under `logs/` — evidence only.

## Forbidden as implementation source

- 0.2 documents.
- Legacy `ai_docs/` style notes.
- Old dashboard docs.
- Unverified runtime/log output.

## Collision rule

If a generated harness file conflicts with `plan_0_3.md`, the processor must stop, leave the file unchanged when possible, and report the conflict in Korean.

## Git rule

Commit only source/docs/tests. Do not commit `runtime/`, `logs/`, models, secrets, camera originals, or large artifacts.

<!-- CONFLICT-POLICY-AUTO-NOTE -->

## 자동 실행 시 충돌 차단

자동 프로세서는 plan_0_3.md와 processor_harness/ 문서를 제외한 과거 설계 문서를 구현 기준으로 사용하지 않는다. 충돌이 감지되면 작업을 중단하고 사용자에게 한국어로 보고한다.
