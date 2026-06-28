from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Cookie, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DB_PATH = ROOT / "runtime" / "abc_road_03.sqlite3"
DEFAULT_PASSWORD = "RoadCCTV03!"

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


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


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
        conn.commit()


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


def operator_page(user: dict[str, Any]) -> str:
    body = f"""
<header><strong>관제사 지도 메인</strong><span>{user['display_name']} · <a href='/ops'>운영 상태판</a> · <a href='/logout'>로그아웃</a></span></header>
<main>
  <section class='cards'>
    <div class='card'><div class='label'>전체 상태</div><div class='value status-warn'>초기 구축</div></div>
    <div class='card'><div class='label'>영상 수신</div><div class='value'>대기</div></div>
    <div class='card'><div class='label'>분석 FPS</div><div class='value'>목표 30</div></div>
    <div class='card'><div class='label'>사용자 조치</div><div class='value status-ok'>없음</div></div>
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
  </section>
</main>"""
    return page_shell("관제사 지도 메인", body)


def ops_page(user: dict[str, Any]) -> str:
    body = f"""
<header><strong>운영 핵심 상태판</strong><span>{user['display_name']} · <a href='/operator'>관제 화면</a> · <a href='/logout'>로그아웃</a></span></header>
<main>
  <section class='cards'>
    <div class='card'><div class='label'>현재 작업</div><div class='value'>0.3 신규 하네스 시작</div></div>
    <div class='card'><div class='label'>GPU</div><div class='value status-warn'>꺼짐</div></div>
    <div class='card'><div class='label'>카메라 Gate</div><div class='value'>대기</div></div>
    <div class='card'><div class='label'>검증 감사관</div><div class='value'>대기</div></div>
  </section>
  <section class='grid'>
    <div class='panel'><h2>핵심 상태</h2><ul class='timeline'><li>✅ 기존 프로세스/포트 정리 완료</li><li>✅ GitHub main 0.3 기준 반영 완료</li><li>▶ 대시보드/로그인 초기 구축 진행</li><li>○ GPU/카메라 연결 대기</li></ul></div>
    <div class='panel'><h2>상세 검증판 요약</h2><p>API 테스트, 화면 검증, frame_id 정합성, YOLO11 성능 테스트가 이곳에 표시됩니다.</p><p><b>사용자 조치:</b> 현재 없음</p></div>
  </section>
</main>"""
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
        return HTMLResponse(operator_page(user))

    @app.get("/ops", response_class=HTMLResponse)
    def ops(session: str | None = Cookie(default=None)) -> Response:
        user = require_user(session)
        if not user:
            return RedirectResponse("/login", status_code=303)
        return HTMLResponse(ops_page(user))

    @app.get("/api/ops/summary")
    def ops_summary() -> dict[str, Any]:
        return {
            "current_work": "0.3 신규 하네스 시작",
            "status": "진행 중",
            "user_action_required": "없음",
            "gpu": {"status": "꺼짐", "remaining_minutes": 0},
            "camera_gate": {"status": "대기", "target": "1920x1080 30fps"},
            "audit": {"status": "초기 검증 대기"},
            "links": {"operator": "/operator", "ops": "/ops"},
        }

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
