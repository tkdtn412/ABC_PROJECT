from __future__ import annotations

import argparse
import html
import json
import os
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.db import (
    create_event,
    create_session,
    get_auth_summary,
    create_user,
    get_event,
    get_session_summary,
    get_summary,
    get_user_by_email,
    get_user_by_session,
    init_db,
    list_cameras,
    list_events,
    list_user_sessions,
    revoke_session,
    revoke_user_sessions,
    update_camera_heartbeat,
    update_camera_settings,
    update_event_status,
    upsert_camera,
    utc_now,
    verify_user_password,
)
from app.detector import build_detector_from_env
from app.event_policy import apply_event_policy

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = ROOT / "local_storage" / "abc_road_cctv.db"
CAPTURE_DIR = ROOT / "local_storage" / "camera_frames"
PROJECT_NAME = "ABC_ROAD_CCTV_PROJECT"
HAZARD_LABELS = ["pothole", "crack", "road_obstacle", "road_facility_damage", "wildlife"]


def json_bytes(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def synthetic_event(db_path: Path, camera_id: str) -> dict[str, Any]:
    cameras = {camera["camera_id"] for camera in list_cameras(db_path)}
    if camera_id not in cameras:
        upsert_camera(db_path, camera_id=camera_id, name=f"카메라 {camera_id}", location="local laptop")
    return create_event(
        db_path,
        camera_id=camera_id,
        label="road_obstacle",
        confidence=0.72,
        risk="medium",
        status="new",
        details={
            "source": "synthetic-placeholder",
            "roi": "assumed_road_area",
            "message": "GPU/실카메라 분석 전 관리자 UI 검증용 이벤트",
        },
    )


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def camera_public_health(camera: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Compute privacy-safe camera health from heartbeat metadata."""
    now = now or datetime.now(timezone.utc)
    interval = max(1, int(camera.get("heartbeat_interval_seconds") or 30))
    stale_after_seconds = interval * 2
    status = str(camera.get("status") or "unknown").strip().lower()
    last_seen = _parse_utc(camera.get("last_seen_at"))
    seconds_since_seen: int | None = None
    health_status = "unknown"

    if status and status != "online":
        health_status = "offline"
    elif last_seen is None:
        health_status = "unknown"
    else:
        seconds_since_seen = max(0, int((now - last_seen).total_seconds()))
        health_status = "stale" if seconds_since_seen > stale_after_seconds else "online"

    return {
        "health_status": health_status,
        "is_stale": health_status == "stale",
        "seconds_since_seen": seconds_since_seen,
        "stale_after_seconds": stale_after_seconds,
        "policy": "last_seen_at_gt_2x_heartbeat_interval_is_stale",
    }


def public_camera(camera: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    safe_settings = {
        key: camera.get("settings", {}).get(key)
        for key in ("fps", "roi", "confidence_threshold", "last_probe")
        if key in camera.get("settings", {})
    }
    connection = camera_connection_status(camera)
    return {
        "camera_id": camera.get("camera_id", ""),
        "name": camera.get("name", ""),
        "location": camera.get("location", ""),
        "status": camera.get("status", "unknown"),
        "last_seen_at": camera.get("last_seen_at"),
        "heartbeat_interval_seconds": camera.get("heartbeat_interval_seconds", 30),
        "settings": safe_settings,
        "updated_at": camera.get("updated_at", ""),
        "health": camera_public_health(camera, now=now),
        "connection": connection,
    }


def public_camera_sender_config(camera: dict[str, Any]) -> dict[str, Any]:
    """Return the camera policy fields a local sender may safely consume."""
    settings = camera.get("settings", {}) if isinstance(camera.get("settings"), dict) else {}
    safe_settings = {
        key: settings.get(key)
        for key in ("fps", "roi", "confidence_threshold", "event_cooldown_seconds")
        if key in settings
    }
    return {
        "camera_id": camera.get("camera_id", ""),
        "heartbeat_interval_seconds": camera.get("heartbeat_interval_seconds", 30),
        "settings": safe_settings,
        "policy": {
            "metadata_only": True,
            "contains_stream_url": False,
            "contains_private_paths": False,
            "contains_auth_secrets": False,
            "sender_may_apply": True,
        },
    }


def camera_connection_status(camera: dict[str, Any]) -> dict[str, Any]:
    """Return a compact, privacy-safe camera probe/capture connection summary."""
    last_probe = camera.get("settings", {}).get("last_probe")
    if not isinstance(last_probe, dict):
        return {
            "status": "unknown",
            "probe_available": None,
            "capture_ready": False,
            "last_reported_at": None,
            "backend": "unknown",
            "reason": "no_probe_report",
            "privacy": "metadata_only_no_private_paths",
        }
    probe = last_probe.get("probe") if isinstance(last_probe.get("probe"), dict) else {}
    capture = last_probe.get("capture") if isinstance(last_probe.get("capture"), dict) else {}
    probe_available = probe.get("available")
    captured = capture.get("captured")
    if probe_available is True and captured is True:
        status = "capture_ready"
    elif probe_available is True:
        status = "probe_ready"
    elif probe_available is False:
        status = "unavailable"
    else:
        status = "unknown"
    return {
        "status": status,
        "probe_available": probe_available if isinstance(probe_available, bool) else None,
        "capture_ready": captured is True,
        "last_reported_at": last_probe.get("reported_at"),
        "backend": probe.get("backend") or capture.get("backend") or "unknown",
        "reason": probe.get("reason") or capture.get("reason"),
        "last_capture_file": capture.get("file_name"),
        "privacy": "metadata_only_no_private_paths",
    }


def camera_probe_summary_text(camera: dict[str, Any]) -> str:
    last_probe = camera.get("settings", {}).get("last_probe")
    if not isinstance(last_probe, dict):
        return "no report"
    probe = last_probe.get("probe") if isinstance(last_probe.get("probe"), dict) else {}
    capture = last_probe.get("capture") if isinstance(last_probe.get("capture"), dict) else {}
    available = probe.get("available", "unknown")
    backend = probe.get("backend") or "unknown"
    captured = capture.get("captured")
    file_name = capture.get("file_name") or ""
    capture_text = "capture yes" if captured is True else "capture no" if captured is False else "capture unknown"
    if file_name:
        capture_text = f"{capture_text} / {file_name}"
    return f"probe {available} / {backend} / {capture_text}"


def public_event(event: dict[str, Any]) -> dict[str, Any]:
    """Return event list fields without private detector/capture details."""
    return {
        "id": event.get("id"),
        "camera_id": event.get("camera_id", ""),
        "label": event.get("label", ""),
        "confidence": event.get("confidence", 0.0),
        "risk": event.get("risk", "unknown"),
        "status": event.get("status", "unknown"),
        "created_at": event.get("created_at", ""),
    }


def heartbeat_event_payload(camera_id: str, metadata: dict[str, Any]) -> dict[str, Any] | None:
    """Return a camera-health event only when heartbeat metadata indicates trouble."""
    available = metadata.get("available", True)
    camera_available = metadata.get("camera_available", available)
    if available is not False and camera_available is not False:
        return None
    return {
        "camera_id": camera_id,
        "label": "camera_unavailable",
        "confidence": 1.0,
        "risk": "medium",
        "status": "new",
        "details": {
            "source": "camera_heartbeat_api",
            "metadata": metadata,
            "privacy": "metadata_only_no_frame_storage",
            "policy": "healthy_heartbeats_update_camera_only_unavailable_heartbeats_create_events",
        },
    }


def public_summary(db_path: Path) -> dict[str, Any]:
    summary = get_summary(db_path)
    latest_event = summary.get("latest_event")
    if isinstance(latest_event, dict):
        summary["latest_event"] = public_event(latest_event)
    return summary


def public_status(db_path: Path) -> dict[str, Any]:
    """Return safe status for product/admin clients without secrets or private paths."""
    now = datetime.now(timezone.utc)
    cameras = [public_camera(camera, now=now) for camera in list_cameras(db_path)]
    camera_health_counts: dict[str, int] = {}
    for camera in cameras:
        health_status = str(camera.get("health", {}).get("health_status") or "unknown")
        camera_health_counts[health_status] = camera_health_counts.get(health_status, 0) + 1
    return {
        "generated_at": utc_now(),
        "project": PROJECT_NAME,
        "mode": "aws-cpu-background-receiver",
        "cost_policy": {
            "rds_used": False,
            "gpu_used": False,
            "allowed_paid_resources": "already_running_cpu_ec2_only",
        },
        "camera_ingest_policy": {
            "aws_camera_hardware_available": False,
            "required_flow": "laptop_sender_pushes_metadata_or_frames_to_api",
            "stores_video_or_frames_by_default": False,
        },
        "summary": public_summary(db_path),
        "camera_health_counts": camera_health_counts,
        "cameras": cameras,
        "detector": build_detector_from_env().status(),
        "privacy": {
            "metadata_only": True,
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "stores_video_or_frames": False,
            "exposes_auth_hashes": False,
        },
    }


def list_local_capture_records(capture_dir: str | Path | None = None, *, limit: int = 10) -> dict[str, Any]:
    """Return recent local capture metadata without exposing private paths or pixels."""
    manifest_path = Path(capture_dir or CAPTURE_DIR) / "capture_manifest.jsonl"
    records: list[dict[str, Any]] = []
    if manifest_path.exists():
        lines = manifest_path.read_text(encoding="utf-8").splitlines()
        for line in reversed(lines):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            records.append(
                {
                    "camera_id": str(raw.get("camera_id") or ""),
                    "captured_at": str(raw.get("captured_at") or ""),
                    "file_name": Path(str(raw.get("file_name") or "")).name,
                    "size_bytes": int(raw.get("size_bytes") or 0),
                    "privacy": "local_private_frame_storage_manifest_only",
                }
            )
            if len(records) >= max(1, int(limit)):
                break
    return {
        "capture_enabled": True,
        "records": records,
        "record_count": len(records),
        "manifest_present": manifest_path.exists(),
        "privacy": {
            "local_only": True,
            "contains_private_paths": False,
            "contains_real_camera_pixels": False,
            "contains_stream_urls": False,
        },
    }


def dashboard_state(db_path: Path) -> dict[str, Any]:
    """Return a privacy-safe state bundle for frequent dashboard polling."""
    cameras = list_cameras(db_path)
    events = list_events(db_path, limit=20)
    risk_counts = {"high": 0, "medium": 0, "low": 0, "none": 0, "unknown": 0}
    status_counts: dict[str, int] = {}
    for event in events:
        risk = str(event.get("risk") or "unknown")
        risk_counts[risk if risk in risk_counts else "unknown"] += 1
        status = str(event.get("status") or "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
    return {
        "generated_at": utc_now(),
        "summary": public_summary(db_path),
        "auth": get_auth_summary(db_path),
        "detector": build_detector_from_env().status(),
        "captures": list_local_capture_records(limit=5),
        "risk_counts": risk_counts,
        "status_counts": status_counts,
        "cameras": [public_camera(camera) for camera in cameras],
        "events": [public_event(event) for event in events],
        "privacy": {
            "metadata_only": True,
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "stores_video_or_frames": False,
            "publishable": False,
        },
    }


def sanitize_probe_report(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep camera probe/capture status useful without exposing local paths."""
    probe = payload.get("probe") if isinstance(payload.get("probe"), dict) else {}
    capture = payload.get("capture") if isinstance(payload.get("capture"), dict) else {}
    allowed_probe = {
        "available": probe.get("available"),
        "backend": probe.get("backend"),
        "reason": probe.get("reason"),
        "device_count": probe.get("device_count"),
        "width": probe.get("width"),
        "height": probe.get("height"),
        "fps": probe.get("fps"),
        "frame_saved": probe.get("frame_saved"),
        "privacy": "metadata_only_no_private_paths",
    }
    allowed_capture = {
        "available": capture.get("available"),
        "captured": capture.get("captured"),
        "frame_saved": capture.get("frame_saved"),
        "backend": capture.get("backend"),
        "reason": capture.get("reason"),
        "file_name": capture.get("file_name"),
        "size_bytes": capture.get("size_bytes"),
        "captured_at": capture.get("captured_at"),
        "privacy": "metadata_only_no_private_paths",
    }
    return {
        "reported_at": utc_now(),
        "source": str(payload.get("source") or "camera_probe_report"),
        "probe": {key: value for key, value in allowed_probe.items() if value is not None},
        "capture": {key: value for key, value in allowed_capture.items() if value is not None},
        "privacy": {
            "metadata_only": True,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_real_camera_pixels": False,
        },
    }


def _event_actions_html(event: dict[str, Any]) -> str:
    status = str(event.get("status") or "")
    event_id = html.escape(str(event.get("id") or ""))
    if status == "new":
        return f'<button type="button" data-event-id="{event_id}" data-next-status="acknowledged">확인</button>'
    if status == "acknowledged":
        return f'<button type="button" data-event-id="{event_id}" data-next-status="resolved">해결</button>'
    if status == "resolved":
        return '<span class="small">처리 완료</span>'
    return '<span class="small">대기</span>'


def _event_row_html(event: dict[str, Any]) -> str:
    return (
        f"<tr data-risk=\"{html.escape(str(event.get('risk') or ''))}\" data-status=\"{html.escape(str(event.get('status') or ''))}\">"
        f"<td>{html.escape(str(event.get('id') or ''))}</td>"
        f"<td>{html.escape(str(event.get('camera_id') or ''))}</td>"
        f"<td>{html.escape(str(event.get('label') or ''))}</td>"
        f"<td>{float(event.get('confidence') or 0):.2f}</td>"
        f"<td>{html.escape(str(event.get('risk') or ''))}</td>"
        f"<td>{html.escape(str(event.get('status') or ''))}</td>"
        f"<td>{html.escape(str(event.get('created_at') or ''))}</td>"
        f"<td>{_event_actions_html(event)}</td></tr>"
    )


def _main_nav(active: str) -> str:
    items = [
        ("/", "home"),
        ("/dashboard", "dashboard"),
        ("/admin", "admin"),
        ("/events", "events"),
        ("/cameras", "cameras"),
        ("/ops", "ops"),
    ]
    return "".join(
        f'<a class="{"active" if key == active else ""}" href="{href}">{label}</a>'
        for href, key in items
        for label in [key]
    )


def dashboard_route_contract() -> dict[str, Any]:
    """Return the user-visible page/API map for split dashboard navigation."""
    pages = [
        {
            "path": "/",
            "name": "home",
            "concern": "entrypoint and mode summary",
            "primary_apis": ["/api/health", "/api/summary", "/api/dashboard-state", "/api/public-status"],
        },
        {
            "path": "/dashboard",
            "name": "dashboard",
            "concern": "live operator console",
            "primary_apis": ["/api/dashboard-state", "/api/detect-metadata", "/api/events/status", "/api/cameras/settings"],
        },
        {
            "path": "/admin",
            "name": "admin",
            "concern": "local auth, model status, and security policy",
            "primary_apis": ["/api/auth/status", "/api/detector/status", "/api/model/status"],
        },
        {
            "path": "/events",
            "name": "events",
            "concern": "privacy-safe event queue",
            "primary_apis": ["/api/events", "/api/events/status"],
        },
        {
            "path": "/cameras",
            "name": "cameras",
            "concern": "camera inventory and laptop sender workflow",
            "primary_apis": ["/api/cameras", "/api/cameras/config", "/api/cameras/heartbeat", "/api/cameras/probe-report"],
        },
        {
            "path": "/ops",
            "name": "ops",
            "concern": "AWS CPU process, smoke checks, and cost guardrails",
            "primary_apis": ["/api/health", "/api/summary", "/api/dashboard-state", "/api/public-status"],
        },
    ]
    return {
        "generated_at": utc_now(),
        "project": PROJECT_NAME,
        "pages": pages,
        "policy": {
            "split_concerns": True,
            "rds_used": False,
            "gpu_used": False,
            "aws_camera_hardware_available": False,
            "required_camera_flow": "laptop_sender_pushes_metadata_or_approved_private_frame_metadata",
            "public_payloads_hide_stream_urls_private_paths_and_pixels": True,
        },
    }


def _page_shell(*, title: str, active: str, content: str) -> bytes:
    body = f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#f7f8fa;color:#111827;margin:0}}
header{{background:#111827;color:#f9fafb;padding:18px 24px}}
main{{max-width:1180px;margin:0 auto;padding:20px 24px 36px}}
nav{{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}}
nav a{{color:#dbeafe;background:#1f2937;border:1px solid #374151;border-radius:8px;padding:8px 10px;text-decoration:none}}
nav a.active{{background:#2563eb;color:white;border-color:#2563eb}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}}
.card{{background:white;border:1px solid #e5e7eb;border-radius:8px;padding:16px;margin:14px 0}}
table{{width:100%;border-collapse:collapse;background:white}}th,td{{border-bottom:1px solid #e5e7eb;padding:8px;text-align:left;vertical-align:top}}th{{color:#374151}}
.badge{{display:inline-block;background:#0f766e;color:white;border-radius:999px;padding:3px 9px;font-size:12px}}
.warn{{background:#a16207}}.block{{background:#991b1b}}.muted{{color:#6b7280;font-size:13px}}
a.button{{display:inline-block;background:#2563eb;color:white;border-radius:8px;padding:8px 10px;text-decoration:none;margin:3px 3px 3px 0}}
code{{background:#eef2ff;padding:2px 5px;border-radius:5px}}
</style></head><body>
<header><h1>{html.escape(title)}</h1><nav>{_main_nav(active)}</nav></header>
<main>{content}</main>
</body></html>"""
    return body.encode("utf-8")


def render_home(db_path: Path) -> bytes:
    summary = public_summary(db_path)
    content = f"""
<div class="grid">
  <section class="card"><h2>제품 대시보드</h2><p>카메라, 이벤트, 모델 상태를 분리된 화면에서 확인합니다.</p><p><a class="button" href="/dashboard">운영 화면</a><a class="button" href="/events">이벤트</a><a class="button" href="/cameras">카메라</a></p></section>
  <section class="card"><h2>현재 요약</h2><p>카메라 <b>{summary.get('camera_count', 0)}</b>대 / 이벤트 <b>{summary.get('event_count', 0)}</b>건 / 신규 <b>{summary.get('new_event_count', 0)}</b>건</p><p class="muted">polling API는 stream URL, 로컬 경로, 프레임 픽셀을 노출하지 않습니다.</p></section>
  <section class="card"><h2>AWS CPU 모드</h2><p><span class="badge">RDS unused</span> <span class="badge">GPU unused</span></p><p class="muted">이 EC2는 서버/API/대시보드 수신 로직을 담당합니다. 노트북 카메라 프레임은 laptop sender가 API로 push해야 합니다.</p></section>
</div>
<section class="card"><h2>빠른 API</h2><p><a class="button" href="/api/health">health</a><a class="button" href="/api/summary">summary</a><a class="button" href="/api/dashboard-state">dashboard-state</a><a class="button" href="/api/public-status">public-status</a><a class="button" href="/api/dashboard-routes">dashboard-routes</a></p></section>
"""
    return _page_shell(title=f"{PROJECT_NAME} 홈", active="home", content=content)


def render_admin(db_path: Path) -> bytes:
    auth = get_auth_summary(db_path)
    detector = build_detector_from_env().status()
    content = f"""
<div class="grid">
  <section class="card"><h2>인증</h2><p>사용자 {auth.get('user_count', 0)}명 / 활성 세션 {auth.get('active_session_count', 0)}개</p><p><span class="badge warn">local mock only</span></p></section>
  <section class="card"><h2>모델</h2><p>{html.escape(str(detector.get('model_status')))} / {html.escape(str(detector.get('backend_type')))}</p><p class="muted">실제 YOLO 로딩은 모델 파일과 승인 전까지 비활성입니다.</p></section>
  <section class="card"><h2>보안 정책</h2><p><span class="badge">metadata only</span> <span class="badge">no frame API</span></p><p class="muted">비밀번호 해시, 토큰 해시, 스트림 URL, 로컬 경로를 공개 API에 표시하지 않습니다.</p></section>
</div>
<section class="card"><h2>관리 API</h2><p><a class="button" href="/api/auth/status">auth status</a><a class="button" href="/api/detector/status">detector</a><a class="button" href="/api/model/status">model</a></p></section>
"""
    return _page_shell(title=f"{PROJECT_NAME} admin", active="admin", content=content)


def render_events_page(db_path: Path) -> bytes:
    events = [public_event(event) for event in list_events(db_path, limit=100)]
    rows = "".join(
        f"<tr><td>{html.escape(str(e.get('id')))}</td><td>{html.escape(str(e.get('camera_id')))}</td><td>{html.escape(str(e.get('label')))}</td><td>{html.escape(str(e.get('risk')))}</td><td>{html.escape(str(e.get('status')))}</td><td>{float(e.get('confidence') or 0):.2f}</td><td>{html.escape(str(e.get('created_at')))}</td></tr>"
        for e in events
    ) or "<tr><td colspan=7>이벤트 없음</td></tr>"
    content = f"""
<section class="card"><h2>이벤트 큐</h2><p class="muted">상세 detector payload와 private path는 이 화면/API에 노출하지 않습니다. 처리는 운영 화면의 이벤트 버튼 또는 <code>/api/events/status</code>로 진행합니다.</p><table><thead><tr><th>ID</th><th>카메라</th><th>라벨</th><th>위험</th><th>상태</th><th>신뢰도</th><th>시간</th></tr></thead><tbody>{rows}</tbody></table></section>
<section class="card"><h2>이벤트 API</h2><p><a class="button" href="/api/events">events json</a><a class="button" href="/api/dashboard-state">dashboard-state</a></p></section>
"""
    return _page_shell(title=f"{PROJECT_NAME} events", active="events", content=content)


def render_cameras_page(db_path: Path) -> bytes:
    cameras = [public_camera(camera) for camera in list_cameras(db_path)]
    rows = "".join(
        f"<tr><td>{html.escape(str(c.get('camera_id')))}</td><td>{html.escape(str(c.get('name')))}</td><td>{html.escape(str(c.get('location')))}</td><td>{html.escape(str(c.get('status')))}</td><td>{html.escape(str(c.get('health', {}).get('health_status')))}</td><td>{html.escape(str(c.get('connection', {}).get('status')))}</td><td>{html.escape(str(c.get('last_seen_at') or ''))}</td></tr>"
        for c in cameras
    ) or "<tr><td colspan=7>등록된 카메라 없음</td></tr>"
    content = f"""
<section class="card"><h2>카메라 상태</h2><table><thead><tr><th>ID</th><th>이름</th><th>위치</th><th>상태</th><th>health</th><th>connection</th><th>last seen</th></tr></thead><tbody>{rows}</tbody></table></section>
<section class="card"><h2>노트북 sender 워크플로</h2><p>AWS에는 카메라 하드웨어가 없습니다. Windows/노트북 sender, 즉 laptop sender가 <code>/api/cameras/heartbeat</code>, <code>/api/cameras/probe-report</code>, <code>/api/detect-metadata</code>로 metadata를 push해야 합니다.</p><p><a class="button" href="/api/cameras">cameras json</a></p></section>
"""
    return _page_shell(title=f"{PROJECT_NAME} cameras", active="cameras", content=content)


def render_ops_page(db_path: Path) -> bytes:
    status = public_status(db_path)
    content = f"""
<div class="grid">
  <section class="card"><h2>운영 모드</h2><p>{html.escape(str(status.get('mode')))}</p><p><span class="badge">AWS CPU receiver</span></p></section>
  <section class="card"><h2>비용 제한</h2><p><span class="badge">current EC2 only</span> <span class="badge block">GPU not approved</span> <span class="badge block">RDS not used</span></p></section>
  <section class="card"><h2>데이터 정책</h2><p><span class="badge">no real video storage</span></p><p class="muted">실제 프레임/영상 저장, RDS, GPU, 배포 변경은 사용자 승인 전까지 진행하지 않습니다.</p></section>
</div>
<section class="card"><h2>Smoke API</h2><p><a class="button" href="/api/health">app health</a><a class="button" href="/api/summary">summary</a><a class="button" href="/api/dashboard-state">dashboard-state</a><a class="button" href="/api/public-status">public-status</a></p></section>
"""
    return _page_shell(title=f"{PROJECT_NAME} ops", active="ops", content=content)


def render_dashboard(db_path: Path) -> bytes:
    summary = get_summary(db_path)
    cameras = list_cameras(db_path)
    events = list_events(db_path, limit=20)
    risk_counts = {"high": 0, "medium": 0, "low": 0, "none": 0, "unknown": 0}
    status_counts: dict[str, int] = {}
    for event in events:
        risk = str(event.get("risk") or "unknown")
        risk_counts[risk if risk in risk_counts else "unknown"] += 1
        status = str(event.get("status") or "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
    camera_rows = "".join(
        f"<tr><td>{html.escape(c['camera_id'])}</td><td>{html.escape(c['name'])}</td><td>{html.escape(c['location'])}</td><td>{html.escape(c['status'])}</td><td>{html.escape(camera_public_health(c)['health_status'])}</td><td>{html.escape(camera_connection_status(c)['status'])}</td><td>{html.escape(camera_probe_summary_text(c))}</td><td>{html.escape(str(c.get('last_seen_at') or '없음'))}</td><td>{html.escape(str(c.get('heartbeat_interval_seconds', 30)))}</td></tr>"
        for c in cameras
    ) or "<tr><td colspan=9>등록된 카메라 없음</td></tr>"
    event_rows = "".join(_event_row_html(e) for e in events) or "<tr><td colspan=8>이벤트 없음</td></tr>"
    detector_status = build_detector_from_env().status()
    body = f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{PROJECT_NAME} 관리자 대시보드</title>
<meta http-equiv="refresh" content="10">
<style>
body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#101318;color:#f4f7fb;margin:24px}}
.card{{background:#171d26;border:1px solid #2b3544;border-radius:16px;padding:18px;margin:14px 0;box-shadow:0 10px 30px #0005}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px}}
nav{{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0 14px}}
nav a{{color:#dbeafe;background:#1f2937;border:1px solid #334155;border-radius:8px;padding:8px 10px;text-decoration:none}}
nav a.active{{background:#2563eb;color:white;border-color:#2563eb}}
table{{width:100%;border-collapse:collapse}}th,td{{border-bottom:1px solid #2b3544;padding:8px;text-align:left}}th{{color:#9ed0ff}}
a,button,select,input{{background:#2563eb;color:white;padding:8px 12px;border-radius:10px;text-decoration:none;border:0}}
select,input{{background:#111827;border:1px solid #334155}}
.badge{{display:inline-block;background:#0a7f35;color:white;border-radius:999px;padding:3px 9px;font-size:12px}}
.risk-high{{background:#991b1b}}.risk-medium{{background:#a16207}}.risk-low{{background:#0369a1}}.risk-none{{background:#166534}}.risk-unknown{{background:#475569}}
.small{{color:#a8b3c5;font-size:13px}}
</style></head><body>
<h1>{PROJECT_NAME} 관리자 대시보드</h1>
<nav>{_main_nav("dashboard")}</nav>
<p class="small">현재 노트북 로컬 MVP / 기존 ABC_PROJECT와 격리 / 자동 새로고침 10초</p>
<div class="grid">
 <div class="card"><h2>카메라</h2><p><span class="badge">online <span id="online-camera-count">{summary['online_camera_count']}</span></span></p><p>총 <span id="camera-count">{summary['camera_count']}</span>대</p></div>
 <div class="card"><h2>이벤트</h2><p><span class="badge">new <span id="new-event-count">{summary['new_event_count']}</span></span></p><p>총 <span id="event-count">{summary['event_count']}</span>건</p><p class="small">마지막 갱신: <span id="dashboard-state-generated">초기 HTML</span></p></div>
 <div class="card"><h2>테스트 이벤트</h2><p class="small">실카메라/YOLO 연결 전 UI 확인용</p><p><a href="/api/simulate-detection?camera_id=laptop-cam-1">생성하기</a></p></div>
 <div class="card"><h2>detect-metadata 테스트</h2><p class="small">영상/프레임 없이 synthetic metadata만 POST하여 detector 계약과 이벤트 생성을 검증합니다.</p><p><button id="detect-metadata-test-button" type="button">metadata 검증 실행</button></p><p class="small">마지막 검증: <span id="detect-metadata-result">아직 실행 안 함</span></p></div>
 <div class="card"><h2>위험도 요약</h2><p><span class="badge risk-high">high <span id="risk-high-count">{risk_counts['high']}</span></span> <span class="badge risk-medium">medium <span id="risk-medium-count">{risk_counts['medium']}</span></span></p><p><span class="badge risk-low">low <span id="risk-low-count">{risk_counts['low']}</span></span> <span class="badge risk-none">none <span id="risk-none-count">{risk_counts['none']}</span></span></p></div>
 <div class="card"><h2>모델 상태</h2><p><span class="badge" id="model-status">{html.escape(str(detector_status['model_status']))}</span></p><p class="small">backend <span id="detector-backend">{html.escape(str(detector_status['backend_type']))}</span> / real inference <span id="real-model-active">{str(detector_status['real_model_inference_active']).lower()}</span></p></div>
 <div class="card"><h2>로컬 캡처</h2><p><span class="badge">private local</span></p><p class="small">최근 manifest <span id="capture-record-count">0</span>건 / 파일명만 표시</p><p class="small" id="latest-capture">아직 확인 안 함</p></div>
 <div class="card"><h2>로컬 로그인 mock</h2><p><span class="badge">local-only</span></p><p class="small">users/sessions DB + stdlib hashlib salt 해시. 외부 공개 전용 아님.</p><p class="small">상태: <span id="auth-status">로그인 안 됨</span></p><p class="small">사용자 <span id="auth-user-count">0</span> / 활성 세션 <span id="auth-active-session-count">0</span></p></div>
</div>
<div class="card"><h2>개인정보/저장 정책</h2><p><span class="badge">metadata-only</span> 프레임/영상 저장 없음, polling API는 stream_url과 로컬 경로를 제외합니다.</p></div>
<div class="card"><h2>로컬 인증</h2><p class="small">개발용 mock 인증입니다. 토큰은 브라우저 localStorage에만 저장되며 서버 응답은 password_hash/token_hash를 노출하지 않습니다.</p><form id="auth-form"><p><label>이메일 <input id="auth-email" type="email" value="admin@example.local"></label> <label>표시명 <input id="auth-display-name" value="관리자"></label> <label>비밀번호 <input id="auth-password" type="password" value="local-test-password"></label></p><p><button type="button" id="auth-signup-button">가입</button> <button type="button" id="auth-login-button">로그인</button> <button type="button" id="auth-me-button">내 세션 확인</button> <button type="button" id="auth-sessions-button">세션 목록</button> <button type="button" id="auth-logout-button">로그아웃</button> <button type="button" id="auth-logout-all-button">전체 세션 로그아웃</button></p><p class="small">결과: <span id="auth-result">대기</span></p></form></div>
<div class="card"><h2>카메라 목록</h2><table><thead><tr><th>ID</th><th>이름</th><th>위치</th><th>상태</th><th>health</th><th>connection</th><th>probe/capture</th><th>last_seen</th><th>heartbeat(초)</th></tr></thead><tbody id="camera-rows">{camera_rows}</tbody></table></div>
<div class="card"><h2>카메라 설정</h2><p class="small">stream_url은 화면에 표시하지 않고 DB에 보존합니다. ROI/threshold/FPS/cooldown만 metadata 정책으로 갱신합니다.</p><form id="camera-settings-form"><p><label>카메라 ID <input id="settings-camera-id" value="laptop-cam-1"></label> <label>FPS <input id="settings-fps" type="number" min="1" max="30" value="2"></label> <label>threshold <input id="settings-threshold" type="number" min="0" max="1" step="0.01" value="0.55"></label> <label>cooldown(초) <input id="settings-cooldown" type="number" min="0" value="30"></label> <label>heartbeat(초) <input id="settings-heartbeat" type="number" min="1" value="30"></label></p><p><button type="submit">설정 저장</button> <span class="small" id="settings-update-result">아직 저장 안 함</span></p></form></div>
<div class="card"><h2>이벤트 목록</h2><p class="small">필터: <select id="risk-filter"><option value="all">모든 위험도</option><option value="high">high</option><option value="medium">medium</option><option value="low">low</option><option value="none">none</option><option value="unknown">unknown</option></select> <select id="status-filter"><option value="all">모든 상태</option><option value="new">new</option><option value="acknowledged">acknowledged</option><option value="resolved">resolved</option></select> <span id="visible-event-count">{len(events)}</span>건 표시 / 상태 변경: <span id="event-status-update-result">대기</span></p><table><thead><tr><th>ID</th><th>카메라</th><th>라벨</th><th>신뢰도</th><th>위험도</th><th>상태</th><th>시간</th><th>처리</th></tr></thead><tbody id="event-rows">{event_rows}</tbody></table></div>
<div class="card"><h2>API</h2><p><a href="/api/health">health</a> <a href="/api/summary">summary</a> <a href="/api/dashboard-state">dashboard-state</a> <a href="/api/public-status">public-status</a> <a href="/api/dashboard-routes">dashboard-routes</a> <a href="/api/detector/status">detector-status</a> <a href="/api/model/status">model-status</a> <a href="/api/auth/status">auth-status</a> <a href="/api/cameras">cameras</a> <a href="/api/events">events</a> <a href="/api/captures/recent">captures-recent</a></p><p class="small">POST /api/detect-metadata: CPU fallback detector, metadata-only, 프레임 저장 없음</p><p class="small">POST /api/auth/signup, /api/auth/login, /api/auth/me, /api/auth/sessions, /api/auth/logout, /api/auth/logout-all: 로컬 mock 세션 검증용. me/sessions/logout/logout-all은 Authorization: Bearer 토큰도 허용합니다.</p></div>
<script>
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (ch) => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[ch]));
function cameraProbeSummary(c) {{
  const lastProbe = c.settings?.last_probe;
  if (!lastProbe) return 'no report';
  const probe = lastProbe.probe || {{}};
  const capture = lastProbe.capture || {{}};
  const captured = capture.captured === true ? 'capture yes' : capture.captured === false ? 'capture no' : 'capture unknown';
  const fileName = capture.file_name ? ` / ${{capture.file_name}}` : '';
  return `probe ${{probe.available ?? 'unknown'}} / ${{probe.backend || 'unknown'}} / ${{captured}}${{fileName}}`;
}}
async function refreshDashboardState() {{
  const response = await fetch('/api/dashboard-state', {{cache: 'no-store'}});
  if (!response.ok) return;
  const data = await response.json();
  document.getElementById('camera-count').textContent = data.summary.camera_count;
  document.getElementById('online-camera-count').textContent = data.summary.online_camera_count;
  document.getElementById('event-count').textContent = data.summary.event_count;
  document.getElementById('new-event-count').textContent = data.summary.new_event_count;
  document.getElementById('dashboard-state-generated').textContent = data.generated_at;
  document.getElementById('risk-high-count').textContent = data.risk_counts.high || 0;
  document.getElementById('risk-medium-count').textContent = data.risk_counts.medium || 0;
  document.getElementById('risk-low-count').textContent = data.risk_counts.low || 0;
  document.getElementById('risk-none-count').textContent = data.risk_counts.none || 0;
  document.getElementById('auth-user-count').textContent = data.auth?.user_count || 0;
  document.getElementById('auth-active-session-count').textContent = data.auth?.active_session_count || 0;
  document.getElementById('model-status').textContent = data.detector?.model_status || 'unknown';
  document.getElementById('detector-backend').textContent = data.detector?.backend_type || 'unknown';
  document.getElementById('real-model-active').textContent = String(data.detector?.real_model_inference_active || false);
  document.getElementById('capture-record-count').textContent = data.captures?.record_count || 0;
  const latestCapture = data.captures?.records?.[0];
  document.getElementById('latest-capture').textContent = latestCapture ? `${{latestCapture.captured_at}} / ${{latestCapture.camera_id}} / ${{latestCapture.file_name}}` : '최근 캡처 manifest 없음';
  document.getElementById('camera-rows').innerHTML = data.cameras.length ? data.cameras.map((c) => `<tr><td>${{esc(c.camera_id)}}</td><td>${{esc(c.name)}}</td><td>${{esc(c.location)}}</td><td>${{esc(c.status)}}</td><td>${{esc(c.health?.health_status || 'unknown')}}</td><td>${{esc(c.connection?.status || 'unknown')}}</td><td>${{esc(cameraProbeSummary(c))}}</td><td>${{esc(c.last_seen_at || '없음')}}</td><td>${{esc(c.heartbeat_interval_seconds || 30)}}</td></tr>`).join('') : '<tr><td colspan=9>등록된 카메라 없음</td></tr>';
  document.getElementById('event-rows').innerHTML = data.events.length ? data.events.map(renderEventRow).join('') : '<tr><td colspan=8>이벤트 없음</td></tr>';
  bindEventStatusButtons();
  applyEventFilters();
}}
function applyEventFilters() {{
  const risk = document.getElementById('risk-filter')?.value || 'all';
  const status = document.getElementById('status-filter')?.value || 'all';
  let visible = 0;
  document.querySelectorAll('#event-rows tr').forEach((row) => {{
    const rowRisk = row.getAttribute('data-risk') || '';
    const rowStatus = row.getAttribute('data-status') || '';
    const show = (risk === 'all' || rowRisk === risk) && (status === 'all' || rowStatus === status);
    row.style.display = show ? '' : 'none';
    if (show && row.hasAttribute('data-risk')) visible += 1;
  }});
  document.getElementById('visible-event-count').textContent = visible;
}}
function renderEventActions(e) {{
  if (e.status === 'new') return `<button type="button" data-event-id="${{esc(e.id)}}" data-next-status="acknowledged">확인</button>`;
  if (e.status === 'acknowledged') return `<button type="button" data-event-id="${{esc(e.id)}}" data-next-status="resolved">해결</button>`;
  if (e.status === 'resolved') return '<span class="small">처리 완료</span>';
  return '<span class="small">대기</span>';
}}
function renderEventRow(e) {{
  return `<tr data-risk="${{esc(e.risk)}}" data-status="${{esc(e.status)}}"><td>${{esc(e.id)}}</td><td>${{esc(e.camera_id)}}</td><td>${{esc(e.label)}}</td><td>${{Number(e.confidence || 0).toFixed(2)}}</td><td>${{esc(e.risk)}}</td><td>${{esc(e.status)}}</td><td>${{esc(e.created_at)}}</td><td>${{renderEventActions(e)}}</td></tr>`;
}}
async function runDetectMetadataTest() {{
  const result = document.getElementById('detect-metadata-result');
  result.textContent = '요청 중...';
  try {{
    const response = await fetch('/api/detect-metadata', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{
        camera_id: 'laptop-cam-1',
        metadata: {{motion_score: 0.62, obstruction_score: 0.86, camera_available: true, source: 'dashboard_button_synthetic'}},
        status: 'new'
      }})
    }});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${{response.status}}`);
    const eventText = data.event ? `event #${{data.event.id}} ${{data.event.label}}/${{data.event.risk}}` : '이벤트 미발행';
    result.textContent = `${{new Date().toLocaleTimeString()}} 성공: ${{eventText}}`;
    await refreshDashboardState();
  }} catch (err) {{
    result.textContent = `오류: ${{err.message || err}}`;
  }}
}}
async function saveCameraSettings(event) {{
  event.preventDefault();
  const result = document.getElementById('settings-update-result');
  result.textContent = '저장 중...';
  try {{
    const response = await fetch('/api/cameras/settings', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{
        camera_id: document.getElementById('settings-camera-id').value.trim(),
        heartbeat_interval_seconds: Number(document.getElementById('settings-heartbeat').value || 30),
        settings: {{
          fps: Number(document.getElementById('settings-fps').value || 2),
          confidence_threshold: Number(document.getElementById('settings-threshold').value || 0.55),
          event_cooldown_seconds: Number(document.getElementById('settings-cooldown').value || 0)
        }}
      }})
    }});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${{response.status}}`);
    result.textContent = `${{new Date().toLocaleTimeString()}} 저장됨: ${{data.camera.camera_id}}`;
    await refreshDashboardState();
  }} catch (err) {{
    result.textContent = `오류: ${{err.message || err}}`;
  }}
}}
function authToken() {{
  return localStorage.getItem('abcRoadCctvSessionToken') || '';
}}
function setAuthToken(token) {{
  if (token) localStorage.setItem('abcRoadCctvSessionToken', token);
  else localStorage.removeItem('abcRoadCctvSessionToken');
  document.getElementById('auth-status').textContent = token ? '토큰 저장됨' : '로그인 안 됨';
}}
function authPayload() {{
  return {{
    email: document.getElementById('auth-email').value.trim(),
    display_name: document.getElementById('auth-display-name').value.trim(),
    password: document.getElementById('auth-password').value
  }};
}}
async function postAuth(path, payload, useBearer = false) {{
  const headers = {{'Content-Type': 'application/json'}};
  if (useBearer && authToken()) headers.Authorization = `Bearer ${{authToken()}}`;
  const response = await fetch(path, {{method: 'POST', headers, body: JSON.stringify(payload || {{}})}});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `HTTP ${{response.status}}`);
  return data;
}}
async function runAuthAction(action) {{
  const result = document.getElementById('auth-result');
  result.textContent = '요청 중...';
  try {{
    let data;
    if (action === 'signup') data = await postAuth('/api/auth/signup', authPayload());
    if (action === 'login') {{
      data = await postAuth('/api/auth/login', authPayload());
      setAuthToken(data.session?.session_token || '');
    }}
    if (action === 'me') data = await postAuth('/api/auth/me', {{}}, true);
    if (action === 'sessions') data = await postAuth('/api/auth/sessions', {{}}, true);
    if (action === 'logout') {{
      data = await postAuth('/api/auth/logout', {{}}, true);
      setAuthToken('');
    }}
    if (action === 'logoutAll') {{
      data = await postAuth('/api/auth/logout-all', {{}}, true);
      setAuthToken('');
    }}
    const email = data?.user?.email || document.getElementById('auth-email').value.trim();
    const summary = data?.summary ? ` active ${{data.summary.active}} / total ${{data.summary.total}}` : '';
    result.textContent = `${{new Date().toLocaleTimeString()}} ${{action}} 성공 ${{email}}${{summary}}`;
  }} catch (err) {{
    result.textContent = `오류: ${{err.message || err}}`;
  }}
}}
async function updateEventStatus(eventId, nextStatus) {{
  const result = document.getElementById('event-status-update-result');
  result.textContent = '요청 중...';
  try {{
    const response = await fetch('/api/events/status', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{event_id: Number(eventId), status: nextStatus}})
    }});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${{response.status}}`);
    result.textContent = `${{new Date().toLocaleTimeString()}} #${{data.event.id}} → ${{data.event.status}}`;
    await refreshDashboardState();
  }} catch (err) {{
    result.textContent = `오류: ${{err.message || err}}`;
  }}
}}
function bindEventStatusButtons() {{
  document.querySelectorAll('[data-event-id][data-next-status]').forEach((button) => {{
    button.onclick = () => updateEventStatus(button.getAttribute('data-event-id'), button.getAttribute('data-next-status'));
  }});
}}
document.getElementById('detect-metadata-test-button')?.addEventListener('click', runDetectMetadataTest);
document.getElementById('camera-settings-form')?.addEventListener('submit', saveCameraSettings);
document.getElementById('auth-signup-button')?.addEventListener('click', () => runAuthAction('signup'));
document.getElementById('auth-login-button')?.addEventListener('click', () => runAuthAction('login'));
document.getElementById('auth-me-button')?.addEventListener('click', () => runAuthAction('me'));
document.getElementById('auth-sessions-button')?.addEventListener('click', () => runAuthAction('sessions'));
document.getElementById('auth-logout-button')?.addEventListener('click', () => runAuthAction('logout'));
document.getElementById('auth-logout-all-button')?.addEventListener('click', () => runAuthAction('logoutAll'));
document.getElementById('risk-filter')?.addEventListener('change', applyEventFilters);
document.getElementById('status-filter')?.addEventListener('change', applyEventFilters);
setAuthToken(authToken());
refreshDashboardState();
setInterval(refreshDashboardState, 5000);
</script>
</body></html>"""
    return body.encode("utf-8")


class LocalMvpHandler(BaseHTTPRequestHandler):
    db_path: Path

    def send_json(self, data: Any, status: int = 200) -> None:
        body = json_bytes(data)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError("invalid_json") from exc
        if not isinstance(data, dict):
            raise ValueError("json_body_must_be_object")
        return data

    def bearer_token(self) -> str:
        header = self.headers.get("Authorization", "")
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "bearer":
            return ""
        return value.strip()

    def session_token_from_request(self, payload: dict[str, Any]) -> str:
        return self.bearer_token() or str(payload.get("session_token") or "").strip()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)
        if path == "/":
            self.send_html(render_home(self.db_path))
        elif path in ("/dashboard", "/project"):
            self.send_html(render_dashboard(self.db_path))
        elif path == "/admin":
            self.send_html(render_admin(self.db_path))
        elif path == "/events":
            self.send_html(render_events_page(self.db_path))
        elif path == "/cameras":
            self.send_html(render_cameras_page(self.db_path))
        elif path == "/ops":
            self.send_html(render_ops_page(self.db_path))
        elif path == "/api/health":
            self.send_json(
                {
                    "status": "ok",
                    "project": PROJECT_NAME,
                    "mode": "aws-cpu-background-receiver",
                    "rds": {"used": False},
                    "gpu": {"approved": False, "used": False},
                    "camera_hardware": {"available_on_aws": False, "required_sender": "laptop_push_sender"},
                }
            )
        elif path == "/api/summary":
            self.send_json(get_summary(self.db_path))
        elif path == "/api/dashboard-state":
            self.send_json(dashboard_state(self.db_path))
        elif path == "/api/dashboard-routes":
            self.send_json(dashboard_route_contract())
        elif path == "/api/captures/recent":
            self.send_json(list_local_capture_records(limit=int(params.get("limit", ["10"])[0] or 10)))
        elif path == "/api/public-status":
            self.send_json(public_status(self.db_path))
        elif path in ("/api/detector/status", "/api/model/status"):
            self.send_json({"detector": build_detector_from_env().status()})
        elif path == "/api/auth/status":
            self.send_json(
                {
                    "auth": get_auth_summary(self.db_path),
                    "policy": {
                        "local_mock_only": True,
                        "contains_user_identities": False,
                        "exposes_password_digest": False,
                        "exposes_session_digest": False,
                        "exposes_session_tokens": False,
                    },
                }
            )
        elif path == "/api/auth/me":
            session_token = self.bearer_token()
            user = get_user_by_session(self.db_path, session_token)
            if user is None:
                self.send_json({"error": "invalid_session"}, status=401)
                return
            self.send_json({"user": user, "policy": {"local_mock_only": True}})
        elif path == "/api/auth/sessions":
            session_token = self.bearer_token()
            user = get_user_by_session(self.db_path, session_token)
            if user is None:
                self.send_json({"error": "invalid_session"}, status=401)
                return
            self.send_json(
                {
                    "user": user,
                    "summary": get_session_summary(self.db_path, user_id=int(user["id"])),
                    "sessions": list_user_sessions(self.db_path, user_id=int(user["id"])),
                    "policy": {"local_mock_only": True, "exposes_session_digest": False},
                }
            )
        elif path == "/api/cameras":
            self.send_json(
                {
                    "cameras": [public_camera(camera) for camera in list_cameras(self.db_path)],
                    "privacy": {
                        "contains_stream_urls": False,
                        "contains_private_paths": False,
                        "metadata_only": True,
                    },
                }
            )
        elif path == "/api/cameras/config":
            camera_id = str(params.get("camera_id", [""])[0] or "").strip()
            if not camera_id:
                self.send_json({"error": "camera_id_required"}, status=400)
                return
            cameras_by_id = {camera["camera_id"]: camera for camera in list_cameras(self.db_path)}
            camera = cameras_by_id.get(camera_id)
            if camera is None:
                self.send_json({"error": "camera_not_found"}, status=404)
                return
            self.send_json({"camera_config": public_camera_sender_config(camera)})
        elif path == "/api/events":
            self.send_json(
                {
                    "events": [public_event(event) for event in list_events(self.db_path)],
                    "privacy": {
                        "contains_private_details": False,
                        "contains_stream_urls": False,
                        "contains_private_paths": False,
                        "metadata_only": True,
                    },
                }
            )
        elif path == "/api/simulate-detection":
            camera_id = params.get("camera_id", ["laptop-cam-1"])[0]
            self.send_json({"event": synthetic_event(self.db_path, camera_id)})
        else:
            self.send_json({"error": "not_found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            payload = self.read_json_body()
        except ValueError as exc:
            self.send_json({"error": str(exc)}, status=400)
            return

        if path == "/api/cameras":
            camera_id = str(payload.get("camera_id") or "").strip()
            if not camera_id:
                self.send_json({"error": "camera_id_required"}, status=400)
                return
            camera = upsert_camera(
                self.db_path,
                camera_id=camera_id,
                name=str(payload.get("name") or camera_id),
                location=str(payload.get("location") or ""),
                status=str(payload.get("status") or "online"),
                stream_url=payload.get("stream_url") if payload.get("stream_url") else None,
                settings=payload.get("settings") if isinstance(payload.get("settings"), dict) else {},
                heartbeat_interval_seconds=int(payload.get("heartbeat_interval_seconds") or 30),
            )
            self.send_json({"camera": camera})
        elif path == "/api/cameras/settings":
            camera_id = str(payload.get("camera_id") or "").strip()
            if not camera_id:
                self.send_json({"error": "camera_id_required"}, status=400)
                return
            settings_payload = payload.get("settings")
            settings: dict[str, Any] = settings_payload if isinstance(settings_payload, dict) else {}
            heartbeat_raw = payload.get("heartbeat_interval_seconds")
            heartbeat_interval = int(heartbeat_raw) if heartbeat_raw not in (None, "") else None
            camera = update_camera_settings(
                self.db_path,
                camera_id=camera_id,
                settings=settings,
                heartbeat_interval_seconds=heartbeat_interval,
            )
            if camera is None:
                self.send_json({"error": "camera_not_found"}, status=404)
                return
            self.send_json({"camera": camera, "policy": {"metadata_only": True, "private_endpoint_preserved": True}})
        elif path == "/api/cameras/heartbeat":
            camera_id = str(payload.get("camera_id") or "").strip()
            if not camera_id:
                self.send_json({"error": "camera_id_required"}, status=400)
                return
            camera = update_camera_heartbeat(
                self.db_path,
                camera_id=camera_id,
                status=str(payload.get("status") or "online"),
            )
            if camera is None:
                camera = upsert_camera(
                    self.db_path,
                    camera_id=camera_id,
                    name=camera_id,
                    location="registered by heartbeat",
                    status=str(payload.get("status") or "online"),
                )
                camera = update_camera_heartbeat(
                    self.db_path,
                    camera_id=camera_id,
                    status=str(payload.get("status") or "online"),
                ) or camera
            metadata_payload = payload.get("metadata")
            metadata: dict[str, Any] = metadata_payload if isinstance(metadata_payload, dict) else {}
            event_payload = heartbeat_event_payload(camera_id, metadata)
            event = create_event(self.db_path, **event_payload) if event_payload else None
            self.send_json(
                {
                    "camera": public_camera(camera),
                    "event": event,
                    "policy": {
                        "status": "camera_health_event_created" if event else "heartbeat_camera_state_only",
                        "healthy_heartbeats_create_events": False,
                        "unavailable_heartbeats_create_events": True,
                    },
                }
            )
        elif path == "/api/cameras/probe-report":
            camera_id = str(payload.get("camera_id") or "").strip()
            if not camera_id:
                self.send_json({"error": "camera_id_required"}, status=400)
                return
            camera = update_camera_heartbeat(
                self.db_path,
                camera_id=camera_id,
                status=str(payload.get("status") or "online"),
            )
            if camera is None:
                camera = upsert_camera(
                    self.db_path,
                    camera_id=camera_id,
                    name=str(payload.get("name") or camera_id),
                    location=str(payload.get("location") or "registered by probe report"),
                    status=str(payload.get("status") or "online"),
                )
                camera = update_camera_heartbeat(
                    self.db_path,
                    camera_id=camera_id,
                    status=str(payload.get("status") or "online"),
                ) or camera
            report = sanitize_probe_report(payload)
            updated = update_camera_settings(
                self.db_path,
                camera_id=camera_id,
                settings={"last_probe": report},
            )
            self.send_json(
                {
                    "camera": public_camera(updated or camera),
                    "probe_report": report,
                    "policy": {
                        "metadata_only": True,
                        "contains_private_paths": False,
                        "private_endpoint_preserved": True,
                    },
                }
            )
        elif path == "/api/events":
            camera_id = str(payload.get("camera_id") or "").strip()
            label = str(payload.get("label") or "").strip()
            if not camera_id or not label:
                self.send_json({"error": "camera_id_and_label_required"}, status=400)
                return
            known_cameras = {camera["camera_id"] for camera in list_cameras(self.db_path)}
            if camera_id not in known_cameras:
                upsert_camera(self.db_path, camera_id=camera_id, name=camera_id, location="registered by event")
            event = create_event(
                self.db_path,
                camera_id=camera_id,
                label=label,
                confidence=float(payload.get("confidence", 0.0)),
                risk=str(payload.get("risk") or "unknown"),
                status=str(payload.get("status") or "new"),
                details=payload.get("details") if isinstance(payload.get("details"), dict) else {},
            )
            self.send_json({"event": event})
        elif path == "/api/events/status":
            try:
                event_id = int(payload.get("event_id") or 0)
            except (TypeError, ValueError):
                self.send_json({"error": "valid_event_id_required"}, status=400)
                return
            status_value = str(payload.get("status") or "").strip().lower()
            if status_value not in {"new", "acknowledged", "resolved"}:
                self.send_json({"error": "invalid_event_status", "allowed_statuses": ["new", "acknowledged", "resolved"]}, status=400)
                return
            current_event = get_event(self.db_path, event_id)
            if current_event is None:
                self.send_json({"error": "event_not_found"}, status=404)
                return
            event = update_event_status(self.db_path, event_id=event_id, status=status_value)
            if event is None:
                self.send_json(
                    {
                        "error": "invalid_event_status_transition",
                        "from_status": current_event.get("status"),
                        "to_status": status_value,
                        "allowed_transitions": {
                            "new": ["new", "acknowledged"],
                            "acknowledged": ["acknowledged", "resolved"],
                            "resolved": ["resolved"],
                        },
                    },
                    status=409,
                )
                return
            self.send_json(
                {
                    "event": event,
                    "policy": {
                        "metadata_only": True,
                        "allowed_statuses": ["new", "acknowledged", "resolved"],
                        "transition": f"{current_event.get('status')}->{event.get('status')}",
                    },
                }
            )
        elif path == "/api/detect-metadata":
            camera_id = str(payload.get("camera_id") or "").strip()
            if not camera_id:
                self.send_json({"error": "camera_id_required"}, status=400)
                return
            metadata_payload = payload.get("metadata")
            metadata: dict[str, Any] = metadata_payload if isinstance(metadata_payload, dict) else {}
            cameras_by_id = {camera["camera_id"]: camera for camera in list_cameras(self.db_path)}
            if camera_id not in cameras_by_id:
                cameras_by_id[camera_id] = upsert_camera(
                    self.db_path,
                    camera_id=camera_id,
                    name=camera_id,
                    location="registered by metadata detector",
                )
            detection = build_detector_from_env().detect_metadata(metadata)
            if not detection.should_emit:
                self.send_json({"event": None, "detection": detection.__dict__, "policy": {"status": "detector_no_hazard"}})
                return
            policy = apply_event_policy(
                camera_settings=cameras_by_id.get(camera_id, {}).get("settings", {}),
                metadata=metadata,
                label=detection.label,
                risk=detection.risk,
                recent_events=list_events(self.db_path, limit=50),
                camera_id=camera_id,
            )
            if not policy.should_emit:
                self.send_json({"event": None, "detection": detection.__dict__, "policy": {"status": policy.status, **policy.details}})
                return
            details = dict(detection.details)
            details["event_policy"] = policy.details
            event = create_event(
                self.db_path,
                camera_id=camera_id,
                label=detection.label,
                confidence=detection.confidence,
                risk=detection.risk,
                status=str(payload.get("status") or "new"),
                details=details,
            )
            self.send_json({"event": event, "detection": detection.__dict__, "policy": {"status": policy.status, **policy.details}})
        elif path == "/api/auth/signup":
            try:
                user = create_user(
                    self.db_path,
                    email=str(payload.get("email") or ""),
                    password=str(payload.get("password") or ""),
                    display_name=str(payload.get("display_name") or ""),
                )
            except ValueError as exc:
                self.send_json({"error": str(exc)}, status=400)
                return
            self.send_json({"user": user, "policy": {"local_mock_only": True, "public_exposure_allowed": False}})
        elif path == "/api/auth/login":
            email = str(payload.get("email") or "")
            password = str(payload.get("password") or "")
            if not verify_user_password(self.db_path, email=email, password=password):
                self.send_json({"error": "invalid_credentials"}, status=401)
                return
            user = get_user_by_email(self.db_path, email)
            if user is None:
                self.send_json({"error": "invalid_credentials"}, status=401)
                return
            session = create_session(self.db_path, user_id=int(user["id"]))
            self.send_json({"user": user, "session": session, "policy": {"local_mock_only": True}})
        elif path == "/api/auth/me":
            session_token = self.session_token_from_request(payload)
            user = get_user_by_session(self.db_path, session_token)
            if user is None:
                self.send_json({"error": "invalid_session"}, status=401)
                return
            self.send_json({"user": user, "policy": {"local_mock_only": True}})
        elif path == "/api/auth/logout":
            session_token = self.session_token_from_request(payload)
            if not revoke_session(self.db_path, session_token):
                self.send_json({"error": "invalid_session"}, status=401)
                return
            self.send_json({"revoked": True, "policy": {"local_mock_only": True}})
        elif path == "/api/auth/logout-all":
            session_token = self.session_token_from_request(payload)
            user = get_user_by_session(self.db_path, session_token)
            if user is None:
                self.send_json({"error": "invalid_session"}, status=401)
                return
            revoked_count = revoke_user_sessions(self.db_path, user_id=int(user["id"]))
            self.send_json(
                {
                    "revoked": True,
                    "revoked_count": revoked_count,
                    "summary": get_session_summary(self.db_path, user_id=int(user["id"])),
                    "policy": {"local_mock_only": True, "exposes_session_digest": False},
                }
            )
        elif path == "/api/auth/sessions":
            session_token = self.session_token_from_request(payload)
            user = get_user_by_session(self.db_path, session_token)
            if user is None:
                self.send_json({"error": "invalid_session"}, status=401)
                return
            self.send_json(
                {
                    "user": user,
                    "summary": get_session_summary(self.db_path, user_id=int(user["id"])),
                    "sessions": list_user_sessions(self.db_path, user_id=int(user["id"])),
                    "policy": {"local_mock_only": True, "exposes_session_digest": False},
                }
            )
        else:
            self.send_json({"error": "not_found"}, status=404)

    def log_message(self, format: str, *args: Any) -> None:
        log_dir = ROOT / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "local_mvp_server_access.log").open("a", encoding="utf-8") as f:
            f.write(f"{self.log_date_time_string()} {self.client_address[0]} {format % args}\n")


def create_server(host: str, port: int, db_path: str | Path) -> ThreadingHTTPServer:
    db = Path(db_path)
    init_db(db)
    upsert_camera(db, camera_id="laptop-cam-1", name="노트북 카메라", location="현재 노트북", status="online")

    class Handler(LocalMvpHandler):
        pass

    Handler.db_path = db
    return ThreadingHTTPServer((host, port), Handler)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("ABC_ROAD_CCTV_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("ABC_ROAD_CCTV_PORT", "9620")))
    parser.add_argument("--db", default=os.getenv("ABC_ROAD_CCTV_DB", str(DEFAULT_DB_PATH)))
    args = parser.parse_args()
    httpd = create_server(args.host, args.port, args.db)
    print(f"{PROJECT_NAME} local MVP server http://{args.host}:{args.port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
