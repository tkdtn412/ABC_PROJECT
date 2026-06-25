# Runtime Mode: Laptop Development + CPU Server Operation

## Purpose

The current approved structure is not old local-only mode. Programming happens in the laptop/current checkout, while routine dashboard/API/Slack-control operation belongs on the CPU server.

## Current decision

```text
DEVELOPMENT_CHECKOUT: laptop/current workspace
CODE_PROPAGATION: direct push to origin/main
CPU_SERVER: always-on dashboard/API/SQLite/Slack-control server
SLACK_GATEWAY: one server-side communication/control processor only
LAPTOP_RUNTIME: camera hardware execution or manual development only
GPU_WORKER: provisioned but kept closed/stopped until user opens it
CAMERA_TARGET: 2+ cameras, 1920x1080, 25-30fps target
```

## Laptop role

Laptop/WSL may be used for:

- code editing/testing in the approved checkout;
- pushing directly to `origin/main`;
- direct camera hardware testing that requires the user's Windows laptop;
- camera sender execution when it polls CPU server control;
- emergency diagnostics while the server is unreachable.

Laptop/WSL should not be treated as the always-on Slack gateway/control plane.

## What should run on the CPU server by default

| Component | Location | Notes |
|---|---|---|
| Product dashboard/API | CPU server | 9620 CCTV/admin app |
| Work/status dashboard | CPU server | 9520 operations view and ERD/admin links |
| SQLite metadata DB | CPU server | metadata only, no raw frame/video storage |
| Deploy watcher | CPU server | sync `origin/main` and restart services |
| Slack gateway/control processor | CPU server | exactly one processor for reports/approvals/control summaries |
| Camera/GPU control loop | CPU server | emits control API/runtime files, watches ACK/heartbeat |
| Camera capture | notebook/camera node | execution-only sender |
| GPU media analysis | GPU server when opened | YOLO/overlay/metadata, cost-gated |

## Edge nodes execute rule

- Notebook processors, GPU servers, and camera sender notebooks only execute approved sender/inference commands and consume GitHub/control updates.
- Camera sender notebooks should not make local code changes as the source of truth.
- GPU server should not independently modify project files; it runs the server-approved version and sends status/metadata.
- The CPU server control loop observes server, notebook, and GPU progress and refreshes instructions until quality gates pass.

## Safe next implementation path

1. Keep programming in the current checkout and push directly to `origin/main`.
2. Prepare CPU server deploy watcher for main auto-reflection.
3. Run only one Slack gateway/control processor on the CPU server.
4. Run dashboards/APIs on the CPU server with secure access controls before public exposure.
5. Prepare GPU runbook/config/scripts so GPU work can begin immediately when the user opens the server.
6. Use laptop/camera nodes only for approved camera sender execution and hardware verification.

## What not to do now

- Do not open/start paid GPU work without approval.
- Do not assume the GPU is running just because it is provisioned.
- Do not run a second Slack gateway with the same Slack bot/token on the laptop for machine-to-machine control.
- Do not store real video by default.
- Do not store 1080p frame streams or long videos in SQLite.
- Do not publish a public dashboard URL without login/HTTPS/access control.
- Do not allow notebook/GPU/camera sender nodes to become source-of-truth development machines.
- Do not treat the older `/home/jjy_laptop/hrd/ABC_PROJECT/project_file` processes, ports, tunnels, or dashboard as part of this harness.

## Reporting text

```text
[ABC_PROJECT 진행 모드]
개발은 현재 노트북 체크아웃에서 진행하고 main에 바로 반영합니다.
CPU 서버는 main을 자동 반영해 대시보드/API/SQLite/ERD와 단일 Slack 제어 프로세서를 운영합니다.
GPU 서버는 비용 때문에 닫힘/중지 상태로 유지하며, 사용자가 열고 접속 정보를 주면 2대 이상 1080p 25-30fps YOLO/오버레이 작업을 바로 시작할 준비 상태로 둡니다.
```
