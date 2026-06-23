# Server-first Runtime Mode

## Purpose

The default operating mode is now server-first. Unless the user explicitly requests laptop/local mode, Hermes gateway, cron/watchdog jobs, dashboards/APIs, and autonomous workers should run on an always-on server, not on the user's notebook/WSL session.

## Current decision

```text
DEFAULT_RUNTIME: always-on server
LAPTOP_RUNTIME: only when explicitly requested by the user
GPU_WORKER: not used unless separately approved
CAMERA_COUNT_NOW: 1 laptop camera only for user-approved local camera tests
FINAL_MULTI_CAMERA: later phase
```

## Laptop exception rule

Laptop/WSL may be used only for:

- direct camera hardware testing that requires the user's Windows laptop;
- emergency diagnostics while the server is unreachable;
- explicitly requested local-only development.

When laptop mode is used, reports must label it as `LAPTOP_EXCEPTION` and must not imply that Slack gateway/background work survives laptop power-off.

## What should run on the server by default

| Component | Location | Notes |
|---|---|---|
| Hermes manager gateway | always-on server | Slack must keep working when notebook is off |
| Cron/report/watchdog | always-on server | 3h report and worker watchdog belong to server manager profile |
| Progress/admin dashboards | always-on server | expose through approved secure access only |
| Autonomous feature worker | always-on server | tmux/Codex loop should not depend on laptop power |
| Camera capture | laptop exception | Windows camera path only when user asks for real laptop camera testing |

## Server edits / edge nodes execute rule

- The background server manager creates and edits project files, tests, docs, runtime control files, and GitHub changes.
- Notebook processors, GPU servers, and camera sender notebooks only execute approved sender/inference commands and consume server-produced GitHub/control updates.
- Camera sender notebooks should not make local code changes as the source of truth; fixes must be made on the background server, pushed/handed off, then pulled or copied into the sender runtime.
- The manager background loop observes both server and notebook progress and refreshes `runtime/c920_sender_control.json` until the camera target loop passes.

## Safe next implementation path

1. Verify the server is reachable and identify current public IP/SSH access.
2. Run the Slack manager gateway on the server and verify Slack send/receive.
3. Run server cron/watchdog and the feature worker on the server.
4. Run dashboards/APIs on the server, with secure access controls before public exposure.
5. Use laptop only for approved camera hardware tests, then push metadata/results back to the server workflow.

## What not to do now

- Do not start paid GPU work without approval.
- Do not start or create `abc-yolo-gpu-worker` work.
- Do not assume multi-camera hardware is available.
- Do not publish a public dashboard URL.
- Do not store real video by default.
- Do not let routine Slack gateway/cron/worker operation depend on notebook power unless the user explicitly asks for laptop mode.
- Do not allow notebook/GPU/camera sender nodes to become source-of-truth development machines; they are execution-only nodes unless the user explicitly grants an emergency exception.
- Do not treat the older `/home/jjy_laptop/hrd/ABC_PROJECT/project_file` processes, ports, tunnels, or dashboard as part of this harness.
- Do not use legacy ports `9510`/`9511` as health evidence unless this repo explicitly starts and owns them.

## Isolation from the older ABC_PROJECT checkout

This workspace is:

```text
/home/jjy_laptop/hrd/ABC_ROAD_CCTV_PROJECT
```

The older implementation workspace is:

```text
/home/jjy_laptop/hrd/ABC_PROJECT/project_file
```

Current harness rules:

- Use only files under `ABC_ROAD_CCTV_PROJECT` as source-of-truth.
- The operations dashboard design is intentionally simple and project-local; it must not copy or depend on the older product dashboard.
- The operations dashboard should show only current harness processes and `runtime/*.json` from this repo.
- Legacy browser servers, `mock_api.server`, Windows TCP proxy, and Cloudflare tunnels from the older project must be stopped or ignored before reporting current status.

## Laptop exception dashboard link

```text
http://127.0.0.1:9520
```

This link is valid only during a user-approved laptop exception. It is not evidence of always-on server operation.

## Reporting text

```text
[ABC_PROJECT 진행 모드 변경]
기본 운영은 서버 기준입니다. Slack gateway/cron/worker/dashboard는 노트북 전원에 의존하지 않도록 서버에서 실행해야 합니다.
현재 노트북에서 실행 중인 프로세스는 서버 장애 대응 또는 카메라 테스트용 예외로만 보고합니다.
서버 접속이 막히면 AWS/서버 IP·SSH·보안그룹 상태를 사용자 확인 항목으로 표시합니다.
```
