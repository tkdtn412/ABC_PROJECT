# Runtime Status Schema

Use these project-local files as a simple bridge for Slack reports and the future dashboard.

## `runtime/project_status.json`

```json
{
  "project": "ABC_ROAD_CCTV_PROJECT",
  "phase": "harness-setup",
  "overall_status": "idle|working|blocked|paused|unknown",
  "progress_percent": 0,
  "last_3h_achievements": [],
  "next_actions": [],
  "blockers": [],
  "updated_at": "ISO-8601"
}
```

## `runtime/worker_status.json`

```json
{
  "manager": {"state": "idle|working|blocked|offline", "task": null, "last_heartbeat": null},
  "backendworker": {"state": "idle|working|blocked|offline", "task": null, "last_heartbeat": null},
  "visionworker": {"state": "idle|working|blocked|offline", "task": null, "last_heartbeat": null},
  "dashboardworker": {"state": "idle|working|blocked|offline", "task": null, "last_heartbeat": null},
  "devopsworker": {"state": "idle|working|blocked|offline", "task": null, "last_heartbeat": null},
  "qaworker": {"state": "idle|working|blocked|offline", "task": null, "last_heartbeat": null},
  "docsworker": {"state": "idle|working|blocked|offline", "task": null, "last_heartbeat": null}
}
```

## `runtime/cost_status.json`

```json
{
  "abc-hermes-server": {"provider": "aws", "state": "running|stopped|unknown", "estimated_cost": null, "last_checked": null},
  "abc-yolo-gpu-worker": {"provider": "aws", "state": "running|stopped|unknown", "estimated_cost": null, "last_checked": null}
}
```

## `runtime/codex_usage_status.json`

```json
{
  "codex_5h_remaining": "unknown",
  "codex_weekly_remaining": "unknown",
  "last_checked": null
}
```

Rule: unknown is better than fake. Do not invent usage/cost data.
