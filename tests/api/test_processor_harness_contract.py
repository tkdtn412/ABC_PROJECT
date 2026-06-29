import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANAGER_PATH = ROOT / "scripts" / "manager_loop.py"
BACKGROUND_PATH = ROOT / "scripts" / "background_processor.py"
GENERATOR_PATH = ROOT / "scripts" / "harness_task_generator.py"
HARNESS_DIR = ROOT / "사용자용_docs" / "processor_harness"


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_processor_harness_has_machine_first_contract_files():
    required = [
        HARNESS_DIR / "00_README.md",
        HARNESS_DIR / "01_processor_contract.md",
        HARNESS_DIR / "02_task_schema.md",
        HARNESS_DIR / "03_conflict_prevention.md",
        HARNESS_DIR / "04_restart_and_verification.md",
        HARNESS_DIR / "harness_config.json",
        HARNESS_DIR / "autonomous_backlog.json",
        HARNESS_DIR / "generated_plan_backlog.json",
    ]
    for path in required:
        assert path.exists(), f"missing processor harness file: {path}"

    index = (HARNESS_DIR / "00_README.md").read_text(encoding="utf-8")
    assert "SOURCE_OF_TRUTH" in index
    assert "plan_0_3.md" in index
    assert "EXECUTION_LAYER" in index
    assert "processor_harness" in index
    assert "문서충돌 방지" in index

    config = json.loads((HARNESS_DIR / "harness_config.json").read_text(encoding="utf-8"))
    assert config["schema_version"] == 1
    assert config["source_of_truth"] == "사용자용_docs/plan_0_3.md"
    assert config["execution_layer"] == "사용자용_docs/processor_harness/"
    assert config["language_policy"]["machine_keys"] == "english_snake_case"
    assert config["language_policy"]["human_reports"] == "ko-KR"
    assert config["conflict_policy"]["supersedes_old_ai_docs"] is True
    assert "사용자용_docs/processor_harness/" in config["allowed_doc_paths"]
    assert config["plan_task_generator"]["script"] == "scripts/harness_task_generator.py"
    assert config["plan_task_generator"]["output"] == "사용자용_docs/processor_harness/generated_plan_backlog.json"


def test_manager_loads_autonomous_backlog_from_processor_harness(monkeypatch, tmp_path):
    manager = load_module(MANAGER_PATH, "manager_loop_harness_contract")
    harness_dir = tmp_path / "사용자용_docs" / "processor_harness"
    harness_dir.mkdir(parents=True)
    backlog_path = harness_dir / "autonomous_backlog.json"
    backlog_path.write_text(
        json.dumps(
            [
                {
                    "id": "harness-test-task",
                    "title": "하네스 테스트 작업",
                    "type": "write_file",
                    "goal": "하네스 backlog 로딩 확인",
                    "status": "pending",
                    "path": "사용자용_docs/harness_test.md",
                    "content": "ok",
                    "overwrite": False,
                    "run_pytest": True,
                    "auto_commit": True,
                    "commit_message": "Harness test task",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(manager, "ROOT", tmp_path)
    monkeypatch.setattr(manager, "HARNESS_BACKLOG_PATH", backlog_path)

    loaded = manager.load_harness_seed_backlog()
    seeded = manager.ensure_automation_backlog([], [])

    assert loaded[0]["id"] == "harness-test-task"
    assert seeded[0]["id"] == "harness-test-task"


def test_background_processor_idle_worker_separates_current_state_from_last_completed(monkeypatch):
    background = load_module(BACKGROUND_PATH, "background_processor_idle_worker_contract")
    monkeypatch.setattr(background, "http_status", lambda path: {"ok": True, "status": 200, "ms": 1})
    monkeypatch.setattr(background, "port_open", lambda host, port: True)
    monkeypatch.setattr(background, "load_manager_loop_status", lambda: {"state": "대기: 자동 seed backlog 모두 완료"})
    monkeypatch.setattr(background, "load_harness_config", lambda: {"source_of_truth": "사용자용_docs/plan_0_3.md"})
    monkeypatch.setattr(
        background,
        "load_worker_runner_status",
        lambda: {
            "state": "대기: pending 실제 구현 작업 없음",
            "note": "현재는 제한적 자동 개발자",
            "current_task": None,
            "last_completed_task": {"id": "plan-next-operator-web-scaffold", "title": "첫 React/Vite 관제 화면 scaffold 실행 문서 생성"},
            "last_result": {"modified_files": ["사용자용_docs/processor_harness/generated/operator_web_scaffold.md"]},
            "updated_at": "2026-06-29T00:00:00+00:00",
        },
    )

    status = background.build_status(1, {"ok": True, "output": "ok"})
    worker = next(item for item in status["processors"] if item["id"] == "worker_runner")

    assert worker["focus"] == "대기: pending 실제 구현 작업 없음"
    assert "현재 작업 없음" in worker["detail"]
    assert "마지막 완료" in worker["evidence"]
    assert "수정 파일" not in worker["detail"]


def test_background_audit_runs_api_tests_and_operator_web_build(monkeypatch, tmp_path):
    background = load_module(BACKGROUND_PATH, "background_processor_audit_build_contract")
    package = tmp_path / "apps" / "operator-web" / "package.json"
    package.parent.mkdir(parents=True)
    package.write_text("{}", encoding="utf-8")
    calls = []

    class Proc:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(cmd, cwd, text, capture_output, timeout):
        calls.append(cmd)
        return Proc()

    monkeypatch.setattr(background, "ROOT", tmp_path)
    monkeypatch.setattr(background.subprocess, "run", fake_run)

    audit = background.run_audit()

    assert audit["ok"] is True
    assert any("pytest" in cmd for cmd in calls)
    assert ["npm", "--prefix", "apps/operator-web", "run", "build"] in calls
    assert audit["operator_web_build"]["ok"] is True


def test_background_processor_exposes_harness_contract_in_status(tmp_path, monkeypatch):
    background = load_module(BACKGROUND_PATH, "background_processor_harness_contract")
    harness_dir = tmp_path / "사용자용_docs" / "processor_harness"
    harness_dir.mkdir(parents=True)
    config_path = harness_dir / "harness_config.json"
    config_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source_of_truth": "사용자용_docs/plan_0_3.md",
                "execution_layer": "사용자용_docs/processor_harness/",
                "conflict_policy": {"supersedes_old_ai_docs": True},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(background, "HARNESS_CONFIG_PATH", config_path)
    monkeypatch.setattr(background, "http_status", lambda path: {"ok": True, "status": 200, "ms": 1})
    monkeypatch.setattr(background, "port_open", lambda host, port: True)
    monkeypatch.setattr(background, "load_worker_runner_status", lambda: {"state": "대기", "note": "ok"})
    monkeypatch.setattr(background, "load_manager_loop_status", lambda: {"state": "대기"})

    status = background.build_status(1, {"ok": True, "output": "ok"})

    assert status["harness"]["source_of_truth"] == "사용자용_docs/plan_0_3.md"
    assert status["harness"]["execution_layer"] == "사용자용_docs/processor_harness/"
    assert status["harness"]["conflict_policy"]["supersedes_old_ai_docs"] is True


def test_plan_task_generator_extracts_next_steps_into_safe_worker_tasks(tmp_path, monkeypatch):
    generator = load_module(GENERATOR_PATH, "harness_task_generator_under_test")
    plan = tmp_path / "사용자용_docs" / "plan_0_3.md"
    output = tmp_path / "사용자용_docs" / "processor_harness" / "generated_plan_backlog.json"
    plan.parent.mkdir(parents=True)
    plan.write_text(
        """
# plan
## 18. 다음 단계 제안
추천 다음 작업:
```text
1. 구현용 디렉터리/파일 구조 생성
2. .gitignore / .env.example / README 초안 작성
3. PostgreSQL schema 초안 작성
4. API contract 초안 작성
5. 첫 React/Vite 관제 화면 scaffold 작성
```
""".strip(),
        encoding="utf-8",
    )

    tasks = generator.generate_plan_backlog(plan, output)

    assert output.exists()
    assert len(tasks) >= 5
    assert tasks[0]["id"] == "plan-next-implementation-structure"
    assert tasks[0]["type"] == "write_file"
    assert tasks[0]["path"].startswith("사용자용_docs/processor_harness/generated/")
    assert all(task["run_pytest"] is True for task in tasks)
    assert all(task["auto_commit"] is True for task in tasks)


def test_manager_uses_generated_plan_backlog_after_static_backlog_done(monkeypatch, tmp_path):
    manager = load_module(MANAGER_PATH, "manager_loop_generated_plan_contract")
    harness_dir = tmp_path / "사용자용_docs" / "processor_harness"
    harness_dir.mkdir(parents=True)
    static_path = harness_dir / "autonomous_backlog.json"
    generated_path = harness_dir / "generated_plan_backlog.json"
    static_path.write_text("[]", encoding="utf-8")
    generated_path.write_text(
        json.dumps(
            [
                {
                    "id": "plan-next-api-contract",
                    "title": "API contract 초안 작성",
                    "type": "write_file",
                    "goal": "계획서 다음 단계에서 API contract를 실행 문서로 분리",
                    "status": "pending",
                    "path": "사용자용_docs/processor_harness/generated/api_contract.md",
                    "content": "# API contract\n",
                    "overwrite": False,
                    "run_pytest": True,
                    "auto_commit": True,
                    "commit_message": "Generate API contract task doc",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(manager, "HARNESS_BACKLOG_PATH", static_path)
    monkeypatch.setattr(manager, "GENERATED_PLAN_BACKLOG_PATH", generated_path)

    seeded = manager.ensure_automation_backlog([], [])

    assert seeded[0]["id"] == "plan-next-api-contract"
