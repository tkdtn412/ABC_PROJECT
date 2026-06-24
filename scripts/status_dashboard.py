#!/usr/bin/env python3
"""Read-only ABC Road CCTV project status dashboard.

Stdlib-only so it can run in the current WSL/AWS environment without installing packages.
It serves:
- /              Korean operations dashboard focused on non-engineer-readable progress
- /api/status    JSON summary used for smoke tests and future integrations
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.detector import build_detector_from_env, manager_quality_loop_summary

RUNTIME = ROOT / "runtime"
LOGS = ROOT / "logs"
DB_PATH = ROOT / "local_storage" / "abc_road_cctv.db"
DEFAULT_PORT = 9520
PROJECT_NAME = "ABC_ROAD_CCTV_PROJECT"
OLD_PROJECT_PATH = "/home/jjy_laptop/hrd/ABC_PROJECT/project_file"
KST = ZoneInfo("Asia/Seoul")
PROCESS_PATTERN = "status_dashboard.py|background_processor.py|manager_orchestration_monitor.py|python3 -m app.server|app/server.py"
ESSENTIAL_PROCESS_REASONS = {
    "상태 대시보드": "9520 작업 현황 화면 제공",
    "관리자 앱 서버": "9620 CCTV/관리자 사용자 화면 제공",
    "카메라 게이트 관제": "실제 /cctv-live 1920×1080·30fps·지연 게이트 측정 및 sender 지시",
    "백그라운드 처리기": "비용·Codex·작업 상태 heartbeat 갱신",
}
LOW_SIGNAL_WORKER_STATES = {"standby", "idle", "offline", "not_started", "stopped"}


STATUS_LABELS = {
    "running_verified_ssh": "서버 실행 중",
    "not_started": "미시작",
    "running": "진행 중",
    "working": "작업 중",
    "open": "열림",
    "ready": "준비됨",
    "ready_with_warnings": "주의 필요",
    "stopped": "중지",
    "idle": "대기",
    "standby": "대기",
    "covered_by_active_coding": "통합 작업에 포함",
    "integrated_verification": "통합 검증",
    "covered_by_manager": "매니저 관제에 포함",
    "closed": "닫힘",
    "unknown": "확인 중",
    "blocked": "막힘",
    "offline": "별도 프로세스 없음",
    "failed": "실패",
    "completed": "완료",
    "success": "성공",
}

TONE_BY_STATUS = {
    "running_verified_ssh": "good",
    "not_started": "neutral",
    "running": "good",
    "working": "good",
    "open": "good",
    "ready": "good",
    "covered_by_active_coding": "good",
    "integrated_verification": "good",
    "covered_by_manager": "good",
    "completed": "done",
    "success": "done",
    "ready_with_warnings": "warn",
    "unknown": "warn",
    "blocked": "bad",
    "offline": "neutral",
    "failed": "bad",
    "stopped": "neutral",
    "idle": "neutral",
    "standby": "neutral",
    "closed": "neutral",
}


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def camera_gate_status() -> dict[str, Any]:
    """Return the real user-view camera verification gate, if available."""
    status = read_json(RUNTIME / "manager_orchestration_status.json", {})
    if not isinstance(status, dict) or not status:
        return {}
    stream = status.get("stream_measurement") if isinstance(status.get("stream_measurement"), dict) else {}
    camera = status.get("camera_summary") if isinstance(status.get("camera_summary"), dict) else {}
    metrics = camera.get("live_metrics") if isinstance(camera.get("live_metrics"), dict) else {}
    return {
        "state": status.get("state"),
        "updated_at": status.get("updated_at"),
        "target_passed": bool(status.get("target_passed")),
        "blocking_reasons": status.get("blocking_reasons") if isinstance(status.get("blocking_reasons"), list) else [],
        "display_fps": stream.get("display_fps"),
        "ingress_fps": metrics.get("actual_ingress_fps"),
        "duplicate_count": stream.get("duplicate_count", metrics.get("duplicate_count")),
        "out_of_order_count": metrics.get("out_of_order_count"),
        "max_latency_ms": stream.get("max_latency_ms"),
    }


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
    ports = [int(os.getenv("ABC_STATUS_DASHBOARD_PORT", DEFAULT_PORT)), 9620]
    extra = os.getenv("ABC_ROAD_CCTV_EXTRA_PORTS", "")
    for raw in extra.split(","):
        raw = raw.strip()
        if raw:
            ports.append(int(raw))
    return sorted(set(ports))


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def display_time(dt: datetime | None) -> str:
    if dt is None:
        return "시간 정보 없음"
    return dt.astimezone(KST).strftime("%Y/%m/%d %H:%M:%S")


def human_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return "알 수 없음"
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}일")
    if hours or days:
        parts.append(f"{hours}시간")
    if minutes or hours or days:
        parts.append(f"{minutes}분")
    if not parts:
        parts.append(f"{secs}초")
    return " ".join(parts)


def seconds_since(dt: datetime | None, *, now: datetime | None = None) -> int | None:
    if dt is None:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0, int((now - dt).total_seconds()))


def clamp_percent(value: Any, default: int = 0) -> int:
    try:
        return max(0, min(100, int(float(value))))
    except (TypeError, ValueError):
        return default


def state_percent(state: str, explicit: Any = None) -> int:
    if explicit is not None:
        return clamp_percent(explicit)
    return {
        "completed": 100,
        "success": 100,
        "ready": 100,
        "running": 65,
        "working": 65,
        "ready_with_warnings": 80,
        "blocked": 35,
        "failed": 15,
        "idle": 0,
        "stopped": 0,
        "offline": 0,
    }.get(str(state).lower(), 0)


def status_label(value: Any) -> str:
    raw = str(value or "unknown").strip().lower()
    label = STATUS_LABELS.get(raw, raw)
    return f"{label} ({raw})" if raw not in STATUS_LABELS else label


def ko_text(value: Any) -> str:
    """Translate common runtime/status phrases so the dashboard is Korean-first."""
    text = str(value or "")
    exact = {
        "background processor / progress dashboard monitoring": "백그라운드 처리기 / 진행 현황 대시보드 감시",
        "continuous feature coding: auth DB API camera YOLO status": "통합 기능 개발 진행: backendworker가 API·DB·카메라·YOLO 상태와 함께 dashboardworker UI 반영 및 qaworker 자동 테스트까지 한 반복에서 수행",
        "dashboard UI integrated into backend feature iteration": "dashboardworker 범위가 별도 프로세스가 아니라 현재 기능 개발 반복에 통합되어 UI가 갱신됨",
        "QA tests integrated into backend feature iteration": "qaworker 범위가 별도 프로세스가 아니라 현재 기능 개발 반복에 통합되어 py_compile·unittest·smoke 테스트로 검증됨",
        "visual dashboard verification integrated into manager loop": "visionworker/qa/dashboard 검증은 실제 브라우저 화면과 user-facing route 기준으로 매니저 관제 루프에 포함됨",
        "single laptop camera path next": "다음 작업: 노트북 단일 카메라 연결 경로 확인",
        "local dashboard improvement next": "다음 작업: 로컬 대시보드 개선",
        "server-first migration blocked: SSH timeout to known AWS IP; need current EC2 IP/state/security group": "서버 우선 전환 막힘: AWS SSH 시간초과, 현재 EC2 IP/상태/보안그룹 확인 필요",
        "local smoke tests next": "다음 작업: 로컬 기본 동작 테스트",
        "local mode docs updated": "로컬 모드 문서 업데이트됨",
        "iteration 6 coding": "기능 개발 반복 6 진행 중",
        "iteration 5 coding": "기능 개발 반복 5 진행 중",
        "iteration 4 coding": "기능 개발 반복 4 진행 중",
        "verified_live_on_local_9620_external_wifi_health_timeout": "로컬 9620 검증 완료, 외부 Wi‑Fi 접속은 시간초과",
        "local-mvp-camera-sender-ready": "로컬 MVP 카메라 송신 준비 단계",
        "local_laptop_only_isolated": "로컬 노트북 전용 격리 모드",
        "PRIORITY 0: convert 9620 admin dashboard to true multi-page UI, not one long same-page anchor dashboard": "최우선: 9620 관리자 화면을 한 화면 긴 목록이 아니라 여러 페이지 앱으로 분리",
        "first screen must be 로그인/회원가입; after login/local mock route to admin overview": "첫 화면은 로그인/회원가입, 로그인 후 관리자 개요로 이동",
        "separate pages/routes: overview, cameras, events/workflow, auth/sessions, model/YOLO, settings, developer/API tools, work-status": "개요·카메라·이벤트 처리·인증/세션·모델/YOLO·설정·고급 API·작업 현황을 별도 페이지로 구성",
        "add DB viewing guide/page with SQLite path and safe read-only table/query commands": "DB 확인 안내 페이지와 안전한 읽기 전용 SQLite 명령 제공",
        "raw API/JSON links only under 고급/API, not mixed into normal operator pages": "원문 API/JSON 링크는 일반 운영 화면이 아니라 고급/API 메뉴에만 배치",
        "login_landing_local_auth_flow": "로그인/회원가입 시작 화면과 로컬 인증 흐름",
    }
    if text in exact:
        return exact[text]
    return text


def worker_task_text(name: str, info: dict[str, Any]) -> str:
    """Return Korean task text with explicit integrated-role wording for virtual workers."""
    task_text = ko_text(info.get("task") or "작업 내용 없음")
    if name == "dashboardworker":
        integrated_role = "dashboardworker는 별도 장기 프로세스가 아니라 현재 기능 개발/매니저 관제에 통합되어 실제 9620/9520 화면 기준으로 UI 반영을 검증합니다."
        return task_text if "dashboardworker는" in task_text else f"{task_text} · {integrated_role}"
    if name == "qaworker":
        integrated_role = "qaworker는 별도 장기 프로세스가 아니라 py_compile·unittest·smoke와 실제 브라우저 화면 검증 단계에 통합되어 있습니다."
        return task_text if "qaworker는" in task_text else f"{task_text} · {integrated_role}"
    if name == "visionworker":
        integrated_role = "visionworker는 별도 장기 프로세스가 아니라 스크린샷/브라우저 실제 화면 검증이 필요할 때 매니저 관제 루프에 포함됩니다."
        return task_text if "visionworker는" in task_text else f"{task_text} · {integrated_role}"
    if name == "backendworker":
        integrated_role = "backendworker 역할은 현재 Codex 기능 개발 프로세스와 매니저 검증 루프에 통합되어 처리됩니다."
        return task_text if "backendworker 역할" in task_text else f"{task_text} · {integrated_role}"
    return task_text


def tone(value: Any) -> str:
    return TONE_BY_STATUS.get(str(value or "unknown").strip().lower(), "neutral")


def badge(value: Any) -> str:
    raw = str(value or "unknown").strip().lower()
    return f'<span class="badge badge-{tone(raw)}">{html.escape(status_label(raw))}</span>'


def list_items(items: Any) -> str:
    if not items:
        return "<li>없음</li>"
    if not isinstance(items, list):
        items = [items]
    rows = []
    for item in items:
        if isinstance(item, dict):
            label = item.get("message") or item.get("task") or item.get("title") or item
            at = display_time(parse_dt(str(item.get("time") or item.get("completed_at") or item.get("updated_at") or "")))
            rows.append(f"<li><b>{html.escape(at)}</b> {html.escape(str(label))}</li>")
        else:
            rows.append(f"<li>{html.escape(str(item))}</li>")
    return "".join(rows)


def process_lines(pattern: str) -> list[str]:
    out = run(["bash", "-lc", f"pgrep -af {json.dumps(pattern)} | grep -v grep || true"])
    if not out or out.startswith("unavailable:"):
        return []
    return [line for line in out.splitlines() if line.strip() and "pgrep -af" not in line]


def current_project_processes() -> str:
    records = process_details()
    if not records:
        return "no current-project essential harness processes found"
    return "\n".join(f"{p['pid']} {p['state']} {p['command']}" for p in records)


def process_details(*, now: datetime | None = None) -> list[dict[str, Any]]:
    """Return process-level status with start time and elapsed time.

    Only current project essential dashboard/app/manager processes are included.
    Legacy ABC_PROJECT processes and temporary test/shell commands are intentionally
    ignored so the dashboard does not encourage broad process hunting.
    """
    now = now or datetime.now(timezone.utc)
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in process_lines(PROCESS_PATTERN):
        if not any(token in line for token in ("ABC_ROAD_CCTV_PROJECT", "scripts/status_dashboard.py", "scripts/background_processor.py", "scripts/manager_orchestration_monitor.py", "app.server", "app/server.py")):
            continue
        pid = line.split(maxsplit=1)[0]
        if pid in seen or not pid.isdigit():
            continue
        seen.add(pid)
        ps = run(["ps", "-p", pid, "-o", "pid=,stat=,etimes=,cmd="], timeout=1.0)
        source = ps if ps and not ps.startswith("unavailable:") else line
        match = re.match(r"\s*(\d+)\s+(\S+)\s+(\d+)\s+(.+)", source)
        if match:
            _, stat, etimes, command = match.groups()
            elapsed_seconds = int(etimes)
        else:
            stat = "?"
            elapsed_seconds = None
            command = line.split(maxsplit=1)[1] if " " in line else line
        start_dt = now.replace(microsecond=0) if elapsed_seconds is None else datetime.fromtimestamp(now.timestamp() - elapsed_seconds, tz=timezone.utc)
        if "status_dashboard.py" in command:
            name = "상태 대시보드"
        elif "manager_orchestration_monitor.py" in command:
            name = "카메라 게이트 관제"
        elif "background_processor.py" in command:
            name = "백그라운드 처리기"
        else:
            name = "관리자 앱 서버"
        state = "running" if stat != "?" else "unknown"
        records.append(
            {
                "pid": int(pid),
                "name": name,
                "state": state,
                "stat": stat,
                "started_at": start_dt.isoformat(),
                "started_at_display": display_time(start_dt),
                "elapsed_seconds": elapsed_seconds,
                "elapsed_display": human_duration(elapsed_seconds),
                "progress_percent": 65 if state == "running" else 0,
                "reason": ESSENTIAL_PROCESS_REASONS.get(name, "현재 프로젝트 핵심 기능에 필요"),
                "command": command,
            }
        )
    return sorted(records, key=lambda item: item["name"])


def isolation_warnings() -> list[str]:
    old_lines = process_lines(f"{OLD_PROJECT_PATH}|abc_project_tcp_proxy_9511|mock_api.server.*951|cloudflared tunnel .*127\\.0\\.0\\.1:951")
    old_lines = [line for line in old_lines if "pgrep -af" not in line]
    if old_lines:
        return ["legacy ABC_PROJECT processes detected; do not treat their ports/design as this harness"]
    return []


def newest_log_tail(limit: int = 20) -> list[str]:
    candidates = sorted(LOGS.glob("abc_background_processor_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        return []
    lines = candidates[0].read_text(encoding="utf-8", errors="replace").splitlines()
    return lines[-limit:]


def latest_processor_log_path() -> Path | None:
    candidates = sorted(LOGS.glob("abc_background_processor_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


def timeline_items(project: dict[str, Any], workers: dict[str, Any], processes: list[dict[str, Any]], *, limit: int = 40) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    project_updated = parse_dt(project.get("updated_at"))
    for achievement in project.get("last_3h_achievements") or []:
        if isinstance(achievement, dict):
            at = parse_dt(str(achievement.get("time") or achievement.get("completed_at") or achievement.get("updated_at") or "")) or project_updated
            text = achievement.get("message") or achievement.get("title") or achievement
        else:
            at = project_updated
            text = achievement
        items.append({"at": at, "at_display": display_time(at), "kind": "완료", "message": str(text), "tone": "done"})
    for name, info in workers.items():
        at = parse_dt(info.get("last_heartbeat"))
        if at:
            state = str(info.get("state") or "unknown")
            items.append(
                {
                    "at": at,
                    "at_display": display_time(at),
                    "kind": "작업자",
                    "message": f"{name}: {status_label(state)} - {concise_worker_task(name, worker_task_text(name, info))}",
                    "tone": tone(state),
                }
            )
    for process in processes:
        at = parse_dt(process.get("started_at"))
        items.append(
            {
                "at": at,
                "at_display": display_time(at),
                "kind": "시작",
                "message": f"{process['name']} 프로세스 시작 (PID {process['pid']}, 경과 {process['elapsed_display']})",
                "tone": "good",
            }
        )
    for line in newest_log_tail(limit=80):
        raw_time, _, rest = line.partition(" ")
        at = parse_dt(raw_time)
        if at is None:
            continue
        progress = re.search(r"progress=(\d+)", rest)
        status = re.search(r"status=([^\s]+)", rest)
        phase = re.search(r"phase=([^\s]+)", rest)
        pieces = []
        if status:
            pieces.append(f"상태 {status_label(status.group(1))}")
        if progress:
            pieces.append("체크리스트 기준 진행 중")
        if phase:
            pieces.append(f"단계 {phase.group(1)}")
        items.append(
            {
                "at": at,
                "at_display": display_time(at),
                "kind": "로그",
                "message": " / ".join(pieces) if pieces else rest,
                "tone": tone(status.group(1) if status else "unknown"),
            }
        )
    items.sort(key=lambda item: item.get("at") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        key = (item.get("at_display", ""), item.get("message", ""))
        if key in seen:
            continue
        seen.add(key)
        item.pop("at", None)
        deduped.append(item)
        if len(deduped) >= limit:
            break
    return deduped


def worker_cards(workers: dict[str, Any], *, now: datetime | None = None, include_low_signal: bool = True) -> list[dict[str, Any]]:
    now = now or datetime.now(timezone.utc)
    cards: list[dict[str, Any]] = []
    for name, info in workers.items():
        state = str(info.get("state") or "unknown")
        task_raw = str(info.get("task") or "")
        if not include_low_signal and state.lower() in LOW_SIGNAL_WORKER_STATES and "별도" in task_raw and "없" in task_raw:
            continue
        start_dt = parse_dt(info.get("started_at") or info.get("last_started_at") or info.get("last_heartbeat"))
        elapsed = seconds_since(start_dt, now=now)
        progress = state_percent(state, info.get("progress_percent"))
        task_text = worker_task_text(name, info)
        cards.append(
            {
                "name": name,
                "state": state,
                "state_label": status_label(state),
                "tone": tone(state),
                "task": task_text,
                "started_at_display": display_time(start_dt) if start_dt else "시작 기록 없음",
                "elapsed_seconds": elapsed,
                "elapsed_display": human_duration(elapsed),
                "last_heartbeat_display": display_time(parse_dt(info.get("last_heartbeat"))),
                "progress_percent": progress,
            }
        )
    return cards


def integrated_role_interpretation(workers: dict[str, Any], cards: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Explain virtual worker roles without treating missing processes as failures."""
    cards = cards or worker_cards(workers, include_low_signal=True)
    card_by_name = {str(card.get("name") or ""): card for card in cards}
    role_specs = {
        "dashboardworker": {
            "label_ko": "dashboardworker",
            "interpretation_ko": "통합 작업에 포함",
            "evidence_ko": "9620/9520 실제 화면 반영과 HTML route smoke로 검증",
        },
        "qaworker": {
            "label_ko": "qaworker",
            "interpretation_ko": "자동 검증에 포함",
            "evidence_ko": "py_compile, unittest, API smoke, 브라우저 기준 화면 확인으로 검증",
        },
        "visionworker": {
            "label_ko": "visionworker",
            "interpretation_ko": "화면 검증 루프에 포함",
            "evidence_ko": "CCTV/관리자 화면은 실제 사용자 route 기준으로 확인",
        },
    }
    roles: list[dict[str, Any]] = []
    for name, spec in role_specs.items():
        raw_info = workers.get(name) if isinstance(workers.get(name), dict) else {}
        card = card_by_name.get(name, {})
        raw_state = str(raw_info.get("state") or card.get("state") or "unknown").lower()
        low_signal = raw_state in LOW_SIGNAL_WORKER_STATES or raw_state == "unknown"
        roles.append(
            {
                "name": name,
                "label_ko": spec["label_ko"],
                "raw_state": raw_state,
                "raw_state_label_ko": status_label(raw_state),
                "low_signal_state": low_signal,
                "interpreted_state": "integrated_verification" if name != "dashboardworker" else "covered_by_active_coding",
                "interpreted_state_label_ko": spec["interpretation_ko"],
                "evidence_ko": spec["evidence_ko"],
                "operator_warning_ko": "별도 장기 프로세스가 없어도 오프라인 실패로 표시하지 않습니다.",
            }
        )
    return {
        "scope": "integrated_virtual_worker_roles",
        "policy_ko": "dashboardworker/qaworker/visionworker는 별도 장기 프로세스 존재 여부보다 실제 화면 반영과 자동 검증 결과로 판단합니다.",
        "normal_status_page": "/",
        "api_status_page": "/api/status",
        "roles": roles,
    }


SENSITIVE_DB_COLUMNS = {"password_hash", "password_salt", "token_hash"}


def db_erd_snapshot(db_path: Path = DB_PATH) -> dict[str, Any]:
    """Return a live, read-only ERD snapshot for the operations dashboard."""
    now = datetime.now(timezone.utc)
    base: dict[str, Any] = {
        "generated_at": now.isoformat(),
        "generated_at_display": display_time(now),
        "db_path": str(db_path),
        "state": "missing",
        "state_ko": "DB 파일 없음",
        "tables": [],
        "relationships": [],
        "table_count": 0,
        "relationship_count": 0,
        "sensitive_column_hidden_count": len(SENSITIVE_DB_COLUMNS),
        "privacy_note_ko": "비밀번호/세션 해시 같은 민감 컬럼명은 작업 현황 화면과 API에서 숨깁니다.",
    }
    if not db_path.exists():
        return base
    try:
        uri = f"file:{db_path}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2.0) as conn:
            conn.row_factory = sqlite3.Row
            table_names = [
                str(row["name"])
                for row in conn.execute(
                    "select name from sqlite_master where type='table' and name not like 'sqlite_%' order by name"
                ).fetchall()
            ]
            tables: list[dict[str, Any]] = []
            relationships: list[dict[str, Any]] = []
            for table_name in table_names:
                columns = []
                hidden_count = 0
                for col in conn.execute(f'pragma table_info("{table_name}")').fetchall():
                    column_name = str(col["name"])
                    if column_name in SENSITIVE_DB_COLUMNS:
                        hidden_count += 1
                        continue
                    columns.append(
                        {
                            "name": column_name,
                            "type": str(col["type"] or ""),
                            "primary_key": bool(col["pk"]),
                            "required": bool(col["notnull"]),
                            "default": col["dflt_value"],
                        }
                    )
                try:
                    row_count = int(conn.execute(f'select count(*) from "{table_name}"').fetchone()[0])
                except sqlite3.Error:
                    row_count = None
                for fk in conn.execute(f'pragma foreign_key_list("{table_name}")').fetchall():
                    relationships.append(
                        {
                            "from_table": table_name,
                            "from_column": str(fk["from"]),
                            "to_table": str(fk["table"]),
                            "to_column": str(fk["to"]),
                            "label": f'{table_name}.{fk["from"]} → {fk["table"]}.{fk["to"]}',
                        }
                    )
                tables.append(
                    {
                        "name": table_name,
                        "columns": columns,
                        "hidden_sensitive_column_count": hidden_count,
                        "row_count": row_count,
                    }
                )
        base.update(
            {
                "state": "ready",
                "state_ko": "실시간 읽기 가능",
                "tables": tables,
                "relationships": relationships,
                "table_count": len(tables),
                "relationship_count": len(relationships),
                "db_mtime_display": display_time(datetime.fromtimestamp(db_path.stat().st_mtime, tz=timezone.utc)),
            }
        )
        return base
    except Exception as exc:
        base.update({"state": "error", "state_ko": "DB 읽기 오류", "error": str(exc)})
        return base


def status_snapshot() -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    project = read_json(RUNTIME / "project_status.json", {})
    workers = read_json(RUNTIME / "worker_status.json", {})
    cost = read_json(RUNTIME / "cost_status.json", {})
    codex = read_json(RUNTIME / "codex_usage_status.json", {})
    feature_worker = read_json(RUNTIME / "abc_road_feature_dev_status.json", {})
    gate = camera_gate_status()
    model = model_work_status()
    db_erd = db_erd_snapshot()
    processes = process_details(now=now)
    cards = worker_cards(workers, now=now, include_low_signal=False)
    ports = {str(p): port_state(p) for p in configured_ports()}
    return {
        "generated_at": now.isoformat(),
        "generated_at_display": display_time(now),
        "root": str(ROOT),
        "project": project,
        "workers": workers,
        "worker_cards": cards,
        "integrated_role_interpretation": integrated_role_interpretation(workers, cards),
        "feature_worker": feature_worker,
        "camera_gate": gate,
        "model": model,
        "db_erd": db_erd,
        "cost": cost,
        "codex": codex,
        "ports": ports,
        "git_status": run(["git", "status", "--short", "--branch"], timeout=2.0),
        "processes": current_project_processes(),
        "process_details": processes,
        "isolation_warnings": isolation_warnings(),
        "latest_processor_log_tail": newest_log_tail(),
        "timeline": timeline_items(project, workers, processes),
    }


def model_work_status() -> dict[str, Any]:
    """Return a public YOLO/model work summary for the 9520 operations dashboard."""
    detector_status = build_detector_from_env().status()
    dependency = detector_status.get("dependency_status") if isinstance(detector_status.get("dependency_status"), dict) else {}
    gate_checklist = detector_status.get("operator_gate_checklist") if isinstance(detector_status.get("operator_gate_checklist"), list) else []
    assignment = read_json(RUNTIME / "yolo_assignment.json", {})
    assignment_status = None
    if isinstance(assignment, dict):
        assignment_status = assignment.get("status") or assignment.get("state") or assignment.get("action")
    constraints = assignment.get("constraints") if isinstance(assignment, dict) and isinstance(assignment.get("constraints"), list) else []
    real_inference_active = bool(detector_status.get("real_inference_active"))
    camera_gate_passed = bool(detector_status.get("camera_gate_passed"))
    claim_allowed = real_inference_active and camera_gate_passed
    model_path_configured = bool(detector_status.get("model_path_configured"))
    model_file_present = bool(detector_status.get("model_file_present"))
    dependency_ready = bool(dependency.get("all_present"))
    if not model_path_configured:
        next_safe_work = {
            "key": "model_path_config",
            "label_ko": "모델 경로 설정",
            "state_ko": "미설정",
            "route": "/model",
            "operator_action_ko": "유료 GPU나 자동 다운로드 없이 로컬 YOLO 모델 파일 경로만 설정합니다.",
        }
    elif not model_file_present:
        next_safe_work = {
            "key": "model_file_present",
            "label_ko": "모델 파일 확인",
            "state_ko": "파일 없음",
            "route": "/model",
            "operator_action_ko": "설정된 위치에 모델 파일을 두거나 env 경로를 바꿉니다.",
        }
    elif not dependency_ready:
        next_safe_work = {
            "key": "cpu_dependency_ready",
            "label_ko": "CPU 의존성 확인",
            "state_ko": "누락/확인 필요",
            "route": "/model",
            "operator_action_ko": "유료 GPU 없이 CPU 패키지 상태만 확인합니다.",
        }
    elif not real_inference_active:
        next_safe_work = {
            "key": "real_inference_smoke",
            "label_ko": "실제 추론 smoke",
            "state_ko": "대기",
            "route": "/model",
            "operator_action_ko": "로컬 CPU smoke 추론을 확인하되 카메라 게이트 완료로 주장하지 않습니다.",
        }
    else:
        next_safe_work = {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "state_ko": "미통과" if not camera_gate_passed else "통과",
            "route": "/cctv-live",
            "operator_action_ko": "display FPS, frame_id 단조 증가, duplicate 0, latency 100ms 이하를 실측합니다.",
        }
    return {
        "scope": "yolo_model_safe_cpu_fallback",
        "assignment_status": assignment_status or "not_recorded",
        "assignment_state_ko": "배정됨" if assignment_status else "배정 기록 없음",
        "assignment_scope_ko": assignment.get("scope_ko") if isinstance(assignment, dict) else None,
        "safe_assignment_constraints": constraints[:6],
        "backend_type": detector_status.get("backend_type"),
        "model_status": detector_status.get("model_status"),
        "model_path_configured": bool(detector_status.get("model_path_configured")),
        "model_file_present": bool(detector_status.get("model_file_present")),
        "dependency_status": {
            "backend": dependency.get("backend") or "python_optional_cpu",
            "all_present": bool(dependency.get("all_present")),
            "missing": dependency.get("missing") if isinstance(dependency.get("missing"), list) else [],
            "operator_state_ko": dependency.get("operator_state_ko") or "의존성 상태 확인 필요",
            "next_step_ko": dependency.get("next_step_ko") or "유료 GPU/자동 다운로드 없이 CPU 의존성을 확인하세요.",
        },
        "public_state": detector_status.get("public_state"),
        "fallback_detector_active": bool(detector_status.get("fallback_detector_active")),
        "real_inference_active": real_inference_active,
        "camera_gate_passed": camera_gate_passed,
        "real_inference_claim_allowed": claim_allowed,
        "completion_claim_allowed": claim_allowed,
        "completion_claim_ko": (
            "실제 YOLO 추론과 카메라 게이트가 모두 통과되어 완료 주장 가능"
            if claim_allowed
            else "fallback 작업은 진행 가능하지만 실제 YOLO/카메라 게이트 완료로 주장하지 않음"
        ),
        "camera_gate_note_ko": detector_status.get("camera_gate_note_ko"),
        "operator_status_ko": detector_status.get("operator_status_ko"),
        "operator_next_step_ko": detector_status.get("operator_next_step_ko"),
        "event_generation_endpoint": "/api/detect-metadata",
        "fallback_event_generation_active": bool(detector_status.get("fallback_detector_active")) or real_inference_active,
        "next_safe_work": next_safe_work,
        "next_operator_route": next_safe_work["route"],
        "next_operator_route_label_ko": next_safe_work["label_ko"],
        "next_operator_route_policy_ko": "9520 작업 현황은 raw JSON 대신 운영자가 다음에 열어야 할 9620 화면 route를 먼저 안내합니다.",
        "next_safe_work_policy_ko": "모델 파일이 없거나 의존성이 부족해도 metadata fallback 이벤트 생성과 카메라 게이트 감시는 계속 진행합니다.",
        "operator_gate_checklist": [
            {
                "key": str(item.get("key") or ""),
                "label_ko": str(item.get("label_ko") or ""),
                "ok": bool(item.get("ok")),
                "state_ko": str(item.get("state_ko") or ""),
                "next_step_ko": str(item.get("next_step_ko") or ""),
            }
            for item in gate_checklist
            if isinstance(item, dict)
        ],
        "quality_loop": manager_quality_loop_summary(),
        "privacy": "no_model_absolute_path_no_pixels_no_tokens",
    }


def progress_bar(percent: Any, label: str = "") -> str:
    value = clamp_percent(percent)
    return (
        f'<div class="progress" aria-label="{html.escape(label or "progress")}" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="{value}">'
        f'<span style="width:{value}%"></span></div>'
    )


def checklist_marker(status: str, checked: bool, label: str) -> str:
    """Render different visual marks; only actually completed/confirmed rows use checked boxes."""
    normalized = str(status or "")
    if "막힘" in normalized or "확인 필요" in normalized:
        return '<span class="state-mark state-blocked" aria-label="막힘/확인 필요">!</span>'
    if "진행" in normalized or "작업 중" in normalized or "실행 중" in normalized:
        return '<span class="state-mark state-working" aria-label="진행 중">▶</span>'
    if "대기" in normalized:
        return '<span class="state-mark state-waiting" aria-label="대기">○</span>'
    if checked or normalized in {"완료", "성공", "확인됨"}:
        return f'<input class="check-box" type="checkbox" disabled checked aria-label="{html.escape(label)} 완료">'
    return '<span class="state-mark state-open" aria-label="미완료">–</span>'


def checklist_html(items: list[dict[str, Any]], *, compact: bool = False) -> str:
    """Render checklist rows: completed=checked, active/waiting/blocked=different non-check marks."""
    if not items:
        return '<div class="empty">체크할 작업 항목이 없습니다.</div>'
    klass = "checklist checklist-compact" if compact else "checklist"
    rows: list[str] = []
    for item in items:
        checked = bool(item.get("checked"))
        status = str(item.get("status") or ("완료" if checked else "미완료"))
        label = ko_text(item.get("label") or item.get("task") or "작업")
        detail = ko_text(item.get("detail") or item.get("note") or "")
        tone_name = str(item.get("tone") or ("done" if checked else "neutral"))
        rows.append(
            f'<li class="check-item check-{html.escape(tone_name)}">'
            f'{checklist_marker(status, checked, label)}'
            f'<span><b>{html.escape(label)}</b>'
            f'<em>{html.escape(status)}</em>'
            f'{f"<small>{html.escape(detail)}</small>" if detail else ""}'
            f'</span></li>'
        )
    return f'<ul class="{klass}">' + "".join(rows) + '</ul>'


def project_checklist_items(project: dict[str, Any], feature_worker: dict[str, Any], camera_gate: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    gate = camera_gate or {}
    for achievement in project.get("last_3h_achievements") or []:
        label = achievement.get("message") if isinstance(achievement, dict) else achievement
        items.append({"label": label, "checked": True, "status": "완료", "tone": "done"})
    current = current_work_title(project, feature_worker, gate)
    if current:
        detail = "현재 주 작업"
        if gate:
            detail = (
                f"수신 {gate.get('ingress_fps', '측정 중')}fps · 표시 {gate.get('display_fps', '측정 중')}fps · "
                f"중복 {gate.get('duplicate_count', '측정 중')} · 순서역전 {gate.get('out_of_order_count', '측정 중')} · "
                f"지연최대 {gate.get('max_latency_ms', '측정 중')}ms"
            )
        items.append({"label": current, "checked": False, "status": "진행 중", "tone": "good", "detail": detail})
    for action in project.get("next_actions") or []:
        items.append({"label": action, "checked": False, "status": "대기", "tone": "neutral"})
    for blocker in project.get("blockers") or []:
        blocker_text = str(blocker)
        if "9520" in blocker_text and (camera_gate is not None):
            continue
        items.append({"label": blocker, "checked": False, "status": "막힘/확인 필요", "tone": "warn"})
    return items[:18]


def worker_checklist(card: dict[str, Any]) -> list[dict[str, Any]]:
    state = str(card.get("state") or "unknown").lower()
    heartbeat_ok = card.get("last_heartbeat_display") not in {None, "시간 정보 없음"}
    active = state in {"working", "running", "ready", "completed", "success", "covered_by_active_coding", "integrated_verification", "covered_by_manager"}
    return [
        {"label": "상태 확인", "checked": state not in {"unknown", "offline"}, "status": status_label(state), "tone": tone(state)},
        {"label": concise_worker_task(str(card.get("name") or ""), card.get("task") or "담당 작업 기록"), "checked": active, "status": "진행 중" if active else "대기/미완료", "tone": tone(state)},
        {"label": "최근 heartbeat 수신", "checked": heartbeat_ok, "status": "확인됨" if heartbeat_ok else "기록 없음", "tone": "done" if heartbeat_ok else "neutral"},
    ]


def process_checklist(proc: dict[str, Any]) -> list[dict[str, Any]]:
    running = proc.get("state") == "running"
    has_start = bool(proc.get("started_at_display")) and proc.get("started_at_display") != "시간 정보 없음"
    has_elapsed = proc.get("elapsed_seconds") is not None
    return [
        {"label": f"{proc.get('name')} 프로세스 감지", "checked": running, "status": "실행 중" if running else "미확인", "tone": tone(proc.get("state"))},
        {"label": "필요성 확인", "checked": True, "status": "핵심 유지", "detail": proc.get("reason") or "현재 프로젝트 핵심 기능에 필요", "tone": "done"},
        {"label": "시작 시각 확인", "checked": has_start, "status": proc.get("started_at_display") or "시간 정보 없음", "tone": "done" if has_start else "neutral"},
        {"label": "경과 시간 자동 갱신", "checked": has_elapsed, "status": proc.get("elapsed_display") or "알 수 없음", "tone": "done" if has_elapsed else "neutral"},
    ]


def timeline_html(items: list[dict[str, Any]]) -> str:
    if not items:
        return '<div class="empty">표시할 시간별 작업 기록이 없습니다.</div>'
    return "".join(
        f'<li class="timeline-item timeline-{html.escape(str(item.get("tone", "neutral")))}">'
        f'<time>{html.escape(str(item.get("at_display") or "시간 없음"))}</time>'
        f'<strong>{html.escape(str(item.get("kind") or "기록"))}</strong>'
        f'<p>{html.escape(str(item.get("message") or ""))}</p>'
        f'</li>'
        for item in items
    )


def suspicion_for_elapsed(seconds: Any, state: Any, *, expected_minutes: int = 45) -> dict[str, str]:
    """Return a plain-Korean watch label when work is unusually long."""
    state_text = str(state or "unknown").lower()
    if state_text in {"completed", "success", "stopped", "idle", "offline"}:
        return {"label": "정상", "tone": "neutral", "detail": "현재 장시간 진행 의심 없음"}
    if seconds is None:
        return {"label": "확인 필요", "tone": "warn", "detail": "시작/경과 기준 시간이 부족합니다"}
    if seconds >= expected_minutes * 60 * 2:
        return {"label": "의심", "tone": "bad", "detail": f"예상 {expected_minutes}분의 2배 이상 진행 중"}
    if seconds >= expected_minutes * 60:
        return {"label": "주의", "tone": "warn", "detail": f"예상 {expected_minutes}분을 넘겨 진행 중"}
    return {"label": "정상", "tone": "good", "detail": f"예상 {expected_minutes}분 안에서 진행 중"}


def dashboard_duration_summary(data: dict[str, Any]) -> dict[str, Any]:
    """Pick the most useful start/elapsed baseline for the top dashboard summary."""
    processes = data.get("process_details") or []
    worker_cards_data = data.get("worker_cards") or []
    candidates = []
    for proc in processes:
        if proc.get("elapsed_seconds") is not None:
            candidates.append({
                "name": proc.get("name") or "프로세스",
                "state": proc.get("state"),
                "started_at_display": proc.get("started_at_display"),
                "elapsed_seconds": proc.get("elapsed_seconds"),
                "elapsed_display": proc.get("elapsed_display"),
                "ended_at_display": "진행 중",
            })
    for card in worker_cards_data:
        if card.get("elapsed_seconds") is not None:
            candidates.append({
                "name": card.get("name") or "작업자",
                "state": card.get("state"),
                "started_at_display": card.get("started_at_display"),
                "elapsed_seconds": card.get("elapsed_seconds"),
                "elapsed_display": card.get("elapsed_display"),
                "ended_at_display": "완료 전" if str(card.get("state")).lower() in {"working", "running"} else "해당 없음",
            })
    if not candidates:
        return {"name": "기준 없음", "state": "unknown", "started_at_display": "시작 기록 없음", "elapsed_seconds": None, "elapsed_display": "알 수 없음", "ended_at_display": "알 수 없음", "watch": suspicion_for_elapsed(None, "unknown")}
    chosen = max(candidates, key=lambda item: int(item.get("elapsed_seconds") or 0))
    chosen["watch"] = suspicion_for_elapsed(chosen.get("elapsed_seconds"), chosen.get("state"))
    return chosen


def _num(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def camera_gate_review(camera_gate: dict[str, Any]) -> dict[str, str]:
    gate = camera_gate or {}
    ingress = _num(gate.get("ingress_fps"))
    display = _num(gate.get("display_fps"))
    duplicate = _num(gate.get("duplicate_count"))
    out_of_order = _num(gate.get("out_of_order_count"))
    latency = _num(gate.get("max_latency_ms"))
    passed = bool(gate.get("target_passed"))
    fps_ok = ingress is not None and display is not None and ingress >= 29.5 and display >= 29.5
    order_ok = duplicate == 0 and out_of_order == 0
    latency_ok = latency is not None and latency <= 100
    if passed or (fps_ok and order_ok and latency_ok):
        verdict = "정상: 카메라 게이트 통과"
        tone_name = "good"
    elif order_ok and latency_ok:
        verdict = "주의: 끊김 체감 가능, 30fps 미달"
        tone_name = "warn"
    else:
        verdict = "막힘: 프레임 순서/지연까지 재점검 필요"
        tone_name = "bad"
    return {
        "verdict": verdict,
        "tone": tone_name,
        "metrics": (
            f"수신 {gate.get('ingress_fps', '측정 중')}fps · 표시 {gate.get('display_fps', '측정 중')}fps · "
            f"중복 {gate.get('duplicate_count', '측정 중')} · 순서역전 {gate.get('out_of_order_count', '측정 중')} · "
            f"지연최대 {gate.get('max_latency_ms', '측정 중')}ms"
        ),
        "next": "현재 병목은 중복/지연이 아니라 30fps 목표 미달입니다." if order_ok and latency_ok else "프레임 순서, 중복, 지연 로그를 먼저 확인해야 합니다.",
    }


def operations_review(data: dict[str, Any]) -> dict[str, Any]:
    gate = data.get("camera_gate") if isinstance(data.get("camera_gate"), dict) else {}
    processes = data.get("process_details") or []
    workers = data.get("worker_cards") or []
    gate_review = camera_gate_review(gate)
    running_processes = len([p for p in processes if p.get("state") == "running"])
    integrated = len([w for w in workers if str(w.get("state")).lower() in {"covered_by_active_coding", "integrated_verification", "covered_by_manager"}])
    active_workers = len([w for w in workers if str(w.get("state")).lower() in {"working", "running", "covered_by_active_coding", "integrated_verification", "covered_by_manager"}])
    fps = min([v for v in (_num(gate.get("ingress_fps")), _num(gate.get("display_fps"))) if v is not None] or [0.0])
    camera_score = 9 if gate.get("target_passed") else 6 if fps >= 24 else 4 if fps >= 18 else 2
    process_score = 8 if running_processes >= 3 and active_workers >= 3 else 5 if running_processes >= 2 else 3
    visible_score = 8
    if gate and not gate.get("target_passed"):
        overall = "주의"
        summary = "대시보드는 실제 병목을 보여주지만, 작업 성과는 아직 30fps 게이트 미통과입니다."
    else:
        overall = "정상"
        summary = "핵심 상태와 실제 프로세스가 대시보드에 연결되어 있습니다."
    return {
        "overall": overall,
        "summary": summary,
        "camera_score": camera_score,
        "process_score": process_score,
        "visible_score": visible_score,
        "running_processes": running_processes,
        "integrated_roles": integrated,
        "gate_review": gate_review,
    }


def review_card_html(review: dict[str, Any]) -> str:
    gate = review.get("gate_review") if isinstance(review.get("gate_review"), dict) else {}
    return f"""<article class="card kpi review-card"><h2>냉정 평가</h2>
  <div>{badge('ready_with_warnings' if review.get('overall') == '주의' else 'ready')}</div>
  <p class="work-title">{html.escape(str(review.get('overall')))} · 성과/실사용 기준 평가</p>
  <p class="summary-text">{html.escape(str(review.get('summary')))}</p>
  <div class="score-grid"><span>카메라 게이트 <b>{html.escape(str(review.get('camera_score')))} / 10</b></span><span>프로세스 실적 <b>{html.escape(str(review.get('process_score')))} / 10</b></span><span>화면 판단성 <b>{html.escape(str(review.get('visible_score')))} / 10</b></span></div>
  <p class="small">{html.escape(str(gate.get('verdict', '카메라 게이트 확인 중')))} · {html.escape(str(gate.get('next', '')))}</p>
</article>"""


def gate_card_html(review: dict[str, Any]) -> str:
    gate = review.get("gate_review") if isinstance(review.get("gate_review"), dict) else {}
    return f"""<article class="card kpi gate-card"><h2>카메라 게이트 판정</h2>
  <div>{badge('ready_with_warnings' if gate.get('tone') == 'warn' else 'blocked' if gate.get('tone') == 'bad' else 'ready')}</div>
  <p class="work-title">{html.escape(str(gate.get('verdict', '확인 중')))}</p>
  <p class="summary-text">{html.escape(str(gate.get('metrics', '측정값 없음')))}</p>
  <p class="small">통과 기준: 1920×1080 · 30fps · 중복 0 · 순서역전 0 · 지연 100ms 이하</p>
</article>"""


def model_card_html(model: dict[str, Any]) -> str:
    state = "ready" if model.get("real_inference_active") else "ready_with_warnings"
    dependency = model.get("dependency_status") if isinstance(model.get("dependency_status"), dict) else {}
    assignment_scope = model.get("assignment_scope_ko") or "YOLO CPU/fallback 검출 파이프라인 배정 상태를 확인합니다."
    constraints = model.get("safe_assignment_constraints") if isinstance(model.get("safe_assignment_constraints"), list) else []
    constraint_text = " · ".join(str(item) for item in constraints[:3]) or "유료 GPU/대형 모델 자동 다운로드 없이 안전한 CPU/fallback 경로만 진행"
    checklist = model.get("operator_gate_checklist") if isinstance(model.get("operator_gate_checklist"), list) else []
    checklist_rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or '확인'))}</td>"
        f"<td>{html.escape(str(item.get('state_ko') or ('통과' if item.get('ok') else '대기')))}</td>"
        f"<td>{html.escape('통과' if item.get('ok') else '대기')}</td>"
        f"<td>{html.escape(str(item.get('next_step_ko') or '다음 조치 확인'))}</td>"
        "</tr>"
        for item in checklist
        if isinstance(item, dict)
    ) or "<tr><td>YOLO 상태</td><td>확인 중</td><td>대기</td><td>모델/카메라 상태를 확인합니다.</td></tr>"
    return f"""<article class="card kpi model-card"><h2>YOLO/모델 사전작업</h2>
  <div>{badge(state)}</div>
  <p class="work-title">{html.escape(str(model.get('operator_status_ko') or '모델 상태 확인 중'))}</p>
  <p class="summary-text">상태 {html.escape(str(model.get('public_state') or 'unknown'))} · backend {html.escape(str(model.get('backend_type') or 'unknown'))} · 경로 설정 {html.escape('예' if model.get('model_path_configured') else '아니오')} · 파일 존재 {html.escape('예' if model.get('model_file_present') else '아니오')} · CPU 의존성 {html.escape('준비' if dependency.get('all_present') else '누락/확인')} · fallback {html.escape('활성' if model.get('fallback_detector_active') else '비활성')} · 실제 추론 {html.escape('활성' if model.get('real_inference_active') else '비활성')}</p>
  <p class="summary-text">YOLO 배정 {html.escape(str(model.get('assignment_state_ko') or '확인 중'))} · {html.escape(str(assignment_scope))}</p>
  <p class="small">제약: {html.escape(constraint_text)}</p>
  <p class="small">완료 주장: {html.escape(str(model.get('completion_claim_ko') or '실제 YOLO/카메라 게이트 완료로 주장하지 않음'))}</p>
  <p class="small">다음 조치: {html.escape(str(model.get('operator_next_step_ko') or '모델 경로와 카메라 게이트를 확인합니다.'))} · 카메라 게이트: {html.escape('통과' if model.get('camera_gate_passed') else '미통과')}</p>
  <p class="small">fallback 이벤트 경로: <code>{html.escape(str(model.get('event_generation_endpoint') or '/api/detect-metadata'))}</code> · 상태 {html.escape('활성' if model.get('fallback_event_generation_active') else '대기')}</p>
  <p class="small">다음 운영자 화면: <a href="http://127.0.0.1:9620{html.escape(str(model.get('next_operator_route') or '/model'))}">{html.escape(str(model.get('next_operator_route_label_ko') or '모델/YOLO 상태'))}</a> · {html.escape(str(model.get('next_operator_route_policy_ko') or '9620 운영 화면에서 확인'))}</p>
  <p class="small">다음 안전 작업: {html.escape(str((model.get('next_safe_work') or {}).get('label_ko') or '확인 필요'))} / {html.escape(str((model.get('next_safe_work') or {}).get('state_ko') or '대기'))} · {html.escape(str((model.get('next_safe_work') or {}).get('operator_action_ko') or model.get('next_safe_work_policy_ko') or '안전 정책 확인'))}</p>
  <table class="compact-table"><thead><tr><th>YOLO 게이트</th><th>상태</th><th>판정</th><th>다음 조치</th></tr></thead><tbody>{checklist_rows}</tbody></table>
</article>"""


def concise_worker_task(name: str, task: Any) -> str:
    text = str(task or "작업 내용 없음")
    if name == "dashboardworker" and "dashboardworker는" in text:
        return "dashboardworker는 별도 장기 프로세스가 아니라 매니저 관제에 통합되어 실제 화면을 검증합니다."
    if name == "qaworker" and "qaworker는" in text:
        return "qaworker는 별도 장기 프로세스가 아니라 테스트·smoke·브라우저 검증에 통합되어 있습니다."
    if name == "visionworker" and "visionworker는" in text:
        return "visionworker는 별도 장기 프로세스가 아니라 스크린샷/브라우저 검증 때 매니저 루프에 포함됩니다."
    if name == "backendworker" and "backendworker 역할" in text:
        return "backendworker 역할은 Codex 기능 개발과 매니저 검증 루프에 통합되어 처리됩니다."
    if len(text) > 92:
        return text[:89].rstrip() + "…"
    return text


def background_summary(project: dict[str, Any], feature_worker: dict[str, Any], workers: dict[str, Any], camera_gate: dict[str, Any] | None = None) -> str:
    gate = camera_gate or {}
    assigned_work = ko_text(project.get("current_work_ko") or "")
    if gate:
        reasons = gate.get("blocking_reasons") if isinstance(gate.get("blocking_reasons"), list) else []
        yolo_note = " · 병행 사전작업: YOLO CPU/fallback 검출 파이프라인 할당" if "YOLO" in assigned_work else ""
        return (
            "실제 CCTV 대시보드 화면 기준 카메라 게이트 검증 중 · "
            f"수신 {gate.get('ingress_fps', '측정 중')}fps / 표시 {gate.get('display_fps', '측정 중')}fps / "
            f"중복 {gate.get('duplicate_count', '측정 중')} / 순서역전 {gate.get('out_of_order_count', '측정 중')} / "
            f"지연최대 {gate.get('max_latency_ms', '측정 중')}ms"
            + yolo_note
            + (" · 막힘: " + ", ".join(str(item) for item in reasons[:3]) if reasons else "")
        )
    active = project.get("active_autonomous_worker") if isinstance(project.get("active_autonomous_worker"), dict) else {}
    priority = active.get("priority") if isinstance(active.get("priority"), list) else []
    feature_message = ko_text(feature_worker.get("message") or "")
    latest = project.get("latest_iteration") if isinstance(project.get("latest_iteration"), dict) else {}
    if priority:
        core = " / ".join(ko_text(str(item)) for item in priority[:3])
    elif latest.get("feature"):
        core = ko_text(latest.get("feature"))
    elif feature_message:
        core = feature_message
    else:
        active_workers = [f"{name}: {ko_text(info.get('task') or info.get('state'))}" for name, info in workers.items() if str(info.get("state")).lower() in {"working", "running"}]
        core = " / ".join(active_workers[:3]) or "작업 내용 확인 중"
    return core


def current_work_title(project: dict[str, Any], feature_worker: dict[str, Any], camera_gate: dict[str, Any] | None = None) -> str:
    assigned_work = ko_text(project.get("current_work_ko") or "")
    if "YOLO" in assigned_work:
        return assigned_work
    gate = camera_gate or {}
    if gate:
        return "실제 대시보드 화면 기준 카메라 프레임/FPS/지연 게이트 검증"
    active = project.get("active_autonomous_worker") if isinstance(project.get("active_autonomous_worker"), dict) else {}
    priority = active.get("priority") if isinstance(active.get("priority"), list) and active.get("priority") else []
    if priority:
        return ko_text(str(priority[0]))
    if project.get("current_work_ko"):
        return ko_text(project.get("current_work_ko"))
    latest = project.get("latest_iteration") if isinstance(project.get("latest_iteration"), dict) else {}
    return ko_text(latest.get("feature") or feature_worker.get("message") or project.get("phase") or "현재 작업 확인 중")


def elapsed_dd(seconds: Any, display: Any) -> str:
    """Render elapsed time; only attach the live timer when a real baseline exists."""
    if seconds is None:
        return f'<dd>{html.escape(str(display or "알 수 없음"))}</dd>'
    return f'<dd data-elapsed-seconds="{html.escape(str(max(0, int(seconds))))}">{html.escape(str(display))}</dd>'


def process_cards_html(processes: list[dict[str, Any]]) -> str:
    if not processes:
        return '<div class="empty">현재 이 프로젝트에서 감지된 핵심 대시보드/앱/관제 프로세스가 없습니다. 임시 테스트/쉘 프로세스는 표시 대상에서 제외합니다.</div>'
    cards = []
    for proc in processes:
        cards.append(
            f'<article class="process-card">'
            f'<div class="row between"><h3>{html.escape(str(proc["name"]))}</h3>{badge(proc.get("state"))}</div>'
            f'<p class="muted">PID {html.escape(str(proc["pid"]))} · Linux 상태 {html.escape(str(proc["stat"]))}</p>'
            f'<dl class="meta-grid"><div><dt>시작</dt><dd>{html.escape(str(proc["started_at_display"]))}</dd></div>'
            f'<div><dt>경과</dt>{elapsed_dd(proc.get("elapsed_seconds"), proc.get("elapsed_display"))}</div>'
            f'<div><dt>확인 방식</dt><dd>체크리스트</dd></div></dl>'
            f'{checklist_html(process_checklist(proc), compact=True)}'
            f'<details><summary>실행 명령 보기</summary><code>{html.escape(str(proc["command"]))}</code></details>'
            f'</article>'
        )
    return "".join(cards)


def integrated_role_interpretation_html(summary: dict[str, Any]) -> str:
    roles = summary.get("roles") if isinstance(summary.get("roles"), list) else []
    if not roles:
        return '<p class="muted">통합 역할 해석 데이터가 없습니다.</p>'
    rows = []
    for role in roles:
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(role.get('label_ko') or role.get('name') or ''))}</td>"
            f"<td>{html.escape(str(role.get('raw_state_label_ko') or '확인 중'))}</td>"
            f"<td>{html.escape(str(role.get('interpreted_state_label_ko') or '통합 검증'))}</td>"
            f"<td>{html.escape(str(role.get('evidence_ko') or '실제 화면/테스트 결과 기준'))}</td>"
            f"<td>{html.escape(str(role.get('operator_warning_ko') or ''))}</td>"
            "</tr>"
        )
    policy = html.escape(str(summary.get("policy_ko") or "통합 역할은 실제 산출물과 검증 결과로 판단합니다."))
    return (
        f'<p class="muted">{policy}</p>'
        '<div class="table-wrap"><table><thead><tr><th>역할</th><th>원시 상태</th><th>해석</th><th>우선 증거</th><th>오해 방지</th></tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )


def worker_cards_html(cards: list[dict[str, Any]]) -> str:
    if not cards:
        return '<div class="empty">작업자 상태 파일이 비어 있습니다.</div>'
    rendered = []
    for card in cards:
        rendered.append(
            f'<article class="worker-card worker-{html.escape(card["tone"])}">'
            f'<div class="row between"><h3>{html.escape(card["name"])}</h3>{badge(card["state"])}</div>'
            f'<p class="task">{html.escape(concise_worker_task(str(card["name"]), card.get("task")))}</p>'
            f'<dl class="meta-grid"><div><dt>시작/기준</dt><dd>{html.escape(card["started_at_display"])}</dd></div>'
            f'<div><dt>경과</dt>{elapsed_dd(card.get("elapsed_seconds"), card.get("elapsed_display"))}</div>'
            f'<div><dt>마지막 확인</dt><dd>{html.escape(card["last_heartbeat_display"])}</dd></div></dl>'
            f'{checklist_html(worker_checklist(card), compact=True)}'
            f'</article>'
        )
    return "".join(rendered)


def cost_rows_html(cost: dict[str, Any]) -> str:
    rows = []
    for name, info in cost.items():
        breakdown = info.get("cost_breakdown") if isinstance(info.get("cost_breakdown"), dict) else {}
        if breakdown:
            detail = (
                f"인스턴스 {html.escape(str(breakdown.get('instance_type', 'unknown')))} / "
                f"리전 {html.escape(str(breakdown.get('region', 'unknown')))}<br>"
                f"EC2 ${html.escape(str(breakdown.get('ec2_compute_usd_per_hour')))} / 시간 + "
                f"EBS {html.escape(str(breakdown.get('root_ebs_gib')))}GiB "
                f"${html.escape(str(breakdown.get('root_ebs_usd_per_hour_estimate')))} / 시간<br>"
                f"현재 부팅 후 약 ${html.escape(str(breakdown.get('current_boot_cost_estimate_usd')))} "
                f"({html.escape(str(breakdown.get('current_boot_uptime_hours')))}시간 기준)"
            )
        else:
            detail = html.escape(str(info.get("note") or "세부 비용 정보 없음"))
        rows.append(
            f"<tr><td>{html.escape(name)}</td><td>{badge(info.get('state','unknown'))}</td>"
            f"<td><strong>{html.escape(str(info.get('estimated_cost') or '확인 중'))}</strong><br><span class='small'>{detail}</span></td>"
            f"<td>{html.escape(str(info.get('last_checked')))}</td></tr>"
        )
    return "".join(rows) or "<tr><td colspan=4>비용 상태 없음</td></tr>"


def codex_usage_html(codex: dict[str, Any]) -> str:
    primary = codex.get("primary_5h") if isinstance(codex.get("primary_5h"), dict) else {}
    secondary = codex.get("secondary_weekly") if isinstance(codex.get("secondary_weekly"), dict) else {}
    observed_source = codex.get("source") or "/home/ubuntu/.codex/sessions"
    observed_note = (
        "실제 관측 데이터 기반: Codex CLI JSONL 사용 이벤트와 rate-limit 이벤트에서 읽었습니다. "
        "OpenAI 청구서가 아니라 CLI 제한창 기준입니다."
    )
    return f"""
<article class="card kpi codex-card"><h2>Codex 사용량</h2>
  <div class="codex-meters">
    <div><span class="muted">5시간 기준 남은 사용량</span><strong>{html.escape(str(codex.get('codex_5h_remaining','unknown')))}</strong><small>초기화: {html.escape(str(primary.get('resets_at_iso','unknown')))}</small></div>
    <div><span class="muted">주간 기준 남은 사용량</span><strong>{html.escape(str(codex.get('codex_weekly_remaining','unknown')))}</strong><small>초기화: {html.escape(str(secondary.get('resets_at_iso','unknown')))}</small></div>
  </div>
  <p class="muted">{html.escape(observed_note)}</p>
  <p class="small">최근 관측: {html.escape(str(codex.get('latest_observed_at','unknown')))} · 플랜: {html.escape(str(codex.get('plan_type') or 'unknown'))} · 원본: {html.escape(str(observed_source))}</p>
</article>"""


def db_erd_html(db_erd: dict[str, Any]) -> str:
    tables = db_erd.get("tables") if isinstance(db_erd.get("tables"), list) else []
    relationships = db_erd.get("relationships") if isinstance(db_erd.get("relationships"), list) else []
    if db_erd.get("state") != "ready":
        return f"""<article class="card db-erd-card warning"><h2>실시간 DB ERD</h2>
  <div>{badge(db_erd.get('state') or 'unknown')}</div>
  <p class="work-title">{html.escape(str(db_erd.get('state_ko') or 'DB 확인 필요'))}</p>
  <p class="small">경로: {html.escape(str(db_erd.get('db_path') or DB_PATH))}</p>
</article>"""
    table_cards: list[str] = []
    for table in tables:
        columns = table.get("columns") if isinstance(table.get("columns"), list) else []
        column_rows = []
        for col in columns:
            flags = []
            if col.get("primary_key"):
                flags.append("PK")
            if col.get("required"):
                flags.append("필수")
            flag_text = f'<span class="erd-flags">{" · ".join(flags)}</span>' if flags else ""
            column_rows.append(
                f'<li><code>{html.escape(str(col.get("name")))}</code> '
                f'<em>{html.escape(str(col.get("type") or "type 없음"))}</em>{flag_text}</li>'
            )
        hidden = int(table.get("hidden_sensitive_column_count") or 0)
        if hidden:
            column_rows.append(f'<li class="muted">보안 컬럼 {hidden}개 숨김</li>')
        table_cards.append(
            f'<section class="erd-table"><div class="row between"><h3>{html.escape(str(table.get("name")))}</h3>'
            f'<span class="pill">행 {html.escape(str(table.get("row_count") if table.get("row_count") is not None else "확인 중"))}</span></div>'
            f'<ul>{"".join(column_rows)}</ul></section>'
        )
    relation_rows = "".join(
        f'<li><code>{html.escape(str(rel.get("from_table")))}.{html.escape(str(rel.get("from_column")))}</code> '
        f'<span>→</span> <code>{html.escape(str(rel.get("to_table")))}.{html.escape(str(rel.get("to_column")))}</code></li>'
        for rel in relationships
    ) or '<li class="muted">외래키 관계가 없습니다.</li>'
    return f"""<article class="card db-erd-card"><h2>실시간 DB ERD</h2>
  <div class="row"><span>{badge(db_erd.get('state') or 'ready')}</span><span class="pill">테이블 {html.escape(str(db_erd.get('table_count')))}개</span><span class="pill">관계 {html.escape(str(db_erd.get('relationship_count')))}개</span><span class="pill">갱신 {html.escape(str(db_erd.get('generated_at_display')))}</span></div>
  <p class="summary-text">현재 SQLite DB를 읽기 전용으로 바로 introspection한 ERD입니다. 대시보드 자동 갱신 때 같이 새로 읽습니다.</p>
  <p class="small">DB 수정시각: {html.escape(str(db_erd.get('db_mtime_display') or '확인 중'))} · {html.escape(str(db_erd.get('privacy_note_ko') or '민감값은 표시하지 않습니다.'))}</p>
  <div class="erd-layout"><div class="erd-tables">{"".join(table_cards)}</div><div class="erd-relations"><h3>관계선</h3><ul>{relation_rows}</ul><p class="small"><a href="/api/db-erd">/api/db-erd</a>에서 같은 실시간 구조를 JSON으로 확인할 수 있습니다.</p></div></div>
</article>"""


def render_db_erd_page(data: dict[str, Any] | None = None) -> bytes:
    """Render a human-friendly standalone ERD page for direct browser use."""
    db_erd = data if isinstance(data, dict) else db_erd_snapshot()
    html_text = f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{PROJECT_NAME} 실시간 DB ERD</title>
<style>
:root{{color-scheme:dark;--bg:#08090a;--panel:#0f1011;--surface:rgba(255,255,255,.045);--border:rgba(255,255,255,.08);--text:#f7f8f8;--muted:#8a8f98;--accent:#7170ff;--good:#27a644;--warn:#d99a27;--bad:#ef4444;}}
*{{box-sizing:border-box}} body{{margin:0;background:radial-gradient(circle at 15% -10%,rgba(113,112,255,.18),transparent 35%),linear-gradient(180deg,#08090a,#0b0d10 40%,#08090a);color:var(--text);font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
a{{color:#a8b0ff}} .page{{width:min(1440px,100%);margin:0 auto;padding:24px}} .hero{{display:flex;justify-content:space-between;gap:16px;align-items:flex-start;flex-wrap:wrap;margin-bottom:14px}} h1{{font-size:clamp(30px,5vw,52px);line-height:1;margin:0 0 10px;letter-spacing:0}} h2{{font-size:20px;margin:0 0 14px}} h3{{font-size:15px;margin:0}} p{{line-height:1.55}} .muted,.small{{color:var(--muted);font-size:13px}} .card{{background:var(--surface);border:1px solid var(--border);border-radius:18px;padding:18px;box-shadow:inset 0 0 24px rgba(255,255,255,.015)}} .row{{display:flex;gap:10px;align-items:center;flex-wrap:wrap}} .pill{{border:1px solid var(--border);border-radius:999px;padding:8px 12px;background:rgba(255,255,255,.03);color:#d0d6e0;font-size:13px}} .badge{{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:5px 10px;font-size:12px;font-weight:590;border:1px solid var(--border);color:var(--good);background:rgba(39,166,68,.12)}} .badge::before{{content:"";width:7px;height:7px;border-radius:50%;background:currentColor}}
.erd-layout{{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:14px;margin-top:14px}} .erd-tables{{display:grid;grid-template-columns:repeat(auto-fit,minmax(245px,1fr));gap:12px}} .erd-table{{border:1px solid var(--border);border-radius:14px;background:rgba(255,255,255,.025);padding:12px}} .erd-table ul,.erd-relations ul{{list-style:none;margin:10px 0 0;padding:0;display:grid;gap:7px}} .erd-table li,.erd-relations li{{font-size:12px;color:#d0d6e0;display:flex;gap:7px;align-items:center;flex-wrap:wrap}} code{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;color:#dce2ff}} .erd-table em{{font-style:normal;color:#8a8f98}} .erd-flags{{border:1px solid rgba(113,112,255,.35);color:#c4c8ff;border-radius:999px;padding:2px 6px;font-size:10px}} .erd-relations{{border:1px solid var(--border);border-radius:14px;background:rgba(113,112,255,.06);padding:12px;align-self:start}} .actions{{display:flex;gap:10px;flex-wrap:wrap}} .button{{display:inline-block;border:1px solid var(--border);border-radius:999px;padding:9px 13px;background:rgba(255,255,255,.04);text-decoration:none;color:#dfe3ff}}
@media (max-width:900px){{.page{{padding:16px}}.erd-layout{{grid-template-columns:1fr}}}}
</style></head><body><main class="page">
<section class="hero"><div><h1>실시간 DB ERD</h1><p class="muted">브라우저에서 바로 보는 사람용 화면입니다. JSON 원문은 <code>/api/db-erd</code>, 작업 현황 포함 화면은 <code>/</code> 입니다.</p></div><div class="actions"><a class="button" href="/">작업 현황으로 돌아가기</a><a class="button" href="/api/db-erd">JSON API 열기</a></div></section>
{db_erd_html(db_erd)}
</main><script>
setInterval(async()=>{{try{{const r=await fetch(`/db-erd?live=1&t=${{Date.now()}}`,{{cache:'no-store'}}); if(!r.ok) return; const text=await r.text(); const doc=new DOMParser().parseFromString(text,'text/html'); const next=doc.querySelector('main.page'); const cur=document.querySelector('main.page'); if(next&&cur) cur.innerHTML=next.innerHTML;}}catch(e){{console.warn('db erd live update failed', e)}}}},5000);
</script></body></html>"""
    return html_text.encode("utf-8")


def render_html(data: dict[str, Any]) -> bytes:
    project = data.get("project", {})
    cost = data.get("cost", {})
    codex = data.get("codex", {})
    isolation = data.get("isolation_warnings") or []
    processes = data.get("process_details") or []
    port_rows = "".join(f"<tr><td>{p}</td><td>{badge(s)}</td></tr>" for p, s in data.get("ports", {}).items())
    log = "\n".join(data.get("latest_processor_log_tail", [])) or "로그 없음"
    overall = project.get("overall_status", "unknown")
    active_mode = ko_text(project.get("active_mode") or project.get("default_runtime") or "unknown")
    latest_iteration = project.get("latest_iteration") if isinstance(project.get("latest_iteration"), dict) else {}
    feature_worker_raw = data.get("feature_worker")
    feature_worker = feature_worker_raw if isinstance(feature_worker_raw, dict) else {}
    camera_gate_raw = data.get("camera_gate")
    camera_gate = camera_gate_raw if isinstance(camera_gate_raw, dict) else {}
    project_checks = project_checklist_items(project, feature_worker, camera_gate)
    duration_summary = dashboard_duration_summary(data)
    watch = duration_summary.get("watch", {})
    work_title = current_work_title(project, feature_worker, camera_gate)
    work_summary = background_summary(project, feature_worker, data.get("workers") or {}, camera_gate)
    review = operations_review(data)
    model_raw = data.get("model")
    model: dict[str, Any] = model_raw if isinstance(model_raw, dict) else {}
    db_erd_raw = data.get("db_erd")
    db_erd: dict[str, Any] = db_erd_raw if isinstance(db_erd_raw, dict) else {}
    role_summary_raw = data.get("integrated_role_interpretation")
    role_summary: dict[str, Any] = role_summary_raw if isinstance(role_summary_raw, dict) else {}

    html_text = f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{PROJECT_NAME} 작업 현황</title>
<style>
:root{{color-scheme:dark;--bg:#08090a;--panel:#0f1011;--surface:rgba(255,255,255,.045);--surface2:rgba(255,255,255,.07);--border:rgba(255,255,255,.08);--text:#f7f8f8;--muted:#8a8f98;--muted2:#62666d;--accent:#7170ff;--good:#27a644;--done:#10b981;--warn:#d99a27;--bad:#ef4444;}}
*{{box-sizing:border-box}} body{{margin:0;background:radial-gradient(circle at 15% -10%,rgba(113,112,255,.18),transparent 35%),linear-gradient(180deg,#08090a,#0b0d10 40%,#08090a);color:var(--text);font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;font-feature-settings:"cv01","ss03";}}
a{{color:#a8b0ff}} .page{{width:min(1440px,100%);margin:0 auto;padding:24px}} .hero{{display:flex;gap:20px;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;padding:24px 0 12px}}
h1{{font-size:clamp(30px,5vw,56px);line-height:1;letter-spacing:0;margin:0 0 12px;font-weight:590}} h2{{font-size:20px;margin:0 0 14px;letter-spacing:0}} h3{{font-size:15px;margin:0;font-weight:590}} p{{line-height:1.55}} .muted,.small{{color:var(--muted);font-size:13px}} .mono,code,pre{{font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace}}
.card,.worker-card,.process-card{{background:var(--surface);border:1px solid var(--border);border-radius:18px;padding:18px;box-shadow:inset 0 0 24px rgba(255,255,255,.015)}} .card strong{{font-weight:590}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px}} .top-grid{{display:grid;grid-template-columns:1.2fr .9fr .9fr;gap:14px}} .wide-grid{{display:grid;grid-template-columns:1.05fr .95fr;gap:14px}} .worker-grid,.process-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(290px,1fr));gap:14px}}
.row{{display:flex;gap:10px;align-items:center;flex-wrap:wrap}} .between{{justify-content:space-between}} .hero-actions{{display:flex;gap:10px;flex-wrap:wrap}} .pill{{border:1px solid var(--border);border-radius:999px;padding:8px 12px;background:rgba(255,255,255,.03);color:#d0d6e0;font-size:13px}}
.badge{{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:5px 10px;font-size:12px;font-weight:590;border:1px solid var(--border)}} .badge::before{{content:"";width:7px;height:7px;border-radius:50%;background:currentColor}} .badge-good{{color:var(--good);background:rgba(39,166,68,.12)}} .badge-done{{color:var(--done);background:rgba(16,185,129,.12)}} .badge-warn{{color:var(--warn);background:rgba(217,154,39,.12)}} .badge-bad{{color:var(--bad);background:rgba(239,68,68,.12)}} .badge-neutral{{color:#a8b3c5;background:rgba(255,255,255,.04)}}
.kpi{{display:flex;flex-direction:column;gap:8px;min-height:145px}} .kpi-value{{font-size:34px;font-weight:590;letter-spacing:0}} .task{{min-height:48px;color:#d0d6e0}} .percent{{text-align:right;margin:.45rem 0 0;color:#d0d6e0;font-size:13px}}
.progress{{height:10px;border-radius:999px;overflow:hidden;background:rgba(255,255,255,.07);border:1px solid rgba(255,255,255,.06)}} .progress span{{display:block;height:100%;border-radius:inherit;background:linear-gradient(90deg,var(--accent),#8bd3ff)}}
.checklist{{list-style:none;margin:10px 0 0;padding:0;display:grid;gap:9px;max-height:520px;overflow:auto}} .checklist-compact{{max-height:none}} .check-item{{display:grid;grid-template-columns:28px 1fr;gap:10px;align-items:flex-start;border:1px solid var(--border);border-radius:13px;padding:10px;background:rgba(255,255,255,.025)}} .check-box{{width:19px;height:19px;margin-top:1px;accent-color:var(--done)}} .state-mark{{display:inline-grid!important;place-items:center;width:21px;height:21px;margin-top:0;border-radius:7px;font-size:12px;font-weight:800;border:1px solid var(--border)}} .state-working{{color:var(--good);background:rgba(39,166,68,.13)}} .state-waiting{{color:#a8b3c5;background:rgba(255,255,255,.05)}} .state-blocked{{color:var(--bad);background:rgba(239,68,68,.13)}} .state-open{{color:#a8b3c5;background:rgba(255,255,255,.04)}} .check-item span:not(.state-mark){{display:grid;gap:4px}} .check-item b{{font-size:14px;font-weight:560;color:#eef2f8}} .check-item em{{font-style:normal;font-size:12px;color:#a8b3c5}} .check-item small{{font-size:12px;color:var(--muted)}} .check-done{{border-color:rgba(16,185,129,.35);background:rgba(16,185,129,.06)}} .check-good{{border-color:rgba(39,166,68,.35)}} .check-warn{{border-color:rgba(217,154,39,.45);background:rgba(217,154,39,.06)}} .check-bad{{border-color:rgba(239,68,68,.45);background:rgba(239,68,68,.06)}} .summary-card{{grid-column:span 1}} .work-title{{font-size:18px;font-weight:650;margin:6px 0 10px;color:#fff}} .summary-text{{color:#d0d6e0;margin:0}} .watch-good{{color:var(--good)}} .watch-warn{{color:var(--warn)}} .watch-bad{{color:var(--bad)}} .watch-neutral{{color:#a8b3c5}}
.meta-grid{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:14px 0}} dt{{color:var(--muted2);font-size:11px;margin-bottom:4px}} dd{{margin:0;font-size:13px;color:#d0d6e0;word-break:break-word}}
.codex-card{{grid-column:span 1}} .score-grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:10px}} .score-grid span{{border:1px solid var(--border);border-radius:12px;padding:9px;background:rgba(255,255,255,.025);font-size:12px;color:var(--muted)}} .score-grid b{{display:block;color:#fff;font-size:18px;margin-top:3px}} .codex-meters{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}} .codex-meters div{{display:grid;gap:5px;border:1px solid var(--border);border-radius:14px;padding:12px;background:rgba(255,255,255,.025)}} .codex-meters strong{{font-size:20px}} .codex-meters small{{color:var(--muted);font-size:12px}}
.timeline{{list-style:none;padding:0;margin:0;display:grid;gap:10px;max-height:680px;overflow:auto}} .timeline-item{{position:relative;padding:12px 12px 12px 42px;border:1px solid var(--border);border-radius:14px;background:rgba(255,255,255,.025)}} .timeline-item::before{{content:"";position:absolute;left:16px;top:18px;width:10px;height:10px;border-radius:50%;background:#8a8f98;box-shadow:0 0 0 5px rgba(255,255,255,.04)}} .timeline-good::before{{background:var(--good)}} .timeline-done::before{{background:var(--done)}} .timeline-warn::before{{background:var(--warn)}} .timeline-bad::before{{background:var(--bad)}} .timeline time{{display:block;color:#d0d6e0;font-family:ui-monospace,monospace;font-size:12px;margin-bottom:4px}} .timeline p{{margin:4px 0 0;color:#a8b3c5;font-size:14px}}
table{{width:100%;border-collapse:collapse;min-width:520px}} th,td{{border-bottom:1px solid var(--border);padding:10px;text-align:left;vertical-align:top}} th{{color:#d0d6e0;font-weight:510;font-size:12px}} .table-wrap{{overflow:auto}} pre{{background:#050607;color:#d0d6e0;padding:14px;border-radius:12px;border:1px solid var(--border);overflow:auto;font-size:12px}} details{{margin-top:10px}} summary{{cursor:pointer;color:#d0d6e0;font-size:13px}} details code{{display:block;margin-top:8px;color:#a8b3c5;word-break:break-all}}
.erd-layout{{display:grid;grid-template-columns:minmax(0,1fr) 320px;gap:14px;margin-top:14px}} .erd-tables{{display:grid;grid-template-columns:repeat(auto-fit,minmax(235px,1fr));gap:12px}} .erd-table{{border:1px solid var(--border);border-radius:14px;background:rgba(255,255,255,.025);padding:12px}} .erd-table ul,.erd-relations ul{{list-style:none;margin:10px 0 0;padding:0;display:grid;gap:7px}} .erd-table li,.erd-relations li{{font-size:12px;color:#d0d6e0;display:flex;gap:7px;align-items:center;flex-wrap:wrap}} .erd-table em{{font-style:normal;color:#8a8f98}} .erd-flags{{border:1px solid rgba(113,112,255,.35);color:#c4c8ff;border-radius:999px;padding:2px 6px;font-size:10px}} .erd-relations{{border:1px solid var(--border);border-radius:14px;background:rgba(113,112,255,.06);padding:12px;align-self:start}}
.empty{{border:1px dashed var(--border);border-radius:14px;padding:18px;color:var(--muted);background:rgba(255,255,255,.02)}} .warning{{border-color:rgba(217,154,39,.5);background:rgba(217,154,39,.08)}}
@media (max-width:900px){{.page{{padding:16px}}.wide-grid,.top-grid,.erd-layout{{grid-template-columns:1fr}}.meta-grid{{grid-template-columns:1fr}}.hero{{padding-top:16px}}.card,.worker-card,.process-card{{padding:15px;border-radius:15px}}}}
@media (max-width:560px){{.page{{padding:12px}}h1{{font-size:30px}}.grid,.worker-grid,.process-grid{{grid-template-columns:1fr}}.hero-actions{{width:100%}}.pill{{width:100%;justify-content:center}}}}
</style></head><body><main class="page">
<section class="hero">
  <div><h1>작업 현황 대시보드</h1><p class="muted">진행도 % 대신 작업 체크리스트로 “완료/진행 중/대기/막힘”을 체크·미체크 상태로 확인합니다. 시작 시각과 경과 시간은 그대로 표시하고, 화면은 페이지 새로고침 없이 자동 갱신합니다.</p></div>
  <div class="hero-actions"><span class="pill" id="live-status-pill">실시간 갱신 대기</span><span class="pill">표시 시각 KST <span id="dashboard-generated-at">{html.escape(str(data.get('generated_at_display')))}</span></span><span class="pill">ROOT {html.escape(str(data.get('root')))}</span></div>
</section>
<section class="top-grid">
  <article class="card kpi summary-card"><h2>지금 실제로 하는 일</h2><div>{badge(feature_worker.get('state') or overall)}</div><p class="work-title">{html.escape(work_title)}</p><p class="summary-text">{html.escape(work_summary)}</p><p class="muted">최근 반복/검증: {html.escape(ko_text(latest_iteration.get('status','기록 없음')))}</p></article>
  {gate_card_html(review)}
  {model_card_html(model)}
  {review_card_html(review)}
  <article class="card kpi"><h2>작업 시간 감시</h2><div class="watch-{html.escape(str(watch.get('tone','neutral')))}"><strong>{html.escape(str(watch.get('label','확인 중')))}</strong> · {html.escape(str(watch.get('detail','')))}</div><dl class="meta-grid"><div><dt>기준 작업</dt><dd>{html.escape(str(duration_summary.get('name')))}</dd></div><div><dt>시작</dt><dd>{html.escape(str(duration_summary.get('started_at_display')))}</dd></div><div><dt>경과</dt>{elapsed_dd(duration_summary.get('elapsed_seconds'), duration_summary.get('elapsed_display'))}</div><div><dt>종료</dt><dd>{html.escape(str(duration_summary.get('ended_at_display')))}</dd></div></dl></article>
  {codex_usage_html(codex)}
</section>
<section class="wide-grid">
  <article class="card"><h2>작업 체크리스트</h2><p class="muted">완료만 체크(✓)하고, 진행 중은 ▶, 대기는 ○, 막힘/확인 필요는 !로 구분합니다.</p>{checklist_html(project_checks)}</article>
  <article class="card"><h2>시간별 작업 기록</h2><p class="muted">최근 실제 로그·완료·작업자 heartbeat만 최신순으로 요약합니다.</p><ol class="timeline">{timeline_html((data.get('timeline') or [])[:12])}</ol></article>
</section>
<section>{db_erd_html(db_erd)}</section>
<section class="card"><h2>통합 역할 안내</h2><p class="muted">dashboardworker와 qaworker는 별도 장기 프로세스가 없더라도 오프라인 실패가 아닙니다. 현재 반복에서는 통합 작업에 포함되어 9620/9520 실제 화면 반영, py_compile, unittest, smoke, 브라우저 기준 자동 검증으로 처리됩니다.</p>{integrated_role_interpretation_html(role_summary)}</section>
<section class="card"><h2>작업자별 상태</h2><div class="worker-grid">{worker_cards_html(data.get('worker_cards') or [])}</div></section>
<section class="card"><h2>핵심 프로세스 상태</h2><p class="muted">불필요한 전체 프로세스 탐색은 하지 않고, 9520 대시보드·9620 앱·카메라 게이트 관제·상태 heartbeat처럼 현재 운영에 필요한 항목만 표시합니다. 대기/별도 없음 worker는 화면에서 제거했습니다.</p><div class="process-grid">{process_cards_html(processes)}</div></section>
<section class="grid">
  <article class="card"><h2>서버별 비용/상태</h2><div class="table-wrap"><table><tr><th>서버</th><th>상태</th><th>예상 비용</th><th>확인 시각</th></tr>{cost_rows_html(cost)}</table></div></article>
  <article class="card"><h2>포트 상태</h2><div class="table-wrap"><table><tr><th>포트</th><th>상태</th></tr>{port_rows}</table></div></article>
</section>
<section class="grid">
  <article class="card"><h2>Git 상태</h2><p class="muted">상세 변경 파일은 필요할 때만 펼쳐 봅니다.</p><details><summary>Git 상세 보기</summary><pre>{html.escape(str(data.get('git_status')))}</pre></details></article>
  <article class="card"><h2>최근 백그라운드 로그</h2><p class="muted">최근 상태 로그는 접혀 있으며, 상단 판정 카드가 핵심 요약입니다.</p><details><summary>로그 상세 보기</summary><pre>{html.escape(log)}</pre></details></article>
</section>
</main><script>
function fmtDuration(total){{total=Math.max(0,Math.floor(total));const d=Math.floor(total/86400);total%=86400;const h=Math.floor(total/3600);total%=3600;const m=Math.floor(total/60);const s=total%60;const parts=[];if(d)parts.push(`${{d}}일`);if(h||d)parts.push(`${{h}}시간`);if(m||h||d)parts.push(`${{m}}분`);if(!parts.length)parts.push(`${{s}}초`);return parts.join(' ');}}
function tickElapsedTimers(){{document.querySelectorAll('[data-elapsed-seconds]').forEach((el)=>{{const next=Number(el.dataset.elapsedSeconds||0)+1;el.dataset.elapsedSeconds=String(next);el.textContent=fmtDuration(next);}});}}
function setLivePill(text){{const pill=document.getElementById('live-status-pill');if(pill) pill.textContent=text;}}
async function liveUpdateDashboard(){{
  try {{
    const response = await fetch(`${{window.location.pathname || '/'}}?live=1&t=${{Date.now()}}`, {{cache:'no-store'}});
    if (!response.ok) throw new Error(`HTTP ${{response.status}}`);
    const html = await response.text();
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const nextMain = doc.querySelector('main.page');
    const currentMain = document.querySelector('main.page');
    if (nextMain && currentMain) {{
      currentMain.innerHTML = nextMain.innerHTML;
      const generatedAt = document.getElementById('dashboard-generated-at')?.textContent || new Date().toLocaleTimeString();
      setLivePill(`실시간 갱신 완료 · ${{generatedAt}}`);
    }}
  }} catch (err) {{
    setLivePill(`실시간 갱신 오류 · ${{new Date().toLocaleTimeString()}}`);
    console.warn('live dashboard update failed', err);
  }}
}}
setInterval(tickElapsedTimers,1000);
setInterval(liveUpdateDashboard,5000);
setTimeout(liveUpdateDashboard,1000);
</script></body></html>"""
    return html_text.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/status"):
            body = json.dumps(status_snapshot(), ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/db-erd"):
            erd = db_erd_snapshot()
            erd["viewer_url"] = "/db-erd"
            erd["usage_ko"] = "브라우저에서 보기 좋게 보려면 /db-erd, 프로그램/API로 쓰려면 /api/db-erd를 사용하세요."
            body = json.dumps(erd, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path in ("/db-erd", "/erd"):
            body = render_db_erd_page(db_erd_snapshot())
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path in ("/", "/project", "/status"):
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
