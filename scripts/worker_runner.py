from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
STATUS_PATH = RUNTIME / "worker_runner_status.json"
QUEUE_PATH = RUNTIME / "worker_runner_queue.json"
PID_PATH = RUNTIME / "worker_runner.pid"
LOG_PATH = ROOT / "logs" / "worker_runner.log"
AUTONOMOUS_LOG_PATH = ROOT / "사용자용_docs" / "worker_runner_autonomous_log.md"

CYCLE_SECONDS = int(os.environ.get("ABC_WORKER_RUNNER_CYCLE_SECONDS", "120"))
KST = timezone(timedelta(hours=9))

DEFAULT_QUEUE = [
    {
        "id": "wr-doc-separation",
        "title": "Worker와 Worker Runner 역할 분리 기록",
        "type": "append_autonomous_log",
        "goal": "기존 Worker는 점검자이고 Worker Runner가 유일한 수정 프로세스라는 사실을 프로젝트 문서에 기록",
        "status": "pending",
    },
    {
        "id": "wr-doc-next-safe-backlog",
        "title": "다음 자동 구현 후보 기록",
        "type": "append_autonomous_log",
        "goal": "다음 실제 개발 과제는 사용자 승인/안전 기준에 따라 선택되어야 함을 기록",
        "status": "pending",
    },
]


def now_dt() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_dt().isoformat()


def kst(value: datetime) -> str:
    return value.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST")


def append_log(message: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"{now_iso()} {message}\n")


def atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_queue() -> list[dict[str, object]]:
    if not QUEUE_PATH.exists():
        atomic_write_json(QUEUE_PATH, DEFAULT_QUEUE)
        return [dict(item) for item in DEFAULT_QUEUE]
    try:
        data = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except json.JSONDecodeError:
        pass
    broken = RUNTIME / f"worker_runner_queue.broken.{int(time.time())}.json"
    QUEUE_PATH.replace(broken)
    atomic_write_json(QUEUE_PATH, DEFAULT_QUEUE)
    append_log(f"queue invalid; moved to {broken}")
    return [dict(item) for item in DEFAULT_QUEUE]


def save_queue(queue: list[dict[str, object]]) -> None:
    atomic_write_json(QUEUE_PATH, queue)


def next_pending(queue: list[dict[str, object]]) -> dict[str, object] | None:
    for item in queue:
        if item.get("status") == "pending":
            return item
    return None


def append_autonomous_log(task: dict[str, object]) -> dict[str, object]:
    AUTONOMOUS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    before = AUTONOMOUS_LOG_PATH.read_text(encoding="utf-8") if AUTONOMOUS_LOG_PATH.exists() else "# Worker Runner 자동 작업 기록\n\n"
    section = (
        f"## {kst(now_dt())} · {task['title']}\n\n"
        f"- 작업 ID: `{task['id']}`\n"
        f"- 목표: {task['goal']}\n"
        "- 수행자: Worker Runner / 구현 프로세서\n"
        "- 수정 파일: `사용자용_docs/worker_runner_autonomous_log.md`\n"
        "- 비고: 현재 단계에서는 안전한 문서 산출물만 자동 수정한다. 코드/DB/비용/GPU 작업은 별도 승인/작업 큐 기준 필요.\n\n"
    )
    AUTONOMOUS_LOG_PATH.write_text(before + section, encoding="utf-8")
    return {"modified_files": [str(AUTONOMOUS_LOG_PATH.relative_to(ROOT))], "message": "문서 산출물 갱신 완료"}


def write_status(state: str, task: dict[str, object] | None, result: dict[str, object] | None = None) -> None:
    now = now_dt()
    status = {
        "schema_version": 1,
        "source": "scripts/worker_runner.py",
        "pid": os.getpid(),
        "updated_at": now.isoformat(),
        "updated_at_kst": kst(now),
        "state": state,
        "role": "Worker Runner / 구현 Worker",
        "exclusive_modifier": True,
        "current_task": task or None,
        "last_result": result or None,
        "allowed_modification_scope": [
            "사용자용_docs/worker_runner_autonomous_log.md",
            "runtime/worker_runner_status.json",
            "runtime/worker_runner_queue.json",
        ],
        "note": "코드/DB/GPU/비용/파괴적 작업은 사용자 승인 또는 명시 work_queue 없이는 수행하지 않음",
    }
    atomic_write_json(STATUS_PATH, status)


def execute_task(task: dict[str, object]) -> dict[str, object]:
    task_type = task.get("type")
    if task_type == "append_autonomous_log":
        return append_autonomous_log(task)
    return {"modified_files": [], "message": f"지원하지 않는 작업 유형: {task_type}"}


def main() -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    append_log(f"worker runner started pid={os.getpid()} cycle={CYCLE_SECONDS}s")
    write_status("시작", None)
    while True:
        queue = load_queue()
        task = next_pending(queue)
        if task is None:
            write_status("대기: pending 실제 구현 작업 없음", None)
            append_log("idle no pending tasks")
            time.sleep(CYCLE_SECONDS)
            continue
        started = now_iso()
        task["status"] = "running"
        task["started_at"] = started
        save_queue(queue)
        write_status("구현 작업 중", task)
        append_log(f"running task={task.get('id')} title={task.get('title')}")
        try:
            result = execute_task(task)
            task["status"] = "done"
            task["completed_at"] = now_iso()
            task["result"] = result
            save_queue(queue)
            write_status("구현 작업 완료", task, result)
            append_log(f"done task={task.get('id')} result={result}")
        except Exception as exc:  # noqa: BLE001
            result = {"modified_files": [], "error": f"{type(exc).__name__}: {exc}"[:240]}
            task["status"] = "failed"
            task["completed_at"] = now_iso()
            task["result"] = result
            save_queue(queue)
            write_status("구현 작업 실패", task, result)
            append_log(f"failed task={task.get('id')} error={result['error']}")
        time.sleep(CYCLE_SECONDS)


if __name__ == "__main__":
    main()
