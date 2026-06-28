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


def test_ops_summary_reports_processor_level_realtime_work(tmp_path):
    module = load_main_module()
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)

    response = client.get("/api/ops/summary")
    assert response.status_code == 200
    data = response.json()
    assert data["current_work"] == "작업 현황 대시보드: worker 세부 작업 실시간 표시 구현"
    assert data["gpu"]["status"] == "꺼짐"
    assert data["camera_gate"]["status"] == "대기"
    assert data["audit"]["status"] == "worker 상세 표시 검증 대기"
    assert data["live_refresh_seconds"] == 5
    assert data["last_checked_at"]

    processors = {item["id"]: item for item in data["processors"]}
    assert {"manager", "worker", "watcher", "auditor"}.issubset(processors)
    worker = processors["worker"]
    assert worker["state"] == "직접 작업 중"
    assert "/ops > 프로세서별 실시간 작업 > Worker 카드" in worker["screen_area"]
    assert "로그인 화면 작업" in worker["detail"]
    assert "세부 작업 위치" in worker["focus"] or "정확한 화면" in worker["focus"]
    assert isinstance(worker["elapsed_minutes"], int)
    assert worker["last_checked_at"] == data["last_checked_at"]


def test_ops_page_renders_processor_cards_and_live_polling(tmp_path):
    module = load_main_module()
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)
    login = client.post("/api/login", json={"username": "staff001", "password": "RoadCCTV03!"})
    assert login.status_code == 200

    ops = client.get("/ops")
    assert ops.status_code == 200
    assert "프로세서별 실시간 작업" in ops.text
    assert "Worker / 구현자" in ops.text
    assert "화면/구역" in ops.text
    assert "세부 작업" in ops.text
    assert "화면 새로고침 없이 5초마다 확인" in ops.text
    assert "setInterval(tickElapsedLabels, 1000)" in ops.text
    assert "setInterval(refreshOpsSummary, 5000)" in ops.text
    assert "fetch('/api/ops/summary'" in ops.text
