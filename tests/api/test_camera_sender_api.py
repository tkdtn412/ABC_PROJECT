import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient

APP_PATH = Path(__file__).resolve().parents[2] / "apps" / "cpu-api" / "app" / "main.py"


def load_main_module():
    spec = importlib.util.spec_from_file_location("cpu_api_camera_main", APP_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_camera_sender_frame_updates_gate_status(tmp_path):
    module = load_main_module()
    setattr(module, "CAMERA_STATUS_PATH", tmp_path / "camera_status.json")
    setattr(module, "PROCESSOR_STATUS_PATH", tmp_path / "missing_processor_status.json")
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)

    response = client.post(
        "/api/camera/frame",
        json={
            "camera_id": "CAM-001",
            "frame_id": "frame-0001",
            "width": 1920,
            "height": 1080,
            "fps": 30.0,
            "latency_ms": 70,
            "duplicate_count": 0,
            "source": "notebook-sender",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["gate"]["status"] == "통과"
    assert data["gate"]["camera_id"] == "CAM-001"

    summary = client.get("/api/ops/summary").json()
    assert summary["camera_gate"]["status"] == "통과"
    assert summary["camera_gate"]["metrics"]["latency_ms"] == 70


def test_camera_sender_frame_fails_gate_when_metrics_are_low(tmp_path):
    module = load_main_module()
    setattr(module, "CAMERA_STATUS_PATH", tmp_path / "camera_status.json")
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)

    response = client.post(
        "/api/camera/frame",
        json={
            "camera_id": "CAM-001",
            "frame_id": "frame-0002",
            "width": 1280,
            "height": 720,
            "fps": 12.0,
            "latency_ms": 180,
            "duplicate_count": 2,
        },
    )

    assert response.status_code == 200
    gate = response.json()["gate"]
    assert gate["status"] == "미통과"
    assert "resolution" in gate["failed_checks"]
    assert "fps" in gate["failed_checks"]
    assert "latency" in gate["failed_checks"]
    assert "duplicate" in gate["failed_checks"]
