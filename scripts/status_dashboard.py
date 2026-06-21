#!/usr/bin/env python3
"""Read-only ABC Road CCTV project status dashboard.

Stdlib-only so it can run in the current WSL environment without installing packages.
It serves:
- /              simple Korean HTML dashboard
- /api/status    JSON summary used for smoke tests and future integrations
"""
from __future__ import annotations

import argparse
import html
import json
import os
import socket
import subprocess
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
LOGS = ROOT / "logs"
DEFAULT_PORT = 9520
DEFAULT_APP_PORT = 9620
PROJECT_NAME = "ABC_ROAD_CCTV_PROJECT"
OLD_PROJECT_PATH = "/home/jjy_laptop/hrd/ABC_PROJECT/project_file"


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def run(cmd: list[str], timeout: float = 2.0) -> str:
    try:
        out = subprocess.check_output(cmd, cwd=ROOT, stderr=subprocess.STDOUT, text=True, timeout=timeout)
        return out.strip()
    except Exception as exc:
        return f"unavailable: {exc}"


def port_state(port: int) -> str:
    sock = socket.socket()
    sock.settimeout(0.15)
    try:
        sock.connect(("127.0.0.1", port))
        return "open"
    except Exception:
        return "closed"
    finally:
        sock.close()


def configured_ports() -> list[int]:
    """Return only ports owned by this harness.

    Legacy ports such as 9510/9511 may belong to the older ABC_PROJECT
    checkout. Do not probe them by default, because that would make this
    dashboard look influenced by the wrong project.
    """
    ports = [
        int(os.getenv("ABC_STATUS_DASHBOARD_PORT", DEFAULT_PORT)),
        int(os.getenv("ABC_ROAD_CCTV_PORT", DEFAULT_APP_PORT)),
    ]
    extra = os.getenv("ABC_ROAD_CCTV_EXTRA_PORTS", "")
    for raw in extra.split(","):
        raw = raw.strip()
        if raw:
            ports.append(int(raw))
    return sorted(set(ports))


def process_lines(pattern: str) -> list[str]:
    out = run(["bash", "-lc", f"pgrep -af {json.dumps(pattern)} | grep -v grep || true"])
    if not out or out.startswith("unavailable:"):
        return []
    return [line for line in out.splitlines() if line.strip()]


def current_project_processes() -> str:
    lines = []
    for line in process_lines("python3 -m app.server|status_dashboard.py|background_processor.py"):
        if (
            "ABC_ROAD_CCTV_PROJECT" in line
            or "python3 -m app.server" in line
            or "scripts/status_dashboard.py" in line
            or "scripts/background_processor.py" in line
        ):
            lines.append(line)
    return "\n".join(lines) if lines else "no current-project harness processes found"


def isolation_warnings() -> list[str]:
    old_lines = process_lines(f"{OLD_PROJECT_PATH}|abc_project_tcp_proxy_9511|mock_api.server.*951|cloudflared tunnel .*127\\.0\\.0\\.1:951")
    old_lines = [line for line in old_lines if "pgrep -af" not in line]
    if old_lines:
        return ["legacy ABC_PROJECT processes detected; do not treat their ports/design as this harness"]
    return []


def newest_log_tail() -> list[str]:
    candidates = sorted(LOGS.glob("abc_background_processor_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        return []
    lines = candidates[0].read_text(encoding="utf-8", errors="replace").splitlines()
    return lines[-20:]


def status_snapshot() -> dict[str, Any]:
    project = read_json(RUNTIME / "project_status.json", {})
    workers = read_json(RUNTIME / "worker_status.json", {})
    cost = read_json(RUNTIME / "cost_status.json", {})
    codex = read_json(RUNTIME / "codex_usage_status.json", {})
    ports = {str(p): port_state(p) for p in configured_ports()}
    processes = current_project_processes()
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "root": str(ROOT),
        "runtime_mode": {
            "app_server": f"python3 -m app.server --host 0.0.0.0 --port {int(os.getenv('ABC_ROAD_CCTV_PORT', DEFAULT_APP_PORT))}",
            "status_dashboard": f"python3 scripts/status_dashboard.py --host 0.0.0.0 --port {int(os.getenv('ABC_STATUS_DASHBOARD_PORT', DEFAULT_PORT))}",
            "rds_used": False,
            "gpu_used": False,
            "camera_hardware_on_aws": False,
            "camera_ingest": "laptop sender pushes metadata or approved private frame metadata to AWS API",
        },
        "project": project,
        "workers": workers,
        "cost": cost,
        "codex": codex,
        "ports": ports,
        "git_status": run(["git", "status", "--short", "--branch"], timeout=2.0),
        "processes": processes,
        "isolation_warnings": isolation_warnings(),
        "latest_processor_log_tail": newest_log_tail(),
    }


def badge(value: str) -> str:
    color = {
        "running": "#0a7f35",
        "working": "#0a7f35",
        "open": "#0a7f35",
        "stopped": "#777",
        "idle": "#777",
        "closed": "#777",
        "unknown": "#b36b00",
        "blocked": "#b00020",
        "offline": "#b00020",
        "failed": "#b00020",
    }.get(str(value), "#444")
    return f'<span style="background:{color};color:white;padding:2px 7px;border-radius:999px;font-size:12px">{html.escape(str(value))}</span>'


def list_items(items: Any) -> str:
    if not items:
        return "<li>없음</li>"
    if not isinstance(items, list):
        items = [items]
    return "".join(f"<li>{html.escape(str(x))}</li>" for x in items)


def render_html(data: dict[str, Any]) -> bytes:
    project = data.get("project", {})
    workers = data.get("workers", {})
    cost = data.get("cost", {})
    codex = data.get("codex", {})
    runtime_mode = data.get("runtime_mode", {})
    isolation = data.get("isolation_warnings") or []
    worker_rows = "".join(
        f"<tr><td>{html.escape(name)}</td><td>{badge(info.get('state','unknown'))}</td><td>{html.escape(str(info.get('task')))}</td><td>{html.escape(str(info.get('last_heartbeat')))}</td></tr>"
        for name, info in workers.items()
    ) or "<tr><td colspan=4>작업자 상태 없음</td></tr>"
    cost_rows = "".join(
        f"<tr><td>{html.escape(name)}</td><td>{badge(info.get('state','unknown'))}</td><td>{html.escape(str(info.get('estimated_cost')))}</td><td>{html.escape(str(info.get('last_checked')))}</td></tr>"
        for name, info in cost.items()
    ) or "<tr><td colspan=4>비용 상태 없음</td></tr>"
    port_rows = "".join(f"<tr><td>{p}</td><td>{badge(s)}</td></tr>" for p, s in data.get("ports", {}).items())
    log = "\n".join(data.get("latest_processor_log_tail", [])) or "로그 없음"
    html_text = f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{PROJECT_NAME} 작업 현황</title>
<meta http-equiv="refresh" content="15">
<style>
body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;margin:24px;background:#f6f7f9;color:#111}}
.card{{background:white;border-radius:14px;padding:18px;margin:14px 0;box-shadow:0 1px 8px #0001}}
table{{border-collapse:collapse;width:100%;background:white}}th,td{{border-bottom:1px solid #eee;padding:8px;text-align:left;vertical-align:top}}
pre{{background:#111;color:#eee;padding:12px;border-radius:10px;overflow:auto}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px}}
.small{{color:#666;font-size:13px}}
</style></head><body>
<h1>{PROJECT_NAME} 작업 현황 대시보드</h1>
<p class="small">자동 새로고침: 15초 / 생성시각 UTC: {html.escape(str(data.get('generated_at')))}</p>
<div class="card"><h2>프로젝트 격리 상태</h2><p>이 화면은 <b>{PROJECT_NAME}</b>의 `runtime/*.json`과 현재 하네스 프로세스만 표시합니다.</p><ul>{list_items(isolation) if isolation else '<li>기존 ABC_PROJECT 프로세스 영향 없음</li>'}</ul></div>
<div class="card"><h2>AWS CPU 실행 모드</h2><p>App: <code>{html.escape(str(runtime_mode.get('app_server')))}</code></p><p>Status: <code>{html.escape(str(runtime_mode.get('status_dashboard')))}</code></p><p>{badge('RDS unused')} {badge('GPU unused')} {badge('no AWS camera hardware')}</p><p class="small">{html.escape(str(runtime_mode.get('camera_ingest')))}</p></div>
<div class="grid">
  <div class="card"><h2>전체 상태</h2><p>{badge(project.get('overall_status','unknown'))}</p><p>진행률: <b>{html.escape(str(project.get('progress_percent','unknown')))}%</b></p><p>단계: {html.escape(str(project.get('phase','unknown')))}</p></div>
  <div class="card"><h2>Codex 사용량</h2><p>5시간 기준: <b>{html.escape(str(codex.get('codex_5h_remaining','unknown')))}</b></p><p>주간 기준: <b>{html.escape(str(codex.get('codex_weekly_remaining','unknown')))}</b></p><p class="small">모르면 unknown으로 표시합니다. 추정값을 지어내지 않습니다.</p></div>
</div>
<div class="card"><h2>최근 3시간 성과</h2><ul>{list_items(project.get('last_3h_achievements'))}</ul></div>
<div class="card"><h2>다음 작업</h2><ul>{list_items(project.get('next_actions'))}</ul></div>
<div class="card"><h2>막힌 점 / 사용자 필요</h2><ul>{list_items(project.get('blockers'))}</ul></div>
<div class="card"><h2>서버별 비용/상태</h2><table><tr><th>서버</th><th>상태</th><th>예상 비용</th><th>확인 시각</th></tr>{cost_rows}</table></div>
<div class="card"><h2>작업자/프로세스 상태</h2><table><tr><th>작업자</th><th>상태</th><th>작업</th><th>heartbeat</th></tr>{worker_rows}</table></div>
<div class="card"><h2>포트 상태</h2><table><tr><th>포트</th><th>상태</th></tr>{port_rows}</table></div>
<div class="card"><h2>프로세스</h2><pre>{html.escape(str(data.get('processes')))}</pre></div>
<div class="card"><h2>Git 상태</h2><pre>{html.escape(str(data.get('git_status')))}</pre></div>
<div class="card"><h2>최근 백그라운드 로그</h2><pre>{html.escape(log)}</pre></div>
</body></html>"""
    return html_text.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/api/status"):
            body = json.dumps(status_snapshot(), ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path in ("/", "/project", "/status"):
            body = render_html(status_snapshot())
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def log_message(self, format: str, *args: Any) -> None:
        LOGS.mkdir(exist_ok=True)
        with (LOGS / "status_dashboard_access.log").open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {self.address_string()} {format % args}\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.getenv("ABC_STATUS_DASHBOARD_PORT", DEFAULT_PORT)))
    args = parser.parse_args()
    LOGS.mkdir(exist_ok=True)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"ABC status dashboard serving on http://{args.host}:{args.port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
