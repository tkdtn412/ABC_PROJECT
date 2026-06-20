# Project Brief

## Goal

Create a demo-ready AI CCTV control system for road hazards.

```text
camera/webcam -> video sender -> analysis server -> YOLO -> road ROI -> event DB -> dashboard -> Slack/Hermes report
```

## First target

CCTV/webcam MVP first. Use the user's C920/Windows camera path for real final verification when feasible.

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

- Do not store all video by default.
- Store event metadata and optionally short event clips only after policy/approval.
- Minimize personal data exposure.

## Core DB candidates

MVP:
- `cameras`
- `events`
- later: settings/policies/roi tables

Future expansion:
- `data_providers`
- `dashcam_devices`
- `uploaded_clips`
- `provider_events`
- `rewards`
- `data_contracts`

## AWS roles

| Server | Current plan | Purpose |
|---|---|---|
| `abc-hermes-server` | AWS `us-east-1`, `t3.small`, Ubuntu 24.04 | Hermes/Slack/work queue/status watchdog |
| `abc-yolo-gpu-worker` | AWS `g4dn.xlarge`, NVIDIA T4 16GB | bounded YOLO training/high-FPS tests only |

Cost rule: GPU is start-only-when-needed and stop immediately after test/training.

## Acceptance criteria

- Dashboard shows camera feeds and current overlays.
- Events are logged with camera/time/object/confidence/risk/status.
- ROI filtering works.
- Slack/Hermes report includes progress, blockers, Codex usage, server cost/status, process state.
- User approval gates are respected.
