# ABC Road CCTV Hermes Harness

This file is the first context file for Hermes/worker agents in this workspace.
Keep it short. For details, read `ai_docs/00_README_FOR_HERMES.md` first.

## Project root

```text
/home/jjy_laptop/hrd/ABC_ROAD_CCTV_PROJECT
```

## Current phase

```text
PHASE: harness-setup / planning-to-implementation bridge
PRIMARY_GOAL: CCTV/webcam road-hazard MVP first
DO_NOT_START_WITHOUT_USER_APPROVAL: paid AWS/GPU, real video storage, GitHub push/deploy, deleting data, credential work
```

## Source of truth order

1. `AGENTS.md` — mandatory operating rules for Hermes in this folder.
2. `ai_docs/00_README_FOR_HERMES.md` — fast index and reading order.
3. `ai_docs/PROJECT_BRIEF.md` — compact project objective and MVP criteria.
4. `ai_docs/HERMES_HARNESS.md` — actual manager/worker/cron/dashboard harness design.
5. `ai_docs/ORCHESTRATION_POLICY.md` — server-manager orchestration, laptop/GPU execution-only policy, GitHub handoff structure.
6. `ai_docs/SLACK_REPORTING.md` — 3-hour report, user-choice, cost/Codex usage templates.
7. `ai_docs/DASHBOARD_REQUIREMENTS.md` — information the dashboard must show.
8. `ai_docs/LOCAL_LAPTOP_MODE.md` — current local-only mode: do not use cloud/GPU servers for now.
9. `ai_docs/WORKER_ROLES.md` — role boundaries.
10. `ai_docs/NEXT_ACTIONS.md` — safe next tasks.
11. `하네스계획.MD` — full Korean plan, long form.
12. `하네스_요약.md` — Korean project summary.
13. `사용자용_하네스_요약본.md` — plain Korean user summary.

## Non-negotiable rules

- Respond to the user in Korean unless asked otherwise.
- Keep code/docs in this workspace unless explicitly told otherwise.
- Do not commit, push, deploy, start paid GPU/cloud work, or store real video without user approval.
- Never ask for or print passwords, 2FA codes, `.env` contents, `.pem` contents, Slack tokens, GitHub tokens, or AWS access-key secrets.
- Actual camera/C920 final verification must use real Windows camera streaming when feasible; virtual tests alone are not the final goal.
- Keep the first MVP focused on CCTV/webcam road-risk detection; blackbox-data rewards and IoT are expansion-aware design only.
- Current active mode is local laptop only: do not use AWS/GPU/cloud servers until the user explicitly re-approves that mode.
- Server manager is the only authority that edits/creates code, docs, tests, config, runtime instruction files, and GitHub changes. Notebook processors, GPU servers, and camera sender notebooks are execution/sender nodes only: they pull/use server-produced GitHub or control instructions and must not independently modify project files.
- The server manager background processor must observe and direct both server-side and notebook-side background progress. For camera work, it must keep issuing/refreshing sender instructions until `1920×1080 / 30fps / duplicate 0 / latency <= 100ms` passes in the real user-view loop; only after that loop is satisfied should the next work segment be announced as started.
- Keep this harness isolated from the older `/home/jjy_laptop/hrd/ABC_PROJECT/project_file` project. Do not reuse its ports, processes, dashboard design, browser servers, Cloudflare tunnels, logs, or runtime state as evidence for this repo.
- Avoid hardcoding: server URLs, camera IDs, model paths, confidence, FPS, ROI, event policy, reward policy, IoT policy, and secrets must be config/DB/env driven.

## Report format

For long work, report every 3 hours or at major completion/blocker points using `ai_docs/SLACK_REPORTING.md`.
Always include: progress %, completed work, verified evidence, next work, blockers, Codex remaining usage, server cost/status, and process status.

## Quick current-state facts verified during harness setup

- Hermes profiles exist: `manager`, `backendworker`, `visionworker`, `dashboardworker`, `devopsworker`, `qaworker`, `docsworker`.
- `manager` profile gateway is running and Slack is configured.
- OpenAI Codex auth is configured for `manager`.
- No runnable CCTV/dashboard source code was found in this root at setup time; current files are mainly docs/data/model/log folders.
- Ports checked at setup time were closed: 9510, 9511, 8000, 8080, 3000, 5000.

## Completion report style

```text
[ABC_PROJECT 완료]
작업:
변경 파일:
검증 결과:
남은 결정:
비용/보안 영향:
```
