# Server-side CCTV ingest patch notes

This directory shares the server-side patch scripts used on the AWS ABC_ROAD_CCTV server for C920 1080p30 optimization.

Applied server concepts:
- /api/cctv/stream.mjpg?fps=30: dashboard MJPEG output from the latest received C920 frame.
- /api/cctv/mjpeg-upload: experimental long-lived raw MJPEG ingest.
- /api/cctv/frame-binary: binary JPEG frame ingest without JSON/base64 overhead.
- live_status.json + <camera_id>_live.jpg: latest-frame-only CCTV role storage for dashboard display.

Operational result during testing:
- Stable current best remains JSON/base64 parallel sender at roughly 25-27 fps upload.
- Binary JPEG POST reached roughly 22-24 fps in the tested network/server conditions.
- Raw long-lived MJPEG ingest was implemented server-side but still needs hardening before final use.

These patch scripts are intentionally kept separate from app/server.py because the live AWS server file has drifted from the laptop repo copy. Apply only on the server branch/file version that contains the current /cctv-live implementation.
