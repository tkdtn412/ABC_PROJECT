# Hermes Fast Context Index

Purpose: make Hermes understand the ABC Road CCTV project quickly with minimal tokens.

## Current decision snapshot

```text
SOURCE_OF_TRUTH: GitHub origin/main, updated directly from this laptop/current checkout
CPU_DASHBOARD_SERVER: always-on dashboard/API/SQLite/Slack-control server
SLACK_GATEWAY_PROCESSOR: exactly one server-side communication/control processor
NOTEBOOK_CAMERA_NODES: execution-only; poll server control/API and send ACK/heartbeat/frames
GPU_SERVER: provisioned but kept closed/stopped for cost until user opens it and provides access info
GPU_READY_TARGET: once opened, start 2+ camera YOLO/overlay at 1920x1080 and 25-30fps target without redesign
DB: SQLite metadata DB for MVP; never store raw 1080p frame streams/video blobs in SQLite
```

## Read order by task type

| Task type | Read these first |
|---|---|
| Any task | `AGENTS.md`, this file, `PROJECT_BRIEF.md` |
| Architecture / GPU media split | `GPU_MEDIA_DASHBOARD_RESTRUCTURE_PLAN.md`, `ORCHESTRATION_POLICY.md`, `HERMES_HARNESS.md` |
| Automation / Slack control | `HERMES_HARNESS.md`, `SLACK_REPORTING.md`, `STATUS_SCHEMA.md` |
| Dashboard / ERD / DB | `DASHBOARD_REQUIREMENTS.md`, `DB_VIEWING_GUIDE.md`, `STATUS_SCHEMA.md` |
| Camera / YOLO / ROI | `PROJECT_BRIEF.md`, `GPU_MEDIA_DASHBOARD_RESTRUCTURE_PLAN.md`, `WORKER_ROLES.md` |
| AWS / GPU / cost | `PROJECT_BRIEF.md`, `LOCAL_LAPTOP_MODE.md`, `SLACK_REPORTING.md` |
| User-facing explanation | `사용자용_하네스_요약본.md`, `하네스_요약.md` |

## One-screen project summary

```text
Camera/notebook nodes -> GPU/media worker when opened -> YOLO/overlay/metadata -> CPU dashboard/API/SQLite -> browser dashboard + Slack/Hermes reports.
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
Manager Slack gateway: one server-side gateway/control processor only
Worker profiles: may exist, but routine worker fan-out is not the communication model
Paid GPU/AWS automation: GPU server remains closed/stopped until user explicitly opens it
Current camera assumption: laptop C920 path is a sender node; design must support adding cameras continuously
```
