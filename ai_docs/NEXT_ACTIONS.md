# Next Actions

## Safe completed setup

- Created Hermes-readable harness docs.
- Confirmed manager profile exists, gateway running, Slack configured.
- Confirmed worker profiles exist.
- Confirmed no runnable dashboard code in this root yet.

## Recommended next implementation order

Completed or in progress:

1. Create minimal API/DB skeleton: camera registration + events + status JSON endpoints.
2. Create local dashboard page showing status from `runtime/*.json` first.
3. Add camera sender skeleton and Windows run script.
4. Add Slack 3-hour report cron after user approval.

Autonomous loop backlog — keep working without waiting for user unless the item needs paid resources, credentials, real video storage, GitHub push/deploy, or physical hardware action:

1. Improve administrator dashboard UI: live polling, event filters, risk summary, camera health, detector test controls. (2026-06-21: `/api/dashboard-state` live polling, `detect-metadata` synthetic POST test button/result field, risk/status counts, risk/status event filters implemented; 2026-06-21 later tick: camera settings form + `/api/cameras/settings` metadata-policy update smoke-tested.)
2. Local-only login/signup/session DB design and mock API: users/sessions tables, stdlib hashlib+salt password hash, session token hash storage, `/api/auth/signup`, `/api/auth/login`, `/api/auth/me` implemented and tested; 2026-06-22: `/api/auth/me` Bearer token support, `/api/auth/logout` revoke, `/api/auth/sessions` safe list/count summary, duplicate/short-password/bad-login/logout tests added; 2026-06-22 later tick: dashboard local auth form added for signup/login/me/sessions/logout with browser-local token storage and no hash exposure; 2026-06-22 latest tick: `GET /api/auth/me` and `GET /api/auth/sessions` now accept `Authorization: Bearer ...` for dashboard/API examples while still hiding session tokens and token hashes; previous tick: `/api/auth/logout-all` and dashboard 전체 세션 로그아웃 button added, revoking every active local session for the authenticated user without exposing token hashes; previous tick: `/api/auth/status` and dashboard-state `auth` aggregate counts added for user/session totals without exposing emails, token hashes, password hashes, or session tokens; previous tick: `/api/auth/sessions/revoke` added to revoke one owned active session by ID with Bearer auth, blocking cross-user session revocation and still hiding tokens/hashes; current tick: dashboard auth session table now renders safe session IDs/status/times and can revoke individual active sessions through `/api/auth/sessions/revoke`; keep public exposure disabled.
3. Extend camera DB/API: settings, heartbeat, last_seen, stream URL/policy from config/DB instead of hardcoding. (2026-06-21: DB columns + `/api/cameras/heartbeat` + dashboard polling fields + `/api/cameras/settings` preserving stream_url implemented; 2026-06-22: `last_seen_at > 2x heartbeat_interval_seconds` stale health policy, `/api/public-status`, dashboard camera health display, and privacy-safe summary stripping implemented/tested; latest: legacy `cameras/events/users/sessions` DB 컬럼 마이그레이션을 인덱스 생성 전에 실행하도록 보강하고 회귀 테스트 추가; newest: public GET `/api/cameras` and `/api/events` now return privacy-safe list fields only, hiding stream URLs, private paths, details, and token-like fields; previous tick: 정상 `/api/cameras/heartbeat`는 카메라 상태/last_seen만 갱신하고 unavailable heartbeat만 `camera_unavailable` 이벤트를 생성하도록 변경해 이벤트 목록 노이즈를 줄임; previous tick: `/api/cameras/config?camera_id=...` added for sender-safe per-camera settings sync, exposing only heartbeat interval, fps, threshold, cooldown, and ROI while hiding stream URLs/private paths/secrets; current tick: `/api/cameras/health` added as a compact server-first smoke endpoint for online/stale/offline counts and per-camera health without stream URLs, private paths, frame pixels, or full settings.)
4. Improve Windows camera sender path: `--probe-camera`, `--register`, `--heartbeat`, `--detect-metadata`; API payload remains metadata-only. (heartbeat now posts to `/api/cameras/heartbeat`; 2026-06-21: explicit `--register` action, register-free `--detect-metadata`, dry-run action summary, metadata privacy payload tests, and live 9620 sender smoke completed; 2026-06-22: user-approved `--capture-frame` added for one local development frame under ignored `local_storage/camera_frames/` or `data/private_captures/`, with safe-path tests and OpenCV-unavailable SKIP behavior; 2026-06-22 later tick: `capture_manifest.jsonl` writer plus `/api/captures/recent` and dashboard-state capture summary added, returning filename/size only and no private paths/pixels; 2026-06-22 latest tick: Windows ffmpeg DirectShow device listing/probe/capture bridge added with `--windows-dshow`, `--windows-device-name`, `--list-windows-cameras`, PowerShell wrapper options, and subprocess-mocked tests; previous tick: sender heartbeat strips `frame_path`/`capture_dir` and sends only capture filename/size/timestamp metadata to the API; previous tick: `/api/cameras/probe-report` and sender `--probe-report` added so real probe/capture status updates camera settings and dashboard rows without stream URLs, local paths, or pixels; previous tick: public camera payloads now include `connection.status` (`unknown`/`probe_ready`/`capture_ready`/`unavailable`) derived from sanitized `last_probe`, and the dashboard shows this separately from heartbeat health; previous tick: sender `--sync-settings` fetches safe camera config before metadata sending and includes applied sender settings in metadata without stream URLs/private paths; previous tick: sender/Windows wrapper/.env 기본 카메라 ID를 서버 기본 `laptop-cam-1`로 통일하고 `--dev-camera-check` 원샷 로컬 점검 옵션을 추가해 register/probe/private capture/heartbeat/probe-report 흐름을 한 번에 실행할 수 있게 함; current tick: `--sync-settings --heartbeat` now carries safe fps/threshold/cooldown/ROI sender settings in heartbeat metadata, and the Windows wrapper exposes `-SyncSettings`.)
5. Add YOLO/fallback detector wrapper with configurable model path, confidence, FPS, and clean SKIP behavior when the model file is absent. (2026-06-21: `DetectorConfig`/`MetadataFallbackDetector` 추가, env 기반 model path/threshold/FPS, 누락 모델 SKIP status, `/api/detector/status` smoke 검증 완료; 2026-06-22: `/api/model/status` alias, `model_status`, `backend_type`, `current_mode`, `real_model_inference_active=false`, dashboard model card, present-model-but-disabled tests 추가; previous tick: model status now explicitly reports `inference_activation`, `safe_to_publish`, and `model_path_redacted` while still hiding absolute model paths; current tick: detector status now includes a stable metadata-only `contract` block with accepted metadata fields, emitted labels, fallback active state, and real YOLO enablement requirements; 실제 YOLO 로딩은 모델 파일/승인 전까지 비활성.)
6. Add ROI config and event filtering with synthetic tests. (2026-06-21: metadata-only ROI filter integrated into `/api/detect-metadata`; outside-ROI synthetic detections are suppressed. 2026-06-22: road polygon ROI support added; polygon off-road detections are filtered through both policy unit tests and `/api/detect-metadata` HTTP tests.)
7. Add event policy tests: risk, status, dedup/cooldown, privacy-safe metadata. (2026-06-21: ROI + same camera/label/risk cooldown dedup tests added; 2026-06-22: `/api/events/status` allow-list status transition + dashboard acknowledge/resolve controls + smoke 검증 완료; 2026-06-21T15:44Z tick: forward-only workflow `new -> acknowledged -> resolved` enforced, direct resolve/reopen rejected with 409, resolved dashboard rows show `처리 완료`; 2026-06-22 later tick: `/api/summary` now includes `event_status_counts` for new/acknowledged/resolved/unknown and tests verify dashboard-state consistency; previous tick: GET `/api/events?camera_id=...&status=...&limit=...` privacy-safe filtering added with DB/API tests, while details, stream URLs, and private paths remain hidden; current tick: event status updates now store safe audit fields `status_updated_at` and optional Bearer-authenticated `status_updated_by_user_id`, reject invalid Bearer tokens, and keep email/token/hash/private paths out of dashboard-state.)
8. Keep operations dashboard and 3-hour Slack reports accurate.
9. Run py_compile, unittest, API smoke tests, privacy checks, and legacy 9510/9511 isolation checks after each implementation tick. If the current sandbox blocks local socket binding, keep HTTP tests skippable and verify the same logic through DB/function tests.
10. Add AWS HTTPS external dashboard only after login/security plan and user approval.

## User decisions needed before automation

- Should the manager create cron jobs now? Answer: approved for current project autonomous safe loop and 3-hour Slack report.
- Should the dashboard be local-only first or AWS-accessible first?
- Is paid AWS/GPU use approved for the next step?
- Is real video storage allowed, or event metadata only?
- Is GitHub push/deploy approved?

## Recommended answer defaults

If unsure:
- local dashboard first
- no paid GPU yet
- no real video storage yet
- no Git push yet
- metadata/events first, clips later
