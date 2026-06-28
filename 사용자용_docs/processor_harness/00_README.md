# Processor Harness Index

## SOURCE_OF_TRUTH

- Human/master plan: `사용자용_docs/plan_0_3.md`
- This directory is the EXECUTION_LAYER generated from that plan for background processors.
- Do not treat old 0.2 docs, legacy ai_docs, or ad-hoc notes as implementation source.

## EXECUTION_LAYER

```text
사용자용_docs/processor_harness/
├── 00_README.md                 # processor entry index
├── 01_processor_contract.md     # role/IO contract
├── 02_task_schema.md            # task JSON schema for Worker Runner
├── 03_conflict_prevention.md    # 문서충돌 방지 rules
├── 04_restart_and_verification.md # restart/verification runbook
├── harness_config.json          # machine-first config
└── autonomous_backlog.json      # Manager Loop seed backlog
```

Additional generated backlog:

```text
사용자용_docs/processor_harness/generated_plan_backlog.json
```

`generated_plan_backlog.json` is created by `scripts/harness_task_generator.py` from the next-step section of `plan_0_3.md`. Manager Loop reads both `autonomous_backlog.json` and `generated_plan_backlog.json`.

## Language/structure policy

- Machine keys: English `snake_case` JSON keys.
- Human-facing text and Slack reports: Korean.
- Paths: repository-relative UTF-8 paths.
- Status: never overclaim. Distinguish check loop, build work, camera gate, and GPU state.

## 문서충돌 방지

`plan_0_3.md` is the single planning source. `processor_harness/` is the only processor execution layer. If another document conflicts, processors must stop and report instead of merging silently.

<!-- HARNESS-AUTO-REFRESHED -->

## 자동 갱신 기준

Manager Loop는 이 디렉터리의 autonomous_backlog.json을 우선 읽고, 모든 작업은 plan_0_3.md의 결정 로그와 충돌하지 않아야 한다.
