# Hermes Fast Context Index

Purpose: make Hermes understand the ABC Road CCTV project quickly with minimal tokens.

## Current decision snapshot

```text
SOURCE_OF_TRUTH: GitHub origin/main, updated directly from the CPU server development checkout
CPU_DASHBOARD_SERVER: development + runtime server for dashboard/API/SQLite/processors/Slack-control
SLACK_GATEWAY_PROCESSOR: exactly one CPU-server communication/control processor
NOTEBOOK_CAMERA_NODES: execution-only; no laptop-internal project processor; poll CPU server control/API and send ACK/heartbeat/frames
GPU_SERVER: provisioned but kept closed/stopped for cost until user opens it and provides access info
GPU_READY_TARGET: once opened, start 2+ camera YOLO/overlay at 1920x1080 and 25-30fps target without redesign
DB: SQLite metadata DB for MVP; never store raw 1080p frame streams/video blobs in SQLite
```

## Read order by task type

| Task type | Read these first |
|---|---|
| Any task | `AGENTS.md`, this file, `PROJECT_BRIEF.md` |
| Architecture / GPU media split | `GPU_MEDIA_DASHBOARD_RESTRUCTURE_PLAN.md`, `ORCHESTRATION_POLICY.md` |
| Automation / Slack control | `ORCHESTRATION_POLICY.md`, `SLACK_REPORTING.md` |
| Dashboard / ERD / DB | `DASHBOARD_REQUIREMENTS.md`, `DB_VIEWING_GUIDE.md` |
| Camera / YOLO / ROI | `PROJECT_BRIEF.md`, `GPU_MEDIA_DASHBOARD_RESTRUCTURE_PLAN.md`, `ORCHESTRATION_POLICY.md` |
| AWS / GPU / cost | `PROJECT_BRIEF.md`, `ORCHESTRATION_POLICY.md`, `SLACK_REPORTING.md` |

## One-screen project summary

```text
CPU server development/runtime -> camera/notebook senders + GPU/media worker when opened -> YOLO/overlay/metadata -> CPU dashboard/API/SQLite/processors -> browser dashboard + Slack/Hermes reports.
```

## MVP success

- At least 2 registered camera feeds can be handled by the system design.
- Target quality is 1920x1080 with 25-30fps ingress/display where feasible.
- Camera online/offline and stream-health status are visible.
- YOLO overlay/metadata path is ready for GPU server startup.
- GPU offline state does not break the CPU dashboard; it shows AI/GPU offline.
- Road-risk events are saved as metadata, not raw video blobs.
- SQLite ERD/table state can be viewed read-only from the server dashboard.
- The single Slack gateway/control processor reports progress, blockers, cost, and user approvals.

## Expansion-aware but not first MVP

- Blackbox/dashcam video upload and data-provider reward system.
- Period-based data contracts/trading.
- IoT action: speaker/warning light/sign board when wildlife or obstacle is detected.

## Current implementation status

```text
Docs/harness: active and being aligned to CPU-dashboard + GPU-media split
Runnable app/dashboard code: present in app/ and scripts/; 9620 product app and 9520 work-status dashboard are the intended ports
Manager Slack gateway: one CPU-server gateway/control processor only
Processor set: run/reconfigure on CPU server; no laptop-internal main project processor loop
Paid GPU/AWS automation: GPU server remains closed/stopped until user explicitly opens it
Current camera assumption: laptop C920 path is a sender node; design must support adding cameras continuously
```
