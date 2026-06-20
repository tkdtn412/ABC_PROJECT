# Dashboard Requirements

## Current implementation status

At harness setup time, no runnable web dashboard code was found in this root and common ports were closed:

```text
9510 closed
9511 closed
8000 closed
8080 closed
3000 closed
5000 closed
```

So the all-device progress dashboard is a requirement/design, not a working artifact yet.

## CCTV product dashboard must show

- camera list
- camera online/offline
- live video feed
- YOLO overlay
- road ROI polygon
- hazard event list
- event detail image/clip
- AI status
- server status

## Hermes operations dashboard must show

- whole project progress %
- latest 3-hour achievements
- next work
- blockers/user action needed
- user-choice items with buttons or numbered choices
- Codex remaining usage: 5-hour and weekly
- `abc-hermes-server` status and estimated cost
- `abc-yolo-gpu-worker` status and estimated cost
- process status: dashboard, camera sender, YOLO analysis, worker, watchdog
- recent Slack/Hermes reports

## Access modes

| Mode | Meaning |
|---|---|
| local | only this machine/WSL can see it |
| private remote | user devices can see it over Tailscale/VPN |
| public controlled | any Wi-Fi/device can access via AWS HTTPS URL + login |

For “any Wi-Fi or device,” use AWS HTTPS URL + login. Do not expose live video/status publicly without access control.

## Security

- Login required for all external access.
- No secrets displayed.
- Real video/position/cost info visible only to authorized user.
- Do not show `.env`, `.pem`, token, password, 2FA.
