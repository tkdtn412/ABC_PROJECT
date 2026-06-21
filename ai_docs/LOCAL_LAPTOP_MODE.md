# Local Laptop Mode

## Purpose

For the current phase, do not use AWS/GPU/cloud servers. Continue with the user's laptop as the main development, dashboard, and test machine.

## Current decision

```text
CLOUD_SERVERS: do not use for now
GPU_WORKER: not used; still pending/not ready
PRIMARY_MACHINE: current laptop / WSL + Windows camera path
CAMERA_COUNT_NOW: 1 laptop camera
FINAL_MULTI_CAMERA: later phase
```

## What runs on the laptop now

| Component | Location | Notes |
|---|---|---|
| Hermes/dev work | WSL | code, docs, git, status files |
| Progress dashboard | WSL local web server | `http://127.0.0.1:9520` |
| Background processor | WSL local process | updates `runtime/*.json` |
| Camera capture | Windows preferred | C920/Windows camera access is more stable than WSL USB/IP |
| AI inference | CPU fallback first | GPU server is not used now |

## Safe next implementation path

1. Keep the progress dashboard local.
2. Build the project API/DB skeleton locally first.
3. Build one-camera sender path for the current laptop.
4. Use CPU YOLO or placeholder detector until GPU is ready.
5. Add ROI/event flow with SQLite.
6. Only later move to AWS/GPU or multi-camera external access after approval.

## What not to do now

- Do not start `abc-hermes-server` work.
- Do not start or create `abc-yolo-gpu-worker` work.
- Do not assume multi-camera hardware is available.
- Do not publish a public dashboard URL.
- Do not store real video by default.
- Do not require AWS for the local MVP.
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

## Local-only dashboard link

```text
http://127.0.0.1:9520
```

This is for the current laptop. Other devices/Wi-Fi links are not the priority in this mode.

## Reporting text

```text
[ABC_PROJECT 진행 모드 변경]
현재는 AWS/GPU 서버를 사용하지 않고 노트북 기준으로 진행합니다.
진행상황 대시보드는 로컬에서 확인합니다: http://127.0.0.1:9520
카메라는 현재 노트북 1대 기준으로 진행하고, GPU/다중 카메라는 나중 단계에서 다시 연결합니다.
```
