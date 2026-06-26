# Project Brief

## Goal

Create a demo-ready AI CCTV control system for road hazards with a CPU dashboard server and a GPU/media analysis server split.

```text
camera/notebook sender -> GPU/media server -> YOLO/overlay/metadata -> CPU dashboard/API/SQLite -> browser dashboard -> Slack/Hermes report
```

## Current operating decision

- Programming happens in the CPU server checkout.
- Code is committed/pushed directly to `origin/main` from the CPU server.
- CPU dashboard server is both the development and runtime control point for dashboard/API/SQLite/ERD/processors.
- Exactly one Slack gateway/control processor runs on the CPU server for user communication, approvals, reports, and control coordination.
- Notebook/camera nodes and GPU server are execution-only nodes. Edge nodes poll CPU server control/API or use GitHub main, then send ACK/heartbeat/status back.
- GPU server exists/provisioning may be ready, but it must remain closed/stopped for cost until the user opens it and provides access details.

## First target

CCTV/webcam MVP first, but with the GPU-media split prepared before GPU start.

Acceptance target for the media path:

```text
minimum cameras: 2 simultaneous analysis streams
frame quality: 1920x1080
fps target: 25-30fps ingress/display where feasible
camera registration: dynamic; cameras can keep being added without hardcoded IDs
```

## Hazard classes

| Class | Meaning | Event? |
|---|---|---|
| `pothole` | road hole | yes |
| `crack` | road crack | yes |
| `road_obstacle` | fallen object / obstacle | yes |
| `road_facility_damage` | damaged road facility | yes |
| `wildlife` | animal on road | yes |
| `traffic_safety_facility` | normal facility | context only unless damaged |
| `barrier` | guardrail/barrier | event only if damaged/intruding |
| `manhole` | manhole | event only if open/damaged |

## Road ROI rule

YOLO class alone is not enough. An event candidate must be inside the configured road polygon unless the policy explicitly says otherwise.

## Data policy

- SQLite is the MVP metadata DB, not a video/frame store.
- Do not store all video by default.
- Never store 1920x1080 frame streams, long videos, model files, or raw tensors in SQLite.
- Store camera state, heartbeat, stream-health summary, detection metadata, events, users/sessions, and operator action history.
- Store event clips/snapshots only as optional file/object references after policy/approval.
- Minimize personal data exposure.

## Core DB candidates

MVP/current:

- `cameras`
- `camera_heartbeats`
- `events`
- `event_status_history`
- `users`
- `sessions`

GPU/multi-camera readiness additions:

- `gpu_workers`
- `camera_assignments`
- `stream_health`
- `detection_results`
- `media_refs` with file/object references only, no BLOB video storage

Future expansion:

- `data_providers`
- `dashcam_devices`
- `uploaded_clips`
- `provider_events`
- `rewards`
- `data_contracts`

## Server roles

| Server / node | Current plan | Purpose |
|---|---|---|
| CPU dashboard server | always-on, low-cost CPU | development checkout, dashboard/API, SQLite DB, read-only ERD, processor set, Slack gateway/control processor |
| GPU media worker | provisioned but closed/stopped until user opens it | video ingest, decode, YOLO analysis, overlay stream, metadata forwarding |
| notebook/camera sender | execution-only | camera capture/sender, ACK/heartbeat, no source-of-truth edits |

Cost rule: GPU is start-only-when-needed and stop immediately after test/training/inference session unless the user approves continued runtime.

## Acceptance criteria

- Dashboard shows camera feeds and current overlays or honest GPU/AI offline state.
- At least 2 cameras can be registered and assigned for analysis.
- Events are logged with camera/time/object/confidence/risk/status.
- ROI filtering works.
- Read-only SQLite ERD/table state is visible from the server dashboard.
- Slack/Hermes report includes progress, blockers, Codex usage, server cost/status, GPU closed/running state, and process state.
- User approval gates are respected for GPU start, real video storage, public exposure, credentials, and destructive cleanup.
