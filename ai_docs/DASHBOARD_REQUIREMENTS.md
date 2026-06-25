# Dashboard Requirements

## Current target implementation

The dashboard is split by role:

```text
9620 product/admin dashboard = CCTV operator UI, camera/event/model/settings pages
9520 work-status dashboard = Hermes/process/cost/ERD/status view
CPU server = normal runtime location for both dashboards
```

The GPU server may be provisioned but is kept closed/stopped for cost until the user opens it. The dashboard must remain useful while GPU is offline.

## CCTV product dashboard must show

- camera list with continuous registration support
- camera online/offline/stale state
- live video feed or honest no-frame/offline state
- YOLO overlay when GPU/model path is active
- GPU/AI offline/stopped/closed state when not active
- road ROI polygon/config state
- stream health: width, height, ingress FPS, display FPS, latency, duplicate/out-of-order count
- hazard event list
- event detail metadata and optional approved media reference
- operator action buttons for event workflow
- server/API status

## Target camera/media quality

```text
minimum simultaneous cameras: 2
resolution target: 1920x1080
fps target: 25-30fps ingress/display where feasible
GPU role: decode, YOLO, overlay, metadata/event forwarding
CPU role: dashboard, API, SQLite metadata DB, auth/session, ERD/status
```

## Hermes operations dashboard must show

- whole project progress %
- latest achievements and next work
- blockers/user action needed
- user-choice items with buttons or numbered choices
- Codex remaining usage: 5-hour and weekly
- CPU dashboard server status and estimated cost
- GPU server state: stopped/closed/running/unknown and estimated cost
- process status: deploy watcher, Slack control processor, dashboard/API, camera sender, GPU/YOLO, watchdog
- recent Slack/Hermes reports
- read-only SQLite ERD/table overview link

## DB/ERD requirements

- SQLite is sufficient for MVP metadata.
- ERD must be read-only and generated from the live server SQLite schema on demand.
- Show tables, columns, foreign keys, indexes, and row counts.
- Hide sensitive columns and never expose password/session hashes or tokens.
- Do not support raw SQL writes from the dashboard.
- Operational edits should go through safe app API/UI flows.

## Access modes

| Mode | Meaning |
|---|---|
| local | only the server/localhost can see it |
| private remote | user devices can see it over VPN/Tailscale/security-group controlled network |
| public controlled | any Wi-Fi/device can access via HTTPS URL + login |

For “any Wi-Fi or device,” use HTTPS URL + login. Do not expose live video/status publicly without access control.

## Security

- Login required for all external access.
- No secrets displayed.
- Real video/position/cost info visible only to authorized user.
- Do not show `.env`, `.pem`, token, password, 2FA, hash values, model absolute paths, or local frame paths.
- Runtime/log/local_storage/model/media cleanup requires explicit approval.
