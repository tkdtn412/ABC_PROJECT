import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient

APP_PATH = Path(__file__).resolve().parents[2] / "apps" / "cpu-api" / "app" / "main.py"


def load_main_module():
    spec = importlib.util.spec_from_file_location("cpu_api_operator_readiness_main", APP_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_operator_page_shows_prepared_but_blocked_gpu_and_camera_status(tmp_path):
    module = load_main_module()
    app = module.create_app(db_path=str(tmp_path / "abc.db"))
    client = TestClient(app)
    login = client.post("/api/login", json={"username": "staff001", "password": "RoadCCTV03!"})
    assert login.status_code == 200

    page = client.get("/operator")
    assert page.status_code == 200
    assert "준비 완료 · 실제 연결 전" in page.text
    assert "GPU YOLO 분석" in page.text
    assert "보류: 사용자 승인 전 실제 GPU/YOLO 실행 안 함" in page.text
    assert "카메라 연결" in page.text
    assert "보류: 실제 노트북 sender 연결 전" in page.text
    assert "영상 수신 성공" not in page.text
    assert "YOLO 실행 중" not in page.text
