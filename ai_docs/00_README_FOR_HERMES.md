# Hermes Fast Context Index

Purpose: make Hermes understand the ABC Road CCTV project quickly with minimal tokens.

## Read order by task type

| Task type | Read these first |
|---|---|
| Any task | `AGENTS.md`, this file, `PROJECT_BRIEF.md` |
| Automation / manager / Slack | `ORCHESTRATION_POLICY.md`, `SLACK_REPORTING.md`, `STATUS_SCHEMA.md` |
| Dashboard | `DASHBOARD_REQUIREMENTS.md`, `STATUS_SCHEMA.md`, `PROJECT_BRIEF.md` |
| Current local-only work | `LOCAL_LAPTOP_MODE.md`, `PROJECT_BRIEF.md`, `NEXT_ACTIONS.md` |
| Camera / YOLO / ROI | `PROJECT_BRIEF.md`, `WORKER_ROLES.md`, `LOCAL_LAPTOP_MODE.md`, `NEXT_ACTIONS.md` |
| AWS / GPU / cost | `PROJECT_BRIEF.md`, `ORCHESTRATION_POLICY.md`, `SLACK_REPORTING.md` |
| User-facing explanation | `PROJECT_BRIEF.md`, `DASHBOARD_REQUIREMENTS.md`, `SLACK_REPORTING.md` |

## One-screen project summary

```text
Build a CCTV/webcam road-risk MVP:
Camera video -> server -> YOLO detection -> road ROI filter -> event DB -> dashboard -> Slack/Hermes reports.
```

## MVP success

- 2 camera feeds appear in dashboard.
- Camera online/offline status is visible.
- YOLO overlays appear on current frames.
- Road-risk events are saved.
- Off-road detections are filtered by ROI.
- Event list shows time/camera/object/risk.
- Hermes/Slack reports progress, blockers, cost, Codex usage.

## Expansion-aware but not first MVP

- Blackbox/dashcam video upload and data-provider reward system.
- Period-based data contracts/trading.
- IoT action: speaker/warning light/sign board when wildlife or obstacle is detected.

## Current implementation status

```text
Docs/operations context: active
Runnable CCTV app: not found in this root yet
Public all-Wi-Fi dashboard: not implemented yet
Manager profile: exists, gateway running, Slack configured
Worker profiles: exist, stopped
Paid GPU/AWS automation: paused; current work is local laptop only
Current camera assumption: 1 laptop camera
```
