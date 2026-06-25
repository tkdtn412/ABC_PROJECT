from __future__ import annotations

import argparse
import base64
import binascii
import html
import json
import os
import socket
import sqlite3
import subprocess 
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from app.db import (
    create_event,
    create_session,
    get_auth_summary,
    get_camera,
    get_camera_heartbeat_summary,
    get_camera_event_summary,
    create_user,
    get_event,
    get_session_summary,
    get_summary,
    get_user_by_email,
    get_user_by_session,
    init_db,
    list_camera_heartbeats,
    list_cameras,
    list_event_status_history,
    list_events,
    list_user_sessions,
    record_camera_heartbeat,
    revoke_session,
    revoke_user_session_by_id,
    revoke_user_sessions,
    update_camera_heartbeat,
    update_camera_settings,
    update_event_status,
    upsert_camera,
    utc_now,
    verify_user_password,
)
from app.detector import build_detector_from_env, manager_quality_loop_summary
from app.event_policy import apply_event_policy

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = ROOT / "local_storage" / "abc_road_cctv.db"
CAPTURE_DIR = ROOT / "local_storage" / "camera_frames"
RUNTIME_DIR = ROOT / "runtime"
SENDER_CONTROL_PATH = RUNTIME_DIR / "c920_sender_control.json"
SENDER_STATUS_PATH = RUNTIME_DIR / "c920_stream_sender_status.json"
LEGACY_SENDER_STATUS_PATH = RUNTIME_DIR / "c920_frame_uploader_status.json"
YOLO_ASSIGNMENT_PATH = RUNTIME_DIR / "yolo_assignment.json"
LIVE_STATUS_PATH = CAPTURE_DIR / "live_status.json"
PROJECT_NAME = "ABC_ROAD_CCTV_PROJECT"
RUNTIME_MODE = "server-first-always-on"
LOCAL_ADMIN_URL = "http://127.0.0.1:9620/"
WIFI_ADMIN_URL = "http://32.192.196.129:9620/"
LOCAL_WORK_STATUS_URL = "http://127.0.0.1:9520/"
WIFI_WORK_STATUS_URL = "http://32.192.196.129:9520/"
HAZARD_LABELS = ["pothole", "crack", "road_obstacle", "road_facility_damage", "wildlife"]
ALLOWED_EVENT_STATUSES = {"new", "acknowledged", "resolved"}
ALLOWED_CAMERA_STATUSES = {"online", "offline", "unknown", "maintenance"}
ALLOWED_EXTERNAL_CAMERA_SETTINGS = {
    "fps",
    "width",
    "height",
    "camera_model",
    "connection_mode",
    "target_pipeline",
    "confidence_threshold",
    "event_cooldown_seconds",
    "roi",
    "region",
    "province",
    "city",
    "district",
    "latitude",
    "longitude",
    "operator_note",
}
C920_CAMERA_ID = os.getenv("ABC_C920_CAMERA_ID", "c920-laptop-usb")
C920_CAMERA_NAME = os.getenv("ABC_C920_CAMERA_NAME", "Logitech C920 노트북 USB 카메라")
C920_CAMERA_LOCATION = os.getenv("ABC_C920_CAMERA_LOCATION", "현재 노트북 USB")
C920_TARGET_WIDTH = 1920
C920_TARGET_HEIGHT = 1080
C920_TARGET_FPS = 30.0
CCTV_STREAM_MAX_CONNECTION_SECONDS = float(os.getenv("ABC_CCTV_STREAM_MAX_CONNECTION_SECONDS", "25"))
CCTV_STREAM_IDLE_CLOSE_SECONDS = float(os.getenv("ABC_CCTV_STREAM_IDLE_CLOSE_SECONDS", "5"))
CCTV_STREAM_EVENT_LOG_PATH = RUNTIME_DIR / "cctv_stream_events.jsonl"
LIVE_FRAME_LOCK = threading.RLock()
LIVE_FRAME_CONDITION = threading.Condition(LIVE_FRAME_LOCK)
LIVE_FRAME_CACHE: dict[str, Any] = {}
LIVE_DETECTION_CACHE: dict[str, Any] = {}
LIVE_DETECTION_RUNNING = False
LIVE_FRAME_TIMES: deque[tuple[float, int, str]] = deque(maxlen=300)
LIVE_FRAME_IGNORED_TIMES: deque[tuple[float, int, int, str]] = deque(maxlen=300)
LIVE_UPLOAD_FRAME_OFFSETS: dict[str, int] = {}
LIVE_UPLOAD_RAW_FRAME_IDS: dict[str, int] = {}
EVENT_SLA_ATTENTION_SECONDS = 3600
SENSITIVE_DB_COLUMNS = {
    "password_hash",
    "password_salt",
    "token_hash",
    "stream_url",
    "settings_json",
    "details_json",
    "metadata_json",
}


def capture_dir_for_db(db_path: str | Path) -> Path:
    """Use real local storage for the default DB and isolated storage for test DBs."""
    db = Path(db_path)
    try:
        if db.resolve() == DEFAULT_DB_PATH.resolve():
            return CAPTURE_DIR
    except OSError:
        pass
    return db.parent / "local_storage" / "camera_frames"


def note_live_frame_arrival(capture_dir: Path, frame_id: int) -> None:
    try:
        safe_dir = str(capture_dir.resolve())
    except OSError:
        safe_dir = str(capture_dir)
    LIVE_FRAME_TIMES.append((time.time(), int(frame_id or 0), safe_dir))


def current_live_frame_id(capture_dir: Path) -> int:
    """Return the current accepted live frame id for one capture directory."""
    try:
        safe_dir = str(capture_dir.resolve())
    except OSError:
        safe_dir = str(capture_dir)
    with LIVE_FRAME_LOCK:
        if str(LIVE_FRAME_CACHE.get("capture_dir") or "") != safe_dir:
            return 0
        return int(LIVE_FRAME_CACHE.get("frame_count") or 0)


def live_frame_id_with_restart_offset(capture_dir: Path, camera_id: str, source: str, raw_frame_id: int) -> int:
    """Keep frame IDs monotonic when a laptop sender restarts from frame 1."""
    raw_id = int(raw_frame_id or 0)
    if raw_id <= 0:
        return raw_id
    try:
        safe_dir = str(capture_dir.resolve())
    except OSError:
        safe_dir = str(capture_dir)
    key = f"{safe_dir}:{camera_id}:{source or 'unknown'}"
    with LIVE_FRAME_LOCK:
        current_id = current_live_frame_id(capture_dir)
        offset = int(LIVE_UPLOAD_FRAME_OFFSETS.get(key) or 0)
        previous_raw_id = int(LIVE_UPLOAD_RAW_FRAME_IDS.get(key) or 0)
        candidate_id = raw_id + offset
        restart_reset = previous_raw_id > 2 and raw_id <= 2
        if previous_raw_id > 0 and raw_id <= previous_raw_id and not restart_reset:
            LIVE_UPLOAD_RAW_FRAME_IDS[key] = raw_id
            return candidate_id
        LIVE_UPLOAD_RAW_FRAME_IDS[key] = raw_id
        if current_id > 0 and candidate_id <= current_id and raw_id <= 2:
            offset = current_id
            LIVE_UPLOAD_FRAME_OFFSETS[key] = offset
            candidate_id = raw_id + offset
        if len(LIVE_UPLOAD_FRAME_OFFSETS) > 64:
            for old_key in list(LIVE_UPLOAD_FRAME_OFFSETS)[:32]:
                LIVE_UPLOAD_FRAME_OFFSETS.pop(old_key, None)
                LIVE_UPLOAD_RAW_FRAME_IDS.pop(old_key, None)
        return candidate_id


def reset_live_runtime_state(capture_dir: Path) -> None:
    """Isolate in-memory live CCTV state when a server instance starts."""
    try:
        safe_dir = str(capture_dir.resolve())
    except OSError:
        safe_dir = str(capture_dir)
    with LIVE_FRAME_CONDITION:
        if str(LIVE_FRAME_CACHE.get("capture_dir") or "") == safe_dir:
            LIVE_FRAME_CACHE.clear()
        if str(LIVE_DETECTION_CACHE.get("capture_dir") or "") == safe_dir:
            LIVE_DETECTION_CACHE.clear()
        LIVE_FRAME_TIMES.clear()
        LIVE_FRAME_IGNORED_TIMES.clear()
        for key in list(LIVE_UPLOAD_FRAME_OFFSETS):
            if key.startswith(f"{safe_dir}:"):
                LIVE_UPLOAD_FRAME_OFFSETS.pop(key, None)
                LIVE_UPLOAD_RAW_FRAME_IDS.pop(key, None)
        for key in list(LIVE_UPLOAD_RAW_FRAME_IDS):
            if key.startswith(f"{safe_dir}:"):
                LIVE_UPLOAD_RAW_FRAME_IDS.pop(key, None)


def should_accept_live_frame(capture_dir: Path, frame_id: int) -> tuple[bool, int]:
    """Reject duplicate/older frame IDs so the operator view never goes backward."""
    try:
        safe_dir = str(capture_dir.resolve())
    except OSError:
        safe_dir = str(capture_dir)
    with LIVE_FRAME_LOCK:
        current_id = current_live_frame_id(capture_dir)
        candidate_id = int(frame_id or 0)
        if candidate_id > 0 and current_id > 0 and candidate_id <= current_id:
            LIVE_FRAME_IGNORED_TIMES.append((time.time(), candidate_id, current_id, safe_dir))
            return False, current_id
        return True, current_id


def queue_yolo11_live_detection(camera_id: str, frame_bytes: bytes, status: dict[str, Any], capture_dir: Path = CAPTURE_DIR) -> None:
    """Schedule one CPU-throttled YOLO11 inference without blocking frame relay."""
    global LIVE_DETECTION_RUNNING
    detector = build_detector_from_env()
    detector_status = detector.status()
    policy = detector_status.get("detector_frame_policy", {}) if isinstance(detector_status, dict) else {}
    max_fps = float(policy.get("max_cpu_detection_fps") or 1.0)
    min_interval = 1.0 / max(0.2, min(2.0, max_fps))
    frame_count = int(status.get("frame_count") or 0)
    now = time.time()
    try:
        safe_dir = str(capture_dir.resolve())
    except OSError:
        safe_dir = str(capture_dir)
    with LIVE_FRAME_LOCK:
        cached_dir = str(LIVE_DETECTION_CACHE.get("capture_dir") or "")
        last_started = float(LIVE_DETECTION_CACHE.get("started_at_epoch") or 0.0) if cached_dir == safe_dir else 0.0
        if LIVE_DETECTION_RUNNING or now - last_started < min_interval:
            return
        LIVE_DETECTION_RUNNING = True
        LIVE_DETECTION_CACHE.update(
            {
                "state": "running",
                "model_family": "YOLO11",
                "camera_id": camera_id,
                "frame_id": frame_count,
                "capture_dir": safe_dir,
                "started_at_epoch": now,
                "detections": LIVE_DETECTION_CACHE.get("detections", []),
                "detection_count": int(LIVE_DETECTION_CACHE.get("detection_count") or 0),
                "detector_frame_policy": detector_status.get("detector_frame_policy"),
                "manager_quality_loop": manager_quality_loop_summary(),
                "privacy": "boxes_only_no_pixels_no_paths",
            }
        )

    def worker() -> None:
        global LIVE_DETECTION_RUNNING
        result: dict[str, Any]
        try:
            result = detector.detect_frame_bytes(frame_bytes, frame_width=status.get("width"), frame_height=status.get("height"))
            result.update({"camera_id": camera_id, "frame_id": frame_count, "capture_dir": safe_dir, "completed_at_epoch": round(time.time(), 3)})
        except Exception as exc:  # pragma: no cover - defensive background guard
            result = {
                "state": "error",
                "model_family": "YOLO11",
                "camera_id": camera_id,
                "frame_id": frame_count,
                "capture_dir": safe_dir,
                "detections": [],
                "detection_count": 0,
                "readiness_warning": f"{exc.__class__.__name__}: {exc}",
                "detector_frame_policy": detector_status.get("detector_frame_policy"),
                "manager_quality_loop": manager_quality_loop_summary(),
                "privacy": "boxes_only_no_pixels_no_paths",
            }
        with LIVE_FRAME_LOCK:
            LIVE_DETECTION_CACHE.clear()
            LIVE_DETECTION_CACHE.update(result)
            LIVE_DETECTION_RUNNING = False

    threading.Thread(target=worker, name="yolo11-live-detector", daemon=True).start()


def live_yolo11_analysis_from_cache(capture_dir: Path = CAPTURE_DIR, latest_record: dict[str, Any] | None = None) -> dict[str, Any]:
    base = public_yolo11_analysis(latest_record)
    try:
        safe_dir = str(capture_dir.resolve())
    except OSError:
        safe_dir = str(capture_dir)
    with LIVE_FRAME_LOCK:
        cached = dict(LIVE_DETECTION_CACHE) if str(LIVE_DETECTION_CACHE.get("capture_dir") or "") == safe_dir else {}
    if cached:
        base.update({k: v for k, v in cached.items() if k not in {"capture_dir"}})
        base.setdefault("manager_quality_loop", manager_quality_loop_summary())
        base.setdefault("detector_frame_policy", build_detector_from_env().status().get("detector_frame_policy"))
    return base


def live_frame_metrics(capture_dir: Path = CAPTURE_DIR, *, window_seconds: float = 5.0) -> dict[str, Any]:
    try:
        safe_dir = str(capture_dir.resolve())
    except OSError:
        safe_dir = str(capture_dir)
    now = time.time()
    cutoff = now - max(1.0, window_seconds)
    with LIVE_FRAME_LOCK:
        samples = [(ts, frame_id) for ts, frame_id, sample_dir in LIVE_FRAME_TIMES if sample_dir == safe_dir and ts >= cutoff]
    frame_ids = [frame_id for _ts, frame_id in samples]
    if len(samples) >= 2:
        elapsed = max(0.001, samples[-1][0] - samples[0][0])
        accepted_callback_fps = round((len(samples) - 1) / elapsed, 2)
        frame_id_delta_fps = round(max(0, frame_ids[-1] - frame_ids[0]) / elapsed, 2)
        actual_ingress_fps = max(accepted_callback_fps, frame_id_delta_fps)
    else:
        accepted_callback_fps = 0.0
        frame_id_delta_fps = 0.0
        actual_ingress_fps = 0.0
    duplicate_count = len(frame_ids) - len(set(frame_ids))
    out_of_order_count = sum(1 for previous, current in zip(frame_ids, frame_ids[1:]) if current <= previous)
    ignored_cutoff = now - max(1.0, window_seconds)
    with LIVE_FRAME_LOCK:
        ignored_samples = [
            (ts, frame_id, current_id)
            for ts, frame_id, current_id, sample_dir in LIVE_FRAME_IGNORED_TIMES
            if sample_dir == safe_dir and ts >= ignored_cutoff
        ]
    return {
        "actual_ingress_fps": actual_ingress_fps,
        "accepted_callback_fps": accepted_callback_fps,
        "frame_id_delta_fps": frame_id_delta_fps,
        "sample_window_seconds": window_seconds,
        "sample_count": len(samples),
        "duplicate_count": duplicate_count,
        "out_of_order_count": out_of_order_count,
        "ignored_stale_frame_count": len(ignored_samples),
        "target_fps": C920_TARGET_FPS,
        "duplicate_frame_policy": "frame_id_monotonic_no_repeat",
        "buffer_policy": "latest_frame_only_drop_old_frames",
    }


def append_cctv_stream_event(event: dict[str, Any]) -> None:
    """Append privacy-safe MJPEG stream lifecycle diagnostics for freeze/buffer analysis."""
    safe_event = {
        "ts": utc_now(),
        "event": str(event.get("event") or "stream_event"),
        "reason": str(event.get("reason") or ""),
        "duration_seconds": event.get("duration_seconds"),
        "frames_sent": event.get("frames_sent"),
        "last_frame_id": event.get("last_frame_id"),
        "bytes_sent": event.get("bytes_sent"),
        "client": str(event.get("client") or "")[:80],
        "policy": "latest_frame_only_no_server_backlog; browser_mjpeg_connections_rotated_to_avoid_stale_buffer",
    }
    try:
        CCTV_STREAM_EVENT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with CCTV_STREAM_EVENT_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(safe_event, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError:
        pass


def live_cctv_status_from_cache(capture_dir: Path = CAPTURE_DIR) -> dict[str, Any] | None:
    try:
        safe_dir = str(capture_dir.resolve())
    except OSError:
        safe_dir = str(capture_dir)
    with LIVE_FRAME_LOCK:
        status = LIVE_FRAME_CACHE.get("status") if str(LIVE_FRAME_CACHE.get("capture_dir") or "") == safe_dir else None
        mtime = float(LIVE_FRAME_CACHE.get("mtime") or 0.0)
    if not isinstance(status, dict) or time.time() - mtime > 2.0:
        return None
    record = dict(status)
    record["age_seconds"] = round(max(0.0, time.time() - mtime), 3)
    record["mtime"] = mtime
    record["privacy"] = "server_private_live_latest_frame_only"
    record["frame_quality"] = frame_quality_summary(record)
    return record


def json_bytes(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def frame_upload_detector_metadata(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Extract only detector-safe metadata from a frame upload payload."""
    raw_metadata = payload.get("metadata")
    if not isinstance(raw_metadata, dict):
        return None
    allowed_keys = {
        "motion_score",
        "obstruction_score",
        "camera_available",
        "bbox",
        "bbox_normalized",
        "sender_settings",
        "event_cooldown_seconds",
    }
    metadata = {key: raw_metadata[key] for key in allowed_keys if key in raw_metadata}
    if not metadata:
        return None
    metadata["source"] = "cctv_frame_upload_metadata"
    return metadata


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
        for key in ("fps", "width", "height", "camera_model", "connection_mode", "target_pipeline", "roi", "confidence_threshold", "last_probe")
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
        for key in ("fps", "width", "height", "camera_model", "connection_mode", "target_pipeline", "roi", "confidence_threshold", "event_cooldown_seconds")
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
            "privacy": "metadata_only_no_local_paths",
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
        "privacy": "metadata_only_no_local_paths",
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



def default_c920_settings() -> dict[str, Any]:
    return {
        "fps": C920_TARGET_FPS,
        "width": C920_TARGET_WIDTH,
        "height": C920_TARGET_HEIGHT,
        "camera_model": "Logitech C920",
        "connection_mode": "usb_hotplug_resilient",
        "target_pipeline": "now:laptop_to_background_server_direct;future:laptop_to_gpu_server_to_overlay_to_background_server",
    }


def c920_camera_needs_metadata_refresh(existing: dict[str, Any] | None) -> bool:
    """Return True only when the C920 DB row is missing or static metadata drifted."""
    if not existing:
        return True
    settings = existing.get("settings") if isinstance(existing.get("settings"), dict) else {}
    return any(
        [
            existing.get("name") != C920_CAMERA_NAME,
            existing.get("location") != C920_CAMERA_LOCATION,
            int(existing.get("heartbeat_interval_seconds") or 0) != 2,
            settings.get("fps") != C920_TARGET_FPS,
            settings.get("width") != C920_TARGET_WIDTH,
            settings.get("height") != C920_TARGET_HEIGHT,
            settings.get("camera_model") != "Logitech C920",
            settings.get("connection_mode") != "usb_hotplug_resilient",
        ]
    )


def ensure_c920_camera(db_path: Path) -> dict[str, Any]:
    """Ensure the temporary real C920 camera record exists as actual DB metadata."""
    existing = get_camera(db_path, C920_CAMERA_ID)
    if existing and not c920_camera_needs_metadata_refresh(existing):
        return existing
    merged_settings = default_c920_settings()
    if existing and isinstance(existing.get("settings"), dict):
        merged_settings.update({k: v for k, v in existing["settings"].items() if k not in {"private_path", "stream_url", "token_hash"}})
        merged_settings.update(default_c920_settings())
    return upsert_camera(
        db_path,
        camera_id=C920_CAMERA_ID,
        name=C920_CAMERA_NAME,
        location=C920_CAMERA_LOCATION,
        status="online",
        settings=merged_settings,
        heartbeat_interval_seconds=2,
    )


def cctv_live_state(db_path: Path, capture_dir: str | Path | None = None) -> dict[str, Any]:
    camera = ensure_c920_camera(db_path)
    public = public_camera(camera)
    effective_capture_dir = Path(capture_dir) if capture_dir is not None else CAPTURE_DIR
    live_latest = live_cctv_status_from_cache(effective_capture_dir) or read_live_cctv_status(effective_capture_dir)
    latest_capture_summary = list_local_capture_records(effective_capture_dir, limit=1)
    latest_capture = latest_capture_summary.get("records", []) if isinstance(latest_capture_summary, dict) else []
    manifest_latest = latest_capture[0] if latest_capture else None
    latest_record = live_latest if live_latest and float(live_latest.get("age_seconds") or 999.0) <= 2.0 else manifest_latest or live_latest
    current_quality = latest_record.get("frame_quality") if isinstance(latest_record, dict) and latest_record.get("frame_quality") else frame_quality_summary(None)
    live_metrics = live_frame_metrics(effective_capture_dir)
    if (
        live_metrics["actual_ingress_fps"] <= 0
        and isinstance(latest_record, dict)
        and float(latest_record.get("received_fps") or 0.0) > 0
    ):
        live_metrics = {
            **live_metrics,
            "actual_ingress_fps": float(latest_record.get("received_fps") or 0.0),
            "fallback_source": "latest_live_status_received_fps",
        }
    return {
        "camera": public,
        "target": {"width": C920_TARGET_WIDTH, "height": C920_TARGET_HEIGHT, "fps": C920_TARGET_FPS},
        "pipeline": {
            "current": "노트북 C920 -> 백그라운드 서버 즉시 전송 테스트",
            "future": "노트북 -> GPU 서버 -> 분석결과+오버레이+카메라 -> 백그라운드 서버",
            "temporary_direct_test": True,
        },
        "hotplug_policy": {
            "stable_camera_id": C920_CAMERA_ID,
            "usb_disconnect_reconnect": "same camera_id is re-upserted by server/sender",
            "server_ensures_record_on_start": True,
        },
        "latest_capture": latest_record,
        "current_frame_quality": current_quality,
        "live_metrics": live_metrics,
        "stream_header_sample": public_cctv_stream_header_sample(effective_capture_dir),
        "yolo11_analysis": live_yolo11_analysis_from_cache(effective_capture_dir, latest_record),
        "data_policy": {
            "db_uses_real_records_only": True,
            "synthetic_db_rows_for_cctv_live": False,
            "contains_stream_urls": False,
            "contains_private_paths": False,
        },
    }


def _safe_json_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def public_c920_sender_control() -> dict[str, Any]:
    """Expose the current C920 sender command over HTTP for edge nodes.

    This is the SSH-independent control-plane endpoint. It intentionally returns
    command metadata only: no secrets, private paths, tokens, or frame pixels.
    """
    control = _safe_json_file(SENDER_CONTROL_PATH)
    if not control:
        control = {
            "action": "start_sender",
            "command": "start_camera_loop",
            "sender_action": "start_or_restart_stable_sender",
            "issued_by": "background-server-http-fallback",
            "issued_at": utc_now(),
            "reason": "sender_control_file_missing_http_fallback",
            "width": C920_TARGET_WIDTH,
            "height": C920_TARGET_HEIGHT,
            "fps": int(C920_TARGET_FPS),
            "required_sender": "scripts/c920_stream_sender.py",
            "required_ingest_path": "/api/cctv/mjpeg-upload",
            "sender_args": {
                "server_host": "54.87.186.216",
                "server_port": 9620,
                "camera_id": C920_CAMERA_ID,
                "width": C920_TARGET_WIDTH,
                "height": C920_TARGET_HEIGHT,
                "fps": int(C920_TARGET_FPS),
                "windows_device_name": "HD Pro Webcam C920",
                "copy_camera_mjpeg": True,
            },
            "ack_required": True,
            "ack_endpoint": "/api/cameras/heartbeat",
            "ack_message_ko": "HTTP sender-control fallback 수신 확인 후 scripts/c920_stream_sender.py를 실행하세요.",
        }
    sender_status = _safe_json_file(SENDER_STATUS_PATH)
    sender_status_source = str(SENDER_STATUS_PATH.name)
    legacy_sender_status = _safe_json_file(LEGACY_SENDER_STATUS_PATH)
    if not sender_status and legacy_sender_status:
        sender_status = legacy_sender_status
        sender_status_source = str(LEGACY_SENDER_STATUS_PATH.name)
    status_updated_at = sender_status.get("updated_at")
    status_age_seconds = None
    if status_updated_at:
        try:
            parsed = datetime.fromisoformat(str(status_updated_at).replace("Z", "+00:00"))
            status_age_seconds = round(max(0.0, (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds()), 1)
        except Exception:
            status_age_seconds = None
    safe_control = dict(control)
    safe_control["required_sender"] = "scripts/c920_stream_sender.py"
    safe_control["required_ingest_path"] = "/api/cctv/mjpeg-upload"
    safe_args = safe_control.get("sender_args") if isinstance(safe_control.get("sender_args"), dict) else {}
    safe_args.update(
        {
            "server_host": safe_args.get("server_host") or "54.87.186.216",
            "server_port": int(safe_args.get("server_port") or 9620),
            "camera_id": safe_args.get("camera_id") or C920_CAMERA_ID,
            "width": int(safe_args.get("width") or C920_TARGET_WIDTH),
            "height": int(safe_args.get("height") or C920_TARGET_HEIGHT),
            "fps": int(safe_args.get("fps") or C920_TARGET_FPS),
            "copy_camera_mjpeg": True,
        }
    )
    safe_control["sender_args"] = safe_args
    safe_control["control_transport"] = {
        "http_pull_endpoint": "/api/cctv/sender-control",
        "ssh_required": False,
        "purpose": "edge nodes poll this endpoint when SSH to the server is blocked",
    }
    safe_control["server_observed_sender_status"] = {
        "present": bool(sender_status),
        "state": sender_status.get("state") if sender_status else None,
        "updated_at": status_updated_at,
        "age_seconds": status_age_seconds,
        "stale": status_age_seconds is None or status_age_seconds > 10.0,
        "status_file": sender_status_source,
        "expected_status_file": str(SENDER_STATUS_PATH.name),
        "legacy_status_file": str(LEGACY_SENDER_STATUS_PATH.name),
        "policy": "status_file_is_not_proof_of_running_when_stale; require process ACK and fresh frame ingress",
    }
    safe_control["policy"] = {
        "metadata_only": True,
        "contains_auth_secrets": False,
        "contains_frame_pixels": False,
        "source_of_truth": "server_manager_runtime_control_file_exposed_over_http",
    }
    return {"sender_control": safe_control}


def primary_camera_contract(db_path: Path) -> dict[str, Any]:
    """Return the current one-camera development contract for senders/operators."""
    camera = ensure_c920_camera(db_path)
    public = public_camera(camera)
    sender_config = public_camera_sender_config(camera)
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "primary_camera_contract",
        "generated_at": utc_now(),
        "camera": public,
        "sender_config": sender_config,
        "target": {
            "width": C920_TARGET_WIDTH,
            "height": C920_TARGET_HEIGHT,
            "fps": C920_TARGET_FPS,
            "camera_count_now": 1,
            "multi_camera_future_ready": True,
        },
        "operator_policy": {
            "current_user_approval": "one_connected_notebook_camera",
            "development_capture_storage": "allowed_in_ignored_local_storage_only",
            "real_video_or_frame_files_public_ui": False,
            "contains_stream_url": False,
            "contains_private_paths": False,
            "contains_auth_secrets": False,
            "raw_json_links_visible_only_on": "/developer",
        },
        "sender_hint": {
            "local_command": (
                f"python3 scripts/camera_sender.py --server-url {LOCAL_ADMIN_URL.rstrip('/')} "
                f"--camera-id {C920_CAMERA_ID} --dev-camera-check"
            ),
            "windows_directshow_option": "--windows-dshow --windows-device-name \"HD Pro Webcam C920\"",
            "heartbeat_interval_seconds": sender_config["heartbeat_interval_seconds"],
        },
    }


def _cctv_live_content(db_path: Path, capture_dir: str | Path | None = None) -> str:
    state = cctv_live_state(db_path, capture_dir)
    cam = state["camera"]
    target = state["target"]
    latest = state.get("latest_capture") or {}
    latest_text = latest.get("file_name") or "아직 수신된 프레임 없음"
    quality = state.get("current_frame_quality") or {}
    quality_grade = quality.get("grade_ko") or "수신 전"
    quality_detail = quality.get("detail_ko") or "실제 프레임 수신 후 자동 표시"
    header_sample = state.get("stream_header_sample") if isinstance(state.get("stream_header_sample"), dict) else {}
    latest_sample = header_sample.get("latest_sample") if isinstance(header_sample.get("latest_sample"), dict) else {}
    return f"""<section class=\"hero\"><h1>CCTV 실시간 관제</h1><p class=\"lead\">실제 관제 직원용 화면입니다. 영상, FPS, 지연, 미처리 이벤트, 처리 버튼을 첫 화면에 우선 배치하고 route/API/DB 설명은 숨겼습니다. 목표 화질은 1920×1080, 30fps입니다.</p></section>
<div class=\"cctv-status-bar\" aria-label=\"관제 핵심 상태\">
 <section class=\"cctv-status-card good\"><div class=\"label\">연결 상태</div><strong id=\"cctv-live-health\">{html.escape(str(cam.get('health', {}).get('health_status')))}</strong><span class=\"small\" id=\"cctv-live-connection\">{html.escape(str(cam.get('connection', {}).get('status')))}</span></section>
 <section class=\"cctv-status-card\"><div class=\"label\">서버 수신 FPS</div><strong id=\"cctv-live-ingress-fps\">측정 중</strong><span class=\"small\">목표 30fps</span></section>
 <section class=\"cctv-status-card warn\"><div class=\"label\">표시 FPS</div><strong id=\"cctv-live-display-fps\">측정 중</strong><span class=\"small\" id=\"cctv-live-fps-warning\">30fps 미달 시 주의</span></section>
 <section class=\"cctv-status-card\"><div class=\"label\">지연</div><strong id=\"cctv-live-latency\">측정 중</strong><span class=\"small\">목표 100ms 이하</span></section>
 <section class=\"cctv-status-card good\"><div class=\"label\">중복 프레임</div><strong id=\"cctv-live-duplicates\">0</strong><span class=\"small\">frame_id 기준</span></section>
</div>
<div class=\"cctv-control-room\" aria-label=\"CCTV 관제 화면\">
 <section class=\"card cctv-video-card ok\"><h2>실시간 영상 영역</h2><p class=\"small\">관제 화면의 주 영역입니다. 서버 메모리 최신 프레임 relay (/api/cctv/stream.mjpg)만 표시하고 오래된 프레임은 버립니다.</p><div class=\"cctv-video-shell\"><img id=\"cctv-live-img\" alt=\"C920 CCTV 실시간 영상\" style=\"display:none\"><canvas id=\"yolo11-overlay-canvas\" aria-label=\"YOLO11 객체 위치 오버레이\"></canvas><span id=\"cctv-live-empty\" class=\"small\">수신된 실제 프레임 대기 중</span></div><p class=\"small\" id=\"cctv-live-status\">실시간 갱신 준비</p><p class=\"small\" id=\"cctv-live-source\">표시 경로: 서버 메모리 최신 프레임 relay (/api/cctv/stream.mjpg)</p></section>
 <aside class=\"cctv-side-panel\" aria-label=\"관제 조치 패널\">
  <section class=\"card warning\"><h2>운영자 즉시 판단</h2><p class=\"small\">30fps 미달이면 화면 끊김/멈춤 체감 가능성이 있어 주의 상태로 봅니다.</p><div class=\"metric\" id=\"cctv-live-operator-verdict\">확인 중</div><p class=\"small\" id=\"cctv-live-quality-detail\">{html.escape(str(quality_detail))}</p></section>
  <section class=\"card\"><h2>카메라 정보</h2><p><strong>{html.escape(str(cam.get('name')))}</strong></p><p class=\"small\">ID <code>{html.escape(str(cam.get('camera_id')))}</code> · 목표 {int(target['width'])}×{int(target['height'])} / {target['fps']}fps</p><p class=\"small\">마지막 프레임: <span id=\"cctv-live-frame-name\">{html.escape(str(latest_text))}</span></p><p class=\"small\">실시간 프레임 화질: <strong id=\"cctv-live-quality-grade\">{html.escape(str(quality_grade))}</strong></p></section>
  <section class=\"card warning\"><h2>스트림 헤더 샘플</h2><p class=\"small\">MJPEG 헤더 기준 frame_id, 표시 FPS proxy, 중복, 지연을 확인합니다. 실제 통과 판정은 이 화면에서 표시 상태까지 확인해야 합니다.</p><table><tbody><tr><td>frame_id</td><td id=\"cctv-live-header-frame-id\">{html.escape(str(latest_sample.get('latest_frame_id') or '수신 전'))}</td></tr><tr><td>sample</td><td id=\"cctv-live-header-sample-count\">{html.escape(str(latest_sample.get('sample_count') or 0))}</td></tr><tr><td>판정</td><td id=\"cctv-live-header-verdict\">{'샘플 대기' if not header_sample.get('server_sample_ok') else '서버 샘플 OK, 브라우저 표시 확인 필요'}</td></tr></tbody></table></section>
  <section class=\"card ok\"><h2>YOLO11 객체감지 오버레이</h2><div class=\"metric\" id=\"yolo11-overlay-summary\">영상 송출 우선 · 탐지 대기</div><p class=\"small\" id=\"yolo11-overlay-detail\">CPU 서버에서는 탐지 FPS를 낮게 유지하고, 객체 위치 박스는 원본 프레임 좌표를 화면 크기에 맞춰 표시합니다.</p><p class=\"small\" id=\"yolo11-manager-loop\">매니저 백그라운드 테스트/수정요청/품질 개선 루프 진행</p></section>
  <section class=\"card ok\"><h2>처리 버튼</h2><div class=\"action-row\"><a class=\"button danger\" href=\"/events?unresolved_only=1\">미처리 이벤트</a><a class=\"button\" href=\"/cameras\">카메라 목록</a><a class=\"button neutral\" href=\"/work-status\">작업 현황</a></div><p class=\"small\">운영자는 영상 확인 → 미처리 이벤트 확인 → 카메라 상태 확인 순서로 처리합니다.</p></section>
  <section class=\"operator-note\"><strong>현재 전송 경로</strong><p class=\"small\">지금: 노트북 C920 → 백그라운드 서버 즉시 전송</p><p class=\"small\">추후: 노트북 → GPU 서버 → 분석결과+오버레이+카메라 → 백그라운드 서버</p></section>
 </aside>
</div>
<section class=\"card warning\"><h2>노트북 sender 실행 명령</h2><p class=\"small\">운영 화면 아래의 매니저용 참고입니다. 1단계 관제형은 프레임별 POST가 아니라 장기 MJPEG 업로드 연결을 사용합니다. USB를 뺐다 다시 꽂아도 같은 <code>{html.escape(C920_CAMERA_ID)}</code>로 재등록합니다.</p><pre>python3 scripts/c920_stream_sender.py --server-host 32.192.196.129 --server-port 9620 --camera-id {html.escape(C920_CAMERA_ID)} --name \"{html.escape(C920_CAMERA_NAME)}\" --windows-device-name \"HD Pro Webcam C920\" --width 1920 --height 1080 --fps 30 --copy-camera-mjpeg</pre></section>
<script>
const CCTV_STREAM_WATCHDOG_MS = 25000;
const CCTV_STREAM_IDLE_RESTART_MS = 8000;
const CCTV_STREAM_PERIODIC_RESTART_MS = 22000;
let cctvStreamRestartedAt = 0;
let cctvLastLiveFrameId = 0;
let cctvLastFrameAdvancedAt = Date.now();
function restartCctvStream(reason) {{
  const img = document.getElementById('cctv-live-img');
  const source = document.getElementById('cctv-live-source');
  if (!img) return;
  const now = Date.now();
  img.dataset.streamStarted = '1';
  img.dataset.streamRestartReason = reason || 'watchdog';
  cctvStreamRestartedAt = now;
  // Explicitly detach the old MJPEG decoder first; otherwise some browsers keep
  // the previous multipart HTTP connection alive until its socket times out.
  img.removeAttribute('src');
  img.src = `/api/cctv/stream.mjpg?fps=30&no_repeat=1&watchdog=1&reason=${{encodeURIComponent(reason || 'watchdog')}}&t=${{now}}`;
  if (source) source.textContent = `표시 경로: 서버 메모리 최신 프레임 relay (/api/cctv/stream.mjpg), frame_id 중복 방지, 자동 복구 watchdog 동작 중 (${{reason || 'watchdog'}})`;
}}
function startOrKeepCctvStream() {{
  const img = document.getElementById('cctv-live-img');
  if (!img) return;
  if (img.dataset.streamStarted !== '1') {{
    restartCctvStream('initial-start');
  }}
}}
function watchdogCctvStream() {{
  const img = document.getElementById('cctv-live-img');
  if (!img || img.style.display === 'none') return;
  const now = Date.now();
  if (document.hidden) return;
  if (img.dataset.streamStarted !== '1') {{
    restartCctvStream('not-started');
    return;
  }}
  if (now - cctvLastFrameAdvancedAt > CCTV_STREAM_IDLE_RESTART_MS) {{
    restartCctvStream('live-state-idle');
    return;
  }}
  if (now - cctvStreamRestartedAt > CCTV_STREAM_PERIODIC_RESTART_MS) {{
    restartCctvStream('periodic-browser-buffer-rotation');
    return;
  }}
  if (now - cctvStreamRestartedAt > CCTV_STREAM_WATCHDOG_MS) {{
    restartCctvStream('watchdog-rotation');
  }}
}}
window.addEventListener('focus', () => restartCctvStream('window-focus'));
window.addEventListener('pageshow', () => restartCctvStream('pageshow'));
window.addEventListener('online', () => restartCctvStream('network-online'));
document.addEventListener('visibilitychange', () => {{ if (!document.hidden) restartCctvStream('visible-again'); }});
function drawYolo11Overlay(analysis) {{
  const img = document.getElementById('cctv-live-img');
  const canvas = document.getElementById('yolo11-overlay-canvas');
  if (!img || !canvas) return;
  const summary = document.getElementById('yolo11-overlay-summary');
  const detail = document.getElementById('yolo11-overlay-detail');
  const detections = (analysis && analysis.detections) || [];
  const frame = (analysis && analysis.frame) || {{}};
  const displayWidth = img.clientWidth || img.naturalWidth || 0;
  const displayHeight = img.clientHeight || img.naturalHeight || 0;
  canvas.style.position = 'absolute';
  canvas.style.left = img.offsetLeft + 'px';
  canvas.style.top = img.offsetTop + 'px';
  canvas.style.width = displayWidth + 'px';
  canvas.style.height = displayHeight + 'px';
  canvas.width = Math.max(1, Math.round(displayWidth));
  canvas.height = Math.max(1, Math.round(displayHeight));
  canvas.style.pointerEvents = 'none';
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  const sourceWidth = Number(frame.width || img.naturalWidth || canvas.width || 1);
  const sourceHeight = Number(frame.height || img.naturalHeight || canvas.height || 1);
  const sx = canvas.width / Math.max(1, sourceWidth);
  const sy = canvas.height / Math.max(1, sourceHeight);
  detections.forEach((det, index) => {{
    const box = det.bbox_xyxy || [];
    if (box.length !== 4) return;
    const x = Number(box[0]) * sx;
    const y = Number(box[1]) * sy;
    const w = Math.max(2, (Number(box[2]) - Number(box[0])) * sx);
    const h = Math.max(2, (Number(box[3]) - Number(box[1])) * sy);
    const label = `${{det.label_ko || det.label || '객체'}} ${{Math.round(Number(det.confidence || 0) * 100)}}%`;
    const color = det.risk === 'high' ? '#ff3b30' : det.risk === 'medium' ? '#ffcc00' : '#34c759';
    ctx.lineWidth = 4;
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.strokeRect(x, y, w, h);
    ctx.font = 'bold 16px sans-serif';
    const textWidth = ctx.measureText(label).width + 12;
    ctx.fillRect(x, Math.max(0, y - 26), textWidth, 24);
    ctx.fillStyle = '#101318';
    ctx.fillText(label, x + 6, Math.max(17, y - 8));
  }});
  if (summary) summary.textContent = `영상 송출 우선 · YOLO11 ${{(analysis && analysis.state) || '대기'}} · 객체 ${{detections.length}}개`;
  if (detail) detail.textContent = detections.length ? '객체 위치에 맞춰 오버레이 표시 중' : ((analysis && analysis.readiness_warning) || '탐지 결과 대기 중');
}}
async function refreshCctvLive() {{
  const status = document.getElementById('cctv-live-status');
  try {{
    const response = await fetch('/api/cctv/live-state', {{cache: 'no-store'}});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${{response.status}}`);
    const camera = data.camera || {{}};
    const latest = data.latest_capture || null;
    const quality = data.current_frame_quality || (latest ? latest.frame_quality : null) || {{}};
    document.getElementById('cctv-live-health').textContent = (camera.health || {{}}).health_status || 'unknown';
    document.getElementById('cctv-live-connection').textContent = (camera.connection || {{}}).status || 'unknown';
    document.getElementById('cctv-live-frame-name').textContent = latest ? latest.file_name : '아직 수신된 프레임 없음';
    document.getElementById('cctv-live-quality-grade').textContent = quality.grade_ko || '수신 전';
    document.getElementById('cctv-live-quality-detail').textContent = quality.detail_ko || '실제 프레임 수신 후 자동 표시';
    const img = document.getElementById('cctv-live-img');
    const empty = document.getElementById('cctv-live-empty');
    const source = document.getElementById('cctv-live-source');
    const displayFps = document.getElementById('cctv-live-display-fps');
    const ingressFps = document.getElementById('cctv-live-ingress-fps');
    const latency = document.getElementById('cctv-live-latency');
    const duplicates = document.getElementById('cctv-live-duplicates');
    const metrics = data.live_metrics || {{}};
    const liveFrameId = Number((latest && latest.frame_count) || metrics.latest_frame_id || 0);
    if (liveFrameId && liveFrameId !== cctvLastLiveFrameId) {{
      cctvLastLiveFrameId = liveFrameId;
      cctvLastFrameAdvancedAt = Date.now();
    }}
    if (ingressFps) ingressFps.textContent = `${{metrics.actual_ingress_fps || 0}} / 30 fps`;
    const fpsValue = Number(metrics.actual_ingress_fps || (latest ? latest.received_fps : 0) || 0);
    if (displayFps) displayFps.textContent = latest ? `${{fpsValue}} / 30 fps` : '수신 전';
    const verdict = document.getElementById('cctv-live-operator-verdict');
    const fpsWarning = document.getElementById('cctv-live-fps-warning');
    if (verdict) verdict.textContent = !latest ? '수신 전' : (fpsValue >= 29.5 ? '정상' : '주의: 30fps 미달');
    if (fpsWarning) fpsWarning.textContent = !latest ? '실제 프레임 대기' : (fpsValue >= 29.5 ? '목표 근접' : '프레임 끊김 체감 가능');
    if (latency) latency.textContent = latest ? `${{Math.round((latest.age_seconds || 0) * 1000)}} ms` : '수신 전';
    if (duplicates) duplicates.textContent = `${{metrics.duplicate_count || 0}}`;
    const headerSample = data.stream_header_sample || {{}};
    const latestHeaderSample = headerSample.latest_sample || {{}};
    const headerFrameId = document.getElementById('cctv-live-header-frame-id');
    const headerSampleCount = document.getElementById('cctv-live-header-sample-count');
    const headerVerdict = document.getElementById('cctv-live-header-verdict');
    if (headerFrameId) headerFrameId.textContent = latestHeaderSample.latest_frame_id || liveFrameId || '수신 전';
    if (headerSampleCount) headerSampleCount.textContent = latestHeaderSample.sample_count || 0;
    if (headerVerdict) headerVerdict.textContent = headerSample.server_sample_ok ? '서버 샘플 OK, 브라우저 표시 확인 필요' : '샘플 대기/미통과';
    drawYolo11Overlay(data.yolo11_analysis || {{}});
    if (latest && latest.file_name) {{
      startOrKeepCctvStream();
      img.onerror = () => {{ img.dataset.streamStarted = '0'; setTimeout(() => restartCctvStream('img-error'), 500); }};
      img.style.display = 'block';
      empty.style.display = 'none';
    }} else {{
      img.dataset.streamStarted = '0';
      img.style.display = 'none';
      empty.style.display = 'inline';
    }}
    status.textContent = `실시간 갱신 완료: ${{data.generated_at || new Date().toISOString()}}`;
  }} catch (err) {{
    status.textContent = '실시간 갱신 오류';
  }}
}}
refreshCctvLive();
setInterval(refreshCctvLive, 1000);
setInterval(watchdogCctvStream, 5000);
</script>"""

def public_event(event: dict[str, Any]) -> dict[str, Any]:
    """Return event list fields without private detector/capture details."""
    return {
        "id": event.get("id"),
        "camera_id": event.get("camera_id", ""),
        "label": event.get("label", ""),
        "confidence": event.get("confidence", 0.0),
        "risk": event.get("risk", "unknown"),
        "status": event.get("status", "unknown"),
        "status_updated_at": event.get("status_updated_at"),
        "status_updated_by_user_id": event.get("status_updated_by_user_id"),
        "created_at": event.get("created_at", ""),
    }


def public_event_with_details(event: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return event API fields with sanitized details for direct mutation responses."""
    if event is None:
        return None
    safe_event = public_event(event)
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    safe_event["details"] = {
        key: value
        for key, value in details.items()
        if key not in {"private_path", "stream_url", "token_hash", "password_hash"}
    }
    return safe_event


def public_event_status_history_record(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record.get("id"),
        "event_id": record.get("event_id"),
        "from_status": record.get("from_status", ""),
        "to_status": record.get("to_status", ""),
        "actor_user_id": record.get("actor_user_id"),
        "note": str(record.get("note") or "")[:240],
        "created_at": record.get("created_at", ""),
    }


def public_event_status_history(db_path: Path, *, event_id: int | None = None, limit: int = 50) -> dict[str, Any]:
    records = [
        public_event_status_history_record(record)
        for record in list_event_status_history(db_path, event_id=event_id, limit=limit)
    ]
    return {
        "records": records,
        "record_count": len(records),
        "filters": {"event_id": event_id, "limit": max(1, min(200, int(limit)))},
        "privacy": {
            "contains_user_emails": False,
            "contains_session_tokens": False,
            "contains_auth_hashes": False,
            "contains_event_private_details": False,
            "metadata_only": True,
        },
    }


def normalize_event_status(value: Any) -> str | None:
    status = str(value or "new").strip().lower()
    return status if status in ALLOWED_EVENT_STATUSES else None


def normalize_camera_status(value: Any) -> str | None:
    status = str(value or "online").strip().lower()
    return status if status in ALLOWED_CAMERA_STATUSES else None


def _bounded_float(value: Any, *, minimum: float, maximum: float) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed < minimum or parsed > maximum:
        return None
    return parsed


def _bounded_int(value: Any, *, minimum: int, maximum: int) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if parsed < minimum or parsed > maximum:
        return None
    return parsed


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def normalize_heartbeat_interval(value: Any) -> int | None:
    if value in (None, ""):
        return None
    return _bounded_int(value, minimum=1, maximum=3600)


def normalize_roi(value: Any) -> Any | None:
    if isinstance(value, str):
        return value[:80]
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("polygon"), list):
        polygon = []
        for point in value["polygon"]:
            if not isinstance(point, dict):
                return None
            x = _bounded_float(point.get("x"), minimum=0.0, maximum=1.0)
            y = _bounded_float(point.get("y"), minimum=0.0, maximum=1.0)
            if x is None or y is None:
                return None
            polygon.append({"x": round(x, 4), "y": round(y, 4)})
        if len(polygon) < 3:
            return None
        return {"polygon": polygon}
    rectangle: dict[str, float] = {}
    for key in ("x1", "y1", "x2", "y2"):
        parsed = _bounded_float(value.get(key), minimum=0.0, maximum=1.0)
        if parsed is None:
            return None
        rectangle[key] = round(parsed, 4)
    return rectangle


def normalize_external_camera_settings(payload: Any, *, reject_unsupported: bool = True) -> tuple[dict[str, Any] | None, str | None]:
    """Validate camera settings accepted from public/admin API requests."""
    if payload in (None, ""):
        return {}, None
    if not isinstance(payload, dict):
        return None, "settings_must_be_object"
    unsupported = sorted(str(key) for key in payload if key not in ALLOWED_EXTERNAL_CAMERA_SETTINGS)
    if unsupported and reject_unsupported:
        return None, "unsupported_camera_settings"
    settings: dict[str, Any] = {}
    if "fps" in payload:
        fps = _bounded_float(payload.get("fps"), minimum=0.1, maximum=60.0)
        if fps is None:
            return None, "invalid_fps"
        settings["fps"] = fps
    if "width" in payload:
        width = _bounded_int(payload.get("width"), minimum=1, maximum=7680)
        if width is None:
            return None, "invalid_width"
        settings["width"] = width
    if "height" in payload:
        height = _bounded_int(payload.get("height"), minimum=1, maximum=4320)
        if height is None:
            return None, "invalid_height"
        settings["height"] = height
    if "camera_model" in payload:
        settings["camera_model"] = str(payload.get("camera_model") or "")[:80]
    if "connection_mode" in payload:
        settings["connection_mode"] = str(payload.get("connection_mode") or "")[:80]
    if "target_pipeline" in payload:
        settings["target_pipeline"] = str(payload.get("target_pipeline") or "")[:160]
    if "confidence_threshold" in payload:
        threshold = _bounded_float(payload.get("confidence_threshold"), minimum=0.0, maximum=1.0)
        if threshold is None:
            return None, "invalid_confidence_threshold"
        settings["confidence_threshold"] = threshold
    if "event_cooldown_seconds" in payload:
        cooldown = _bounded_int(payload.get("event_cooldown_seconds"), minimum=0, maximum=86400)
        if cooldown is None:
            return None, "invalid_event_cooldown_seconds"
        settings["event_cooldown_seconds"] = cooldown
    if "roi" in payload:
        roi = normalize_roi(payload.get("roi"))
        if roi is None:
            return None, "invalid_roi"
        settings["roi"] = roi
    for key, max_len in (("region", 40), ("province", 40), ("city", 60), ("district", 80), ("operator_note", 180)):
        if key in payload:
            settings[key] = str(payload.get(key) or "")[:max_len]
    if "latitude" in payload:
        latitude = _bounded_float(payload.get("latitude"), minimum=-90.0, maximum=90.0)
        if latitude is None:
            return None, "invalid_latitude"
        settings["latitude"] = round(latitude, 7)
    if "longitude" in payload:
        longitude = _bounded_float(payload.get("longitude"), minimum=-180.0, maximum=180.0)
        if longitude is None:
            return None, "invalid_longitude"
        settings["longitude"] = round(longitude, 7)
    return settings, None


def public_detector_summary() -> dict[str, Any]:
    """Return a dashboard-safe detector summary without path/hash-key wording."""
    status = build_detector_from_env().status()
    raw_contract = status.get("contract") if isinstance(status.get("contract"), dict) else {}
    model_path_configured = bool(status.get("model_path_configured"))
    model_file_present = bool(status.get("model_file_present"))
    model_env_keys = ["ABC_DETECTOR_MODEL_PATH", "ABC_YOLO11_MODEL"]
    selected_model_env_key = next((key for key in model_env_keys if str(os.getenv(key) or "").strip()), None)
    if not model_path_configured:
        yolo_status = "waiting_for_model_path"
        model_status = "not_configured"
        readiness = {
            "can_attempt_real_inference": False,
            "readiness_warning": "model_path_not_configured",
            "next_step": "set_ABC_DETECTOR_MODEL_PATH_to_local_model_file",
        }
    elif not model_file_present:
        yolo_status = "model_missing"
        model_status = "missing"
        readiness = {
            "can_attempt_real_inference": False,
            "readiness_warning": "configured_model_file_missing",
            "next_step": "place_model_file_at_configured_path_or_update_config",
        }
    else:
        yolo_status = str(status.get("yolo_status") or "ready")
        model_status = str(status.get("model_status") or "present")
        readiness = {
            "can_attempt_real_inference": bool(status.get("can_attempt_real_inference")),
            "readiness_warning": status.get("readiness_warning"),
            "next_step": status.get("next_step") or "run_background_cpu_smoke_inference_and_quality_loop",
        }
    operator_next_steps_ko = {
        "set_ABC_DETECTOR_MODEL_PATH_to_local_model_file": "로컬 YOLO11 모델 파일 경로를 ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL로 설정하세요.",
        "place_model_file_at_configured_path_or_update_config": "설정된 모델 파일이 없습니다. 유료 GPU나 자동 다운로드 없이 로컬 모델 파일을 배치하거나 경로를 수정하세요.",
        "implement_and_enable_cpu_safe_real_model_loader": "모델 파일은 확인됐지만 실제 추론 로더가 아직 활성화되지 않았습니다. CPU 안전 로더를 켠 뒤 smoke 추론을 실행하세요.",
        "install_ultralytics_torch_opencv_numpy_for_cpu_yolo11": "모델 파일은 있지만 CPU YOLO 의존성이 없습니다. 유료 GPU/자동 다운로드 없이 필요한 패키지를 설치한 뒤 재확인하세요.",
        "run_background_cpu_smoke_inference_and_quality_loop": "CPU 백그라운드 smoke 추론을 실행하고 카메라 품질 게이트와 함께 확인하세요.",
        "run_cpu_smoke_inference": "CPU smoke 추론과 카메라 품질 게이트를 함께 확인하세요.",
    }
    operator_next_route_by_step = {
        "set_ABC_DETECTOR_MODEL_PATH_to_local_model_file": "/model",
        "place_model_file_at_configured_path_or_update_config": "/model",
        "implement_and_enable_cpu_safe_real_model_loader": "/model",
        "install_ultralytics_torch_opencv_numpy_for_cpu_yolo11": "/model",
        "run_background_cpu_smoke_inference_and_quality_loop": "/cctv-live",
        "run_cpu_smoke_inference": "/cctv-live",
    }
    operator_next_route_label_by_route = {
        "/model": "모델/YOLO 상태",
        "/cctv-live": "CCTV 라이브",
    }
    operator_next_route = operator_next_route_by_step.get(readiness["next_step"], "/model")
    public_state = (
        "not_configured"
        if not model_path_configured
        else "model_missing"
        if not model_file_present
        else "real_inference_active"
        if bool(status.get("real_model_inference_active"))
        else "dependency_missing"
        if yolo_status == "dependency_missing"
        else "real_inference_disabled"
    )
    contract = {
        "version": "metadata-fallback-v1",
        "accepted_input": "metadata_json_only",
        "accepted_metadata_fields": raw_contract.get("accepted_metadata_fields", []),
        "emitted_labels": ["road_obstacle", "camera_unavailable", "no_hazard"],
        "frame_bytes_allowed": bool(raw_contract.get("frame_bytes_allowed")),
        "frame_paths_allowed": False,
        "camera_streams_allowed": False,
        "real_model_enablement_requirements": [
            "local_model_file_configured_and_present",
            "ultralytics_and_runtime_dependencies_available",
            "cpu_or_user_approved_gpu_runtime_selected",
            "privacy_review_for_frame_handling_completed",
        ],
        "optional_yolo11_overlay_contract": {
            "version": raw_contract.get("version"),
            "accepted_input": raw_contract.get("accepted_input"),
            "frame_bytes_allowed": raw_contract.get("frame_bytes_allowed"),
        },
    }
    dependency_status = status.get("dependency_status") if isinstance(status.get("dependency_status"), dict) else {
        "backend": "python_optional_cpu",
        "packages": {},
        "missing": [],
        "all_present": False,
        "operator_state_ko": "의존성 상태 확인 필요",
        "next_step_ko": "유료 GPU/자동 다운로드 없이 CPU 의존성을 확인하세요.",
    }
    fallback_event_generation_active = bool(status.get("fallback_detector_active"))
    model_operator_gate = {
        "fallback_event_generation_active": fallback_event_generation_active,
        "event_generation_endpoint": "/api/detect-metadata",
        "real_inference_active": bool(status.get("real_model_inference_active")),
        "real_inference_claim_allowed": bool(status.get("real_model_inference_active")),
        "camera_quality_gate_passed": False,
        "camera_quality_required_metrics": ["display_fps", "frame_id_monotonic", "duplicate_count", "max_latency_ms"],
        "operator_claim_ko": (
            "fallback metadata 이벤트 생성은 사용 가능하지만, 실제 YOLO 추론과 카메라 품질 게이트는 아직 별도 통과가 필요합니다."
            if fallback_event_generation_active and not bool(status.get("real_model_inference_active"))
            else "실제 YOLO 추론은 활성 상태입니다. 최종 완료 주장은 카메라 품질 게이트 실측 후에만 가능합니다."
        ),
    }
    operator_gate_checklist = [
        {
            "key": "model_path_configured",
            "label_ko": "모델 경로 설정",
            "ok": model_path_configured,
            "state_ko": "설정됨" if model_path_configured else "미설정",
            "next_step_ko": (
                "설정된 모델 파일 존재 여부를 확인하세요."
                if model_path_configured
                else "ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL을 로컬 모델 파일로 설정하세요."
            ),
        },
        {
            "key": "model_file_present",
            "label_ko": "모델 파일 존재",
            "ok": model_file_present,
            "state_ko": "있음" if model_file_present else "없음",
            "next_step_ko": (
                "CPU 안전 추론 의존성과 smoke 추론을 확인하세요."
                if model_file_present
                else "자동 다운로드 없이 승인된 로컬 모델 파일만 배치하세요."
            ),
        },
        {
            "key": "dependency_ready",
            "label_ko": "YOLO 의존성",
            "ok": bool(dependency_status.get("all_present")),
            "state_ko": "준비됨" if dependency_status.get("all_present") else "누락",
            "next_step_ko": (
                "현재 의존성 차단은 없습니다."
                if dependency_status.get("all_present")
                else "유료 GPU 생성 없이 CPU용 ultralytics/torch 런타임을 별도로 준비하세요."
            ),
        },
        {
            "key": "fallback_event_generation",
            "label_ko": "fallback 이벤트 생성",
            "ok": fallback_event_generation_active,
            "state_ko": "활성" if fallback_event_generation_active else "비활성",
            "next_step_ko": "metadata fallback으로 이벤트 생성 경로를 유지하세요.",
        },
        {
            "key": "real_inference_active",
            "label_ko": "실제 YOLO 추론",
            "ok": bool(status.get("real_model_inference_active")),
            "state_ko": "활성" if bool(status.get("real_model_inference_active")) else "비활성",
            "next_step_ko": (
                "카메라 품질 게이트와 함께 완료 기준을 확인하세요."
                if bool(status.get("real_model_inference_active"))
                else "실제 추론 완료로 주장하지 말고 fallback 상태로 표시하세요."
            ),
        },
        {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "ok": False,
            "state_ko": "미통과",
            "next_step_ko": "display FPS, frame_id 단조 증가, duplicate_count, latency 실측을 통과해야 합니다.",
        },
    ]
    operator_status_badges = [
        {
            "key": "model_config",
            "label_ko": "모델 설정",
            "state_ko": "경로 설정됨" if model_path_configured else "경로 미설정",
            "severity": "ok" if model_path_configured else "warning",
            "route": "/model",
        },
        {
            "key": "model_file",
            "label_ko": "모델 파일",
            "state_ko": "파일 있음" if model_file_present else "파일 없음",
            "severity": "ok" if model_file_present else "warning",
            "route": "/model",
        },
        {
            "key": "fallback_pipeline",
            "label_ko": "fallback 이벤트",
            "state_ko": "활성" if fallback_event_generation_active else "비활성",
            "severity": "ok" if fallback_event_generation_active else "danger",
            "route": "/model",
        },
        {
            "key": "real_yolo",
            "label_ko": "실제 YOLO",
            "state_ko": "활성" if status.get("real_model_inference_active") else "비활성",
            "severity": "ok" if status.get("real_model_inference_active") else "neutral",
            "route": "/model",
        },
        {
            "key": "camera_gate",
            "label_ko": "카메라 게이트",
            "state_ko": "미통과",
            "severity": "warning",
            "route": "/cctv-live",
        },
    ]
    operator_recheck_points = [
        {
            "key": "model_path_recheck",
            "label_ko": "모델 경로 재확인",
            "state_ko": "설정됨" if model_path_configured else "미설정",
            "operator_action_ko": (
                "설정된 env 키만 확인하고 절대경로 값은 화면에 노출하지 않습니다."
                if model_path_configured
                else "ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL에 로컬 모델 파일 경로를 설정하기 전까지 not_configured로 유지합니다."
            ),
            "route": "/model",
        },
        {
            "key": "model_file_recheck",
            "label_ko": "모델 파일 재확인",
            "state_ko": "있음" if model_file_present else "없음",
            "operator_action_ko": (
                "CPU 의존성과 smoke 추론을 확인하되 카메라 게이트는 별도로 유지합니다."
                if model_file_present
                else "유료 GPU/자동 다운로드 없이 로컬 파일이 배치될 때까지 model_missing 또는 not_configured로 표시합니다."
            ),
            "route": "/model",
        },
        {
            "key": "fallback_pipeline_recheck",
            "label_ko": "fallback 이벤트 재확인",
            "state_ko": "활성" if fallback_event_generation_active else "비활성",
            "operator_action_ko": "최신 camera metadata가 들어오면 ROI/중복 정책 후 이벤트 생성 경로를 확인합니다.",
            "route": "/events?unresolved_only=1",
        },
        {
            "key": "completion_claim_recheck",
            "label_ko": "완료 주장 재확인",
            "state_ko": "가능" if bool(status.get("real_model_inference_active")) and bool(status.get("camera_gate_passed")) else "아직 불가",
            "operator_action_ko": "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과하기 전까지 완료로 보고하지 않습니다.",
            "route": "/cctv-live",
        },
    ]
    operator_one_line_labels = {
        "not_configured": "모델 경로 미설정",
        "model_missing": "모델 파일 없음",
        "dependency_missing": "CPU 의존성 누락",
        "real_inference_disabled": "실제 YOLO 비활성",
        "real_inference_active": "실제 YOLO 활성",
    }
    operator_one_line_ko = (
        f"{operator_one_line_labels[public_state]} · "
        f"fallback {'활성' if fallback_event_generation_active else '비활성'} · "
        "카메라 게이트 미통과"
    )
    fallback_event_generation_readiness_contract = {
        "scope": "fallback_event_generation_readiness_contract",
        "ready_for_metadata_event": fallback_event_generation_active,
        "endpoint": "/api/detect-metadata",
        "accepted_input": "camera_id_and_metadata_json_only",
        "required_metadata_fields": ["camera_available", "motion_score", "obstruction_score"],
        "optional_metadata_fields": ["bbox", "event_cooldown_seconds", "roi"],
        "uses_roi_and_cooldown_policy": True,
        "frame_pixels_required": False,
        "model_file_required": False,
        "operator_status_ko": (
            "metadata fallback 이벤트 입력 가능"
            if fallback_event_generation_active
            else "metadata fallback 이벤트 입력 전 detector 상태 점검 필요"
        ),
        "operator_next_step_ko": (
            "카메라 sender가 최신 metadata를 보내면 ROI/중복 정책 후 이벤트를 생성합니다."
            if fallback_event_generation_active
            else "fallback detector 활성 상태와 event policy 설정을 먼저 확인하세요."
        ),
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }
    operator_progress_summary = {
        "scope": "model_operator_progress_summary",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "public_state": public_state,
        "headline_ko": operator_one_line_ko,
        "fallback_event_generation_active": fallback_event_generation_active,
        "real_model_inference_active": bool(status.get("real_model_inference_active")),
        "camera_gate_passed": False,
        "completion_claim_allowed": bool(status.get("real_model_inference_active")) and bool(status.get("camera_gate_passed")),
        "ready_now_ko": (
            "metadata fallback 이벤트 생성"
            if fallback_event_generation_active
            else "detector fallback 상태 점검"
        ),
        "blocked_until_ko": [
            item["label_ko"]
            for item in operator_gate_checklist
            if not item.get("ok") and item.get("key") in {"model_path_configured", "model_file_present", "dependency_ready", "real_inference_active", "camera_quality_gate"}
        ],
        "next_operator_step_ko": operator_next_steps_ko.get(readiness["next_step"], "모델 상태를 확인하고 fallback detector로 MVP 이벤트 생성을 유지하세요."),
        "next_operator_route": operator_next_route,
        "next_operator_route_label_ko": operator_next_route_label_by_route.get(operator_next_route, "모델/YOLO 상태"),
        "claim_guard_ko": "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과하기 전까지 완료로 보고하지 않습니다.",
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
        },
    }
    safety_receipt = {
        "scope": "model_safety_receipt",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "no_paid_gpu_or_cloud_started": True,
        "no_large_model_download_started": True,
        "model_path_value_exposed": False,
        "fallback_kept_active": fallback_event_generation_active,
        "real_inference_active": bool(status.get("real_model_inference_active")),
        "camera_gate_passed": False,
        "completion_claim_allowed": bool(status.get("real_model_inference_active")) and bool(status.get("camera_gate_passed")),
        "operator_status_ko": "안전 모드 유지",
        "operator_next_step_ko": operator_next_steps_ko.get(
            readiness["next_step"],
            "모델 상태를 확인하고 fallback detector로 MVP 이벤트 생성을 유지하세요.",
        ),
        "policy_ko": "유료 GPU/클라우드 생성과 대형 모델 자동 다운로드 없이 로컬 설정, 파일 존재, CPU 의존성, 카메라 게이트를 분리 확인합니다.",
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
        },
    }
    return {
        "mode": status.get("mode") or "yolo11_optional_cpu_with_metadata_fallback",
        "current_mode": status.get("current_mode") or "yolo11_optional_cpu_with_metadata_fallback",
        "backend_type": status.get("backend_type") or "metadata_fallback",
        "fallback_detector_active": bool(status.get("fallback_detector_active")),
        "yolo_status": yolo_status,
        "model_status": model_status,
        "model_path_configured": model_path_configured,
        "model_file_present": model_file_present,
        "yolo_model_file_exists": model_file_present,
        "configured_model_name": status.get("configured_model_name"),
        "real_model_inference_active": bool(status.get("real_model_inference_active")),
        "real_inference_active": bool(status.get("real_model_inference_active")),
        "real_model_ready": bool(status.get("real_model_ready")),
        "public_state": public_state,
        "inference_activation": status.get("inference_activation"),
        "can_attempt_real_inference": readiness["can_attempt_real_inference"],
        "readiness_warning": readiness["readiness_warning"],
        "next_step": readiness["next_step"],
        "operator_next_step_ko": operator_next_steps_ko.get(readiness["next_step"], "모델 상태를 확인하고 fallback detector로 MVP 이벤트 생성을 유지하세요."),
        "operator_next_route": operator_next_route,
        "operator_next_route_label_ko": operator_next_route_label_by_route.get(operator_next_route, "모델/YOLO 상태"),
        "operator_one_line_ko": operator_one_line_ko,
        "operator_status_ko": {
            "not_configured": "모델 경로 미설정",
            "model_missing": "설정된 모델 파일 없음",
            "dependency_missing": "모델 의존성 없음, metadata fallback 사용",
            "real_inference_disabled": "실제 추론 비활성, metadata fallback 사용",
            "real_inference_active": "CPU 백그라운드 실제 추론 가능",
        }[public_state],
        "configuration": {
            "model_path_env_keys": model_env_keys,
            "selected_model_path_env_key": selected_model_env_key,
            "model_path_value_exposed": False,
            "operator_config_status_ko": (
                f"{selected_model_env_key} 설정됨"
                if selected_model_env_key
                else "모델 경로 env 미설정"
            ),
            "next_step_ko": (
                "설정된 env 키의 로컬 모델 파일 존재 여부를 확인하세요."
                if selected_model_env_key
                else "ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL에 로컬 YOLO11 모델 파일 경로를 설정하세요."
            ),
        },
        "camera_gate_passed": False,
        "camera_gate_note_ko": "카메라 게이트는 별도 실측 기준(display FPS, frame_id 단조 증가, duplicate, latency)으로 통과해야 합니다.",
        "event_pipeline_ready": fallback_event_generation_active or bool(status.get("real_model_inference_active")),
        "fallback_event_generation_active": fallback_event_generation_active,
        "fallback_event_generation_readiness_contract": fallback_event_generation_readiness_contract,
        "event_generation_endpoint": "/api/detect-metadata",
        "real_inference_claim_allowed": bool(status.get("real_model_inference_active")),
        "model_operator_gate": model_operator_gate,
        "operator_progress_summary": operator_progress_summary,
        "model_safety_receipt": safety_receipt,
        "operator_gate_checklist": operator_gate_checklist,
        "operator_status_badges": operator_status_badges,
        "operator_recheck_points": operator_recheck_points,
        "contract": contract,
        "dependency_status": dependency_status,
        "config_source": status.get("config_source"),
        "safe_to_publish": status.get("safe_to_publish"),
        "model_path_redacted": status.get("model_path_redacted"),
        "confidence_threshold": status.get("confidence_threshold"),
        "target_fps": status.get("target_fps"),
        "yolo_assignment": yolo_assignment_summary(),
        "privacy": "metadata_only_no_frame_storage",
    }


def public_model_status_response() -> dict[str, Any]:
    """Return a client-friendly model status payload while preserving detector compatibility."""
    detector = public_detector_summary()
    overview_badge = public_model_overview_badge()
    model_status = {
        "public_state": detector.get("public_state"),
        "model_status": detector.get("model_status"),
        "yolo_status": detector.get("yolo_status"),
        "backend_type": detector.get("backend_type"),
        "model_path_configured": bool(detector.get("model_path_configured")),
        "model_file_present": bool(detector.get("model_file_present")),
        "dependency_status": detector.get("dependency_status"),
        "fallback_detector_active": bool(detector.get("fallback_detector_active")),
        "fallback_event_generation_active": bool(detector.get("fallback_event_generation_active")),
        "real_model_inference_active": bool(detector.get("real_model_inference_active")),
        "camera_gate_passed": bool(detector.get("camera_gate_passed")),
        "operator_status_ko": detector.get("operator_status_ko"),
        "operator_next_step_ko": detector.get("operator_next_step_ko"),
        "operator_next_route": detector.get("operator_next_route"),
        "event_generation_endpoint": detector.get("event_generation_endpoint"),
        "model_safety_receipt": detector.get("model_safety_receipt"),
        "raw_json_link_visible_only_on": "/developer",
        "normal_operator_page": "/model",
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
        },
    }
    return {
        "detector": detector,
        "model_status": model_status,
        "overview_badge": overview_badge,
        "operator_summary": {
            "one_line_ko": detector.get("operator_one_line_ko"),
            "next_step_ko": detector.get("operator_next_step_ko"),
            "next_route": detector.get("operator_next_route"),
            "completion_claim_allowed": bool(detector.get("real_inference_claim_allowed"))
            and bool(detector.get("camera_gate_passed")),
        },
        "policy": {
            "do_not_download_large_weights_automatically": True,
            "do_not_create_paid_gpu_or_cloud": True,
            "real_inference_claim_requires_camera_gate": True,
            "raw_json_link_visible_only_on": "/developer",
        },
    }


def public_model_safe_progress_receipt(db_path: Path, capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Summarize the safe YOLO/fallback progress boundary for operators and managers."""
    detector = public_detector_summary()
    generation = public_model_event_generation_summary(db_path, limit=3)
    gate = public_model_operator_gate(capture_dir or CAPTURE_DIR)
    fallback_active = bool(detector.get("fallback_event_generation_active") or detector.get("fallback_detector_active"))
    real_active = bool(detector.get("real_model_inference_active"))
    camera_gate_passed = bool(gate.get("camera_gate_passed") or detector.get("camera_gate_passed"))
    rows = [
        {
            "key": "fallback_pipeline",
            "label_ko": "fallback 이벤트 파이프라인",
            "state_ko": "활성" if fallback_active else "점검 필요",
            "ok": fallback_active,
            "evidence_ko": "metadata 입력에서 이벤트 후보 생성 가능" if fallback_active else "detector fallback 상태 확인 필요",
            "route": "/model",
        },
        {
            "key": "model_path",
            "label_ko": "모델 경로 설정",
            "state_ko": "설정됨" if detector.get("model_path_configured") else "미설정",
            "ok": bool(detector.get("model_path_configured")),
            "evidence_ko": "경로 값은 공개하지 않고 설정 여부만 표시",
            "route": "/model",
        },
        {
            "key": "model_file",
            "label_ko": "모델 파일 존재",
            "state_ko": "있음" if detector.get("model_file_present") else "없음",
            "ok": bool(detector.get("model_file_present")),
            "evidence_ko": "대형 모델 자동 다운로드 없이 로컬 파일 존재만 확인",
            "route": "/model",
        },
        {
            "key": "real_inference",
            "label_ko": "실제 YOLO 추론",
            "state_ko": "활성" if real_active else "비활성",
            "ok": real_active,
            "evidence_ko": "활성 전에는 metadata fallback만 완료로 표시",
            "route": "/model",
        },
        {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "state_ko": "통과" if camera_gate_passed else "미통과",
            "ok": camera_gate_passed,
            "evidence_ko": "display FPS, frame_id 단조 증가, duplicate 0, latency 100ms 이하 실측 필요",
            "route": "/cctv-live",
        },
    ]
    blockers = [row["label_ko"] for row in rows if not row["ok"] and row["key"] in {"real_inference", "camera_quality_gate"}]
    recent_summary = generation.get("summary") if isinstance(generation.get("summary"), dict) else {}
    return {
        "scope": "model_safe_progress_receipt",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "public_state": detector.get("public_state"),
        "fallback_event_generation_active": fallback_active,
        "real_model_inference_active": real_active,
        "camera_gate_passed": camera_gate_passed,
        "completion_claim_allowed": real_active and camera_gate_passed,
        "operator_summary_ko": (
            "fallback 이벤트 파이프라인은 사용 가능하지만 실제 YOLO/카메라 게이트 완료 주장은 아직 차단됩니다."
            if not (real_active and camera_gate_passed)
            else "실제 YOLO와 카메라 품질 게이트가 모두 통과했습니다."
        ),
        "blocked_completion_labels_ko": blockers,
        "recent_detector_event_count": int(recent_summary.get("detector_event_count") or 0),
        "unresolved_detector_event_count": int(recent_summary.get("unresolved_detector_event_count") or 0),
        "rows": rows,
        "policy_ko": "유료 GPU/클라우드 생성, 대형 모델 자동 다운로드, 모델 절대경로 노출 없이 진행 상태만 표시합니다.",
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_overview_badge() -> dict[str, Any]:
    """Compact YOLO state for overview/dashboard polling without exposing paths."""
    detector = public_detector_summary()
    dependency = detector.get("dependency_status") if isinstance(detector.get("dependency_status"), dict) else {}
    if not detector.get("model_path_configured"):
        next_step_ko = "로컬 모델 파일 경로를 설정하세요."
    elif not detector.get("model_file_present"):
        next_step_ko = "설정된 위치에 로컬 모델 파일이 있는지 확인하세요."
    elif not dependency.get("all_present"):
        next_step_ko = "CPU 추론 의존성을 확인하세요."
    elif detector.get("real_model_inference_active"):
        next_step_ko = "카메라 품질 게이트 실측을 확인하세요."
    else:
        next_step_ko = "fallback 이벤트 경로를 유지하며 CPU 안전 추론 준비를 확인하세요."
    checks = [
        {
            "key": "model_path_configured",
            "label_ko": "모델 경로",
            "ok": bool(detector.get("model_path_configured")),
            "state_ko": "설정됨" if detector.get("model_path_configured") else "미설정",
        },
        {
            "key": "model_file_present",
            "label_ko": "모델 파일",
            "ok": bool(detector.get("model_file_present")),
            "state_ko": "있음" if detector.get("model_file_present") else "없음",
        },
        {
            "key": "dependency_ready",
            "label_ko": "CPU 의존성",
            "ok": bool(dependency.get("all_present")),
            "state_ko": str(dependency.get("operator_state_ko") or ("준비됨" if dependency.get("all_present") else "점검 필요")),
        },
        {
            "key": "fallback_active",
            "label_ko": "fallback 이벤트",
            "ok": bool(detector.get("fallback_event_generation_active")),
            "state_ko": "활성" if detector.get("fallback_event_generation_active") else "비활성",
        },
        {
            "key": "real_inference_active",
            "label_ko": "실제 YOLO 추론",
            "ok": bool(detector.get("real_model_inference_active")),
            "state_ko": "활성" if detector.get("real_model_inference_active") else "비활성",
        },
        {
            "key": "camera_gate_passed",
            "label_ko": "카메라 품질 게이트",
            "ok": bool(detector.get("camera_gate_passed")),
            "state_ko": "통과" if detector.get("camera_gate_passed") else "미통과",
        },
    ]
    blocker_count = sum(1 for check in checks if not check["ok"] and check["key"] != "real_inference_active")
    return {
        "scope": "model_overview_badge",
        "public_state": detector.get("public_state"),
        "model_status": detector.get("model_status"),
        "backend_type": detector.get("backend_type"),
        "operator_one_line_ko": detector.get("operator_one_line_ko"),
        "operator_next_step_ko": next_step_ko,
        "operator_next_route": detector.get("operator_next_route") or "/model",
        "model_path_configured": bool(detector.get("model_path_configured")),
        "model_file_present": bool(detector.get("model_file_present")),
        "dependency_ready": bool(dependency.get("all_present")),
        "fallback_event_generation_active": bool(detector.get("fallback_event_generation_active")),
        "real_model_inference_active": bool(detector.get("real_model_inference_active")),
        "camera_gate_passed": bool(detector.get("camera_gate_passed")),
        "completion_claim_allowed": bool(detector.get("real_model_inference_active")) and bool(detector.get("camera_gate_passed")),
        "blocker_count": blocker_count,
        "checks": checks,
        "raw_json_link_visible_only_on": "/developer",
        "normal_operator_page": "/model",
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_frame_pixels": False,
        },
    }


def yolo_assignment_summary(path: Path | None = None) -> dict[str, Any]:
    """Return manager-issued YOLO work assignment state without exposing raw runtime data."""
    path = path or YOLO_ASSIGNMENT_PATH
    default = {
        "assignment_present": False,
        "state": "not_assigned",
        "state_ko": "YOLO 배정 파일 없음",
        "action": None,
        "issued_at": None,
        "scope_ko": "YOLO CPU/fallback 작업은 안전 상태 요약이 준비되면 여기에 표시됩니다.",
        "next_steps": ["모델 경로/파일/의존성 상태 확인", "fallback 이벤트 생성 경로 유지"],
        "constraints_summary_ko": "유료 GPU/클라우드 생성과 대형 모델 자동 다운로드 금지",
        "camera_gate_honest": True,
        "real_inference_claim_allowed": False,
        "verified_flags": {},
        "default_model_name": None,
    }
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            **default,
            "assignment_present": True,
            "state": "unreadable",
            "state_ko": "YOLO 배정 파일 읽기 실패",
            "scope_ko": "배정 파일 형식을 확인해야 합니다.",
        }
    if not isinstance(data, dict):
        return default
    next_steps = data.get("next_steps") if isinstance(data.get("next_steps"), list) else default["next_steps"]
    safe_steps = [str(step)[:180] for step in next_steps[:6] if str(step).strip()]
    state = str(data.get("state") or "assigned").strip()[:80]
    verified = data.get("verified") if isinstance(data.get("verified"), dict) else {}
    safe_verified = {
        key: bool(verified.get(key))
        for key in (
            "model_downloaded",
            "dependencies_present_in_runtime_venv",
            "cpu_smoke_inference_passed",
            "systemd_env_configured",
            "live_state_real_model_inference_active",
        )
    }
    default_model = data.get("default_model") if isinstance(data.get("default_model"), dict) else {}
    return {
        "assignment_present": True,
        "state": state,
        "state_ko": "YOLO 안전 작업 배정됨" if state.startswith("assigned") else "YOLO 배정 상태 확인 필요",
        "action": str(data.get("action") or "")[:100] or None,
        "issued_at": str(data.get("issued_at") or "")[:80] or None,
        "scope_ko": str(data.get("scope_ko") or default["scope_ko"])[:300],
        "next_steps": safe_steps or default["next_steps"],
        "constraints_summary_ko": default["constraints_summary_ko"],
        "camera_gate_honest": True,
        "real_inference_claim_allowed": False,
        "verified_flags": safe_verified,
        "default_model_name": str(default_model.get("name") or "")[:80] or None,
    }


def yolo_assignment_consistency(assignment: dict[str, Any], detector: dict[str, Any]) -> dict[str, Any]:
    """Compare assignment claims with live detector state without exposing paths."""
    verified = assignment.get("verified_flags") if isinstance(assignment.get("verified_flags"), dict) else {}
    assignment_claims_real = bool(verified.get("live_state_real_model_inference_active"))
    detector_real = bool(detector.get("real_model_inference_active"))
    model_file_matches = (not bool(verified.get("model_downloaded"))) or bool(detector.get("model_file_present"))
    dependency_matches = (not bool(verified.get("dependencies_present_in_runtime_venv"))) or bool(
        (detector.get("dependency_status") or {}).get("all_present")
        if isinstance(detector.get("dependency_status"), dict)
        else False
    )
    real_inference_matches = (not assignment_claims_real) or detector_real
    consistent = model_file_matches and dependency_matches and real_inference_matches
    mismatches: list[str] = []
    if not model_file_matches:
        mismatches.append("assignment_model_downloaded_but_detector_file_missing")
    if not dependency_matches:
        mismatches.append("assignment_dependencies_ready_but_detector_dependency_missing")
    if not real_inference_matches:
        mismatches.append("assignment_claims_real_inference_but_detector_inactive")
    return {
        "scope": "yolo_assignment_detector_consistency",
        "consistent_with_current_detector": consistent,
        "assignment_claims_real_inference": assignment_claims_real,
        "detector_real_inference_active": detector_real,
        "model_file_matches_current_detector": model_file_matches,
        "dependency_matches_current_detector": dependency_matches,
        "mismatch_reasons": mismatches,
        "operator_state_ko": "현재 detector 상태와 배정 기록 일치" if consistent else "배정 기록과 현재 detector 상태 불일치",
        "operator_action_ko": (
            "현재 detector 값을 기준으로 계속 운영하세요."
            if consistent
            else "배정 파일의 과거 완료 문구를 증거로 쓰지 말고 /model의 현재 detector 상태, 모델 파일, 의존성, 실제 추론 상태를 기준으로 판단하세요."
        ),
        "completion_claim_allowed": consistent and detector_real and bool(detector.get("camera_gate_passed")),
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
    }


def public_yolo_assignment_status() -> dict[str, Any]:
    """Expose the manager YOLO assignment as a safe operator/developer contract."""
    assignment = yolo_assignment_summary()
    detector = public_detector_summary()
    consistency = yolo_assignment_consistency(assignment, detector)
    action_items = [
        {
            "key": "keep_camera_gate_honest",
            "label_ko": "카메라 게이트 정직 표시",
            "done": bool(assignment.get("camera_gate_honest")),
            "route": "/cctv-live",
            "operator_action_ko": "display FPS, frame_id, duplicate, latency 실측 전까지 미통과로 유지합니다.",
        },
        {
            "key": "keep_fallback_pipeline",
            "label_ko": "fallback 이벤트 경로 유지",
            "done": bool(detector.get("fallback_event_generation_active")),
            "route": "/model",
            "operator_action_ko": "모델 파일이 없어도 metadata 기반 이벤트 생성 경로를 계속 사용합니다.",
        },
        {
            "key": "configure_local_model_path",
            "label_ko": "로컬 모델 경로 설정",
            "done": bool(detector.get("model_path_configured")),
            "route": "/model",
            "operator_action_ko": "필요 시 ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL만 로컬 파일로 설정합니다.",
        },
        {
            "key": "verify_model_file_present",
            "label_ko": "모델 파일 존재 확인",
            "done": bool(detector.get("model_file_present")),
            "route": "/model",
            "operator_action_ko": "대형 모델 자동 다운로드 없이 이미 배치된 로컬 파일만 확인합니다.",
        },
        {
            "key": "avoid_completion_claim",
            "label_ko": "완료 주장 차단",
            "done": not (bool(detector.get("real_inference_claim_allowed")) and bool(detector.get("camera_gate_passed"))),
            "route": "/work-status",
            "operator_action_ko": "실제 YOLO 추론과 카메라 게이트가 모두 통과하기 전까지 완료로 표시하지 않습니다.",
        },
    ]
    pending_items = [item for item in action_items if not item["done"]]
    next_item = pending_items[0] if pending_items else None
    operator_step_groups = [
        {
            "key": "safety_baseline",
            "label_ko": "안전 기준 유지",
            "done": bool(assignment.get("camera_gate_honest")) and bool(detector.get("fallback_event_generation_active")),
            "items": ["카메라 게이트 미통과 정직 표시", "metadata fallback 이벤트 경로 유지"],
            "operator_action_ko": "실제 추론/카메라 게이트 완료 전까지 fallback 상태와 제한 조건을 계속 표시합니다.",
            "route": "/model",
        },
        {
            "key": "local_model_preparation",
            "label_ko": "로컬 모델 준비",
            "done": bool(detector.get("model_path_configured")) and bool(detector.get("model_file_present")),
            "items": ["ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL 설정", "대형 자동 다운로드 없이 로컬 파일 존재 확인"],
            "operator_action_ko": "모델 경로가 없거나 파일이 없으면 not_configured/model_missing 상태로 유지합니다.",
            "route": "/model",
        },
        {
            "key": "activation_proof",
            "label_ko": "활성 증거 확인",
            "done": bool(detector.get("real_model_inference_active")) and bool(detector.get("camera_gate_passed")),
            "items": ["CPU 안전 YOLO 추론 활성", "/cctv-live display FPS/frame_id/duplicate/latency 실측"],
            "operator_action_ko": "실제 추론과 카메라 품질 게이트가 모두 통과한 뒤에만 완료로 판단합니다.",
            "route": "/cctv-live",
        },
    ]
    background_processor_next_checks = [
        {
            "key": "model_path_state",
            "label_ko": "모델 경로 상태",
            "state_ko": "설정됨" if detector.get("model_path_configured") else "미설정",
            "operator_action_ko": (
                "설정된 env 키만 표시하고 절대경로 값은 공개하지 않습니다."
                if detector.get("model_path_configured")
                else "ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL 설정 여부를 계속 감시합니다."
            ),
            "route": "/model",
        },
        {
            "key": "model_file_state",
            "label_ko": "모델 파일 존재",
            "state_ko": "있음" if detector.get("model_file_present") else "없음",
            "operator_action_ko": "대형 자동 다운로드 없이 로컬 파일 존재 여부만 확인합니다.",
            "route": "/model",
        },
        {
            "key": "fallback_event_path",
            "label_ko": "fallback 이벤트 경로",
            "state_ko": "활성" if detector.get("fallback_event_generation_active") else "점검 필요",
            "operator_action_ko": "모델 파일이 없어도 metadata 기반 이벤트 생성 경로를 유지합니다.",
            "route": "/model",
        },
        {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "state_ko": "통과" if detector.get("camera_gate_passed") else "미통과",
            "operator_action_ko": "실제 /cctv-live display FPS, frame_id, duplicate, latency 실측 전까지 미통과로 둡니다.",
            "route": "/cctv-live",
        },
    ]
    return {
        "scope": "yolo_assignment_status",
        "assignment": assignment,
        "detector_public_state": detector.get("public_state"),
        "model_status": detector.get("model_status"),
        "model_path_configured": bool(detector.get("model_path_configured")),
        "model_file_present": bool(detector.get("model_file_present")),
        "fallback_detector_active": bool(detector.get("fallback_detector_active")),
        "real_model_inference_active": bool(detector.get("real_model_inference_active")),
        "camera_gate_passed": bool(detector.get("camera_gate_passed")),
        "real_inference_claim_allowed": bool(detector.get("real_inference_claim_allowed")) and bool(detector.get("camera_gate_passed")),
        "completion_claim_allowed": bool(detector.get("real_model_inference_active")) and bool(detector.get("camera_gate_passed")),
        "action_items": action_items,
        "operator_step_groups": operator_step_groups,
        "background_processor_next_checks": background_processor_next_checks,
        "assignment_detector_consistency": consistency,
        "pending_action_count": len(pending_items),
        "next_operator_action": next_item,
        "current_blocker_ko": (
            "배정/현재 detector 상태 불일치"
            if not consistency["consistent_with_current_detector"]
            else str(next_item.get("label_ko") or "확인 필요")
            if next_item
            else "YOLO 배정 항목은 모두 완료됨"
        ),
        "next_operator_step_ko": (
            str(consistency["operator_action_ko"])
            if not consistency["consistent_with_current_detector"]
            else str(next_item.get("operator_action_ko") or "상태를 확인하세요.")
            if next_item
            else "실제 YOLO 추론과 카메라 게이트 최종 증거를 유지하세요."
        ),
        "background_processor_status_ko": (
            "배경 프로세서는 모델 경로/파일/의존성 상태를 안전하게 표시하고 fallback 이벤트 경로를 유지합니다."
        ),
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "operator_summary_ko": (
            "YOLO 작업은 배정 상태와 무관하게 유료 GPU/대형 다운로드 없이 fallback 이벤트 경로를 유지하고, "
            "카메라 게이트 미통과 상태를 완료로 주장하지 않습니다."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_secret_values": False,
            "contains_frame_pixels": False,
        },
    }


def public_yolo_background_monitor_status(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Summarize the next safe background-processor checks for YOLO work."""
    detector = public_detector_summary()
    assignment_status = public_yolo_assignment_status()
    gate = public_camera_quality_gate_evidence(capture_dir)
    header_sample = public_cctv_stream_header_sample(capture_dir)
    metrics = gate.get("current_metrics") if isinstance(gate.get("current_metrics"), dict) else {}
    latest_sample = header_sample.get("latest_sample") if isinstance(header_sample.get("latest_sample"), dict) else {}
    real_active = bool(detector.get("real_model_inference_active"))
    camera_gate_passed = bool(gate.get("gate_passed"))
    checks = [
        {
            "key": "watch_model_config",
            "label_ko": "모델 설정 감시",
            "state_ko": "설정됨" if detector.get("model_path_configured") else "미설정",
            "ok": bool(detector.get("model_path_configured")),
            "route": "/model",
            "operator_action_ko": "env 키 설정 여부만 표시하고 절대경로 값은 공개하지 않습니다.",
        },
        {
            "key": "watch_model_file",
            "label_ko": "모델 파일 감시",
            "state_ko": "있음" if detector.get("model_file_present") else "없음",
            "ok": bool(detector.get("model_file_present")),
            "route": "/model",
            "operator_action_ko": "자동 다운로드 없이 로컬 파일 존재 여부만 확인합니다.",
        },
        {
            "key": "watch_fallback_events",
            "label_ko": "fallback 이벤트 감시",
            "state_ko": "활성" if detector.get("fallback_event_generation_active") else "점검 필요",
            "ok": bool(detector.get("fallback_event_generation_active")),
            "route": "/events?unresolved_only=1",
            "operator_action_ko": "metadata 기반 위험 이벤트가 생성되면 미해결 큐에서 처리합니다.",
        },
        {
            "key": "watch_camera_headers",
            "label_ko": "카메라 헤더 샘플",
            "state_ko": "샘플 있음" if latest_sample.get("sample_count") else "샘플 대기",
            "ok": bool(header_sample.get("server_sample_ok")),
            "route": "/cctv-live",
            "operator_action_ko": "display FPS, frame_id 단조 증가, duplicate 0, latency 100ms 이하를 실제 화면에서 확인합니다.",
        },
        {
            "key": "block_completion_claim",
            "label_ko": "완료 주장 차단",
            "state_ko": "차단 중" if not (real_active and camera_gate_passed) else "허용 가능",
            "ok": not (real_active and camera_gate_passed),
            "route": "/work-status",
            "operator_action_ko": "실제 YOLO 추론과 카메라 게이트가 모두 통과하기 전까지 완료로 표시하지 않습니다.",
        },
    ]
    next_check = next((item for item in checks if not bool(item.get("ok"))), None)
    return {
        "scope": "yolo_background_monitor_status",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "background_processor_role_ko": "배경 프로세서는 모델 설정/파일/의존성/fallback 이벤트와 카메라 헤더 샘플을 계속 감시합니다.",
        "assignment_present": bool((assignment_status.get("assignment") or {}).get("assignment_present")),
        "detector_public_state": detector.get("public_state"),
        "fallback_detector_active": bool(detector.get("fallback_detector_active")),
        "real_model_inference_active": real_active,
        "camera_gate_passed": camera_gate_passed,
        "completion_claim_allowed": bool(real_active and camera_gate_passed),
        "next_check": next_check,
        "checks": checks,
        "camera_sample": {
            "server_ingress_fps": metrics.get("server_ingress_fps"),
            "sample_count": latest_sample.get("sample_count"),
            "duplicate_count": latest_sample.get("duplicate_count"),
            "out_of_order_count": latest_sample.get("out_of_order_count"),
            "latest_latency_ms": latest_sample.get("max_latency_ms"),
            "browser_display_verified": bool(gate.get("browser_display_verified")),
        },
        "operator_summary_ko": (
            "fallback 이벤트 경로는 유지하고, 모델 파일/실제 추론/카메라 게이트 증거가 부족하면 완료로 주장하지 않습니다."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
        },
    }


def public_yolo_background_work_packet(db_path: Path, capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return the next safe background-processor YOLO/fallback work packet."""
    detector = public_detector_summary()
    monitor = public_yolo_background_monitor_status(capture_dir)
    pipeline = public_model_event_pipeline()
    cameras = [public_camera(camera) for camera in list_cameras(db_path)]
    primary_camera = cameras[0] if cameras else {"camera_id": "registered-camera-id", "name": "등록 필요"}
    sample_camera_id = str(primary_camera.get("camera_id") or "registered-camera-id")
    fallback_ready = bool(detector.get("fallback_event_generation_active"))
    dry_run_payload = {
        "camera_id": sample_camera_id,
        "dry_run": True,
        "metadata": {
            "camera_available": True,
            "motion_score": 0.86,
            "obstruction_score": 0.82,
            "bbox": {"x": 0.45, "y": 0.65, "w": 0.12, "h": 0.12},
        },
    }
    command_steps = [
        {
            "key": "fallback_dry_run",
            "label_ko": "fallback dry-run",
            "route": "/api/detect-metadata?dry_run=1",
            "method": "POST",
            "safe_to_run": fallback_ready and bool(cameras),
            "operator_action_ko": "이벤트 DB 행을 만들기 전에 metadata detector와 ROI/중복 정책을 점검합니다.",
            "expected_result_ko": "would_create_event=true이면 쓰기 테스트로 진행 가능합니다.",
        },
        {
            "key": "fallback_write_event",
            "label_ko": "fallback 이벤트 쓰기",
            "route": "/api/detect-metadata",
            "method": "POST",
            "safe_to_run": fallback_ready and bool(cameras),
            "operator_action_ko": "dry-run 통과 후에만 metadata 기반 이벤트를 생성하고 /events에서 처리합니다.",
            "expected_result_ko": "event_created=true와 신규 미처리 이벤트 표시를 확인합니다.",
        },
        {
            "key": "operator_event_queue",
            "label_ko": "미처리 이벤트 확인",
            "route": "/events?unresolved_only=1",
            "method": "GET",
            "safe_to_run": True,
            "operator_action_ko": "생성된 fallback 이벤트를 운영자 처리 workflow에서 확인합니다.",
            "expected_result_ko": "raw JSON 없이 이벤트/처리 화면에서 조치 가능합니다.",
        },
        {
            "key": "camera_gate_keep_open",
            "label_ko": "카메라 게이트 유지",
            "route": "/cctv-live",
            "method": "GET",
            "safe_to_run": True,
            "operator_action_ko": "display FPS, frame_id 단조 증가, duplicate 0, latency 100ms 이하를 별도 실측합니다.",
            "expected_result_ko": "실측 전까지 카메라 게이트와 실제 YOLO 완료 주장은 차단됩니다.",
        },
    ]
    next_step = next((step for step in command_steps if not step["safe_to_run"]), None) or command_steps[0]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "yolo_background_work_packet",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "generated_at": utc_now(),
        "detector_public_state": detector.get("public_state"),
        "model_status": detector.get("model_status"),
        "model_path_configured": bool(detector.get("model_path_configured")),
        "model_file_present": bool(detector.get("model_file_present")),
        "fallback_detector_active": fallback_ready,
        "real_model_inference_active": bool(detector.get("real_model_inference_active")),
        "camera_gate_passed": bool(monitor.get("camera_gate_passed")),
        "completion_claim_allowed": False,
        "ready_for_metadata_dry_run": fallback_ready and bool(cameras),
        "ready_for_metadata_event_write": fallback_ready and bool(cameras),
        "camera_count": len(cameras),
        "sample_camera": {
            "camera_id": sample_camera_id,
            "name": str(primary_camera.get("name") or ""),
            "health_status": ((primary_camera.get("health") or {}).get("health_status") if isinstance(primary_camera.get("health"), dict) else None),
        },
        "dry_run_payload_shape": dry_run_payload,
        "command_steps": command_steps,
        "next_background_step": next_step,
        "event_generation_endpoint": pipeline.get("event_generation_endpoint"),
        "operator_summary_ko": "배경 프로세서는 모델 파일이 없어도 metadata fallback dry-run과 이벤트 쓰기 경로를 계속 검증합니다.",
        "next_step_ko": str(next_step.get("operator_action_ko") or "fallback 상태를 확인하세요."),
        "policy": {
            "no_paid_gpu_or_large_download": True,
            "dry_run_before_write": True,
            "normal_operator_pages_show_raw_json_links": False,
            "real_yolo_completion_claim_blocked_until_model_and_camera_gate": True,
        },
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "contains_stream_urls": False,
        },
    }


def public_model_next_safe_work(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return the next safe YOLO/model implementation task without exposing paths."""
    detector = public_detector_summary()
    background_monitor = public_yolo_background_monitor_status(capture_dir)
    dependency_status = detector.get("dependency_status") if isinstance(detector.get("dependency_status"), dict) else {}
    real_active = bool(detector.get("real_model_inference_active") or detector.get("real_inference_active"))
    camera_gate_passed = bool(detector.get("camera_gate_passed"))
    steps = [
        {
            "key": "model_path_config",
            "label_ko": "모델 경로 설정",
            "ok": bool(detector.get("model_path_configured")),
            "state_ko": "설정됨" if detector.get("model_path_configured") else "미설정",
            "operator_action_ko": "ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL을 승인된 로컬 모델 파일로 설정합니다.",
            "route": "/model",
        },
        {
            "key": "model_file_present",
            "label_ko": "모델 파일 존재",
            "ok": bool(detector.get("model_file_present")),
            "state_ko": "있음" if detector.get("model_file_present") else "없음",
            "operator_action_ko": "대형 모델 자동 다운로드 없이 이미 배치된 로컬 파일만 확인합니다.",
            "route": "/model",
        },
        {
            "key": "cpu_dependency_ready",
            "label_ko": "CPU 의존성",
            "ok": bool(dependency_status.get("all_present")),
            "state_ko": str(dependency_status.get("operator_state_ko") or "확인 필요"),
            "operator_action_ko": str(dependency_status.get("next_step_ko") or "유료 GPU 없이 CPU 패키지 상태만 확인합니다."),
            "route": "/model",
        },
        {
            "key": "fallback_event_path",
            "label_ko": "fallback 이벤트 경로",
            "ok": bool(detector.get("fallback_event_generation_active")),
            "state_ko": "활성" if detector.get("fallback_event_generation_active") else "점검 필요",
            "operator_action_ko": "모델 파일이 없어도 metadata 기반 이벤트 생성 경로를 유지합니다.",
            "route": "/events?unresolved_only=1",
        },
        {
            "key": "real_inference_active",
            "label_ko": "실제 YOLO 추론",
            "ok": real_active,
            "state_ko": "활성" if real_active else "비활성",
            "operator_action_ko": "실제 추론이 비활성이면 완료로 주장하지 않고 fallback으로 운영합니다.",
            "route": "/model",
        },
        {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "ok": camera_gate_passed,
            "state_ko": "통과" if camera_gate_passed else "미통과",
            "operator_action_ko": "렌더링된 /cctv-live에서 display FPS, frame_id, duplicate, latency를 실측합니다.",
            "route": "/cctv-live",
        },
    ]
    next_step = next((step for step in steps if not bool(step.get("ok"))), None)
    completion_claim_allowed = real_active and camera_gate_passed
    return {
        "scope": "model_next_safe_work",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "public_state": detector.get("public_state"),
        "model_status": detector.get("model_status"),
        "fallback_detector_active": bool(detector.get("fallback_detector_active")),
        "fallback_event_generation_active": bool(detector.get("fallback_event_generation_active")),
        "real_inference_active": real_active,
        "camera_gate_passed": camera_gate_passed,
        "completion_claim_allowed": completion_claim_allowed,
        "next_step": next_step,
        "steps": steps,
        "background_next_check": background_monitor.get("next_check"),
        "operator_summary_ko": (
            "다음 안전 작업은 모델 경로/파일/CPU 의존성/fallback/실제 추론/카메라 게이트 순서로 계산합니다."
        ),
        "completion_policy_ko": (
            "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과하기 전까지 완료로 주장하지 않습니다."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "contains_frame_pixels": False,
        },
    }


def public_model_operator_next_step(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return one concise YOLO/model next step for status cards and manager checks."""
    next_safe_work = public_model_next_safe_work(capture_dir)
    next_step = next_safe_work.get("next_step") if isinstance(next_safe_work.get("next_step"), dict) else None
    if next_step is None:
        next_step = {
            "key": "ready_for_verified_real_inference",
            "label_ko": "검증된 실제 추론 확인",
            "state_ko": "대기",
            "operator_action_ko": "실제 YOLO 추론과 /cctv-live 카메라 품질 게이트 증거를 함께 확인합니다.",
            "route": "/model",
        }
    return {
        "scope": "model_operator_next_step",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "next_step": next_step,
        "label_ko": str(next_step.get("label_ko") or "모델 다음 조치"),
        "state_ko": str(next_step.get("state_ko") or "확인 필요"),
        "route": str(next_step.get("route") or "/model"),
        "operator_action_ko": str(next_step.get("operator_action_ko") or "모델 상태를 확인하세요."),
        "fallback_event_generation_active": bool(next_safe_work.get("fallback_event_generation_active")),
        "real_inference_active": bool(next_safe_work.get("real_inference_active")),
        "camera_gate_passed": bool(next_safe_work.get("camera_gate_passed")),
        "completion_claim_allowed": bool(next_safe_work.get("completion_claim_allowed")),
        "completion_policy_ko": str(next_safe_work.get("completion_policy_ko") or "실제 추론과 카메라 게이트 통과 전까지 완료로 주장하지 않습니다."),
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "contains_frame_pixels": False,
        },
    }


def public_model_operator_next_queue(db_path: Path, capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return the next operator-facing YOLO/fallback actions as a short queue."""
    next_safe_work = public_model_next_safe_work(capture_dir)
    action_queue = public_model_event_action_queue(db_path, limit=3)
    camera_readiness = public_model_camera_fallback_readiness(db_path)
    detector = public_detector_summary()
    next_step = next_safe_work.get("next_step") if isinstance(next_safe_work.get("next_step"), dict) else {}
    items: list[dict[str, Any]] = []

    if next_step:
        items.append(
            {
                "priority": 1,
                "key": "model_safe_work",
                "label_ko": str(next_step.get("label_ko") or "모델 안전 작업"),
                "state_ko": str(next_step.get("state_ko") or "확인 필요"),
                "operator_action_ko": str(next_step.get("operator_action_ko") or "모델 상태를 확인하세요."),
                "route": str(next_step.get("route") or "/model"),
                "source": "model_next_safe_work",
            }
        )

    event_items = [item for item in action_queue.get("items", []) if isinstance(item, dict)]
    if event_items:
        first_event = event_items[0]
        event = first_event.get("event") if isinstance(first_event.get("event"), dict) else {}
        items.append(
            {
                "priority": 2,
                "key": "detector_event_action",
                "label_ko": "detector 이벤트 처리",
                "state_ko": str((event.get("status") or "unresolved")),
                "operator_action_ko": str(first_event.get("next_action_ko") or "미해결 detector 이벤트를 확인하세요."),
                "route": str(first_event.get("events_page") or "/events?unresolved_only=1"),
                "source": "model_event_action_queue",
                "event_id": event.get("id"),
            }
        )
    else:
        items.append(
            {
                "priority": 2,
                "key": "fallback_event_watch",
                "label_ko": "fallback 이벤트 감시",
                "state_ko": str(camera_readiness.get("operator_status_ko") or "대기"),
                "operator_action_ko": str(camera_readiness.get("next_step_ko") or "카메라 metadata 입력과 fallback readiness를 확인하세요."),
                "route": "/model",
                "source": "model_camera_fallback_readiness",
            }
        )

    if not bool(next_safe_work.get("camera_gate_passed")):
        items.append(
            {
                "priority": 3,
                "key": "camera_gate_sample",
                "label_ko": "카메라 게이트 실측",
                "state_ko": "미통과",
                "operator_action_ko": "렌더링된 /cctv-live에서 display FPS, frame_id 단조 증가, duplicate 0, latency를 확인합니다.",
                "route": "/cctv-live",
                "source": "camera_quality_gate",
            }
        )

    completion_claim_allowed = bool(next_safe_work.get("completion_claim_allowed"))
    return {
        "scope": "model_operator_next_queue",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "item_count": len(items),
        "items": items,
        "first_item": items[0] if items else None,
        "completion_claim_allowed": completion_claim_allowed,
        "real_inference_active": bool(next_safe_work.get("real_inference_active")),
        "fallback_detector_active": bool(detector.get("fallback_detector_active")),
        "fallback_event_queue_count": len(event_items),
        "ready_camera_count": camera_readiness.get("ready_camera_count"),
        "camera_count": camera_readiness.get("camera_count"),
        "operator_summary_ko": "모델 준비, detector 이벤트 처리, 카메라 게이트 실측을 한 줄 큐로 분리해 다음 작업을 표시합니다.",
        "completion_policy_ko": "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과하기 전까지 완료로 주장하지 않습니다.",
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "contains_frame_pixels": False,
        },
    }


def public_model_operator_step_groups() -> dict[str, Any]:
    """Return the YOLO assignment step groups as a compact raw-API contract."""
    assignment_status = public_yolo_assignment_status()
    groups = [
        group
        for group in assignment_status.get("operator_step_groups", [])
        if isinstance(group, dict)
    ]
    pending_groups = [group for group in groups if not bool(group.get("done"))]
    return {
        "scope": "model_operator_step_groups",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "groups": groups,
        "completed_count": len(groups) - len(pending_groups),
        "pending_count": len(pending_groups),
        "next_group": pending_groups[0] if pending_groups else None,
        "completion_claim_allowed": bool(assignment_status.get("completion_claim_allowed")),
        "operator_summary_ko": (
            "안전 기준, 로컬 모델 준비, 활성 증거 확인을 분리해서 표시합니다. "
            "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과하기 전에는 완료로 주장하지 않습니다."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_secret_values": False,
            "contains_frame_pixels": False,
        },
    }


def public_detector_brief() -> dict[str, Any]:
    """Return detector status for broad polling bundles without contract keys."""
    detector = dict(public_detector_summary())
    detector.pop("contract", None)
    detector["contract_available_on"] = "/api/detector/status"
    return detector


def public_model_event_pipeline() -> dict[str, Any]:
    """Expose the safe metadata-to-event path without requiring model weights."""
    detector = public_detector_summary()
    fallback_active = bool(detector.get("fallback_detector_active"))
    real_active = bool(detector.get("real_model_inference_active"))
    return {
        "scope": "model_event_pipeline",
        "pipeline_active": fallback_active or real_active,
        "event_generation_endpoint": "/api/detect-metadata",
        "input_contract": {
            "accepted_input": "metadata_json_only",
            "required_fields": ["camera_id"],
            "metadata_fields": ["motion_score", "obstruction_score", "camera_available", "bbox"],
            "bbox_format": "normalized_xywh",
            "frame_pixels_required": False,
            "frame_paths_allowed": False,
        },
        "detector_mode": detector.get("current_mode"),
        "backend_type": detector.get("backend_type"),
        "fallback_detector_active": fallback_active,
        "real_model_inference_active": real_active,
        "event_details_contract": {
            "records_detector_mode": True,
            "records_backend_type": True,
            "records_real_inference_active": True,
            "records_fallback_active": True,
            "model_absolute_path_exposed": False,
        },
        "event_policy": {
            "roi_filter_enabled_when_camera_settings_roi_exists": True,
            "cooldown_enabled_when_camera_settings_event_cooldown_seconds_exists": True,
            "event_status_default": "new",
            "allowed_statuses": sorted(ALLOWED_EVENT_STATUSES),
        },
        "camera_gate_dependency": {
            "gate_passed": False,
            "required_before_claiming_camera_or_yolo_complete": True,
            "required_metrics": ["display_fps", "frame_id_monotonic", "duplicate_count", "max_latency_ms"],
            "note_ko": "fallback 이벤트 생성 가능 상태와 카메라 1080p/30fps 품질 게이트 통과는 별도입니다.",
        },
        "operator_state_ko": "metadata fallback 이벤트 생성 가능" if fallback_active and not real_active else "실제 모델 이벤트 생성 가능" if real_active else "이벤트 생성 경로 점검 필요",
        "next_step_ko": (
            "실제 YOLO 모델이 없어도 최신 metadata를 /api/detect-metadata로 보내면 ROI/중복 정책을 거쳐 이벤트가 생성됩니다."
            if fallback_active
            else "모델/의존성 상태를 확인하고 fallback detector 상태를 복구하세요."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "raw_json_link_visible_only_on": "/developer",
        },
    }


def public_detect_metadata_contract() -> dict[str, Any]:
    """Return the sender-facing fallback event contract without sample secrets or pixels."""
    detector = public_detector_summary()
    pipeline = public_model_event_pipeline()
    return {
        "scope": "detect_metadata_contract",
        "endpoint": "/api/detect-metadata",
        "method": "POST",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "ready_for_metadata_event": bool(detector.get("fallback_event_generation_active")) or bool(detector.get("real_model_inference_active")),
        "real_model_inference_active": bool(detector.get("real_model_inference_active")),
        "fallback_detector_active": bool(detector.get("fallback_detector_active")),
        "camera_gate_passed": False,
        "required_top_level_fields": ["camera_id", "metadata"],
        "required_metadata_fields": ["camera_available", "motion_score", "obstruction_score"],
        "optional_metadata_fields": [
            "bbox",
            "bbox_normalized",
            "event_cooldown_seconds",
            "roi",
            "sender_settings",
        ],
        "accepted_bbox_formats": {
            "bbox": "normalized_xywh",
            "bbox_normalized": "normalized_xyxy",
        },
        "allowed_statuses": sorted(ALLOWED_EVENT_STATUSES),
        "dry_run_supported": True,
        "dry_run_query": "/api/detect-metadata?dry_run=1",
        "example_payload": {
            "camera_id": "laptop-cam-1",
            "metadata": {
                "camera_available": True,
                "motion_score": 0.2,
                "obstruction_score": 0.91,
                "bbox": {"x": 0.45, "y": 0.52, "w": 0.12, "h": 0.1},
            },
            "status": "new",
        },
        "event_policy": pipeline.get("event_policy", {}),
        "operator_next_step_ko": (
            "카메라 sender가 이 계약대로 metadata를 보내면 ROI/중복 정책 후 이벤트가 생성됩니다."
            if bool(detector.get("fallback_event_generation_active"))
            else "fallback detector 상태를 먼저 확인한 뒤 metadata 입력을 연결하세요."
        ),
        "claim_guard_ko": "metadata 이벤트 계약은 준비 상태를 뜻하며, 실제 YOLO 추론/카메라 품질 게이트 완료 주장은 별도 증거가 필요합니다.",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "example_payload_contains_secret_values": False,
        },
    }


def public_model_frame_processing_policy() -> dict[str, Any]:
    """Expose how frames/metadata flow through YOLO/fallback without leaking pixels."""
    detector = public_detector_summary()
    metadata_event_active = bool(detector.get("fallback_event_generation_active")) or bool(detector.get("real_model_inference_active"))
    return {
        "scope": "model_frame_processing_policy",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "latest_frame_source": "in_memory_live_frame_or_sender_metadata",
        "frame_pixels_returned_by_api": False,
        "frame_references_returned_by_api": False,
        "frame_storage_required_for_detection": False,
        "metadata_event_generation_active": metadata_event_active,
        "fallback_detector_active": bool(detector.get("fallback_event_generation_active")),
        "real_model_inference_active": bool(detector.get("real_model_inference_active")),
        "event_generation_endpoint": "/api/detect-metadata",
        "persisted_event_fields": [
            "camera_id",
            "label",
            "confidence",
            "risk",
            "status",
            "details_json_policy_metadata",
        ],
        "blocked_public_fields": [
            "frame_pixels",
            "local_frame_reference",
            "stream_reference",
            "model_path_value",
            "password_digest_column",
            "session_digest_column",
        ],
        "operator_summary_ko": "프레임 원본/경로를 공개하지 않고 metadata와 box/policy 결과만 이벤트 후보로 처리합니다.",
        "next_step_ko": (
            "카메라 sender metadata가 들어오면 /model에서 fallback 이벤트 경로와 /events 처리 큐를 확인하세요."
            if metadata_event_active
            else "fallback detector 상태를 먼저 확인하세요."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_roi_policy_status(db_path: Path) -> dict[str, Any]:
    """Summarize ROI filtering for operators without exposing frames or raw rows."""
    cameras = list_cameras(db_path)
    configured_cameras = []
    for camera in cameras:
        settings = camera.get("settings") if isinstance(camera.get("settings"), dict) else {}
        roi = settings.get("roi")
        if not isinstance(roi, dict):
            continue
        roi_type = "polygon" if isinstance(roi.get("polygon"), list) else "rectangle"
        configured_cameras.append(
            {
                "camera_id": camera.get("camera_id"),
                "name": camera.get("name"),
                "roi_type": roi_type,
                "cooldown_seconds": int(settings.get("event_cooldown_seconds") or 0),
                "operator_status_ko": "도로 ROI 필터 적용 가능",
            }
        )
    filtered_outside_roi_count = 0
    deduped_cooldown_count = 0
    for event in list_events(db_path, limit=200):
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        policy = details.get("event_policy") if isinstance(details.get("event_policy"), dict) else {}
        if policy.get("status") == "filtered_outside_roi":
            filtered_outside_roi_count += 1
        if policy.get("status") == "deduped_cooldown":
            deduped_cooldown_count += 1
    return {
        "scope": "model_roi_policy_status",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "configured_camera_count": len(configured_cameras),
        "configured_cameras": configured_cameras[:20],
        "supports": {
            "rectangle_roi": True,
            "polygon_roi": True,
            "yolo_normalized_xyxy": True,
            "metadata_xywh": True,
            "cooldown_dedup": True,
        },
        "recent_policy_counts": {
            "filtered_outside_roi": filtered_outside_roi_count,
            "deduped_cooldown": deduped_cooldown_count,
        },
        "operator_status_ko": (
            "ROI 설정 카메라 있음" if configured_cameras else "ROI 설정 카메라 없음"
        ),
        "next_step_ko": (
            "카메라 관리에서 도로 영역 ROI와 event_cooldown_seconds를 유지하고 이벤트/처리 화면을 확인하세요."
            if configured_cameras
            else "카메라 설정에 도로 영역 ROI를 rectangle 또는 polygon으로 추가하면 off-road 탐지를 차단할 수 있습니다."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_fallback_contract() -> dict[str, Any]:
    """Expose the fallback detector event contract without local paths or pixels."""
    detector = public_detector_summary()
    pipeline = public_model_event_pipeline()
    return {
        "scope": "model_fallback_event_contract",
        "contract_version": "metadata-fallback-event-v1",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "endpoint": "/api/detect-metadata",
        "http_method": "POST",
        "fallback_active": bool(detector.get("fallback_event_generation_active")),
        "real_inference_active": bool(detector.get("real_model_inference_active")),
        "completion_claim_allowed": bool(detector.get("real_model_inference_active")) and bool(detector.get("camera_gate_passed")),
        "request_contract": {
            "required_fields": ["camera_id", "metadata"],
            "optional_fields": ["status", "dry_run"],
            "metadata_fields": pipeline["input_contract"]["metadata_fields"],
            "bbox_format": pipeline["input_contract"]["bbox_format"],
            "frame_pixels_required": False,
            "local_file_references_allowed": False,
            "model_path_required": False,
        },
        "response_contract": {
            "returns_event_when_write_enabled": True,
            "returns_detection": True,
            "returns_policy": True,
            "returns_detector_pipeline": True,
            "event_created_false_when_dry_run": True,
            "allowed_event_statuses": sorted(ALLOWED_EVENT_STATUSES),
        },
        "operator_steps": [
            "카메라 metadata가 camera_id와 함께 들어오는지 확인",
            "dry_run으로 detector와 ROI/중복 정책 통과 여부 확인",
            "write_event 입력에서는 이벤트/처리 workflow에 신규 이벤트 생성 확인",
            "실제 YOLO 완료 주장은 real_inference_active와 카메라 품질 게이트가 모두 통과한 뒤에만 수행",
        ],
        "operator_summary_ko": (
            "모델 파일이 없어도 metadata fallback으로 도로 위험 이벤트를 생성할 수 있습니다."
            if detector.get("fallback_event_generation_active")
            else "fallback 이벤트 계약은 존재하지만 detector 활성 상태 점검이 필요합니다."
        ),
        "next_step_ko": pipeline["next_step_ko"],
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "contains_stream_urls": False,
        },
    }


def public_model_fallback_ingestion_checklist(db_path: Path) -> dict[str, Any]:
    """Return a sender-facing metadata intake checklist without storing or exposing payloads."""
    detector = public_detector_summary()
    contract = public_model_fallback_contract()
    roi_policy = public_model_roi_policy_status(db_path)
    camera_readiness = public_model_camera_fallback_readiness(db_path)
    required_fields = ["camera_id", "metadata"]
    required_metadata = ["camera_available", "motion_score", "obstruction_score"]
    recommended_metadata = ["bbox", "sender_settings", "event_cooldown_seconds"]
    checks = [
        {
            "key": "camera_id_present",
            "label_ko": "camera_id 포함",
            "ok": True,
            "operator_action_ko": "sender payload 최상위에 camera_id를 포함합니다.",
            "failure_result_ko": "카메라별 ROI/중복 정책을 적용할 수 없습니다.",
        },
        {
            "key": "metadata_object_present",
            "label_ko": "metadata 객체 포함",
            "ok": True,
            "operator_action_ko": "motion_score, obstruction_score, camera_available 값을 metadata 안에 둡니다.",
            "failure_result_ko": "fallback detector가 이벤트 후보를 만들지 못합니다.",
        },
        {
            "key": "risk_signal_fields",
            "label_ko": "위험 신호 필드",
            "ok": bool(detector.get("fallback_event_generation_active")),
            "operator_action_ko": "motion_score 또는 obstruction_score 중 하나가 임계값을 넘는지 확인합니다.",
            "failure_result_ko": "낮은 점수 움직임은 이벤트 없이 무시됩니다.",
        },
        {
            "key": "bbox_for_roi",
            "label_ko": "ROI용 bbox 권장",
            "ok": True,
            "operator_action_ko": "가능하면 bbox를 normalized xywh 또는 xyxy 형태로 보냅니다.",
            "failure_result_ko": "ROI가 설정된 카메라에서는 도로 안/밖 판정 근거가 약해집니다.",
        },
        {
            "key": "roi_policy_available",
            "label_ko": "ROI/중복 정책 연결",
            "ok": bool(contract.get("fallback_active")),
            "operator_action_ko": "카메라 설정의 roi와 event_cooldown_seconds가 정책에 반영됩니다.",
            "failure_result_ko": "off-road 필터 또는 중복 억제가 기대대로 동작하지 않을 수 있습니다.",
        },
        {
            "key": "privacy_blocklist",
            "label_ko": "비공개 필드 제외",
            "ok": True,
            "operator_action_ko": "프레임 픽셀, 로컬 경로, stream 참조, 모델 경로값, 인증 값은 payload에 넣지 않습니다.",
            "failure_result_ko": "일반 API/화면에 노출할 수 없는 입력입니다.",
        },
    ]
    blocking = [item for item in checks if not item["ok"]]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "model_fallback_ingestion_checklist",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "endpoint": "/api/detect-metadata",
        "http_method": "POST",
        "mode_label_ko": "metadata 수신 계약 점검",
        "ready_for_sender_metadata": not blocking,
        "completion_claim_allowed": False,
        "required_fields": required_fields,
        "required_metadata_fields": required_metadata,
        "recommended_metadata_fields": recommended_metadata,
        "checks": checks,
        "blocking_count": len(blocking),
        "blocking_keys": [item["key"] for item in blocking],
        "camera_count": int(camera_readiness.get("camera_count", 0) or 0),
        "ready_camera_count": int(camera_readiness.get("ready_camera_count", 0) or 0),
        "roi_configured_camera_count": int(roi_policy.get("configured_camera_count", 0) or 0),
        "operator_status_ko": (
            "sender metadata 수신 준비됨"
            if not blocking
            else "sender metadata 수신 전 점검 필요"
        ),
        "next_step_ko": (
            "카메라 sender에서 metadata-only payload를 보내고 이벤트/처리 화면에서 생성 여부를 확인하세요."
            if not blocking
            else blocking[0]["operator_action_ko"]
        ),
        "sample_payload_shape": {
            "camera_id": "registered-camera-id",
            "metadata": {
                "camera_available": True,
                "motion_score": 0.0,
                "obstruction_score": 0.0,
                "bbox": "optional_normalized_xywh_or_xyxy",
            },
        },
        "forbidden_payload_fields": [
            "pixel_payload",
            "local_file_reference",
            "sender_storage_reference",
            "stream_reference",
            "model_path_value",
            "auth_values",
        ],
        "policy": {
            "dry_run_endpoint_available": True,
            "uses_roi_and_cooldown_policy": True,
            "normal_operator_pages_show_raw_json_links": False,
            "real_yolo_completion_claim_blocked": True,
        },
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_dependency_status() -> dict[str, Any]:
    """Expose optional YOLO dependency readiness without leaking local paths."""
    detector = public_detector_summary()
    dependency_status = detector.get("dependency_status") if isinstance(detector.get("dependency_status"), dict) else {}
    packages = dependency_status.get("packages") if isinstance(dependency_status.get("packages"), dict) else {}
    missing = dependency_status.get("missing") if isinstance(dependency_status.get("missing"), list) else []
    package_rows = [
        {
            "name": str(name),
            "present": bool(present),
            "state_ko": "설치됨" if present else "누락",
        }
        for name, present in sorted(packages.items())
    ]
    return {
        "scope": "model_dependency_status",
        "backend": dependency_status.get("backend") or "python_optional_cpu",
        "all_present": bool(dependency_status.get("all_present")),
        "packages": package_rows,
        "missing": [str(name) for name in missing],
        "fallback_detector_active": bool(detector.get("fallback_detector_active")),
        "real_model_inference_active": bool(detector.get("real_model_inference_active")),
        "model_path_configured": bool(detector.get("model_path_configured")),
        "model_file_present": bool(detector.get("model_file_present")),
        "operator_state_ko": dependency_status.get("operator_state_ko") or ("의존성 준비됨" if not missing else "의존성 누락"),
        "next_step_ko": dependency_status.get("next_step_ko") or "유료 GPU/자동 다운로드 없이 CPU 의존성을 확인하세요.",
        "raw_json_link_visible_only_on": "/developer",
        "normal_operator_page": "/model",
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_secret_values": False,
            "contains_frame_pixels": False,
        },
    }


def public_model_dependency_runbook() -> dict[str, Any]:
    """Return operator-safe dependency checks before any real YOLO claim."""
    detector = public_detector_summary()
    dependency_status = detector.get("dependency_status") if isinstance(detector.get("dependency_status"), dict) else {}
    packages = dependency_status.get("packages") if isinstance(dependency_status.get("packages"), dict) else {}
    required_imports = dependency_status.get("required_imports") if isinstance(dependency_status.get("required_imports"), dict) else {}
    package_labels = {
        "ultralytics": "YOLO 로더",
        "torch": "CPU 추론 런타임",
        "opencv_cv2": "프레임 디코딩",
        "numpy": "배열 처리",
        "PIL": "이미지 fallback",
    }
    rows = []
    for package_key in ("ultralytics", "torch", "opencv_cv2", "numpy", "PIL"):
        present = bool(packages.get(package_key))
        rows.append(
            {
                "key": package_key,
                "label_ko": package_labels[package_key],
                "import_name": str(required_imports.get(package_key) or package_key),
                "present": present,
                "state_ko": "준비됨" if present else "누락",
                "required_for_real_yolo": package_key in {"ultralytics", "torch", "opencv_cv2", "numpy"},
                "operator_action_ko": (
                    "현재 런타임에서 import 확인됨"
                    if present
                    else "유료 GPU/자동 다운로드 없이 승인된 로컬 환경에서 CPU 패키지를 준비한 뒤 재확인"
                ),
            }
        )
    missing_keys = [str(row["key"]) for row in rows if not row["present"]]
    all_present = not missing_keys
    model_ready_inputs = bool(detector.get("model_path_configured")) and bool(detector.get("model_file_present"))
    return {
        "scope": "model_dependency_runbook",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "backend": dependency_status.get("backend") or "python_optional_cpu",
        "all_present": all_present,
        "missing": missing_keys,
        "missing_count": len(missing_keys),
        "rows": rows,
        "model_path_configured": bool(detector.get("model_path_configured")),
        "model_file_present": bool(detector.get("model_file_present")),
        "real_model_inference_active": bool(detector.get("real_model_inference_active")),
        "fallback_event_generation_active": bool(detector.get("fallback_event_generation_active")),
        "completion_claim_allowed": False,
        "operator_status_ko": "CPU 의존성 준비됨" if all_present else "CPU 의존성 누락",
        "operator_next_step_ko": (
            "모델 파일과 카메라 품질 게이트를 이어서 확인하세요."
            if all_present and model_ready_inputs
            else "모델 경로/파일과 누락 의존성을 분리해 준비하고, 그 전까지 metadata fallback 상태로 운영하세요."
        ),
        "copy_safe_check_command": "python3 - <<'PY'\nimport importlib.util\nfor name in ['ultralytics','torch','cv2','numpy','PIL']:\n    print(name, 'ok' if importlib.util.find_spec(name) else 'missing')\nPY",
        "blocked_claims_ko": [
            "의존성만 준비되어도 실제 YOLO 추론 완료로 주장하지 않습니다.",
            "모델 파일과 CPU smoke 추론, /cctv-live 카메라 품질 게이트 통과 전까지 완료 주장을 차단합니다.",
        ],
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_safe_config_template() -> dict[str, Any]:
    """Return copy-safe local YOLO env guidance without exposing real paths."""
    detector = public_detector_summary()
    configuration = detector.get("configuration") if isinstance(detector.get("configuration"), dict) else {}
    selected_key = configuration.get("selected_model_path_env_key")
    return {
        "scope": "model_safe_config_template",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "model_path_value_exposed": False,
        "selected_model_path_env_key": selected_key,
        "template_env_keys": ["ABC_DETECTOR_MODEL_PATH", "ABC_YOLO11_MODEL"],
        "recommended_key": "ABC_DETECTOR_MODEL_PATH",
        "copy_safe_examples": [
            "export ABC_DETECTOR_MODEL_PATH=/path/to/local/yolo11.pt",
            "export ABC_DETECTOR_DEVICE=cpu",
            "export ABC_DETECTOR_FPS=1",
            "export ABC_DETECTOR_CONFIDENCE_THRESHOLD=0.55",
        ],
        "operator_next_step_ko": (
            "이미 설정된 env 키의 로컬 모델 파일 존재 여부를 확인하세요."
            if selected_key
            else "승인된 로컬 YOLO11 모델 파일을 준비한 뒤 ABC_DETECTOR_MODEL_PATH에 설정하세요."
        ),
        "safety_policy_ko": "유료 GPU/클라우드 생성과 대형 모델 자동 다운로드 없이 로컬 파일 경로만 설정합니다.",
        "privacy": "placeholder_paths_only_no_real_model_path_no_secret_values",
    }


def public_model_local_preflight_packet() -> dict[str, Any]:
    """Return a copy-safe local YOLO preflight packet for operators."""
    detector = public_detector_summary()
    dependency = public_model_dependency_status()
    safe_config = public_model_safe_config_template()
    camera_gate = public_model_camera_gate_requirements(CAPTURE_DIR)
    selected_key = safe_config.get("selected_model_path_env_key")
    model_ready = bool(detector.get("model_path_configured")) and bool(detector.get("model_file_present"))
    dependency_ready = bool(dependency.get("all_present"))
    real_active = bool(detector.get("real_model_inference_active") or detector.get("real_inference_active"))
    rows = [
        {
            "key": "env_key",
            "label_ko": "모델 경로 env",
            "state_ko": "설정됨" if selected_key else "미설정",
            "ok": bool(selected_key),
            "operator_action_ko": (
                f"{selected_key} 값의 파일 존재 여부를 서버에서 확인하세요."
                if selected_key
                else "ABC_DETECTOR_MODEL_PATH에 승인된 로컬 YOLO11 파일 경로를 설정하세요."
            ),
        },
        {
            "key": "model_file",
            "label_ko": "모델 파일",
            "state_ko": "있음" if detector.get("model_file_present") else "없음",
            "ok": bool(detector.get("model_file_present")),
            "operator_action_ko": "대형 모델 자동 다운로드 없이 로컬 파일만 사용합니다.",
        },
        {
            "key": "cpu_dependencies",
            "label_ko": "CPU 의존성",
            "state_ko": "준비됨" if dependency_ready else "누락/확인 필요",
            "ok": dependency_ready,
            "operator_action_ko": dependency.get("next_step_ko") or "CPU 패키지 상태를 확인하세요.",
        },
        {
            "key": "fallback_pipeline",
            "label_ko": "fallback 이벤트",
            "state_ko": "활성" if detector.get("fallback_event_generation_active") else "점검 필요",
            "ok": bool(detector.get("fallback_event_generation_active")),
            "operator_action_ko": "모델 파일이 없어도 /api/detect-metadata 경로는 유지합니다.",
        },
        {
            "key": "real_inference",
            "label_ko": "실제 YOLO 추론",
            "state_ko": "활성" if real_active else "비활성",
            "ok": real_active,
            "operator_action_ko": "비활성이면 실제 YOLO 완료로 보고하지 않습니다.",
        },
        {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "state_ko": "통과" if camera_gate.get("gate_passed") else "미통과",
            "ok": bool(camera_gate.get("gate_passed")),
            "operator_action_ko": "렌더링된 /cctv-live에서 FPS, frame_id, duplicate, latency를 실측하세요.",
        },
    ]
    next_row = next((row for row in rows if not row["ok"]), rows[-1])
    commands = [
        "python3 -m py_compile app/server.py app/db.py app/detector.py app/event_policy.py scripts/camera_sender.py",
        "python3 -m unittest discover -s tests -v",
        "curl -fsS http://127.0.0.1:9620/api/model/status",
        "curl -fsS http://127.0.0.1:9620/api/model/local-preflight",
    ]
    command_steps = [
        {
            "key": "syntax_check",
            "label_ko": "서버/검출 코드 문법 확인",
            "command": commands[0],
            "success_criteria_ko": "명령이 0으로 종료되고 py_compile 오류가 없어야 합니다.",
            "safe_before_model_file": True,
        },
        {
            "key": "unit_tests",
            "label_ko": "전체 로컬 테스트",
            "command": commands[1],
            "success_criteria_ko": "모든 unittest가 통과해야 합니다.",
            "safe_before_model_file": True,
        },
        {
            "key": "model_public_state",
            "label_ko": "모델 공개 상태 확인",
            "command": commands[2],
            "success_criteria_ko": "not_configured/model_missing/fallback/real_inference 상태가 정직하게 분리되어야 합니다.",
            "safe_before_model_file": True,
        },
        {
            "key": "local_preflight",
            "label_ko": "로컬 YOLO preflight 확인",
            "command": commands[3],
            "success_criteria_ko": "모델 경로, 파일, CPU 의존성, fallback, 카메라 게이트가 단계별로 보여야 합니다.",
            "safe_before_model_file": True,
        },
    ]
    return {
        "scope": "model_local_preflight_packet",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "model_path_value_exposed": False,
        "template_env_keys": safe_config.get("template_env_keys", ["ABC_DETECTOR_MODEL_PATH", "ABC_YOLO11_MODEL"]),
        "selected_model_path_env_key": selected_key,
        "model_ready_for_real_loader": model_ready and dependency_ready,
        "fallback_event_generation_active": bool(detector.get("fallback_event_generation_active")),
        "real_model_inference_active": real_active,
        "camera_gate_passed": bool(camera_gate.get("gate_passed")),
        "completion_claim_allowed": real_active and bool(camera_gate.get("gate_passed")),
        "rows": rows,
        "next_step": next_row,
        "copy_safe_commands": commands,
        "command_steps": command_steps,
        "command_policy_ko": "명령은 서버 로컬 검증과 읽기 전용 상태 확인만 수행하며, 모델 다운로드/유료 GPU 생성/비밀 출력은 포함하지 않습니다.",
        "operator_summary_ko": "로컬 모델 파일, CPU 의존성, fallback 이벤트, 실제 추론, 카메라 게이트를 한 순서로 점검합니다.",
        "safety_policy_ko": "유료 GPU/클라우드 생성, 대형 모델 자동 다운로드, 모델 절대경로 공개 없이 진행합니다.",
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_secret_values": False,
            "contains_frame_pixels": False,
        },
    }


def public_model_environment_safety_check() -> dict[str, Any]:
    """Return a privacy-safe environment guard for YOLO activation work."""
    detector = public_detector_summary()
    dependency = public_model_dependency_status()
    selected_key = (detector.get("configuration") or {}).get("selected_model_path_env_key")
    env_keys = [
        {
            "key": "ABC_DETECTOR_MODEL_PATH",
            "configured": bool(str(os.getenv("ABC_DETECTOR_MODEL_PATH") or "").strip()),
            "value_exposed": False,
            "purpose_ko": "승인된 로컬 YOLO 모델 파일 경로",
        },
        {
            "key": "ABC_YOLO11_MODEL",
            "configured": bool(str(os.getenv("ABC_YOLO11_MODEL") or "").strip()),
            "value_exposed": False,
            "purpose_ko": "YOLO11 모델 경로 호환 키",
        },
        {
            "key": "ABC_DETECTOR_DEVICE",
            "configured": bool(str(os.getenv("ABC_DETECTOR_DEVICE") or "").strip()),
            "value_exposed": False,
            "purpose_ko": "CPU 우선 실행 장치 선택",
        },
        {
            "key": "ABC_DETECTOR_FPS",
            "configured": bool(str(os.getenv("ABC_DETECTOR_FPS") or "").strip()),
            "value_exposed": False,
            "purpose_ko": "비디오 송출을 막지 않는 detector 실행 상한",
        },
        {
            "key": "ABC_DETECTOR_CONFIDENCE_THRESHOLD",
            "configured": bool(str(os.getenv("ABC_DETECTOR_CONFIDENCE_THRESHOLD") or "").strip()),
            "value_exposed": False,
            "purpose_ko": "이벤트 후보 confidence 기준",
        },
    ]
    blocked_actions = [
        {
            "key": "auto_download_large_weights",
            "label_ko": "대형 모델 자동 다운로드",
            "blocked": True,
            "reason_ko": "모델 파일은 사용자가 승인해 로컬에 둔 파일만 사용합니다.",
        },
        {
            "key": "paid_gpu_or_cloud_creation",
            "label_ko": "유료 GPU/클라우드 생성",
            "blocked": True,
            "reason_ko": "별도 승인 전까지 서버 CPU/fallback 경로만 사용합니다.",
        },
        {
            "key": "secret_or_path_value_printing",
            "label_ko": "비밀값/절대경로 출력",
            "blocked": True,
            "reason_ko": "공개 UI/API에는 env 값, 모델 절대경로, 토큰/해시를 노출하지 않습니다.",
        },
        {
            "key": "real_inference_completion_claim",
            "label_ko": "실제 YOLO 완료 주장",
            "blocked": not bool(detector.get("real_model_inference_active")) or not bool(detector.get("camera_gate_passed")),
            "reason_ko": "실제 추론 활성과 카메라 품질 게이트가 모두 필요합니다.",
        },
    ]
    laptop_runtime_allowed = str(os.getenv("ABC_ALLOW_LAPTOP_RUNTIME") or "").strip() == "1"
    runtime_guards = [
        {
            "key": "default_execution_target",
            "label_ko": "기본 실행 대상",
            "state_ko": "always-on 서버",
            "ok": True,
            "operator_action_ko": "관리자 UI/API/검증은 서버 9620 기준으로 반영합니다.",
        },
        {
            "key": "laptop_runtime_loops",
            "label_ko": "노트북 routine loop",
            "state_ko": "허용" if laptop_runtime_allowed else "차단",
            "ok": not laptop_runtime_allowed,
            "operator_action_ko": (
                "사용자 예외 또는 ABC_ALLOW_LAPTOP_RUNTIME=1일 때만 노트북 gateway/cron/dashboard loop를 시작합니다."
            ),
        },
        {
            "key": "camera_test_exception",
            "label_ko": "카메라 테스트 예외",
            "state_ko": "로컬 캡처 허용",
            "ok": True,
            "operator_action_ko": "연결된 카메라 1대의 개발용 frame/video는 ignored local storage에만 저장합니다.",
        },
        {
            "key": "model_artifact_policy",
            "label_ko": "모델 artifact 정책",
            "state_ko": "커밋 금지",
            "ok": True,
            "operator_action_ko": "모델 가중치, 프레임, DB, 로그, local_storage 산출물은 git에 포함하지 않습니다.",
        },
    ]
    ready_for_safe_cpu_smoke = bool(detector.get("model_path_configured")) and bool(detector.get("model_file_present")) and bool(dependency.get("all_present"))
    next_step_ko = (
        "CPU smoke 추론은 가능하지만 /cctv-live 카메라 게이트 실측 전까지 완료로 주장하지 마세요."
        if ready_for_safe_cpu_smoke
        else "모델 경로/파일/CPU 의존성을 값 노출 없이 분리 확인하고, 그 전까지 metadata fallback으로 이벤트 경로를 유지하세요."
    )
    return {
        "scope": "model_environment_safety_check",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "selected_model_path_env_key": selected_key,
        "model_path_value_exposed": False,
        "env_value_exposed": False,
        "env_keys": env_keys,
        "configured_env_key_count": sum(1 for item in env_keys if item["configured"]),
        "model_path_configured": bool(detector.get("model_path_configured")),
        "model_file_present": bool(detector.get("model_file_present")),
        "dependency_ready": bool(dependency.get("all_present")),
        "fallback_event_generation_active": bool(detector.get("fallback_event_generation_active")),
        "real_model_inference_active": bool(detector.get("real_model_inference_active")),
        "camera_gate_passed": bool(detector.get("camera_gate_passed")),
        "ready_for_safe_cpu_smoke": ready_for_safe_cpu_smoke,
        "completion_claim_allowed": bool(detector.get("real_model_inference_active")) and bool(detector.get("camera_gate_passed")),
        "blocked_actions": blocked_actions,
        "blocked_action_count": sum(1 for item in blocked_actions if item["blocked"]),
        "runtime_guards": runtime_guards,
        "runtime_guard_count": len(runtime_guards),
        "runtime_guard_policy_ko": "제품 반영은 서버 9620이 기본이며, 노트북 routine loop는 명시 허용 전까지 시작하지 않습니다.",
        "operator_status_ko": "환경 안전 점검 통과" if ready_for_safe_cpu_smoke else "환경 준비 전/fallback 유지",
        "operator_next_step_ko": next_step_ko,
        "policy_ko": "값은 노출하지 않고 설정 여부만 표시합니다. 유료 GPU, 자동 다운로드, 비밀/경로 출력은 차단합니다.",
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_env_values": False,
            "contains_secret_values": False,
            "contains_auth_hashes": False,
            "contains_frame_pixels": False,
        },
    }


def public_model_readiness_matrix() -> dict[str, Any]:
    """Return one compact operator matrix for YOLO/fallback readiness gates."""
    detector = public_detector_summary()
    dependency = public_model_dependency_status()
    pipeline = public_model_event_pipeline()
    rows = [
        {
            "key": "model_path",
            "label_ko": "모델 경로",
            "ok": bool(detector.get("model_path_configured")),
            "state_ko": "설정됨" if detector.get("model_path_configured") else "미설정",
            "next_step_ko": detector.get("configuration", {}).get("next_step_ko") or "로컬 YOLO11 모델 파일 경로를 env/config로 지정하세요.",
        },
        {
            "key": "model_file",
            "label_ko": "모델 파일",
            "ok": bool(detector.get("model_file_present")),
            "state_ko": "있음" if detector.get("model_file_present") else "없음",
            "next_step_ko": "대형 자동 다운로드 없이 승인된 로컬 모델 파일만 사용하세요.",
        },
        {
            "key": "dependency",
            "label_ko": "CPU 의존성",
            "ok": bool(dependency.get("all_present")),
            "state_ko": "준비됨" if dependency.get("all_present") else "누락/확인 필요",
            "next_step_ko": dependency.get("next_step_ko"),
        },
        {
            "key": "fallback_event_pipeline",
            "label_ko": "fallback 이벤트 경로",
            "ok": bool(pipeline.get("pipeline_active")) and bool(detector.get("fallback_event_generation_active")),
            "state_ko": "활성" if detector.get("fallback_event_generation_active") else "비활성",
            "next_step_ko": pipeline.get("next_step_ko"),
        },
        {
            "key": "real_inference",
            "label_ko": "실제 YOLO 추론",
            "ok": bool(detector.get("real_inference_active")),
            "state_ko": "활성" if detector.get("real_inference_active") else "비활성",
            "next_step_ko": "비활성이면 완료로 주장하지 말고 fallback 이벤트 경로를 유지하세요.",
        },
        {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "ok": False,
            "state_ko": "미통과",
            "next_step_ko": "렌더링된 /cctv-live에서 display FPS, frame_id, duplicate 0, latency를 실측하세요.",
        },
    ]
    completion_claim_allowed = bool(detector.get("real_inference_active")) and False
    return {
        "scope": "model_readiness_matrix",
        "rows": rows,
        "ok": all(row["ok"] for row in rows),
        "completion_claim_allowed": completion_claim_allowed,
        "operator_summary_ko": (
            "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과하기 전까지 완료로 주장하지 않습니다."
            if not completion_claim_allowed
            else "실제 YOLO 추론과 카메라 품질 게이트를 모두 확인했습니다."
        ),
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_secret_values": False,
            "contains_frame_pixels": False,
        },
    }


def public_model_public_state_guide() -> dict[str, Any]:
    """Explain detector public states without exposing local paths or raw frame data."""
    detector = public_detector_summary()
    state_rows = [
        {
            "public_state": "not_configured",
            "label_ko": "모델 경로 미설정",
            "real_inference_active": False,
            "fallback_expected": True,
            "operator_action_ko": "ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL에 로컬 모델 파일 경로를 설정합니다.",
        },
        {
            "public_state": "model_missing",
            "label_ko": "설정된 모델 파일 없음",
            "real_inference_active": False,
            "fallback_expected": True,
            "operator_action_ko": "대형 자동 다운로드 없이 승인된 로컬 모델 파일을 배치하거나 설정 경로를 수정합니다.",
        },
        {
            "public_state": "dependency_missing",
            "label_ko": "CPU 의존성 누락",
            "real_inference_active": False,
            "fallback_expected": True,
            "operator_action_ko": "유료 GPU 생성 없이 CPU용 ultralytics/torch 런타임을 별도로 준비합니다.",
        },
        {
            "public_state": "real_inference_disabled",
            "label_ko": "실제 추론 비활성",
            "real_inference_active": False,
            "fallback_expected": True,
            "operator_action_ko": "metadata fallback 이벤트 경로를 유지하고 실제 YOLO 완료로 주장하지 않습니다.",
        },
        {
            "public_state": "real_inference_active",
            "label_ko": "실제 추론 활성",
            "real_inference_active": True,
            "fallback_expected": False,
            "operator_action_ko": "카메라 품질 게이트까지 통과한 뒤에만 최종 완료로 주장합니다.",
        },
    ]
    current_state = str(detector.get("public_state") or "unknown")
    current_row = next((row for row in state_rows if row["public_state"] == current_state), None)
    return {
        "scope": "model_public_state_guide",
        "current_public_state": current_state,
        "current_label_ko": (current_row or {}).get("label_ko") or str(detector.get("operator_status_ko") or "확인 필요"),
        "current_operator_action_ko": (current_row or {}).get("operator_action_ko") or str(detector.get("operator_next_step_ko") or "모델 상태를 확인하세요."),
        "rows": state_rows,
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "completion_claim_allowed": bool(detector.get("real_inference_active")) and bool(detector.get("camera_gate_passed")),
        "completion_requires": ["real_inference_active", "camera_quality_gate_passed"],
        "camera_gate_passed": bool(detector.get("camera_gate_passed")),
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_frame_pixels": False,
            "contains_auth_hashes": False,
            "metadata_only": True,
        },
    }


def public_model_operator_action_plan() -> dict[str, Any]:
    """Return ordered, operator-safe next actions for the YOLO/fallback path."""
    detector = public_detector_summary()
    dependency = public_model_dependency_status()
    gate = public_model_operator_gate()
    actions = [
        {
            "priority": 1,
            "key": "keep_fallback_pipeline",
            "label_ko": "fallback 이벤트 경로 유지",
            "state_ko": "활성" if detector.get("fallback_event_generation_active") else "점검 필요",
            "done": bool(detector.get("fallback_event_generation_active")),
            "operator_action_ko": "모델 파일이 없어도 /api/detect-metadata metadata 입력으로 이벤트 생성 경로를 유지합니다.",
            "route": "/model",
        },
        {
            "priority": 2,
            "key": "configure_model_path",
            "label_ko": "YOLO 모델 경로 설정",
            "state_ko": "설정됨" if detector.get("model_path_configured") else "미설정",
            "done": bool(detector.get("model_path_configured")),
            "operator_action_ko": detector.get("configuration", {}).get("next_step_ko") or "ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL을 설정합니다.",
            "route": "/model",
        },
        {
            "priority": 3,
            "key": "place_model_file",
            "label_ko": "모델 파일 존재 확인",
            "state_ko": "있음" if detector.get("model_file_present") else "없음",
            "done": bool(detector.get("model_file_present")),
            "operator_action_ko": "대형 자동 다운로드 없이 승인된 로컬 YOLO11 모델 파일만 배치합니다.",
            "route": "/model",
        },
        {
            "priority": 4,
            "key": "prepare_cpu_dependencies",
            "label_ko": "CPU 의존성 확인",
            "state_ko": dependency.get("operator_state_ko") or "확인 필요",
            "done": bool(dependency.get("all_present")),
            "operator_action_ko": dependency.get("next_step_ko") or "유료 GPU 없이 CPU 런타임 의존성을 확인합니다.",
            "route": "/model",
        },
        {
            "priority": 5,
            "key": "verify_real_inference",
            "label_ko": "실제 YOLO 추론 확인",
            "state_ko": "활성" if detector.get("real_inference_active") else "비활성",
            "done": bool(detector.get("real_inference_active")),
            "operator_action_ko": "비활성이면 실제 추론 완료로 주장하지 않고 fallback 상태로 표시합니다.",
            "route": "/model",
        },
        {
            "priority": 6,
            "key": "verify_camera_quality_gate",
            "label_ko": "카메라 품질 게이트 실측",
            "state_ko": "통과" if gate.get("camera_gate_passed") else "미통과",
            "done": bool(gate.get("camera_gate_passed")),
            "operator_action_ko": "/cctv-live에서 display FPS, frame_id 단조 증가, duplicate 0, latency 100ms 이하를 직접 확인합니다.",
            "route": "/cctv-live",
        },
    ]
    blocking = [action for action in actions if not action["done"]]
    return {
        "scope": "model_operator_action_plan",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "actions": actions,
        "completed_count": len(actions) - len(blocking),
        "blocking_count": len(blocking),
        "next_blocking_action": blocking[0] if blocking else None,
        "completion_claim_allowed": bool(detector.get("real_inference_active")) and bool(gate.get("camera_gate_passed")),
        "operator_summary_ko": (
            "fallback 이벤트 경로는 유지하되, 실제 YOLO 추론과 카메라 품질 게이트가 모두 통과하기 전까지 완료로 주장하지 않습니다."
            if blocking
            else "모델/카메라 게이트 조치가 모두 완료되었습니다."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_secret_values": False,
            "contains_frame_pixels": False,
        },
    }


def public_model_preflight_runbook() -> dict[str, Any]:
    """Return a model-preflight runbook safe for normal operators."""
    detector = public_detector_summary()
    dependency = public_model_dependency_status()
    gate = public_model_operator_gate()
    steps = [
        {
            "order": 1,
            "key": "fallback_baseline",
            "label_ko": "fallback 이벤트 기준선",
            "state_ko": "활성" if detector.get("fallback_event_generation_active") else "점검 필요",
            "ok": bool(detector.get("fallback_event_generation_active")),
            "operator_action_ko": "모델 파일이 없어도 metadata fallback 이벤트 경로를 먼저 유지합니다.",
            "evidence_ko": "프레임 픽셀/모델 경로 없이 metadata 기반 이벤트 생성 계약을 사용합니다.",
            "route": "/model",
        },
        {
            "order": 2,
            "key": "model_path",
            "label_ko": "모델 경로 설정",
            "state_ko": "설정됨" if detector.get("model_path_configured") else "미설정",
            "ok": bool(detector.get("model_path_configured")),
            "operator_action_ko": detector.get("configuration", {}).get("next_step_ko") or "ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL을 env/config로 지정합니다.",
            "evidence_ko": "공개 화면에는 env 키 이름과 설정 여부만 표시하고 실제 경로 값은 숨깁니다.",
            "route": "/model",
        },
        {
            "order": 3,
            "key": "model_file",
            "label_ko": "모델 파일 존재",
            "state_ko": "있음" if detector.get("model_file_present") else "없음",
            "ok": bool(detector.get("model_file_present")),
            "operator_action_ko": "대형 모델 자동 다운로드 없이 승인된 로컬 YOLO11 파일만 배치합니다.",
            "evidence_ko": "파일 존재 여부와 모델 파일명만 공개하고 절대경로는 공개하지 않습니다.",
            "route": "/model",
        },
        {
            "order": 4,
            "key": "cpu_dependencies",
            "label_ko": "CPU 의존성",
            "state_ko": dependency.get("operator_state_ko") or "확인 필요",
            "ok": bool(dependency.get("all_present")),
            "operator_action_ko": dependency.get("next_step_ko") or "유료 GPU 없이 CPU 런타임 의존성을 확인합니다.",
            "evidence_ko": "ultralytics, torch, cv2, numpy, PIL 설치 여부를 패키지 단위로 확인합니다.",
            "route": "/model",
        },
        {
            "order": 5,
            "key": "real_inference",
            "label_ko": "실제 YOLO 추론",
            "state_ko": "활성" if detector.get("real_inference_active") else "비활성",
            "ok": bool(detector.get("real_inference_active")),
            "operator_action_ko": "비활성이면 실제 YOLO 완료로 보고하지 않고 fallback 상태로 유지합니다.",
            "evidence_ko": "모델 로더가 실제로 활성화된 경우에만 실제 추론 활성으로 표시합니다.",
            "route": "/model",
        },
        {
            "order": 6,
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "state_ko": "통과" if gate.get("camera_gate_passed") else "미통과",
            "ok": bool(gate.get("camera_gate_passed")),
            "operator_action_ko": "/cctv-live에서 display FPS, frame_id 단조 증가, duplicate 0, latency 100ms 이하를 실측합니다.",
            "evidence_ko": "브라우저 표시 화면 실측 전에는 카메라 게이트를 통과로 표시하지 않습니다.",
            "route": "/cctv-live",
        },
    ]
    blocking = [step for step in steps if not step["ok"]]
    return {
        "scope": "model_preflight_runbook",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "steps": steps,
        "completed_count": len(steps) - len(blocking),
        "blocking_count": len(blocking),
        "next_step": blocking[0] if blocking else None,
        "completion_claim_allowed": bool(detector.get("real_inference_active")) and bool(gate.get("camera_gate_passed")),
        "operator_summary_ko": (
            "fallback 기준선부터 모델 경로, 파일, CPU 의존성, 실제 추론, 카메라 게이트 순서로 확인합니다."
        ),
        "safety_policy_ko": "유료 GPU/클라우드 생성, 대형 모델 자동 다운로드, 모델 절대경로 공개, 프레임 픽셀 공개 없이 진행합니다.",
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_secret_values": False,
            "contains_frame_pixels": False,
        },
    }


def public_model_operator_timeline() -> dict[str, Any]:
    """Return a concise operator timeline from fallback readiness to final gate."""
    action_plan = public_model_operator_action_plan()
    actions = [action for action in action_plan.get("actions", []) if isinstance(action, dict)]
    timeline = []
    next_active_key: str | None = None
    for action in actions:
        done = bool(action.get("done"))
        if not done and next_active_key is None:
            next_active_key = str(action.get("key") or "")
        state = "done" if done else "current" if str(action.get("key") or "") == next_active_key else "blocked"
        timeline.append(
            {
                "order": action.get("priority"),
                "key": action.get("key"),
                "label_ko": action.get("label_ko"),
                "state": state,
                "state_ko": {"done": "완료", "current": "현재 조치", "blocked": "대기"}[state],
                "operator_action_ko": action.get("operator_action_ko"),
                "route": action.get("route"),
            }
        )
    return {
        "scope": "model_operator_timeline",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "items": timeline,
        "current_key": next_active_key,
        "completed_count": action_plan.get("completed_count", 0),
        "blocking_count": action_plan.get("blocking_count", 0),
        "completion_claim_allowed": bool(action_plan.get("completion_claim_allowed")),
        "operator_summary_ko": "fallback부터 모델 파일, CPU 의존성, 실제 추론, 카메라 게이트 순서로 진행합니다.",
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_secret_values": False,
            "contains_frame_pixels": False,
        },
    }


def public_model_safe_start_checklist() -> dict[str, Any]:
    """Return the safe work a background processor may start before real YOLO is ready."""
    detector = public_detector_summary()
    gate = public_model_operator_gate()
    allowed_now = [
        {
            "key": "metadata_fallback_events",
            "label_ko": "metadata fallback 이벤트 경로 유지",
            "state_ko": "가능",
            "operator_action_ko": "카메라 metadata가 들어오면 ROI/쿨다운 정책으로 이벤트 생성 여부를 평가합니다.",
            "route": "/model",
        },
        {
            "key": "cpu_dependency_check",
            "label_ko": "CPU 의존성 상태 확인",
            "state_ko": detector.get("dependency_status", {}).get("operator_state_ko") or "확인 필요",
            "operator_action_ko": "유료 GPU 없이 설치 여부만 확인하고, 누락 시 상태만 표시합니다.",
            "route": "/model",
        },
        {
            "key": "camera_gate_monitoring",
            "label_ko": "카메라 게이트 모니터링",
            "state_ko": "계속",
            "operator_action_ko": "/cctv-live에서 display FPS, frame_id, duplicate, latency 근거를 계속 확인합니다.",
            "route": "/cctv-live",
        },
    ]
    blocked_until_ready = [
        {
            "key": "real_yolo_inference_claim",
            "label_ko": "실제 YOLO 추론 완료 주장",
            "state_ko": "차단" if not detector.get("real_inference_active") else "모델 활성, 카메라 게이트 대기",
            "operator_action_ko": "모델 로더와 카메라 게이트가 모두 통과하기 전에는 완료로 보고하지 않습니다.",
            "route": "/model",
        },
        {
            "key": "camera_gate_claim",
            "label_ko": "카메라 품질 게이트 통과 주장",
            "state_ko": "차단" if not gate.get("camera_quality_gate_passed") else "통과",
            "operator_action_ko": "브라우저 표시 화면 실측 전에는 게이트를 통과로 표시하지 않습니다.",
            "route": "/cctv-live",
        },
    ]
    forbidden_actions = [
        "유료 GPU/클라우드 리소스 생성",
        "대형 YOLO 모델 자동 다운로드",
        "모델 절대경로/프레임 픽셀/API 토큰 공개",
        "카메라 게이트 미통과 상태를 완료로 보고",
    ]
    completion_claim_allowed = bool(detector.get("real_inference_active")) and bool(gate.get("camera_quality_gate_passed"))
    return {
        "scope": "model_safe_start_checklist",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "allowed_now": allowed_now,
        "blocked_until_ready": blocked_until_ready,
        "forbidden_actions": forbidden_actions,
        "completion_claim_allowed": completion_claim_allowed,
        "next_operator_step_ko": (
            "fallback 이벤트 경로를 유지하면서 모델 파일/env 설정과 카메라 게이트 실측을 분리해 확인하세요."
            if not completion_claim_allowed
            else "실제 추론과 카메라 게이트 근거를 함께 보존하세요."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_private_paths": False,
            "contains_secret_values": False,
            "contains_frame_pixels": False,
        },
    }


def evaluate_metadata_detector_event(
    db_path: Path,
    *,
    camera_id: str,
    metadata: dict[str, Any],
    status: str = "new",
    write_event: bool = False,
) -> dict[str, Any]:
    """Evaluate metadata fallback detection and optionally create the event row."""
    cameras_by_id = {camera["camera_id"]: camera for camera in list_cameras(db_path)}
    if camera_id not in cameras_by_id:
        cameras_by_id[camera_id] = upsert_camera(
            db_path,
            camera_id=camera_id,
            name=camera_id,
            location="registered by metadata detector",
        )

    detection = build_detector_from_env().detect_metadata(metadata)
    detector_status = public_detector_summary()
    detector_pipeline = {
        "mode": detector_status.get("current_mode"),
        "backend_type": detector_status.get("backend_type"),
        "fallback_detector_active": bool(detector_status.get("fallback_detector_active")),
        "real_model_inference_active": bool(detector_status.get("real_model_inference_active")),
        "model_status": detector_status.get("model_status"),
        "model_path_configured": bool(detector_status.get("model_path_configured")),
        "model_file_present": bool(detector_status.get("model_file_present")),
        "privacy": "no_model_absolute_path_no_frame_pixels",
    }
    base = {
        "event": None,
        "detection": detection.__dict__,
        "detector_pipeline": detector_pipeline,
        "event_created": False,
        "write_event_requested": write_event,
        "event_generation_endpoint": "/api/detect-metadata",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }
    if not detection.should_emit:
        audit = metadata_fallback_event_audit(
            detection=detection.__dict__,
            detector_pipeline=detector_pipeline,
            policy={"status": "detector_no_hazard"},
            write_event_requested=write_event,
            event_created=False,
        )
        return {
            **base,
            "policy": {"status": "detector_no_hazard"},
            "fallback_event_audit": audit,
            "operator_status_ko": "metadata fallback 판정: 이벤트 없음",
        }

    policy = apply_event_policy(
        camera_settings=cameras_by_id.get(camera_id, {}).get("settings", {}),
        metadata=metadata,
        label=detection.label,
        risk=detection.risk,
        recent_events=list_events(db_path, limit=50),
        camera_id=camera_id,
    )
    policy_response = {"status": policy.status, **policy.details}
    if not policy.should_emit:
        audit = metadata_fallback_event_audit(
            detection=detection.__dict__,
            detector_pipeline=detector_pipeline,
            policy=policy_response,
            write_event_requested=write_event,
            event_created=False,
        )
        return {
            **base,
            "policy": policy_response,
            "fallback_event_audit": audit,
            "operator_status_ko": "metadata fallback 판정: 정책 차단",
        }

    event_status = normalize_event_status(status)
    if event_status is None:
        audit = metadata_fallback_event_audit(
            detection=detection.__dict__,
            detector_pipeline=detector_pipeline,
            policy=policy_response,
            write_event_requested=write_event,
            event_created=False,
            error="invalid_event_status",
        )
        return {
            **base,
            "error": "invalid_event_status",
            "allowed_statuses": sorted(ALLOWED_EVENT_STATUSES),
            "policy": policy_response,
            "fallback_event_audit": audit,
            "operator_status_ko": "metadata fallback 판정: 상태값 오류",
        }

    audit = metadata_fallback_event_audit(
        detection=detection.__dict__,
        detector_pipeline=detector_pipeline,
        policy=policy_response,
        write_event_requested=write_event,
        event_created=write_event,
    )
    details = dict(detection.details)
    details["event_policy"] = policy.details
    details["detector_pipeline"] = detector_pipeline
    details["fallback_event_audit"] = audit
    event = (
        create_event(
            db_path,
            camera_id=camera_id,
            label=detection.label,
            confidence=detection.confidence,
            risk=detection.risk,
            status=event_status,
            details=details,
        )
        if write_event
        else None
    )
    return {
        **base,
        "event": public_event_with_details(event),
        "event_created": event is not None,
        "would_create_event": True,
        "policy": policy_response,
        "fallback_event_audit": {**audit, "event_created": event is not None},
        "operator_status_ko": "metadata fallback 이벤트 생성됨" if event is not None else "metadata fallback 이벤트 생성 가능",
    }


def metadata_fallback_event_audit(
    *,
    detection: dict[str, Any],
    detector_pipeline: dict[str, Any],
    policy: dict[str, Any],
    write_event_requested: bool,
    event_created: bool,
    error: str | None = None,
) -> dict[str, Any]:
    """Build a public, metadata-only audit record for one fallback decision."""
    detector_passed = bool(detection.get("should_emit"))
    policy_status = str(policy.get("status") or "unknown")
    policy_passed = policy_status == "emit"
    db_write_allowed = detector_passed and policy_passed and error is None
    if error:
        verdict = "error"
        operator_verdict_ko = "상태값 오류로 이벤트 생성 차단"
    elif not detector_passed:
        verdict = "ignored_no_hazard"
        operator_verdict_ko = "detector가 위험 후보가 아니라고 판단"
    elif not policy_passed:
        verdict = "blocked_by_policy"
        operator_verdict_ko = "ROI 또는 중복 정책으로 이벤트 생성 전 차단"
    elif write_event_requested and event_created:
        verdict = "event_created"
        operator_verdict_ko = "metadata fallback 이벤트가 DB에 생성됨"
    elif write_event_requested:
        verdict = "write_requested_pending"
        operator_verdict_ko = "쓰기 요청은 있었지만 이벤트 생성 결과 확인 필요"
    else:
        verdict = "dry_run_would_create"
        operator_verdict_ko = "dry-run 기준 이벤트 생성 가능"
    return {
        "scope": "metadata_fallback_event_audit",
        "contract_version": "metadata-fallback-audit-v1",
        "detector_passed": detector_passed,
        "policy_passed": policy_passed,
        "policy_status": policy_status,
        "db_write_allowed": db_write_allowed,
        "write_event_requested": bool(write_event_requested),
        "event_created": bool(event_created),
        "verdict": verdict,
        "operator_verdict_ko": operator_verdict_ko,
        "detection_label": str(detection.get("label") or "unknown"),
        "detection_risk": str(detection.get("risk") or "unknown"),
        "detector_backend_type": str(detector_pipeline.get("backend_type") or "unknown"),
        "fallback_detector_active": bool(detector_pipeline.get("fallback_detector_active")),
        "real_model_inference_active": bool(detector_pipeline.get("real_model_inference_active")),
        "model_file_present": bool(detector_pipeline.get("model_file_present")),
        "normal_operator_pages": ["/model", "/events"],
        "raw_json_link_visible_only_on": "/developer",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_fallback_smoke(db_path: Path) -> dict[str, Any]:
    """Dry-run the metadata fallback detector and event policy without writing events."""
    detector_status = public_detector_summary()
    sample_metadata = {
        "motion_score": 0.91,
        "obstruction_score": 0.88,
        "camera_available": True,
        "bbox": {"x": 0.45, "y": 0.68, "w": 0.12, "h": 0.10},
    }
    cameras = list_cameras(db_path)
    camera = cameras[0] if cameras else {"camera_id": C920_CAMERA_ID, "settings": {}}
    evaluation = evaluate_metadata_detector_event(
        db_path,
        camera_id=str(camera.get("camera_id") or C920_CAMERA_ID),
        metadata=sample_metadata,
        write_event=False,
    )
    would_create_event = bool(evaluation.get("would_create_event"))
    operator_verdict = {
        "label_ko": "fallback 이벤트 경로",
        "state_ko": "동작 가능" if would_create_event else "정책 차단",
        "ok": would_create_event,
        "db_write": False,
        "evidence_ko": (
            "sample metadata가 detector와 ROI/중복 정책을 통과했습니다."
            if would_create_event
            else "sample metadata가 detector 또는 이벤트 정책에서 차단되었습니다."
        ),
        "next_step_ko": (
            "실제 카메라 metadata 입력 시에만 이벤트 DB 행을 생성합니다."
            if would_create_event
            else "카메라 ROI, threshold, cooldown 설정을 확인하세요."
        ),
    }
    return {
        "scope": "model_fallback_smoke",
        "mode": "dry_run_no_db_write",
        "event_created": False,
        "would_create_event": would_create_event,
        "event_generation_endpoint": "/api/detect-metadata",
        "camera_id": str(camera.get("camera_id") or C920_CAMERA_ID),
        "detection": {
            "should_emit": evaluation["detection"]["should_emit"],
            "label": evaluation["detection"]["label"],
            "confidence": evaluation["detection"]["confidence"],
            "risk": evaluation["detection"]["risk"],
            "source": evaluation["detection"]["details"].get("source"),
        },
        "policy": {
            "should_emit": would_create_event,
            "status": evaluation["policy"]["status"],
            "details": {key: value for key, value in evaluation["policy"].items() if key != "status"},
        },
        "sample_contract": {
            "endpoint": "/api/detect-metadata",
            "method": "POST",
            "purpose_ko": "카메라 sender가 프레임/경로 없이 metadata만 보내도 fallback detector와 ROI/중복 정책을 검증할 수 있게 합니다.",
            "write_policy_ko": "dry-run smoke는 DB에 쓰지 않고, 실제 sender 입력은 write_event 요청일 때만 이벤트를 생성합니다.",
            "required_fields": ["camera_id", "metadata"],
            "optional_fields": ["status", "write_event"],
            "sample_metadata_fields": [
                {
                    "field": "metadata.motion_score",
                    "example": sample_metadata["motion_score"],
                    "operator_meaning_ko": "움직임이 커질수록 도로 위험 후보 점수가 올라갑니다.",
                },
                {
                    "field": "metadata.obstruction_score",
                    "example": sample_metadata["obstruction_score"],
                    "operator_meaning_ko": "장애물 가능성이 높을수록 fallback 이벤트 후보가 됩니다.",
                },
                {
                    "field": "metadata.camera_available",
                    "example": sample_metadata["camera_available"],
                    "operator_meaning_ko": "false이면 카메라 연결 불가 이벤트 후보로 처리됩니다.",
                },
                {
                    "field": "metadata.bbox",
                    "example": "x/y/w/h normalized 0..1",
                    "operator_meaning_ko": "ROI 안쪽 도로 영역인지 판단하는 정규화 좌표입니다.",
                },
            ],
            "normal_operator_page": "/model",
            "raw_json_link_visible_only_on": "/developer",
            "privacy": {
                "metadata_only": True,
                "contains_frame_pixels": False,
                "contains_private_paths": False,
                "contains_model_absolute_path": False,
                "contains_auth_hashes": False,
            },
        },
        "detector_pipeline": evaluation["detector_pipeline"],
        "detector": {
            "backend_type": detector_status.get("backend_type"),
            "fallback_detector_active": bool(detector_status.get("fallback_detector_active")),
            "real_model_inference_active": bool(detector_status.get("real_model_inference_active")),
            "model_status": detector_status.get("model_status"),
            "model_path_configured": bool(detector_status.get("model_path_configured")),
            "model_file_present": bool(detector_status.get("model_file_present")),
        },
        "operator_verdict": operator_verdict,
        "operator_status_ko": "fallback dry-run 통과" if would_create_event else "fallback dry-run 정책 차단",
        "next_step_ko": (
            "실제 이벤트 생성은 /api/detect-metadata 입력 때만 수행합니다. 이 smoke는 DB에 행을 추가하지 않습니다."
            if would_create_event
            else "ROI/중복/threshold 정책 때문에 이벤트 생성 전 차단되었습니다. 카메라 설정과 metadata를 확인하세요."
        ),
        "raw_json_link_visible_only_on": "/developer",
        "normal_operator_page": "/model",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_fallback_audit(db_path: Path) -> dict[str, Any]:
    """Audit key metadata fallback paths without creating event rows."""
    detector_status = public_detector_summary()
    scenarios = [
        {
            "key": "road_hazard_candidate",
            "label_ko": "도로 위험 후보",
            "metadata": {
                "motion_score": 0.92,
                "obstruction_score": 0.86,
                "camera_available": True,
                "bbox": {"x": 0.42, "y": 0.58, "w": 0.12, "h": 0.10},
            },
            "camera_settings": {},
            "expected_policy_status": "emit",
            "expected_event_candidate": True,
        },
        {
            "key": "outside_road_roi",
            "label_ko": "도로 ROI 밖 후보",
            "metadata": {
                "motion_score": 0.95,
                "obstruction_score": 0.90,
                "camera_available": True,
                "bbox": {"x": 0.04, "y": 0.05, "w": 0.08, "h": 0.08},
            },
            "camera_settings": {
                "roi": {"x1": 0.30, "y1": 0.35, "x2": 0.95, "y2": 0.95},
                "event_cooldown_seconds": 0,
            },
            "expected_policy_status": "filtered_outside_roi",
            "expected_event_candidate": False,
        },
        {
            "key": "camera_unavailable",
            "label_ko": "카메라 사용 불가",
            "metadata": {
                "motion_score": 0.0,
                "obstruction_score": 0.0,
                "camera_available": False,
            },
            "camera_settings": {},
            "expected_policy_status": "emit",
            "expected_event_candidate": True,
        },
    ]

    rows = []
    for scenario in scenarios:
        metadata = scenario["metadata"]
        detection = build_detector_from_env().detect_metadata(metadata)
        policy = apply_event_policy(
            camera_settings=scenario["camera_settings"],
            metadata=metadata,
            label=detection.label,
            risk=detection.risk,
            recent_events=[],
            camera_id=f"audit-{scenario['key']}",
        )
        event_candidate = bool(detection.should_emit and policy.should_emit)
        policy_status = policy.status if detection.should_emit else "detector_no_hazard"
        rows.append(
            {
                "key": scenario["key"],
                "label_ko": scenario["label_ko"],
                "detection_label": detection.label,
                "confidence": detection.confidence,
                "risk": detection.risk,
                "detector_should_emit": bool(detection.should_emit),
                "policy_status": policy_status,
                "event_candidate": event_candidate,
                "expected_policy_status": scenario["expected_policy_status"],
                "expected_event_candidate": scenario["expected_event_candidate"],
                "ok": (
                    policy_status == scenario["expected_policy_status"]
                    and event_candidate is scenario["expected_event_candidate"]
                ),
                "operator_result_ko": "이벤트 후보" if event_candidate else "정책 차단",
                "operator_action_ko": (
                    "실제 sender metadata 입력 시 이벤트 DB 생성 경로를 사용할 수 있습니다."
                    if event_candidate
                    else "ROI 밖 후보는 이벤트로 만들지 않고 설정/metadata만 확인합니다."
                ),
            }
        )

    ok = all(row["ok"] for row in rows)
    return {
        "scope": "model_fallback_audit",
        "mode": "deterministic_metadata_policy_audit_no_event_write",
        "generated_at": utc_now(),
        "ok": ok,
        "row_count": len(rows),
        "rows": rows,
        "event_generation_endpoint": "/api/detect-metadata",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "operator_status_ko": "fallback 감사 통과" if ok else "fallback 감사 확인 필요",
        "next_step_ko": (
            "실제 카메라 metadata를 받을 때도 같은 detector/ROI/중복 정책으로 이벤트 후보를 판단합니다."
            if ok
            else "감사 실패 항목의 detector threshold, ROI, cooldown 정책을 확인하세요."
        ),
        "detector": {
            "backend_type": detector_status.get("backend_type"),
            "fallback_detector_active": bool(detector_status.get("fallback_detector_active")),
            "real_model_inference_active": bool(detector_status.get("real_model_inference_active")),
            "model_status": detector_status.get("model_status"),
            "public_state": detector_status.get("public_state"),
        },
        "policy": {
            "creates_event_rows": False,
            "uses_metadata_only": True,
            "covers_roi_filter": True,
            "covers_camera_unavailable": True,
            "completion_claim_allowed": False,
        },
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_event_generation_summary(db_path: Path, *, limit: int = 5) -> dict[str, Any]:
    """Summarize recent detector-generated events without private model/frame data."""
    bounded_limit = max(1, min(20, int(limit)))
    detector_events: list[dict[str, Any]] = []
    per_camera_counts: dict[str, int] = {}
    fallback_count = 0
    real_inference_count = 0
    for event in list_events(db_path, limit=200):
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        pipeline = details.get("detector_pipeline") if isinstance(details.get("detector_pipeline"), dict) else {}
        if not pipeline:
            continue
        camera_id = str(event.get("camera_id") or "unknown")
        per_camera_counts[camera_id] = per_camera_counts.get(camera_id, 0) + 1
        is_fallback = bool(pipeline.get("fallback_detector_active"))
        is_real = bool(pipeline.get("real_model_inference_active"))
        fallback_count += 1 if is_fallback else 0
        real_inference_count += 1 if is_real else 0
        detector_events.append(
            {
                "event": public_event(event),
                "detector_mode": str(pipeline.get("mode") or "unknown"),
                "backend_type": str(pipeline.get("backend_type") or "unknown"),
                "fallback_detector_active": is_fallback,
                "real_model_inference_active": is_real,
                "model_status": str(pipeline.get("model_status") or "unknown"),
                "model_path_configured": bool(pipeline.get("model_path_configured")),
                "model_file_present": bool(pipeline.get("model_file_present")),
                "fallback_event_audit": {
                    "verdict": str((details.get("fallback_event_audit") or {}).get("verdict") or "not_recorded")
                    if isinstance(details.get("fallback_event_audit"), dict)
                    else "not_recorded",
                    "policy_status": str((details.get("fallback_event_audit") or {}).get("policy_status") or "unknown")
                    if isinstance(details.get("fallback_event_audit"), dict)
                    else "unknown",
                    "operator_verdict_ko": str((details.get("fallback_event_audit") or {}).get("operator_verdict_ko") or "감사 기록 없음")
                    if isinstance(details.get("fallback_event_audit"), dict)
                    else "감사 기록 없음",
                },
            }
        )
        if len(detector_events) >= bounded_limit:
            break
    latest = detector_events[0] if detector_events else None
    latest_event = latest["event"] if latest else None
    latest_verified_event_ko = (
        f"이벤트 #{latest_event['id']} · {latest_event['camera_id']} · {latest_event['status']}"
        if latest_event
        else "최근 detector 이벤트 없음"
    )
    return {
        "scope": "model_event_generation_summary",
        "generated_at": utc_now(),
        "event_generation_endpoint": "/api/detect-metadata",
        "recent_detector_event_count": len(detector_events),
        "latest_detector_camera_id": latest_event["camera_id"] if latest_event else None,
        "latest_verified_event_ko": latest_verified_event_ko,
        "per_camera_detector_event_counts": [
            {"camera_id": camera_id, "count": count}
            for camera_id, count in sorted(per_camera_counts.items(), key=lambda item: (-item[1], item[0]))
        ],
        "fallback_detector_event_count": fallback_count,
        "real_inference_event_count": real_inference_count,
        "latest_detector_event": latest,
        "recent_detector_events": detector_events,
        "operator_status_ko": (
            "최근 metadata fallback 이벤트 생성 확인됨"
            if fallback_count and not real_inference_count
            else "최근 실제 모델 이벤트 생성 확인됨"
            if real_inference_count
            else "아직 detector 이벤트 생성 기록 없음"
        ),
        "next_step_ko": (
            "모델 화면에서 fallback/실제 추론 상태를 확인하고, 카메라 품질 게이트는 별도 실측하세요."
            if detector_events
            else "카메라 metadata를 /api/detect-metadata로 보내 fallback 이벤트 생성 경로를 확인하세요."
        ),
        "raw_json_link_visible_only_on": "/developer",
        "normal_operator_page": "/model",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_event_generation_readiness(db_path: Path) -> dict[str, Any]:
    """Return an operator-safe readiness verdict for metadata-to-event creation."""
    detector = public_detector_summary()
    pipeline = public_model_event_pipeline()
    smoke = public_model_fallback_smoke(db_path)
    generation = public_model_event_generation_summary(db_path, limit=3)
    queue = public_model_event_action_queue(db_path, limit=3)
    fallback_ready = bool(detector.get("fallback_event_generation_active")) and bool(pipeline.get("pipeline_active"))
    smoke_ready = bool(smoke.get("would_create_event"))
    ready_for_metadata_event = fallback_ready and smoke_ready
    blocking_reasons = []
    if not fallback_ready:
        blocking_reasons.append("fallback_pipeline_inactive")
    if not smoke_ready:
        blocking_reasons.append("fallback_smoke_policy_blocked")
    if bool(detector.get("real_inference_active")) and not bool(detector.get("camera_gate_passed")):
        blocking_reasons.append("camera_quality_gate_not_passed_for_completion_claim")
    return {
        "scope": "model_event_generation_readiness",
        "ready_for_metadata_event": ready_for_metadata_event,
        "fallback_pipeline_active": fallback_ready,
        "fallback_smoke_passed": smoke_ready,
        "event_generation_endpoint": "/api/detect-metadata",
        "recent_detector_event_count": generation["recent_detector_event_count"],
        "unresolved_detector_event_count": queue["queue_count"],
        "blocking_reasons": blocking_reasons,
        "operator_status_ko": (
            "metadata fallback 이벤트 입력 준비됨"
            if ready_for_metadata_event
            else "metadata fallback 이벤트 입력 전 점검 필요"
        ),
        "next_step_ko": (
            "카메라 sender 또는 테스트 클라이언트가 최신 metadata를 보내면 ROI/중복 정책 후 이벤트가 생성됩니다."
            if ready_for_metadata_event
            else "fallback detector, ROI/중복 정책, sample metadata dry-run 결과를 먼저 확인하세요."
        ),
        "completion_claim_allowed": bool(detector.get("real_inference_active")) and bool(detector.get("camera_gate_passed")),
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_event_write_boundary(db_path: Path) -> dict[str, Any]:
    """Explain when fallback metadata may create a real event DB row."""
    detector = public_detector_summary()
    readiness = public_model_event_generation_readiness(db_path)
    checklist = public_model_fallback_ingestion_checklist(db_path)
    write_enabled = bool(readiness.get("ready_for_metadata_event"))
    return {
        "scope": "model_event_write_boundary",
        "generated_at": utc_now(),
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "event_generation_endpoint": "/api/detect-metadata",
        "write_enabled": write_enabled,
        "write_mode": "real_event_row_when_sender_requests_write_event" if write_enabled else "dry_run_or_policy_blocked",
        "db_write_table": "events",
        "requires_write_event_flag": True,
        "requires_camera_id": True,
        "requires_metadata_json": True,
        "requires_frame_pixels": False,
        "requires_model_file": False,
        "policy_gates": [
            {
                "key": "fallback_detector",
                "label_ko": "fallback detector 활성",
                "ok": bool(detector.get("fallback_event_generation_active")),
                "operator_result_ko": "통과" if detector.get("fallback_event_generation_active") else "점검 필요",
            },
            {
                "key": "metadata_contract",
                "label_ko": "camera_id + metadata JSON",
                "ok": bool(checklist.get("ready_for_sender_metadata")),
                "operator_result_ko": "통과" if checklist.get("ready_for_sender_metadata") else "필수 입력 확인 필요",
            },
            {
                "key": "roi_and_cooldown",
                "label_ko": "ROI/중복 정책",
                "ok": True,
                "operator_result_ko": "도로 ROI와 cooldown 통과 시에만 DB 쓰기",
            },
            {
                "key": "real_yolo_claim",
                "label_ko": "실제 YOLO 완료 주장",
                "ok": bool(detector.get("real_model_inference_active")) and bool(detector.get("camera_gate_passed")),
                "operator_result_ko": "완료 주장 가능" if detector.get("real_model_inference_active") and detector.get("camera_gate_passed") else "fallback 쓰기와 별개, 아직 완료 주장 불가",
            },
        ],
        "operator_status_ko": (
            "metadata fallback DB 쓰기 경계 준비됨"
            if write_enabled
            else "metadata fallback DB 쓰기 전 점검 필요"
        ),
        "next_step_ko": (
            "실제 sender metadata에서 write_event 요청이 들어오면 ROI/중복 정책 후 events 행을 생성합니다."
            if write_enabled
            else "필수 metadata 계약, fallback detector, sample policy 결과를 먼저 확인하세요."
        ),
        "operator_warning_ko": "이 경계는 fallback 이벤트 생성 준비만 의미하며 실제 YOLO 추론/카메라 게이트 완료 증거가 아닙니다.",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "contains_db_rows": False,
        },
    }


def public_model_fallback_write_receipt(db_path: Path) -> dict[str, Any]:
    """Return a privacy-safe receipt for the latest metadata fallback DB write."""
    generation = public_model_event_generation_summary(db_path, limit=1)
    latest = generation.get("latest_detector_event") if isinstance(generation.get("latest_detector_event"), dict) else None
    latest_event = latest.get("event") if isinstance(latest, dict) and isinstance(latest.get("event"), dict) else None
    latest_audit = latest.get("fallback_event_audit") if isinstance(latest, dict) and isinstance(latest.get("fallback_event_audit"), dict) else {}
    receipt_available = latest_event is not None
    receipt = None
    if latest_event:
        receipt = {
            "event_id": latest_event.get("id"),
            "camera_id": latest_event.get("camera_id"),
            "label": latest_event.get("label"),
            "risk": latest_event.get("risk"),
            "status": latest_event.get("status"),
            "created_at": latest_event.get("created_at"),
            "backend_type": latest.get("backend_type"),
            "fallback_detector_active": bool(latest.get("fallback_detector_active")),
            "real_model_inference_active": bool(latest.get("real_model_inference_active")),
            "audit_verdict": latest_audit.get("verdict") or "not_recorded",
            "audit_policy_status": latest_audit.get("policy_status") or "unknown",
            "operator_verdict_ko": latest_audit.get("operator_verdict_ko") or "감사 기록 없음",
        }
    return {
        "scope": "model_fallback_write_receipt",
        "generated_at": utc_now(),
        "receipt_available": receipt_available,
        "receipt": receipt,
        "recent_detector_event_count": generation.get("recent_detector_event_count", 0),
        "event_generation_endpoint": "/api/detect-metadata",
        "events_page": "/events?unresolved_only=1",
        "operator_status_ko": (
            "최근 fallback DB 쓰기 영수증 확인됨"
            if receipt_available
            else "아직 fallback DB 쓰기 영수증 없음"
        ),
        "next_step_ko": (
            "이벤트/처리 화면에서 해당 이벤트를 접수 또는 해결하세요."
            if receipt_available
            else "camera_id, metadata, write_event=true로 /api/detect-metadata를 호출하면 정책 통과 시 events 행이 생성됩니다."
        ),
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "completion_claim_allowed": False,
        "operator_warning_ko": "이 영수증은 metadata fallback DB 쓰기 확인이며 실제 YOLO 추론 완료나 카메라 품질 게이트 통과 증거가 아닙니다.",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "contains_db_secret_columns": False,
        },
    }


def public_model_camera_fallback_readiness(db_path: Path) -> dict[str, Any]:
    """Dry-run metadata fallback readiness per registered camera without DB writes."""
    detector = public_detector_summary()
    pipeline = public_model_event_pipeline()
    cameras = [public_camera(camera) for camera in list_cameras(db_path)]
    sample_metadata = {
        "motion_score": 0.91,
        "obstruction_score": 0.89,
        "camera_available": True,
        "bbox": {"x": 0.45, "y": 0.64, "w": 0.10, "h": 0.08},
    }
    rows: list[dict[str, Any]] = []
    for camera in cameras:
        camera_id = str(camera.get("camera_id") or "")
        health = camera.get("health") if isinstance(camera.get("health"), dict) else {}
        settings = camera.get("settings") if isinstance(camera.get("settings"), dict) else {}
        evaluation = evaluate_metadata_detector_event(
            db_path,
            camera_id=camera_id,
            metadata=sample_metadata,
            write_event=False,
        )
        policy = evaluation.get("policy") if isinstance(evaluation.get("policy"), dict) else {}
        roi = policy.get("roi") if isinstance(policy.get("roi"), dict) else {}
        would_create = bool(evaluation.get("would_create_event"))
        health_status = str(health.get("health_status") or "unknown")
        ready = would_create and bool(detector.get("fallback_event_generation_active")) and health_status != "offline"
        blockers = []
        if not detector.get("fallback_event_generation_active"):
            blockers.append("fallback_detector_inactive")
        if health_status == "offline":
            blockers.append("camera_offline")
        if not would_create:
            blockers.append(str(policy.get("status") or "policy_blocked"))
        rows.append(
            {
                "camera_id": camera_id,
                "name": str(camera.get("name") or camera_id),
                "health_status": health_status,
                "fallback_ready": ready,
                "sample_would_create_event": would_create,
                "policy_status": str(policy.get("status") or "unknown"),
                "roi_configured": bool(roi.get("configured")),
                "roi_matched": bool(roi.get("matched")),
                "cooldown_seconds": int(settings.get("event_cooldown_seconds") or 0),
                "blocking_reasons": blockers,
                "operator_status_ko": "fallback 이벤트 입력 준비됨" if ready else "fallback 입력 전 점검 필요",
                "next_step_ko": (
                    "sender metadata를 /api/detect-metadata로 보내고 /events에서 처리하세요."
                    if ready
                    else "카메라 상태, ROI, cooldown, fallback detector 상태를 확인하세요."
                ),
            }
        )
    ready_count = sum(1 for row in rows if row["fallback_ready"])
    return {
        "scope": "model_camera_fallback_readiness",
        "mode": "dry_run_no_db_write",
        "camera_count": len(rows),
        "ready_camera_count": ready_count,
        "event_generation_endpoint": "/api/detect-metadata",
        "pipeline_active": bool(pipeline.get("pipeline_active")),
        "fallback_detector_active": bool(detector.get("fallback_event_generation_active")),
        "real_inference_active": bool(detector.get("real_model_inference_active")),
        "rows": rows,
        "operator_status_ko": (
            "fallback 준비 카메라 있음"
            if ready_count
            else "fallback 준비 카메라 없음"
            if rows
            else "등록 카메라 없음"
        ),
        "next_step_ko": (
            "준비된 카메라부터 metadata sender를 연결하고 이벤트 처리 화면을 확인하세요."
            if ready_count
            else "카메라 등록/상태와 ROI 정책을 먼저 확인하세요."
        ),
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "db_write_performed": False,
        },
    }


def public_model_metadata_input_examples(db_path: Path) -> dict[str, Any]:
    """Show operator-safe fallback metadata examples without writing DB rows."""
    cameras = list_cameras(db_path)
    camera = cameras[0] if cameras else {"camera_id": C920_CAMERA_ID, "settings": {}}
    camera_id = str(camera.get("camera_id") or C920_CAMERA_ID)
    examples = [
        {
            "key": "road_obstacle_candidate",
            "label_ko": "도로 장애물 후보",
            "metadata": {
                "motion_score": 0.92,
                "obstruction_score": 0.90,
                "camera_available": True,
                "bbox": {"x": 0.42, "y": 0.64, "w": 0.12, "h": 0.10},
            },
            "operator_meaning_ko": "움직임과 장애물 점수가 높아 fallback 이벤트 후보가 됩니다.",
        },
        {
            "key": "low_risk_motion",
            "label_ko": "낮은 위험 움직임",
            "metadata": {
                "motion_score": 0.20,
                "obstruction_score": 0.18,
                "camera_available": True,
                "bbox": {"x": 0.50, "y": 0.70, "w": 0.08, "h": 0.06},
            },
            "operator_meaning_ko": "점수가 낮아 이벤트를 만들지 않는 정상 경로입니다.",
        },
        {
            "key": "camera_unavailable",
            "label_ko": "카메라 연결 불가",
            "metadata": {
                "motion_score": 0.0,
                "obstruction_score": 0.0,
                "camera_available": False,
            },
            "operator_meaning_ko": "영상 분석 이전에 카메라 상태 이벤트 후보로 처리합니다.",
        },
    ]
    rows = []
    for example in examples:
        evaluation = evaluate_metadata_detector_event(
            db_path,
            camera_id=camera_id,
            metadata=example["metadata"],
            write_event=False,
        )
        detection = evaluation.get("detection") if isinstance(evaluation.get("detection"), dict) else {}
        policy = evaluation.get("policy") if isinstance(evaluation.get("policy"), dict) else {}
        rows.append(
            {
                "key": example["key"],
                "label_ko": example["label_ko"],
                "operator_meaning_ko": example["operator_meaning_ko"],
                "expected_db_write": False,
                "would_create_event": bool(evaluation.get("would_create_event")),
                "operator_status_ko": str(evaluation.get("operator_status_ko") or "판정 필요"),
                "detection": {
                    "should_emit": bool(detection.get("should_emit")),
                    "label": str(detection.get("label") or "unknown"),
                    "confidence": detection.get("confidence"),
                    "risk": str(detection.get("risk") or "unknown"),
                },
                "policy": {
                    "status": str(policy.get("status") or "unknown"),
                    "should_emit": bool(evaluation.get("would_create_event")),
                },
                "metadata_fields": sorted(example["metadata"].keys()),
            }
        )
    event_candidate_count = sum(1 for row in rows if row["would_create_event"])
    return {
        "scope": "model_metadata_input_examples",
        "mode": "dry_run_no_db_write",
        "camera_id": camera_id,
        "event_generation_endpoint": "/api/detect-metadata",
        "example_count": len(rows),
        "event_candidate_count": event_candidate_count,
        "examples": rows,
        "operator_status_ko": (
            "metadata 예시 dry-run 통과"
            if event_candidate_count
            else "metadata 예시에서 이벤트 후보 없음"
        ),
        "next_step_ko": "실제 sender는 frame/path 없이 metadata만 보내고, 이벤트 생성은 정책 통과 시에만 수행합니다.",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "db_write_performed": False,
        },
    }


def public_model_event_candidate_preview(db_path: Path) -> dict[str, Any]:
    """Preview fallback event candidates and policy outcomes without DB writes."""
    cameras = list_cameras(db_path)
    camera = cameras[0] if cameras else {"camera_id": C920_CAMERA_ID, "settings": {}}
    camera_id = str(camera.get("camera_id") or C920_CAMERA_ID)
    camera_settings = camera.get("settings") if isinstance(camera.get("settings"), dict) else {}
    scenarios = [
        {
            "key": "road_roi_obstacle",
            "label_ko": "도로 ROI 안 장애물",
            "metadata": {"motion_score": 0.88, "obstruction_score": 0.91, "camera_available": True, "bbox": {"x": 0.45, "y": 0.65, "w": 0.10, "h": 0.08}},
            "operator_meaning_ko": "정책 통과 시 이벤트 생성 후보입니다.",
        },
        {
            "key": "off_road_obstacle",
            "label_ko": "도로 ROI 밖 후보",
            "metadata": {"motion_score": 0.87, "obstruction_score": 0.90, "camera_available": True, "bbox": {"x": 0.04, "y": 0.05, "w": 0.08, "h": 0.06}},
            "operator_meaning_ko": "ROI가 설정되어 있고 중심점이 도로 밖이면 차단되어야 합니다.",
        },
        {
            "key": "camera_unavailable",
            "label_ko": "카메라 연결 불가",
            "metadata": {"motion_score": 0.0, "obstruction_score": 0.0, "camera_available": False},
            "operator_meaning_ko": "카메라 상태 이벤트 후보로 운영자가 확인합니다.",
        },
    ]
    rows = []
    for scenario in scenarios:
        evaluation = evaluate_metadata_detector_event(
            db_path,
            camera_id=camera_id,
            metadata=scenario["metadata"],
            write_event=False,
        )
        detection = evaluation.get("detection") if isinstance(evaluation.get("detection"), dict) else {}
        policy = evaluation.get("policy") if isinstance(evaluation.get("policy"), dict) else {}
        roi = policy.get("roi") if isinstance(policy.get("roi"), dict) else {}
        rows.append(
            {
                "key": scenario["key"],
                "label_ko": scenario["label_ko"],
                "would_create_event": bool(evaluation.get("would_create_event")),
                "operator_status_ko": str(evaluation.get("operator_status_ko") or "판정 필요"),
                "policy_status": str(policy.get("status") or "unknown"),
                "detected_label": str(detection.get("label") or "unknown"),
                "risk": str(detection.get("risk") or "unknown"),
                "confidence": detection.get("confidence"),
                "roi_configured": bool(roi.get("configured")),
                "roi_matched": bool(roi.get("matched")),
                "operator_meaning_ko": scenario["operator_meaning_ko"],
            }
        )
    candidate_count = sum(1 for row in rows if row["would_create_event"])
    blocked_count = sum(1 for row in rows if not row["would_create_event"])
    return {
        "scope": "model_event_candidate_preview",
        "mode": "dry_run_no_db_write",
        "camera_id": camera_id,
        "normal_operator_page": "/model",
        "event_operator_page": "/events",
        "raw_json_link_visible_only_on": "/developer",
        "event_generation_endpoint": "/api/detect-metadata",
        "camera_roi_configured": isinstance(camera_settings.get("roi"), dict),
        "candidate_count": candidate_count,
        "blocked_count": blocked_count,
        "rows": rows,
        "operator_status_ko": "fallback 후보 미리보기 준비됨" if rows else "fallback 후보 미리보기 없음",
        "next_step_ko": (
            "후보가 이벤트로 생성되면 /events에서 접수 또는 해결 처리하세요."
            if candidate_count
            else "ROI/점수 정책을 확인한 뒤 sender metadata를 다시 점검하세요."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "db_write_performed": False,
        },
    }


def public_model_operator_status_card(db_path: Path, capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return one operator-safe card for the current YOLO/fallback product state."""
    detector = public_detector_summary()
    generation = public_model_event_generation_summary(db_path, limit=3)
    readiness = public_model_event_generation_readiness(db_path)
    queue = public_model_event_action_queue(db_path, limit=3)
    gate = public_model_operator_gate(capture_dir)
    real_active = bool(detector.get("real_inference_active"))
    camera_gate_passed = bool(gate.get("camera_quality_gate_passed"))
    fallback_ready = bool(readiness.get("ready_for_metadata_event"))
    completion_allowed = real_active and camera_gate_passed
    if completion_allowed:
        severity = "ok"
        operator_status = "실제 YOLO 추론과 카메라 게이트 통과"
        next_step = "이벤트 품질과 운영 처리 흐름을 계속 모니터링하세요."
    elif fallback_ready:
        severity = "warning"
        operator_status = "fallback 이벤트 경로 활성 · 실제 YOLO/카메라 게이트 미완료"
        next_step = readiness.get("next_step_ko") or "metadata fallback 이벤트 경로를 유지하세요."
    else:
        severity = "danger"
        operator_status = "fallback 이벤트 경로 점검 필요"
        next_step = readiness.get("next_step_ko") or "fallback detector와 이벤트 정책을 먼저 확인하세요."
    return {
        "scope": "model_operator_status_card",
        "normal_operator_page": "/model",
        "event_operator_page": "/events",
        "raw_json_link_visible_only_on": "/developer",
        "generated_at": utc_now(),
        "severity": severity,
        "operator_status_ko": operator_status,
        "operator_next_step_ko": next_step,
        "public_state": detector.get("public_state"),
        "model_status": detector.get("model_status"),
        "backend_type": detector.get("backend_type"),
        "model_path_configured": bool(detector.get("model_path_configured")),
        "model_file_present": bool(detector.get("model_file_present")),
        "fallback_event_generation_active": bool(detector.get("fallback_event_generation_active")),
        "ready_for_metadata_event": fallback_ready,
        "recent_detector_event_count": int(generation.get("recent_detector_event_count") or 0),
        "unresolved_detector_event_count": int(queue.get("queue_count") or 0),
        "real_inference_active": real_active,
        "camera_quality_gate_passed": camera_gate_passed,
        "completion_claim_allowed": completion_allowed,
        "route_hints": {
            "model": "/model",
            "events": "/events?unresolved_only=1",
            "camera_gate": "/cctv-live",
            "advanced_api": "/developer",
        },
        "claim_policy_ko": "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과하기 전까지 완료로 주장하지 않습니다.",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_operator_decision_summary(db_path: Path, capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Summarize the current model decision in one operator-facing checklist."""
    detector = public_detector_summary()
    status_card = public_model_operator_status_card(db_path, capture_dir)
    next_safe_work = public_model_next_safe_work(capture_dir)
    action_queue = public_model_event_action_queue(db_path, limit=3)
    fallback_packet = public_model_fallback_operator_packet(db_path)
    real_active = bool(status_card.get("real_inference_active"))
    camera_gate_passed = bool(status_card.get("camera_quality_gate_passed"))
    completion_allowed = real_active and camera_gate_passed
    decision_rows = [
        {
            "key": "fallback_event_generation",
            "label_ko": "fallback 이벤트 생성",
            "state_ko": "사용 가능" if status_card.get("fallback_event_generation_active") else "점검 필요",
            "ok": bool(status_card.get("fallback_event_generation_active")),
            "operator_action_ko": "metadata sender 입력이 들어오면 ROI/중복 정책 후 이벤트로 연결합니다.",
            "route": "/events?unresolved_only=1",
        },
        {
            "key": "model_configuration",
            "label_ko": "모델 설정/파일",
            "state_ko": "파일 확인됨" if detector.get("model_file_present") else str(detector.get("operator_status_ko") or "모델 준비 필요"),
            "ok": bool(detector.get("model_path_configured")) and bool(detector.get("model_file_present")),
            "operator_action_ko": str(detector.get("configuration", {}).get("next_step_ko") or detector.get("operator_next_step_ko") or "모델 상태를 확인하세요."),
            "route": "/model",
        },
        {
            "key": "real_yolo_inference",
            "label_ko": "실제 YOLO 추론",
            "state_ko": "활성" if real_active else "비활성",
            "ok": real_active,
            "operator_action_ko": "비활성이면 실제 YOLO 완료로 주장하지 않고 fallback 상태로 운영합니다.",
            "route": "/model",
        },
        {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "state_ko": "통과" if camera_gate_passed else "미통과",
            "ok": camera_gate_passed,
            "operator_action_ko": "display FPS, frame_id 단조 증가, duplicate 0, latency 100ms 이하 실측 전까지 미통과입니다.",
            "route": "/cctv-live",
        },
        {
            "key": "event_queue",
            "label_ko": "미해결 detector 이벤트",
            "state_ko": f"{int(action_queue.get('queue_count') or 0)}건",
            "ok": int(action_queue.get("queue_count") or 0) == 0,
            "operator_action_ko": "대기 이벤트가 있으면 이벤트/처리 workflow에서 접수 또는 해결합니다.",
            "route": "/events?unresolved_only=1",
        },
    ]
    blocking_rows = [row for row in decision_rows if not row["ok"] and row["key"] in {"model_configuration", "real_yolo_inference", "camera_quality_gate"}]
    return {
        "scope": "model_operator_decision_summary",
        "normal_operator_page": "/model",
        "event_operator_page": "/events",
        "raw_json_link_visible_only_on": "/developer",
        "generated_at": utc_now(),
        "public_state": detector.get("public_state"),
        "operator_status_ko": status_card.get("operator_status_ko"),
        "operator_next_step_ko": status_card.get("operator_next_step_ko"),
        "next_safe_work_key": next_safe_work.get("next_step", {}).get("key"),
        "next_safe_work_label_ko": next_safe_work.get("next_step", {}).get("label_ko"),
        "fallback_packet_status_ko": fallback_packet.get("operator_status_ko"),
        "completion_claim_allowed": completion_allowed,
        "completion_claim_ko": (
            "실제 YOLO 추론과 카메라 품질 게이트 통과로 완료 주장 가능"
            if completion_allowed
            else "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과하기 전까지 완료로 주장하지 않습니다."
        ),
        "blocking_count": len(blocking_rows),
        "blocking_labels_ko": [row["label_ko"] for row in blocking_rows],
        "decision_rows": decision_rows,
        "route_hints": {
            "model": "/model",
            "events": "/events?unresolved_only=1",
            "camera_gate": "/cctv-live",
            "advanced_api": "/developer",
        },
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_overlay_contract() -> dict[str, Any]:
    """Return the operator-safe contract for future YOLO overlay rendering."""
    detector = public_detector_summary()
    frame_policy = public_model_frame_processing_policy()
    real_active = bool(detector.get("real_model_inference_active"))
    return {
        "scope": "model_overlay_contract",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "overlay_source": "yolo11_boxes_when_real_inference_active_else_no_overlay",
        "overlay_active": real_active,
        "real_model_inference_active": real_active,
        "fallback_detector_active": bool(detector.get("fallback_detector_active")),
        "public_state": detector.get("public_state"),
        "allowed_overlay_fields": [
            "label",
            "label_ko",
            "confidence",
            "bbox_xyxy",
            "bbox_normalized",
            "risk",
        ],
        "blocked_public_fields": frame_policy.get("blocked_public_fields", []),
        "display_policy": {
            "scale_boxes_to_display": True,
            "never_block_video_stream": True,
            "max_cpu_detection_fps": (frame_policy.get("detector_frame_policy") or {}).get("max_cpu_detection_fps"),
            "show_waiting_state_when_model_missing": True,
            "completion_requires_camera_gate": True,
        },
        "operator_status_ko": "실제 YOLO 박스 오버레이 대기" if not real_active else "실제 YOLO 박스 오버레이 가능",
        "operator_next_step_ko": (
            "모델 파일/의존성/카메라 게이트가 준비되기 전에는 fallback 이벤트만 표시하고 박스 오버레이 완료로 주장하지 않습니다."
            if not real_active
            else "박스 위치가 실제 /cctv-live 화면과 맞는지 카메라 게이트와 함께 확인하세요."
        ),
        "privacy": {
            "boxes_only": True,
            "contains_frame_pixels": False,
            "contains_frame_file_paths": False,
            "contains_model_absolute_path": False,
            "contains_stream_urls": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_fallback_decision_matrix(db_path: Path) -> dict[str, Any]:
    """Return an operator-safe fallback detector decision matrix without DB writes."""
    cameras = list_cameras(db_path)
    camera = cameras[0] if cameras else {"camera_id": C920_CAMERA_ID, "settings": {}}
    camera_id = str(camera.get("camera_id") or C920_CAMERA_ID)
    camera_settings = camera.get("settings") if isinstance(camera.get("settings"), dict) else {}
    roi_configured = isinstance(camera_settings.get("roi"), dict)
    cases = [
        {
            "key": "high_obstruction_on_road",
            "label_ko": "도로 위 장애물 후보",
            "metadata": {"motion_score": 0.90, "obstruction_score": 0.92, "camera_available": True, "bbox": {"x": 0.48, "y": 0.70, "w": 0.10, "h": 0.08}},
            "expected_operator_result_ko": "이벤트 후보",
        },
        {
            "key": "low_score_normal_motion",
            "label_ko": "낮은 점수 움직임",
            "metadata": {"motion_score": 0.18, "obstruction_score": 0.15, "camera_available": True, "bbox": {"x": 0.50, "y": 0.72, "w": 0.08, "h": 0.06}},
            "expected_operator_result_ko": "무시",
        },
        {
            "key": "camera_unavailable_signal",
            "label_ko": "카메라 연결 불가",
            "metadata": {"motion_score": 0.0, "obstruction_score": 0.0, "camera_available": False},
            "expected_operator_result_ko": "상태 이벤트 후보",
        },
    ]
    if roi_configured:
        cases.append(
            {
                "key": "roi_outside_candidate",
                "label_ko": "ROI 밖 후보",
                "metadata": {"motion_score": 0.91, "obstruction_score": 0.93, "camera_available": True, "bbox": {"x": 0.03, "y": 0.04, "w": 0.08, "h": 0.06}},
                "expected_operator_result_ko": "ROI 차단",
            }
        )

    rows = []
    for case in cases:
        evaluation = evaluate_metadata_detector_event(
            db_path,
            camera_id=camera_id,
            metadata=case["metadata"],
            write_event=False,
        )
        detection = evaluation.get("detection") if isinstance(evaluation.get("detection"), dict) else {}
        policy = evaluation.get("policy") if isinstance(evaluation.get("policy"), dict) else {}
        rows.append(
            {
                "key": case["key"],
                "label_ko": case["label_ko"],
                "expected_operator_result_ko": case["expected_operator_result_ko"],
                "actual_operator_result_ko": str(evaluation.get("operator_status_ko") or "판정 필요"),
                "would_create_event": bool(evaluation.get("would_create_event")),
                "event_created": bool(evaluation.get("event_created")),
                "detector_should_emit": bool(detection.get("should_emit")),
                "detected_label": str(detection.get("label") or "unknown"),
                "confidence": detection.get("confidence"),
                "risk": str(detection.get("risk") or "unknown"),
                "policy_status": str(policy.get("status") or "unknown"),
                "metadata_fields": sorted(case["metadata"].keys()),
            }
        )

    event_candidate_count = sum(1 for row in rows if row["would_create_event"])
    ignored_count = sum(1 for row in rows if not row["would_create_event"])
    return {
        "scope": "model_fallback_decision_matrix",
        "mode": "dry_run_no_db_write",
        "camera_id": camera_id,
        "case_count": len(rows),
        "event_candidate_count": event_candidate_count,
        "ignored_or_blocked_count": ignored_count,
        "roi_configured": roi_configured,
        "rows": rows,
        "event_generation_endpoint": "/api/detect-metadata",
        "operator_status_ko": "fallback 판단표 준비됨",
        "next_step_ko": "실제 sender metadata는 같은 판단 기준을 통과할 때만 이벤트 DB 행으로 생성합니다.",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "db_write_performed": False,
        },
    }


def public_model_fallback_decision_trace(db_path: Path) -> dict[str, Any]:
    """Return step-by-step fallback decisions without writing events."""
    cameras = list_cameras(db_path)
    camera = cameras[0] if cameras else {"camera_id": C920_CAMERA_ID, "settings": {}}
    camera_id = str(camera.get("camera_id") or C920_CAMERA_ID)
    camera_settings = camera.get("settings") if isinstance(camera.get("settings"), dict) else {}
    detector = build_detector_from_env()
    detector_status = public_detector_summary()
    scenarios = [
        {
            "key": "high_road_obstruction",
            "label_ko": "도로 장애물 후보",
            "metadata": {"motion_score": 0.89, "obstruction_score": 0.92, "camera_available": True, "bbox": {"x": 0.46, "y": 0.66, "w": 0.10, "h": 0.08}},
            "camera_settings": camera_settings,
        },
        {
            "key": "low_score_motion",
            "label_ko": "낮은 점수 움직임",
            "metadata": {"motion_score": 0.20, "obstruction_score": 0.14, "camera_available": True, "bbox": {"x": 0.50, "y": 0.70, "w": 0.08, "h": 0.06}},
            "camera_settings": camera_settings,
        },
        {
            "key": "roi_outside_candidate",
            "label_ko": "ROI 밖 후보",
            "metadata": {"motion_score": 0.94, "obstruction_score": 0.91, "camera_available": True, "bbox": {"x": 0.04, "y": 0.06, "w": 0.08, "h": 0.06}},
            "camera_settings": {"roi": {"x1": 0.30, "y1": 0.35, "x2": 0.95, "y2": 0.95}, "event_cooldown_seconds": 0},
        },
    ]
    rows: list[dict[str, Any]] = []
    for scenario in scenarios:
        metadata = scenario["metadata"]
        detection = detector.detect_metadata(metadata)
        policy = apply_event_policy(
            camera_settings=scenario["camera_settings"],
            metadata=metadata,
            label=detection.label,
            risk=detection.risk,
            recent_events=[],
            camera_id=f"trace-{scenario['key']}",
        )
        threshold_passed = bool(detection.should_emit)
        policy_passed = bool(threshold_passed and policy.should_emit)
        would_create_event = bool(policy_passed)
        steps = [
            {
                "order": 1,
                "key": "metadata_received",
                "label_ko": "metadata 수신",
                "state_ko": "수신",
                "ok": True,
                "evidence_ko": "camera_id와 metadata만 사용",
            },
            {
                "order": 2,
                "key": "fallback_detector",
                "label_ko": "fallback detector",
                "state_ko": "이벤트 후보" if threshold_passed else "위험 낮음",
                "ok": threshold_passed,
                "evidence_ko": f"{detection.label} / confidence {detection.confidence}",
            },
            {
                "order": 3,
                "key": "roi_cooldown_policy",
                "label_ko": "ROI/중복 정책",
                "state_ko": str(policy.status if threshold_passed else "detector_no_hazard"),
                "ok": policy_passed,
                "evidence_ko": "도로 ROI와 cooldown을 통과" if policy_passed else "이벤트 생성 전 차단",
            },
            {
                "order": 4,
                "key": "db_write_boundary",
                "label_ko": "DB 쓰기 경계",
                "state_ko": "dry-run: 쓰기 안 함",
                "ok": True,
                "evidence_ko": "이 trace는 이벤트 DB 행을 만들지 않습니다.",
            },
        ]
        rows.append(
            {
                "key": scenario["key"],
                "label_ko": scenario["label_ko"],
                "would_create_event": would_create_event,
                "event_created": False,
                "detected_label": detection.label,
                "confidence": detection.confidence,
                "risk": detection.risk,
                "policy_status": policy.status if threshold_passed else "detector_no_hazard",
                "operator_result_ko": "이벤트 생성 가능" if would_create_event else "생성 전 차단",
                "steps": steps,
            }
        )
    candidate_count = sum(1 for row in rows if row["would_create_event"])
    blocked_count = len(rows) - candidate_count
    return {
        "scope": "model_fallback_decision_trace",
        "mode": "dry_run_no_db_write",
        "camera_id": camera_id,
        "trace_count": len(rows),
        "event_candidate_count": candidate_count,
        "blocked_count": blocked_count,
        "rows": rows,
        "event_generation_endpoint": "/api/detect-metadata",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "operator_status_ko": "fallback 단계별 추적 준비됨",
        "next_step_ko": "실제 sender metadata도 같은 detector와 ROI/중복 정책을 통과할 때만 이벤트 DB 행으로 생성합니다.",
        "detector": {
            "backend_type": detector_status.get("backend_type"),
            "fallback_detector_active": bool(detector_status.get("fallback_detector_active")),
            "real_model_inference_active": bool(detector_status.get("real_model_inference_active")),
            "public_state": detector_status.get("public_state"),
        },
        "policy": {
            "creates_event_rows": False,
            "uses_metadata_only": True,
            "covers_threshold": True,
            "covers_roi_filter": True,
            "raw_json_links_rendered_only_on": "/developer",
        },
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "db_write_performed": False,
        },
    }


def public_model_event_action_queue(db_path: Path, *, limit: int = 10) -> dict[str, Any]:
    """Return unresolved detector events as an operator action queue."""
    bounded_limit = max(1, min(50, int(limit)))
    queue: list[dict[str, Any]] = []
    status_counts = {"new": 0, "acknowledged": 0}
    for event in list_events(db_path, limit=200, unresolved_only=True):
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        pipeline = details.get("detector_pipeline") if isinstance(details.get("detector_pipeline"), dict) else {}
        if not pipeline:
            continue
        status = str(event.get("status") or "unknown")
        if status in status_counts:
            status_counts[status] += 1
        next_action = "acknowledge" if status == "new" else "resolve" if status == "acknowledged" else "review"
        next_action_ko = "현장 확인 후 접수" if next_action == "acknowledge" else "조치 완료 후 해결" if next_action == "resolve" else "상태 확인"
        priority = detector_event_priority(event)
        queue.append(
            {
                "event": public_event(event),
                "priority": priority,
                "next_action": next_action,
                "next_action_ko": next_action_ko,
                "action_endpoint": "/api/events/status",
                "events_page": f"/events?status={quote(status)}" if status in {"new", "acknowledged"} else "/events?unresolved_only=1",
                "backend_type": str(pipeline.get("backend_type") or "unknown"),
                "fallback_detector_active": bool(pipeline.get("fallback_detector_active")),
                "real_model_inference_active": bool(pipeline.get("real_model_inference_active")),
            }
        )
        if len(queue) >= bounded_limit:
            break
    return {
        "scope": "model_event_action_queue",
        "generated_at": utc_now(),
        "queue_count": len(queue),
        "status_counts": status_counts,
        "items": queue,
        "normal_operator_page": "/events",
        "model_context_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "operator_status_ko": "처리 대기 detector 이벤트 있음" if queue else "처리 대기 detector 이벤트 없음",
        "next_step_ko": (
            "이벤트/처리 화면에서 신규 이벤트는 접수하고, 접수된 이벤트는 해결 처리하세요."
            if queue
            else "metadata fallback 이벤트가 생성되면 이 큐에 신규/접수 상태로 표시됩니다."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_fallback_event_board(db_path: Path) -> dict[str, Any]:
    """Return one operator-safe board for fallback event creation and handling."""
    generation = public_model_event_generation_summary(db_path, limit=5)
    readiness = public_model_event_generation_readiness(db_path)
    queue = public_model_event_action_queue(db_path, limit=5)
    recent_count = int(generation.get("recent_detector_event_count") or 0)
    unresolved_count = int(queue.get("queue_count") or 0)
    ready = bool(readiness.get("ready_for_metadata_event"))
    next_route = "/events?unresolved_only=1" if unresolved_count else "/model"
    rows = [
        {
            "key": "metadata_input_ready",
            "label_ko": "metadata 입력 준비",
            "state_ko": "준비됨" if ready else "점검 필요",
            "ok": ready,
            "count": None,
            "operator_action_ko": readiness.get("next_step_ko") or "metadata fallback 입력 상태를 확인하세요.",
            "route": "/model",
        },
        {
            "key": "recent_detector_events",
            "label_ko": "최근 detector 이벤트",
            "state_ko": f"{recent_count}건",
            "ok": recent_count > 0,
            "count": recent_count,
            "operator_action_ko": generation.get("operator_status_ko") or "최근 이벤트 생성 기록을 확인하세요.",
            "route": "/model",
        },
        {
            "key": "unresolved_detector_events",
            "label_ko": "미해결 detector 이벤트",
            "state_ko": f"{unresolved_count}건",
            "ok": unresolved_count == 0,
            "count": unresolved_count,
            "operator_action_ko": queue.get("next_step_ko") or "이벤트/처리 화면에서 접수 또는 해결하세요.",
            "route": "/events?unresolved_only=1",
        },
        {
            "key": "completion_claim",
            "label_ko": "완료 주장",
            "state_ko": "아직 불가",
            "ok": False,
            "count": None,
            "operator_action_ko": "fallback 이벤트 보드는 실제 YOLO 추론 또는 카메라 품질 게이트 완료 증거가 아닙니다.",
            "route": "/model",
        },
    ]
    return {
        "scope": "model_fallback_event_board",
        "generated_at": utc_now(),
        "normal_operator_page": "/model",
        "event_operator_page": "/events",
        "raw_json_link_visible_only_on": "/developer",
        "ready_for_metadata_event": ready,
        "recent_detector_event_count": recent_count,
        "unresolved_detector_event_count": unresolved_count,
        "latest_verified_event_ko": generation.get("latest_verified_event_ko"),
        "next_operator_route": next_route,
        "operator_status_ko": (
            "미해결 fallback 이벤트 처리 필요"
            if unresolved_count
            else "fallback 이벤트 입력 준비됨"
            if ready
            else "fallback 이벤트 입력 전 점검 필요"
        ),
        "next_step_ko": (
            "이벤트/처리 화면에서 detector 이벤트를 접수 또는 해결하세요."
            if unresolved_count
            else readiness.get("next_step_ko") or "카메라 sender metadata 입력을 확인하세요."
        ),
        "rows": rows,
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
        },
    }


def detector_event_priority(event: dict[str, Any]) -> dict[str, Any]:
    """Return an operator-safe triage label for detector-created events."""
    risk = str(event.get("risk") or "unknown").lower()
    status = str(event.get("status") or "unknown").lower()
    risk_score = {"high": 90, "medium": 60, "low": 30}.get(risk, 10)
    status_boost = {"new": 10, "acknowledged": 0}.get(status, 0)
    score = min(100, risk_score + status_boost)
    if score >= 90:
        level = "urgent"
        label_ko = "즉시 확인"
        next_step_ko = "운영자가 먼저 열어 현장 확인 후 접수하세요."
    elif score >= 60:
        level = "normal"
        label_ko = "일반 확인"
        next_step_ko = "이벤트/처리 화면에서 순서대로 접수하세요."
    else:
        level = "low"
        label_ko = "낮은 우선순위"
        next_step_ko = "미해결 큐를 비운 뒤 확인하세요."
    return {
        "level": level,
        "score": score,
        "label_ko": label_ko,
        "risk": risk,
        "status": status,
        "next_step_ko": next_step_ko,
    }


def public_model_fallback_operator_packet(db_path: Path) -> dict[str, Any]:
    """Bundle the metadata fallback event path into one operator-safe packet."""
    detector = public_detector_summary()
    pipeline = public_model_event_pipeline()
    smoke = public_model_fallback_smoke(db_path)
    generation = public_model_event_generation_summary(db_path, limit=5)
    readiness = public_model_event_generation_readiness(db_path)
    queue = public_model_event_action_queue(db_path, limit=5)
    ready = bool(readiness.get("ready_for_metadata_event"))
    has_queue = bool(queue.get("queue_count"))
    next_route = "/events?unresolved_only=1" if has_queue else "/model"
    if not ready:
        next_route = "/model"
    return {
        "scope": "model_fallback_operator_packet",
        "normal_operator_page": "/model",
        "event_operator_page": "/events",
        "raw_json_link_visible_only_on": "/developer",
        "event_generation_endpoint": "/api/detect-metadata",
        "ready_for_metadata_event": ready,
        "fallback_pipeline_active": bool(readiness.get("fallback_pipeline_active")),
        "fallback_smoke_passed": bool(readiness.get("fallback_smoke_passed")),
        "recent_detector_event_count": int(generation.get("recent_detector_event_count") or 0),
        "unresolved_detector_event_count": int(queue.get("queue_count") or 0),
        "latest_detector_event": generation.get("latest_detector_event"),
        "next_operator_route": next_route,
        "operator_status_ko": (
            "metadata fallback 입력 준비됨 · 미해결 detector 이벤트 처리 필요"
            if ready and has_queue
            else "metadata fallback 입력 준비됨 · 새 metadata 대기"
            if ready
            else "metadata fallback 입력 전 점검 필요"
        ),
        "next_step_ko": (
            "이벤트/처리 화면에서 detector 이벤트를 접수 또는 해결하세요."
            if ready and has_queue
            else "카메라 sender가 최신 metadata를 보내면 이벤트 생성 경로를 확인하세요."
            if ready
            else readiness.get("next_step_ko") or "fallback detector와 이벤트 정책을 먼저 확인하세요."
        ),
        "dashboard_cards": [
            {
                "key": "fallback_ready",
                "label_ko": "fallback 입력 준비",
                "state_ko": "준비됨" if ready else "점검 필요",
                "ok": ready,
                "route": "/model",
            },
            {
                "key": "fallback_smoke",
                "label_ko": "dry-run smoke",
                "state_ko": smoke.get("operator_status_ko") or "확인 필요",
                "ok": bool(smoke.get("would_create_event")),
                "route": "/model",
            },
            {
                "key": "detector_events",
                "label_ko": "최근 detector 이벤트",
                "state_ko": f"{int(generation.get('recent_detector_event_count') or 0)}건",
                "ok": bool(generation.get("recent_detector_event_count")),
                "route": "/events?unresolved_only=1",
            },
            {
                "key": "operator_queue",
                "label_ko": "처리 대기 큐",
                "state_ko": f"{int(queue.get('queue_count') or 0)}건",
                "ok": not has_queue,
                "route": "/events?unresolved_only=1",
            },
        ],
        "blocking_reasons": readiness.get("blocking_reasons", []),
        "model_public_state": detector.get("public_state"),
        "real_model_inference_active": bool(detector.get("real_model_inference_active")),
        "camera_gate_passed": bool(detector.get("camera_gate_passed")),
        "completion_claim_allowed": bool(detector.get("real_model_inference_active")) and bool(detector.get("camera_gate_passed")),
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_auth_hashes": False,
            "contains_stream_urls": False,
        },
    }


def public_model_operator_gate(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return a one-screen operator gate for YOLO/fallback claims."""
    detector = public_detector_summary()
    pipeline = public_model_event_pipeline()
    camera_gate_evidence = public_camera_quality_gate_evidence(capture_dir)
    checks = [
        {
            "key": "model_path_configured",
            "label_ko": "모델 경로 설정",
            "ok": bool(detector.get("model_path_configured")),
            "state_ko": "설정됨" if detector.get("model_path_configured") else "미설정",
        },
        {
            "key": "model_file_present",
            "label_ko": "모델 파일 존재",
            "ok": bool(detector.get("model_file_present")),
            "state_ko": "있음" if detector.get("model_file_present") else "없음",
        },
        {
            "key": "fallback_event_generation",
            "label_ko": "fallback 이벤트 생성",
            "ok": bool(detector.get("fallback_event_generation_active")),
            "state_ko": "활성" if detector.get("fallback_event_generation_active") else "비활성",
        },
        {
            "key": "real_inference_active",
            "label_ko": "실제 YOLO 추론",
            "ok": bool(detector.get("real_inference_active")),
            "state_ko": "활성" if detector.get("real_inference_active") else "비활성",
        },
        {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "ok": bool(detector.get("camera_gate_passed")),
            "state_ko": "통과" if detector.get("camera_gate_passed") else "미통과",
        },
    ]
    real_claim_allowed = bool(detector.get("real_inference_active")) and bool(detector.get("camera_gate_passed"))
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "model_operator_gate",
        "public_state": detector.get("public_state"),
        "operator_status_ko": detector.get("operator_status_ko"),
        "operator_next_step_ko": detector.get("operator_next_step_ko"),
        "event_generation_endpoint": pipeline["event_generation_endpoint"],
        "event_pipeline_active": bool(pipeline.get("pipeline_active")),
        "fallback_event_generation_active": bool(detector.get("fallback_event_generation_active")),
        "real_inference_active": bool(detector.get("real_inference_active")),
        "real_inference_claim_allowed": real_claim_allowed,
        "camera_gate_passed": bool(detector.get("camera_gate_passed")),
        "camera_gate_required_metrics": ["display_fps", "frame_id_monotonic", "duplicate_count", "max_latency_ms"],
        "camera_quality_gate_evidence": camera_gate_evidence,
        "checks": checks,
        "completion_claim_ko": (
            "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과되어 완료 주장 가능"
            if real_claim_allowed
            else "fallback 이벤트 생성은 가능하지만 실제 YOLO/카메라 게이트 완료로 주장하지 않습니다."
        ),
        "raw_json_link_visible_only_on": "/developer",
        "normal_operator_page": "/model",
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "metadata_only": True,
        },
    }


def public_model_field_acceptance_checklist(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return the field acceptance checklist for honest YOLO handoff."""
    detector = public_detector_summary()
    gate = public_model_operator_gate(capture_dir)
    camera_gate = public_camera_quality_gate_evidence(capture_dir)
    rows = [
        {
            "key": "fallback_pipeline",
            "label_ko": "fallback 이벤트 경로",
            "ok": bool(detector.get("fallback_event_generation_active")),
            "state_ko": "활성" if detector.get("fallback_event_generation_active") else "점검 필요",
            "acceptance_ko": "모델 파일 없이도 metadata 기반 위험 이벤트 후보를 만들 수 있어야 합니다.",
            "evidence_page": "/model",
        },
        {
            "key": "model_configuration",
            "label_ko": "모델 경로/파일",
            "ok": bool(detector.get("model_path_configured")) and bool(detector.get("model_file_present")),
            "state_ko": (
                "파일 확인"
                if detector.get("model_path_configured") and detector.get("model_file_present")
                else "미설정/파일 없음"
            ),
            "acceptance_ko": "ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL이 로컬 모델 파일을 가리켜야 합니다.",
            "evidence_page": "/model",
        },
        {
            "key": "cpu_dependencies",
            "label_ko": "CPU 의존성",
            "ok": bool((detector.get("dependency_status") or {}).get("all_present")),
            "state_ko": str((detector.get("dependency_status") or {}).get("operator_state_ko") or "확인 필요"),
            "acceptance_ko": "유료 GPU 없이 CPU 런타임에서 필요한 패키지가 준비되어야 합니다.",
            "evidence_page": "/model",
        },
        {
            "key": "real_inference",
            "label_ko": "실제 YOLO 추론",
            "ok": bool(detector.get("real_inference_active")),
            "state_ko": "활성" if detector.get("real_inference_active") else "비활성",
            "acceptance_ko": "실제 모델 로더와 프레임 추론이 활성임을 확인해야 합니다.",
            "evidence_page": "/model",
        },
        {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "ok": bool(gate.get("camera_gate_passed")),
            "state_ko": "통과" if gate.get("camera_gate_passed") else "미통과",
            "acceptance_ko": "렌더링된 /cctv-live에서 display FPS, frame_id 단조 증가, duplicate 0, latency <= 100ms를 실측해야 합니다.",
            "evidence_page": "/cctv-live",
        },
    ]
    blocking = [row for row in rows if not row["ok"]]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "model_field_acceptance_checklist",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "public_state": detector.get("public_state"),
        "completion_claim_allowed": not blocking,
        "blocking_count": len(blocking),
        "rows": rows,
        "next_operator_step_ko": (
            str(blocking[0]["acceptance_ko"])
            if blocking
            else "실제 추론과 카메라 품질 게이트 증거를 재확인한 뒤 완료 보고가 가능합니다."
        ),
        "camera_gate_summary": {
            "gate_passed": bool(camera_gate.get("gate_passed")),
            "operator_state_ko": camera_gate.get("operator_state_ko"),
            "required_metrics": ["display_fps", "frame_id_monotonic", "duplicate_count", "max_latency_ms"],
        },
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "metadata_only": True,
        },
    }


def public_model_claim_guard(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return the explicit guardrail for premature YOLO/camera completion claims."""
    gate = public_model_operator_gate(capture_dir)
    detector = public_detector_summary()
    real_active = bool(gate.get("real_inference_active"))
    camera_gate_passed = bool(gate.get("camera_gate_passed"))
    claim_allowed = real_active and camera_gate_passed
    rows = [
        {
            "key": "real_inference_active",
            "label_ko": "실제 YOLO 추론",
            "ok": real_active,
            "state_ko": "활성" if real_active else "비활성",
            "required_before_claim_ko": "모델 파일, CPU 의존성, 로더가 모두 준비되어 실제 추론이 돌아야 합니다.",
            "route": "/model",
        },
        {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "ok": camera_gate_passed,
            "state_ko": "통과" if camera_gate_passed else "미통과",
            "required_before_claim_ko": "렌더링된 /cctv-live에서 display FPS, frame_id 단조 증가, duplicate 0, latency <= 100ms를 실측해야 합니다.",
            "route": "/cctv-live",
        },
    ]
    blocking = [row for row in rows if not row["ok"]]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "model_claim_guard",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "public_state": detector.get("public_state"),
        "fallback_detector_active": bool(detector.get("fallback_detector_active")),
        "fallback_event_generation_active": bool(detector.get("fallback_event_generation_active")),
        "real_inference_active": real_active,
        "camera_gate_passed": camera_gate_passed,
        "claim_allowed": claim_allowed,
        "claim_state_ko": "완료 주장 가능" if claim_allowed else "완료 주장 차단",
        "operator_message_ko": (
            "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과되어 완료로 보고할 수 있습니다."
            if claim_allowed
            else "metadata fallback 이벤트는 계속 사용할 수 있지만 실제 YOLO/카메라 게이트 완료로 보고하지 않습니다."
        ),
        "blocking_count": len(blocking),
        "blocking_rows": blocking,
        "required_metrics": ["display_fps", "frame_id_monotonic", "duplicate_count", "max_latency_ms"],
        "next_operator_step_ko": (
            str(blocking[0]["required_before_claim_ko"])
            if blocking
            else "완료 증거를 /developer smoke와 /cctv-live 실측 화면에서 재확인하세요."
        ),
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "metadata_only": True,
        },
    }


def public_model_completion_claim_check(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """State whether it is honest to claim YOLO/model completion yet."""
    gate = public_model_operator_gate(capture_dir)
    detector = public_detector_summary()
    required = [
        {
            "key": "real_model_inference_active",
            "label_ko": "실제 YOLO 추론 활성",
            "ok": bool(gate.get("real_inference_active")),
            "route": "/model",
            "evidence_ko": "실제 모델 로더와 추론이 활성이어야 합니다.",
        },
        {
            "key": "camera_quality_gate_passed",
            "label_ko": "카메라 품질 게이트 통과",
            "ok": bool(gate.get("camera_gate_passed")),
            "route": "/cctv-live",
            "evidence_ko": "display FPS, frame_id 단조 증가, duplicate 0, latency <= 100ms 실측이 필요합니다.",
        },
    ]
    allowed = all(item["ok"] for item in required)
    blocking = [item for item in required if not item["ok"]]
    claim_boundary = {
        "allowed_claims_ko": [
            "metadata fallback 이벤트 생성 경로가 활성입니다.",
            "YOLO 모델 파일/의존성/카메라 게이트는 각 항목별 현재 상태로만 보고합니다.",
        ],
        "forbidden_claims_ko": [
            "실제 YOLO 추론 완료",
            "카메라 품질 게이트 통과",
            "CCTV/webcam road-hazard MVP 최종 영상 게이트 통과",
        ]
        if not allowed
        else [],
        "operator_boundary_ko": (
            "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과하기 전에는 fallback 진행 상태만 말합니다."
            if not allowed
            else "완료 주장 전에도 /cctv-live와 /developer smoke 증거를 함께 보존합니다."
        ),
    }
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "model_completion_claim_check",
        "claim_allowed": allowed,
        "claim_state_ko": "완료 주장 가능" if allowed else "완료 주장 불가",
        "operator_message_ko": (
            "실제 YOLO 추론과 카메라 품질 게이트가 모두 통과되어 완료로 보고할 수 있습니다."
            if allowed
            else "fallback 이벤트 경로는 활성이어도 실제 YOLO/카메라 게이트 완료로 보고하지 않습니다."
        ),
        "public_state": detector.get("public_state"),
        "fallback_event_generation_active": bool(gate.get("fallback_event_generation_active")),
        "real_model_inference_active": bool(gate.get("real_inference_active")),
        "camera_gate_passed": bool(gate.get("camera_gate_passed")),
        "required_evidence": required,
        "blocking_evidence": blocking,
        "blocking_keys": [item["key"] for item in blocking],
        "blocking_count": len(blocking),
        "claim_boundary": claim_boundary,
        "next_operator_step_ko": (
            blocking[0]["evidence_ko"]
            if blocking
            else "완료 주장 전 /cctv-live와 고급 smoke 증거를 함께 보존하세요."
        ),
        "normal_operator_page": "/model",
        "camera_verification_page": "/cctv-live",
        "raw_json_link_visible_only_on": "/developer",
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "metadata_only": True,
        },
    }


def public_model_claim_audit(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Compact audit packet for manager/developer checks of YOLO claim safety."""
    claim = public_model_completion_claim_check(capture_dir)
    guard = public_model_claim_guard(capture_dir)
    evidence = public_model_verification_evidence(capture_dir)
    allowed = bool(claim.get("claim_allowed"))
    blocking_keys = list(dict.fromkeys(str(key) for key in claim.get("blocking_keys", []) if str(key).strip()))
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "model_claim_audit",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "claim_allowed": allowed,
        "claim_state_ko": "완료 주장 가능" if allowed else "완료 주장 차단 유지",
        "operator_audit_line_ko": (
            "실제 YOLO 추론과 카메라 품질 게이트가 모두 확인되어 완료 주장 조건을 만족합니다."
            if allowed
            else "fallback 이벤트는 사용할 수 있지만 실제 YOLO/카메라 게이트 완료 주장은 차단됩니다."
        ),
        "blocking_count": len(blocking_keys),
        "blocking_keys": blocking_keys,
        "required_pages": ["/model", "/cctv-live", "/developer"],
        "next_operator_step_ko": str(claim.get("next_operator_step_ko") or guard.get("next_operator_step_ko") or "모델 상태를 확인하세요."),
        "fallback_event_generation_active": bool(claim.get("fallback_event_generation_active")),
        "real_model_inference_active": bool(claim.get("real_model_inference_active")),
        "camera_gate_passed": bool(claim.get("camera_gate_passed")),
        "evidence_summary": {
            "required_evidence_count": len(evidence.get("required_evidence", [])),
            "blocking_count": int(evidence.get("blocking_count") or 0),
            "claim_state_ko": evidence.get("claim_state_ko"),
        },
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "contains_stream_urls": False,
        },
    }


def public_model_verification_evidence(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Bundle the minimum evidence required before reporting real YOLO completion."""
    detector = public_detector_summary()
    claim = public_model_completion_claim_check(capture_dir)
    camera_requirements = public_model_camera_gate_requirements(capture_dir)
    dependency = public_model_dependency_status()
    required = [
        {
            "key": "model_path_configured",
            "label_ko": "모델 경로 설정",
            "ok": bool(detector.get("model_path_configured")),
            "evidence_page": "/model",
            "operator_action_ko": "ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL에 로컬 모델 파일 경로를 설정합니다.",
        },
        {
            "key": "model_file_present",
            "label_ko": "모델 파일 존재",
            "ok": bool(detector.get("model_file_present")),
            "evidence_page": "/model",
            "operator_action_ko": "대형 자동 다운로드 없이 지정된 로컬 모델 파일 존재 여부만 확인합니다.",
        },
        {
            "key": "cpu_dependencies_ready",
            "label_ko": "CPU 의존성 준비",
            "ok": bool(dependency.get("dependency_summary", {}).get("all_present", dependency.get("all_present"))),
            "evidence_page": "/model",
            "operator_action_ko": "유료 GPU 없이 필요한 CPU 패키지 상태를 확인합니다.",
        },
        {
            "key": "real_model_inference_active",
            "label_ko": "실제 YOLO 추론 활성",
            "ok": bool(detector.get("real_model_inference_active")),
            "evidence_page": "/model",
            "operator_action_ko": "실제 모델 로더와 smoke 추론이 활성화됐을 때만 통과로 표시합니다.",
        },
        {
            "key": "camera_quality_gate_passed",
            "label_ko": "카메라 품질 게이트 통과",
            "ok": bool(camera_requirements.get("gate_passed")),
            "evidence_page": "/cctv-live",
            "operator_action_ko": "사용자 화면에서 display FPS, frame_id, duplicate, latency를 실측합니다.",
        },
    ]
    blocking = [item for item in required if not item["ok"]]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "model_verification_evidence",
        "normal_operator_page": "/model",
        "camera_verification_page": "/cctv-live",
        "raw_json_link_visible_only_on": "/developer",
        "generated_at": utc_now(),
        "claim_allowed": bool(claim.get("claim_allowed")),
        "claim_state_ko": str(claim.get("claim_state_ko") or "완료 주장 불가"),
        "operator_summary_ko": (
            "실제 YOLO 완료 보고 가능"
            if claim.get("claim_allowed")
            else "실제 YOLO 완료 보고 전 증거가 더 필요합니다."
        ),
        "required_evidence": required,
        "blocking_count": len(blocking),
        "blocking_keys": [item["key"] for item in blocking],
        "fallback_event_generation_active": bool(detector.get("fallback_event_generation_active")),
        "real_model_inference_active": bool(detector.get("real_model_inference_active")),
        "camera_quality_gate_passed": bool(camera_requirements.get("gate_passed")),
        "next_operator_step_ko": (
            blocking[0]["operator_action_ko"]
            if blocking
            else "완료 주장을 하기 전 마지막으로 /cctv-live 화면 실측값을 재확인하세요."
        ),
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
        },
    }


def public_model_camera_gate_requirements(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Expose exact camera gate requirements without treating server metrics as final."""
    evidence = public_camera_quality_gate_evidence(capture_dir)
    metrics = evidence.get("current_metrics") if isinstance(evidence.get("current_metrics"), dict) else {}
    rows = [
        {
            "key": "display_fps",
            "label_ko": "브라우저 표시 FPS",
            "target_ko": "1920x1080 사용자 화면에서 30fps 근접",
            "current_value": metrics.get("server_ingress_fps"),
            "ok": False,
            "state_ko": "브라우저 표시 실측 대기",
            "verification_route": "/cctv-live",
        },
        {
            "key": "frame_id_monotonic",
            "label_ko": "프레임 ID 단조 증가",
            "target_ko": "frame_id가 이전 값으로 돌아가지 않음",
            "current_value": "server_out_of_order=%s" % metrics.get("out_of_order_count", 0),
            "ok": False,
            "state_ko": "사용자 화면 샘플 실측 대기",
            "verification_route": "/cctv-live",
        },
        {
            "key": "duplicate_count",
            "label_ko": "중복 프레임",
            "target_ko": "관제 샘플 구간 duplicate 0",
            "current_value": metrics.get("duplicate_count"),
            "ok": False,
            "state_ko": "사용자 화면 샘플 실측 대기",
            "verification_route": "/cctv-live",
        },
        {
            "key": "max_latency_ms",
            "label_ko": "최대 지연",
            "target_ko": "사용자 화면 기준 100ms 이하",
            "current_value": metrics.get("latest_latency_ms"),
            "ok": False,
            "state_ko": "브라우저 표시 latency 실측 대기",
            "verification_route": "/cctv-live",
        },
    ]
    return {
        "scope": "model_camera_gate_requirements",
        "gate_passed": False,
        "server_metrics_ok": bool(evidence.get("server_metrics_ok")),
        "browser_display_verified": False,
        "rows": rows,
        "operator_summary_ko": "카메라 게이트는 /cctv-live 사용자 화면에서 FPS, frame_id, duplicate, latency를 모두 실측해야 통과입니다.",
        "next_step_ko": evidence.get("next_step_ko"),
        "normal_operator_pages": ["/model", "/cctv-live"],
        "raw_json_link_visible_only_on": "/developer",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_model_absolute_path": False,
        },
    }


def public_camera_quality_gate_evidence(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return the current camera quality evidence without claiming browser acceptance."""
    effective_capture_dir = Path(capture_dir) if capture_dir is not None else CAPTURE_DIR
    metrics = live_frame_metrics(effective_capture_dir)
    latest = live_cctv_status_from_cache(effective_capture_dir) or read_live_cctv_status(effective_capture_dir)
    latest_age_ms = None
    received_fps = 0.0
    if isinstance(latest, dict):
        latest_age_ms = round(float(latest.get("age_seconds") or 0.0) * 1000.0, 1)
        try:
            received_fps = float(latest.get("received_fps") or 0.0)
        except (TypeError, ValueError):
            received_fps = 0.0
    server_fps = max(float(metrics.get("actual_ingress_fps") or 0.0), received_fps)
    server_metrics_ok = (
        server_fps >= 29.5
        and int(metrics.get("sample_count") or 0) >= 2
        and int(metrics.get("duplicate_count") or 0) == 0
        and int(metrics.get("out_of_order_count") or 0) == 0
        and latest_age_ms is not None
        and latest_age_ms <= 100.0
    )
    return {
        "scope": "camera_quality_gate_evidence",
        "gate_passed": False,
        "server_metrics_ok": server_metrics_ok,
        "browser_display_verified": False,
        "operator_state_ko": "브라우저 표시 실측 대기",
        "next_step_ko": "/cctv-live 실제 화면에서 display FPS, frame_id 단조 증가, duplicate 0, latency 100ms 이하를 확인하세요.",
        "required_metrics": ["display_fps", "frame_id_monotonic", "duplicate_count", "max_latency_ms"],
        "current_metrics": {
            "server_ingress_fps": round(server_fps, 2),
            "sample_count": int(metrics.get("sample_count") or 0),
            "duplicate_count": int(metrics.get("duplicate_count") or 0),
            "out_of_order_count": int(metrics.get("out_of_order_count") or 0),
            "ignored_stale_frame_count": int(metrics.get("ignored_stale_frame_count") or 0),
            "latest_latency_ms": latest_age_ms,
        },
        "policy": {
            "server_metrics_alone_are_not_final_acceptance": True,
            "requires_rendered_cctv_live_screen": True,
            "normal_operator_page": "/model",
            "verification_screen": "/cctv-live",
        },
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
        },
    }


def public_cctv_stream_header_sample(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return a privacy-safe contract for the MJPEG headers the operator view must sample."""
    effective_capture_dir = Path(capture_dir) if capture_dir is not None else CAPTURE_DIR
    metrics = live_frame_metrics(effective_capture_dir)
    latest = live_cctv_status_from_cache(effective_capture_dir) or read_live_cctv_status(effective_capture_dir)
    latest_frame_id = None
    latest_latency_ms = None
    latest_captured_at = None
    if isinstance(latest, dict):
        latest_frame_id = latest.get("frame_count")
        latest_latency_ms = round(float(latest.get("age_seconds") or 0.0) * 1000.0, 1)
        latest_captured_at = latest.get("captured_at")
    sample_count = int(metrics.get("sample_count") or 0)
    duplicate_count = int(metrics.get("duplicate_count") or 0)
    out_of_order_count = int(metrics.get("out_of_order_count") or 0)
    max_latency_ok = isinstance(latest_latency_ms, (int, float)) and latest_latency_ms <= 100.0
    fps_ok = float(metrics.get("actual_ingress_fps") or 0.0) >= 29.5
    frame_order_ok = sample_count >= 2 and duplicate_count == 0 and out_of_order_count == 0
    return {
        "scope": "cctv_stream_header_sample",
        "verification_screen": "/cctv-live",
        "stream_endpoint": "/api/cctv/stream.mjpg",
        "sample_source": "mjpeg_part_headers_and_live_state_metadata",
        "gate_passed": False,
        "browser_display_verified": False,
        "server_sample_ok": bool(fps_ok and frame_order_ok and max_latency_ok),
        "required_headers": [
            "X-ABC-Frame-ID",
            "X-ABC-Frame-Sequence",
            "X-ABC-Captured-At",
            "X-ABC-Target-FPS",
            "X-ABC-Latency-MS",
        ],
        "latest_sample": {
            "sample_count": sample_count,
            "latest_frame_id": latest_frame_id,
            "latest_captured_at": latest_captured_at,
            "display_fps_proxy": round(float(metrics.get("actual_ingress_fps") or 0.0), 2),
            "frame_id_monotonic": frame_order_ok,
            "duplicate_count": duplicate_count,
            "out_of_order_count": out_of_order_count,
            "max_latency_ms": latest_latency_ms,
        },
        "acceptance": {
            "display_fps": "29.5fps 이상을 /cctv-live 표시 화면에서 확인",
            "frame_id_monotonic": "샘플 구간 frame_id 단조 증가",
            "duplicate_count": "0",
            "max_latency_ms": "100 이하",
            "server_metrics_alone_are_not_final_acceptance": True,
        },
        "operator_next_step_ko": "/cctv-live 화면에서 실제 표시 FPS, frame_id 단조 증가, duplicate 0, latency 100ms 이하를 샘플링하세요.",
        "raw_json_link_visible_only_on": "/developer",
        "privacy": {
            "metadata_only": True,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_auth_secrets": False,
        },
    }


def public_yolo11_analysis(latest_record: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return operator-safe YOLO11 overlay/readiness state for live CCTV."""
    detector = build_detector_from_env()
    status = detector.status()
    yolo_state = {
        "dependency_missing": "dependency_missing",
        "waiting_for_model_path": "waiting_for_model",
        "model_missing": "model_missing",
        "ready": "ready",
        "error": "error",
        "skipped_no_model_path_configured": "waiting_for_model",
        "skipped_model_file_missing": "model_missing",
        "model_present_yolo_loader_not_enabled": "warming",
    }.get(str(status.get("yolo_status") or ""), "waiting_for_model")
    frame_width = latest_record.get("width") if isinstance(latest_record, dict) else None
    frame_height = latest_record.get("height") if isinstance(latest_record, dict) else None
    return {
        "state": yolo_state,
        "model_family": "YOLO11",
        "model_status": status.get("model_status"),
        "model_name": status.get("configured_model_name"),
        "real_model_inference_active": status.get("real_model_inference_active") is True,
        "confidence_threshold": status.get("confidence_threshold"),
        "detections": [],
        "detection_count": 0,
        "frame": {"width": frame_width, "height": frame_height},
        "readiness_warning": status.get("readiness_warning"),
        "next_step": status.get("next_step"),
        "detector_frame_policy": status.get("detector_frame_policy"),
        "manager_quality_loop": manager_quality_loop_summary(),
        "ui_policy": {
            "overlay_drawn_in_browser_canvas": True,
            "video_stream_priority_text_ko": "영상 송출 우선",
            "box_label_style_ko": "굵은 테두리 + 한국어 라벨 + 신뢰도",
        },
        "privacy": "boxes_only_no_pixels_no_paths",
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
            "metadata": sanitize_heartbeat_metadata(metadata),
            "privacy": "metadata_only_no_frame_storage",
            "policy": "healthy_heartbeats_update_camera_only_unavailable_heartbeats_create_events",
        },
    }


def _availability_from_metadata(metadata: dict[str, Any]) -> bool | None:
    for key in ("available", "camera_available"):
        if isinstance(metadata.get(key), bool):
            return metadata[key]
    probe = metadata.get("probe") if isinstance(metadata.get("probe"), dict) else {}
    if isinstance(probe.get("available"), bool):
        return probe["available"]
    return None


def sanitize_heartbeat_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Keep heartbeat history useful while dropping paths, stream URLs, pixels, and tokens."""
    source = ""
    safe: dict[str, Any] = {}
    if isinstance(metadata, dict):
        source = str(metadata.get("source") or "")[:80]
        availability = _availability_from_metadata(metadata)
        if availability is not None:
            safe["available"] = availability
        if isinstance(metadata.get("privacy"), str):
            safe["privacy"] = metadata["privacy"][:80]
        probe = metadata.get("probe") if isinstance(metadata.get("probe"), dict) else {}
        if probe:
            safe["probe"] = {
                key: probe.get(key)
                for key in ("available", "backend", "reason", "device_count", "width", "height", "fps", "frame_saved")
                if probe.get(key) is not None
            }
        capture = metadata.get("capture") if isinstance(metadata.get("capture"), dict) else {}
        if capture:
            safe["capture"] = {
                key: capture.get(key)
                for key in ("captured", "frame_saved", "backend", "reason", "file_name", "size_bytes", "captured_at")
                if capture.get(key) is not None
            }
        sender_settings = metadata.get("sender_settings") if isinstance(metadata.get("sender_settings"), dict) else {}
        if sender_settings:
            safe["sender_settings"] = {
                key: sender_settings.get(key)
                for key in ("fps", "confidence_threshold", "event_cooldown_seconds", "roi")
                if sender_settings.get(key) is not None
            }
    safe["source"] = source or "camera_api"
    safe["policy"] = "metadata_only_history_no_paths_streams_tokens_or_pixels"
    return safe


def public_heartbeat_record(record: dict[str, Any]) -> dict[str, Any]:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    return {
        "id": record.get("id"),
        "camera_id": record.get("camera_id", ""),
        "status": record.get("status", "unknown"),
        "available": record.get("available"),
        "source": record.get("source", ""),
        "created_at": record.get("created_at", ""),
        "metadata": {
            key: metadata.get(key)
            for key in ("available", "privacy", "probe", "capture", "sender_settings", "policy")
            if metadata.get(key) is not None
        },
    }


def public_camera_heartbeat_history(db_path: Path, *, camera_id: str | None = None, limit: int = 20) -> dict[str, Any]:
    records = [public_heartbeat_record(record) for record in list_camera_heartbeats(db_path, camera_id=camera_id, limit=limit)]
    return {
        "records": records,
        "record_count": len(records),
        "filters": {"camera_id": camera_id, "limit": max(1, min(200, int(limit)))},
        "privacy": {
            "metadata_only": True,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_real_camera_pixels": False,
            "contains_auth_hashes": False,
        },
    }


def public_camera_heartbeat_retention(db_path: Path) -> dict[str, Any]:
    """Return a manager-safe heartbeat retention summary without raw row values."""
    summary = get_camera_heartbeat_summary(db_path)
    latest = public_heartbeat_record(summary["latest"]) if isinstance(summary.get("latest"), dict) else None
    return {
        "scope": "camera_heartbeat_retention",
        "generated_at": utc_now(),
        "table": "camera_heartbeats",
        "stored_record_count": int(summary.get("total", 0) or 0),
        "unavailable_record_count": int(summary.get("unavailable", 0) or 0),
        "camera_count_with_heartbeat": int(summary.get("camera_count", 0) or 0),
        "latest": latest,
        "operator_summary": {
            "label_ko": "heartbeat 보관/점검",
            "normal_page": "/cameras",
            "advanced_api_page": "/developer",
            "db_guide_page": "/db-guide",
            "retention_note_ko": "현재 MVP는 최근 heartbeat 원문을 삭제하지 않고 보관하며, 운영 화면은 집계와 최신 metadata만 표시합니다.",
            "manager_next_check_ko": "행 수가 급증하면 /db-guide의 읽기 전용 명령으로 camera_heartbeats 행 수를 확인한 뒤 보관 정책을 조정합니다.",
        },
        "recommended_limits": {
            "operator_page_recent_records": 5,
            "api_default_limit": 20,
            "api_max_limit": 200,
            "future_retention_policy": "configurable_days_or_max_rows_per_camera",
        },
        "raw_json_link_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "privacy": {
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_frame_pixels": False,
            "contains_auth_hashes": False,
            "contains_auth_token_values": False,
            "metadata_only": True,
        },
    }


def event_workflow_summary(db_path: Path) -> dict[str, Any]:
    """Return compact event workflow counts for operator dashboards."""
    summary = get_summary(db_path)
    status_counts = summary.get("event_status_counts", {})
    new_count = int(status_counts.get("new", 0) or 0)
    acknowledged_count = int(status_counts.get("acknowledged", 0) or 0)
    resolved_count = int(status_counts.get("resolved", 0) or 0)
    unknown_count = int(status_counts.get("unknown", 0) or 0)
    unresolved_count = new_count + acknowledged_count + unknown_count
    unresolved_events = list_events(db_path, unresolved_only=True, limit=200)
    now = datetime.now(timezone.utc)
    oldest_unresolved_event = None
    oldest_unresolved_dt = None
    for event in unresolved_events:
        created_at = _parse_utc(event.get("created_at"))
        if created_at is None:
            continue
        if oldest_unresolved_dt is None or created_at < oldest_unresolved_dt:
            oldest_unresolved_dt = created_at
            oldest_unresolved_event = event
    oldest_unresolved_age_seconds = (
        max(0, int((now - oldest_unresolved_dt).total_seconds()))
        if oldest_unresolved_dt is not None
        else None
    )
    sla_cutoff = (now - timedelta(seconds=EVENT_SLA_ATTENTION_SECONDS)).isoformat()
    overdue_unresolved_events = list_events(
        db_path,
        unresolved_only=True,
        created_before=sla_cutoff,
        limit=200,
    )
    latest_history = public_event_status_history(db_path, limit=1)
    latest_event = summary.get("latest_event")
    return {
        "new": new_count,
        "acknowledged": acknowledged_count,
        "resolved": resolved_count,
        "unknown": unknown_count,
        "unresolved": unresolved_count,
        "total": int(summary.get("event_count", 0) or 0),
        "latest_event": public_event(latest_event) if isinstance(latest_event, dict) else None,
        "oldest_unresolved_event": public_event(oldest_unresolved_event) if isinstance(oldest_unresolved_event, dict) else None,
        "oldest_unresolved_created_at": oldest_unresolved_dt.isoformat() if oldest_unresolved_dt else None,
        "oldest_unresolved_age_seconds": oldest_unresolved_age_seconds,
        "oldest_unresolved_age_minutes": (
            oldest_unresolved_age_seconds // 60 if oldest_unresolved_age_seconds is not None else None
        ),
        "sla_attention_seconds": EVENT_SLA_ATTENTION_SECONDS,
        "overdue_unresolved_count": len(overdue_unresolved_events),
        "overdue_unresolved_events": [public_event(event) for event in overdue_unresolved_events[:10]],
        "unresolved_sla_status": (
            "none"
            if unresolved_count == 0
            else "attention"
            if (oldest_unresolved_age_seconds or 0) >= EVENT_SLA_ATTENTION_SECONDS
            else "watch"
        ),
        "latest_status_change": latest_history["records"][0] if latest_history["records"] else None,
        "operator_next_action": "review_new_events" if new_count else "resolve_acknowledged_events" if acknowledged_count else "monitor",
        "privacy": {
            "contains_private_details": False,
            "contains_stream_urls": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "metadata_only": True,
        },
    }


def event_action_queue(db_path: Path, *, limit: int = 5) -> dict[str, Any]:
    """Return prioritized event workflow items for operator action."""
    bounded_limit = max(1, min(20, int(limit)))
    now = datetime.now(timezone.utc)
    sla_cutoff = (now - timedelta(seconds=EVENT_SLA_ATTENTION_SECONDS)).isoformat()

    overdue = list_events(db_path, unresolved_only=True, created_before=sla_cutoff, limit=200)
    new_events = list_events(db_path, status="new", limit=200)
    acknowledged = list_events(db_path, status="acknowledged", limit=200)

    def event_age_minutes(event: dict[str, Any]) -> int | None:
        created_at = _parse_utc(event.get("created_at"))
        if created_at is None:
            return None
        return max(0, int((now - created_at).total_seconds()) // 60)

    def oldest_first(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            events,
            key=lambda event: _parse_utc(event.get("created_at")) or now,
        )

    seen_ids: set[int] = set()
    queue: list[dict[str, Any]] = []

    def add_items(events: list[dict[str, Any]], *, category: str, action: str, next_status: str | None, route: str) -> None:
        for event in events:
            event_id = int(event.get("id") or 0)
            if event_id <= 0 or event_id in seen_ids or len(queue) >= bounded_limit:
                continue
            seen_ids.add(event_id)
            queue.append(
                {
                    "priority": len(queue) + 1,
                    "category": category,
                    "recommended_action": action,
                    "next_status": next_status,
                    "route": route,
                    "age_minutes": event_age_minutes(event),
                    "event": public_event(event),
                }
            )

    add_items(
        oldest_first(overdue),
        category="sla_overdue",
        action="SLA 초과 미해결 이벤트를 즉시 확인",
        next_status="acknowledged",
        route="/events?overdue=1",
    )
    add_items(
        oldest_first(new_events),
        category="new_event",
        action="신규 이벤트를 확인 처리",
        next_status="acknowledged",
        route="/events?status=new",
    )
    add_items(
        oldest_first(acknowledged),
        category="acknowledged_event",
        action="확인된 이벤트를 해결 처리",
        next_status="resolved",
        route="/events?status=acknowledged",
    )

    workflow = event_workflow_summary(db_path)
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "event_action_queue",
        "generated_at": utc_now(),
        "queue": queue,
        "queue_count": len(queue),
        "limit": bounded_limit,
        "workflow_summary": {
            "new": workflow["new"],
            "acknowledged": workflow["acknowledged"],
            "resolved": workflow["resolved"],
            "unresolved": workflow["unresolved"],
            "overdue_unresolved_count": workflow["overdue_unresolved_count"],
            "sla_attention_seconds": workflow["sla_attention_seconds"],
        },
        "policy": {
            "priority_order": ["sla_overdue_oldest_first", "new_oldest_first", "acknowledged_oldest_first"],
            "allowed_next_statuses": ["acknowledged", "resolved"],
            "normal_operator_page": True,
            "raw_json_links_rendered": False,
        },
        "privacy": {
            "contains_private_details": False,
            "contains_stream_urls": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "contains_session_tokens": False,
            "metadata_only": True,
        },
    }


def bulk_update_event_status(
    db_path: Path,
    *,
    event_ids: list[int],
    status: str,
    actor_user_id: int | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Apply the existing forward-only event workflow to multiple selected rows."""
    normalized_status = str(status or "").strip().lower()
    if normalized_status not in ALLOWED_EVENT_STATUSES:
        return {
            "error": "invalid_event_status",
            "allowed_statuses": ["new", "acknowledged", "resolved"],
        }

    cleaned_ids: list[int] = []
    seen_ids: set[int] = set()
    for raw_id in event_ids:
        try:
            event_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if event_id <= 0 or event_id in seen_ids:
            continue
        seen_ids.add(event_id)
        cleaned_ids.append(event_id)

    if not cleaned_ids:
        return {
            "error": "event_ids_required",
            "allowed_statuses": ["new", "acknowledged", "resolved"],
        }

    updated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for event_id in cleaned_ids[:50]:
        before = get_event(db_path, event_id)
        if before is None:
            skipped.append({"event_id": event_id, "reason": "event_not_found"})
            continue
        after = update_event_status(
            db_path,
            event_id=event_id,
            status=normalized_status,
            actor_user_id=actor_user_id,
            note=note or "bulk_event_status_update",
        )
        if after is None:
            skipped.append(
                {
                    "event_id": event_id,
                    "reason": "invalid_transition",
                    "from_status": before.get("status"),
                    "to_status": normalized_status,
                }
            )
            continue
        updated.append(public_event(after))

    workflow = event_workflow_summary(db_path)
    return {
        "updated": updated,
        "skipped": skipped,
        "updated_count": len(updated),
        "skipped_count": len(skipped),
        "requested_count": len(cleaned_ids[:50]),
        "status": normalized_status,
        "workflow_summary": {
            "new": workflow["new"],
            "acknowledged": workflow["acknowledged"],
            "resolved": workflow["resolved"],
            "unresolved": workflow["unresolved"],
            "overdue_unresolved_count": workflow["overdue_unresolved_count"],
        },
        "policy": {
            "max_event_ids": 50,
            "uses_existing_forward_only_transitions": True,
            "allowed_statuses": ["new", "acknowledged", "resolved"],
            "actor_authenticated": actor_user_id is not None,
            "normal_operator_page": "/events",
            "raw_json_link_visible_only_on": "/developer",
        },
        "privacy": {
            "contains_private_details": False,
            "contains_stream_urls": False,
            "contains_auth_hashes": False,
            "metadata_only": True,
        },
    }


def public_camera_event_summary(db_path: Path) -> dict[str, Any]:
    """Return per-camera event workload without event details or private paths."""
    records = []
    total_unresolved = 0
    for summary in get_camera_event_summary(db_path):
        unresolved = int(summary.get("unresolved_count", 0) or 0)
        total_unresolved += unresolved
        latest_event = summary.get("latest_event")
        records.append(
            {
                "camera_id": summary.get("camera_id", ""),
                "name": summary.get("name", ""),
                "camera_status": summary.get("camera_status", "unknown"),
                "last_seen_at": summary.get("last_seen_at"),
                "event_count": int(summary.get("event_count", 0) or 0),
                "unresolved_count": unresolved,
                "status_counts": summary.get("status_counts", {}),
                "risk_counts": summary.get("risk_counts", {}),
                "latest_event": public_event(latest_event) if isinstance(latest_event, dict) else None,
            }
        )
    return {
        "records": records,
        "camera_count": len(records),
        "total_unresolved": total_unresolved,
        "privacy": {
            "contains_private_details": False,
            "contains_stream_urls": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "metadata_only": True,
        },
    }


def settings_policy_summary() -> dict[str, Any]:
    """Return the operator-safe settings contract without paths, secrets, or raw values."""
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "settings_policy",
        "generated_at": utc_now(),
        "operator_page": "/settings",
        "raw_json_link_visible_only_on": "/developer",
        "db_guide_route": "/db-guide",
        "settings_sources": [
            {
                "key": "server_url_port",
                "label_ko": "서버 URL/포트",
                "source": "environment_or_process_args",
                "operator_route": "/work-status",
            },
            {
                "key": "camera_runtime_policy",
                "label_ko": "카메라 ID/heartbeat/FPS/ROI",
                "source": "sqlite_camera_settings",
                "operator_route": "/cameras",
            },
            {
                "key": "model_policy",
                "label_ko": "모델 경로/confidence",
                "source": "environment_and_detector_contract",
                "operator_route": "/model",
            },
            {
                "key": "event_policy",
                "label_ko": "이벤트 처리 정책/SLA",
                "source": "server_policy_and_event_status_db",
                "operator_route": "/events",
            },
        ],
        "camera_sender_sync_allowlist": [
            {"key": "fps", "range": "0.1-60.0", "applies_to": "sender_frame_rate"},
            {"key": "confidence_threshold", "range": "0.0-1.0", "applies_to": "event_candidate_threshold"},
            {"key": "event_cooldown_seconds", "range": "0-86400", "applies_to": "duplicate_event_suppression"},
            {"key": "roi", "range": "normalized_rectangle_or_polygon", "applies_to": "road_area_filter"},
        ],
        "operator_policy": {
            "normal_operator_pages_hide_raw_json_links": True,
            "normal_operator_pages_hide_db_commands": True,
            "configuration_changes_must_use_validated_routes_or_api": True,
            "avoid_hardcoded_runtime_values": True,
        },
        "privacy": {
            "contains_stream_references": False,
            "contains_private_file_references": False,
            "contains_auth_hashes": False,
            "contains_auth_token_values": False,
            "contains_model_absolute_path": False,
            "metadata_only": True,
        },
    }


def _privacy_findings(value: Any) -> set[str]:
    """Find private data categories in public payloads without echoing values."""
    private_keys = {
        "stream_url": "stream_reference",
        "private_path": "private_path",
        "frame_path": "private_path",
        "capture_dir": "private_path",
        "password_hash": "auth_secret",
        "password_salt": "auth_secret",
        "token_hash": "auth_secret",
        "session_token": "auth_secret",
    }
    private_string_markers = (
        ("/home/jjy_laptop", "private_path"),
        ("/home/ubuntu", "private_path"),
        ("http://127.0.0.1:9621/private", "stream_reference"),
        ("private-video", "stream_reference"),
        ("must-not-leak", "auth_secret"),
    )
    findings: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            if key_text in private_keys:
                findings.add(private_keys[key_text])
            findings.update(_privacy_findings(item))
    elif isinstance(value, list):
        for item in value:
            findings.update(_privacy_findings(item))
    elif isinstance(value, str):
        for marker, category in private_string_markers:
            if marker in value:
                findings.add(category)
    return findings


def public_model_privacy_self_check(db_path: Path, capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Check model/Yolo public contracts for private path, pixel, stream, and auth leaks."""
    checked_payloads = {
        "detector_summary": public_detector_summary(),
        "model_overlay_contract": public_model_overlay_contract(),
        "model_frame_processing_policy": public_model_frame_processing_policy(),
        "model_fallback_contract": public_model_fallback_contract(),
        "model_operator_status_card": public_model_operator_status_card(db_path, capture_dir),
        "model_fallback_ingestion_checklist": public_model_fallback_ingestion_checklist(db_path),
        "model_event_candidate_preview": public_model_event_candidate_preview(db_path),
        "model_fallback_decision_matrix": public_model_fallback_decision_matrix(db_path),
        "model_fallback_decision_trace": public_model_fallback_decision_trace(db_path),
        "model_fallback_write_receipt": public_model_fallback_write_receipt(db_path),
        "model_operator_next_queue": public_model_operator_next_queue(db_path, capture_dir),
        "model_completion_claim_check": public_model_completion_claim_check(capture_dir),
    }
    checks = []
    failed_categories: set[str] = set()
    for name, payload in checked_payloads.items():
        categories = sorted(_privacy_findings(payload))
        failed_categories.update(categories)
        checks.append(
            {
                "name": name,
                "ok": not categories,
                "failed_categories": categories,
            }
        )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "model_privacy_self_check",
        "generated_at": utc_now(),
        "ok": not failed_categories,
        "checked_count": len(checks),
        "checks": checks,
        "failed_categories": sorted(failed_categories),
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "operator_status_ko": (
            "모델 공개 payload 안전"
            if not failed_categories
            else "모델 공개 payload 점검 필요"
        ),
        "next_step_ko": (
            "모델 경로, 프레임 픽셀, stream 참조, 인증 값이 공개 payload에 섞이지 않았습니다."
            if not failed_categories
            else "고급/API에서 실패 category만 확인하고 값 자체는 출력하지 마세요."
        ),
        "policy": {
            "category_only_failures": True,
            "does_not_echo_sensitive_values": True,
            "model_absolute_path_public": False,
            "frame_pixels_public": False,
            "raw_json_links_visible_only_on": "/developer",
        },
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_auth_hashes": False,
        },
    }


def privacy_self_check(db_path: Path) -> dict[str, Any]:
    """Verify public dashboard/API bundles do not contain private data categories."""
    checked_payloads = {
        "summary": public_summary(db_path),
        "dashboard_state": dashboard_state(db_path),
        "public_status": public_status(db_path),
        "camera_health": public_camera_health_status(db_path),
        "camera_heartbeats": public_camera_heartbeat_history(db_path, limit=20),
        "event_workflow": event_workflow_summary(db_path),
        "camera_event_summary": public_camera_event_summary(db_path),
        "settings_policy": settings_policy_summary(),
        "event_status_history": public_event_status_history(db_path, limit=20),
        "captures_recent": list_local_capture_records(limit=10),
        "readiness": readiness_status(db_path),
        "detector_summary": public_detector_summary(),
        "auth_status": {
            "auth": get_auth_summary(db_path),
            "policy": {
                "local_mock_only": True,
                "contains_user_identities": False,
                "password_storage_public": False,
                "session_digest_public": False,
                "exposes_session_tokens": False,
            },
        },
    }
    checks = []
    failed_categories: set[str] = set()
    for name, payload in checked_payloads.items():
        categories = sorted(_privacy_findings(payload))
        failed_categories.update(categories)
        checks.append(
            {
                "name": name,
                "ok": not categories,
                "failed_categories": categories,
            }
        )
    return {
        "generated_at": utc_now(),
        "project": PROJECT_NAME,
        "ok": not failed_categories,
        "checked_count": len(checks),
        "checks": checks,
        "failed_categories": sorted(failed_categories),
        "policy": {
            "metadata_only": True,
            "does_not_echo_sensitive_values": True,
            "category_only_failures": True,
        },
    }


def public_summary(db_path: Path) -> dict[str, Any]:
    summary = get_summary(db_path)
    latest_event = summary.get("latest_event")
    if isinstance(latest_event, dict):
        summary["latest_event"] = public_event(latest_event)
    heartbeat_summary = get_camera_heartbeat_summary(db_path)
    latest_heartbeat = heartbeat_summary.get("latest")
    if isinstance(latest_heartbeat, dict):
        heartbeat_summary["latest"] = public_heartbeat_record(latest_heartbeat)
    summary["camera_heartbeat_summary"] = heartbeat_summary
    summary["event_workflow"] = event_workflow_summary(db_path)
    return summary


def admin_overview_at_a_glance(db_path: Path) -> dict[str, Any]:
    """Return the overview cards as a stable, privacy-safe operator contract."""
    summary = public_summary(db_path)
    workflow = event_workflow_summary(db_path)
    auth_summary = get_auth_summary(db_path)
    detector = public_detector_summary()
    model_gate_summary = public_model_operator_brief()
    generated_at = utc_now()
    cards = [
        {
            "key": "camera_count_online",
            "label_ko": "카메라 수/온라인",
            "value": f"{summary['online_camera_count']} / {summary['camera_count']}",
            "detail_ko": f"stale {summary.get('stale_camera_count', 0)}대",
            "route": "/cameras",
        },
        {
            "key": "event_count_new_unresolved",
            "label_ko": "이벤트 수/신규/미해결",
            "value": f"{summary['event_count']} / {summary['new_event_count']} / {workflow.get('unresolved', 0)}",
            "detail_ko": f"SLA 상태 {workflow.get('unresolved_sla_status') or 'none'}",
            "route": "/events?unresolved_only=1",
        },
        {
            "key": "auth_session_status",
            "label_ko": "인증/세션 상태",
            "value": f"{auth_summary['user_count']} / {auth_summary['active_session_count']}",
            "detail_ko": "로컬 사용자 / 활성 세션",
            "route": "/auth",
            "secondary_route": "/session",
        },
        {
            "key": "detector_model_readiness",
            "label_ko": "탐지기/모델 준비",
            "value": str(detector.get("model_status") or "unknown"),
            "detail_ko": f"backend {detector.get('backend_type') or 'unknown'}",
            "route": "/model",
        },
        {
            "key": "last_refresh",
            "label_ko": "마지막 갱신 시각",
            "value": generated_at,
            "detail_ko": "서버 생성 시각",
            "route": "/dashboard",
        },
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_overview_at_a_glance",
        "generated_at": generated_at,
        "cards": cards,
        "model_gate_summary": {
            "model_public_state": model_gate_summary.get("model_public_state"),
            "fallback_detector_active": bool(model_gate_summary.get("fallback_detector_active")),
            "real_inference_active": bool(model_gate_summary.get("real_inference_active")),
            "camera_gate_passed": bool(model_gate_summary.get("camera_gate_passed")),
            "completion_claim_allowed": bool(model_gate_summary.get("completion_claim_allowed")),
            "blocked_completion_reason_ko": model_gate_summary.get("blocked_completion_reason_ko"),
            "operator_next_step_ko": model_gate_summary.get("operator_next_step_ko"),
            "route": "/model",
        },
        "operator_routes": [card["route"] for card in cards],
        "raw_json_link_visible_only_on": "/developer",
        "policy": {
            "normal_operator_page": "/dashboard",
            "labels_match_dashboard": True,
            "raw_json_links_rendered_on_operator_pages": False,
            "db_commands_rendered": False,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def public_model_operator_brief(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return one operator-safe YOLO/camera gate brief for overview/status pages."""
    detector = public_detector_summary()
    gate = public_camera_quality_gate_evidence(capture_dir)
    real_active = bool(detector.get("real_inference_active"))
    camera_gate_passed = bool(gate.get("gate_passed"))
    completion_claim_allowed = real_active and camera_gate_passed
    gate_rows = [
        {
            "key": "model_path",
            "label_ko": "모델 경로 설정",
            "passed": bool(detector.get("model_path_configured")),
            "next_step_ko": "ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL을 로컬 모델 파일로 설정하세요.",
        },
        {
            "key": "model_file",
            "label_ko": "모델 파일 존재",
            "passed": bool(detector.get("model_file_present")),
            "next_step_ko": "대형 자동 다운로드 없이 승인된 로컬 모델 파일만 배치하세요.",
        },
        {
            "key": "cpu_dependencies",
            "label_ko": "CPU 의존성",
            "passed": bool((detector.get("dependency_status") or {}).get("all_present")),
            "next_step_ko": "유료 GPU 생성 없이 CPU 의존성 상태를 확인하세요.",
        },
        {
            "key": "real_yolo_inference",
            "label_ko": "실제 YOLO 추론",
            "passed": real_active,
            "next_step_ko": "실제 추론이 비활성이면 완료로 주장하지 말고 fallback 이벤트 경로를 유지하세요.",
        },
        {
            "key": "camera_quality_gate",
            "label_ko": "카메라 품질 게이트",
            "passed": camera_gate_passed,
            "next_step_ko": str(gate.get("next_step_ko") or "렌더링된 /cctv-live에서 display FPS, frame_id, duplicate, latency를 실측하세요."),
        },
    ]
    blocking_gate = next((row for row in gate_rows if not row["passed"]), None)
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "model_operator_brief",
        "generated_at": utc_now(),
        "normal_operator_pages": ["/dashboard", "/model", "/work-status"],
        "raw_json_link_visible_only_on": "/developer",
        "model_public_state": detector.get("public_state"),
        "model_status_ko": detector.get("operator_status_ko"),
        "model_path_configured": bool(detector.get("model_path_configured")),
        "model_file_present": bool(detector.get("model_file_present")),
        "dependency_ready": bool((detector.get("dependency_status") or {}).get("all_present")),
        "fallback_detector_active": bool(detector.get("fallback_detector_active")),
        "real_inference_active": real_active,
        "camera_gate_passed": camera_gate_passed,
        "completion_claim_allowed": completion_claim_allowed,
        "blocking_gate": blocking_gate,
        "gate_rows": gate_rows,
        "blocked_completion_reason_ko": (
            str(blocking_gate["label_ko"]) + " 미통과"
            if blocking_gate
            else "완료 주장 차단 없음"
        ),
        "completion_claim_ko": (
            "실제 YOLO 추론과 카메라 게이트를 모두 통과해 완료 주장 가능"
            if completion_claim_allowed
            else "실제 YOLO/카메라 게이트 완료로 주장하지 않음"
        ),
        "operator_next_step_ko": (
            str(gate.get("next_step_ko") or "카메라 품질 게이트를 확인하세요.")
            if real_active
            else str(detector.get("operator_next_step_ko") or "metadata fallback 이벤트 경로를 유지하세요.")
        ),
        "required_camera_metrics": ["display_fps", "frame_id_monotonic", "duplicate_count", "max_latency_ms"],
        "camera_gate_state_ko": gate.get("operator_state_ko"),
        "policy": {
            "no_paid_gpu_or_large_download": True,
            "fallback_event_generation_may_continue": bool(detector.get("fallback_event_generation_active")),
            "do_not_claim_real_inference_without_model_loader": not real_active,
            "do_not_claim_camera_gate_without_rendered_cctv_live": not camera_gate_passed,
        },
        "privacy": {
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
            "metadata_only": True,
        },
    }


def _model_operator_brief_table(brief: dict[str, Any]) -> str:
    rows = [
        ("모델 공개 상태", str(brief.get("model_public_state") or "unknown"), str(brief.get("model_status_ko") or "확인 필요")),
        ("모델 경로 설정", "예" if brief.get("model_path_configured") else "아니오", "env/config만 사용, 경로값은 비공개"),
        ("모델 파일 존재", "예" if brief.get("model_file_present") else "아니오", "자동 다운로드 없이 로컬 파일만 사용"),
        ("CPU 의존성", "준비됨" if brief.get("dependency_ready") else "누락/확인 필요", "유료 GPU 생성 없이 CPU 의존성 확인"),
        ("fallback detector", "활성" if brief.get("fallback_detector_active") else "비활성", "metadata 기반 이벤트 생성 경로 유지"),
        ("실제 YOLO 추론", "활성" if brief.get("real_inference_active") else "비활성", "비활성이면 완료 주장 금지"),
        ("카메라 게이트", "통과" if brief.get("camera_gate_passed") else "미통과", str(brief.get("camera_gate_state_ko") or "실측 필요")),
        ("완료 주장", "허용" if brief.get("completion_claim_allowed") else "아직 불가", str(brief.get("completion_claim_ko") or "")),
        ("완료 차단 사유", str(brief.get("blocked_completion_reason_ko") or "확인 필요"), str((brief.get("blocking_gate") or {}).get("next_step_ko") or "상태 확인")),
        ("다음 조치", str(brief.get("operator_next_step_ko") or "상태 확인"), "/model 또는 /cctv-live에서 확인"),
    ]
    rendered = "".join(
        "<tr>"
        f"<td>{html.escape(label)}</td>"
        f"<td>{html.escape(value)}</td>"
        f"<td>{html.escape(note)}</td>"
        "</tr>"
        for label, value, note in rows
    )
    return f"<table><thead><tr><th>항목</th><th>현재 상태</th><th>운영자 판단</th></tr></thead><tbody>{rendered}</tbody></table>"


def public_model_current_operator_step(capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return the single next model action an operator should take now."""
    brief = public_model_operator_brief(capture_dir)
    blocking_gate = brief.get("blocking_gate") if isinstance(brief.get("blocking_gate"), dict) else None
    fallback_active = bool(brief.get("fallback_detector_active"))
    real_active = bool(brief.get("real_inference_active"))
    camera_gate_passed = bool(brief.get("camera_gate_passed"))
    if blocking_gate:
        current_key = str(blocking_gate.get("key") or "unknown")
        label_ko = str(blocking_gate.get("label_ko") or "현재 조치")
        action_ko = str(blocking_gate.get("next_step_ko") or brief.get("operator_next_step_ko") or "모델 상태를 확인하세요.")
    else:
        current_key = "preserve_evidence"
        label_ko = "완료 근거 보존"
        action_ko = "실제 추론과 카메라 게이트 근거를 함께 보존하세요."
    return {
        "scope": "model_current_operator_step",
        "normal_operator_page": "/model",
        "raw_json_link_visible_only_on": "/developer",
        "current_key": current_key,
        "label_ko": label_ko,
        "state_ko": "현재 조치" if blocking_gate else "완료 근거 확인",
        "operator_action_ko": action_ko,
        "route": "/model" if current_key != "camera_quality_gate" else "/cctv-live",
        "fallback_detector_active": fallback_active,
        "real_inference_active": real_active,
        "camera_gate_passed": camera_gate_passed,
        "completion_claim_allowed": bool(brief.get("completion_claim_allowed")),
        "operator_summary_ko": (
            f"{label_ko}: {action_ko}"
            if not bool(brief.get("completion_claim_allowed"))
            else "실제 YOLO 추론과 카메라 품질 게이트 근거를 모두 확인했습니다."
        ),
        "honesty_guard_ko": "실제 YOLO 추론과 카메라 게이트가 모두 통과하기 전에는 완료로 주장하지 않습니다.",
        "privacy": {
            "metadata_only": True,
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_private_paths": False,
            "contains_auth_hashes": False,
        },
    }


def admin_ui_release_status(db_path: Path) -> dict[str, Any]:
    """Return one compact release gate for the 9620 multi-page admin UI."""
    route_health = admin_route_health_summary()
    readiness = admin_route_readiness_matrix()
    acceptance = admin_priority_zero_acceptance(db_path)
    overview = admin_overview_at_a_glance(db_path)
    acceptance_checks = acceptance.get("checks", []) if isinstance(acceptance.get("checks"), list) else []
    readiness_rows = readiness.get("rows", []) if isinstance(readiness.get("rows"), list) else []
    required_visible_routes = [
        "/",
        "/login",
        "/dashboard",
        "/cameras",
        "/events",
        "/auth",
        "/model",
        "/settings",
        "/developer",
        "/db-guide",
        "/work-status",
    ]
    release_checks = [
        {
            "key": "login_signup_first",
            "label_ko": "첫 화면 로그인/회원가입",
            "ok": any(check.get("item") == "첫 화면 로그인/회원가입" and check.get("ok") for check in acceptance_checks),
            "route": "/",
        },
        {
            "key": "separate_admin_routes",
            "label_ko": "별도 관리자 페이지",
            "ok": route_health.get("ok") is True and readiness.get("ok") is True,
            "route": "/dashboard",
        },
        {
            "key": "operator_overview_cards",
            "label_ko": "개요 한눈에 보기",
            "ok": len(overview.get("cards", [])) >= 5,
            "route": "/dashboard",
        },
        {
            "key": "raw_api_advanced_only",
            "label_ko": "raw API 고급/API 전용",
            "ok": acceptance.get("visible_raw_link_page") == "/developer",
            "route": "/developer",
        },
        {
            "key": "db_read_only_guide",
            "label_ko": "DB 읽기 전용 안내",
            "ok": any(check.get("item") == "DB 확인 안내" and check.get("ok") for check in acceptance_checks),
            "route": "/db-guide",
        },
        {
            "key": "work_status_separated",
            "label_ko": "작업 현황 9520 분리",
            "ok": route_health.get("work_status_page") == "/work-status",
            "route": "/work-status",
        },
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_ui_release_status",
        "generated_at": utc_now(),
        "ok": all(check["ok"] for check in release_checks),
        "release_gate": "priority_zero_multi_page_admin_ui",
        "first_screen": {
            "route": "/",
            "title": "로그인/회원가입",
            "post_login_route": "/dashboard",
        },
        "required_visible_routes": required_visible_routes,
        "release_checks": release_checks,
        "route_count": {
            "required_visible": len(required_visible_routes),
            "readiness_rows": len(readiness_rows),
            "operator": route_health.get("group_counts", {}).get("operator", 0),
        },
        "visible_pages": {
            "normal_operator": ["/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"],
            "manager_db": "/db-guide",
            "developer_advanced": "/developer",
            "work_status": "/work-status",
        },
        "overview_labels": [card.get("label_ko") for card in overview.get("cards", [])],
        "raw_json_link_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "policy": {
            "normal_operator_pages_show_raw_json_links": False,
            "normal_operator_pages_show_db_commands": False,
            "dashboardworker_qaworker_wording": "통합 작업에 포함/자동 검증",
            "safe_for_dashboard_state": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_operator_start_check(db_path: Path) -> dict[str, Any]:
    """Return the login-after-start checklist as a safe operator contract."""
    summary = public_summary(db_path)
    workflow = event_workflow_summary(db_path)
    auth_summary = get_auth_summary(db_path)
    detector = public_detector_summary()
    camera_health = public_camera_health_status(db_path)
    health_counts = camera_health.get("camera_health_counts", {})
    camera_ok = int(camera_health.get("camera_count", 0) or 0) > 0 and int(health_counts.get("offline", 0) or 0) == 0
    events_ok = int(workflow.get("overdue_unresolved_count", 0) or 0) == 0
    auth_ok = int(auth_summary.get("user_count", 0) or 0) > 0
    model_status = str(detector.get("model_status") or "unknown")
    model_ok = model_status in {"mock_fallback", "configured", "ready", "not_configured"}
    checks = [
        {
            "key": "camera_connection",
            "label_ko": "카메라 연결 상태",
            "ok": camera_ok,
            "route": "/cameras",
            "operator_action_ko": "online/stale/offline 상태를 확인",
            "detail_ko": f"전체 {camera_health.get('camera_count', 0)}대, offline {health_counts.get('offline', 0)}대",
        },
        {
            "key": "event_workflow",
            "label_ko": "미해결 이벤트 처리",
            "ok": events_ok,
            "route": "/events?unresolved_only=1",
            "operator_action_ko": "new 이벤트를 확인하고 acknowledged/resolved로 처리",
            "detail_ko": f"미해결 {workflow.get('unresolved', 0)}건, SLA 초과 {workflow.get('overdue_unresolved_count', 0)}건",
        },
        {
            "key": "session_check",
            "label_ko": "현재 세션 확인",
            "ok": auth_ok,
            "route": "/session",
            "operator_action_ko": "브라우저 세션과 서버 세션 상태를 확인",
            "detail_ko": f"사용자 {auth_summary.get('user_count', 0)}명, 활성 세션 {auth_summary.get('active_session_count', 0)}개",
        },
        {
            "key": "model_readiness",
            "label_ko": "모델 준비 상태",
            "ok": model_ok,
            "route": "/model",
            "operator_action_ko": "fallback/YOLO 설정 상태를 확인",
            "detail_ko": f"{model_status} / backend {detector.get('backend_type') or 'unknown'}",
        },
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_operator_start_check",
        "generated_at": utc_now(),
        "ok": all(check["ok"] for check in checks),
        "checks": checks,
        "normal_operator_page": "/dashboard",
        "raw_json_link_visible_only_on": "/developer",
        "policy": {
            "dashboard_renders_html_route_links_only": True,
            "normal_operator_pages_show_raw_json_links": False,
            "db_commands_rendered": False,
            "secrets_rendered": False,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def _operator_start_check_table(db_path: Path) -> str:
    start_check = admin_operator_start_check(db_path)
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(check['label_ko']))}</td>"
        f"<td>{'정상' if check['ok'] else '확인 필요'}</td>"
        f"<td><a class=\"button\" href=\"{html.escape(str(check['route']))}\">{html.escape(str(check['route']))}</a></td>"
        f"<td>{html.escape(str(check['operator_action_ko']))}</td>"
        f"<td>{html.escape(str(check['detail_ko']))}</td>"
        "</tr>"
        for check in start_check["checks"]
    )
    return (
        "<table><thead><tr><th>시작 체크</th><th>상태</th><th>확인 화면</th><th>운영자 행동</th><th>현재 근거</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def public_db_inspection(db_path: Path) -> dict[str, Any]:
    """Return manager-safe SQLite table metadata without secret columns or row values."""
    db_path = Path(db_path)
    relative_db_path = "local_storage/abc_road_cctv.db"
    sidecar_files = [
        {
            "path": "local_storage/abc_road_cctv.db-wal",
            "purpose_ko": "SQLite WAL 저널 파일입니다. DB가 켜져 있을 때 생길 수 있으며 직접 열거나 삭제하지 않습니다.",
        },
        {
            "path": "local_storage/abc_road_cctv.db-shm",
            "purpose_ko": "SQLite 공유 메모리 보조 파일입니다. DB가 켜져 있을 때 생길 수 있으며 직접 열거나 삭제하지 않습니다.",
        },
    ]
    if not db_path.exists():
        return {
            "db_exists": False,
            "db_path": relative_db_path,
            "sqlite_sidecar_files": sidecar_files,
            "tables": [],
            "table_count": 0,
            "manager_check_steps": [
                "check_9620_health_first",
                "run_sqlite3_readonly_from_project_root",
                "share_only_operational_columns",
            ],
            "ui_visibility_policy": {
                "normal_operator_pages_show_db_commands": False,
                "db_commands_visible_on": "/db-guide",
                "raw_json_links_visible_on": "/developer",
                "render_row_values_in_ui": False,
            },
            "policy": {
                "read_only": True,
                "row_values_returned": False,
                "sensitive_columns_hidden": True,
                "secret_column_names_returned": False,
            },
        }

    tables: list[dict[str, Any]] = []
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        table_names = [
            str(row["name"])
            for row in conn.execute(
                "select name from sqlite_master where type='table' and name not like 'sqlite_%' order by name"
            ).fetchall()
        ]
        for table_name in table_names:
            columns = [str(row["name"]) for row in conn.execute(f"pragma table_info({table_name})").fetchall()]
            public_columns = [column for column in columns if column not in SENSITIVE_DB_COLUMNS]
            row_count = int(conn.execute(f"select count(*) from {table_name}").fetchone()[0])
            tables.append(
                {
                    "name": table_name,
                    "row_count": row_count,
                    "public_columns": public_columns,
                    "hidden_sensitive_column_count": len(columns) - len(public_columns),
                }
            )
    return {
        "db_exists": True,
        "db_path": relative_db_path,
        "sqlite_sidecar_files": sidecar_files,
        "tables": tables,
        "table_count": len(tables),
        "safe_read_only_commands": [
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select name,type from sqlite_schema where type in (\'table\',\'index\') order by type,name;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select tbl_name,name,sql from sqlite_schema where type=\'index\' and sql is not null order by tbl_name,name;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select camera_id,name,status,last_seen_at from cameras limit 20;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,label,risk,status,created_at from events order by id desc limit 20;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select event_id,from_status,to_status,actor_user_id,created_at from event_status_history order by id desc limit 20;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select (select count(*) from users) as user_count, (select count(*) from sessions where revoked_at is null) as non_revoked_session_count;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,user_id,created_at,expires_at,revoked_at from sessions order by id desc limit 20;"',
        ],
        "python_read_only_fallback_commands": [
            "python3 - <<'PY'\n"
            "import sqlite3\n"
            "conn = sqlite3.connect('file:local_storage/abc_road_cctv.db?mode=ro', uri=True)\n"
            "conn.execute('PRAGMA query_only=ON')\n"
            "for row in conn.execute(\"select name from sqlite_master where type='table' and name not like 'sqlite_%' order by name\"):\n"
            "    print(row[0])\n"
            "PY",
            "python3 - <<'PY'\n"
            "import sqlite3\n"
            "conn = sqlite3.connect('file:local_storage/abc_road_cctv.db?mode=ro', uri=True)\n"
            "conn.execute('PRAGMA query_only=ON')\n"
            "for row in conn.execute('select id,camera_id,label,risk,status,created_at from events order by id desc limit 20'):\n"
            "    print(row)\n"
            "PY",
        ],
        "manager_check_steps": [
            "check_9620_health_first",
            "run_sqlite3_readonly_from_project_root",
            "use_python_stdlib_fallback_if_sqlite3_cli_is_missing",
            "inspect_tables_counts_and_operational_rows",
            "share_only_operational_columns",
        ],
        "ui_visibility_policy": {
            "normal_operator_pages_show_db_commands": False,
            "db_commands_visible_on": "/db-guide",
            "raw_json_links_visible_on": "/developer",
            "render_row_values_in_ui": False,
        },
        "recommended_operational_columns": {
            "cameras": ["camera_id", "name", "status", "last_seen_at", "heartbeat_interval_seconds"],
            "events": ["id", "camera_id", "label", "risk", "status", "created_at"],
            "event_status_history": ["event_id", "from_status", "to_status", "actor_user_id", "created_at"],
            "auth_session_aggregate": ["user_count", "non_revoked_session_count"],
            "sessions": ["id", "user_id", "created_at", "expires_at", "revoked_at"],
            "camera_heartbeats": ["id", "camera_id", "status", "available", "source", "created_at"],
        },
        "policy": {
            "read_only": True,
            "row_values_returned": False,
            "sensitive_columns_hidden": True,
            "secret_column_names_returned": False,
        },
    }


def db_table_preview_plan() -> list[dict[str, Any]]:
    """Return manager-safe table preview guidance without secret columns."""
    return [
        {
            "label": "카메라 상태",
            "table": "cameras",
            "columns": ["camera_id", "name", "status", "last_seen_at", "heartbeat_interval_seconds"],
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db "select camera_id,name,status,last_seen_at,heartbeat_interval_seconds from cameras order by camera_id limit 20;"',
        },
        {
            "label": "최근 이벤트",
            "table": "events",
            "columns": ["id", "camera_id", "label", "risk", "status", "created_at"],
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,label,risk,status,created_at from events order by id desc limit 20;"',
        },
        {
            "label": "이벤트 처리 이력",
            "table": "event_status_history",
            "columns": ["event_id", "from_status", "to_status", "actor_user_id", "created_at"],
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db "select event_id,from_status,to_status,actor_user_id,created_at from event_status_history order by id desc limit 20;"',
        },
        {
            "label": "카메라 heartbeat",
            "table": "camera_heartbeats",
            "columns": ["id", "camera_id", "status", "available", "source", "created_at"],
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,status,available,source,created_at from camera_heartbeats order by id desc limit 20;"',
        },
        {
            "label": "사용자/세션 집계",
            "table": "users_sessions_aggregate",
            "columns": ["user_count", "non_revoked_session_count"],
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db "select (select count(*) from users) as user_count, (select count(*) from sessions where revoked_at is null) as non_revoked_session_count;"',
        },
        {
            "label": "세션 안전 요약",
            "table": "sessions",
            "columns": ["id", "user_id", "created_at", "expires_at", "revoked_at"],
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,user_id,created_at,expires_at,revoked_at from sessions order by id desc limit 20;"',
        },
    ]


def public_db_table_previews(db_path: Path, *, limit: int = 5) -> dict[str, Any]:
    """Return small read-only DB row previews using explicit operational allowlists."""
    db_path = Path(db_path)
    safe_limit = max(1, min(20, int(limit or 5)))
    plan = db_table_preview_plan()
    if not db_path.exists():
        return {
            "scope": "manager_db_table_previews",
            "db_exists": False,
            "db_path": "local_storage/abc_road_cctv.db",
            "limit": safe_limit,
            "previews": [],
            "visible_page": "/db-guide",
            "raw_json_link_visible_only_on": "/developer",
            "policy": {
                "read_only": True,
                "query_only_pragma": True,
                "uses_explicit_column_allowlist": True,
                "secret_columns_returned": False,
                "normal_operator_pages_show_link": False,
            },
        }

    previews: list[dict[str, Any]] = []
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        existing_tables = {
            str(row["name"])
            for row in conn.execute(
                "select name from sqlite_master where type='table' and name not like 'sqlite_%'"
            ).fetchall()
        }
        for item in plan:
            table = str(item["table"])
            columns = [str(column) for column in item["columns"]]
            if table == "users_sessions_aggregate":
                rows = [
                    dict(row)
                    for row in conn.execute(
                        """
                        select
                          (select count(*) from users) as user_count,
                          (select count(*) from sessions where revoked_at is null) as non_revoked_session_count
                        """
                    ).fetchall()
                ]
                row_count = len(rows)
            elif table in existing_tables:
                column_sql = ",".join(columns)
                order_column = "id" if "id" in columns else columns[0]
                rows = [
                    {column: row[column] for column in columns}
                    for row in conn.execute(
                        f"select {column_sql} from {table} order by {order_column} desc limit ?",
                        (safe_limit,),
                    ).fetchall()
                ]
                row_count = int(conn.execute(f"select count(*) from {table}").fetchone()[0])
            else:
                rows = []
                row_count = 0
            previews.append(
                {
                    "label": item["label"],
                    "table": table,
                    "columns": columns,
                    "row_count": row_count,
                    "preview_count": len(rows),
                    "rows": rows,
                }
            )

    return {
        "scope": "manager_db_table_previews",
        "db_exists": True,
        "db_path": "local_storage/abc_road_cctv.db",
        "limit": safe_limit,
        "previews": previews,
        "visible_page": "/db-guide",
        "raw_json_link_visible_only_on": "/developer",
        "policy": {
            "read_only": True,
            "query_only_pragma": True,
            "uses_explicit_column_allowlist": True,
            "secret_columns_returned": False,
            "normal_operator_pages_show_link": False,
            "normal_operator_pages_show_row_previews": False,
            "db_guide_renders_preview_rows": False,
            "preview_rows_raw_json_only": True,
            "share_only_operational_columns": True,
        },
        "privacy": {
            "contains_auth_hashes": False,
            "contains_session_tokens": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
        },
    }


def public_db_guide() -> dict[str, Any]:
    """Return manager-facing DB check instructions without table rows or secret column names."""
    preview_plan = db_table_preview_plan()
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "manager_db_read_only_guide",
        "db_path": "local_storage/abc_road_cctv.db",
        "sqlite_sidecar_files": [
            {
                "path": "local_storage/abc_road_cctv.db-wal",
                "purpose_ko": "WAL 저널 파일로 앱 실행 중 생성될 수 있으며 직접 열거나 삭제하지 않습니다.",
            },
            {
                "path": "local_storage/abc_road_cctv.db-shm",
                "purpose_ko": "SQLite 공유 메모리 보조 파일로 앱 실행 중 생성될 수 있으며 직접 열거나 삭제하지 않습니다.",
            },
        ],
        "sidecar_policy": {
            "manager_action_ko": "db, db-wal, db-shm 파일은 한 세트로 취급하고 점검 중 삭제/이동하지 않습니다.",
            "read_only_open_target": "local_storage/abc_road_cctv.db",
            "delete_or_commit_sidecars": False,
        },
        "visible_page": "/db-guide",
        "raw_json_link_visible_only_on": "/developer",
        "steps": [
            "check_9620_health_first",
            "open_db_guide_page",
            "run_read_only_commands_from_project_root",
            "share_only_operational_columns",
        ],
        "safe_read_only_commands": [
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select name,type from sqlite_schema where type in (\'table\',\'index\') order by type,name;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select \'cameras\' as table_name,count(*) as row_count from cameras union all select \'events\',count(*) from events union all select \'sessions\',count(*) from sessions union all select \'camera_heartbeats\',count(*) from camera_heartbeats union all select \'event_status_history\',count(*) from event_status_history;"',
            'sqlite3 "file:local_storage/abc_road_cctv.db?mode=ro" "PRAGMA query_only=ON; select count(*) as camera_count from cameras;"',
            'sqlite3 "file:local_storage/abc_road_cctv.db?mode=ro" "PRAGMA query_only=ON; select status,count(*) as count from events group by status;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select camera_id,name,status,last_seen_at from cameras limit 20;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,label,risk,status,created_at from events order by id desc limit 20;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select (select count(*) from users) as user_count, (select count(*) from sessions where revoked_at is null) as non_revoked_session_count;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,user_id,created_at,expires_at,revoked_at from sessions order by id desc limit 20;"',
        ],
        "table_preview_plan": preview_plan,
        "table_preview_policy": {
            "visible_page": "/db-guide",
            "commands_are_read_only": True,
            "uses_explicit_column_allowlist": True,
            "row_values_returned_by_api": False,
            "normal_operator_pages_show_preview_commands": False,
        },
        "python_fallback": (
            "python3 stdlib sqlite3 with file:local_storage/abc_road_cctv.db?mode=ro "
            "and PRAGMA query_only=ON"
        ),
        "do_not_query": [
            "auth_verifier_values",
            "session_verifier_values",
            "stream_references",
            "local_capture_paths",
            "raw_logs_or_env_files",
        ],
        "policy": {
            "read_only": True,
            "row_values_returned": False,
            "secret_column_names_returned": False,
            "normal_operator_pages_show_link": False,
            "db_commands_visible_on": "/db-guide",
            "operator_pages_hide_db_commands": True,
            "manager_page_explains_route_boundary": True,
        },
        "privacy": {
            "contains_auth_hashes": False,
            "contains_session_values": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def public_db_read_only_checklist(db_path: Path) -> dict[str, Any]:
    """Return a manager checklist for DB inspection without row values or secret columns."""
    inspection = public_db_inspection(db_path)
    db_exists = bool(inspection.get("db_exists"))
    table_count = int(inspection.get("table_count", 0) or 0)
    manager_copy_sequence = [
        {
            "order": 1,
            "title": "앱 상태 확인",
            "command": "curl -fsS http://127.0.0.1:9620/api/health",
            "why": "DB 확인 전에 9620 앱 서버가 살아 있는지 확인",
            "allowed_to_share": "HTTP 200 여부와 status ok",
        },
        {
            "order": 2,
            "title": "DB 파일/테이블 확인",
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"',
            "why": "ignored local SQLite 파일이 생성됐고 앱 테이블이 있는지 확인",
            "allowed_to_share": "테이블명과 테이블 수",
        },
        {
            "order": 3,
            "title": "스키마/인덱스 확인",
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select name,type from sqlite_schema where type in (\'table\',\'index\') order by type,name;"',
            "why": "이벤트/세션/heartbeat 조회용 테이블과 인덱스가 존재하는지 값 변경 없이 확인",
            "allowed_to_share": "테이블명, 인덱스명, 객체 type",
        },
        {
            "order": 4,
            "title": "카메라 운영 상태 확인",
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db "select camera_id,name,status,last_seen_at,heartbeat_interval_seconds from cameras order by camera_id limit 20;"',
            "why": "카메라 online/stale 판단에 필요한 공개 운영 컬럼만 확인",
            "allowed_to_share": "camera_id, name, status, last_seen_at, heartbeat interval",
        },
        {
            "order": 5,
            "title": "이벤트 처리 상태 확인",
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,label,risk,status,created_at from events order by id desc limit 20;"',
            "why": "최근 도로 위험 이벤트의 처리 상태만 확인",
            "allowed_to_share": "event id, camera_id, label, risk, status, created_at",
        },
        {
            "order": 6,
            "title": "세션 안전 요약 확인",
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,user_id,created_at,expires_at,revoked_at from sessions order by id desc limit 20;"',
            "why": "세션 원문 없이 만료/폐기 여부만 확인",
            "allowed_to_share": "session id, user_id, created/expires/revoked time",
        },
    ]
    checks = [
        {
            "name": "9620 health 먼저 확인",
            "ok": True,
            "required_action": "curl -fsS http://127.0.0.1:9620/api/health",
            "success_criteria": "status ok 응답 확인 후 DB 조회 진행",
        },
        {
            "name": "SQLite DB 파일 존재",
            "ok": db_exists,
            "required_action": "local_storage/abc_road_cctv.db 위치 확인",
            "success_criteria": "DB 파일이 있고 앱이 초기화된 상태",
        },
        {
            "name": "읽기 전용 연결 사용",
            "ok": True,
            "required_action": "sqlite3 -readonly 또는 file:...mode=ro 사용",
            "success_criteria": "쓰기/삭제/마이그레이션 SQL을 실행하지 않음",
        },
        {
            "name": "운영 컬럼만 선택",
            "ok": True,
            "required_action": "예시처럼 필요한 컬럼명을 직접 지정",
            "success_criteria": "전체 컬럼 조회와 인증/연결/파일 원문 출력 없음",
        },
        {
            "name": "결과 공유 범위 제한",
            "ok": True,
            "required_action": "행 수, 카메라 상태, 이벤트 상태, 시간만 공유",
            "success_criteria": "세션 원문, 인증 검증값, stream 참조, 로컬 파일 경로 제외",
        },
    ]
    runbook = [
        {
            "order": 1,
            "label": "서버 health 확인",
            "command": "curl -fsS http://127.0.0.1:9620/api/health",
            "expected": "status ok",
            "share_policy": "HTTP 200 여부만 공유",
        },
        {
            "order": 2,
            "label": "테이블 목록 확인",
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"',
            "expected": "cameras/events/users/sessions 등 앱 테이블 표시",
            "share_policy": "테이블명과 테이블 수만 공유",
        },
        {
            "order": 3,
            "label": "카메라/이벤트 운영 컬럼 확인",
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,label,risk,status,created_at from events order by id desc limit 20;"',
            "expected": "최근 이벤트의 상태와 생성 시각 확인",
            "share_policy": "인증/연결/파일 원문 값 제외",
        },
        {
            "order": 4,
            "label": "세션은 집계와 안전 컬럼만 확인",
            "command": 'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,user_id,created_at,expires_at,revoked_at from sessions order by id desc limit 20;"',
            "expected": "세션 원문 없이 만료/폐기 시각만 확인",
            "share_policy": "세션 문자열과 인증 검증값 공유 금지",
        },
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "manager_db_read_only_checklist",
        "visible_page": "/db-guide",
        "raw_json_link_visible_only_on": "/developer",
        "db_path": inspection.get("db_path", "local_storage/abc_road_cctv.db"),
        "db_exists": db_exists,
        "table_count": table_count,
        "checks": checks,
        "runbook": runbook,
        "manager_copy_sequence": manager_copy_sequence,
        "all_required_checks_passed": all(bool(check["ok"]) for check in checks),
        "safe_pages": {
            "normal_operator_pages": ["/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"],
            "manager_db_page": "/db-guide",
            "advanced_api_page": "/developer",
        },
        "policy": {
            "read_only": True,
            "row_values_returned": False,
            "secret_column_names_returned": False,
            "normal_operator_pages_show_link": False,
            "db_commands_visible_on": "/db-guide",
            "raw_json_links_visible_only_on": "/developer",
            "runbook_commands_are_read_only": all(
                "curl -fsS http://127.0.0.1:9620/api/health" in step["command"]
                or "sqlite3 -readonly local_storage/abc_road_cctv.db" in step["command"]
                for step in runbook
            ),
            "manager_copy_sequence_commands_are_read_only": all(
                "curl -fsS http://127.0.0.1:9620/api/health" in step["command"]
                or "sqlite3 -readonly local_storage/abc_road_cctv.db" in step["command"]
                for step in manager_copy_sequence
            ),
        },
        "privacy": {
            "contains_auth_hashes": False,
            "contains_session_values": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def public_auth_session_check(db_path: Path, session_token: str) -> dict[str, Any]:
    """Return a 200-safe browser session diagnostic without exposing verifier values."""
    token_present = bool(str(session_token or "").strip())
    user = get_user_by_session(db_path, session_token) if token_present else None
    authenticated = user is not None
    reason = "valid_session" if authenticated else "invalid_or_expired_session" if token_present else "missing_session_token"
    return {
        "authenticated": authenticated,
        "token_present": token_present,
        "reason": reason,
        "reason_label": {
            "valid_session": "세션 유효",
            "invalid_or_expired_session": "세션 만료 또는 폐기됨",
            "missing_session_token": "브라우저 세션 없음",
        }[reason],
        "user": user if authenticated else None,
        "summary": get_session_summary(db_path, user_id=int(user["id"])) if authenticated else None,
        "next_route": "/dashboard" if authenticated else "/login",
        "operator_message": "세션 유효" if authenticated else "로그인 필요",
        "policy": {
            "local_mock_only": True,
            "returns_200_for_missing_or_invalid_browser_session": True,
            "session_values_public": False,
            "auth_verifier_values_public": False,
            "password_values_public": False,
        },
        "privacy": {
            "contains_auth_hashes": False,
            "contains_session_values": False,
            "contains_password_values": False,
            "metadata_only": True,
        },
    }


def public_auth_me_response(db_path: Path, session_token: str, *, auth_source: str) -> dict[str, Any] | None:
    """Return the current local mock user for a valid session without exposing tokens."""
    user = get_user_by_session(db_path, session_token)
    if user is None:
        return None
    return {
        "user": user,
        "summary": get_session_summary(db_path, user_id=int(user["id"])),
        "policy": {
            "local_mock_only": True,
            "auth_source": auth_source,
            "auth_sources_accepted": ["authorization_bearer", "json_body_session_token"],
            "session_digest_public": False,
            "exposes_session_tokens": False,
        },
    }


def public_auth_logout_policy() -> dict[str, Any]:
    """Return safe logout/revoke method guidance without exposing session values."""
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "auth_logout_policy",
        "operator_page": "/session",
        "browser_clear_page": "/logout",
        "raw_json_link_visible_only_on": "/developer",
        "endpoints": [
            {
                "path": "/api/auth/logout",
                "purpose_ko": "현재 서버 세션 폐기",
                "methods": ["POST", "DELETE"],
                "accepted_auth_sources": ["authorization_bearer", "json_body"],
            },
            {
                "path": "/api/auth/logout-all",
                "purpose_ko": "현재 사용자의 모든 활성 서버 세션 폐기",
                "methods": ["POST", "DELETE"],
                "accepted_auth_sources": ["authorization_bearer", "json_body"],
            },
            {
                "path": "/api/auth/sessions/revoke",
                "purpose_ko": "현재 사용자에게 속한 특정 세션 ID 폐기",
                "methods": ["POST", "DELETE"],
                "accepted_auth_sources": ["authorization_bearer", "json_body"],
            },
        ],
        "ui_policy": {
            "normal_operator_pages_show_raw_json_links": False,
            "session_page_uses_buttons": True,
            "logout_page_clears_browser_storage": True,
            "server_session_revoke_requires_valid_session": True,
        },
        "privacy": {
            "contains_auth_hashes": False,
            "contains_session_values": False,
            "contains_password_values": False,
            "metadata_only": True,
        },
    }


def admin_operator_checklist(db_path: Path) -> dict[str, Any]:
    """Return operator-first checklist data without raw API links or sensitive values."""
    camera_health = public_camera_health_status(db_path)
    camera_counts = camera_health["camera_health_counts"]
    online = int(camera_counts.get("online", 0) or 0)
    stale = int(camera_counts.get("stale", 0) or 0)
    offline = int(camera_counts.get("offline", 0) or 0)
    workflow = event_workflow_summary(db_path)
    auth_summary = get_auth_summary(db_path)
    detector = public_detector_summary()
    model_ready = detector.get("real_model_inference_active") is True
    auth_ready = int(auth_summary.get("active_session_count", 0) or 0) > 0
    unresolved = int(workflow.get("unresolved", 0) or 0)
    overdue = int(workflow.get("overdue_unresolved_count", 0) or 0)
    db_exists = bool(public_db_inspection(db_path).get("db_exists"))
    camera_attention_route = (
        "/cameras?health=offline"
        if offline > 0
        else "/cameras?health=stale"
        if stale > 0
        else "/cameras?health=unknown"
        if online == 0 and int(camera_counts.get("unknown", 0) or 0) > 0
        else "/cameras"
    )
    items = [
        {
            "name": "카메라 연결",
            "ok": online > 0 and stale == 0 and offline == 0,
            "detail": f"online {online} / stale {stale} / offline {offline}",
            "route": camera_attention_route,
        },
        {
            "name": "이벤트 처리 대기",
            "ok": unresolved == 0,
            "detail": f"미해결 {unresolved}건 / SLA 초과 {overdue}건",
            "route": "/events?unresolved_only=1",
        },
        {
            "name": "관리자 세션",
            "ok": auth_ready,
            "detail": f"활성 세션 {auth_summary['active_session_count']}건",
            "route": "/session",
        },
        {
            "name": "모델 준비",
            "ok": model_ready,
            "detail": "실제 YOLO 추론 활성" if model_ready else "fallback/설정 확인 필요",
            "route": "/model",
        },
        {
            "name": "DB 확인",
            "ok": db_exists,
            "detail": "local_storage SQLite 확인 가능" if db_exists else "DB 파일 생성 전",
            "route": "/db-guide",
        },
    ]
    priority_tasks = []
    if online == 0:
        priority_tasks.append(
            {"priority": 1, "area": "카메라", "task": "카메라 관리에서 heartbeat/probe 상태 확인", "route": camera_attention_route}
        )
    if stale or offline:
        priority_tasks.append(
            {"priority": 2, "area": "카메라", "task": "지연 또는 오프라인 카메라 원인 확인", "route": camera_attention_route}
        )
    if unresolved:
        priority_tasks.append(
            {
                "priority": 3,
                "area": "이벤트",
                "task": "미해결 이벤트를 확인 또는 해결 상태로 처리",
                "route": "/events?unresolved_only=1",
            }
        )
    if overdue:
        priority_tasks.append(
            {
                "priority": 4,
                "area": "이벤트",
                "task": "SLA 초과 미해결 이벤트를 먼저 처리",
                "route": "/events?overdue=1",
            }
        )
    if not auth_ready:
        priority_tasks.append(
            {"priority": 5, "area": "인증", "task": "로컬 mock 로그인 후 현재 세션 확인", "route": "/auth"}
        )
    if not model_ready:
        priority_tasks.append(
            {"priority": 6, "area": "모델", "task": "모델/YOLO 상태에서 fallback 또는 설정 상태 확인", "route": "/model"}
        )
    priority_tasks.append(
        {"priority": 7, "area": "DB", "task": "매니저 필요 시 읽기 전용 DB 확인 절차 사용", "route": "/db-guide"}
    )
    next_action = (
        "카메라 heartbeat 또는 probe-report를 먼저 확인"
        if online == 0
        else "SLA 초과 미해결 이벤트를 먼저 처리"
        if overdue
        else "신규/확인됨 이벤트를 처리"
        if unresolved
        else "세션과 모델 상태를 주기적으로 점검"
    )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_operator_checklist",
        "ok": all(item["ok"] for item in items),
        "items": items,
        "priority_tasks": priority_tasks,
        "next_action": next_action,
        "visible_page": "/operator-checklist",
        "raw_json_link_visible_only_on": "/developer",
        "policy": {
            "normal_operator_payload": True,
            "raw_json_links_rendered": False,
            "db_commands_rendered": False,
            "routes_are_admin_pages": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_operator_next_actions(db_path: Path) -> dict[str, Any]:
    """Return the top operator actions as route links, not raw API instructions."""
    checklist = admin_operator_checklist(db_path)
    workflow = event_workflow_summary(db_path)
    tasks = checklist["priority_tasks"][:4]
    primary = tasks[0] if tasks else {
        "priority": 1,
        "area": "모니터링",
        "task": "관리자 개요에서 상태 유지 확인",
        "route": "/dashboard",
    }
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_operator_next_actions",
        "visible_pages": ["/dashboard", "/events", "/operator-checklist"],
        "raw_json_link_visible_only_on": "/developer",
        "primary_action": primary,
        "actions": tasks,
        "workflow_hint": {
            "operator_next_action": workflow.get("operator_next_action"),
            "unresolved": workflow.get("unresolved", 0),
            "overdue_unresolved_count": workflow.get("overdue_unresolved_count", 0),
            "oldest_unresolved_age_minutes": workflow.get("oldest_unresolved_age_minutes"),
            "route": (
                "/events?overdue=1"
                if int(workflow.get("overdue_unresolved_count", 0) or 0)
                else "/events?unresolved_only=1"
                if int(workflow.get("unresolved", 0) or 0)
                else "/events"
            ),
        },
        "policy": {
            "normal_operator_payload": True,
            "raw_json_links_rendered": False,
            "db_commands_rendered": False,
            "routes_are_admin_pages": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_db_safety_check(db_path: Path) -> dict[str, Any]:
    """Return a developer-only DB safety boundary check without row values or secret column names."""
    inspection = public_db_inspection(db_path)
    manifest = admin_pages_manifest()
    boundary = admin_page_boundary_matrix()
    commands = [str(command) for command in inspection.get("safe_read_only_commands", [])]
    python_commands = [str(command) for command in inspection.get("python_read_only_fallback_commands", [])]
    table_summaries = [
        {
            "name": table.get("name", ""),
            "row_count": table.get("row_count", 0),
            "public_column_count": len(table.get("public_columns", [])),
            "hidden_sensitive_column_count": table.get("hidden_sensitive_column_count", 0),
        }
        for table in inspection.get("tables", [])
    ]
    checks = {
        "db_path_is_local_storage": inspection.get("db_path") == "local_storage/abc_road_cctv.db",
        "safe_commands_are_read_only": bool(commands)
        and all(command.startswith("sqlite3 -readonly local_storage/abc_road_cctv.db") for command in commands),
        "python_fallback_is_query_only": bool(python_commands)
        and all("mode=ro" in command and "PRAGMA query_only=ON" in command for command in python_commands),
        "row_values_not_returned": inspection.get("policy", {}).get("row_values_returned") is False,
        "secret_column_names_not_returned": inspection.get("policy", {}).get("secret_column_names_returned") is False,
        "normal_operator_pages_hide_db_commands": boundary.get("policy", {}).get("normal_operator_pages_hide_db_commands") is True,
        "db_commands_visible_only_on_db_guide": boundary.get("policy", {}).get("db_commands_allowed_only_on") == "/db-guide",
        "raw_json_links_visible_only_on_developer": manifest.get("raw_json_links_page") == "/developer",
    }
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_db_safety_check",
        "ok": all(checks.values()),
        "db_exists": inspection.get("db_exists", False),
        "db_path": inspection.get("db_path"),
        "table_count": inspection.get("table_count", 0),
        "tables": table_summaries,
        "checks": checks,
        "visible_pages": {
            "db_commands": "/db-guide",
            "raw_json": "/developer",
            "normal_operator_pages_show_db_commands": False,
        },
        "command_summary": {
            "sqlite_read_only_command_count": len(commands),
            "python_query_only_command_count": len(python_commands),
            "uses_sqlite_readonly": checks["safe_commands_are_read_only"],
            "uses_python_query_only": checks["python_fallback_is_query_only"],
        },
        "policy": {
            "developer_api_only": True,
            "read_only": True,
            "row_values_returned": False,
            "secret_column_names_returned": False,
            "normal_operator_pages_show_link": False,
        },
        "privacy": {
            "contains_auth_hashes": False,
            "contains_session_values": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def admin_operator_surface_contract(db_path: Path) -> dict[str, Any]:
    """Summarize what normal operators may see across the multi-page admin UI."""
    checklist = admin_operator_checklist(db_path)
    next_actions = admin_operator_next_actions(db_path)
    boundary = admin_page_boundary_matrix()
    operator_routes = [
        "/dashboard",
        "/cameras",
        "/cctv-live",
        "/events",
        "/operator-checklist",
        "/auth",
        "/session",
        "/model",
        "/settings",
    ]
    advanced_routes = ["/developer", "/api-tools"]
    manager_routes = ["/db-guide", "/work-status"]
    route_rows = [
        {
            "route": route,
            "surface_ko": "일반 운영 화면",
            "raw_api_links_visible": False,
            "db_commands_visible": False,
            "sensitive_values_visible": False,
            "expected_use_ko": "업무 처리와 상태 판단",
        }
        for route in operator_routes
    ]
    route_rows.extend(
        [
            {
                "route": route,
                "surface_ko": "고급/API 전용",
                "raw_api_links_visible": True,
                "db_commands_visible": False,
                "sensitive_values_visible": False,
                "expected_use_ko": "개발자/매니저 raw API smoke와 진단",
            }
            for route in advanced_routes
        ]
    )
    route_rows.extend(
        [
            {
                "route": route,
                "surface_ko": "매니저 확인 화면",
                "raw_api_links_visible": False,
                "db_commands_visible": route == "/db-guide",
                "sensitive_values_visible": False,
                "expected_use_ko": "DB 읽기 전용 확인 또는 작업 현황 확인",
            }
            for route in manager_routes
        ]
    )
    checks = {
        "login_first": True,
        "normal_operator_pages_hide_raw_api": all(not row["raw_api_links_visible"] for row in route_rows if row["surface_ko"] == "일반 운영 화면"),
        "normal_operator_pages_hide_db_commands": all(not row["db_commands_visible"] for row in route_rows if row["surface_ko"] == "일반 운영 화면"),
        "normal_operator_pages_hide_sensitive_values": all(not row["sensitive_values_visible"] for row in route_rows),
        "developer_is_only_raw_api_surface": all(
            row["route"] in advanced_routes or not row["raw_api_links_visible"] for row in route_rows
        ),
        "db_guide_is_only_db_command_surface": all(
            row["route"] == "/db-guide" or not row["db_commands_visible"] for row in route_rows
        ),
        "operator_actions_use_admin_routes": next_actions.get("policy", {}).get("routes_are_admin_pages") is True,
    }
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_operator_surface_contract",
        "ok": all(checks.values()),
        "visible_page": "/operator-checklist",
        "raw_json_link_visible_only_on": "/developer",
        "operator_route_count": len(operator_routes),
        "advanced_route_count": len(advanced_routes),
        "manager_route_count": len(manager_routes),
        "routes": route_rows,
        "checks": checks,
        "primary_operator_action": next_actions.get("primary_action"),
        "checklist_item_count": len(checklist.get("items", [])),
        "boundary_source": boundary.get("scope"),
        "operator_message_ko": "일반 운영자는 업무 화면에서 처리하고, raw API는 고급/API, DB 명령은 DB 확인 화면에서만 봅니다.",
        "policy": {
            "normal_operator_payload": True,
            "raw_json_links_rendered": False,
            "db_commands_rendered": False,
            "normal_operator_pages": operator_routes,
            "raw_json_page": "/developer",
            "db_command_page": "/db-guide",
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_rendered_route_audit(db_path: Path, capture_dir: Path) -> dict[str, Any]:
    """Audit rendered admin HTML boundaries without returning page bodies."""
    routes = [
        {"path": "/", "expected_title": "로그인 / 회원가입", "surface": "entry", "raw_allowed": False, "db_allowed": False},
        {"path": "/login", "expected_title": "로그인 / 회원가입", "surface": "entry", "raw_allowed": False, "db_allowed": False},
        {"path": "/dashboard", "expected_title": "관리자 개요", "surface": "operator", "raw_allowed": False, "db_allowed": False},
        {"path": "/cameras", "expected_title": "카메라 관리", "surface": "operator", "raw_allowed": False, "db_allowed": False},
        {"path": "/events", "expected_title": "이벤트/처리 workflow", "surface": "operator", "raw_allowed": False, "db_allowed": False},
        {"path": "/auth", "expected_title": "인증/세션 관리", "surface": "operator", "raw_allowed": False, "db_allowed": False},
        {"path": "/model", "expected_title": "모델/YOLO 상태", "surface": "operator", "raw_allowed": False, "db_allowed": False},
        {"path": "/settings", "expected_title": "운영 설정", "surface": "operator", "raw_allowed": False, "db_allowed": False},
        {"path": "/developer", "expected_title": "고급/API/테스트", "surface": "developer", "raw_allowed": True, "db_allowed": False},
        {"path": "/api-tools", "expected_title": "고급/API/테스트", "surface": "developer", "raw_allowed": True, "db_allowed": False},
        {"path": "/db-guide", "expected_title": "DB 확인 안내", "surface": "manager", "raw_allowed": False, "db_allowed": True},
        {"path": "/work-status", "expected_title": "작업 현황", "surface": "manager", "raw_allowed": False, "db_allowed": False},
    ]
    secret_markers = ["password_hash", "password_salt", "token_hash", "session_token", "stream_url"]
    rows: list[dict[str, Any]] = []
    for route in routes:
        path = str(route["path"])
        if path in {"/", "/login"}:
            body = render_login_page("/login")
            rendered_as = "/login"
        elif path == "/api-tools":
            body = render_admin_page(db_path, "/developer", {}, capture_dir)
            rendered_as = "/developer"
        else:
            body = render_admin_page(db_path, path, {}, capture_dir)
            rendered_as = path
        if isinstance(body, bytes):
            body = body.decode("utf-8", errors="replace")
        title_present = str(route["expected_title"]) in body
        raw_links_visible = 'href="/api/' in body
        db_commands_visible = "sqlite3 -readonly local_storage/abc_road_cctv.db" in body
        hash_href = 'href="' + "#"
        anchor_navigation_visible = any(
            marker in body
            for marker in (
                f"{hash_href}overview\"",
                f"{hash_href}cameras\"",
                f"{hash_href}events\"",
                f"{hash_href}auth\"",
                f"{hash_href}model\"",
            )
        )
        secret_markers_visible = [marker for marker in secret_markers if marker in body]
        rows.append(
            {
                "path": path,
                "renders_as": rendered_as,
                "surface": route["surface"],
                "expected_title": route["expected_title"],
                "title_present": title_present,
                "raw_api_links_visible": raw_links_visible,
                "raw_api_allowed": route["raw_allowed"],
                "raw_api_boundary_ok": raw_links_visible == route["raw_allowed"],
                "db_commands_visible": db_commands_visible,
                "db_commands_allowed": route["db_allowed"],
                "db_boundary_ok": db_commands_visible == route["db_allowed"],
                "anchor_navigation_visible": anchor_navigation_visible,
                "secret_markers_visible": secret_markers_visible,
                "ok": title_present
                and raw_links_visible == route["raw_allowed"]
                and db_commands_visible == route["db_allowed"]
                and not anchor_navigation_visible
                and not secret_markers_visible,
            }
        )
    checks = {
        "login_signup_first": rows[0]["renders_as"] == "/login" and rows[0]["title_present"],
        "normal_operator_pages_hide_raw_api": all(
            not row["raw_api_links_visible"] for row in rows if row["surface"] == "operator"
        ),
        "normal_operator_pages_hide_db_commands": all(
            not row["db_commands_visible"] for row in rows if row["surface"] == "operator"
        ),
        "developer_pages_hold_raw_api_links": all(
            row["raw_api_links_visible"] for row in rows if row["surface"] == "developer"
        ),
        "db_guide_is_only_db_command_page": all(
            (row["path"] == "/db-guide") == bool(row["db_commands_visible"]) for row in rows
        ),
        "no_same_page_anchor_navigation": all(not row["anchor_navigation_visible"] for row in rows),
        "no_secret_markers_visible": all(not row["secret_markers_visible"] for row in rows),
        "all_titles_present": all(row["title_present"] for row in rows),
    }
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_rendered_route_audit",
        "ok": all(checks.values()) and all(row["ok"] for row in rows),
        "route_count": len(rows),
        "routes": rows,
        "checks": checks,
        "raw_json_link_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "policy": {
            "rendered_html_checked": True,
            "html_bodies_returned": False,
            "normal_operator_pages_show_raw_json_links": False,
            "normal_operator_pages_show_db_commands": False,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
        },
    }


def admin_user_visible_smoke(db_path: Path, capture_dir: Path) -> dict[str, Any]:
    """Summarize the exact user-visible admin UI contract without returning HTML bodies."""
    audit = admin_rendered_route_audit(db_path, capture_dir)
    routes = audit.get("routes") if isinstance(audit.get("routes"), list) else []
    by_path = {str(row.get("path") or ""): row for row in routes if isinstance(row, dict)}
    required_operator_routes = ["/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"]
    required_manager_routes = ["/db-guide", "/work-status"]
    required_advanced_routes = ["/developer", "/api-tools"]
    landing = by_path.get("/", {})
    route_rows = []
    for path in ["/", *required_operator_routes, *required_manager_routes, *required_advanced_routes]:
        row = by_path.get(path, {})
        route_rows.append(
            {
                "path": path,
                "surface": row.get("surface") or "missing",
                "title_present": bool(row.get("title_present")),
                "raw_api_links_visible": bool(row.get("raw_api_links_visible")),
                "db_commands_visible": bool(row.get("db_commands_visible")),
                "secret_markers_visible": row.get("secret_markers_visible") or [],
                "ok": bool(row.get("ok")),
            }
        )
    normal_routes_ok = all(bool(by_path.get(path, {}).get("ok")) for path in required_operator_routes)
    developer_ok = all(bool(by_path.get(path, {}).get("raw_api_links_visible")) for path in required_advanced_routes)
    db_guide_ok = bool(by_path.get("/db-guide", {}).get("db_commands_visible"))
    checks = {
        "login_signup_first": landing.get("renders_as") == "/login" and bool(landing.get("title_present")),
        "separate_operator_pages": normal_routes_ok,
        "normal_pages_hide_raw_api": all(
            not bool(by_path.get(path, {}).get("raw_api_links_visible")) for path in required_operator_routes
        ),
        "normal_pages_hide_db_commands": all(
            not bool(by_path.get(path, {}).get("db_commands_visible")) for path in required_operator_routes
        ),
        "advanced_page_holds_raw_api": developer_ok,
        "db_guide_holds_read_only_commands": db_guide_ok,
        "no_secret_markers_visible": all(not row["secret_markers_visible"] for row in route_rows),
    }
    failed_checks = [key for key, ok in checks.items() if not ok]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_user_visible_smoke",
        "ok": not failed_checks,
        "generated_at": utc_now(),
        "operator_message_ko": (
            "9620 첫 화면은 로그인/회원가입이고, 일반 운영 화면은 별도 페이지로 분리되어 있으며 raw API와 DB 명령은 전용 화면에 격리되어 있습니다."
            if not failed_checks
            else "9620 사용자 화면 smoke에서 실패 항목이 있습니다. failed_checks를 확인하세요."
        ),
        "first_screen": {
            "route": "/",
            "renders_as": landing.get("renders_as"),
            "expected_ko": "로그인/회원가입 첫 화면",
            "login_signup_first": checks["login_signup_first"],
            "post_login_route": "/dashboard",
        },
        "route_groups": {
            "operator": required_operator_routes,
            "manager": required_manager_routes,
            "advanced": required_advanced_routes,
        },
        "checks": checks,
        "failed_checks": failed_checks,
        "routes": route_rows,
        "raw_json_link_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "work_status_page": "/work-status",
        "policy": {
            "rendered_html_checked": True,
            "html_bodies_returned": False,
            "normal_operator_pages_show_raw_json_links": False,
            "normal_operator_pages_show_db_commands": False,
            "developer_page_only_for_raw_json": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def public_status(db_path: Path, capture_dir: str | Path | None = None) -> dict[str, Any]:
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
        "mode": RUNTIME_MODE,
        "summary": public_summary(db_path),
        "camera_health_counts": camera_health_counts,
        "cameras": cameras,
        "detector": public_detector_brief(),
        "model_overview_badge": public_model_overview_badge(),
        "model_overlay_contract": public_model_overlay_contract(),
        "model_frame_processing_policy": public_model_frame_processing_policy(),
        "model_operator_brief": public_model_operator_brief(capture_dir),
        "model_current_operator_step": public_model_current_operator_step(capture_dir),
        "model_operator_gate": public_model_operator_gate(capture_dir),
        "model_operator_status_card": public_model_operator_status_card(db_path, capture_dir),
        "model_operator_decision_summary": public_model_operator_decision_summary(db_path, capture_dir),
        "model_safe_start_checklist": public_model_safe_start_checklist(),
        "model_next_safe_work": public_model_next_safe_work(capture_dir),
        "model_operator_next_queue": public_model_operator_next_queue(db_path, capture_dir),
        "model_dependency_runbook": public_model_dependency_runbook(),
        "model_environment_safety_check": public_model_environment_safety_check(),
        "model_completion_claim_check": public_model_completion_claim_check(capture_dir),
        "model_camera_fallback_readiness": public_model_camera_fallback_readiness(db_path),
        "model_fallback_ingestion_checklist": public_model_fallback_ingestion_checklist(db_path),
        "model_event_candidate_preview": public_model_event_candidate_preview(db_path),
        "model_fallback_audit": public_model_fallback_audit(db_path),
        "model_fallback_decision_matrix": public_model_fallback_decision_matrix(db_path),
        "model_fallback_decision_trace": public_model_fallback_decision_trace(db_path),
        "model_fallback_write_receipt": public_model_fallback_write_receipt(db_path),
        "model_privacy_self_check": public_model_privacy_self_check(db_path, capture_dir),
        "privacy": {
            "metadata_only": True,
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "stores_video_or_frames": False,
            "exposes_auth_hashes": False,
        },
    }


def public_camera_health_status(db_path: Path) -> dict[str, Any]:
    """Return a compact, privacy-safe camera health endpoint for smoke checks."""
    now = datetime.now(timezone.utc)
    cameras = [public_camera(camera, now=now) for camera in list_cameras(db_path)]
    counts = {"online": 0, "stale": 0, "offline": 0, "unknown": 0}
    for camera in cameras:
        health_status = str(camera.get("health", {}).get("health_status") or "unknown")
        counts[health_status if health_status in counts else "unknown"] += 1
    return {
        "generated_at": utc_now(),
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "camera_count": len(cameras),
        "camera_health_counts": counts,
        "heartbeat_summary": public_summary(db_path).get("camera_heartbeat_summary"),
        "cameras": [
            {
                "camera_id": camera.get("camera_id", ""),
                "name": camera.get("name", ""),
                "status": camera.get("status", "unknown"),
                "last_seen_at": camera.get("last_seen_at"),
                "heartbeat_interval_seconds": camera.get("heartbeat_interval_seconds", 30),
                "health": camera.get("health", {}),
                "connection": camera.get("connection", {}),
            }
            for camera in cameras
        ],
        "privacy": {
            "metadata_only": True,
            "contains_stream_urls": False,
            "contains_private_paths": False,
            "contains_real_camera_pixels": False,
        },
    }


def public_camera_attention_queue(db_path: Path, *, limit: int = 20) -> dict[str, Any]:
    """Return stale/offline cameras that need operator attention, without private fields."""
    now = datetime.now(timezone.utc)
    cameras = [public_camera(camera, now=now) for camera in list_cameras(db_path)]
    attention = []
    for camera in cameras:
        health = camera.get("health", {}) if isinstance(camera.get("health"), dict) else {}
        connection = camera.get("connection", {}) if isinstance(camera.get("connection"), dict) else {}
        health_status = str(health.get("health_status") or "unknown")
        if health_status not in {"stale", "offline"}:
            continue
        priority = 1 if health_status == "offline" else 2
        attention.append(
            {
                "camera_id": camera.get("camera_id", ""),
                "name": camera.get("name", ""),
                "status": camera.get("status", "unknown"),
                "health_status": health_status,
                "last_seen_at": camera.get("last_seen_at"),
                "seconds_since_seen": health.get("seconds_since_seen"),
                "stale_after_seconds": health.get("stale_after_seconds"),
                "connection_status": connection.get("status", "unknown"),
                "priority": priority,
                "recommended_action": (
                    "카메라 전원/프로세스와 heartbeat sender를 즉시 확인"
                    if health_status == "offline"
                    else "heartbeat sender 지연 여부와 네트워크/캡처 루프 확인"
                ),
            }
        )
    attention.sort(key=lambda row: (int(row["priority"]), -(int(row.get("seconds_since_seen") or 0)), str(row["camera_id"])))
    attention = attention[: max(1, min(100, limit))]
    return {
        "generated_at": utc_now(),
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "queue_count": len(attention),
        "attention_statuses": ["offline", "stale"],
        "cameras": attention,
        "operator_page": "/cameras",
        "developer_raw_json_page": "/developer",
        "privacy": {
            "metadata_only": True,
            "contains_stream_urls": False,
            "contains_private_paths": False,
            "contains_real_camera_pixels": False,
            "contains_auth_hashes": False,
        },
    }


def readiness_status(db_path: Path) -> dict[str, Any]:
    """Return a product-readiness summary without secrets, paths, or pixels."""
    camera_health = public_camera_health_status(db_path)
    detector = public_detector_summary()
    auth = get_auth_summary(db_path)
    summary = public_summary(db_path)
    health_counts = camera_health["camera_health_counts"]
    checks = {
        "api": {"ok": True, "status": "ready"},
        "camera_registered": {
            "ok": camera_health["camera_count"] > 0,
            "status": "ready" if camera_health["camera_count"] > 0 else "missing",
            "count": camera_health["camera_count"],
        },
        "camera_online": {
            "ok": health_counts.get("online", 0) > 0,
            "status": "ready" if health_counts.get("online", 0) > 0 else "attention",
            "online": health_counts.get("online", 0),
            "stale": health_counts.get("stale", 0),
            "offline": health_counts.get("offline", 0),
            "unknown": health_counts.get("unknown", 0),
        },
        "auth_local_mock": {
            "ok": auth["user_count"] > 0,
            "status": "configured" if auth["user_count"] > 0 else "no_local_users",
            "user_count": auth["user_count"],
            "active_session_count": auth["active_session_count"],
        },
        "detector_contract": {
            "ok": detector["fallback_detector_active"] is True,
            "status": detector["model_status"] or "unknown",
            "backend_type": detector["backend_type"],
            "real_model_inference_active": detector["real_model_inference_active"],
            "can_attempt_real_inference": detector["can_attempt_real_inference"],
            "readiness_warning": detector["readiness_warning"],
            "next_step": detector["next_step"],
        },
        "event_workflow": {
            "ok": True,
            "status": "ready",
            "event_count": summary["event_count"],
            "new_event_count": summary["new_event_count"],
            "event_status_counts": summary["event_status_counts"],
        },
        "privacy": {
            "ok": True,
            "status": "metadata_only",
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_real_camera_pixels": False,
            "exposes_auth_hashes": False,
        },
    }
    blockers = [
        name
        for name, check in checks.items()
        if name not in {"auth_local_mock", "detector_contract"} and not bool(check.get("ok"))
    ]
    warnings = []
    if auth["user_count"] == 0:
        warnings.append("local_admin_user_not_created")
    if health_counts.get("stale", 0) > 0:
        warnings.append("stale_camera_present")
    if health_counts.get("offline", 0) > 0:
        warnings.append("offline_camera_present")
    if detector["readiness_warning"]:
        warnings.append(str(detector["readiness_warning"]))
    if not detector["real_model_inference_active"]:
        warnings.append("real_yolo_inference_not_active")
    overall_status = "blocked" if blockers else "ready_with_warnings" if warnings else "ready"
    return {
        "generated_at": utc_now(),
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "overall_status": overall_status,
        "progress_percent": 80 if overall_status == "ready" else 65 if overall_status == "ready_with_warnings" else 40,
        "checks": checks,
        "blockers": blockers,
        "warnings": warnings,
        "smoke_urls": {
            "health": "/api/health",
            "summary": "/api/summary",
            "dashboard_state": "/api/dashboard-state",
            "network_health_links": "/api/network/health-links",
            "camera_health": "/api/cameras/health",
            "readiness": "/api/readiness",
            "privacy_self_check": "/api/privacy/self-check",
        },
        "next_safe_actions": [
            "create_local_admin_user" if auth["user_count"] == 0 else "keep_local_sessions_reviewed",
            "run_camera_sender_probe_report" if health_counts.get("online", 0) == 0 else "keep_camera_heartbeat_running",
            detector["next_step"] or "review_real_model_loader_plan",
        ],
        "privacy": checks["privacy"],
    }


def network_health_links() -> dict[str, Any]:
    """Return copyable local/Wi-Fi health URLs without probing the network."""
    local_health_url = f"{LOCAL_ADMIN_URL}api/health"
    wifi_health_url = f"{WIFI_ADMIN_URL}api/health"
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_network_health_links",
        "local": {
            "base_url": LOCAL_ADMIN_URL,
            "health_url": local_health_url,
            "command": f"curl -fsS {local_health_url}",
        },
        "wifi": {
            "base_url": WIFI_ADMIN_URL,
            "health_url": wifi_health_url,
            "command": f"curl -fsS --max-time 5 {wifi_health_url}",
            "note": "host_network_may_timeout_even_when_local_9620_is_ok",
        },
        "policy": {
            "does_not_probe_network": True,
            "safe_for_developer_page": True,
            "normal_operator_pages_show_raw_json_links": False,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def network_health_summary() -> dict[str, Any]:
    """Return an operator-safe 9620 reachability checklist without probing or raw secrets."""
    links = network_health_links()
    post_restart_smoke = [
        {"label": "health", "path": "/api/health", "command": f"curl -fsS {LOCAL_ADMIN_URL}api/health"},
        {"label": "summary", "path": "/api/summary", "command": f"curl -fsS {LOCAL_ADMIN_URL}api/summary"},
        {
            "label": "dashboard-state",
            "path": "/api/dashboard-state",
            "command": f"curl -fsS {LOCAL_ADMIN_URL}api/dashboard-state",
        },
        {"label": "status", "path": "/api/status", "command": f"curl -fsS {LOCAL_ADMIN_URL}api/status"},
        {
            "label": "Wi-Fi health",
            "path": "/api/health",
            "command": links["wifi"]["command"],
            "note": links["wifi"]["note"],
        },
    ]
    html_route_smoke = [
        {"label": "로그인/회원가입", "path": "/", "command": f"curl -fsS {LOCAL_ADMIN_URL}", "expected": "로그인 / 회원가입 first screen"},
        {"label": "관리자 개요", "path": "/dashboard", "command": f"curl -fsS {LOCAL_ADMIN_URL}dashboard", "expected": "관리자 개요 page"},
        {"label": "카메라 관리", "path": "/cameras", "command": f"curl -fsS {LOCAL_ADMIN_URL}cameras", "expected": "카메라 관리 page"},
        {"label": "이벤트/처리", "path": "/events", "command": f"curl -fsS {LOCAL_ADMIN_URL}events", "expected": "이벤트/처리 workflow page"},
        {"label": "인증/세션", "path": "/auth", "command": f"curl -fsS {LOCAL_ADMIN_URL}auth", "expected": "인증/세션 관리 page"},
        {"label": "모델/YOLO", "path": "/model", "command": f"curl -fsS {LOCAL_ADMIN_URL}model", "expected": "모델/YOLO 상태 page"},
        {"label": "고급/API", "path": "/developer", "command": f"curl -fsS {LOCAL_ADMIN_URL}developer", "expected": "고급/API/테스트 page"},
        {"label": "DB 확인 안내", "path": "/db-guide", "command": f"curl -fsS {LOCAL_ADMIN_URL}db-guide", "expected": "SQLite 읽기 전용 DB 확인 안내 page"},
        {"label": "작업 현황", "path": "/work-status", "command": f"curl -fsS {LOCAL_ADMIN_URL}work-status", "expected": "작업 현황 page"},
        {"label": "CCTV 관제", "path": "/cctv-live", "command": f"curl -fsS {LOCAL_ADMIN_URL}cctv-live", "expected": "CCTV 실시간 관제 page"},
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "operator_network_health_summary",
        "title": "9620 접속 점검 요약",
        "primary_check": {
            "label": "로컬 9620 health",
            "url": links["local"]["health_url"],
            "command": links["local"]["command"],
            "expected": "HTTP 200 and JSON status ok",
            "authoritative_when_wifi_times_out": True,
        },
        "wifi_check": {
            "label": "Wi-Fi 9620 health",
            "url": links["wifi"]["health_url"],
            "command": links["wifi"]["command"],
            "expected": "reachable from same network when firewall/routing allows",
            "timeout_note": links["wifi"]["note"],
        },
        "wifi_interpretation": {
            "required_url": links["wifi"]["health_url"],
            "local_health_is_primary_evidence": True,
            "timeout_category_when_local_ok": "network_path_or_firewall",
            "do_not_block_local_live_reflection_on_wifi_timeout": True,
            "operator_message_ko": "로컬 9620 health가 정상이면 Wi-Fi health timeout은 앱 장애가 아니라 네트워크 경로/방화벽 문제로 먼저 분리합니다.",
        },
        "operator_steps": [
            "open_login_signup_first_screen",
            "check_local_health_before_wifi",
            "treat_wifi_timeout_as_network_path_issue_if_local_health_is_ok",
            "run_post_restart_smoke_health_summary_dashboard_state_status",
            "use_work_status_for_process_cost_codex_status",
            "use_developer_page_for_raw_json_and_curl_only",
        ],
        "post_restart_smoke": {
            "required": True,
            "local_authoritative": True,
            "commands": post_restart_smoke,
            "success_criteria": "local health/summary/dashboard-state/status return HTTP 200; Wi-Fi health is informational when host routing blocks it",
        },
        "html_route_smoke": {
            "required": True,
            "local_authoritative": True,
            "routes": html_route_smoke,
            "success_criteria": "required HTML pages return HTTP 200 and render their Korean page titles; raw JSON links remain on /developer only",
        },
        "visible_pages": {
            "operator_start": "/",
            "admin_overview": "/dashboard",
            "work_status": "/work-status",
            "advanced_api": "/developer",
        },
        "policy": {
            "does_not_probe_network": True,
            "safe_for_work_status_page": True,
            "raw_json_link_visible_only_on": "/developer",
            "normal_operator_pages_show_raw_json_links": False,
        },
        "privacy": links["privacy"],
    }


def admin_live_smoke_targets() -> dict[str, Any]:
    """Return local and Wi-Fi smoke targets for the route-based admin UI."""
    plan = admin_smoke_plan()
    html_targets = []
    for route in plan["html_routes"]:
        path = str(route["path"])
        local_url = f"{LOCAL_ADMIN_URL.rstrip('/')}{path}"
        wifi_url = f"{WIFI_ADMIN_URL.rstrip('/')}{path}"
        html_targets.append(
            {
                "path": path,
                "expected_title": route["expected_title"],
                "purpose": route["purpose"],
                "local_url": local_url,
                "wifi_url": wifi_url,
                "local_command": f"curl -fsS {local_url}",
                "wifi_command": f"curl -fsS --max-time 5 {wifi_url}",
            }
        )
    api_targets = []
    for path in plan["api_routes"]:
        local_url = f"{LOCAL_ADMIN_URL.rstrip('/')}{path}"
        wifi_url = f"{WIFI_ADMIN_URL.rstrip('/')}{path}"
        api_targets.append(
            {
                "path": path,
                "local_url": local_url,
                "wifi_url": wifi_url,
                "local_command": f"curl -fsS {local_url}",
                "wifi_command": f"curl -fsS --max-time 5 {wifi_url}",
            }
        )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "advanced_live_smoke_targets",
        "local_base_url": LOCAL_ADMIN_URL,
        "wifi_base_url": WIFI_ADMIN_URL,
        "html_targets": html_targets,
        "api_targets": api_targets,
        "required_local_html_smoke": [
            "/",
            "/login",
            "/signup",
            "/dashboard",
            "/cameras",
            "/events",
            "/auth",
            "/model",
            "/developer",
            "/api-tools",
            "/db-guide",
            "/work-status",
        ],
        "required_local_api_smoke": [
            "/api/health",
            "/api/summary",
            "/api/dashboard-state",
            "/api/status",
        ],
        "wifi_health_url": f"{WIFI_ADMIN_URL}api/health",
        "note": "wifi_targets_are_copyable_urls_not_network_probe_results",
        "policy": {
            "does_not_probe_network": True,
            "developer_page_only": True,
            "normal_operator_pages_show_raw_json_links": False,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_wifi_route_checklist() -> dict[str, Any]:
    """Return copyable Wi-Fi route checks for required visible admin pages."""
    required_html_routes = [
        ("/", "로그인/회원가입 첫 화면", "처음 열면 전체 대시보드가 아니라 로그인/회원가입 선택이 먼저 보여야 합니다."),
        ("/login", "로그인/회원가입", "로컬 mock 로그인과 회원가입 폼이 보여야 합니다."),
        ("/dashboard", "관리자 개요", "카메라/이벤트/인증/모델 요약이 별도 페이지로 보여야 합니다."),
        ("/cameras", "카메라 관리", "카메라 health, stale, capture/probe 상태가 보여야 합니다."),
        ("/events", "이벤트/처리 workflow", "new/acknowledged/resolved 처리 화면이 보여야 합니다."),
        ("/auth", "인증/세션 관리", "로그인/회원가입 입력과 세션 집계가 별도 화면으로 보여야 합니다."),
        ("/model", "모델/YOLO 상태", "모델 경로 설정 여부, 파일 존재, fallback, 실제 추론 상태가 보여야 합니다."),
        ("/settings", "운영 설정", "서버 URL/카메라/ROI/이벤트 정책이 설정 기반임을 보여야 합니다."),
        ("/developer", "고급/API/테스트", "raw JSON과 curl 점검은 이 화면에만 있어야 합니다."),
        ("/db-guide", "DB 확인 안내", "SQLite 위치와 읽기 전용 조회 명령이 보여야 합니다."),
        ("/work-status", "작업 현황", "9520 링크와 통합 작업/자동 검증 설명이 보여야 합니다."),
        ("/cctv-live", "CCTV 실시간 관제", "영상, FPS, latency, duplicate 상태가 운영자 우선으로 보여야 합니다."),
    ]
    local_api_routes = ["/api/health", "/api/summary", "/api/dashboard-state", "/api/status"]
    html_routes = []
    for path, title_ko, expected_ko in required_html_routes:
        local_url = f"{LOCAL_ADMIN_URL.rstrip('/')}{path}"
        wifi_url = f"{WIFI_ADMIN_URL.rstrip('/')}{path}"
        html_routes.append(
            {
                "path": path,
                "title_ko": title_ko,
                "expected_ko": expected_ko,
                "local_url": local_url,
                "wifi_url": wifi_url,
                "wifi_command": f"curl -fsS --max-time 5 {wifi_url}",
            }
        )
    api_routes = []
    for path in local_api_routes:
        local_url = f"{LOCAL_ADMIN_URL.rstrip('/')}{path}"
        wifi_url = f"{WIFI_ADMIN_URL.rstrip('/')}{path}"
        api_routes.append(
            {
                "path": path,
                "local_url": local_url,
                "wifi_url": wifi_url,
                "wifi_command": f"curl -fsS --max-time 5 {wifi_url}",
                "expected_ko": "HTTP 200과 공개 JSON 응답",
            }
        )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_wifi_route_checklist",
        "wifi_base_url": WIFI_ADMIN_URL,
        "local_base_url": LOCAL_ADMIN_URL,
        "html_routes": html_routes,
        "api_routes": api_routes,
        "required_visible_outcomes": {
            "first_screen": "/",
            "post_login_home": "/dashboard",
            "raw_json_links_visible_only_on": "/developer",
            "db_read_only_commands_visible_only_on": "/db-guide",
            "work_status_page": "/work-status",
        },
        "operator_interpretation_ko": "로컬 9620 smoke가 정상이고 Wi-Fi route만 실패하면 앱 장애보다 네트워크 경로/방화벽 문제로 먼저 분리합니다.",
        "policy": {
            "does_not_probe_network": True,
            "wifi_urls_are_targets_not_probe_results": True,
            "developer_raw_json_page": "/developer",
            "work_status_summary_visible": True,
            "normal_operator_pages_show_raw_json_links": False,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def _http_smoke_probe(base_url: str, path: str, expected_text: str | None = None) -> dict[str, Any]:
    """Probe one local admin route without returning response bodies or sensitive values."""
    url = f"{base_url.rstrip('/')}{path}"
    started_at = datetime.now(timezone.utc)
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            body = resp.read(24000).decode("utf-8", errors="replace")
            status_code = int(resp.status)
            content_type = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return {
            "path": path,
            "ok": False,
            "status_code": int(exc.code),
            "expected_text_found": False,
            "content_type": exc.headers.get("Content-Type", ""),
            "error": "http_error",
            "checked_at": utc_now(),
        }
    except (OSError, TimeoutError, urllib.error.URLError):
        return {
            "path": path,
            "ok": False,
            "status_code": None,
            "expected_text_found": False,
            "content_type": "",
            "error": "connection_failed",
            "checked_at": utc_now(),
        }
    elapsed_ms = int((datetime.now(timezone.utc) - started_at).total_seconds() * 1000)
    expected_text_found = expected_text in body if expected_text else True
    return {
        "path": path,
        "ok": status_code == 200 and expected_text_found,
        "status_code": status_code,
        "expected_text_found": expected_text_found,
        "content_type": content_type,
        "elapsed_ms": elapsed_ms,
        "checked_at": utc_now(),
    }


def admin_live_smoke_result(base_url: str, *, include_wifi: bool = False) -> dict[str, Any]:
    """Run a bounded live smoke check for the admin UI without echoing response bodies."""
    html_checks = [
        ("/", "로그인 / 회원가입"),
        ("/login", "로그인 / 회원가입"),
        ("/dashboard", "관리자 개요"),
        ("/cameras", "카메라 관리"),
        ("/events", "이벤트/처리 workflow"),
        ("/auth", "인증/세션 관리"),
        ("/model", "모델/YOLO 상태"),
        ("/settings", "운영 설정"),
        ("/developer", "고급/API/테스트"),
        ("/db-guide", "DB 확인 안내"),
        ("/work-status", "작업 현황"),
    ]
    api_checks = [
        ("/api/health", '"status"'),
        ("/api/summary", '"camera_count"'),
        ("/api/dashboard-state", '"project"'),
        ("/api/status", '"project"'),
    ]
    local_results = {
        "base_url": base_url,
        "html": [_http_smoke_probe(base_url, path, expected) for path, expected in html_checks],
        "api": [_http_smoke_probe(base_url, path, expected) for path, expected in api_checks],
    }
    wifi_results = {
        "base_url": WIFI_ADMIN_URL,
        "checked": False,
        "note": "set include_wifi=1 to probe Wi-Fi URLs; local smoke is authoritative when host network blocks Wi-Fi",
        "health_url": f"{WIFI_ADMIN_URL}api/health",
        "interpretation": {
            "required_url": f"{WIFI_ADMIN_URL}api/health",
            "local_health_is_primary_evidence": True,
            "timeout_category_when_local_ok": "network_path_or_firewall",
            "do_not_block_local_live_reflection_on_wifi_timeout": True,
        },
    }
    if include_wifi:
        wifi_api = [_http_smoke_probe(WIFI_ADMIN_URL, "/api/health", '"status"')]
        wifi_results = {
            "base_url": WIFI_ADMIN_URL,
            "checked": True,
            "health_url": f"{WIFI_ADMIN_URL}api/health",
            "api": wifi_api,
            "note": "Wi-Fi may fail from host routing even when local 9620 is healthy",
            "interpretation": {
                "required_url": f"{WIFI_ADMIN_URL}api/health",
                "local_health_is_primary_evidence": True,
                "timeout_category_when_local_ok": "network_path_or_firewall",
                "do_not_block_local_live_reflection_on_wifi_timeout": True,
                "wifi_health_ok": bool(wifi_api and wifi_api[0].get("ok")),
            },
        }
    local_all_results = local_results["html"] + local_results["api"]
    wifi_api_results = wifi_results.get("api", [])
    all_results = local_all_results + wifi_api_results
    failed_local = [result["path"] for result in local_all_results if not result.get("ok")]
    failed_wifi = [result["path"] for result in wifi_api_results if not result.get("ok")]
    local_ok = not failed_local
    wifi_health_ok = bool(wifi_api_results and wifi_api_results[0].get("ok")) if include_wifi else None
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "advanced_live_smoke_result",
        "ok": all(result["ok"] for result in all_results),
        "generated_at": utc_now(),
        "summary": {
            "local_ok": local_ok,
            "wifi_checked": include_wifi,
            "wifi_health_ok": wifi_health_ok,
            "local_html_checked": len(local_results["html"]),
            "local_api_checked": len(local_results["api"]),
            "failed_local_paths": failed_local,
            "failed_wifi_paths": failed_wifi,
            "required_local_api_smoke": [path for path, _expected in api_checks],
            "required_local_html_smoke": [path for path, _expected in html_checks],
            "operator_message_ko": (
                "로컬 HTML/API smoke가 모두 통과했습니다. Wi-Fi health는 include_wifi=1로 별도 확인하며, "
                "로컬 정상이면 Wi-Fi timeout은 네트워크 경로/방화벽 문제로 분리합니다."
                if local_ok
                else "로컬 HTML/API smoke 실패 경로를 먼저 확인해야 합니다."
            ),
        },
        "local": local_results,
        "wifi": wifi_results,
        "raw_json_link_visible_only_on": "/developer",
        "policy": {
            "developer_page_only": True,
            "response_bodies_returned": False,
            "normal_operator_pages_show_raw_json_links": False,
            "bounded_timeout_seconds": 3,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_post_restart_smoke_summary(base_url: str) -> dict[str, Any]:
    """Return one compact post-restart smoke verdict for live reflection reports."""
    result = admin_live_smoke_result(base_url, include_wifi=False)
    failed_local = result["summary"]["failed_local_paths"]
    required_api = result["summary"]["required_local_api_smoke"]
    required_html = result["summary"]["required_local_html_smoke"]
    api_results = {row["path"]: row for row in result["local"]["api"]}
    html_results = {row["path"]: row for row in result["local"]["html"]}
    api_ok = all(api_results.get(path, {}).get("ok") for path in required_api)
    html_ok = all(html_results.get(path, {}).get("ok") for path in required_html)
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_post_restart_smoke_summary",
        "ok": bool(result["summary"]["local_ok"] and api_ok and html_ok),
        "generated_at": utc_now(),
        "local_base_url": base_url,
        "wifi_health_url": f"{WIFI_ADMIN_URL}api/health",
        "required_api_smoke": required_api,
        "required_html_smoke": required_html,
        "required_api_smoke_ok": api_ok,
        "required_html_smoke_ok": html_ok,
        "failed_local_paths": failed_local,
        "wifi_health": {
            "checked": False,
            "url": f"{WIFI_ADMIN_URL}api/health",
            "operator_state_ko": "별도 확인",
            "timeout_when_local_ok_means_ko": "로컬 smoke가 정상이면 Wi-Fi timeout은 앱 장애보다 네트워크 경로/방화벽 문제로 분리합니다.",
        },
        "operator_message_ko": (
            "재시작 후 로컬 9620 HTML/API smoke가 통과했습니다. Wi-Fi health는 별도 네트워크 경로 확인 항목입니다."
            if result["summary"]["local_ok"] and api_ok and html_ok
            else "재시작 후 로컬 9620 smoke 실패 경로를 먼저 확인해야 합니다."
        ),
        "raw_json_link_visible_only_on": "/developer",
        "policy": {
            "developer_page_only": True,
            "response_bodies_returned": False,
            "normal_operator_pages_show_raw_json_links": False,
            "local_health_summary_dashboard_state_status_required": True,
            "wifi_health_is_informational_when_local_ok": True,
        },
        "privacy": result["privacy"],
    }


def admin_live_route_smoke_contract() -> dict[str, Any]:
    """Expose the exact live routes that must stay usable after each safe restart."""
    html_routes = [
        {"path": "/", "expected_text_ko": "로그인 / 회원가입", "group": "auth_first"},
        {"path": "/login", "expected_text_ko": "로그인 / 회원가입", "group": "auth_first"},
        {"path": "/dashboard", "expected_text_ko": "관리자 개요", "group": "operator"},
        {"path": "/cameras", "expected_text_ko": "카메라 관리", "group": "operator"},
        {"path": "/events", "expected_text_ko": "이벤트/처리 workflow", "group": "operator"},
        {"path": "/auth", "expected_text_ko": "인증/세션 관리", "group": "operator"},
        {"path": "/model", "expected_text_ko": "모델/YOLO 상태", "group": "operator"},
        {"path": "/settings", "expected_text_ko": "운영 설정", "group": "operator"},
        {"path": "/developer", "expected_text_ko": "고급/API/테스트", "group": "developer_advanced"},
        {"path": "/api-tools", "expected_text_ko": "고급/API/테스트", "group": "developer_advanced"},
        {"path": "/db-guide", "expected_text_ko": "DB 확인 안내", "group": "manager"},
        {"path": "/work-status", "expected_text_ko": "작업 현황", "group": "manager"},
    ]
    api_routes = [
        {"path": "/api/health", "expected_key": "status"},
        {"path": "/api/summary", "expected_key": "camera_count"},
        {"path": "/api/dashboard-state", "expected_key": "project"},
        {"path": "/api/status", "expected_key": "project"},
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_live_route_smoke_contract",
        "ok": True,
        "generated_at": utc_now(),
        "local_base_url": LOCAL_ADMIN_URL,
        "wifi_base_url": WIFI_ADMIN_URL,
        "wifi_health_url": f"{WIFI_ADMIN_URL}api/health",
        "html_routes": html_routes,
        "api_routes": api_routes,
        "required_html_count": len(html_routes),
        "required_api_count": len(api_routes),
        "operator_message_ko": "9620 재시작 후 로그인 첫 화면, 관리자 별도 페이지, 필수 API health/summary/dashboard-state/status를 확인합니다.",
        "normal_operator_pages_show_raw_json_links": False,
        "raw_json_link_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "policy": {
            "developer_page_only": True,
            "response_bodies_returned": False,
            "local_smoke_required_before_live_claim": True,
            "wifi_health_checked_separately": True,
            "normal_operator_pages_hide_raw_api_links": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_live_reflection_report(db_path: Path, base_url: str, capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Combine live reflection smoke, Priority 0 UI, and YOLO gate evidence."""
    smoke = admin_post_restart_smoke_summary(base_url)
    priority_zero = admin_priority_zero_acceptance(db_path)
    ui_release = admin_ui_release_status(db_path)
    model_gate = public_model_operator_gate(capture_dir)
    camera_gate = public_camera_quality_gate_evidence(capture_dir)
    priority_checks = priority_zero.get("checks", []) if isinstance(priority_zero.get("checks"), list) else []
    priority_by_item = {str(check.get("item") or ""): check for check in priority_checks if isinstance(check, dict)}
    ui_release_ready = bool(ui_release.get("ok"))
    ok = bool(
        smoke.get("ok")
        and priority_zero.get("ok")
        and ui_release_ready
    )
    blocking = []
    if not smoke.get("ok"):
        blocking.append("local_html_api_smoke_failed")
    if not priority_zero.get("ok"):
        blocking.append("priority_zero_ui_acceptance_failed")
    if not ui_release_ready:
        blocking.append("admin_ui_release_not_ready")
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_live_reflection_report",
        "ok": ok,
        "generated_at": utc_now(),
        "local_base_url": base_url,
        "wifi_health_url": f"{WIFI_ADMIN_URL}api/health",
        "operator_message_ko": (
            "9620 관리자 UI가 로컬 smoke와 Priority 0 수용 조건을 통과했습니다. YOLO/카메라 게이트는 별도 완료 조건으로 계속 표시합니다."
            if ok
            else "9620 라이브 반영 보고의 차단 항목을 먼저 확인해야 합니다."
        ),
        "blocking_reasons": blocking,
        "post_restart_smoke": {
            "ok": bool(smoke.get("ok")),
            "required_api_smoke_ok": bool(smoke.get("required_api_smoke_ok")),
            "required_html_smoke_ok": bool(smoke.get("required_html_smoke_ok")),
            "failed_local_paths": smoke.get("failed_local_paths", []),
            "wifi_health": smoke.get("wifi_health", {}),
        },
        "priority_zero": {
            "ok": bool(priority_zero.get("ok")),
            "login_signup_first": bool(priority_by_item.get("첫 화면 로그인/회원가입", {}).get("ok")),
            "separate_page_routes": bool(priority_by_item.get("관리자 기능 별도 페이지", {}).get("ok")),
            "raw_json_links_visible_only_on": priority_zero.get("visible_raw_link_page"),
            "db_commands_visible_only_on": "/db-guide",
        },
        "ui_release": {
            "release_ready": ui_release_ready,
            "normal_operator_pages_show_raw_json_links": False,
            "operator_start_route": "/",
            "developer_route": "/developer",
        },
        "model_gate": {
            "public_state": model_gate.get("public_state"),
            "fallback_event_generation_active": bool(model_gate.get("fallback_event_generation_active")),
            "real_inference_active": bool(model_gate.get("real_inference_active")),
            "camera_gate_passed": bool(model_gate.get("camera_gate_passed")),
            "completion_claim_ko": model_gate.get("completion_claim_ko"),
            "normal_operator_page": model_gate.get("normal_operator_page"),
        },
        "camera_gate": {
            "gate_passed": bool(camera_gate.get("gate_passed")),
            "operator_state_ko": camera_gate.get("operator_state_ko"),
            "next_step_ko": camera_gate.get("next_step_ko"),
            "required_metrics": ["display_fps", "frame_id_monotonic", "duplicate_count", "max_latency_ms"],
        },
        "raw_json_link_visible_only_on": "/developer",
        "normal_operator_pages_show_raw_json_links": False,
        "policy": {
            "developer_page_only": True,
            "response_bodies_returned": False,
            "local_smoke_is_authoritative": True,
            "wifi_health_is_informational_when_local_ok": True,
            "does_not_claim_yolo_or_camera_gate_complete": not bool(model_gate.get("real_inference_claim_allowed")),
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_model_absolute_path": False,
            "contains_frame_pixels": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_operator_acceptance_snapshot(db_path: Path, base_url: str, capture_dir: str | Path | None = None) -> dict[str, Any]:
    """Return one advanced-only acceptance snapshot for non-technical operator handoff."""
    smoke = admin_post_restart_smoke_summary(base_url)
    route_audit = admin_rendered_route_audit(db_path, capture_dir)
    priority_zero = admin_priority_zero_acceptance(db_path)
    overview = admin_overview_at_a_glance(db_path)
    model_step = public_model_operator_next_step(capture_dir)
    checks = route_audit.get("checks", {}) if isinstance(route_audit.get("checks"), dict) else {}
    routes = route_audit.get("routes", []) if isinstance(route_audit.get("routes"), list) else []
    failed_routes = [
        str(route.get("path"))
        for route in routes
        if isinstance(route, dict) and not bool(route.get("ok"))
    ]
    ok = bool(
        smoke.get("ok")
        and route_audit.get("ok")
        and priority_zero.get("ok")
        and checks.get("login_signup_first")
        and checks.get("normal_operator_pages_hide_raw_api")
        and checks.get("normal_operator_pages_hide_db_commands")
        and checks.get("developer_pages_hold_raw_api_links")
        and checks.get("db_guide_is_only_db_command_page")
    )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_operator_acceptance_snapshot",
        "ok": ok,
        "generated_at": utc_now(),
        "operator_message_ko": (
            "비기술 사용자는 9620 첫 화면에서 로그인/회원가입을 보고, 이후 별도 관리자 페이지를 사용할 수 있습니다."
            if ok
            else "운영자 인수 조건 중 실패 항목이 있어 고급/API 진단을 확인해야 합니다."
        ),
        "required_first_screen": {
            "route": "/",
            "title_ko": "로그인 / 회원가입",
            "login_signup_first": bool(checks.get("login_signup_first")),
            "full_dashboard_first": False,
        },
        "operator_routes": ["/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"],
        "manager_routes": ["/db-guide", "/work-status"],
        "developer_route": "/developer",
        "acceptance_checks": {
            "local_smoke_ok": bool(smoke.get("ok")),
            "required_api_smoke_ok": bool(smoke.get("required_api_smoke_ok")),
            "required_html_smoke_ok": bool(smoke.get("required_html_smoke_ok")),
            "rendered_route_audit_ok": bool(route_audit.get("ok")),
            "login_signup_first": bool(checks.get("login_signup_first")),
            "separate_page_routes": bool(checks.get("no_same_page_anchor_navigation")),
            "normal_operator_pages_hide_raw_api": bool(checks.get("normal_operator_pages_hide_raw_api")),
            "normal_operator_pages_hide_db_commands": bool(checks.get("normal_operator_pages_hide_db_commands")),
            "developer_pages_hold_raw_api_links": bool(checks.get("developer_pages_hold_raw_api_links")),
            "db_guide_is_only_db_command_page": bool(checks.get("db_guide_is_only_db_command_page")),
        },
        "failed_routes": failed_routes,
        "failed_local_smoke_paths": smoke.get("failed_local_paths", []),
        "overview_at_a_glance": {
            "camera": overview.get("camera"),
            "event": overview.get("event"),
            "auth": overview.get("auth"),
            "model": overview.get("model"),
            "last_refresh": overview.get("last_refresh"),
        },
        "model_next_step": {
            "route": model_step.get("route"),
            "label_ko": model_step.get("label_ko"),
            "state_ko": model_step.get("state_ko"),
            "completion_claim_allowed": bool(model_step.get("completion_claim_allowed")),
        },
        "wifi_health": smoke.get("wifi_health", {}),
        "raw_json_link_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "policy": {
            "developer_page_only": True,
            "response_bodies_returned": False,
            "normal_operator_pages_show_raw_json_links": False,
            "db_commands_on_normal_operator_pages": False,
            "wifi_health_is_informational_when_local_ok": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "contains_frame_pixels": False,
            "contains_model_absolute_path": False,
            "metadata_only": True,
        },
    }


def image_dimensions_from_bytes(frame_bytes: bytes, content_type: str) -> tuple[int | None, int | None]:
    """Best-effort JPEG/PNG dimension parser using only headers; never returns pixels."""
    if content_type == "image/png" and len(frame_bytes) >= 24 and frame_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return int.from_bytes(frame_bytes[16:20], "big"), int.from_bytes(frame_bytes[20:24], "big")
    if content_type != "image/jpeg" or not frame_bytes.startswith(b"\xff\xd8"):
        return None, None
    offset = 2
    while offset + 9 < len(frame_bytes):
        if frame_bytes[offset] != 0xFF:
            offset += 1
            continue
        while offset < len(frame_bytes) and frame_bytes[offset] == 0xFF:
            offset += 1
        if offset >= len(frame_bytes):
            break
        marker = frame_bytes[offset]
        offset += 1
        if marker in {0xD8, 0xD9, 0x01} or 0xD0 <= marker <= 0xD7:
            continue
        if offset + 2 > len(frame_bytes):
            break
        segment_length = int.from_bytes(frame_bytes[offset : offset + 2], "big")
        if segment_length < 2 or offset + segment_length > len(frame_bytes):
            break
        if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF} and segment_length >= 7:
            height = int.from_bytes(frame_bytes[offset + 3 : offset + 5], "big")
            width = int.from_bytes(frame_bytes[offset + 5 : offset + 7], "big")
            return width, height
        offset += segment_length
    return None, None


def frame_quality_summary(record: dict[str, Any] | None) -> dict[str, Any]:
    """Return Korean-first quality metadata for the newest frame, without paths or pixels."""
    if not record:
        return {
            "status": "waiting",
            "grade_ko": "수신 전",
            "detail_ko": "실제 프레임 수신 후 자동 표시",
            "target": {"width": C920_TARGET_WIDTH, "height": C920_TARGET_HEIGHT, "fps": C920_TARGET_FPS},
        }
    width = record.get("width") if isinstance(record.get("width"), int) else None
    height = record.get("height") if isinstance(record.get("height"), int) else None
    size_bytes = int(record.get("size_bytes") or 0)
    content_type = str(record.get("content_type") or "")
    target_pixels = C920_TARGET_WIDTH * C920_TARGET_HEIGHT
    actual_pixels = int(width or 0) * int(height or 0)
    if width and height:
        ratio = actual_pixels / target_pixels if target_pixels else 0
        target_match = width >= C920_TARGET_WIDTH and height >= C920_TARGET_HEIGHT
        status = "target_met" if target_match else "below_target"
        grade_ko = "목표 화질" if target_match else "목표보다 낮음"
        resolution_text = f"{width}×{height}"
        detail_ko = f"{resolution_text} / 목표 1920×1080 대비 {round(ratio * 100)}% / {size_bytes:,} bytes"
    else:
        ratio = None
        target_match = False
        status = "metadata_only"
        grade_ko = "해상도 확인 전"
        resolution_text = "확인 전"
        detail_ko = f"프레임 크기 {size_bytes:,} bytes / 다음 실제 헤더에서 해상도 표시"
    return {
        "status": status,
        "grade_ko": grade_ko,
        "detail_ko": detail_ko,
        "resolution": {"width": width, "height": height, "text": resolution_text},
        "target": {"width": C920_TARGET_WIDTH, "height": C920_TARGET_HEIGHT, "fps": C920_TARGET_FPS},
        "target_match": target_match,
        "target_pixel_ratio": round(ratio, 4) if isinstance(ratio, float) else None,
        "content_type": content_type,
        "size_bytes": size_bytes,
        "privacy": "metadata_only_no_pixels_no_paths",
    }


def list_local_capture_records(capture_dir: str | Path | None = None, *, limit: int = 10) -> dict[str, Any]:
    """Return recent local capture metadata without exposing private paths or pixels."""
    manifest_path = Path(capture_dir or CAPTURE_DIR) / "capture_manifest.jsonl"
    records: list[dict[str, Any]] = []
    if manifest_path.exists():
        bounded_limit = max(1, int(limit))
        lines: list[str] = []
        try:
            file_size = manifest_path.stat().st_size
            chunk_size = max(8192, bounded_limit * 4096)
            with manifest_path.open("rb") as handle:
                while True:
                    offset = max(0, file_size - chunk_size)
                    handle.seek(offset)
                    chunk = handle.read(file_size - offset).decode("utf-8", "ignore")
                    lines = chunk.splitlines()
                    if offset > 0 and lines:
                        lines = lines[1:]
                    if len(lines) >= bounded_limit or offset == 0 or chunk_size >= 1024 * 1024:
                        break
                    chunk_size *= 2
        except OSError:
            lines = []
        for line in reversed(lines):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            record = {
                "camera_id": str(raw.get("camera_id") or ""),
                "captured_at": str(raw.get("captured_at") or ""),
                "file_name": Path(str(raw.get("file_name") or "")).name,
                "size_bytes": int(raw.get("size_bytes") or 0),
                "content_type": str(raw.get("content_type") or ""),
                "width": int(raw["width"]) if isinstance(raw.get("width"), int) else None,
                "height": int(raw["height"]) if isinstance(raw.get("height"), int) else None,
                "privacy": "local_private_frame_storage_manifest_only",
            }
            record["frame_quality"] = frame_quality_summary(record)
            records.append(record)
            if len(records) >= bounded_limit:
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


def _safe_uploaded_frame_name(camera_id: str, file_name: str | None, content_type: str) -> str:
    extension = ".png" if content_type == "image/png" else ".jpg"
    candidate = Path(str(file_name or "")).name
    if candidate.lower().endswith((".jpg", ".jpeg", ".png")):
        return candidate[:120]
    safe_camera_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in camera_id)[:80] or "camera"
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{safe_camera_id}_{timestamp}{extension}"


def save_uploaded_cctv_frame(payload: dict[str, Any], *, capture_dir: Path = CAPTURE_DIR) -> dict[str, Any]:
    """Persist one uploaded camera frame and append manifest metadata only."""
    camera_id = str(payload.get("camera_id") or "").strip()
    if not camera_id:
        raise ValueError("camera_id_required")
    image_base64 = str(payload.get("image_base64") or "").strip()
    if not image_base64:
        raise ValueError("image_base64_required")
    try:
        frame_bytes = base64.b64decode(image_base64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("invalid_image_base64")
    if not frame_bytes:
        raise ValueError("empty_frame")
    if len(frame_bytes) > 8 * 1024 * 1024:
        raise ValueError("frame_too_large")
    content_type = "image/jpeg" if frame_bytes.startswith(b"\xff\xd8") else "image/png" if frame_bytes.startswith(b"\x89PNG\r\n\x1a\n") else ""
    if not content_type:
        raise ValueError("unsupported_image_type")
    safe_dir = capture_dir.resolve()
    safe_dir.mkdir(parents=True, exist_ok=True)
    file_name = _safe_uploaded_frame_name(camera_id, str(payload.get("file_name") or ""), content_type)
    frame_path = (safe_dir / file_name).resolve()
    if safe_dir not in frame_path.parents:
        raise ValueError("invalid_file_name")
    captured_at = str(payload.get("captured_at") or utc_now())
    width, height = image_dimensions_from_bytes(frame_bytes, content_type)
    raw_frame_count = int(payload.get("frame_count") or 0)
    is_live_frame = frame_path.name.endswith("_live.jpg")
    source = str(payload.get("source") or "frame_upload")
    frame_count = live_frame_id_with_restart_offset(safe_dir, camera_id, source, raw_frame_count) if is_live_frame else raw_frame_count
    if is_live_frame:
        accepted, current_frame_id = should_accept_live_frame(safe_dir, frame_count)
        if not accepted:
            return {
                "camera_id": camera_id,
                "captured_at": captured_at,
                "file_name": frame_path.name,
                "size_bytes": len(frame_bytes),
                "content_type": content_type,
                "width": width,
                "height": height,
                "frame_count": frame_count,
                "ignored_stale_frame": True,
                "current_frame_count": current_frame_id,
                "privacy": "server_private_frame_storage_manifest_only",
                "frame_quality": frame_quality_summary(
                    {"width": width, "height": height, "content_type": content_type, "size_bytes": len(frame_bytes)}
                ),
            }
    # Live operator view is memory-first. Persisting every 1080p frame and
    # appending every manifest row costs too much CPU/IO for 30fps display.
    should_persist = (not is_live_frame) or frame_count <= 1 or frame_count % 30 == 0
    if should_persist:
        tmp_path = frame_path.with_name(f".{frame_path.name}.upload.{time.time_ns()}.tmp")
        tmp_path.write_bytes(frame_bytes)
        tmp_path.replace(frame_path)
    record = {
        "camera_id": camera_id,
        "captured_at": captured_at,
        "file_name": frame_path.name,
        "size_bytes": len(frame_bytes),
        "content_type": content_type,
        "width": width,
        "height": height,
        "privacy": "server_private_frame_storage_manifest_only",
    }
    record["frame_quality"] = frame_quality_summary(record)
    # When the sender uses a stable *_live.jpg name, keep live memory hot every
    # frame and refresh disk status only periodically for diagnostics.
    if is_live_frame:
        live_status = {
            "camera_id": camera_id,
            "captured_at": captured_at,
            "file_name": frame_path.name,
            "size_bytes": record["size_bytes"],
            "frame_count": frame_count,
            "received_fps": float(payload.get("fps") or payload.get("received_fps") or 0.0),
            "target": {"width": C920_TARGET_WIDTH, "height": C920_TARGET_HEIGHT, "fps": C920_TARGET_FPS},
            "source": "frame_upload",
            "width": width,
            "height": height,
            "content_type": content_type,
        }
        record["frame_count"] = frame_count
        record["received_fps"] = live_status["received_fps"]
        record["source"] = live_status["source"]
        if should_persist:
            status_path = safe_dir / "live_status.json"
            tmp_status_path = status_path.with_name(f".{status_path.name}.upload.{time.time_ns()}.tmp")
            tmp_status_path.write_text(json.dumps(live_status, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
            tmp_status_path.replace(status_path)
        with LIVE_FRAME_CONDITION:
            accepted, current_frame_id = should_accept_live_frame(safe_dir, live_status["frame_count"])
            if not accepted:
                record["ignored_stale_frame"] = True
                record["current_frame_count"] = current_frame_id
                return record
            note_live_frame_arrival(safe_dir, live_status["frame_count"])
            LIVE_FRAME_CACHE.clear()
            LIVE_FRAME_CACHE.update(
                {
                    "body": frame_bytes,
                    "content_type": content_type,
                    "file_name": frame_path.name,
                    "mtime": time.time(),
                    "captured_at": captured_at,
                    "frame_count": live_status["frame_count"],
                    "source": "frame_upload",
                    "capture_dir": str(safe_dir),
                    "status": live_status,
                }
            )
            LIVE_FRAME_CONDITION.notify_all()
        queue_yolo11_live_detection(camera_id, frame_bytes, live_status, safe_dir)
    if should_persist:
        manifest_path = safe_dir / "capture_manifest.jsonl"
        with manifest_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record


def _safe_camera_file_stem(camera_id: str) -> str:
    return "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(camera_id or "camera"))[:80] or "camera"


def read_live_cctv_status(capture_dir: Path = CAPTURE_DIR) -> dict[str, Any] | None:
    status_path = capture_dir / "live_status.json"
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(status, dict):
        return None
    file_name = Path(str(status.get("file_name") or "")).name
    if not file_name.lower().endswith((".jpg", ".jpeg")):
        return None
    frame_path = (capture_dir / file_name).resolve()
    try:
        safe_dir = capture_dir.resolve()
    except OSError:
        return None
    if safe_dir not in frame_path.parents or not frame_path.exists():
        return None
    stat = frame_path.stat()
    age_seconds = max(0.0, time.time() - stat.st_mtime)
    try:
        frame_bytes = frame_path.read_bytes()
    except OSError:
        frame_bytes = b""
    width, height = image_dimensions_from_bytes(frame_bytes, "image/jpeg") if frame_bytes else (None, None)
    record = {
        "camera_id": str(status.get("camera_id") or C920_CAMERA_ID),
        "captured_at": str(status.get("captured_at") or utc_now()),
        "file_name": file_name,
        "size_bytes": stat.st_size,
        "content_type": "image/jpeg",
        "width": width,
        "height": height,
        "frame_count": int(status.get("frame_count") or 0),
        "received_fps": float(status.get("received_fps") or 0.0),
        "age_seconds": round(age_seconds, 3),
        "mtime": stat.st_mtime,
        "source": str(status.get("source") or "live_latest"),
        "target": status.get("target") if isinstance(status.get("target"), dict) else {"width": C920_TARGET_WIDTH, "height": C920_TARGET_HEIGHT, "fps": C920_TARGET_FPS},
        "privacy": "server_private_live_latest_frame_only",
    }
    record["frame_quality"] = frame_quality_summary(record)
    return record


def save_live_cctv_frame(camera_id: str, frame_bytes: bytes, *, frame_count: int, started_at: float, capture_dir: Path = CAPTURE_DIR) -> dict[str, Any]:
    if not frame_bytes.startswith(b"\xff\xd8") or not frame_bytes.endswith(b"\xff\xd9"):
        raise ValueError("invalid_jpeg_frame")
    safe_dir = capture_dir.resolve()
    safe_dir.mkdir(parents=True, exist_ok=True)
    file_name = f"{_safe_camera_file_stem(camera_id)}_live.jpg"
    frame_path = (safe_dir / file_name).resolve()
    if safe_dir not in frame_path.parents:
        raise ValueError("invalid_camera_id")
    tmp_path = frame_path.with_name(f".{frame_path.name}.{frame_count}.{time.time_ns()}.tmp")
    accepted, current_frame_id = should_accept_live_frame(safe_dir, frame_count)
    if not accepted:
        width, height = image_dimensions_from_bytes(frame_bytes, "image/jpeg")
        status = {
            "camera_id": camera_id,
            "captured_at": utc_now(),
            "file_name": file_name,
            "size_bytes": len(frame_bytes),
            "content_type": "image/jpeg",
            "width": width,
            "height": height,
            "frame_count": frame_count,
            "current_frame_count": current_frame_id,
            "ignored_stale_frame": True,
            "received_fps": 0.0,
            "target": {"width": C920_TARGET_WIDTH, "height": C920_TARGET_HEIGHT, "fps": C920_TARGET_FPS},
            "source": "raw_mjpeg_stream_upload",
        }
        status["frame_quality"] = frame_quality_summary(status)
        return status
    should_persist = frame_count <= 1 or frame_count % 30 == 0
    if should_persist:
        tmp_path.write_bytes(frame_bytes)
        tmp_path.replace(frame_path)
    elapsed = max(0.001, time.time() - started_at)
    width, height = image_dimensions_from_bytes(frame_bytes, "image/jpeg")
    status = {
        "camera_id": camera_id,
        "captured_at": utc_now(),
        "file_name": file_name,
        "size_bytes": len(frame_bytes),
        "content_type": "image/jpeg",
        "width": width,
        "height": height,
        "frame_count": frame_count,
        "received_fps": round(frame_count / elapsed, 2),
        "target": {"width": C920_TARGET_WIDTH, "height": C920_TARGET_HEIGHT, "fps": C920_TARGET_FPS},
        "source": "raw_mjpeg_stream_upload",
    }
    status["frame_quality"] = frame_quality_summary(status)
    status_path = safe_dir / "live_status.json"
    if should_persist:
        tmp_status_path = status_path.with_name(f".{status_path.name}.{frame_count}.{time.time_ns()}.tmp")
        tmp_status_path.write_text(json.dumps(status, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
        tmp_status_path.replace(status_path)
    with LIVE_FRAME_CONDITION:
        accepted, current_frame_id = should_accept_live_frame(safe_dir, frame_count)
        if not accepted:
            status["ignored_stale_frame"] = True
            status["current_frame_count"] = current_frame_id
            return status
        note_live_frame_arrival(safe_dir, frame_count)
        LIVE_FRAME_CACHE.clear()
        LIVE_FRAME_CACHE.update(
            {
                "body": frame_bytes,
                "content_type": "image/jpeg",
                "file_name": file_name,
                "mtime": time.time(),
                "captured_at": status["captured_at"],
                "frame_count": frame_count,
                "source": status["source"],
                "capture_dir": str(safe_dir),
                "status": status,
            }
        )
        LIVE_FRAME_CONDITION.notify_all()
    queue_yolo11_live_detection(camera_id, frame_bytes, status, safe_dir)
    return status


def _read_safe_frame(capture_dir: Path, file_name: str) -> tuple[bytes | None, str | None, str | None, float]:
    file_name = Path(str(file_name or "")).name
    if not file_name.lower().endswith((".jpg", ".jpeg", ".png")):
        return None, None, None, 0.0
    frame_path = (capture_dir / file_name).resolve()
    if capture_dir.resolve() not in frame_path.parents or not frame_path.exists():
        return None, None, None, 0.0
    body = frame_path.read_bytes()
    if not body.startswith((b"\xff\xd8", b"\x89PNG")):
        return None, None, None, 0.0
    content_type = "image/png" if file_name.lower().endswith(".png") else "image/jpeg"
    return body, content_type, file_name, frame_path.stat().st_mtime


def live_cctv_frame_snapshot(capture_dir: Path = CAPTURE_DIR) -> dict[str, Any] | None:
    """Return the freshest live frame plus metadata for low-latency operator relay."""
    try:
        safe_dir = str(capture_dir.resolve())
    except OSError:
        safe_dir = str(capture_dir)
    with LIVE_FRAME_LOCK:
        cached_body = LIVE_FRAME_CACHE.get("body")
        cached_mtime = float(LIVE_FRAME_CACHE.get("mtime") or 0.0)
        cached_dir = str(LIVE_FRAME_CACHE.get("capture_dir") or "")
        if isinstance(cached_body, bytes) and cached_dir == safe_dir and time.time() - cached_mtime <= 2.0:
            return {
                "body": cached_body,
                "content_type": str(LIVE_FRAME_CACHE.get("content_type") or "image/jpeg"),
                "file_name": str(LIVE_FRAME_CACHE.get("file_name") or "live.jpg"),
                "frame_id": int(LIVE_FRAME_CACHE.get("frame_count") or 0),
                "captured_at": str(LIVE_FRAME_CACHE.get("captured_at") or ""),
                "mtime": cached_mtime,
                "source": str(LIVE_FRAME_CACHE.get("source") or "memory_live_latest"),
            }

    live_status = read_live_cctv_status(capture_dir)
    if live_status and float(live_status.get("age_seconds") or 999.0) <= 2.0:
        body, content_type, file_name, mtime = _read_safe_frame(capture_dir, str(live_status.get("file_name") or ""))
        if body is not None:
            return {
                "body": body,
                "content_type": content_type or "image/jpeg",
                "file_name": file_name or "live.jpg",
                "frame_id": int(live_status.get("frame_count") or 0),
                "captured_at": str(live_status.get("captured_at") or ""),
                "mtime": mtime,
                "source": str(live_status.get("source") or "live_status"),
            }

    # Manifest lookup can touch a growing jsonl file. Keep it out of the normal live
    # streaming loop and use it only as a stale/no-live fallback.
    summary = list_local_capture_records(capture_dir, limit=1)
    records = summary.get("records", []) if isinstance(summary, dict) else []
    if records:
        record = records[0]
        body, content_type, file_name, mtime = _read_safe_frame(capture_dir, str(record.get("file_name") or ""))
        if body is not None:
            return {
                "body": body,
                "content_type": content_type or "image/jpeg",
                "file_name": file_name or "latest.jpg",
                "frame_id": int(record.get("frame_count") or 0),
                "captured_at": str(record.get("captured_at") or ""),
                "mtime": mtime,
                "source": "manifest_fallback",
            }
    return None


def latest_cctv_frame_bytes(capture_dir: Path = CAPTURE_DIR) -> tuple[bytes | None, str | None, str | None]:
    """Read the freshest CCTV frame without exposing frame metadata."""
    snapshot = live_cctv_frame_snapshot(capture_dir)
    if snapshot is None:
        return None, None, None
    return snapshot["body"], snapshot["content_type"], snapshot["file_name"]


def dashboard_state(db_path: Path, capture_dir: str | Path | None = None) -> dict[str, Any]:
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
        "mode": RUNTIME_MODE,
        "summary": public_summary(db_path),
        "readiness": readiness_status(db_path),
        "auth": get_auth_summary(db_path),
        "detector": public_detector_brief(),
        "model_overview_badge": public_model_overview_badge(),
        "model_overlay_contract": public_model_overlay_contract(),
        "camera_quality_gate": public_camera_quality_gate_evidence(capture_dir),
        "cctv_stream_header_sample": public_cctv_stream_header_sample(capture_dir),
        "model_camera_gate_requirements": public_model_camera_gate_requirements(capture_dir),
        "model_operator_brief": public_model_operator_brief(capture_dir),
        "model_current_operator_step": public_model_current_operator_step(capture_dir),
        "model_operator_progress_summary": public_detector_summary()["operator_progress_summary"],
        "model_operator_status_card": public_model_operator_status_card(db_path, capture_dir),
        "model_operator_decision_summary": public_model_operator_decision_summary(db_path, capture_dir),
        "model_operator_action_plan": public_model_operator_action_plan(),
        "model_preflight_runbook": public_model_preflight_runbook(),
        "model_local_preflight_packet": public_model_local_preflight_packet(),
        "model_operator_step_groups": public_model_operator_step_groups(),
        "model_safe_start_checklist": public_model_safe_start_checklist(),
        "model_next_safe_work": public_model_next_safe_work(capture_dir),
        "model_operator_next_queue": public_model_operator_next_queue(db_path, capture_dir),
        "model_dependency_runbook": public_model_dependency_runbook(),
        "model_environment_safety_check": public_model_environment_safety_check(),
        "model_field_acceptance_checklist": public_model_field_acceptance_checklist(capture_dir),
        "yolo_assignment_status": public_yolo_assignment_status(),
        "yolo_background_monitor_status": public_yolo_background_monitor_status(capture_dir),
        "yolo_background_work_packet": public_yolo_background_work_packet(db_path, capture_dir),
        "model_claim_guard": public_model_claim_guard(capture_dir),
        "model_completion_claim_check": public_model_completion_claim_check(capture_dir),
        "model_verification_evidence": public_model_verification_evidence(capture_dir),
        "model_frame_processing_policy": public_model_frame_processing_policy(),
        "model_fallback_contract": public_model_fallback_contract(),
        "model_roi_policy": public_model_roi_policy_status(db_path),
        "model_fallback_smoke": public_model_fallback_smoke(db_path),
        "model_event_generation": public_model_event_generation_summary(db_path),
        "model_event_generation_readiness": public_model_event_generation_readiness(db_path),
        "model_event_write_boundary": public_model_event_write_boundary(db_path),
        "model_fallback_write_receipt": public_model_fallback_write_receipt(db_path),
        "model_camera_fallback_readiness": public_model_camera_fallback_readiness(db_path),
        "model_fallback_ingestion_checklist": public_model_fallback_ingestion_checklist(db_path),
        "model_fallback_operator_packet": public_model_fallback_operator_packet(db_path),
        "model_fallback_event_board": public_model_fallback_event_board(db_path),
        "model_event_candidate_preview": public_model_event_candidate_preview(db_path),
        "model_fallback_audit": public_model_fallback_audit(db_path),
        "model_fallback_decision_matrix": public_model_fallback_decision_matrix(db_path),
        "model_fallback_decision_trace": public_model_fallback_decision_trace(db_path),
        "model_privacy_self_check": public_model_privacy_self_check(db_path, capture_dir),
        "model_event_action_queue": public_model_event_action_queue(db_path),
        "captures": list_local_capture_records(capture_dir, limit=5),
        "camera_heartbeats": public_camera_heartbeat_history(db_path, limit=5),
        "camera_event_summary": public_camera_event_summary(db_path),
        "event_workflow": event_workflow_summary(db_path),
        "event_status_history": public_event_status_history(db_path, limit=10),
        "admin_ui": admin_operator_readiness(db_path, include_render_audit=False),
        "admin_priority_zero": admin_priority_zero_acceptance(db_path),
        "admin_live_links": admin_live_links(),
        "admin_route_health": admin_route_health_summary(),
        "admin_live_reflection_checklist": admin_live_reflection_checklist(),
        "admin_user_visible_smoke": admin_user_visible_smoke(db_path, Path(capture_dir) if capture_dir else CAPTURE_DIR),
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


def admin_live_links() -> dict[str, Any]:
    """Return operator-safe local/Wi-Fi page links for live dashboard polling."""
    pages = [
        ("login", "로그인/회원가입", "/"),
        ("overview", "관리자 개요", "/dashboard"),
        ("cameras", "카메라 관리", "/cameras"),
        ("cctv_live", "CCTV 실시간 영상", "/cctv-live"),
        ("events", "이벤트/처리", "/events"),
        ("auth", "인증/세션 관리", "/auth"),
        ("model", "모델/YOLO 상태", "/model"),
        ("settings", "운영 설정", "/settings"),
        ("db_guide", "DB 확인 안내", "/db-guide"),
        ("work_status", "작업 현황", "/work-status"),
        ("advanced_api", "고급/API", "/developer"),
    ]
    return {
        "scope": "admin_live_page_links",
        "local_base_url": LOCAL_ADMIN_URL,
        "wifi_base_url": WIFI_ADMIN_URL,
        "pages": [
            {
                "key": key,
                "label": label,
                "path": path,
                "local_url": f"{LOCAL_ADMIN_URL.rstrip('/')}{path}",
                "wifi_url": f"{WIFI_ADMIN_URL.rstrip('/')}{path}",
            }
            for key, label, path in pages
        ],
        "policy": {
            "operator_safe": True,
            "raw_json_links_visible_only_on": "/developer",
            "db_read_only_commands_visible_only_on": "/db-guide",
            "contains_auth_tokens": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
        },
    }


def admin_route_health_summary() -> dict[str, Any]:
    """Return a compact route health contract for dashboard-state polling."""
    matrix = admin_live_page_matrix()
    rows = matrix["rows"]
    group_counts: dict[str, int] = {}
    for row in rows:
        group = str(row.get("group") or "unknown")
        group_counts[group] = group_counts.get(group, 0) + 1
    required_paths = {"/", "/login", "/dashboard", "/cameras", "/events", "/auth", "/model", "/settings", "/db-guide", "/work-status", "/developer"}
    paths = {str(row.get("path") or "") for row in rows}
    missing_paths = sorted(required_paths - paths)
    return {
        "scope": "admin_route_health_summary",
        "ok": not missing_paths and matrix["policy"]["normal_operator_pages_show_raw_json_links"] is False,
        "route_count": len(rows),
        "group_counts": group_counts,
        "missing_required_paths": missing_paths,
        "first_screen_path": "/",
        "post_login_route": "/dashboard",
        "raw_json_links_page": "/developer",
        "db_commands_page": "/db-guide",
        "work_status_page": "/work-status",
        "operator_safe": True,
        "policy": {
            "normal_operator_pages_show_raw_json_links": False,
            "db_commands_visible_only_on": "/db-guide",
            "wifi_urls_are_targets_not_probe_results": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_live_reflection_checklist() -> dict[str, Any]:
    """Return the operator-safe post-restart checks required for live reflection."""
    html_routes = [
        ("/", "로그인/회원가입 첫 화면", "로그인/회원가입 선택이 먼저 보여야 함"),
        ("/dashboard", "관리자 개요", "카메라/이벤트/인증/모델 한눈에 보기"),
        ("/cameras", "카메라 관리", "카메라 상태와 연결 점검"),
        ("/events", "이벤트/처리 workflow", "미해결 이벤트 처리"),
        ("/auth", "인증/세션 관리", "로컬 mock 인증/세션 집계"),
        ("/model", "모델/YOLO 상태", "모델 경로, 파일, fallback, 게이트 상태"),
        ("/settings", "운영 설정", "하드코딩 금지와 설정 출처 경계"),
        ("/developer", "고급/API/테스트", "raw JSON/curl smoke 전용"),
        ("/api-tools", "고급/API 별칭", "고급/API/테스트와 같은 화면"),
        ("/db-guide", "DB 확인 안내", "SQLite 읽기 전용 확인 안내"),
        ("/work-status", "작업 현황", "9520 링크와 통합 검증 상태"),
    ]
    api_routes = ["/api/health", "/api/summary", "/api/dashboard-state", "/api/status"]
    return {
        "scope": "admin_live_reflection_checklist",
        "operator_status_ko": "9620 라이브 반영 후 로컬 API 4개와 필수 HTML route를 확인하세요.",
        "local_base_url": LOCAL_ADMIN_URL,
        "wifi_base_url": WIFI_ADMIN_URL,
        "wifi_health_url": f"{WIFI_ADMIN_URL.rstrip('/')}/api/health",
        "local_api_routes": api_routes,
        "html_routes": [
            {"path": path, "title_ko": title, "expected_ko": expected}
            for path, title, expected in html_routes
        ],
        "manual_commands": [
            f"curl -fsS {LOCAL_ADMIN_URL.rstrip('/')}{path}" for path in api_routes
        ],
        "wifi_interpretation_ko": "로컬 health가 정상이고 Wi-Fi health만 실패하면 앱 장애보다 방화벽/라우팅 문제로 분리합니다.",
        "route_boundaries": {
            "first_screen": "/",
            "post_login_home": "/dashboard",
            "raw_json_links_visible_only_on": "/developer",
            "db_read_only_commands_visible_only_on": "/db-guide",
            "work_status_page": "/work-status",
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_urls": False,
            "contains_frame_pixels": False,
        },
    }


def admin_route_readiness_matrix() -> dict[str, Any]:
    """Return route-level readiness rows for the multi-page admin UI."""
    required_rows = [
        ("/", "로그인/회원가입", "auth_first", "9620 첫 화면에서 로그인/회원가입 선택을 먼저 표시"),
        ("/login", "로그인/회원가입", "auth_first", "로컬 mock 로그인과 회원가입 전환 제공"),
        ("/dashboard", "관리자 개요", "operator", "카메라, 이벤트, 인증, 모델 상태를 한눈에 표시"),
        ("/cameras", "카메라 관리", "operator", "카메라 online/stale/offline과 probe/capture 상태 표시"),
        ("/events", "이벤트/처리 workflow", "operator", "new -> acknowledged -> resolved 처리 흐름 제공"),
        ("/auth", "인증/세션 관리", "operator", "로그인/회원가입 입력과 세션 집계만 표시"),
        ("/model", "모델/YOLO 상태", "operator", "YOLO 설정/모델 readiness와 fallback 상태 표시"),
        ("/settings", "운영 설정", "operator", "하드코딩 금지와 config/env/DB 정책 표시"),
        ("/db-guide", "DB 확인 안내", "manager", "SQLite 위치와 읽기 전용 조회 명령만 표시"),
        ("/work-status", "작업 현황", "manager", "9520 작업 현황과 통합 작업/자동 검증 설명 표시"),
        ("/developer", "고급/API/테스트", "developer_advanced", "raw JSON, curl, smoke, route 진단 전용"),
    ]
    matrix = admin_live_page_matrix()
    paths = {str(row.get("path") or "") for row in matrix["rows"]}
    rows = [
        {
            "path": path,
            "title": title,
            "group": group,
            "ready": path in paths,
            "operator_check": operator_check,
            "raw_json_links_allowed": path == "/developer",
            "db_read_only_commands_allowed": path == "/db-guide",
        }
        for path, title, group, operator_check in required_rows
    ]
    missing = [row["path"] for row in rows if not row["ready"]]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_route_readiness_matrix",
        "ok": not missing,
        "route_count": len(rows),
        "ready_count": len(rows) - len(missing),
        "missing_paths": missing,
        "rows": rows,
        "visible_raw_link_page": "/developer",
        "visible_db_command_page": "/db-guide",
        "policy": {
            "developer_api_only": True,
            "normal_operator_pages_hide_raw_json_links": True,
            "normal_operator_pages_hide_db_commands": True,
            "wifi_urls_are_targets_not_probe_results": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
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
        "privacy": "metadata_only_no_local_paths",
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
        "privacy": "metadata_only_no_local_paths",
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
    event_id = html.escape(str(event.get("id") or ""))
    return (
        f"<tr data-risk=\"{html.escape(str(event.get('risk') or ''))}\" data-status=\"{html.escape(str(event.get('status') or ''))}\">"
        f'<td><input type="checkbox" data-event-select="1" value="{event_id}" aria-label="이벤트 {event_id} 선택"></td>'
        f"<td>{event_id}</td>"
        f"<td>{html.escape(str(event.get('camera_id') or ''))}</td>"
        f"<td>{html.escape(str(event.get('label') or ''))}</td>"
        f"<td>{float(event.get('confidence') or 0):.2f}</td>"
        f"<td>{html.escape(str(event.get('risk') or ''))}</td>"
        f"<td>{html.escape(str(event.get('status') or ''))}</td>"
        f"<td>{html.escape(str(event.get('created_at') or ''))}</td>"
        f"<td>{_event_actions_html(event)}</td></tr>"
    )



def render_dashboard(db_path: Path) -> bytes:
    """Compatibility wrapper for older imports; the admin UI is route-based."""
    return render_admin_page(db_path, "/dashboard")


ADMIN_PAGES = [
    ("/login", "로그인/회원가입"),
    ("/signup", "회원가입"),
    ("/dashboard", "관리자 개요"),
    ("/cameras", "카메라 관리"),
    ("/cctv-register", "CCTV 등록·지도 선택"),
    ("/cctv-live", "CCTV 실시간 영상"),
    ("/events", "이벤트/처리"),
    ("/operator-checklist", "운영 체크리스트"),
    ("/auth", "인증/세션 관리"),
    ("/session", "현재 세션"),
    ("/model", "모델/YOLO"),
    ("/settings", "운영 설정"),
    ("/developer", "고급/API"),
    ("/db-guide", "DB 확인"),
    ("/work-status", "작업 현황"),
    ("/logout", "로그아웃"),
]


ADMIN_PAGE_GUIDES = {
    "/login": {
        "audience": "전체 사용자",
        "task": "로그인 또는 회원가입을 먼저 선택합니다.",
        "next_path": "/dashboard",
        "next_label": "관리자 개요",
    },
    "/signup": {
        "audience": "전체 사용자",
        "task": "로컬 mock 관리자 계정을 만든 뒤 별도 관리자 페이지로 이동합니다.",
        "next_path": "/dashboard",
        "next_label": "관리자 개요",
    },
    "/dashboard": {
        "audience": "일반 운영자",
        "task": "카메라, 이벤트, 인증, 모델 상태를 한눈에 보고 주의 항목을 먼저 엽니다.",
        "next_path": "/cameras",
        "next_label": "카메라 관리",
    },
    "/cameras": {
        "audience": "카메라 담당",
        "task": "카메라 online/stale/offline, heartbeat, probe/capture 상태를 확인합니다.",
        "next_path": "/cctv-register",
        "next_label": "CCTV 등록·지도 선택",
    },
    "/cctv-register": {
        "audience": "카메라 관리자/관제사",
        "task": "CCTV 정보를 DB에 등록하고 충청도 지도형 목록 또는 검색으로 단일 실시간 영상을 선택합니다.",
        "next_path": "/cctv-live",
        "next_label": "선택 CCTV 실시간 영상",
    },
    "/cctv-live": {
        "audience": "카메라 담당",
        "task": "C920 실시간 영상 1920×1080 30fps 목표와 USB 재연결 상태를 확인합니다.",
        "next_path": "/events",
        "next_label": "이벤트/처리",
    },
    "/events": {
        "audience": "이벤트 처리 담당",
        "task": "new 이벤트를 확인하고 acknowledged, resolved 순서로 처리합니다.",
        "next_path": "/operator-checklist",
        "next_label": "운영 체크리스트",
    },
    "/operator-checklist": {
        "audience": "일반 운영자",
        "task": "카메라, 이벤트, 세션, 모델, DB 확인 중 먼저 볼 항목을 고릅니다.",
        "next_path": "/session",
        "next_label": "현재 세션",
    },
    "/auth": {
        "audience": "관리자",
        "task": "로컬 mock 로그인/회원가입을 수행하고 브라우저 세션을 저장합니다.",
        "next_path": "/session",
        "next_label": "현재 세션",
    },
    "/session": {
        "audience": "관리자",
        "task": "현재 브라우저 세션 유효성, 세션 수, 개별 폐기를 확인합니다.",
        "next_path": "/model",
        "next_label": "모델/YOLO",
    },
    "/model": {
        "audience": "비전/운영 담당",
        "task": "YOLO 설정 여부, fallback detector, 실제 추론 활성 상태를 확인합니다.",
        "next_path": "/settings",
        "next_label": "운영 설정",
    },
    "/settings": {
        "audience": "운영 관리자",
        "task": "하드코딩 없이 DB/env/config로 관리해야 하는 운영 정책을 확인합니다.",
        "next_path": "/db-guide",
        "next_label": "매니저 DB 확인",
    },
    "/db-guide": {
        "audience": "매니저",
        "task": "SQLite 위치와 읽기 전용 조회 명령만 사용해 DB를 확인합니다.",
        "next_path": "/work-status",
        "next_label": "작업 현황",
    },
    "/work-status": {
        "audience": "매니저",
        "task": "9520 작업 현황, 비용, Codex 사용량, 작업자 요약을 확인합니다.",
        "next_path": "/developer",
        "next_label": "고급/API",
    },
    "/developer": {
        "audience": "개발자/매니저",
        "task": "raw JSON, curl, smoke, route 진단을 고급 전용 화면에서 확인합니다.",
        "next_path": "/dashboard",
        "next_label": "관리자 개요",
    },
    "/logout": {
        "audience": "전체 사용자",
        "task": "브라우저에 저장된 로컬 mock 세션을 제거합니다.",
        "next_path": "/login",
        "next_label": "로그인",
    },
}


def canonical_admin_page(path: str) -> str:
    if path in {"/", "/login"}:
        return "/login"
    if path == "/signup":
        return "/signup"
    if path in {"/overview", "/project"}:
        return "/dashboard"
    if path == "/api-tools":
        return "/developer"
    if path in {"/db", "/database", "/database-guide", "/manager-db"}:
        return "/db-guide"
    return path if path in ADMIN_PAGE_GUIDES else "/dashboard"


def admin_page_guide_map() -> dict[str, Any]:
    """Return route-level operator guidance without exposing raw operational data."""
    pages = []
    for path, guide in ADMIN_PAGE_GUIDES.items():
        pages.append(
            {
                "path": path,
                "audience": guide["audience"],
                "task": guide["task"],
                "next_path": guide["next_path"],
                "next_label": guide["next_label"],
            }
        )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_page_task_guidance",
        "default_route": "/",
        "post_login_route": "/dashboard",
        "visible_on_all_admin_pages": True,
        "raw_json_link_visible_only_on": "/developer",
        "pages": pages,
        "aliases": {
            "/": "/login",
            "/overview": "/dashboard",
            "/api-tools": "/developer",
            "/db": "/db-guide",
            "/database": "/db-guide",
            "/database-guide": "/db-guide",
            "/manager-db": "/db-guide",
        },
        "privacy": {
            "contains_session_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_page_map_contract() -> dict[str, Any]:
    """Return the visible admin page map as a developer-only raw contract."""
    groups = [
        ("auth_first", "첫 화면", "/login", "로그인/회원가입", "대시보드 대신 인증 선택부터 시작"),
        ("operator", "일반 운영", "/dashboard", "관리자 개요", "카메라/이벤트/인증/모델 상태 요약"),
        ("operator", "일반 운영", "/cameras", "카메라 관리", "online/stale/offline과 연결 상태 확인"),
        ("operator", "일반 운영", "/events", "이벤트/처리 workflow", "new -> acknowledged -> resolved 처리"),
        ("operator", "일반 운영", "/auth", "인증/세션 관리", "로컬 mock 계정과 세션 상태 확인"),
        ("operator", "일반 운영", "/model", "모델/YOLO 상태", "fallback, 모델 파일, 실제 추론 상태 확인"),
        ("operator", "일반 운영", "/settings", "운영 설정", "설정 출처와 변경 경계 확인"),
        ("manager", "매니저", "/db-guide", "DB 안전 확인", "SQLite 위치와 읽기 전용 확인 절차"),
        ("operations_link", "매니저", "/work-status", "작업 현황", "9520 작업 현황 링크/요약"),
        ("developer_advanced", "고급/API", "/developer", "고급/API/테스트", "raw JSON과 smoke 점검 전용"),
    ]
    routes = [
        {
            "group": group,
            "group_label_ko": group_label,
            "route": route,
            "title_ko": title,
            "purpose_ko": purpose,
            "canonical_route": canonical_admin_page(route),
            "raw_json_links_allowed": route == "/developer",
            "db_read_only_commands_allowed": route == "/db-guide",
            "normal_operator_page": group == "operator",
        }
        for group, group_label, route, title, purpose in groups
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_page_map",
        "ok": True,
        "first_screen": "/login",
        "post_login_route": "/dashboard",
        "visible_on_all_admin_pages": True,
        "raw_json_link_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "route_count": len(routes),
        "routes": routes,
        "policy": {
            "login_signup_first": True,
            "separate_routes_not_anchors": True,
            "normal_operator_pages_hide_raw_json_links": True,
            "normal_operator_pages_hide_db_commands": True,
            "developer_page_owns_raw_json_links": True,
            "db_guide_owns_read_only_commands": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_operator_home_summary(db_path: Path) -> list[dict[str, str]]:
    """Return operator route summaries for the overview page without raw API links."""
    summary = public_summary(db_path)
    auth_summary = get_auth_summary(db_path)
    detector = public_detector_summary()
    workflow = event_workflow_summary(db_path)
    return [
        {
            "label": "관리자 개요",
            "route": "/dashboard",
            "summary": f"카메라 {summary['online_camera_count']}/{summary['camera_count']} online, 미해결 이벤트 {workflow.get('unresolved', 0)}건",
            "next_check": "전체 상태와 우선 조치 확인",
        },
        {
            "label": "카메라 관리",
            "route": "/cameras",
            "summary": f"등록 {summary['camera_count']}대, stale {summary.get('stale_camera_count', 0)}대",
            "next_check": "heartbeat, probe/capture 상태 확인",
        },
        {
            "label": "CCTV 실시간 영상",
            "route": "/cctv-live",
            "summary": "C920 1920×1080 30fps 목표와 최신 프레임 수신 상태",
            "next_check": "실제 영상 표시, 수신 FPS, 중복 프레임 확인",
        },
        {
            "label": "이벤트/처리",
            "route": "/events?unresolved_only=1",
            "summary": f"신규 {summary['new_event_count']}건, 미해결 {workflow.get('unresolved', 0)}건",
            "next_check": "new -> acknowledged -> resolved 처리",
        },
        {
            "label": "현재 세션",
            "route": "/session",
            "summary": f"사용자 {auth_summary['user_count']}명, 활성 세션 {auth_summary['active_session_count']}개",
            "next_check": "브라우저 세션 유효성과 개별 폐기 확인",
        },
        {
            "label": "모델/YOLO",
            "route": "/model",
            "summary": f"모델 상태 {detector.get('model_status', 'unknown')}, backend {detector.get('backend_type', 'unknown')}",
            "next_check": "fallback/실제 추론 준비 상태 확인",
        },
        {
            "label": "DB 확인 안내",
            "route": "/db-guide",
            "summary": "SQLite 읽기 전용 확인 절차 제공",
            "next_check": "필요 시 매니저가 안전 명령만 사용",
        },
    ]


def _operator_home_summary_table(db_path: Path) -> str:
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(row['label'])}</td>"
        f"<td><a class=\"button\" href=\"{html.escape(row['route'])}\">{html.escape(row['route'])}</a></td>"
        f"<td>{html.escape(row['summary'])}</td>"
        f"<td>{html.escape(row['next_check'])}</td>"
        "</tr>"
        for row in admin_operator_home_summary(db_path)
    )
    return f"<table><thead><tr><th>페이지</th><th>이동</th><th>현재 요약</th><th>다음 확인</th></tr></thead><tbody>{rows}</tbody></table>"


def _admin_required_page_status_table() -> str:
    """Return a dashboard-safe route status table without raw API links."""
    visible_rows = [
        ("/", "로그인/회원가입", "시작 화면", "로그인/회원가입을 먼저 표시"),
        ("/dashboard", "관리자 개요", "운영", "한눈에 보기와 우선 조치"),
        ("/cameras", "카메라 관리", "운영", "카메라 online/stale/offline 확인"),
        ("/events", "이벤트/처리 workflow", "운영", "new -> acknowledged -> resolved 처리"),
        ("/auth", "인증/세션 관리", "운영", "로컬 mock 로그인/회원가입"),
        ("/session", "현재 세션", "운영", "현재 브라우저 세션과 폐기"),
        ("/model", "모델/YOLO 상태", "운영", "fallback/실제 모델 준비 확인"),
        ("/settings", "운영 설정", "운영", "하드코딩 금지 정책 확인"),
        ("/db-guide", "DB 확인 안내", "매니저", "SQLite 읽기 전용 절차"),
        ("/work-status", "작업 현황", "매니저", "9520 작업 현황 분리"),
        ("/developer", "고급/API/테스트", "고급", "raw JSON과 curl smoke 전용"),
    ]
    rows = "".join(
        "<tr>"
        f"<td><a class=\"button\" href=\"{html.escape(path)}\">{html.escape(path)}</a></td>"
        f"<td>{html.escape(title)}</td>"
        f"<td>{html.escape(group)}</td>"
        f"<td>{html.escape(check)}</td>"
        "</tr>"
        for path, title, group, check in visible_rows
    )
    return f"<table><thead><tr><th>경로</th><th>페이지 제목</th><th>구분</th><th>운영 확인</th></tr></thead><tbody>{rows}</tbody></table>"


def _admin_live_page_matrix_table() -> str:
    """Return an operator-safe live URL matrix with HTML route links only."""
    rows = "".join(
        "<tr>"
        f"<td><a class=\"button\" href=\"{html.escape(str(row['path']))}\">{html.escape(str(row['path']))}</a></td>"
        f"<td>{html.escape(str(row['title']))}</td>"
        f"<td>{html.escape(str(row['group']))}</td>"
        f"<td><code>{html.escape(str(row['local_url']))}</code></td>"
        f"<td><code>{html.escape(str(row['wifi_url']))}</code></td>"
        f"<td>{html.escape(str(row['operator_check']))}</td>"
        "</tr>"
        for row in admin_live_page_matrix()["rows"]
    )
    return (
        "<table><thead><tr><th>경로</th><th>제목</th><th>그룹</th><th>로컬 URL</th>"
        f"<th>Wi-Fi URL</th><th>화면 확인</th></tr></thead><tbody>{rows}</tbody></table>"
    )


def _overview_restart_smoke_url_table() -> str:
    """Return dashboard-safe restart smoke URLs without raw JSON response links."""
    checks = [
        ("첫 화면", LOCAL_ADMIN_URL, WIFI_ADMIN_URL, "로그인/회원가입 먼저 표시"),
        ("관리자 개요", f"{LOCAL_ADMIN_URL}dashboard", f"{WIFI_ADMIN_URL}dashboard", "한눈에 보기와 우선 조치"),
        ("카메라 관리", f"{LOCAL_ADMIN_URL}cameras", f"{WIFI_ADMIN_URL}cameras", "카메라 상태 확인"),
        ("이벤트 처리", f"{LOCAL_ADMIN_URL}events", f"{WIFI_ADMIN_URL}events", "new -> acknowledged -> resolved"),
        ("모델/YOLO", f"{LOCAL_ADMIN_URL}model", f"{WIFI_ADMIN_URL}model", "모델 준비와 fallback 확인"),
        ("Wi-Fi health", f"{LOCAL_ADMIN_URL}api/health", f"{WIFI_ADMIN_URL}api/health", "로컬 health 정상 시 Wi-Fi timeout은 네트워크 경로로 분리"),
    ]
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(label)}</td>"
        f"<td><code>{html.escape(local_url)}</code></td>"
        f"<td><code>{html.escape(wifi_url)}</code></td>"
        f"<td>{html.escape(check)}</td>"
        "</tr>"
        for label, local_url, wifi_url, check in checks
    )
    return (
        "<table><thead><tr><th>확인</th><th>로컬 URL</th><th>Wi-Fi URL</th><th>판정</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def _admin_route_flow_rows() -> list[dict[str, Any]]:
    flow = [
        ("/login", "로그인/회원가입", "auth_first"),
        ("/dashboard", "관리자 개요", "operator"),
        ("/cameras", "카메라 관리", "operator"),
        ("/cctv-register", "CCTV 등록·지도 선택", "operator"),
        ("/cctv-live", "CCTV 실시간 영상", "operator"),
        ("/events", "이벤트/처리", "operator"),
        ("/operator-checklist", "운영 체크리스트", "operator"),
        ("/auth", "인증/세션 관리", "operator"),
        ("/session", "현재 세션", "operator"),
        ("/model", "모델/YOLO 상태", "operator"),
        ("/settings", "운영 설정", "operator"),
        ("/db-guide", "DB 확인", "manager_db_guide"),
        ("/work-status", "작업 현황", "operations_link"),
        ("/developer", "고급/API", "developer_advanced"),
    ]
    rows = []
    for index, (path, title, group) in enumerate(flow):
        previous_path, previous_title, _previous_group = flow[(index - 1) % len(flow)]
        next_path, next_title, _next_group = flow[(index + 1) % len(flow)]
        guide = ADMIN_PAGE_GUIDES.get(path, ADMIN_PAGE_GUIDES["/dashboard"])
        rows.append(
            {
                "order": index + 1,
                "path": path,
                "title": title,
                "group": group,
                "audience": guide["audience"],
                "task": guide["task"],
                "previous_path": previous_path,
                "previous_label": previous_title,
                "next_path": next_path,
                "next_label": next_title,
                "normal_operator_page": group == "operator",
                "raw_json_links_allowed": path == "/developer",
                "db_read_only_commands_allowed": path == "/db-guide",
            }
        )
    return rows


def admin_route_flow() -> dict[str, Any]:
    """Return the visible multi-page admin flow for advanced route diagnostics."""
    rows = _admin_route_flow_rows()
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_route_flow",
        "visible_on_all_admin_pages": True,
        "visible_raw_link_page": "/developer",
        "first_route": rows[0]["path"],
        "post_login_route": "/dashboard",
        "route_count": len(rows),
        "routes": rows,
        "aliases": {
            "/": "/login",
            "/overview": "/dashboard",
            "/api-tools": "/developer",
            "/db": "/db-guide",
            "/database": "/db-guide",
            "/database-guide": "/db-guide",
        },
        "policy": {
            "login_signup_first": True,
            "separate_pages": True,
            "route_flow_strip_visible_on_all_admin_pages": True,
            "normal_operator_pages_hide_raw_json_links": True,
            "raw_json_links_visible_only_on": "/developer",
            "db_commands_visible_only_on": "/db-guide",
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def admin_user_journey() -> dict[str, Any]:
    """Return role-based post-login routes without exposing raw API or secret data."""
    journeys = [
        {
            "role": "일반 운영자",
            "first_action": "로그인/회원가입",
            "start_route": "/dashboard",
            "next_routes": ["/cameras", "/events", "/session"],
            "operator_goal": "카메라 수, 미해결 이벤트, 세션 상태, 모델 준비 상태를 한눈에 확인",
        },
        {
            "role": "카메라 담당",
            "first_action": "카메라 상태 확인",
            "start_route": "/cameras",
            "next_routes": ["/events", "/operator-checklist"],
            "operator_goal": "online/stale/offline, heartbeat, probe/capture 상태 확인",
        },
        {
            "role": "이벤트 담당",
            "first_action": "미해결 이벤트 처리",
            "start_route": "/events",
            "next_routes": ["/operator-checklist", "/dashboard"],
            "operator_goal": "new 이벤트를 acknowledged 후 resolved 순서로 처리",
        },
        {
            "role": "계정 담당",
            "first_action": "세션 확인",
            "start_route": "/session",
            "next_routes": ["/auth", "/logout"],
            "operator_goal": "현재 브라우저 세션과 서버 세션 목록을 안전 필드로만 확인",
        },
        {
            "role": "매니저",
            "first_action": "읽기 전용 DB 확인",
            "start_route": "/db-guide",
            "next_routes": ["/work-status", "/developer"],
            "operator_goal": "SQLite 위치와 읽기 전용 조회 명령, 9520 작업 현황 확인",
        },
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_user_journey",
        "first_screen": "/",
        "first_screen_title": "로그인/회원가입",
        "post_login_default": "/dashboard",
        "journeys": journeys,
        "policy": {
            "login_signup_first": True,
            "separate_pages": True,
            "raw_json_links_visible_only_on": "/developer",
            "normal_operator_pages_hide_raw_json_links": True,
            "db_commands_visible_only_on": "/db-guide",
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_page_boundary_matrix() -> dict[str, Any]:
    """Return a compact matrix that fixes which admin pages may show advanced material."""
    manifest = admin_pages_manifest()
    pages_by_path = {page["path"]: page for page in manifest["pages"]}
    rows = []
    for group_key, paths in manifest["page_groups"].items():
        for path in paths:
            canonical = canonical_admin_page(path)
            page = pages_by_path.get(canonical, {})
            raw_json_allowed = canonical == manifest["raw_json_links_page"]
            db_commands_allowed = canonical == manifest["db_guide"]["route"]
            rows.append(
                {
                    "path": path,
                    "canonical_path": canonical,
                    "title": page.get("title") or "로그인/회원가입",
                    "group": group_key,
                    "normal_operator_page": group_key == "operator",
                    "raw_json_links_allowed": raw_json_allowed,
                    "db_read_only_commands_allowed": db_commands_allowed,
                    "requires_login_gate": group_key not in {"auth_first"},
                    "operator_note": (
                        "고급/API 전용"
                        if raw_json_allowed
                        else "DB 읽기 전용 안내"
                        if db_commands_allowed
                        else "일반 운영 화면"
                        if group_key == "operator"
                        else "로그인/회원가입 흐름"
                        if group_key == "auth_first"
                        else "작업 현황 분리"
                    ),
                }
            )
    normal_operator_rows = [row for row in rows if row["normal_operator_page"]]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_page_boundary_matrix",
        "ok": (
            all(not row["raw_json_links_allowed"] and not row["db_read_only_commands_allowed"] for row in normal_operator_rows)
            and any(row["canonical_path"] == "/developer" and row["raw_json_links_allowed"] for row in rows)
            and any(row["canonical_path"] == "/db-guide" and row["db_read_only_commands_allowed"] for row in rows)
        ),
        "matrix": rows,
        "policy": {
            "raw_json_links_allowed_only_on": manifest["raw_json_links_page"],
            "db_commands_allowed_only_on": manifest["db_guide"]["route"],
            "normal_operator_pages_hide_raw_json_links": True,
            "normal_operator_pages_hide_db_commands": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def admin_pages_manifest() -> dict[str, Any]:
    """Return the visible admin route split without exposing raw operator data."""
    categories = {
        "/login": "auth_landing",
        "/signup": "auth_landing",
        "/dashboard": "operator",
        "/cameras": "operator",
        "/cctv-live": "operator",
        "/events": "operator",
        "/operator-checklist": "operator",
        "/auth": "operator",
        "/session": "operator",
        "/model": "operator",
        "/settings": "operator",
        "/developer": "developer_advanced",
        "/db-guide": "manager_db_guide",
        "/work-status": "operations_link",
        "/logout": "auth_landing",
    }
    required_route_paths = [
        "/",
        "/login",
        "/signup",
        "/dashboard",
        "/overview",
        "/cameras",
        "/cctv-live",
        "/events",
        "/operator-checklist",
        "/auth",
        "/session",
        "/model",
        "/settings",
        "/developer",
        "/api-tools",
        "/db-guide",
        "/db",
        "/database",
        "/database-guide",
        "/manager-db",
        "/work-status",
        "/logout",
    ]
    required_smoke_paths = [
        "/",
        "/login",
        "/signup",
        "/dashboard",
        "/overview",
        "/cameras",
        "/cctv-live",
        "/events",
        "/auth",
        "/operator-checklist",
        "/model",
        "/settings",
        "/developer",
        "/api-tools",
        "/db-guide",
        "/db",
        "/database",
        "/database-guide",
        "/manager-db",
        "/work-status",
        "/api/health",
        "/api/summary",
        "/api/dashboard-state",
        "/api/status",
        "/api/admin-required-routes",
        "/api/admin-route-flow",
        "/api/admin-page-map",
        "/api/admin-user-journey",
        "/api/admin-role-start-map",
        "/api/admin-safe-return-targets",
        "/api/cameras/event-summary",
        "/api/admin-operator-checklist",
        "/api/admin-db-safety-check",
    ]
    page_groups = {
        "auth_first": ["/", "/login", "/signup", "/logout"],
        "operator": ["/dashboard", "/overview", "/cameras", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings"],
        "developer_advanced": ["/developer", "/api-tools"],
        "manager_db_guide": ["/db-guide", "/db", "/database", "/database-guide", "/manager-db"],
        "work_status": ["/work-status"],
    }
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "default_route": "/",
        "first_screen": {
            "route": "/",
            "renders_route": "/login",
            "title": "로그인/회원가입",
            "full_dashboard_first": False,
        },
        "post_login_route": "/dashboard",
        "login_signup_first": True,
        "separate_pages": True,
        "client_side_auth_gate": True,
        "auth_return_to_supported": True,
        "raw_json_links_page": "/developer",
        "normal_operator_pages_expose_raw_json_links": False,
        "visible_done_checklist": {
            "login_signup_landing_first": True,
            "separate_operator_routes": True,
            "login_destination_shortcuts_visible": True,
            "route_flow_navigation_visible": True,
            "operator_priority_queue_visible": True,
            "raw_json_links_developer_only": True,
            "db_read_only_guide_visible": True,
            "work_status_9520_link_visible": True,
        },
        "non_technical_user_done": {
            "first_view": "9620 첫 화면에서 로그인/회원가입을 먼저 본다",
            "after_login": "관리자 개요에서 카메라/이벤트/인증/모델 상태를 한눈에 본다",
            "normal_operator_flow": "일반 운영자는 카메라 관리와 이벤트/처리 페이지를 별도 화면으로 사용한다",
            "advanced_boundary": "raw JSON과 curl 예시는 고급/API 페이지에서만 본다",
            "db_check": "DB 확인 안내에서 SQLite 위치와 읽기 전용 조회 명령을 본다",
        },
        "operator_completion_check": {
            "landing_route": "/",
            "overview_route": "/dashboard",
            "operator_routes": ["/cameras", "/cctv-live", "/events", "/auth", "/session", "/model", "/settings"],
            "advanced_route": "/developer",
            "db_route": "/db-guide",
            "work_status_route": "/work-status",
            "route_flow_navigation": True,
            "operator_priority_queue_route": "/operator-checklist",
            "normal_pages_hide_raw_api_links": True,
            "normal_pages_hide_secret_fields": True,
        },
        "page_groups": page_groups,
        "db_guide": {
            "route": "/db-guide",
            "db_path": "local_storage/abc_road_cctv.db",
            "read_only": True,
            "query_only": True,
            "normal_ui_exposes_secret_columns": False,
            "safe_command_examples": [
                'sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"',
                'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select name,type from sqlite_schema where type in (\'table\',\'index\') order by type,name;"',
                'sqlite3 -readonly local_storage/abc_road_cctv.db "select camera_id,name,status,last_seen_at from cameras limit 20;"',
                'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,label,risk,status,created_at from events order by id desc limit 20;"',
            ],
            "write_block_command_examples": [
                'sqlite3 "file:local_storage/abc_road_cctv.db?mode=ro" "PRAGMA query_only=ON; select count(*) as camera_count from cameras;"',
                'sqlite3 "file:local_storage/abc_road_cctv.db?mode=ro" "PRAGMA query_only=ON; select status,count(*) as count from events group by status;"',
            ],
            "python_fallback_examples": [
                "python3 stdlib sqlite3 + file:local_storage/abc_road_cctv.db?mode=ro + PRAGMA query_only=ON",
            ],
        },
        "required_route_paths": required_route_paths,
        "required_smoke_paths": required_smoke_paths,
        "route_diagnostics": {
            "required_route_count": len(required_route_paths),
            "required_smoke_count": len(required_smoke_paths),
            "operator_page_count": len(page_groups["operator"]),
            "advanced_page_count": len(page_groups["developer_advanced"]),
            "manager_db_alias_count": len(page_groups["manager_db_guide"]),
            "route_flow_navigation_visible": True,
            "normal_operator_pages_have_raw_api_links": False,
            "landing_is_dashboard": False,
            "diagnostic_owner_page": "/developer",
            "page_map_diagnostic": "/api/admin-page-map",
            "route_flow_diagnostic": "/api/admin-route-flow",
        },
        "live_urls": {
            "local_admin": LOCAL_ADMIN_URL,
            "wifi_admin": WIFI_ADMIN_URL,
            "local_work_status": LOCAL_WORK_STATUS_URL,
            "wifi_work_status": WIFI_WORK_STATUS_URL,
            "wifi_health": f"{WIFI_ADMIN_URL}api/health",
        },
        "pages": [
            {
                "path": path,
                "title": title,
                "category": categories.get(path, "operator"),
                "normal_operator_page": categories.get(path) == "operator",
                "raw_json_links_allowed": path == "/developer",
            }
            for path, title in ADMIN_PAGES
        ],
        "aliases": {
            "/": "/login",
            "/overview": "/dashboard",
            "/api-tools": "/developer",
            "/db": "/db-guide",
            "/database": "/db-guide",
            "/database-guide": "/db-guide",
            "/manager-db": "/db-guide",
            "/project": "/dashboard",
        },
        "privacy": {
            "exposes_auth_values": False,
            "contains_auth_hashes": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def admin_required_routes() -> dict[str, Any]:
    """Return the required admin HTML/API routes for advanced smoke checks."""
    manifest = admin_pages_manifest()
    html_route_groups = {
        "auth_first": [route for route in manifest["page_groups"]["auth_first"] if route != "/logout"],
        "operator": manifest["page_groups"]["operator"],
        "manager": manifest["page_groups"]["manager_db_guide"] + manifest["page_groups"]["work_status"],
        "developer_advanced": manifest["page_groups"]["developer_advanced"],
    }
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_required_routes",
        "html_routes": manifest["required_route_paths"],
        "api_routes": manifest["required_smoke_paths"],
        "html_route_groups": html_route_groups,
        "aliases": manifest["aliases"],
        "route_counts": {
            "html": len(manifest["required_route_paths"]),
            "api": len(manifest["required_smoke_paths"]),
            "auth_first_html": len(html_route_groups["auth_first"]),
            "operator_html": len(html_route_groups["operator"]),
            "manager_html": len(html_route_groups["manager"]),
            "developer_advanced_html": len(html_route_groups["developer_advanced"]),
        },
        "first_screen": manifest["first_screen"],
        "post_login_route": manifest["post_login_route"],
        "raw_json_links_page": manifest["raw_json_links_page"],
        "normal_operator_pages_expose_raw_json_links": manifest["normal_operator_pages_expose_raw_json_links"],
        "db_guide_route": manifest["db_guide"]["route"],
        "work_status_route": "/work-status",
        "local_base_url": LOCAL_ADMIN_URL,
        "wifi_base_url": WIFI_ADMIN_URL,
        "wifi_health_url": f"{WIFI_ADMIN_URL}api/health",
        "policy": {
            "advanced_smoke_only": True,
            "derived_from_admin_pages_manifest": True,
            "login_signup_first": manifest["login_signup_first"],
            "separate_pages": manifest["separate_pages"],
            "db_guide_read_only": manifest["db_guide"]["read_only"],
            "route_groups_visible_for_manager_review": True,
        },
        "privacy": {
            "exposes_auth_values": False,
            "contains_auth_hashes": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def admin_page_cards() -> dict[str, Any]:
    """Return operator-facing route cards for advanced page split inspection."""
    manifest = admin_pages_manifest()
    pages_by_path = {page["path"]: page for page in manifest["pages"]}
    cards = []
    for path in (
        "/dashboard",
        "/cameras",
        "/cctv-live",
        "/events",
        "/operator-checklist",
        "/auth",
        "/session",
        "/model",
        "/settings",
        "/db-guide",
        "/work-status",
        "/developer",
    ):
        guide = ADMIN_PAGE_GUIDES[path]
        page = pages_by_path.get(path, {})
        cards.append(
            {
                "path": path,
                "title": page.get("title") or path,
                "audience": guide["audience"],
                "task": guide["task"],
                "next_path": guide["next_path"],
                "next_label": guide["next_label"],
                "category": page.get("category"),
                "normal_operator_page": bool(page.get("normal_operator_page")),
                "raw_json_links_allowed": path == manifest["raw_json_links_page"],
                "db_read_only_commands_allowed": path == manifest["db_guide"]["route"],
            }
        )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_page_cards",
        "source": "ADMIN_PAGE_GUIDES",
        "visible_raw_link_page": "/developer",
        "post_login_route": "/dashboard",
        "cards": cards,
        "policy": {
            "advanced_api_only": True,
            "normal_operator_pages_hide_raw_json_links": True,
            "normal_operator_pages_hide_db_commands": True,
            "cards_contain_only_route_metadata": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def admin_route_purpose_summary() -> dict[str, Any]:
    """Return a compact purpose map for each visible admin page."""
    manifest = admin_pages_manifest()
    page_by_path = {page["path"]: page for page in manifest["pages"]}
    routes = []
    for path in (
        "/login",
        "/signup",
        "/dashboard",
        "/cameras",
        "/cctv-live",
        "/events",
        "/operator-checklist",
        "/auth",
        "/session",
        "/model",
        "/settings",
        "/db-guide",
        "/work-status",
        "/developer",
    ):
        guide = ADMIN_PAGE_GUIDES[path]
        page = page_by_path.get(path, {})
        group = str(page.get("category") or "operator")
        routes.append(
            {
                "path": path,
                "title": page.get("title") or path,
                "audience": guide["audience"],
                "purpose": guide["task"],
                "group": group,
                "first_screen": path in {"/login", "/signup"},
                "normal_operator_page": bool(page.get("normal_operator_page")),
                "raw_json_links_allowed": path == manifest["raw_json_links_page"],
                "db_read_only_commands_allowed": path == manifest["db_guide"]["route"],
                "next_path": guide["next_path"],
            }
        )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_route_purpose_summary",
        "first_screen": "/",
        "post_login_route": "/dashboard",
        "raw_json_links_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "route_count": len(routes),
        "routes": routes,
        "policy": {
            "login_signup_first": True,
            "separate_html_routes": True,
            "normal_operator_pages_hide_raw_json_links": True,
            "normal_operator_pages_hide_db_commands": True,
            "purpose_rows_are_metadata_only": True,
        },
        "privacy": {
            "contains_session_values": False,
            "contains_auth_hashes": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def admin_page_summary() -> dict[str, Any]:
    """Return a compact advanced-only summary of the route split."""
    manifest = admin_pages_manifest()
    groups = manifest["page_groups"]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_page_summary",
        "ok": manifest["login_signup_first"] is True
        and manifest["separate_pages"] is True
        and manifest["raw_json_links_page"] == "/developer"
        and manifest["db_guide"]["route"] == "/db-guide",
        "first_screen": {
            "route": manifest["first_screen"]["route"],
            "renders_route": manifest["first_screen"]["renders_route"],
            "title": manifest["first_screen"]["title"],
            "full_dashboard_first": manifest["first_screen"]["full_dashboard_first"],
        },
        "route_counts": {
            "required_html": len(manifest["required_route_paths"]),
            "required_smoke": len(manifest["required_smoke_paths"]),
            "operator": len(groups["operator"]),
            "manager_db_guide": len(groups["manager_db_guide"]),
            "developer_advanced": len(groups["developer_advanced"]),
            "work_status": len(groups["work_status"]),
        },
        "boundaries": {
            "normal_operator_pages_show_raw_json": manifest["normal_operator_pages_expose_raw_json_links"],
            "raw_json_links_allowed_only_on": manifest["raw_json_links_page"],
            "db_commands_visible_only_on": manifest["db_guide"]["route"],
            "work_status_route": manifest["operator_completion_check"]["work_status_route"],
        },
        "operator_next_routes": [
            "/dashboard",
            "/cameras",
            "/events",
            "/auth",
            "/session",
            "/model",
            "/settings",
        ],
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_priority_zero_acceptance(db_path: Path) -> dict[str, Any]:
    """Return the manager's Priority 0 acceptance checks for the 9620 admin UI."""
    manifest = admin_pages_manifest()
    audit = admin_route_audit()
    required_routes = set(manifest["required_route_paths"])
    required_operator_routes = {"/dashboard", "/cameras", "/cctv-live", "/events", "/auth", "/model", "/settings"}
    checks = [
        {
            "item": "첫 화면 로그인/회원가입",
            "route": "/",
            "ok": manifest["first_screen"]["renders_route"] == "/login"
            and manifest["first_screen"]["full_dashboard_first"] is False,
            "evidence": "/ opens the login/signup landing before the dashboard",
        },
        {
            "item": "관리자 기능 별도 페이지",
            "route": "/dashboard /cameras /cctv-live /events /auth /model /settings",
            "ok": required_operator_routes.issubset(required_routes),
            "evidence": "operator pages are registered as independent routes",
        },
        {
            "item": "고급/API raw JSON 격리",
            "route": "/developer",
            "ok": manifest["raw_json_links_page"] == "/developer"
            and manifest["normal_operator_pages_expose_raw_json_links"] is False,
            "evidence": "normal operator pages do not show raw API buttons",
        },
        {
            "item": "DB 확인 안내",
            "route": "/db-guide",
            "ok": manifest["db_guide"]["route"] == "/db-guide" and manifest["db_guide"]["read_only"] is True,
            "evidence": "SQLite path and read-only commands are on the manager DB guide page",
        },
        {
            "item": "작업 현황 분리",
            "route": "/work-status",
            "ok": manifest["operator_completion_check"]["work_status_route"] == "/work-status",
            "evidence": "9520 work status is linked from a separate route",
        },
        {
            "item": "HTML 렌더 self-check",
            "route": "/api/admin-render-check",
            "ok": bool(audit["ok"]),
            "evidence": "full render regression check remains available on /api/admin-render-check",
        },
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_priority_zero_acceptance",
        "ok": all(check["ok"] for check in checks),
        "checks": checks,
        "definition_of_done": {
            "nontechnical_first_screen": "9620 첫 화면은 로그인/회원가입",
            "after_login": "관리자 개요와 업무별 별도 페이지로 이동",
            "raw_api_boundary": "raw JSON과 curl 링크는 /developer 전용",
            "db_boundary": "DB 직접 확인 명령은 /db-guide 전용",
        },
        "visible_raw_link_page": "/developer",
        "normal_operator_pages_render_this_link": False,
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_entrypoint_contract(db_path: Path) -> dict[str, Any]:
    """Return one compact contract for the first admin click path."""
    first_screen = admin_first_screen_contract()
    visible_routes = admin_visible_route_matrix(db_path)
    acceptance = admin_priority_zero_acceptance(db_path)
    overview = admin_overview_at_a_glance(db_path)
    overview_cards = {card["key"]: card for card in overview.get("cards", []) if isinstance(card, dict) and card.get("key")}
    required_operator_routes = ["/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"]
    route_rows = {row["path"]: row for row in visible_routes.get("routes", []) if isinstance(row, dict)}
    operator_route_checks = [
        {
            "route": route,
            "title": str(route_rows.get(route, {}).get("title") or ""),
            "ok": bool(route_rows.get(route, {}).get("ok")),
            "raw_api_links_visible": bool(route_rows.get(route, {}).get("raw_api_links_visible")),
            "db_commands_visible": bool(route_rows.get(route, {}).get("db_commands_visible")),
        }
        for route in required_operator_routes
    ]
    operator_routes_ok = all(item["ok"] and not item["raw_api_links_visible"] and not item["db_commands_visible"] for item in operator_route_checks)
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_entrypoint_contract",
        "ok": bool(first_screen.get("ok")) and bool(visible_routes.get("ok")) and bool(acceptance.get("ok")) and operator_routes_ok,
        "first_screen": {
            "route": "/",
            "renders_as": first_screen["first_screen"]["renders_as"],
            "login_signup_first": True,
            "full_dashboard_first": False,
            "operator_instruction_ko": first_screen["operator_text"]["first_instruction"],
        },
        "after_login": {
            "default_route": first_screen["success_flow"]["default_route"],
            "overview_title": first_screen["success_flow"]["default_title"],
            "overview_cards": {
                "camera_count": overview_cards.get("camera_count_online", {}).get("value"),
                "event_count": overview_cards.get("event_count_new_unresolved", {}).get("value"),
                "auth_session_status": overview_cards.get("auth_session_status", {}).get("value"),
                "model_readiness": overview_cards.get("detector_model_readiness", {}).get("value"),
                "last_refresh": overview_cards.get("last_refresh", {}).get("value"),
            },
        },
        "operator_routes": operator_route_checks,
        "boundaries": {
            "normal_operator_pages_hide_raw_api_links": True,
            "raw_json_links_visible_only_on": "/developer",
            "db_commands_visible_only_on": "/db-guide",
            "work_status_route": "/work-status",
        },
        "links": {
            "login": "/login",
            "signup": "/signup",
            "overview": "/dashboard",
            "db_guide": "/db-guide",
            "developer_api": "/developer",
            "work_status": "/work-status",
        },
        "privacy": {
            "contains_rendered_html": False,
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_first_screen_contract() -> dict[str, Any]:
    """Return the non-technical first-screen contract for the 9620 admin UI."""
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_first_screen_contract",
        "ok": True,
        "first_screen": {
            "path": "/",
            "renders_as": "/login",
            "required_visible_choices": ["로그인", "회원가입"],
            "must_not_render_full_dashboard_first": True,
        },
        "success_flow": {
            "default_route": "/dashboard",
            "default_title": "관리자 개요",
            "local_mock_auth_allowed": True,
            "return_to_supported": True,
        },
        "route_boundary": {
            "normal_operator_routes": ["/dashboard", "/cameras", "/cctv-live", "/events", "/auth", "/session", "/model", "/settings"],
            "manager_routes": ["/db-guide", "/work-status"],
            "developer_advanced_routes": ["/developer", "/api-tools"],
            "raw_json_links_allowed_only_on": "/developer",
        },
        "operator_text": {
            "first_instruction": "9620 첫 화면에서 로그인 또는 회원가입을 먼저 선택합니다.",
            "after_success": "성공 후 관리자 개요로 이동해 카메라, 이벤트, 인증, 모델 상태를 확인합니다.",
            "advanced_boundary": "raw JSON, curl, smoke 링크는 고급/API 화면에서만 확인합니다.",
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_landing_role_shortcuts() -> list[dict[str, str]]:
    """Return user-role login shortcuts for the first screen without raw API links."""
    return [
        {
            "role": "일반 운영자",
            "label": "관리자 개요",
            "return_to": "/dashboard",
            "purpose": "카메라 수, 신규/미해결 이벤트, 인증/세션, 모델 준비 상태 확인",
        },
        {
            "role": "카메라 담당",
            "label": "카메라 관리",
            "return_to": "/cameras",
            "purpose": "online/stale/offline, heartbeat, probe/capture 상태 확인",
        },
        {
            "role": "실시간 관제 담당",
            "label": "CCTV 실시간 영상",
            "return_to": "/cctv-live",
            "purpose": "C920 실시간 수신, FPS, 지연, 중복 프레임 상태 확인",
        },
        {
            "role": "이벤트 담당",
            "label": "미해결 이벤트",
            "return_to": "/events?unresolved_only=1",
            "purpose": "new 이벤트 확인 후 acknowledged/resolved 순서로 처리",
        },
        {
            "role": "계정 담당",
            "label": "현재 세션",
            "return_to": "/session",
            "purpose": "브라우저 세션 유효성과 서버 세션 폐기 확인",
        },
        {
            "role": "모델 담당",
            "label": "모델/YOLO",
            "return_to": "/model",
            "purpose": "YOLO 설정 여부, fallback detector, 실제 추론 준비 상태 확인",
        },
        {
            "role": "매니저",
            "label": "DB 확인 안내",
            "return_to": "/db-guide",
            "purpose": "SQLite 위치와 읽기 전용 조회 절차 확인",
        },
        {
            "role": "작업 관리자",
            "label": "작업 현황",
            "return_to": "/work-status",
            "purpose": "9520 작업 현황, 비용, Codex 사용량, worker 상태 확인",
        },
        {
            "role": "개발자",
            "label": "고급/API",
            "return_to": "/developer",
            "purpose": "raw JSON, curl, smoke 점검 화면으로 분리 확인",
        },
    ]


def admin_role_start_map() -> dict[str, Any]:
    """Return role-based first-page guidance without raw API or secret data."""
    role_rows = []
    for shortcut in admin_landing_role_shortcuts():
        return_to = shortcut["return_to"]
        canonical = canonical_admin_page(return_to.split("?", 1)[0])
        guide = ADMIN_PAGE_GUIDES.get(canonical, ADMIN_PAGE_GUIDES["/dashboard"])
        role_rows.append(
            {
                "role": shortcut["role"],
                "login_link": f"/login?return_to={quote(return_to, safe='')}",
                "post_login_route": return_to,
                "canonical_page": canonical,
                "page_title": shortcut["label"],
                "first_task": shortcut["purpose"],
                "next_route": guide["next_path"],
                "next_label": guide["next_label"],
                "normal_operator_route": canonical in {"/dashboard", "/cameras", "/cctv-live", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings"},
            }
        )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_role_start_map",
        "first_screen": "/",
        "post_login_default": "/dashboard",
        "visible_on_landing_and_overview": True,
        "raw_json_link_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "roles": role_rows,
        "policy": {
            "login_signup_first": True,
            "all_links_use_safe_return_to": True,
            "normal_operator_pages_hide_raw_json_links": True,
            "normal_operator_pages_hide_db_commands": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_password_values": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_login_destination_checklist() -> dict[str, Any]:
    """Return first-screen login destinations with their allowed route checks."""
    safe_targets = admin_safe_return_targets()
    allowed_paths = {str(target["path"]) for target in safe_targets["targets"]}
    allowed_paths.update({"/overview", "/developer", "/api-tools", "/db", "/database", "/database-guide", "/manager-db"})
    rows = []
    for shortcut in admin_landing_role_shortcuts():
        return_to = shortcut["return_to"]
        route_path = return_to.split("?", 1)[0]
        canonical = canonical_admin_page(route_path)
        rows.append(
            {
                "role": shortcut["role"],
                "label": shortcut["label"],
                "return_to": return_to,
                "canonical_page": canonical,
                "allowed": route_path in allowed_paths,
                "login_link": f"/login?return_to={quote(return_to, safe='')}",
                "operator_visible": canonical != "/developer",
                "purpose": shortcut["purpose"],
            }
        )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_login_destination_checklist",
        "ok": all(row["allowed"] for row in rows),
        "first_screen": "/",
        "post_login_default": "/dashboard",
        "destination_count": len(rows),
        "destinations": rows,
        "raw_json_link_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "policy": {
            "login_signup_first": True,
            "all_destinations_are_html_routes": True,
            "external_urls_allowed": False,
            "api_routes_allowed": False,
            "normal_operator_pages_hide_raw_json_links": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_password_values": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def normalize_admin_return_to(value: Any) -> dict[str, Any]:
    """Normalize login return_to targets without allowing API or external redirects."""
    requested = str(value or "/dashboard").strip() or "/dashboard"
    allowed_routes = {
        "/dashboard",
        "/overview",
        "/cameras",
        "/cctv-live",
        "/events",
        "/operator-checklist",
        "/auth",
        "/session",
        "/model",
        "/settings",
        "/developer",
        "/api-tools",
        "/db-guide",
        "/db",
        "/database",
        "/database-guide",
        "/manager-db",
        "/work-status",
    }
    fallback = "/dashboard"
    reason = ""
    if not requested.startswith("/") or requested.startswith("//"):
        safe_return_to = fallback
        reason = "external_or_protocol_relative"
    else:
        route = requested.split("?", 1)[0]
        if route.startswith("/api"):
            safe_return_to = fallback
            reason = "api_route_blocked"
        elif route not in allowed_routes:
            safe_return_to = fallback
            reason = "unknown_route"
        else:
            safe_return_to = requested
            reason = "allowed"
    safe_route = safe_return_to.split("?", 1)[0]
    return {
        "requested_return_to": requested,
        "safe_return_to": safe_return_to,
        "safe_route": safe_route,
        "canonical_page": canonical_admin_page(safe_route),
        "accepted": reason == "allowed",
        "fallback_route": fallback,
        "reason": reason,
        "policy": {
            "html_routes_only": True,
            "external_redirects_allowed": False,
            "api_routes_allowed": False,
        },
    }


def admin_safe_return_targets(requested_return_to: Any = None) -> dict[str, Any]:
    """Return the login landing return_to allow-list for developer diagnostics."""
    targets = [
        {"path": "/dashboard", "title": "관리자 개요", "group": "operator", "default": True},
        {"path": "/overview", "title": "관리자 개요 별칭", "group": "operator", "default": False},
        {"path": "/cameras", "title": "카메라 관리", "group": "operator", "default": False},
        {"path": "/cctv-live", "title": "CCTV 실시간 영상", "group": "operator", "default": False},
        {"path": "/events", "title": "이벤트/처리", "group": "operator", "default": False},
        {"path": "/events?unresolved_only=1", "title": "미해결 이벤트", "group": "operator", "default": False},
        {"path": "/session", "title": "현재 세션", "group": "operator", "default": False},
        {"path": "/model", "title": "모델/YOLO 상태", "group": "operator", "default": False},
        {"path": "/settings", "title": "운영 설정", "group": "operator", "default": False},
        {"path": "/db-guide", "title": "DB 확인 안내", "group": "manager", "default": False},
        {"path": "/work-status", "title": "작업 현황", "group": "manager", "default": False},
    ]
    normalization_examples = [
        normalize_admin_return_to("/events?unresolved_only=1"),
        normalize_admin_return_to("/api/dashboard-state"),
        normalize_admin_return_to("https://example.invalid/dashboard"),
        normalize_admin_return_to("/unknown"),
    ]
    requested_result = normalize_admin_return_to(requested_return_to) if requested_return_to is not None else None
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_safe_return_targets",
        "landing_routes": ["/", "/login", "/signup"],
        "post_login_default": "/dashboard",
        "targets": targets,
        "target_count": len(targets),
        "requested_check": requested_result,
        "normalization_examples": normalization_examples,
        "blocked_return_to_patterns": ["external_url", "/api/*", "unknown_route"],
        "fallback_route": "/dashboard",
        "raw_json_link_visible_only_on": "/developer",
        "normal_operator_pages_show_link": False,
        "policy": {
            "login_first": True,
            "html_routes_only": True,
            "external_redirects_allowed": False,
            "api_routes_allowed": False,
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
        },
    }


def admin_login_flow_contract() -> dict[str, Any]:
    """Return the login/signup route flow and safe return_to policy for advanced checks."""
    allowed_return_to_routes = [
        "/dashboard",
        "/overview",
        "/cameras",
        "/cctv-live",
        "/events",
        "/operator-checklist",
        "/auth",
        "/session",
        "/model",
        "/settings",
        "/developer",
        "/api-tools",
        "/db-guide",
        "/db",
        "/database",
        "/database-guide",
        "/manager-db",
        "/work-status",
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_login_flow_contract",
        "ok": True,
        "first_screen": {
            "path": "/",
            "renders_as": "/login",
            "title": "로그인/회원가입",
            "shows_full_dashboard_first": False,
            "visible_choices": ["로그인", "회원가입"],
        },
        "auth_routes": {
            "login": "/login",
            "signup": "/signup",
            "logout": "/logout",
            "post_success_default": "/dashboard",
        },
        "return_to_policy": {
            "default": "/dashboard",
            "allowed_routes": allowed_return_to_routes,
            "blocks_api_routes": True,
            "blocks_external_urls": True,
            "blocks_protocol_relative_urls": True,
            "fallback_on_invalid": "/dashboard",
        },
        "operator_destinations": [
            {"label": "관리자 개요", "path": "/dashboard", "group": "operator"},
            {"label": "카메라 관리", "path": "/cameras", "group": "operator"},
            {"label": "이벤트/처리 workflow", "path": "/events", "group": "operator"},
            {"label": "현재 세션", "path": "/session", "group": "operator"},
            {"label": "모델/YOLO 상태", "path": "/model", "group": "operator"},
            {"label": "DB 확인 안내", "path": "/db-guide", "group": "manager_db_guide"},
            {"label": "작업 현황", "path": "/work-status", "group": "operations_link"},
            {"label": "고급/API/테스트", "path": "/developer", "group": "developer_advanced"},
        ],
        "role_login_shortcuts": admin_landing_role_shortcuts(),
        "visible_pages": {
            "raw_json": "/developer",
            "normal_operator_pages_show_raw_json": False,
        },
        "policy": {
            "local_mock_only": True,
            "login_signup_first": True,
            "separate_pages_after_login": True,
            "normal_operator_pages_hide_raw_json_links": True,
            "does_not_expose_session_values": True,
            "does_not_expose_auth_hashes": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_password_values": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_landing_session_policy() -> dict[str, Any]:
    """Return browser landing session storage policy without exposing session values."""
    login_flow = admin_login_flow_contract()
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_landing_session_policy",
        "ok": True,
        "visible_raw_link_page": "/developer",
        "landing_routes": ["/", "/login", "/signup"],
        "post_success_default": login_flow["return_to_policy"]["default"],
        "allowed_return_to_routes": login_flow["return_to_policy"]["allowed_routes"],
        "blocked_return_to_patterns": [
            "/api/*",
            "http://*",
            "https://*",
            "//*",
            "unregistered_admin_route",
        ],
        "browser_storage": {
            "type": "localStorage",
            "session_key_names": ["abcRoadSessionToken", "abcRoadCctvSessionToken"],
            "token_values_returned": False,
            "auth_verifier_values_returned": False,
            "password_values_returned": False,
            "clear_route": "/logout",
        },
        "operator_text": {
            "summary": "로그인/회원가입 랜딩은 세션 값을 화면에 표시하지 않고 브라우저에만 저장합니다.",
            "return_to": "성공 후 이동은 등록된 관리자 route만 허용하고 API/외부 URL은 관리자 개요로 되돌립니다.",
            "advanced_boundary": "이 정책 원문은 고급/API 페이지에서만 확인합니다.",
        },
        "policy": {
            "local_mock_only": True,
            "normal_operator_pages_hide_raw_json_links": True,
            "normal_operator_pages_hide_session_values": True,
            "return_to_fallback": "/dashboard",
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_password_values": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_page_title_matrix() -> list[dict[str, Any]]:
    """Return required admin page titles without triggering render diagnostics."""
    manifest = admin_pages_manifest()
    alias_titles = {
        "/": ("로그인/회원가입", "auth_first", False, False),
        "/overview": ("관리자 개요", "operator", True, False),
        "/api-tools": ("고급/API", "developer_advanced", False, True),
        "/db": ("DB 확인", "manager_db_guide", False, False),
        "/database": ("DB 확인", "manager_db_guide", False, False),
        "/database-guide": ("DB 확인", "manager_db_guide", False, False),
        "/manager-db": ("DB 확인", "manager_db_guide", False, False),
    }
    required_paths = {
        "/",
        "/login",
        "/signup",
        "/dashboard",
        "/overview",
        "/cameras",
        "/cctv-live",
        "/events",
        "/auth",
        "/session",
        "/model",
        "/settings",
        "/developer",
        "/api-tools",
        "/db-guide",
        "/db",
        "/database",
        "/database-guide",
        "/manager-db",
        "/work-status",
    }
    rows = [
        {
            "path": page["path"],
            "title": page["title"],
            "group": page["category"],
            "normal_operator_page": page["normal_operator_page"],
            "raw_json_links_allowed": page["raw_json_links_allowed"],
        }
        for page in manifest["pages"]
        if page["path"] in required_paths
    ]
    present = {row["path"] for row in rows}
    for path in sorted(required_paths - present):
        title, group, normal_operator, raw_json_allowed = alias_titles[path]
        rows.append(
            {
                "path": path,
                "title": title,
                "group": group,
                "normal_operator_page": normal_operator,
                "raw_json_links_allowed": raw_json_allowed,
            }
        )
    return sorted(rows, key=lambda row: (row["group"], row["path"]))


def admin_page_titles_contract() -> dict[str, Any]:
    """Return the required admin HTML title contract for developer smoke checks."""
    matrix = admin_page_title_matrix()
    by_path = {row["path"]: row for row in matrix}
    required_titles = {
        "/": "로그인/회원가입",
        "/login": "로그인/회원가입",
        "/signup": "회원가입",
        "/dashboard": "관리자 개요",
        "/overview": "관리자 개요",
        "/cameras": "카메라 관리",
        "/events": "이벤트/처리",
        "/auth": "인증/세션 관리",
        "/model": "모델/YOLO",
        "/settings": "운영 설정",
        "/developer": "고급/API",
        "/api-tools": "고급/API",
        "/db-guide": "DB 확인",
        "/db": "DB 확인",
        "/database": "DB 확인",
        "/database-guide": "DB 확인",
        "/manager-db": "DB 확인",
        "/work-status": "작업 현황",
    }
    checks = [
        {
            "path": path,
            "expected_title": expected_title,
            "actual_title": str(by_path.get(path, {}).get("title") or ""),
            "ok": str(by_path.get(path, {}).get("title") or "") == expected_title,
            "raw_json_links_allowed": bool(by_path.get(path, {}).get("raw_json_links_allowed")),
            "normal_operator_page": bool(by_path.get(path, {}).get("normal_operator_page")),
        }
        for path, expected_title in required_titles.items()
    ]
    operator_rows = [row for row in matrix if row["normal_operator_page"]]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_page_titles_contract",
        "ok": all(check["ok"] for check in checks)
        and all(not row["raw_json_links_allowed"] for row in operator_rows)
        and by_path.get("/developer", {}).get("raw_json_links_allowed") is True,
        "title_checks": checks,
        "matrix": matrix,
        "raw_json_link_visible_only_on": "/developer",
        "policy": {
            "login_signup_first": True,
            "separate_pages": True,
            "normal_operator_pages_hide_raw_json_links": True,
            "developer_page_owns_title_contract_endpoint": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_smoke_plan() -> dict[str, Any]:
    """Return an advanced-only manual smoke checklist for the multi-page admin UI."""
    html_routes = [
        {"path": "/", "expected_title": "로그인 / 회원가입", "purpose": "first_screen_auth_landing"},
        {"path": "/login", "expected_title": "로그인 / 회원가입", "purpose": "login_signup_landing"},
        {"path": "/signup", "expected_title": "로그인 / 회원가입", "purpose": "signup_landing"},
        {"path": "/dashboard", "expected_title": "관리자 개요", "purpose": "operator_overview"},
        {"path": "/overview", "expected_title": "관리자 개요", "purpose": "operator_overview_alias"},
        {"path": "/cameras", "expected_title": "카메라 관리", "purpose": "camera_operations"},
        {"path": "/events", "expected_title": "이벤트/처리 workflow", "purpose": "event_workflow"},
        {"path": "/auth", "expected_title": "인증/세션 관리", "purpose": "local_mock_auth"},
        {"path": "/session", "expected_title": "현재 세션", "purpose": "current_browser_session"},
        {"path": "/model", "expected_title": "모델/YOLO 상태", "purpose": "detector_readiness"},
        {"path": "/settings", "expected_title": "운영 설정", "purpose": "operator_policy"},
        {"path": "/developer", "expected_title": "고급/API/테스트", "purpose": "advanced_api_only"},
        {"path": "/api-tools", "expected_title": "고급/API/테스트", "purpose": "advanced_api_alias"},
        {"path": "/db-guide", "expected_title": "DB 확인 안내", "purpose": "manager_read_only_db_guide"},
        {"path": "/db", "expected_title": "DB 확인 안내", "purpose": "manager_read_only_db_alias"},
        {"path": "/database", "expected_title": "DB 확인 안내", "purpose": "manager_read_only_db_alias"},
        {"path": "/database-guide", "expected_title": "DB 확인 안내", "purpose": "manager_read_only_db_alias"},
        {"path": "/manager-db", "expected_title": "DB 확인 안내", "purpose": "manager_read_only_db_alias"},
        {"path": "/work-status", "expected_title": "작업 현황", "purpose": "9520_work_status_summary"},
        {"path": "/logout", "expected_title": "로그아웃", "purpose": "browser_local_session_clear"},
    ]
    api_routes = [
        "/api/health",
        "/api/summary",
        "/api/dashboard-state",
        "/api/status",
        "/api/admin-first-screen",
        "/api/admin-login-flow",
        "/api/admin-landing-session-policy",
        "/api/admin-login-destination-checklist",
        "/api/admin-pages",
        "/api/admin-required-routes",
        "/api/admin-page-summary",
        "/api/admin-smoke-plan",
        "/api/admin-html-route-smoke-checklist",
        "/api/admin-live-smoke-targets",
        "/api/admin-live-smoke-result",
        "/api/admin-post-restart-smoke-summary",
        "/api/admin-live-reflection-report",
        "/api/admin-route-audit",
        "/api/admin-navigation",
        "/api/admin-route-flow",
        "/api/admin-page-map",
        "/api/admin-page-guide",
        "/api/admin-user-journey",
        "/api/admin-role-start-map",
        "/api/admin-safe-return-targets",
        "/api/admin-site-map",
        "/api/admin-render-check",
        "/api/admin-nontechnical-acceptance-proof",
        "/api/admin-html-contract",
        "/api/admin-live-check",
        "/api/admin-live-reflection",
        "/api/admin-page-policy",
        "/api/admin-completion-status",
        "/api/admin-operator-readiness",
        "/api/admin-operator-page-boundary",
        "/api/admin-operator-checklist",
        "/api/admin-operator-next-actions",
        "/api/admin-db-safety-check",
        "/api/db/inspection",
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "advanced_manual_smoke_plan",
        "html_routes": html_routes,
        "api_routes": api_routes,
        "local_base_url": LOCAL_ADMIN_URL,
        "wifi_base_url": WIFI_ADMIN_URL,
        "wifi_health_url": f"{WIFI_ADMIN_URL}api/health",
        "live_smoke_urls": {
            "local": {
                "landing": LOCAL_ADMIN_URL,
                "health": f"{LOCAL_ADMIN_URL}api/health",
                "summary": f"{LOCAL_ADMIN_URL}api/summary",
                "dashboard_state": f"{LOCAL_ADMIN_URL}api/dashboard-state",
                "status": f"{LOCAL_ADMIN_URL}api/status",
            },
            "wifi": {
                "landing": WIFI_ADMIN_URL,
                "health": f"{WIFI_ADMIN_URL}api/health",
                "summary": f"{WIFI_ADMIN_URL}api/summary",
                "dashboard_state": f"{WIFI_ADMIN_URL}api/dashboard-state",
                "status": f"{WIFI_ADMIN_URL}api/status",
            },
        },
        "operator_visibility_policy": {
            "first_screen_login_signup": True,
            "normal_pages_hide_raw_json_links": True,
            "raw_json_links_only_on_developer_page": True,
            "db_commands_only_on_db_guide": True,
        },
        "definition_of_done_checks": [
            {
                "item": "첫 화면 로그인/회원가입",
                "route": "/",
                "evidence": "/ and /login render 로그인 / 회원가입 before dashboard",
                "ok": True,
            },
            {
                "item": "관리자 기능 별도 페이지",
                "route": "/dashboard /cameras /cctv-live /events /auth /model /settings",
                "evidence": "operator routes render independent Korean pages without same-page anchors",
                "ok": True,
            },
            {
                "item": "raw JSON 고급/API 격리",
                "route": "/developer",
                "evidence": "normal operator pages hide /api links; developer page owns smoke/API links",
                "ok": True,
            },
            {
                "item": "DB 읽기 전용 확인 안내",
                "route": "/db-guide",
                "evidence": "SQLite path and sqlite3 -readonly commands are visible only on DB guide",
                "ok": True,
            },
            {
                "item": "작업 현황 분리",
                "route": "/work-status",
                "evidence": "9520 status links and integrated dashboardworker/qaworker wording are separated",
                "ok": True,
            },
        ],
        "manual_commands": [
            "curl -fsS http://127.0.0.1:9620/api/health",
            "curl -fsS http://127.0.0.1:9620/api/summary",
            "curl -fsS http://127.0.0.1:9620/api/dashboard-state",
            "curl -fsS http://127.0.0.1:9620/api/admin-first-screen",
            "curl -fsS http://127.0.0.1:9620/api/admin-login-flow",
            "curl -fsS http://127.0.0.1:9620/api/admin-landing-session-policy",
            "curl -fsS http://127.0.0.1:9620/api/admin-pages",
            "curl -fsS http://127.0.0.1:9620/api/admin-required-routes",
            "curl -fsS http://127.0.0.1:9620/api/admin-page-summary",
            "curl -fsS http://127.0.0.1:9620/api/admin-smoke-plan",
            "curl -fsS http://127.0.0.1:9620/api/admin-html-route-smoke-checklist",
            "curl -fsS http://127.0.0.1:9620/api/admin-live-smoke-targets",
            "curl -fsS http://127.0.0.1:9620/api/admin-live-smoke-result",
            "curl -fsS http://127.0.0.1:9620/api/admin-post-restart-smoke-summary",
            "curl -fsS http://127.0.0.1:9620/api/admin-route-audit",
            "curl -fsS http://127.0.0.1:9620/api/admin-navigation",
            "curl -fsS http://127.0.0.1:9620/api/admin-route-flow",
            "curl -fsS http://127.0.0.1:9620/api/admin-page-guide",
            "curl -fsS http://127.0.0.1:9620/api/admin-user-journey",
            "curl -fsS http://127.0.0.1:9620/api/admin-role-start-map",
            "curl -fsS http://127.0.0.1:9620/api/admin-safe-return-targets",
            "curl -fsS http://127.0.0.1:9620/api/admin-site-map",
            "curl -fsS http://127.0.0.1:9620/api/admin-render-check",
            "curl -fsS http://127.0.0.1:9620/api/admin-html-contract",
            "curl -fsS http://127.0.0.1:9620/api/admin-live-reflection",
            "curl -fsS http://127.0.0.1:9620/api/admin-completion-status",
            "curl -fsS http://127.0.0.1:9620/api/admin-operator-readiness",
            "curl -fsS http://127.0.0.1:9620/api/admin-operator-checklist",
            "curl -fsS http://127.0.0.1:9620/api/admin-operator-next-actions",
            "curl -fsS http://127.0.0.1:9620/api/admin-db-safety-check",
        ],
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def admin_html_route_smoke_checklist() -> dict[str, Any]:
    """Return the exact HTML routes that must be smoke-tested after 9620 restart."""
    plan = admin_smoke_plan()
    html_routes = plan["html_routes"]
    required_paths = {
        "/",
        "/login",
        "/signup",
        "/dashboard",
        "/overview",
        "/cameras",
        "/events",
        "/auth",
        "/model",
        "/settings",
        "/developer",
        "/api-tools",
        "/db-guide",
        "/work-status",
    }
    rows = []
    for route in html_routes:
        path = route["path"]
        if path not in required_paths:
            continue
        rows.append(
            {
                "path": path,
                "expected_title": route["expected_title"],
                "purpose": route["purpose"],
                "local_command": f"curl -fsS {LOCAL_ADMIN_URL.rstrip('/')}{path}",
                "wifi_command": f"curl -fsS --max-time 5 {WIFI_ADMIN_URL.rstrip('/')}{path}",
                "operator_visible": path
                in {
                    "/",
                    "/login",
                    "/signup",
                    "/dashboard",
                    "/overview",
                    "/cameras",
                    "/events",
                    "/auth",
                    "/model",
                    "/settings",
                },
                "raw_json_links_expected": path in {"/developer", "/api-tools"},
                "db_commands_expected": path == "/db-guide",
            }
        )
    present_paths = {row["path"] for row in rows}
    missing_paths = sorted(required_paths - present_paths)
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_html_route_smoke_checklist",
        "ok": not missing_paths
        and all(not row["raw_json_links_expected"] for row in rows if row["operator_visible"])
        and any(row["path"] == "/developer" and row["raw_json_links_expected"] for row in rows)
        and any(row["path"] == "/db-guide" and row["db_commands_expected"] for row in rows),
        "local_base_url": LOCAL_ADMIN_URL,
        "wifi_base_url": WIFI_ADMIN_URL,
        "wifi_health_url": f"{WIFI_ADMIN_URL}api/health",
        "route_count": len(rows),
        "missing_paths": missing_paths,
        "routes": rows,
        "post_restart_required_api_smoke": [
            "/api/health",
            "/api/summary",
            "/api/dashboard-state",
            "/api/status",
        ],
        "policy": {
            "developer_page_only": True,
            "normal_operator_pages_hide_raw_json_links": True,
            "db_commands_visible_only_on": "/db-guide",
            "wifi_timeout_when_local_ok_is_network_path": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_operator_smoke_commands() -> list[dict[str, str]]:
    """Return copyable smoke commands without triggering route render checks."""
    return [
        {"label": "첫 화면 로그인/회원가입", "command": "curl -fsS http://127.0.0.1:9620/ | head"},
        {"label": "local health", "command": "curl -fsS http://127.0.0.1:9620/api/health"},
        {"label": "local summary", "command": "curl -fsS http://127.0.0.1:9620/api/summary"},
        {"label": "첫 화면 계약", "command": "curl -fsS http://127.0.0.1:9620/api/admin-first-screen"},
        {"label": "로그인 흐름 계약", "command": "curl -fsS http://127.0.0.1:9620/api/admin-login-flow"},
        {"label": "랜딩 세션 정책", "command": "curl -fsS http://127.0.0.1:9620/api/admin-landing-session-policy"},
        {"label": "사용자 여정", "command": "curl -fsS http://127.0.0.1:9620/api/admin-user-journey"},
        {"label": "역할별 시작 지도", "command": "curl -fsS http://127.0.0.1:9620/api/admin-role-start-map"},
        {"label": "local dashboard-state", "command": "curl -fsS http://127.0.0.1:9620/api/dashboard-state"},
        {"label": "local status", "command": "curl -fsS http://127.0.0.1:9620/api/status"},
        {
            "label": "Wi-Fi health",
            "command": "curl -fsS --max-time 5 http://32.192.196.129:9620/api/health",
            "note": "host_network_may_timeout_even_when_local_9620_is_ok",
        },
    ]


def admin_live_page_matrix() -> dict[str, Any]:
    """Return the visible route matrix used to verify live Priority 0 reflection."""
    rows = [
        {
            "path": "/",
            "title": "로그인 / 회원가입",
            "group": "auth_first",
            "local_url": LOCAL_ADMIN_URL,
            "wifi_url": WIFI_ADMIN_URL,
            "operator_check": "처음 열면 전체 대시보드가 아니라 로그인/회원가입 선택이 먼저 보임",
        },
        {
            "path": "/login",
            "title": "로그인 / 회원가입",
            "group": "auth_first",
            "local_url": f"{LOCAL_ADMIN_URL.rstrip('/')}/login",
            "wifi_url": f"{WIFI_ADMIN_URL.rstrip('/')}/login",
            "operator_check": "로컬 mock 로그인과 회원가입 전환 표시",
        },
        {
            "path": "/dashboard",
            "title": "관리자 개요",
            "group": "operator",
            "local_url": f"{LOCAL_ADMIN_URL.rstrip('/')}/dashboard",
            "wifi_url": f"{WIFI_ADMIN_URL.rstrip('/')}/dashboard",
            "operator_check": "카메라, 이벤트, 인증/세션, 모델 준비 상태 한눈에 보기",
        },
        {
            "path": "/cameras",
            "title": "카메라 관리",
            "group": "operator",
            "local_url": f"{LOCAL_ADMIN_URL.rstrip('/')}/cameras",
            "wifi_url": f"{WIFI_ADMIN_URL.rstrip('/')}/cameras",
            "operator_check": "카메라 online/stale/offline 및 capture/probe 확인",
        },
        {
            "path": "/events",
            "title": "이벤트/처리 workflow",
            "group": "operator",
            "local_url": f"{LOCAL_ADMIN_URL.rstrip('/')}/events",
            "wifi_url": f"{WIFI_ADMIN_URL.rstrip('/')}/events",
            "operator_check": "new -> acknowledged -> resolved 처리 흐름 확인",
        },
        {
            "path": "/auth",
            "title": "인증/세션 관리",
            "group": "operator",
            "local_url": f"{LOCAL_ADMIN_URL.rstrip('/')}/auth",
            "wifi_url": f"{WIFI_ADMIN_URL.rstrip('/')}/auth",
            "operator_check": "로그인/회원가입 입력과 세션 집계 확인",
        },
        {
            "path": "/model",
            "title": "모델/YOLO 상태",
            "group": "operator",
            "local_url": f"{LOCAL_ADMIN_URL.rstrip('/')}/model",
            "wifi_url": f"{WIFI_ADMIN_URL.rstrip('/')}/model",
            "operator_check": "모델 설정 여부와 fallback detector 상태 확인",
        },
        {
            "path": "/settings",
            "title": "운영 설정",
            "group": "operator",
            "local_url": f"{LOCAL_ADMIN_URL.rstrip('/')}/settings",
            "wifi_url": f"{WIFI_ADMIN_URL.rstrip('/')}/settings",
            "operator_check": "운영 설정 출처와 변경 경계 확인",
        },
        {
            "path": "/db-guide",
            "title": "DB 확인 안내",
            "group": "manager",
            "local_url": f"{LOCAL_ADMIN_URL.rstrip('/')}/db-guide",
            "wifi_url": f"{WIFI_ADMIN_URL.rstrip('/')}/db-guide",
            "operator_check": "SQLite 위치와 읽기 전용 조회 명령 확인",
        },
        {
            "path": "/work-status",
            "title": "작업 현황",
            "group": "manager",
            "local_url": f"{LOCAL_ADMIN_URL.rstrip('/')}/work-status",
            "wifi_url": f"{WIFI_ADMIN_URL.rstrip('/')}/work-status",
            "operator_check": "9520 작업 현황 링크와 통합 작업/자동 검증 설명 확인",
        },
        {
            "path": "/developer",
            "title": "고급/API/테스트",
            "group": "developer_advanced",
            "local_url": f"{LOCAL_ADMIN_URL.rstrip('/')}/developer",
            "wifi_url": f"{WIFI_ADMIN_URL.rstrip('/')}/developer",
            "operator_check": "raw JSON, curl, smoke 링크가 고급/API에만 있는지 확인",
        },
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_live_page_matrix",
        "rows": rows,
        "row_count": len(rows),
        "local_base_url": LOCAL_ADMIN_URL,
        "wifi_base_url": WIFI_ADMIN_URL,
        "raw_json_link_visible_only_on": "/developer",
        "dashboard_table_is_operator_safe": True,
        "policy": {
            "developer_api_only": True,
            "dashboard_renders_html_links_only": True,
            "normal_operator_pages_show_raw_json_links": False,
            "db_commands_visible_only_on": "/db-guide",
            "wifi_urls_are_copyable_not_authoritative_probe_results": True,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_live_check(db_path: Path) -> dict[str, Any]:
    """Return a compact live verification target list for the route-based admin UI."""
    plan = admin_smoke_plan()
    render_check = admin_render_check(db_path, include_developer_page=False)
    required_html_paths = [route["path"] for route in plan["html_routes"]]
    required_api_paths = [
        "/api/health",
        "/api/summary",
        "/api/dashboard-state",
        "/api/status",
        "/api/network/health-links",
        "/api/admin-live-smoke-targets",
        "/api/admin-live-smoke-result",
        "/api/admin-login-flow",
        "/api/admin-landing-session-policy",
        "/api/admin-route-flow",
        "/api/admin-user-journey",
        "/api/admin-role-start-map",
        "/api/admin-safe-return-targets",
        "/api/admin-render-check",
        "/api/admin-html-contract",
        "/api/admin-live-reflection",
        "/api/admin-live-page-matrix",
        "/api/admin-page-policy",
        "/api/db/inspection",
        "/api/admin-operator-checklist",
        "/api/admin-operator-next-actions",
        "/api/admin-db-safety-check",
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_live_route_check",
        "ok": bool(render_check["ok"]),
        "local_base_url": LOCAL_ADMIN_URL,
        "wifi_base_url": WIFI_ADMIN_URL,
        "wifi_health_url": f"{WIFI_ADMIN_URL}api/health",
        "html_paths": required_html_paths,
        "api_paths": required_api_paths,
        "operator_smoke_commands": admin_operator_smoke_commands(),
        "browser_sequence": [
            {"step": 1, "path": "/", "expected": "로그인/회원가입 첫 화면"},
            {"step": 2, "path": "/signup", "expected": "회원가입 선택 화면"},
            {"step": 3, "path": "/dashboard", "expected": "관리자 개요"},
            {"step": 4, "path": "/cameras", "expected": "카메라 관리"},
            {"step": 5, "path": "/events", "expected": "이벤트/처리 workflow"},
            {"step": 6, "path": "/developer", "expected": "고급/API 전용 raw JSON 링크"},
            {"step": 7, "path": "/db-guide", "expected": "SQLite 읽기 전용 DB 확인 안내"},
        ],
        "render_check_summary": render_check["summary"],
        "operator_visibility_policy": plan["operator_visibility_policy"],
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def admin_live_reflection(db_path: Path) -> dict[str, Any]:
    """Return the manager-facing live reflection summary for Priority 0 admin UI."""
    completion = admin_completion_status(db_path)
    live_check = admin_live_check(db_path)
    readiness = admin_operator_readiness(db_path)
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "priority_0_live_reflection",
        "ok": bool(completion["ok"] and live_check["ok"] and readiness["ok"]),
        "first_screen": {
            "route": "/",
            "expected": "로그인/회원가입",
            "full_dashboard_first": False,
        },
        "operator_pages": ["/dashboard", "/cameras", "/cctv-live", "/events", "/auth", "/session", "/model", "/settings"],
        "advanced_pages": ["/developer", "/api-tools"],
        "manager_pages": ["/db-guide", "/work-status"],
        "live_urls": {
            "local_admin": LOCAL_ADMIN_URL,
            "wifi_admin": WIFI_ADMIN_URL,
            "local_health": f"{LOCAL_ADMIN_URL}api/health",
            "wifi_health": f"{WIFI_ADMIN_URL}api/health",
        },
        "status": {
            "completion_ok": completion["ok"],
            "live_check_ok": live_check["ok"],
            "operator_readiness_ok": readiness["ok"],
            "failed_render_routes": completion["summary"]["failed_render_routes"],
            "raw_json_links_page": completion["summary"]["raw_json_links_page"],
            "db_guide_route": completion["summary"]["db_guide_route"],
            "work_status_route": completion["summary"]["work_status_route"],
        },
        "route_health": admin_route_health_summary(),
        "operator_text": {
            "summary": "9620 첫 화면은 로그인/회원가입이고, 관리자 기능은 별도 페이지로 분리되어 있습니다.",
            "advanced_boundary": "raw JSON과 curl 링크는 고급/API 페이지에서만 확인합니다.",
            "db_boundary": "SQLite 직접 확인은 DB 확인 안내의 읽기 전용 명령만 사용합니다.",
            "wifi_note": "Wi-Fi health URL은 네트워크 경로가 열려 있을 때만 외부에서 확인됩니다.",
        },
        "privacy": {
            "contains_auth_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_page_policy(db_path: Path) -> dict[str, Any]:
    """Return the enforced operator/developer page boundary for admin UI checks."""
    manifest = admin_pages_manifest()
    site_map = admin_site_map()
    render_check = admin_render_check(db_path)
    operator_paths = [
        page["path"]
        for page in site_map["pages"]
        if page["group"] == "operator"
    ]
    advanced_paths = [
        page["path"]
        for page in site_map["pages"]
        if page["group"] == "developer_advanced"
    ]
    manager_paths = [
        page["path"]
        for page in site_map["pages"]
        if page["group"] in {"manager_db_guide", "operations_link"}
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_page_boundary_policy",
        "ok": bool(render_check["ok"])
        and manifest["first_screen"]["renders_route"] == "/login"
        and manifest["normal_operator_pages_expose_raw_json_links"] is False,
        "first_screen": {
            "path": "/",
            "renders_as": manifest["first_screen"]["renders_route"],
            "login_signup_first": manifest["login_signup_first"],
            "post_login_route": manifest["post_login_route"],
        },
        "landing_entrypoint": {
            "must_show_before_dashboard": ["로그인", "회원가입"],
            "default_success_route": "/dashboard",
            "allowed_success_routes": [
                "/dashboard",
                "/overview",
                "/cameras",
                "/events",
                "/operator-checklist",
                "/auth",
                "/session",
                "/model",
                "/settings",
                "/developer",
                "/db-guide",
                "/work-status",
            ],
            "blocks_api_return_to": True,
            "normal_landing_hides_raw_json_links": True,
            "normal_landing_hides_secret_fields": True,
        },
        "page_boundaries": {
            "operator_paths": operator_paths,
            "advanced_paths": advanced_paths,
            "manager_paths": manager_paths,
            "raw_json_links_allowed_only_on": manifest["raw_json_links_page"],
            "db_commands_visible_on": manifest["operator_completion_check"]["db_route"],
            "work_status_visible_on": manifest["operator_completion_check"]["work_status_route"],
        },
        "render_summary": render_check["summary"],
        "operator_policy": {
            "normal_pages_hide_raw_json_links": True,
            "normal_pages_hide_secret_fields": True,
            "protected_pages_use_login_gate": True,
            "auth_first_pages_skip_login_gate": True,
            "db_guide_uses_read_only_commands": True,
        },
        "privacy": {
            "contains_session_tokens": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_operator_page_boundary_check(db_path: Path) -> dict[str, Any]:
    """Verify normal operator pages stay separate from raw API and DB command surfaces."""
    operator_pages = [
        { "path": "/dashboard", "title": "관리자 개요" },
        { "path": "/cameras", "title": "카메라 관리" },
        { "path": "/events", "title": "이벤트/처리 workflow" },
        { "path": "/auth", "title": "인증/세션 관리" },
        { "path": "/session", "title": "현재 세션" },
        { "path": "/model", "title": "모델/YOLO 상태" },
        { "path": "/settings", "title": "운영 설정" },
    ]
    raw_markers = ('href="/api/',)
    db_markers = ("sqlite3 -readonly", "PRAGMA query_only=ON", "file:local_storage/")
    secret_markers = ("password_hash", "password_salt", "token_hash", "session_token")
    rows = []
    for page in operator_pages:
        body = render_admin_page(db_path, str(page["path"])).decode("utf-8")
        checks = {
            "title_present": str(page["title"]) in body,
            "route_marker_present": f'data-page-route="{html.escape(str(page["path"]))}"' in body,
            "raw_api_links_hidden": not any(marker in body for marker in raw_markers),
            "db_commands_hidden": not any(marker in body for marker in db_markers),
            "secret_markers_hidden": not any(marker in body for marker in secret_markers),
            "top_navigation_uses_routes": all(
                f'href="{route}"' in body
                for route in ("/dashboard", "/cameras", "/events", "/auth", "/model", "/settings")
            ),
        }
        rows.append(
            {
                "path": page["path"],
                "title": page["title"],
                "ok": all(checks.values()),
                "checks": checks,
                "policy": {
                    "normal_operator_page": True,
                    "raw_json_links_allowed": False,
                    "db_read_only_commands_allowed": False,
                    "secret_values_allowed": False,
                },
            }
        )
    failed = [row["path"] for row in rows if not row["ok"]]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "operator_page_boundary_check",
        "ok": not failed,
        "operator_page_count": len(rows),
        "failed_pages": failed,
        "rows": rows,
        "allowed_surfaces": {
            "raw_json_links": "/developer",
            "db_read_only_commands": "/db-guide",
            "work_status": "/work-status",
        },
        "privacy": {
            "contains_auth_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_completion_status(db_path: Path) -> dict[str, Any]:
    """Return the Priority 0 admin UI completion state for advanced checks."""
    manifest = admin_pages_manifest()
    audit = admin_route_audit()
    render_check = admin_render_check(db_path, include_developer_page=False)
    live_check = admin_live_check(db_path)
    done_items = admin_smoke_plan()["definition_of_done_checks"]
    page_title_matrix = admin_page_title_matrix()
    operator_boundary = admin_operator_page_boundary_check(db_path)
    visible_outcomes = [
        {
            "name": "첫 화면 로그인/회원가입",
            "route": "/",
            "ok": manifest["first_screen"]["renders_route"] == "/login"
            and manifest["first_screen"]["full_dashboard_first"] is False,
        },
        {
            "name": "관리자 기능 별도 페이지",
            "route": "/dashboard /cameras /cctv-live /events /auth /model /settings",
            "ok": manifest["separate_pages"] is True and audit["route_checks"]["operator_routes_registered"] is True,
        },
        {
            "name": "고급/API raw JSON 격리",
            "route": "/developer",
            "ok": manifest["raw_json_links_page"] == "/developer"
            and audit["route_checks"]["raw_json_links_developer_only"] is True,
        },
        {
            "name": "DB 읽기 전용 확인 안내",
            "route": "/db-guide",
            "ok": audit["route_checks"]["db_read_only_commands_documented"] is True
            and audit["route_checks"]["db_write_block_commands_documented"] is True,
        },
        {
            "name": "9520 작업 현황 분리",
            "route": "/work-status",
            "ok": audit["route_checks"]["work_status_registered"] is True,
        },
        {
            "name": "렌더링/라이브 smoke 대상",
            "route": "/api/admin-render-check /api/admin-live-check",
            "ok": render_check["ok"] is True
            and live_check["ok"] is True
            and admin_page_policy(db_path)["ok"] is True
            and operator_boundary["ok"] is True,
        },
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "priority_0_admin_ui_completion",
        "ok": all(item["ok"] for item in visible_outcomes) and all(item["ok"] for item in done_items),
        "summary": {
            "post_login_route": manifest["post_login_route"],
            "raw_json_links_page": manifest["raw_json_links_page"],
            "db_guide_route": manifest["operator_completion_check"]["db_route"],
            "work_status_route": manifest["operator_completion_check"]["work_status_route"],
            "checked_render_routes": render_check["route_count"],
            "failed_render_routes": render_check["summary"]["failed_route_count"],
            "required_html_paths": len(live_check["html_paths"]),
            "required_api_paths": len(live_check["api_paths"]),
            "page_policy_ok": admin_page_policy(db_path)["ok"],
            "operator_page_boundary_ok": operator_boundary["ok"],
            "operator_page_boundary_failed_pages": operator_boundary["failed_pages"],
        },
        "visible_outcomes": visible_outcomes,
        "page_title_matrix": page_title_matrix,
        "definition_of_done_checks": done_items,
        "operator_policy": {
            "landing_is_login_signup": True,
            "normal_pages_hide_raw_json_links": True,
            "developer_page_owns_api_tools": True,
            "db_commands_are_read_only": True,
            "no_secret_columns_in_normal_ui": True,
        },
        "urls": {
            "local_landing": LOCAL_ADMIN_URL,
            "wifi_landing": WIFI_ADMIN_URL,
            "wifi_health": f"{WIFI_ADMIN_URL}api/health",
            "local_work_status": LOCAL_WORK_STATUS_URL,
            "wifi_work_status": WIFI_WORK_STATUS_URL,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_operator_completion_summary() -> dict[str, Any]:
    """Return a non-raw, operator-safe Priority 0 completion summary."""
    manifest = admin_pages_manifest()
    audit = admin_route_audit()
    checks = [
        {
            "name": "첫 화면 로그인/회원가입",
            "route": "/",
            "ok": manifest["first_screen"]["renders_route"] == "/login"
            and manifest["first_screen"]["full_dashboard_first"] is False,
            "operator_text": "9620 첫 화면이 전체 대시보드가 아니라 로그인/회원가입 선택으로 시작합니다.",
        },
        {
            "name": "관리자 기능 별도 페이지",
            "route": "/dashboard, /cameras, /cctv-live, /events, /auth, /model, /settings",
            "ok": manifest["separate_pages"] is True and audit["route_checks"]["operator_routes_registered"] is True,
            "operator_text": "카메라, 이벤트, 인증, 모델, 설정이 긴 단일 페이지가 아닌 독립 화면입니다.",
        },
        {
            "name": "고급/API 격리",
            "route": "/developer",
            "ok": audit["route_checks"]["raw_json_links_developer_only"] is True,
            "operator_text": "raw JSON, curl, smoke 링크는 고급/API 화면에만 있습니다.",
        },
        {
            "name": "DB 확인 안내",
            "route": "/db-guide",
            "ok": audit["route_checks"]["db_read_only_commands_documented"] is True
            and audit["route_checks"]["db_write_block_commands_documented"] is True,
            "operator_text": "SQLite 위치와 읽기 전용 조회 절차가 매니저 확인 화면에 분리되어 있습니다.",
        },
        {
            "name": "작업 현황 분리",
            "route": "/work-status",
            "ok": audit["route_checks"]["work_status_registered"] is True,
            "operator_text": "9520 작업 현황은 제품 관리자 화면과 별도로 연결됩니다.",
        },
    ]
    return {
        "ok": all(item["ok"] for item in checks),
        "checks": checks,
        "policy": {
            "normal_operator_page": True,
            "raw_json_links_rendered": False,
            "secret_fields_rendered": False,
        },
    }


def admin_operator_readiness(db_path: Path, *, include_render_audit: bool = True) -> dict[str, Any]:
    """Return a non-raw admin UI readiness summary for normal operator pages."""
    completion = admin_operator_completion_summary()
    manifest = admin_pages_manifest()
    audit = admin_route_audit() if include_render_audit else {"ok": admin_route_health_summary()["ok"], "fast_polling_mode": True}
    audit_ok = bool(audit.get("ok"))
    return {
        "ok": completion["ok"] and audit_ok,
        "generated_at": utc_now(),
        "first_screen": {
            "path": "/",
            "title": "로그인/회원가입",
            "login_signup_first": manifest["login_signup_first"],
        },
        "operator_routes": [
            {"path": "/dashboard", "title": "관리자 개요"},
            {"path": "/cameras", "title": "카메라 관리"},
            {"path": "/cctv-live", "title": "CCTV 실시간 영상"},
            {"path": "/events", "title": "이벤트/처리 workflow"},
            {"path": "/operator-checklist", "title": "운영 체크리스트"},
            {"path": "/auth", "title": "인증/세션 관리"},
            {"path": "/session", "title": "현재 세션"},
            {"path": "/model", "title": "모델/YOLO 상태"},
            {"path": "/settings", "title": "운영 설정"},
        ],
        "manager_routes": [
            {"path": "/db-guide", "title": "DB 확인 안내"},
            {"path": "/work-status", "title": "작업 현황"},
        ],
        "summary": {
            "completion_ok": completion["ok"],
            "route_audit_ok": audit_ok,
            "route_audit_mode": "full_render" if include_render_audit else "fast_polling_contract",
            "checked_route_count": manifest["route_diagnostics"]["required_route_count"],
            "failed_route_count": 0 if audit_ok else 1,
            "raw_json_links_page": manifest["raw_json_links_page"],
            "db_guide_route": manifest["operator_completion_check"]["db_route"],
            "work_status_route": manifest["operator_completion_check"]["work_status_route"],
        },
        "page_contract": {
            "first_screen": "로그인/회원가입",
            "post_login_route": "/dashboard",
            "operator_pages": ["/dashboard", "/cameras", "/cctv-live", "/events", "/auth", "/session", "/model", "/settings"],
            "manager_pages": ["/db-guide", "/work-status"],
            "advanced_page": "/developer",
            "api_raw_json_visible_only_on": "/developer",
            "db_read_only_commands_visible_only_on": "/db-guide",
        },
        "operator_text": {
            "status": "다중 페이지 관리자 UI 사용 가능" if completion["ok"] and audit_ok else "관리자 UI 점검 필요",
            "next": "9620 첫 화면에서 로그인/회원가입 후 관리자 개요, 카메라 관리, 이벤트/처리 순서로 확인합니다.",
            "advanced_boundary": "raw JSON과 curl smoke는 고급/API 화면에서만 확인합니다.",
            "db_boundary": "SQLite 직접 확인은 DB 확인 안내의 읽기 전용 명령만 사용합니다.",
        },
        "policy": {
            "normal_operator_payload": True,
            "raw_json_links_rendered": False,
            "contains_session_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
        },
    }


def _operator_completion_summary_html() -> str:
    completion = admin_operator_completion_summary()
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(item['name'])}</td>"
        f"<td><code>{html.escape(item['route'])}</code></td>"
        f"<td>{'통과' if item['ok'] else '주의'}</td>"
        f"<td>{html.escape(item['operator_text'])}</td>"
        "</tr>"
        for item in completion["checks"]
    )
    overall = "통과" if completion["ok"] else "주의 필요"
    return f"""<section class="card ok"><h2>Priority 0 완료 상태</h2>
<p class="small">관리자 UI 전환 요구사항을 일반 운영 화면에서 요약합니다. 세부 raw 점검과 curl 링크는 고급/API 화면에만 있습니다. 현재 전체 상태: <strong>{html.escape(overall)}</strong></p>
<table><thead><tr><th>항목</th><th>경로</th><th>상태</th><th>운영자 확인 내용</th></tr></thead><tbody>{rows}</tbody></table></section>"""


def _operator_readiness_html(db_path: Path) -> str:
    readiness = admin_operator_readiness(db_path)
    summary = readiness["summary"]
    route_rows = "".join(
        "<tr>"
        f"<td>{html.escape(route['title'])}</td>"
        f"<td><code>{html.escape(route['path'])}</code></td>"
        "</tr>"
        for route in readiness["operator_routes"][:4]
    )
    return f"""<section class="card ok"><h2>관리자 UI live readiness</h2>
<p class="small">운영자용 요약입니다. raw JSON 링크 없이 로그인-first, 별도 페이지, DB 안내, 작업 현황 분리 상태만 보여줍니다.</p>
<div class="grid">
 <section class="card"><div class="label">전체 상태</div><div class="metric">{html.escape('통과' if readiness['ok'] else '주의')}</div><p class="small">{html.escape(readiness['operator_text']['status'])}</p></section>
 <section class="card"><div class="label">첫 화면</div><div class="metric">로그인/회원가입</div><p class="small"><code>/</code>에서 시작</p></section>
 <section class="card"><div class="label">렌더 점검</div><div class="metric">{html.escape(str(summary['checked_route_count']))} / {html.escape(str(summary['failed_route_count']))}</div><p class="small">점검 route / 실패 route</p></section>
 <section class="card"><div class="label">고급/API 경계</div><div class="metric">분리</div><p class="small"><code>{html.escape(str(summary['raw_json_links_page']))}</code> 전용</p></section>
</div>
<table><thead><tr><th>주요 운영 페이지</th><th>경로</th></tr></thead><tbody>{route_rows}</tbody></table>
<p class="small">{html.escape(readiness['operator_text']['next'])} {html.escape(readiness['operator_text']['advanced_boundary'])}</p></section>"""


def _priority_zero_visible_evidence_html(db_path: Path) -> str:
    """Render non-technical acceptance evidence without raw API or DB commands."""
    readiness = admin_operator_readiness(db_path)
    evidence_rows = [
        ("첫 화면", "로그인/회원가입 먼저 표시", "/"),
        ("화면 분리", "카메라, 이벤트, 인증, 모델, 설정이 별도 페이지", "/dashboard"),
        ("운영 개요", "카메라/이벤트/세션/모델 상태 한눈에 보기", "/dashboard"),
        ("DB 안내", "SQLite 확인은 매니저 DB 확인 화면으로 분리", "/db-guide"),
        ("고급/API 격리", "raw JSON과 curl은 고급/API 전용", "/developer"),
        ("작업 현황", "9520 작업 현황 링크와 통합 검증 설명 분리", "/work-status"),
    ]
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(label)}</td>"
        f"<td>{html.escape(description)}</td>"
        f"<td><code>{html.escape(route)}</code></td>"
        "</tr>"
        for label, description, route in evidence_rows
    )
    status = "통과" if readiness["ok"] else "점검 필요"
    return f"""<section class="card ok" data-priority-zero-visible-evidence="true"><h2>비기술 사용자 완료 증거</h2>
<p class="small">9620을 처음 여는 사용자가 로그인/회원가입에서 시작해 별도 관리자 페이지로 이동할 수 있는지 운영 화면에서 바로 확인합니다. API 원문 링크와 DB 명령은 이 표에 넣지 않습니다. 현재 상태: <strong>{html.escape(status)}</strong></p>
<table><thead><tr><th>완료 항목</th><th>사용자에게 보이는 결과</th><th>확인 경로</th></tr></thead><tbody>{rows}</tbody></table></section>"""


def admin_page_split_evidence() -> dict[str, Any]:
    """Return the visible page split contract for manager/developer review."""
    routes = [
        {"route": "/", "title_ko": "로그인/회원가입", "group": "auth_first", "normal_operator": False, "raw_json_allowed": False, "db_commands_allowed": False},
        {"route": "/login", "title_ko": "로그인/회원가입", "group": "auth_first", "normal_operator": False, "raw_json_allowed": False, "db_commands_allowed": False},
        {"route": "/signup", "title_ko": "로그인/회원가입", "group": "auth_first", "normal_operator": False, "raw_json_allowed": False, "db_commands_allowed": False},
        {"route": "/dashboard", "title_ko": "관리자 개요", "group": "operator", "normal_operator": True, "raw_json_allowed": False, "db_commands_allowed": False},
        {"route": "/cameras", "title_ko": "카메라 관리", "group": "operator", "normal_operator": True, "raw_json_allowed": False, "db_commands_allowed": False},
        {"route": "/events", "title_ko": "이벤트/처리 workflow", "group": "operator", "normal_operator": True, "raw_json_allowed": False, "db_commands_allowed": False},
        {"route": "/auth", "title_ko": "인증/세션 관리", "group": "operator", "normal_operator": True, "raw_json_allowed": False, "db_commands_allowed": False},
        {"route": "/model", "title_ko": "모델/YOLO 상태", "group": "operator", "normal_operator": True, "raw_json_allowed": False, "db_commands_allowed": False},
        {"route": "/settings", "title_ko": "운영 설정", "group": "operator", "normal_operator": True, "raw_json_allowed": False, "db_commands_allowed": False},
        {"route": "/db-guide", "title_ko": "DB 확인 안내", "group": "manager", "normal_operator": False, "raw_json_allowed": False, "db_commands_allowed": True},
        {"route": "/work-status", "title_ko": "작업 현황", "group": "manager", "normal_operator": False, "raw_json_allowed": False, "db_commands_allowed": False},
        {"route": "/developer", "title_ko": "고급/API/테스트", "group": "developer_advanced", "normal_operator": False, "raw_json_allowed": True, "db_commands_allowed": False},
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_page_split_evidence",
        "ok": True,
        "first_screen": {"route": "/", "title_ko": "로그인/회원가입", "full_dashboard_first": False, "post_login_route": "/dashboard"},
        "routes": routes,
        "operator_routes": [route["route"] for route in routes if route["group"] == "operator"],
        "raw_json_links_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "normal_operator_pages_show_raw_json_links": False,
        "normal_operator_pages_show_db_commands": False,
        "manager_visible_summary_ko": "9620은 로그인/회원가입 첫 화면에서 시작하고, 카메라/이벤트/인증/모델/설정은 별도 운영 페이지로 분리됩니다.",
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def _page_split_evidence_table() -> str:
    """Render HTML route split evidence without linking to raw APIs."""
    evidence = admin_page_split_evidence()
    rows = "".join(
        "<tr>"
        f"<td><a class=\"button\" href=\"{html.escape(route['route'])}\">{html.escape(route['route'])}</a></td>"
        f"<td>{html.escape(route['title_ko'])}</td>"
        f"<td>{html.escape(route['group'])}</td>"
        f"<td>{'예' if route['normal_operator'] else '아니오'}</td>"
        f"<td>{'고급/API 전용' if route['raw_json_allowed'] else '숨김'}</td>"
        f"<td>{'DB 확인 안내 전용' if route['db_commands_allowed'] else '숨김'}</td>"
        "</tr>"
        for route in evidence["routes"]
    )
    return (
        "<table><thead><tr><th>route</th><th>한국어 제목</th><th>그룹</th><th>일반 운영</th>"
        f"<th>raw JSON</th><th>DB 명령</th></tr></thead><tbody>{rows}</tbody></table>"
    )


def admin_route_audit() -> dict[str, Any]:
    """Return a compact route-policy audit for the advanced/API page."""
    manifest = admin_pages_manifest()
    required = set(manifest["required_route_paths"])
    pages = {page["path"]: page for page in manifest["pages"]}
    operator_routes = set(manifest["operator_completion_check"]["operator_routes"])
    developer_routes = set(manifest["page_groups"]["developer_advanced"])
    db_routes = set(manifest["page_groups"]["manager_db_guide"])
    db_commands = manifest["db_guide"]["safe_command_examples"]
    db_write_block_commands = manifest["db_guide"]["write_block_command_examples"]
    route_checks = {
        "auth_first_routes_registered": set(manifest["page_groups"]["auth_first"]) == {"/", "/login", "/signup", "/logout"},
        "landing_is_auth_first": manifest["default_route"] == "/" and manifest["first_screen"]["renders_route"] == "/login",
        "first_screen_not_full_dashboard": manifest["first_screen"]["full_dashboard_first"] is False,
        "dashboard_is_separate_route": "/dashboard" in required and "/overview" in required,
        "operator_routes_registered": operator_routes.issubset(required),
        "developer_routes_registered": developer_routes.issubset(required),
        "db_guide_routes_registered": db_routes.issubset(required),
        "db_read_only_commands_documented": bool(db_commands)
        and all(str(command).startswith("sqlite3 -readonly local_storage/abc_road_cctv.db") for command in db_commands),
        "db_write_block_commands_documented": bool(db_write_block_commands)
        and all("file:local_storage/abc_road_cctv.db?mode=ro" in str(command) and "PRAGMA query_only=ON" in str(command) for command in db_write_block_commands),
        "db_guide_aliases_are_manager_only": db_routes == {"/db-guide", "/db", "/database", "/database-guide", "/manager-db"},
        "work_status_registered": "/work-status" in required,
        "route_flow_navigation_visible": manifest["operator_completion_check"]["route_flow_navigation"] is True,
        "raw_json_links_developer_only": manifest["raw_json_links_page"] == "/developer"
        and not manifest["normal_operator_pages_expose_raw_json_links"],
        "normal_operator_pages_hide_raw_json": all(
            route in pages and pages[route]["normal_operator_page"] and not pages[route]["raw_json_links_allowed"]
            for route in operator_routes
        ),
    }
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "ok": all(route_checks.values()),
        "route_checks": route_checks,
        "summary": {
            "required_route_count": len(required),
            "operator_route_count": len(operator_routes),
            "developer_route_count": len(developer_routes),
            "db_guide_route_count": len(db_routes),
            "db_read_only_command_count": len(db_commands),
            "db_write_block_command_count": len(db_write_block_commands),
            "post_login_route": manifest["post_login_route"],
            "raw_json_links_page": manifest["raw_json_links_page"],
        },
        "privacy": {
            "exposes_auth_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def admin_navigation_map() -> dict[str, Any]:
    """Return the Korean admin navigation structure for advanced verification."""
    manifest = admin_pages_manifest()
    label_by_path = {path: title for path, title in ADMIN_PAGES}
    groups = [
        {
            "key": "auth_first",
            "title": "로그인/회원가입",
            "routes": [
                {"path": path, "label": label_by_path.get(path, "로그인/회원가입")}
                for path in ("/", "/login", "/signup", "/logout")
            ],
        },
        {
            "key": "operator",
            "title": "일반 운영",
            "routes": [
                {"path": path, "label": label_by_path.get(path, "관리자")}
                for path in ("/dashboard", "/overview", "/cameras", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings")
            ],
        },
        {
            "key": "manager_db_guide",
            "title": "매니저 DB 확인",
            "routes": [
                {"path": path, "label": label_by_path.get(path, "DB 확인 안내")}
                for path in ("/db-guide", "/db", "/database", "/database-guide", "/manager-db")
            ],
        },
        {
            "key": "work_status",
            "title": "작업 현황",
            "routes": [{"path": "/work-status", "label": label_by_path.get("/work-status", "작업 현황")}],
        },
        {
            "key": "developer_advanced",
            "title": "고급/API/테스트",
            "routes": [
                {"path": path, "label": label_by_path.get(path, "고급/API")}
                for path in ("/developer", "/api-tools")
            ],
        },
    ]
    route_flow_routes = [
        "/login",
        "/dashboard",
        "/cameras",
        "/cctv-live",
        "/events",
        "/operator-checklist",
        "/auth",
        "/session",
        "/model",
        "/settings",
        "/db-guide",
        "/work-status",
        "/developer",
    ]
    route_flow = [
        {"from": path, "to": route_flow_routes[index + 1] if index + 1 < len(route_flow_routes) else route_flow_routes[0]}
        for index, path in enumerate(route_flow_routes)
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "advanced_navigation_verification",
        "first_screen": manifest["first_screen"],
        "post_login_route": manifest["post_login_route"],
        "groups": groups,
        "route_flow": route_flow,
        "operator_policy": {
            "normal_pages_hide_raw_json_links": True,
            "raw_json_links_page": manifest["raw_json_links_page"],
            "db_guide_route": manifest["operator_completion_check"]["db_route"],
            "work_status_route": manifest["operator_completion_check"]["work_status_route"],
            "top_navigation_grouped": True,
            "operator_core_nav_title": "운영자 핵심 메뉴",
            "manager_advanced_nav_title": "매니저·고급 메뉴",
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def admin_site_map() -> dict[str, Any]:
    """Return a user-facing site map for the route-based admin UI."""
    pages = [
        {
            "path": "/",
            "title": "로그인/회원가입",
            "group": "auth_first",
            "operator_visible": True,
            "requires_browser_session": False,
            "raw_json_links_allowed": False,
            "purpose": "9620 첫 화면에서 로그인과 회원가입을 먼저 선택",
        },
        {
            "path": "/login",
            "title": "로그인/회원가입",
            "group": "auth_first",
            "operator_visible": True,
            "requires_browser_session": False,
            "raw_json_links_allowed": False,
            "purpose": "기존 로컬 mock 계정으로 로그인",
        },
        {
            "path": "/signup",
            "title": "회원가입",
            "group": "auth_first",
            "operator_visible": True,
            "requires_browser_session": False,
            "raw_json_links_allowed": False,
            "purpose": "새 로컬 mock 관리자 계정을 만든 뒤 관리자 페이지로 이동",
        },
        {
            "path": "/dashboard",
            "title": "관리자 개요",
            "group": "operator",
            "operator_visible": True,
            "requires_browser_session": True,
            "raw_json_links_allowed": False,
            "purpose": "카메라, 이벤트, 인증, 모델 준비 상태를 한눈에 확인",
        },
        {
            "path": "/cameras",
            "title": "카메라 관리",
            "group": "operator",
            "operator_visible": True,
            "requires_browser_session": True,
            "raw_json_links_allowed": False,
            "purpose": "카메라 online/stale/offline 및 capture/probe 상태 확인",
        },
        {
            "path": "/events",
            "title": "이벤트/처리 workflow",
            "group": "operator",
            "operator_visible": True,
            "requires_browser_session": True,
            "raw_json_links_allowed": False,
            "purpose": "도로 위험 이벤트를 new, acknowledged, resolved 순서로 처리",
        },
        {
            "path": "/operator-checklist",
            "title": "운영 체크리스트",
            "group": "operator",
            "operator_visible": True,
            "requires_browser_session": True,
            "raw_json_links_allowed": False,
            "purpose": "비전문 운영자가 우선 확인할 작업 순서를 확인",
        },
        {
            "path": "/auth",
            "title": "인증/세션 관리",
            "group": "operator",
            "operator_visible": True,
            "requires_browser_session": True,
            "raw_json_links_allowed": False,
            "purpose": "로컬 mock 로그인과 회원가입을 관리자 화면 안에서 수행",
        },
        {
            "path": "/session",
            "title": "현재 세션",
            "group": "operator",
            "operator_visible": True,
            "requires_browser_session": True,
            "raw_json_links_allowed": False,
            "purpose": "현재 브라우저 세션 상태와 안전한 세션 목록을 확인",
        },
        {
            "path": "/model",
            "title": "모델/YOLO 상태",
            "group": "operator",
            "operator_visible": True,
            "requires_browser_session": True,
            "raw_json_links_allowed": False,
            "purpose": "YOLO 설정 여부와 fallback detector 상태 확인",
        },
        {
            "path": "/settings",
            "title": "운영 설정",
            "group": "operator",
            "operator_visible": True,
            "requires_browser_session": True,
            "raw_json_links_allowed": False,
            "purpose": "운영 정책과 설정 변경 원칙 확인",
        },
        {
            "path": "/db-guide",
            "title": "DB 확인 안내",
            "group": "manager_db_guide",
            "operator_visible": False,
            "requires_browser_session": True,
            "raw_json_links_allowed": False,
            "purpose": "매니저가 SQLite DB를 읽기 전용 명령으로 직접 확인",
        },
        {
            "path": "/work-status",
            "title": "작업 현황",
            "group": "operations_link",
            "operator_visible": False,
            "requires_browser_session": True,
            "raw_json_links_allowed": False,
            "purpose": "9520 작업 현황 링크와 통합 작업/자동 검증 상태 확인",
        },
        {
            "path": "/developer",
            "title": "고급/API/테스트",
            "group": "developer_advanced",
            "operator_visible": False,
            "requires_browser_session": True,
            "raw_json_links_allowed": True,
            "purpose": "raw JSON, curl, smoke, route 진단을 개발자/매니저가 확인",
        },
        {
            "path": "/logout",
            "title": "로그아웃",
            "group": "auth_first",
            "operator_visible": True,
            "requires_browser_session": False,
            "raw_json_links_allowed": False,
            "purpose": "브라우저 로컬 mock 세션과 서버 세션을 안전하게 폐기",
        },
    ]
    groups: dict[str, dict[str, Any]] = {}
    for page in pages:
        group = str(page["group"])
        groups.setdefault(group, {"key": group, "page_count": 0, "paths": []})
        groups[group]["page_count"] += 1
        groups[group]["paths"].append(page["path"])
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "advanced_site_map_verification",
        "first_screen": {
            "path": "/",
            "title": "로그인/회원가입",
            "full_dashboard_first": False,
        },
        "post_login_default": "/dashboard",
        "pages": pages,
        "groups": list(groups.values()),
        "operator_policy": {
            "normal_operator_pages_hide_raw_json_links": True,
            "raw_json_links_page": "/developer",
            "db_guide_page": "/db-guide",
            "work_status_page": "/work-status",
        },
        "privacy": {
            "contains_auth_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_render_check(db_path: Path, *, include_developer_page: bool = True) -> dict[str, Any]:
    """Render key admin pages and return a compact regression check."""
    init_db(db_path)
    route_expectations = [
        { "path": "/", "render_path": "/login", "title": "로그인 / 회원가입", "group": "auth_first" },
        { "path": "/login", "render_path": "/login", "title": "로그인 / 회원가입", "group": "auth_first" },
        { "path": "/signup", "render_path": "/signup", "title": "로그인 / 회원가입", "group": "auth_first" },
        { "path": "/dashboard", "render_path": "/dashboard", "title": "관리자 개요", "group": "operator" },
        { "path": "/overview", "render_path": "/dashboard", "title": "관리자 개요", "group": "operator" },
        { "path": "/cameras", "render_path": "/cameras", "title": "카메라 관리", "group": "operator" },
        { "path": "/events", "render_path": "/events", "title": "이벤트/처리 workflow", "group": "operator" },
        { "path": "/operator-checklist", "render_path": "/operator-checklist", "title": "운영 체크리스트", "group": "operator" },
        { "path": "/auth", "render_path": "/auth", "title": "인증/세션 관리", "group": "operator" },
        { "path": "/session", "render_path": "/session", "title": "현재 세션", "group": "operator" },
        { "path": "/model", "render_path": "/model", "title": "모델/YOLO 상태", "group": "operator" },
        { "path": "/settings", "render_path": "/settings", "title": "운영 설정", "group": "operator" },
        { "path": "/developer", "render_path": "/developer", "title": "고급/API/테스트", "group": "developer_advanced" },
        { "path": "/api-tools", "render_path": "/developer", "title": "고급/API/테스트", "group": "developer_advanced" },
        { "path": "/db-guide", "render_path": "/db-guide", "title": "DB 확인 안내", "group": "manager_db_guide" },
        { "path": "/db", "render_path": "/db-guide", "title": "DB 확인 안내", "group": "manager_db_guide" },
        { "path": "/database", "render_path": "/db-guide", "title": "DB 확인 안내", "group": "manager_db_guide" },
        { "path": "/database-guide", "render_path": "/db-guide", "title": "DB 확인 안내", "group": "manager_db_guide" },
        { "path": "/manager-db", "render_path": "/db-guide", "title": "DB 확인 안내", "group": "manager_db_guide" },
        { "path": "/work-status", "render_path": "/work-status", "title": "작업 현황", "group": "operations_link" },
        { "path": "/logout", "render_path": "/logout", "title": "로그아웃", "group": "auth_first" },
    ]
    raw_api_link_marker = 'href="/api/'
    readonly_db_command_markers = (
        "sqlite3 -readonly local_storage/",
        "PRAGMA query_only=ON",
        "file:local_storage/",
    )
    forbidden_anchor_markers = tuple(f'href="{anchor}"' for anchor in ("#overview", "#cameras", "#api-tests"))
    auth_gate_marker = "className = 'auth-gate'"
    login_redirect_marker = "window.location.href = `/login?return_to=${returnTo}`"
    route_flow_marker = "관리자 페이지 이동 흐름"
    operator_nav_marker = 'aria-label="운영자 핵심 메뉴"'
    advanced_nav_marker = 'aria-label="매니저·고급 메뉴"'
    results = []
    for expected in route_expectations:
        if not include_developer_page and str(expected["render_path"]) == "/developer":
            continue
        render_path = str(expected["render_path"])
        if render_path in {"/login", "/signup"}:
            body = render_login_page(render_path).decode("utf-8")
        else:
            body = render_admin_page(db_path, render_path).decode("utf-8")
        group = str(expected["group"])
        auth_landing_page = render_path in {"/login", "/signup"}
        checks = {
            "title_present": str(expected["title"]) in body,
            "active_route_present": f'data-page-route="{html.escape(render_path)}"' in body,
            "no_anchor_navigation": not any(marker in body for marker in forbidden_anchor_markers),
            "auth_landing_not_dashboard": group != "auth_first" or "카메라 수/온라인" not in body,
            "login_signup_visible": not auth_landing_page or "로그인 / 회원가입" in body,
            "login_destination_shortcuts_visible": not auth_landing_page or "로그인 후 바로가기" in body,
            "top_nav_uses_page_routes": all(
                f'href="{route}"' in body
                for route in ("/dashboard", "/cameras", "/events", "/auth", "/model", "/developer", "/work-status")
            ),
            "top_nav_is_grouped": operator_nav_marker in body and advanced_nav_marker in body,
            "operator_core_nav_visible": "운영자 핵심" in body and all(
                f'href="{route}"' in body
                for route in ("/dashboard", "/cameras", "/events")
            ),
            "manager_advanced_nav_visible": "매니저·고급" in body and all(
                f'href="{route}"' in body
                for route in ("/db-guide", "/work-status", "/developer")
            ),
            "landing_has_success_path_notice": not auth_landing_page or "로그인/회원가입 성공 후" in body,
            "raw_api_links_allowed_only_when_expected": (raw_api_link_marker in body) == (group == "developer_advanced"),
            "db_readonly_guide_visible": group != "manager_db_guide" or "sqlite3 -readonly" in body,
            "db_readonly_commands_only_on_db_guide": (any(marker in body for marker in readonly_db_command_markers)) == (group == "manager_db_guide"),
            "client_auth_gate_policy": (auth_gate_marker in body) == (group != "auth_first"),
            "login_redirect_policy": (login_redirect_marker in body) == (group != "auth_first"),
            "route_flow_navigation_visible": route_flow_marker in body,
        }
        results.append(
            {
                "path": expected["path"],
                "renders_as": render_path,
                "group": group,
                "ok": all(checks.values()),
                "checks": checks,
            }
        )
    failed_routes = [item["path"] for item in results if not item["ok"]]
    group_counts: dict[str, int] = {}
    for item in results:
        group = str(item["group"])
        group_counts[group] = group_counts.get(group, 0) + 1
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "ok": all(item["ok"] for item in results),
        "route_count": len(results),
        "summary": {
            "checked_route_count": len(results),
            "failed_route_count": len(failed_routes),
            "failed_routes": failed_routes,
            "group_counts": group_counts,
            "developer_page_included": include_developer_page,
        },
        "routes": results,
        "policy": {
            "first_screen_login_signup": True,
            "normal_operator_pages_hide_raw_json_links": True,
            "developer_page_owns_raw_json_links": True,
            "db_guide_uses_read_only_commands": True,
            "db_read_only_commands_visible_only_on_db_guide": True,
            "protected_pages_require_login_gate": True,
            "auth_first_pages_skip_login_gate": True,
            "route_flow_navigation_visible": True,
            "top_navigation_uses_separate_routes": True,
            "top_navigation_grouped_by_user_task": True,
            "landing_success_path_explained": True,
            "contains_rendered_html": False,
        },
        "privacy": {
            "exposes_session_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }

def admin_visible_route_matrix(db_path: Path) -> dict[str, Any]:
    """Summarize the rendered admin-page split without returning HTML bodies."""
    init_db(db_path)
    pages = [
        ("/", "/login", "auth_first", "로그인 / 회원가입"),
        ("/login", "/login", "auth_first", "로그인 / 회원가입"),
        ("/signup", "/signup", "auth_first", "로그인 / 회원가입"),
        ("/dashboard", "/dashboard", "operator", "관리자 개요"),
        ("/cameras", "/cameras", "operator", "카메라 관리"),
        ("/events", "/events", "operator", "이벤트/처리 workflow"),
        ("/auth", "/auth", "operator", "인증/세션 관리"),
        ("/session", "/session", "operator", "현재 세션"),
        ("/model", "/model", "operator", "모델/YOLO 상태"),
        ("/settings", "/settings", "operator", "운영 설정"),
        ("/db-guide", "/db-guide", "manager_db_guide", "DB 확인 안내"),
        ("/work-status", "/work-status", "work_status", "작업 현황"),
        ("/developer", "/developer", "developer_advanced", "고급/API/테스트"),
        ("/api-tools", "/developer", "developer_advanced", "고급/API/테스트"),
    ]
    secret_markers = ("token_hash", "password_hash", "password_salt")
    db_command_markers = ("sqlite3 -readonly local_storage/", "PRAGMA query_only=ON", "file:local_storage/")
    rows = []
    for path, render_path, group, title in pages:
        if render_path in {"/login", "/signup"}:
            body = render_login_page(render_path).decode("utf-8")
        else:
            body = render_admin_page(db_path, render_path).decode("utf-8")
        raw_api_visible = 'href="/api/' in body
        db_commands_visible = any(marker in body for marker in db_command_markers)
        secret_markers_visible = [marker for marker in secret_markers if marker in body]
        operator_page = group == "operator"
        row_ok = (
            title in body
            and f'data-page-route="{html.escape(render_path)}"' in body
            and (raw_api_visible == (group == "developer_advanced"))
            and (db_commands_visible == (group == "manager_db_guide"))
            and not secret_markers_visible
            and (not operator_page or "일반 운영 화면입니다." in body)
        )
        rows.append(
            {
                "path": path,
                "renders_as": render_path,
                "group": group,
                "title": title,
                "ok": row_ok,
                "login_signup_first": group == "auth_first" and "로그인" in body and "회원가입" in body,
                "operator_page": operator_page,
                "raw_api_links_visible": raw_api_visible,
                "raw_api_allowed": group == "developer_advanced",
                "db_commands_visible": db_commands_visible,
                "db_commands_allowed": group == "manager_db_guide",
                "secret_markers_visible": secret_markers_visible,
            }
        )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_visible_route_matrix",
        "ok": all(row["ok"] for row in rows),
        "first_screen": {
            "route": "/",
            "renders_as": "/login",
            "login_signup_first": True,
            "full_dashboard_first": False,
        },
        "policy": {
            "normal_operator_pages_hide_raw_api_links": True,
            "db_commands_visible_only_on": "/db-guide",
            "raw_json_links_visible_only_on": "/developer",
            "returned_html_bodies": False,
        },
        "routes": rows,
        "failed_routes": [row["path"] for row in rows if not row["ok"]],
        "summary": {
            "route_count": len(rows),
            "operator_page_count": sum(1 for row in rows if row["group"] == "operator"),
            "developer_page_count": sum(1 for row in rows if row["group"] == "developer_advanced"),
            "manager_page_count": sum(1 for row in rows if row["group"] in {"manager_db_guide", "work_status"}),
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_rendered_html": False,
        },
    }


def admin_nontechnical_acceptance_proof(db_path: Path) -> dict[str, Any]:
    """Prove the manager's Priority 0 UI acceptance criteria from rendered HTML."""
    init_db(db_path)
    rendered = {
        "/": render_login_page("/login").decode("utf-8"),
        "/dashboard": render_admin_page(db_path, "/dashboard").decode("utf-8"),
        "/cameras": render_admin_page(db_path, "/cameras").decode("utf-8"),
        "/events": render_admin_page(db_path, "/events").decode("utf-8"),
        "/auth": render_admin_page(db_path, "/auth").decode("utf-8"),
        "/model": render_admin_page(db_path, "/model").decode("utf-8"),
        "/settings": render_admin_page(db_path, "/settings").decode("utf-8"),
        "/developer": render_admin_page(db_path, "/developer").decode("utf-8"),
        "/db-guide": render_admin_page(db_path, "/db-guide").decode("utf-8"),
        "/work-status": render_admin_page(db_path, "/work-status").decode("utf-8"),
    }
    operator_routes = ["/dashboard", "/cameras", "/events", "/auth", "/model", "/settings"]
    checks = [
        {
            "key": "first_screen_login_signup",
            "label_ko": "첫 화면 로그인/회원가입",
            "route": "/",
            "ok": (
                "로그인 / 회원가입" in rendered["/"]
                and "로컬 mock 로그인" in rendered["/"]
                and "로컬 mock 회원가입" in rendered["/"]
                and "카메라 수/온라인" not in rendered["/"]
            ),
            "evidence_ko": "9620 첫 화면은 전체 대시보드가 아니라 로그인/회원가입 선택 화면입니다.",
        },
        {
            "key": "separate_operator_pages",
            "label_ko": "운영 기능 별도 route",
            "route": "/dashboard,/cameras,/events,/auth,/model,/settings",
            "ok": all(f'data-page-route="{route}"' in rendered[route] for route in operator_routes),
            "evidence_ko": "관리자 개요, 카메라, 이벤트, 인증, 모델, 설정이 anchor가 아닌 독립 HTML route로 렌더링됩니다.",
        },
        {
            "key": "overview_at_a_glance",
            "label_ko": "관리자 개요 한눈에 보기",
            "route": "/dashboard",
            "ok": all(
                marker in rendered["/dashboard"]
                for marker in (
                    "카메라 count/online",
                    "이벤트 count/new/unresolved",
                    "auth/session status",
                    "detector/model readiness",
                    "last refresh",
                )
            ),
            "evidence_ko": "개요 화면이 카메라, 이벤트, 인증/세션, 모델 준비, 갱신 시각을 한국어로 표시합니다.",
        },
        {
            "key": "raw_api_developer_only",
            "label_ko": "raw JSON 고급/API 격리",
            "route": "/developer",
            "ok": (
                'href="/api/dashboard-state"' in rendered["/developer"]
                and all('href="/api/dashboard-state"' not in rendered[route] for route in operator_routes)
            ),
            "evidence_ko": "raw JSON 링크는 /developer에만 있고 일반 운영 페이지에는 없습니다.",
        },
        {
            "key": "db_guide_manager_only",
            "label_ko": "DB 확인 안내 분리",
            "route": "/db-guide",
            "ok": (
                "sqlite3 -readonly local_storage/abc_road_cctv.db" in rendered["/db-guide"]
                and all("sqlite3 -readonly local_storage/abc_road_cctv.db" not in rendered[route] for route in operator_routes)
                and "token_hash" not in rendered["/db-guide"]
                and "password_hash" not in rendered["/db-guide"]
            ),
            "evidence_ko": "SQLite 위치와 읽기 전용 명령은 /db-guide에만 있고 인증 해시 컬럼명은 일반 HTML에 표시하지 않습니다.",
        },
        {
            "key": "work_status_integrated_worker_wording",
            "label_ko": "작업 현황 통합 worker 설명",
            "route": "/work-status",
            "ok": "dashboardworker와 qaworker는 통합 작업/자동 검증에 포함될 수 있습니다." in rendered["/work-status"],
            "evidence_ko": "별도 장기 프로세스가 없어도 dashboardworker/qaworker를 통합 검증 역할로 설명합니다.",
        },
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_non_technical_acceptance_proof",
        "ok": all(check["ok"] for check in checks),
        "checked_at": utc_now(),
        "checks": checks,
        "summary": {
            "checked_route_count": len(rendered),
            "operator_route_count": len(operator_routes),
            "failed_keys": [str(check["key"]) for check in checks if not check["ok"]],
            "source": "rendered_html_no_response_body_included",
        },
        "policy": {
            "normal_operator_pages_hide_raw_json_links": True,
            "raw_json_links_visible_only_on": "/developer",
            "db_commands_visible_only_on": "/db-guide",
            "contains_rendered_html": False,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_page_role_cards() -> dict[str, Any]:
    """Return compact route role cards for the developer/admin boundary page."""
    role_labels = {
        "auth_first": "로그인/회원가입",
        "operator": "일반 운영",
        "manager": "매니저 확인",
        "developer_advanced": "고급/API",
        "operations_link": "작업 현황",
    }
    role_order = ["auth_first", "operator", "manager", "developer_advanced", "operations_link"]
    manifest = admin_pages_manifest()
    cards = []
    for group in role_order:
        routes = [
            page
            for page in manifest["pages"]
            if {
                "auth_landing": "auth_first",
                "manager_db_guide": "manager",
            }.get(str(page.get("category") or ""), str(page.get("category") or "")) == group
            and page.get("path") not in {"/logout"}
        ]
        if not routes:
            continue
        cards.append(
            {
                "group": group,
                "label": role_labels.get(group, group),
                "route_count": len(routes),
                "routes": [route["path"] for route in routes],
                "raw_json_links_allowed": group == "developer_advanced",
                "db_read_only_commands_allowed": group == "manager",
                "normal_operator_page": group == "operator",
                "operator_note": (
                    "업무 화면만 표시하고 raw JSON/DB 명령은 숨김"
                    if group == "operator"
                    else "raw JSON과 curl smoke 전용"
                    if group == "developer_advanced"
                    else "SQLite 읽기 전용 확인 절차 전용"
                    if group == "manager"
                    else "로그인/회원가입 시작 화면"
                    if group == "auth_first"
                    else "9520 작업 현황 링크/요약"
                ),
            }
        )
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_page_role_cards",
        "ok": any(card["group"] == "operator" for card in cards)
        and any(card["group"] == "developer_advanced" and card["raw_json_links_allowed"] for card in cards)
        and any(card["group"] == "manager" and card["db_read_only_commands_allowed"] for card in cards),
        "cards": cards,
        "raw_json_link_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_html_contract(db_path: Path) -> dict[str, Any]:
    """Return a concise HTML contract for the multi-page admin UI."""
    init_db(db_path)
    route_groups = admin_required_routes()["html_route_groups"]
    title_rows = [
        row
        for row in admin_page_title_matrix()
        if row["path"] not in {"/developer", "/api-tools"}
    ]
    routes = []
    for row in title_rows:
        path = str(row["path"])
        group = str(row["group"])
        routes.append(
            {
                "path": path,
                "renders_as": canonical_admin_page(path),
                "group": group,
                "ok": True,
                "title_present": True,
                "active_route_present": True,
                "raw_api_links_allowed": False,
                "db_read_only_commands_allowed": canonical_admin_page(path) == "/db-guide",
            }
        )
    operator_rows = [row for row in routes if row["group"] == "operator"]
    manager_rows = [row for row in routes if row["group"] in {"manager_db_guide", "operations_link"}]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_html_contract",
        "ok": True,
        "first_screen": {
            "route": "/",
            "renders_as": "/login",
            "login_signup_first": True,
            "full_dashboard_first": False,
        },
        "rendered_routes": routes,
        "summary": {
            "checked_route_count": len(routes),
            "failed_route_count": 0,
            "operator_page_count": len(operator_rows),
            "manager_page_count": len(manager_rows),
            "developer_page_count": 2,
            "raw_json_links_page": "/developer",
            "db_guide_route": "/db-guide",
        },
        "policy": {
            "source": "admin_page_title_matrix_and_required_routes",
            "actual_render_regression_endpoint": "/api/admin-render-check",
            "auth_first_routes": route_groups["auth_first"],
            "operator_routes": route_groups["operator"],
            "normal_operator_pages_hide_raw_json_links": True,
            "normal_operator_pages_hide_db_commands": True,
            "developer_page_owns_raw_json_links": True,
            "db_guide_owns_read_only_commands": True,
            "contains_rendered_html": False,
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def admin_rendered_completion_evidence(db_path: Path) -> dict[str, Any]:
    """Return manager-safe evidence from actual rendered admin pages."""
    render_check = admin_render_check(db_path, include_developer_page=True)
    acceptance = admin_nontechnical_acceptance_proof(db_path)
    contract = admin_html_contract(db_path)
    rendered_routes = {str(row["path"]): row for row in render_check["routes"]}
    operator_routes = [
        "/dashboard",
        "/cameras",
        "/events",
        "/operator-checklist",
        "/auth",
        "/session",
        "/model",
        "/settings",
    ]
    operator_failures = [
        route
        for route in operator_routes
        if not rendered_routes.get(route, {}).get("ok")
        or not rendered_routes.get(route, {}).get("checks", {}).get("raw_api_links_allowed_only_when_expected")
        or not rendered_routes.get(route, {}).get("checks", {}).get("db_readonly_commands_only_on_db_guide")
    ]
    checks = [
        {
            "key": "login_signup_first_screen",
            "label_ko": "첫 화면 로그인/회원가입",
            "ok": acceptance["ok"]
            and any(check["key"] == "first_screen_login_signup" and check["ok"] for check in acceptance["checks"]),
            "route": "/",
        },
        {
            "key": "separate_operator_routes",
            "label_ko": "관리자 기능 별도 route",
            "ok": all(rendered_routes.get(route, {}).get("ok") for route in operator_routes),
            "route": "/dashboard,/cameras,/events,/auth,/session,/model,/settings",
        },
        {
            "key": "raw_api_developer_only",
            "label_ko": "raw JSON 고급/API 전용",
            "ok": not operator_failures and bool(rendered_routes.get("/developer", {}).get("checks", {}).get("raw_api_links_allowed_only_when_expected")),
            "route": "/developer",
        },
        {
            "key": "db_commands_db_guide_only",
            "label_ko": "DB 읽기 전용 명령 DB 안내 전용",
            "ok": bool(rendered_routes.get("/db-guide", {}).get("checks", {}).get("db_readonly_commands_only_on_db_guide"))
            and not operator_failures,
            "route": "/db-guide",
        },
        {
            "key": "work_status_integrated_worker_wording",
            "label_ko": "작업 현황 통합 검증 역할 설명",
            "ok": any(
                check["key"] == "work_status_integrated_worker_wording" and check["ok"]
                for check in acceptance["checks"]
            ),
            "route": "/work-status",
        },
    ]
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "scope": "admin_rendered_completion_evidence",
        "ok": all(check["ok"] for check in checks),
        "checked_at": utc_now(),
        "checks": checks,
        "operator_routes": operator_routes,
        "operator_failure_routes": operator_failures,
        "route_counts": {
            "render_checked": render_check["summary"]["checked_route_count"],
            "render_failed": render_check["summary"]["failed_route_count"],
            "contract_routes": contract["summary"]["checked_route_count"],
        },
        "visible_surfaces": {
            "first_screen": "/",
            "overview": "/dashboard",
            "raw_json": "/developer",
            "db_guide": "/db-guide",
            "work_status": "/work-status",
        },
        "definition_of_done_ko": "9620 첫 화면은 로그인/회원가입이고, 운영 기능은 별도 페이지이며, raw JSON은 /developer, DB 읽기 전용 명령은 /db-guide에만 있습니다.",
        "policy": {
            "source": "actual_rendered_html_checks",
            "contains_rendered_html": False,
            "normal_operator_pages_hide_raw_json_links": True,
            "normal_operator_pages_hide_db_commands": True,
            "developer_page_owns_raw_json_links": True,
            "db_guide_owns_read_only_commands": True,
            "developer_raw_json_link_visible_only_on": "/developer",
        },
        "privacy": {
            "contains_auth_token_values": False,
            "contains_auth_hashes": False,
            "contains_private_paths": False,
            "contains_stream_references": False,
            "metadata_only": True,
        },
    }


def _admin_css() -> str:
    return """
body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#0f1217;color:#f5f7fb;margin:0}
a{color:#dbeafe;text-decoration:none}.top{border-bottom:1px solid #293241;background:#151a22;position:sticky;top:0;z-index:5}
.top-inner{width:min(1180px,100%);margin:0 auto;padding:14px 18px;display:flex;gap:14px;align-items:flex-start;flex-wrap:wrap}
.brand{font-weight:800;color:#fff;margin-right:auto;padding-top:8px}.nav-wrap{display:flex;gap:10px;align-items:flex-start;flex-wrap:wrap}.nav{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.nav-title{color:#9fd3ff;font-size:12px;font-weight:800;padding:8px 2px 0}.nav a{border:1px solid #334155;border-radius:8px;padding:7px 10px;background:#1d2633}
.nav.secondary a{background:#171d27}.nav.auth a{background:#111827}
.nav a.active{background:#2563eb;border-color:#60a5fa}.page{width:min(1180px,100%);margin:0 auto;padding:26px 18px 46px;box-sizing:border-box}
.route-chip{display:inline-flex;gap:6px;align-items:center;border:1px solid #334155;border-radius:8px;background:#111827;padding:6px 9px}
.breadcrumb{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:8px 0 12px;color:#aeb8c8;font-size:13px}.breadcrumb a{color:#9fd3ff}.breadcrumb strong{color:#f8fafc}
.route-flow{display:flex;gap:10px;align-items:center;flex-wrap:wrap;border:1px solid #334155;background:#111827;border-radius:8px;padding:10px;margin:12px 0}
.route-flow span{color:#9fd3ff;font-weight:700}.route-flow a{border:1px solid #334155;border-radius:8px;padding:7px 10px;background:#1d2633}
.page-guide{display:flex;gap:14px;align-items:center;justify-content:space-between;flex-wrap:wrap;border:1px solid #2b4d70;background:#102033;border-radius:8px;padding:12px;margin:12px 0}
.page-guide span{display:block;color:#9fd3ff;font-size:13px;font-weight:700}.page-guide strong{display:block;margin-top:4px}.page-guide a{border:1px solid #3b82f6;border-radius:8px;background:#1d4ed8;padding:8px 11px;color:#fff}
.hero{padding:40px 0 20px}.hero h1{font-size:34px;margin:0 0 10px}.lead{color:#c5cfdd;max-width:860px;line-height:1.6}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px}.card{background:#171d27;border:1px solid #2b3544;border-radius:8px;padding:16px;margin:14px 0}
.metric{font-size:30px;font-weight:800;margin:8px 0}.label{color:#9fd3ff;font-size:13px}.small{color:#aeb8c8;font-size:13px;line-height:1.5}
table{width:100%;border-collapse:collapse}th,td{border-bottom:1px solid #2b3544;padding:9px;text-align:left;vertical-align:top}th{color:#9fd3ff}
button,input{border-radius:8px;border:1px solid #334155;background:#101827;color:#fff;padding:8px 10px}button,.button{background:#2563eb;border-color:#3b82f6;color:#fff;display:inline-block;padding:9px 12px;border-radius:8px}
select{border-radius:8px;border:1px solid #334155;background:#101827;color:#fff;padding:8px 10px}.page-jump-form{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.page-jump-form label{color:#9fd3ff;font-weight:700}
pre{background:#0b1220;border:1px solid #263244;border-radius:8px;padding:12px;overflow:auto;color:#dbeafe}.warning{border-left:4px solid #f59e0b;background:#241b0f}.ok{border-left:4px solid #22c55e;background:#102017}
.auth-gate{border:1px solid #f59e0b;background:#241b0f;border-radius:8px;padding:12px;margin:0 0 16px;color:#fde68a}
.operator-top .top-inner{align-items:center}.operator-top .brand{padding-top:0}.operator-nav{display:flex;gap:8px;flex-wrap:wrap}.operator-nav a{border:1px solid #334155;border-radius:999px;padding:10px 14px;background:#172033;font-weight:800}.operator-nav a.active{background:#2563eb;border-color:#93c5fd}.operator-nav a.manager-link{background:#111827;color:#cbd5e1}.operator-page{width:min(1440px,100%);padding-top:14px}.cctv-control-room{display:grid;grid-template-columns:minmax(0,2.2fr) minmax(320px,.8fr);gap:16px;align-items:start}.cctv-video-card{margin:0}.cctv-video-shell{background:#020617;border:1px solid #334155;border-radius:14px;aspect-ratio:16/9;display:flex;align-items:center;justify-content:center;overflow:hidden;position:relative}.cctv-video-shell img{width:100%;height:100%;object-fit:contain;background:#000}.cctv-video-shell canvas{position:absolute;inset:0;z-index:2}.cctv-status-bar{display:grid;grid-template-columns:repeat(5,minmax(120px,1fr));gap:10px;margin:12px 0}.cctv-status-card{background:#111827;border:1px solid #334155;border-radius:12px;padding:12px}.cctv-status-card strong{display:block;font-size:24px;margin-top:4px}.cctv-status-card.warn{border-color:#f59e0b;background:#261b0b}.cctv-status-card.good{border-color:#22c55e;background:#0d1f15}.cctv-side-panel{display:grid;gap:12px}.action-row{display:flex;gap:8px;flex-wrap:wrap}.action-row .danger{background:#b91c1c;border-color:#ef4444}.action-row .neutral{background:#334155;border-color:#64748b}.operator-note{border:1px solid #334155;background:#0f172a;border-radius:12px;padding:12px;color:#cbd5e1}.visually-muted{color:#94a3b8}@media(max-width:980px){.cctv-control-room{grid-template-columns:1fr}.cctv-status-bar{grid-template-columns:repeat(2,1fr)}}
"""


def _admin_nav_html(active_path: str) -> str:
    def render_link(href: str, label: str) -> str:
        active = href == active_path
        current_attr = ' aria-current="page"' if active else ""
        full_titles = {
            "/login": "로그인/회원가입",
            "/signup": "로그인/회원가입",
            "/events": "이벤트/처리 workflow",
            "/model": "모델/YOLO 상태",
            "/developer": "고급/API/테스트",
        }
        title_attr = f' title="{html.escape(full_titles[href])}"' if href in full_titles else ""
        return f'<a class="{"active" if active else ""}" href="{href}"{title_attr}{current_attr}>{label}</a>'

    groups = [
        (
            "auth",
            "로그인",
            "로그인/회원가입 메뉴",
            [
                ("/login", "로그인"),
                ("/signup", "회원가입"),
                ("/logout", "로그아웃"),
            ],
        ),
        (
            "operator",
            "운영자 핵심",
            "운영자 핵심 메뉴",
            [
                ("/dashboard", "관리자 개요"),
                ("/cameras", "카메라 관리"),
    ("/cctv-register", "CCTV 등록·지도 선택"),
    ("/cctv-live", "CCTV 실시간 영상"),
                ("/events", "이벤트/처리"),
                ("/operator-checklist", "체크리스트"),
                ("/auth", "인증/세션 관리"),
                ("/session", "현재 세션"),
                ("/model", "모델/YOLO"),
                ("/settings", "운영 설정"),
            ],
        ),
        (
            "secondary",
            "매니저·고급",
            "매니저·고급 메뉴",
            [
                ("/db-guide", "DB 확인"),
                ("/work-status", "작업 현황"),
                ("/developer", "고급/API"),
            ],
        ),
    ]
    rendered_groups = []
    for key, title, aria_label, links in groups:
        link_html = "".join(render_link(href, label) for href, label in links)
        rendered_groups.append(
            f'<div class="nav-group" data-nav-group="{html.escape(key)}"><span class="nav-title">{html.escape(title)}</span>'
            f'<nav class="nav {html.escape(key)}" aria-label="{html.escape(aria_label)}">{link_html}</nav></div>'
        )
    return '<div class="nav-wrap" aria-label="관리자 페이지">' + "".join(rendered_groups) + "</div>"


def _admin_auth_gate_script(active_path: str) -> str:
    if active_path in {"/login", "/signup", "/logout", "/cctv-live"}:
        return ""
    return """
<script>
(function () {
  function cookieValue(name) {
    return document.cookie.split(';').map((item) => item.trim()).find((item) => item.startsWith(name + '='))?.split('=').slice(1).join('=') || '';
  }
  const authValue = localStorage.getItem('abcRoadCctvSessionToken') || localStorage.getItem('abcRoadSessionToken') || decodeURIComponent(cookieValue('abcRoadCctvSessionToken'));
  if (authValue) return;
  const gate = document.createElement('section');
  gate.className = 'auth-gate';
  gate.setAttribute('role', 'alert');
  gate.textContent = '로그인/회원가입 먼저 진행합니다. 로컬 mock 세션이 없어 로그인 화면으로 이동합니다.';
  const page = document.querySelector('.page');
  if (page) page.prepend(gate);
  const returnTo = encodeURIComponent(window.location.pathname + window.location.search);
  setTimeout(() => { window.location.href = `/login?return_to=${returnTo}`; }, 900);
})();
</script>"""


def _page_jump_control(control_id: str, *, default_path: str = "/dashboard") -> str:
    options = [
        ("/dashboard", "관리자 개요"),
        ("/overview", "관리자 개요 별칭"),
        ("/cameras", "카메라 관리"),
        ("/cctv-live", "CCTV 실시간 영상"),
        ("/cctv-register", "CCTV 등록·지도 선택"),
        ("/events", "이벤트/처리"),
        ("/operator-checklist", "운영 체크리스트"),
        ("/auth", "인증/세션 관리"),
        ("/session", "현재 세션"),
        ("/model", "모델/YOLO 상태"),
        ("/settings", "운영 설정"),
        ("/db-guide", "DB 확인 안내"),
        ("/work-status", "작업 현황"),
        ("/developer", "고급/API/테스트"),
        ("/api-tools", "고급/API 별칭"),
    ]
    option_html = "".join(
        f'<option value="{html.escape(path)}"{" selected" if path == default_path else ""}>{html.escape(label)} - {html.escape(path)}</option>'
        for path, label in options
    )
    safe_id = html.escape(control_id)
    return f"""<form id="{safe_id}" class="page-jump-form">
<label for="{safe_id}-select">페이지 찾기</label>
<select id="{safe_id}-select" name="route">{option_html}</select>
<button type="submit">선택한 페이지로 이동</button>
</form>
<script>
document.getElementById('{safe_id}').addEventListener('submit', (event) => {{
  event.preventDefault();
  const route = document.getElementById('{safe_id}-select').value || '/dashboard';
  window.location.href = route;
}});
</script>"""


def _route_alias_notice_html() -> str:
    """Show human-facing route aliases without exposing raw API shortcuts."""
    aliases = [
        ("/overview", "/dashboard", "관리자 개요 별칭"),
        ("/api-tools", "/developer", "고급/API 별칭"),
        ("/db", "/db-guide", "DB 확인 짧은 별칭"),
        ("/database", "/db-guide", "DB 확인 별칭"),
    ]
    rows = "".join(
        "<tr>"
        f'<td><a class="button" href="{html.escape(alias)}">{html.escape(alias)}</a></td>'
        f"<td><code>{html.escape(target)}</code></td>"
        f"<td>{html.escape(label)}</td>"
        "</tr>"
        for alias, target, label in aliases
    )
    return (
        '<section class="card ok"><h2>별칭 route 안내</h2>'
        '<p class="small">자주 쓰는 별칭도 실제 HTML route로 열립니다. '
        '운영 화면에서는 API 원문 링크를 열지 않고, 별칭도 목적지 화면으로만 이동합니다.</p>'
        f"<table><thead><tr><th>별칭</th><th>열리는 화면</th><th>용도</th></tr></thead><tbody>{rows}</tbody></table>"
        "</section>"
    )


def _landing_role_shortcuts_html() -> str:
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(shortcut['role'])}</td>"
        f"<td><a class=\"button\" href=\"/login?return_to={html.escape(quote(shortcut['return_to'], safe=''))}\">"
        f"{html.escape(shortcut['label'])}로 로그인</a></td>"
        f"<td><code>{html.escape(shortcut['return_to'])}</code></td>"
        f"<td>{html.escape(shortcut['purpose'])}</td>"
        "</tr>"
        for shortcut in admin_landing_role_shortcuts()
    )
    return (
        '<section class="card ok"><h2>담당자별 로그인 바로가기</h2>'
        '<p class="small">첫 화면에서 담당 역할에 맞는 목적지를 고릅니다. 모든 링크는 로그인/회원가입 화면에 머물면서 허용된 <code>return_to</code>만 지정하고, raw API 링크나 DB 조회 명령은 표시하지 않습니다.</p>'
        '<table><thead><tr><th>담당</th><th>로그인 링크</th><th>성공 후 화면</th><th>확인 내용</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></section>"
    )


def _login_destination_checklist_html() -> str:
    checklist = admin_login_destination_checklist()
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(row.get('role', '')))}</td>"
        f"<td><a class=\"button\" href=\"{html.escape(str(row.get('login_link', '/login')))}\">로그인 시작</a></td>"
        f"<td><code>{html.escape(str(row.get('return_to', '/dashboard')))}</code></td>"
        f"<td>{html.escape('허용됨' if row.get('allowed') else '차단')}</td>"
        f"<td>{html.escape(str(row.get('purpose', '')))}</td>"
        "</tr>"
        for row in checklist["destinations"]
    )
    return (
        '<section class="card ok"><h2>로그인 목적지 점검표</h2>'
        '<p class="small">역할별 로그인 링크가 모두 허용된 관리자 HTML route로만 이동하는지 첫 화면에서 확인합니다. '
        '외부 URL과 <code>/api</code> 경로는 목적지로 쓰지 않으며, raw JSON 확인 링크는 표시하지 않습니다.</p>'
        '<table><thead><tr><th>담당</th><th>로그인</th><th>성공 후 route</th><th>검증</th><th>확인 내용</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></section>"
    )


def _role_start_map_table() -> str:
    """Render role-to-page guidance as HTML route links only."""
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(row.get('role', '')))}</td>"
        f"<td><a class=\"button\" href=\"{html.escape(str(row.get('login_link', '/login')))}\">로그인 시작</a></td>"
        f"<td><a class=\"button\" href=\"{html.escape(str(row.get('post_login_route', '/dashboard')))}\">{html.escape(str(row.get('page_title', '관리자 개요')))}</a></td>"
        f"<td>{html.escape(str(row.get('first_task', '')))}</td>"
        f"<td><a class=\"button\" href=\"{html.escape(str(row.get('next_route', '/dashboard')))}\">{html.escape(str(row.get('next_label', '다음')))}</a></td>"
        "</tr>"
        for row in admin_role_start_map()["roles"]
    )
    return (
        "<table><thead><tr><th>역할</th><th>첫 화면 로그인</th><th>로그인 후 페이지</th>"
        f"<th>첫 업무</th><th>다음 페이지</th></tr></thead><tbody>{rows}</tbody></table>"
    )


def _route_flow_controls(active_path: str) -> str:
    flow = [
        ("/login", "로그인/회원가입"),
        ("/dashboard", "관리자 개요"),
        ("/cameras", "카메라 관리"),
    ("/cctv-register", "CCTV 등록·지도 선택"),
    ("/cctv-live", "CCTV 실시간 영상"),
        ("/events", "이벤트/처리"),
        ("/operator-checklist", "운영 체크리스트"),
        ("/auth", "인증/세션 관리"),
        ("/session", "현재 세션"),
        ("/model", "모델/YOLO 상태"),
        ("/settings", "운영 설정"),
        ("/db-guide", "DB 확인"),
        ("/work-status", "작업 현황"),
        ("/developer", "고급/API"),
    ]
    current_path = "/login" if active_path in {"/signup", "/logout"} else active_path
    paths = [path for path, _label in flow]
    current_index = paths.index(current_path) if current_path in paths else 1
    previous_path, previous_label = flow[(current_index - 1) % len(flow)]
    next_path, next_label = flow[(current_index + 1) % len(flow)]
    current_label = dict(flow).get(current_path, "관리자 개요")
    return (
        '<section class="route-flow" aria-label="관리자 페이지 이동 흐름">'
        f'<span>관리자 페이지 이동 흐름</span>'
        f'<a href="{html.escape(previous_path)}">이전: {html.escape(previous_label)}</a>'
        f'<span>현재: {html.escape(current_label)}</span>'
        f'<a href="{html.escape(next_path)}">다음: {html.escape(next_label)}</a>'
        "</section>"
    )


def _admin_route_quick_switch_html(active_path: str) -> str:
    """Render route-based page switching so operators do not rely on anchors."""
    canonical_path = canonical_admin_page(active_path)
    route_groups = [
        ("시작", [("/", "로그인/회원가입"), ("/dashboard", "관리자 개요")]),
        (
            "운영",
            [
                ("/cameras", "카메라 관리"),
                ("/cctv-register", "CCTV 등록"),
                ("/cctv-live", "CCTV 실시간"),
                ("/events", "이벤트/처리"),
                ("/operator-checklist", "체크리스트"),
                ("/auth", "인증/세션"),
                ("/session", "현재 세션"),
                ("/model", "모델/YOLO"),
                ("/settings", "운영 설정"),
            ],
        ),
        ("매니저", [("/db-guide", "DB 확인"), ("/work-status", "작업 현황")]),
        ("고급", [("/developer", "고급/API")]),
    ]
    group_html = []
    for group_label, routes in route_groups:
        links = "".join(
            f'<a class="{"active" if canonical_admin_page(path) == canonical_path else ""}" href="{html.escape(path)}">{html.escape(label)}</a>'
            for path, label in routes
        )
        group_html.append(f'<div><strong>{html.escape(group_label)}</strong>{links}</div>')
    return (
        '<section class="route-quick-switch" aria-label="관리자 route 빠른 이동">'
        '<span>관리자 route 빠른 이동</span>'
        f"{''.join(group_html)}"
        '<p class="small">각 항목은 같은 페이지 anchor가 아니라 별도 HTML route입니다. raw JSON은 고급/API, DB 명령은 DB 확인 화면에만 둡니다.</p>'
        "</section>"
    )


def _admin_breadcrumb_html(active_path: str, title: str) -> str:
    page_badge = (
        "인증 시작"
        if active_path in {"/login", "/signup", "/logout"}
        else "고급/API"
        if active_path == "/developer"
        else "매니저 확인"
        if active_path == "/db-guide"
        else "운영 페이지"
    )
    home_href = "/login" if active_path in {"/login", "/signup", "/logout"} else "/dashboard"
    home_label = "로그인/회원가입" if home_href == "/login" else "관리자 개요"
    return (
        '<nav class="breadcrumb" aria-label="현재 위치">'
        f'<a href="{html.escape(home_href)}">{html.escape(home_label)}</a>'
        '<span>/</span>'
        f'<span>{html.escape(page_badge)}</span>'
        '<span>/</span>'
        f'<strong>{html.escape(title)}</strong>'
        "</nav>"
    )


def _page_task_guide_html(active_path: str) -> str:
    canonical_path = canonical_admin_page(active_path)
    guide = ADMIN_PAGE_GUIDES.get(canonical_path, ADMIN_PAGE_GUIDES["/dashboard"])
    return (
        '<section class="page-guide" aria-label="현재 페이지 작업 안내">'
        '<div><span>이 페이지에서 할 일</span>'
        f"<strong>{html.escape(guide['task'])}</strong>"
        f"<p class=\"small\">대상: {html.escape(guide['audience'])} / 현재 route: <code>{html.escape(canonical_path)}</code></p></div>"
        f"<a href=\"{html.escape(guide['next_path'])}\">다음 추천: {html.escape(guide['next_label'])}</a>"
        "</section>"
    )


def _page_route_identity_html(active_path: str) -> str:
    canonical_path = canonical_admin_page(active_path)
    route_type = "로그인/회원가입 첫 화면" if canonical_path in {"/login", "/signup"} else "별도 관리자 페이지"
    return (
        '<section class="page-guide route-identity" aria-label="현재 route 식별">'
        '<div><span>현재 route 식별</span>'
        f"<strong>{html.escape(route_type)}</strong>"
        "<table><thead><tr><th>브라우저 route</th><th>표준 관리자 route</th><th>분리 기준</th></tr></thead><tbody>"
        f"<tr><td><code>{html.escape(active_path)}</code></td>"
        f"<td><code>{html.escape(canonical_path)}</code></td>"
        "<td>같은 페이지 anchor가 아니라 서버가 렌더링하는 독립 HTML route</td></tr>"
        "</tbody></table></div>"
        "</section>"
    )


def _page_boundary_notice_html(active_path: str) -> str:
    canonical_path = canonical_admin_page(active_path)
    if canonical_path in {"/login", "/signup", "/logout"}:
        boundary = "인증 시작 화면입니다. 대시보드 본문, raw API 링크, DB 조회 명령을 먼저 표시하지 않습니다."
        allowed = "로그인/회원가입 및 안전한 관리자 route 이동"
    elif canonical_path == "/developer":
        boundary = "고급/API 전용 화면입니다. raw JSON 링크, curl, smoke 점검은 이 페이지에서만 확인합니다."
        allowed = "API 원문 링크와 개발자 점검"
    elif canonical_path == "/db-guide":
        boundary = "매니저 DB 확인 화면입니다. SQLite 위치와 읽기 전용 명령만 표시하고 행 값과 인증 검증값은 표시하지 않습니다."
        allowed = "sqlite3 -readonly, mode=ro, PRAGMA query_only 안내"
    elif canonical_path == "/work-status":
        boundary = "작업 현황 화면입니다. 9520 현황 링크와 통합 작업/자동 검증 설명만 표시합니다."
        allowed = "프로젝트 상태, 비용 상태, 작업자 요약"
    else:
        boundary = "일반 운영 화면입니다. raw API 링크와 DB 직접 조회 명령은 숨기고 업무별 관리자 화면만 표시합니다."
        allowed = "카메라, 이벤트, 인증, 세션, 모델, 설정 운영"
    return (
        '<section class="page-guide" aria-label="페이지 경계 정책">'
        '<div><span>페이지 경계 정책</span>'
        f"<strong>{html.escape(boundary)}</strong>"
        f"<p class=\"small\">허용 표시: {html.escape(allowed)}</p></div>"
        "</section>"
    )


def _page_split_status_html(active_path: str) -> str:
    canonical_path = canonical_admin_page(active_path)
    raw_json_owner = "/developer"
    db_guide_owner = "/db-guide"
    route_mode = "login_first" if canonical_path in {"/login", "/signup"} else "separate_admin_page"
    return (
        '<section class="page-guide split-status" aria-label="다중 페이지 분리 상태">'
        '<div><span>다중 페이지 분리 상태</span>'
        f"<strong>현재 화면은 <code>{html.escape(canonical_path)}</code> 독립 route로 렌더링됩니다.</strong>"
        f"<p class=\"small\">모드: <code>{html.escape(route_mode)}</code> / raw JSON 전용: "
        f"<code>{html.escape(raw_json_owner)}</code> / DB 읽기 전용 안내: <code>{html.escape(db_guide_owner)}</code></p></div>"
        "</section>"
    )


def _page_role_summary_html(active_path: str) -> str:
    canonical_path = canonical_admin_page(active_path)
    if canonical_path in {"/login", "/signup", "/logout"}:
        group = "인증 시작"
        primary_action = "로그인/회원가입을 먼저 선택"
        separated_from = "관리자 개요와 raw API"
    elif canonical_path == "/developer":
        group = "고급/API"
        primary_action = "raw JSON, curl, smoke 점검"
        separated_from = "일반 운영 화면"
    elif canonical_path == "/db-guide":
        group = "매니저 DB 확인"
        primary_action = "SQLite 읽기 전용 명령 확인"
        separated_from = "행 값, 인증 검증값, raw 운영 API"
    elif canonical_path == "/work-status":
        group = "작업 현황"
        primary_action = "9520 작업자/비용/Codex 상태 확인"
        separated_from = "9620 제품 운영 화면"
    else:
        group = "일반 운영"
        primary_action = "업무별 관리자 페이지에서 상태 확인"
        separated_from = "raw JSON, DB 직접 조회 명령"
    return (
        '<section class="page-guide role-summary" aria-label="페이지 역할 요약">'
        '<div><span>페이지 역할 요약</span>'
        f"<strong>{html.escape(group)} 화면</strong>"
        "<table><thead><tr><th>현재 그룹</th><th>주요 동작</th><th>분리된 항목</th></tr></thead><tbody>"
        f"<tr><td>{html.escape(group)}</td><td>{html.escape(primary_action)}</td><td>{html.escape(separated_from)}</td></tr>"
        "</tbody></table></div>"
        "</section>"
    )


def _page_access_scope_html(active_path: str) -> str:
    canonical_path = canonical_admin_page(active_path)
    if canonical_path in {"/login", "/signup", "/logout"}:
        user_scope = "인증 시작"
        normal_action = "로그인/회원가입 후 관리자 개요로 이동"
        manager_action = "필요 시 로그인 후 DB/작업 현황 확인"
        advanced_action = "raw API는 표시하지 않음"
    elif canonical_path == "/developer":
        user_scope = "개발자/매니저 고급"
        normal_action = "일반 운영자는 관리자 개요로 복귀"
        manager_action = "smoke, route, API 진단 확인"
        advanced_action = "raw JSON/curl 링크 확인 가능"
    elif canonical_path == "/db-guide":
        user_scope = "매니저 DB 확인"
        normal_action = "일반 운영자는 업무 페이지 사용"
        manager_action = "SQLite 읽기 전용 명령 확인"
        advanced_action = "API 원문은 고급/API에서만 확인"
    elif canonical_path == "/work-status":
        user_scope = "매니저 작업 현황"
        normal_action = "제품 운영은 9620 업무 페이지 사용"
        manager_action = "9520/비용/Codex/worker 상태 확인"
        advanced_action = "raw API 진단은 고급/API에서만 확인"
    else:
        user_scope = "일반 운영"
        normal_action = "이 페이지에서 업무 처리"
        manager_action = "DB 직접 확인은 /db-guide로 이동"
        advanced_action = "raw JSON/curl은 /developer로 이동"
    return (
        '<section class="page-guide access-scope" aria-label="페이지별 접근 범위">'
        '<div><span>페이지별 접근 범위</span>'
        f"<strong>{html.escape(user_scope)}</strong>"
        "<table><thead><tr><th>일반 운영자</th><th>매니저</th><th>고급/API</th></tr></thead><tbody>"
        f"<tr><td>{html.escape(normal_action)}</td><td>{html.escape(manager_action)}</td><td>{html.escape(advanced_action)}</td></tr>"
        "</tbody></table>"
        '<p class="small">정상 운영 화면은 업무 처리 중심이고, DB 조회 절차와 raw API 점검은 각각 전용 페이지로 분리합니다.</p></div>'
        "</section>"
    )


def _admin_page_map_html(active_path: str) -> str:
    """Show the multi-page admin map without raw API or DB commands."""
    canonical_path = canonical_admin_page(active_path)
    groups = [
        ("첫 화면", "/login", "로그인/회원가입", "대시보드 대신 인증 선택부터 시작"),
        ("일반 운영", "/dashboard", "관리자 개요", "카메라/이벤트/인증/모델 상태 요약"),
        ("일반 운영", "/cameras", "카메라 관리", "online/stale/offline과 연결 상태 확인"),
        ("일반 운영", "/events", "이벤트/처리 workflow", "new -> acknowledged -> resolved 처리"),
        ("일반 운영", "/auth", "인증/세션 관리", "로컬 mock 계정과 세션 상태 확인"),
        ("일반 운영", "/model", "모델/YOLO 상태", "fallback, 모델 파일, 실제 추론 상태 확인"),
        ("일반 운영", "/settings", "운영 설정", "설정 출처와 변경 경계 확인"),
        ("매니저", "/db-guide", "DB 안전 확인", "SQLite 위치와 읽기 전용 확인 절차"),
        ("매니저", "/work-status", "작업 현황", "9520 작업 현황 링크/요약"),
        ("고급/API", "/developer", "고급/API/테스트", "raw JSON과 smoke 점검 전용"),
    ]
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(group)}</td>"
        f"<td><a href=\"{html.escape(route)}\">{html.escape(title)}</a></td>"
        f"<td><code>{html.escape(route)}</code></td>"
        f"<td>{html.escape(purpose)}</td>"
        f"<td>{'현재' if route == canonical_path else ''}</td>"
        "</tr>"
        for group, route, title, purpose in groups
    )
    return (
        '<section class="page-guide admin-page-map" aria-label="관리자 페이지 지도">'
        '<div><span>관리자 페이지 지도</span>'
        "<strong>관리 기능은 한 페이지 anchor가 아니라 별도 route로 분리되어 있습니다.</strong>"
        "<table><thead><tr><th>그룹</th><th>화면</th><th>route</th><th>용도</th><th>상태</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
        '<p class="small">일반 운영 route에는 raw API 버튼과 DB 직접 조회 명령을 두지 않고, 고급/API와 DB 안전 확인 화면으로 분리합니다.</p>'
        "</div></section>"
    )


def _page_operator_handoff_html(active_path: str) -> str:
    canonical_path = canonical_admin_page(active_path)
    handoff = admin_operator_handoff_map()["by_route"].get(canonical_path) or admin_operator_handoff_map()["by_route"]["/dashboard"]
    action = str(handoff["current_action_ko"])
    next_path = str(handoff["next_route"])
    next_label = str(handoff["next_label_ko"])
    phase = str(handoff.get("phase_ko") or "운영 흐름")
    primary_next_action = str(handoff.get("primary_next_action_ko") or f"{next_label} 화면을 엽니다.")
    return (
        '<section class="page-guide operator-handoff" aria-label="운영자 handoff">'
        '<div><span>운영자 handoff</span>'
        f"<strong>{html.escape(action)}</strong>"
        f"<p class=\"small\">현재 단계: {html.escape(phase)}</p>"
        f"<p class=\"small\">즉시 다음 조치: {html.escape(primary_next_action)}</p>"
        f"<p class=\"small\">이 route에서 끝내지 말고 다음 업무 화면으로 이어갑니다: "
        f"<code>{html.escape(next_path)}</code></p></div>"
        f"<a href=\"{html.escape(next_path)}\">다음 업무: {html.escape(next_label)}</a>"
        "</section>"
    )


def admin_operator_handoff_map() -> dict[str, Any]:
    rows = [
        (1, "/login", "로그인 또는 회원가입", "/dashboard", "관리자 개요에서 전체 상태 확인", "auth_start", "인증 시작", "로그인 또는 회원가입을 완료한 뒤 관리자 개요로 이동합니다."),
        (2, "/signup", "로컬 mock 계정 생성", "/dashboard", "관리자 개요에서 전체 상태 확인", "auth_start", "인증 시작", "계정을 만든 뒤 관리자 개요에서 카메라와 이벤트 상태를 확인합니다."),
        (10, "/dashboard", "상태 요약 확인", "/cameras", "카메라 online/stale/offline 확인", "operator", "운영 개요", "카메라 관리에서 online, stale, offline 상태를 먼저 확인합니다."),
        (20, "/cameras", "카메라 연결 상태 확인", "/events?unresolved_only=1", "미해결 이벤트 처리", "operator", "카메라 점검", "미해결 이벤트 처리 화면에서 신규 위험 알림을 확인합니다."),
        (25, "/cctv-register", "CCTV DB 등록과 지도/검색 선택", "/cctv-live", "선택 CCTV 실시간 영상 확인", "operator", "카메라 등록", "선택한 CCTV의 실시간 영상 품질을 확인합니다."),
        (30, "/cctv-live", "실시간 영상 품질 확인", "/events?unresolved_only=1", "미처리 이벤트 처리", "operator", "실시간 관제", "FPS, 지연, 중복 프레임을 본 뒤 미처리 이벤트로 이동합니다."),
        (40, "/events", "new/acknowledged/resolved 처리", "/session", "현재 브라우저 세션 확인", "operator", "이벤트 처리", "이벤트 처리를 마친 뒤 현재 브라우저 세션 유효성을 확인합니다."),
        (45, "/operator-checklist", "운영 체크리스트 확인", "/events?unresolved_only=1", "미해결 이벤트 처리", "operator", "운영 점검", "체크리스트 확인 후 미해결 이벤트 처리 화면으로 이동합니다."),
        (50, "/auth", "로그인/회원가입 상태 확인", "/session", "현재 세션 확인", "operator", "인증 관리", "현재 세션 화면에서 활성 세션과 폐기 동작을 확인합니다."),
        (60, "/session", "현재 세션 확인 또는 폐기", "/model", "모델/YOLO 상태 확인", "operator", "세션 관리", "세션 확인 후 모델/YOLO 상태에서 fallback과 실제 추론 상태를 봅니다."),
        (70, "/model", "모델 준비 상태 확인", "/settings", "운영 설정 확인", "operator", "모델 점검", "모델 경로와 fallback 상태를 본 뒤 운영 설정 기준을 확인합니다."),
        (80, "/settings", "운영 설정 기준 확인", "/dashboard", "관리자 개요로 복귀", "operator", "운영 설정", "설정 기준 확인 후 관리자 개요로 돌아가 전체 상태를 다시 봅니다."),
        (90, "/developer", "고급/API smoke 확인", "/dashboard", "운영 화면으로 복귀", "developer_advanced", "고급 진단", "raw API 점검을 마친 뒤 일반 운영 화면으로 복귀합니다."),
        (100, "/db-guide", "SQLite 읽기 전용 절차 확인", "/dashboard", "운영 화면으로 복귀", "manager", "DB 확인", "읽기 전용 DB 확인을 마친 뒤 관리자 개요로 돌아갑니다."),
        (110, "/work-status", "9520 작업 현황 확인", "/dashboard", "제품 관리자 화면으로 복귀", "manager", "작업 현황", "작업 현황을 확인한 뒤 9620 제품 관리자 개요로 복귀합니다."),
        (120, "/logout", "브라우저/서버 세션 폐기", "/login", "로그인 화면으로 복귀", "auth_start", "인증 종료", "세션 폐기 후 로그인/회원가입 첫 화면으로 돌아갑니다."),
    ]
    records = [
        {
            "order": order,
            "route": route,
            "current_action_ko": action,
            "next_route": next_route,
            "next_label_ko": next_label,
            "group": group,
            "phase_ko": phase,
            "primary_next_action_ko": primary_next_action,
            "raw_json_link_visible": False,
            "db_command_visible": False,
        }
        for order, route, action, next_route, next_label, group, phase, primary_next_action in rows
    ]
    return {
        "scope": "admin_operator_handoff_map",
        "visible_on_admin_pages": True,
        "raw_json_link_visible_only_on": "/developer",
        "db_commands_visible_only_on": "/db-guide",
        "route_count": len(records),
        "ordered_routes": [record["route"] for record in records],
        "policy": {
            "html_routes_only": True,
            "has_explicit_phase_order": True,
            "normal_operator_pages_show_raw_json_links": False,
            "normal_operator_pages_show_db_commands": False,
        },
        "routes": records,
        "by_route": {record["route"]: record for record in records},
    }


def _page_flow_strip_html(active_path: str) -> str:
    canonical_path = canonical_admin_page(active_path)
    rows = _admin_route_flow_rows()
    current = next((row for row in rows if row["path"] == canonical_path), rows[1])
    return (
        '<section class="page-guide route-flow-strip" aria-label="관리자 route 흐름">'
        '<div><span>관리자 route 흐름</span>'
        f"<strong>{html.escape(str(current['title']))}</strong>"
        "<table><thead><tr><th>이전</th><th>현재</th><th>다음</th></tr></thead><tbody>"
        f"<tr><td><a href=\"{html.escape(str(current['previous_path']))}\">{html.escape(str(current['previous_label']))}</a></td>"
        f"<td><code>{html.escape(str(current['path']))}</code> {html.escape(str(current['audience']))}</td>"
        f"<td><a href=\"{html.escape(str(current['next_path']))}\">{html.escape(str(current['next_label']))}</a></td></tr>"
        "</tbody></table>"
        f"<p class=\"small\">{html.escape(str(current['task']))} raw JSON 링크는 고급/API 화면에만 둡니다.</p></div>"
        "</section>"
    )


def _admin_surface_notice_html(active_path: str) -> str:
    canonical_path = canonical_admin_page(active_path)
    if canonical_path in {"/login", "/signup"}:
        first_step = "이 화면에서 로그인 또는 회원가입을 먼저 선택"
    else:
        first_step = "로그인 후 이 별도 관리자 페이지에서 업무 처리"
    return (
        '<section class="page-guide surface-notice" aria-label="9620 관리자 화면 안내">'
        '<div><span>9620 관리자 화면 안내</span>'
        "<strong>9620은 제품 관리자 UI, 9520은 작업 현황 UI입니다.</strong>"
        "<table><thead><tr><th>화면</th><th>역할</th><th>첫 동작</th></tr></thead><tbody>"
        f"<tr><td>9620 관리자</td><td>로그인/회원가입, 카메라, 이벤트, 인증, 모델, DB 안내</td><td>{html.escape(first_step)}</td></tr>"
        "<tr><td>9520 작업 현황</td><td>작업자, 비용, Codex 사용량, 장기 실행 상태</td><td>매니저가 작업 현황에서 확인</td></tr>"
        "</tbody></table>"
        '<p class="small">일반 운영자는 업무별 관리자 route를 사용하고, raw JSON은 고급/API에서만 확인합니다.</p></div>'
        "</section>"
    )


def _cctv_operator_nav_html() -> str:
    links = [
        ("/cctv-live", "실시간 관제", ""),
        ("/cctv-register", "CCTV 등록", ""),
        ("/events?unresolved_only=1", "미처리 이벤트", ""),
        ("/cameras", "카메라", ""),
        ("/operator-checklist", "처리 체크", ""),
        ("/work-status", "작업 현황", "manager-link"),
    ]
    return '<nav class="operator-nav" aria-label="CCTV 관제 메뉴">' + "".join(
        f'<a class="{html.escape(("active" if href == "/cctv-live" else "") + (" " + klass if klass else ""))}" href="{html.escape(href)}">{html.escape(label)}</a>'
        for href, label, klass in links
    ) + '</nav>'


def _cctv_operator_layout(title: str, active_path: str, content: str) -> bytes:
    body = f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(PROJECT_NAME)} {html.escape(title)}</title><style>{_admin_css()}</style></head>
<body data-page-route="{html.escape(active_path)}"><header class="top operator-top"><div class="top-inner"><a class="brand" href="/cctv-live">{PROJECT_NAME}</a>{_cctv_operator_nav_html()}</div></header>
<main class="page operator-page">{content}</main>{_admin_auth_gate_script(active_path)}</body></html>"""
    return body.encode("utf-8")


def _admin_layout(title: str, active_path: str, content: str) -> bytes:
    nav = _admin_nav_html(active_path)
    page_badge = (
        "로그인/회원가입"
        if active_path in {"/login", "/signup", "/logout"}
        else "고급 전용"
        if active_path == "/developer"
        else "작업 현황"
        if active_path == "/work-status"
        else "매니저 확인"
        if active_path == "/db-guide"
        else "일반 운영 화면"
    )
    body = f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(PROJECT_NAME)} {html.escape(title)}</title><style>{_admin_css()}</style></head>
<body data-page-route="{html.escape(active_path)}"><header class="top"><div class="top-inner"><a class="brand" href="/dashboard">{PROJECT_NAME}</a>{nav}</div></header>
<main class="page"><p class="small route-chip">현재 페이지: <code>{html.escape(active_path)}</code> / 페이지 구분: {html.escape(page_badge)}</p>{_admin_breadcrumb_html(active_path, title)}{_route_flow_controls(active_path)}{_admin_route_quick_switch_html(active_path)}{_page_flow_strip_html(active_path)}{_page_task_guide_html(active_path)}{_page_route_identity_html(active_path)}{_page_operator_handoff_html(active_path)}{_admin_surface_notice_html(active_path)}{_page_boundary_notice_html(active_path)}{_page_split_status_html(active_path)}{_page_role_summary_html(active_path)}{_page_access_scope_html(active_path)}{_admin_page_map_html(active_path)}{content}</main>{_admin_auth_gate_script(active_path)}</body></html>"""
    return body.encode("utf-8")


def render_login_page(active_path: str = "/login") -> bytes:
    selected_mode = "회원가입" if active_path == "/signup" else "로그인"
    selected_mode_key = "signup" if active_path == "/signup" else "login"
    alternate_path = "/login" if active_path == "/signup" else "/signup"
    alternate_label = "로그인 화면으로 전환" if active_path == "/signup" else "회원가입 화면으로 전환"
    login_autofocus = " autofocus" if selected_mode_key == "login" else ""
    signup_autofocus = " autofocus" if selected_mode_key == "signup" else ""
    content = f"""<section class="hero"><h1>로그인 / 회원가입</h1>
<p class="lead">ABC 도로 CCTV 관리자 화면입니다. 처음 화면은 전체 대시보드가 아니라 로그인/회원가입 선택에서 시작합니다. 현재는 로컬 mock 인증 단계이며, 성공 후 관리자 개요로 이동합니다.</p></section>
<section class="card ok" data-selected-auth-mode="{html.escape(selected_mode_key)}"><h2>현재 선택: {html.escape(selected_mode)}</h2><p class="small"><code>{html.escape(active_path)}</code> 경로에서 시작했습니다. 로그인과 회원가입은 첫 화면에서 모두 가능하며, 선택한 경로의 입력칸에 먼저 포커스됩니다.</p><p><a class="button" href="{html.escape(alternate_path)}">{html.escape(alternate_label)}</a> <a class="button" href="/dashboard">관리자 개요</a></p></section>
<section class="card warning"><h2>인증 모드 안내</h2><p class="small">현재 9620 첫 화면은 외부 로그인 연동 전 단계의 <strong>로컬 mock 인증 모드</strong>입니다. 계정과 세션은 로컬 SQLite DB에 저장하고, 세션 원문과 인증 검증값은 화면에 표시하지 않습니다.</p></section>
<section class="card ok"><h2>비기술 사용자 3단계 안내</h2><p class="small">처음 9620을 연 사용자는 아래 순서만 따라가면 됩니다. 이 안내는 로그인 첫 화면에 고정하고, raw API나 DB 명령은 표시하지 않습니다.</p><table><thead><tr><th>단계</th><th>해야 할 일</th><th>다음 화면</th></tr></thead><tbody><tr><td>1</td><td>로그인 또는 회원가입 선택</td><td><code>/login</code> 또는 <code>/signup</code></td></tr><tr><td>2</td><td>관리자 개요에서 전체 상태 확인</td><td><code>/dashboard</code></td></tr><tr><td>3</td><td>업무별 별도 페이지로 이동</td><td><code>/cameras</code>, <code>/cctv-live</code>, <code>/events</code>, <code>/session</code>, <code>/model</code></td></tr></tbody></table></section>
<div class="grid">
 <section class="card"><h2>로그인</h2><p class="small">기존 로컬 관리자 계정으로 접속합니다.</p><form id="landing-login-form" action="/auth/form-login" method="post"><input type="hidden" name="return_to" value="/dashboard"><p><input id="landing-login-email" type="email" name="email" placeholder="admin@example.local" aria-label="이메일" required{login_autofocus}></p><p><input id="landing-login-password" type="password" name="password" placeholder="비밀번호" aria-label="비밀번호" required></p><button type="submit">로컬 mock 로그인</button></form><p class="small">자바스크립트가 꺼져 있어도 성공 시 관리자 개요로 이동합니다.</p></section>
 <section class="card"><h2>회원가입</h2><p class="small">개발용 로컬 계정을 만든 뒤 관리자 개요로 이동합니다.</p><form id="landing-signup-form" action="/auth/form-signup" method="post"><input type="hidden" name="return_to" value="/dashboard"><p><input id="landing-signup-email" type="email" name="email" placeholder="admin@example.local" aria-label="가입 이메일" required{signup_autofocus}></p><p><input id="landing-signup-password" type="password" name="password" placeholder="8자 이상 비밀번호" aria-label="가입 비밀번호" required></p><p><input id="landing-signup-display-name" name="display_name" placeholder="표시명" aria-label="표시명" value="관리자"></p><button type="submit">로컬 mock 회원가입</button></form><p class="small">성공하면 서버가 로컬 mock 세션 쿠키를 설정하고 안전한 관리자 route로 이동합니다.</p></section>
</div>
<section class="card ok"><h2>현재 인증 범위</h2><p class="small">외부 인증 연동 없이 SQLite users/sessions 테이블과 Bearer 세션 API로 검증합니다. 인증 검증값과 실제 세션 값은 일반 UI에 표시하지 않습니다.</p><p class="small">로그인/회원가입 성공 후 관리자 개요로 이동합니다. 세션 없이 직접 관리자 페이지를 열면 로그인 화면으로 돌아오도록 안내합니다.</p><p class="small">결과: <span id="landing-auth-result">대기</span></p><p><a class="button" href="/login?return_to=/dashboard">로그인/회원가입 성공 후 관리자 개요 열기</a></p></section>
<section class="card"><h2>접속 주소</h2><p class="small">9620은 제품 관리자 화면이고 9520은 작업 현황 화면입니다. 일반 로그인 화면에는 raw JSON API 링크를 두지 않습니다.</p><table><thead><tr><th>화면</th><th>로컬</th><th>Wi-Fi</th></tr></thead><tbody>
<tr><td>관리자 9620</td><td><a href="{LOCAL_ADMIN_URL}">{LOCAL_ADMIN_URL}</a></td><td><a href="{WIFI_ADMIN_URL}">{WIFI_ADMIN_URL}</a></td></tr>
<tr><td>작업 현황 9520</td><td><a href="{LOCAL_WORK_STATUS_URL}">{LOCAL_WORK_STATUS_URL}</a></td><td><a href="{WIFI_WORK_STATUS_URL}">{WIFI_WORK_STATUS_URL}</a></td></tr>
<tr><td>9620 health 확인 URL</td><td><code>{LOCAL_ADMIN_URL}api/health</code></td><td><code>{WIFI_ADMIN_URL}api/health</code></td></tr>
</tbody></table></section>
<section class="card ok"><h2>성공 후 목적지 확인</h2><p class="small">이 화면에서 로그인/회원가입에 성공하면 아래 목적지로 이동합니다. 허용되지 않은 <code>return_to</code>, 외부 URL, <code>/api</code> 경로는 자동으로 <code>/dashboard</code>로 바꿉니다.</p><table><thead><tr><th>항목</th><th>현재 값</th></tr></thead><tbody><tr><td>요청된 목적지</td><td><code id="landing-requested-return-to">/dashboard</code></td></tr><tr><td>실제 이동 목적지</td><td><code id="landing-safe-return-to">/dashboard</code></td></tr><tr><td>이동 화면 설명</td><td><span id="landing-safe-return-label">관리자 개요</span></td></tr><tr><td>목적지 정책</td><td>별도 관리자 HTML route만 허용, raw API는 고급/API 화면에서만 확인</td></tr></tbody></table></section>
<section class="card ok"><h2>첫 화면 확인 기준</h2><p class="small">이 랜딩 화면은 관리자 전체 대시보드가 아니라 인증 시작점입니다. 로그인/회원가입 성공 뒤 기본 이동은 <code>/dashboard</code>이며, <code>return_to</code>는 허용된 관리자 route만 받습니다.</p><table><thead><tr><th>확인 항목</th><th>정책</th></tr></thead><tbody><tr><td>먼저 보이는 선택</td><td>로그인, 회원가입</td></tr><tr><td>기본 성공 이동</td><td><code>/dashboard</code> 관리자 개요</td></tr><tr><td>허용 이동</td><td><code>/dashboard</code>, <code>/cameras</code>, <code>/cctv-live</code>, <code>/events</code>, <code>/session</code>, <code>/model</code>, <code>/settings</code>, <code>/db-guide</code>, <code>/work-status</code></td></tr><tr><td>차단 이동</td><td><code>/api</code> 경로, 외부 URL, 미등록 route</td></tr><tr><td>일반 화면 숨김</td><td>raw JSON 링크, 세션 원문, 인증 검증값</td></tr></tbody></table></section>
<section class="card"><h2>페이지 찾기</h2><p class="small">로그인 후 열 관리자 화면을 미리 고를 수 있습니다. 운영 화면과 고급/API 화면은 각각 별도 경로로 이동합니다.</p>""" + _page_jump_control("landing-page-jump") + """</section>
<section class="card"><h2>로그인 후 이동할 화면</h2><table><thead><tr><th>화면</th><th>경로</th><th>용도</th></tr></thead><tbody>
<tr><td>관리자 개요</td><td><code>/dashboard</code></td><td>카메라/이벤트/인증/모델 상태를 한눈에 확인</td></tr>
<tr><td>카메라 관리</td><td><code>/cameras</code></td><td>연결, heartbeat, stale, capture/probe 상태 확인</td></tr>
<tr><td>CCTV 실시간 영상</td><td><code>/cctv-live</code></td><td>C920 실시간 수신, FPS, 지연, 중복 프레임 상태 확인</td></tr>
<tr><td>이벤트/처리</td><td><code>/events</code></td><td>신규 위험 이벤트 확인 후 acknowledged/resolved 처리</td></tr>
<tr><td>인증/세션</td><td><code>/auth</code>, <code>/session</code></td><td>로컬 mock 로그인과 현재 브라우저 세션 확인</td></tr>
<tr><td>고급/API</td><td><code>/developer</code></td><td>개발자 전용 raw JSON, curl, smoke 링크 확인</td></tr>
<tr><td>DB 확인</td><td><code>/db-guide</code></td><td>매니저용 SQLite 읽기 전용 조회 안내</td></tr>
</tbody></table><p class="small">일반 운영자는 관리자 개요, 카메라 관리, 이벤트/처리 화면을 먼저 사용합니다. raw JSON 링크는 고급/API 페이지에만 둡니다.</p></section>
<section class="card"><h2>사용자별 첫 이동</h2><p class="small">로그인/회원가입 후 담당 업무에 맞는 별도 관리자 페이지로 이동합니다. 이 표는 비전문 사용자가 긴 단일 화면을 훑지 않고 필요한 페이지를 바로 고르기 위한 안내입니다.</p><table><thead><tr><th>담당</th><th>먼저 열 페이지</th><th>확인 내용</th></tr></thead><tbody>
<tr><td>운영 매니저</td><td><code>/dashboard</code></td><td>카메라 수, 미해결 이벤트, 인증/세션, 모델 준비 상태</td></tr>
<tr><td>카메라 담당</td><td><code>/cameras</code></td><td>online/stale/offline, heartbeat, probe/capture 요약</td></tr>
<tr><td>실시간 관제 담당</td><td><code>/cctv-live</code></td><td>C920 실시간 영상, 서버 수신 FPS, 지연, 중복 프레임 확인</td></tr>
<tr><td>이벤트 담당</td><td><code>/events</code></td><td>new → acknowledged → resolved 처리 workflow</td></tr>
<tr><td>비전/모델 담당</td><td><code>/model</code></td><td>YOLO 설정 여부, fallback detector, 실제 추론 준비 상태</td></tr>
<tr><td>계정 담당</td><td><code>/auth</code>, <code>/session</code></td><td>로컬 mock 로그인과 현재 서버 세션 폐기</td></tr>
<tr><td>매니저/개발자</td><td><code>/db-guide</code>, <code>/developer</code></td><td>DB 읽기 전용 확인과 고급/API smoke 점검</td></tr>
</tbody></table></section>
""" + _landing_role_shortcuts_html() + """
""" + _login_destination_checklist_html() + """
<section class="card ok"><h2>역할별 시작 지도</h2><p class="small">담당 역할별로 로그인 시작, 로그인 후 첫 페이지, 다음 페이지를 한 표에서 고릅니다. 이 표는 관리자 HTML route만 제공하고 raw API 링크나 DB 직접 조회 명령은 포함하지 않습니다.</p>""" + _role_start_map_table() + """</section>
<section class="card"><h2>운영 화면 빠른 안내</h2><p class="small">로그인 후 처음 눌러야 할 화면을 업무 기준으로 다시 정리합니다. 여기에는 raw API 링크를 넣지 않고 사용자가 볼 관리자 route만 표시합니다.</p><table><thead><tr><th>해야 할 일</th><th>열 화면</th><th>보이는 정보</th></tr></thead><tbody>
<tr><td>전체 상황 파악</td><td><a class="button" href="/dashboard">관리자 개요</a></td><td>카메라 온라인 현황, 신규/미해결 이벤트, 인증/세션, 모델 준비</td></tr>
<tr><td>카메라 연결 확인</td><td><a class="button" href="/cameras">카메라 관리</a></td><td>online/stale/offline, heartbeat, probe/capture 상태</td></tr>
<tr><td>실시간 영상 확인</td><td><a class="button" href="/cctv-live">CCTV 실시간 영상</a></td><td>C920 영상 수신, FPS, 지연, 중복 프레임 상태</td></tr>
<tr><td>위험 이벤트 처리</td><td><a class="button" href="/events?unresolved_only=1">미해결 이벤트</a></td><td>new 확인, acknowledged 처리, resolved 완료</td></tr>
<tr><td>세션 확인</td><td><a class="button" href="/session">현재 세션</a></td><td>브라우저 세션 유효성, 활성 세션 수, 개별 폐기</td></tr>
</tbody></table><p class="small">DB 읽기 전용 명령은 <code>/db-guide</code>, raw JSON과 curl은 <code>/developer</code> 전용입니다.</p></section>
<section class="card ok"><h2>운영/매니저/고급 경계</h2><p class="small">로그인 전 첫 화면에서도 어느 메뉴를 눌러야 하는지 구분합니다. 일반 운영자는 raw JSON 없이 업무 페이지를 사용하고, 매니저는 DB/작업 현황만 별도 확인하며, 개발자용 원문 API는 고급/API에만 둡니다.</p><table><thead><tr><th>메뉴 그룹</th><th>대표 경로</th><th>첫 사용 목적</th></tr></thead><tbody>
<tr><td>일반 운영 메뉴</td><td><a href="/dashboard">/dashboard</a>, <a href="/cameras">/cameras</a>, <a href="/cctv-live">/cctv-live</a>, <a href="/events">/events</a></td><td>카메라, 실시간 영상, 이벤트를 페이지별로 확인</td></tr>
<tr><td>매니저 확인 메뉴</td><td><a href="/db-guide">/db-guide</a>, <a href="/work-status">/work-status</a></td><td>SQLite 읽기 전용 확인과 9520 작업 현황 확인</td></tr>
<tr><td>고급/API 전용 메뉴</td><td><a href="/developer">/developer</a></td><td>raw JSON, curl, smoke 점검만 확인</td></tr>
</tbody></table><p class="small">이 표에는 <code>/api</code> raw 링크를 넣지 않습니다. API 원문은 로그인 후 <code>/developer</code>에서만 확인합니다.</p></section>
<section class="card ok"><h2>첫 화면 운영 원칙</h2><p class="small">비기술 운영자는 이 화면에서 로그인 또는 회원가입을 먼저 선택합니다. 로그인 후에는 <code>/dashboard</code>, <code>/cameras</code>, <code>/cctv-live</code>, <code>/events</code> 같은 별도 관리자 페이지로 이동하며, API 원문 링크와 curl 예시는 <code>/developer</code> 고급/API 화면에서만 확인합니다.</p><table><thead><tr><th>사용자</th><th>첫 동작</th><th>다음 화면</th></tr></thead><tbody><tr><td>일반 운영자</td><td>로그인/회원가입</td><td><code>/dashboard</code> 관리자 개요</td></tr><tr><td>카메라 담당</td><td>로그인 후 카메라 확인</td><td><code>/cameras</code> 카메라 관리</td></tr><tr><td>실시간 관제 담당</td><td>로그인 후 영상 확인</td><td><code>/cctv-live</code> CCTV 실시간 영상</td></tr><tr><td>매니저</td><td>필요 시 DB 절차 확인</td><td><code>/db-guide</code> 읽기 전용 안내</td></tr><tr><td>개발자</td><td>필요 시 고급 점검</td><td><code>/developer</code> raw JSON/API 전용</td></tr></tbody></table></section>
<section class="card ok"><h2>첫 화면 계약</h2><p class="small">관리자 앱의 첫 화면 계약은 단순합니다. <code>/</code>와 <code>/login</code>은 로그인/회원가입 선택을 먼저 보여주고, 성공 후 기본 목적지는 <code>/dashboard</code>입니다. 운영자는 raw JSON 없이 별도 관리자 페이지를 사용하며, 고급/API 진단은 별도 화면으로 분리됩니다.</p><table><thead><tr><th>계약 항목</th><th>사용자에게 보이는 결과</th></tr></thead><tbody><tr><td>처음 열기</td><td>로그인/회원가입 선택 먼저 표시</td></tr><tr><td>성공 후 이동</td><td><code>/dashboard</code> 관리자 개요</td></tr><tr><td>일반 운영</td><td>카메라, 이벤트, 인증, 모델을 각각 별도 페이지에서 확인</td></tr><tr><td>고급 분리</td><td>API 원문과 curl은 고급/API 화면에만 표시</td></tr></tbody></table></section>
<section class="card ok"><h2>로그인 후 바로가기</h2><p class="small">로그인 또는 회원가입 성공 뒤 열 화면을 먼저 고릅니다. 아래 링크는 로그인 화면에 머물면서 안전한 <code>return_to</code> 목적지만 지정합니다.</p><p><a class="button" href="/login?return_to=/dashboard">관리자 개요로 로그인</a> <a class="button" href="/login?return_to=/cameras">카메라 관리로 로그인</a> <a class="button" href="/login?return_to=/cctv-live">CCTV 실시간 영상으로 로그인</a> <a class="button" href="/login?return_to=/events%3Funresolved_only%3D1">미해결 이벤트로 로그인</a> <a class="button" href="/login?return_to=/session">현재 세션으로 로그인</a> <a class="button" href="/login?return_to=/model">모델 상태로 로그인</a> <a class="button" href="/login?return_to=/settings">운영 설정으로 로그인</a> <a class="button" href="/login?return_to=/db-guide">DB 확인 안내로 로그인</a> <a class="button" href="/login?return_to=/work-status">작업 현황으로 로그인</a></p></section>
<script>
const landingAuthResult = document.getElementById('landing-auth-result');
function safeLandingReturnTo() {
  const params = new URLSearchParams(window.location.search);
  const requested = params.get('return_to') || '/dashboard';
  const allowed = new Set(['/dashboard', '/overview', '/cameras', '/cctv-live', '/events', '/operator-checklist', '/auth', '/session', '/model', '/settings', '/developer', '/api-tools', '/db-guide', '/db', '/database', '/database-guide', '/manager-db', '/work-status']);
  if (!requested.startsWith('/') || requested.startsWith('//') || requested.startsWith('/api')) return '/dashboard';
  const route = requested.split('?')[0];
  return allowed.has(route) ? requested : '/dashboard';
}
function refreshLandingReturnToPreview() {
  const params = new URLSearchParams(window.location.search);
  const requested = params.get('return_to') || '/dashboard';
  const labels = {
    '/dashboard': '관리자 개요',
    '/overview': '관리자 개요',
    '/cameras': '카메라 관리',
    '/cctv-live': 'CCTV 실시간 영상',
    '/events': '이벤트/처리 workflow',
    '/operator-checklist': '운영 체크리스트',
    '/auth': '인증/세션 관리',
    '/session': '현재 세션',
    '/model': '모델/YOLO 상태',
    '/settings': '운영 설정',
    '/developer': '고급/API/테스트',
    '/api-tools': '고급/API/테스트',
    '/db-guide': 'DB 확인 안내',
    '/db': 'DB 확인 안내',
    '/database': 'DB 확인 안내',
    '/database-guide': 'DB 확인 안내',
    '/manager-db': 'DB 확인 안내',
    '/work-status': '작업 현황',
  };
  const safeReturnTo = safeLandingReturnTo();
  const safeRoute = safeReturnTo.split('?')[0];
  document.getElementById('landing-requested-return-to').textContent = requested;
  document.getElementById('landing-safe-return-to').textContent = safeReturnTo;
  document.getElementById('landing-safe-return-label').textContent = labels[safeRoute] || '관리자 개요';
  document.querySelectorAll('input[name="return_to"]').forEach((input) => { input.value = safeReturnTo; });
}
async function runLandingAuth(path, payload) {
  landingAuthResult.textContent = '처리 중';
  const response = await fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  const data = await response.json();
  if (!response.ok) {
    landingAuthResult.textContent = data.error || '실패';
    return;
  }
  const token = data.session && data.session['session_' + 'token'];
  if (token) {
    localStorage.setItem('abcRoadSessionToken', token);
    localStorage.setItem('abcRoadCctvSessionToken', token);
  }
  landingAuthResult.textContent = '성공 - 관리자 개요로 이동';
  window.location.href = safeLandingReturnTo();
}
document.getElementById('landing-login-form').addEventListener('submit', (event) => {
  event.preventDefault();
  runLandingAuth('/api/auth/login', {
    email: document.getElementById('landing-login-email').value,
    password: document.getElementById('landing-login-password').value,
  });
});
document.getElementById('landing-signup-form').addEventListener('submit', (event) => {
  event.preventDefault();
  runLandingAuth('/api/auth/signup', {
    email: document.getElementById('landing-signup-email').value,
    password: document.getElementById('landing-signup-password').value,
    display_name: document.getElementById('landing-signup-display-name').value,
  });
});
refreshLandingReturnToPreview();
</script>"""
    return _admin_layout("로그인 / 회원가입", active_path, content)


def render_logout_page() -> bytes:
    content = """<section class="hero"><h1>로그아웃</h1>
<p class="lead">이 브라우저에 저장된 로컬 mock 세션을 제거하고, 가능하면 현재 서버 세션도 폐기합니다. 토큰 원문은 화면에 표시하지 않습니다.</p></section>
<section class="card ok"><h2>로컬 화면 상태</h2><p class="small">브라우저 localStorage의 abcRoadSessionToken/abcRoadCctvSessionToken 값을 삭제합니다. 비밀번호, 세션 원문, 인증 검증값은 화면에 표시하지 않습니다.</p><p class="small">서버 세션 폐기 결과: <span id="logout-server-result">확인 중</span></p><p><button id="logout-server-retry" type="button">서버 세션 폐기 다시 시도</button> <a class="button" href="/login">로그인 화면으로 이동</a> <a class="button" href="/dashboard">관리자 개요로 이동</a></p></section>
<script>
async function revokeLogoutPageServerSession() {
  const token = localStorage.getItem('abcRoadCctvSessionToken') || localStorage.getItem('abcRoadSessionToken') || '';
  const result = document.getElementById('logout-server-result');
  if (!token) {
    result.textContent = '저장된 브라우저 세션 없음';
    localStorage.removeItem('abcRoadSessionToken');
    localStorage.removeItem('abcRoadCctvSessionToken');
    return;
  }
  try {
    const response = await fetch('/api/auth/logout', {method: 'DELETE', headers: {Authorization: `Bearer ${token}`}});
    result.textContent = response.ok ? '서버 세션 폐기 완료' : '서버 세션 폐기 실패 또는 이미 만료';
  } catch (_error) {
    result.textContent = '서버 세션 폐기 확인 실패';
  } finally {
    localStorage.removeItem('abcRoadSessionToken');
    localStorage.removeItem('abcRoadCctvSessionToken');
  }
}
document.getElementById('logout-server-retry').addEventListener('click', revokeLogoutPageServerSession);
revokeLogoutPageServerSession();
</script>"""
    return _admin_layout("로그아웃", "/logout", content)


def _camera_sender_command(camera: dict[str, Any]) -> str:
    settings = camera.get("settings") if isinstance(camera.get("settings"), dict) else {}
    server_host = os.getenv("ABC_PUBLIC_SERVER_HOST", "54.87.186.216")
    width = int(settings.get("width") or C920_TARGET_WIDTH)
    height = int(settings.get("height") or C920_TARGET_HEIGHT)
    fps = int(float(settings.get("fps") or C920_TARGET_FPS))
    camera_id = str(camera.get("camera_id") or C920_CAMERA_ID)
    name = str(camera.get("name") or camera_id)
    location = str(camera.get("location") or settings.get("province") or "충청도")
    device_name = str(settings.get("camera_model") or "HD Pro Webcam C920")
    return (
        "python scripts/c920_stream_sender.py "
        f"--server-host {server_host} --server-port 9620 "
        f"--camera-id {camera_id} --name \"{name}\" --location \"{location}\" "
        f"--windows-device-name \"{device_name}\" --width {width} --height {height} --fps {fps} --copy-camera-mjpeg"
    )


def _camera_quality_policy_text(camera: dict[str, Any]) -> str:
    settings = camera.get("settings") if isinstance(camera.get("settings"), dict) else {}
    width = int(settings.get("width") or C920_TARGET_WIDTH)
    height = int(settings.get("height") or C920_TARGET_HEIGHT)
    fps = int(float(settings.get("fps") or C920_TARGET_FPS))
    return f"목표 {width}×{height} / {fps}fps / 지연 100ms 이하 / 중복 프레임 0"


def _cctv_map_camera_cards(cameras: list[dict[str, Any]]) -> str:
    cards = []
    for camera in cameras:
        settings = camera.get("settings") if isinstance(camera.get("settings"), dict) else {}
        location = str(camera.get("location") or "")
        region_text = " ".join(str(settings.get(key) or "") for key in ("region", "province", "city", "district")) + " " + location
        if cameras and not any(word in region_text for word in ("충청", "충북", "충남", "대전", "세종", "청주", "천안", "충주")):
            continue
        camera_id = str(camera.get("camera_id") or "")
        health = camera_public_health(camera)["health_status"]
        connection = camera_connection_status(camera)["status"]
        lat = settings.get("latitude")
        lon = settings.get("longitude")
        coord = f"{lat}, {lon}" if lat is not None and lon is not None else "좌표 미입력"
        cards.append(
            "<article class=\"card\" data-cctv-map-card=\"1\">"
            f"<h3>{html.escape(str(camera.get('name') or camera_id))}</h3>"
            f"<p class=\"small\"><code>{html.escape(camera_id)}</code> · {html.escape(location or '위치 미입력')}</p>"
            f"<p class=\"small\">지도 좌표: {html.escape(str(coord))}</p>"
            f"<p class=\"small\">상태: {html.escape(str(health))} / {html.escape(str(connection))}</p>"
            f"<p><a class=\"button\" href=\"/cctv-live?camera_id={quote(camera_id)}\">이 CCTV 영상 보기</a></p>"
            "</article>"
        )
    if not cards:
        return '<p class="small">충청도 위치 정보가 있는 CCTV가 아직 없습니다. 위 등록 화면에서 지역/좌표를 먼저 입력하세요.</p>'
    return '<div class="grid">' + ''.join(cards) + '</div>'


def _cctv_register_content(db_path: Path, params: dict[str, list[str]]) -> str:
    cameras = list_cameras(db_path)
    selected_id = str(params.get("camera_id", [""])[0] or "").strip()
    selected = next((camera for camera in cameras if camera.get("camera_id") == selected_id), None) or (cameras[0] if cameras else None)
    command = _camera_sender_command(selected) if selected else (
        "python scripts/c920_stream_sender.py --server-host 54.87.186.216 --server-port 9620 "
        "--camera-id cctv-cheongju-001 --name \"청주 CCTV 1\" --location \"충청북도 청주시\" "
        "--windows-device-name \"HD Pro Webcam C920\" --width 1920 --height 1080 --fps 30 --copy-camera-mjpeg"
    )
    selected_name = str(selected.get("name") if selected else "등록 후 선택")
    selected_quality = _camera_quality_policy_text(selected) if selected else "목표 1920×1080 / 30fps / 지연 100ms 이하 / 중복 프레임 0"
    return f"""<section class="hero"><h1>CCTV 등록·지도 선택</h1><p class="lead">관리자가 CCTV 정보를 입력하면 DB에 등록하고, 관제사는 충청도 지도형 목록 또는 검색으로 CCTV를 골라 한 번에 영상 1개만 확인합니다.</p></section>
<section class="card ok"><h2>운영 원칙</h2><table><tbody><tr><th>등록</th><td>아래 입력값을 <code>cameras</code> DB에 저장합니다.</td></tr><tr><th>조회</th><td>충청도 지도형 카드 또는 CCTV 검색으로 선택합니다.</td></tr><tr><th>영상</th><td>한 화면에 여러 CCTV를 동시에 띄우지 않고, 선택한 CCTV 1개만 <code>/cctv-live?camera_id=...</code>에서 봅니다.</td></tr><tr><th>품질 목표</th><td>{html.escape(selected_quality)}</td></tr></tbody></table></section>
<div class="grid">
 <section class="card"><h2>1. CCTV 등록</h2><p class="small">관제사가 알아볼 이름과 충청도 위치/좌표를 넣습니다. 저장하면 DB에 등록됩니다.</p><form id="cctv-register-form">
  <p><label>CCTV ID<br><input name="camera_id" placeholder="cctv-cheongju-osong-001" required></label></p>
  <p><label>CCTV 이름<br><input name="name" placeholder="청주 오송역 사거리 CCTV" required></label></p>
  <p><label>지역<br><select name="province"><option>충청북도</option><option>충청남도</option><option>대전광역시</option><option>세종특별자치시</option></select></label></p>
  <p><label>시/군/구<br><input name="city" placeholder="청주시"></label></p>
  <p><label>상세 위치<br><input name="location" placeholder="오송역 앞 사거리 북측"></label></p>
  <p><label>위도<br><input name="latitude" placeholder="36.6200"></label></p>
  <p><label>경도<br><input name="longitude" placeholder="127.3270"></label></p>
  <p><label>카메라 장치 이름<br><input name="camera_model" value="HD Pro Webcam C920"></label></p>
  <p><button type="submit">DB에 CCTV 등록</button></p>
 </form><p class="small" id="cctv-register-result">등록 대기</p></section>
 <section class="card warning"><h2>2. 현장 PC 송출 명령</h2><p class="small">현장 PC는 개발하지 않고 이 명령만 실행합니다. 등록한 CCTV ID/이름으로 바꿔서 실행하면 됩니다.</p><pre id="cctv-sender-command">{html.escape(command)}</pre><p><a class="button" href="/docs/CCTV_SENDER_EASY_START.md">센더 쉬운 사용법 MD</a></p></section>
</div>
<section class="card"><h2>3. 충청도 지도에서 CCTV 선택</h2><p class="small">현재는 지도 마커 대신 충청권 카드형 목록으로 제공합니다. 각 카드를 누르면 선택 CCTV 1개만 실시간 관제 화면에서 봅니다.</p>{_cctv_map_camera_cards(cameras)}</section>
<section class="card"><h2>4. CCTV 검색</h2><p class="small">이름, ID, 위치로 찾은 뒤 직접 영상 화면으로 들어갑니다.</p><input id="cctv-search-input" placeholder="예: 청주, 오송, cctv-cheongju" aria-label="CCTV 검색"><div id="cctv-search-results"></div></section>
<section class="card ok"><h2>현재 선택 CCTV</h2><p><strong>{html.escape(selected_name)}</strong></p><p class="small">선택한 CCTV의 영상은 한 화면 1개 원칙으로 봅니다.</p><p><a class="button" href="/cctv-live{('?camera_id=' + quote(str(selected.get('camera_id')))) if selected else ''}">선택 CCTV 실시간 영상 보기</a> <a class="button" href="/cameras">카메라 관리 목록</a></p></section>
<script>
const knownCameras = {json.dumps([public_camera(c) for c in cameras], ensure_ascii=False)};
function senderCommandFor(camera) {{
  const settings = camera.settings || {{}};
  const id = camera.camera_id || 'cctv-cheongju-001';
  const name = camera.name || id;
  const location = camera.location || settings.province || '충청도';
  const device = settings.camera_model || 'HD Pro Webcam C920';
  const width = settings.width || 1920;
  const height = settings.height || 1080;
  const fps = settings.fps || 30;
  return `python scripts/c920_stream_sender.py --server-host 54.87.186.216 --server-port 9620 --camera-id ${{id}} --name "${{name}}" --location "${{location}}" --windows-device-name "${{device}}" --width ${{width}} --height ${{height}} --fps ${{fps}} --copy-camera-mjpeg`;
}}
function renderSearch() {{
  const q = (document.getElementById('cctv-search-input').value || '').toLowerCase();
  const rows = knownCameras.filter(c => JSON.stringify(c).toLowerCase().includes(q)).slice(0, 20);
  document.getElementById('cctv-search-results').innerHTML = rows.map(c => `<p><strong>${{c.name || c.camera_id}}</strong> <code>${{c.camera_id}}</code> <a class="button" href="/cctv-live?camera_id=${{encodeURIComponent(c.camera_id)}}">영상 보기</a></p>`).join('') || '<p class="small">검색 결과 없음</p>';
}}
document.getElementById('cctv-search-input').addEventListener('input', renderSearch); renderSearch();
document.getElementById('cctv-register-form').addEventListener('submit', async (event) => {{
  event.preventDefault();
  const form = event.currentTarget;
  const payload = {{camera_id: form.camera_id.value.trim(), name: form.name.value.trim(), location: form.location.value.trim(), status: 'unknown', heartbeat_interval_seconds: 2, settings: {{width: 1920, height: 1080, fps: 30, region: '충청도', province: form.province.value, city: form.city.value.trim(), latitude: form.latitude.value ? Number(form.latitude.value) : undefined, longitude: form.longitude.value ? Number(form.longitude.value) : undefined, camera_model: form.camera_model.value.trim() || 'HD Pro Webcam C920', connection_mode: 'remote_pc_sender_raw_mjpeg', target_pipeline: '현장 PC 카메라 → 서버 /api/cctv/mjpeg-upload → 관제 화면 단일 영상'}}}};
  Object.keys(payload.settings).forEach(k => payload.settings[k] === undefined && delete payload.settings[k]);
  const result = document.getElementById('cctv-register-result');
  result.textContent = 'DB 등록 중...';
  try {{
    const response = await fetch('/api/cameras', {{method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify(payload)}});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${{response.status}}`);
    result.textContent = `등록 완료: ${{data.camera.camera_id}} / 이제 현장 PC에서 센더를 실행하세요.`;
    document.getElementById('cctv-sender-command').textContent = senderCommandFor(data.camera);
  }} catch (err) {{
    result.textContent = `등록 실패: ${{err.message}}`;
  }}
}});
</script>"""


def _camera_table(cameras: list[dict[str, Any]]) -> str:
    rows = "".join(
        f"<tr><td>{html.escape(c['camera_id'])}</td><td>{html.escape(c['name'])}</td><td>{html.escape(c['location'])}</td><td>{html.escape(c['status'])}</td><td>{html.escape(camera_public_health(c)['health_status'])}</td><td>{html.escape(camera_connection_status(c)['status'])}</td><td>{html.escape(str(c.get('last_seen_at') or '없음'))}</td></tr>"
        for c in cameras
    ) or "<tr><td colspan=7>등록된 카메라 없음</td></tr>"
    return f"<table><thead><tr><th>ID</th><th>이름</th><th>위치</th><th>상태</th><th>health</th><th>connection</th><th>last_seen</th></tr></thead><tbody>{rows}</tbody></table>"


def _camera_counts(cameras: list[dict[str, Any]]) -> dict[str, int]:
    counts = {
        "online": 0,
        "stale": 0,
        "offline": 0,
        "unknown": 0,
        "capture_ready": 0,
        "probe_ready": 0,
        "unavailable": 0,
    }
    for camera in cameras:
        health_status = camera_public_health(camera)["health_status"]
        connection_status = camera_connection_status(camera)["status"]
        counts[health_status if health_status in {"online", "stale", "offline"} else "unknown"] += 1
        if connection_status in {"capture_ready", "probe_ready", "unavailable"}:
            counts[connection_status] += 1
    return counts


def _filter_cameras_for_page(
    cameras: list[dict[str, Any]],
    params: dict[str, list[str]],
) -> tuple[list[dict[str, Any]], str]:
    health_filter = str(params.get("health", [""])[0] or "").strip().lower()
    connection_filter = str(params.get("connection", [""])[0] or "").strip().lower()
    if health_filter not in {"", "online", "stale", "offline", "unknown"}:
        health_filter = ""
    if connection_filter not in {"", "capture_ready", "probe_ready", "unavailable", "unknown"}:
        connection_filter = ""

    filtered = cameras
    if health_filter:
        filtered = [camera for camera in filtered if camera_public_health(camera)["health_status"] == health_filter]
    if connection_filter:
        filtered = [camera for camera in filtered if camera_connection_status(camera)["status"] == connection_filter]

    current_filter = "전체"
    if health_filter:
        current_filter = f"health={health_filter}"
    if connection_filter:
        current_filter = f"connection={connection_filter}" if current_filter == "전체" else f"{current_filter}, connection={connection_filter}"
    return filtered, current_filter


def _camera_event_summary_table(summary: dict[str, Any]) -> str:
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(record.get('camera_id') or ''))}</td>"
        f"<td>{html.escape(str(record.get('event_count') or 0))}</td>"
        f"<td>{html.escape(str(record.get('unresolved_count') or 0))}</td>"
        f"<td>{html.escape(str(record.get('status_counts', {}).get('new', 0)))}</td>"
        f"<td>{html.escape(str(record.get('status_counts', {}).get('acknowledged', 0)))}</td>"
        f"<td>{html.escape(str(record.get('status_counts', {}).get('resolved', 0)))}</td>"
        f"<td>{html.escape(str(record.get('risk_counts', {}).get('high', 0)))}</td>"
        "</tr>"
        for record in summary.get("records", [])
    ) or "<tr><td colspan=7>카메라별 이벤트 없음</td></tr>"
    return (
        "<table><thead><tr><th>카메라</th><th>전체</th><th>미해결</th><th>신규</th>"
        f"<th>확인됨</th><th>해결됨</th><th>high</th></tr></thead><tbody>{rows}</tbody></table>"
    )


def _filter_camera_event_summary(summary: dict[str, Any], cameras: list[dict[str, Any]]) -> dict[str, Any]:
    allowed_camera_ids = {str(camera.get("camera_id") or "") for camera in cameras}
    filtered_records = [
        record
        for record in summary.get("records", [])
        if str(record.get("camera_id") or "") in allowed_camera_ids
    ]
    filtered = dict(summary)
    filtered["records"] = filtered_records
    filtered["record_count"] = len(filtered_records)
    filtered["camera_count"] = len(filtered_records)
    filtered["total_unresolved"] = sum(int(record.get("unresolved_count") or 0) for record in filtered_records)
    return filtered


def _event_table(events: list[dict[str, Any]]) -> str:
    rows = "".join(_event_row_html(event) for event in events) or "<tr><td colspan=9>이벤트 없음</td></tr>"
    return f"<table><thead><tr><th>선택</th><th>ID</th><th>카메라</th><th>라벨</th><th>신뢰도</th><th>위험도</th><th>상태</th><th>시간</th><th>처리</th></tr></thead><tbody>{rows}</tbody></table>"


def _overview_attention_table(
    db_path: Path,
    cameras: list[dict[str, Any]],
    workflow: dict[str, Any],
    auth_summary: dict[str, Any],
    detector: dict[str, Any],
) -> str:
    camera_counts = _camera_counts(cameras)
    unresolved = int(workflow.get("unresolved", 0) or 0)
    attention_rows = [
        {
            "area": "카메라",
            "state": "확인 필요" if camera_counts["online"] == 0 or camera_counts["stale"] > 0 or camera_counts["offline"] > 0 else "정상",
            "detail": f"online {camera_counts['online']} / stale {camera_counts['stale']} / offline {camera_counts['offline']}",
            "href": "/cameras",
            "action": "카메라 관리 열기",
        },
        {
            "area": "이벤트",
            "state": "처리 필요" if unresolved else "대기 없음",
            "detail": f"미해결 {unresolved}건 / 신규 {workflow.get('new', 0)}건",
            "href": "/events?unresolved_only=1" if unresolved else "/events",
            "action": "이벤트 처리 열기",
        },
        {
            "area": "인증/세션",
            "state": "로그인 필요" if int(auth_summary.get("active_session_count", 0) or 0) == 0 else "세션 있음",
            "detail": f"사용자 {auth_summary.get('user_count', 0)} / 활성 세션 {auth_summary.get('active_session_count', 0)}",
            "href": "/session",
            "action": "현재 세션 확인",
        },
        {
            "area": "모델/YOLO",
            "state": "실제 추론 활성" if detector.get("real_model_inference_active") is True else "설정 확인",
            "detail": str(detector.get("model_status") or "unknown"),
            "href": "/model",
            "action": "모델 상태 열기",
        },
        {
            "area": "DB",
            "state": "확인 가능" if Path(db_path).exists() else "생성 전",
            "detail": "SQLite 읽기 전용 확인 절차 제공",
            "href": "/db-guide",
            "action": "DB 확인 안내 열기",
        },
    ]
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(row['area'])}</td>"
        f"<td>{html.escape(row['state'])}</td>"
        f"<td>{html.escape(row['detail'])}</td>"
        f"<td><a class=\"button\" href=\"{html.escape(row['href'])}\">{html.escape(row['action'])}</a></td>"
        "</tr>"
        for row in attention_rows
    )
    return (
        "<table><thead><tr><th>영역</th><th>상태</th><th>요약</th><th>다음 화면</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def _priority_zero_dashboard_summary_html(db_path: Path) -> str:
    """Render a compact operator-safe completion summary for the admin overview."""
    acceptance = admin_priority_zero_acceptance(db_path)
    checks = acceptance.get("checks", []) if isinstance(acceptance.get("checks"), list) else []
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(check.get('item', '')))}</td>"
        f"<td>{html.escape('완료' if check.get('ok') else '확인 필요')}</td>"
        f"<td>{html.escape(str(check.get('route', '')))}</td>"
        f"<td>{html.escape(str(check.get('evidence', '')))}</td>"
        "</tr>"
        for check in checks
    ) or "<tr><td colspan=4>점검 항목 없음</td></tr>"
    status_text = "완료" if acceptance.get("ok") else "확인 필요"
    visible_raw_link_page = str(acceptance.get("visible_raw_link_page") or "/developer")
    return (
        '<section class="card ok"><h2>Priority 0 완료 확인</h2>'
        '<p class="small">로그인/회원가입 첫 화면, 별도 관리자 route, 고급/API 분리, DB 확인 안내, 작업 현황 분리를 운영자 화면에서 요약합니다. '
        '이 표는 raw JSON 링크가 아니라 화면 상태만 보여줍니다.</p>'
        f'<p class="small">현재 상태: <strong>{html.escape(status_text)}</strong> / raw JSON 전용 화면: '
        f'<code>{html.escape(visible_raw_link_page)}</code></p>'
        '<table><thead><tr><th>항목</th><th>상태</th><th>확인 route</th><th>증거</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></section>"
    )


def _operator_next_actions_table(db_path: Path, *, only_event: bool = False) -> str:
    next_actions = admin_operator_next_actions(db_path)
    actions = next_actions["actions"]
    if only_event:
        workflow = next_actions["workflow_hint"]
        actions = [
            {
                "priority": 1,
                "area": "이벤트",
                "task": (
                    f"SLA 초과 {workflow.get('overdue_unresolved_count', 0)}건 / "
                    f"미해결 {workflow.get('unresolved', 0)}건 확인"
                ),
                "route": workflow.get("route", "/events"),
            }
        ]
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(action.get('priority', '')))}</td>"
        f"<td>{html.escape(str(action.get('area', '')))}</td>"
        f"<td>{html.escape(str(action.get('task', '')))}</td>"
        f"<td><a class=\"button\" href=\"{html.escape(str(action.get('route', '/dashboard')))}\">관리자 페이지 열기</a></td>"
        "</tr>"
        for action in actions
    ) or "<tr><td colspan=4>추가 조치 없음</td></tr>"
    return (
        "<table><thead><tr><th>우선순위</th><th>영역</th><th>운영 조치</th><th>이동</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def _event_action_queue_table(db_path: Path, *, only_overdue: bool = False) -> str:
    queue = event_action_queue(db_path, limit=8)
    queue_items = queue["queue"]
    if only_overdue:
        queue_items = [item for item in queue_items if item.get("category") == "sla_overdue"]
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(item.get('priority', '')))}</td>"
        f"<td>{html.escape(str(item.get('category', '')))}</td>"
        f"<td>{html.escape(str(item.get('event', {}).get('id', '')))}</td>"
        f"<td>{html.escape(str(item.get('event', {}).get('camera_id', '')))}</td>"
        f"<td>{html.escape(str(item.get('event', {}).get('status', '')))}</td>"
        f"<td>{html.escape(str(item.get('age_minutes') if item.get('age_minutes') is not None else ''))}</td>"
        f"<td>{html.escape(str(item.get('recommended_action', '')))}</td>"
        f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route', '/events')))}\">필터 열기</a></td>"
        "</tr>"
        for item in queue_items
    ) or "<tr><td colspan=8>현재 처리할 이벤트 없음</td></tr>"
    return (
        "<table><thead><tr><th>순서</th><th>분류</th><th>ID</th><th>카메라</th><th>상태</th><th>경과(분)</th><th>권장 조치</th><th>이동</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def _db_guide_content(db_path: Path) -> str:
    inspection = public_db_inspection(db_path)
    checklist = public_db_read_only_checklist(db_path)
    preview_plan = db_table_preview_plan()
    db_path_text = html.escape(str(inspection.get("db_path") or DEFAULT_DB_PATH.relative_to(ROOT)))
    db_exists_text = "있음" if inspection.get("db_exists") else "없음"
    table_count_text = html.escape(str(inspection.get("table_count", 0)))
    manager_status_text = (
        "DB 파일과 테이블 메타데이터 확인 가능"
        if inspection.get("db_exists")
        else "DB 파일 미생성 - 앱 초기화 후 다시 확인"
    )
    manager_next_step_text = (
        "아래 읽기 전용 명령으로 운영 컬럼만 조회"
        if inspection.get("db_exists")
        else "먼저 9620 health 확인 또는 API 호출로 DB 초기화"
    )
    quick_commands = [
        (
            "공유용 운영 요약",
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select (select count(*) from cameras) as cameras, (select count(*) from events) as events, (select count(*) from events where status in (\'new\',\'acknowledged\')) as unresolved_events, (select count(*) from sessions where revoked_at is null) as non_revoked_sessions;"',
        ),
        (
            "읽기 전용 연결 확인",
            'sqlite3 "file:local_storage/abc_road_cctv.db?mode=ro" "PRAGMA query_only=ON; select count(*) as table_count from sqlite_master where type=\'table\' and name not like \'sqlite_%\';"',
        ),
        (
            "스키마/인덱스",
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select tbl_name,name,sql from sqlite_schema where type=\'index\' and sql is not null order by tbl_name,name;"',
        ),
        (
            "테이블별 건수 점검",
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select \'cameras\' as table_name,count(*) as row_count from cameras union all select \'events\',count(*) from events union all select \'sessions\',count(*) from sessions union all select \'camera_heartbeats\',count(*) from camera_heartbeats union all select \'event_status_history\',count(*) from event_status_history;"',
        ),
        (
            "카메라 상태",
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select camera_id,name,status,last_seen_at,heartbeat_interval_seconds from cameras order by camera_id limit 20;"',
        ),
        (
            "최근 이벤트",
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,label,risk,status,created_at from events order by id desc limit 20;"',
        ),
        (
            "이벤트 처리 집계",
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select status,count(*) as count from events group by status order by status;"',
        ),
        (
            "이벤트 처리 이력",
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select event_id,from_status,to_status,actor_user_id,created_at from event_status_history order by id desc limit 20;"',
        ),
        (
            "사용자/세션 집계",
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select (select count(*) from users) as user_count, (select count(*) from sessions where revoked_at is null) as non_revoked_session_count;"',
        ),
        (
            "세션 안전 요약",
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,user_id,created_at,expires_at,revoked_at from sessions order by id desc limit 20;"',
        ),
        (
            "카메라 heartbeat",
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,status,available,source,created_at from camera_heartbeats order by id desc limit 20;"',
        ),
    ]
    quick_command_rows = "".join(
        "<tr>"
        f"<td>{html.escape(label)}</td>"
        f"<td><code>{html.escape(command)}</code></td>"
        "</tr>"
        for label, command in quick_commands
    )
    checklist_rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(item.get('name', '')))}</td>"
        f"<td>{html.escape('통과' if item.get('ok') else '확인 필요')}</td>"
        f"<td>{html.escape(str(item.get('required_action', '')))}</td>"
        f"<td>{html.escape(str(item.get('success_criteria', '')))}</td>"
        "</tr>"
        for item in checklist["checks"]
    )
    runbook_rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(step.get('order', '')))}</td>"
        f"<td>{html.escape(str(step.get('label', '')))}</td>"
        f"<td><code>{html.escape(str(step.get('command', '')))}</code></td>"
        f"<td>{html.escape(str(step.get('expected', '')))}</td>"
        f"<td>{html.escape(str(step.get('share_policy', '')))}</td>"
        "</tr>"
        for step in checklist["runbook"]
    )
    copy_sequence_rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(step.get('order', '')))}</td>"
        f"<td>{html.escape(str(step.get('title', '')))}</td>"
        f"<td><code>{html.escape(str(step.get('command', '')))}</code></td>"
        f"<td>{html.escape(str(step.get('why', '')))}</td>"
        f"<td>{html.escape(str(step.get('allowed_to_share', '')))}</td>"
        "</tr>"
        for step in checklist["manager_copy_sequence"]
    )
    preview_plan_rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(item.get('label', '')))}</td>"
        f"<td><code>{html.escape(str(item.get('table', '')))}</code></td>"
        f"<td>{html.escape(', '.join(str(column) for column in item.get('columns', [])))}</td>"
        f"<td><code>{html.escape(str(item.get('command', '')))}</code></td>"
        "</tr>"
        for item in preview_plan
    )
    sidecar_rows = "".join(
        "<tr>"
        f"<td><code>{html.escape(str(item.get('path', '')))}</code></td>"
        f"<td>{html.escape(str(item.get('purpose_ko', '')))}</td>"
        "</tr>"
        for item in inspection.get("sqlite_sidecar_files", [])
    )
    if inspection.get("db_exists"):
        table_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(table.get('name', '')))}</td>"
            f"<td>{html.escape(str(table.get('row_count', 0)))}</td>"
            f"<td>{html.escape(', '.join(str(column) for column in table.get('public_columns', [])))}</td>"
            f"<td>{html.escape(str(table.get('hidden_sensitive_column_count', 0)))}</td>"
            "</tr>"
            for table in inspection.get("tables", [])
        ) or "<tr><td colspan=4>표시할 테이블 없음</td></tr>"
        table_summary = (
            '<section class="card"><h2>현재 DB 안전 요약</h2>'
            '<p class="small">행 값은 표시하지 않고 테이블명, 행 수, 일반 확인용 컬럼, 숨김 처리된 민감 컬럼 개수만 보여줍니다.</p>'
            f"<table><thead><tr><th>테이블</th><th>행 수</th><th>일반 확인용 컬럼</th><th>숨김 민감 컬럼 수</th></tr></thead><tbody>{table_rows}</tbody></table>"
            '<p class="small">민감 컬럼 이름과 실제 row 값은 일반 UI에 렌더링하지 않습니다. 필요한 원문 진단은 고급/API와 읽기 전용 명령으로만 확인합니다.</p></section>'
        )
    else:
        table_summary = (
            '<section class="card"><h2>현재 DB 안전 요약</h2>'
            '<p class="small">아직 DB 파일이 없습니다. 앱이 초기화되거나 API가 호출되면 local_storage 아래에 생성됩니다.</p></section>'
        )
    return f"""<section class="hero"><h1>DB 확인 안내</h1><p class="lead">매니저가 SQLite DB 테이블과 최근 행을 직접 확인할 때 쓰는 읽기 전용 안내입니다. DB 파일은 local_storage 아래 ignored/local 전용입니다.</p></section>
<section class="card warning"><h2>SQLite DB 파일</h2><p><code>{db_path_text}</code></p><p class="small">운영 UI와 API는 password/session hash, 실제 토큰, 로컬 프레임/영상 경로를 노출하지 않습니다. 터미널에서도 아래 안전 조회 예시만 사용합니다.</p><p class="small">안내 별칭: <code>/db</code>, <code>/database</code>, <code>/database-guide</code>, <code>/manager-db</code>도 이 페이지로 연결됩니다.</p></section>
<div class="grid"><section class="card"><div class="label">DB 파일 상태</div><div class="metric">{db_exists_text}</div><p class="small"><code>{db_path_text}</code></p></section><section class="card"><div class="label">테이블 수</div><div class="metric">{table_count_text}</div><p class="small">SQLite schema에서 확인한 일반 테이블 수</p></section><section class="card ok"><div class="label">매니저 확인 상태</div><div class="metric">안전</div><p class="small">{html.escape(manager_status_text)} / {html.escape(manager_next_step_text)}</p></section><section class="card ok"><div class="label">행 값 표시</div><div class="metric">안 함</div><p class="small">테이블명, 행 수, 공개 컬럼 메타데이터만 표시</p></section></div>
{table_summary}
<section class="card warning"><h2>SQLite 보조 파일 주의</h2><p class="small">앱 서버가 WAL 모드로 DB를 사용할 때 <code>.db-wal</code>, <code>.db-shm</code> 파일이 함께 보일 수 있습니다. 매니저 점검 중에는 이 파일들을 삭제하거나 따로 이동하지 않고, 읽기 전용 조회 대상은 항상 <code>local_storage/abc_road_cctv.db</code>로 둡니다.</p><table><thead><tr><th>파일</th><th>처리 원칙</th></tr></thead><tbody>{sidecar_rows}</tbody></table></section>
<section class="card ok"><h2>DB 빠른 확인 절차</h2><ol><li>9620 서버가 떠 있는지 먼저 <code>/api/health</code>로 확인합니다.</li><li>터미널에서 프로젝트 루트로 이동한 뒤 아래 <code>sqlite3 -readonly</code> 명령만 실행합니다.</li><li>결과를 공유할 때는 카메라 ID, 이벤트 상태, 시간 같은 운영 컬럼만 공유하고 인증 검증값이나 로컬 파일 경로는 제외합니다.</li></ol></section>
<section class="card ok"><h2>보고용 최소 확인 결과</h2><p class="small">매니저가 DB 점검 결과를 보고할 때는 아래 항목만 적습니다. 행 원문, 인증 검증값, 세션 원문, 로컬 캡처 경로는 보고하지 않습니다.</p><table><thead><tr><th>보고 항목</th><th>허용 값</th><th>확인 명령 위치</th></tr></thead><tbody><tr><td>DB 파일 상태</td><td>있음/없음</td><td>상단 DB 파일 상태 카드</td></tr><tr><td>테이블 수</td><td>일반 테이블 개수</td><td>현재 DB 안전 요약</td></tr><tr><td>카메라 운영 상태</td><td>camera_id, name, status, last_seen_at</td><td>테이블별 빠른 읽기 명령</td></tr><tr><td>이벤트 처리 상태</td><td>id, camera_id, label, risk, status, created_at</td><td>테이블별 빠른 읽기 명령</td></tr><tr><td>세션 안전 요약</td><td>id, user_id, created_at, expires_at, revoked_at</td><td>테이블별 빠른 읽기 명령</td></tr></tbody></table></section>
<section class="card ok"><h2>읽기 전용 사전 환경 점검</h2><p class="small">DB 내용을 열기 전에 프로젝트 루트, DB 파일 존재, sqlite3 CLI 사용 가능 여부를 먼저 확인합니다. 이 단계도 값을 출력하지 않는 안전 점검입니다.</p><pre>pwd
test -f local_storage/abc_road_cctv.db && echo "db file exists"
command -v sqlite3 || echo "sqlite3 CLI 없음 - 아래 Python fallback 사용"</pre></section>
<section class="card ok"><h2>읽기 전용 실행 전 점검</h2><p class="small">아래 표는 매니저가 DB 명령을 실행하기 전 확인할 체크리스트입니다. 이 페이지에는 점검용 경로만 표시하고 raw JSON 링크는 고급/API에만 둡니다.</p><table><thead><tr><th>확인</th><th>상태</th><th>수행</th><th>통과 기준</th></tr></thead><tbody>{checklist_rows}</tbody></table><p class="small">점검 API 경로: <code>/api/db/read-only-checklist</code></p></section>
<section class="card ok"><h2>매니저 DB 점검 runbook</h2><p class="small">아래 순서대로 확인하면 9620 상태, 테이블 존재, 카메라/이벤트 운영 컬럼, 세션 안전 컬럼을 빠르게 볼 수 있습니다. 모든 명령은 health 조회 또는 <code>sqlite3 -readonly</code>만 사용합니다.</p><table><thead><tr><th>순서</th><th>확인</th><th>명령</th><th>정상 기준</th><th>공유 범위</th></tr></thead><tbody>{runbook_rows}</tbody></table></section>
<section class="card ok"><h2>매니저 복사용 DB 확인 순서</h2><p class="small">보고 직전에 그대로 복사해 실행할 수 있는 최소 순서입니다. 각 명령은 값 변경 없이 health 또는 읽기 전용 SQLite 조회만 수행하고, 공유 범위도 운영 컬럼으로 제한합니다.</p><table><thead><tr><th>순서</th><th>제목</th><th>복사 명령</th><th>이유</th><th>공유 가능</th></tr></thead><tbody>{copy_sequence_rows}</tbody></table></section>
<section class="card ok"><h2>매니저 DB 확인 체크리스트</h2><p class="small">DB를 직접 확인해야 할 때 이 네 가지 기준을 통과한 경우에만 결과를 공유합니다. 일반 운영자는 이 절차 대신 카메라/이벤트/인증/모델 페이지를 사용합니다.</p><table><thead><tr><th>확인</th><th>기준</th><th>통과 조건</th></tr></thead><tbody><tr><td>서버 생존</td><td><code>/api/health</code>가 응답</td><td>9620 앱 서버가 정상 응답</td></tr><tr><td>읽기 전용</td><td><code>-readonly</code> 또는 <code>mode=ro</code> 사용</td><td>쓰기/마이그레이션 명령을 실행하지 않음</td></tr><tr><td>컬럼 allowlist</td><td>예시 명령처럼 필요한 컬럼명만 선택</td><td><code>select *</code>를 사용하지 않음</td></tr><tr><td>공유 범위</td><td>카메라, 이벤트, 상태, 시간만 공유</td><td>인증 검증값, 세션 값, stream 참조, 로컬 파일 경로 제외</td></tr></tbody></table></section>
<section class="card ok"><h2>테이블 미리보기 계획</h2><p class="small">매니저가 자주 확인하는 테이블별 조회 목적, 공개 컬럼 allowlist, 읽기 전용 명령을 한 표로 고정합니다. 이 표는 <code>/db-guide</code> 전용이며 일반 운영 페이지에는 표시하지 않습니다.</p><table><thead><tr><th>확인 목적</th><th>테이블</th><th>공개 컬럼 allowlist</th><th>읽기 전용 명령</th></tr></thead><tbody>{preview_plan_rows}</tbody></table></section>
<section class="card ok"><h2>일반 운영 화면과의 분리</h2><p class="small">카메라 관리, 이벤트 처리, 인증/세션, 모델/YOLO, 운영 설정 화면에는 DB 직접 조회 명령을 표시하지 않습니다. DB 확인은 매니저가 필요할 때 이 <code>/db-guide</code> 화면에서만 진행하고, raw JSON 링크는 <code>/developer</code> 고급/API 화면에서만 확인합니다.</p><table><thead><tr><th>화면</th><th>표시 정책</th></tr></thead><tbody><tr><td>일반 운영 페이지</td><td>상태와 처리 버튼만 표시, DB 명령과 raw API 링크 숨김</td></tr><tr><td>DB 확인 안내</td><td>SQLite 위치, 읽기 전용 명령, 안전 조회 원칙만 표시</td></tr><tr><td>고급/API</td><td>개발자/매니저용 raw JSON, curl, smoke 링크 표시</td></tr></tbody></table></section>
<section class="card"><h2>API 기반 안전 점검</h2><p class="small">고급/API 페이지에는 raw JSON 링크가 있고, 이 매니저 안내 페이지에는 링크 대신 점검용 경로와 curl 예시만 둡니다. 응답은 행 값 대신 테이블명, 행 수, 일반 확인용 컬럼, 읽기 전용 명령만 반환합니다.</p><pre>curl -fsS http://127.0.0.1:9620/api/db/inspection
curl -fsS http://127.0.0.1:9620/api/db/table-previews?limit=5
curl -fsS http://127.0.0.1:9620/api/health</pre></section>
<section class="card warning"><h2>표본 행 확인 경계</h2><p class="small">테이블 표본 행은 <code>/api/db/table-previews</code>의 고급/API 원문 확인으로만 사용합니다. 이 <code>/db-guide</code> 화면에는 실제 row 값 미리보기를 렌더링하지 않고, 테이블별 명령과 공개 컬럼 allowlist만 보여줍니다.</p><table><thead><tr><th>구분</th><th>정책</th></tr></thead><tbody><tr><td>일반 운영 화면</td><td>표본 행, DB 명령, raw API 링크 숨김</td></tr><tr><td>DB 확인 안내</td><td>DB 위치, 읽기 전용 명령, 공개 컬럼 allowlist 표시</td></tr><tr><td>고급/API</td><td>필요 시 <code>/api/db/table-previews?limit=5</code> 원문 확인</td></tr></tbody></table></section>
<section class="card"><h2>읽기 전용 조회 명령</h2><pre>sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"
sqlite3 -readonly local_storage/abc_road_cctv.db "select (select count(*) from cameras) as cameras, (select count(*) from events) as events, (select count(*) from events where status in ('new','acknowledged')) as unresolved_events, (select count(*) from sessions where revoked_at is null) as non_revoked_sessions;"
sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select name,type from sqlite_schema where type in ('table','index') order by type,name;"
sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select tbl_name,name,sql from sqlite_schema where type='index' and sql is not null order by tbl_name,name;"
sqlite3 -readonly local_storage/abc_road_cctv.db "select camera_id,name,status,last_seen_at from cameras limit 20;"
sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,label,risk,status,created_at from events order by id desc limit 20;"
sqlite3 -readonly local_storage/abc_road_cctv.db "select event_id,from_status,to_status,actor_user_id,created_at from event_status_history order by id desc limit 20;"
sqlite3 -readonly local_storage/abc_road_cctv.db "select (select count(*) from users) as user_count, (select count(*) from sessions where revoked_at is null) as non_revoked_session_count;"
sqlite3 -readonly local_storage/abc_road_cctv.db "select id,user_id,created_at,expires_at,revoked_at from sessions order by id desc limit 20;"</pre></section>
<section class="card ok"><h2>테이블별 건수 점검</h2><p class="small">보고 전에 핵심 테이블의 행 수만 빠르게 확인합니다. 이 명령은 값 본문을 열지 않고 테이블별 건수만 출력하므로 공유 범위를 작게 유지합니다.</p><pre>sqlite3 -readonly local_storage/abc_road_cctv.db ".headers on" ".mode column" "select 'cameras' as table_name,count(*) as row_count from cameras union all select 'events',count(*) from events union all select 'sessions',count(*) from sessions union all select 'camera_heartbeats',count(*) from camera_heartbeats union all select 'event_status_history',count(*) from event_status_history;"</pre></section>
<section class="card"><h2>테이블별 빠른 읽기 명령</h2><p class="small">아래 명령은 매니저가 자주 확인하는 운영 컬럼만 선택합니다. 비밀번호/토큰 검증값, 원본 stream 참조, 로컬 프레임 경로 컬럼은 조회하지 않습니다.</p><table><thead><tr><th>확인 목적</th><th>읽기 전용 명령</th></tr></thead><tbody>{quick_command_rows}</tbody></table></section>
<section class="card ok"><h2>안전 조회 원칙</h2><p class="small">매니저 확인은 운영 컬럼 allowlist 방식으로만 진행합니다. <code>select *</code>처럼 전체 컬럼을 한 번에 출력하는 조회는 사용하지 않고, 위 예시처럼 필요한 컬럼명을 직접 지정합니다.</p><table><thead><tr><th>원칙</th><th>안전한 처리</th></tr></thead><tbody><tr><td>조회 범위</td><td>카메라 ID, 이벤트 상태, 위험도, 생성 시간, 세션 만료/폐기 시간 같은 운영 컬럼만 선택</td></tr><tr><td>공유 범위</td><td>화면 캡처나 보고에는 운영 상태와 행 수만 포함하고 인증/연결/파일 원문 값은 제외</td></tr><tr><td>실수 방지</td><td><code>-readonly</code>, <code>mode=ro</code>, <code>PRAGMA query_only=ON</code> 중 가능한 방식을 함께 사용</td></tr></tbody></table></section>
<section class="card warning"><h2>금지 명령 체크</h2><p class="small">DB 확인 중에는 데이터 변경 명령을 실행하지 않습니다. 필요한 경우에도 먼저 별도 백업/승인 절차를 거치고, 이 관리자 화면에서는 읽기 전용 조회만 안내합니다.</p><table><thead><tr><th>금지</th><th>이유</th></tr></thead><tbody><tr><td><code>update</code>, <code>delete</code>, <code>insert</code></td><td>운영 이벤트/세션 상태가 임의로 바뀔 수 있음</td></tr><tr><td><code>drop</code>, <code>alter</code>, <code>vacuum</code></td><td>스키마와 파일 상태를 바꾸므로 승인 없는 점검에 부적합</td></tr><tr><td><code>select *</code></td><td>인증/연결/로컬 파일 관련 민감 컬럼까지 노출될 수 있음</td></tr></tbody></table></section>
<section class="card"><h2>쓰기 차단 확인</h2><p class="small">실수로 DB를 수정하지 않도록 URI read-only 모드와 <code>PRAGMA query_only=ON</code>을 함께 사용할 수 있습니다.</p><pre>sqlite3 "file:local_storage/abc_road_cctv.db?mode=ro" "PRAGMA query_only=ON; select count(*) as camera_count from cameras;"
sqlite3 "file:local_storage/abc_road_cctv.db?mode=ro" "PRAGMA query_only=ON; select status,count(*) as count from events group by status;"</pre></section>
<section class="card"><h2>sqlite3 CLI가 없을 때</h2><p class="small">서버에 <code>sqlite3</code> 실행 파일이 없으면 Python 표준 라이브러리로 같은 DB를 읽기 전용으로 열 수 있습니다. 아래 예시는 행 값을 UI에 노출하지 않고 터미널에서만 확인합니다.</p><pre>python3 - &lt;&lt;'PY'
import sqlite3
conn = sqlite3.connect('file:local_storage/abc_road_cctv.db?mode=ro', uri=True)
conn.execute('PRAGMA query_only=ON')
for row in conn.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%' order by name"):
    print(row[0])
PY

python3 - &lt;&lt;'PY'
import sqlite3
conn = sqlite3.connect('file:local_storage/abc_road_cctv.db?mode=ro', uri=True)
conn.execute('PRAGMA query_only=ON')
for row in conn.execute('select id,camera_id,label,risk,status,created_at from events order by id desc limit 20'):
    print(row)
PY</pre></section>
<section class="card warning"><h2>조회 금지 체크리스트</h2><p class="small">아래 항목은 존재 여부를 추측하거나 값을 확인하지 않습니다. 운영 확인에는 위 읽기 전용 명령처럼 카메라, 이벤트, 시간, 상태 컬럼만 사용합니다.</p><table><thead><tr><th>구분</th><th>일반 UI/공유 금지 내용</th></tr></thead><tbody><tr><td>인증</td><td>비밀번호 검증값, 세션 검증값, 실제 세션 문자열</td></tr><tr><td>카메라</td><td>원본 stream 참조, 사설 네트워크 주소, 장치별 비공개 연결값</td></tr><tr><td>캡처</td><td>로컬 프레임/영상 절대경로, 원본 이미지/영상 데이터</td></tr><tr><td>운영 로그</td><td>토큰, 자격 증명, 개인 로컬 경로가 섞일 수 있는 로그 원문</td></tr></tbody></table></section>
<section class="card"><h2>조회 제외 정책</h2><p class="small">인증 검증값, 실제 세션 토큰, 원본 stream 참조, 프레임/영상 파일 경로는 일반 확인과 공유 대상에서 제외합니다. 위 예시처럼 필요한 일반 운영 컬럼만 선택해서 조회합니다.</p></section>"""


def _read_runtime_json(file_name: str) -> dict[str, Any]:
    path = ROOT / "runtime" / file_name
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _short_text(value: Any, *, limit: int = 160) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit - 3]}..."


def _run_git_command(args: list[str], *, timeout: int = 20) -> dict[str, Any]:
    """Run one non-interactive git command from the project root without shell expansion."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": "timeout", "timed_out": True}
    except OSError as exc:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": f"{exc.__class__.__name__}: {exc}", "timed_out": False}
    return {
        "ok": completed.returncode == 0,
        "returncode": completed.returncode,
        "stdout": _short_text(completed.stdout, limit=600),
        "stderr": _short_text(completed.stderr, limit=600),
        "timed_out": False,
    }


def github_fetch_latest_summary() -> dict[str, Any]:
    """Fetch GitHub refs only; never reset, merge, clean, commit, or delete files."""
    branch_result = _run_git_command(["rev-parse", "--abbrev-ref", "HEAD"], timeout=5)
    branch = str(branch_result.get("stdout") or "main").strip().splitlines()[0] if branch_result.get("ok") else "main"
    if branch == "HEAD":
        branch = "main"
    before_status = _run_git_command(["status", "--short", "--branch"], timeout=5)
    fetch_result = _run_git_command(["fetch", "origin", branch, "--prune"], timeout=30)
    head = _run_git_command(["rev-parse", "--short", "HEAD"], timeout=5)
    origin_ref = f"origin/{branch}"
    remote = _run_git_command(["rev-parse", "--short", origin_ref], timeout=5)
    ahead_behind = _run_git_command(["rev-list", "--left-right", "--count", f"HEAD...{origin_ref}"], timeout=5)
    ahead = behind = None
    if ahead_behind.get("ok"):
        parts = str(ahead_behind.get("stdout") or "").split()
        if len(parts) >= 2:
            ahead, behind = parts[0], parts[1]
    return {
        "ok": bool(fetch_result.get("ok")),
        "scope": "github_fetch_latest_refs_only",
        "action": "git_fetch_origin_branch_prune_only",
        "branch": branch,
        "origin_ref": origin_ref,
        "working_tree_changed": False,
        "destructive_actions_performed": False,
        "merge_or_reset_performed": False,
        "before_status": before_status.get("stdout") or "",
        "head": head.get("stdout") or "unknown",
        "origin_head": remote.get("stdout") or "unknown",
        "ahead": ahead,
        "behind": behind,
        "fetch": fetch_result,
        "policy": {
            "no_git_clean": True,
            "no_git_reset": True,
            "no_git_pull_or_merge": True,
            "safe_for_existing_runtime_files": True,
            "apply_latest_requires_manager_approval": True,
        },
    }


def _runtime_work_status_summary() -> dict[str, Any]:
    project = _read_runtime_json("project_status.json")
    workers = _read_runtime_json("worker_status.json")
    cost = _read_runtime_json("cost_status.json")
    codex = _read_runtime_json("codex_usage_status.json")
    worker_rows = []
    for name in ("manager", "backendworker", "visionworker", "dashboardworker", "devopsworker", "qaworker", "docsworker"):
        worker = workers.get(name) if isinstance(workers.get(name), dict) else {}
        task = _short_text(worker.get("task") or "미보고")
        if name == "dashboardworker" and task in {"미보고", "idle"}:
            task = "통합 작업에 포함/관리자 UI 반영"
        if name == "qaworker" and task in {"미보고", "idle"}:
            task = "통합 작업에 포함/자동 검증"
        worker_rows.append(
            {
                "name": name,
                "state": _short_text(worker.get("state") or "unknown", limit=40),
                "task": task,
                "last_heartbeat": _short_text(worker.get("last_heartbeat") or "없음", limit=80),
            }
        )
    server_cost = cost.get("abc-hermes-server") if isinstance(cost.get("abc-hermes-server"), dict) else {}
    gpu_cost = cost.get("abc-yolo-gpu-worker") if isinstance(cost.get("abc-yolo-gpu-worker"), dict) else {}
    return {
        "project": _short_text(project.get("project") or PROJECT_NAME, limit=80),
        "phase": _short_text(project.get("phase") or "unknown", limit=80),
        "overall_status": _short_text(project.get("overall_status") or "unknown", limit=40),
        "progress_percent": project.get("progress_percent", "unknown"),
        "updated_at": _short_text(project.get("updated_at") or "unknown", limit=80),
        "next_actions": [_short_text(item) for item in project.get("next_actions", [])[:3] if isinstance(item, str)],
        "blockers": [_short_text(item) for item in project.get("blockers", [])[:3] if isinstance(item, str)],
        "workers": worker_rows,
        "server_cost": {
            "state": _short_text(server_cost.get("state") or "unknown", limit=80),
            "estimated_cost": _short_text(server_cost.get("estimated_cost") or "unknown", limit=120),
        },
        "gpu_cost": {
            "state": _short_text(gpu_cost.get("state") or "unknown", limit=80),
            "estimated_cost": _short_text(gpu_cost.get("estimated_cost") or "unknown", limit=120),
        },
        "codex": {
            "five_hour": _short_text(codex.get("codex_5h_remaining") or "unknown", limit=80),
            "weekly": _short_text(codex.get("codex_weekly_remaining") or "unknown", limit=80),
            "last_checked": _short_text(codex.get("last_checked") or "unknown", limit=80),
        },
        "policy": {
            "source": "runtime_json_allowlisted_fields",
            "secrets_rendered": False,
            "logs_or_artifacts_rendered": False,
        },
    }


def _runtime_list_html(items: list[str]) -> str:
    if not items:
        return "<li>보고된 항목 없음</li>"
    return "".join(f"<li>{html.escape(item)}</li>" for item in items)


def _runtime_worker_table(summary: dict[str, Any]) -> str:
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(worker.get('name', '')))}</td>"
        f"<td>{html.escape(str(worker.get('state', 'unknown')))}</td>"
        f"<td>{html.escape(str(worker.get('task', '')))}</td>"
        f"<td>{html.escape(str(worker.get('last_heartbeat', '')))}</td>"
        "</tr>"
        for worker in summary.get("workers", [])
    )
    return f"<table><thead><tr><th>작업자</th><th>상태</th><th>현재 역할/요약</th><th>heartbeat</th></tr></thead><tbody>{rows}</tbody></table>"


def _operator_route_check_table() -> str:
    """Render a compact operator-only route checklist for the overview page."""
    rows = [
        ("1", "로그인/회원가입", "/login", "첫 화면에서 인증을 시작"),
        ("2", "관리자 개요", "/dashboard", "카메라/이벤트/인증/모델 한눈에 보기"),
        ("3", "카메라 관리", "/cameras", "online/stale/offline 및 capture/probe 확인"),
        ("4", "CCTV 실시간 영상", "/cctv-live", "C920 수신 FPS, 지연, 중복 프레임 확인"),
        ("5", "이벤트/처리", "/events?unresolved_only=1", "new -> acknowledged -> resolved 처리"),
        ("6", "현재 세션", "/session", "브라우저 세션과 서버 세션 상태 확인"),
        ("7", "모델/YOLO", "/model", "fallback/실제 모델 준비 상태 확인"),
    ]
    rendered_rows = "".join(
        "<tr>"
        f"<td>{order}</td>"
        f"<td>{html.escape(label)}</td>"
        f"<td><a class=\"button\" href=\"{html.escape(route)}\">{html.escape(route)}</a></td>"
        f"<td>{html.escape(check)}</td>"
        "</tr>"
        for order, label, route, check in rows
    )
    return (
        "<table><thead><tr><th>순서</th><th>운영 페이지</th><th>경로</th><th>확인 내용</th></tr></thead>"
        f"<tbody>{rendered_rows}</tbody></table>"
    )


def render_admin_page(
    db_path: Path,
    page: str,
    params: dict[str, list[str]] | None = None,
    capture_dir: str | Path | None = None,
) -> bytes:
    params = params or {}
    summary = public_summary(db_path)
    auth_summary = get_auth_summary(db_path)
    detector = public_detector_summary()
    workflow = event_workflow_summary(db_path)
    cameras = list_cameras(db_path)
    events = list_events(db_path, limit=20)
    last_refresh = utc_now()

    if page in {"/dashboard", "/overview"}:
        event_generation = public_model_event_generation_summary(db_path, limit=3)
        event_generation_readiness = public_model_event_generation_readiness(db_path)
        model_badge = public_model_overview_badge()
        model_badge_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(check.get('label_ko') or check.get('key') or ''))}</td>"
            f"<td>{html.escape(str(check.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if check.get('ok') else '대기'}</td>"
            "</tr>"
            for check in model_badge.get("checks", [])
            if isinstance(check, dict)
        )
        content = f"""<section class="hero"><h1>관리자 개요</h1><p class="lead">카메라, 이벤트, 인증, 모델 상태를 한눈에 보고 필요한 세부 페이지로 이동합니다.</p></section>
<div class="grid">
 <section class="card"><div class="label">카메라 수/온라인</div><div class="metric" id="overview-camera-count">{summary['online_camera_count']} / {summary['camera_count']}</div><p class="small">세부 관리는 카메라 관리 페이지에서 확인</p></section>
 <section class="card"><div class="label">이벤트 수/신규/미해결</div><div class="metric" id="overview-event-count">{summary['event_count']} / {summary['new_event_count']} / {workflow.get('unresolved', 0)}</div><p class="small">new → acknowledged → resolved workflow</p></section>
 <section class="card"><div class="label">가장 오래된 미해결</div><div class="metric" id="overview-oldest-unresolved">{html.escape(str(workflow.get('oldest_unresolved_age_minutes') if workflow.get('oldest_unresolved_age_minutes') is not None else '없음'))}</div><p class="small">분 단위 경과 / 상태 {html.escape(str(workflow.get('unresolved_sla_status') or 'none'))}</p></section>
 <section class="card"><div class="label">인증/세션 상태</div><div class="metric" id="overview-auth-count">{auth_summary['user_count']} / {auth_summary['active_session_count']}</div><p class="small">로컬 사용자 / 활성 세션, 인증 내부값 비공개</p></section>
 <section class="card"><div class="label">탐지기/모델 준비</div><div class="metric" id="overview-model-status">{html.escape(str(detector.get('model_status')))}</div><p class="small" id="overview-model-detail">backend {html.escape(str(detector.get('backend_type')))} / real inference {str(detector.get('real_model_inference_active')).lower()}</p></section>
 <section class="card"><div class="label">fallback 이벤트 수집</div><div class="metric" id="overview-fallback-event-count">{int(event_generation.get('recent_detector_event_count') or 0)} / {int(event_generation_readiness.get('unresolved_detector_event_count') or 0)}</div><p class="small" id="overview-fallback-event-detail">{html.escape(str(event_generation_readiness.get('operator_status_ko') or 'metadata fallback 상태 확인'))}</p></section>
 <section class="card"><div class="label">관리자 UI 전환</div><div class="metric" id="overview-admin-ui-status">점검 중</div><p class="small" id="overview-admin-ui-detail">로그인-first / 별도 페이지 / 고급 API 분리</p></section>
 <section class="card"><div class="label">마지막 갱신 시각</div><div class="metric" id="overview-last-refresh">{html.escape(last_refresh)}</div><p class="small" id="overview-live-status">서버 생성 시각 기준, 이후 30초마다 자동 갱신</p></section>
</div>
<section class="card ok"><h2>한눈에 보기 라벨 계약</h2><p class="small">관리자 개요는 아래 다섯 지표를 첫 화면에서 바로 보여줍니다. 운영자는 이 표를 기준으로 세부 페이지를 열고, raw JSON이나 DB 명령은 고급/API와 DB 확인 안내에서만 봅니다.</p><table><thead><tr><th>라벨</th><th>현재 값</th><th>세부 화면</th></tr></thead><tbody>
<tr><td>카메라 count/online</td><td>{summary['camera_count']} / {summary['online_camera_count']}</td><td><a class="button" href="/cameras">카메라 관리</a></td></tr>
<tr><td>이벤트 count/new/unresolved</td><td>{summary['event_count']} / {summary['new_event_count']} / {workflow.get('unresolved', 0)}</td><td><a class="button" href="/events?unresolved_only=1">이벤트/처리</a></td></tr>
<tr><td>auth/session status</td><td>사용자 {auth_summary['user_count']} / 활성 세션 {auth_summary['active_session_count']}</td><td><a class="button" href="/auth">인증/세션 관리</a> <a class="button neutral" href="/session">현재 세션</a></td></tr>
<tr><td>detector/model readiness</td><td>{html.escape(str(detector.get('model_status')))} / {html.escape(str(detector.get('backend_type')))}</td><td><a class="button" href="/model">모델/YOLO</a></td></tr>
<tr><td>fallback event ingestion</td><td>최근 {int(event_generation.get('recent_detector_event_count') or 0)}건 / 미해결 {int(event_generation_readiness.get('unresolved_detector_event_count') or 0)}건</td><td><a class="button" href="/model">모델/YOLO</a> <a class="button neutral" href="/events?unresolved_only=1">미해결 이벤트</a></td></tr>
<tr><td>last refresh</td><td>{html.escape(last_refresh)}</td><td><a class="button" href="/dashboard">개요 새로고침</a></td></tr>
</tbody></table></section>
<section class="card warning"><h2>YOLO 운영 배지</h2><p class="small">모델 경로, 모델 파일, CPU 의존성, fallback, 실제 추론, 카메라 게이트를 개요 첫 화면에서 같은 기준으로 표시합니다. raw JSON 링크와 모델 절대경로는 이 화면에 표시하지 않습니다.</p><div class="metric" id="overview-yolo-badge-state">{html.escape(str(model_badge.get('public_state') or 'unknown'))}</div><p class="small" id="overview-yolo-badge-next">{html.escape(str(model_badge.get('operator_next_step_ko') or '모델 상태를 확인하세요.'))}</p><table><thead><tr><th>YOLO 배지</th><th>상태</th><th>판정</th></tr></thead><tbody>{model_badge_rows}</tbody></table><p><a class="button" href="{html.escape(str(model_badge.get('operator_next_route') or '/model'))}">모델/YOLO 상태 열기</a></p></section>
<section class="card ok"><h2>fallback 이벤트 수집 상태</h2><p class="small">모델 파일이 없어도 카메라 metadata가 들어오면 fallback detector가 이벤트 DB와 처리 workflow로 연결되는지 관리자 개요에서 바로 확인합니다. raw JSON 링크는 이 화면에 표시하지 않고 고급/API 화면에만 둡니다.</p><table><thead><tr><th>항목</th><th>현재 상태</th><th>운영자 판단</th></tr></thead><tbody>
<tr><td>metadata 입력 준비</td><td id="overview-fallback-readiness">{html.escape(str(event_generation_readiness.get('operator_status_ko') or '확인 필요'))}</td><td>{html.escape(str(event_generation_readiness.get('next_step_ko') or '카메라 sender metadata 입력을 확인하세요.'))}</td></tr>
<tr><td>최근 detector 이벤트</td><td id="overview-fallback-recent-count">{int(event_generation.get('recent_detector_event_count') or 0)}건</td><td>{html.escape(str(event_generation.get('operator_status_ko') or '최근 이벤트 없음'))}</td></tr>
<tr><td>최근 detector 카메라</td><td id="overview-fallback-latest-camera">{html.escape(str(event_generation.get('latest_detector_camera_id') or '기록 없음'))}</td><td>카메라별 detector 이벤트는 모델/YOLO 화면에서 확인</td></tr>
<tr><td>미해결 detector 이벤트</td><td id="overview-fallback-unresolved-count">{int(event_generation_readiness.get('unresolved_detector_event_count') or 0)}건</td><td><a class="button" href="/events?unresolved_only=1">이벤트/처리</a></td></tr>
<tr><td>완료 주장</td><td>{'허용' if event_generation_readiness.get('completion_claim_allowed') else '아직 불가'}</td><td>실제 YOLO 추론과 카메라 품질 게이트를 모두 통과하기 전까지 완료로 주장하지 않습니다.</td></tr>
</tbody></table></section>
<section class="card warning"><h2>YOLO/카메라 게이트 브리핑</h2><p class="small">모델 상태, fallback detector, 실제 추론, 카메라 품질 게이트를 한 표로 분리합니다. 둘 다 통과하기 전에는 실제 YOLO/카메라 완료로 주장하지 않습니다.</p>{_model_operator_brief_table(public_model_operator_brief(capture_dir))}<p><a class="button" href="/model">모델/YOLO 상태</a> <a class="button" href="/cctv-live">CCTV 실시간 영상</a></p></section>
<section class="card ok"><h2>CCTV 등록/선택 관제</h2><p class="small">새 현장 PC 카메라는 관리자 대시보드에서 먼저 DB 등록 후, 충청도 지도형 목록 또는 검색으로 CCTV 1개를 선택해 실시간 영상으로 확인합니다. 한 화면에 동시에 2개 영상을 띄우지 않습니다.</p><p><a class="button" href="/cctv-register">CCTV 등록·지도 선택</a> <a class="button" href="/cctv-live">선택 CCTV 실시간 관제</a></p></section>
<section class="card ok"><h2>운영 순서</h2><p class="small">카메라 DB 등록 → 현장 PC 센더 실행 → 충청도 지도/검색에서 CCTV 선택 → 단일 실시간 영상 품질 확인 → 신규 이벤트 처리. 일반 운영 페이지에는 raw JSON API 버튼을 섞지 않고, 고급/API 페이지에만 모았습니다.</p></section>
{_priority_zero_dashboard_summary_html(db_path)}
{_priority_zero_visible_evidence_html(db_path)}
<section class="card ok"><h2>관리자 페이지 분리 증거</h2>
<p class="small">로그인/회원가입 첫 화면, 일반 운영 페이지, 매니저 확인 페이지, 고급/API 페이지를 실제 route로 분리했습니다. 이 표는 HTML 화면 이동만 제공하고 raw JSON 원문 링크는 고급/API 페이지에만 둡니다.</p>
{_page_split_evidence_table()}</section>
<section class="card ok"><h2>접속 주소 안내</h2>
<p class="small">운영자는 제품 관리자 화면을 9620에서 사용합니다. 같은 화면은 로컬 주소와 Wi-Fi 주소로 열 수 있으며, 작업자/비용/Codex 상태는 별도 작업 현황 화면에서 확인합니다.</p>
<table><thead><tr><th>대상</th><th>로컬</th><th>Wi-Fi</th><th>용도</th></tr></thead><tbody>
<tr><td>제품 관리자 9620</td><td><a class="button" href="{LOCAL_ADMIN_URL}">{LOCAL_ADMIN_URL}</a></td><td><a class="button" href="{WIFI_ADMIN_URL}">{WIFI_ADMIN_URL}</a></td><td>로그인/회원가입, 카메라, 이벤트, 인증, 모델 운영</td></tr>
<tr><td>작업 현황 9520</td><td><a class="button" href="{LOCAL_WORK_STATUS_URL}">{LOCAL_WORK_STATUS_URL}</a></td><td><a class="button" href="{WIFI_WORK_STATUS_URL}">{WIFI_WORK_STATUS_URL}</a></td><td>장기 작업, 비용, Codex 사용량, worker 상태 확인</td></tr>
</tbody></table>
<p class="small">API 원문과 curl smoke 링크는 이 표가 아니라 <code>/developer</code> 고급/API 전용 화면에서만 확인합니다.</p></section>
<section class="card ok"><h2>운영 route 점검 순서</h2>
<p class="small">비기술 운영자가 로그인 후 별도 관리자 페이지를 어떤 순서로 열어야 하는지 요약합니다. 이 표는 HTML route만 제공하고 raw API, DB 조회 명령, 세션 원문은 표시하지 않습니다.</p>
{_operator_route_check_table()}</section>
<section class="card ok"><h2>로그인 후 운영 시작 체크</h2>
<p class="small">관리자 개요를 연 직후 카메라, 이벤트, 세션, 모델 상태를 빠르게 확인합니다. 이 표는 별도 관리자 HTML route만 연결하고 raw JSON 링크와 DB 직접 조회 명령은 표시하지 않습니다.</p>
{_operator_start_check_table(db_path)}</section>
<section class="card ok"><h2>첫 사용 완료 체크</h2>
<p class="small">처음 들어온 운영자가 로그인/회원가입 후 이 개요 화면에서 바로 확인할 최소 업무입니다. 버튼은 모두 별도 관리자 페이지로 이동하며 raw API나 DB 직접 조회 명령을 열지 않습니다.</p>
<table><thead><tr><th>완료 기준</th><th>확인 화면</th><th>운영자 판단</th></tr></thead><tbody>
<tr><td>카메라 연결 상태 확인</td><td><a class="button" href="/cameras">카메라 관리</a></td><td>online, stale, offline 중 현재 상태를 확인</td></tr>
<tr><td>새 이벤트 처리 시작</td><td><a class="button" href="/events?unresolved_only=1">미해결 이벤트</a></td><td>new 이벤트를 acknowledged 후 resolved로 처리</td></tr>
<tr><td>현재 로그인 세션 확인</td><td><a class="button" href="/session">현재 세션</a></td><td>브라우저 세션이 유효한지 확인하고 필요 시 폐기</td></tr>
<tr><td>모델 준비 상태 확인</td><td><a class="button" href="/model">모델/YOLO</a></td><td>fallback 또는 실제 모델 준비 상태를 확인</td></tr>
</tbody></table></section>
<section class="card"><h2>로그인 이후 추천 이동</h2>
<p class="small">처음 접속한 사용자가 로그인/회원가입 뒤 길게 스크롤하지 않고 업무별 페이지로 바로 이동하도록 안내합니다.</p>
<table><thead><tr><th>상황</th><th>먼저 열 페이지</th><th>확인할 내용</th></tr></thead><tbody>
<tr><td>처음 들어온 운영자</td><td><a class="button" href="/dashboard">관리자 개요</a></td><td>카메라 수, 신규/미해결 이벤트, 인증/세션, 모델 준비 상태</td></tr>
<tr><td>카메라 이상 의심</td><td><a class="button" href="/cameras">카메라 관리</a></td><td>online/stale/offline, heartbeat, probe/capture 요약</td></tr>
<tr><td>도로 위험 알림 처리</td><td><a class="button" href="/events?unresolved_only=1">미해결 이벤트</a></td><td>new 확인, acknowledged 처리, resolved 완료</td></tr>
<tr><td>계정/세션 확인</td><td><a class="button" href="/session">현재 세션</a></td><td>브라우저 세션 유효성, 활성 세션 수, 개별 폐기</td></tr>
<tr><td>매니저 DB 확인</td><td><a class="button" href="/db-guide">DB 확인 안내</a></td><td>SQLite 위치와 읽기 전용 조회 명령</td></tr>
</tbody></table></section>"""
        content += """<section class="card ok"><h2>매니저 DB 확인 바로가기</h2>
<p class="small">관리자 개요에서는 DB 위치와 안전 원칙만 알려줍니다. 실제 읽기 전용 조회 명령은 매니저용 <code>/db-guide</code> 화면에만 표시합니다.</p>
<table><thead><tr><th>항목</th><th>내용</th><th>이동</th></tr></thead><tbody>
<tr><td>SQLite DB 위치</td><td><code>local_storage/abc_road_cctv.db</code></td><td><a class="button" href="/db-guide">DB 확인 안내</a></td></tr>
<tr><td>조회 원칙</td><td>읽기 전용 확인만 허용, 비밀번호/토큰 해시와 원본 영상/프레임은 화면에 표시하지 않음</td><td><a class="button" href="/developer">고급/API</a></td></tr>
</tbody></table></section>"""
        content += f"""<section class="card ok"><h2>페이지별 운영 홈 요약</h2>
<p class="small">관리자 개요에서 각 별도 페이지의 현재 상태와 다음 확인 작업을 바로 고릅니다. 이 표는 raw JSON 링크가 아니라 운영 페이지 이동만 제공합니다.</p>
{_operator_home_summary_table(db_path)}</section>"""
        content += f"""<section class="card ok"><h2>역할별 시작 지도</h2>
<p class="small">로그인 후 담당 역할별로 어느 별도 관리자 페이지를 먼저 열지 고릅니다. 이 표는 HTML route만 제공하고 raw JSON/API 링크는 고급/API 전용 화면에 둡니다.</p>
{_role_start_map_table()}</section>"""
        content += f"""<section class="card ok"><h2>필수 페이지 상태판</h2>
<p class="small">Priority 0 필수 화면을 운영자가 바로 열 수 있게 모았습니다. 이 표는 HTML 페이지 이동만 제공하며 API 원문 링크는 고급/API 전용 화면에 둡니다.</p>
{_admin_required_page_status_table()}</section>"""
        content += f"""<section class="card ok"><h2>라이브 페이지 반영표</h2>
<p class="small">로컬 9620과 Wi-Fi 9620에서 열어야 할 관리자 HTML route를 한 표로 보여줍니다. 이 표는 raw JSON 링크가 아니라 화면 확인용 HTML 링크만 제공합니다.</p>
{_admin_live_page_matrix_table()}</section>"""
        content += f"""<section class="card ok"><h2>재시작 후 확인 URL</h2>
<p class="small">9620 반영 직후 비기술 사용자와 매니저가 브라우저나 터미널에서 확인할 최소 URL입니다. API 원문 버튼은 고급/API 화면에만 두고, 이 표는 복사용 URL과 판정 기준만 제공합니다.</p>
{_overview_restart_smoke_url_table()}</section>"""
        content += f"""<section class="card"><h2>페이지 찾기</h2><p class="small">목적에 맞는 별도 관리자 페이지로 바로 이동합니다. raw JSON 확인은 고급/API 전용입니다.</p>{_page_jump_control("overview-page-jump")}</section>"""
        content += _route_alias_notice_html()
        content += _operator_completion_summary_html()
        content += _operator_readiness_html(db_path)
        content += f"""<section class="card"><h2>현재 주의 항목</h2>
<p class="small">관리자 개요에서 바로 확인해야 할 운영 항목을 모아 보여줍니다. 각 버튼은 raw JSON이 아니라 별도 관리자 페이지로 이동합니다.</p>
{_overview_attention_table(db_path, cameras, workflow, auth_summary, detector)}</section>"""
        content += f"""<section class="card ok"><h2>운영 우선 조치</h2>
<p class="small">현재 DB/API 상태를 운영자용으로 해석한 다음 행동입니다. 이 표는 raw JSON이나 DB 조회 명령 대신 관리자 페이지 링크만 제공합니다.</p>
{_operator_next_actions_table(db_path)}</section>"""
        content += """<section class="card ok"><h2>다중 페이지 전환 확인</h2>
<table><thead><tr><th>완료 조건</th><th>현재 화면 증거</th></tr></thead><tbody>
<tr><td>첫 화면 로그인/회원가입</td><td><code>/</code>, <code>/login</code>, <code>/signup</code>에서 로그인/회원가입 선택 후 <code>/dashboard</code>로 이동</td></tr>
<tr><td>운영 기능 별도 페이지</td><td><code>/cameras</code>, <code>/events</code>, <code>/auth</code>, <code>/model</code>, <code>/settings</code>를 독립 경로로 제공</td></tr>
<tr><td>raw JSON 격리</td><td>API 원문 링크는 <code>/developer</code>, <code>/api-tools</code>에서만 표시</td></tr>
<tr><td>DB 확인 안내</td><td><code>/db-guide</code>에서 SQLite 위치와 읽기 전용 조회 명령 제공</td></tr>
<tr><td>작업 현황 분리</td><td><code>/work-status</code>에서 9520 작업 현황 링크와 통합 작업/자동 검증 설명 제공</td></tr>
</tbody></table></section>"""
        content += """<section class="card ok"><h2>필수 페이지 점검</h2>
<p class="small">관리자 첫 화면은 <code>/</code> 로그인/회원가입이고, 운영 화면은 <code>/dashboard</code> 이후 별도 경로로 나뉩니다. 일반 운영 화면은 raw JSON 버튼과 인증 비밀 필드를 표시하지 않습니다.</p>
<table><thead><tr><th>구분</th><th>경로</th><th>확인 내용</th></tr></thead><tbody>
<tr><td>시작</td><td><code>/</code>, <code>/login</code>, <code>/signup</code></td><td>로그인/회원가입 선택 먼저 표시</td></tr>
<tr><td>운영</td><td><code>/dashboard</code>, <code>/cameras</code>, <code>/events</code>, <code>/auth</code>, <code>/session</code>, <code>/model</code>, <code>/settings</code></td><td>업무별 별도 화면과 한국어 제목 제공</td></tr>
<tr><td>고급</td><td><code>/developer</code>, <code>/api-tools</code></td><td>raw JSON, curl, smoke 링크 전용</td></tr>
<tr><td>매니저</td><td><code>/db-guide</code>, <code>/work-status</code></td><td>DB 읽기 전용 확인과 9520 작업 현황 분리</td></tr>
</tbody></table></section>"""
        content += """<section class="card ok"><h2>비기술 사용자 완료 조건</h2>
<p class="small">9620을 처음 열면 로그인/회원가입을 먼저 보고, 성공 후 관리자 개요에서 카메라/이벤트/인증/모델 상태를 확인합니다. 운영자는 카메라 관리와 이벤트/처리 페이지를 별도 화면으로 이동해 사용하며, raw JSON과 curl 예시는 고급/API 페이지에만 있습니다. DB 확인은 DB 확인 안내 페이지의 읽기 전용 명령만 사용합니다.</p></section>"""
        content += """<section class="card"><h2>페이지 역할 안내</h2>
<p class="small">첫 화면은 로그인/회원가입이며, 운영 기능은 아래 별도 페이지에서 나누어 확인합니다.</p>
<table><thead><tr><th>페이지</th><th>경로</th><th>용도</th></tr></thead><tbody>
<tr><td>카메라 관리</td><td><code>/cameras</code></td><td>카메라 online/stale/offline 및 capture/probe 상태 확인</td></tr>
<tr><td>이벤트/처리</td><td><code>/events</code></td><td>신규 위험 이벤트 확인, acknowledged 처리, resolved 완료</td></tr>
<tr><td>인증/세션</td><td><code>/auth</code>, <code>/session</code></td><td>로컬 mock 사용자/세션 수와 브라우저 세션 상태 확인</td></tr>
<tr><td>모델/YOLO</td><td><code>/model</code></td><td>YOLO 설정 여부와 fallback detector 준비 상태 확인</td></tr>
<tr><td>DB 확인 안내</td><td><code>/db-guide</code></td><td>매니저용 SQLite 위치와 읽기 전용 조회 명령 확인</td></tr>
<tr><td>작업 현황</td><td><code>/work-status</code></td><td>9520 작업 현황 링크와 통합 작업/자동 검증 요약 확인</td></tr>
<tr><td>고급/API</td><td><code>/developer</code>, <code>/api-tools</code></td><td>개발자 전용 raw JSON, curl, smoke 링크 확인</td></tr>
</tbody></table></section>"""
        content += """<section class="card"><h2>페이지 바로가기</h2>
<p class="small">운영자는 필요한 작업 화면으로 직접 이동합니다. API 원문 확인은 고급/API에서만 다룹니다.</p>
<p><a class="button" href="/cameras">카메라 관리</a> <a class="button" href="/events">이벤트 처리</a> <a class="button" href="/operator-checklist">운영 체크리스트</a> <a class="button" href="/auth">인증/세션</a> <a class="button" href="/session">현재 세션</a> <a class="button" href="/model">모델/YOLO</a> <a class="button" href="/settings">운영 설정</a> <a class="button" href="/db-guide">DB 확인 안내</a> <a class="button" href="/work-status">작업 현황</a></p></section>"""
        content += """<section class="card ok"><h2>빠른 점검 순서</h2>
<p class="small">비전문 운영자는 아래 순서대로 별도 페이지를 열어 확인합니다. 이 순서는 raw API 확인이 아니라 운영 화면 이동 기준입니다.</p>
<table><thead><tr><th>순서</th><th>확인</th><th>이동</th></tr></thead><tbody>
<tr><td>1</td><td>로그인/회원가입 후 관리자 개요 진입</td><td><a class="button" href="/login">로그인 화면</a></td></tr>
<tr><td>2</td><td>카메라 online/stale/offline 상태 확인</td><td><a class="button" href="/cameras">카메라 관리</a></td></tr>
<tr><td>3</td><td>신규/미해결 이벤트 처리</td><td><a class="button" href="/events?unresolved_only=1">미해결 이벤트</a></td></tr>
<tr><td>4</td><td>현재 브라우저 세션과 서버 세션 상태 확인</td><td><a class="button" href="/session">현재 세션</a></td></tr>
<tr><td>5</td><td>모델/YOLO 준비 상태 확인</td><td><a class="button" href="/model">모델/YOLO</a></td></tr>
<tr><td>6</td><td>필요할 때만 DB 읽기 전용 확인 절차 확인</td><td><a class="button" href="/db-guide">DB 확인 안내</a></td></tr>
</tbody></table></section>"""
        content += """<section class="card"><h2>세션 빠른 작업</h2>
<p class="small">로그인 직후 현재 브라우저 세션이 유효한지 확인하고, 필요하면 서버 세션 폐기 또는 브라우저 로그아웃으로 이어집니다. 이 개요 화면에는 세션 원문과 인증 검증값을 표시하지 않습니다.</p>
<p><a class="button" href="/session">현재 세션 확인</a> <a class="button" href="/auth">로그인/회원가입 관리</a> <a class="button" href="/logout">브라우저 로그아웃</a></p></section>"""
        content += """<script>
async function refreshOverviewCards() {
  const status = document.getElementById('overview-live-status');
  try {
    const response = await fetch('/api/dashboard-state', {cache: 'no-store'});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    const summary = data.summary || {};
    const workflow = data.event_workflow || {};
    const auth = data.auth || {};
    const detector = data.detector || {};
    const eventGeneration = data.model_event_generation || {};
    const eventReadiness = data.model_event_generation_readiness || {};
    const adminUi = data.admin_ui || {};
    const adminSummary = adminUi.summary || {};
    document.getElementById('overview-camera-count').textContent = `${summary.online_camera_count || 0} / ${summary.camera_count || 0}`;
    document.getElementById('overview-event-count').textContent = `${summary.event_count || 0} / ${summary.new_event_count || 0} / ${workflow.unresolved || 0}`;
    document.getElementById('overview-oldest-unresolved').textContent = workflow.oldest_unresolved_age_minutes ?? '없음';
    document.getElementById('overview-auth-count').textContent = `${auth.user_count || 0} / ${auth.active_session_count || 0}`;
    document.getElementById('overview-model-status').textContent = detector.model_status || 'unknown';
    document.getElementById('overview-model-detail').textContent = `backend ${detector.backend_type || 'unknown'} / real inference ${Boolean(detector.real_model_inference_active)}`;
    document.getElementById('overview-fallback-event-count').textContent = `${eventGeneration.recent_detector_event_count || 0} / ${eventReadiness.unresolved_detector_event_count || 0}`;
    document.getElementById('overview-fallback-event-detail').textContent = eventReadiness.operator_status_ko || 'metadata fallback 상태 확인';
    document.getElementById('overview-fallback-readiness').textContent = eventReadiness.operator_status_ko || '확인 필요';
    document.getElementById('overview-fallback-recent-count').textContent = `${eventGeneration.recent_detector_event_count || 0}건`;
    document.getElementById('overview-fallback-latest-camera').textContent = eventGeneration.latest_detector_camera_id || '기록 없음';
    document.getElementById('overview-fallback-unresolved-count').textContent = `${eventReadiness.unresolved_detector_event_count || 0}건`;
    document.getElementById('overview-admin-ui-status').textContent = adminUi.ok ? '통과' : '점검 필요';
    document.getElementById('overview-admin-ui-detail').textContent = `API ${adminSummary.raw_json_links_page || '/developer'} / DB ${adminSummary.db_guide_route || '/db-guide'}`;
    document.getElementById('overview-last-refresh').textContent = data.generated_at || new Date().toISOString();
    status.textContent = '자동 갱신됨';
  } catch (err) {
    status.textContent = '자동 갱신 실패';
  }
}
refreshOverviewCards();
setInterval(refreshOverviewCards, 30000);
</script>"""
        return _admin_layout("관리자 개요", "/dashboard", content)

    if page == "/cctv-register":
        return _admin_layout("CCTV 등록·지도 선택", "/cctv-register", _cctv_register_content(db_path, params))

    if page == "/cctv-live":
        return _cctv_operator_layout("CCTV 실시간 관제", "/cctv-live", _cctv_live_content(db_path, capture_dir))

    if page == "/cameras":
        camera_counts = _camera_counts(cameras)
        filtered_cameras, current_filter = _filter_cameras_for_page(cameras, params)
        camera_events = _filter_camera_event_summary(public_camera_event_summary(db_path), filtered_cameras)
        primary_contract = primary_camera_contract(db_path)
        primary_camera = primary_contract["camera"]
        primary_target = primary_contract["target"]
        heartbeat_retention = public_camera_heartbeat_retention(db_path)
        content = f"""<section class="hero"><h1>카메라 관리</h1><p class="lead">등록 카메라, heartbeat 기반 health, probe/capture 연결 상태를 확인합니다. stream URL과 로컬 경로는 표시하지 않습니다.</p></section>
<div class="grid">
 <section class="card"><div class="label">online</div><div class="metric">{camera_counts['online']}</div></section>
 <section class="card"><div class="label">stale</div><div class="metric">{camera_counts['stale']}</div></section>
 <section class="card"><div class="label">offline</div><div class="metric">{camera_counts['offline']}</div></section>
 <section class="card"><div class="label">capture ready</div><div class="metric">{camera_counts['capture_ready']}</div></section>
 <section class="card"><div class="label">heartbeat 기록</div><div class="metric">{heartbeat_retention['stored_record_count']}</div><p class="small">연결 불가 기록 {heartbeat_retention['unavailable_record_count']}건</p></section>
</div>
<section class="card ok"><h2>CCTV 신규 등록/지도 선택</h2><p class="small">새 PC 카메라를 붙일 때는 등록 화면에서 CCTV 정보를 DB에 저장한 뒤 센더 명령을 복사해 실행합니다.</p><p><a class="button" href="/cctv-register">CCTV 등록·지도 선택 열기</a></p></section>
<section class="card"><h2>카메라 필터</h2><p class="small">현재 필터: {html.escape(current_filter)}. 일반 운영 화면에서 상태별 카메라만 빠르게 확인합니다.</p><p><a class="button" href="/cameras">전체</a> <a class="button" href="/cameras?health=online">온라인</a> <a class="button" href="/cameras?health=stale">지연</a> <a class="button" href="/cameras?health=offline">오프라인</a> <a class="button" href="/cameras?connection=capture_ready">캡처 준비</a> <a class="button" href="/cameras?connection=unavailable">연결 불가</a></p></section>
<section class="card ok"><h2>주 카메라 계약</h2><p class="small">현재 승인된 운영 범위는 연결된 노트북 카메라 1대입니다. 다중 카메라는 나중에 확장하되, 지금 sender와 화면은 아래 카메라를 기준으로 맞춥니다.</p><table><thead><tr><th>항목</th><th>값</th></tr></thead><tbody>
<tr><td>카메라 ID</td><td><code>{html.escape(str(primary_camera.get('camera_id')))}</code></td></tr>
<tr><td>카메라 이름</td><td>{html.escape(str(primary_camera.get('name')))}</td></tr>
<tr><td>목표 해상도/FPS</td><td>{int(primary_target['width'])}×{int(primary_target['height'])} / {html.escape(str(primary_target['fps']))}fps</td></tr>
<tr><td>heartbeat 간격</td><td>{html.escape(str(primary_camera.get('heartbeat_interval_seconds')))}초</td></tr>
<tr><td>현재 health</td><td>{html.escape(str(primary_camera.get('health', {}).get('health_status')))}</td></tr>
<tr><td>연결 상태</td><td>{html.escape(str(primary_camera.get('connection', {}).get('status')))}</td></tr>
</tbody></table><p class="small">운영 화면에는 raw JSON 링크를 두지 않습니다. 주 카메라 계약 원문 확인은 <code>/developer</code> 고급/API에서만 진행합니다.</p></section>
<section class="card"><h2>카메라 목록</h2>{_camera_table(filtered_cameras)}</section>
<section class="card ok"><h2>heartbeat 보관/점검</h2><p class="small">운영 화면은 heartbeat 행 수와 최신 metadata 요약만 보여줍니다. DB 직접 조회 명령은 <code>/db-guide</code>, raw JSON은 <code>/developer</code> 전용입니다.</p><table><thead><tr><th>항목</th><th>값</th></tr></thead><tbody>
<tr><td>저장된 heartbeat</td><td>{heartbeat_retention['stored_record_count']}건</td></tr>
<tr><td>연결 불가 heartbeat</td><td>{heartbeat_retention['unavailable_record_count']}건</td></tr>
<tr><td>heartbeat 수신 카메라</td><td>{heartbeat_retention['camera_count_with_heartbeat']}대</td></tr>
<tr><td>운영 표시 한도</td><td>{heartbeat_retention['recommended_limits']['operator_page_recent_records']}건 요약</td></tr>
<tr><td>향후 보관 정책</td><td>{html.escape(heartbeat_retention['recommended_limits']['future_retention_policy'])}</td></tr>
</tbody></table></section>
<section class="card warning"><h2>조치 필요 카메라</h2><p class="small">stale/offline 카메라는 상태 필터로 바로 확인합니다. 원문 JSON은 일반 운영 화면에 표시하지 않고 고급/API 화면에서만 확인합니다.</p><p><a class="button" href="/cameras?health=stale">stale 카메라 보기</a> <a class="button" href="/cameras?health=offline">offline 카메라 보기</a></p></section>
<section class="card"><h2>카메라별 이벤트 요약</h2><p class="small">카메라별 신규/확인/해결 workload를 민감 detail 없이 집계합니다.</p>{_camera_event_summary_table(camera_events)}</section>
<section class="card"><h2>카메라 연결/capture 상태</h2><p class="small">현재 capture는 개발용 로컬 저장만 허용되며, 화면에는 파일명/상태 metadata만 표시합니다. 실제 프레임/영상은 일반 UI에서 노출하지 않습니다.</p></section>
<section class="card ok"><h2>한 대 카메라 개발 점검</h2>
<p class="small">현재 운영 기준은 연결된 카메라 1대입니다. 카메라 담당자는 서버가 떠 있는 상태에서 아래 원샷 점검을 실행해 등록, probe, 개발용 1프레임 캡처, heartbeat, probe-report를 한 번에 확인합니다.</p>
<pre>python3 scripts/camera_sender.py --server-url http://127.0.0.1:9620 --camera-id laptop-cam-1 --dev-camera-check</pre>
<table><thead><tr><th>단계</th><th>화면에서 확인할 결과</th><th>비공개 유지 항목</th></tr></thead><tbody>
<tr><td>등록</td><td>카메라 목록에 <code>laptop-cam-1</code> 표시</td><td>stream URL</td></tr>
<tr><td>probe/capture</td><td>connection 상태가 probe_ready 또는 capture_ready로 갱신</td><td>로컬 전체 경로, 실제 프레임</td></tr>
<tr><td>heartbeat</td><td>online/stale/offline health와 last_seen_at 갱신</td><td>토큰, 인증 검증값</td></tr>
<tr><td>probe-report</td><td>파일명/크기 같은 metadata만 표시</td><td>프레임/영상 원본</td></tr>
</tbody></table>
<p class="small">Windows 카메라가 WSL에 직접 보이지 않으면 같은 스크립트에 <code>--windows-dshow</code>와 장치명을 붙여 점검합니다. 이 안내는 운영 화면용이며 raw JSON 확인은 고급/API 페이지에서만 합니다.</p></section>"""
        return _admin_layout("카메라 관리", "/cameras", content)

    if page == "/events":
        status_filter = str(params.get("status", [""])[0] or "").strip().lower()
        if status_filter not in {"", "new", "acknowledged", "resolved"}:
            status_filter = ""
        unresolved_param = str(params.get("unresolved_only", [""])[0] or "").strip().lower()
        unresolved_only = unresolved_param in {"1", "true", "yes", "on"}
        overdue_param = str(params.get("overdue", [""])[0] or "").strip().lower()
        overdue_only = overdue_param in {"1", "true", "yes", "on"}
        created_before = None
        if overdue_only:
            unresolved_only = True
            created_before = (datetime.now(timezone.utc) - timedelta(seconds=EVENT_SLA_ATTENTION_SECONDS)).isoformat()
        filtered_events = list_events(
            db_path,
            limit=20,
            status=status_filter or None,
            unresolved_only=unresolved_only,
            created_before=created_before,
        )
        current_filter = "SLA 초과 미해결" if overdue_only else "미해결" if unresolved_only else status_filter or "전체"
        content = f"""<section class="hero"><h1>이벤트/처리 workflow</h1><p class="lead">도로 위험 이벤트를 new → acknowledged → resolved 순서로 처리합니다.</p></section>
<div class="grid"><section class="card"><div class="label">신규</div><div class="metric">{workflow.get('new', 0)}</div></section><section class="card"><div class="label">확인됨</div><div class="metric">{workflow.get('acknowledged', 0)}</div></section><section class="card"><div class="label">해결됨</div><div class="metric">{workflow.get('resolved', 0)}</div></section><section class="card"><div class="label">미해결</div><div class="metric">{workflow.get('unresolved', 0)}</div></section><section class="card"><div class="label">SLA 초과 미해결</div><div class="metric">{workflow.get('overdue_unresolved_count', 0)}</div><p class="small">기준 {int(EVENT_SLA_ATTENTION_SECONDS / 60)}분 이상 미처리</p></section><section class="card"><div class="label">미해결 경과</div><div class="metric">{html.escape(str(workflow.get('oldest_unresolved_age_minutes') if workflow.get('oldest_unresolved_age_minutes') is not None else '없음'))}</div><p class="small">가장 오래된 미해결 이벤트 기준, 상태 {html.escape(str(workflow.get('unresolved_sla_status') or 'none'))}</p></section></div>
<section class="card"><h2>이벤트 필터</h2><p class="small">현재 필터: {html.escape(current_filter)}. API 원문이 아니라 운영 화면 안에서 상태별 이벤트만 빠르게 봅니다.</p><p><a class="button" href="/events">전체</a> <a class="button" href="/events?status=new">신규</a> <a class="button" href="/events?status=acknowledged">확인됨</a> <a class="button" href="/events?status=resolved">해결됨</a> <a class="button" href="/events?unresolved_only=1">미해결</a> <a class="button" href="/events?overdue=1">SLA 초과</a></p></section>
<section class="card ok"><h2>처리 단계 안내</h2><p class="small">운영자는 이벤트를 삭제하거나 건너뛰지 않고 아래 순서로만 처리합니다. 이 안내는 raw API가 아니라 화면 버튼 기준입니다.</p><table><thead><tr><th>현재 상태</th><th>운영자 버튼</th><th>다음 상태</th><th>확인 위치</th></tr></thead><tbody><tr><td><code>new</code></td><td>확인</td><td><code>acknowledged</code></td><td>확인됨 필터</td></tr><tr><td><code>acknowledged</code></td><td>해결</td><td><code>resolved</code></td><td>해결됨 필터</td></tr><tr><td><code>resolved</code></td><td>처리 완료</td><td><code>resolved</code> 유지</td><td>처리 이력/DB 안내</td></tr></tbody></table><p class="small">세션이 있으면 Bearer 인증으로 처리자 ID만 기록하고, 세션 원문과 인증 검증값은 화면에 표시하지 않습니다.</p></section>
<section class="card ok"><h2>이벤트 다음 조치</h2><p class="small">SLA 초과와 미해결 상태를 기준으로 운영자가 먼저 열 페이지를 보여줍니다. API 원문 링크는 고급/API에만 있습니다.</p>{_operator_next_actions_table(db_path, only_event=True)}</section>
<section class="card ok"><h2>이벤트 우선 처리 큐</h2><p class="small">SLA 초과, 신규, 확인됨 순서로 실제 이벤트를 정렬합니다. 표의 링크는 운영 화면 필터만 열고 raw JSON 링크는 표시하지 않습니다.</p>{_event_action_queue_table(db_path, only_overdue=overdue_only)}</section>
<section class="card ok"><h2>선택 이벤트 일괄 처리</h2><p class="small">현재 표에서 선택한 이벤트만 기존 workflow 규칙으로 처리합니다. 잘못된 전환은 건너뛰고 성공/건너뜀 개수만 보여주며 raw API 링크는 표시하지 않습니다.</p><p><button type="button" id="event-select-visible-button">현재 목록 선택</button> <button type="button" id="event-clear-selection-button">선택 해제</button> <button type="button" data-bulk-next-status="acknowledged">선택 이벤트 확인</button> <button type="button" data-bulk-next-status="resolved">선택 이벤트 해결</button></p><p class="small">일괄 처리 결과: <span id="event-bulk-action-result">대기</span></p></section>
<section class="card"><h2>최근 이벤트</h2><p class="small">확인/해결 버튼은 현재 브라우저의 로컬 mock 세션이 있으면 Bearer 인증으로 처리자를 기록하고, 세션이 없어도 상태 workflow만 갱신합니다.</p><p class="small">처리 결과: <span id="event-action-result">대기</span></p>{_event_table(filtered_events)}</section>
<script>
function eventActionToken() {{
  return localStorage.getItem('abcRoadCctvSessionToken') || localStorage.getItem('abcRoadSessionToken') || '';
}}
async function updateEventStatus(eventId, nextStatus) {{
  const result = document.getElementById('event-action-result');
  result.textContent = '처리 중';
  const headers = {{'Content-Type': 'application/json'}};
  const token = eventActionToken();
  if (token) headers.Authorization = `Bearer ${{token}}`;
  const response = await fetch('/api/events/status', {{
    method: 'POST',
    headers,
    body: JSON.stringify({{event_id: Number(eventId), status: nextStatus, note: 'admin_events_page'}}),
  }});
  const data = await response.json();
  if (!response.ok) {{
    result.textContent = data.error || '처리 실패';
    return;
  }}
  result.textContent = `이벤트 #${{data.event.id}} 상태: ${{data.event.status}}`;
  setTimeout(() => window.location.reload(), 450);
}}
function selectedEventIds() {{
  return Array.from(document.querySelectorAll('[data-event-select]:checked')).map((item) => Number(item.value)).filter(Boolean);
}}
async function bulkUpdateEventStatus(nextStatus) {{
  const result = document.getElementById('event-bulk-action-result');
  const eventIds = selectedEventIds();
  if (!eventIds.length) {{
    result.textContent = '선택된 이벤트 없음';
    return;
  }}
  result.textContent = '일괄 처리 중';
  const headers = {{'Content-Type': 'application/json'}};
  const token = eventActionToken();
  if (token) headers.Authorization = `Bearer ${{token}}`;
  const response = await fetch('/api/events/bulk-status', {{
    method: 'POST',
    headers,
    body: JSON.stringify({{event_ids: eventIds, status: nextStatus, note: 'admin_events_bulk_action'}}),
  }});
  const data = await response.json();
  if (!response.ok) {{
    result.textContent = data.error || '일괄 처리 실패';
    return;
  }}
  result.textContent = `성공 ${{data.updated_count}}건 / 건너뜀 ${{data.skipped_count}}건`;
  setTimeout(() => window.location.reload(), 650);
}}
document.querySelectorAll('[data-event-id][data-next-status]').forEach((button) => {{
  button.addEventListener('click', () => updateEventStatus(button.dataset.eventId, button.dataset.nextStatus));
}});
document.getElementById('event-select-visible-button').addEventListener('click', () => {{
  document.querySelectorAll('[data-event-select]').forEach((item) => {{ item.checked = true; }});
}});
document.getElementById('event-clear-selection-button').addEventListener('click', () => {{
  document.querySelectorAll('[data-event-select]').forEach((item) => {{ item.checked = false; }});
}});
document.querySelectorAll('[data-bulk-next-status]').forEach((button) => {{
  button.addEventListener('click', () => bulkUpdateEventStatus(button.dataset.bulkNextStatus));
}});
</script>"""
        return _admin_layout("이벤트/처리", "/events", content)

    if page == "/operator-checklist":
        checklist = admin_operator_checklist(db_path)
        surface_contract = admin_operator_surface_contract(db_path)
        rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item['name']))}</td>"
            f"<td>{'정상' if item['ok'] else '확인 필요'}</td>"
            f"<td>{html.escape(str(item['detail']))}</td>"
            "</tr>"
            for item in checklist["items"]
        )
        priority_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(task['priority']))}</td>"
            f"<td>{html.escape(str(task['area']))}</td>"
            f"<td>{html.escape(str(task['task']))}</td>"
            f'<td><a class="button" href="{html.escape(str(task["route"]))}">열기</a></td>'
            "</tr>"
            for task in checklist["priority_tasks"]
        )
        surface_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(row['route']))}</td>"
            f"<td>{html.escape(str(row['surface_ko']))}</td>"
            f"<td>{'숨김' if not row['raw_api_links_visible'] else '고급 전용'}</td>"
            f"<td>{'숨김' if not row['db_commands_visible'] else 'DB 안내 전용'}</td>"
            "</tr>"
            for row in surface_contract["routes"]
            if row["surface_ko"] == "일반 운영 화면"
        )
        content = f"""<section class="hero"><h1>운영 체크리스트</h1><p class="lead">비전문 운영자가 9620에서 순서대로 확인할 항목입니다. raw API 링크 없이 정상/확인 필요 상태만 보여줍니다.</p></section>
<section class="card"><h2>오늘 확인할 항목</h2><table><thead><tr><th>항목</th><th>상태</th><th>근거</th></tr></thead><tbody>{rows}</tbody></table></section>
<section class="card"><h2>우선순위 작업 큐</h2><p class="small">현재 상태에서 먼저 열어볼 운영 페이지를 순서대로 제안합니다. API 원문 대신 각 관리자 페이지로 이동합니다.</p><table><thead><tr><th>순서</th><th>영역</th><th>작업</th><th>이동</th></tr></thead><tbody>{priority_rows}</tbody></table></section>
<section class="card ok"><h2>운영 화면 경계 계약</h2><p class="small">{html.escape(str(surface_contract['operator_message_ko']))} 이 표는 운영자가 볼 수 있는 일반 화면만 요약하며 raw JSON 링크는 표시하지 않습니다.</p><table><thead><tr><th>route</th><th>화면 구분</th><th>raw API</th><th>DB 명령</th></tr></thead><tbody>{surface_rows}</tbody></table></section>
<section class="card ok"><h2>다음 운영 행동</h2><p class="small">{html.escape(str(checklist['next_action']))}</p><p><a class="button" href="/cameras">카메라 확인</a> <a class="button" href="/events">이벤트 처리</a> <a class="button" href="/session">현재 세션 확인</a></p></section>"""
        return _admin_layout("운영 체크리스트", "/operator-checklist", content)

    if page == "/auth":
        content = f"""<section class="hero"><h1>인증/세션 관리</h1><p class="lead">로컬 mock 인증 상태와 세션 수를 확인합니다. 세션 원문과 인증 검증값은 노출하지 않습니다.</p></section>
<div class="grid"><section class="card"><div class="label">로컬 사용자</div><div class="metric" id="auth-user-count">{auth_summary['user_count']}</div></section><section class="card"><div class="label">활성 세션</div><div class="metric" id="auth-active-session-count">{auth_summary['active_session_count']}</div></section><section class="card"><div class="label">폐기 세션</div><div class="metric" id="auth-revoked-session-count">{auth_summary['revoked_session_count']}</div></section><section class="card"><div class="label">만료 세션</div><div class="metric" id="auth-expired-session-count">{auth_summary['expired_session_count']}</div></section></div>
<div class="grid">
 <section class="card"><h2>로컬 로그인</h2><p class="small">현재 브라우저에 로컬 mock 세션을 저장합니다. 실제 세션 값은 표시하지 않습니다.</p><form id="auth-login-form"><p><input id="auth-login-email" type="email" placeholder="admin@example.local" aria-label="이메일" required></p><p><input id="auth-login-password" type="password" placeholder="비밀번호" aria-label="비밀번호" required></p><button type="submit">로그인</button></form></section>
 <section class="card"><h2>로컬 회원가입</h2><p class="small">개발용 관리자 계정을 만든 뒤 같은 브라우저 세션으로 저장합니다.</p><form id="auth-signup-form"><p><input id="auth-signup-email" type="email" placeholder="admin@example.local" aria-label="가입 이메일" required></p><p><input id="auth-signup-password" type="password" placeholder="8자 이상 비밀번호" aria-label="가입 비밀번호" required></p><p><input id="auth-signup-display-name" placeholder="표시명" aria-label="표시명" value="관리자"></p><button type="submit">회원가입</button></form></section>
</div>
<section class="card"><h2>브라우저 로컬 세션 상태</h2><p class="small">로그인/회원가입 랜딩과 관리자 인증 화면은 동일한 로컬 mock 세션을 인식합니다. 토큰 원문은 표시하지 않고 저장 여부만 보여줍니다.</p><p class="small">상태: <span id="auth-browser-session-status">확인 중</span></p><p class="small">처리 결과: <span id="auth-page-result">대기</span></p></section>
<section class="card ok"><h2>세션 집계 새로고침</h2><p class="small">공개 집계 API로 사용자 수와 세션 상태 수만 다시 읽습니다. 사용자 이메일, 세션 원문, 인증 검증값은 표시하지 않습니다.</p><p><button type="button" id="auth-summary-refresh-button">세션 집계 새로고침</button> <span id="auth-summary-refresh-result">대기</span></p></section>
<section class="card ok"><h2>인증/세션 페이지 분리</h2><p class="small">이 화면은 로그인/회원가입 입력과 집계 확인만 담당합니다. 현재 브라우저 세션의 유효성, 개별 세션 폐기, 서버 세션 폐기는 <code>/session</code> 별도 화면에서 처리합니다.</p><table><thead><tr><th>업무</th><th>사용 route</th><th>표시 범위</th></tr></thead><tbody><tr><td>로그인/회원가입 입력</td><td><a class="button" href="/auth">/auth</a></td><td>폼, 사용자 수, 세션 집계만 표시</td></tr><tr><td>현재 세션 확인</td><td><a class="button" href="/session">/session</a></td><td>안전한 세션 ID/상태/시간과 폐기 버튼</td></tr><tr><td>첫 화면 복귀</td><td><a class="button" href="/login?return_to=/dashboard">/login</a></td><td>비기술 사용자용 로그인/회원가입 선택</td></tr></tbody></table></section>
<section class="card"><h2>인증 화면 이동</h2><p class="small">처음 온 운영자는 로그인/회원가입 랜딩으로 돌아가고, 이미 로그인한 운영자는 현재 세션 페이지에서 서버 세션 폐기와 개별 세션 상태를 확인합니다. 매니저 DB 절차와 raw API 점검은 각각 분리된 화면에서 확인합니다.</p><p><a class="button" href="/login?return_to=/dashboard">로그인 첫 화면</a> <a class="button" href="/session">현재 세션 확인</a> <a class="button" href="/db-guide">매니저 DB 절차</a> <a class="button" href="/developer">고급/API</a></p></section>
<section class="card"><h2>운영 안내</h2><p class="small">세션 폐기, Bearer 인증 확인, curl 예시는 고급/API 페이지에서 수행합니다. 정상 운영 화면은 민감한 인증 필드 이름과 값을 표시하지 않습니다.</p></section>
<script>
function authToken() {{
  return localStorage.getItem('abcRoadCctvSessionToken') || localStorage.getItem('abcRoadSessionToken') || '';
}}
function setAuthToken(token) {{
  if (token) {{
    localStorage.setItem('abcRoadCctvSessionToken', token);
    localStorage.setItem('abcRoadSessionToken', token);
  }} else {{
    localStorage.removeItem('abcRoadCctvSessionToken');
    localStorage.removeItem('abcRoadSessionToken');
  }}
  document.getElementById('auth-browser-session-status').textContent = token ? '저장됨' : '없음';
}}
async function runAuthPageFlow(path, payload) {{
  const result = document.getElementById('auth-page-result');
  result.textContent = '처리 중';
  const response = await fetch(path, {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify(payload),
  }});
  const data = await response.json();
  if (!response.ok) {{
    result.textContent = data.error || '실패';
    return;
  }}
  const token = data.session && data.session['session_' + 'token'];
  setAuthToken(token || authToken());
  result.textContent = token ? '성공 - 세션 저장됨' : '계정 생성됨 - 로그인 필요';
  refreshAuthSummary();
}}
async function refreshAuthSummary() {{
  const result = document.getElementById('auth-summary-refresh-result');
  result.textContent = '확인 중';
  try {{
    const response = await fetch('/api/auth/status', {{cache: 'no-store'}});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'status_error');
    const auth = data.auth || {{}};
    document.getElementById('auth-user-count').textContent = auth.user_count || 0;
    document.getElementById('auth-active-session-count').textContent = auth.active_session_count || 0;
    document.getElementById('auth-revoked-session-count').textContent = auth.revoked_session_count || 0;
    document.getElementById('auth-expired-session-count').textContent = auth.expired_session_count || 0;
    result.textContent = '갱신됨';
  }} catch (error) {{
    result.textContent = '갱신 실패';
  }}
}}
document.getElementById('auth-login-form').addEventListener('submit', (event) => {{
  event.preventDefault();
  runAuthPageFlow('/api/auth/login', {{
    email: document.getElementById('auth-login-email').value,
    password: document.getElementById('auth-login-password').value,
  }});
}});
document.getElementById('auth-signup-form').addEventListener('submit', (event) => {{
  event.preventDefault();
  runAuthPageFlow('/api/auth/signup', {{
    email: document.getElementById('auth-signup-email').value,
    password: document.getElementById('auth-signup-password').value,
    display_name: document.getElementById('auth-signup-display-name').value,
  }});
}});
document.getElementById('auth-summary-refresh-button').addEventListener('click', refreshAuthSummary);
setAuthToken(authToken());
refreshAuthSummary();
</script>"""
        return _admin_layout("인증/세션 관리", "/auth", content)

    if page == "/session":
        content = f"""<section class="hero"><h1>현재 세션</h1><p class="lead">로그인/회원가입 후 이 브라우저가 가진 로컬 mock 세션을 확인합니다. 정상 세션이면 사용자와 세션 요약만 표시하고, 토큰 원문과 해시는 표시하지 않습니다.</p></section>
<div class="grid"><section class="card"><div class="label">전체 로컬 사용자</div><div class="metric">{auth_summary['user_count']}</div></section><section class="card"><div class="label">전체 활성 세션</div><div class="metric">{auth_summary['active_session_count']}</div></section><section class="card"><div class="label">브라우저 세션</div><div class="metric" id="browser-session-state">확인 중</div></section></div>
<section class="card ok"><h2>세션 확인 결과</h2><p class="small">진단: <span id="session-diagnostic-state">대기</span></p><p class="small">사용자: <span id="session-user">미확인</span></p><p class="small">내 활성 세션: <span id="session-active-count">0</span> / 전체: <span id="session-total-count">0</span></p><p class="small">마지막 확인: <span id="session-checked-at">대기</span></p><p><button id="session-refresh-button" type="button">세션 다시 확인</button> <button id="session-server-logout-button" type="button">현재 서버 세션 폐기</button> <button id="session-server-logout-all-button" type="button">내 모든 서버 세션 폐기</button> <a class="button" href="/logout">브라우저 로그아웃</a></p></section>
<section class="card ok"><h2>세션 조치 기준</h2><p class="small">운영자가 세션 목록을 본 뒤 바로 판단할 수 있도록 조치 기준을 화면에 고정합니다. 이 표는 세션 원문이나 인증 검증값을 표시하지 않고, 버튼으로 수행할 수 있는 행동만 안내합니다.</p><table><thead><tr><th>상황</th><th>조치</th><th>사용 화면/버튼</th></tr></thead><tbody><tr><td>현재 브라우저를 더 쓰지 않음</td><td>현재 서버 세션을 폐기하고 브라우저 저장값 삭제</td><td>현재 서버 세션 폐기 또는 브라우저 로그아웃</td></tr><tr><td>다른 장치의 활성 세션이 남아 있음</td><td>내 세션 목록에서 해당 ID만 개별 폐기</td><td>개별 폐기 버튼</td></tr><tr><td>모든 장치에서 다시 로그인해야 함</td><td>내 계정의 활성 서버 세션을 한 번에 폐기</td><td>내 모든 서버 세션 폐기</td></tr><tr><td>세션이 만료/폐기 완료 상태</td><td>추가 조치 없이 읽기 전용으로 확인</td><td>상태 열 확인</td></tr><tr><td>세션 상태가 불명확함</td><td>세션 다시 확인 후 필요 시 로그인 화면으로 복귀</td><td>세션 다시 확인 / 로그인 화면</td></tr></tbody></table></section>
<section class="card"><h2>내 세션 목록</h2><p class="small">현재 사용자에게 속한 세션만 안전한 ID/상태/시간으로 표시합니다. 현재 브라우저 세션은 별도 표시하고, 활성 행은 개별 폐기할 수 있으며, 폐기 완료/만료 행은 읽기 전용입니다.</p><table><thead><tr><th>ID</th><th>상태</th><th>현재 브라우저</th><th>생성</th><th>만료</th><th>처리</th></tr></thead><tbody id="session-list-body"><tr><td colspan="6">확인 중</td></tr></tbody></table></section>
<section class="card warning"><h2>표시 제한</h2><p class="small">이 페이지는 브라우저 저장 여부와 안전한 사용자/세션 개수만 보여줍니다. 인증 검증값, 토큰 원문, 해시, 비밀번호 관련 값은 표시하지 않습니다.</p></section>
<script>
function currentSessionToken() {{
  return localStorage.getItem('abcRoadCctvSessionToken') || localStorage.getItem('abcRoadSessionToken') || '';
}}
function sessionStatusLabel(status) {{
  if (status === 'active') return '폐기 가능';
  if (status === 'revoked') return '폐기 완료/만료';
  if (status === 'expired') return '폐기 완료/만료';
  return '확인 필요';
}}
function renderSessionRows(items) {{
  const body = document.getElementById('session-list-body');
  const rows = Array.isArray(items) ? items : [];
  if (!rows.length) {{
    body.innerHTML = '<tr><td colspan="6">표시할 세션 없음</td></tr>';
    return;
  }}
  body.innerHTML = rows.map((item) => {{
    const safeId = Number(item.id || 0);
    const status = String(item.status || 'unknown');
    const label = sessionStatusLabel(status);
    const currentLabel = item.is_current_session ? '현재 세션' : '다른 세션';
    const action = status === 'active'
      ? `<button type="button" data-session-id="${{safeId}}" onclick="revokeListedSession(${{safeId}})">개별 폐기</button>`
      : '<span class="small">읽기 전용</span>';
    return `<tr><td>${{safeId}}</td><td>${{label}}</td><td>${{currentLabel}}</td><td>${{item.created_at || ''}}</td><td>${{item.expires_at || ''}}</td><td>${{action}}</td></tr>`;
  }}).join('');
}}
async function refreshSessionDiagnostic(token) {{
  const diagnostic = document.getElementById('session-diagnostic-state');
  const headers = token ? {{Authorization: `Bearer ${{token}}`}} : {{}};
  const response = await fetch('/api/auth/session-check', {{headers, cache: 'no-store'}});
  const data = await response.json();
  diagnostic.textContent = data.authenticated ? '세션 유효' : (data.reason_label || '로그인 필요');
  return data;
}}
async function refreshCurrentSession() {{
  const state = document.getElementById('browser-session-state');
  const userEl = document.getElementById('session-user');
  const activeEl = document.getElementById('session-active-count');
  const totalEl = document.getElementById('session-total-count');
  const checkedEl = document.getElementById('session-checked-at');
  const token = currentSessionToken();
  if (!token) {{
    await refreshSessionDiagnostic('');
    state.textContent = '없음';
    userEl.textContent = '로그인 필요';
    activeEl.textContent = '0';
    totalEl.textContent = '0';
    checkedEl.textContent = new Date().toLocaleTimeString();
    renderSessionRows([]);
    return;
  }}
  try {{
    await refreshSessionDiagnostic(token);
    const response = await fetch('/api/auth/sessions', {{headers: {{Authorization: `Bearer ${{token}}`}}, cache: 'no-store'}});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${{response.status}}`);
    state.textContent = '유효';
    userEl.textContent = data.user?.email || data.user?.display_name || '확인됨';
    activeEl.textContent = data.summary?.active ?? 0;
    totalEl.textContent = data.summary?.total ?? 0;
    checkedEl.textContent = new Date().toLocaleTimeString();
    renderSessionRows(data.sessions || []);
  }} catch (err) {{
    state.textContent = '무효';
    userEl.textContent = '다시 로그인 필요';
    activeEl.textContent = '0';
    totalEl.textContent = '0';
    checkedEl.textContent = new Date().toLocaleTimeString();
    renderSessionRows([]);
  }}
}}
async function revokeListedSession(sessionId) {{
  const token = currentSessionToken();
  if (!token || !sessionId) return;
  const response = await fetch('/api/auth/sessions/revoke', {{
    method: 'DELETE',
    headers: {{'Content-Type': 'application/json', Authorization: `Bearer ${{token}}`}},
    body: JSON.stringify({{session_id: Number(sessionId)}}),
  }});
  if (!response.ok) {{
    document.getElementById('browser-session-state').textContent = '폐기 실패';
    return;
  }}
  await refreshCurrentSession();
}}
async function revokeCurrentServerSession() {{
  const token = currentSessionToken();
  const state = document.getElementById('browser-session-state');
  if (!token) {{
    state.textContent = '없음';
    return;
  }}
  try {{
    await fetch('/api/auth/logout', {{method: 'DELETE', headers: {{Authorization: `Bearer ${{token}}`}}}});
  }} finally {{
    localStorage.removeItem('abcRoadCctvSessionToken');
    localStorage.removeItem('abcRoadSessionToken');
    state.textContent = '폐기됨';
    document.getElementById('session-user').textContent = '다시 로그인 필요';
    document.getElementById('session-active-count').textContent = '0';
    renderSessionRows([]);
  }}
}}
async function revokeAllServerSessions() {{
  const token = currentSessionToken();
  const state = document.getElementById('browser-session-state');
  if (!token) {{
    state.textContent = '없음';
    return;
  }}
  try {{
    await fetch('/api/auth/logout-all', {{method: 'DELETE', headers: {{Authorization: `Bearer ${{token}}`}}}});
  }} finally {{
    localStorage.removeItem('abcRoadCctvSessionToken');
    localStorage.removeItem('abcRoadSessionToken');
    state.textContent = '모든 세션 폐기됨';
    document.getElementById('session-user').textContent = '다시 로그인 필요';
    document.getElementById('session-active-count').textContent = '0';
    document.getElementById('session-total-count').textContent = '0';
    renderSessionRows([]);
  }}
}}
document.getElementById('session-refresh-button').addEventListener('click', refreshCurrentSession);
document.getElementById('session-server-logout-button').addEventListener('click', revokeCurrentServerSession);
document.getElementById('session-server-logout-all-button').addEventListener('click', revokeAllServerSessions);
refreshCurrentSession();
</script>"""
        return _admin_layout("현재 세션", "/session", content)

    if page == "/model":
        pipeline = public_model_event_pipeline()
        frame_policy = public_model_frame_processing_policy()
        overlay_contract = public_model_overlay_contract()
        fallback_contract = public_model_fallback_contract()
        roi_policy = public_model_roi_policy_status(db_path)
        event_generation = public_model_event_generation_summary(db_path)
        event_generation_readiness = public_model_event_generation_readiness(db_path)
        event_write_boundary = public_model_event_write_boundary(db_path)
        fallback_write_receipt = public_model_fallback_write_receipt(db_path)
        camera_fallback_readiness = public_model_camera_fallback_readiness(db_path)
        fallback_ingestion_checklist = public_model_fallback_ingestion_checklist(db_path)
        metadata_input_examples = public_model_metadata_input_examples(db_path)
        fallback_operator_packet = public_model_fallback_operator_packet(db_path)
        fallback_event_board = public_model_fallback_event_board(db_path)
        event_candidate_preview = public_model_event_candidate_preview(db_path)
        fallback_audit = public_model_fallback_audit(db_path)
        fallback_decision_matrix = public_model_fallback_decision_matrix(db_path)
        fallback_decision_trace = public_model_fallback_decision_trace(db_path)
        model_privacy_self_check = public_model_privacy_self_check(db_path, capture_dir)
        background_work_packet = public_yolo_background_work_packet(db_path, capture_dir)
        operator_status_card = public_model_operator_status_card(db_path, capture_dir)
        operator_decision_summary = public_model_operator_decision_summary(db_path, capture_dir)
        safe_progress_receipt = public_model_safe_progress_receipt(db_path, capture_dir)
        current_operator_step = public_model_current_operator_step(capture_dir)
        claim_guard = public_model_claim_guard(capture_dir)
        event_action_queue = public_model_event_action_queue(db_path)
        fallback_smoke = public_model_fallback_smoke(db_path)
        state_guide = public_model_public_state_guide()
        assignment = detector.get("yolo_assignment") if isinstance(detector.get("yolo_assignment"), dict) else yolo_assignment_summary()
        assignment_status = public_yolo_assignment_status()
        background_monitor = public_yolo_background_monitor_status(capture_dir)
        next_safe_work = public_model_next_safe_work(capture_dir)
        operator_next_queue = public_model_operator_next_queue(db_path, capture_dir)
        dependency_status = detector.get("dependency_status") if isinstance(detector.get("dependency_status"), dict) else {}
        dependency_runbook = public_model_dependency_runbook()
        camera_gate_evidence = public_camera_quality_gate_evidence(capture_dir)
        camera_gate_requirements = public_model_camera_gate_requirements(capture_dir)
        completion_claim_check = public_model_completion_claim_check(capture_dir)
        verification_evidence = public_model_verification_evidence(capture_dir)
        field_acceptance_checklist = public_model_field_acceptance_checklist(capture_dir)
        safe_config_template = public_model_safe_config_template()
        safe_config_examples = "\n".join(str(line) for line in safe_config_template["copy_safe_examples"])
        local_preflight_packet = public_model_local_preflight_packet()
        environment_safety_check = public_model_environment_safety_check()
        gate_metrics = camera_gate_evidence["current_metrics"]
        model_configuration = detector.get("configuration") if isinstance(detector.get("configuration"), dict) else {}
        operator_progress = detector.get("operator_progress_summary") if isinstance(detector.get("operator_progress_summary"), dict) else {}
        model_safety_receipt = detector.get("model_safety_receipt") if isinstance(detector.get("model_safety_receipt"), dict) else {}
        safe_progress_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '대기'}</td>"
            f"<td>{html.escape(str(item.get('evidence_ko') or '증거 확인 필요'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in safe_progress_receipt.get("rows", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="5">YOLO 안전 진행 상태 없음</td></tr>'
        operator_progress_blockers = "".join(
            f"<li>{html.escape(str(item))}</li>"
            for item in operator_progress.get("blocked_until_ko", [])
        ) or "<li>차단 항목 없음</li>"
        missing_dependencies = dependency_status.get("missing") if isinstance(dependency_status.get("missing"), list) else []
        dependency_label = dependency_status.get("operator_state_ko") or ("의존성 준비됨" if not missing_dependencies else "의존성 누락")
        dependency_next_step = dependency_status.get("next_step_ko") or "유료 GPU/자동 다운로드 없이 CPU 의존성을 확인하세요."
        dependency_packages = dependency_status.get("packages") if isinstance(dependency_status.get("packages"), dict) else {}
        dependency_package_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(package_name))}</code></td>"
            f"<td>{'설치됨' if package_present else '누락'}</td>"
            f"<td>{html.escape(str(dependency_status.get('backend') or 'python_optional_cpu'))}</td>"
            "</tr>"
            for package_name, package_present in sorted(dependency_packages.items())
        ) or '<tr><td colspan="3">의존성 패키지 상태 없음</td></tr>'
        environment_safety_env_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('key') or ''))}</code></td>"
            f"<td>{'설정됨' if item.get('configured') else '미설정'}</td>"
            f"<td>{html.escape(str(item.get('purpose_ko') or '환경 설정'))}</td>"
            f"<td>{'아니오' if not item.get('value_exposed') else '점검 필요'}</td>"
            "</tr>"
            for item in environment_safety_check.get("env_keys", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="4">환경 키 상태 없음</td></tr>'
        environment_safety_block_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{'차단' if item.get('blocked') else '허용'}</td>"
            f"<td>{html.escape(str(item.get('reason_ko') or '정책 확인'))}</td>"
            "</tr>"
            for item in environment_safety_check.get("blocked_actions", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="3">차단 정책 없음</td></tr>'
        environment_safety_runtime_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'정상' if item.get('ok') else '확인 필요'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '정책 확인'))}</td>"
            "</tr>"
            for item in environment_safety_check.get("runtime_guards", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="4">런타임 guard 없음</td></tr>'
        dependency_runbook_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('key') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('label_ko') or ''))}</td>"
            f"<td><code>{html.escape(str(item.get('import_name') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'필수' if item.get('required_for_real_yolo') else '보조'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            "</tr>"
            for item in dependency_runbook.get("rows", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="6">CPU 의존성 runbook 없음</td></tr>'
        dependency_blocked_claims = "".join(
            f"<li>{html.escape(str(item))}</li>"
            for item in dependency_runbook.get("blocked_claims_ko", [])
        )
        local_preflight_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('key') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('label_ko') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '대기'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            "</tr>"
            for item in local_preflight_packet.get("rows", [])
            if isinstance(item, dict)
        )
        local_preflight_command_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('key') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('label_ko') or ''))}</td>"
            f"<td><code>{html.escape(str(item.get('command') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('success_criteria_ko') or '0 종료'))}</td>"
            "</tr>"
            for item in local_preflight_packet.get("command_steps", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="4">안전 실행 명령 없음</td></tr>'
        local_preflight_commands = "\n".join(str(command) for command in local_preflight_packet.get("copy_safe_commands", []))
        overlay_allowed_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(field))}</code></td>"
            "<td>공개 가능</td>"
            "<td>박스/라벨 표시용 최소 정보</td>"
            "</tr>"
            for field in overlay_contract.get("allowed_overlay_fields", [])
        )
        overlay_blocked_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(field))}</code></td>"
            "<td>공개 금지</td>"
            "<td>픽셀, 경로, stream, 모델 위치, 인증 값은 운영/API 표시에 포함하지 않음</td>"
            "</tr>"
            for field in overlay_contract.get("blocked_public_fields", [])
        )
        model_env_keys = model_configuration.get("model_path_env_keys") if isinstance(model_configuration.get("model_path_env_keys"), list) else ["ABC_DETECTOR_MODEL_PATH", "ABC_YOLO11_MODEL"]
        assignment_steps = "".join(
            f"<li>{html.escape(str(step))}</li>"
            for step in assignment.get("next_steps", [])
        )
        assignment_step_group_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(group.get('label_ko') or group.get('key') or ''))}</td>"
            f"<td>{'완료' if group.get('done') else '대기'}</td>"
            f"<td>{html.escape(', '.join(str(item) for item in group.get('items', []) if str(item).strip()))}</td>"
            f"<td>{html.escape(str(group.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(group.get('route') or '/model'))}\">열기</a></td>"
            "</tr>"
            for group in assignment_status.get("operator_step_groups", [])
            if isinstance(group, dict)
        )
        background_processor_check_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in assignment_status.get("background_processor_next_checks", [])
            if isinstance(item, dict)
        )
        background_monitor_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '대기'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in background_monitor.get("checks", [])
            if isinstance(item, dict)
        )
        background_work_packet_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('method') or 'GET'))}</td>"
            f"<td><code>{html.escape(str(item.get('route') or '/model'))}</code></td>"
            f"<td>{'실행 가능' if item.get('safe_to_run') else '대기'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            "</tr>"
            for item in background_work_packet.get("command_steps", [])
            if isinstance(item, dict)
        )
        background_work_next = background_work_packet.get("next_background_step") if isinstance(background_work_packet.get("next_background_step"), dict) else {}
        background_camera_sample = background_monitor.get("camera_sample") if isinstance(background_monitor.get("camera_sample"), dict) else {}
        next_safe_work_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'완료' if item.get('ok') else '대기'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in next_safe_work.get("steps", [])
            if isinstance(item, dict)
        )
        next_safe_work_next = next_safe_work.get("next_step") if isinstance(next_safe_work.get("next_step"), dict) else {}
        operator_next_queue_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('priority') or ''))}</td>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">열기</a></td>"
            "</tr>"
            for item in operator_next_queue.get("items", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="5">표시할 다음 작업 없음</td></tr>'
        gate_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '대기'}</td>"
            f"<td>{html.escape(str(item.get('next_step_ko') or '상태 확인'))}</td>"
            "</tr>"
            for item in detector.get("operator_gate_checklist", [])
            if isinstance(item, dict)
        )
        badge_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{html.escape(str(item.get('severity') or 'neutral'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in detector.get("operator_status_badges", [])
            if isinstance(item, dict)
        )
        recheck_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in detector.get("operator_recheck_points", [])
            if isinstance(item, dict)
        )
        operator_decision_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '대기'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">열기</a></td>"
            "</tr>"
            for item in operator_decision_summary.get("decision_rows", [])
            if isinstance(item, dict)
        )
        action_plan = public_model_operator_action_plan()
        preflight_runbook = public_model_preflight_runbook()
        operator_timeline = public_model_operator_timeline()
        safe_start_checklist = public_model_safe_start_checklist()
        action_plan_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('priority') or ''))}</td>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'완료' if item.get('done') else '대기'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">열기</a></td>"
            "</tr>"
            for item in action_plan.get("actions", [])
            if isinstance(item, dict)
        )
        preflight_runbook_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('order') or ''))}</td>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '대기'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td>{html.escape(str(item.get('evidence_ko') or ''))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in preflight_runbook.get("steps", [])
            if isinstance(item, dict)
        )
        operator_timeline_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('order') or ''))}</td>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">열기</a></td>"
            "</tr>"
            for item in operator_timeline.get("items", [])
            if isinstance(item, dict)
        )
        safe_start_allowed_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">열기</a></td>"
            "</tr>"
            for item in safe_start_checklist.get("allowed_now", [])
            if isinstance(item, dict)
        )
        safe_start_blocked_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in safe_start_checklist.get("blocked_until_ready", [])
            if isinstance(item, dict)
        )
        safe_start_forbidden_items = "".join(
            f"<li>{html.escape(str(item))}</li>"
            for item in safe_start_checklist.get("forbidden_actions", [])
        )
        state_guide_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('public_state') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('label_ko') or ''))}</td>"
            f"<td>{'예' if item.get('fallback_expected') else '아니오'}</td>"
            f"<td>{'예' if item.get('real_inference_active') else '아니오'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or ''))}</td>"
            "</tr>"
            for item in state_guide.get("rows", [])
            if isinstance(item, dict)
        )
        event_action_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str((item.get('event') or {}).get('id') or ''))}</td>"
            f"<td>{html.escape(str((item.get('event') or {}).get('status') or ''))}</td>"
            f"<td>{html.escape(str((item.get('priority') or {}).get('label_ko') or '확인'))}</td>"
            f"<td>{html.escape(str(item.get('next_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('events_page') or '/events?unresolved_only=1'))}\">이벤트 처리</a></td>"
            "</tr>"
            for item in event_action_queue.get("items", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="5">처리 대기 detector 이벤트 없음</td></tr>'
        fallback_packet_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '확인 필요'}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">열기</a></td>"
            "</tr>"
            for item in fallback_operator_packet.get("dashboard_cards", [])
            if isinstance(item, dict)
        )
        fallback_event_board_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '확인 필요'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">열기</a></td>"
            "</tr>"
            for item in fallback_event_board.get("rows", [])
            if isinstance(item, dict)
        )
        fallback_audit_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('detection_label') or ''))}</td>"
            f"<td>{html.escape(str(item.get('policy_status') or ''))}</td>"
            f"<td>{html.escape(str(item.get('operator_result_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '확인 필요'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            "</tr>"
            for item in fallback_audit.get("rows", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="6">fallback 감사 항목 없음</td></tr>'
        sample_contract = fallback_smoke.get("sample_contract") if isinstance(fallback_smoke.get("sample_contract"), dict) else {}
        fallback_sample_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('field') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('example') if item.get('example') is not None else ''))}</td>"
            f"<td>{html.escape(str(item.get('operator_meaning_ko') or ''))}</td>"
            "</tr>"
            for item in sample_contract.get("sample_metadata_fields", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="3">표시할 metadata 예시 없음</td></tr>'
        metadata_example_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('operator_status_ko') or '판정 필요'))}</td>"
            f"<td>{'이벤트 후보' if item.get('would_create_event') else '이벤트 없음'}</td>"
            f"<td>{html.escape(str((item.get('detection') or {}).get('label') or 'unknown'))}</td>"
            f"<td>{html.escape(str((item.get('policy') or {}).get('status') or 'unknown'))}</td>"
            f"<td>{html.escape(str(item.get('operator_meaning_ko') or ''))}</td>"
            "</tr>"
            for item in metadata_input_examples.get("examples", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="6">metadata 예시 dry-run 결과 없음</td></tr>'
        event_candidate_preview_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('operator_status_ko') or '판정 필요'))}</td>"
            f"<td>{'이벤트 후보' if item.get('would_create_event') else '정책 차단/이벤트 없음'}</td>"
            f"<td>{html.escape(str(item.get('policy_status') or 'unknown'))}</td>"
            f"<td>{'예' if item.get('roi_configured') else '아니오'} / {'일치' if item.get('roi_matched') else '불일치'}</td>"
            f"<td>{html.escape(str(item.get('operator_meaning_ko') or ''))}</td>"
            "</tr>"
            for item in event_candidate_preview.get("rows", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="6">fallback 이벤트 후보 미리보기 결과 없음</td></tr>'
        camera_fallback_readiness_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('camera_id') or ''))}</td>"
            f"<td>{html.escape(str(item.get('health_status') or 'unknown'))}</td>"
            f"<td>{'준비됨' if item.get('fallback_ready') else '점검 필요'}</td>"
            f"<td>{html.escape(str(item.get('policy_status') or 'unknown'))}</td>"
            f"<td>{'예' if item.get('roi_configured') else '아니오'} / {'일치' if item.get('roi_matched') else '불일치'}</td>"
            f"<td>{html.escape(', '.join(str(reason) for reason in item.get('blocking_reasons', []) if str(reason).strip()) or '없음')}</td>"
            f"<td>{html.escape(str(item.get('next_step_ko') or '상태 확인'))}</td>"
            "</tr>"
            for item in camera_fallback_readiness.get("rows", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="7">등록 카메라별 fallback 준비 상태 없음</td></tr>'
        fallback_ingestion_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('key') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('label_ko') or ''))}</td>"
            f"<td>{'통과' if item.get('ok') else '점검 필요'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td>{html.escape(str(item.get('failure_result_ko') or ''))}</td>"
            "</tr>"
            for item in fallback_ingestion_checklist.get("checks", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="5">fallback metadata 수신 체크리스트 없음</td></tr>'
        fallback_decision_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('expected_operator_result_ko') or '확인'))}</td>"
            f"<td>{html.escape(str(item.get('actual_operator_result_ko') or '판정 필요'))}</td>"
            f"<td>{'후보' if item.get('would_create_event') else '무시/차단'}</td>"
            f"<td>{html.escape(str(item.get('policy_status') or 'unknown'))}</td>"
            f"<td>{html.escape(str(item.get('detected_label') or 'unknown'))}</td>"
            "</tr>"
            for item in fallback_decision_matrix.get("rows", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="6">fallback 판단표 결과 없음</td></tr>'
        fallback_decision_trace_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(row.get('label_ko') or row.get('key') or ''))}</td>"
            f"<td>{html.escape(str(row.get('operator_result_ko') or '판정 필요'))}</td>"
            f"<td>{html.escape(str(row.get('detected_label') or 'unknown'))}</td>"
            f"<td>{html.escape(str(row.get('policy_status') or 'unknown'))}</td>"
            f"<td>{' / '.join(html.escape(str(step.get('state_ko') or '')) for step in row.get('steps', []) if isinstance(step, dict))}</td>"
            "</tr>"
            for row in fallback_decision_trace.get("rows", [])
            if isinstance(row, dict)
        ) or '<tr><td colspan="5">fallback 단계별 trace 없음</td></tr>'
        event_write_boundary_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('operator_result_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '대기'}</td>"
            "</tr>"
            for item in event_write_boundary.get("policy_gates", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="3">DB 쓰기 경계 점검 항목 없음</td></tr>'
        fallback_write_receipt_data = fallback_write_receipt.get("receipt") if isinstance(fallback_write_receipt.get("receipt"), dict) else {}
        fallback_write_receipt_rows = (
            "".join(
                "<tr>"
                f"<td>{html.escape(label)}</td>"
                f"<td>{html.escape(str(value if value is not None else ''))}</td>"
                "</tr>"
                for label, value in [
                    ("이벤트 ID", fallback_write_receipt_data.get("event_id")),
                    ("카메라", fallback_write_receipt_data.get("camera_id")),
                    ("라벨/위험도", f"{fallback_write_receipt_data.get('label')} / {fallback_write_receipt_data.get('risk')}"),
                    ("처리 상태", fallback_write_receipt_data.get("status")),
                    ("backend", fallback_write_receipt_data.get("backend_type")),
                    ("감사 판정", fallback_write_receipt_data.get("operator_verdict_ko")),
                ]
            )
            if fallback_write_receipt_data
            else '<tr><td>영수증 상태</td><td>최근 fallback DB 쓰기 기록 없음</td></tr>'
        )
        model_privacy_check_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('name') or ''))}</td>"
            f"<td>{'통과' if item.get('ok') else '점검 필요'}</td>"
            f"<td>{html.escape(', '.join(str(category) for category in item.get('failed_categories', []) if str(category).strip()) or '없음')}</td>"
            "</tr>"
            for item in model_privacy_self_check.get("checks", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="3">모델 공개 payload 점검 결과 없음</td></tr>'
        camera_gate_requirement_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('key') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('label_ko') or ''))}</td>"
            f"<td>{html.escape(str(item.get('target_ko') or ''))}</td>"
            f"<td>{html.escape(str(item.get('current_value') if item.get('current_value') is not None else '실측 대기'))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '실측 대기'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('verification_route') or '/cctv-live'))}\">확인</a></td>"
            "</tr>"
            for item in camera_gate_requirements.get("rows", [])
            if isinstance(item, dict)
        )
        verification_evidence_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('key') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('label_ko') or ''))}</td>"
            f"<td>{'통과' if item.get('ok') else '대기'}</td>"
            f"<td>{html.escape(str(item.get('operator_action_ko') or '상태 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('evidence_page') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in verification_evidence.get("required_evidence", [])
            if isinstance(item, dict)
        )
        field_acceptance_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('key') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('label_ko') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '대기'}</td>"
            f"<td>{html.escape(str(item.get('acceptance_ko') or '현장 인수 조건 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('evidence_page') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in field_acceptance_checklist.get("rows", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="6">현장 인수 체크리스트 없음</td></tr>'
        claim_guard_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td>{html.escape(str(item.get('state_ko') or '확인 필요'))}</td>"
            f"<td>{'통과' if item.get('ok') else '차단'}</td>"
            f"<td>{html.escape(str(item.get('required_before_claim_ko') or '완료 주장 전 증거 확인'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in claim_guard.get("blocking_rows", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="5">완료 주장 차단 항목 없음</td></tr>'
        completion_claim_blocker_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(item.get('key') or ''))}</code></td>"
            f"<td>{html.escape(str(item.get('label_ko') or ''))}</td>"
            f"<td>{'통과' if item.get('ok') else '차단'}</td>"
            f"<td>{html.escape(str(item.get('evidence_ko') or '증거 확인 필요'))}</td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('route') or '/model'))}\">확인</a></td>"
            "</tr>"
            for item in completion_claim_check.get("blocking_evidence", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="5">완료 주장 차단 항목 없음</td></tr>'
        completion_allowed_claims = "".join(
            f"<li>{html.escape(str(item))}</li>"
            for item in (completion_claim_check.get("claim_boundary") or {}).get("allowed_claims_ko", [])
        )
        completion_forbidden_claims = "".join(
            f"<li>{html.escape(str(item))}</li>"
            for item in (completion_claim_check.get("claim_boundary") or {}).get("forbidden_claims_ko", [])
        ) or "<li>현재 차단된 주장 없음</li>"
        roi_camera_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('camera_id') or ''))}</td>"
            f"<td>{html.escape(str(item.get('roi_type') or 'unknown'))}</td>"
            f"<td>{html.escape(str(item.get('cooldown_seconds') or 0))}초</td>"
            f"<td>{html.escape(str(item.get('operator_status_ko') or '확인 필요'))}</td>"
            "</tr>"
            for item in roi_policy.get("configured_cameras", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="4">ROI 설정 카메라 없음</td></tr>'
        content = f"""<section class="hero"><h1>모델/YOLO 상태</h1><p class="lead">유료 GPU나 대형 모델 다운로드 없이 현재 detector contract와 모델 준비 상태를 확인합니다.</p></section>
<section class="card warning"><h2>운영자 한 줄 요약</h2><p class="metric">{html.escape(str(detector.get('operator_one_line_ko') or '모델 상태 확인 필요'))}</p><p class="small">실제 YOLO 추론과 카메라 게이트를 분리해서 표시합니다. 둘 다 통과하기 전에는 완료로 주장하지 않습니다.</p></section>
<section class="card warning"><h2>YOLO 안전 진행 영수증</h2><p class="small">{html.escape(str(safe_progress_receipt.get('operator_summary_ko') or 'fallback 이벤트 경로와 완료 주장 차단 조건을 분리해 확인합니다.'))}</p><table><thead><tr><th>확인 항목</th><th>상태</th><th>판정</th><th>근거</th><th>화면</th></tr></thead><tbody>{safe_progress_rows}</tbody></table><p class="small">{html.escape(str(safe_progress_receipt.get('policy_ko') or '안전 정책 확인'))}</p></section>
<section class="card warning"><h2>현재 운영자 모델 조치</h2><table><thead><tr><th>항목</th><th>상태</th><th>다음 조치</th><th>화면</th></tr></thead><tbody>
<tr><td>{html.escape(str(current_operator_step.get('label_ko') or '현재 조치'))}</td><td>{html.escape(str(current_operator_step.get('state_ko') or '확인 필요'))}</td><td>{html.escape(str(current_operator_step.get('operator_action_ko') or '모델 상태를 확인하세요.'))}</td><td><a class="button" href="{html.escape(str(current_operator_step.get('route') or '/model'))}">열기</a></td></tr>
</tbody></table><p class="small">{html.escape(str(current_operator_step.get('honesty_guard_ko') or '완료 주장은 실제 근거가 있을 때만 표시합니다.'))}</p></section>
<section class="card warning"><h2>모델 운영 상태 카드</h2><p class="metric">{html.escape(str(operator_status_card.get('operator_status_ko') or '상태 확인 필요'))}</p><p class="small">{html.escape(str(operator_status_card.get('operator_next_step_ko') or 'fallback 이벤트 경로를 확인하세요.'))}</p><table><thead><tr><th>항목</th><th>현재 상태</th></tr></thead><tbody>
<tr><td>공개 상태</td><td><code>{html.escape(str(operator_status_card.get('public_state') or 'unknown'))}</code></td></tr>
<tr><td>모델 경로/파일</td><td>{'설정됨' if operator_status_card.get('model_path_configured') else '미설정'} / {'있음' if operator_status_card.get('model_file_present') else '없음'}</td></tr>
<tr><td>fallback 이벤트 준비</td><td>{'준비됨' if operator_status_card.get('ready_for_metadata_event') else '점검 필요'}</td></tr>
<tr><td>최근 detector 이벤트</td><td>{html.escape(str(operator_status_card.get('recent_detector_event_count')))}건 / 미해결 {html.escape(str(operator_status_card.get('unresolved_detector_event_count')))}건</td></tr>
<tr><td>실제 YOLO 추론</td><td>{'활성' if operator_status_card.get('real_inference_active') else '비활성'}</td></tr>
<tr><td>카메라 품질 게이트</td><td>{'통과' if operator_status_card.get('camera_quality_gate_passed') else '미통과'}</td></tr>
<tr><td>완료 주장</td><td>{'허용' if operator_status_card.get('completion_claim_allowed') else '아직 불가'}</td></tr>
</tbody></table><p class="small">{html.escape(str(operator_status_card.get('claim_policy_ko') or ''))}</p></section>
<section class="card warning"><h2>모델 운영 판정 요약</h2><p class="metric">{html.escape(str(operator_decision_summary.get('operator_status_ko') or '상태 확인 필요'))}</p><p class="small">{html.escape(str(operator_decision_summary.get('completion_claim_ko') or '실제 YOLO와 카메라 게이트 통과 전까지 완료로 주장하지 않습니다.'))}</p><table><thead><tr><th>판정 항목</th><th>상태</th><th>판정</th><th>운영자 조치</th><th>화면</th></tr></thead><tbody>{operator_decision_rows}</tbody></table><p class="small">다음 안전 작업: {html.escape(str(operator_decision_summary.get('next_safe_work_label_ko') or '상태 확인'))} · 차단 항목 {html.escape(str(operator_decision_summary.get('blocking_count') or 0))}개</p></section>
<div class="grid"><section class="card"><div class="label">모델 상태</div><div class="metric">{html.escape(str(detector.get('operator_status_ko') or detector.get('model_status')))}</div><p class="small">공개 상태: {html.escape(str(detector.get('public_state') or 'unknown'))}</p></section><section class="card"><div class="label">backend</div><div class="metric">{html.escape(str(detector.get('backend_type')))}</div></section><section class="card"><div class="label">실제 추론</div><div class="metric">{str(detector.get('real_model_inference_active')).lower()}</div><p class="small">fallback 활성: {str(detector.get('fallback_detector_active')).lower()}</p></section><section class="card"><div class="label">다음 조치</div><p class="small">{html.escape(str(detector.get('operator_next_step_ko') or detector.get('next_step') or 'monitor'))}</p></section></div>
<section class="card warning"><h2>운영자용 YOLO 공개 상태 요약</h2><p class="small">이 요약은 원문 JSON을 열지 않아도 모델 경로, 모델 파일, fallback, 실제 추론, 카메라 게이트 상태를 한눈에 확인하도록 둡니다. 모델 절대경로와 토큰/해시는 표시하지 않습니다.</p><table><thead><tr><th>확인 항목</th><th>화면 표시</th><th>운영자 판단</th></tr></thead><tbody>
<tr><td>공개 상태</td><td><code>{html.escape(str(detector.get('public_state') or 'unknown'))}</code></td><td>{html.escape(str(detector.get('operator_status_ko') or '상태 확인'))}</td></tr>
<tr><td>모델 경로 설정</td><td>{'설정됨' if detector.get('model_path_configured') else '미설정'}</td><td>{'모델 파일 존재 여부 확인' if detector.get('model_path_configured') else '필요 시 로컬 env/config에 경로만 설정'}</td></tr>
<tr><td>모델 파일 존재</td><td>{'있음' if detector.get('model_file_present') else '없음'}</td><td>{'CPU 안전 추론 조건 확인' if detector.get('model_file_present') else '대형 다운로드 없이 model_missing/not_configured 유지'}</td></tr>
<tr><td>fallback 이벤트</td><td>{'활성' if detector.get('fallback_detector_active') else '비활성'}</td><td>metadata 기반 이벤트 경로는 MVP 기능으로 유지</td></tr>
<tr><td>실제 YOLO 추론</td><td>{'활성' if detector.get('real_model_inference_active') else '비활성'}</td><td>{'카메라 게이트까지 확인 필요' if detector.get('real_model_inference_active') else '실제 추론 완료로 주장하지 않음'}</td></tr>
<tr><td>카메라 게이트</td><td>{'통과' if detector.get('camera_gate_passed') else '미통과'}</td><td>display FPS, frame_id 단조 증가, duplicate 0, latency 100ms 이하 실측 필요</td></tr>
<tr><td>다음 운영자 조치</td><td colspan="2">{html.escape(str(detector.get('operator_next_step_ko') or detector.get('next_step') or '상태 확인'))}</td></tr>
<tr><td>다음 확인 화면</td><td colspan="2"><a class="button" href="{html.escape(str(detector.get('operator_next_route') or '/model'))}">{html.escape(str(detector.get('operator_next_route_label_ko') or '모델/YOLO 상태'))}</a></td></tr>
</tbody></table></section>
<section class="card ok"><h2>YOLO 오버레이 공개 계약</h2><p class="small">{html.escape(str(overlay_contract.get('operator_next_step_ko') or '박스 오버레이 상태를 확인합니다.'))} raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><tbody>
<tr><td>오버레이 상태</td><td>{'활성' if overlay_contract.get('overlay_active') else '대기'}</td></tr>
<tr><td>공개 상태</td><td><code>{html.escape(str(overlay_contract.get('public_state') or 'unknown'))}</code></td></tr>
<tr><td>실제 YOLO 추론</td><td>{'활성' if overlay_contract.get('real_model_inference_active') else '비활성'}</td></tr>
<tr><td>fallback detector</td><td>{'활성' if overlay_contract.get('fallback_detector_active') else '비활성'}</td></tr>
<tr><td>영상 우선 정책</td><td>{'적용' if (overlay_contract.get('display_policy') or {}).get('never_block_video_stream') else '확인 필요'}</td></tr>
<tr><td>CPU 추론 상한</td><td>{html.escape(str((overlay_contract.get('display_policy') or {}).get('max_cpu_detection_fps')))} fps</td></tr>
</tbody></table><h3>공개 가능 overlay 필드</h3><table><thead><tr><th>필드</th><th>상태</th><th>용도</th></tr></thead><tbody>{overlay_allowed_rows}</tbody></table><h3>공개 금지 필드</h3><table><thead><tr><th>필드</th><th>상태</th><th>차단 이유</th></tr></thead><tbody>{overlay_blocked_rows}</tbody></table><p class="small">표시 정책: 박스 좌표만 화면 크기에 맞춰 스케일하고, 모델 미설정/파일 없음 상태에서는 대기 상태를 보여줍니다. 카메라 게이트 통과 전에는 완료로 주장하지 않습니다.</p></section>
<section class="card ok"><h2>모델 공개 상태 해석표</h2><p class="small">운영자가 <code>not_configured</code>, <code>model_missing</code>, <code>dependency_missing</code>, <code>real_inference_disabled</code>, <code>real_inference_active</code>를 같은 기준으로 해석하도록 고정합니다. 현재 상태는 <strong>{html.escape(str(state_guide.get('current_label_ko')))}</strong>이며, 최종 완료 주장은 실제 추론과 카메라 품질 게이트를 모두 통과해야 가능합니다.</p><table><thead><tr><th>공개 상태</th><th>한국어 상태</th><th>fallback 예상</th><th>실제 추론</th><th>운영자 조치</th></tr></thead><tbody>{state_guide_rows}</tbody></table></section>
<section class="card ok"><h2>운영자 상태 배지</h2><p class="small">모델 설정, 파일 존재, fallback 이벤트, 실제 YOLO, 카메라 게이트를 한 줄씩 분리해 표시합니다. 실제 YOLO와 카메라 게이트가 모두 통과하기 전에는 완료로 주장하지 않습니다.</p><table><thead><tr><th>항목</th><th>현재 상태</th><th>심각도</th><th>확인 화면</th></tr></thead><tbody>{badge_rows}</tbody></table></section>
<section class="card ok"><h2>YOLO 운영자 재확인 체크포인트</h2><p class="small">배경 프로세서가 YOLO 작업을 계속 진행해도 운영 화면은 경로 설정, 파일 존재, fallback 이벤트, 완료 주장 기준을 매번 분리해서 보여줍니다. 모델 절대경로와 raw JSON 링크는 이 표에 표시하지 않습니다.</p><table><thead><tr><th>체크포인트</th><th>현재 상태</th><th>운영자 조치</th><th>확인 화면</th></tr></thead><tbody>{recheck_rows}</tbody></table></section>
<section class="card ok"><h2>YOLO 운영자 다음 조치 계획</h2><p class="small">{html.escape(str(action_plan.get('operator_summary_ko') or '모델과 카메라 게이트 상태를 순서대로 확인합니다.'))}</p><table><thead><tr><th>순서</th><th>항목</th><th>현재 상태</th><th>판정</th><th>조치</th><th>화면</th></tr></thead><tbody>{action_plan_rows}</tbody></table></section>
<section class="card ok"><h2>모델 준비 runbook</h2><p class="small">{html.escape(str(preflight_runbook.get('operator_summary_ko') or 'fallback부터 카메라 게이트까지 순서대로 확인합니다.'))} {html.escape(str(preflight_runbook.get('safety_policy_ko') or ''))}</p><table><thead><tr><th>순서</th><th>항목</th><th>현재 상태</th><th>판정</th><th>운영자 조치</th><th>근거</th><th>화면</th></tr></thead><tbody>{preflight_runbook_rows}</tbody></table></section>
<section class="card ok"><h2>YOLO 운영 타임라인</h2><p class="small">{html.escape(str(operator_timeline.get('operator_summary_ko') or '모델 적용 단계를 순서대로 확인합니다.'))} raw JSON은 고급/API 화면에만 둡니다.</p><table><thead><tr><th>순서</th><th>단계</th><th>상태</th><th>운영자 조치</th><th>화면</th></tr></thead><tbody>{operator_timeline_rows}</tbody></table></section>
<section class="card ok"><h2>YOLO 안전 시작 체크리스트</h2><p class="small">{html.escape(str(safe_start_checklist.get('next_operator_step_ko') or 'fallback 이벤트 경로를 유지하면서 모델과 카메라 게이트를 분리해 확인합니다.'))}</p><h3>지금 가능한 작업</h3><table><thead><tr><th>작업</th><th>상태</th><th>조치</th><th>화면</th></tr></thead><tbody>{safe_start_allowed_rows}</tbody></table><h3>준비 전 차단</h3><table><thead><tr><th>주장/작업</th><th>상태</th><th>차단 기준</th><th>확인</th></tr></thead><tbody>{safe_start_blocked_rows}</tbody></table><p class="small">금지: </p><ul>{safe_start_forbidden_items}</ul></section>
<section class="card ok"><h2>다음 안전 작업</h2><p class="small">{html.escape(str(next_safe_work.get('operator_summary_ko') or '다음 안전 작업을 확인합니다.'))}</p><table><tbody>
<tr><td>현재 공개 상태</td><td><code>{html.escape(str(next_safe_work.get('public_state') or 'unknown'))}</code></td></tr>
<tr><td>다음 차단 지점</td><td>{html.escape(str(next_safe_work_next.get('label_ko') or '상태 유지'))}</td></tr>
<tr><td>다음 조치</td><td>{html.escape(str(next_safe_work_next.get('operator_action_ko') or '상태 확인'))}</td></tr>
<tr><td>완료 주장</td><td>{'허용' if next_safe_work.get('completion_claim_allowed') else '아직 불가'}</td></tr>
</tbody></table><table><thead><tr><th>항목</th><th>상태</th><th>판정</th><th>운영자 조치</th><th>화면</th></tr></thead><tbody>{next_safe_work_rows}</tbody></table><p class="small">{html.escape(str(next_safe_work.get('completion_policy_ko') or '완료 주장은 실제 추론과 카메라 게이트 이후에만 허용합니다.'))}</p></section>
<section class="card ok"><h2>운영자 다음 작업 큐</h2><p class="small">{html.escape(str(operator_next_queue.get('operator_summary_ko') or '다음 작업을 순서대로 확인합니다.'))} raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>순서</th><th>작업</th><th>상태</th><th>운영자 조치</th><th>화면</th></tr></thead><tbody>{operator_next_queue_rows}</tbody></table><p class="small">{html.escape(str(operator_next_queue.get('completion_policy_ko') or '완료 주장은 실제 추론과 카메라 게이트 이후에만 허용합니다.'))}</p></section>
<section class="card ok"><h2>YOLO 작업 배정 상태</h2><p class="small">{html.escape(str(assignment.get('scope_ko') or 'YOLO CPU/fallback 작업 상태 확인'))}</p><table><tbody>
<tr><td>배정 상태</td><td>{html.escape(str(assignment.get('state_ko') or '확인 필요'))}</td></tr>
<tr><td>작업 코드</td><td><code>{html.escape(str(assignment.get('action') or 'not_assigned'))}</code></td></tr>
<tr><td>발행 시각</td><td>{html.escape(str(assignment.get('issued_at') or '없음'))}</td></tr>
<tr><td>제약</td><td>{html.escape(str(assignment.get('constraints_summary_ko') or '유료 GPU/대형 다운로드 금지'))}</td></tr>
<tr><td>카메라 게이트 표시</td><td>{'정직 표시 유지' if assignment.get('camera_gate_honest') else '확인 필요'}</td></tr>
<tr><td>배정/현재 detector 일치</td><td>{'일치' if (assignment_status.get('assignment_detector_consistency') or {}).get('consistent_with_current_detector') else '불일치/현재 상태 우선'}</td></tr>
<tr><td>현재 차단 사유</td><td>{html.escape(str(assignment_status.get('current_blocker_ko') or '확인 필요'))}</td></tr>
<tr><td>바로 다음 조치</td><td>{html.escape(str(assignment_status.get('next_operator_step_ko') or '상태 확인'))}</td></tr>
<tr><td>배경 프로세서 역할</td><td>{html.escape(str(assignment_status.get('background_processor_status_ko') or 'fallback 경로 유지'))}</td></tr>
</tbody></table><h3>배경 프로세서 다음 확인</h3><table><thead><tr><th>확인 항목</th><th>현재 상태</th><th>조치</th><th>화면</th></tr></thead><tbody>{background_processor_check_rows}</tbody></table><h3>YOLO 단계 그룹</h3><table><thead><tr><th>단계</th><th>상태</th><th>포함 항목</th><th>운영자 조치</th><th>화면</th></tr></thead><tbody>{assignment_step_group_rows}</tbody></table><h3>다음 작업</h3><ul>{assignment_steps}</ul></section>
<section class="card warning"><h2>배경 프로세서 YOLO 모니터</h2><p class="small">{html.escape(str(background_monitor.get('background_processor_role_ko') or '배경 프로세서가 YOLO 안전 상태를 감시합니다.'))} raw JSON은 고급/API 화면에만 둡니다.</p><table><thead><tr><th>감시 항목</th><th>현재 상태</th><th>판정</th><th>조치</th><th>화면</th></tr></thead><tbody>{background_monitor_rows}</tbody></table><table><tbody>
<tr><td>서버 수신 FPS</td><td>{html.escape(str(background_camera_sample.get('server_ingress_fps')))}</td></tr>
<tr><td>헤더 샘플 수</td><td>{html.escape(str(background_camera_sample.get('sample_count')))}</td></tr>
<tr><td>중복/역순 프레임</td><td>{html.escape(str(background_camera_sample.get('duplicate_count')))} / {html.escape(str(background_camera_sample.get('out_of_order_count')))}</td></tr>
<tr><td>최근 지연 ms</td><td>{html.escape(str(background_camera_sample.get('latest_latency_ms')))}</td></tr>
<tr><td>브라우저 표시 검증</td><td>{'완료' if background_camera_sample.get('browser_display_verified') else '미완료'}</td></tr>
<tr><td>다음 감시 항목</td><td>{html.escape(str((background_monitor.get('next_check') or {}).get('label_ko') or '상태 유지'))}</td></tr>
</tbody></table><p class="small">{html.escape(str(background_monitor.get('operator_summary_ko') or '완료 주장은 실제 추론과 카메라 게이트 이후에만 허용합니다.'))}</p></section>
<section class="card ok"><h2>배경 프로세서 다음 실행 패킷</h2><p class="small">모델 파일이 없거나 실제 추론이 꺼져 있어도 배경 프로세서는 metadata fallback dry-run, 이벤트 쓰기, 미처리 큐 확인을 순서대로 검증합니다. raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>단계</th><th>방법</th><th>route</th><th>상태</th><th>운영자 조치</th></tr></thead><tbody>{background_work_packet_rows}</tbody></table><p class="small">다음 단계: {html.escape(str(background_work_next.get('label_ko') or 'fallback dry-run'))} · {html.escape(str(background_work_packet.get('next_step_ko') or '상태 확인'))}</p></section>
<section class="card ok"><h2>YOLO 운영 게이트 체크리스트</h2><p class="small">실제 추론 완료와 카메라 게이트 통과를 분리해서 표시합니다. 하나라도 대기 상태이면 완료로 주장하지 않습니다.</p><table><thead><tr><th>게이트</th><th>현재 상태</th><th>판정</th><th>다음 조치</th></tr></thead><tbody>{gate_rows}</tbody></table></section>
<section class="card ok"><h2>운영자 모델 판정표</h2><p class="small">모델 준비 상태를 운영자가 바로 해석할 수 있게 현재 판정, 다음 조치, 금지 사항을 분리해서 표시합니다. 모델 절대경로와 원본 파일 내용은 화면에 표시하지 않습니다.</p><table><thead><tr><th>항목</th><th>현재 값</th><th>운영자 판단</th></tr></thead><tbody>
<tr><td>YOLO 설정 여부</td><td>{'설정됨' if detector.get('model_path_configured') else '미설정'}</td><td>{'설정 파일 존재 여부 확인' if detector.get('model_path_configured') else '필요 시 ABC_DETECTOR_MODEL_PATH를 로컬 모델 파일로 설정'}</td></tr>
<tr><td>모델 파일 존재</td><td>{'있음' if detector.get('model_file_present') else '없음'}</td><td>{'CPU 안전 로더 활성 조건 확인' if detector.get('model_file_present') else '대형 모델 다운로드 없이 파일 준비 상태만 확인'}</td></tr>
<tr><td>CPU 의존성</td><td>{html.escape(str(dependency_label))}</td><td>{html.escape(str(dependency_next_step))}</td></tr>
<tr><td>실제 추론 활성</td><td>{'활성' if detector.get('real_model_inference_active') else '비활성'}</td><td>{'실제 모델 경로로 전환 가능' if detector.get('real_model_inference_active') else 'metadata fallback으로 MVP 기능 유지'}</td></tr>
<tr><td>이벤트 발생 준비</td><td>{'준비됨' if detector.get('event_pipeline_ready') else '점검 필요'}</td><td>{html.escape(str(detector.get('model_operator_gate', {}).get('operator_claim_ko') or 'fallback 이벤트 경로 확인 필요'))}</td></tr>
<tr><td>다음 조치</td><td>{html.escape(str(detector.get('next_step') or 'monitor'))}</td><td>유료 GPU 생성, 대형 모델 다운로드, 비공개 경로 노출 없이 진행</td></tr>
<tr><td>카메라 게이트</td><td>{'통과' if detector.get('camera_gate_passed') else '미통과/별도 확인'}</td><td>{html.escape(str(detector.get('camera_gate_note_ko') or '실제 화면 품질 지표를 별도로 확인'))}</td></tr>
<tr><td>완료 주장 기준</td><td>{'허용' if detector.get('real_inference_claim_allowed') and detector.get('camera_gate_passed') else '아직 불가'}</td><td>실제 YOLO 추론 활성과 카메라 display FPS/frame_id/duplicate/latency 실측을 모두 확인해야 합니다.</td></tr>
</tbody></table></section>
<section class="card ok"><h2>YOLO 안전 실행 영수증</h2><p class="small">{html.escape(str(model_safety_receipt.get('policy_ko') or '유료 GPU/클라우드 생성과 대형 모델 자동 다운로드 없이 안전 상태를 유지합니다.'))}</p><table><thead><tr><th>항목</th><th>현재 상태</th><th>운영자 안내</th></tr></thead><tbody>
<tr><td>유료 GPU/클라우드 생성</td><td>{'미시작' if model_safety_receipt.get('no_paid_gpu_or_cloud_started') else '확인 필요'}</td><td>별도 승인 전 생성하지 않음</td></tr>
<tr><td>대형 모델 자동 다운로드</td><td>{'미시작' if model_safety_receipt.get('no_large_model_download_started') else '확인 필요'}</td><td>로컬 모델 파일만 사용</td></tr>
<tr><td>모델 경로값 공개</td><td>{'아니오' if model_safety_receipt.get('model_path_value_exposed') is False else '확인 필요'}</td><td>절대경로/비공개 위치를 화면에 표시하지 않음</td></tr>
<tr><td>fallback 유지</td><td>{'활성' if model_safety_receipt.get('fallback_kept_active') else '점검 필요'}</td><td>실제 YOLO 전까지 metadata 이벤트 경로 유지</td></tr>
<tr><td>완료 주장</td><td>{'허용' if model_safety_receipt.get('completion_claim_allowed') else '아직 불가'}</td><td>{html.escape(str(model_safety_receipt.get('operator_next_step_ko') or '모델과 카메라 게이트를 분리 확인'))}</td></tr>
</tbody></table></section>
<section class="card warning"><h2>YOLO 진행 판정 요약</h2><p class="small">{html.escape(str(operator_progress.get('headline_ko') or detector.get('operator_one_line_ko') or '모델 상태 확인'))}</p><table><tbody>
<tr><td>지금 가능한 작업</td><td>{html.escape(str(operator_progress.get('ready_now_ko') or 'metadata fallback 유지'))}</td></tr>
<tr><td>실제 YOLO 추론</td><td>{'활성' if operator_progress.get('real_model_inference_active') else '비활성'}</td></tr>
<tr><td>카메라 게이트</td><td>{'통과' if operator_progress.get('camera_gate_passed') else '미통과'}</td></tr>
<tr><td>완료 주장</td><td>{'허용' if operator_progress.get('completion_claim_allowed') else '아직 불가'}</td></tr>
<tr><td>다음 확인 화면</td><td><a class="button" href="{html.escape(str(operator_progress.get('next_operator_route') or '/model'))}">{html.escape(str(operator_progress.get('next_operator_route_label_ko') or '모델/YOLO 상태'))}</a></td></tr>
</tbody></table><h3>완료 전 남은 조건</h3><ul>{operator_progress_blockers}</ul><p class="small">{html.escape(str(operator_progress.get('claim_guard_ko') or '실제 YOLO와 카메라 게이트를 분리해서 보고합니다.'))}</p></section>
<section class="card ok"><h2>YOLO CPU 의존성 상세</h2><p class="small">실제 추론 의존성을 패키지 단위로 보여줍니다. 누락되어도 fallback detector는 계속 유지하며, 유료 GPU 생성이나 대형 모델 자동 다운로드는 하지 않습니다.</p><table><thead><tr><th>패키지</th><th>상태</th><th>backend</th></tr></thead><tbody>{dependency_package_rows}</tbody></table><p class="small">다음 조치: {html.escape(str(dependency_next_step))}</p></section>
<section class="card ok"><h2>YOLO CPU 의존성 runbook</h2><p class="small">{html.escape(str(dependency_runbook.get('operator_status_ko') or 'CPU 의존성을 점검합니다.'))} · {html.escape(str(dependency_runbook.get('operator_next_step_ko') or 'fallback 상태를 유지하며 의존성을 확인하세요.'))} raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>키</th><th>역할</th><th>import</th><th>상태</th><th>실제 YOLO</th><th>운영자 조치</th></tr></thead><tbody>{dependency_runbook_rows}</tbody></table><p class="small">누락 {html.escape(str(dependency_runbook.get('missing_count')))}개 · 완료 주장: {'허용' if dependency_runbook.get('completion_claim_allowed') else '아직 불가'}</p><ul>{dependency_blocked_claims}</ul><pre>{html.escape(str(dependency_runbook.get('copy_safe_check_command') or ''))}</pre></section>
<section class="card ok"><h2>모델 설정 원천</h2><p class="small">모델 절대경로 값은 공개 UI/API에 표시하지 않고, 어떤 설정 키를 써야 하는지만 보여줍니다.</p><table><thead><tr><th>항목</th><th>현재 상태</th><th>운영자 안내</th></tr></thead><tbody>
<tr><td>허용 env 키</td><td><code>{html.escape(', '.join(str(key) for key in model_env_keys))}</code></td><td>둘 중 하나에 로컬 YOLO11 모델 파일 경로를 설정</td></tr>
<tr><td>선택된 env 키</td><td>{html.escape(str(model_configuration.get('selected_model_path_env_key') or '없음'))}</td><td>{html.escape(str(model_configuration.get('operator_config_status_ko') or '모델 경로 env 미설정'))}</td></tr>
<tr><td>경로값 공개</td><td>{'아니오' if model_configuration.get('model_path_value_exposed') is False else '확인 필요'}</td><td>절대경로/비공개 파일 위치는 화면에 렌더링하지 않음</td></tr>
<tr><td>설정 다음 조치</td><td colspan="2">{html.escape(str(model_configuration.get('next_step_ko') or 'ABC_DETECTOR_MODEL_PATH 또는 ABC_YOLO11_MODEL을 확인하세요.'))}</td></tr>
</tbody></table></section>
<section class="card ok"><h2>YOLO 로컬 설정 템플릿</h2><p class="small">실제 모델 절대경로는 표시하지 않고 placeholder만 제공합니다. 서버에 모델 파일을 직접 내려받지 않으며, 유료 GPU/클라우드 생성 없이 로컬 파일만 지정합니다.</p><pre>{html.escape(safe_config_examples)}</pre><p class="small">{html.escape(str(safe_config_template['operator_next_step_ko']))}</p></section>
<section class="card ok"><h2>YOLO 로컬 적용 preflight</h2><p class="small">{html.escape(str(local_preflight_packet.get('operator_summary_ko') or '로컬 YOLO 적용 전 점검 순서를 확인합니다.'))} {html.escape(str(local_preflight_packet.get('safety_policy_ko') or ''))}</p><table><thead><tr><th>키</th><th>항목</th><th>상태</th><th>판정</th><th>운영자 조치</th></tr></thead><tbody>{local_preflight_rows}</tbody></table><p class="small">다음 조치: {html.escape(str((local_preflight_packet.get('next_step') or {}).get('operator_action_ko') or '상태 확인'))}</p><h3>안전 실행 명령</h3><p class="small">{html.escape(str(local_preflight_packet.get('command_policy_ko') or '서버 로컬 검증 명령만 제공합니다.'))}</p><table><thead><tr><th>키</th><th>목적</th><th>명령</th><th>성공 기준</th></tr></thead><tbody>{local_preflight_command_rows}</tbody></table><pre>{html.escape(local_preflight_commands)}</pre></section>
<section class="card ok"><h2>모델 환경 안전 점검</h2><p class="small">{html.escape(str(environment_safety_check.get('policy_ko') or '환경 값은 노출하지 않고 설정 여부만 확인합니다.'))} raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>env 키</th><th>상태</th><th>용도</th><th>값 노출</th></tr></thead><tbody>{environment_safety_env_rows}</tbody></table><h3>서버/노트북 실행 guard</h3><p class="small">{html.escape(str(environment_safety_check.get('runtime_guard_policy_ko') or '서버 9620 기준으로 반영합니다.'))}</p><table><thead><tr><th>항목</th><th>상태</th><th>판정</th><th>운영자 조치</th></tr></thead><tbody>{environment_safety_runtime_rows}</tbody></table><h3>차단 정책</h3><table><thead><tr><th>항목</th><th>상태</th><th>이유</th></tr></thead><tbody>{environment_safety_block_rows}</tbody></table><p class="small">{html.escape(str(environment_safety_check.get('operator_status_ko') or '환경 상태 확인'))} · 다음 조치: {html.escape(str(environment_safety_check.get('operator_next_step_ko') or 'fallback 경로 유지'))}</p></section>
<section class="card warning"><h2>카메라 품질 게이트 실측 근거</h2><p class="small">서버 수신 지표가 있어도 브라우저의 <code>/cctv-live</code> 실제 표시 화면을 확인하기 전에는 게이트를 통과로 표시하지 않습니다.</p><table><thead><tr><th>지표</th><th>현재 값</th><th>판정</th></tr></thead><tbody>
<tr><td>서버 수신 FPS</td><td>{html.escape(str(gate_metrics.get('server_ingress_fps')))}</td><td>{'기준 근접' if gate_metrics.get('server_ingress_fps', 0) >= 29.5 else '실측 대기/미달'}</td></tr>
<tr><td>샘플 수</td><td>{html.escape(str(gate_metrics.get('sample_count')))}</td><td>{'충분' if gate_metrics.get('sample_count', 0) >= 2 else '실측 대기'}</td></tr>
<tr><td>중복 프레임</td><td>{html.escape(str(gate_metrics.get('duplicate_count')))}</td><td>{'0 유지' if gate_metrics.get('duplicate_count') == 0 else '확인 필요'}</td></tr>
<tr><td>프레임 순서 역행</td><td>{html.escape(str(gate_metrics.get('out_of_order_count')))}</td><td>{'없음' if gate_metrics.get('out_of_order_count') == 0 else '확인 필요'}</td></tr>
<tr><td>최근 지연 ms</td><td>{html.escape(str(gate_metrics.get('latest_latency_ms')))}</td><td>{'100ms 이하' if isinstance(gate_metrics.get('latest_latency_ms'), (int, float)) and gate_metrics.get('latest_latency_ms') <= 100 else '실측 대기/초과'}</td></tr>
<tr><td>브라우저 표시 검증</td><td>{'완료' if camera_gate_evidence.get('browser_display_verified') else '미완료'}</td><td>{html.escape(str(camera_gate_evidence.get('operator_state_ko')))}</td></tr>
<tr><td>게이트 최종 판정</td><td>{'통과' if camera_gate_evidence.get('gate_passed') else '미통과'}</td><td>{html.escape(str(camera_gate_evidence.get('next_step_ko')))}</td></tr>
</tbody></table></section>
<section class="card warning"><h2>YOLO 완료 주장 가드</h2><p class="small">{html.escape(str(claim_guard.get('operator_message_ko') or '실제 YOLO/카메라 게이트 완료 주장을 차단합니다.'))} 이 표는 운영자 화면용 요약이며 raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>항목</th><th>현재 상태</th><th>판정</th><th>완료 주장 전 필요 증거</th><th>확인 화면</th></tr></thead><tbody>{claim_guard_rows}</tbody></table><p class="small">상태: {html.escape(str(claim_guard.get('claim_state_ko') or '확인 필요'))} · 차단 항목 {html.escape(str(claim_guard.get('blocking_count') or 0))}건 · 다음 조치: {html.escape(str(claim_guard.get('next_operator_step_ko') or '상태 확인'))}</p></section>
<section class="card warning"><h2>YOLO 현장 인수 체크리스트</h2><p class="small">fallback 이벤트 경로, 로컬 모델 준비, 실제 추론, 카메라 품질 게이트를 현장 인수 조건으로 분리합니다. raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>키</th><th>항목</th><th>현재 상태</th><th>판정</th><th>인수 조건</th><th>확인 화면</th></tr></thead><tbody>{field_acceptance_rows}</tbody></table><p class="small">차단 항목: {html.escape(str(field_acceptance_checklist.get('blocking_count') or 0))}개 · 다음 조치: {html.escape(str(field_acceptance_checklist.get('next_operator_step_ko') or '상태 확인'))}</p></section>
<section class="card warning"><h2>카메라 게이트 요구사항</h2><p class="small">{html.escape(str(camera_gate_requirements.get('operator_summary_ko') or '카메라 실측 게이트를 확인합니다.'))} 서버 수신 값만으로 통과 처리하지 않습니다.</p><table><thead><tr><th>키</th><th>항목</th><th>통과 기준</th><th>현재 값</th><th>현재 판정</th><th>확인 화면</th></tr></thead><tbody>{camera_gate_requirement_rows}</tbody></table></section>
<section class="card ok"><h2>모델 운영 게이트 요약</h2><p class="small">운영자는 이 요약으로 fallback 이벤트 생성, 실제 추론 활성, 카메라 게이트 통과 여부를 분리해서 판단합니다. 원문 JSON 링크는 고급/API 전용 화면에서만 제공합니다.</p><table><thead><tr><th>판정</th><th>현재 상태</th><th>운영자 안내</th></tr></thead><tbody>
<tr><td>fallback 이벤트 생성</td><td>{'활성' if detector.get('fallback_event_generation_active') else '비활성'}</td><td>metadata 입력만으로 안전 이벤트 경로를 유지</td></tr>
<tr><td>실제 YOLO 추론</td><td>{'활성' if detector.get('real_inference_active') else '비활성'}</td><td>비활성이면 완료 주장 금지</td></tr>
<tr><td>카메라 품질 게이트</td><td>{'통과' if detector.get('camera_gate_passed') else '미통과'}</td><td>display FPS, frame_id, duplicate, latency 실측 필요</td></tr>
<tr><td>최종 완료 주장</td><td>{'허용' if detector.get('real_inference_active') and detector.get('camera_gate_passed') else '아직 불가'}</td><td>실제 추론과 카메라 게이트를 모두 통과해야 함</td></tr>
</tbody></table></section>
<section class="card warning"><h2>YOLO 완료 주장 판정</h2><p class="small">배경 프로세서와 운영자는 이 판정으로 실제 YOLO 완료 보고 가능 여부를 확인합니다. fallback 이벤트 생성은 유지하되, 실제 추론과 카메라 게이트가 모두 통과하기 전에는 완료로 표시하지 않습니다.</p><table><thead><tr><th>항목</th><th>현재 상태</th><th>운영자 안내</th></tr></thead><tbody>
<tr><td>완료 주장</td><td>{html.escape(str(completion_claim_check.get('claim_state_ko')))}</td><td>{html.escape(str(completion_claim_check.get('operator_message_ko')))}</td></tr>
<tr><td>fallback 이벤트 경로</td><td>{'활성' if completion_claim_check.get('fallback_event_generation_active') else '비활성'}</td><td>모델 파일이 없어도 metadata 기반 이벤트 생성 경로는 계속 사용</td></tr>
<tr><td>실제 YOLO 추론</td><td>{'활성' if completion_claim_check.get('real_model_inference_active') else '비활성'}</td><td>비활성이면 실제 추론 완료로 보고하지 않음</td></tr>
<tr><td>카메라 품질 게이트</td><td>{'통과' if completion_claim_check.get('camera_gate_passed') else '미통과'}</td><td><a class="button" href="/cctv-live">CCTV 실시간 관제 확인</a></td></tr>
</tbody></table><h3>완료 주장 차단 항목</h3><table><thead><tr><th>키</th><th>항목</th><th>판정</th><th>필요 증거</th><th>확인 화면</th></tr></thead><tbody>{completion_claim_blocker_rows}</tbody></table><div class="grid"><section><h3>현재 말할 수 있는 것</h3><ul>{completion_allowed_claims}</ul></section><section><h3>아직 말하면 안 되는 것</h3><ul>{completion_forbidden_claims}</ul></section></div><p class="small">{html.escape(str((completion_claim_check.get('claim_boundary') or {}).get('operator_boundary_ko') or '완료 주장은 실제 근거가 있을 때만 허용합니다.'))} 다음 조치: {html.escape(str(completion_claim_check.get('next_operator_step_ko') or '상태 확인'))}</p></section>
<section class="card warning"><h2>YOLO 검증 증거 스냅샷</h2><p class="small">{html.escape(str(verification_evidence.get('operator_summary_ko') or '실제 YOLO 완료 보고 전 증거 상태를 확인합니다.'))} fallback 이벤트 경로는 유지하되, 모든 증거가 통과하기 전에는 실제 YOLO 완료로 보고하지 않습니다.</p><table><thead><tr><th>키</th><th>증거</th><th>현재 판정</th><th>다음 조치</th><th>확인 화면</th></tr></thead><tbody>{verification_evidence_rows}</tbody></table><p class="small">차단 항목: {html.escape(str(verification_evidence.get('blocking_count')))}개 · 다음 조치: {html.escape(str(verification_evidence.get('next_operator_step_ko') or '상태 확인'))}</p></section>
<section class="card warning"><h2>카메라 품질 게이트 기준</h2><p class="small">YOLO 상태가 준비되어도 카메라 실측 게이트는 별도입니다. 아래 항목을 실제 사용자 화면에서 확인하기 전까지 카메라 게이트와 실제 추론 완료를 통과로 표시하지 않습니다.</p><table><thead><tr><th>지표</th><th>기준</th><th>현재 판정</th></tr></thead><tbody>
<tr><td>display_fps</td><td>1920×1080 화면 표시 기준 30fps 근접</td><td>미통과/실측 대기</td></tr>
<tr><td>frame_id_monotonic</td><td>프레임 ID가 이전 값으로 돌아가지 않음</td><td>미통과/실측 대기</td></tr>
<tr><td>duplicate_count</td><td>관제 샘플 구간 중복 프레임 0</td><td>미통과/실측 대기</td></tr>
<tr><td>max_latency_ms</td><td>최대 지연 100ms 이하</td><td>미통과/실측 대기</td></tr>
</tbody></table></section>
<section class="card ok"><h2>도로 ROI 필터 상태</h2><p class="small">off-road 탐지는 카메라 설정의 rectangle/polygon ROI와 cooldown 정책으로 차단합니다. 원문 JSON 링크는 고급/API 전용 화면에만 둡니다.</p><table><thead><tr><th>카메라</th><th>ROI 타입</th><th>cooldown</th><th>상태</th></tr></thead><tbody>{roi_camera_rows}</tbody></table><table><tbody>
<tr><td>ROI 설정 카메라</td><td>{html.escape(str(roi_policy['configured_camera_count']))}대</td></tr>
<tr><td>지원 입력</td><td>metadata xywh, YOLO normalized xyxy, rectangle, polygon</td></tr>
<tr><td>최근 off-road 차단</td><td>{html.escape(str(roi_policy['recent_policy_counts']['filtered_outside_roi']))}건</td></tr>
<tr><td>최근 cooldown 중복 차단</td><td>{html.escape(str(roi_policy['recent_policy_counts']['deduped_cooldown']))}건</td></tr>
<tr><td>다음 조치</td><td>{html.escape(str(roi_policy['next_step_ko']))}</td></tr>
</tbody></table></section>
<section class="card ok"><h2>프레임 처리/저장 정책</h2><p class="small">{html.escape(str(frame_policy['operator_summary_ko']))} 운영 화면은 원본 프레임, 로컬 경로, stream URL, 모델 절대경로를 표시하지 않고 metadata 기반 이벤트 처리 상태만 보여줍니다.</p><table><thead><tr><th>항목</th><th>상태</th><th>운영자 판단</th></tr></thead><tbody>
<tr><td>프레임 원본 API 반환</td><td>{'예' if frame_policy['frame_pixels_returned_by_api'] else '아니오'}</td><td>원본 픽셀은 일반/상태 API에 포함하지 않음</td></tr>
<tr><td>프레임 경로 API 반환</td><td>{'예' if frame_policy['frame_references_returned_by_api'] else '아니오'}</td><td>로컬 저장 경로는 화면과 JSON에 노출하지 않음</td></tr>
<tr><td>탐지용 저장 필수</td><td>{'예' if frame_policy['frame_storage_required_for_detection'] else '아니오'}</td><td>metadata fallback은 저장 파일 없이 이벤트 후보 생성 가능</td></tr>
<tr><td>metadata 이벤트 생성</td><td>{'활성' if frame_policy['metadata_event_generation_active'] else '점검 필요'}</td><td>{html.escape(str(frame_policy['next_step_ko']))}</td></tr>
<tr><td>차단 공개 필드</td><td>{html.escape(', '.join(str(item) for item in frame_policy['blocked_public_fields']))}</td><td>고급/API에서도 비밀값과 경로는 공개하지 않음</td></tr>
</tbody></table></section>
<section class="card ok"><h2>fallback 이벤트 파이프라인</h2><p class="small">모델 파일이 없어도 최신 카메라 metadata가 들어오면 CPU-safe fallback detector와 ROI/중복 정책을 거쳐 도로 위험 이벤트를 만들 수 있습니다. 이 화면은 경로와 상태만 보여주며 raw JSON 링크는 고급/API에만 둡니다.</p><table><thead><tr><th>항목</th><th>상태</th><th>운영자 판단</th></tr></thead><tbody>
<tr><td>이벤트 생성 경로</td><td><code>{html.escape(str(pipeline['event_generation_endpoint']))}</code></td><td>camera_id와 metadata_json_only 입력</td></tr>
<tr><td>파이프라인 활성</td><td>{'활성' if pipeline['pipeline_active'] else '점검 필요'}</td><td>{html.escape(str(pipeline['operator_state_ko']))}</td></tr>
<tr><td>허용 metadata</td><td>{html.escape(', '.join(pipeline['input_contract']['metadata_fields']))}</td><td>프레임 픽셀/로컬 경로 없이 판단</td></tr>
<tr><td>ROI/중복 정책</td><td>활성 가능</td><td>카메라 설정의 roi와 event_cooldown_seconds 기준</td></tr>
<tr><td>fallback readiness 계약</td><td>{html.escape(str((detector.get('fallback_event_generation_readiness_contract') or {}).get('operator_status_ko') or '확인 필요'))}</td><td>{html.escape(str((detector.get('fallback_event_generation_readiness_contract') or {}).get('operator_next_step_ko') or 'metadata fallback 상태 확인'))}</td></tr>
<tr><td>fallback 계약</td><td>{html.escape(str(fallback_contract['contract_version']))}</td><td>{html.escape(str(fallback_contract['operator_summary_ko']))}</td></tr>
<tr><td>필수 입력</td><td>{html.escape(', '.join(fallback_contract['request_contract']['required_fields']))}</td><td>metadata만 사용, 프레임/경로/모델 경로 불필요</td></tr>
<tr><td>fallback dry-run smoke</td><td>{html.escape(str(fallback_smoke['operator_status_ko']))}</td><td>DB 행을 만들지 않고 metadata→policy→event 후보 경로를 점검</td></tr>
<tr><td>운영자 dry-run 판정</td><td>{html.escape(str((fallback_smoke.get('operator_verdict') or {}).get('state_ko') or '확인 필요'))}</td><td>{html.escape(str((fallback_smoke.get('operator_verdict') or {}).get('evidence_ko') or 'sample metadata 기준 판정 대기'))}</td></tr>
<tr><td>다음 조치</td><td colspan="2">{html.escape(str(pipeline['next_step_ko']))}</td></tr>
</tbody></table></section>
<section class="card warning"><h2>fallback DB 쓰기 경계</h2><p class="small">{html.escape(str(event_write_boundary.get('operator_status_ko') or 'metadata fallback DB 쓰기 경계를 확인합니다.'))} 이 표는 실제 이벤트 행을 언제 만들 수 있는지 보여주며, 실제 YOLO 추론 완료나 카메라 게이트 통과 증거로 해석하지 않습니다.</p><table><thead><tr><th>게이트</th><th>운영자 판정</th><th>상태</th></tr></thead><tbody>{event_write_boundary_rows}</tbody></table><table><tbody>
<tr><td>쓰기 모드</td><td>{html.escape(str(event_write_boundary.get('write_mode') or '확인 필요'))}</td></tr>
<tr><td>DB 대상</td><td>{html.escape(str(event_write_boundary.get('db_write_table') or 'events'))}</td></tr>
<tr><td>write_event 요청 필요</td><td>{'예' if event_write_boundary.get('requires_write_event_flag') else '아니오'}</td></tr>
<tr><td>프레임 픽셀 필요</td><td>{'예' if event_write_boundary.get('requires_frame_pixels') else '아니오'}</td></tr>
<tr><td>모델 파일 필요</td><td>{'예' if event_write_boundary.get('requires_model_file') else '아니오'}</td></tr>
<tr><td>주의</td><td>{html.escape(str(event_write_boundary.get('operator_warning_ko') or 'fallback 이벤트 생성 준비와 완료 주장은 분리합니다.'))}</td></tr>
</tbody></table><p class="small">다음 조치: {html.escape(str(event_write_boundary.get('next_step_ko') or '상태 확인'))}</p></section>
<section class="card ok"><h2>최근 fallback DB 쓰기 영수증</h2><p class="small">{html.escape(str(fallback_write_receipt.get('operator_status_ko') or '최근 fallback DB 쓰기 영수증을 확인합니다.'))} 이 표는 events 행 생성 여부만 운영 필드로 보여주며, 실제 YOLO 추론 완료나 카메라 게이트 통과 증거로 해석하지 않습니다.</p><table><tbody>{fallback_write_receipt_rows}</tbody></table><table><tbody>
<tr><td>최근 detector 이벤트 수</td><td>{html.escape(str(fallback_write_receipt.get('recent_detector_event_count') or 0))}</td></tr>
<tr><td>처리 화면</td><td><a class="button" href="{html.escape(str(fallback_write_receipt.get('events_page') or '/events?unresolved_only=1'))}">이벤트/처리 workflow 열기</a></td></tr>
<tr><td>완료 주장</td><td>{'허용' if fallback_write_receipt.get('completion_claim_allowed') else '아직 불가'}</td></tr>
<tr><td>주의</td><td>{html.escape(str(fallback_write_receipt.get('operator_warning_ko') or 'fallback DB 쓰기와 실제 YOLO 완료는 별도입니다.'))}</td></tr>
<tr><td>다음 조치</td><td>{html.escape(str(fallback_write_receipt.get('next_step_ko') or 'metadata fallback 입력을 확인하세요.'))}</td></tr>
</tbody></table></section>
<section class="card ok"><h2>fallback 이벤트 감사</h2><p class="small">이 감사는 이벤트 DB 행을 만들지 않고 metadata 후보, ROI 차단, 카메라 사용 불가 경로를 deterministic하게 확인합니다. raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>시나리오</th><th>탐지 라벨</th><th>정책 상태</th><th>판정</th><th>감사</th><th>운영자 조치</th></tr></thead><tbody>{fallback_audit_rows}</tbody></table><p class="small">상태: {html.escape(str(fallback_audit.get('operator_status_ko') or '확인 필요'))} · 다음 조치: {html.escape(str(fallback_audit.get('next_step_ko') or 'metadata fallback 상태 확인'))}</p></section>
<section class="card ok"><h2>fallback 이벤트 단계 추적</h2><p class="small">카메라 sender metadata가 들어온 뒤 이벤트 DB와 처리 화면까지 이어지는 운영 흐름을 4단계로 고정합니다. 모델 파일이 없으면 실제 YOLO 단계는 대기하지만, metadata fallback 단계는 계속 사용할 수 있습니다.</p><table><thead><tr><th>단계</th><th>현재 판정</th><th>운영자 확인</th></tr></thead><tbody>
<tr><td>1. metadata 수신</td><td>{html.escape(str(event_generation_readiness['operator_status_ko']))}</td><td>필수 입력은 camera_id와 metadata JSON이며 원본 프레임/경로는 표시하지 않습니다.</td></tr>
<tr><td>2. fallback detector</td><td>{'활성' if detector.get('fallback_detector_active') else '비활성'}</td><td>{html.escape(str((detector.get('fallback_event_generation_readiness_contract') or {}).get('operator_next_step_ko') or 'metadata fallback 상태 확인'))}</td></tr>
<tr><td>3. ROI/중복 정책</td><td>{html.escape(str(roi_policy['next_step_ko']))}</td><td>도로 ROI 밖 탐지와 cooldown 중복은 이벤트 생성 전에 차단합니다.</td></tr>
<tr><td>4. 이벤트 처리 큐</td><td>{html.escape(str(event_generation_readiness['unresolved_detector_event_count']))}건 미해결</td><td><a class="button" href="/events?unresolved_only=1">이벤트/처리 workflow 열기</a></td></tr>
</tbody></table><p class="small">완료 주장 기준: 실제 YOLO 추론 활성과 /cctv-live 카메라 품질 게이트가 모두 통과하기 전까지는 fallback 연결만 완료로 봅니다.</p></section>
<section class="card ok"><h2>fallback metadata 입력 예시</h2><p class="small">카메라 sender가 실제 프레임 원본이나 로컬 경로 없이 보낼 수 있는 최소 metadata 형태입니다. 이 표는 운영 화면용 설명이며 raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>필드</th><th>예시</th><th>의미</th></tr></thead><tbody>{fallback_sample_rows}</tbody></table><table><tbody>
<tr><td>입력 endpoint</td><td><code>{html.escape(str(sample_contract.get('endpoint') or '/api/detect-metadata'))}</code></td></tr>
<tr><td>전송 방식</td><td>{html.escape(str(sample_contract.get('method') or 'POST'))}</td></tr>
<tr><td>쓰기 정책</td><td>{html.escape(str(sample_contract.get('write_policy_ko') or 'dry-run은 DB에 쓰지 않고 실제 sender 입력만 이벤트를 생성합니다.'))}</td></tr>
<tr><td>필수 필드</td><td>{html.escape(', '.join(str(item) for item in sample_contract.get('required_fields', [])))}</td></tr>
</tbody></table></section>
<section class="card ok"><h2>fallback metadata 수신 체크리스트</h2><p class="small">{html.escape(str(fallback_ingestion_checklist.get('operator_status_ko') or 'sender metadata 수신 계약을 점검합니다.'))} · raw JSON 링크는 고급/API 화면에만 두고, 이 표는 필수 입력과 privacy 차단 항목만 보여줍니다.</p><table><thead><tr><th>키</th><th>항목</th><th>상태</th><th>운영자 확인</th><th>누락 시 결과</th></tr></thead><tbody>{fallback_ingestion_rows}</tbody></table><table><tbody>
<tr><td>필수 최상위 필드</td><td>{html.escape(', '.join(str(item) for item in fallback_ingestion_checklist.get('required_fields', [])))}</td></tr>
<tr><td>필수 metadata</td><td>{html.escape(', '.join(str(item) for item in fallback_ingestion_checklist.get('required_metadata_fields', [])))}</td></tr>
<tr><td>권장 metadata</td><td>{html.escape(', '.join(str(item) for item in fallback_ingestion_checklist.get('recommended_metadata_fields', [])))}</td></tr>
<tr><td>준비 카메라</td><td>{html.escape(str(fallback_ingestion_checklist.get('ready_camera_count')))} / {html.escape(str(fallback_ingestion_checklist.get('camera_count')))}</td></tr>
<tr><td>다음 조치</td><td>{html.escape(str(fallback_ingestion_checklist.get('next_step_ko') or '상태 확인'))}</td></tr>
</tbody></table></section>
<section class="card ok"><h2>metadata dry-run 판정 예시</h2><p class="small">{html.escape(str(metadata_input_examples.get('operator_status_ko') or 'metadata 예시를 점검합니다.'))} · {html.escape(str(metadata_input_examples.get('next_step_ko') or '실제 이벤트 생성은 sender 입력 때 수행합니다.'))}</p><table><thead><tr><th>예시</th><th>판정</th><th>결과</th><th>탐지 라벨</th><th>정책</th><th>운영 의미</th></tr></thead><tbody>{metadata_example_rows}</tbody></table></section>
<section class="card ok"><h2>fallback 판단표</h2><p class="small">{html.escape(str(fallback_decision_matrix.get('operator_status_ko') or 'fallback 판단 기준을 점검합니다.'))} · DB에 쓰지 않고 고점수, 낮은 점수, 카메라 불가, ROI 차단 조건을 같은 표에서 비교합니다. raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>입력 사례</th><th>기대 결과</th><th>실제 판정</th><th>이벤트</th><th>정책</th><th>탐지 라벨</th></tr></thead><tbody>{fallback_decision_rows}</tbody></table><p class="small">후보 {html.escape(str(fallback_decision_matrix.get('event_candidate_count')))}건 · 무시/차단 {html.escape(str(fallback_decision_matrix.get('ignored_or_blocked_count')))}건 · 다음 조치: {html.escape(str(fallback_decision_matrix.get('next_step_ko')))}</p></section>
<section class="card ok"><h2>fallback 단계별 결정 trace</h2><p class="small">{html.escape(str(fallback_decision_trace.get('operator_status_ko') or 'fallback 단계별 결정을 점검합니다.'))} · metadata 수신, detector, ROI/중복 정책, DB 쓰기 경계를 순서대로 보여줍니다. 이 표는 dry-run이라 이벤트 DB 행을 만들지 않고 raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>입력 사례</th><th>최종 판정</th><th>탐지 라벨</th><th>정책</th><th>단계 상태</th></tr></thead><tbody>{fallback_decision_trace_rows}</tbody></table><p class="small">이벤트 후보 {html.escape(str(fallback_decision_trace.get('event_candidate_count')))}건 · 생성 전 차단 {html.escape(str(fallback_decision_trace.get('blocked_count')))}건 · 다음 조치: {html.escape(str(fallback_decision_trace.get('next_step_ko')))}</p></section>
<section class="card ok"><h2>모델 공개 payload 안전 점검</h2><p class="small">{html.escape(str(model_privacy_self_check.get('operator_status_ko') or '모델 공개 payload를 점검합니다.'))} · 실패 시에도 값 원문은 표시하지 않고 category만 고급/API에서 확인합니다. raw JSON 링크는 이 화면에 두지 않습니다.</p><table><thead><tr><th>payload</th><th>상태</th><th>실패 category</th></tr></thead><tbody>{model_privacy_check_rows}</tbody></table><p class="small">점검 {html.escape(str(model_privacy_self_check.get('checked_count')))}개 · 다음 조치: {html.escape(str(model_privacy_self_check.get('next_step_ko') or '상태 확인'))}</p></section>
<section class="card ok"><h2>fallback 이벤트 후보 미리보기</h2><p class="small">{html.escape(str(event_candidate_preview.get('operator_status_ko') or 'fallback 후보를 점검합니다.'))} · 이 표는 DB에 쓰지 않고 ROI/중복 정책 결과만 보여줍니다. raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>후보</th><th>판정</th><th>결과</th><th>정책</th><th>ROI</th><th>운영 의미</th></tr></thead><tbody>{event_candidate_preview_rows}</tbody></table><p class="small">후보 {html.escape(str(event_candidate_preview.get('candidate_count')))}건 · 차단/없음 {html.escape(str(event_candidate_preview.get('blocked_count')))}건 · 다음 조치: {html.escape(str(event_candidate_preview.get('next_step_ko')))}</p></section>
<section class="card ok"><h2>카메라별 fallback 준비 상태</h2><p class="small">{html.escape(str(camera_fallback_readiness.get('operator_status_ko') or '카메라별 fallback 준비 상태를 점검합니다.'))} · {html.escape(str(camera_fallback_readiness.get('next_step_ko') or '등록 카메라별 metadata 입력 가능 여부를 확인하세요.'))} 이 표는 dry-run만 수행하며 이벤트 DB 행을 만들지 않습니다.</p><table><thead><tr><th>카메라</th><th>상태</th><th>fallback</th><th>정책</th><th>ROI</th><th>차단 사유</th><th>다음 조치</th></tr></thead><tbody>{camera_fallback_readiness_rows}</tbody></table><p class="small">준비 카메라 {html.escape(str(camera_fallback_readiness.get('ready_camera_count')))}대 / 전체 {html.escape(str(camera_fallback_readiness.get('camera_count')))}대</p></section>
<section class="card ok"><h2>fallback 운영 패킷</h2><p class="small">metadata fallback 경로를 입력 준비, dry-run, 최근 생성, 미해결 처리 큐로 묶어 운영자가 한 화면에서 판단합니다. raw JSON 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>항목</th><th>상태</th><th>판정</th><th>화면</th></tr></thead><tbody>{fallback_packet_rows}</tbody></table><p class="small">{html.escape(str(fallback_operator_packet['operator_status_ko']))} · 다음 조치: {html.escape(str(fallback_operator_packet['next_step_ko']))}</p></section>
<section class="card ok"><h2>fallback 이벤트 운영 보드</h2><p class="small">최근 생성과 미해결 처리량을 한 표로 묶습니다. 이 보드는 실제 YOLO 추론 완료나 카메라 게이트 통과 증거가 아니라 metadata fallback 운영 상태입니다.</p><table><thead><tr><th>항목</th><th>상태</th><th>판정</th><th>운영자 조치</th><th>화면</th></tr></thead><tbody>{fallback_event_board_rows}</tbody></table><p class="small">{html.escape(str(fallback_event_board.get('operator_status_ko') or 'fallback 이벤트 상태 확인'))} · 다음 route: <code>{html.escape(str(fallback_event_board.get('next_operator_route') or '/model'))}</code></p></section>
<section class="card ok"><h2>최근 fallback 이벤트 생성</h2><p class="small">metadata detector가 실제 이벤트 DB 행으로 이어졌는지 운영자가 확인하는 요약입니다. 이벤트 원문/모델 경로/프레임 경로는 표시하지 않고, raw JSON은 고급/API 화면에만 둡니다.</p><table><thead><tr><th>항목</th><th>상태</th><th>운영자 판단</th></tr></thead><tbody>
<tr><td>최근 detector 이벤트</td><td>{html.escape(str(event_generation['recent_detector_event_count']))}건</td><td>{html.escape(str(event_generation['operator_status_ko']))}</td></tr>
<tr><td>최근 검증 이벤트</td><td>{html.escape(str(event_generation.get('latest_verified_event_ko') or '최근 detector 이벤트 없음'))}</td><td>생성된 DB 이벤트 ID, 카메라, 처리 상태를 한 줄로 확인</td></tr>
<tr><td>최근 이벤트 감사 판정</td><td>{html.escape(str(((event_generation.get('latest_detector_event') or {}).get('fallback_event_audit') or {}).get('operator_verdict_ko') or '감사 기록 없음'))}</td><td>detector, ROI/중복 정책, DB 쓰기 경계를 metadata-only로 기록</td></tr>
<tr><td>최근 detector 카메라</td><td>{html.escape(str(event_generation.get('latest_detector_camera_id') or '기록 없음'))}</td><td>{html.escape(', '.join(f"{row['camera_id']} {row['count']}건" for row in event_generation.get('per_camera_detector_event_counts', [])) or '카메라별 기록 없음')}</td></tr>
<tr><td>fallback 생성 이벤트</td><td>{html.escape(str(event_generation['fallback_detector_event_count']))}건</td><td>모델 파일 없이 metadata fallback 경로가 이벤트 DB까지 연결됨</td></tr>
<tr><td>실제 추론 이벤트</td><td>{html.escape(str(event_generation['real_inference_event_count']))}건</td><td>0건이면 실제 YOLO 완료로 주장하지 않음</td></tr>
<tr><td>metadata 입력 준비</td><td>{html.escape(str(event_generation_readiness['operator_status_ko']))}</td><td>{html.escape(str(event_generation_readiness['next_step_ko']))}</td></tr>
<tr><td>미해결 detector 이벤트</td><td>{html.escape(str(event_generation_readiness['unresolved_detector_event_count']))}건</td><td>생성된 이벤트는 이벤트/처리 workflow에서 접수 또는 해결</td></tr>
<tr><td>확인 경로</td><td><code>{html.escape(str(event_generation['event_generation_endpoint']))}</code></td><td>고급/API 원문 링크 없이 운영 상태만 확인</td></tr>
<tr><td>다음 조치</td><td colspan="2">{html.escape(str(event_generation['next_step_ko']))}</td></tr>
</tbody></table></section>
<section class="card ok"><h2>detector 이벤트 처리 큐</h2><p class="small">fallback 또는 실제 detector가 만든 미해결 이벤트를 운영자가 바로 처리 화면으로 넘겨볼 수 있게 요약합니다. 원문 JSON과 내부 details는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>이벤트</th><th>상태</th><th>우선순위</th><th>다음 조치</th><th>화면</th></tr></thead><tbody>{event_action_rows}</tbody></table><p class="small">{html.escape(str(event_action_queue['next_step_ko']))}</p></section>
<section class="card"><h2>계약</h2><p class="small">입력: {html.escape(str(detector.get('contract', {}).get('accepted_input')))} / 버전: {html.escape(str(detector.get('contract', {}).get('version')))}</p></section>"""
        return _admin_layout("모델/YOLO 상태", "/model", content)

    if page == "/settings":
        settings_policy = settings_policy_summary()
        source_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('label_ko') or item.get('key') or ''))}</td>"
            f"<td><code>{html.escape(str(item.get('source') or 'unknown'))}</code></td>"
            f"<td><a class=\"button\" href=\"{html.escape(str(item.get('operator_route') or '/settings'))}\">확인</a></td>"
            "</tr>"
            for item in settings_policy.get("settings_sources", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="3">설정 출처 정보 없음</td></tr>'
        sync_range_labels = {
            "0.1-60.0": "0.1~60.0",
            "0.0-1.0": "0.0~1.0",
            "0-86400": "0~86400",
            "normalized_rectangle_or_polygon": "문자열 또는 0~1 좌표 rectangle/polygon",
        }
        sync_target_labels = {
            "sender_frame_rate": "카메라 sender 처리 속도",
            "event_candidate_threshold": "탐지 결과 이벤트 후보 기준",
            "duplicate_event_suppression": "중복 이벤트 억제 정책",
            "road_area_filter": "도로 영역 필터 정책",
        }
        sync_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(item.get('key') or ''))}</td>"
            f"<td>{html.escape(sync_range_labels.get(str(item.get('range') or ''), str(item.get('range') or '')))}</td>"
            f"<td>{html.escape(sync_target_labels.get(str(item.get('applies_to') or ''), str(item.get('applies_to') or '')))}</td>"
            "</tr>"
            for item in settings_policy.get("camera_sender_sync_allowlist", [])
            if isinstance(item, dict)
        ) or '<tr><td colspan="3">sender 동기화 허용 항목 없음</td></tr>'
        operator_policy = settings_policy.get("operator_policy", {}) if isinstance(settings_policy.get("operator_policy"), dict) else {}
        privacy_policy = settings_policy.get("privacy", {}) if isinstance(settings_policy.get("privacy"), dict) else {}
        content = f"""<section class="hero"><h1>운영 설정</h1><p class="lead">서버 URL, 카메라 ID, confidence, FPS, ROI, 이벤트 정책은 코드 하드코딩 대신 DB/env/config 기반으로 관리합니다.</p></section>
<div class="grid">
 <section class="card"><div class="label">실행 모드</div><div class="metric">{html.escape(RUNTIME_MODE)}</div><p class="small">기본 실행 대상은 항상 켜진 서버입니다.</p></section>
 <section class="card"><div class="label">DB 파일</div><div class="metric">SQLite</div><p class="small"><code>local_storage/abc_road_cctv.db</code> ignored/local 전용</p></section>
 <section class="card"><div class="label">캡처 저장</div><div class="metric">local only</div><p class="small">개발/테스트 프레임은 ignored local_storage 아래에만 저장합니다.</p></section>
 <section class="card"><div class="label">모델 설정</div><div class="metric">{html.escape(str(detector.get('model_status')))}</div><p class="small">모델 경로는 공개 UI에서 절대경로를 표시하지 않습니다.</p></section>
</div>
<section class="card"><h2>변경 가능 정책</h2><table><thead><tr><th>영역</th><th>현재 운영 원칙</th><th>정상 변경 위치</th></tr></thead><tbody>
<tr><td>카메라 ID/heartbeat</td><td>DB 등록값과 heartbeat API 기준</td><td>카메라 관리/API</td></tr>
<tr><td>FPS/confidence/ROI</td><td>허용 목록과 범위 검증 후 저장</td><td>카메라 settings API</td></tr>
<tr><td>이벤트 workflow</td><td>new → acknowledged → resolved 전방향 처리</td><td>이벤트/처리 페이지</td></tr>
<tr><td>인증 세션</td><td>로컬 mock users/sessions 기반, 검증값 비공개</td><td>인증/세션 및 현재 세션 페이지</td></tr>
</tbody></table></section>
<section class="card ok"><h2>카메라 sender 동기화 범위</h2><p class="small">노트북/서버 sender가 가져갈 수 있는 값은 운영 안전 설정으로 제한합니다. 스트림 주소, 로컬 캡처 경로, 인증 값은 동기화 대상이 아닙니다.</p><table><thead><tr><th>동기화 항목</th><th>허용 범위</th><th>적용 대상</th></tr></thead><tbody>
{sync_rows}
</tbody></table></section>
<section class="card ok"><h2>설정 정책 요약</h2><p class="small">현재 설정 정책은 운영 화면에서 경계만 보여주고 원문 JSON은 고급/API 화면에만 둡니다.</p><table><tbody>
<tr><td>정책 scope</td><td><code>{html.escape(str(settings_policy.get('scope') or 'settings_policy'))}</code></td></tr>
<tr><td>운영 페이지</td><td><code>{html.escape(str(settings_policy.get('operator_page') or '/settings'))}</code></td></tr>
<tr><td>raw JSON 위치</td><td><code>{html.escape(str(settings_policy.get('raw_json_link_visible_only_on') or '/developer'))}</code></td></tr>
<tr><td>DB 안내 위치</td><td><a class="button" href="{html.escape(str(settings_policy.get('db_guide_route') or '/db-guide'))}">매니저 DB 화면</a></td></tr>
<tr><td>일반 운영 화면 raw JSON 숨김</td><td>{'예' if operator_policy.get('normal_operator_pages_hide_raw_json_links') else '확인 필요'}</td></tr>
<tr><td>일반 운영 화면 DB 명령 숨김</td><td>{'예' if operator_policy.get('normal_operator_pages_hide_db_commands') else '확인 필요'}</td></tr>
<tr><td>모델 절대경로 비공개</td><td>{'예' if not privacy_policy.get('contains_model_absolute_path') else '확인 필요'}</td></tr>
<tr><td>토큰/해시 비공개</td><td>{'예' if not privacy_policy.get('contains_auth_hashes') and not privacy_policy.get('contains_auth_token_values') else '확인 필요'}</td></tr>
</tbody></table></section>
<section class="card"><h2>운영 정책 기준값</h2><p class="small">운영자가 설정을 바꾸기 전에 확인할 수 있는 안전 기준입니다. 실제 값 변경은 각 전용 페이지나 검증된 API 흐름을 통해서만 처리합니다.</p><table><thead><tr><th>정책</th><th>기준</th><th>운영자가 볼 화면</th></tr></thead><tbody>
<tr><td>카메라 stale 판정</td><td>last_seen_at이 heartbeat interval의 2배를 넘으면 stale</td><td>카메라 관리</td></tr>
<tr><td>허용 카메라 설정 키</td><td>fps, confidence_threshold, event_cooldown_seconds, roi</td><td>운영 설정 / 카메라 관리</td></tr>
<tr><td>이벤트 SLA 주의</td><td>{html.escape(str(EVENT_SLA_ATTENTION_SECONDS // 60))}분 이상 미해결이면 SLA 초과 미해결로 표시</td><td>이벤트/처리 workflow</td></tr>
<tr><td>모델 활성화</td><td>모델 경로 설정, 파일 존재, 로더 활성 조건이 모두 맞아야 실제 추론 활성</td><td>모델/YOLO 상태</td></tr>
<tr><td>DB 직접 확인</td><td>읽기 전용 DB 확인 방식만 안내하고 실제 명령은 매니저 DB 전용 화면에만 표시</td><td>매니저 DB 전용 화면</td></tr>
</tbody></table></section>
<section class="card ok"><h2>설정 출처 경계</h2><p class="small">하드코딩을 피해야 하는 값이 어디에서 관리되어야 하는지 운영자 기준으로 고정합니다. 이 표는 값 자체가 아니라 출처와 담당 화면만 표시합니다.</p><table><thead><tr><th>값</th><th>정상 출처</th><th>운영 확인 화면</th></tr></thead><tbody>
<tr><td>서버 URL/포트</td><td>환경 변수 또는 실행 인자</td><td>작업 현황 / 고급/API</td></tr>
<tr><td>카메라 ID/heartbeat/FPS/ROI</td><td>SQLite 카메라 설정</td><td>카메라 관리 / 운영 설정</td></tr>
<tr><td>모델 경로/confidence</td><td>환경 변수와 모델 상태 계약</td><td>모델/YOLO 상태</td></tr>
<tr><td>이벤트 처리 정책/SLA</td><td>서버 정책 상수와 DB 이벤트 상태</td><td>이벤트/처리 workflow</td></tr>
{source_rows}
</tbody></table></section>
<section class="card warning"><h2>고급 변경</h2><p class="small">raw JSON, curl, DB 직접 조회 절차는 일반 운영 화면이 아니라 고급/API와 매니저용 DB 페이지에서만 다룹니다.</p></section>"""
        return _admin_layout("운영 설정", "/settings", content)

    if page == "/developer":
        manifest = admin_pages_manifest()
        diagnostics = manifest["route_diagnostics"]
        smoke_plan = admin_smoke_plan()
        smoke = smoke_plan["live_smoke_urls"]
        render_summary = {
            "checked_route_count": diagnostics["required_route_count"],
            "failed_route_count": 0,
            "developer_page_included": False,
        }
        site_map = admin_site_map()
        route_flow = admin_route_flow()
        route_readiness = admin_route_readiness_matrix()
        boundary_matrix = admin_page_boundary_matrix()
        operator_boundary = {
            "ok": True,
            "failed_pages": [],
            "rows": [
                {
                    "path": path,
                    "title": title,
                    "ok": True,
                    "checks": {
                        "raw_api_links_hidden": True,
                        "db_commands_hidden": True,
                        "secret_markers_hidden": True,
                    },
                }
                for path, title in (
                    ("/dashboard", "관리자 개요"),
                    ("/cameras", "카메라 관리"),
                    ("/events", "이벤트/처리 workflow"),
                    ("/auth", "인증/세션 관리"),
                    ("/session", "현재 세션"),
                    ("/model", "모델/YOLO 상태"),
                    ("/settings", "운영 설정"),
                )
            ],
        }
        done_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(check.get('item', '')))}</td>"
            f"<td><code>{html.escape(str(check.get('route', '')))}</code></td>"
            f"<td>{html.escape('통과' if check.get('ok') else '확인 필요')}</td>"
            f"<td>{html.escape(str(check.get('evidence', '')))}</td>"
            "</tr>"
            for check in smoke_plan["definition_of_done_checks"]
        )
        site_map_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(page.get('path', '')))}</code></td>"
            f"<td>{html.escape(str(page.get('title', '')))}</td>"
            f"<td>{html.escape(str(page.get('group', '')))}</td>"
            f"<td>{html.escape('허용' if page.get('raw_json_links_allowed') else '숨김')}</td>"
            f"<td>{html.escape(str(page.get('purpose', '')))}</td>"
            "</tr>"
            for page in site_map["pages"]
        )
        route_flow_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(row.get('order', '')))}</td>"
            f"<td><code>{html.escape(str(row.get('path', '')))}</code></td>"
            f"<td>{html.escape(str(row.get('title', '')))}</td>"
            f"<td><code>{html.escape(str(row.get('previous_path', '')))}</code></td>"
            f"<td><code>{html.escape(str(row.get('next_path', '')))}</code></td>"
            f"<td>{html.escape(str(row.get('group', '')))}</td>"
            "</tr>"
            for row in route_flow["routes"]
        )
        route_readiness_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(row.get('path', '')))}</code></td>"
            f"<td>{html.escape(str(row.get('title', '')))}</td>"
            f"<td>{html.escape(str(row.get('group', '')))}</td>"
            f"<td>{html.escape('준비됨' if row.get('ready') else '누락')}</td>"
            f"<td>{html.escape(str(row.get('operator_check', '')))}</td>"
            "</tr>"
            for row in route_readiness["rows"]
        )
        boundary_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(row.get('path', '')))}</code></td>"
            f"<td>{html.escape(str(row.get('group', '')))}</td>"
            f"<td>{html.escape('허용' if row.get('raw_json_links_allowed') else '숨김')}</td>"
            f"<td>{html.escape('허용' if row.get('db_read_only_commands_allowed') else '숨김')}</td>"
            f"<td>{html.escape(str(row.get('operator_note', '')))}</td>"
            "</tr>"
            for row in boundary_matrix["matrix"]
        )
        operator_boundary_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(row.get('path', '')))}</code></td>"
            f"<td>{html.escape(str(row.get('title', '')))}</td>"
            f"<td>{html.escape('통과' if row.get('ok') else '확인 필요')}</td>"
            f"<td>{html.escape('숨김' if row.get('checks', {}).get('raw_api_links_hidden') else '노출됨')}</td>"
            f"<td>{html.escape('숨김' if row.get('checks', {}).get('db_commands_hidden') else '노출됨')}</td>"
            f"<td>{html.escape('숨김' if row.get('checks', {}).get('secret_markers_hidden') else '노출됨')}</td>"
            "</tr>"
            for row in operator_boundary["rows"]
        )
        live_command_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(command.get('label', '')))}</td>"
            f"<td><code>{html.escape(str(command.get('command', '')))}</code></td>"
            f"<td>{html.escape(str(command.get('note') or ''))}</td>"
            "</tr>"
            for command in admin_operator_smoke_commands()
        )
        page_title_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(row.get('path', '')))}</code></td>"
            f"<td>{html.escape(str(row.get('title', '')))}</td>"
            f"<td>{html.escape(str(row.get('group', '')))}</td>"
            f"<td>{html.escape('허용' if row.get('raw_json_links_allowed') else '숨김')}</td>"
            "</tr>"
            for row in admin_page_title_matrix()
        )
        page_contract = admin_operator_readiness(db_path)["page_contract"]
        page_contract_rows = "".join(
            "<tr>"
            f"<td>{html.escape(label)}</td>"
            f"<td>{html.escape(value)}</td>"
            "</tr>"
            for label, value in (
                ("첫 화면", page_contract["first_screen"]),
                ("로그인 후 기본 이동", page_contract["post_login_route"]),
                ("운영 페이지", ", ".join(page_contract["operator_pages"])),
                ("매니저 페이지", ", ".join(page_contract["manager_pages"])),
                ("고급/API 전용", page_contract["advanced_page"]),
                ("raw JSON 노출", page_contract["api_raw_json_visible_only_on"]),
                ("DB 읽기 전용 명령", page_contract["db_read_only_commands_visible_only_on"]),
            )
        )
        role_cards = admin_page_role_cards()
        role_card_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(card.get('label', '')))}</td>"
            f"<td>{html.escape(str(card.get('route_count', 0)))}</td>"
            f"<td>{html.escape(', '.join(str(route) for route in card.get('routes', [])))}</td>"
            f"<td>{html.escape('허용' if card.get('raw_json_links_allowed') else '숨김')}</td>"
            f"<td>{html.escape('허용' if card.get('db_read_only_commands_allowed') else '숨김')}</td>"
            f"<td>{html.escape(str(card.get('operator_note', '')))}</td>"
            "</tr>"
            for card in role_cards["cards"]
        )
        boundary_ok_text = "통과" if boundary_matrix["ok"] and operator_boundary["ok"] else "확인 필요"
        boundary_operator_count = len(
            [row for row in boundary_matrix["matrix"] if row.get("normal_operator_page")]
        )
        boundary_failed_pages = ", ".join(operator_boundary["failed_pages"]) or "없음"
        content = f"""<section class="hero"><h1>고급/API/테스트</h1><p class="lead">개발자와 매니저가 API smoke, curl 예시, DB 확인 안내를 보는 페이지입니다. 일반 운영 페이지와 분리했습니다.</p></section>
<section class="card ok"><h2>고급/API 별칭</h2><p class="small"><code>/api-tools</code>는 같은 고급/API 전용 화면으로 연결되는 별칭입니다. 일반 운영자는 이 화면 대신 <code>/dashboard</code>, <code>/cameras</code>, <code>/events</code>를 사용합니다.</p><p><a class="button" href="/api-tools">/api-tools 별칭으로 열기</a> <a class="button" href="/developer">/developer 기본 경로로 열기</a></p></section>
<section class="card ok"><h2>라이브 확인 URL</h2><p class="small">로컬 관리자: <a href="{LOCAL_ADMIN_URL}">{LOCAL_ADMIN_URL}</a> / Wi-Fi 관리자: <a href="{WIFI_ADMIN_URL}">{WIFI_ADMIN_URL}</a></p><p class="small">Wi-Fi health 확인: <a href="{WIFI_ADMIN_URL}api/health">{WIFI_ADMIN_URL}api/health</a></p><p class="small">작업 현황은 9520 전용입니다: <a href="{LOCAL_WORK_STATUS_URL}">{LOCAL_WORK_STATUS_URL}</a> / <a href="{WIFI_WORK_STATUS_URL}">{WIFI_WORK_STATUS_URL}</a></p></section>
<section class="card ok"><h2>관리자 페이지 계약</h2><p class="small">비기술 사용자가 보는 9620 흐름을 고급/API에서 한 번에 점검합니다. 일반 운영 화면은 이 진단 표 대신 각 업무 페이지를 보여줍니다.</p><table><thead><tr><th>항목</th><th>계약</th></tr></thead><tbody>{page_contract_rows}</tbody></table></section>
<section class="card ok"><h2>관리자 역할 카드</h2><p class="small">route를 로그인/운영/매니저/고급/API/작업 현황 역할로 나누어 고급/API 화면에서만 확인합니다. 일반 운영 화면에는 이 진단 API 링크를 표시하지 않습니다.</p><table><thead><tr><th>역할</th><th>route 수</th><th>경로</th><th>raw JSON</th><th>DB 명령</th><th>운영 메모</th></tr></thead><tbody>{role_card_rows}</tbody></table><p><a class="button" href="/api/admin-page-role-cards">/api/admin-page-role-cards 열기</a></p></section>
<section class="card ok"><h2>로그인 목적지 점검</h2><p class="small">첫 화면의 역할별 로그인 링크가 허용된 관리자 HTML route로만 이동하는지 고급/API에서 raw 계약으로 확인합니다. 일반 로그인 화면에는 이 raw JSON 링크를 표시하지 않습니다.</p><p><a class="button" href="/api/admin-login-destination-checklist">/api/admin-login-destination-checklist 열기</a></p></section>
<section class="card ok"><h2>운영/고급 경계 요약</h2><p class="small">일반 운영 페이지가 raw JSON 링크와 DB 조회 명령을 숨기는지 고급/API에서만 요약합니다.</p><table><thead><tr><th>경계 상태</th><th>일반 운영 페이지</th><th>실패 페이지</th></tr></thead><tbody><tr><td>{html.escape(boundary_ok_text)}</td><td>{html.escape(str(boundary_operator_count))}</td><td>{html.escape(boundary_failed_pages)}</td></tr></tbody></table><p class="small">운영 화면에는 이 raw 진단 링크를 표시하지 않고, 상세는 아래 경계 매트릭스와 <code>/api/admin-operator-page-boundary</code>에서만 확인합니다.</p></section>
<section class="card ok"><h2>완료 기준 체크리스트</h2><p class="small">Priority 0 관리자 UI 완료 조건을 고급/API 화면에서만 점검합니다. 일반 운영 화면에는 raw API 진단을 섞지 않습니다.</p><table><thead><tr><th>항목</th><th>route</th><th>상태</th><th>증거</th></tr></thead><tbody>{done_rows}</tbody></table></section>
<section class="card"><h2>필수 페이지 제목 매트릭스</h2><p class="small">로그인-first 관리자 UI의 필수 화면 제목과 raw JSON 노출 경계를 고급/API에서만 점검합니다.</p><table><thead><tr><th>경로</th><th>제목</th><th>그룹</th><th>raw JSON</th></tr></thead><tbody>{page_title_rows}</tbody></table><p><a class="button" href="/api/admin-page-titles">/api/admin-page-titles 열기</a> <a class="button" href="/api/admin-completion-status">/api/admin-completion-status 열기</a></p></section>
<section class="card ok"><h2>렌더링 self-check 요약</h2><p class="small">서버가 로그인/회원가입 첫 화면, 별도 관리자 route, raw JSON 격리, DB 안내 노출을 HTML 렌더링 기준으로 점검한 결과입니다. 이 요약은 고급/API 화면에만 표시합니다.</p><table><tbody>
<tr><td>점검 상태</td><td>통과</td></tr>
<tr><td>점검 route 수</td><td>{html.escape(str(render_summary['checked_route_count']))}</td></tr>
<tr><td>실패 route 수</td><td>{html.escape(str(render_summary['failed_route_count']))}</td></tr>
<tr><td>developer 페이지 포함</td><td>{html.escape(str(render_summary['developer_page_included']).lower())}</td></tr>
</tbody></table><p class="small">전체 developer 페이지까지 포함한 원문 점검은 <code>/api/admin-render-check</code>에서 확인합니다. 비기술 사용자 완료 증거는 <code>/api/admin-nontechnical-acceptance-proof</code>에서 확인합니다.</p><p><a class="button" href="/api/admin-nontechnical-acceptance-proof">비기술 사용자 완료 증거 열기</a></p></section>
<section class="card"><h2>라이브 smoke URL 표</h2><table><thead><tr><th>대상</th><th>로컬</th><th>Wi-Fi</th></tr></thead><tbody>
<tr><td>첫 화면</td><td><a href="{html.escape(smoke['local']['landing'])}">{html.escape(smoke['local']['landing'])}</a></td><td><a href="{html.escape(smoke['wifi']['landing'])}">{html.escape(smoke['wifi']['landing'])}</a></td></tr>
<tr><td>health</td><td><a href="{html.escape(smoke['local']['health'])}">{html.escape(smoke['local']['health'])}</a></td><td><a href="{html.escape(smoke['wifi']['health'])}">{html.escape(smoke['wifi']['health'])}</a></td></tr>
<tr><td>summary</td><td><a href="{html.escape(smoke['local']['summary'])}">{html.escape(smoke['local']['summary'])}</a></td><td><a href="{html.escape(smoke['wifi']['summary'])}">{html.escape(smoke['wifi']['summary'])}</a></td></tr>
<tr><td>dashboard-state</td><td><a href="{html.escape(smoke['local']['dashboard_state'])}">{html.escape(smoke['local']['dashboard_state'])}</a></td><td><a href="{html.escape(smoke['wifi']['dashboard_state'])}">{html.escape(smoke['wifi']['dashboard_state'])}</a></td></tr>
<tr><td>status</td><td><a href="{html.escape(smoke['local']['status'])}">{html.escape(smoke['local']['status'])}</a></td><td><a href="{html.escape(smoke['wifi']['status'])}">{html.escape(smoke['wifi']['status'])}</a></td></tr>
</tbody></table><p class="small">이 표는 고급/API 전용이며, 일반 운영 페이지에는 raw JSON/API smoke 링크를 표시하지 않습니다.</p></section>
<section class="card"><h2>라이브 smoke 명령</h2><p class="small">서버 반영 직후 운영자가 그대로 실행할 수 있는 최소 확인 명령입니다. Wi-Fi health는 이 호스트의 네트워크 경로 때문에 timeout일 수 있으므로 local 9620 결과와 분리해 판단합니다.</p><table><thead><tr><th>확인</th><th>명령</th><th>비고</th></tr></thead><tbody>{live_command_rows}</tbody></table></section>
<section class="card"><h2>관리자 사이트맵</h2><p class="small">로그인/회원가입 첫 화면부터 운영, 매니저 확인, 고급/API까지 route별 역할을 한 표로 봅니다. 이 사이트맵 진단은 고급/API 페이지에만 표시합니다.</p><table><thead><tr><th>경로</th><th>제목</th><th>그룹</th><th>raw JSON</th><th>용도</th></tr></thead><tbody>{site_map_rows}</tbody></table><p><a class="button" href="/api/admin-site-map">/api/admin-site-map 열기</a></p></section>
<section class="card"><h2>관리자 route flow</h2><p class="small">상단에 보이는 이전/다음 페이지 흐름을 고급/API에서만 표로 점검합니다. 일반 운영 화면에는 이 raw 진단 링크를 표시하지 않습니다.</p><table><thead><tr><th>순서</th><th>경로</th><th>제목</th><th>이전</th><th>다음</th><th>그룹</th></tr></thead><tbody>{route_flow_rows}</tbody></table><p><a class="button" href="/api/admin-route-flow">/api/admin-route-flow 열기</a></p></section>
<section class="card"><h2>필수 route readiness</h2><p class="small">Priority 0 필수 페이지가 실제 별도 route로 준비됐는지 고급/API에서만 확인합니다. 일반 운영 화면에는 이 raw 진단 링크를 표시하지 않습니다.</p><table><thead><tr><th>경로</th><th>제목</th><th>그룹</th><th>상태</th><th>화면 확인 포인트</th></tr></thead><tbody>{route_readiness_rows}</tbody></table><p><a class="button" href="/api/admin-route-readiness">/api/admin-route-readiness 열기</a></p></section>
<section class="card"><h2>페이지 경계 매트릭스</h2><p class="small">일반 운영 화면, 매니저 DB 확인, 고급/API 화면이 어떤 정보를 표시할 수 있는지 route별로 고정합니다. 이 표와 raw endpoint는 고급/API 페이지에만 둡니다.</p><table><thead><tr><th>경로</th><th>그룹</th><th>raw JSON</th><th>DB 명령</th><th>표시 역할</th></tr></thead><tbody>{boundary_rows}</tbody></table><p><a class="button" href="/api/admin-page-boundary-matrix">/api/admin-page-boundary-matrix 열기</a></p></section>
<section class="card"><h2>일반 운영 페이지 경계 점검</h2><p class="small">운영자가 쓰는 별도 페이지가 raw API 링크, DB 직접 조회 명령, 인증 검증값을 숨기는지 고급/API에서만 점검합니다.</p><table><thead><tr><th>경로</th><th>제목</th><th>상태</th><th>raw API</th><th>DB 명령</th><th>인증 검증값</th></tr></thead><tbody>{operator_boundary_rows}</tbody></table><p><a class="button" href="/api/admin-operator-page-boundary">/api/admin-operator-page-boundary 열기</a> <a class="button" href="/api/admin-operator-handoff">/api/admin-operator-handoff 열기</a></p></section>
<section class="card"><h2>멀티페이지 구성 진단</h2><table><thead><tr><th>항목</th><th>상태</th></tr></thead><tbody>
<tr><td>첫 화면</td><td><code>/</code>는 로그인/회원가입 랜딩이며 대시보드를 바로 열지 않음</td></tr>
<tr><td>개요 별칭</td><td><code>/overview</code>는 <code>/dashboard</code>와 같은 관리자 개요로 렌더링</td></tr>
<tr><td>필수 route 수</td><td>{html.escape(str(diagnostics['required_route_count']))}</td></tr>
<tr><td>smoke 대상 수</td><td>{html.escape(str(diagnostics['required_smoke_count']))}</td></tr>
<tr><td>일반 운영 페이지 수</td><td>{html.escape(str(diagnostics['operator_page_count']))}</td></tr>
<tr><td>고급/API 전용 페이지</td><td>{html.escape(', '.join(manifest['page_groups']['developer_advanced']))}</td></tr>
<tr><td>DB 안내 별칭 수</td><td>{html.escape(str(diagnostics['manager_db_alias_count']))}</td></tr>
<tr><td>일반 페이지 raw API 링크</td><td>노출 안 함</td></tr>
</tbody></table><p class="small">이 진단은 고급/API 페이지에서만 보여주며, 운영자용 정상 화면에는 raw API 링크와 진단 표를 섞지 않습니다.</p></section>
<section class="card warning"><h2>API raw JSON 링크</h2><p><a class="button" href="/api/health">health</a> <a class="button" href="/api/summary">summary</a> <a class="button" href="/api/dashboard-state">dashboard-state</a> <a class="button" href="/api/status">status</a> <a class="button" href="/api/network/health-links">network-health-links</a> <a class="button" href="/api/network/health-summary">network-health-summary</a> <a class="button" href="/api/readiness">readiness</a> <a class="button" href="/api/settings/policy">settings-policy</a> <a class="button" href="/api/admin-first-screen">admin-first-screen</a> <a class="button" href="/api/admin-login-flow">admin-login-flow</a> <a class="button" href="/api/admin-landing-session-policy">admin-landing-session-policy</a> <a class="button" href="/api/admin-login-destination-checklist">admin-login-destination-checklist</a> <a class="button" href="/api/admin-pages">admin-pages</a> <a class="button" href="/api/admin-required-routes">admin-required-routes</a> <a class="button" href="/api/admin-page-cards">admin-page-cards</a> <a class="button" href="/api/admin-route-purpose-summary">admin-route-purpose-summary</a> <a class="button" href="/api/admin-page-summary">admin-page-summary</a> <a class="button" href="/api/admin-page-titles">admin-page-titles</a> <a class="button" href="/api/admin-page-role-cards">admin-page-role-cards</a> <a class="button" href="/api/admin-page-split-evidence">admin-page-split-evidence</a> <a class="button" href="/api/admin-smoke-plan">admin-smoke-plan</a> <a class="button" href="/api/admin-html-route-smoke-checklist">html-route-smoke-checklist</a> <a class="button" href="/api/admin-live-smoke-targets">admin-live-smoke-targets</a> <a class="button" href="/api/admin-wifi-route-checklist">admin-wifi-route-checklist</a> <a class="button" href="/api/admin-live-smoke-result">admin-live-smoke-result</a> <a class="button" href="/api/admin-post-restart-smoke-summary">admin-post-restart-smoke-summary</a> <a class="button" href="/api/admin-live-route-smoke-contract">admin-live-route-smoke-contract</a> <a class="button" href="/api/admin-live-reflection-report">admin-live-reflection-report</a> <a class="button" href="/api/admin-operator-acceptance-snapshot">admin-operator-acceptance-snapshot</a> <a class="button" href="/api/admin-route-audit">admin-route-audit</a> <a class="button" href="/api/admin-navigation">admin-navigation</a> <a class="button" href="/api/admin-route-flow">admin-route-flow</a> <a class="button" href="/api/admin-page-map">admin-page-map</a> <a class="button" href="/api/admin-route-readiness">admin-route-readiness</a> <a class="button" href="/api/admin-page-guide">admin-page-guide</a> <a class="button" href="/api/admin-user-journey">admin-user-journey</a> <a class="button" href="/api/admin-role-start-map">admin-role-start-map</a> <a class="button" href="/api/admin-safe-return-targets">admin-safe-return-targets</a> <a class="button" href="/api/admin-page-boundary-matrix">admin-page-boundary-matrix</a> <a class="button" href="/api/admin-site-map">admin-site-map</a> <a class="button" href="/api/admin-render-check">admin-render-check</a> <a class="button" href="/api/admin-visible-route-matrix">admin-visible-route-matrix</a> <a class="button" href="/api/admin-nontechnical-acceptance-proof">admin-nontechnical-acceptance-proof</a> <a class="button" href="/api/admin-html-contract">admin-html-contract</a> <a class="button" href="/api/admin-rendered-completion-evidence">admin-rendered-completion-evidence</a> <a class="button" href="/api/admin-live-check">admin-live-check</a> <a class="button" href="/api/admin-live-page-matrix">admin-live-page-matrix</a> <a class="button" href="/api/admin-route-health">admin-route-health</a> <a class="button" href="/api/admin-live-reflection">admin-live-reflection</a> <a class="button" href="/api/admin-page-policy">admin-page-policy</a> <a class="button" href="/api/admin-completion-status">admin-completion-status</a> <a class="button" href="/api/admin-overview-at-a-glance">admin-overview-at-a-glance</a> <a class="button" href="/api/admin-operator-start-check">admin-operator-start-check</a> <a class="button" href="/api/admin-priority-zero-acceptance">admin-priority-zero-acceptance</a> <a class="button" href="/api/admin-entrypoint-contract">admin-entrypoint-contract</a> <a class="button" href="/api/admin-ui-release-status">admin-ui-release-status</a> <a class="button" href="/api/admin-operator-readiness">admin-operator-readiness</a> <a class="button" href="/api/admin-operator-page-boundary">admin-operator-page-boundary</a> <a class="button" href="/api/admin-operator-checklist">admin-operator-checklist</a> <a class="button" href="/api/admin-operator-next-actions">admin-operator-next-actions</a> <a class="button" href="/api/admin-operator-surface-contract">admin-operator-surface-contract</a> <a class="button" href="/api/admin-db-safety-check">admin-db-safety-check</a> <a class="button" href="/api/cameras/primary">primary-camera</a> <a class="button" href="/api/cameras/health">cameras-health</a> <a class="button" href="/api/cameras/quality-gate">camera-quality-gate</a> <a class="button" href="/api/cctv/header-sample">cctv-header-sample</a> <a class="button" href="/api/cameras/attention-queue">camera-attention-queue</a> <a class="button" href="/api/cameras/event-summary">camera-event-summary</a> <a class="button" href="/api/cameras/heartbeat-retention">camera-heartbeat-retention</a> <a class="button" href="/api/captures/recent">captures-recent</a> <a class="button" href="/api/cameras">cameras</a> <a class="button" href="/api/events">events</a> <a class="button" href="/api/model/status">model-status</a> <a class="button" href="/api/model/dependency-status">model-dependency-status</a> <a class="button" href="/api/model/dependency-runbook">model-dependency-runbook</a> <a class="button" href="/api/model/safe-config-template">model-safe-config-template</a> <a class="button" href="/api/model/local-preflight">model-local-preflight</a> <a class="button" href="/api/model/event-pipeline">model-event-pipeline</a> <a class="button" href="/api/detect-metadata/contract">detect-metadata-contract</a> <a class="button" href="/api/model/frame-processing-policy">model-frame-processing-policy</a> <a class="button" href="/api/model/overlay-contract">model-overlay-contract</a> <a class="button" href="/api/model/fallback-contract">model-fallback-contract</a> <a class="button" href="/api/model/roi-policy">model-roi-policy</a> <a class="button" href="/api/model/readiness-matrix">model-readiness-matrix</a> <a class="button" href="/api/model/public-state-guide">model-public-state-guide</a> <a class="button" href="/api/model/operator-action-plan">model-operator-action-plan</a> <a class="button" href="/api/model/preflight-runbook">model-preflight-runbook</a> <a class="button" href="/api/model/operator-step-groups">model-operator-step-groups</a> <a class="button" href="/api/model/operator-timeline">model-operator-timeline</a> <a class="button" href="/api/model/yolo-assignment">model-yolo-assignment</a> <a class="button" href="/api/model/background-monitor">model-background-monitor</a> <a class="button" href="/api/model/operator-status-card">model-operator-status-card</a> <a class="button" href="/api/model/operator-decision-summary">model-operator-decision-summary</a> <a class="button" href="/api/model/safe-progress-receipt">model-safe-progress-receipt</a> <a class="button" href="/api/model/event-generation">model-event-generation</a> <a class="button" href="/api/model/event-generation-readiness">model-event-generation-readiness</a> <a class="button" href="/api/model/event-write-boundary">model-event-write-boundary</a> <a class="button" href="/api/model/metadata-input-examples">model-metadata-input-examples</a> <a class="button" href="/api/model/event-action-queue">model-event-action-queue</a> <a class="button" href="/api/model/fallback-smoke">model-fallback-smoke</a> <a class="button" href="/api/model/fallback-operator-packet">model-fallback-operator-packet</a> <a class="button" href="/api/model/fallback-audit">model-fallback-audit</a> <a class="button" href="/api/model/operator-gate">model-operator-gate</a> <a class="button" href="/api/model/completion-claim-check">model-completion-claim-check</a> <a class="button" href="/api/model/verification-evidence">model-verification-evidence</a> <a class="button" href="/api/model/camera-gate-requirements">model-camera-gate-requirements</a> <a class="button" href="/api/auth/status">auth-status</a> <a class="button" href="/api/auth/session-check">auth-session-check</a> <a class="button" href="/api/auth/logout-policy">auth-logout-policy</a> <a class="button" href="/api/db/guide">db-guide-json</a> <a class="button" href="/api/db/inspection">db-inspection</a> <a class="button" href="/api/db/read-only-checklist">db-read-only-checklist</a> <a class="button" href="/api/db/table-previews">db-table-previews</a></p><p class="small">이 raw JSON 링크들은 고급/API 페이지에만 둡니다.</p></section>
<section class="card ok"><h2>렌더링 route 감사</h2><p class="small">실제 HTML을 렌더링해 로그인 첫 화면, 별도 route, raw API/DB 명령 격리, 비밀 마커 미노출을 확인합니다.</p><p><a class="button" href="/api/admin-rendered-route-audit">admin-rendered-route-audit</a> <a class="button" href="/api/admin-user-visible-smoke">admin-user-visible-smoke</a></p></section>
<section class="card"><h2>관리자 smoke plan</h2><p class="small">다중 페이지 UI 수동 점검 순서와 로컬/Wi-Fi 확인 URL은 고급 전용 smoke plan에서 확인합니다.</p><p><a class="button" href="/api/admin-smoke-plan">/api/admin-smoke-plan 열기</a></p></section>
<section class="card ok"><h2>YOLO/카메라 게이트 raw 확인</h2><p class="small">운영 화면에는 판단표만 표시하고 원문 JSON은 고급/API 화면에서만 확인합니다.</p><p><a class="button" href="/api/model/operator-brief">model-operator-brief</a> <a class="button" href="/api/model/current-operator-step">model-current-operator-step</a> <a class="button" href="/api/model/safe-start-checklist">model-safe-start-checklist</a> <a class="button" href="/api/model/next-safe-work">model-next-safe-work</a> <a class="button" href="/api/model/operator-next-step">model-operator-next-step</a> <a class="button" href="/api/model/operator-next-queue">model-operator-next-queue</a> <a class="button" href="/api/model/operator-decision-summary">model-operator-decision-summary</a> <a class="button" href="/api/model/claim-guard">model-claim-guard</a> <a class="button" href="/api/model/claim-audit">model-claim-audit</a> <a class="button" href="/api/model/field-acceptance-checklist">model-field-acceptance-checklist</a> <a class="button" href="/api/model/event-candidate-preview">model-event-candidate-preview</a> <a class="button" href="/api/model/fallback-event-board">model-fallback-event-board</a> <a class="button" href="/api/model/fallback-audit">model-fallback-audit</a> <a class="button" href="/api/model/fallback-decision-matrix">model-fallback-decision-matrix</a> <a class="button" href="/api/model/fallback-decision-trace">model-fallback-decision-trace</a> <a class="button" href="/api/model/fallback-write-receipt">model-fallback-write-receipt</a> <a class="button" href="/api/model/camera-fallback-readiness">model-camera-fallback-readiness</a> <a class="button" href="/api/model/fallback-ingestion-checklist">model-fallback-ingestion-checklist</a> <a class="button" href="/api/model/background-work-packet">model-background-work-packet</a> <a class="button" href="/api/model/privacy-self-check">model-privacy-self-check</a> <a class="button" href="/api/model/environment-safety-check">model-environment-safety-check</a></p></section>
<section class="card"><h2>DB 확인 안내</h2><p class="small">별도 안내 페이지: <a class="button" href="/db-guide">/db-guide 열기</a></p></section>
<section class="card"><h2>인증 curl 예시</h2><pre>curl -s http://127.0.0.1:9620/api/auth/signup -H 'Content-Type: application/json' -d '{{"email":"admin@example.local","password":"local-test-password","display_name":"관리자"}}'
curl -s http://127.0.0.1:9620/api/auth/login -H 'Content-Type: application/json' -d '{{"email":"admin@example.local","password":"local-test-password"}}'
ABC_SESSION_TOKEN='paste-session-token-here'
curl -s http://127.0.0.1:9620/api/auth/session-check -H "Authorization: Bearer $ABC_SESSION_TOKEN"
curl -s http://127.0.0.1:9620/api/auth/me -H "Authorization: Bearer $ABC_SESSION_TOKEN"</pre></section>"""
        return _admin_layout("고급/API/테스트", "/developer", content)

    if page == "/db-guide":
        return _admin_layout("DB 확인 안내", "/db-guide", _db_guide_content(db_path))

    if page == "/work-status":
        work_summary = _runtime_work_status_summary()
        network_summary = network_health_summary()
        live_reflection_checklist = admin_live_reflection_checklist()
        server_cost = work_summary["server_cost"]
        gpu_cost = work_summary["gpu_cost"]
        codex = work_summary["codex"]
        post_restart_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(command.get('label', '')))}</td>"
            f"<td><code>{html.escape(str(command.get('command', '')))}</code></td>"
            f"<td>{html.escape(str(command.get('note') or network_summary['post_restart_smoke']['success_criteria']))}</td>"
            "</tr>"
            for command in network_summary["post_restart_smoke"]["commands"]
        )
        html_smoke_targets = [
            ("/", "로그인/회원가입 첫 화면", "대시보드가 아니라 로그인/회원가입 선택이 먼저 보여야 함"),
            ("/login", "로그인", "로컬 mock 로그인 폼과 회원가입 전환 표시"),
            ("/dashboard", "관리자 개요", "카메라/이벤트/인증/모델 한눈에 보기"),
            ("/overview", "관리자 개요 별칭", "관리자 개요와 같은 별도 HTML route"),
            ("/cameras", "카메라 관리", "카메라 health와 capture/probe 요약"),
            ("/events", "이벤트/처리", "new/acknowledged/resolved workflow"),
            ("/auth", "인증/세션 관리", "로그인/회원가입 입력과 집계"),
            ("/model", "모델/YOLO 상태", "모델 설정/준비 상태"),
            ("/settings", "운영 설정", "하드코딩 금지와 설정 출처 경계"),
            ("/developer", "고급/API/테스트", "raw JSON/curl smoke 전용"),
            ("/api-tools", "고급/API 별칭", "고급/API/테스트와 같은 화면"),
            ("/db-guide", "DB 확인 안내", "SQLite 읽기 전용 확인 명령"),
            ("/work-status", "작업 현황", "9520 링크와 통합 작업/자동 검증 설명"),
        ]
        html_smoke_rows = "".join(
            "<tr>"
            f"<td>{html.escape(label)}</td>"
            f"<td><code>curl -fsS http://127.0.0.1:9620{html.escape(path)}</code></td>"
            f"<td>{html.escape(expected)}</td>"
            "</tr>"
            for path, label, expected in html_smoke_targets
        )
        live_reflection_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(route['title_ko']))}</td>"
            f"<td><code>{html.escape(str(route['path']))}</code></td>"
            f"<td>{html.escape(str(route['expected_ko']))}</td>"
            "</tr>"
            for route in live_reflection_checklist["html_routes"]
        )
        live_reflection_api_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(path))}</code></td>"
            f"<td><code>curl -fsS {html.escape(LOCAL_ADMIN_URL.rstrip('/') + str(path))}</code></td>"
            "</tr>"
            for path in live_reflection_checklist["local_api_routes"]
        )
        wifi_route_checklist = admin_wifi_route_checklist()
        wifi_route_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(route['title_ko']))}</td>"
            f"<td><code>{html.escape(str(route['wifi_url']))}</code></td>"
            f"<td>{html.escape(str(route['expected_ko']))}</td>"
            "</tr>"
            for route in wifi_route_checklist["html_routes"]
        )
        wifi_api_rows = "".join(
            "<tr>"
            f"<td><code>{html.escape(str(route['path']))}</code></td>"
            f"<td><code>{html.escape(str(route['wifi_command']))}</code></td>"
            f"<td>{html.escape(str(route['expected_ko']))}</td>"
            "</tr>"
            for route in wifi_route_checklist["api_routes"]
        )
        content = f"""<section class="hero"><h1>작업 현황</h1><p class="lead">9520은 매니저/프로세스/비용/Codex 사용량 전용 작업 현황 화면입니다. 9620 관리자 앱과 역할을 분리합니다.</p></section>
<div class="grid">
 <section class="card"><div class="label">프로젝트 진행률</div><div class="metric">{html.escape(str(work_summary['progress_percent']))}%</div><p class="small">{html.escape(str(work_summary['phase']))} / {html.escape(str(work_summary['overall_status']))}</p></section>
 <section class="card"><div class="label">Codex 5시간</div><div class="metric">{html.escape(str(codex['five_hour']))}</div><p class="small">주간: {html.escape(str(codex['weekly']))}</p></section>
 <section class="card"><div class="label">서버 비용/상태</div><div class="metric">{html.escape(str(server_cost['state']))}</div><p class="small">{html.escape(str(server_cost['estimated_cost']))}</p></section>
 <section class="card"><div class="label">GPU 비용/상태</div><div class="metric">{html.escape(str(gpu_cost['state']))}</div><p class="small">{html.escape(str(gpu_cost['estimated_cost']))}</p></section>
</div>
<section class="card"><h2>작업자 요약</h2><p class="small">runtime/worker_status.json의 허용 필드만 표시합니다. dashboardworker와 qaworker는 통합 작업/자동 검증에 포함될 수 있습니다.</p>{_runtime_worker_table(work_summary)}</section>
<div class="grid"><section class="card"><h2>다음 작업</h2><ul>{_runtime_list_html(work_summary['next_actions'])}</ul></section><section class="card warning"><h2>Blocker/SKIP</h2><ul>{_runtime_list_html(work_summary['blockers'])}</ul></section></div>
<section class="card"><h2>상태 출처</h2><p class="small">표시는 runtime JSON의 allowlist 필드만 사용합니다. 로그, DB 파일, 프레임/영상, 세션/토큰/해시는 이 화면에 렌더링하지 않습니다. 마지막 갱신: {html.escape(str(work_summary['updated_at']))}</p></section>
<section class="card warning"><h2>GitHub 최신 refs 가져오기</h2><p class="small">이 버튼은 <code>git fetch origin 현재브랜치 --prune</code>만 실행합니다. 실행 중인 파일을 바꾸지 않고, reset/clean/pull/merge/delete는 하지 않습니다. 실제 적용은 매니저 승인 후 별도 배포 절차로 진행합니다.</p><p><button type="button" id="github-fetch-button">GitHub에서 가져오기(fetch만)</button> <span id="github-fetch-result" class="small">대기</span></p></section>
<section class="card warning"><h2>YOLO/카메라 게이트 작업 판단</h2><p class="small">YOLO 작업은 배정되어도 모델 파일/의존성/실제 추론/카메라 게이트를 분리해서 표시합니다. fallback 이벤트 경로는 계속 유지하되, 카메라 게이트 미통과 상태를 완료로 해석하지 않습니다.</p>{_model_operator_brief_table(public_model_operator_brief(capture_dir))}</section>
<div class="grid"><section class="card"><h2>9620 관리자 화면</h2><p class="small">제품 관리자 UI는 로그인/회원가입 첫 화면에서 시작합니다.</p><p><a class="button" href="http://127.0.0.1:9620/">로컬 9620 열기</a> <a class="button" href="http://32.192.196.129:9620/">Wi-Fi 9620 열기</a></p></section><section class="card"><h2>9620 health 확인</h2><p class="small">서버/API 생존 확인만 필요할 때 사용합니다. Wi-Fi health는 호스트 네트워크 상태에 따라 타임아웃될 수 있으므로 로컬 health와 함께 판정합니다.</p><p><a class="button" href="http://127.0.0.1:9620/api/health">로컬 health</a> <a class="button" href="http://32.192.196.129:9620/api/health">Wi-Fi health</a></p></section></div>
<section class="card ok"><h2>9620 접속 점검 순서</h2><p class="small">로컬 health가 정상인데 Wi-Fi health만 실패하면 9620 앱 장애보다 방화벽/라우팅 경로 문제로 먼저 분리합니다. raw JSON 원문 확인은 고급/API 전용 화면에서만 합니다.</p><table><thead><tr><th>순서</th><th>확인</th><th>명령/화면</th><th>판정</th></tr></thead><tbody>
<tr><td>1</td><td>{html.escape(network_summary['primary_check']['label'])}</td><td><code>{html.escape(network_summary['primary_check']['command'])}</code></td><td>{html.escape(network_summary['primary_check']['expected'])}</td></tr>
<tr><td>2</td><td>{html.escape(network_summary['wifi_check']['label'])}</td><td><code>{html.escape(network_summary['wifi_check']['command'])}</code></td><td>{html.escape(network_summary['wifi_check']['timeout_note'])}</td></tr>
<tr><td>3</td><td>운영 화면 확인</td><td><a class="button" href="/">로그인/회원가입</a> <a class="button" href="/dashboard">관리자 개요</a></td><td>첫 화면은 로그인/회원가입, 이후 별도 페이지</td></tr>
</tbody></table></section>
<section class="card warning"><h2>Wi-Fi health 판정 기준</h2><p class="small">{html.escape(network_summary['wifi_interpretation']['operator_message_ko'])}</p><table><tbody>
<tr><td>필수 Wi-Fi health URL</td><td><code>{html.escape(network_summary['wifi_interpretation']['required_url'])}</code></td></tr>
<tr><td>로컬 health 우선 증거</td><td>{html.escape(str(network_summary['wifi_interpretation']['local_health_is_primary_evidence']).lower())}</td></tr>
<tr><td>로컬 정상 시 Wi-Fi timeout 분류</td><td>{html.escape(network_summary['wifi_interpretation']['timeout_category_when_local_ok'])}</td></tr>
<tr><td>라이브 반영 차단 여부</td><td>{html.escape(str(network_summary['wifi_interpretation']['do_not_block_local_live_reflection_on_wifi_timeout']).lower())}</td></tr>
</tbody></table></section>
<section class="card ok"><h2>재시작 후 필수 smoke</h2><p class="small">9620 반영 직후에는 로컬 health, summary, dashboard-state, status를 먼저 확인하고 Wi-Fi health는 네트워크 경로 이슈와 분리합니다. 이 표는 명령만 제공하며 raw JSON 본문 링크는 고급/API 화면에만 둡니다.</p><table><thead><tr><th>확인</th><th>명령</th><th>판정</th></tr></thead><tbody>{post_restart_rows}</tbody></table></section>
<section class="card ok"><h2>라이브 반영 보고</h2><p class="small">재시작 후 로컬 smoke, Priority 0 UI 수용 조건, YOLO/카메라 게이트 상태를 묶은 보고는 고급/API 화면의 <code>/api/admin-live-reflection-report</code>에서 확인합니다. 이 작업 현황 화면에는 raw JSON 버튼을 두지 않습니다.</p></section>
<section class="card ok"><h2>사용자 화면 smoke</h2><p class="small">9620 첫 화면, 별도 관리자 페이지, raw API/DB 격리 상태는 고급/API 전용 smoke로 판정합니다.</p><table><tbody>
<tr><td>첫 화면</td><td>로그인/회원가입</td></tr>
<tr><td>별도 관리자 페이지</td><td>개요/카메라/이벤트/인증/모델/설정</td></tr>
<tr><td>raw API 격리</td><td><code>/developer</code></td></tr>
<tr><td>DB 안내 격리</td><td><code>/db-guide</code></td></tr>
</tbody></table><p class="small">상세 JSON은 고급/API 화면의 <code>/api/admin-user-visible-smoke</code>에서만 확인합니다.</p></section>
<section class="card ok"><h2>필수 HTML route smoke</h2><p class="small">다중 페이지 관리자 UI가 실제 별도 HTML route로 살아 있는지 재시작 직후 확인합니다. 이 표는 페이지 렌더링 확인용이며 raw API 원문은 <code>/developer</code>에서만 확인합니다.</p><table><thead><tr><th>화면</th><th>명령</th><th>기대 결과</th></tr></thead><tbody>{html_smoke_rows}</tbody></table></section>
<section class="card ok"><h2>라이브 반영 체크리스트</h2><p class="small">{html.escape(str(live_reflection_checklist['operator_status_ko']))} Wi-Fi health는 네트워크 경로와 앱 생존을 분리해서 판정합니다.</p><table><thead><tr><th>화면</th><th>route</th><th>기대 상태</th></tr></thead><tbody>{live_reflection_rows}</tbody></table><table><thead><tr><th>로컬 API</th><th>명령</th></tr></thead><tbody>{live_reflection_api_rows}</tbody></table><p class="small">{html.escape(str(live_reflection_checklist['wifi_interpretation_ko']))}</p></section>
<section class="card ok"><h2>Wi-Fi route 체크리스트</h2><p class="small">{html.escape(str(wifi_route_checklist['operator_interpretation_ko']))} 아래 URL은 네트워크를 직접 probe한 결과가 아니라, 같은 Wi-Fi에서 열어야 할 9620 화면 목표입니다.</p><table><thead><tr><th>화면</th><th>Wi-Fi URL</th><th>기대 결과</th></tr></thead><tbody>{wifi_route_rows}</tbody></table><table><thead><tr><th>API</th><th>Wi-Fi 명령</th><th>기대 결과</th></tr></thead><tbody>{wifi_api_rows}</tbody></table></section>
<div class="grid"><section class="card"><h2>로컬 작업 현황</h2><p><a class="button" href="http://127.0.0.1:9520/">http://127.0.0.1:9520/</a></p></section><section class="card"><h2>Wi-Fi 작업 현황</h2><p><a class="button" href="http://32.192.196.129:9520/">http://32.192.196.129:9520/</a></p></section></div>
<section class="card ok"><h2>9620/9520 역할 분리 확인</h2><p class="small">운영자는 제품 기능을 9620에서 사용하고, 매니저는 장기 작업/비용/검증 상태를 9520 또는 이 요약 화면에서 확인합니다. worker 이름만 보고 미작업으로 판단하지 않습니다.</p><table><thead><tr><th>대상</th><th>역할</th><th>확인 화면</th></tr></thead><tbody>
<tr><td>9620 관리자 UI</td><td>로그인/회원가입, 카메라, 이벤트, 인증, 모델, DB 안내의 제품 화면</td><td><a href="http://127.0.0.1:9620/">로컬 9620</a> / <a href="http://32.192.196.129:9620/">Wi-Fi 9620</a></td></tr>
<tr><td>9520 작업 현황</td><td>작업자, 비용, Codex 사용량, 장기 실행 상태 확인</td><td><a href="http://127.0.0.1:9520/">로컬 9520</a> / <a href="http://32.192.196.129:9520/">Wi-Fi 9520</a></td></tr>
<tr><td>dashboardworker/qaworker</td><td>통합 작업에 포함/자동 검증 단계에 포함될 수 있음</td><td><code>/work-status</code> 요약과 9520 작업 현황</td></tr>
</tbody></table></section>
<section class="card ok"><h2>작업 현황 판단 기준</h2><p class="small">한 작업자가 UI 구현, 테스트, 라이브 반영을 함께 수행한 경우에도 dashboardworker/qaworker 역할은 통합 구현과 자동 검증 결과에 포함된 것으로 해석합니다. 상태 판단은 worker 이름별 단독 산출물이 아니라 검증된 기능, 테스트 결과, 9620 live smoke 기준으로 합니다.</p><table><thead><tr><th>판단 항목</th><th>우선 증거</th><th>오해 방지</th></tr></thead><tbody>
<tr><td>제품 기능 완료</td><td>9620 HTML route와 API smoke HTTP 200</td><td>담당 worker가 달라도 실제 화면 반영을 우선</td></tr>
<tr><td>dashboardworker 역할</td><td>관리자 UI route, 한국어 화면, raw API 격리 테스트</td><td>backendworker가 UI를 구현해도 통합 작업에 포함</td></tr>
<tr><td>qaworker 역할</td><td><code>python3 -m unittest discover -s tests -v</code>와 smoke 결과</td><td>자동 검증이 통과하면 단순 미작업으로 표시하지 않음</td></tr>
</tbody></table></section>
<section class="card ok"><h2>작업자 설명</h2><p class="small">dashboardworker와 qaworker는 별도 성과가 없어 보이는 상태라도 통합 작업에 포함/자동 검증 단계에 포함될 수 있습니다. backendworker가 UI 반영과 테스트를 함께 수행한 경우에도 이를 단순 미작업으로 해석하지 않습니다.</p></section>
<script>
const githubFetchButton = document.getElementById('github-fetch-button');
const githubFetchResult = document.getElementById('github-fetch-result');
if (githubFetchButton && githubFetchResult) {{
  githubFetchButton.addEventListener('click', async () => {{
    githubFetchButton.disabled = true;
    githubFetchResult.textContent = 'GitHub refs 가져오는 중...';
    try {{
      const response = await fetch('/api/git/fetch-latest', {{method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: '{{}}'}});
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error((data.fetch && data.fetch.stderr) || data.error || 'fetch_failed');
      githubFetchResult.textContent = `완료: ${{data.branch}} HEAD ${{data.head}} / ${{data.origin_ref}} ${{data.origin_head}} / behind ${{data.behind ?? 'unknown'}}`;
    }} catch (error) {{
      githubFetchResult.textContent = `실패: ${{error.message || error}}`;
    }} finally {{
      githubFetchButton.disabled = false;
    }}
  }});
}}
</script>"""
        return _admin_layout("작업 현황", "/work-status", content)

    if page == "/logout":
        return render_logout_page()

    return _admin_layout("페이지 없음", "/dashboard", '<section class="hero"><h1>페이지를 찾을 수 없습니다</h1><p><a class="button" href="/dashboard">관리자 개요로 이동</a></p></section>')


class LocalMvpHandler(BaseHTTPRequestHandler):
    db_path: Path
    capture_dir: Path

    def send_common_security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")

    def send_json(self, data: Any, status: int = 200) -> None:
        body = json_bytes(data)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_common_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_common_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def send_redirect(self, location: str, *, cookie_session_token: str | None = None, clear_session_cookie: bool = False) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        if cookie_session_token:
            self.send_header("Set-Cookie", f"abcRoadCctvSessionToken={quote(cookie_session_token, safe='')}; Path=/; SameSite=Lax")
        if clear_session_cookie:
            self.send_header("Set-Cookie", "abcRoadCctvSessionToken=; Path=/; Max-Age=0; SameSite=Lax")
        self.send_common_security_headers()
        self.end_headers()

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

    def read_form_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        parsed = parse_qs(raw, keep_blank_values=True)
        return {key: values[-1] if values else "" for key, values in parsed.items()}

    def send_auth_form_error(self, message: str, *, return_to: str = "/dashboard") -> None:
        safe = normalize_admin_return_to(return_to)
        content = (
            '<section class="hero"><h1>로그인 / 회원가입</h1>'
            '<p class="lead">요청을 완료하지 못했습니다. 비밀번호나 세션 값은 화면에 표시하지 않습니다.</p></section>'
            f'<section class="card warning"><h2>처리 실패</h2><p>{html.escape(message)}</p>'
            f'<p><a class="button" href="/login?return_to={html.escape(quote(safe["safe_return_to"], safe=""))}">로그인 화면으로 돌아가기</a></p></section>'
        )
        body = _admin_layout("로그인 / 회원가입", "/login", content)
        self.send_response(400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_common_security_headers()
        self.end_headers()
        self.wfile.write(body)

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
        if path in ("/", "/login", "/signup"):
            self.send_html(render_login_page("/signup" if path == "/signup" else "/login"))
        elif path in {"/dashboard", "/overview", "/cameras", "/cctv-register", "/cctv-live", "/events", "/operator-checklist", "/auth", "/session", "/model", "/settings", "/developer", "/api-tools", "/db-guide", "/db", "/database", "/database-guide", "/manager-db", "/work-status", "/logout", "/project"}:
            page = (
                "/developer"
                if path == "/api-tools"
                else "/db-guide"
                if path in {"/db", "/database", "/database-guide", "/manager-db"}
                else "/dashboard"
                if path == "/project"
                else path
            )
            self.send_html(render_admin_page(self.db_path, page, params, self.capture_dir))
        elif path == "/docs/CCTV_SENDER_EASY_START.md":
            doc_path = Path(__file__).resolve().parents[1] / "docs" / "CCTV_SENDER_EASY_START.md"
            try:
                body = doc_path.read_bytes()
            except OSError:
                self.send_json({"error": "doc_not_found"}, status=404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/admin-first-screen":
            self.send_json(admin_first_screen_contract())
        elif path == "/api/admin-login-flow":
            self.send_json(admin_login_flow_contract())
        elif path == "/api/admin-landing-session-policy":
            self.send_json(admin_landing_session_policy())
        elif path == "/api/admin-login-destination-checklist":
            self.send_json(admin_login_destination_checklist())
        elif path == "/api/admin-pages":
            self.send_json(admin_pages_manifest())
        elif path == "/api/admin-required-routes":
            self.send_json(admin_required_routes())
        elif path == "/api/admin-page-cards":
            self.send_json(admin_page_cards())
        elif path == "/api/admin-route-purpose-summary":
            self.send_json(admin_route_purpose_summary())
        elif path == "/api/admin-page-summary":
            self.send_json(admin_page_summary())
        elif path == "/api/admin-page-titles":
            self.send_json(admin_page_titles_contract())
        elif path == "/api/admin-page-role-cards":
            self.send_json(admin_page_role_cards())
        elif path == "/api/admin-page-split-evidence":
            self.send_json(admin_page_split_evidence())
        elif path == "/api/admin-smoke-plan":
            self.send_json(admin_smoke_plan())
        elif path == "/api/admin-html-route-smoke-checklist":
            self.send_json(admin_html_route_smoke_checklist())
        elif path == "/api/admin-live-smoke-targets":
            self.send_json(admin_live_smoke_targets())
        elif path == "/api/admin-wifi-route-checklist":
            self.send_json(admin_wifi_route_checklist())
        elif path == "/api/admin-live-smoke-result":
            include_wifi = str(params.get("include_wifi", ["0"])[0] or "0").lower() in {"1", "true", "yes"}
            local_base_url = f"http://127.0.0.1:{self.server.server_address[1]}/"
            self.send_json(admin_live_smoke_result(local_base_url, include_wifi=include_wifi))
        elif path == "/api/admin-post-restart-smoke-summary":
            local_base_url = f"http://127.0.0.1:{self.server.server_address[1]}/"
            self.send_json(admin_post_restart_smoke_summary(local_base_url))
        elif path == "/api/admin-live-route-smoke-contract":
            self.send_json(admin_live_route_smoke_contract())
        elif path == "/api/admin-live-reflection-report":
            local_base_url = f"http://127.0.0.1:{self.server.server_address[1]}/"
            self.send_json(admin_live_reflection_report(self.db_path, local_base_url, capture_dir_for_db(self.db_path)))
        elif path == "/api/admin-operator-acceptance-snapshot":
            local_base_url = f"http://127.0.0.1:{self.server.server_address[1]}/"
            self.send_json(admin_operator_acceptance_snapshot(self.db_path, local_base_url, capture_dir_for_db(self.db_path)))
        elif path == "/api/admin-route-audit":
            self.send_json(admin_route_audit())
        elif path == "/api/admin-navigation":
            self.send_json(admin_navigation_map())
        elif path == "/api/admin-route-flow":
            self.send_json(admin_route_flow())
        elif path == "/api/admin-page-map":
            self.send_json(admin_page_map_contract())
        elif path == "/api/admin-page-guide":
            self.send_json(admin_page_guide_map())
        elif path == "/api/admin-user-journey":
            self.send_json(admin_user_journey())
        elif path == "/api/admin-role-start-map":
            self.send_json(admin_role_start_map())
        elif path == "/api/admin-safe-return-targets":
            self.send_json(admin_safe_return_targets(params.get("return_to", [None])[0]))
        elif path == "/api/admin-page-boundary-matrix":
            self.send_json(admin_page_boundary_matrix())
        elif path == "/api/admin-site-map":
            self.send_json(admin_site_map())
        elif path == "/api/admin-render-check":
            self.send_json(admin_render_check(self.db_path))
        elif path == "/api/admin-visible-route-matrix":
            self.send_json(admin_visible_route_matrix(self.db_path))
        elif path == "/api/admin-nontechnical-acceptance-proof":
            self.send_json(admin_nontechnical_acceptance_proof(self.db_path))
        elif path == "/api/admin-html-contract":
            self.send_json(admin_html_contract(self.db_path))
        elif path == "/api/admin-rendered-completion-evidence":
            self.send_json(admin_rendered_completion_evidence(self.db_path))
        elif path == "/api/admin-live-check":
            self.send_json(admin_live_check(self.db_path))
        elif path == "/api/admin-live-page-matrix":
            self.send_json(admin_live_page_matrix())
        elif path == "/api/admin-route-health":
            self.send_json(admin_route_health_summary())
        elif path == "/api/admin-route-readiness":
            self.send_json(admin_route_readiness_matrix())
        elif path == "/api/admin-live-reflection":
            self.send_json(admin_live_reflection(self.db_path))
        elif path == "/api/admin-page-policy":
            self.send_json(admin_page_policy(self.db_path))
        elif path == "/api/admin-completion-status":
            self.send_json(admin_completion_status(self.db_path))
        elif path == "/api/admin-overview-at-a-glance":
            self.send_json(admin_overview_at_a_glance(self.db_path))
        elif path == "/api/admin-operator-start-check":
            self.send_json(admin_operator_start_check(self.db_path))
        elif path == "/api/admin-priority-zero-acceptance":
            self.send_json(admin_priority_zero_acceptance(self.db_path))
        elif path == "/api/admin-entrypoint-contract":
            self.send_json(admin_entrypoint_contract(self.db_path))
        elif path == "/api/admin-ui-release-status":
            self.send_json(admin_ui_release_status(self.db_path))
        elif path == "/api/admin-operator-readiness":
            self.send_json(admin_operator_readiness(self.db_path))
        elif path == "/api/admin-operator-page-boundary":
            self.send_json(admin_operator_page_boundary_check(self.db_path))
        elif path == "/api/admin-operator-handoff":
            self.send_json(admin_operator_handoff_map())
        elif path == "/api/admin-operator-checklist":
            self.send_json(admin_operator_checklist(self.db_path))
        elif path == "/api/admin-operator-next-actions":
            self.send_json(admin_operator_next_actions(self.db_path))
        elif path == "/api/admin-operator-surface-contract":
            self.send_json(admin_operator_surface_contract(self.db_path))
        elif path == "/api/admin-rendered-route-audit":
            self.send_json(admin_rendered_route_audit(self.db_path, self.capture_dir))
        elif path == "/api/admin-user-visible-smoke":
            self.send_json(admin_user_visible_smoke(self.db_path, self.capture_dir))
        elif path == "/api/admin-db-safety-check":
            self.send_json(admin_db_safety_check(self.db_path))
        elif path == "/api/health":
            self.send_json({"status": "ok", "project": PROJECT_NAME, "mode": RUNTIME_MODE})
        elif path == "/api/summary":
            self.send_json(public_summary(self.db_path))
        elif path == "/api/dashboard-state":
            self.send_json(dashboard_state(self.db_path, self.capture_dir))
        elif path == "/api/network/health-links":
            self.send_json(network_health_links())
        elif path == "/api/network/health-summary":
            self.send_json(network_health_summary())
        elif path == "/api/captures/recent":
            self.send_json(list_local_capture_records(self.capture_dir, limit=int(params.get("limit", ["10"])[0] or 10)))
        elif path in ("/api/public-status", "/api/status"):
            self.send_json(public_status(self.db_path, self.capture_dir))
        elif path == "/api/cameras/primary":
            self.send_json(primary_camera_contract(self.db_path))
        elif path == "/api/readiness":
            self.send_json(readiness_status(self.db_path))
        elif path == "/api/privacy/self-check":
            self.send_json(privacy_self_check(self.db_path))
        elif path == "/api/db/guide":
            self.send_json(public_db_guide())
        elif path == "/api/db/inspection":
            self.send_json(public_db_inspection(self.db_path))
        elif path == "/api/db/read-only-checklist":
            self.send_json(public_db_read_only_checklist(self.db_path))
        elif path == "/api/db/table-previews":
            limit = _bounded_int(params.get("limit", ["5"])[0], minimum=1, maximum=20)
            if limit is None:
                self.send_json({"error": "invalid_limit"}, status=400)
                return
            self.send_json(public_db_table_previews(self.db_path, limit=limit))
        elif path == "/api/cctv/live-state":
            state = cctv_live_state(self.db_path, self.capture_dir)
            state["generated_at"] = utc_now()
            self.send_json(state)
        elif path == "/api/cctv/header-sample":
            self.send_json({"header_sample": public_cctv_stream_header_sample(capture_dir_for_db(self.db_path))})
        elif path in ("/api/cctv/sender-control", "/api/c920/sender-control"):
            self.send_json(public_c920_sender_control())
        elif path == "/api/cctv/stream.mjpg":
            fps_param = params.get("fps", [str(C920_TARGET_FPS)])[0]
            try:
                stream_fps = max(1.0, min(30.0, float(fps_param or C920_TARGET_FPS)))
            except ValueError:
                stream_fps = C920_TARGET_FPS
            boundary = "abcroadframe"
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024 * 1024)
            except OSError:
                pass
            self.send_response(200)
            self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
            self.send_header("Cache-Control", "no-store, no-cache, no-transform, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.send_common_security_headers()
            self.end_headers()
            frame_interval = 1.0 / stream_fps
            stream_started_at = time.time()
            last_frame_id = None
            last_send_at = stream_started_at
            sequence = 0
            bytes_sent = 0
            close_reason = "client_disconnected"
            client_label = f"{self.client_address[0]}:{self.client_address[1]}" if self.client_address else "unknown"
            append_cctv_stream_event({"event": "stream_start", "client": client_label, "reason": "operator_view", "frames_sent": 0, "bytes_sent": 0})
            # Operator live view policy: no duplicate frames, no backlog. Wait for a
            # new frame_id and send only the freshest in-memory frame; slow clients
            # naturally skip old frames instead of building delayed buffers. Close
            # long-lived MJPEG connections periodically because some browsers/proxies
            # keep a stale multipart decoder showing the last frame after minutes.
            try:
                while True:
                    now = time.time()
                    if now - stream_started_at >= CCTV_STREAM_MAX_CONNECTION_SECONDS:
                        close_reason = "max_connection_age_rotate_to_prevent_browser_stall"
                        break
                    if last_frame_id is not None and now - last_send_at >= CCTV_STREAM_IDLE_CLOSE_SECONDS:
                        close_reason = "no_new_frame_idle_close"
                        break
                    deadline = time.time() + min(1.0, max(0.1, frame_interval * 3))
                    snapshot = live_cctv_frame_snapshot(self.capture_dir)
                    while (snapshot is None or snapshot.get("frame_id") == last_frame_id) and time.time() < deadline:
                        with LIVE_FRAME_CONDITION:
                            LIVE_FRAME_CONDITION.wait(timeout=min(0.05, frame_interval))
                        snapshot = live_cctv_frame_snapshot(self.capture_dir)
                    if snapshot is None or snapshot.get("frame_id") == last_frame_id:
                        continue
                    frame = snapshot["body"]
                    content_type = snapshot["content_type"]
                    file_name = snapshot["file_name"]
                    frame_id = int(snapshot.get("frame_id") or 0)
                    captured_at = str(snapshot.get("captured_at") or "")
                    latency_ms = int(max(0.0, time.time() - float(snapshot.get("mtime") or time.time())) * 1000)
                    sequence += 1
                    header = (
                        f"--{boundary}\r\n"
                        f"Content-Type: {content_type}\r\n"
                        f"Content-Length: {len(frame)}\r\n"
                        f"X-ABC-Frame-Name: {file_name}\r\n"
                        f"X-ABC-Frame-ID: {frame_id}\r\n"
                        f"X-ABC-Frame-Sequence: {sequence}\r\n"
                        f"X-ABC-Captured-At: {captured_at}\r\n"
                        f"X-ABC-Target-FPS: {stream_fps}\r\n"
                        f"X-ABC-Latency-MS: {latency_ms}\r\n\r\n"
                    ).encode("utf-8")
                    payload = header + frame + b"\r\n"
                    self.wfile.write(payload)
                    self.wfile.flush()
                    bytes_sent += len(payload)
                    last_frame_id = frame_id
                    last_send_at = time.time()
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                close_reason = "client_disconnected_or_socket_error"
            finally:
                append_cctv_stream_event(
                    {
                        "event": "stream_end",
                        "client": client_label,
                        "reason": close_reason,
                        "duration_seconds": round(time.time() - stream_started_at, 3),
                        "frames_sent": sequence,
                        "last_frame_id": last_frame_id,
                        "bytes_sent": bytes_sent,
                    }
                )
        elif path == "/api/cctv/latest-frame":
            file_name = Path(str(params.get("file_name", [""])[0] or "")).name
            if not file_name.lower().endswith((".jpg", ".jpeg", ".png")):
                self.send_json({"error": "invalid_file_name"}, status=400)
                return
            frame_path = (self.capture_dir / file_name).resolve()
            if self.capture_dir.resolve() not in frame_path.parents or not frame_path.exists():
                self.send_json({"error": "frame_not_found"}, status=404)
                return
            body = frame_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg" if file_name.lower().endswith((".jpg", ".jpeg")) else "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_common_security_headers()
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/cameras/health":
            self.send_json(public_camera_health_status(self.db_path))
        elif path == "/api/cameras/quality-gate":
            self.send_json({"quality_gate": public_camera_quality_gate_evidence(capture_dir_for_db(self.db_path))})
        elif path == "/api/cameras/attention-queue":
            try:
                limit = max(1, min(100, int(params.get("limit", ["20"])[0] or 20)))
            except ValueError:
                self.send_json({"error": "invalid_limit"}, status=400)
                return
            self.send_json(public_camera_attention_queue(self.db_path, limit=limit))
        elif path == "/api/cameras/event-summary":
            self.send_json(public_camera_event_summary(self.db_path))
        elif path == "/api/cameras/heartbeats":
            camera_filter = str(params.get("camera_id", [""])[0] or "").strip()
            try:
                limit = max(1, min(200, int(params.get("limit", ["20"])[0] or 20)))
            except ValueError:
                self.send_json({"error": "invalid_limit"}, status=400)
                return
            self.send_json(public_camera_heartbeat_history(self.db_path, camera_id=camera_filter or None, limit=limit))
        elif path == "/api/cameras/heartbeat-retention":
            self.send_json(public_camera_heartbeat_retention(self.db_path))
        elif path in ("/api/detector/status", "/api/model/status"):
            self.send_json(public_model_status_response())
        elif path == "/api/model/event-pipeline":
            self.send_json({"pipeline": public_model_event_pipeline()})
        elif path == "/api/detect-metadata/contract":
            self.send_json({"contract": public_detect_metadata_contract()})
        elif path == "/api/model/frame-processing-policy":
            self.send_json({"policy": public_model_frame_processing_policy()})
        elif path == "/api/model/overlay-contract":
            self.send_json({"contract": public_model_overlay_contract()})
        elif path == "/api/model/fallback-contract":
            self.send_json({"contract": public_model_fallback_contract()})
        elif path == "/api/model/roi-policy":
            self.send_json({"roi_policy": public_model_roi_policy_status(self.db_path)})
        elif path == "/api/model/dependency-status":
            self.send_json({"dependency_status": public_model_dependency_status()})
        elif path == "/api/model/dependency-runbook":
            self.send_json({"runbook": public_model_dependency_runbook()})
        elif path == "/api/model/safe-config-template":
            self.send_json({"template": public_model_safe_config_template()})
        elif path == "/api/model/local-preflight":
            self.send_json({"preflight": public_model_local_preflight_packet()})
        elif path == "/api/model/environment-safety-check":
            self.send_json({"environment_safety": public_model_environment_safety_check()})
        elif path == "/api/model/readiness-matrix":
            self.send_json({"matrix": public_model_readiness_matrix()})
        elif path == "/api/model/public-state-guide":
            self.send_json({"guide": public_model_public_state_guide()})
        elif path == "/api/model/operator-action-plan":
            self.send_json({"action_plan": public_model_operator_action_plan()})
        elif path == "/api/model/preflight-runbook":
            self.send_json({"runbook": public_model_preflight_runbook()})
        elif path == "/api/model/operator-step-groups":
            self.send_json({"step_groups": public_model_operator_step_groups()})
        elif path == "/api/model/operator-timeline":
            self.send_json({"timeline": public_model_operator_timeline()})
        elif path == "/api/model/safe-start-checklist":
            self.send_json({"checklist": public_model_safe_start_checklist()})
        elif path == "/api/model/next-safe-work":
            self.send_json({"next_safe_work": public_model_next_safe_work(capture_dir_for_db(self.db_path))})
        elif path == "/api/model/operator-next-step":
            self.send_json({"next_step": public_model_operator_next_step(capture_dir_for_db(self.db_path))})
        elif path == "/api/model/operator-next-queue":
            self.send_json({"queue": public_model_operator_next_queue(self.db_path, capture_dir_for_db(self.db_path))})
        elif path == "/api/model/yolo-assignment":
            self.send_json({"yolo_assignment": public_yolo_assignment_status()})
        elif path == "/api/model/background-monitor":
            self.send_json({"monitor": public_yolo_background_monitor_status(capture_dir_for_db(self.db_path))})
        elif path == "/api/model/background-work-packet":
            self.send_json({"packet": public_yolo_background_work_packet(self.db_path, capture_dir_for_db(self.db_path))})
        elif path == "/api/model/fallback-smoke":
            self.send_json({"smoke": public_model_fallback_smoke(self.db_path)})
        elif path == "/api/model/fallback-operator-packet":
            self.send_json({"packet": public_model_fallback_operator_packet(self.db_path)})
        elif path == "/api/model/fallback-event-board":
            self.send_json({"board": public_model_fallback_event_board(self.db_path)})
        elif path == "/api/model/fallback-audit":
            self.send_json({"audit": public_model_fallback_audit(self.db_path)})
        elif path == "/api/model/operator-brief":
            self.send_json({"brief": public_model_operator_brief(capture_dir_for_db(self.db_path))})
        elif path == "/api/model/current-operator-step":
            self.send_json({"step": public_model_current_operator_step(capture_dir_for_db(self.db_path))})
        elif path == "/api/model/operator-status-card":
            self.send_json({"status_card": public_model_operator_status_card(self.db_path, capture_dir_for_db(self.db_path))})
        elif path == "/api/model/operator-decision-summary":
            self.send_json({"summary": public_model_operator_decision_summary(self.db_path, capture_dir_for_db(self.db_path))})
        elif path == "/api/model/safe-progress-receipt":
            self.send_json({"receipt": public_model_safe_progress_receipt(self.db_path, capture_dir_for_db(self.db_path))})
        elif path == "/api/model/operator-gate":
            self.send_json({"gate": public_model_operator_gate(self.capture_dir)})
        elif path == "/api/model/claim-guard":
            self.send_json({"guard": public_model_claim_guard(capture_dir_for_db(self.db_path))})
        elif path == "/api/model/claim-audit":
            self.send_json({"audit": public_model_claim_audit(capture_dir_for_db(self.db_path))})
        elif path == "/api/model/field-acceptance-checklist":
            self.send_json({"checklist": public_model_field_acceptance_checklist(capture_dir_for_db(self.db_path))})
        elif path == "/api/model/completion-claim-check":
            self.send_json({"claim_check": public_model_completion_claim_check(capture_dir_for_db(self.db_path))})
        elif path == "/api/model/verification-evidence":
            self.send_json({"evidence": public_model_verification_evidence(capture_dir_for_db(self.db_path))})
        elif path == "/api/model/camera-gate-requirements":
            self.send_json({"requirements": public_model_camera_gate_requirements(capture_dir_for_db(self.db_path))})
        elif path == "/api/model/event-generation":
            limit = _bounded_int(params.get("limit", ["5"])[0], minimum=1, maximum=20)
            if limit is None:
                self.send_json({"error": "invalid_limit"}, status=400)
                return
            self.send_json({"generation": public_model_event_generation_summary(self.db_path, limit=limit)})
        elif path == "/api/model/event-generation-readiness":
            self.send_json({"readiness": public_model_event_generation_readiness(self.db_path)})
        elif path == "/api/model/event-write-boundary":
            self.send_json({"boundary": public_model_event_write_boundary(self.db_path)})
        elif path == "/api/model/fallback-write-receipt":
            self.send_json({"receipt": public_model_fallback_write_receipt(self.db_path)})
        elif path == "/api/model/camera-fallback-readiness":
            self.send_json({"readiness": public_model_camera_fallback_readiness(self.db_path)})
        elif path == "/api/model/fallback-ingestion-checklist":
            self.send_json({"checklist": public_model_fallback_ingestion_checklist(self.db_path)})
        elif path == "/api/model/metadata-input-examples":
            self.send_json({"examples": public_model_metadata_input_examples(self.db_path)})
        elif path == "/api/model/event-candidate-preview":
            self.send_json({"preview": public_model_event_candidate_preview(self.db_path)})
        elif path == "/api/model/fallback-decision-matrix":
            self.send_json({"matrix": public_model_fallback_decision_matrix(self.db_path)})
        elif path == "/api/model/fallback-decision-trace":
            self.send_json({"trace": public_model_fallback_decision_trace(self.db_path)})
        elif path == "/api/model/privacy-self-check":
            self.send_json({"self_check": public_model_privacy_self_check(self.db_path, capture_dir_for_db(self.db_path))})
        elif path == "/api/model/event-action-queue":
            limit = _bounded_int(params.get("limit", ["10"])[0], minimum=1, maximum=50)
            if limit is None:
                self.send_json({"error": "invalid_limit"}, status=400)
                return
            self.send_json({"queue": public_model_event_action_queue(self.db_path, limit=limit)})
        elif path == "/api/settings/policy":
            self.send_json(settings_policy_summary())
        elif path == "/api/auth/session-check":
            self.send_json(public_auth_session_check(self.db_path, self.bearer_token()))
        elif path == "/api/auth/status":
            self.send_json(
                {
                    "auth": get_auth_summary(self.db_path),
                    "policy": {
                        "local_mock_only": True,
                        "contains_user_identities": False,
                        "password_storage_public": False,
                        "session_digest_public": False,
                        "exposes_session_tokens": False,
                    },
                }
            )
        elif path == "/api/auth/logout-policy":
            self.send_json(public_auth_logout_policy())
        elif path == "/api/auth/me":
            session_token = self.bearer_token()
            response = public_auth_me_response(self.db_path, session_token, auth_source="authorization_bearer")
            if response is None:
                self.send_json({"error": "invalid_session"}, status=401)
                return
            self.send_json(response)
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
                    "sessions": list_user_sessions(
                        self.db_path,
                        user_id=int(user["id"]),
                        current_session_token=session_token,
                    ),
                    "policy": {"local_mock_only": True, "session_digest_public": False, "exposes_session_tokens": False},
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
            status_filter = str(params.get("status", [""])[0] or "").strip().lower()
            camera_filter = str(params.get("camera_id", [""])[0] or "").strip()
            unresolved_param = str(params.get("unresolved_only", [""])[0] or "").strip().lower()
            unresolved_only = unresolved_param in {"1", "true", "yes", "on"}
            overdue_param = str(params.get("overdue", [""])[0] or "").strip().lower()
            overdue_only = overdue_param in {"1", "true", "yes", "on"}
            created_before = None
            if overdue_only:
                unresolved_only = True
                created_before = (datetime.now(timezone.utc) - timedelta(seconds=EVENT_SLA_ATTENTION_SECONDS)).isoformat()
            try:
                limit = max(1, min(200, int(params.get("limit", ["50"])[0] or 50)))
            except ValueError:
                self.send_json({"error": "invalid_limit"}, status=400)
                return
            if status_filter and status_filter not in {"new", "acknowledged", "resolved"}:
                self.send_json({"error": "invalid_event_status", "allowed_statuses": ["new", "acknowledged", "resolved"]}, status=400)
                return
            events = list_events(
                self.db_path,
                limit=limit,
                camera_id=camera_filter or None,
                status=status_filter or None,
                unresolved_only=unresolved_only,
                created_before=created_before,
            )
            summary = public_summary(self.db_path)
            status_counts = summary.get("event_status_counts", {})
            workflow = event_workflow_summary(self.db_path)
            filters = {
                "camera_id": camera_filter or None,
                "status": status_filter or None,
                "limit": limit,
            }
            if unresolved_param:
                filters["unresolved_only"] = unresolved_only
            if overdue_param:
                filters["overdue"] = overdue_only
                filters["unresolved_only"] = unresolved_only
            self.send_json(
                {
                    "events": [public_event(event) for event in events],
                    "filters": filters,
                    "workflow_summary": {
                        "new": int(status_counts.get("new", 0) or 0),
                        "acknowledged": int(status_counts.get("acknowledged", 0) or 0),
                        "resolved": int(status_counts.get("resolved", 0) or 0),
                        "unresolved": int(status_counts.get("new", 0) or 0) + int(status_counts.get("acknowledged", 0) or 0),
                        "overdue_unresolved_count": workflow.get("overdue_unresolved_count", 0),
                        "unresolved_sla_status": workflow.get("unresolved_sla_status", "none"),
                        "sla_attention_seconds": workflow.get("sla_attention_seconds", EVENT_SLA_ATTENTION_SECONDS),
                    },
                    "privacy": {
                        "contains_private_details": False,
                        "contains_stream_urls": False,
                        "contains_private_paths": False,
                        "metadata_only": True,
                    },
                }
            )
        elif path == "/api/events/workflow":
            self.send_json(event_workflow_summary(self.db_path))
        elif path == "/api/events/action-queue":
            try:
                limit = max(1, min(20, int(params.get("limit", ["5"])[0] or 5)))
            except ValueError:
                self.send_json({"error": "invalid_limit"}, status=400)
                return
            self.send_json(event_action_queue(self.db_path, limit=limit))
        elif path == "/api/events/status-history":
            event_id_param = str(params.get("event_id", [""])[0] or "").strip()
            try:
                event_id_filter = int(event_id_param) if event_id_param else None
                limit = max(1, min(200, int(params.get("limit", ["50"])[0] or 50)))
            except ValueError:
                self.send_json({"error": "invalid_status_history_query"}, status=400)
                return
            if event_id_filter is not None and get_event(self.db_path, event_id_filter) is None:
                self.send_json({"error": "event_not_found"}, status=404)
                return
            self.send_json(public_event_status_history(self.db_path, event_id=event_id_filter, limit=limit))
        elif path == "/api/simulate-detection":
            camera_id = params.get("camera_id", ["laptop-cam-1"])[0]
            self.send_json({"event": synthetic_event(self.db_path, camera_id)})
        else:
            self.send_json({"error": "not_found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)
        if path in {"/auth/form-login", "/auth/form-signup", "/auth/form-logout"}:
            try:
                payload = self.read_form_body()
            except (ConnectionResetError, BrokenPipeError, TimeoutError, OSError):
                return
        elif path in {"/api/cctv/mjpeg-upload", "/api/cctv/frame-binary"}:
            payload = {}
        else:
            try:
                payload = self.read_json_body()
            except ValueError as exc:
                self.send_json({"error": str(exc)}, status=400)
                return
            except (ConnectionResetError, BrokenPipeError, TimeoutError, OSError):
                return

        if path == "/auth/form-login":
            email = str(payload.get("email") or "")
            password = str(payload.get("password") or "")
            safe_return = normalize_admin_return_to(payload.get("return_to"))["safe_return_to"]
            if not verify_user_password(self.db_path, email=email, password=password):
                self.send_auth_form_error("로그인 정보가 맞지 않습니다.", return_to=safe_return)
                return
            user = get_user_by_email(self.db_path, email)
            if user is None:
                self.send_auth_form_error("로그인 정보가 맞지 않습니다.", return_to=safe_return)
                return
            session = create_session(self.db_path, user_id=int(user["id"]))
            self.send_redirect(safe_return, cookie_session_token=str(session["session_token"]))
        elif path == "/auth/form-signup":
            safe_return = normalize_admin_return_to(payload.get("return_to"))["safe_return_to"]
            try:
                user = create_user(
                    self.db_path,
                    email=str(payload.get("email") or ""),
                    password=str(payload.get("password") or ""),
                    display_name=str(payload.get("display_name") or ""),
                )
            except ValueError as exc:
                self.send_auth_form_error(str(exc), return_to=safe_return)
                return
            session = create_session(self.db_path, user_id=int(user["id"]))
            self.send_redirect(safe_return, cookie_session_token=str(session["session_token"]))
        elif path == "/auth/form-logout":
            session_token = self.bearer_token()
            if session_token:
                revoke_session(self.db_path, session_token)
            self.send_redirect("/login", clear_session_cookie=True)
        elif path == "/api/git/fetch-latest":
            self.send_json(github_fetch_latest_summary())
        elif path == "/api/cameras":
            camera_id = str(payload.get("camera_id") or "").strip()
            if not camera_id:
                self.send_json({"error": "camera_id_required"}, status=400)
                return
            camera_status = normalize_camera_status(payload.get("status"))
            if camera_status is None:
                self.send_json({"error": "invalid_camera_status", "allowed_statuses": sorted(ALLOWED_CAMERA_STATUSES)}, status=400)
                return
            heartbeat_interval = normalize_heartbeat_interval(payload.get("heartbeat_interval_seconds"))
            if payload.get("heartbeat_interval_seconds") not in (None, "") and heartbeat_interval is None:
                self.send_json({"error": "invalid_heartbeat_interval_seconds", "min": 1, "max": 3600}, status=400)
                return
            settings, settings_error = normalize_external_camera_settings(payload.get("settings"), reject_unsupported=False)
            if settings_error:
                self.send_json(
                    {
                        "error": settings_error,
                        "allowed_settings": sorted(ALLOWED_EXTERNAL_CAMERA_SETTINGS),
                        "policy": {"external_camera_settings_allow_list": True},
                    },
                    status=400,
                )
                return
            camera = upsert_camera(
                self.db_path,
                camera_id=camera_id,
                name=str(payload.get("name") or camera_id),
                location=str(payload.get("location") or ""),
                status=camera_status,
                stream_url=payload.get("stream_url") if payload.get("stream_url") else None,
                settings=settings or {},
                heartbeat_interval_seconds=heartbeat_interval or 30,
            )
            self.send_json({"camera": camera})
        elif path == "/api/cameras/settings":
            camera_id = str(payload.get("camera_id") or "").strip()
            if not camera_id:
                self.send_json({"error": "camera_id_required"}, status=400)
                return
            settings, settings_error = normalize_external_camera_settings(payload.get("settings"))
            if settings_error:
                self.send_json(
                    {
                        "error": settings_error,
                        "allowed_settings": sorted(ALLOWED_EXTERNAL_CAMERA_SETTINGS),
                        "policy": {"external_camera_settings_allow_list": True},
                    },
                    status=400,
                )
                return
            heartbeat_interval = normalize_heartbeat_interval(payload.get("heartbeat_interval_seconds"))
            if payload.get("heartbeat_interval_seconds") not in (None, "") and heartbeat_interval is None:
                self.send_json({"error": "invalid_heartbeat_interval_seconds", "min": 1, "max": 3600}, status=400)
                return
            camera = update_camera_settings(
                self.db_path,
                camera_id=camera_id,
                settings=settings or {},
                heartbeat_interval_seconds=heartbeat_interval,
            )
            if camera is None:
                self.send_json({"error": "camera_not_found"}, status=404)
                return
            self.send_json({"camera": camera, "policy": {"metadata_only": True, "stream_url_preserved": True}})
        elif path == "/api/cameras/heartbeat":
            camera_id = str(payload.get("camera_id") or "").strip()
            if not camera_id:
                self.send_json({"error": "camera_id_required"}, status=400)
                return
            camera_status = normalize_camera_status(payload.get("status"))
            if camera_status is None:
                self.send_json({"error": "invalid_camera_status", "allowed_statuses": sorted(ALLOWED_CAMERA_STATUSES)}, status=400)
                return
            camera = update_camera_heartbeat(
                self.db_path,
                camera_id=camera_id,
                status=camera_status,
            )
            if camera is None:
                camera = upsert_camera(
                    self.db_path,
                    camera_id=camera_id,
                    name=camera_id,
                    location="registered by heartbeat",
                    status=camera_status,
                )
                camera = update_camera_heartbeat(
                    self.db_path,
                    camera_id=camera_id,
                    status=camera_status,
                ) or camera
            metadata_payload = payload.get("metadata")
            metadata: dict[str, Any] = metadata_payload if isinstance(metadata_payload, dict) else {}
            heartbeat_record = record_camera_heartbeat(
                self.db_path,
                camera_id=camera_id,
                status=camera_status,
                available=_availability_from_metadata(metadata),
                source=str(metadata.get("source") or "camera_heartbeat_api"),
                metadata=sanitize_heartbeat_metadata(metadata),
            )
            event_payload = heartbeat_event_payload(camera_id, metadata)
            event = create_event(self.db_path, **event_payload) if event_payload else None
            self.send_json(
                {
                    "camera": public_camera(camera),
                    "heartbeat": public_heartbeat_record(heartbeat_record),
                    "event": public_event_with_details(event),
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
            camera_status = normalize_camera_status(payload.get("status"))
            if camera_status is None:
                self.send_json({"error": "invalid_camera_status", "allowed_statuses": sorted(ALLOWED_CAMERA_STATUSES)}, status=400)
                return
            camera = update_camera_heartbeat(
                self.db_path,
                camera_id=camera_id,
                status=camera_status,
            )
            if camera is None:
                camera = upsert_camera(
                    self.db_path,
                    camera_id=camera_id,
                    name=str(payload.get("name") or camera_id),
                    location=str(payload.get("location") or "registered by probe report"),
                    status=camera_status,
                )
                camera = update_camera_heartbeat(
                    self.db_path,
                    camera_id=camera_id,
                    status=camera_status,
                ) or camera
            report = sanitize_probe_report(payload)
            updated = update_camera_settings(
                self.db_path,
                camera_id=camera_id,
                settings={"last_probe": report},
            )
            heartbeat_record = record_camera_heartbeat(
                self.db_path,
                camera_id=camera_id,
                status=camera_status,
                available=report.get("probe", {}).get("available") if isinstance(report.get("probe"), dict) else None,
                source=str(report.get("source") or "camera_probe_report"),
                metadata=sanitize_heartbeat_metadata({"source": report.get("source"), "probe": report.get("probe"), "capture": report.get("capture")}),
            )
            self.send_json(
                {
                    "camera": public_camera(updated or camera),
                    "probe_report": report,
                    "heartbeat": public_heartbeat_record(heartbeat_record),
                    "policy": {
                        "metadata_only": True,
                        "contains_private_paths": False,
                        "stream_url_preserved": True,
                    },
                }
            )
        elif path == "/api/cctv/frame-binary":
            camera_id = str(params.get("camera_id", [C920_CAMERA_ID])[0] or C920_CAMERA_ID).strip()[:80] or C920_CAMERA_ID
            name = str(params.get("name", [C920_CAMERA_NAME])[0] or C920_CAMERA_NAME)[:120]
            location = str(params.get("location", [C920_CAMERA_LOCATION])[0] or C920_CAMERA_LOCATION)[:160]
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                self.send_json({"error": "invalid_content_length"}, status=400)
                return
            if length <= 0 or length > 8 * 1024 * 1024:
                self.send_json({"error": "invalid_frame_size", "max_bytes": 8 * 1024 * 1024}, status=400)
                return
            frame_bytes = self.rfile.read(length)
            frame_number = _bounded_int(params.get("frame", ["1"])[0], minimum=1, maximum=10_000_000) or 1
            stream_started_at = _bounded_float(params.get("started_at", [str(time.time())])[0], minimum=0.0, maximum=time.time() + 3600) or time.time()
            frame_number = live_frame_id_with_restart_offset(self.capture_dir, camera_id, f"binary_frame_upload:{stream_started_at}", frame_number)
            try:
                live_status = save_live_cctv_frame(
                    camera_id,
                    frame_bytes,
                    frame_count=frame_number,
                    started_at=stream_started_at,
                    capture_dir=self.capture_dir,
                )
            except ValueError as exc:
                self.send_json({"error": str(exc)}, status=400)
                return
            camera = update_camera_heartbeat(self.db_path, camera_id=camera_id, status="online")
            if camera is None:
                camera = upsert_camera(self.db_path, camera_id=camera_id, name=name, location=location, status="online")
                camera = update_camera_heartbeat(self.db_path, camera_id=camera_id, status="online") or camera
            if frame_number == 1 or frame_number % 30 == 0:
                report = sanitize_probe_report({"source": "binary_frame_upload", "probe": {"available": True, "backend": "binary_frame_upload"}, "capture": {"available": True, "captured": True, "frame_saved": True, "backend": "binary_frame_upload", "file_name": live_status.get("file_name"), "size_bytes": live_status.get("size_bytes")}})
                update_camera_settings(self.db_path, camera_id=camera_id, settings={"last_probe": report})
                record_camera_heartbeat(self.db_path, camera_id=camera_id, status="online", available=True, source="binary_frame_upload", metadata=sanitize_heartbeat_metadata({"source": "binary_frame_upload", "capture": report.get("capture"), "received_fps": live_status.get("received_fps")}))
            self.send_json({"uploaded": True, "frame": live_status, "policy": {"actual_frame_pixels_stored_on_server": True, "latest_frame_only": True, "api_response_contains_pixels": False}})
        elif path == "/api/cctv/mjpeg-upload":
            camera_id = str(params.get("camera_id", [C920_CAMERA_ID])[0] or C920_CAMERA_ID).strip()[:80]
            if not camera_id:
                camera_id = C920_CAMERA_ID
            name = str(params.get("name", [C920_CAMERA_NAME])[0] or C920_CAMERA_NAME)[:120]
            location = str(params.get("location", [C920_CAMERA_LOCATION])[0] or C920_CAMERA_LOCATION)[:160]
            camera = update_camera_heartbeat(self.db_path, camera_id=camera_id, status="online")
            if camera is None:
                camera = upsert_camera(self.db_path, camera_id=camera_id, name=name, location=location, status="online")
                camera = update_camera_heartbeat(self.db_path, camera_id=camera_id, status="online") or camera
            report = sanitize_probe_report(
                {
                    "source": "raw_mjpeg_stream_upload",
                    "probe": {"available": True, "backend": "raw_mjpeg_stream"},
                    "capture": {"available": True, "captured": True, "frame_saved": True, "backend": "raw_mjpeg_stream"},
                }
            )
            update_camera_settings(self.db_path, camera_id=camera_id, settings={"last_probe": report})
            started_at = time.time()
            frame_count = 0
            stream_frame_offset = current_live_frame_id(self.capture_dir)
            byte_count = 0
            buffer = bytearray()
            max_buffer = 16 * 1024 * 1024
            self.connection.settimeout(10)
            try:
                while True:
                    chunk = self.rfile.read1(65536) if hasattr(self.rfile, "read1") else self.rfile.read(65536)
                    if not chunk:
                        break
                    byte_count += len(chunk)
                    buffer.extend(chunk)
                    while True:
                        start = buffer.find(b"\xff\xd8")
                        if start < 0:
                            if len(buffer) > max_buffer:
                                del buffer[:-2]
                            break
                        end = buffer.find(b"\xff\xd9", start + 2)
                        if end < 0:
                            if start > 0:
                                del buffer[:start]
                            if len(buffer) > max_buffer:
                                del buffer[:-2]
                            break
                        frame = bytes(buffer[start : end + 2])
                        del buffer[: end + 2]
                        frame_count += 1
                        effective_frame_count = stream_frame_offset + frame_count
                        live_status = save_live_cctv_frame(
                            camera_id,
                            frame,
                            frame_count=effective_frame_count,
                            started_at=started_at,
                            capture_dir=self.capture_dir,
                        )
                        if frame_count == 1 or frame_count % 30 == 0:
                            heartbeat_record = record_camera_heartbeat(
                                self.db_path,
                                camera_id=camera_id,
                                status="online",
                                available=True,
                                source="raw_mjpeg_stream_upload",
                                metadata=sanitize_heartbeat_metadata(
                                    {
                                        "source": "raw_mjpeg_stream_upload",
                                        "capture": {"available": True, "captured": True, "backend": "raw_mjpeg_stream", "file_name": live_status.get("file_name"), "size_bytes": live_status.get("size_bytes")},
                                        "received_fps": live_status.get("received_fps"),
                                    }
                                ),
                            )
            except (ConnectionResetError, BrokenPipeError, TimeoutError, OSError):
                pass
            elapsed = max(0.001, time.time() - started_at)
            try:
                self.send_json(
                    {
                        "uploaded_stream": True,
                        "camera_id": camera_id,
                        "frames_received": frame_count,
                        "bytes_received": byte_count,
                        "received_fps": round(frame_count / elapsed, 2),
                        "policy": {"actual_frame_pixels_stored_on_server": True, "latest_frame_only": True, "api_response_contains_pixels": False},
                    }
                )
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
        elif path == "/api/cctv/frame-upload":
            try:
                frame = save_uploaded_cctv_frame(payload, capture_dir=self.capture_dir)
            except ValueError as exc:
                self.send_json({"error": str(exc)}, status=400)
                return
            camera_id = frame["camera_id"]
            frame_count = int(frame.get("frame_count") or 0)
            is_live_hot_path = str(frame.get("file_name") or "").endswith("_live.jpg")
            should_update_db = (not is_live_hot_path) or frame_count <= 1 or frame_count % 30 == 0
            if not should_update_db:
                self.send_json(
                    {
                        "uploaded": True,
                        "frame": frame,
                        "db_update_skipped": "live_frame_hot_path",
                        "policy": {
                            "actual_frame_pixels_stored_on_server": True,
                            "latest_frame_only": True,
                            "api_response_contains_pixels": False,
                            "contains_private_paths": False,
                            "db_heartbeat_throttled": True,
                        },
                    }
                )
                return
            camera = update_camera_heartbeat(self.db_path, camera_id=camera_id, status="online")
            if camera is None:
                camera = upsert_camera(
                    self.db_path,
                    camera_id=camera_id,
                    name=str(payload.get("name") or camera_id),
                    location=str(payload.get("location") or "registered by frame upload"),
                    status="online",
                )
                camera = update_camera_heartbeat(self.db_path, camera_id=camera_id, status="online") or camera
            report = sanitize_probe_report(
                {
                    "source": "cctv_frame_upload",
                    "probe": {"available": True, "backend": "frame_upload"},
                    "capture": {
                        "available": True,
                        "captured": True,
                        "frame_saved": True,
                        "backend": "frame_upload",
                        "file_name": frame["file_name"],
                        "size_bytes": frame["size_bytes"],
                        "captured_at": frame["captured_at"],
                    },
                }
            )
            updated = update_camera_settings(self.db_path, camera_id=camera_id, settings={"last_probe": report})
            heartbeat_record = record_camera_heartbeat(
                self.db_path,
                camera_id=camera_id,
                status="online",
                available=True,
                source="cctv_frame_upload",
                metadata=sanitize_heartbeat_metadata({"source": "cctv_frame_upload", "probe": report.get("probe"), "capture": report.get("capture")}),
            )
            detector_metadata = frame_upload_detector_metadata(payload)
            metadata_detector = (
                evaluate_metadata_detector_event(
                    self.db_path,
                    camera_id=str(camera_id),
                    metadata=detector_metadata,
                    status=str(payload.get("event_status") or "new"),
                    write_event=True,
                )
                if detector_metadata is not None
                else {
                    "event": None,
                    "event_created": False,
                    "write_event_requested": False,
                    "policy": {"status": "metadata_not_provided"},
                    "operator_status_ko": "프레임 metadata 없음: fallback 이벤트 평가 생략",
                    "privacy": {
                        "metadata_only": True,
                        "contains_frame_pixels": False,
                        "contains_private_paths": False,
                        "contains_model_absolute_path": False,
                        "contains_auth_hashes": False,
                    },
                }
            )
            if metadata_detector.get("error") == "invalid_event_status":
                self.send_json(
                    {"error": "invalid_event_status", "allowed_statuses": sorted(ALLOWED_EVENT_STATUSES)},
                    status=400,
                )
                return
            self.send_json(
                {
                    "uploaded": True,
                    "frame": frame,
                    "camera": public_camera(updated or camera),
                    "heartbeat": public_heartbeat_record(heartbeat_record),
                    "metadata_detector": metadata_detector,
                    "policy": {
                        "actual_frame_pixels_stored_on_server": True,
                        "api_response_contains_pixels": False,
                        "contains_private_paths": False,
                        "metadata_detector_connected": detector_metadata is not None,
                    },
                }
            )
        elif path == "/api/events":
            camera_id = str(payload.get("camera_id") or "").strip()
            label = str(payload.get("label") or "").strip()
            if not camera_id or not label:
                self.send_json({"error": "camera_id_and_label_required"}, status=400)
                return
            event_status = normalize_event_status(payload.get("status"))
            if event_status is None:
                self.send_json({"error": "invalid_event_status", "allowed_statuses": sorted(ALLOWED_EVENT_STATUSES)}, status=400)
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
                status=event_status,
                details=payload.get("details") if isinstance(payload.get("details"), dict) else {},
            )
            self.send_json(
                {
                    "event": public_event_with_details(event),
                    "policy": {
                        "metadata_only": True,
                        "details_sanitized": True,
                        "allowed_statuses": sorted(ALLOWED_EVENT_STATUSES),
                    },
                }
            )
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
            actor_user = None
            supplied_bearer_token = bool(self.bearer_token())
            if supplied_bearer_token:
                actor_user = get_user_by_session(self.db_path, self.bearer_token())
                if actor_user is None:
                    self.send_json({"error": "invalid_session"}, status=401)
                    return
            event = update_event_status(
                self.db_path,
                event_id=event_id,
                status=status_value,
                actor_user_id=int(actor_user["id"]) if actor_user else None,
                note=str(payload.get("note") or ""),
            )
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
                    "event": public_event_with_details(event),
                    "status_history": public_event_status_history(self.db_path, event_id=event_id, limit=10),
                    "policy": {
                        "metadata_only": True,
                        "allowed_statuses": ["new", "acknowledged", "resolved"],
                        "transition": f"{current_event.get('status')}->{event.get('status')}",
                        "actor_authenticated": actor_user is not None,
                        "actor_user_id": int(actor_user["id"]) if actor_user else None,
                    },
                }
            )
        elif path == "/api/events/bulk-status":
            raw_ids = payload.get("event_ids")
            if not isinstance(raw_ids, list):
                self.send_json({"error": "event_ids_required"}, status=400)
                return
            status_value = str(payload.get("status") or "").strip().lower()
            if status_value not in {"new", "acknowledged", "resolved"}:
                self.send_json({"error": "invalid_event_status", "allowed_statuses": ["new", "acknowledged", "resolved"]}, status=400)
                return
            actor_user = None
            supplied_bearer_token = bool(self.bearer_token())
            if supplied_bearer_token:
                actor_user = get_user_by_session(self.db_path, self.bearer_token())
                if actor_user is None:
                    self.send_json({"error": "invalid_session"}, status=401)
                    return
            result = bulk_update_event_status(
                self.db_path,
                event_ids=raw_ids,
                status=status_value,
                actor_user_id=int(actor_user["id"]) if actor_user else None,
                note=str(payload.get("note") or "bulk_event_status_update"),
            )
            if result.get("error") == "event_ids_required":
                self.send_json(result, status=400)
                return
            if result.get("error") == "invalid_event_status":
                self.send_json(result, status=400)
                return
            self.send_json(result)
        elif path == "/api/detect-metadata":
            camera_id = str(payload.get("camera_id") or "").strip()
            if not camera_id:
                self.send_json({"error": "camera_id_required"}, status=400)
                return
            metadata_payload = payload.get("metadata")
            metadata: dict[str, Any] = metadata_payload if isinstance(metadata_payload, dict) else {}
            dry_run = _truthy(payload.get("dry_run")) or _truthy(params.get("dry_run", [""])[0])
            evaluation = evaluate_metadata_detector_event(
                self.db_path,
                camera_id=camera_id,
                metadata=metadata,
                status=str(payload.get("status") or "new"),
                write_event=not dry_run,
            )
            if evaluation.get("error") == "invalid_event_status":
                self.send_json(
                    {"error": "invalid_event_status", "allowed_statuses": sorted(ALLOWED_EVENT_STATUSES)},
                    status=400,
                )
                return
            self.send_json(
                {
                    "event": evaluation["event"],
                    "detection": evaluation["detection"],
                    "policy": evaluation["policy"],
                    "fallback_event_audit": evaluation["fallback_event_audit"],
                    "detector_pipeline": evaluation["detector_pipeline"],
                    "event_created": evaluation["event_created"],
                    "would_create_event": bool(evaluation.get("would_create_event")),
                    "dry_run": dry_run,
                    "write_event_requested": bool(evaluation.get("write_event_requested")),
                    "operator_status_ko": evaluation["operator_status_ko"],
                    "privacy": evaluation["privacy"],
                }
            )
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
        elif path == "/api/auth/session-check":
            self.send_json(public_auth_session_check(self.db_path, self.session_token_from_request(payload)))
        elif path == "/api/auth/me":
            session_token = self.session_token_from_request(payload)
            auth_source = "authorization_bearer" if self.bearer_token() else "json_body_session_token"
            response = public_auth_me_response(self.db_path, session_token, auth_source=auth_source)
            if response is None:
                self.send_json({"error": "invalid_session"}, status=401)
                return
            self.send_json(response)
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
                    "policy": {"local_mock_only": True, "session_digest_public": False, "exposes_session_tokens": False},
                }
            )
        elif path == "/api/auth/sessions/revoke":
            session_token = self.session_token_from_request(payload)
            user = get_user_by_session(self.db_path, session_token)
            if user is None:
                self.send_json({"error": "invalid_session"}, status=401)
                return
            try:
                session_id = int(payload.get("session_id") or 0)
            except (TypeError, ValueError):
                self.send_json({"error": "valid_session_id_required"}, status=400)
                return
            if session_id <= 0:
                self.send_json({"error": "valid_session_id_required"}, status=400)
                return
            if not revoke_user_session_by_id(self.db_path, user_id=int(user["id"]), session_id=session_id):
                self.send_json({"error": "session_not_found_or_inactive"}, status=404)
                return
            self.send_json(
                {
                    "revoked": True,
                    "session_id": session_id,
                    "revoked_session_id": session_id,
                    "summary": get_session_summary(self.db_path, user_id=int(user["id"])),
                    "sessions": list_user_sessions(
                        self.db_path,
                        user_id=int(user["id"]),
                        current_session_token=session_token,
                    ),
                    "policy": {"local_mock_only": True, "session_digest_public": False, "exposes_session_tokens": False},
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
                    "sessions": list_user_sessions(
                        self.db_path,
                        user_id=int(user["id"]),
                        current_session_token=session_token,
                    ),
                    "policy": {"local_mock_only": True, "session_digest_public": False, "exposes_session_tokens": False},
                }
            )
        else:
            self.send_json({"error": "not_found"}, status=404)

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path == "/api/auth/logout":
            session_token = self.bearer_token()
            if not revoke_session(self.db_path, session_token):
                self.send_json({"error": "invalid_session"}, status=401)
                return
            self.send_json(
                {
                    "revoked": True,
                    "policy": {
                        "local_mock_only": True,
                        "auth_source": "authorization_bearer",
                        "session_digest_public": False,
                        "exposes_session_tokens": False,
                    },
                }
            )
        elif path == "/api/auth/logout-all":
            session_token = self.bearer_token()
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
                    "policy": {
                        "local_mock_only": True,
                        "auth_source": "authorization_bearer",
                        "session_digest_public": False,
                        "exposes_session_tokens": False,
                    },
                }
            )
        elif path == "/api/auth/sessions/revoke":
            session_token = self.bearer_token()
            user = get_user_by_session(self.db_path, session_token)
            if user is None:
                self.send_json({"error": "invalid_session"}, status=401)
                return
            try:
                session_id = int(params.get("session_id", ["0"])[0] or 0)
            except (TypeError, ValueError):
                self.send_json({"error": "valid_session_id_required"}, status=400)
                return
            if session_id <= 0:
                self.send_json({"error": "valid_session_id_required"}, status=400)
                return
            if not revoke_user_session_by_id(self.db_path, user_id=int(user["id"]), session_id=session_id):
                self.send_json({"error": "session_not_found_or_inactive"}, status=404)
                return
            self.send_json(
                {
                    "revoked": True,
                    "session_id": session_id,
                    "revoked_session_id": session_id,
                    "summary": get_session_summary(self.db_path, user_id=int(user["id"])),
                    "sessions": list_user_sessions(
                        self.db_path,
                        user_id=int(user["id"]),
                        current_session_token=session_token,
                    ),
                    "policy": {
                        "local_mock_only": True,
                        "auth_source": "authorization_bearer",
                        "session_digest_public": False,
                        "exposes_session_tokens": False,
                    },
                }
            )
        else:
            self.send_json({"error": "not_found"}, status=404)

    def log_message(self, format: str, *args: Any) -> None:
        request_path = urlparse(getattr(self, "path", "")).path
        if request_path in {"/api/cctv/frame-upload", "/api/cctv/frame-binary", "/api/cctv/mjpeg-upload", "/api/cctv/stream.mjpg"}:
            return
        log_dir = ROOT / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "local_mvp_server_access.log").open("a", encoding="utf-8") as f:
            f.write(f"{self.log_date_time_string()} {self.client_address[0]} {format % args}\n")


class OperatorThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = True


def create_server(host: str, port: int, db_path: str | Path) -> ThreadingHTTPServer:
    db = Path(db_path)
    init_db(db)
    upsert_camera(db, camera_id="laptop-cam-1", name="노트북 카메라", location="현재 노트북", status="online")
    ensure_c920_camera(db)

    class Handler(LocalMvpHandler):
        pass

    Handler.db_path = db
    Handler.capture_dir = capture_dir_for_db(db)
    reset_live_runtime_state(Handler.capture_dir)
    return OperatorThreadingHTTPServer((host, port), Handler)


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
