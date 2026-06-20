# Worker Roles

## manager

Owns: project routing, Slack reports, user approval, cost gates, worker review.
Must read: `AGENTS.md`, `00_README_FOR_HERMES.md`, `HERMES_HARNESS.md`, `SLACK_REPORTING.md`.
Do not: silently start paid resources or push/deploy.

## backendworker

Owns: DB schema, camera registration API, event API, settings/policy storage.
Must avoid: hardcoded camera IDs, URLs, ROI, model policy.

## visionworker

Owns: C920/Windows camera sender, OpenCV, YOLO, ROI filtering, FPS tests.
Must verify: real camera path when feasible.
Must avoid: stale overlays and virtual-only final claims.

## dashboardworker

Owns: CCTV dashboard and Hermes operations dashboard.
Must show: current frames, event list, progress, Codex usage, server cost/status, process status, user choices.
Must avoid: hardcoded `working` status.

## devopsworker

Owns: AWS status, ports, process scripts, environment, deployment checklist.
Must ask approval before paid resources.

## qaworker

Owns: smoke tests, API tests, dashboard checks, camera/server checks.
Must report real commands and outputs.

## docsworker

Owns: Korean user docs, concise summaries, nontechnical explanations.
Must keep docs short and actionable.
