import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient

APP_PATH = Path(__file__).resolve().parents[2] / "apps" / "cpu-api" / "app" / "main.py"


def load_main_module():
    spec = importlib.util.spec_from_file_location("cpu_api_operator_visibility_main", APP_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_operator_dashboard_shows_camera_registration_and_event_stats(tmp_path):
    module = load_main_module()
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)

    login = client.post("/login", data={"username": "staff001", "password": "RoadCCTV03!"}, follow_redirects=False)
    assert login.status_code == 303

    response = client.get("/operator")
    assert response.status_code == 200
    html = response.text
    assert "카메라 등록/조회" in html
    assert "POST /api/cameras" in html
    assert "GET /api/cameras" in html
    assert "이벤트 조회/통계" in html
    assert "GET /api/events/stats" in html
    assert "총 이벤트" in html
