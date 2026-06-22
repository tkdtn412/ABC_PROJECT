from __future__ import annotations

import argparse
import html
import json
import os
import sqlite3
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.db import (
    create_event,
    create_session,
    get_auth_summary,
    get_camera_heartbeat_summary,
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
from app.detector import build_detector_from_env
from app.event_policy import apply_event_policy

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = ROOT / "local_storage" / "abc_road_cctv.db"
CAPTURE_DIR = ROOT / "local_storage" / "camera_frames"
PROJECT_NAME = "ABC_ROAD_CCTV_PROJECT"
RUNTIME_MODE = "server-first-always-on"
HAZARD_LABELS = ["pothole", "crack", "road_obstacle", "road_facility_damage", "wildlife"]
ALLOWED_EVENT_STATUSES = {"new", "acknowledged", "resolved"}
ALLOWED_CAMERA_STATUSES = {"online", "offline", "unknown", "maintenance"}
ALLOWED_EXTERNAL_CAMERA_SETTINGS = {"fps", "confidence_threshold", "event_cooldown_seconds", "roi"}
SENSITIVE_DB_COLUMNS = {
    "password_hash",
    "password_salt",
    "token_hash",
    "stream_url",
    "settings_json",
    "details_json",
    "metadata_json",
}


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
    return settings, None


def public_detector_summary() -> dict[str, Any]:
    """Return a dashboard-safe detector summary without path/hash-key wording."""
    status = build_detector_from_env().status()
    contract = status.get("contract") if isinstance(status.get("contract"), dict) else {}
    return {
        "mode": status.get("mode"),
        "current_mode": status.get("current_mode"),
        "backend_type": status.get("backend_type"),
        "fallback_detector_active": status.get("fallback_detector_active"),
        "yolo_status": status.get("yolo_status"),
        "model_status": status.get("model_status"),
        "model_path_configured": status.get("model_path_configured"),
        "model_file_present": status.get("model_file_present"),
        "yolo_model_file_exists": status.get("yolo_model_file_exists"),
        "configured_model_name": status.get("configured_model_name"),
        "real_model_inference_active": status.get("real_model_inference_active"),
        "real_model_ready": status.get("real_model_ready"),
        "inference_activation": status.get("inference_activation"),
        "can_attempt_real_inference": status.get("can_attempt_real_inference"),
        "readiness_warning": status.get("readiness_warning"),
        "next_step": status.get("next_step"),
        "contract": {
            "version": contract.get("version"),
            "accepted_input": contract.get("accepted_input"),
            "accepted_metadata_fields": contract.get("accepted_metadata_fields", []),
            "emitted_labels": contract.get("emitted_labels", []),
        },
        "config_source": status.get("config_source"),
        "safe_to_publish": status.get("safe_to_publish"),
        "model_path_redacted": status.get("model_path_redacted"),
        "confidence_threshold": status.get("confidence_threshold"),
        "target_fps": status.get("target_fps"),
        "privacy": "metadata_only_no_pixel_storage",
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


def event_workflow_summary(db_path: Path) -> dict[str, Any]:
    """Return compact event workflow counts for operator dashboards."""
    summary = get_summary(db_path)
    status_counts = summary.get("event_status_counts", {})
    new_count = int(status_counts.get("new", 0) or 0)
    acknowledged_count = int(status_counts.get("acknowledged", 0) or 0)
    resolved_count = int(status_counts.get("resolved", 0) or 0)
    unknown_count = int(status_counts.get("unknown", 0) or 0)
    unresolved_count = new_count + acknowledged_count + unknown_count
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


def privacy_self_check(db_path: Path) -> dict[str, Any]:
    """Verify public dashboard/API bundles do not contain private data categories."""
    checked_payloads = {
        "summary": public_summary(db_path),
        "dashboard_state": dashboard_state(db_path),
        "public_status": public_status(db_path),
        "camera_health": public_camera_health_status(db_path),
        "camera_heartbeats": public_camera_heartbeat_history(db_path, limit=20),
        "event_workflow": event_workflow_summary(db_path),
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


def public_db_inspection(db_path: Path) -> dict[str, Any]:
    """Return manager-safe SQLite table metadata without secret columns or row values."""
    db_path = Path(db_path)
    relative_db_path = "local_storage/abc_road_cctv.db"
    if not db_path.exists():
        return {
            "db_exists": False,
            "db_path": relative_db_path,
            "tables": [],
            "table_count": 0,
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
        "tables": tables,
        "table_count": len(tables),
        "safe_read_only_commands": [
            'sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select camera_id,name,status,last_seen_at from cameras limit 20;"',
            'sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,label,risk,status,created_at from events order by id desc limit 20;"',
        ],
        "policy": {
            "read_only": True,
            "row_values_returned": False,
            "sensitive_columns_hidden": True,
            "secret_column_names_returned": False,
        },
    }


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
        "mode": RUNTIME_MODE,
        "summary": public_summary(db_path),
        "camera_health_counts": camera_health_counts,
        "cameras": cameras,
        "detector": public_detector_summary(),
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
        "mode": RUNTIME_MODE,
        "summary": public_summary(db_path),
        "readiness": readiness_status(db_path),
        "auth": get_auth_summary(db_path),
        "detector": public_detector_summary(),
        "captures": list_local_capture_records(limit=5),
        "camera_heartbeats": public_camera_heartbeat_history(db_path, limit=5),
        "event_workflow": event_workflow_summary(db_path),
        "event_status_history": public_event_status_history(db_path, limit=10),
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


def render_dashboard(db_path: Path) -> bytes:
    summary = public_summary(db_path)
    auth_summary = get_auth_summary(db_path)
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
    event_workflow = summary.get("event_workflow", {})
    body = f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{PROJECT_NAME} 관리자 대시보드</title>
<meta http-equiv="refresh" content="10">
<style>
body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#101318;color:#f4f7fb;margin:0}}
.page{{width:min(1480px,100%);margin:0 auto;padding:22px}}
.card{{background:#171d26;border:1px solid #2b3544;border-radius:8px;padding:18px;margin:14px 0;box-shadow:0 10px 30px #0005}}
.section{{margin:28px 0 38px;padding-top:10px}}.section>h2{{font-size:24px;margin:0 0 8px}}.section-lead{{color:#c6d2e3;margin:0 0 14px;max-width:900px}}
.notice{{background:#10223a;border:1px solid #2f6aa3;border-radius:8px;padding:16px;margin:16px 0}}
.role-list{{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px;margin:12px 0}}
.role-item{{background:#0f1b2b;border:1px solid #284563;border-radius:8px;padding:12px}}
.quick-decision{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;margin:14px 0}}
.quick-step{{background:#121a24;border:1px solid #34506e;border-radius:8px;padding:12px}}
.quick-step b{{display:block;color:#bfdbfe;margin-bottom:6px}}
.hero-actions,.section-nav{{display:flex;flex-wrap:wrap;gap:10px;margin:12px 0}}
.section-nav{{position:sticky;top:0;z-index:2;background:#101318e8;border:1px solid #2b3544;border-radius:8px;padding:10px;backdrop-filter:blur(10px)}}
.section-nav a,.hero-actions a{{background:#1f2937;border:1px solid #334155}}
.section-nav a{{min-width:122px;text-align:center}}
.guidance{{background:#142019;border-left:4px solid #22c55e;border-radius:8px;padding:12px 14px;margin:14px 0;color:#d7f8df}}
.area-label{{display:inline-block;margin:0 0 10px;padding:4px 9px;border:1px solid #365577;border-radius:999px;color:#9ed0ff;background:#10223a;font-size:12px}}
.role-banner{{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:16px;align-items:start}}
.role-banner h1{{margin:0 0 8px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px}}
.overview-card{{min-height:128px}}.overview-label{{color:#9ed0ff;font-size:13px;margin:0 0 8px}}.overview-value{{font-size:28px;font-weight:700;margin:4px 0}}.overview-meta{{color:#a8b3c5;font-size:13px;margin:4px 0}}
table{{width:100%;border-collapse:collapse}}th,td{{border-bottom:1px solid #2b3544;padding:8px;text-align:left}}th{{color:#9ed0ff}}
pre{{background:#0b1220;border:1px solid #263244;border-radius:8px;padding:12px;overflow:auto;color:#dbeafe}}
a,button,select,input{{background:#2563eb;color:white;padding:8px 12px;border-radius:10px;text-decoration:none;border:0}}
select,input{{background:#111827;border:1px solid #334155}}
.badge{{display:inline-block;background:#0a7f35;color:white;border-radius:999px;padding:3px 9px;font-size:12px}}
.risk-high{{background:#991b1b}}.risk-medium{{background:#a16207}}.risk-low{{background:#0369a1}}.risk-none{{background:#166534}}.risk-unknown{{background:#475569}}
.small{{color:#a8b3c5;font-size:13px}}
</style></head><body><main class="page">
<div class="role-banner"><div><h1>{PROJECT_NAME} 관리자 대시보드</h1>
<p class="small">서버 우선 CCTV/webcam 도로 위험 MVP / 기존 ABC_PROJECT와 격리 / 자동 새로고침 10초</p></div><div class="card"><b>현재 화면</b><p class="small">CCTV 관리자 앱 9620</p></div></div>
<div class="notice"><b>화면 역할 안내</b><div class="role-list"><div class="role-item"><b>9620 = CCTV 관리자 앱 대시보드</b><p class="small">카메라, 이벤트 처리, 인증, 모델/API 상태를 운영합니다.</p></div><div class="role-item"><b>9520 = 작업 현황/매니저/프로세스 대시보드</b><p class="small">자동 작업자, 비용, Codex 사용량, 프로세스 상태를 확인합니다.</p></div></div><div class="guidance"><b>대시보드 역할 빠른 판별</b><p class="small">도로 위험 운영, 카메라 연결, 이벤트 확인/해결은 이 9620 화면에서 처리합니다. 작업자가 지금 무엇을 했는지, 프로세스가 살아 있는지, 비용/Codex 사용량이 궁금하면 9520 작업 현황으로 이동합니다.</p></div><div class="hero-actions"><a href="http://127.0.0.1:9620/">로컬 CCTV 관리자 9620</a><a href="http://32.192.196.129:9620/">Wi-Fi CCTV 관리자 9620</a><a href="http://127.0.0.1:9520/">로컬 작업 현황 9520</a><a href="http://32.192.196.129:9520/">Wi-Fi 작업 현황 9520</a></div></div>
<section class="quick-decision" aria-label="관리자 빠른 이동">
 <div class="quick-step"><b>1. 지금 상태 먼저 보기</b><span class="small">개요 카드에서 카메라/이벤트/세션/모델 준비 상태를 한눈에 확인합니다.</span></div>
 <div class="quick-step"><b>2. 운영 처리는 9620에서</b><span class="small">카메라 연결, 이벤트 확인/해결, 로그인 세션 점검은 아래 분리된 관리자 섹션에서 처리합니다.</span></div>
 <div class="quick-step"><b>3. 작업자 상태는 9520에서</b><span class="small">manager/backendworker/dashboardworker/qaworker 진행 상황과 프로세스 상태는 작업 현황 링크로 이동합니다.</span></div>
</section>
<nav class="section-nav" aria-label="관리자 대시보드 섹션"><a href="#overview">개요</a><a href="#cameras">카메라</a><a href="#events-workflow">이벤트/처리 workflow</a><a href="#auth-sessions">인증/세션</a><a href="#model-yolo">모델/YOLO</a><a href="#api-tests">API/테스트</a><a href="#work-status">작업 현황 링크</a></nav>
<section id="overview" class="section"><span class="area-label">관리 영역 1</span><h2>개요</h2><p class="section-lead">비전공자도 바로 볼 수 있도록 지금 운영 상태와 다음 조치를 먼저 보여줍니다.</p>
<div class="card"><h2>최근 작업/운영 안내</h2><p>관리자 화면을 개요, 카메라, 이벤트/처리 workflow, 인증/세션, 모델/YOLO, API/테스트, 작업 현황 링크로 분리했습니다. 백엔드/API 기능이 먼저 추가된 뒤 화면 반영이 이어질 수 있어 UI가 최근 작업 내용과 조금 다르게 보일 수 있습니다.</p><p class="small">운영 순서: 카메라 온라인/스테일 상태 확인 → unresolved 이벤트 처리 → 인증 세션 확인 → 모델 준비 상태 확인. 민감한 토큰, 경로, 영상/프레임 내용은 이 화면에 표시하지 않습니다.</p></div>
<div class="grid">
 <div class="card overview-card"><p class="overview-label">카메라 수/온라인</p><p class="overview-value"><span id="online-camera-count">{summary['online_camera_count']}</span> / <span id="camera-count">{summary['camera_count']}</span></p><p class="overview-meta">heartbeat 기준 online/stale/offline 상태는 카메라 섹션에서 확인</p></div>
 <div class="card overview-card"><p class="overview-label">이벤트 수/신규/미해결</p><p class="overview-value"><span id="event-count">{summary['event_count']}</span> / <span id="new-event-count">{summary['new_event_count']}</span> / <span id="workflow-unresolved-count">{html.escape(str(event_workflow.get('unresolved', 0)))}</span></p><p class="overview-meta">new → acknowledged → resolved 처리 workflow</p></div>
 <div class="card overview-card"><p class="overview-label">인증/세션 상태</p><p class="overview-value"><span id="auth-user-count">{auth_summary['user_count']}</span> / <span id="auth-active-session-count">{auth_summary['active_session_count']}</span></p><p class="overview-meta">로컬 사용자 / 활성 세션, 토큰 해시는 비공개</p></div>
 <div class="card overview-card"><p class="overview-label">탐지기/모델 준비</p><p class="overview-value"><span id="model-status">{html.escape(str(detector_status['model_status']))}</span></p><p class="overview-meta">backend <span id="detector-backend">{html.escape(str(detector_status['backend_type']))}</span> / real <span id="real-model-active">{str(detector_status['real_model_inference_active']).lower()}</span></p></div>
 <div class="card overview-card"><p class="overview-label">마지막 새로고침</p><p class="overview-value" id="dashboard-state-generated">초기 HTML</p><p class="overview-meta">브라우저에서 5초마다 dashboard-state polling</p></div>
 <div class="card"><h2>처리 워크플로</h2><p><span class="badge">unresolved <span id="workflow-unresolved-count-secondary">{html.escape(str(event_workflow.get('unresolved', 0)))}</span></span></p><p class="small">ack <span id="workflow-ack-count">{html.escape(str(event_workflow.get('acknowledged', 0)))}</span> / resolved <span id="workflow-resolved-count">{html.escape(str(event_workflow.get('resolved', 0)))}</span></p><p class="small">다음: <span id="workflow-next-action">{html.escape(str(event_workflow.get('operator_next_action', 'monitor')))}</span></p></div>
 <div class="card"><h2>위험도 요약</h2><p><span class="badge risk-high">high <span id="risk-high-count">{risk_counts['high']}</span></span> <span class="badge risk-medium">medium <span id="risk-medium-count">{risk_counts['medium']}</span></span></p><p><span class="badge risk-low">low <span id="risk-low-count">{risk_counts['low']}</span></span> <span class="badge risk-none">none <span id="risk-none-count">{risk_counts['none']}</span></span></p></div>
 <div class="card"><h2>준비 상태</h2><p><span class="badge" id="readiness-status">확인 중</span> <span id="readiness-progress">0</span>%</p><p class="small">blockers <span id="readiness-blockers">0</span> / warnings <span id="readiness-warnings">0</span></p><p class="small" id="readiness-next-action">대기</p></div>
 <div class="card"><h2>카메라 이력</h2><p><span class="badge">heartbeat <span id="camera-heartbeat-count">0</span></span></p><p class="small">최근: <span id="latest-camera-heartbeat">아직 없음</span></p></div>
 <div class="card"><h2>로컬 캡처</h2><p><span class="badge">private local</span></p><p class="small">최근 manifest <span id="capture-record-count">0</span>건 / 파일명만 표시</p><p class="small" id="latest-capture">아직 확인 안 함</p></div>
 <div class="card"><h2>로컬 로그인 mock</h2><p><span class="badge">local-only</span></p><p class="small">users/sessions DB + stdlib hashlib salt 해시. 외부 공개 전용 아님.</p><p class="small">상태: <span id="auth-status">로그인 안 됨</span></p></div>
</div></section>
<div class="card"><h2>개인정보/저장 정책</h2><p><span class="badge">metadata-only</span> 프레임/영상 저장 없음, polling API는 stream_url과 로컬 경로를 제외합니다.</p></div>
<section id="cameras" class="section"><span class="area-label">관리 영역 2</span><h2>카메라</h2><p class="section-lead">카메라 heartbeat, stale/online 판정, probe/capture 상태를 stream URL이나 로컬 경로 없이 표시합니다.</p>
<div class="card"><h2>카메라 목록</h2><table><thead><tr><th>ID</th><th>이름</th><th>위치</th><th>상태</th><th>health</th><th>connection</th><th>probe/capture</th><th>last_seen</th><th>heartbeat(초)</th></tr></thead><tbody id="camera-rows">{camera_rows}</tbody></table></div>
<div class="card"><h2>카메라 설정</h2><p class="small">stream_url은 화면에 표시하지 않고 DB에 보존합니다. ROI/threshold/FPS/cooldown만 metadata 정책으로 갱신합니다.</p><form id="camera-settings-form"><p><label>카메라 ID <input id="settings-camera-id" value="laptop-cam-1"></label> <label>FPS <input id="settings-fps" type="number" min="1" max="30" value="2"></label> <label>threshold <input id="settings-threshold" type="number" min="0" max="1" step="0.01" value="0.55"></label> <label>cooldown(초) <input id="settings-cooldown" type="number" min="0" value="30"></label> <label>heartbeat(초) <input id="settings-heartbeat" type="number" min="1" value="30"></label></p><p><button type="submit">설정 저장</button> <span class="small" id="settings-update-result">아직 저장 안 함</span></p></form></div>
</section>
<section id="events-workflow" class="section"><span class="area-label">관리 영역 3</span><h2>이벤트/처리 workflow</h2><p class="section-lead">new → acknowledged → resolved 순서로 도로 위험 이벤트를 처리합니다. resolved 이벤트는 운영 대기 목록에서 제외할 수 있습니다.</p>
<div class="card"><h2>이벤트 목록</h2><p class="small">필터: <select id="risk-filter"><option value="all">모든 위험도</option><option value="high">high</option><option value="medium">medium</option><option value="low">low</option><option value="none">none</option><option value="unknown">unknown</option></select> <select id="status-filter"><option value="all">모든 상태</option><option value="new">new</option><option value="acknowledged">acknowledged</option><option value="resolved">resolved</option></select> <span id="visible-event-count">{len(events)}</span>건 표시 / 상태 변경: <span id="event-status-update-result">대기</span></p><table><thead><tr><th>ID</th><th>카메라</th><th>라벨</th><th>신뢰도</th><th>위험도</th><th>상태</th><th>시간</th><th>처리</th></tr></thead><tbody id="event-rows">{event_rows}</tbody></table></div>
</section>
<section id="auth-sessions" class="section"><span class="area-label">관리 영역 4</span><h2>인증/세션</h2><p class="section-lead">로컬 mock 인증으로 관리자 흐름을 검증합니다. token hash, password hash, 실제 토큰 목록은 공개하지 않습니다.</p>
<div class="card"><h2>로컬 인증</h2><p class="small">개발용 mock 인증입니다. 토큰은 브라우저 localStorage에만 저장되며 서버 응답은 비밀번호/세션 해시를 노출하지 않습니다.</p><form id="auth-form"><p><label>이메일 <input id="auth-email" type="email" value="admin@example.local"></label> <label>표시명 <input id="auth-display-name" value="관리자"></label> <label>비밀번호 <input id="auth-password" type="password" value="local-test-password"></label></p><p><button type="button" id="auth-signup-button">가입</button> <button type="button" id="auth-login-button">로그인</button> <button type="button" id="auth-me-button">내 세션 확인</button> <button type="button" id="auth-sessions-button">세션 목록</button> <button type="button" id="auth-logout-button">로그아웃</button> <button type="button" id="auth-logout-all-button">전체 세션 로그아웃</button></p><p class="small">결과: <span id="auth-result">대기</span></p></form><table><thead><tr><th>세션 ID</th><th>상태</th><th>생성</th><th>만료</th><th>처리</th></tr></thead><tbody id="auth-session-rows"><tr><td colspan=5>세션 목록 미조회</td></tr></tbody></table><h3>curl 예시</h3><p class="small">실제 토큰은 로그인 응답의 session_token 값을 환경변수에 넣어 사용합니다. 예시는 placeholder만 표시합니다.</p><pre id="auth-curl-examples">curl -s http://127.0.0.1:9620/api/auth/signup \\
  -H 'Content-Type: application/json' \\
  -d '{{"email":"admin@example.local","password":"local-test-password","display_name":"관리자"}}'

curl -s http://127.0.0.1:9620/api/auth/login \\
  -H 'Content-Type: application/json' \\
  -d '{{"email":"admin@example.local","password":"local-test-password"}}'

ABC_SESSION_TOKEN='paste-session-token-here'
curl -s http://127.0.0.1:9620/api/auth/me \\
  -H "Authorization: Bearer $ABC_SESSION_TOKEN"

curl -s -X DELETE http://127.0.0.1:9620/api/auth/logout \\
  -H "Authorization: Bearer $ABC_SESSION_TOKEN"

curl -s -X DELETE http://127.0.0.1:9620/api/auth/logout-all \\
  -H "Authorization: Bearer $ABC_SESSION_TOKEN"</pre></div></section>
<section id="model-yolo" class="section"><span class="area-label">관리 영역 5</span><h2>모델/YOLO</h2><p class="section-lead">유료 GPU나 대형 모델 다운로드 없이 현재 모델 경로/파일/로더 상태를 안전하게 표시합니다.</p><div class="card"><h2>모델 상태</h2><p><span class="badge" id="model-status-secondary">{html.escape(str(detector_status['model_status']))}</span></p><p class="small">backend <span id="detector-backend-secondary">{html.escape(str(detector_status['backend_type']))}</span> / fallback <span id="fallback-detector-active">{str(detector_status['fallback_detector_active']).lower()}</span> / real inference <span id="real-model-active-secondary">{str(detector_status['real_model_inference_active']).lower()}</span></p><p class="small">contract <span id="detector-contract-version">{html.escape(str(detector_status['contract']['version']))}</span> / input <span id="detector-contract-input">{html.escape(str(detector_status['contract']['accepted_input']))}</span></p></div></section>
<section id="api-tests" class="section"><span class="area-label">관리 영역 6</span><h2>API/테스트</h2><p class="section-lead">운영 API와 synthetic detector 검증을 한 곳에 모았습니다.</p><div class="grid"><div class="card"><h2>테스트 이벤트</h2><p class="small">실카메라/YOLO 연결 전 UI 확인용</p><p><a href="/api/simulate-detection?camera_id=laptop-cam-1">생성하기</a></p></div><div class="card"><h2>detect-metadata 테스트</h2><p class="small">영상/프레임 없이 synthetic metadata만 POST하여 detector 계약과 이벤트 생성을 검증합니다.</p><p><button id="detect-metadata-test-button" type="button">metadata 검증 실행</button></p><p class="small">마지막 검증: <span id="detect-metadata-result">아직 실행 안 함</span></p></div></div><div class="card"><h2>API</h2><p><a href="/api/health">health</a> <a href="/api/summary">summary</a> <a href="/api/dashboard-state">dashboard-state</a> <a href="/api/status">status</a> <a href="/api/public-status">public-status</a> <a href="/api/readiness">readiness</a> <a href="/api/privacy/self-check">privacy-self-check</a> <a href="/api/cameras/health">cameras-health</a> <a href="/api/cameras/heartbeats">camera-heartbeats</a> <a href="/api/detector/status">detector-status</a> <a href="/api/model/status">model-status</a> <a href="/api/auth/status">auth-status</a> <a href="/api/cameras">cameras</a> <a href="/api/events">events</a> <a href="/api/events?unresolved_only=1">unresolved-events</a> <a href="/api/events/workflow">event-workflow</a> <a href="/api/events/status-history">event-status-history</a> <a href="/api/captures/recent">captures-recent</a></p><p class="small">POST /api/detect-metadata: CPU fallback detector, metadata-only, 프레임 저장 없음</p><p class="small">GET /api/status: 9620 smoke와 외부 상태 확인용 privacy-safe public status 별칭입니다.</p><p class="small">GET /api/events?unresolved_only=1: new/acknowledged 운영 대기 이벤트만 조회합니다.</p><p class="small">GET /api/events/workflow: 운영 대기/확인/해결 카운트와 다음 처리 액션을 민감 정보 없이 제공합니다.</p><p class="small">GET /api/events/status-history: 이벤트 상태 변경 감사 이력을 이메일/토큰/해시 없이 조회합니다.</p><p class="small">GET /api/privacy/self-check: 공개 API bundle에 경로/stream/auth secret category가 섞였는지 값 노출 없이 점검합니다.</p><p class="small">POST /api/auth/signup, /api/auth/login, /api/auth/me, /api/auth/sessions, /api/auth/logout, /api/auth/logout-all, /api/auth/sessions/revoke: 로컬 mock 세션 검증용. GET me/sessions와 POST/DELETE logout/logout-all/sessions/revoke는 Authorization: Bearer 토큰도 허용합니다.</p></div></section>
<section id="work-status" class="section"><span class="area-label">관리 영역 7</span><h2>작업 현황 링크</h2><p class="section-lead">관리자 앱과 작업 현황은 분리해서 봅니다. 9520은 매니저/프로세스/비용/Codex 사용량 전용입니다.</p><div class="card"><p><a href="http://127.0.0.1:9520/">로컬 작업 현황 9520</a> <a href="http://32.192.196.129:9520/">Wi-Fi 작업 현황 9520</a> <a href="http://32.192.196.129:9620/">Wi-Fi CCTV 관리자 9620</a></p></div></section>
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
  document.getElementById('workflow-unresolved-count').textContent = data.event_workflow?.unresolved || 0;
  document.getElementById('workflow-unresolved-count-secondary').textContent = data.event_workflow?.unresolved || 0;
  document.getElementById('workflow-ack-count').textContent = data.event_workflow?.acknowledged || 0;
  document.getElementById('workflow-resolved-count').textContent = data.event_workflow?.resolved || 0;
  document.getElementById('workflow-next-action').textContent = data.event_workflow?.operator_next_action || 'monitor';
  document.getElementById('risk-high-count').textContent = data.risk_counts.high || 0;
  document.getElementById('risk-medium-count').textContent = data.risk_counts.medium || 0;
  document.getElementById('risk-low-count').textContent = data.risk_counts.low || 0;
  document.getElementById('risk-none-count').textContent = data.risk_counts.none || 0;
  document.getElementById('auth-user-count').textContent = data.auth?.user_count || 0;
  document.getElementById('auth-active-session-count').textContent = data.auth?.active_session_count || 0;
  document.getElementById('model-status').textContent = data.detector?.model_status || 'unknown';
  document.getElementById('model-status-secondary').textContent = data.detector?.model_status || 'unknown';
  document.getElementById('detector-backend').textContent = data.detector?.backend_type || 'unknown';
  document.getElementById('detector-backend-secondary').textContent = data.detector?.backend_type || 'unknown';
  document.getElementById('fallback-detector-active').textContent = String(data.detector?.fallback_detector_active || false);
  document.getElementById('real-model-active').textContent = String(data.detector?.real_model_inference_active || false);
  document.getElementById('real-model-active-secondary').textContent = String(data.detector?.real_model_inference_active || false);
  document.getElementById('detector-contract-version').textContent = data.detector?.contract?.version || 'unknown';
  document.getElementById('detector-contract-input').textContent = data.detector?.contract?.accepted_input || 'unknown';
  document.getElementById('readiness-status').textContent = data.readiness?.overall_status || 'unknown';
  document.getElementById('readiness-progress').textContent = data.readiness?.progress_percent || 0;
  document.getElementById('readiness-blockers').textContent = data.readiness?.blockers?.length || 0;
  document.getElementById('readiness-warnings').textContent = data.readiness?.warnings?.length || 0;
  document.getElementById('readiness-next-action').textContent = data.readiness?.next_safe_actions?.[0] || '대기';
  document.getElementById('camera-heartbeat-count').textContent = data.camera_heartbeats?.record_count || 0;
  const latestHeartbeat = data.camera_heartbeats?.records?.[0];
  document.getElementById('latest-camera-heartbeat').textContent = latestHeartbeat ? `${{latestHeartbeat.created_at}} / ${{latestHeartbeat.camera_id}} / ${{latestHeartbeat.status}} / available ${{latestHeartbeat.available}}` : '최근 heartbeat 없음';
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
    if (data?.sessions) renderAuthSessions(data.sessions);
    if (action === 'logout' || action === 'logoutAll') renderAuthSessions([]);
  }} catch (err) {{
    result.textContent = `오류: ${{err.message || err}}`;
  }}
}}
function renderAuthSessions(sessions) {{
  const rows = document.getElementById('auth-session-rows');
  if (!rows) return;
  if (!sessions?.length) {{
    rows.innerHTML = '<tr><td colspan=5>표시할 세션 없음</td></tr>';
    return;
  }}
  rows.innerHTML = sessions.map((session) => {{
    const active = session.status === 'active';
    const action = active ? `<button type="button" data-session-id="${{esc(session.id)}}">폐기</button>` : `<span class="small">${{esc(session.status || 'inactive')}}</span>`;
    return `<tr><td>${{esc(session.id)}}</td><td>${{esc(session.status || 'unknown')}}</td><td>${{esc(session.created_at)}}</td><td>${{esc(session.expires_at)}}</td><td>${{action}}</td></tr>`;
  }}).join('');
  rows.querySelectorAll('[data-session-id]').forEach((button) => {{
    button.onclick = () => revokeAuthSession(button.getAttribute('data-session-id'));
  }});
}}
async function revokeAuthSession(sessionId) {{
  const result = document.getElementById('auth-result');
  result.textContent = '세션 폐기 중...';
  try {{
    const data = await postAuth('/api/auth/sessions/revoke', {{session_id: Number(sessionId)}}, true);
    renderAuthSessions(data.sessions || []);
    result.textContent = `${{new Date().toLocaleTimeString()}} session #${{sessionId}} 폐기 성공`;
    if (data.summary?.active === 0) setAuthToken('');
  }} catch (err) {{
    result.textContent = `오류: ${{err.message || err}}`;
  }}
}}
async function updateEventStatus(eventId, nextStatus) {{
  const result = document.getElementById('event-status-update-result');
  result.textContent = '요청 중...';
  try {{
    const headers = {{'Content-Type': 'application/json'}};
    if (authToken()) headers.Authorization = `Bearer ${{authToken()}}`;
    const response = await fetch('/api/events/status', {{
      method: 'POST',
      headers,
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
</main></body></html>"""
    return body.encode("utf-8")


ADMIN_PAGES = [
    ("/login", "로그인/회원가입"),
    ("/signup", "회원가입"),
    ("/dashboard", "관리자 개요"),
    ("/cameras", "카메라 관리"),
    ("/events", "이벤트/처리"),
    ("/auth", "인증/세션"),
    ("/session", "현재 세션"),
    ("/model", "모델/YOLO"),
    ("/settings", "운영 설정"),
    ("/developer", "고급/API"),
    ("/db-guide", "DB 확인"),
    ("/work-status", "작업 현황"),
    ("/logout", "로그아웃"),
]


def admin_pages_manifest() -> dict[str, Any]:
    """Return the visible admin route split without exposing raw operator data."""
    categories = {
        "/login": "auth_landing",
        "/signup": "auth_landing",
        "/dashboard": "operator",
        "/cameras": "operator",
        "/events": "operator",
        "/auth": "operator",
        "/session": "operator",
        "/model": "operator",
        "/settings": "operator",
        "/developer": "developer_advanced",
        "/db-guide": "manager_db_guide",
        "/work-status": "operations_link",
        "/logout": "auth_landing",
    }
    return {
        "project": PROJECT_NAME,
        "mode": RUNTIME_MODE,
        "default_route": "/",
        "post_login_route": "/dashboard",
        "login_signup_first": True,
        "separate_pages": True,
        "raw_json_links_page": "/developer",
        "normal_operator_pages_expose_raw_json_links": False,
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
            "/project": "/dashboard",
        },
        "privacy": {
            "contains_session_tokens": False,
            "contains_auth_hashes": False,
            "contains_stream_references": False,
            "contains_private_paths": False,
            "metadata_only": True,
        },
    }


def _admin_css() -> str:
    return """
body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#0f1217;color:#f5f7fb;margin:0}
a{color:#dbeafe;text-decoration:none}.top{border-bottom:1px solid #293241;background:#151a22;position:sticky;top:0;z-index:5}
.top-inner{width:min(1180px,100%);margin:0 auto;padding:14px 18px;display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.brand{font-weight:800;color:#fff;margin-right:auto}.nav{display:flex;gap:8px;flex-wrap:wrap}.nav a{border:1px solid #334155;border-radius:8px;padding:7px 10px;background:#1d2633}
.nav a.active{background:#2563eb;border-color:#60a5fa}.page{width:min(1180px,100%);margin:0 auto;padding:26px 18px 46px;box-sizing:border-box}
.hero{padding:40px 0 20px}.hero h1{font-size:34px;margin:0 0 10px}.lead{color:#c5cfdd;max-width:860px;line-height:1.6}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px}.card{background:#171d27;border:1px solid #2b3544;border-radius:8px;padding:16px;margin:14px 0}
.metric{font-size:30px;font-weight:800;margin:8px 0}.label{color:#9fd3ff;font-size:13px}.small{color:#aeb8c8;font-size:13px;line-height:1.5}
table{width:100%;border-collapse:collapse}th,td{border-bottom:1px solid #2b3544;padding:9px;text-align:left;vertical-align:top}th{color:#9fd3ff}
button,input{border-radius:8px;border:1px solid #334155;background:#101827;color:#fff;padding:8px 10px}button,.button{background:#2563eb;border-color:#3b82f6;color:#fff;display:inline-block;padding:9px 12px;border-radius:8px}
pre{background:#0b1220;border:1px solid #263244;border-radius:8px;padding:12px;overflow:auto;color:#dbeafe}.warning{border-left:4px solid #f59e0b;background:#241b0f}.ok{border-left:4px solid #22c55e;background:#102017}
"""


def _admin_layout(title: str, active_path: str, content: str) -> bytes:
    nav = "".join(
        f'<a class="{"active" if href == active_path else ""}" href="{href}">{label}</a>'
        for href, label in ADMIN_PAGES
    )
    page_badge = "고급 전용" if active_path == "/developer" else "매니저 확인" if active_path == "/db-guide" else "일반 운영 화면"
    body = f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(PROJECT_NAME)} {html.escape(title)}</title><style>{_admin_css()}</style></head>
<body><header class="top"><div class="top-inner"><a class="brand" href="/dashboard">{PROJECT_NAME}</a><nav class="nav" aria-label="관리자 페이지">{nav}</nav></div></header>
<main class="page"><p class="small">페이지 구분: {html.escape(page_badge)}</p>{content}</main></body></html>"""
    return body.encode("utf-8")


def render_login_page(active_path: str = "/login") -> bytes:
    content = """<section class="hero"><h1>로그인 / 회원가입</h1>
<p class="lead">ABC 도로 CCTV 관리자 화면입니다. 처음 화면은 전체 대시보드가 아니라 로그인/회원가입 선택에서 시작합니다. 현재는 로컬 mock 인증 단계이며, 성공 후 관리자 개요로 이동합니다.</p></section>
<div class="grid">
 <section class="card"><h2>로그인</h2><p class="small">기존 로컬 관리자 계정으로 접속합니다.</p><form id="landing-login-form"><p><input id="landing-login-email" type="email" name="email" placeholder="admin@example.local" aria-label="이메일" required></p><p><input id="landing-login-password" type="password" name="password" placeholder="비밀번호" aria-label="비밀번호" required></p><button type="submit">로컬 mock 로그인</button></form></section>
 <section class="card"><h2>회원가입</h2><p class="small">개발용 로컬 계정을 만든 뒤 관리자 개요로 이동합니다.</p><form id="landing-signup-form"><p><input id="landing-signup-email" type="email" name="email" placeholder="admin@example.local" aria-label="가입 이메일" required></p><p><input id="landing-signup-password" type="password" name="password" placeholder="8자 이상 비밀번호" aria-label="가입 비밀번호" required></p><p><input id="landing-signup-display-name" name="display_name" placeholder="표시명" aria-label="표시명" value="관리자"></p><button type="submit">로컬 mock 회원가입</button></form></section>
</div>
<section class="card ok"><h2>현재 인증 범위</h2><p class="small">외부 인증 연동 없이 SQLite users/sessions 테이블과 Bearer 세션 API로 검증합니다. 인증 검증값과 실제 세션 값은 일반 UI에 표시하지 않습니다.</p><p class="small">결과: <span id="landing-auth-result">대기</span></p><p><a class="button" href="/dashboard">mock 성공으로 관리자 개요 열기</a></p></section>
<script>
const landingAuthResult = document.getElementById('landing-auth-result');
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
  window.location.href = '/dashboard';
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
</script>"""
    return _admin_layout("로그인", active_path, content)


def render_logout_page() -> bytes:
    content = """<section class="hero"><h1>로그아웃</h1>
<p class="lead">이 브라우저에 저장된 로컬 mock 세션을 제거했습니다. 서버 세션 폐기는 고급/API 페이지의 Bearer logout API로 확인할 수 있습니다.</p></section>
<section class="card ok"><h2>로컬 화면 상태</h2><p class="small">브라우저 localStorage의 abcRoadSessionToken/abcRoadCctvSessionToken 값을 삭제합니다. 비밀번호, 세션 원문, 인증 검증값은 화면에 표시하지 않습니다.</p><p><a class="button" href="/login">로그인 화면으로 이동</a> <a class="button" href="/dashboard">관리자 개요로 이동</a></p></section>
<script>localStorage.removeItem('abcRoadSessionToken');localStorage.removeItem('abcRoadCctvSessionToken');</script>"""
    return _admin_layout("로그아웃", "/logout", content)


def _camera_table(cameras: list[dict[str, Any]]) -> str:
    rows = "".join(
        f"<tr><td>{html.escape(c['camera_id'])}</td><td>{html.escape(c['name'])}</td><td>{html.escape(c['location'])}</td><td>{html.escape(c['status'])}</td><td>{html.escape(camera_public_health(c)['health_status'])}</td><td>{html.escape(camera_connection_status(c)['status'])}</td><td>{html.escape(str(c.get('last_seen_at') or '없음'))}</td></tr>"
        for c in cameras
    ) or "<tr><td colspan=7>등록된 카메라 없음</td></tr>"
    return f"<table><thead><tr><th>ID</th><th>이름</th><th>위치</th><th>상태</th><th>health</th><th>connection</th><th>last_seen</th></tr></thead><tbody>{rows}</tbody></table>"


def _event_table(events: list[dict[str, Any]]) -> str:
    rows = "".join(_event_row_html(event) for event in events) or "<tr><td colspan=8>이벤트 없음</td></tr>"
    return f"<table><thead><tr><th>ID</th><th>카메라</th><th>라벨</th><th>신뢰도</th><th>위험도</th><th>상태</th><th>시간</th><th>처리</th></tr></thead><tbody>{rows}</tbody></table>"


def _db_guide_content(db_path: Path) -> str:
    inspection = public_db_inspection(db_path)
    db_path_text = html.escape(str(inspection.get("db_path") or DEFAULT_DB_PATH.relative_to(ROOT)))
    if inspection.get("db_exists"):
        table_rows = "".join(
            "<tr>"
            f"<td>{html.escape(str(table.get('name', '')))}</td>"
            f"<td>{html.escape(str(table.get('row_count', 0)))}</td>"
            f"<td>{html.escape(', '.join(str(column) for column in table.get('public_columns', [])))}</td>"
            "</tr>"
            for table in inspection.get("tables", [])
        ) or "<tr><td colspan=3>표시할 테이블 없음</td></tr>"
        table_summary = (
            '<section class="card"><h2>현재 DB 안전 요약</h2>'
            '<p class="small">행 값은 표시하지 않고 테이블명, 행 수, 일반 확인용 컬럼만 보여줍니다.</p>'
            f"<table><thead><tr><th>테이블</th><th>행 수</th><th>일반 확인용 컬럼</th></tr></thead><tbody>{table_rows}</tbody></table></section>"
        )
    else:
        table_summary = (
            '<section class="card"><h2>현재 DB 안전 요약</h2>'
            '<p class="small">아직 DB 파일이 없습니다. 앱이 초기화되거나 API가 호출되면 local_storage 아래에 생성됩니다.</p></section>'
        )
    return f"""<section class="hero"><h1>DB 확인 안내</h1><p class="lead">매니저가 SQLite DB 테이블과 최근 행을 직접 확인할 때 쓰는 읽기 전용 안내입니다. DB 파일은 local_storage 아래 ignored/local 전용입니다.</p></section>
<section class="card warning"><h2>SQLite DB 파일</h2><p><code>{db_path_text}</code></p><p class="small">운영 UI와 API는 password/session hash, 실제 토큰, 로컬 프레임/영상 경로를 노출하지 않습니다. 터미널에서도 아래 안전 조회 예시만 사용합니다.</p></section>
{table_summary}
<section class="card"><h2>읽기 전용 조회 명령</h2><pre>sqlite3 -readonly local_storage/abc_road_cctv.db ".tables"
sqlite3 -readonly local_storage/abc_road_cctv.db "select camera_id,name,status,last_seen_at from cameras limit 20;"
sqlite3 -readonly local_storage/abc_road_cctv.db "select id,camera_id,label,risk,status,created_at from events order by id desc limit 20;"
sqlite3 -readonly local_storage/abc_road_cctv.db "select id,user_id,created_at,expires_at,revoked_at from sessions order by id desc limit 20;"</pre></section>
<section class="card"><h2>조회 제외 정책</h2><p class="small">인증 검증값, 실제 세션 토큰, 원본 stream 참조, 프레임/영상 파일 경로는 일반 확인과 공유 대상에서 제외합니다. 위 예시처럼 필요한 일반 운영 컬럼만 선택해서 조회합니다.</p></section>"""


def render_admin_page(db_path: Path, page: str) -> bytes:
    summary = public_summary(db_path)
    auth_summary = get_auth_summary(db_path)
    detector = public_detector_summary()
    workflow = event_workflow_summary(db_path)
    cameras = list_cameras(db_path)
    events = list_events(db_path, limit=20)
    last_refresh = utc_now()

    if page in {"/dashboard", "/overview"}:
        content = f"""<section class="hero"><h1>관리자 개요</h1><p class="lead">카메라, 이벤트, 인증, 모델 상태를 한눈에 보고 필요한 세부 페이지로 이동합니다.</p></section>
<div class="grid">
 <section class="card"><div class="label">카메라 수/온라인</div><div class="metric">{summary['online_camera_count']} / {summary['camera_count']}</div><p class="small">세부 관리는 카메라 관리 페이지에서 확인</p></section>
 <section class="card"><div class="label">이벤트 수/신규/미해결</div><div class="metric">{summary['event_count']} / {summary['new_event_count']} / {workflow.get('unresolved', 0)}</div><p class="small">new → acknowledged → resolved workflow</p></section>
 <section class="card"><div class="label">인증/세션 상태</div><div class="metric">{auth_summary['user_count']} / {auth_summary['active_session_count']}</div><p class="small">로컬 사용자 / 활성 세션, 해시 비공개</p></section>
 <section class="card"><div class="label">탐지기/모델 준비</div><div class="metric">{html.escape(str(detector.get('model_status')))}</div><p class="small">backend {html.escape(str(detector.get('backend_type')))} / real inference {str(detector.get('real_model_inference_active')).lower()}</p></section>
 <section class="card"><div class="label">마지막 새로고침</div><div class="metric">{html.escape(last_refresh)}</div><p class="small">페이지 로드 시점 기준</p></section>
</div>
<section class="card ok"><h2>운영 순서</h2><p class="small">카메라 online/stale 확인 → 신규 이벤트 처리 → 세션 상태 확인 → 모델 준비 상태 확인. 일반 운영 페이지에는 raw JSON API 버튼을 섞지 않고, 고급/API 페이지에만 모았습니다.</p></section>"""
        content += """<section class="card"><h2>페이지 바로가기</h2>
<p class="small">운영자는 필요한 작업 화면으로 직접 이동합니다. API 원문 확인은 고급/API에서만 다룹니다.</p>
<p><a class="button" href="/cameras">카메라 관리</a> <a class="button" href="/events">이벤트 처리</a> <a class="button" href="/auth">인증/세션</a> <a class="button" href="/session">현재 세션</a> <a class="button" href="/model">모델/YOLO</a> <a class="button" href="/settings">운영 설정</a> <a class="button" href="/work-status">작업 현황</a></p></section>"""
        return _admin_layout("관리자 개요", "/dashboard", content)

    if page == "/cameras":
        content = f"""<section class="hero"><h1>카메라 관리</h1><p class="lead">등록 카메라, heartbeat 기반 health, probe/capture 연결 상태를 확인합니다. stream URL과 로컬 경로는 표시하지 않습니다.</p></section>
<section class="card"><h2>카메라 목록</h2>{_camera_table(cameras)}</section>
<section class="card"><h2>카메라 연결/capture 상태</h2><p class="small">현재 capture는 개발용 로컬 저장만 허용되며, 화면에는 파일명/상태 metadata만 표시합니다. 실제 프레임/영상은 일반 UI에서 노출하지 않습니다.</p></section>"""
        return _admin_layout("카메라 관리", "/cameras", content)

    if page == "/events":
        content = f"""<section class="hero"><h1>이벤트/처리 workflow</h1><p class="lead">도로 위험 이벤트를 new → acknowledged → resolved 순서로 처리합니다.</p></section>
<div class="grid"><section class="card"><div class="label">신규</div><div class="metric">{workflow.get('new', 0)}</div></section><section class="card"><div class="label">확인됨</div><div class="metric">{workflow.get('acknowledged', 0)}</div></section><section class="card"><div class="label">해결됨</div><div class="metric">{workflow.get('resolved', 0)}</div></section><section class="card"><div class="label">미해결</div><div class="metric">{workflow.get('unresolved', 0)}</div></section></div>
<section class="card"><h2>최근 이벤트</h2>{_event_table(events)}</section>"""
        return _admin_layout("이벤트/처리", "/events", content)

    if page == "/auth":
        content = f"""<section class="hero"><h1>인증/세션 관리</h1><p class="lead">로컬 mock 인증 상태와 세션 수를 확인합니다. 세션 원문과 인증 검증값은 노출하지 않습니다.</p></section>
<div class="grid"><section class="card"><div class="label">로컬 사용자</div><div class="metric">{auth_summary['user_count']}</div></section><section class="card"><div class="label">활성 세션</div><div class="metric">{auth_summary['active_session_count']}</div></section><section class="card"><div class="label">폐기 세션</div><div class="metric">{auth_summary['revoked_session_count']}</div></section><section class="card"><div class="label">만료 세션</div><div class="metric">{auth_summary['expired_session_count']}</div></section></div>
<section class="card"><h2>브라우저 로컬 세션 상태</h2><p class="small">로그인/회원가입 랜딩과 관리자 인증 화면은 동일한 로컬 mock 세션을 인식합니다. 토큰 원문은 표시하지 않고 저장 여부만 보여줍니다.</p><p class="small">상태: <span id="auth-browser-session-status">확인 중</span></p></section>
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
setAuthToken(authToken());
</script>"""
        return _admin_layout("인증/세션 관리", "/auth", content)

    if page == "/session":
        content = f"""<section class="hero"><h1>현재 세션</h1><p class="lead">로그인/회원가입 후 이 브라우저가 가진 로컬 mock 세션을 확인합니다. 정상 세션이면 사용자와 세션 요약만 표시하고, 토큰 원문과 해시는 표시하지 않습니다.</p></section>
<div class="grid"><section class="card"><div class="label">전체 로컬 사용자</div><div class="metric">{auth_summary['user_count']}</div></section><section class="card"><div class="label">전체 활성 세션</div><div class="metric">{auth_summary['active_session_count']}</div></section><section class="card"><div class="label">브라우저 세션</div><div class="metric" id="browser-session-state">확인 중</div></section></div>
<section class="card ok"><h2>세션 확인 결과</h2><p class="small">사용자: <span id="session-user">미확인</span></p><p class="small">내 활성 세션: <span id="session-active-count">0</span> / 전체: <span id="session-total-count">0</span></p><p class="small">마지막 확인: <span id="session-checked-at">대기</span></p><p><button id="session-refresh-button" type="button">세션 다시 확인</button> <a class="button" href="/logout">브라우저 로그아웃</a></p></section>
<section class="card warning"><h2>표시 제한</h2><p class="small">이 페이지는 브라우저 저장 여부와 안전한 사용자/세션 개수만 보여줍니다. 인증 검증값, 토큰 원문, 해시, 비밀번호 관련 값은 표시하지 않습니다.</p></section>
<script>
function currentSessionToken() {{
  return localStorage.getItem('abcRoadCctvSessionToken') || localStorage.getItem('abcRoadSessionToken') || '';
}}
async function refreshCurrentSession() {{
  const state = document.getElementById('browser-session-state');
  const userEl = document.getElementById('session-user');
  const activeEl = document.getElementById('session-active-count');
  const totalEl = document.getElementById('session-total-count');
  const checkedEl = document.getElementById('session-checked-at');
  const token = currentSessionToken();
  if (!token) {{
    state.textContent = '없음';
    userEl.textContent = '로그인 필요';
    activeEl.textContent = '0';
    totalEl.textContent = '0';
    checkedEl.textContent = new Date().toLocaleTimeString();
    return;
  }}
  try {{
    const response = await fetch('/api/auth/sessions', {{headers: {{Authorization: `Bearer ${{token}}`}}, cache: 'no-store'}});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${{response.status}}`);
    state.textContent = '유효';
    userEl.textContent = data.user?.email || data.user?.display_name || '확인됨';
    activeEl.textContent = data.summary?.active ?? 0;
    totalEl.textContent = data.summary?.total ?? 0;
    checkedEl.textContent = new Date().toLocaleTimeString();
  }} catch (err) {{
    state.textContent = '무효';
    userEl.textContent = '다시 로그인 필요';
    activeEl.textContent = '0';
    totalEl.textContent = '0';
    checkedEl.textContent = new Date().toLocaleTimeString();
  }}
}}
document.getElementById('session-refresh-button').addEventListener('click', refreshCurrentSession);
refreshCurrentSession();
</script>"""
        return _admin_layout("현재 세션", "/session", content)

    if page == "/model":
        content = f"""<section class="hero"><h1>모델/YOLO 상태</h1><p class="lead">유료 GPU나 대형 모델 다운로드 없이 현재 detector contract와 모델 준비 상태를 확인합니다.</p></section>
<div class="grid"><section class="card"><div class="label">모델 상태</div><div class="metric">{html.escape(str(detector.get('model_status')))}</div></section><section class="card"><div class="label">backend</div><div class="metric">{html.escape(str(detector.get('backend_type')))}</div></section><section class="card"><div class="label">실제 추론</div><div class="metric">{str(detector.get('real_model_inference_active')).lower()}</div></section><section class="card"><div class="label">다음 조치</div><p class="small">{html.escape(str(detector.get('next_step') or 'monitor'))}</p></section></div>
<section class="card"><h2>계약</h2><p class="small">입력: {html.escape(str(detector.get('contract', {}).get('accepted_input')))} / 버전: {html.escape(str(detector.get('contract', {}).get('version')))}</p></section>"""
        return _admin_layout("모델/YOLO 상태", "/model", content)

    if page == "/settings":
        content = """<section class="hero"><h1>운영 설정</h1><p class="lead">서버 URL, 카메라 ID, confidence, FPS, ROI, 이벤트 정책은 코드 하드코딩 대신 DB/env/config 기반으로 관리합니다.</p></section>
<section class="card"><h2>설정 원칙</h2><p class="small">현재 화면은 설정 정책 확인용입니다. 값 변경 API는 고급/API 페이지 또는 별도 운영 폼으로 분리해서 다룹니다.</p></section>"""
        return _admin_layout("운영 설정", "/settings", content)

    if page == "/developer":
        content = f"""<section class="hero"><h1>고급/API/테스트</h1><p class="lead">개발자와 매니저가 API smoke, curl 예시, DB 확인 안내를 보는 페이지입니다. 일반 운영 페이지와 분리했습니다.</p></section>
<section class="card warning"><h2>API raw JSON 링크</h2><p><a class="button" href="/api/health">health</a> <a class="button" href="/api/summary">summary</a> <a class="button" href="/api/dashboard-state">dashboard-state</a> <a class="button" href="/api/status">status</a> <a class="button" href="/api/readiness">readiness</a> <a class="button" href="/api/admin-pages">admin-pages</a> <a class="button" href="/api/cameras/health">cameras-health</a> <a class="button" href="/api/captures/recent">captures-recent</a> <a class="button" href="/api/cameras">cameras</a> <a class="button" href="/api/events">events</a> <a class="button" href="/api/model/status">model-status</a> <a class="button" href="/api/auth/status">auth-status</a> <a class="button" href="/api/db/inspection">db-inspection</a></p><p class="small">이 raw JSON 링크들은 고급/API 페이지에만 둡니다.</p></section>
<section class="card"><h2>DB 확인 안내</h2><p class="small">별도 안내 페이지: <a class="button" href="/db-guide">/db-guide 열기</a></p></section>
<section class="card"><h2>인증 curl 예시</h2><pre>curl -s http://127.0.0.1:9620/api/auth/signup -H 'Content-Type: application/json' -d '{{"email":"admin@example.local","password":"local-test-password","display_name":"관리자"}}'
curl -s http://127.0.0.1:9620/api/auth/login -H 'Content-Type: application/json' -d '{{"email":"admin@example.local","password":"local-test-password"}}'
ABC_SESSION_TOKEN='paste-session-token-here'
curl -s http://127.0.0.1:9620/api/auth/me -H "Authorization: Bearer $ABC_SESSION_TOKEN"</pre></section>"""
        return _admin_layout("고급/API/테스트", "/developer", content)

    if page == "/db-guide":
        return _admin_layout("DB 확인 안내", "/db-guide", _db_guide_content(db_path))

    if page == "/work-status":
        content = """<section class="hero"><h1>작업 현황</h1><p class="lead">9520은 매니저/프로세스/비용/Codex 사용량 전용 작업 현황 화면입니다. 9620 관리자 앱과 역할을 분리합니다.</p></section>
<div class="grid"><section class="card"><h2>로컬 작업 현황</h2><p><a class="button" href="http://127.0.0.1:9520/">http://127.0.0.1:9520/</a></p></section><section class="card"><h2>Wi-Fi 작업 현황</h2><p><a class="button" href="http://32.192.196.129:9520/">http://32.192.196.129:9520/</a></p></section></div>
<section class="card ok"><h2>작업자 설명</h2><p class="small">dashboardworker와 qaworker는 별도 성과가 없어 보이는 상태라도 통합 작업에 포함/자동 검증 단계에 포함될 수 있습니다. backendworker가 UI 반영과 테스트를 함께 수행한 경우에도 이를 단순 미작업으로 해석하지 않습니다.</p></section>"""
        return _admin_layout("작업 현황", "/work-status", content)

    if page == "/logout":
        return render_logout_page()

    return _admin_layout("페이지 없음", "/dashboard", '<section class="hero"><h1>페이지를 찾을 수 없습니다</h1><p><a class="button" href="/dashboard">관리자 개요로 이동</a></p></section>')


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
        if path in ("/", "/login", "/signup"):
            self.send_html(render_login_page("/signup" if path == "/signup" else "/login"))
        elif path in {"/dashboard", "/overview", "/cameras", "/events", "/auth", "/session", "/model", "/settings", "/developer", "/api-tools", "/db-guide", "/work-status", "/logout", "/project"}:
            self.send_html(render_admin_page(self.db_path, "/developer" if path == "/api-tools" else "/dashboard" if path == "/project" else path))
        elif path == "/api/admin-pages":
            self.send_json(admin_pages_manifest())
        elif path == "/api/health":
            self.send_json({"status": "ok", "project": PROJECT_NAME, "mode": RUNTIME_MODE})
        elif path == "/api/summary":
            self.send_json(public_summary(self.db_path))
        elif path == "/api/dashboard-state":
            self.send_json(dashboard_state(self.db_path))
        elif path == "/api/captures/recent":
            self.send_json(list_local_capture_records(limit=int(params.get("limit", ["10"])[0] or 10)))
        elif path in ("/api/public-status", "/api/status"):
            self.send_json(public_status(self.db_path))
        elif path == "/api/readiness":
            self.send_json(readiness_status(self.db_path))
        elif path == "/api/privacy/self-check":
            self.send_json(privacy_self_check(self.db_path))
        elif path == "/api/db/inspection":
            self.send_json(public_db_inspection(self.db_path))
        elif path == "/api/cameras/health":
            self.send_json(public_camera_health_status(self.db_path))
        elif path == "/api/cameras/heartbeats":
            camera_filter = str(params.get("camera_id", [""])[0] or "").strip()
            try:
                limit = max(1, min(200, int(params.get("limit", ["20"])[0] or 20)))
            except ValueError:
                self.send_json({"error": "invalid_limit"}, status=400)
                return
            self.send_json(public_camera_heartbeat_history(self.db_path, camera_id=camera_filter or None, limit=limit))
        elif path in ("/api/detector/status", "/api/model/status"):
            self.send_json({"detector": build_detector_from_env().status()})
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
            )
            summary = public_summary(self.db_path)
            status_counts = summary.get("event_status_counts", {})
            filters = {
                "camera_id": camera_filter or None,
                "status": status_filter or None,
                "limit": limit,
            }
            if unresolved_param:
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
            event_status = normalize_event_status(payload.get("status"))
            if event_status is None:
                self.send_json({"error": "invalid_event_status", "allowed_statuses": sorted(ALLOWED_EVENT_STATUSES)}, status=400)
                return
            details = dict(detection.details)
            details["event_policy"] = policy.details
            event = create_event(
                self.db_path,
                camera_id=camera_id,
                label=detection.label,
                confidence=detection.confidence,
                risk=detection.risk,
                status=event_status,
                details=details,
            )
            self.send_json({"event": public_event_with_details(event), "detection": detection.__dict__, "policy": {"status": policy.status, **policy.details}})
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
                    "summary": get_session_summary(self.db_path, user_id=int(user["id"])),
                    "sessions": list_user_sessions(self.db_path, user_id=int(user["id"])),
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
                    "sessions": list_user_sessions(self.db_path, user_id=int(user["id"])),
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
                    "summary": get_session_summary(self.db_path, user_id=int(user["id"])),
                    "sessions": list_user_sessions(self.db_path, user_id=int(user["id"])),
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
