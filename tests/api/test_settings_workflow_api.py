import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient

APP_PATH = Path(__file__).resolve().parents[2] / "apps" / "cpu-api" / "app" / "main.py"


def load_main_module():
    spec = importlib.util.spec_from_file_location("cpu_api_settings_main", APP_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_settings_and_workflow_api(tmp_path):
    module = load_main_module()
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)

    settings = client.get("/api/settings/jurisdictions")
    assert settings.status_code == 200
    assert settings.json()["jurisdictions"][0]["id"] == "JUR-001"

    created = client.post("/api/settings/jurisdictions", json={"id": "JUR-003", "name": "테스트"})
    assert created.status_code == 200
    assert created.json()["ok"] is True

    workflow = client.get("/api/workflow")
    assert workflow.status_code == 200
    assert "관제사 최종 선택" in workflow.json()["steps"]
