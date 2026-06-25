# Runtime Status Schema

Use project-local runtime files as a bridge for Slack reports, dashboards, and CPU-server control. Unknown is better than fake; do not invent usage/cost/FPS data.

## `runtime/project_status.json`

```json
{
  "project": "ABC_ROAD_CCTV_PROJECT",
  "phase": "cpu-dashboard-gpu-media-readiness",
  "overall_status": "idle|working|blocked|paused|unknown",
  "progress_percent": 0,
  "last_3h_achievements": [],
  "next_actions": [],
  "blockers": [],
  "updated_at": "ISO-8601"
}
```

## `runtime/control_processor_status.json`

Single Slack gateway/control processor status. There should be only one active Slack control processor for this project.

```json
{
  "processor_id": "abc-slack-control",
  "location": "cpu-dashboard-server",
  "state": "running|stopped|blocked|unknown",
  "slack_gateway_active": false,
  "last_heartbeat": null,
  "last_report_sent_at": null,
  "notes": []
}
```

## `runtime/worker_status.json`

Optional helper/virtual worker state. Do not treat stopped helper workers as product failure when the single control processor is active.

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
  "cpu_dashboard_server": {"provider": "aws|local|other", "state": "running|stopped|unknown", "estimated_cost": null, "last_checked": null},
  "gpu_media_worker": {"provider": "aws|other", "state": "closed|stopped|running|unknown", "estimated_cost": null, "last_checked": null}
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

## `runtime/manager_orchestration_status.json`

```json
{
  "state": "camera_target_loop_waiting|camera_target_loop_verifying|camera_target_loop_passed|gpu_closed|blocked|unknown",
  "source_of_truth_policy": "direct_main_to_cpu_server; edge_nodes_execute_only",
  "target": {"width": 1920, "height": 1080, "fps_min": 25, "fps_target": 30, "minimum_camera_count": 2},
  "consecutive_passes": 0,
  "blocking_reasons": [],
  "updated_at": "ISO-8601"
}
```

## `runtime/c920_sender_control.json` or camera control endpoint

```json
{
  "action": "start_sender|stop_sender|update_config|noop",
  "issued_by": "cpu-server-control-processor",
  "issued_at": "ISO-8601",
  "camera_id": "dynamic-camera-id",
  "target": {"width": 1920, "height": 1080, "fps": 30},
  "ack_required": true,
  "ack_endpoint": "/api/cameras/heartbeat"
}
```

## `runtime/gpu_media_control.json`

Prepared while GPU is closed; executed only after user opens GPU and provides access info.

```json
{
  "state": "closed|ready_to_start|starting|running|blocked|unknown",
  "minimum_camera_count": 2,
  "target": {"width": 1920, "height": 1080, "fps_min": 25, "fps_target": 30},
  "inputs": [],
  "outputs": {"overlay_streams": [], "metadata_endpoint": null},
  "last_heartbeat": null,
  "blockers": []
}
```

## SQLite metadata DB status

SQLite is used for metadata only. Suggested tables for readiness/status dashboards:

```text
cameras
camera_heartbeats
events
event_status_history
users
sessions
gpu_workers
camera_assignments
stream_health
detection_results
media_refs
```

Do not store 1080p raw frames, continuous images, video blobs, model files, or raw tensors in SQLite.
