from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
STATUS_PATH = RUNTIME / "processor_status.json"
WORKER_RUNNER_STATUS_PATH = RUNTIME / "worker_runner_status.json"
MANAGER_LOOP_STATUS_PATH = RUNTIME / "manager_loop_status.json"
HARNESS_CONFIG_PATH = ROOT / "사용자용_docs" / "processor_harness" / "harness_config.json"
LOG_PATH = ROOT / "logs" / "background_processor.log"
PID_PATH = RUNTIME / "background_processor.pid"

CYCLE_SECONDS = int(os.environ.get("ABC_PROCESSOR_CYCLE_SECONDS", "60"))
TASK_SLOT_CYCLES = int(os.environ.get("ABC_PROCESSOR_TASK_SLOT_CYCLES", "5"))
TASK_SLOT_SECONDS = CYCLE_SECONDS * TASK_SLOT_CYCLES

BACKLOG = [
    {
        "id": "ops-truthfulness",
        "title": "작업현황 대시보드 사실성 유지",
        "goal": "대시보드가 실제 프로세스/API/검증 결과와 다른 말을 하지 않게 반복 확인",
        "screen_area": "/ops, /api/ops/summary, runtime/processor_status.json",
        "done_definition": "API 200, /ops 200, Auditor 검증 통과, Worker 상태 근거 표시",
    },
    {
        "id": "ops-next-work-visibility",
        "title": "다음 작업/전환 예정 시각 표시 유지",
        "goal": "사용자 요청이 없어도 Worker가 무한 검증만 하는 것처럼 보이지 않게 현재 작업 슬롯과 다음 작업을 표시",
        "screen_area": "/ops 핵심 상태, Processor 카드",
        "done_definition": "현재 작업, 전환 예정 시각, 다음 작업이 상태 API에 표시됨",
    },
    {
        "id": "camera-gate-readiness",
        "title": "카메라 Gate 준비 상태 점검",
        "goal": "실제 카메라 루프가 없을 때 통과로 오해시키지 않고 대기/필요 조건을 유지",
        "screen_area": "/ops camera_gate, /operator 영상 패널",
        "done_definition": "1920x1080 30fps/중복0/지연100ms 기준이 대기 상태로 명확히 유지됨",
    },
    {
        "id": "auditor-evidence-quality",
        "title": "Auditor 근거 품질 점검",
        "goal": "완료/통과 주장이 테스트·API·화면 응답 근거 없이 표시되지 않게 점검",
        "screen_area": "tests/api/test_ops_summary.py, /api/ops/summary audit 필드",
        "done_definition": "검증 통과/실패/수정 필요가 근거와 함께 표시됨",
    },
]


def now_dt() -> datetime:
    return datetime.now(timezone.utc)


def kst_display(value: datetime) -> str:
    return value.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S KST")


def now_iso() -> str:
    return now_dt().isoformat()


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
    checks: list[dict[str, object]] = []
    commands: list[tuple[str, list[str], int]] = [
        ("api_tests", [str(ROOT / ".venv" / "bin" / "python"), "-m", "pytest", "-q", "tests/api/test_ops_summary.py"], 90),
    ]
    if (ROOT / "apps" / "operator-web" / "package.json").exists():
        commands.append(("operator_web_build", ["npm", "--prefix", "apps/operator-web", "run", "build"], 180))
    for name, cmd, timeout in commands:
        started = time.time()
        try:
            proc = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, timeout=timeout)
            output = (proc.stdout + proc.stderr).strip()[-1200:]
            checks.append({"name": name, "ok": proc.returncode == 0, "exit_code": proc.returncode, "seconds": round(time.time() - started, 1), "output": output})
        except Exception as exc:  # noqa: BLE001
            checks.append({"name": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:240]})
    ok = all(bool(check.get("ok")) for check in checks)
    result: dict[str, object] = {"ok": ok, "checks": checks}
    for check in checks:
        result[str(check["name"])] = check
    # Backward-compatible top-level fields for existing dashboard/tests.
    first = checks[0] if checks else {"ok": False, "error": "no checks"}
    result.setdefault("exit_code", first.get("exit_code"))
    result.setdefault("seconds", first.get("seconds"))
    result.setdefault("output", first.get("output") or first.get("error"))
    return result


def load_worker_runner_status() -> dict[str, object]:
    if not WORKER_RUNNER_STATUS_PATH.exists():
        return {
            "state": "미가동",
            "role": "Worker Runner / 구현 Worker",
            "updated_at": None,
            "current_task": None,
            "last_result": None,
            "exclusive_modifier": True,
        }
    try:
        data = json.loads(WORKER_RUNNER_STATUS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    return {
        "state": "상태 파일 오류",
        "role": "Worker Runner / 구현 Worker",
        "updated_at": None,
        "current_task": None,
        "last_result": None,
        "exclusive_modifier": True,
    }


def load_manager_loop_status() -> dict[str, object]:
    if not MANAGER_LOOP_STATUS_PATH.exists():
        return {"state": "미가동", "role": "Manager Loop / 자동 작업 선택자", "updated_at": None, "selected_task": None}
    try:
        data = json.loads(MANAGER_LOOP_STATUS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    return {"state": "상태 파일 오류", "role": "Manager Loop / 자동 작업 선택자", "updated_at": None, "selected_task": None}


def load_harness_config() -> dict[str, object]:
    fallback: dict[str, object] = {
        "schema_version": 0,
        "source_of_truth": "사용자용_docs/plan_0_3.md",
        "execution_layer": "사용자용_docs/processor_harness/",
        "conflict_policy": {"supersedes_old_ai_docs": True},
        "status": "harness_config_missing_or_invalid",
    }
    if not HARNESS_CONFIG_PATH.exists():
        return fallback
    try:
        data = json.loads(HARNESS_CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError as exc:
        fallback["error"] = str(exc)[:240]
    return fallback


def choose_work(cycle: int) -> tuple[dict[str, str], dict[str, str], int, int]:
    slot_index = max(0, (cycle - 1) // TASK_SLOT_CYCLES)
    cycle_in_slot = ((cycle - 1) % TASK_SLOT_CYCLES) + 1
    current = BACKLOG[slot_index % len(BACKLOG)]
    next_item = BACKLOG[(slot_index + 1) % len(BACKLOG)]
    remaining_cycles = TASK_SLOT_CYCLES - cycle_in_slot + 1
    return current, next_item, cycle_in_slot, remaining_cycles


def build_status(cycle: int, audit: dict[str, object]) -> dict[str, object]:
    checked_dt = now_dt()
    checked = checked_dt.isoformat()
    current_item, next_item, cycle_in_slot, remaining_cycles = choose_work(cycle)
    api = http_status("/api/ops/summary")
    ops = http_status("/ops")
    worker_runner = load_worker_runner_status()
    manager_loop = load_manager_loop_status()
    harness = load_harness_config()
    manager_loop_task = manager_loop.get("selected_task") if isinstance(manager_loop.get("selected_task"), dict) else None
    manager_loop_focus = str(manager_loop_task.get("title") if manager_loop_task else manager_loop.get("state", "상태 미확인"))
    worker_runner_task = worker_runner.get("current_task") if isinstance(worker_runner.get("current_task"), dict) else None
    worker_runner_result = worker_runner.get("last_result") if isinstance(worker_runner.get("last_result"), dict) else None
    worker_runner_last_task = worker_runner.get("last_completed_task") if isinstance(worker_runner.get("last_completed_task"), dict) else None
    worker_runner_state_text = str(worker_runner.get("state", "상태 미확인"))
    worker_runner_focus = str(worker_runner_task.get("title") if worker_runner_task else worker_runner_state_text)
    if worker_runner_task:
        worker_runner_detail = str(worker_runner_task.get("goal", "구현 작업 중"))
        worker_runner_evidence = "현재 Worker Runner 큐 작업 수행 중"
        if worker_runner_result and worker_runner_result.get("modified_files"):
            worker_runner_detail += f" / 수정 파일: {worker_runner_result.get('modified_files')}"
    else:
        worker_runner_detail = "현재 작업 없음. 새 pending 큐가 들어오면 Worker Runner가 수행함."
        last_title = str(worker_runner_last_task.get("title")) if worker_runner_last_task else "없음"
        last_files = worker_runner_result.get("modified_files") if worker_runner_result else []
        worker_runner_evidence = f"현재 대기. 마지막 완료: {last_title}; 마지막 수정 파일: {last_files}"
    server_ok = port_open("127.0.0.1", 8000)
    manager_user_action = str(manager_loop.get("user_action_required") or "없음")
    audit_ok = bool(audit.get("ok"))
    worker_state = "성과 작업 진행 중" if server_ok and audit_ok else "수정 필요"
    auditor_state = "검증 통과" if audit_ok and api.get("ok") else "검증 실패/재확인 필요"

    current_task = current_item["title"]
    current_goal = current_item["goal"]
    next_task = next_item["title"]
    if not server_ok:
        current_task = "CPU 대시보드 서버 복구 필요"
        current_goal = "서버 재시작 후 /ops와 /api/ops/summary 검증"
        next_task = current_item["title"]
    elif not audit_ok:
        current_task = "검증 실패 원인 수정 필요"
        current_goal = "pytest 실패 로그 기준으로 Worker 수정 지시"
        next_task = current_item["title"]

    estimated_end = checked_dt + timedelta(seconds=remaining_cycles * CYCLE_SECONDS)
    task_started = checked_dt - timedelta(seconds=(cycle_in_slot - 1) * CYCLE_SECONDS)

    return {
        "schema_version": 2,
        "source": "scripts/background_processor.py",
        "pid": os.getpid(),
        "cycle": cycle,
        "updated_at": checked,
        "current_work": current_task,
        "current_goal": current_goal,
        "status": "상시 자동 작업 중" if worker_state == "성과 작업 진행 중" else "주의 필요",
        "user_action_required": manager_user_action if manager_user_action != "없음" else ("없음" if worker_state == "성과 작업 진행 중" else "없음 - Manager가 원인 확인 중"),
        "task_started_at": task_started.isoformat(),
        "task_estimated_end_at": estimated_end.isoformat(),
        "task_remaining_cycles": remaining_cycles,
        "task_slot_seconds": TASK_SLOT_SECONDS,
        "next_work": next_task,
        "live_refresh_seconds": 5,
        "gpu": {"status": "꺼짐", "remaining_minutes": 0},
        "camera_gate": {"status": "대기", "target": "1920x1080 30fps", "note": "실제 카메라 루프 반복 검증 전까지 통과 아님"},
        "harness": harness,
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
                "state": str(manager_loop.get("state", "상시 지휘 중")),
                "focus": manager_loop_focus,
                "screen_area": "runtime/auto_dev_backlog.json, runtime/worker_runner_queue.json, /ops 상단 현재 작업 카드",
                "detail": f"Manager Loop가 backlog에서 실제 구현 작업을 선택하고 Worker Runner 큐에 넣음. 현재 슬롯 {cycle_in_slot}/{TASK_SLOT_CYCLES}; 점검 현재={current_task}; 점검 다음={next_task}",
                "started_at": task_started.isoformat(),
                "elapsed_minutes": max(0, int((checked_dt - task_started).total_seconds() // 60)),
                "elapsed_seconds": max(0, int((checked_dt - task_started).total_seconds())),
                "last_checked_at": checked,
                "evidence": "background_processor backlog + API/pytest 결과",
            },
            {
                "id": "check_worker",
                "name": "Check Worker / 점검 Worker",
                "state": worker_state,
                "focus": current_task,
                "screen_area": current_item["screen_area"],
                "detail": f"테스트/상태 점검 담당. 목표: {current_goal} / 완료 기준: {current_item['done_definition']} / 실제 파일 수정은 Worker Runner만 수행",
                "started_at": task_started.isoformat(),
                "elapsed_minutes": max(0, int((checked_dt - task_started).total_seconds() // 60)),
                "elapsed_seconds": max(0, int((checked_dt - task_started).total_seconds())),
                "last_checked_at": checked,
                "evidence": "상시 background processor가 backlog 작업 + 검증 루프를 수행 중",
            },
            {
                "id": "worker_runner",
                "name": "Worker Runner / 구현 Worker",
                "state": str(worker_runner.get("state", "상태 미확인")),
                "focus": worker_runner_focus,
                "screen_area": "사용자용_docs/worker_runner_autonomous_log.md, runtime/worker_runner_status.json, runtime/worker_runner_queue.json",
                "detail": worker_runner_detail,
                "started_at": str(worker_runner.get("updated_at") or checked),
                "elapsed_minutes": 0,
                "elapsed_seconds": 0,
                "last_checked_at": str(worker_runner.get("updated_at") or checked),
                "evidence": worker_runner_evidence,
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
    append_log(f"background processor started pid={os.getpid()} cycle={CYCLE_SECONDS}s task_slot={TASK_SLOT_CYCLES} cycles")
    cycle = 0
    while True:
        cycle += 1
        audit = run_audit()
        status = build_status(cycle, audit)
        atomic_write_json(STATUS_PATH, status)
        append_log(
            f"cycle={cycle} status={status['status']} audit={status['audit']['status']} "
            f"current={status['current_work']} next={status['next_work']} end={status['task_estimated_end_at']}"
        )
        time.sleep(CYCLE_SECONDS)


if __name__ == "__main__":
    main()
