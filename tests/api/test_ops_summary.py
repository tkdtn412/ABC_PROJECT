import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient


APP_PATH = Path(__file__).resolve().parents[2] / "apps" / "cpu-api" / "app" / "main.py"


def load_main_module():
    spec = importlib.util.spec_from_file_location("cpu_api_main", APP_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ops_summary_reports_clean_03_start_state(tmp_path):
    module = load_main_module()
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)

    response = client.get("/api/ops/summary")
    assert response.status_code == 200
    data = response.json()
    assert data["current_work"] == "0.3 신규 하네스 시작"
    assert data["gpu"]["status"] == "꺼짐"
    assert data["camera_gate"]["status"] == "대기"
    assert data["audit"]["status"] == "초기 검증 대기"
