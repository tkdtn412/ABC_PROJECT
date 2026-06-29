from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
STATUS_PATH = RUNTIME / "worker_runner_status.json"
QUEUE_PATH = RUNTIME / "worker_runner_queue.json"
PID_PATH = RUNTIME / "worker_runner.pid"
LOG_PATH = ROOT / "logs" / "worker_runner.log"
AUTONOMOUS_LOG_PATH = ROOT / "사용자용_docs" / "worker_runner_autonomous_log.md"

CYCLE_SECONDS = int(os.environ.get("ABC_WORKER_RUNNER_CYCLE_SECONDS", "60"))
KST = timezone(timedelta(hours=9))

ALLOWED_SOURCE_PREFIXES = (
    "apps/cpu-api/app/",
    "apps/operator-web/",
    "scripts/",
    "tests/",
    "사용자용_docs/",
)
RUNTIME_PREFIXES = ("runtime/", "logs/")
DEFAULT_QUEUE: list[dict[str, Any]] = [
    {
        "id": "wr-idle-marker",
        "title": "Worker Runner 대기 기준 기록",
        "type": "append_autonomous_log",
        "goal": "pending 작업이 없으면 구현 Worker가 대기한다고 명확히 기록",
        "status": "pending",
        "auto_commit": False,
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


def atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def rel(path: Path) -> str:
    return str(path.resolve().relative_to(ROOT))


def assert_allowed_project_path(path_text: str) -> Path:
    path = (ROOT / path_text).resolve()
    relative = rel(path)
    if relative.startswith("..") or Path(relative).is_absolute():
        raise ValueError(f"프로젝트 밖 경로 수정 거부: {path_text}")
    if relative.startswith(RUNTIME_PREFIXES):
        return path
    if not relative.startswith(ALLOWED_SOURCE_PREFIXES):
        raise ValueError(f"허용되지 않은 수정 범위: {relative}")
    return path


def load_queue() -> list[dict[str, Any]]:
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


def save_queue(queue: list[dict[str, Any]]) -> None:
    atomic_write_json(QUEUE_PATH, queue)


def next_pending(queue: list[dict[str, Any]]) -> dict[str, Any] | None:
    for item in queue:
        if item.get("status") == "pending":
            return item
    return None


def run_cmd(cmd: list[str], timeout: int = 120) -> dict[str, Any]:
    started = time.time()
    proc = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, timeout=timeout)
    return {
        "cmd": cmd,
        "exit_code": proc.returncode,
        "seconds": round(time.time() - started, 1),
        "output": (proc.stdout + proc.stderr).strip()[-4000:],
    }


def append_autonomous_log(task: dict[str, Any]) -> dict[str, Any]:
    AUTONOMOUS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    before = AUTONOMOUS_LOG_PATH.read_text(encoding="utf-8") if AUTONOMOUS_LOG_PATH.exists() else "# Worker Runner 자동 작업 기록\n\n"
    section = (
        f"## {kst(now_dt())} · {task['title']}\n\n"
        f"- 작업 ID: `{task['id']}`\n"
        f"- 목표: {task['goal']}\n"
        "- 수행자: Worker Runner / 구현 프로세서\n"
        "- 수정 파일: `사용자용_docs/worker_runner_autonomous_log.md`\n"
        "- 비고: Worker Runner가 직접 파일을 수정하고 상태/결과를 기록함.\n\n"
    )
    AUTONOMOUS_LOG_PATH.write_text(before + section, encoding="utf-8")
    return {"modified_files": [rel(AUTONOMOUS_LOG_PATH)], "message": "문서 산출물 갱신 완료"}


def safe_patch(task: dict[str, Any]) -> dict[str, Any]:
    modified: list[str] = []
    for item in task.get("patches", []):
        path = assert_allowed_project_path(str(item["path"]))
        old = str(item["old"])
        new = str(item["new"])
        text = path.read_text(encoding="utf-8")
        count = text.count(old)
        if count != 1:
            raise ValueError(f"패치 대상이 고유하지 않음: {item['path']} count={count}")
        path.write_text(text.replace(old, new), encoding="utf-8")
        modified.append(rel(path))
    return {"modified_files": sorted(set(modified)), "message": "safe_patch 적용 완료"}


def append_text_once(task: dict[str, Any]) -> dict[str, Any]:
    path = assert_allowed_project_path(str(task["path"]))
    marker = str(task["marker"])
    text_to_append = str(task["text"])
    before = path.read_text(encoding="utf-8") if path.exists() else ""
    if marker in before:
        return {"modified_files": [], "message": "이미 반영됨"}
    path.parent.mkdir(parents=True, exist_ok=True)
    separator = "" if before.endswith("\n") or not before else "\n"
    path.write_text(before + separator + text_to_append, encoding="utf-8")
    return {"modified_files": [rel(path)], "message": "append_text_once 적용 완료"}


def write_file_task(task: dict[str, Any]) -> dict[str, Any]:
    path = assert_allowed_project_path(str(task["path"]))
    overwrite = bool(task.get("overwrite", False))
    if path.exists() and not overwrite:
        return {"modified_files": [], "message": "파일 존재: overwrite=False로 건너뜀"}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(task["content"]), encoding="utf-8")
    return {"modified_files": [rel(path)], "message": "write_file 적용 완료"}


def verify_task(task: dict[str, Any]) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    if task.get("run_pytest", True):
        checks.append(run_cmd([str(ROOT / ".venv" / "bin" / "python"), "-m", "pytest", "-q"], timeout=180))
    if task.get("run_operator_web_build"):
        checks.append(run_cmd(["npm", "--prefix", "apps/operator-web", "run", "build"], timeout=240))
    ok = all(check["exit_code"] == 0 for check in checks)
    return {"ok": ok, "checks": checks}


def git_changed_files() -> list[str]:
    proc = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    files: list[str] = []
    for entry in proc.stdout.decode("utf-8", errors="replace").split("\0"):
        if not entry:
            continue
        files.append(entry[3:])
    return files


def maybe_commit(task: dict[str, Any], result: dict[str, Any]) -> dict[str, Any] | None:
    if not task.get("auto_commit"):
        return None
    modified = [p for p in result.get("modified_files", []) if not p.startswith(RUNTIME_PREFIXES)]
    if not modified:
        return {"skipped": "커밋할 프로젝트 파일 없음"}
    add = run_cmd(["git", "add", *modified], timeout=30)
    if add["exit_code"] != 0:
        return {"ok": False, "stage": "git add", "output": add}
    msg = str(task.get("commit_message") or f"Worker Runner: {task.get('title')}")
    commit = run_cmd(["git", "commit", "-m", msg], timeout=60)
    if commit["exit_code"] != 0:
        return {"ok": False, "stage": "git commit", "output": commit}
    push = run_cmd(["git", "push", "origin", "main"], timeout=120)
    return {"ok": push["exit_code"] == 0, "stage": "git push", "commit": commit, "push": push}


def write_status(state: str, task: dict[str, Any] | None, result: dict[str, Any] | None = None) -> None:
    previous: dict[str, Any] = {}
    if STATUS_PATH.exists():
        try:
            loaded = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                previous = loaded
        except json.JSONDecodeError:
            previous = {}
    now = now_dt()
    last_completed_task = task if result else previous.get("last_completed_task")
    last_result = result if result else previous.get("last_result")
    status = {
        "schema_version": 2,
        "source": "scripts/worker_runner.py",
        "pid": os.getpid(),
        "updated_at": now.isoformat(),
        "updated_at_kst": kst(now),
        "state": state,
        "role": "Worker Runner / 구현 Worker",
        "exclusive_modifier": True,
        "capability_level": "limited_auto_developer",
        "current_task": task or None,
        "last_completed_task": last_completed_task,
        "last_result": last_result,
        "allowed_modification_scope": list(ALLOWED_SOURCE_PREFIXES),
        "guardrails": [
            "프로젝트 밖 경로 수정 금지",
            "패치는 고유 문자열 1개에만 적용",
            "기본 검증은 pytest -q",
            "auto_commit 작업만 git push 허용",
            "지원 작업 타입: safe_patch, append_text_once, write_file",
            "GPU/비용/외부 배포/대량 변경은 승인 없이는 수행하지 않음",
        ],
        "note": "현재는 제한적 자동 개발자: 큐에 명시된 안전 패치/문서 추가/파일 생성/검증/커밋 작업을 수행. 범용 자율 설계·대규모 구현은 아직 아님.",
    }
    atomic_write_json(STATUS_PATH, status)


def execute_task(task: dict[str, Any]) -> dict[str, Any]:
    task_type = task.get("type")
    if task_type == "append_autonomous_log":
        action = append_autonomous_log(task)
    elif task_type == "safe_patch":
        action = safe_patch(task)
    elif task_type == "append_text_once":
        action = append_text_once(task)
    elif task_type == "write_file":
        action = write_file_task(task)
    else:
        raise ValueError(f"지원하지 않는 작업 유형: {task_type}")
    verification = verify_task(task)
    result: dict[str, Any] = {**action, "verification": verification, "git_changed_files": git_changed_files()}
    if not verification["ok"]:
        raise RuntimeError(f"검증 실패: {verification}")
    result["commit"] = maybe_commit(task, result)
    return result


def main() -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    append_log(f"worker runner started pid={os.getpid()} cycle={CYCLE_SECONDS}s capability=limited_auto_developer")
    write_status("시작", None)
    while True:
        queue = load_queue()
        task = next_pending(queue)
        if task is None:
            write_status("대기: pending 실제 구현 작업 없음", None)
            append_log("idle no pending tasks")
            time.sleep(CYCLE_SECONDS)
            continue
        task["status"] = "running"
        task["started_at"] = now_iso()
        save_queue(queue)
        write_status("구현 작업 중", task)
        append_log(f"running task={task.get('id')} title={task.get('title')} type={task.get('type')}")
        try:
            result = execute_task(task)
            task["status"] = "done"
            task["completed_at"] = now_iso()
            task["result"] = result
            save_queue(queue)
            write_status("구현 작업 완료", task, result)
            append_log(f"done task={task.get('id')} result={result}")
        except Exception as exc:  # noqa: BLE001
            result = {"modified_files": [], "error": f"{type(exc).__name__}: {exc}"[:2000], "git_changed_files": git_changed_files()}
            task["status"] = "failed"
            task["completed_at"] = now_iso()
            task["result"] = result
            save_queue(queue)
            write_status("구현 작업 실패", task, result)
            append_log(f"failed task={task.get('id')} error={result['error']}")
        time.sleep(CYCLE_SECONDS)


if __name__ == "__main__":
    main()
