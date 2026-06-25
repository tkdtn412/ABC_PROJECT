# Worker Roles

## manager / Slack control processor

Owns: single Slack-facing communication/control processor, project routing, user approval, cost gates, status reports, server control instructions, and review of changes.

Must read: `AGENTS.md`, `00_README_FOR_HERMES.md`, `HERMES_HARNESS.md`, `SLACK_REPORTING.md`, `ORCHESTRATION_POLICY.md`.

Current rule: routine operation uses one server-side Slack gateway/control processor. Do not start duplicate Slack gateways with the same bot/token for server/laptop machine-to-machine communication.

## developer on current laptop checkout

Owns: code/doc/test edits, local verification when possible, direct push to `origin/main`.

Must avoid: committing secrets, runtime files, SQLite DBs, logs, model artifacts, frames, or raw video.

## CPU dashboard server

Owns: auto-sync from `origin/main`, 9620 product app, 9520 operations/status dashboard, SQLite metadata DB, read-only ERD, service restarts, cost/status watchdogs.

Must avoid: local hotfix drift that is not reflected in `origin/main` unless it is an explicitly approved emergency patch.

## notebook/camera sender node

Owns: camera capture, sender execution, ACK/heartbeat/status, and frame/metadata transmission.

Must verify: real camera path when feasible.

Must avoid: source-of-truth code edits, stale overlays, fake ACK-only success claims, and virtual-only final claims.

## GPU media worker

Owns after user opens GPU: video ingest, decode, YOLO inference, overlay stream generation, detection metadata forwarding, and per-camera performance status.

Must prepare for: at least 2 simultaneous cameras, 1920x1080, 25-30fps target, dynamic camera assignment.

Must avoid: starting paid GPU runtime without approval, storing raw videos in SQLite, hardcoded camera IDs/URLs/model paths/thresholds/ROI.

## backendworker

Optional helper for DB schema, camera registration API, event API, GPU worker/camera assignment APIs, settings/policy storage.

Must avoid: hardcoded camera IDs, URLs, ROI, model policy.

## visionworker

Optional helper for sender/YOLO/ROI/FPS work. Execution boundary remains: camera/GPU nodes execute server-approved commands and report metadata/health/FPS only.

## dashboardworker

Optional helper for CCTV dashboard and Hermes operations dashboard.

Must show: current frames or offline state, event list, progress, Codex usage, CPU/GPU cost/status, process status, user choices, read-only DB ERD.

Must avoid: hardcoded `working` status.

## devopsworker

Optional helper for AWS status, ports, process scripts, environment, deploy watcher, service files.

Must ask approval before paid resources.

## qaworker

Owns smoke tests, API tests, dashboard checks, camera/server checks, regression checks.

Must report real commands and outputs.

## docsworker

Owns Korean user docs, concise summaries, nontechnical explanations.

Must keep docs short and actionable and remove stale local-only / no-dashboard contradictions.
