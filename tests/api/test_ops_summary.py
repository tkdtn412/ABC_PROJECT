import importlib.util
import json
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


def test_ops_summary_does_not_claim_worker_active_without_status_file(tmp_path):
    module = load_main_module()
    setattr(module, "PROCESSOR_STATUS_PATH", tmp_path / "missing_processor_status.json")
    setattr(module, "CAMERA_STATUS_PATH", tmp_path / "missing_camera_status.json")
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)

    response = client.get("/api/ops/summary")
    assert response.status_code == 200
    data = response.json()
    assert data["current_work"] == "상시 Worker/Auditor 상태 확인 대기"
    assert data["status"] == "주의: 자동 작업 루프 미확인"
    assert data["gpu"]["status"] == "꺼짐"
    assert data["camera_gate"]["status"] == "대기"
    assert data["audit"]["status"] == "자동 검증 루프 미확인"
    assert data["live_refresh_seconds"] == 5

    processors = {item["id"]: item for item in data["processors"]}
    assert {"manager", "worker", "watcher", "auditor"}.issubset(processors)
    assert processors["worker"]["state"] == "작업 루프 미확인"
    assert "직접 작업 중" not in processors["worker"]["state"]
    assert "근거가 없으면" in processors["worker"]["detail"]


def test_ops_summary_uses_real_background_processor_status_file(tmp_path):
    module = load_main_module()
    status_path = tmp_path / "processor_status.json"
    setattr(module, "PROCESSOR_STATUS_PATH", status_path)
    status_path.write_text(
        json.dumps(
            {
                "current_work": "운영 상태판 사실성 보정 및 자동 검증 루프 유지",
                "current_goal": "대시보드 사실성 유지",
                "status": "상시 자동 작업 중",
                "updated_at": "2026-06-28T18:00:00+00:00",
                "task_started_at": "2026-06-28T18:00:00+00:00",
                "task_estimated_end_at": "2026-06-28T18:05:00+00:00",
                "next_work": "다음 성과 작업",
                "user_action_required": "없음",
                "live_refresh_seconds": 5,
                "gpu": {"status": "꺼짐", "remaining_minutes": 0},
                "camera_gate": {"status": "대기", "target": "1920x1080 30fps"},
                "audit": {"status": "검증 통과"},
                "processors": [
                    {
                        "id": "check_worker",
                        "name": "Check Worker / 점검 Worker",
                        "state": "성과 작업 진행 중",
                        "focus": "운영 상태판 사실성 보정",
                        "screen_area": "/ops",
                        "detail": "테스트/상태 점검 담당",
                        "started_at": "2026-06-28T18:00:00+00:00",
                        "elapsed_minutes": 0,
                        "elapsed_seconds": 0,
                        "last_checked_at": "2026-06-28T18:00:00+00:00",
                        "evidence": "processor_status.json",
                    },
                    {
                        "id": "worker_runner",
                        "name": "Worker Runner / 구현 Worker",
                        "state": "구현 작업 중",
                        "focus": "실제 파일 수정 작업",
                        "screen_area": "사용자용_docs/worker_runner_autonomous_log.md",
                        "detail": "유일한 자동 파일 수정 프로세스",
                        "started_at": "2026-06-28T18:00:00+00:00",
                        "elapsed_minutes": 0,
                        "elapsed_seconds": 0,
                        "last_checked_at": "2026-06-28T18:00:00+00:00",
                        "evidence": "worker_runner_status.json",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)

    response = client.get("/api/ops/summary")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "상시 자동 작업 중"
    assert data["audit"]["status"] == "검증 통과"
    processors = {item["id"]: item for item in data["processors"]}
    assert processors["check_worker"]["state"] == "성과 작업 진행 중"
    assert processors["worker_runner"]["state"] == "구현 작업 중"
    assert data["last_checked_at"] == "2026-06-28T18:00:00+00:00"
    assert data["task_estimated_end_at"] == "2026-06-28T18:05:00+00:00"
    assert data["next_work"] == "다음 성과 작업"


def test_ops_page_renders_processor_cards_and_live_polling(tmp_path):
    module = load_main_module()
    setattr(module, "PROCESSOR_STATUS_PATH", tmp_path / "missing_processor_status.json")
    app = module.create_app(db_path=str(tmp_path / "staff.db"))
    client = TestClient(app)
    login = client.post("/api/login", json={"username": "staff001", "password": "RoadCCTV03!"})
    assert login.status_code == 200

    ops = client.get("/ops")
    assert ops.status_code == 200
    assert "프로세서별 실시간 작업" in ops.text
    assert "Worker / 구현자" in ops.text
    assert "작업 루프 미확인" in ops.text
    assert "화면/구역" in ops.text
    assert "세부 작업" in ops.text
    assert "자동개발 수준" in ops.text
    assert "제한적 자동 개발자" in ops.text
    assert "문서 추가" in ops.text
    assert "파일 생성" in ops.text
    assert "자동 작업 큐" in ops.text
    assert "자동 seed backlog" in ops.text
    assert "Manager Loop" in ops.text
    assert "화면 새로고침 없이 5초마다 확인" in ops.text
    assert "전환 예정 시각" in ops.text
    assert "다음 작업" in ops.text
    assert "KST" in ops.text
    assert "T18:00:00+00:00" not in ops.text
    assert "setInterval(tickElapsedLabels, 1000)" in ops.text
    assert "setInterval(refreshOpsSummary, 5000)" in ops.text
    assert "fetch('/api/ops/summary'" in ops.text
