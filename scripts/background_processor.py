from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
STATUS_PATH = RUNTIME / "processor_status.json"
LOG_PATH = ROOT / "logs" / "background_processor.log"
PID_PATH = RUNTIME / "background_processor.pid"

CYCLE_SECONDS = int(os.environ.get("ABC_PROCESSOR_CYCLE_SECONDS", "60"))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def append_log(message: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"{now_iso()} {message}\n")


def http_status(path: str) -> dict[str, object]:
    url = f"http://127.0.0.1:8000{path}"
    started = time.time()
    try:
        with urlopen(url, timeout=5) as response:
            response.read(200)
            return {"ok": True, "status": response.status, "ms": round((time.time() - started) * 1000)}
    except Exception as exc:  # noqa: BLE001 - watchdog should report exact failure string
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:240]}


def port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def run_audit() -> dict[str, object]:
    cmd = [str(ROOT / ".venv" / "bin" / "python"), "-m", "pytest", "-q", "tests/api/test_ops_summary.py"]
    started = time.time()
    try:
        proc = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, timeout=90)
        output = (proc.stdout + proc.stderr).strip()[-1200:]
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "seconds": round(time.time() - started, 1),
            "output": output,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:240]}


def build_status(cycle: int, audit: dict[str, object]) -> dict[str, object]:
    checked = now_iso()
    api = http_status("/api/ops/summary")
    ops = http_status("/ops")
    server_ok = port_open("127.0.0.1", 8000)
    audit_ok = bool(audit.get("ok"))
    worker_state = "성과 작업 진행 중" if server_ok and audit_ok else "수정 필요"
    auditor_state = "검증 통과" if audit_ok and api.get("ok") else "검증 실패/재확인 필요"
    current_task = "운영 상태판 사실성 보정 및 자동 검증 루프 유지"
    next_task = "대시보드가 실제 Worker/Auditor 상태를 과장 없이 표시하는지 반복 확인"
    if not server_ok:
        current_task = "CPU 대시보드 서버 복구 필요"
        next_task = "서버 재시작 후 /ops와 /api/ops/summary 검증"
    elif not audit_ok:
        current_task = "검증 실패 원인 수정 필요"
        next_task = "pytest 실패 로그 기준으로 Worker 수정 지시"

    return {
        "schema_version": 1,
        "source": "scripts/background_processor.py",
        "pid": os.getpid(),
        "cycle": cycle,
        "updated_at": checked,
        "current_work": current_task,
        "status": "상시 자동 작업 중" if worker_state == "성과 작업 진행 중" else "주의 필요",
        "user_action_required": "없음" if worker_state == "성과 작업 진행 중" else "없음 - Manager가 원인 확인 중",
        "live_refresh_seconds": 5,
        "gpu": {"status": "꺼짐", "remaining_minutes": 0},
        "camera_gate": {"status": "대기", "target": "1920x1080 30fps", "note": "실제 카메라 루프 반복 검증 전까지 통과 아님"},
        "audit": {
            "status": auditor_state,
            "last_test": audit,
            "last_api": api,
            "last_ops": ops,
        },
        "processors": [
            {
                "id": "manager",
                "name": "Manager / 지휘자",
                "state": "상시 지휘 중",
                "focus": "Worker가 한 작업을 Auditor 검증 결과 기준으로 다음 작업에 계속 연결",
                "screen_area": "/ops 상단 현재 작업 카드와 프로세서별 실시간 작업 섹션",
                "detail": "사용자 지적사항을 반영해 Worker 대기/완료를 사실처럼 보이지 않게 하고, 검증 결과가 통과해야 완료로 인정",
                "started_at": checked,
                "elapsed_minutes": 0,
                "elapsed_seconds": 0,
                "last_checked_at": checked,
                "evidence": "background_processor 상태 파일 + API/pytest 결과",
            },
            {
                "id": "worker",
                "name": "Worker / 구현자",
                "state": worker_state,
                "focus": current_task,
                "screen_area": "/ops, /api/ops/summary, tests/api/test_ops_summary.py",
                "detail": f"현재 루프 {cycle}: {next_task}",
                "started_at": checked,
                "elapsed_minutes": 0,
                "elapsed_seconds": 0,
                "last_checked_at": checked,
                "evidence": "상시 background processor가 상태 점검과 검증 루프를 수행 중",
            },
            {
                "id": "watcher",
                "name": "Watcher / 감시자",
                "state": "감시 중" if server_ok else "서버 이상 감지",
                "focus": "CPU 서버 포트, /ops, /api/ops/summary 응답 상태 감시",
                "screen_area": "포트 8000, HTTP /ops, HTTP /api/ops/summary",
                "detail": f"포트 8000={server_ok}, api={api}, ops={ops}",
                "started_at": checked,
                "elapsed_minutes": 0,
                "elapsed_seconds": 0,
                "last_checked_at": checked,
                "evidence": "socket + HTTP smoke check",
            },
            {
                "id": "auditor",
                "name": "Auditor / 검증자",
                "state": auditor_state,
                "focus": "Worker 성과를 pytest/API/화면 응답으로 판정",
                "screen_area": "tests/api/test_ops_summary.py, /api/ops/summary, /ops",
                "detail": "완료 주장은 테스트/API/화면 응답이 맞을 때만 허용; 실패 시 Worker 다음 작업은 수정으로 전환",
                "started_at": checked,
                "elapsed_minutes": 0,
                "elapsed_seconds": 0,
                "last_checked_at": checked,
                "evidence": str(audit.get("output") or audit.get("error") or audit),
            },
        ],
        "links": {"operator": "/operator", "ops": "/ops", "api": "/api/ops/summary"},
    }


def atomic_write_json(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def main() -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    append_log(f"background processor started pid={os.getpid()} cycle={CYCLE_SECONDS}s")
    cycle = 0
    while True:
        cycle += 1
        audit = run_audit()
        status = build_status(cycle, audit)
        atomic_write_json(STATUS_PATH, status)
        append_log(f"cycle={cycle} status={status['status']} audit={status['audit']['status']}")
        time.sleep(CYCLE_SECONDS)


if __name__ == "__main__":
    main()
