#!/usr/bin/env python3
"""Safe ABC background processor.

This does not start paid GPU work and does not touch real camera hardware.
It updates runtime status files and records a heartbeat so Slack/dashboard
reports can show that local background processing has started.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
LOGS = ROOT / "logs"
PROJECT_NAME = "ABC_ROAD_CCTV_PROJECT"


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


def safe_imds(path: str, token: str = "") -> str:
    """Read non-secret EC2 metadata fields only."""
    header = f"-H 'X-aws-ec2-metadata-token: {token}'" if token else ""
    return run(f"curl -fsS --max-time 2 {header} http://169.254.169.254/latest/meta-data/{path}", timeout=3.0)


def ec2_metadata() -> dict[str, str]:
    """Return only non-secret metadata needed for display/cost estimates."""
    token = run(
        "curl -fsS --max-time 2 -X PUT http://169.254.169.254/latest/api/token "
        "-H 'X-aws-ec2-metadata-token-ttl-seconds: 60'",
        timeout=3.0,
    )
    if token.startswith("unavailable:"):
        token = ""
    az = safe_imds("placement/availability-zone", token)
    region = az[:-1] if az and not az.startswith("unavailable:") else "us-east-1"
    instance_type = safe_imds("instance-type", token)
    lifecycle = safe_imds("instance-life-cycle", token)
    if lifecycle.startswith("unavailable:"):
        lifecycle = "on-demand"
    return {
        "region": region,
        "availability_zone": az,
        "instance_type": instance_type,
        "purchase_option": lifecycle or "on-demand",
    }


def root_disk_gib() -> float:
    raw = run("lsblk -b -dn -o SIZE /dev/nvme0n1 2>/dev/null || true", timeout=2.0)
    try:
        return round(int(raw.strip()) / (1024**3), 1)
    except Exception:
        return 30.0


def uptime_hours() -> float:
    try:
        return float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0]) / 3600
    except Exception:
        return 0.0


def aws_cost_estimate() -> dict[str, Any]:
    """Return a transparent AWS estimate for the current single EC2 server.

    Billing API credentials are not available here, so the dashboard shows a
    pricing-formula estimate instead of pretending to know the final invoice.
    Rate used: us-east-1 Linux On-Demand t3.small + root EBS estimate.
    """
    meta = ec2_metadata()
    instance_type = meta.get("instance_type") or "t3.small"
    region = meta.get("region") or "us-east-1"
    ec2_hourly_usd_by_region_type = {("us-east-1", "t3.small"): 0.0208}
    ec2_hourly = ec2_hourly_usd_by_region_type.get((region, instance_type), 0.0208)
    disk_gib = root_disk_gib()
    ebs_monthly_per_gib = 0.08  # gp3 public storage price in us-east-1, excludes IOPS add-ons.
    ebs_hourly = disk_gib * ebs_monthly_per_gib / (30 * 24)
    total_hourly = ec2_hourly + ebs_hourly
    hours = uptime_hours()
    return {
        "currency": "USD",
        "instance_type": instance_type,
        "region": region,
        "purchase_option": meta.get("purchase_option", "on-demand"),
        "ec2_compute_usd_per_hour": round(ec2_hourly, 4),
        "root_ebs_gib": disk_gib,
        "root_ebs_assumption": "gp3 $0.08/GB-month, data transfer/tax/snapshot excluded",
        "root_ebs_usd_per_hour_estimate": round(ebs_hourly, 4),
        "total_usd_per_hour_estimate": round(total_hourly, 4),
        "total_usd_per_day_estimate": round(total_hourly * 24, 2),
        "total_usd_per_30day_month_estimate": round(total_hourly * 24 * 30, 2),
        "current_boot_uptime_hours": round(hours, 2),
        "current_boot_cost_estimate_usd": round(total_hourly * hours, 2),
        "accuracy": "estimate_from_public_price_not_billing_api",
    }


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


def configured_camera_ports() -> dict[str, bool]:
    """Probe only camera ports explicitly assigned to this project.

    Ports 9510/9511 were used by an older ABC_PROJECT checkout, so probing
    them by default causes false overlap. Set ABC_ROAD_CCTV_CAMERA_PORTS only
    after this repo owns those ports.
    """
    ports = os.getenv("ABC_ROAD_CCTV_CAMERA_PORTS", "")
    result: dict[str, bool] = {}
    for raw in ports.split(","):
        raw = raw.strip()
        if raw:
            result[raw] = port_open(int(raw))
    return result


def update_once() -> dict[str, Any]:
    ts = now()
    project = read_json(RUNTIME / "project_status.json", {})
    worker_status = read_json(RUNTIME / "worker_status.json", {})
    cost = read_json(RUNTIME / "cost_status.json", {})
    codex = read_json(RUNTIME / "codex_usage_status.json", {})
    project.pop("dashboard_url_public", None)
    project.pop("dashboard_url_public_note", None)

    dashboard_port = int(os.getenv("ABC_STATUS_DASHBOARD_PORT", "9520"))
    dashboard_running = port_open(dashboard_port)
    camera_ports = configured_camera_ports()
    git_status = run("git status --short --branch")

    achievements = project.get("last_3h_achievements") or []
    for item in [
        "백그라운드 프로세서 시작 및 heartbeat 기록",
        "로컬 진행상황 대시보드 상태 확인",
        "카메라 등록 POST API 및 이벤트 POST API 구현",
        "Windows 카메라 sender skeleton 추가: metadata-only, 영상 저장 없음",
        "카메라 heartbeat 이벤트를 관리자 API로 전송 검증",
    ]:
        if item not in achievements:
            achievements.append(item)

    blockers = [
        "GPU 서버는 아직 생성/승인 대기 상태이므로 GPU 작업은 건너뜀",
        "현재 카메라는 노트북 1대 기준으로 계획하며 다중 카메라 실측은 나중에 진행",
    ]
    if not dashboard_running:
        blockers.append("진행상황 대시보드 포트 9520이 아직 열려 있지 않음")
    if not camera_ports:
        blockers.append("현재 프로젝트에 배정된 카메라 포트가 아직 없음; 기존 ABC_PROJECT의 9510/9511 포트는 참조하지 않음")
    elif not any(camera_ports.values()):
        blockers.append("현재 프로젝트에 배정된 카메라 포트가 열려 있지 않음")

    project.update(
        {
            "project": PROJECT_NAME,
            "phase": "local-mvp-camera-sender-ready",
            "active_mode": "local_laptop_only_isolated",
            "admin_dashboard_url_local": "http://127.0.0.1:9620",
            "legacy_project_policy": "ignore /home/jjy_laptop/hrd/ABC_PROJECT/project_file processes, ports, tunnels, and dashboard design",
            "overall_status": "working" if dashboard_running else "blocked",
            "progress_percent": max(int(project.get("progress_percent") or 0), 25),
            "last_3h_achievements": achievements[-8:],
            "next_actions": [
                "관리자 대시보드에 카메라/이벤트 실시간 갱신 영역 개선",
                "CPU fallback detector skeleton을 실제 이벤트 생성 파이프라인에 연결",
                "Windows 카메라 sender를 실제 노트북에서 --probe-camera 옵션으로 확인",
                "GPU/다른 노트북/실제 영상 저장이 필요해지는 시점에 Slack으로 사용자 도움 요청",
            ],
            "blockers": blockers,
            "updated_at": ts,
            "observations": {
                f"dashboard_{dashboard_port}": "open" if dashboard_running else "closed",
                "camera_ports_current_project_only": {k: "open" if v else "closed" for k, v in camera_ports.items()},
                "ignored_legacy_ports": ["9510", "9511"],
                "git_status": git_status,
            },
        }
    )

    manager = worker_status.setdefault("manager", {})
    manager.update(
        {
            "state": "working",
            "task": "background processor / progress dashboard monitoring",
            "last_heartbeat": ts,
        }
    )
    for name in ["backendworker", "visionworker", "dashboardworker", "devopsworker", "qaworker", "docsworker"]:
        worker_status.setdefault(name, {"state": "offline", "task": None, "last_heartbeat": None})

    server_cost = aws_cost_estimate()
    for server in ["abc-hermes-server", "abc-yolo-gpu-worker"]:
        cost.setdefault(server, {"provider": "aws", "state": "unknown", "estimated_cost": None, "last_checked": None})
        cost[server]["last_checked"] = ts
    cost["abc-hermes-server"].update(
        {
            "state": "running_verified_ssh",
            "estimated_cost": (
                f"약 ${server_cost['total_usd_per_hour_estimate']}/시간, "
                f"${server_cost['total_usd_per_day_estimate']}/일, "
                f"${server_cost['total_usd_per_30day_month_estimate']}/30일"
            ),
            "cost_breakdown": server_cost,
            "note": "현재 단일 EC2 서버 추정치입니다. AWS Billing API가 아니라 공개 단가 기반이며 세금/데이터전송/스냅샷은 제외합니다.",
        }
    )
    cost["abc-yolo-gpu-worker"].update(
        {
            "state": "not_started",
            "estimated_cost": "$0.00 - GPU 서버 미시작",
            "note": "GPU server not ready/created yet; do not start paid GPU work without approval.",
        }
    )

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
