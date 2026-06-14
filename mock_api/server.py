#!/usr/bin/env python3
"""Privacy-safe local mock API and mobile dashboard server for ABC_PROJECT.

The server only returns validated synthetic public fixtures, aggregate-only
private capture status, and an allowlisted mobile dashboard bundle. When an
explicit private capture folder is configured it counts supported image files
only; it never serves paths, filenames, frames, pixels, credentials, or
environment secrets.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from scripts.validate_api_contract import validate_payload
from scripts.check_windows_wsl_camera_bridge_readiness import validate_bridge_url_local_only

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MOBILE_DIR = PROJECT_ROOT / "mobile_test"
FIXTURE_PATH = MOBILE_DIR / "api" / "v1" / "road_hazard_events.sample.json"

ALLOWED_HAZARD_TYPES = {"pothole", "fallen_object", "stopped_vehicle"}
ALLOWED_SEVERITIES = {"low", "medium", "high"}
ALLOWED_PARTNER_AUDIENCES = {"all", "navigation", "road_authority"}
MAX_LIMIT = 100
DUPLICATE_MERGE_WINDOW_MS = 1000
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}
ACTION_BY_HAZARD_SEVERITY = {
    ("pothole", "low"): "monitor",
    ("pothole", "medium"): "slow_down",
    ("pothole", "high"): "slow_down",
    ("fallen_object", "low"): "caution",
    ("fallen_object", "medium"): "avoid_object",
    ("fallen_object", "high"): "avoid_object",
    ("stopped_vehicle", "low"): "caution",
    ("stopped_vehicle", "medium"): "caution",
    ("stopped_vehicle", "high"): "lane_change_alert",
}
AUTHORITY_ACTION_BY_HAZARD_SEVERITY = {
    ("pothole", "low"): "monitor",
    ("pothole", "medium"): "schedule_inspection",
    ("pothole", "high"): "dispatch_repair",
    ("fallen_object", "low"): "monitor",
    ("fallen_object", "medium"): "dispatch_inspection",
    ("fallen_object", "high"): "dispatch_clearance",
    ("stopped_vehicle", "low"): "monitor",
    ("stopped_vehicle", "medium"): "traffic_control_review",
    ("stopped_vehicle", "high"): "dispatch_incident_response",
}
ALLOWED_AUTHORITY_ACTIONS = set(AUTHORITY_ACTION_BY_HAZARD_SEVERITY.values())
PRIORITY_BY_SEVERITY = {"low": "monitor", "medium": "normal", "high": "urgent"}
TTL_BY_SEVERITY = {"low": 60, "medium": 180, "high": 300}
KST = timezone(timedelta(hours=9), name="KST")

STATIC_ROUTES = {
    "/": (MOBILE_DIR / "index.html", "text/html; charset=utf-8"),
    "/index.html": (MOBILE_DIR / "index.html", "text/html; charset=utf-8"),
    "/app.js": (MOBILE_DIR / "app.js", "application/javascript; charset=utf-8"),
    "/synthetic_road_preview.svg": (MOBILE_DIR / "synthetic_road_preview.svg", "image/svg+xml; charset=utf-8"),
}
FORBIDDEN_RESPONSE_PATTERNS = (
    b"/home/",
    b"/mnt/",
    b"C:\\Users",
    b"ABC_PROJECT_PRIVATE",
    b"file://",
    b"data:image/",
    b"Bearer ",
    b"ffmpeg -f dshow",
    b".jpg",
    b".jpeg",
    b".png",
    b".bmp",
    b".webp",
    b".mp4",
    b".avi",
    b".mov",
    b".mkv",
    b".webm",
)
SUPPORTED_FRAME_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
CAPTURE_STATUS_VALUES = {"unconfigured", "missing", "empty", "ready", "error"}
STATIC_ROUTES.update({
    "/": (MOBILE_DIR / "landing.html", "text/html; charset=utf-8"),
    "/project": (MOBILE_DIR / "index.html", "text/html; charset=utf-8"),
    "/project/": (MOBILE_DIR / "index.html", "text/html; charset=utf-8"),
    "/index.html": (MOBILE_DIR / "landing.html", "text/html; charset=utf-8"),
    "/hermes": (MOBILE_DIR / "hermes.html", "text/html; charset=utf-8"),
    "/hermes/": (MOBILE_DIR / "hermes.html", "text/html; charset=utf-8"),
    "/hermes-chatbot.js": (MOBILE_DIR / "hermes-chatbot.js", "application/javascript; charset=utf-8"),
})


class ApiError(ValueError):
    """Client-safe API error with an HTTP status code."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class EventFeedConfig:
    """Runtime selection for already-public road hazard event feeds."""

    mode: str = "synthetic"
    aggregate_events_path: Path | None = None


EVENT_FEED_MODES = {"synthetic", "private_aggregate"}
EXPECTED_PRIVACY_MODE = {
    "synthetic": "synthetic_public_demo",
    "private_aggregate": "private_aggregate_only",
}
EXPECTED_EVENT_SOURCE = {
    "synthetic": "synthetic_public_demo",
    "private_aggregate": "private_aggregate_adapter",
}


def load_fixture() -> dict[str, Any]:
    """Load the synthetic public fixture and validate it before use."""
    return load_synthetic_event_feed()


def load_synthetic_event_feed() -> dict[str, Any]:
    """Load the checked-in synthetic public fixture."""
    try:
        payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "synthetic event feed is unavailable") from exc
    _assert_event_feed_privacy_safe(payload, "synthetic")
    return payload


def load_private_aggregate_event_feed(path: Path | None) -> dict[str, Any]:
    """Load adapter-generated public aggregate events without exposing the path."""
    if path is None:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "private aggregate event feed is not configured")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "private aggregate event feed is unavailable") from exc
    _assert_event_feed_privacy_safe(payload, "private_aggregate")
    return payload


def load_event_feed(config: EventFeedConfig | None = None) -> dict[str, Any]:
    """Load a configured public event feed, failing closed on unsafe modes."""
    config = config or EventFeedConfig()
    mode = config.mode.strip().lower() if isinstance(config.mode, str) else ""
    if mode not in EVENT_FEED_MODES:
        raise ApiError(HTTPStatus.BAD_REQUEST, "event feed mode is not supported")
    if mode == "synthetic":
        if config.aggregate_events_path is not None:
            raise ApiError(HTTPStatus.BAD_REQUEST, "synthetic event feed mode cannot use aggregate event input")
        return load_synthetic_event_feed()
    return load_private_aggregate_event_feed(config.aggregate_events_path)


def _assert_event_feed_privacy_safe(payload: dict[str, Any], expected_mode: str) -> None:
    """Validate contract/source flags and scan for private references."""
    if expected_mode not in EVENT_FEED_MODES:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid event feed safety mode")
    try:
        validate_payload(payload)
    except (AssertionError, ValueError) as exc:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "event feed failed public contract validation") from exc
    privacy = payload.get("privacy", {})
    if privacy.get("mode") != EXPECTED_PRIVACY_MODE[expected_mode]:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "event feed privacy mode is not allowed")
    if privacy.get("synthetic_or_aggregate_only") is not True or privacy.get("contains_real_camera_pixels") is not False or privacy.get("contains_private_paths") is not False or privacy.get("publishable") is not True:
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "event feed privacy flags are unsafe")
    expected_source = EXPECTED_EVENT_SOURCE[expected_mode]
    if any(event.get("source") != expected_source for event in payload.get("events", [])):
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "event feed source is not allowed")
    _assert_public_response_safe(_json_bytes(payload), "event-feed")


def _single_query_value(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    if not values:
        return None
    if len(values) != 1:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"query parameter '{key}' must be provided at most once")
    return values[0]


def _parse_limit(query: dict[str, list[str]]) -> int | None:
    raw_limit = _single_query_value(query, "limit")
    if raw_limit is None:
        return None
    try:
        limit = int(raw_limit)
    except ValueError as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'limit' must be an integer") from exc
    if not 1 <= limit <= MAX_LIMIT:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"query parameter 'limit' must be between 1 and {MAX_LIMIT}")
    return limit


def _parse_min_confidence(query: dict[str, list[str]]) -> float | None:
    raw_threshold = _single_query_value(query, "min_confidence")
    if raw_threshold is None:
        return None
    try:
        threshold = float(raw_threshold)
    except ValueError as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'min_confidence' must be a number between 0 and 1") from exc
    if not math.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'min_confidence' must be between 0 and 1")
    return threshold


def _parse_bool_query(query: dict[str, list[str]], key: str) -> bool:
    raw_value = _single_query_value(query, key)
    if raw_value is None:
        return False
    normalized = raw_value.strip().lower()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no"}:
        return False
    raise ApiError(HTTPStatus.BAD_REQUEST, f"query parameter '{key}' must be true or false")


def _parse_min_severity(query: dict[str, list[str]]) -> str:
    raw_severity = _single_query_value(query, "min_severity")
    if raw_severity is None:
        return "low"
    if raw_severity not in ALLOWED_SEVERITIES:
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'min_severity' is not supported")
    return raw_severity


def _highest_severity(events: list[dict[str, Any]]) -> str:
    return max((event["severity"] for event in events), key=lambda severity: SEVERITY_RANK[severity])


def _merge_event_group(events: list[dict[str, Any]]) -> dict[str, Any]:
    representative = min(events, key=lambda event: event["timestamp_ms"])
    merged = dict(representative)
    merged["severity"] = _highest_severity(events)
    merged["confidence"] = round(max(float(event["confidence"]) for event in events), 3)
    merged["timestamp_ms"] = min(int(event["timestamp_ms"]) for event in events)
    merged["action"] = ACTION_BY_HAZARD_SEVERITY[(merged["hazard_type"], merged["severity"])]
    return merged


def merge_duplicate_events(events: list[dict[str, Any]], window_ms: int = DUPLICATE_MERGE_WINDOW_MS) -> list[dict[str, Any]]:
    """Merge nearby synthetic duplicate detections without adding private metadata."""
    merged_events: list[dict[str, Any]] = []
    active_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}

    for event in sorted(events, key=lambda item: (item["timestamp_ms"], item["event_id"])):
        key = (event["road_segment_id"], event["hazard_type"])
        group = active_groups.get(key)
        if group is None or int(event["timestamp_ms"]) - int(group[0]["timestamp_ms"]) > window_ms:
            if group:
                merged_events.append(_merge_event_group(group))
            active_groups[key] = [event]
        else:
            group.append(event)

    for group in active_groups.values():
        merged_events.append(_merge_event_group(group))

    return sorted(merged_events, key=lambda item: (item["timestamp_ms"], item["event_id"]))


def _refresh_risk_summary(payload: dict[str, Any], events: list[dict[str, Any]]) -> None:
    payload["risk_summary"] = dict(payload["risk_summary"])
    payload["risk_summary"]["incident_count"] = len(events)
    counts: dict[str, int] = {}
    for event in events:
        counts[event["hazard_type"]] = counts.get(event["hazard_type"], 0) + 1
    payload["risk_summary"]["top_hazard"] = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]
    payload["risk_summary"]["overall_level"] = _highest_severity(events)


def build_response_payload(query: dict[str, list[str]], feed_config: EventFeedConfig | None = None) -> dict[str, Any]:
    """Build a privacy-safe response, optionally filtered by query params."""
    payload = copy.deepcopy(load_event_feed(feed_config))

    hazard_type = _single_query_value(query, "hazard_type")
    if hazard_type is not None and hazard_type not in ALLOWED_HAZARD_TYPES:
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'hazard_type' is not supported")

    severity = _single_query_value(query, "severity")
    if severity is not None and severity not in ALLOWED_SEVERITIES:
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'severity' is not supported")

    limit = _parse_limit(query)
    min_confidence = _parse_min_confidence(query)
    merge_duplicates = _parse_bool_query(query, "merge_duplicates")

    events = payload["events"]
    if hazard_type is not None:
        events = [event for event in events if event["hazard_type"] == hazard_type]
    if severity is not None:
        events = [event for event in events if event["severity"] == severity]
    if min_confidence is not None:
        events = [event for event in events if event["confidence"] >= min_confidence]
    if merge_duplicates:
        events = merge_duplicate_events(events)
    if limit is not None:
        events = events[:limit]

    if not events:
        raise ApiError(HTTPStatus.NOT_FOUND, "no publishable road hazard events matched the requested filters")

    payload["events"] = events
    _refresh_risk_summary(payload, events)

    validate_payload(payload)
    return payload


def _partner_query_to_event_query(query: dict[str, list[str]]) -> tuple[str, str, int | None, dict[str, list[str]]]:
    """Translate partner-feed query params into the existing event-feed query."""
    audience = _single_query_value(query, "audience") or "all"
    if audience not in ALLOWED_PARTNER_AUDIENCES:
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'audience' is not supported")
    min_severity = _parse_min_severity(query)
    limit = _parse_limit(query)
    event_query: dict[str, list[str]] = {}
    for key in ("hazard_type", "min_confidence"):
        value = _single_query_value(query, key)
        if value is not None:
            event_query[key] = [value]
    merge_duplicates = _single_query_value(query, "merge_duplicates")
    event_query["merge_duplicates"] = [merge_duplicates if merge_duplicates is not None else "true"]
    return audience, min_severity, limit, event_query


def _build_partner_alert(event: dict[str, Any]) -> dict[str, Any]:
    severity = event["severity"]
    hazard_type = event["hazard_type"]
    return {
        "alert_id": f"alert-{event['event_id']}",
        "source_event_ids": [event["event_id"]],
        "road_segment_id": event["road_segment_id"],
        "hazard_type": hazard_type,
        "severity": severity,
        "confidence": event["confidence"],
        "first_seen_ms": event["timestamp_ms"],
        "last_seen_ms": event["timestamp_ms"],
        "status": "active",
        "ttl_seconds": TTL_BY_SEVERITY[severity],
        "navigation_action": event["action"],
        "authority_action": AUTHORITY_ACTION_BY_HAZARD_SEVERITY[(hazard_type, severity)],
        "priority": PRIORITY_BY_SEVERITY[severity],
        "public_message": f"{severity} severity {hazard_type} alert on a public-safe road segment.",
    }


def _partner_alert_summary(alerts: list[dict[str, Any]]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for alert in alerts:
        counts[alert["hazard_type"]] = counts.get(alert["hazard_type"], 0) + 1
    return {
        "alert_count": len(alerts),
        "highest_severity": _highest_severity(alerts),
        "top_hazard": sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0],
    }


def build_partner_alerts_payload(query: dict[str, list[str]], feed_config: EventFeedConfig | None = None) -> dict[str, Any]:
    """Build a partner-facing navigation/authority alert feed from public-safe events."""
    audience, min_severity, limit, event_query = _partner_query_to_event_query(query)
    event_payload = build_response_payload(event_query, feed_config)
    alerts = [
        _build_partner_alert(event)
        for event in event_payload["events"]
        if SEVERITY_RANK[event["severity"]] >= SEVERITY_RANK[min_severity]
    ]
    if limit is not None:
        alerts = alerts[:limit]
    if not alerts:
        raise ApiError(HTTPStatus.NOT_FOUND, "no publishable partner road alerts matched the requested filters")

    payload = {
        "contract_version": "partner-road-alerts.v1",
        "schema_version": "0.1.0",
        "feed_type": "partner_road_alerts",
        "generated_at": event_payload["generated_at"],
        "audience": audience,
        "privacy": {
            "mode": event_payload["privacy"]["mode"],
            "synthetic_or_aggregate_only": True,
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_private_filenames": False,
            "contains_private_media_urls": False,
            "contains_precise_gps": False,
            "publishable": True,
        },
        "summary": _partner_alert_summary(alerts),
        "alerts": alerts,
    }
    validate_partner_alerts_payload(payload)
    return payload


def validate_partner_alerts_payload(payload: dict[str, Any]) -> None:
    """Validate partner-road-alerts.v1 without depending on private data."""
    allowed_top_level = {"contract_version", "schema_version", "feed_type", "generated_at", "audience", "privacy", "summary", "alerts"}
    allowed_privacy = {"mode", "synthetic_or_aggregate_only", "contains_real_camera_pixels", "contains_private_paths", "contains_private_filenames", "contains_private_media_urls", "contains_precise_gps", "publishable"}
    allowed_summary = {"alert_count", "highest_severity", "top_hazard"}
    allowed_alert = {"alert_id", "source_event_ids", "road_segment_id", "hazard_type", "severity", "confidence", "first_seen_ms", "last_seen_ms", "status", "ttl_seconds", "navigation_action", "authority_action", "priority", "public_message"}
    if set(payload) != allowed_top_level:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "partner alert top-level schema mismatch")
    if payload["contract_version"] != "partner-road-alerts.v1" or payload["schema_version"] != "0.1.0" or payload["feed_type"] != "partner_road_alerts":
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid partner alert contract metadata")
    if payload["audience"] not in ALLOWED_PARTNER_AUDIENCES:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid partner alert audience")
    privacy = payload["privacy"]
    if set(privacy) != allowed_privacy:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "partner alert privacy schema mismatch")
    if privacy.get("mode") not in EXPECTED_PRIVACY_MODE.values() or privacy.get("synthetic_or_aggregate_only") is not True or privacy.get("publishable") is not True:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "partner alert privacy flags are unsafe")
    for key in ("contains_real_camera_pixels", "contains_private_paths", "contains_private_filenames", "contains_private_media_urls", "contains_precise_gps"):
        if privacy.get(key) is not False:
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "partner alert exposes private data")

    summary = payload["summary"]
    alerts = payload["alerts"]
    if set(summary) != allowed_summary or not isinstance(alerts, list) or not alerts:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "partner alert summary schema mismatch")
    if summary["alert_count"] != len(alerts) or summary["highest_severity"] not in ALLOWED_SEVERITIES or summary["top_hazard"] not in ALLOWED_HAZARD_TYPES:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "partner alert summary values are invalid")

    seen_ids: set[str] = set()
    for alert in alerts:
        if set(alert) != allowed_alert:
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "partner alert item schema mismatch")
        if not isinstance(alert["alert_id"], str) or not alert["alert_id"].startswith("alert-") or alert["alert_id"] in seen_ids:
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid partner alert id")
        seen_ids.add(alert["alert_id"])
        if not isinstance(alert["source_event_ids"], list) or len(alert["source_event_ids"]) != 1 or not str(alert["source_event_ids"][0]).startswith(("syn-", "agg-")):
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid partner source event ids")
        if alert["hazard_type"] not in ALLOWED_HAZARD_TYPES or alert["severity"] not in ALLOWED_SEVERITIES:
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid partner alert hazard or severity")
        if not str(alert["road_segment_id"]).startswith(("synthetic-segment-", "redacted-segment-")):
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid partner road segment")
        if not isinstance(alert["confidence"], (int, float)) or not 0 <= alert["confidence"] <= 1:
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid partner alert confidence")
        if not isinstance(alert["first_seen_ms"], int) or not isinstance(alert["last_seen_ms"], int) or alert["first_seen_ms"] > alert["last_seen_ms"]:
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid partner alert timing")
        if alert["status"] != "active" or alert["ttl_seconds"] not in set(TTL_BY_SEVERITY.values()):
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid partner alert lifecycle")
        if alert["navigation_action"] not in set(ACTION_BY_HAZARD_SEVERITY.values()) or alert["authority_action"] not in ALLOWED_AUTHORITY_ACTIONS or alert["priority"] not in set(PRIORITY_BY_SEVERITY.values()):
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid partner alert action")
    _assert_public_response_safe(_json_bytes(payload), "partner-road-alerts")


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")


def _run_git(args: list[str]) -> str:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=PROJECT_ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (subprocess.SubprocessError, OSError):
        return "unavailable"
    return completed.stdout.strip() or "none"


def _safe_git_status() -> dict[str, Any]:
    branch = _run_git(["branch", "--show-current"])
    last_commit = _run_git(["log", "-1", "--format=%h %s"])
    changed_files = [line for line in _run_git(["status", "--short"]).splitlines() if line]
    return {
        "branch": branch,
        "last_commit": last_commit,
        "working_tree": "dirty" if changed_files else "clean",
        "changed_file_count": len(changed_files),
    }


def build_project_status_payload() -> dict[str, Any]:
    """Build a mobile-safe live work status payload without private paths or frames."""
    updated_at = datetime.now(UTC).astimezone(KST).isoformat(timespec="seconds")
    tasks = [
        {
            "id": "status-dashboard",
            "label": "헤르메스 현황/챗봇 브라우저 분리",
            "status": "in_progress",
            "detail": "현황/챗봇은 /hermes, CCTV 객체탐지 대시보드는 /project로 분리했습니다.",
        },
        {
            "id": "mobile-demo",
            "label": "모바일 합성 이벤트 데모",
            "status": "done",
            "detail": "실제 카메라 프레임 없이 합성/집계 이벤트 API를 표시합니다.",
        },
        {
            "id": "privacy-guard",
            "label": "공개 링크 개인정보 보호",
            "status": "done",
            "detail": "공개 응답에 실제 영상, 개인 경로, 토큰 패턴을 내보내지 않습니다.",
        },
        {
            "id": "next-pipeline",
            "label": "작업 PC Logitech CCTV 스트림 연동",
            "status": "queued",
            "detail": "로컬 전용 live-camera 모드에서만 작업 PC 카메라를 확인합니다.",
        },
    ]
    return {
        "schema_version": "project-status.v1",
        "project": "ABC_PROJECT",
        "overall_status": "working",
        "updated_at_kst": updated_at,
        "current_focus": "분리된 현황/챗봇 브라우저와 작업 PC Logitech CCTV 대시보드 구축",
        "refresh_interval_seconds": 10,
        "git": _safe_git_status(),
        "services": [
            {"name": "mobile_dashboard", "status": "online", "endpoint": "/"},
            {"name": "road_hazard_mock_api", "status": "online", "endpoint": "/api/v1/road-hazard-events"},
            {"name": "partner_road_alerts_api", "status": "online", "endpoint": "/api/v1/partner-road-alerts"},
            {"name": "project_status_api", "status": "online", "endpoint": "/api/v1/project-status"},
            {"name": "private_capture_status_api", "status": "online", "endpoint": "/api/v1/private-capture-status"},
            {"name": "work_pc_cctv_stream", "status": "queued", "endpoint": "/api/v1/cctv-stream"},
        ],
        "tasks": tasks,
        "privacy": {
            "mode": "synthetic_or_aggregate_only",
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "publishable": True,
        },
    }


SENSITIVE_QUESTION_TERMS = {
    "password", "passwd", "비밀번호", "api key", "apikey", "secret", "token", "bearer", "oauth", ".env", "credential", "인증", "토큰",
}


def _redacted_public_file_names() -> list[str]:
    return ["landing.html", "index.html", "hermes.html", "app.js", "hermes-chatbot.js", "synthetic_road_preview.svg"]


def build_hermes_chatbot_payload(question: str | None) -> dict[str, Any]:
    """Answer allowlisted project questions only; refuse secrets and commands."""
    normalized = (question or "").strip()
    lowered = normalized.lower()
    refused = False
    if not normalized:
        refused = True
        answer = "질문을 입력해주세요. 이 챗봇은 질문만 가능합니다."
    elif any(term in lowered or term in normalized for term in SENSITIVE_QUESTION_TERMS):
        refused = True
        answer = "민감정보(비밀번호, API 키, 토큰, OAuth, .env, 인증 파일, 개인 영상 원본)는 답변할 수 없습니다. 프로젝트 현황이나 공개 파일명 질문은 가능합니다."
    elif any(term in lowered or term in normalized for term in ["파일", "file", "파일명"]):
        answer = "공개 브라우저 파일명: " + ", ".join(_redacted_public_file_names())
    elif any(term in lowered or term in normalized for term in ["링크", "브라우저", "url"]):
        answer = "브라우저는 / 에서 선택할 수 있습니다. 프로젝트 브라우저는 /project, 헤르메스 확인용은 /hermes 입니다."
    elif any(term in lowered or term in normalized for term in ["상태", "현황", "status", "진행"]):
        status = build_project_status_payload()
        answer = f"ABC_PROJECT 현재 상태: {status['overall_status']}. 현재 포커스는 {status['current_focus']}이며, 공개 서비스는 /project, /hermes, /api/v1/road-hazard-events, /api/v1/project-status 입니다."
    else:
        answer = "ABC_PROJECT 관련 공개 정보만 답변합니다. 예: 현재 상태, 브라우저 링크, 공개 파일명, 공개 API 엔드포인트를 물어볼 수 있습니다."

    payload = {
        "schema_version": "hermes-chatbot.v1",
        "mode": "question_only",
        "question_length": len(normalized),
        "refused": refused,
        "answer": answer,
        "privacy": {
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_secrets": False,
            "publishable": True,
        },
    }
    _assert_hermes_chatbot_payload(payload)
    return payload


def _assert_hermes_chatbot_payload(payload: dict[str, Any]) -> None:
    if payload.get("schema_version") != "hermes-chatbot.v1" or payload.get("mode") != "question_only":
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid hermes chatbot schema")
    privacy = payload.get("privacy", {})
    if privacy.get("contains_real_camera_pixels") is not False or privacy.get("contains_private_paths") is not False or privacy.get("contains_secrets") is not False or privacy.get("publishable") is not True:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "unsafe hermes chatbot privacy flags")


def build_private_capture_status_payload(capture_dir: Path | None = None) -> dict[str, Any]:
    """Build an aggregate-only private capture status without exposing private details."""
    configured = capture_dir is not None
    folder_available = False
    frame_count = 0
    status = "unconfigured"

    if configured:
        try:
            folder_available = capture_dir.is_dir()
            if not folder_available:
                status = "missing"
            else:
                frame_count = sum(
                    1
                    for child in capture_dir.iterdir()
                    if child.is_file() and child.suffix.lower() in SUPPORTED_FRAME_SUFFIXES
                )
                status = "ready" if frame_count else "empty"
        except OSError:
            folder_available = False
            frame_count = 0
            status = "error"

    payload = {
        "schema_version": "private-capture-status.v1",
        "service": "abc-project-mobile-mock-api",
        "privacy": {
            "mode": "private_aggregate_only",
            "synthetic_or_aggregate_only": True,
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_private_filenames": False,
            "contains_private_media_urls": False,
            "contains_commands": False,
            "publishes_frame_files": False,
            "publishable": True,
        },
        "capture_status": {
            "configured": configured,
            "folder_available": folder_available,
            "status": status,
            "frame_count": frame_count,
            "supported_image_count": frame_count,
            "published_pixels": 0,
            "public_media_files": 0,
            "path_redacted": True,
        },
    }
    _assert_private_capture_status_payload(payload)
    return payload


def _assert_private_capture_status_payload(payload: dict[str, Any]) -> None:
    privacy = payload.get("privacy", {})
    status = payload.get("capture_status", {})
    required_false = (
        "contains_real_camera_pixels",
        "contains_private_paths",
        "contains_private_filenames",
        "contains_private_media_urls",
        "contains_commands",
        "publishes_frame_files",
    )
    if payload.get("schema_version") != "private-capture-status.v1":
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid private capture status schema")
    if privacy.get("synthetic_or_aggregate_only") is not True or privacy.get("publishable") is not True:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "private capture status privacy flags are unsafe")
    if any(privacy.get(key) is not False for key in required_false):
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "private capture status exposes private data")
    if status.get("path_redacted") is not True or status.get("published_pixels") != 0 or status.get("public_media_files") != 0:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "private capture status redaction failed")
    if status.get("status") not in CAPTURE_STATUS_VALUES:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid private capture status value")
    for key in ("frame_count", "supported_image_count"):
        if not isinstance(status.get(key), int) or status[key] < 0:
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid private capture aggregate count")


def _assert_public_response_safe(body: bytes, route: str) -> None:
    for pattern in FORBIDDEN_RESPONSE_PATTERNS:
        if pattern in body:
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, f"public response safety check failed for {route}")


class MockApiHandler(BaseHTTPRequestHandler):
    """HTTP handler exposing health, road hazard API, and dashboard assets."""

    server_version = "ABCProjectMockAPI/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - stdlib signature
        # Keep the default access log quiet to avoid leaking headers or local paths.
        return

    def _send_bytes(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = _json_bytes(payload)
        _assert_public_response_safe(body, "json")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_error_json(self, status: HTTPStatus, message: str) -> None:
        self._send_json(status, {"error": status.phrase, "message": message})

    def _send_static(self, path: str) -> bool:
        if "\\" in path or unquote(path) != path or ".." in path:
            raise ApiError(HTTPStatus.NOT_FOUND, "unknown endpoint")
        route = STATIC_ROUTES.get(path)
        if route is None:
            return False
        file_path, content_type = route
        resolved = file_path.resolve()
        if not resolved.is_file() or MOBILE_DIR.resolve() not in resolved.parents:
            raise ApiError(HTTPStatus.NOT_FOUND, "unknown endpoint")
        body = resolved.read_bytes()
        _assert_public_response_safe(body, path)
        self._send_bytes(HTTPStatus.OK, body, content_type)
        return True

    def _send_cctv_stream(self) -> None:
        """Stream the work PC Logitech camera as MJPEG when explicitly enabled."""
        if getattr(self.server, "enable_live_camera", False) is not True:
            raise ApiError(HTTPStatus.FORBIDDEN, "live camera stream is disabled on this server")
        camera_index = int(getattr(self.server, "camera_index", 0))
        camera_source = str(getattr(self.server, "camera_source", "index"))
        camera_bridge_url = getattr(self.server, "camera_bridge_url", None)
        if camera_source not in {"index", "bridge_url"}:
            raise ApiError(HTTPStatus.BAD_REQUEST, "live camera source is not supported")
        if camera_source == "bridge_url" and not validate_bridge_url_local_only(camera_bridge_url):
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "local camera bridge is not safely configured")
        try:
            import cv2  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "opencv-python is required for live camera streaming") from exc

        capture_source = camera_bridge_url if camera_source == "bridge_url" else camera_index
        capture = cv2.VideoCapture(capture_source)
        if not capture.isOpened():
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "work PC Logitech camera is not available")
        capture.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        capture.set(cv2.CAP_PROP_FPS, 30)

        boundary = "abcprojectframe"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()

        try:
            while True:
                ok, frame = capture.read()
                if not ok:
                    time.sleep(0.05)
                    continue
                encoded_ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
                if not encoded_ok:
                    continue
                chunk = encoded.tobytes()
                self.wfile.write(f"--{boundary}\r\n".encode("ascii"))
                self.wfile.write(b"Content-Type: image/jpeg\r\n")
                self.wfile.write(f"Content-Length: {len(chunk)}\r\n\r\n".encode("ascii"))
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            capture.release()

    def do_GET(self) -> None:  # noqa: N802 - stdlib method name
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/healthz":
                self._send_json(HTTPStatus.OK, {
                    "status": "ok",
                    "service": "abc-project-mobile-mock-api",
                    "contract_version": "road-hazard-events.v1",
                    "dashboard": "same-origin",
                })
                return

            if parsed.path == "/api/v1/road-hazard-events":
                feed_config = getattr(self.server, "event_feed_config", EventFeedConfig())
                payload = build_response_payload(parse_qs(parsed.query, keep_blank_values=False), feed_config)
                self._send_json(HTTPStatus.OK, payload)
                return

            if parsed.path == "/api/v1/partner-road-alerts":
                feed_config = getattr(self.server, "event_feed_config", EventFeedConfig())
                payload = build_partner_alerts_payload(parse_qs(parsed.query, keep_blank_values=False), feed_config)
                self._send_json(HTTPStatus.OK, payload)
                return

            if parsed.path == "/api/v1/project-status":
                self._send_json(HTTPStatus.OK, build_project_status_payload())
                return

            if parsed.path == "/api/v1/private-capture-status":
                capture_dir = getattr(self.server, "private_capture_dir", None)
                self._send_json(HTTPStatus.OK, build_private_capture_status_payload(capture_dir))
                return

            if parsed.path == "/api/v1/cctv-stream":
                self._send_cctv_stream()
                return

            if parsed.path == "/api/v1/hermes-chatbot":
                question = _single_query_value(parse_qs(parsed.query, keep_blank_values=False), "q")
                self._send_json(HTTPStatus.OK, build_hermes_chatbot_payload(question))
                return

            if self._send_static(parsed.path):
                return
        except ApiError as exc:
            self._send_error_json(exc.status, exc.message)
            return
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "unknown endpoint")

    def do_POST(self) -> None:  # noqa: N802 - stdlib method name
        self._send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "mock API is read-only")

    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST


def run(
    host: str = "127.0.0.1",
    port: int = 8010,
    private_capture_dir: Path | None = None,
    event_feed_config: EventFeedConfig | None = None,
    enable_live_camera: bool = False,
    camera_index: int = 0,
    camera_source: str = "index",
    camera_bridge_url: str | None = None,
) -> None:
    """Run the local mock API + dashboard server."""
    event_feed_config = event_feed_config or EventFeedConfig()
    if enable_live_camera and host not in LOOPBACK_HOSTS:
        raise ValueError("live camera stream is allowed only on loopback host")
    if camera_source not in {"index", "bridge_url"}:
        raise ValueError("live camera source is not supported")
    if enable_live_camera and camera_source == "bridge_url" and not validate_bridge_url_local_only(camera_bridge_url):
        raise ValueError("local camera bridge is not safely configured")
    load_event_feed(event_feed_config)
    for route_path, (file_path, _content_type) in STATIC_ROUTES.items():
        if not file_path.is_file():
            raise FileNotFoundError(f"static route {route_path} missing file: {file_path}")
    server = ThreadingHTTPServer((host, port), MockApiHandler)
    server.private_capture_dir = private_capture_dir
    server.event_feed_config = event_feed_config
    server.enable_live_camera = enable_live_camera
    server.camera_index = camera_index
    server.camera_source = camera_source
    server.camera_bridge_url = camera_bridge_url
    print(f"ABC_PROJECT mobile dashboard + mock API listening on http://{host}:{port}/")
    print(f"Canonical API: http://{host}:{port}/api/v1/road-hazard-events")
    print(f"Event feed mode: {event_feed_config.mode}")
    print(f"Private capture status API: http://{host}:{port}/api/v1/private-capture-status")
    print(f"Live CCTV stream: {'enabled' if enable_live_camera else 'disabled'}")
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ABC_PROJECT privacy-safe mobile dashboard + mock API server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host; default keeps the API local-only")
    parser.add_argument("--port", type=int, default=8010, help="Bind port")
    parser.add_argument("--private-capture-dir", type=Path, default=None, help="Optional private folder to count aggregate frame status only; path is never served")
    parser.add_argument("--event-feed-mode", default="synthetic", help="Event feed mode: synthetic or private_aggregate")
    parser.add_argument("--aggregate-events-path", type=Path, default=None, help="Adapter-generated public road-hazard-events.v1 JSON; path is never served")
    parser.add_argument("--enable-live-camera", action="store_true", help="Enable work PC Logitech camera MJPEG stream at /api/v1/cctv-stream")
    parser.add_argument("--camera-index", type=int, default=0, help="OpenCV camera index for the work PC Logitech CCTV stream")
    parser.add_argument("--camera-source", choices=["index", "bridge_url"], default="index", help="Live camera source; bridge_url must remain local/private and is never printed")
    parser.add_argument("--camera-bridge-url", default=None, help="Local/private Windows-to-WSL bridge URL; value is never printed")
    args = parser.parse_args()
    event_feed_config = EventFeedConfig(mode=args.event_feed_mode, aggregate_events_path=args.aggregate_events_path)
    run(
        host=args.host,
        port=args.port,
        private_capture_dir=args.private_capture_dir,
        event_feed_config=event_feed_config,
        enable_live_camera=args.enable_live_camera,
        camera_index=args.camera_index,
        camera_source=args.camera_source,
        camera_bridge_url=args.camera_bridge_url,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
