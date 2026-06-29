import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANAGER_PATH = ROOT / "scripts" / "manager_loop.py"
WORKER_PATH = ROOT / "scripts" / "worker_runner.py"


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_manager_seeds_real_automation_backlog_when_no_pending_items(tmp_path):
    manager = load_module(MANAGER_PATH, "manager_loop_under_test")
    completed_queue = [
        {"id": item["id"], "status": "done"}
        for item in manager.AUTOMATION_SEED_BACKLOG[:1]
    ]

    seeded = manager.ensure_automation_backlog([], completed_queue)

    assert seeded, "Manager must create new implementation backlog instead of idling forever"
    assert seeded[0]["status"] == "pending"
    assert seeded[0]["type"] in {"append_text_once", "safe_patch", "write_file"}
    assert seeded[0]["id"].startswith(("automation-", "harness-", "operator-web-"))
    assert seeded[0]["run_pytest"] is True
    assert seeded[0]["auto_commit"] is True


def test_manager_continues_with_next_safe_task_after_static_backlogs_are_done(monkeypatch, tmp_path):
    manager = load_module(MANAGER_PATH, "manager_loop_continuous_under_test")
    monkeypatch.setattr(manager, "HARNESS_BACKLOG_PATH", tmp_path / "missing_static.json")
    monkeypatch.setattr(manager, "GENERATED_PLAN_BACKLOG_PATH", tmp_path / "missing_generated.json")
    monkeypatch.setattr(manager, "CONTINUOUS_SAFE_BACKLOG_PATH", tmp_path / "missing_continuous.json")
    completed_queue = [
        *[{"id": item["id"], "status": "done"} for item in manager.AUTOMATION_SEED_BACKLOG],
        *[{"id": item["id"], "status": "done"} for item in manager.CONTINUOUS_SAFE_BACKLOG[:1]],
    ]

    seeded = manager.ensure_automation_backlog([], completed_queue)

    assert seeded, "Manager must keep creating safe follow-up implementation tasks instead of stopping"
    assert seeded[0]["id"] == manager.CONTINUOUS_SAFE_BACKLOG[1]["id"]
    assert seeded[0]["run_operator_web_build"] is True
    assert seeded[0]["auto_commit"] is True


def test_manager_loads_continuous_safe_backlog_from_processor_harness(monkeypatch, tmp_path):
    manager = load_module(MANAGER_PATH, "manager_loop_continuous_file_under_test")
    continuous = tmp_path / "continuous_safe_backlog.json"
    continuous.write_text(
        json.dumps([
            {
                "id": "operator-web-planned-menus-test",
                "title": "계획 메뉴 자동 구현 테스트",
                "type": "write_file",
                "status": "pending",
                "path": "apps/operator-web/src/plannedMenus.ts",
                "content": "export const plannedMenus = [];\n",
                "run_pytest": True,
                "run_operator_web_build": True,
                "auto_commit": True,
            }
        ], ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(manager, "HARNESS_BACKLOG_PATH", tmp_path / "missing_static.json")
    monkeypatch.setattr(manager, "GENERATED_PLAN_BACKLOG_PATH", tmp_path / "missing_generated.json")
    monkeypatch.setattr(manager, "CONTINUOUS_SAFE_BACKLOG_PATH", continuous)

    seeded = manager.ensure_automation_backlog(
        [],
        [{"id": item["id"], "status": "done"} for item in manager.AUTOMATION_SEED_BACKLOG],
    )

    assert seeded[0]["id"] == "operator-web-planned-menus-test"
    assert seeded[0]["run_operator_web_build"] is True


def test_manager_reports_blocked_when_only_approval_work_remains(monkeypatch, tmp_path):
    manager = load_module(MANAGER_PATH, "manager_loop_blocked_under_test")
    monkeypatch.setattr(manager, "HARNESS_BACKLOG_PATH", tmp_path / "missing_static.json")
    monkeypatch.setattr(manager, "GENERATED_PLAN_BACKLOG_PATH", tmp_path / "missing_generated.json")
    monkeypatch.setattr(manager, "refresh_dynamic_safe_backlog", lambda: [])
    completed_queue = [
        *[{"id": item["id"], "status": "done"} for item in manager.AUTOMATION_SEED_BACKLOG],
        *[{"id": item["id"], "status": "done"} for item in manager.load_continuous_safe_backlog()],
    ]

    seeded = manager.ensure_automation_backlog([], completed_queue)

    assert seeded == []
    blocked = manager.build_blocked_status()
    assert blocked["user_action_required"] != "없음"
    assert "GPU" in blocked["blocked_items"][0]


def test_worker_runner_supports_append_text_once_and_write_file(tmp_path, monkeypatch):
    worker = load_module(WORKER_PATH, "worker_runner_under_test")
    monkeypatch.setattr(worker, "ROOT", tmp_path)
    monkeypatch.setattr(worker, "AUTONOMOUS_LOG_PATH", tmp_path / "사용자용_docs" / "worker_runner_autonomous_log.md")

    target = tmp_path / "사용자용_docs" / "automation.md"
    append_task = {
        "id": "automation-doc-append",
        "title": "append once",
        "type": "append_text_once",
        "path": "사용자용_docs/automation.md",
        "marker": "<!-- AUTO-AUTONOMY-SECTION -->",
        "text": "\n<!-- AUTO-AUTONOMY-SECTION -->\n자동화 구조 문서\n",
        "run_pytest": False,
        "auto_commit": False,
    }

    first = worker.execute_task(append_task)
    second = worker.execute_task(append_task)

    text = target.read_text(encoding="utf-8")
    assert text.count("AUTO-AUTONOMY-SECTION") == 1
    assert first["message"] == "append_text_once 적용 완료"
    assert second["message"] == "이미 반영됨"

    write_task = {
        "id": "automation-file-write",
        "title": "write file",
        "type": "write_file",
        "path": "사용자용_docs/generated_backlog.md",
        "content": "# 자동 생성 backlog\n",
        "overwrite": False,
        "run_pytest": False,
        "auto_commit": False,
    }
    result = worker.execute_task(write_task)
    assert result["modified_files"] == ["사용자용_docs/generated_backlog.md"]
    assert (tmp_path / "사용자용_docs" / "generated_backlog.md").read_text(encoding="utf-8") == "# 자동 생성 backlog\n"

    app_task = {
        "id": "operator-web-package",
        "title": "operator package",
        "type": "write_file",
        "path": "apps/operator-web/package.json",
        "content": "{\"scripts\":{\"test\":\"echo ok\"}}\n",
        "overwrite": True,
        "run_pytest": False,
        "auto_commit": False,
    }
    app_result = worker.execute_task(app_task)
    assert app_result["modified_files"] == ["apps/operator-web/package.json"]


def test_worker_verify_task_runs_operator_web_build_when_requested(monkeypatch):
    worker = load_module(WORKER_PATH, "worker_runner_build_verify_under_test")
    calls = []

    def fake_run_cmd(cmd, timeout=120):
        calls.append((cmd, timeout))
        return {"cmd": cmd, "exit_code": 0, "seconds": 0.1, "output": "ok"}

    monkeypatch.setattr(worker, "run_cmd", fake_run_cmd)

    result = worker.verify_task({"run_pytest": True, "run_operator_web_build": True})

    assert result["ok"] is True
    assert any(cmd[:3] == [str(worker.ROOT / ".venv" / "bin" / "python"), "-m", "pytest"] for cmd, _ in calls)
    assert any(cmd == ["npm", "--prefix", "apps/operator-web", "run", "build"] for cmd, _ in calls)


def test_worker_idle_status_keeps_last_result_evidence(tmp_path, monkeypatch):
    worker = load_module(WORKER_PATH, "worker_runner_idle_status_under_test")
    monkeypatch.setattr(worker, "ROOT", tmp_path)
    monkeypatch.setattr(worker, "STATUS_PATH", tmp_path / "runtime" / "worker_runner_status.json")

    last_result = {"modified_files": ["사용자용_docs/auto_implementation_backlog.md"], "message": "write_file 적용 완료"}
    worker.write_status("구현 작업 완료", {"id": "automation-file-write", "title": "write file"}, last_result)
    worker.write_status("대기: pending 실제 구현 작업 없음", None)

    status = json.loads((tmp_path / "runtime" / "worker_runner_status.json").read_text(encoding="utf-8"))
    assert status["last_result"] == last_result
    assert status["last_completed_task"]["id"] == "automation-file-write"
