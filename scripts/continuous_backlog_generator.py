from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BACKLOG_PATH = ROOT / "사용자용_docs" / "processor_harness" / "continuous_safe_backlog.json"
CPU_MAIN_PATH = ROOT / "apps" / "cpu-api" / "app" / "main.py"
APP_TSX_PATH = ROOT / "apps" / "operator-web" / "src" / "App.tsx"
SETTINGS_MODEL_PATH = ROOT / "apps" / "operator-web" / "src" / "settings_model.ts"
CAMERA_MODEL_PATH = ROOT / "apps" / "operator-web" / "src" / "camera_model.ts"
WORKFLOW_MODEL_PATH = ROOT / "apps" / "operator-web" / "src" / "workflow_model.ts"
SETTINGS_API_TEST_PATH = ROOT / "tests" / "api" / "test_settings_workflow_api.py"


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def load_backlog(path: Path = BACKLOG_PATH) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"continuous backlog must be a list: {path}")
    return [item for item in data if isinstance(item, dict)]


def save_backlog(tasks: list[dict[str, Any]], path: Path = BACKLOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")


def planned_safe_tasks() -> list[dict[str, Any]]:
    cpu_main = read_text(CPU_MAIN_PATH)
    app_tsx = read_text(APP_TSX_PATH)
    tasks: list[dict[str, Any]] = []

    if '@app.get("/api/settings/jurisdictions")' not in cpu_main:
        tasks.append(
            {
                "id": "cpu-api-settings-workflow-endpoints",
                "title": "설정/관제 workflow API endpoint 추가",
                "type": "safe_patch",
                "goal": "관리자 설정과 관제 처리 흐름 메뉴를 CPU API로 연결",
                "status": "pending",
                "run_pytest": True,
                "auto_commit": True,
                "commit_message": "Add settings and workflow APIs",
                "patches": [
                    {
                        "path": "apps/cpu-api/app/main.py",
                        "old": "    @app.get(\"/api/staff/bootstrap-credentials\")\n    def bootstrap_credentials() -> dict[str, Any]:\n",
                        "new": "    @app.get(\"/api/settings/jurisdictions\")\n    def settings_jurisdictions() -> dict[str, Any]:\n        return {\n            \"jurisdictions\": [\n                {\"id\": \"JUR-001\", \"name\": \"강남 관할\", \"contact\": \"112\", \"priority\": \"높음\"},\n                {\"id\": \"JUR-002\", \"name\": \"올림픽대로 관할\", \"contact\": \"120\", \"priority\": \"중간\"},\n            ]\n        }\n\n    @app.post(\"/api/settings/jurisdictions\")\n    def create_settings_jurisdiction(payload: dict[str, Any]) -> dict[str, Any]:\n        return {\"ok\": True, \"jurisdiction\": payload, \"created_at\": utc_now()}\n\n    @app.get(\"/api/workflow\")\n    def workflow() -> dict[str, Any]:\n        return {\"steps\": [\"이벤트 선택\", \"영상/Gate 확인\", \"AI 추천 관할 확인\", \"관제사 최종 선택\", \"처리 이력 기록\"]}\n\n    @app.get(\"/api/staff/bootstrap-credentials\")\n    def bootstrap_credentials() -> dict[str, Any]:\n",
                    }
                ],
            }
        )

    if not SETTINGS_API_TEST_PATH.exists():
        tasks.append(
            {
                "id": "cpu-api-settings-workflow-tests",
                "title": "설정/관제 workflow API 테스트 추가",
                "type": "write_file",
                "goal": "사용자 도움 없는 API 메뉴 구현을 pytest로 검증",
                "status": "pending",
                "path": "tests/api/test_settings_workflow_api.py",
                "content": "import importlib.util\nfrom pathlib import Path\n\nfrom fastapi.testclient import TestClient\n\nAPP_PATH = Path(__file__).resolve().parents[2] / \"apps\" / \"cpu-api\" / \"app\" / \"main.py\"\n\n\ndef load_main_module():\n    spec = importlib.util.spec_from_file_location(\"cpu_api_settings_main\", APP_PATH)\n    assert spec is not None\n    assert spec.loader is not None\n    module = importlib.util.module_from_spec(spec)\n    spec.loader.exec_module(module)\n    return module\n\n\ndef test_settings_and_workflow_api(tmp_path):\n    module = load_main_module()\n    app = module.create_app(db_path=str(tmp_path / \"staff.db\"))\n    client = TestClient(app)\n\n    settings = client.get(\"/api/settings/jurisdictions\")\n    assert settings.status_code == 200\n    assert settings.json()[\"jurisdictions\"][0][\"id\"] == \"JUR-001\"\n\n    created = client.post(\"/api/settings/jurisdictions\", json={\"id\": \"JUR-003\", \"name\": \"테스트\"})\n    assert created.status_code == 200\n    assert created.json()[\"ok\"] is True\n\n    workflow = client.get(\"/api/workflow\")\n    assert workflow.status_code == 200\n    assert \"관제사 최종 선택\" in workflow.json()[\"steps\"]\n",
                "overwrite": False,
                "run_pytest": True,
                "auto_commit": True,
                "commit_message": "Test settings and workflow APIs",
            }
        )

    models_ready = SETTINGS_MODEL_PATH.exists() and CAMERA_MODEL_PATH.exists() and WORKFLOW_MODEL_PATH.exists()
    if models_ready and 'from "./settings_model"' not in app_tsx:
        tasks.append(
            {
                "id": "operator-web-render-settings-camera-workflow",
                "title": "설정/카메라/관제 workflow 패널 표시",
                "type": "safe_patch",
                "goal": "계획 메뉴가 단순 목록이 아니라 실제 관제사 대시보드 패널로 이어지게 표시",
                "status": "pending",
                "run_pytest": True,
                "run_operator_web_build": True,
                "auto_commit": True,
                "commit_message": "Render settings camera workflow panels",
                "patches": [
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "import { actionHistory } from \"./actionHistory\";\n",
                        "new": "import { actionHistory } from \"./actionHistory\";\nimport { cameraRegistry } from \"./camera_model\";\nimport { jurisdictionSettings } from \"./settings_model\";\nimport { operatorWorkflow } from \"./workflow_model\";\n",
                    },
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "        </section>\n      </aside>",
                        "new": "        </section>\n        <section className=\"ops-grid\" aria-label=\"카메라 설정 관제 흐름\">\n          <div>\n            <h2>카메라</h2>\n            {cameraRegistry.map((camera) => (\n              <p key={camera.id}><strong>{camera.name}</strong> · {camera.status} · {camera.target}</p>\n            ))}\n          </div>\n          <div>\n            <h2>관할 설정</h2>\n            {jurisdictionSettings.map((item) => (\n              <p key={item.id}><strong>{item.name}</strong> · {item.contact} · {item.priority}</p>\n            ))}\n          </div>\n          <div>\n            <h2>관제 흐름</h2>\n            <ol>{operatorWorkflow.map((step) => <li key={step}>{step}</li>)}</ol>\n          </div>\n        </section>\n      </aside>",
                    },
                ],
            }
        )

    if models_ready and "/* AUTO-OPS-GRID */" not in read_text(ROOT / "apps" / "operator-web" / "src" / "styles.css"):
        tasks.append(
            {
                "id": "operator-web-settings-camera-workflow-styles",
                "title": "설정/카메라/workflow 패널 스타일 추가",
                "type": "append_text_once",
                "goal": "추가된 관제사 대시보드 패널을 화면에서 구분 가능하게 표시",
                "status": "pending",
                "path": "apps/operator-web/src/styles.css",
                "marker": "/* AUTO-OPS-GRID */",
                "text": "\n/* AUTO-OPS-GRID */\n.ops-grid { display: grid; gap: 12px; margin-top: 16px; }\n.ops-grid > div { padding: 14px; border-radius: 14px; background: #0b1d33; border: 1px solid #1d4ed8; }\n.ops-grid h2 { margin: 0 0 8px; font-size: 16px; color: #93c5fd; }\n.ops-grid p, .ops-grid li { color: #dbeafe; margin: 6px 0; }\n",
                "run_pytest": True,
                "run_operator_web_build": True,
                "auto_commit": True,
                "commit_message": "Style settings camera workflow panels",
            }
        )

    if 'fetch("/api/events")' not in app_tsx and "const [summary, setSummary] = useState<OpsSummary | null>(null);" in app_tsx:
        tasks.append(
            {
                "id": "operator-web-fetch-events-api",
                "title": "관제 이벤트 목록을 /api/events에서 갱신",
                "type": "safe_patch",
                "goal": "이벤트 메뉴가 정적 모델만 보지 않고 CPU API 응답을 읽도록 연결",
                "status": "pending",
                "run_pytest": True,
                "run_operator_web_build": True,
                "auto_commit": True,
                "commit_message": "Fetch operator events from API",
                "patches": [
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "  const [summary, setSummary] = useState<OpsSummary | null>(null);\n",
                        "new": "  const [summary, setSummary] = useState<OpsSummary | null>(null);\n  const [apiEvents, setApiEvents] = useState(roadEvents);\n",
                    },
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "        .catch(() => {\n          if (alive) setSummary({ status: \"API 연결 확인 필요\" });\n        });\n    };\n",
                        "new": "        .catch(() => {\n          if (alive) setSummary({ status: \"API 연결 확인 필요\" });\n        });\n      fetch(\"/api/events\")\n        .then((response) => response.json())\n        .then((data: { events?: Array<{ id: string; risk: \"높음\" | \"중간\" | \"낮음\"; camera: string; location: string; recommended_action?: string; status: \"신규\" | \"확인 중\" | \"처리 완료\" }> }) => {\n          if (alive && data.events) {\n            setApiEvents(data.events.map((event) => ({ ...event, recommendedAction: event.recommended_action ?? \"확인 필요\" })));\n          }\n        })\n        .catch(() => {\n          if (alive) setApiEvents(roadEvents);\n        });\n    };\n",
                    },
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "          {roadEvents.map((event) => (",
                        "new": "          {apiEvents.map((event) => (",
                    },
                ],
            }
        )

    if 'fetch("/api/cameras")' not in app_tsx and "const [apiEvents, setApiEvents]" in app_tsx:
        tasks.append(
            {
                "id": "operator-web-fetch-cameras-api",
                "title": "카메라 목록을 /api/cameras에서 갱신",
                "type": "safe_patch",
                "goal": "카메라 메뉴가 CPU API의 sender 상태를 읽도록 연결",
                "status": "pending",
                "run_pytest": True,
                "run_operator_web_build": True,
                "auto_commit": True,
                "commit_message": "Fetch operator cameras from API",
                "patches": [
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "  const [apiEvents, setApiEvents] = useState(roadEvents);\n",
                        "new": "  const [apiEvents, setApiEvents] = useState(roadEvents);\n  const [apiCameras, setApiCameras] = useState(cameraRegistry);\n",
                    },
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "        .catch(() => {\n          if (alive) setApiEvents(roadEvents);\n        });\n    };\n",
                        "new": "        .catch(() => {\n          if (alive) setApiEvents(roadEvents);\n        });\n      fetch(\"/api/cameras\")\n        .then((response) => response.json())\n        .then((data: { cameras?: Array<{ camera_id: string; name: string; sender?: { gate?: { status?: string } } }> }) => {\n          if (alive && data.cameras) {\n            setApiCameras(data.cameras.map((camera) => ({ id: camera.camera_id, name: camera.name, status: camera.sender?.gate?.status ?? \"상태 확인 중\", target: \"1920x1080 30fps\" })));\n          }\n        })\n        .catch(() => {\n          if (alive) setApiCameras(cameraRegistry);\n        });\n    };\n",
                    },
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "            {cameraRegistry.map((camera) => (",
                        "new": "            {apiCameras.map((camera) => (",
                    },
                ],
            }
        )

    if 'fetch("/api/settings/jurisdictions")' not in app_tsx and "const [apiCameras, setApiCameras]" in app_tsx:
        tasks.append(
            {
                "id": "operator-web-fetch-settings-workflow-api",
                "title": "설정/관제 흐름을 API에서 갱신",
                "type": "safe_patch",
                "goal": "설정과 관제 workflow 메뉴가 정적 모델이 아니라 CPU API 응답을 읽도록 연결",
                "status": "pending",
                "run_pytest": True,
                "run_operator_web_build": True,
                "auto_commit": True,
                "commit_message": "Fetch settings and workflow from API",
                "patches": [
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "  const [apiCameras, setApiCameras] = useState(cameraRegistry);\n",
                        "new": "  const [apiCameras, setApiCameras] = useState(cameraRegistry);\n  const [apiSettings, setApiSettings] = useState(jurisdictionSettings);\n  const [apiWorkflow, setApiWorkflow] = useState(operatorWorkflow);\n",
                    },
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "        .catch(() => {\n          if (alive) setApiCameras(cameraRegistry);\n        });\n    };\n",
                        "new": "        .catch(() => {\n          if (alive) setApiCameras(cameraRegistry);\n        });\n      fetch(\"/api/settings/jurisdictions\")\n        .then((response) => response.json())\n        .then((data: { jurisdictions?: typeof jurisdictionSettings }) => {\n          if (alive && data.jurisdictions) setApiSettings(data.jurisdictions);\n        })\n        .catch(() => {\n          if (alive) setApiSettings(jurisdictionSettings);\n        });\n      fetch(\"/api/workflow\")\n        .then((response) => response.json())\n        .then((data: { steps?: string[] }) => {\n          if (alive && data.steps) setApiWorkflow(data.steps);\n        })\n        .catch(() => {\n          if (alive) setApiWorkflow(operatorWorkflow);\n        });\n    };\n",
                    },
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "            {jurisdictionSettings.map((item) => (",
                        "new": "            {apiSettings.map((item) => (",
                    },
                    {
                        "path": "apps/operator-web/src/App.tsx",
                        "old": "            <ol>{operatorWorkflow.map((step) => <li key={step}>{step}</li>)}</ol>",
                        "new": "            <ol>{apiWorkflow.map((step) => <li key={step}>{step}</li>)}</ol>",
                    },
                ],
            }
        )

    return tasks


def refresh_continuous_backlog(path: Path = BACKLOG_PATH) -> list[dict[str, Any]]:
    backlog = load_backlog(path)
    existing_ids = {str(item.get("id")) for item in backlog}
    added: list[dict[str, Any]] = []
    for task in planned_safe_tasks():
        if str(task.get("id")) not in existing_ids:
            backlog.append(task)
            existing_ids.add(str(task.get("id")))
            added.append(task)
    if added:
        save_backlog(backlog, path)
    return added


if __name__ == "__main__":
    generated = refresh_continuous_backlog()
    print(json.dumps({"added": [task["id"] for task in generated], "count": len(generated)}, ensure_ascii=False, indent=2))
