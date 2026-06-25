# Worker Roles

## manager

Owns: project routing, Slack reports, user approval, cost gates, worker review.
Must read: `AGENTS.md`, `00_README_FOR_HERMES.md`, `ORCHESTRATION_POLICY.md`, `SLACK_REPORTING.md`.
Also owns: server-side file edits/creation, runtime control files, GitHub handoff, and background 관제 of server/notebook/GPU/camera-sender progress.
Do not: silently start paid resources or push/deploy; do not let notebook/GPU/sender nodes become source-of-truth development machines.

## backendworker

Owns: DB schema, camera registration API, event API, settings/policy storage.
Must avoid: hardcoded camera IDs, URLs, ROI, model policy.

## visionworker

Owns: C920/Windows camera sender, OpenCV, YOLO, ROI filtering, FPS tests.
Must verify: real camera path when feasible.
Must avoid: stale overlays and virtual-only final claims.
Execution boundary: camera sender notebooks execute manager-issued sender commands and report metadata/health/FPS only; code/config fixes are made on the background server and handed off through GitHub or server control files.

## dashboardworker

Owns: CCTV dashboard and Hermes operations dashboard.
Must show: current frames, event list, progress, Codex usage, server cost/status, process status, user choices.
Must avoid: hardcoded `working` status.

## devopsworker

Owns: AWS status, ports, process scripts, environment, deployment checklist.
Must ask approval before paid resources.
Must maintain: server-manager as source of truth; edge nodes pull/use server-approved code rather than editing locally.

## qaworker

Owns: smoke tests, API tests, dashboard checks, camera/server checks.
Must report real commands and outputs.

## docsworker

Owns: Korean user docs, concise summaries, nontechnical explanations.
Must keep docs short and actionable.
