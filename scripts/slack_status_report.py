#!/usr/bin/env python3
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
STATE_PATH = ROOT / "runtime" / "slack_report_state.json"
WORKER_STATUS = ROOT / "runtime" / "worker_runner_status.json"
QUEUE_PATH = ROOT / "runtime" / "worker_runner_queue.json"
KST = timezone(timedelta(hours=9))


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def fetch_summary() -> dict:
    try:
        with urlopen("http://127.0.0.1:8000/api/ops/summary", timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        return {"status": "주의 필요", "current_work": "CPU API 응답 실패", "user_action_required": f"API 확인 필요: {type(exc).__name__}"}


def main() -> None:
    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    summary = fetch_summary()
    worker = load_json(WORKER_STATUS, {})
    queue = load_json(QUEUE_PATH, [])
    done = sum(1 for item in queue if isinstance(item, dict) and item.get("status") == "done") if isinstance(queue, list) else 0
    pending = sum(1 for item in queue if isinstance(item, dict) and item.get("status") == "pending") if isinstance(queue, list) else 0
    running = sum(1 for item in queue if isinstance(item, dict) and item.get("status") == "running") if isinstance(queue, list) else 0
    last_task = worker.get("last_completed_task") or {}
    user_action = str(summary.get("user_action_required") or "없음")
    fingerprint = json.dumps({
        "user_action": user_action,
        "worker_state": worker.get("state"),
        "last_task": last_task.get("id"),
        "done": done,
        "pending": pending,
        "running": running,
    }, ensure_ascii=False, sort_keys=True)
    prev = load_json(STATE_PATH, {})
    if prev.get("fingerprint") == fingerprint:
        return
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps({"fingerprint": fingerprint, "reported_at_kst": now}, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        f"자동 작업 상태 보고 · {now}",
        f"현재 작업: {summary.get('current_work', '확인 중')}",
        f"Worker: {worker.get('state', '상태 미확인')} / queue 완료 {done}, 진행 {running}, 대기 {pending}",
        f"마지막 완료: {last_task.get('title', '없음')}",
        f"사용자 조치 필요: {user_action}",
        "링크: https://yamaha-challenging-substantial-comparing.trycloudflare.com/ops",
    ]
    print("\n".join(lines))


if __name__ == "__main__":
    main()
