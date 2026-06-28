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
