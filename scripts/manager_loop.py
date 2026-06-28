from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
BACKLOG_PATH = RUNTIME / "auto_dev_backlog.json"
WORKER_QUEUE_PATH = RUNTIME / "worker_runner_queue.json"
STATUS_PATH = RUNTIME / "manager_loop_status.json"
PID_PATH = RUNTIME / "manager_loop.pid"
LOG_PATH = ROOT / "logs" / "manager_loop.log"
CYCLE_SECONDS = int(os.environ.get("ABC_MANAGER_LOOP_CYCLE_SECONDS", "60"))
KST = timezone(timedelta(hours=9))

DEFAULT_BACKLOG: list[dict[str, Any]] = [
    {
        "id": "mgr-code-queue-visibility",
        "title": "대시보드에 자동 작업 큐 설명 추가",
        "type": "safe_patch",
        "goal": "Manager Loop가 실제 개발 큐를 만들고 Worker Runner가 수행한다는 사실을 대시보드에 표시",
        "status": "pending",
        "run_pytest": True,
        "auto_commit": True,
        "commit_message": "Worker Runner: show manager-driven work queue",
        "patches": [
            {
                "path": "apps/cpu-api/app/main.py",
                "old": "<p><b>자동개발 수준:</b> Check Worker는 점검 담당, Worker Runner는 제한적 자동 개발자입니다. 현재는 큐에 명시된 안전 패치/검증/커밋 작업까지 자동 수행합니다.</p><p><b>사용자 조치:</b>",
                "new": "<p><b>자동개발 수준:</b> Check Worker는 점검 담당, Worker Runner는 제한적 자동 개발자입니다. 현재는 큐에 명시된 안전 패치/검증/커밋 작업까지 자동 수행합니다.</p><p><b>자동 작업 큐:</b> Manager Loop가 안전 backlog에서 실제 구현 작업을 선택하고 Worker Runner 큐에 넣습니다.</p><p><b>사용자 조치:</b>",
            },
            {
                "path": "tests/api/test_ops_summary.py",
                "old": "    assert \"제한적 자동 개발자\" in ops.text\n    assert \"화면 새로고침 없이 5초마다 확인\" in ops.text",
                "new": "    assert \"제한적 자동 개발자\" in ops.text\n    assert \"자동 작업 큐\" in ops.text\n    assert \"Manager Loop\" in ops.text\n    assert \"화면 새로고침 없이 5초마다 확인\" in ops.text",
            },
        ],
    }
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


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_json_list(path: Path, default: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not path.exists():
        atomic_write_json(path, default)
        return [dict(item) for item in default]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except json.JSONDecodeError:
        pass
    broken = path.with_suffix(f".broken.{int(time.time())}.json")
    path.replace(broken)
    atomic_write_json(path, default)
    append_log(f"invalid json moved to {broken}")
    return [dict(item) for item in default]


def has_active_worker_task(queue: list[dict[str, Any]]) -> bool:
    return any(item.get("status") in {"pending", "running"} for item in queue)


def next_backlog(backlog: list[dict[str, Any]]) -> dict[str, Any] | None:
    for item in backlog:
        if item.get("status") == "pending":
            return item
    return None


def write_status(state: str, selected: dict[str, Any] | None) -> None:
    now = now_dt()
    atomic_write_json(
        STATUS_PATH,
        {
            "schema_version": 1,
            "source": "scripts/manager_loop.py",
            "pid": os.getpid(),
            "updated_at": now.isoformat(),
            "updated_at_kst": kst(now),
            "state": state,
            "selected_task": selected,
            "role": "Manager Loop / 자동 작업 선택자",
            "note": "프로젝트 파일은 직접 수정하지 않고 Worker Runner 큐만 갱신",
        },
    )


def main() -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    append_log(f"manager loop started pid={os.getpid()} cycle={CYCLE_SECONDS}s")
    while True:
        backlog = load_json_list(BACKLOG_PATH, DEFAULT_BACKLOG)
        queue = load_json_list(WORKER_QUEUE_PATH, [])
        if has_active_worker_task(queue):
            write_status("대기: Worker Runner 큐에 active 작업 있음", None)
            append_log("idle worker queue active")
            time.sleep(CYCLE_SECONDS)
            continue
        task = next_backlog(backlog)
        if task is None:
            write_status("대기: pending backlog 없음", None)
            append_log("idle no pending backlog")
            time.sleep(CYCLE_SECONDS)
            continue
        task = dict(task)
        task["status"] = "pending"
        task["assigned_at"] = now_iso()
        queue.append(task)
        for item in backlog:
            if item.get("id") == task.get("id"):
                item["status"] = "assigned"
                item["assigned_at"] = task["assigned_at"]
        atomic_write_json(WORKER_QUEUE_PATH, queue)
        atomic_write_json(BACKLOG_PATH, backlog)
        write_status("작업 배정 완료", task)
        append_log(f"assigned task={task.get('id')} title={task.get('title')}")
        time.sleep(CYCLE_SECONDS)


if __name__ == "__main__":
    main()
