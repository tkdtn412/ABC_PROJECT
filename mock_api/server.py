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
import os
import select
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from scripts.validate_api_contract import validate_payload
from scripts.check_windows_wsl_camera_bridge_readiness import validate_bridge_url_local_only
from vision_demo.model_inference import (
    ModelConfig,
    build_model_status_payload,
    draw_detections_on_jpeg,
    filter_detections_by_road_roi,
    infer_detections_from_jpeg,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MOBILE_DIR = PROJECT_ROOT / "mobile_test"
FIXTURE_PATH = MOBILE_DIR / "api" / "v1" / "road_hazard_events.sample.json"

ALLOWED_HAZARD_TYPES = {"pothole", "fallen_object", "stopped_vehicle", "trash", "wild_animal", "road_damage"}
ALLOWED_SEVERITIES = {"low", "medium", "high"}
ALLOWED_PARTNER_AUDIENCES = {"all", "navigation", "road_authority"}
ALLOWED_ROAD_ROI_PRESETS = {"all", "lower_road", "center_lane"}
ROAD_ROI_PROFILE_BY_PRESET = {
    "all": {"profile_id": "full_scene_v1", "scope": "all"},
    "lower_road": {"profile_id": "lower_road_v1", "scope": "road_surface"},
    "center_lane": {"profile_id": "center_lane_v1", "scope": "lane_area"},
}
SYNTHETIC_ROI_EVENT_IDS = {
    "lower_road": {"syn-0000", "syn-0001", "syn-0002", "syn-0005", "syn-0006", "syn-0008"},
    "center_lane": {"syn-0000", "syn-0002", "syn-0006", "syn-0008"},
}
MAX_LIMIT = 100
DUPLICATE_MERGE_WINDOW_MS = 1000
LIVE_OVERLAY_TTL_SECONDS = 1.0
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
    ("trash", "low"): "caution",
    ("trash", "medium"): "avoid_object",
    ("trash", "high"): "avoid_object",
    ("wild_animal", "low"): "caution",
    ("wild_animal", "medium"): "caution",
    ("wild_animal", "high"): "avoid_object",
    ("road_damage", "low"): "monitor",
    ("road_damage", "medium"): "slow_down",
    ("road_damage", "high"): "slow_down",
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
    ("trash", "low"): "monitor",
    ("trash", "medium"): "dispatch_inspection",
    ("trash", "high"): "dispatch_clearance",
    ("wild_animal", "low"): "monitor",
    ("wild_animal", "medium"): "traffic_control_review",
    ("wild_animal", "high"): "dispatch_incident_response",
    ("road_damage", "low"): "monitor",
    ("road_damage", "medium"): "schedule_inspection",
    ("road_damage", "high"): "dispatch_repair",
}
ALLOWED_AUTHORITY_ACTIONS = set(AUTHORITY_ACTION_BY_HAZARD_SEVERITY.values())
PRIORITY_BY_SEVERITY = {"low": "monitor", "medium": "normal", "high": "urgent"}
TTL_BY_SEVERITY = {"low": 60, "medium": 180, "high": 300}
KST = timezone(timedelta(hours=9), name="KST")


def stabilize_live_detections(
    detections: list[dict[str, object]],
    last_non_empty: dict[str, object] | None,
    now: float,
    hold_seconds: float = 0.0,
) -> tuple[list[dict[str, object]], dict[str, object] | None, bool]:
    """Return only detections from the current frame so overlays cannot freeze."""
    if detections:
        snapshot = {"at": now, "detections": detections}
        return detections, snapshot, False
    return [], last_non_empty, False


class MjpegBridgeRelay:
    """Single-upstream MJPEG relay so multiple browsers can share one ffmpeg bridge."""

    def __init__(self, bridge_url: str) -> None:
        self.bridge_url = bridge_url
        self._condition = threading.Condition()
        self._frame: bytes | None = None
        self._frame_id = 0
        self._last_error = "not connected"
        self._started = False
        self._first_frame_at = 0.0
        self._last_frame_at = 0.0

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        thread = threading.Thread(target=self._run, name="abc-project-mjpeg-bridge-relay", daemon=True)
        thread.start()

    def wait_for_frame(self, previous_id: int = 0, timeout: float = 8.0) -> tuple[int, bytes | None, str]:
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._frame_id <= previous_id and time.monotonic() < deadline:
                self._condition.wait(timeout=max(0.05, deadline - time.monotonic()))
            return self._frame_id, self._frame, self._last_error

    def _set_error(self, message: str) -> None:
        with self._condition:
            self._last_error = message
            self._condition.notify_all()

    def _set_frame(self, frame: bytes) -> None:
        with self._condition:
            self._frame = frame
            self._frame_id += 1
            now = time.monotonic()
            if self._first_frame_at <= 0.0:
                self._first_frame_at = now
            self._last_frame_at = now
            self._last_error = "ok"
            self._condition.notify_all()

    def stats(self) -> dict[str, Any]:
        with self._condition:
            elapsed = max(0.001, self._last_frame_at - self._first_frame_at) if self._first_frame_at > 0 else 0.0
            return {
                "frame_id": self._frame_id,
                "stream_fps": round(self._frame_id / elapsed, 2) if elapsed > 0 else 0.0,
                "last_error": self._last_error,
            }

    def _run(self) -> None:
        buffer = b""
        while True:
            try:
                request = urllib.request.Request(self.bridge_url, headers={"User-Agent": "ABC_PROJECT-local-camera-relay/1"})
                with urllib.request.urlopen(request, timeout=8) as response:
                    self._set_error("connected")
                    while True:
                        chunk = response.read(16384)
                        if not chunk:
                            raise EOFError("camera bridge closed")
                        buffer += chunk
                        while True:
                            start = buffer.find(b"\xff\xd8")
                            if start < 0:
                                buffer = buffer[-2048:]
                                break
                            end = buffer.find(b"\xff\xd9", start + 2)
                            if end < 0:
                                if start > 0:
                                    buffer = buffer[start:]
                                if len(buffer) > 4_000_000:
                                    buffer = buffer[-1_000_000:]
                                break
                            self._set_frame(buffer[start:end + 2])
                            buffer = buffer[end + 2:]
            except Exception as exc:  # noqa: BLE001 - relay must keep retrying in background
                self._set_error(type(exc).__name__)
                time.sleep(0.5)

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
FORBIDDEN_PUBLIC_JSON_KEYS = {
    "bbox",
    "bbox_norm",
    "bounding_box",
    "model_class",
    "model_classes",
    "polygon",
    "mask",
    "roi_geometry",
    "roi_points",
    "roi_polygon",
}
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
    "/hermes-dashboard.js": (MOBILE_DIR / "hermes-dashboard.js", "application/javascript; charset=utf-8"),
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


def _parse_road_roi(query: dict[str, list[str]]) -> str:
    """Parse an allowlisted ROI preset without accepting geometry, paths, or URLs."""
    raw_preset = _single_query_value(query, "road_roi")
    roi_filter = _parse_bool_query(query, "roi_filter")
    if raw_preset is None:
        return "lower_road" if roi_filter else "all"
    preset = raw_preset.strip().lower()
    if preset not in ALLOWED_ROAD_ROI_PRESETS:
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'road_roi' is not supported")
    if roi_filter and preset == "all":
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'roi_filter' conflicts with road_roi=all")
    return preset


def _event_matches_road_roi(event: dict[str, Any], road_roi: str) -> bool:
    """Apply coarse server-side ROI presets without exposing geometry or boxes."""
    if road_roi == "all":
        return True
    event_id = str(event.get("event_id", ""))
    if event_id.startswith("syn-"):
        return event_id in SYNTHETIC_ROI_EVENT_IDS[road_roi]
    # Private aggregate events are already redacted contract events. Treat them as
    # upstream ROI-screened rather than requiring bbox/geometry in this public API.
    return event.get("source") == "private_aggregate_adapter"


def _build_roi_filter_summary(road_roi: str, candidate_count: int, included_count: int) -> dict[str, Any]:
    profile = ROAD_ROI_PROFILE_BY_PRESET[road_roi]
    return {
        "schema_version": "redacted-road-roi-filter.v1",
        "applied": road_roi != "all",
        "preset": road_roi,
        "profile_id": profile["profile_id"],
        "scope": profile["scope"],
        "source": "server_configured",
        "candidate_count": candidate_count,
        "included_count": included_count,
        "excluded_count": candidate_count - included_count,
        "contains_roi_geometry": False,
        "contains_bounding_boxes": False,
        "contains_private_paths": False,
        "contains_media_references": False,
    }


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
    road_roi = _parse_road_roi(query)

    events = payload["events"]
    if hazard_type is not None:
        events = [event for event in events if event["hazard_type"] == hazard_type]
    if severity is not None:
        events = [event for event in events if event["severity"] == severity]
    if min_confidence is not None:
        events = [event for event in events if event["confidence"] >= min_confidence]
    roi_candidate_count = len(events)
    if road_roi != "all":
        events = [event for event in events if _event_matches_road_roi(event, road_roi)]
    roi_included_count = len(events)
    if merge_duplicates:
        events = merge_duplicate_events(events)
    if limit is not None:
        events = events[:limit]

    if not events:
        raise ApiError(HTTPStatus.NOT_FOUND, "no publishable road hazard events matched the requested filters")

    payload["events"] = events
    payload["roi_filter"] = _build_roi_filter_summary(road_roi, roi_candidate_count, roi_included_count)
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
    for key in ("hazard_type", "min_confidence", "road_roi", "roi_filter"):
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


def _safe_cron_status() -> dict[str, Any]:
    """Summarize manager cron state without exposing prompts, Slack IDs, or paths."""
    jobs_path = Path(os.environ.get("HERMES_MANAGER_CRON_JOBS_JSON", "/home/jjy_laptop/.hermes/profiles/manager/cron/jobs.json"))
    try:
        data = json.loads(jobs_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"available": False, "overall": "unknown", "active_count": 0, "paused_count": 0, "error_count": 0, "jobs": []}

    jobs = []
    active_count = paused_count = error_count = 0
    for raw_job in data.get("jobs", []):
        state = str(raw_job.get("state") or "unknown")
        enabled = bool(raw_job.get("enabled"))
        last_status = str(raw_job.get("last_status") or "unknown")
        if enabled and state != "paused":
            active_count += 1
        if state == "paused" or not enabled:
            paused_count += 1
        if last_status == "error":
            error_count += 1
        jobs.append({
            "id": str(raw_job.get("id") or "unknown"),
            "name": str(raw_job.get("name") or "unnamed job"),
            "schedule": str(raw_job.get("schedule_display") or "unknown"),
            "state": state,
            "enabled": enabled,
            "last_status": last_status,
            "last_run_at": raw_job.get("last_run_at"),
            "paused_at": raw_job.get("paused_at"),
        })

    if active_count > 0:
        overall = "working"
    elif paused_count > 0 and active_count == 0:
        overall = "paused"
    else:
        overall = "idle"
    return {"available": True, "overall": overall, "active_count": active_count, "paused_count": paused_count, "error_count": error_count, "jobs": jobs}


def _read_json_file_safely(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _nonnegative_int(value: Any) -> int:
    try:
        numeric = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return numeric if numeric > 0 else 0


def _read_camera_readiness_raw_payload() -> dict[str, Any] | None:
    """Read the latest local readiness payload without exposing its source path."""
    candidates: list[Path] = []
    configured_path = os.environ.get("ABC_CAMERA_READINESS_STATUS_JSON")
    if configured_path:
        candidates.append(Path(configured_path))
    candidates.extend(
        [
            Path("/tmp/abc_project_multi_camera_readiness.json"),
            Path("/tmp/abc_project_camera_bridge_readiness.json"),
        ]
    )
    for candidate in candidates:
        payload = _read_json_file_safely(candidate)
        if payload is not None:
            return payload
    return None


def _public_camera_readiness_summary(raw_payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Convert local-only camera probes into a public-safe aggregate summary."""
    raw_payload = raw_payload if raw_payload is not None else _read_camera_readiness_raw_payload()
    privacy = {
        "mode": "redacted_aggregate_only",
        "synthetic_or_aggregate_only": True,
        "contains_real_camera_pixels": False,
        "contains_private_paths": False,
        "contains_private_filenames": False,
        "contains_private_media_urls": False,
        "contains_device_details": False,
        "contains_commands": False,
        "publishes_frame_files": False,
        "publishable": True,
    }
    if not raw_payload:
        summary = {
            "schema_version": "redacted-camera-readiness-summary.v1",
            "source": "local_probe_summary",
            "status": "unknown",
            "camera_count_requested": 2,
            "camera_count_ready": 0,
            "all_minimum_met": False,
            "all_target_met": False,
            "min_frames_observed": 0,
            "total_frames_read": 0,
            "latest_probe_available": False,
            "privacy": privacy,
        }
        _assert_camera_readiness_summary(summary)
        return summary

    raw_checks = raw_payload.get("checks")
    checks: dict[str, Any] = raw_checks if isinstance(raw_checks, dict) else {}
    raw_cameras = raw_payload.get("cameras")
    cameras: list[Any] = raw_cameras if isinstance(raw_cameras, list) else []
    frames_by_camera = [_nonnegative_int(camera.get("frames_read")) for camera in cameras if isinstance(camera, dict)]
    camera_count_requested = _nonnegative_int(checks.get("camera_count_requested")) or len(frames_by_camera) or 1
    camera_count_ready = sum(1 for frames in frames_by_camera if frames > 0)
    if not frames_by_camera and "frames_read" in checks:
        frames = _nonnegative_int(checks.get("frames_read"))
        frames_by_camera = [frames]
        camera_count_ready = 1 if frames > 0 else 0

    all_minimum_met = bool(checks.get("all_minimum_met"))
    all_target_met = bool(checks.get("all_target_met"))
    source_status = str(raw_payload.get("status") or "unknown")
    if all_target_met or source_status.endswith("target_met") or source_status == "bridge_ready_local_only":
        status = "ready"
    elif all_minimum_met or "minimum_met" in source_status or camera_count_ready == camera_count_requested:
        status = "partial"
    elif camera_count_ready > 0:
        status = "partial"
    elif source_status in {"missing_opencv", "bridge_unconfigured", "camera_unavailable", "bridge_unreachable", "unsafe_bridge_url"}:
        status = "not_ready"
    else:
        status = "unknown"

    summary = {
        "schema_version": "redacted-camera-readiness-summary.v1",
        "source": "local_probe_summary",
        "status": status,
        "camera_count_requested": max(1, camera_count_requested),
        "camera_count_ready": min(max(0, camera_count_ready), max(1, camera_count_requested)),
        "all_minimum_met": all_minimum_met,
        "all_target_met": all_target_met,
        "min_frames_observed": min(frames_by_camera) if frames_by_camera else 0,
        "total_frames_read": sum(frames_by_camera),
        "latest_probe_available": True,
        "privacy": privacy,
    }
    _assert_camera_readiness_summary(summary)
    return summary


def _assert_camera_readiness_summary(payload: dict[str, Any]) -> None:
    privacy = payload.get("privacy", {})
    required_false = (
        "contains_real_camera_pixels",
        "contains_private_paths",
        "contains_private_filenames",
        "contains_private_media_urls",
        "contains_device_details",
        "contains_commands",
        "publishes_frame_files",
    )
    if payload.get("schema_version") != "redacted-camera-readiness-summary.v1":
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid camera readiness summary schema")
    if privacy.get("synthetic_or_aggregate_only") is not True or privacy.get("publishable") is not True:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "unsafe camera readiness privacy flags")
    if any(privacy.get(key) is not False for key in required_false):
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "camera readiness summary exposes private data")
    if payload.get("status") not in {"ready", "partial", "not_ready", "unknown"}:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid camera readiness status")


def _public_model_live_readiness_summary(server_context: Any | None = None) -> dict[str, Any]:
    """Summarize model/live detection readiness without paths, frames, boxes, or device details."""
    model_path = getattr(server_context, "model_path", None) if server_context is not None else None
    confidence_threshold = float(getattr(server_context, "model_confidence_threshold", 0.60)) if server_context is not None else 0.60
    input_size = int(getattr(server_context, "model_input_size", 640)) if server_context is not None else 640
    model_status = build_model_status_payload(ModelConfig(
        model_path=model_path,
        confidence_threshold=confidence_threshold,
        input_size=input_size,
        class_names=getattr(server_context, "model_class_names", None) if server_context is not None else None,
    ))
    checks = model_status.get("checks", {})
    live_camera_enabled = bool(getattr(server_context, "enable_live_camera", False)) if server_context is not None else False
    latest_detector_stats = getattr(server_context, "latest_detector_stats", {}) if server_context is not None else {}
    latest_stream_detections = getattr(server_context, "latest_stream_detections", []) if server_context is not None else []
    latest_stream_detections_at = float(getattr(server_context, "latest_stream_detections_at", 0.0) or 0.0) if server_context is not None else 0.0
    detector_age_ms = 0
    if isinstance(latest_detector_stats, dict):
        detector_age_ms = max(0, int(latest_detector_stats.get("updated_age_ms", 0) or 0))
    fresh = latest_stream_detections_at > 0 and (time.monotonic() - latest_stream_detections_at) <= LIVE_OVERLAY_TTL_SECONDS
    detection_count = len(latest_stream_detections) if fresh and isinstance(latest_stream_detections, list) else 0
    model_ready = bool(checks.get("model_loaded"))
    live_detection_supported = bool(live_camera_enabled and model_ready)
    if model_ready and live_detection_supported:
        status = "ready"
    elif model_ready or live_camera_enabled:
        status = "partial"
    else:
        status = "not_ready"
    summary = {
        "schema_version": "redacted-model-live-readiness-summary.v1",
        "status": status,
        "model_status": model_status.get("status", "unknown"),
        "model_configured": bool(checks.get("model_configured")),
        "model_path_redacted": checks.get("model_path_redacted") is True,
        "model_loaded": model_ready,
        "opencv_dnn_available": bool(checks.get("opencv_dnn_available")),
        "live_camera_enabled": live_camera_enabled,
        "live_detection_supported": live_detection_supported,
        "latest_detector_fresh": bool(fresh),
        "latest_detection_count": detection_count,
        "detector_age_bucket": "fresh" if fresh else ("stale" if detector_age_ms else "none"),
        "confidence_threshold_percent": int(round(confidence_threshold * 100)),
        "input_size": input_size,
        "privacy": {
            "mode": "redacted_aggregate_only",
            "synthetic_or_aggregate_only": True,
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_private_filenames": False,
            "contains_private_media_urls": False,
            "contains_device_details": False,
            "contains_commands": False,
            "publishes_frame_files": False,
            "publishes_detection_boxes": False,
            "publishable": True,
        },
    }
    _assert_model_live_readiness_summary(summary)
    return summary


def _assert_model_live_readiness_summary(payload: dict[str, Any]) -> None:
    privacy = payload.get("privacy", {})
    required_false = (
        "contains_real_camera_pixels",
        "contains_private_paths",
        "contains_private_filenames",
        "contains_private_media_urls",
        "contains_device_details",
        "contains_commands",
        "publishes_frame_files",
        "publishes_detection_boxes",
    )
    if payload.get("schema_version") != "redacted-model-live-readiness-summary.v1":
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid model live readiness schema")
    if payload.get("status") not in {"ready", "partial", "not_ready", "unknown"}:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid model live readiness status")
    if privacy.get("publishable") is not True or any(privacy.get(key) is not False for key in required_false):
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid model live readiness privacy flags")


def _public_model_status_summary(server: Any | None = None) -> dict[str, Any]:
    """Return coarse model readiness without model paths, filenames, or exceptions."""
    model_path = getattr(server, "model_path", None) if server is not None else None
    confidence_threshold = float(getattr(server, "model_confidence_threshold", 0.60)) if server is not None else 0.60
    input_size = int(getattr(server, "model_input_size", 640)) if server is not None else 640
    class_names = getattr(server, "model_class_names", None) if server is not None else None
    payload = build_model_status_payload(ModelConfig(
        model_path=model_path,
        confidence_threshold=confidence_threshold,
        input_size=input_size,
        class_names=class_names,
    ))
    checks = payload.get("checks", {}) if isinstance(payload.get("checks"), dict) else {}
    summary = {
        "schema_version": "redacted-model-status-summary.v1",
        "source": "local_model_status_summary",
        "status": payload.get("status", "unknown"),
        "model_configured": bool(checks.get("model_configured")),
        "model_file_present": bool(checks.get("model_file_present")),
        "opencv_available": bool(checks.get("opencv_available")),
        "opencv_dnn_available": bool(checks.get("opencv_dnn_available")),
        "confidence_threshold_percent": int(round(confidence_threshold * 100)),
        "input_size": input_size,
        "privacy": {
            "mode": "redacted_model_metadata_only",
            "synthetic_or_aggregate_only": True,
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_private_filenames": False,
            "contains_private_media_urls": False,
            "contains_commands": False,
            "publishes_frame_files": False,
            "publishable": True,
        },
    }
    _assert_model_status_summary(summary)
    return summary


def _assert_model_status_summary(payload: dict[str, Any]) -> None:
    privacy = payload.get("privacy", {})
    required_false = (
        "contains_real_camera_pixels",
        "contains_private_paths",
        "contains_private_filenames",
        "contains_private_media_urls",
        "contains_commands",
        "publishes_frame_files",
    )
    if payload.get("schema_version") != "redacted-model-status-summary.v1":
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid model status summary schema")
    if privacy.get("synthetic_or_aggregate_only") is not True or privacy.get("publishable") is not True:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "unsafe model status privacy flags")
    if any(privacy.get(key) is not False for key in required_false):
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "model status summary exposes private data")
    if payload.get("status") not in {"model_unconfigured", "opencv_unavailable", "model_file_missing", "model_ready_local_only", "model_load_failed", "opencv_dnn_unavailable", "unknown"}:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid model status")


def _public_live_detection_summary(server: Any | None = None) -> dict[str, Any]:
    """Return live detection aggregate only; never expose boxes, frame IDs, or model classes."""
    enabled = bool(getattr(server, "enable_live_camera", False)) if server is not None else False
    model_configured = getattr(server, "model_path", None) is not None if server is not None else False
    latest_at = float(getattr(server, "latest_stream_detections_at", 0.0)) if server is not None else 0.0
    age_ms = int((time.monotonic() - latest_at) * 1000) if latest_at > 0.0 else None
    fresh = bool(age_ms is not None and age_ms <= int(LIVE_OVERLAY_TTL_SECONDS * 1000))
    raw_detections = getattr(server, "latest_stream_detections", []) if server is not None else []
    detections = raw_detections if isinstance(raw_detections, list) and fresh else []
    by_hazard_type: dict[str, int] = {}
    confidences: list[float] = []
    for detection in detections:
        if not isinstance(detection, dict):
            continue
        hazard_type = str(detection.get("hazard_type") or "unknown")
        if hazard_type not in ALLOWED_HAZARD_TYPES and hazard_type != "object_candidate":
            hazard_type = "unknown"
        by_hazard_type[hazard_type] = by_hazard_type.get(hazard_type, 0) + 1
        try:
            confidences.append(float(detection.get("confidence", 0.0)))
        except (TypeError, ValueError):
            continue
    detector_stats = getattr(server, "latest_detector_stats", {}) if server is not None else {}
    stream_stats = getattr(server, "latest_stream_stats", {}) if server is not None else {}
    detector_stats = detector_stats if isinstance(detector_stats, dict) else {}
    stream_stats = stream_stats if isinstance(stream_stats, dict) else {}
    status = "stream_disabled"
    if enabled and not model_configured:
        status = "model_unconfigured"
    elif enabled and not fresh:
        status = "no_fresh_detections"
    elif enabled:
        status = "fresh_detections" if detections else "fresh_no_detections"
    summary = {
        "schema_version": "redacted-live-detection-summary.v1",
        "source": "local_live_detection_aggregate",
        "status": status,
        "fresh": fresh,
        "detection_count": len(detections),
        "detections_by_hazard_type": by_hazard_type,
        "max_confidence_percent": int(round(max(confidences) * 100)) if confidences else 0,
        "detection_fps": round(float(detector_stats.get("detection_fps", 0.0) or 0.0), 2),
        "stream_fps": round(float(stream_stats.get("stream_fps", 0.0) or 0.0), 2),
        "updated_age_ms": age_ms,
        "overlay_ttl_ms": int(LIVE_OVERLAY_TTL_SECONDS * 1000),
        "privacy": {
            "mode": "redacted_live_detection_aggregate_only",
            "synthetic_or_aggregate_only": True,
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_private_filenames": False,
            "contains_private_media_urls": False,
            "contains_device_details": False,
            "contains_commands": False,
            "contains_bounding_boxes": False,
            "contains_fine_model_classes": False,
            "publishes_frame_files": False,
            "publishable": True,
        },
    }
    _assert_live_detection_summary(summary)
    return summary


def _assert_live_detection_summary(payload: dict[str, Any]) -> None:
    privacy = payload.get("privacy", {})
    required_false = (
        "contains_real_camera_pixels",
        "contains_private_paths",
        "contains_private_filenames",
        "contains_private_media_urls",
        "contains_device_details",
        "contains_commands",
        "contains_bounding_boxes",
        "contains_fine_model_classes",
        "publishes_frame_files",
    )
    if payload.get("schema_version") != "redacted-live-detection-summary.v1":
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid live detection summary schema")
    if privacy.get("synthetic_or_aggregate_only") is not True or privacy.get("publishable") is not True:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "unsafe live detection privacy flags")
    if any(privacy.get(key) is not False for key in required_false):
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "live detection summary exposes private data")
    if payload.get("status") not in {"stream_disabled", "model_unconfigured", "no_fresh_detections", "fresh_no_detections", "fresh_detections"}:
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "invalid live detection status")


def _next_pipeline_task_status(automation_status: str) -> str:
    """Keep project-status tasks consistent with the redacted automation state."""
    if automation_status == "working":
        return "in_progress"
    if automation_status == "paused":
        return "paused"
    return "queued"


def build_project_status_payload(server: Any | None = None) -> dict[str, Any]:
    """Build a mobile-safe live work status payload without private paths or frames."""
    updated_at = datetime.now(UTC).astimezone(KST).isoformat(timespec="seconds")
    cron = _safe_cron_status()
    automation_status = cron["overall"]
    active_automation = automation_status == "working"
    next_pipeline_status = _next_pipeline_task_status(automation_status)
    tasks = [
        {
            "id": "status-dashboard",
            "label": "헤르메스 현황/챗봇 브라우저 분리",
            "status": "done",
            "detail": "작업 상태 표시창은 /hermes로 이동했고, CCTV 객체탐지 대시보드는 /project에만 남겼습니다.",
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
            "status": next_pipeline_status,
            "detail": "실제 프레임 공개 없이 2대 카메라 준비 상태를 집계값으로만 확인합니다.",
        },
    ]
    camera_readiness = _public_camera_readiness_summary()
    model_live_readiness = _public_model_live_readiness_summary(server)
    model_status = _public_model_status_summary(server)
    live_detection = _public_live_detection_summary(server)
    return {
        "schema_version": "project-status.v1",
        "project": "ABC_PROJECT",
        "overall_status": automation_status,
        "updated_at_kst": updated_at,
        "current_focus": "자동 작업 일시중단" if not active_automation else "자동 작업 실행 중",
        "refresh_interval_seconds": 10,
        "git": _safe_git_status(),
        "automation": cron,
        "camera_readiness": camera_readiness,
        "model_live_readiness": model_live_readiness,
        "model_status": model_status,
        "live_detection": live_detection,
        "services": [
            {"name": "mobile_dashboard", "status": "online", "endpoint": "/"},
            {"name": "road_hazard_mock_api", "status": "online", "endpoint": "/api/v1/road-hazard-events"},
            {"name": "partner_road_alerts_api", "status": "online", "endpoint": "/api/v1/partner-road-alerts"},
            {"name": "project_status_api", "status": "online", "endpoint": "/api/v1/project-status"},
            {"name": "private_capture_status_api", "status": "online", "endpoint": "/api/v1/private-capture-status"},
            {"name": "camera_readiness_summary", "status": camera_readiness["status"], "endpoint": "/api/v1/project-status"},
            {"name": "model_live_readiness_summary", "status": model_live_readiness["status"], "endpoint": "/api/v1/project-status"},
            {"name": "model_status_summary", "status": model_status["status"], "endpoint": "/api/v1/project-status"},
            {"name": "live_detection_summary", "status": live_detection["status"], "endpoint": "/api/v1/project-status"},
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


def _assert_public_json_structure_safe(value: Any, route: str) -> None:
    """Reject public JSON keys that would expose geometry or fine model details."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key in FORBIDDEN_PUBLIC_JSON_KEYS:
                raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, f"public JSON structure safety check failed for {route}")
            _assert_public_json_structure_safe(child, route)
        return
    if isinstance(value, list):
        for child in value:
            _assert_public_json_structure_safe(child, route)


def _public_live_detection_item(detection: dict[str, Any]) -> dict[str, Any]:
    """Return a redacted live detection summary with no boxes or fine classes."""
    hazard_type = str(detection.get("hazard_type") or "object_candidate")
    confidence = detection.get("confidence", 0.0)
    try:
        confidence_value = round(float(confidence), 3)
    except (TypeError, ValueError):
        confidence_value = 0.0
    public_item: dict[str, Any] = {
        "hazard_type": hazard_type,
        "confidence": max(0.0, min(1.0, confidence_value)),
        "recommended_action": str(detection.get("recommended_action") or ACTION_BY_HAZARD_SEVERITY.get((hazard_type, "medium"), "caution")),
        "redaction": {
            "geometry_removed": True,
            "fine_model_class_removed": True,
        },
    }
    risk_label = detection.get("risk_label") or detection.get("label")
    if isinstance(risk_label, str) and risk_label:
        public_item["risk_label"] = risk_label
    return public_item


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
        _assert_public_json_structure_safe(payload, "json")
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
        if camera_source == "index":
            self._send_cctv_stream_from_ffmpeg(camera_index)
            return
        self._send_cctv_stream_from_bridge(str(camera_bridge_url))
        return

    def _get_bridge_relay(self, camera_bridge_url: str) -> MjpegBridgeRelay:
        relay = getattr(self.server, "mjpeg_bridge_relay", None)
        if relay is None or getattr(relay, "bridge_url", None) != camera_bridge_url:
            relay = MjpegBridgeRelay(camera_bridge_url)
            relay.start()
            setattr(self.server, "mjpeg_bridge_relay", relay)
        return relay

    def _ensure_live_detector(self, relay: MjpegBridgeRelay) -> None:
        thread = getattr(self.server, "live_detector_thread", None)
        if isinstance(thread, threading.Thread) and thread.is_alive():
            return

        def worker() -> None:
            previous_id = 0
            started_at = time.monotonic()
            processed = 0
            last_inference_at = 0.0
            while True:
                try:
                    frame_id, frame, _relay_error = relay.wait_for_frame(previous_id=previous_id, timeout=2.0)
                    if frame is None or frame_id <= previous_id:
                        continue
                    previous_id = frame_id
                    target_fps = float(getattr(self.server, "live_detector_target_fps", 1.0))
                    min_interval = 0.0 if target_fps <= 0 else 1.0 / max(0.1, target_fps)
                    now = time.monotonic()
                    if min_interval > 0 and now - last_inference_at < min_interval:
                        continue
                    last_inference_at = now
                    model_path = getattr(self.server, "model_path", None)
                    confidence_threshold = float(getattr(self.server, "model_confidence_threshold", 0.60))
                    if model_path is None:
                        detections: list[dict[str, Any]] = []
                        inference_ms = 0.0
                    else:
                        input_size = int(getattr(self.server, "model_input_size", 640))
                        try:
                            t0 = time.perf_counter()
                            detections = infer_detections_from_jpeg(
                                frame,
                                ModelConfig(
                                    model_path=model_path,
                                    confidence_threshold=confidence_threshold,
                                    input_size=input_size,
                                    class_names=getattr(self.server, "model_class_names", None),
                                ),
                            )
                            inference_ms = (time.perf_counter() - t0) * 1000.0
                        except Exception as exc:  # noqa: BLE001 - fail closed for metadata while the stream keeps running
                            detections = []
                            inference_ms = 0.0
                            setattr(self.server, "latest_detector_error", type(exc).__name__)
                    processed += 1
                    elapsed = max(0.001, time.monotonic() - started_at)
                    now = time.monotonic()
                    setattr(self.server, "latest_stream_detections", detections)
                    setattr(self.server, "latest_stream_detections_at", now)
                    setattr(self.server, "latest_stream_frame_id", frame_id)
                    setattr(self.server, "latest_detector_stats", {
                        "frame_id": frame_id,
                        "detection_fps": round(processed / elapsed, 2),
                        "inference_ms": round(inference_ms, 1),
                        "confidence_threshold": confidence_threshold,
                        "target_fps": target_fps,
                        "updated_age_ms": 0,
                        "last_error": getattr(self.server, "latest_detector_error", "ok"),
                    })
                except Exception as exc:  # noqa: BLE001 - keep detector thread alive and report state
                    setattr(self.server, "latest_detector_stats", {
                        "frame_id": previous_id,
                        "detection_fps": round(processed / max(0.001, time.monotonic() - started_at), 2),
                        "inference_ms": 0.0,
                        "confidence_threshold": float(getattr(self.server, "model_confidence_threshold", 0.60)),
                        "target_fps": float(getattr(self.server, "live_detector_target_fps", 1.0)),
                        "updated_age_ms": 0,
                        "last_error": type(exc).__name__,
                    })
                    time.sleep(0.2)

        thread = threading.Thread(target=worker, name="abc-project-live-detector", daemon=True)
        setattr(self.server, "live_detector_thread", thread)
        thread.start()

    def _latest_overlay_detections(self, ttl_seconds: float = 1.0) -> list[dict[str, Any]]:
        detections = getattr(self.server, "latest_stream_detections", [])
        updated_at = float(getattr(self.server, "latest_stream_detections_at", 0.0))
        if not isinstance(detections, list) or time.monotonic() - updated_at > ttl_seconds:
            return []
        return detections

    def _run_detection_once_from_relay(self, relay: MjpegBridgeRelay) -> None:
        frame_id, frame, _relay_error = relay.wait_for_frame(timeout=0.25)
        if frame is None:
            return
        model_path = getattr(self.server, "model_path", None)
        confidence_threshold = float(getattr(self.server, "model_confidence_threshold", 0.60))
        input_size = int(getattr(self.server, "model_input_size", 640))
        detections: list[dict[str, Any]] = []
        inference_ms = 0.0
        if model_path is not None:
            try:
                t0 = time.perf_counter()
                detections = infer_detections_from_jpeg(
                    frame,
                    ModelConfig(
                        model_path=model_path,
                        confidence_threshold=confidence_threshold,
                        input_size=input_size,
                        class_names=getattr(self.server, "model_class_names", None),
                    ),
                )
                inference_ms = (time.perf_counter() - t0) * 1000.0
            except Exception as exc:  # noqa: BLE001
                setattr(self.server, "latest_detector_error", type(exc).__name__)
        now = time.monotonic()
        setattr(self.server, "latest_stream_detections", detections)
        setattr(self.server, "latest_stream_detections_at", now)
        setattr(self.server, "latest_stream_frame_id", frame_id)
        setattr(self.server, "latest_detector_stats", {
            "frame_id": frame_id,
            "detection_fps": 0.0,
            "inference_ms": round(inference_ms, 1),
            "confidence_threshold": confidence_threshold,
            "target_fps": float(getattr(self.server, "live_detector_target_fps", 1.0)),
            "updated_age_ms": 0,
            "last_error": getattr(self.server, "latest_detector_error", "ok"),
            "mode": "sync_fallback",
        })

    def _record_stream_delivery(self, delivered_frames: int, started_at: float, source_fps: float) -> None:
        elapsed = max(0.001, time.monotonic() - started_at)
        setattr(self.server, "latest_stream_stats", {
            "output_fps": round(delivered_frames / elapsed, 2),
            "source_fps": source_fps,
            "delivered_frames": delivered_frames,
        })

    def _annotate_stream_frame(self, frame: bytes) -> bytes:
        """Return raw MJPEG frames; browser canvas draws latest async detections for 20+ FPS video."""
        return frame

    def _send_cctv_stream_from_bridge(self, camera_bridge_url: str) -> None:
        """Fan out a local/private Windows MJPEG bridge without requiring OpenCV in WSL."""
        relay = self._get_bridge_relay(camera_bridge_url)
        self._ensure_live_detector(relay)

        frame_id, first_frame, relay_error = relay.wait_for_frame(timeout=8.0)
        if first_frame is None:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, f"local camera bridge is not returning frames ({relay_error})")

        boundary = "abcprojectframe"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()

        try:
            current_id = frame_id
            frame = first_frame
            delivered_frames = 0
            delivery_started_at = time.monotonic()
            target_interval = 1.0 / 25.0
            while True:
                loop_started_at = time.monotonic()
                output_frame = self._annotate_stream_frame(frame)
                self.wfile.write(f"--{boundary}\r\n".encode("ascii"))
                self.wfile.write(b"Content-Type: image/jpeg\r\n")
                self.wfile.write(f"Content-Length: {len(output_frame)}\r\n\r\n".encode("ascii"))
                self.wfile.write(output_frame)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
                delivered_frames += 1
                self._record_stream_delivery(delivered_frames, delivery_started_at, float(relay.stats().get("stream_fps", 0.0)))
                next_id, next_frame, _relay_error = relay.wait_for_frame(previous_id=current_id, timeout=target_interval)
                if next_frame is not None and next_id > current_id:
                    current_id = next_id
                    frame = next_frame
                remaining = target_interval - (time.monotonic() - loop_started_at)
                if remaining > 0:
                    time.sleep(remaining)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _read_jpeg_from_pipe(self, process: subprocess.Popen[bytes], buffer: bytes, timeout_seconds: float) -> tuple[bytes | None, bytes]:
        """Read one JPEG frame from an ffmpeg image2pipe stream without writing frames to disk."""
        stdout = process.stdout
        if stdout is None:
            return None, buffer
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            start = buffer.find(b"\xff\xd8")
            end = buffer.find(b"\xff\xd9", start + 2 if start >= 0 else 0)
            if start >= 0 and end >= 0:
                frame = buffer[start:end + 2]
                return frame, buffer[end + 2:]
            next_start = buffer.find(b"\xff\xd8", start + 2 if start >= 0 else 0)
            if start >= 0 and next_start > start:
                frame = buffer[start:next_start]
                if not frame.endswith(b"\xff\xd9"):
                    frame += b"\xff\xd9"
                return frame, buffer[next_start:]
            if process.poll() is not None:
                return None, buffer
            remaining = max(0.05, deadline - time.monotonic())
            readable, _, _ = select.select([stdout], [], [], min(0.25, remaining))
            if not readable:
                continue
            chunk = os.read(stdout.fileno(), 8192)
            if not chunk:
                return None, buffer
            buffer += chunk
            if len(buffer) > 4_000_000:
                buffer = buffer[-1_000_000:]
        return None, buffer

    def _send_cctv_stream_from_ffmpeg(self, camera_index: int) -> None:
        """Stream a local V4L2 camera through ffmpeg when OpenCV cannot read WSL USB frames."""
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "v4l2",
            "-input_format",
            "mjpeg",
            "-video_size",
            "640x480",
            "-framerate",
            "30",
            "-i",
            f"/dev/video{camera_index}",
            "-an",
            "-f",
            "image2pipe",
            "-c:v",
            "copy",
            "-",
        ]
        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError as exc:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "ffmpeg is required for WSL live camera streaming") from exc

        buffer = b""
        first_frame, buffer = self._read_jpeg_from_pipe(process, buffer, timeout_seconds=8.0)
        if first_frame is None:
            process.kill()
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "work PC Logitech camera is not returning frames")

        boundary = "abcprojectframe"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()

        try:
            frame = first_frame
            while frame is not None:
                output_frame = self._annotate_stream_frame(frame)
                self.wfile.write(f"--{boundary}\r\n".encode("ascii"))
                self.wfile.write(b"Content-Type: image/jpeg\r\n")
                self.wfile.write(f"Content-Length: {len(output_frame)}\r\n\r\n".encode("ascii"))
                self.wfile.write(output_frame)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
                frame, buffer = self._read_jpeg_from_pipe(process, buffer, timeout_seconds=3.0)
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            process.kill()

    def _send_live_detections(self, query: dict[str, list[str]] | None = None) -> None:
        road_roi = _parse_road_roi(query or {})
        model_path = getattr(self.server, "model_path", None)
        confidence_threshold = float(getattr(self.server, "model_confidence_threshold", 0.60))
        input_size = int(getattr(self.server, "model_input_size", 640))
        payload = {
            "schema_version": "live-detections.v1",
            "status": "stream_disabled",
            "server_time_ms": int(time.time() * 1000),
            "fresh": False,
            "held_previous_detections": False,
            "overlay_ttl_ms": int(LIVE_OVERLAY_TTL_SECONDS * 1000),
            "frame_id": None,
            "stream_frame_id": None,
            "detector_frame_id": None,
            "privacy": {
                "mode": "local_live_overlay_metadata_only",
                "contains_real_camera_pixels": False,
                "contains_private_paths": False,
                "contains_private_filenames": False,
                "contains_private_media_urls": False,
                "contains_commands": False,
                "contains_bounding_boxes": False,
                "contains_roi_geometry": False,
                "contains_fine_model_classes": False,
                "publishes_frame_files": False,
                "publishable": True,
            },
            "detections": [],
            "roi_filter": _build_roi_filter_summary(road_roi, 0, 0),
            "stream": {},
            "detector": {},
        }
        if getattr(self.server, "enable_live_camera", False) is not True:
            self._send_json(HTTPStatus.OK, payload)
            return
        if model_path is None:
            payload["status"] = "model_unconfigured"
            self._send_json(HTTPStatus.OK, payload)
            return

        camera_source = str(getattr(self.server, "camera_source", "index"))
        camera_bridge_url = getattr(self.server, "camera_bridge_url", None)
        relay_stats: dict[str, Any] = {}
        relay: MjpegBridgeRelay | None = None
        if camera_source == "bridge_url" and validate_bridge_url_local_only(camera_bridge_url):
            relay = self._get_bridge_relay(str(camera_bridge_url))
            self._ensure_live_detector(relay)
            relay_stats = relay.stats()
            stream_stats = getattr(self.server, "latest_stream_stats", None)
            if isinstance(stream_stats, dict):
                relay_stats = {**relay_stats, **stream_stats}
        elif camera_source != "bridge_url":
            payload["status"] = "stream_source_not_supported_for_live_detection"
            self._send_json(HTTPStatus.OK, payload)
            return

        latest_stream_detections = self._latest_overlay_detections(ttl_seconds=LIVE_OVERLAY_TTL_SECONDS)
        latest_stream_detections_at = float(getattr(self.server, "latest_stream_detections_at", 0.0))
        detector_stats = getattr(self.server, "latest_detector_stats", {})
        if isinstance(detector_stats, dict):
            detector_stats = dict(detector_stats)
        else:
            detector_stats = {}
        if not detector_stats or time.monotonic() - latest_stream_detections_at > LIVE_OVERLAY_TTL_SECONDS:
            if relay is not None and camera_source == "bridge_url" and validate_bridge_url_local_only(camera_bridge_url):
                self._run_detection_once_from_relay(relay)
                latest_stream_detections = self._latest_overlay_detections(ttl_seconds=LIVE_OVERLAY_TTL_SECONDS)
                latest_stream_detections_at = float(getattr(self.server, "latest_stream_detections_at", 0.0))
                detector_stats = getattr(self.server, "latest_detector_stats", {})
                detector_stats = dict(detector_stats) if isinstance(detector_stats, dict) else {}
        if latest_stream_detections_at > 0.0:
            detector_stats["updated_age_ms"] = int((time.monotonic() - latest_stream_detections_at) * 1000)
        detector_stats["input_size"] = input_size
        fresh = bool(latest_stream_detections_at > 0.0 and detector_stats.get("updated_age_ms", 999999) <= payload["overlay_ttl_ms"])
        roi_candidate_count = len(latest_stream_detections)
        roi_filtered_detections = filter_detections_by_road_roi(latest_stream_detections, road_roi)
        payload["detections"] = [_public_live_detection_item(detection) for detection in roi_filtered_detections]
        payload["roi_filter"] = _build_roi_filter_summary(road_roi, roi_candidate_count, len(roi_filtered_detections))
        payload["status"] = "ok_async_overlay" if fresh else "ok_no_fresh_detections"
        payload["fresh"] = fresh
        payload["held_previous_detections"] = False
        payload["frame_id"] = detector_stats.get("frame_id") or relay_stats.get("frame_id")
        payload["stream_frame_id"] = relay_stats.get("frame_id")
        payload["detector_frame_id"] = detector_stats.get("frame_id")
        payload["stream"] = relay_stats
        payload["detector"] = detector_stats
        self._send_json(HTTPStatus.OK, payload)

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
                self._send_json(HTTPStatus.OK, build_project_status_payload(self.server))
                return

            if parsed.path == "/api/v1/private-capture-status":
                capture_dir = getattr(self.server, "private_capture_dir", None)
                self._send_json(HTTPStatus.OK, build_private_capture_status_payload(capture_dir))
                return

            if parsed.path == "/api/v1/model-status":
                model_path = getattr(self.server, "model_path", None)
                confidence_threshold = float(getattr(self.server, "model_confidence_threshold", 0.60))
                input_size = int(getattr(self.server, "model_input_size", 640))
                self._send_json(HTTPStatus.OK, build_model_status_payload(ModelConfig(
                    model_path=model_path,
                    confidence_threshold=confidence_threshold,
                    input_size=input_size,
                    class_names=getattr(self.server, "model_class_names", None),
                )))
                return

            if parsed.path == "/api/v1/live-detections":
                self._send_live_detections(parse_qs(parsed.query, keep_blank_values=False))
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
            try:
                self._send_error_json(exc.status, exc.message)
            except (BrokenPipeError, ConnectionResetError):
                return
            return
        except ValueError as exc:
            try:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            except (BrokenPipeError, ConnectionResetError):
                return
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
    model_path: Path | None = None,
    model_confidence_threshold: float = 0.60,
    model_input_size: int = 640,
    model_class_names: tuple[str, ...] | None = None,
    live_detector_target_fps: float = 1.0,
    allow_public_live_camera: bool = False,
) -> None:
    """Run the local mock API + dashboard server."""
    event_feed_config = event_feed_config or EventFeedConfig()
    if enable_live_camera and host not in LOOPBACK_HOSTS and not allow_public_live_camera:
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
    setattr(server, "private_capture_dir", private_capture_dir)
    setattr(server, "event_feed_config", event_feed_config)
    setattr(server, "enable_live_camera", enable_live_camera)
    setattr(server, "camera_index", camera_index)
    setattr(server, "camera_source", camera_source)
    setattr(server, "camera_bridge_url", camera_bridge_url)
    setattr(server, "model_path", model_path)
    setattr(server, "model_confidence_threshold", model_confidence_threshold)
    setattr(server, "model_input_size", model_input_size)
    setattr(server, "model_class_names", model_class_names)
    setattr(server, "live_detector_target_fps", live_detector_target_fps)
    print(f"ABC_PROJECT mobile dashboard + mock API listening on http://{host}:{port}/")
    print(f"Canonical API: http://{host}:{port}/api/v1/road-hazard-events")
    print(f"Event feed mode: {event_feed_config.mode}")
    print(f"Private capture status API: http://{host}:{port}/api/v1/private-capture-status")
    print(f"Model status API: http://{host}:{port}/api/v1/model-status")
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
    parser.add_argument("--allow-public-live-camera", action="store_true", help="Explicitly allow live camera stream on non-loopback bind for trusted LAN testing")
    parser.add_argument("--model-path", type=Path, default=None, help="Optional local YOLOv8 ONNX model path; path is never served")
    parser.add_argument("--model-confidence-threshold", type=float, default=0.60, help="Local model confidence threshold")
    parser.add_argument("--model-input-size", type=int, default=640, help="Local model square input size matching the exported ONNX")
    parser.add_argument("--model-class-names", default=None, help="Comma-separated local model class names; values are never served as private paths")
    parser.add_argument("--live-detector-target-fps", type=float, default=1.0, help="Limit live detector inference FPS so video streaming stays responsive; <=0 disables throttling")
    args = parser.parse_args()
    event_feed_config = EventFeedConfig(mode=args.event_feed_mode, aggregate_events_path=args.aggregate_events_path)
    model_class_names = tuple(name.strip() for name in args.model_class_names.split(",") if name.strip()) if args.model_class_names else None
    run(
        host=args.host,
        port=args.port,
        private_capture_dir=args.private_capture_dir,
        event_feed_config=event_feed_config,
        enable_live_camera=args.enable_live_camera,
        camera_index=args.camera_index,
        camera_source=args.camera_source,
        camera_bridge_url=args.camera_bridge_url,
        allow_public_live_camera=args.allow_public_live_camera,
        model_path=args.model_path,
        model_confidence_threshold=args.model_confidence_threshold,
        model_input_size=args.model_input_size,
        model_class_names=model_class_names,
        live_detector_target_fps=args.live_detector_target_fps,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
