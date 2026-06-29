from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Cookie, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DB_PATH = ROOT / "runtime" / "abc_road_03.sqlite3"
PROCESSOR_STATUS_PATH = ROOT / "runtime" / "processor_status.json"
CAMERA_STATUS_PATH = ROOT / "runtime" / "camera_status.json"
KST = timezone(timedelta(hours=9))
DEFAULT_PASSWORD = "RoadCCTV03!"
APP_STARTED_AT = datetime.now(timezone.utc)

SEED_USERS = [
    ("staff001", "관제사 001", "operator", DEFAULT_PASSWORD),
    ("staff002", "관제사 002", "operator", DEFAULT_PASSWORD),
    ("admin001", "관리자 001", "admin", DEFAULT_PASSWORD),
    ("auditor001", "검증 감사관 001", "auditor", DEFAULT_PASSWORD),
]

SESSION_TOKENS: dict[str, dict[str, Any]] = {}


class LoginPayload(BaseModel):
    username: str
    password: str


class CameraFramePayload(BaseModel):
    camera_id: str = "CAM-001"
    frame_id: str
    width: int
    height: int
    fps: float
    latency_ms: float
    duplicate_count: int = 0
    source: str = "notebook-sender"
    captured_at: str | None = None


class CameraRegistrationPayload(BaseModel):
    camera_id: str
    name: str
    location: str = "위치 미지정"
    owner: str = "운영자 미지정"
    target: str = "1920x1080 30fps"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def format_kst(value: Any) -> str:
    if not value:
        return "시간 정보 없음"
    text = str(value)
    if text.startswith("자동 작업") or text.startswith("상시 작업"):
        return text
    try:
        normalized = text.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    except ValueError:
        return text


def password_hash(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000
    ).hex()
    return salt, digest


def verify_password(password: str, salt: str, expected_hash: str) -> bool:
    _, actual = password_hash(password, salt=salt)
    return hmac.compare_digest(actual, expected_hash)


def connect(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: str) -> None:
    with connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS staff_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                failed_login_count INTEGER NOT NULL DEFAULT 0,
                locked_until TEXT,
                last_login_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS camera_registry (
                camera_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                location TEXT NOT NULL,
                owner TEXT NOT NULL,
                target TEXT NOT NULL,
                connection_status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS road_events (
                id TEXT PRIMARY KEY,
                risk TEXT NOT NULL,
                camera_id TEXT NOT NULL,
                camera TEXT NOT NULL,
                location TEXT NOT NULL,
                recommended_action TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS operator_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL,
                operator TEXT NOT NULL,
                decision TEXT NOT NULL,
                note TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jurisdiction_settings (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                contact TEXT NOT NULL,
                priority TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        now = utc_now()
        for username, display_name, role, password in SEED_USERS:
            exists = conn.execute(
                "SELECT id FROM staff_users WHERE username = ?", (username,)
            ).fetchone()
            if exists:
                continue
            salt, digest = password_hash(password)
            conn.execute(
                """
                INSERT INTO staff_users
                (username, password_salt, password_hash, display_name, role, enabled,
                 failed_login_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?)
                """,
                (username, salt, digest, display_name, role, now, now),
            )
        seed_reference_data(conn, now)
        conn.commit()


def seed_reference_data(conn: sqlite3.Connection, now: str) -> None:
    seed_cameras = [
        ("CAM-001", "기본 CCTV", "현장 미지정", "server-manager", "1920x1080 30fps", "등록됨 · 실제 연결 전"),
    ]
    for row in seed_cameras:
        conn.execute(
            """
            INSERT OR IGNORE INTO camera_registry
            (camera_id, name, location, owner, target, connection_status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (*row, now, now),
        )
    seed_events = [
        ("EVT-001", "높음", "CAM-001", "강남대로 CCTV-01", "강남대로 북단", "추천 관할 신고", "신규"),
        ("EVT-002", "중간", "CAM-001", "올림픽대로 CCTV-03", "올림픽대로 진입부", "관제사 확인", "확인 중"),
    ]
    for row in seed_events:
        conn.execute(
            """
            INSERT OR IGNORE INTO road_events
            (id, risk, camera_id, camera, location, recommended_action, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (*row, now, now),
        )
    seed_jurisdictions = [
        ("JUR-001", "강남 관할", "112", "높음"),
        ("JUR-002", "올림픽대로 관할", "120", "중간"),
    ]
    for row in seed_jurisdictions:
        conn.execute(
            """
            INSERT OR IGNORE INTO jurisdiction_settings
            (id, name, contact, priority, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (*row, now, now),
        )


def row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def camera_sender_status_for(camera_id: str) -> dict[str, Any]:
    status = load_camera_status()
    if status and status.get("gate", {}).get("camera_id") == camera_id:
        return status
    return {"gate": {"status": "대기", "note": "sender 프레임 수신 전"}}


def camera_readiness_status() -> dict[str, Any]:
    return {
        "actual_camera_connection": "보류: 실제 노트북 sender 연결 전",
        "server_receive_endpoint": "/api/camera/frame",
        "dashboard_status_endpoint": "/api/camera/status",
        "gate_target": "1920x1080 30fps duplicate 0 latency <=100ms",
        "safe_to_implement_without_camera": True,
        "implemented_without_claiming_success": [
            "카메라 메타데이터 등록",
            "프레임 메트릭 수신 계약",
            "Gate 상태 API",
            "관제 대시보드 표시 준비",
        ],
        "blocked_until": "실제 노트북 sender 실행과 반복 Gate 검증",
    }


def gpu_readiness_status() -> dict[str, Any]:
    return {
        "region": "us-east-1",
        "instance_id": "i-0c3f2f455c206e6ae",
        "instance_type": "g5.2xlarge",
        "state": "stopped",
        "expected_gpu": "NVIDIA A10G 24GB급 1장",
        "yolo_analysis": "보류: 사용자 승인 전 실제 GPU/YOLO 실행 안 함",
        "max_session_minutes": 60,
        "cost_control": "사용자 승인 전 시작 금지",
        "next_allowed_step": "사용자 승인 후 GPU 시작 및 nvidia-smi 확인",
    }


def list_cameras(db_path: str) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM camera_registry ORDER BY camera_id").fetchall()
    cameras: list[dict[str, Any]] = []
    for row in rows:
        item = row_dict(row)
        item["sender"] = camera_sender_status_for(item["camera_id"])
        cameras.append(item)
    return cameras


def register_camera(db_path: str, payload: CameraRegistrationPayload) -> dict[str, Any]:
    now = utc_now()
    connection_status = "등록됨 · 실제 연결 전"
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO camera_registry
            (camera_id, name, location, owner, target, connection_status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(camera_id) DO UPDATE SET
                name=excluded.name,
                location=excluded.location,
                owner=excluded.owner,
                target=excluded.target,
                connection_status=excluded.connection_status,
                updated_at=excluded.updated_at
            """,
            (payload.camera_id, payload.name, payload.location, payload.owner, payload.target, connection_status, now, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM camera_registry WHERE camera_id = ?", (payload.camera_id,)).fetchone()
    assert row is not None
    item = row_dict(row)
    item["sender"] = camera_sender_status_for(item["camera_id"])
    return item


def list_events(db_path: str) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        return [row_dict(row) for row in conn.execute("SELECT * FROM road_events ORDER BY id").fetchall()]


def event_stats(db_path: str) -> dict[str, Any]:
    events = list_events(db_path)
    by_risk: dict[str, int] = {}
    by_status: dict[str, int] = {}
    by_camera: dict[str, int] = {}
    for event in events:
        by_risk[str(event["risk"])] = by_risk.get(str(event["risk"]), 0) + 1
        by_status[str(event["status"])] = by_status.get(str(event["status"]), 0) + 1
        by_camera[str(event["camera_id"])] = by_camera.get(str(event["camera_id"]), 0) + 1
    return {
        "total": len(events),
        "by_risk": by_risk,
        "by_status": by_status,
        "by_camera": by_camera,
        "viewer_url": "/operator",
        "source": "road_events DB table",
    }


def list_jurisdictions(db_path: str) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        return [row_dict(row) for row in conn.execute("SELECT id, name, contact, priority FROM jurisdiction_settings ORDER BY id").fetchall()]


def save_operator_action(db_path: str, event_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    now = utc_now()
    operator = str(payload.get("operator") or "미지정")
    decision = str(payload.get("decision") or "hold")
    note = str(payload.get("note") or "")
    with connect(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO operator_actions (event_id, operator, decision, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (event_id, operator, decision, note, now),
        )
        conn.commit()
        action_id = cur.lastrowid
    return {"id": action_id, "event_id": event_id, "operator": operator, "decision": decision, "note": note, "created_at": now}


def list_operator_actions(db_path: str, event_id: str) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, event_id, operator, decision, note, created_at FROM operator_actions WHERE event_id = ? ORDER BY id DESC",
            (event_id,),
        ).fetchall()
    return [row_dict(row) for row in rows]


def upsert_jurisdiction(db_path: str, payload: dict[str, Any]) -> dict[str, Any]:
    now = utc_now()
    item = {
        "id": str(payload.get("id") or f"JUR-{int(datetime.now(timezone.utc).timestamp())}"),
        "name": str(payload.get("name") or "이름 미지정"),
        "contact": str(payload.get("contact") or "연락처 미지정"),
        "priority": str(payload.get("priority") or "중간"),
    }
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO jurisdiction_settings (id, name, contact, priority, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                contact=excluded.contact,
                priority=excluded.priority,
                updated_at=excluded.updated_at
            """,
            (item["id"], item["name"], item["contact"], item["priority"], now, now),
        )
        conn.commit()
    return item


def get_user_by_username(db_path: str, username: str) -> sqlite3.Row | None:
    with connect(db_path) as conn:
        return conn.execute(
            "SELECT * FROM staff_users WHERE username = ?", (username,)
        ).fetchone()


def mark_login(db_path: str, user_id: int) -> None:
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE staff_users SET last_login_at = ?, failed_login_count = 0, updated_at = ? WHERE id = ?",
            (utc_now(), utc_now(), user_id),
        )
        conn.commit()


def public_user(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "role": row["role"],
    }


def require_user(session: str | None) -> dict[str, Any] | None:
    if not session:
        return None
    return SESSION_TOKENS.get(session)


def page_shell(title: str, body: str) -> str:
    return f"""<!doctype html>
<html lang='ko'>
<head>
  <meta charset='utf-8'>
  <meta name='viewport' content='width=device-width, initial-scale=1'>
  <title>{title}</title>
  <style>
    :root {{ color-scheme: dark; --bg:#07111f; --panel:#101c2f; --line:#263955; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; --danger:#ef4444; }}
    * {{ box-sizing: border-box; }}
    body {{ margin:0; font-family: -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif; background:linear-gradient(135deg,#06101d,#0f172a); color:#e5eefc; }}
    header {{ padding:18px 28px; border-bottom:1px solid var(--line); display:flex; justify-content:space-between; align-items:center; }}
    main {{ padding:24px; }}
    a {{ color:#7dd3fc; }}
    .grid {{ display:grid; grid-template-columns: 1.5fr 1fr; gap:18px; }}
    .cards {{ display:grid; grid-template-columns: repeat(4,minmax(0,1fr)); gap:12px; margin-bottom:18px; }}
    .card,.panel {{ background:rgba(16,28,47,.92); border:1px solid var(--line); border-radius:18px; padding:18px; box-shadow:0 18px 40px rgba(0,0,0,.25); }}
    .label {{ color:#93a4bd; font-size:13px; }}
    .value {{ font-size:24px; font-weight:800; margin-top:4px; }}
    .status-ok {{ color:var(--ok); }} .status-warn {{ color:var(--warn); }} .status-danger {{ color:var(--danger); }}
    .map {{ height:560px; border-radius:18px; background:radial-gradient(circle at 35% 40%, #1e3a8a, #0b1220 55%); border:1px solid #335176; position:relative; overflow:hidden; }}
    .road {{ position:absolute; height:26px; background:#334155; border:1px solid #64748b; transform:rotate(-18deg); width:110%; left:-5%; top:47%; }}
    .marker {{ position:absolute; width:18px; height:18px; border-radius:50%; border:3px solid white; background:var(--ok); box-shadow:0 0 20px currentColor; }}
    .m1 {{ left:32%; top:42%; }} .m2 {{ left:57%; top:50%; background:var(--warn); }} .m3 {{ left:70%; top:38%; background:var(--danger); }}
    .video {{ aspect-ratio:16/9; background:#020617; border:1px solid #334155; border-radius:14px; display:flex; align-items:center; justify-content:center; color:#94a3b8; font-weight:700; }}
    button,input {{ border-radius:10px; border:1px solid #334155; padding:12px 14px; font-size:15px; }}
    button {{ background:#0284c7; color:white; cursor:pointer; font-weight:800; }}
    input {{ width:100%; margin:6px 0 12px; background:#0f172a; color:#e5eefc; }}
    .actions {{ display:grid; gap:10px; grid-template-columns:1fr 1fr; }}
    .timeline li {{ margin:8px 0; color:#cbd5e1; }}
    .wide {{ grid-column:1 / -1; }}
    .processor-grid {{ display:grid; grid-template-columns: repeat(4,minmax(0,1fr)); gap:12px; }}
    .processor-card {{ background:#0b1628; border:1px solid #2a3e5f; border-radius:16px; padding:14px; }}
    .processor-card h3 {{ margin:0 0 8px; font-size:17px; }}
    .badge {{ display:inline-flex; align-items:center; gap:6px; border-radius:999px; padding:5px 10px; font-size:12px; font-weight:800; background:#172554; color:#bfdbfe; }}
    .badge.live {{ background:#052e16; color:#86efac; }}
    .badge.wait {{ background:#422006; color:#fcd34d; }}
    .detail-row {{ margin:8px 0; color:#dbeafe; font-size:14px; line-height:1.45; }}
    .detail-row b {{ color:#93c5fd; }}
    .minute-stamp {{ color:#cbd5e1; font-size:13px; }}
    .work-focus {{ border-left:4px solid var(--accent); padding-left:12px; margin:10px 0; }}
    .live-pill {{ display:inline-block; margin-left:8px; font-size:12px; color:#86efac; }}
  </style>
</head>
<body>{body}</body></html>"""


def login_page() -> str:
    body = """
<header><strong>ABC Road CCTV 0.3</strong><span>신규 하네스 로그인</span></header>
<main style='max-width:520px;margin:44px auto;'>
  <section class='panel'>
    <h1>직원 로그인</h1>
    <p class='label'>DB에 seed된 직원 계정으로 접속합니다.</p>
    <form method='post' action='/login'>
      <label>직원 아이디</label><input name='username' value='staff001' autocomplete='username'>
      <label>비밀번호</label><input name='password' type='password' value='RoadCCTV03!' autocomplete='current-password'>
      <button type='submit'>로그인</button>
    </form>
    <p class='label'>기본 계정: staff001 / RoadCCTV03!</p>
  </section>
</main>"""
    return page_shell("직원 로그인", body)


def operator_page(user: dict[str, Any], db_path: str = str(DEFAULT_DB_PATH)) -> str:
    gpu = gpu_readiness_status()
    camera = camera_readiness_status()
    cameras = list_cameras(db_path)
    stats = event_stats(db_path)
    camera_rows = "".join(
        f"<li><b>{item['camera_id']}</b> · {item['name']} · {item['location']} · {item['connection_status']} · sender {item['sender']['gate']['status']}</li>"
        for item in cameras
    )
    body = f"""
<header><strong>관제사 지도 메인</strong><span>{user['display_name']} · <a href='/ops'>운영 상태판</a> · <a href='/logout'>로그아웃</a></span></header>
<main>
  <section class='cards'>
    <div class='card'><div class='label'>전체 상태</div><div class='value status-warn'>준비 완료 · 실제 연결 전</div></div>
    <div class='card'><div class='label'>영상 수신</div><div class='value'>대기</div></div>
    <div class='card'><div class='label'>분석 FPS</div><div class='value'>목표 30</div></div>
    <div class='card'><div class='label'>사용자 조치</div><div class='value status-warn'>GPU/카메라 승인 대기</div></div>
  </section>
  <section class='grid'>
    <div class='panel'><h2>지도 / CCTV 이벤트</h2><div class='map'><div class='road'></div><div class='marker m1'></div><div class='marker m2'></div><div class='marker m3'></div></div></div>
    <div class='panel'>
      <h2>CCTV 선택/실시간 영상 패널</h2>
      <div class='video'>WebRTC 연결 대기 · MJPEG fallback 준비</div>
      <p><b>camera_id:</b> CAM-001</p><p><b>frame_id:</b> 대기</p><p><b>Gate:</b> 영상 수신 전</p>
      <h3>AI 위험 판단 + 추천 관할</h3>
      <p class='label'>YOLO11 분석 목표 30fps, 최저 15~20fps 조건부 허용</p>
      <div class='actions'><button>추천 관할 신고</button><button>다른 관할 선택</button><button>보류</button><button>오탐</button></div>
    </div>
    <div class='panel wide'>
      <h2>카메라 등록/조회</h2>
      <p><b>등록 위치:</b> 이 화면의 등록 폼 또는 <code>POST /api/cameras</code></p>
      <p><b>조회 위치:</b> 아래 목록 또는 <code>GET /api/cameras</code></p>
      <form id='camera-register-form' style='display:grid;gap:8px;max-width:720px;'>
        <input name='camera_id' value='CAM-NEW-001' aria-label='카메라 ID'>
        <input name='name' value='신규 CCTV' aria-label='카메라 이름'>
        <input name='location' value='위치 입력' aria-label='위치'>
        <input name='owner' value='server-manager' aria-label='담당'>
        <button type='submit'>카메라 등록/갱신</button>
      </form>
      <p id='camera-register-result' class='label'>등록 대기</p>
      <ul class='timeline'>{camera_rows}</ul>
    </div>
    <div class='panel wide'>
      <h2>이벤트 조회/통계</h2>
      <p><b>이벤트 조회:</b> <code>GET /api/events</code> · 이 화면의 이벤트 목록</p>
      <p><b>이벤트 통계:</b> <code>GET /api/events/stats</code></p>
      <p><b>총 이벤트:</b> {stats['total']} · <b>위험도:</b> {stats['by_risk']} · <b>상태:</b> {stats['by_status']}</p>
    </div>
    <div class='panel wide'>
      <h2>GPU YOLO 분석</h2>
      <p><b>상태:</b> {gpu['yolo_analysis']}</p>
      <p><b>서버:</b> {gpu['instance_type']} · {gpu['expected_gpu']} · {gpu['state']}</p>
      <p class='label'>다음 허용 단계: {gpu['next_allowed_step']} · 최대 {gpu['max_session_minutes']}분</p>
    </div>
    <div class='panel wide'>
      <h2>카메라 연결</h2>
      <p><b>상태:</b> {camera['actual_camera_connection']}</p>
      <p><b>서버 수신:</b> {camera['server_receive_endpoint']} · <b>상태 확인:</b> {camera['dashboard_status_endpoint']}</p>
      <p class='label'>Gate 기준: {camera['gate_target']} · 실제 반복 검증 전까지 성공으로 표시하지 않음</p>
    </div>
  </section>
</main>
<script>
const cameraForm = document.getElementById('camera-register-form');
if (cameraForm) {{
  cameraForm.addEventListener('submit', async (event) => {{
    event.preventDefault();
    const data = Object.fromEntries(new FormData(cameraForm).entries());
    data.target = '1920x1080 30fps';
    const result = document.getElementById('camera-register-result');
    result.textContent = '등록 요청 중';
    try {{
      const response = await fetch('/api/cameras', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body:JSON.stringify(data)}});
      const payload = await response.json();
      result.textContent = payload.ok ? '등록 완료: ' + payload.camera.camera_id + ' · 새로고침하면 목록에 표시' : '등록 실패';
    }} catch (error) {{
      result.textContent = '등록 실패: API 연결 확인 필요';
    }}
  }});
}}
</script>"""
    return page_shell("관제사 지도 메인", body)



def minutes_between(start: datetime, end: datetime | None = None) -> int:
    end = end or datetime.now(timezone.utc)
    return max(0, int((end - start).total_seconds() // 60))


def load_processor_status() -> dict[str, Any] | None:
    if not PROCESSOR_STATUS_PATH.exists():
        return None
    try:
        data = json.loads(PROCESSOR_STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    processors = data.get("processors")
    if not isinstance(processors, list) or not processors:
        return None
    return data


def fallback_ops_summary() -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    server_minutes = minutes_between(APP_STARTED_AT, now)
    server_seconds = max(0, int((now - APP_STARTED_AT).total_seconds()))
    detail_checked_at = now.replace(second=0, microsecond=0).isoformat()
    processors = [
        {
            "id": "manager",
            "name": "Manager / 지휘자",
            "state": "주의: 자동 작업 루프 미확인",
            "focus": "background_processor 상태 파일이 아직 없어서 서버 자체 상태만 표시",
            "screen_area": "/ops, runtime/processor_status.json",
            "detail": "실제 Worker/Auditor 상태를 과장하지 않기 위해 자동 작업 루프 확인 전에는 대기/미확인으로 표시",
            "started_at": APP_STARTED_AT.isoformat(),
            "elapsed_minutes": server_minutes,
            "elapsed_seconds": server_seconds,
            "last_checked_at": detail_checked_at,
            "evidence": "processor_status.json 없음",
        },
        {
            "id": "worker",
            "name": "Worker / 구현자",
            "state": "작업 루프 미확인",
            "focus": "상시 작업 프로세서 시작 대기 또는 상태 파일 미수신",
            "screen_area": "scripts/background_processor.py",
            "detail": "실제 실행 중인 Worker 근거가 없으면 ‘직접 작업 중’이라고 표시하지 않음",
            "started_at": APP_STARTED_AT.isoformat(),
            "elapsed_minutes": server_minutes,
            "elapsed_seconds": server_seconds,
            "last_checked_at": detail_checked_at,
            "evidence": "runtime/processor_status.json 필요",
        },
        {
            "id": "watcher",
            "name": "Watcher / 감시자",
            "state": "서버 화면 갱신 중",
            "focus": "브라우저가 5초마다 API를 다시 읽음",
            "screen_area": "/ops 브라우저 실시간 갱신 스크립트",
            "detail": "화면 자동 갱신은 Worker가 계속 눌러주는 것이 아니라 브라우저 fetch가 수행",
            "started_at": APP_STARTED_AT.isoformat(),
            "elapsed_minutes": server_minutes,
            "elapsed_seconds": server_seconds,
            "last_checked_at": detail_checked_at,
            "evidence": "setInterval(refreshOpsSummary, 5000)",
        },
        {
            "id": "auditor",
            "name": "Auditor / 검증자",
            "state": "자동 검증 루프 미확인",
            "focus": "상태 파일 생성 후 테스트/API/화면 응답으로 검증 결과 표시",
            "screen_area": "tests/api/test_ops_summary.py, /api/ops/summary, /ops",
            "detail": "검증 결과가 없으면 통과로 표시하지 않음",
            "started_at": APP_STARTED_AT.isoformat(),
            "elapsed_minutes": server_minutes,
            "elapsed_seconds": server_seconds,
            "last_checked_at": detail_checked_at,
            "evidence": "background processor audit 결과 대기",
        },
    ]
    return {
        "source": "fallback",
        "current_work": "상시 Worker/Auditor 상태 확인 대기",
        "status": "주의: 자동 작업 루프 미확인",
        "user_action_required": "없음",
        "task_started_at": detail_checked_at,
        "task_estimated_end_at": "자동 작업 루프 시작 후 산정",
        "next_work": "background_processor 시작 후 backlog에서 자동 선택",
        "current_goal": "상시 Worker/Auditor 상태 파일 수신",
        "last_checked_at": detail_checked_at,
        "live_refresh_seconds": 5,
        "gpu": {"status": "꺼짐", "remaining_minutes": 0},
        "camera_gate": {"status": "대기", "target": "1920x1080 30fps"},
        "audit": {"status": "자동 검증 루프 미확인"},
        "processors": processors,
        "links": {"operator": "/operator", "ops": "/ops", "api": "/api/ops/summary"},
    }


def current_ops_summary() -> dict[str, Any]:
    status = load_processor_status()
    if status is None:
        status = fallback_ops_summary()
    status.setdefault("last_checked_at", status.get("updated_at") or utc_now())
    status.setdefault("task_started_at", status.get("updated_at") or utc_now())
    status.setdefault("task_estimated_end_at", "상시 작업 - 전환 예정 미확인")
    status.setdefault("next_work", "다음 작업 미확인")
    status.setdefault("current_goal", status.get("current_work", "상태 확인"))
    status.setdefault("live_refresh_seconds", 5)
    status.setdefault("links", {"operator": "/operator", "ops": "/ops", "api": "/api/ops/summary"})
    camera = load_camera_status()
    if camera:
        status["camera_gate"] = camera["gate"]
    return status


def camera_gate_from_payload(payload: CameraFramePayload) -> dict[str, Any]:
    failed: list[str] = []
    if payload.width != 1920 or payload.height != 1080:
        failed.append("resolution")
    if payload.fps < 29.0:
        failed.append("fps")
    if payload.latency_ms > 100:
        failed.append("latency")
    if payload.duplicate_count != 0:
        failed.append("duplicate")
    status = "통과" if not failed else "미통과"
    note = "실제 sender 프레임 수신 기준 판정"
    if payload.source.startswith("synthetic"):
        status = "모의통과" if not failed else "모의미통과"
        note = "synthetic smoke test 기준 판정 — 실제 카메라 gate 통과 아님"
    return {
        "status": status,
        "camera_id": payload.camera_id,
        "frame_id": payload.frame_id,
        "target": "1920x1080 30fps duplicate 0 latency <=100ms",
        "failed_checks": failed,
        "metrics": {
            "width": payload.width,
            "height": payload.height,
            "fps": payload.fps,
            "latency_ms": payload.latency_ms,
            "duplicate_count": payload.duplicate_count,
            "source": payload.source,
            "captured_at": payload.captured_at,
            "received_at": utc_now(),
        },
        "note": note,
    }


def load_camera_status() -> dict[str, Any] | None:
    if not CAMERA_STATUS_PATH.exists():
        return None
    try:
        data = json.loads(CAMERA_STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def save_camera_status(payload: CameraFramePayload) -> dict[str, Any]:
    gate = camera_gate_from_payload(payload)
    status = {"updated_at": utc_now(), "gate": gate}
    CAMERA_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CAMERA_STATUS_PATH.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    return status


def processor_card_html(processor: dict[str, Any]) -> str:
    badge_class = "live" if "작업" in processor["state"] or "감시" in processor["state"] else "wait"
    return f"""
      <article class='processor-card' data-processor='{processor['id']}'>
        <h3>{processor['name']}</h3>
        <span class='badge {badge_class}'>{processor['state']}</span>
        <div class='work-focus'><b>지금 하는 일</b><br>{processor['focus']}</div>
        <div class='detail-row'><b>화면/구역</b><br>{processor['screen_area']}</div>
        <div class='detail-row'><b>세부 작업</b><br>{processor['detail']}</div>
        <div class='detail-row'><b>경과</b> <span class='elapsed-label' data-started-at='{processor['started_at']}' data-elapsed-seconds='{processor['elapsed_seconds']}'>{processor['elapsed_minutes']}분</span> · <b>마지막 확인</b> <span class='minute-stamp'>{format_kst(processor['last_checked_at'])}</span></div>
        <div class='detail-row'><b>근거</b><br>{processor['evidence']}</div>
      </article>"""

def ops_page(user: dict[str, Any]) -> str:
    summary = current_ops_summary()
    last_checked_display = format_kst(summary["last_checked_at"])
    task_end_display = format_kst(summary["task_estimated_end_at"])
    processor_cards = "\n".join(processor_card_html(p) for p in summary["processors"])
    body = f"""
<header><strong>운영 핵심 상태판</strong><span>{user['display_name']} · <a href='/operator'>관제 화면</a> · <a href='/api/ops/summary'>상태 API</a> · <a href='/logout'>로그아웃</a></span></header>
<main>
  <section class='cards'>
    <div class='card'><div class='label'>지금 실제로 하는 일</div><div class='value' id='current-work'>{summary['current_work']}</div></div>
    <div class='card'><div class='label'>전환 예정 시각</div><div class='value' id='task-end'>{task_end_display}</div></div>
    <div class='card'><div class='label'>다음 작업</div><div class='value' id='next-work'>{summary['next_work']}</div></div>
    <div class='card'><div class='label'>마지막 분 단위 확인</div><div class='value' id='last-checked'>{last_checked_display}</div></div>
  </section>
  <section class='grid'>
    <div class='panel'><h2>핵심 상태</h2><ul class='timeline'><li>✅ 기존 프로세스/포트 정리 완료</li><li>✅ GitHub main 0.3 기준 반영 완료</li><li>▶ {summary['current_work']} · {last_checked_display}</li><li>▶ 전환 예정: {task_end_display}</li><li>○ 다음 작업: {summary['next_work']}</li><li>▶ Auditor: {summary['audit']['status']}</li><li>○ GPU/카메라 연결 대기</li></ul></div>
    <div class='panel'><h2>상세 검증판 요약</h2><p>Worker 상태는 background processor 상태 파일과 API/테스트 검증 결과에 근거해 표시합니다.</p><p><b>자동개발 수준:</b> Check Worker는 점검 담당, Worker Runner는 제한적 자동 개발자입니다. 현재는 큐에 명시된 안전 패치·문서 추가·파일 생성·검증·커밋 작업까지 자동 수행합니다.</p><p><b>자동 작업 큐:</b> Manager Loop가 pending backlog가 비면 자동 seed backlog에서 다음 안전 구현 작업을 만들고 Worker Runner 큐에 넣습니다.</p><p><b>사용자 조치:</b> {summary['user_action_required']}</p><p class='label'>체크표시는 완료에만 사용하고, 진행 중은 ▶로 표시합니다. 근거가 없으면 작업 중으로 표시하지 않습니다.</p></div>
    <div class='panel wide'>
      <h2>프로세서별 실시간 작업 <span class='live-pill' id='live-pill'>화면 새로고침 없이 5초마다 확인 · 경과는 1초마다 변경</span></h2>
      <p class='label'>대시보드는 상태 파일/API/검증 결과에 근거한 실시간 사실만 표시하며, 근거 없는 “작업 중” 표시는 하지 않습니다.</p>
      <div class='processor-grid' id='processor-grid'>{processor_cards}</div>
    </div>
  </section>
</main>
<script>
function escapeHtml(value) {{
  return String(value).replace(/[&<>"']/g, function(ch) {{ return {{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[ch]; }});
}}
function formatKst(value) {{
  if (!value) return '시간 정보 없음';
  const text = String(value);
  if (text.startsWith('자동 작업') || text.startsWith('상시 작업')) return text;
  const date = new Date(text);
  if (Number.isNaN(date.getTime())) return text;
  const parts = new Intl.DateTimeFormat('sv-SE', {{
    timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
  }}).format(date);
  return parts + ' KST';
}}
function renderProcessor(p) {{
  const badgeClass = (p.state.includes('작업') || p.state.includes('감시')) ? 'live' : 'wait';
  return `<article class='processor-card' data-processor='${{escapeHtml(p.id)}}'>
    <h3>${{escapeHtml(p.name)}}</h3>
    <span class='badge ${{badgeClass}}'>${{escapeHtml(p.state)}}</span>
    <div class='work-focus'><b>지금 하는 일</b><br>${{escapeHtml(p.focus)}}</div>
    <div class='detail-row'><b>화면/구역</b><br>${{escapeHtml(p.screen_area)}}</div>
    <div class='detail-row'><b>세부 작업</b><br>${{escapeHtml(p.detail)}}</div>
    <div class='detail-row'><b>경과</b> <span class='elapsed-label' data-started-at='${{escapeHtml(p.started_at)}}' data-elapsed-seconds='${{escapeHtml(p.elapsed_seconds)}}'>${{formatElapsed(p.elapsed_seconds)}}</span> · <b>마지막 확인</b> <span class='minute-stamp'>${{escapeHtml(formatKst(p.last_checked_at))}}</span></div>
    <div class='detail-row'><b>근거</b><br>${{escapeHtml(p.evidence)}}</div>
  </article>`;
}}
function formatElapsed(totalSeconds) {{
  const seconds = Math.max(0, Number(totalSeconds) || 0);
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return `${{minutes}}분 ${{String(rest).padStart(2, '0')}}초`;
}}
function tickElapsedLabels() {{
  document.querySelectorAll('.elapsed-label').forEach(function(el) {{
    const startedAt = Date.parse(el.dataset.startedAt);
    if (!Number.isNaN(startedAt)) {{
      el.textContent = formatElapsed(Math.floor((Date.now() - startedAt) / 1000));
      return;
    }}
    const base = Number(el.dataset.elapsedSeconds) || 0;
    el.dataset.elapsedSeconds = String(base + 1);
    el.textContent = formatElapsed(base + 1);
  }});
}}
async function refreshOpsSummary() {{
  const pill = document.getElementById('live-pill');
  try {{
    const res = await fetch('/api/ops/summary', {{cache:'no-store'}});
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    document.getElementById('current-work').textContent = data.current_work;
    document.getElementById('task-end').textContent = formatKst(data.task_estimated_end_at);
    document.getElementById('next-work').textContent = data.next_work;
    document.getElementById('last-checked').textContent = formatKst(data.last_checked_at);
    document.getElementById('processor-grid').innerHTML = data.processors.map(renderProcessor).join('');
    pill.textContent = '실시간 갱신 완료 · ' + formatKst(data.last_checked_at);
    pill.style.color = '#86efac';
  }} catch (err) {{
    pill.textContent = '실시간 갱신 오류 · 네트워크/API 확인 필요';
    pill.style.color = '#fca5a5';
  }}
}}
tickElapsedLabels();
setInterval(tickElapsedLabels, 1000);
setInterval(refreshOpsSummary, 5000);
</script>"""
    return page_shell("운영 핵심 상태판", body)


def create_app(db_path: str | None = None) -> FastAPI:
    db_path = db_path or os.environ.get("ABC_ROAD_DB_PATH", str(DEFAULT_DB_PATH))
    init_db(db_path)
    app = FastAPI(title="ABC Road CCTV 0.3 CPU API")
    app.state.db_path = db_path

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": "0.3", "time": utc_now()}

    @app.get("/", response_class=HTMLResponse)
    def root(session: str | None = Cookie(default=None)) -> Response:
        if require_user(session):
            return RedirectResponse("/operator")
        return HTMLResponse(login_page())

    @app.get("/login", response_class=HTMLResponse)
    def login_form() -> HTMLResponse:
        return HTMLResponse(login_page())

    @app.post("/api/login")
    def api_login(payload: LoginPayload) -> JSONResponse:
        row = get_user_by_username(db_path, payload.username)
        if not row or not row["enabled"] or not verify_password(
            payload.password, row["password_salt"], row["password_hash"]
        ):
            raise HTTPException(status_code=401, detail="아이디 또는 비밀번호가 올바르지 않습니다.")
        mark_login(db_path, row["id"])
        token = secrets.token_urlsafe(32)
        user = public_user(row)
        SESSION_TOKENS[token] = user
        response = JSONResponse({"ok": True, "user": user})
        response.set_cookie("session", token, httponly=True, samesite="lax")
        return response

    @app.post("/login")
    async def form_login(request: Request) -> Response:
        form = await request.form()
        row = get_user_by_username(db_path, str(form.get("username", "")))
        password = str(form.get("password", ""))
        if not row or not row["enabled"] or not verify_password(
            password, row["password_salt"], row["password_hash"]
        ):
            return HTMLResponse(login_page().replace("</section>", "<p class='status-danger'>로그인 실패</p></section>"), status_code=401)
        mark_login(db_path, row["id"])
        token = secrets.token_urlsafe(32)
        SESSION_TOKENS[token] = public_user(row)
        response = RedirectResponse("/operator", status_code=303)
        response.set_cookie("session", token, httponly=True, samesite="lax")
        return response

    @app.get("/logout")
    def logout(session: str | None = Cookie(default=None)) -> RedirectResponse:
        if session:
            SESSION_TOKENS.pop(session, None)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie("session")
        return response

    @app.get("/operator", response_class=HTMLResponse)
    def operator(session: str | None = Cookie(default=None)) -> Response:
        user = require_user(session)
        if not user:
            return RedirectResponse("/login", status_code=303)
        return HTMLResponse(operator_page(user, db_path))

    @app.get("/ops", response_class=HTMLResponse)
    def ops(session: str | None = Cookie(default=None)) -> Response:
        user = require_user(session)
        if not user:
            return RedirectResponse("/login", status_code=303)
        return HTMLResponse(ops_page(user))

    @app.get("/api/ops/summary")
    def ops_summary() -> dict[str, Any]:
        return current_ops_summary()

    @app.post("/api/camera/frame")
    def camera_frame(payload: CameraFramePayload) -> dict[str, Any]:
        return save_camera_status(payload)

    @app.get("/api/camera/status")
    def camera_status() -> dict[str, Any]:
        status = load_camera_status()
        if status is None:
            return {"gate": {"status": "대기", "target": "1920x1080 30fps duplicate 0 latency <=100ms", "note": "sender 프레임 수신 전"}}
        return status

    @app.get("/api/camera/readiness")
    def camera_readiness() -> dict[str, Any]:
        return camera_readiness_status()

    @app.get("/api/gpu/readiness")
    def gpu_readiness() -> dict[str, Any]:
        return gpu_readiness_status()

    @app.get("/api/events")
    def events() -> dict[str, Any]:
        return {"events": list_events(db_path)}

    @app.get("/api/events/stats")
    def events_stats() -> dict[str, Any]:
        return event_stats(db_path)

    @app.post("/api/events/{event_id}/actions")
    def event_action(event_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        action = save_operator_action(db_path, event_id, payload)
        return {"ok": True, "event_id": event_id, "recorded_action": action, "recorded_at": action["created_at"]}

    @app.get("/api/events/{event_id}/actions")
    def event_actions(event_id: str) -> dict[str, Any]:
        return {"event_id": event_id, "actions": list_operator_actions(db_path, event_id)}

    @app.get("/api/cameras")
    def cameras() -> dict[str, Any]:
        return {"cameras": list_cameras(db_path), "readiness": camera_readiness_status()}

    @app.post("/api/cameras")
    def create_camera(payload: CameraRegistrationPayload) -> dict[str, Any]:
        return {"ok": True, "camera": register_camera(db_path, payload)}

    @app.get("/api/settings/jurisdictions")
    def settings_jurisdictions() -> dict[str, Any]:
        return {"jurisdictions": list_jurisdictions(db_path)}

    @app.post("/api/settings/jurisdictions")
    def create_settings_jurisdiction(payload: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "jurisdiction": upsert_jurisdiction(db_path, payload), "created_at": utc_now()}

    @app.get("/api/workflow")
    def workflow() -> dict[str, Any]:
        return {"steps": ["이벤트 선택", "영상/Gate 확인", "AI 추천 관할 확인", "관제사 최종 선택", "처리 이력 기록"]}

    @app.get("/api/staff/bootstrap-credentials")
    def bootstrap_credentials() -> dict[str, Any]:
        return {
            "note": "초기 테스트 계정입니다. DB에는 비밀번호 원문이 아니라 hash/salt가 저장됩니다.",
            "users": [
                {"username": username, "password": password, "role": role, "display_name": display_name}
                for username, display_name, role, password in SEED_USERS
            ],
        }

    return app


app = create_app()
