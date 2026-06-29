import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient

APP_PATH = Path(__file__).resolve().parents[2] / "apps" / "cpu-api" / "app" / "main.py"


def load_main_module():
    spec = importlib.util.spec_from_file_location("cpu_api_events_main", APP_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_events_and_camera_menu_api(tmp_path):
    module = load_main_module()
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)

    events = client.get("/api/events")
    assert events.status_code == 200
    assert events.json()["events"][0]["id"] == "EVT-001"

    stats = client.get("/api/events/stats")
    assert stats.status_code == 200
    assert stats.json()["total"] == 2
    assert stats.json()["by_risk"]["높음"] == 1
    assert stats.json()["viewer_url"] == "/operator"

    action = client.post("/api/events/EVT-001/actions", json={"decision": "hold"})
    assert action.status_code == 200
    assert action.json()["ok"] is True

    cameras = client.get("/api/cameras")
    assert cameras.status_code == 200
    assert cameras.json()["cameras"][0]["camera_id"] == "CAM-001"
