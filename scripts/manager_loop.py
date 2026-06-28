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
HARNESS_BACKLOG_PATH = ROOT / "사용자용_docs" / "processor_harness" / "autonomous_backlog.json"
GENERATED_PLAN_BACKLOG_PATH = ROOT / "사용자용_docs" / "processor_harness" / "generated_plan_backlog.json"
STATUS_PATH = RUNTIME / "manager_loop_status.json"
PID_PATH = RUNTIME / "manager_loop.pid"
LOG_PATH = ROOT / "logs" / "manager_loop.log"
CYCLE_SECONDS = int(os.environ.get("ABC_MANAGER_LOOP_CYCLE_SECONDS", "60"))
KST = timezone(timedelta(hours=9))

DEFAULT_BACKLOG: list[dict[str, Any]] = []

AUTOMATION_DOC_SECTION = """

<!-- AUTO-AUTONOMY-STRUCTURE -->

## 28. 자동 개발 구조 운영 기준

### 28-1. 현재 구조의 목표

0.3 하네스는 더 이상 상태 점검만 반복하지 않는다. Manager Loop가 안전한 자동 구현 backlog를 계속 보충하고, Worker Runner가 큐에 들어온 작업을 실제 파일 수정·검증·커밋·푸시까지 처리한다.

### 28-2. 역할별 책임

- Manager Loop: pending backlog가 없으면 자동화 seed backlog에서 다음 안전 구현 작업을 생성한다.
- Worker Runner: 프로젝트 파일을 수정할 수 있는 유일한 구현 프로세스이며 `safe_patch`, `append_text_once`, `write_file` 작업을 수행한다.
- Check Worker/background processor: API·화면·pytest 상태를 계속 확인하되, 이것을 실제 구현으로 과장하지 않는다.
- Auditor: pytest/API/화면 응답 근거가 있을 때만 통과로 표시한다.

### 28-3. 자동 작업 범위

자동 처리 가능:

- 문서 보강
- 테스트 추가
- CPU API/운영 대시보드의 안전한 문자열 패치
- 신규 사용자용 문서 파일 생성
- pytest 통과 후 GitHub main push

승인 필요:

- GPU 가동
- 외부 배포 변경
- 대량 리팩터링
- 카메라 실기기 작업
- 비용이 발생할 수 있는 작업

### 28-4. 냉정한 상태 표현 기준

- `상시 자동 작업 중`은 실제 구현 작업이 있거나 상태 검증 루프가 수행 중임을 구분해서 표시한다.
- Worker Runner가 대기 중이면 “대기”라고 표시한다.
- backlog가 비어 있으면 Manager가 자동 seed backlog를 생성해야 하며, 그마저 모두 완료되었으면 “자동 seed 모두 완료”라고 표시한다.
- 카메라 gate는 실제 1920x1080/30fps/중복0/지연100ms 반복 검증 전까지 통과로 표시하지 않는다.
"""

AUTOMATION_SEED_BACKLOG: list[dict[str, Any]] = [
    {
        "id": "automation-plan-autonomy-structure-doc",
        "title": "계획서에 자동 개발 구조 운영 기준 추가",
        "type": "append_text_once",
        "goal": "0.3 계획서에 Manager 자동 backlog 보충, Worker Runner 실행 범위, 과장 금지 기준을 명확히 기록",
        "status": "pending",
        "path": "사용자용_docs/plan_0_3.md",
        "marker": "<!-- AUTO-AUTONOMY-STRUCTURE -->",
        "text": AUTOMATION_DOC_SECTION,
        "run_pytest": True,
        "auto_commit": True,
        "commit_message": "Document autonomous development structure",
    },
    {
        "id": "automation-generated-backlog-roadmap",
        "title": "자동 구현 backlog 로드맵 문서 생성",
        "type": "write_file",
        "goal": "Manager가 계속 투입할 수 있는 안전 구현 후보와 승인 필요 작업을 별도 문서로 남김",
        "status": "pending",
        "path": "사용자용_docs/auto_implementation_backlog.md",
        "content": "# 자동 구현 Backlog\n\n## 즉시 자동 처리 가능\n\n1. 운영 대시보드 표현 정확성 개선\n2. API 상태 계약 테스트 추가\n3. 사용자용 문서 보강\n4. Worker Runner 안전 작업 타입 확장\n\n## 승인 후 처리\n\n1. GPU 가동\n2. 실제 카메라 루프 검증\n3. 외부 배포/터널 고정화\n4. 대규모 UI 리팩터링\n\n## 상태 표현 원칙\n\n- 작업 없음은 작업 없음으로 표시한다.\n- 검증 루프와 실제 구현을 분리해서 표시한다.\n- 완료 표시는 테스트/API/화면 근거가 있을 때만 사용한다.\n",
        "overwrite": False,
        "run_pytest": True,
        "auto_commit": True,
        "commit_message": "Add auto implementation backlog roadmap",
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


def known_task_ids(backlog: list[dict[str, Any]], queue: list[dict[str, Any]]) -> set[str]:
    return {str(item.get("id")) for item in [*backlog, *queue] if item.get("id")}


def load_harness_seed_backlog() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for path in (HARNESS_BACKLOG_PATH, GENERATED_PLAN_BACKLOG_PATH):
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                tasks.extend(item for item in data if isinstance(item, dict))
        except json.JSONDecodeError as exc:
            append_log(f"invalid harness backlog json path={path}: {exc}")
    if tasks:
        return tasks
    return [dict(item) for item in AUTOMATION_SEED_BACKLOG]


def ensure_automation_backlog(backlog: list[dict[str, Any]], queue: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if next_backlog(backlog) is not None:
        return backlog
    known = known_task_ids(backlog, queue)
    for seed in load_harness_seed_backlog():
        if str(seed.get("id")) not in known:
            backlog.append(dict(seed))
            append_log(f"seeded automation backlog task={seed.get('id')} title={seed.get('title')}")
            break
    return backlog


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
        backlog = ensure_automation_backlog(backlog, queue)
        atomic_write_json(BACKLOG_PATH, backlog)
        task = next_backlog(backlog)
        if task is None:
            write_status("대기: 자동 seed backlog 모두 완료", None)
            append_log("idle all automation seed backlog done")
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
