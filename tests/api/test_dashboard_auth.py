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


def test_seeded_staff_can_login_and_view_both_dashboards(tmp_path):
    module = load_main_module()
    db_path = tmp_path / "staff.db"
    app = module.create_app(db_path=str(db_path))
    client = TestClient(app)

    login = client.post(
        "/api/login",
        json={"username": "staff001", "password": "RoadCCTV03!"},
    )
    assert login.status_code == 200
    assert login.json()["user"]["username"] == "staff001"
    assert login.json()["user"]["role"] == "operator"

    operator = client.get("/operator")
    ops = client.get("/ops")
    assert operator.status_code == 200
    assert ops.status_code == 200
    assert "관제사 지도 메인" in operator.text
    assert "운영 핵심 상태판" in ops.text


def test_wrong_password_is_rejected(tmp_path):
    module = load_main_module()
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)

    response = client.post(
        "/api/login",
        json={"username": "staff001", "password": "wrong"},
    )
    assert response.status_code == 401
