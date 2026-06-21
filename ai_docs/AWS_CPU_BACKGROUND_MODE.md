# AWS CPU Background Mode

## Current mode

```text
PRIMARY_RUNTIME: already-running AWS CPU EC2
APP_SERVER: python3 -m app.server --host 0.0.0.0 --port 9620
STATUS_DASHBOARD: python3 scripts/status_dashboard.py --host 0.0.0.0 --port 9520
RDS: not used
GPU: not approved / not used
REAL_CAMERA_ON_AWS: not available
```

This worker may keep building server, API, dashboard, tests, and receiver logic while the user's laptop is off.

## Camera ingest rule

AWS EC2 does not have the user's laptop camera hardware. Real camera verification requires the laptop sender to push data to the AWS API when the laptop is on.

The receiver/dashboard must stay split by concern:

| Page | Purpose |
|---|---|
| `/` | entrypoint, current mode, quick API links |
| `/dashboard` | live operator console, polling state, event actions, camera settings |
| `/admin` | local mock auth, model status, security policy |
| `/events` | privacy-safe event queue |
| `/cameras` | camera inventory and laptop sender workflow |
| `/ops` | AWS CPU guardrails, local smoke links, cost/data policy |

`/api/dashboard-routes` publishes this page/API contract without stream URLs, private paths, pixels, credentials, RDS, or GPU usage.

Supported safe sender workflow:

```bash
python3 scripts/camera_sender.py \
  --server-url http://AWS_HOST_OR_TUNNEL:9620 \
  --camera-id laptop-cam-1 \
  --sync-settings \
  --probe-report \
  --heartbeat \
  --detect-metadata
```

Use `--capture-frame` only when the user has approved local development frame capture. Captured files stay under ignored private local storage, and API/dashboard payloads must expose filename/size metadata only.

## Smoke checks

Local EC2 smoke is sufficient unless the user opens the security group:

```bash
curl -fsS http://127.0.0.1:9620/api/health
curl -fsS http://127.0.0.1:9620/api/summary
curl -fsS http://127.0.0.1:9620/api/dashboard-state
curl -fsS http://127.0.0.1:9520/api/status
```

## Cost and data guardrails

- Do not create or use RDS.
- Do not start GPU instances or any new paid cloud resources.
- Do not store real video or frames by default.
- Do not expose stream URLs, private local paths, tokens, `.env`, `.pem`, passwords, or hashes in public APIs.
- External ports 9520/9620 may be closed by the security group; treat that as an ops blocker, not an app failure.
