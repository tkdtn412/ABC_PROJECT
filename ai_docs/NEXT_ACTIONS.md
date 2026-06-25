# Next Actions

This file replaces the stale long action log. Historical implementation details belong in git history/session history, not in the active next-action plan.

## Current Priority 0

Align the project to the approved CPU-dashboard + GPU-media split:

```text
Laptop/current checkout -> direct push to origin/main
origin/main -> CPU dashboard server auto-sync/restart
CPU dashboard server -> 9620 product app, 9520 work-status/ERD, SQLite metadata DB, one Slack control processor
Notebook/camera nodes -> execution-only polling/ACK/sender nodes
GPU server -> prepared but closed/stopped until user opens it
```

## Immediate documentation cleanup completed by this plan

- Remove old “no runnable dashboard code” / “local laptop only” contradictions from active context docs.
- Keep GPU server cost gate explicit: prepared but not opened or started.
- Make one Slack gateway/control processor the communication rule.
- Make direct-main operation the GitHub rule.
- Keep SQLite as metadata DB and read-only ERD source.
- State clearly that raw 1080p frames/videos do not belong in SQLite.

## Recommended next implementation order

1. Add/verify CPU server deploy watcher:
   - fetch `origin/main`
   - reset code to `origin/main`
   - restart 9620/9520 services
   - do not clean runtime/log/local_storage/model/media dirs without approval

2. Add/verify single Slack control processor status:
   - one gateway/control processor only
   - status file/API visible in 9520
   - duplicate gateway detection warning

3. Extend SQLite schema for GPU/multi-camera readiness:
   - `gpu_workers`
   - `camera_assignments`
   - `stream_health`
   - `detection_results`
   - `media_refs` with references only, no blobs

4. Promote read-only live ERD:
   - `/db-erd` and `/api/db-erd` on the status dashboard
   - table/column/FK/index/row count
   - sensitive fields hidden
   - no write SQL

5. Prepare GPU startup runbook/config:
   - do not start GPU until user opens it
   - document required host/IP/SSH/security group/env/model path info
   - prepare 2-camera 1920x1080 25-30fps target pipeline
   - CPU dashboard must show GPU closed/stopped/offline honestly

6. Prepare dynamic camera registration/assignment:
   - no hardcoded camera IDs
   - camera add/update via DB/API
   - assignment from camera -> GPU worker
   - heartbeat/stream health visible per camera

7. Verify after each implementation tick:
   - `python3 -m py_compile app/*.py scripts/*.py`
   - targeted unittest/smoke tests
   - `/api/health`, `/api/status`, `/api/dashboard-state`
   - `/db-erd` or `/api/db-erd`
   - git diff/status before direct main push

## User decisions needed before automation

- CPU server current IP/SSH/access method for deploy watcher setup.
- Whether to create/start service/cron units on the CPU server now.
- When to open/start the GPU server and provide connection details.
- Whether real event snapshots/clips are allowed, or metadata only.
- Whether public dashboard access should be local/VPN-only or HTTPS+login.

## Recommended defaults

If unsure:

- CPU dashboard server first.
- one Slack control processor only.
- no paid GPU start yet.
- no real video storage yet.
- SQLite metadata + read-only ERD first.
- push code/docs directly to main after verification.
