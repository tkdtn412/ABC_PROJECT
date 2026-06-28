import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MANAGER_PATH = ROOT / "scripts" / "manager_loop.py"
BACKGROUND_PATH = ROOT / "scripts" / "background_processor.py"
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
