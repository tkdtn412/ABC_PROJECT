import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GENERATOR_PATH = ROOT / "scripts" / "continuous_backlog_generator.py"
MANAGER_PATH = ROOT / "scripts" / "manager_loop.py"


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_continuous_generator_adds_missing_safe_tasks(tmp_path, monkeypatch):
    generator = load_module(GENERATOR_PATH, "continuous_generator_under_test")
    cpu_main = tmp_path / "main.py"
    app_tsx = tmp_path / "App.tsx"
    settings = tmp_path / "settings_model.ts"
    cameras = tmp_path / "camera_model.ts"
    workflow = tmp_path / "workflow_model.ts"
    styles = tmp_path / "styles.css"
    test_path = tmp_path / "test_settings_workflow_api.py"
    backlog_path = tmp_path / "continuous_safe_backlog.json"

    cpu_main.write_text('    @app.get("/api/staff/bootstrap-credentials")\n    def bootstrap_credentials() -> dict[str, Any]:\n', encoding="utf-8")
    app_tsx.write_text('import { actionHistory } from "./actionHistory";\n        </section>\n      </aside>', encoding="utf-8")
    for path in (settings, cameras, workflow):
        path.write_text("export const data = [];\n", encoding="utf-8")
    styles.write_text("", encoding="utf-8")
    backlog_path.write_text("[]", encoding="utf-8")

    monkeypatch.setattr(generator, "CPU_MAIN_PATH", cpu_main)
    monkeypatch.setattr(generator, "APP_TSX_PATH", app_tsx)
    monkeypatch.setattr(generator, "SETTINGS_MODEL_PATH", settings)
    monkeypatch.setattr(generator, "CAMERA_MODEL_PATH", cameras)
    monkeypatch.setattr(generator, "WORKFLOW_MODEL_PATH", workflow)
    monkeypatch.setattr(generator, "SETTINGS_API_TEST_PATH", test_path)
    monkeypatch.setattr(generator, "ROOT", tmp_path)

    added = generator.refresh_continuous_backlog(backlog_path)
    ids = {task["id"] for task in added}

    assert "cpu-api-settings-workflow-endpoints" in ids
    assert "cpu-api-settings-workflow-tests" in ids
    assert "operator-web-render-settings-camera-workflow" in ids
    assert "operator-web-settings-camera-workflow-styles" in ids
    persisted = json.loads(backlog_path.read_text(encoding="utf-8"))
    assert len(persisted) == len(added)


def test_manager_invokes_dynamic_generator_before_blocking(monkeypatch, tmp_path):
    manager = load_module(MANAGER_PATH, "manager_dynamic_generator_under_test")
    monkeypatch.setattr(manager, "HARNESS_BACKLOG_PATH", tmp_path / "missing_static.json")
    monkeypatch.setattr(manager, "GENERATED_PLAN_BACKLOG_PATH", tmp_path / "missing_generated.json")
    monkeypatch.setattr(manager, "CONTINUOUS_SAFE_BACKLOG_PATH", tmp_path / "continuous_safe_backlog.json")

    def fake_refresh():
        manager.CONTINUOUS_SAFE_BACKLOG_PATH.write_text(
            json.dumps([
                {
                    "id": "dynamic-safe-task",
                    "title": "동적 안전 작업",
                    "type": "write_file",
                    "status": "pending",
                    "path": "사용자용_docs/dynamic.md",
                    "content": "# dynamic\n",
                    "run_pytest": True,
                    "auto_commit": True,
                }
            ], ensure_ascii=False),
            encoding="utf-8",
        )
        return ["dynamic-safe-task"]

    monkeypatch.setattr(manager, "refresh_dynamic_safe_backlog", fake_refresh)
    completed_queue = [
        *[{"id": item["id"], "status": "done"} for item in manager.AUTOMATION_SEED_BACKLOG],
        *[{"id": item["id"], "status": "done"} for item in manager.CONTINUOUS_SAFE_BACKLOG],
    ]

    seeded = manager.ensure_automation_backlog([], completed_queue)

    assert seeded[0]["id"] == "dynamic-safe-task"
