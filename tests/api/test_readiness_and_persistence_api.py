import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient

APP_PATH = Path(__file__).resolve().parents[2] / "apps" / "cpu-api" / "app" / "main.py"


def load_main_module():
    spec = importlib.util.spec_from_file_location("cpu_api_readiness_main", APP_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gpu_and_camera_readiness_are_explicitly_prepared_but_not_started(tmp_path):
    module = load_main_module()
    app = module.create_app(db_path=str(tmp_path / "abc.db"))
    client = TestClient(app)

    gpu = client.get("/api/gpu/readiness")
    assert gpu.status_code == 200
    gpu_data = gpu.json()
    assert gpu_data["instance_id"] == "i-0c3f2f455c206e6ae"
    assert gpu_data["instance_type"] == "g5.2xlarge"
    assert gpu_data["state"] == "stopped"
    assert gpu_data["yolo_analysis"] == "보류: 사용자 승인 전 실제 GPU/YOLO 실행 안 함"
    assert gpu_data["max_session_minutes"] == 60
    assert gpu_data["next_allowed_step"] == "사용자 승인 후 GPU 시작 및 nvidia-smi 확인"

    camera = client.get("/api/camera/readiness")
    assert camera.status_code == 200
    camera_data = camera.json()
    assert camera_data["actual_camera_connection"] == "보류: 실제 노트북 sender 연결 전"
    assert camera_data["server_receive_endpoint"] == "/api/camera/frame"
    assert camera_data["dashboard_status_endpoint"] == "/api/camera/status"
    assert camera_data["gate_target"] == "1920x1080 30fps duplicate 0 latency <=100ms"
    assert camera_data["safe_to_implement_without_camera"] is True


def test_camera_registry_persists_metadata_without_claiming_connection(tmp_path):
    module = load_main_module()
    app = module.create_app(db_path=str(tmp_path / "abc.db"))
    client = TestClient(app)

    created = client.post(
        "/api/cameras",
        json={
            "camera_id": "CAM-TEST-002",
            "name": "테스트 노트북 카메라",
            "location": "현장 노트북",
            "owner": "field-laptop",
            "target": "1920x1080 30fps",
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["ok"] is True
    assert body["camera"]["camera_id"] == "CAM-TEST-002"
    assert body["camera"]["connection_status"] == "등록됨 · 실제 연결 전"

    cameras = client.get("/api/cameras").json()["cameras"]
    registered = {item["camera_id"]: item for item in cameras}
    assert "CAM-TEST-002" in registered
    assert registered["CAM-TEST-002"]["name"] == "테스트 노트북 카메라"
    assert registered["CAM-TEST-002"]["sender"]["gate"]["status"] == "대기"


def test_operator_actions_are_persisted_and_listable(tmp_path):
    module = load_main_module()
    app = module.create_app(db_path=str(tmp_path / "abc.db"))
    client = TestClient(app)

    action = client.post(
        "/api/events/EVT-001/actions",
        json={"operator": "staff001", "decision": "hold", "note": "카메라 연결 전 보류"},
    )
    assert action.status_code == 200
    assert action.json()["ok"] is True

    actions = client.get("/api/events/EVT-001/actions")
    assert actions.status_code == 200
    rows = actions.json()["actions"]
    assert rows[0]["event_id"] == "EVT-001"
    assert rows[0]["operator"] == "staff001"
    assert rows[0]["decision"] == "hold"
    assert rows[0]["note"] == "카메라 연결 전 보류"
