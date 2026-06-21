# Hermes Harness Design

## Harness purpose

Make Hermes operate this project with low token waste, clear roles, human approval gates, and easy progress visibility.

## Actual verified Hermes state

Verified from this workspace:

```text
Profiles: default, manager, backendworker, visionworker, dashboardworker, devopsworker, qaworker, docsworker
manager gateway: running
manager Slack: configured
manager OpenAI Codex auth: configured
cron jobs visible via `hermes -p manager cron list`: none listed
runnable project dashboard code: not found in this root yet
```

## Profile roles

| Profile | Role |
|---|---|
| `manager` | Slack-facing coordinator, status reports, task routing, approval requests |
| `backendworker` | API, DB schema, camera registration, events |
| `visionworker` | camera sender, OpenCV, YOLO, ROI, inference speed |
| `dashboardworker` | web dashboard, overlays, status panels, user choices |
| `devopsworker` | AWS, scripts, environment, ports, deployment plan |
| `qaworker` | tests, smoke tests, camera/server checks, regression checks |
| `docsworker` | Korean user docs, summaries, reports |

## Recommended operating mode

1. Manager reads `AGENTS.md` and `ai_docs/00_README_FOR_HERMES.md`.
2. Manager picks one small task.
3. If coding is needed, manager assigns one worker role only.
4. Worker reports changed files and real verification output.
5. Manager reviews diff/test result before next task.
6. Slack report goes out every 3 hours, plus immediate blocker/cost reports.

## Do not start automatically without explicit approval

- Creating or starting paid AWS/GPU resources.
- Real video storage or external sharing.
- GitHub push/deploy.
- Deleting local data/model/runs/logs.
- Reading or printing secrets.
- Opening public dashboard URL without login/HTTPS/access control.

## Suggested future Cron jobs, not created yet

Do not create these until the user approves.

| Job | Schedule | Purpose |
|---|---|---|
| `abc-3h-progress-report` | every 3h | summarize progress, Codex usage, server cost/status, process state |
| `abc-server-cost-watch` | every 1h | alert if AWS/GPU is running unexpectedly |
| `abc-dashboard-health` | every 15m | check dashboard/API health when implemented |
| `abc-worker-heartbeat-watch` | every 30m | detect stuck/offline workers |

## Status source of truth

Use project-local runtime files as a bridge until real DB/API exists:

```text
runtime/project_status.json        # dashboard/report source of truth
runtime/worker_status.json         # worker heartbeat/state
runtime/cost_status.json           # server cost/status snapshot
runtime/codex_usage_status.json    # Codex remaining usage snapshot
```

Dashboard must not hardcode `working`. It must read the source of truth. If no fresh worker heartbeat exists, show `idle` or `unknown`.

## Separation rule

Keep two dashboard concepts separate unless user asks to combine:

| Dashboard | Shows |
|---|---|
| CCTV product dashboard | camera video, overlays, events, ROI, camera health |
| Hermes operations dashboard | progress, worker status, Codex usage, AWS cost, Slack reports |

A combined admin dashboard may include both, but the UI should label them separately.

## Cross-project isolation rule

There is an older implementation checkout at:

```text
/home/jjy_laptop/hrd/ABC_PROJECT/project_file
```

Do not treat that checkout as part of this harness. In particular:

- Do not report its browser servers, mock API, Windows proxy, Cloudflare tunnels, or ports as current status for `ABC_ROAD_CCTV_PROJECT`.
- Do not use legacy ports `9510`/`9511` as health checks unless this repo explicitly starts and owns them.
- The current operations dashboard is allowed to use a simple card/table layout, but it must read only this repo's `runtime/*.json` and current harness processes.
- If older project processes are detected, stop or ignore them before reporting current status.
