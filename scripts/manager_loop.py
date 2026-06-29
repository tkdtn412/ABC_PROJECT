from __future__ import annotations

import importlib.util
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
CONTINUOUS_SAFE_BACKLOG_PATH = ROOT / "사용자용_docs" / "processor_harness" / "continuous_safe_backlog.json"
CONTINUOUS_BACKLOG_GENERATOR_PATH = ROOT / "scripts" / "continuous_backlog_generator.py"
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


CONTINUOUS_SAFE_BACKLOG: list[dict[str, Any]] = [
    {
        "id": "operator-web-live-ops-summary-app",
        "title": "operator-web가 ops summary API를 직접 읽도록 연결",
        "type": "safe_patch",
        "goal": "사용자 지시 없이 다음 안전 구현을 계속 진행: 관제 웹앱이 /api/ops/summary를 fetch해서 자동화 상태를 표시",
        "status": "pending",
        "run_pytest": True,
        "run_operator_web_build": True,
        "auto_commit": True,
        "commit_message": "Connect operator web to ops summary API",
        "patches": [
            {
                "path": "apps/operator-web/src/App.tsx",
                "old": "const events = [\n  { id: \"EVT-001\", risk: \"높음\", camera: \"강남대로 CCTV-01\", action: \"관할 추천 대기\" },\n  { id: \"EVT-002\", risk: \"중간\", camera: \"올림픽대로 CCTV-03\", action: \"확인 필요\" },\n];\n\nexport function App() {\n  return (\n    <main className=\"operator-shell\">\n      <section className=\"map-panel\" aria-label=\"지도 중심 관제 영역\">\n        <div className=\"map-placeholder\">지도 65% 영역 · CCTV 위험 이벤트</div>\n      </section>\n      <aside className=\"decision-panel\" aria-label=\"영상/이벤트/조치 통합 패널\">\n        <h1>ABC Road CCTV 0.3</h1>\n        <p>선택 CCTV의 영상, 이벤트, AI 추천 관할 조치를 한 화면에서 확인합니다.</p>\n        <ul>\n          {events.map((event) => (\n            <li key={event.id}>\n              <strong>{event.risk}</strong> · {event.camera} · {event.action}\n            </li>\n          ))}\n        </ul>\n      </aside>\n    </main>\n  );\n}\n",
                "new": "import { useEffect, useState } from \"react\";\n\ntype OpsSummary = {\n  status?: string;\n  current_work?: string;\n  next_work?: string;\n  user_action_required?: string;\n  audit?: { status?: string };\n};\n\nconst events = [\n  { id: \"EVT-001\", risk: \"높음\", camera: \"강남대로 CCTV-01\", action: \"관할 추천 대기\" },\n  { id: \"EVT-002\", risk: \"중간\", camera: \"올림픽대로 CCTV-03\", action: \"확인 필요\" },\n];\n\nexport function App() {\n  const [summary, setSummary] = useState<OpsSummary | null>(null);\n\n  useEffect(() => {\n    let alive = true;\n    const load = () => {\n      fetch(\"/api/ops/summary\")\n        .then((response) => response.json())\n        .then((data: OpsSummary) => {\n          if (alive) setSummary(data);\n        })\n        .catch(() => {\n          if (alive) setSummary({ status: \"API 연결 확인 필요\" });\n        });\n    };\n    load();\n    const timer = window.setInterval(load, 5000);\n    return () => {\n      alive = false;\n      window.clearInterval(timer);\n    };\n  }, []);\n\n  return (\n    <main className=\"operator-shell\">\n      <section className=\"map-panel\" aria-label=\"지도 중심 관제 영역\">\n        <div className=\"map-placeholder\">지도 65% 영역 · CCTV 위험 이벤트</div>\n        <div className=\"live-status\">\n          <span>자동화 상태</span>\n          <strong>{summary?.status ?? \"불러오는 중\"}</strong>\n          <small>{summary?.current_work ?? \"현재 작업 확인 중\"}</small>\n        </div>\n      </section>\n      <aside className=\"decision-panel\" aria-label=\"영상/이벤트/조치 통합 패널\">\n        <h1>ABC Road CCTV 0.3</h1>\n        <p>선택 CCTV의 영상, 이벤트, AI 추천 관할 조치를 한 화면에서 확인합니다.</p>\n        <div className=\"summary-card\">\n          <b>다음 작업</b>\n          <span>{summary?.next_work ?? \"대기\"}</span>\n          <b>사용자 조치</b>\n          <span>{summary?.user_action_required ?? \"확인 중\"}</span>\n          <b>검증</b>\n          <span>{summary?.audit?.status ?? \"확인 중\"}</span>\n        </div>\n        <ul>\n          {events.map((event) => (\n            <li key={event.id}>\n              <strong>{event.risk}</strong> · {event.camera} · {event.action}\n            </li>\n          ))}\n        </ul>\n      </aside>\n    </main>\n  );\n}\n",
            }
        ],
    },
    {
        "id": "operator-web-live-ops-summary-styles",
        "title": "operator-web live ops summary 스타일 추가",
        "type": "append_text_once",
        "goal": "관제 웹앱의 live automation status 카드가 사용자에게 분명히 보이도록 스타일 추가",
        "status": "pending",
        "path": "apps/operator-web/src/styles.css",
        "marker": "/* AUTO-LIVE-OPS-SUMMARY */",
        "text": "\n/* AUTO-LIVE-OPS-SUMMARY */\n.live-status { margin-top: 16px; display: grid; gap: 6px; padding: 14px; border-radius: 14px; background: rgba(14, 165, 233, 0.14); border: 1px solid rgba(147, 197, 253, 0.45); }\n.live-status span, .summary-card b { color: #93c5fd; font-size: 13px; }\n.live-status strong { font-size: 20px; }\n.live-status small, .summary-card span { color: #dbeafe; }\n.summary-card { display: grid; grid-template-columns: 92px 1fr; gap: 8px 12px; margin: 16px 0; padding: 14px; border-radius: 14px; background: #0b1d33; }\n",
        "run_pytest": True,
        "run_operator_web_build": True,
        "auto_commit": True,
        "commit_message": "Style live ops summary on operator web",
    },
    {
        "id": "autonomy-next-safe-roadmap-doc",
        "title": "무중단 자동 진행 정책 문서화",
        "type": "append_text_once",
        "goal": "큐 고갈 시 Manager가 안전 구현 backlog를 자체 생성하고 승인 필요 시 사용자 조치 필요로 전환한다는 운영 기준을 고정",
        "status": "pending",
        "path": "사용자용_docs/processor_harness/04_restart_and_verification.md",
        "marker": "<!-- CONTINUOUS-AUTONOMY-POLICY -->",
        "text": "\n<!-- CONTINUOUS-AUTONOMY-POLICY -->\n\n## 무중단 자동 진행 정책\n\nManager Loop는 static/generated backlog가 비어도 즉시 종료하지 않는다. 안전한 코드/문서/테스트 작업 후보가 남아 있으면 `runtime/auto_dev_backlog.json`에 다음 작업을 생성한다. GPU, 실제 카메라, 비용, 외부 배포처럼 승인 필요한 항목만 남으면 `user_action_required`에 승인 요청을 표시하고 Slack 보고 대상 상태로 전환한다.\n",
        "run_pytest": True,
        "auto_commit": True,
        "commit_message": "Document continuous autonomy policy",
    },
]

APPROVAL_REQUIRED_ITEMS = [
    "GPU 가동/비용 발생 작업 승인 필요",
    "실제 CCTV 카메라 루프 검증 승인 필요",
    "외부 배포/터널 고정화 승인 필요",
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


def load_continuous_safe_backlog() -> list[dict[str, Any]]:
    if CONTINUOUS_SAFE_BACKLOG_PATH.exists():
        try:
            data = json.loads(CONTINUOUS_SAFE_BACKLOG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
        except json.JSONDecodeError as exc:
            append_log(f"invalid continuous safe backlog json path={CONTINUOUS_SAFE_BACKLOG_PATH}: {exc}")
    return [dict(item) for item in CONTINUOUS_SAFE_BACKLOG]


def refresh_dynamic_safe_backlog() -> list[str]:
    if not CONTINUOUS_BACKLOG_GENERATOR_PATH.exists():
        return []
    try:
        spec = importlib.util.spec_from_file_location("continuous_backlog_generator", CONTINUOUS_BACKLOG_GENERATOR_PATH)
        if spec is None or spec.loader is None:
            return []
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        added = module.refresh_continuous_backlog(CONTINUOUS_SAFE_BACKLOG_PATH)
        ids = [str(item.get("id")) for item in added if isinstance(item, dict)]
        if ids:
            append_log(f"dynamic generator added tasks={ids}")
        return ids
    except Exception as exc:  # noqa: BLE001 - Manager must keep running and log exact generator failure
        append_log(f"dynamic generator failed: {type(exc).__name__}: {exc}")
        return []


def ensure_automation_backlog(backlog: list[dict[str, Any]], queue: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if next_backlog(backlog) is not None:
        return backlog
    known = known_task_ids(backlog, queue)
    for seed in load_harness_seed_backlog():
        if str(seed.get("id")) not in known:
            backlog.append(dict(seed))
            append_log(f"seeded automation backlog task={seed.get('id')} title={seed.get('title')}")
            return backlog
    for task in load_continuous_safe_backlog():
        if str(task.get("id")) not in known:
            backlog.append(dict(task))
            append_log(f"generated continuous safe task={task.get('id')} title={task.get('title')}")
            return backlog
    refresh_dynamic_safe_backlog()
    for task in load_continuous_safe_backlog():
        if str(task.get("id")) not in known:
            backlog.append(dict(task))
            append_log(f"generated dynamic safe task={task.get('id')} title={task.get('title')}")
            return backlog
    return backlog


def build_blocked_status() -> dict[str, Any]:
    return {
        "user_action_required": "승인 필요: GPU/실제 카메라/외부 배포 작업만 남음",
        "blocked_items": APPROVAL_REQUIRED_ITEMS,
        "note": "안전 자동 구현 backlog는 모두 완료됨. 다음 단계는 비용/실기기/배포 영향이 있어 사용자 승인 없이는 진행하지 않음.",
    }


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
            "user_action_required": build_blocked_status()["user_action_required"] if "승인 필요" in state else "없음",
            "blocked_items": build_blocked_status()["blocked_items"] if "승인 필요" in state else [],
            "note": "프로젝트 파일은 직접 수정하지 않고 Worker Runner 큐만 갱신. 큐가 비면 안전 backlog를 자체 생성하고, 승인 필요 작업만 남으면 사용자 조치 필요로 표시.",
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
            blocked = build_blocked_status()
            write_status(blocked["user_action_required"], None)
            append_log(f"blocked approval required items={blocked['blocked_items']}")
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
