# ABC Road CCTV Hermes Harness

This file is the first context file for Hermes/worker agents in this workspace.
Keep it short. For details, read `ai_docs/00_README_FOR_HERMES.md` first.

## Project root

```text
/home/jjy_laptop/hrd/ABC_ROAD_CCTV_PROJECT
```

## Current phase

```text
PHASE: CPU-dashboard + GPU-media readiness
PRIMARY_GOAL: CCTV/webcam road-hazard MVP first
APPROVED_CODE_FLOW: laptop/current checkout -> direct push to origin/main
DO_NOT_START_WITHOUT_USER_APPROVAL: paid AWS/GPU start, real video storage, public deploy/exposure, deleting data, credential work
```

## Source of truth order

1. `AGENTS.md` — mandatory operating rules for Hermes in this folder.
2. `ai_docs/00_README_FOR_HERMES.md` — fast index and active reading order.
3. `ai_docs/PROJECT_BRIEF.md` — compact objective and MVP criteria.
4. `ai_docs/GPU_MEDIA_DASHBOARD_RESTRUCTURE_PLAN.md` — CPU dashboard + GPU media split baseline.
5. `ai_docs/ORCHESTRATION_POLICY.md` — GitHub main, CPU server, notebook/GPU execution-only policy.
6. `ai_docs/DASHBOARD_REQUIREMENTS.md` — dashboard and ERD requirements.
7. `ai_docs/DB_VIEWING_GUIDE.md` — SQLite read-only DB/ERD viewing guide.
8. `ai_docs/SLACK_REPORTING.md` — report, approval, cost/status template.

## Non-negotiable rules

- Respond to the user in Korean unless asked otherwise.
- Keep code/docs in this workspace unless explicitly told otherwise.
- Direct pushes to `main` are approved for this project; still check diff/status and never include secrets, runtime files, DBs, logs, model artifacts, frames, or videos.
- Do not start paid GPU/cloud work, store real video, publish external dashboard access, delete data, or handle credentials without explicit user approval.
- Never ask for or print passwords, 2FA codes, `.env` contents, `.pem` contents, Slack tokens, GitHub tokens, or AWS access-key secrets.
- Actual camera/C920 final verification must use real Windows camera streaming when feasible; virtual tests alone are not the final goal.
- Keep the first MVP focused on CCTV/webcam road-risk detection; blackbox-data rewards and IoT are expansion-aware design only.
- No laptop-internal background processor is part of the normal design. This notebook is for development, manual verification, and camera/sender execution only.
- Background processors/watchers/gateways may run on a separate CPU server when approved/configured.
- Use exactly one server-side Slack gateway/control processor for user communication and control summaries; do not run a duplicate laptop Slack gateway with the same bot/token.
- Notebook/camera/GPU nodes are execution-only: they poll server control/API or use GitHub `main`, then send ACK/heartbeat/status back.
- GPU server remains closed/stopped for cost until the user opens it and provides access details.
- Keep this harness isolated from the older `/home/jjy_laptop/hrd/ABC_PROJECT/project_file` project. Do not reuse its ports, processes, dashboard design, browser servers, Cloudflare tunnels, logs, or runtime state as evidence for this repo.
- Avoid hardcoding: server URLs, camera IDs, model paths, confidence, FPS, ROI, event policy, reward policy, IoT policy, and secrets must be config/DB/env driven.

## Report format

For long work, report every 3 hours or at major completion/blocker points using `ai_docs/SLACK_REPORTING.md`.
Always include: progress %, completed work, verified evidence, next work, blockers, Codex remaining usage, server cost/status, and process status.

## Current-state facts

- Code/docs are updated from this laptop checkout and pushed directly to `origin/main`.
- CPU server, if used, should auto-sync `origin/main` and run dashboard/API/SQLite/ERD plus the single Slack control processor.
- GPU server may exist but is considered closed/stopped until the user opens it.
- Runtime/log/status files under `runtime/` are operational state, not source-of-truth code.

## Completion report style

```text
[ABC_PROJECT 완료]
작업:
변경 파일:
검증 결과:
남은 결정:
비용/보안 영향:
```
