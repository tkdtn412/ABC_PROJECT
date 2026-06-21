#!/usr/bin/env python3
"""Safe ABC background processor.

This does not start paid GPU work and does not touch real camera hardware.
It updates runtime status files and records a heartbeat so Slack/dashboard
reports can show that local background processing has started.
"""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
LOGS = ROOT / "logs"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def run(cmd: str, timeout: float = 3.0) -> str:
    try:
        return subprocess.check_output(cmd, cwd=ROOT, shell=True, text=True, stderr=subprocess.STDOUT, timeout=timeout).strip()
    except Exception as exc:
        return f"unavailable: {exc}"


def port_open(port: int) -> bool:
    sock = socket.socket()
    sock.settimeout(0.2)
    try:
        sock.connect(("127.0.0.1", port))
        return True
    except Exception:
        return False
    finally:
        sock.close()


def update_once() -> dict[str, Any]:
    ts = now()
    project = read_json(RUNTIME / "project_status.json", {})
    worker_status = read_json(RUNTIME / "worker_status.json", {})
    cost = read_json(RUNTIME / "cost_status.json", {})
    codex = read_json(RUNTIME / "codex_usage_status.json", {})

    dashboard_running = port_open(9520)
    camera_ports = {"9510": port_open(9510), "9511": port_open(9511)}
    git_status = run("git status --short --branch")

    achievements = project.get("last_3h_achievements") or []
    for item in [
        "기존 ABC_ROAD_CCTV_PROJECT 하네스와 현재 프로젝트 하네스 분리",
        "현재 프로젝트 전용 백그라운드 프로세서 heartbeat 기록",
        "현재 프로젝트 전용 진행상황 대시보드 상태 확인",
    ]:
        if item not in achievements:
            achievements.append(item)

    blockers = [
        "GPU 서버는 아직 생성/승인 대기 상태이므로 GPU 작업은 건너뜀",
        "현재 카메라는 노트북 1대 기준으로 계획하며 다중 카메라 실측은 나중에 진행",
    ]
    if not dashboard_running:
        blockers.append("진행상황 대시보드 포트 9520이 아직 열려 있지 않음")
    if not any(camera_ports.values()):
        blockers.append("카메라/영상 서버 포트 9510/9511은 현재 열려 있지 않음")

    project.update(
        {
            "project": "ABC_PROJECT",
            "canonical_root": str(ROOT),
            "legacy_harness_excluded": "/home/jjy_laptop/hrd/ABC_ROAD_CCTV_PROJECT",
            "phase": "isolated-current-project-harness",
            "overall_status": "working" if dashboard_running else "blocked",
            "progress_percent": max(int(project.get("progress_percent") or 0), 5),
            "last_3h_achievements": achievements[-8:],
            "next_actions": [
                "로컬 진행상황 대시보드 검증",
                "SQLite DB와 카메라 등록 API 설계/구현",
                "노트북 1대 카메라 기준 Windows 송출 경로 설계",
                "GPU 서버 준비 전까지 CPU/문서/API 작업 진행",
            ],
            "blockers": blockers,
            "updated_at": ts,
            "observations": {
                "dashboard_9520": "open" if dashboard_running else "closed",
                "camera_ports": {k: "open" if v else "closed" for k, v in camera_ports.items()},
                "git_status": git_status,
            },
        }
    )

    manager = worker_status.setdefault("manager", {})
    manager.update(
        {
            "state": "working",
            "task": "current-project isolated harness / progress dashboard monitoring",
            "last_heartbeat": ts,
        }
    )
    for name in ["backendworker", "visionworker", "dashboardworker", "devopsworker", "qaworker", "docsworker"]:
        worker_status.setdefault(name, {"state": "offline", "task": None, "last_heartbeat": None})

    for server in ["abc-hermes-server", "abc-yolo-gpu-worker"]:
        cost.setdefault(server, {"provider": "aws", "state": "unknown", "estimated_cost": None, "last_checked": None})
        cost[server]["last_checked"] = ts
    cost["abc-yolo-gpu-worker"]["note"] = "GPU server not ready/created yet; do not start paid GPU work without approval."

    codex.setdefault("codex_5h_remaining", "unknown")
    codex.setdefault("codex_weekly_remaining", "unknown")
    codex["last_checked"] = ts
    codex["note"] = "No reliable CLI quota endpoint found here; keep unknown instead of inventing values."

    write_json(RUNTIME / "project_status.json", project)
    write_json(RUNTIME / "worker_status.json", worker_status)
    write_json(RUNTIME / "cost_status.json", cost)
    write_json(RUNTIME / "codex_usage_status.json", codex)
    return project


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    LOGS.mkdir(exist_ok=True)
    log_path = LOGS / f"abc_background_processor_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    print(f"ABC background processor started. log={log_path}", flush=True)
    while True:
        project = update_once()
        line = f"{now()} status={project.get('overall_status')} progress={project.get('progress_percent')} phase={project.get('phase')}"
        print(line, flush=True)
        with log_path.open("a", encoding="utf-8") as log:
            log.write(line + "\n")
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
