# Hermes Harness Design

## Harness purpose

Make Hermes operate this project with low token waste, clear roles, human approval gates, one Slack-facing control processor, and easy progress visibility.

## Current target topology

```text
Laptop/current checkout
- edit/test code
- commit/push directly to origin/main

GitHub origin/main
- code source of truth

CPU dashboard server
- auto-sync origin/main
- restart 9620 product app and 9520 work-status/dashboard as needed
- host SQLite metadata DB and read-only ERD
- run exactly one Slack gateway/communication-control processor

Notebook/camera sender nodes
- execution-only
- poll CPU server control endpoint/file
- send ACK/heartbeat and camera frames/metadata

GPU media server
- provisioned/ready but closed or stopped for cost until user opens it
- once opened: run 2+ camera YOLO/overlay path at 1920x1080, 25-30fps target
```

## Actual verified Hermes state

Verified at harness setup time:

```text
Profiles: default, manager, backendworker, visionworker, dashboardworker, devopsworker, qaworker, docsworker
manager gateway: configured/runnable
manager Slack: configured
manager OpenAI Codex auth: configured
```

Current policy overrides the old many-worker assumption: the routine communication/control surface is one server-side Slack gateway/control processor. Other worker profiles are optional execution helpers, not the default machine-to-machine bus.

## Profile roles

| Profile | Role |
|---|---|
| `manager` | Single Slack-facing communication/control processor, status reports, task routing, approval requests |
| `backendworker` | Optional helper for API, DB schema, camera registration, events |
| `visionworker` | Optional helper for camera sender, OpenCV, YOLO, ROI, inference speed |
| `dashboardworker` | Optional helper for web dashboard, overlays, status panels, user choices |
| `devopsworker` | Optional helper for AWS, scripts, environment, ports, deployment plan |
| `qaworker` | Optional helper for tests, smoke tests, camera/server checks, regression checks |
| `docsworker` | Optional helper for Korean user docs, summaries, reports |

## Recommended operating mode

1. Program in the current laptop checkout.
2. Commit/push directly to `origin/main`.
3. CPU dashboard server deploy watcher pulls `origin/main`, resets only code to the deployment branch, and restarts services.
4. The one server-side Slack gateway/control processor reports status, asks approvals, and refreshes control instructions.
5. Notebook/camera/GPU nodes execute server-approved commands only and send ACK/heartbeat/status back.
6. GPU stays closed/stopped until the user opens it and gives server access information.

## Non-negotiable control rules

- Do not run multiple Slack gateways with the same bot/token for server-to-laptop communication.
- Slack is for user-facing reports/approvals/control summaries, not the primary machine-to-machine bus.
- Use GitHub `main` for code propagation.
- Use server control API/runtime files for camera/GPU execution commands.
- Laptop Hermes is a development/manual-operation surface, not a required always-on command receiver.
- CPU dashboard must remain alive when GPU is offline and must show GPU/AI offline honestly.

## Do not start automatically without explicit approval

- Creating, opening, or starting paid AWS/GPU resources.
- Real video storage or external sharing.
- Deleting local data/model/runs/logs.
- Reading or printing secrets.
- Opening public dashboard URL without login/HTTPS/access control.

GitHub direct-main push is approved for this project policy, but still verify diff/status before pushing and never include secrets, model artifacts, raw video, or runtime logs.

## Server migration / readiness gate

Before claiming background work survives notebook power-off, verify all of the following on the CPU server itself:

```text
ssh/server access succeeds, or approved alternative control channel exists
single Slack gateway/control processor is active and can send/receive Slack messages
CPU dashboard/API health endpoints respond from server processes
server deploy watcher can fetch/reset origin/main and restart services
SQLite DB path exists or is initialized, and read-only ERD/API can open it
GPU state is shown as stopped/closed/unknown until user opens it
```

If SSH to the server times out or the server IP is unknown, mark server mode as `BLOCKED` and do not silently fall back to laptop runtime unless the user asks for a laptop exception.

## Suggested durable jobs/processes

| Process | Location | Purpose |
|---|---|---|
| `abc-main-deploy-watch` | CPU server | detect `origin/main` changes, reset code, restart dashboard/API |
| `abc-slack-control` | CPU server | one Slack gateway/control processor for reports and approvals |
| `abc-dashboard-health` | CPU server | check 9620/9520 health and DB ERD readiness |
| `abc-gpu-cost-watch` | CPU server | alert if GPU is running unexpectedly |
| `abc-camera-control-loop` | CPU server | refresh notebook/GPU sender control and monitor ACK/heartbeats |

Do not create new cron/jobs until the user approves the exact process/service changes.

## Status source of truth

Use project-local runtime files as a bridge until real DB/API is complete:

```text
runtime/project_status.json        # dashboard/report source of truth
runtime/worker_status.json         # optional worker/control heartbeat/state
runtime/cost_status.json           # server/GPU cost/status snapshot
runtime/codex_usage_status.json    # Codex remaining usage snapshot
runtime/manager_orchestration_status.json  # CPU manager server/notebook/GPU control-loop state
runtime/c920_sender_control.json   # current notebook camera sender instruction
runtime/yolo_assignment.json       # GPU/YOLO assignment/readiness state
```

Dashboard must not hardcode `working`. It must read runtime files and SQLite/API status. If no fresh heartbeat exists, show `idle`, `offline`, `stopped`, or `unknown`.

## Dashboard separation rule

| Dashboard | Shows |
|---|---|
| CCTV product dashboard | camera video, overlays, events, ROI, camera health, GPU/AI state |
| Hermes operations dashboard | progress, process status, Codex usage, AWS/GPU cost, Slack reports, ERD/admin links |

A combined admin dashboard may include both, but the UI should label them separately.

## Cross-project isolation rule

Older checkout:

```text
/home/jjy_laptop/hrd/ABC_PROJECT/project_file
```

Do not treat that checkout as part of this harness. Do not reuse its ports, browser servers, tunnels, logs, or runtime state as evidence for `ABC_ROAD_CCTV_PROJECT`.
