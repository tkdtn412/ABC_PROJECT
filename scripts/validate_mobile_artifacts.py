#!/usr/bin/env python3
"""Validate privacy-safe mobile MVP artifacts without exposing camera pixels."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MOBILE_DIR = PROJECT_ROOT / "mobile_test"
FORBIDDEN_MEDIA_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".mp4", ".avi", ".mov", ".mkv", ".webm"}
FORBIDDEN_PUBLIC_JSON_PATTERNS = ("/home/", "/mnt/", "C:\\\\", "ABC_PROJECT_PRIVATE", "frame_%", "ffmpeg -f dshow")
FORBIDDEN_PUBLIC_JSON_KEYS = {"bbox", "bbox_norm", "bounding_box", "model_class", "model_classes", "polygon", "mask", "roi_geometry", "roi_points", "roi_polygon"}
ALLOWED_HAZARDS = {"pothole", "fallen_object", "stopped_vehicle", "trash", "wild_animal", "road_damage"}
ALLOWED_SEVERITIES = {"low", "medium", "high"}
ALLOWED_ACTIONS = {"slow_down", "monitor", "caution", "avoid_object", "lane_change_alert"}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def assert_no_public_geometry_keys(value: object, label: str) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            require(key not in FORBIDDEN_PUBLIC_JSON_KEYS, f"{label} exposes forbidden public geometry/model key: {key}")
            assert_no_public_geometry_keys(child, label)
        return
    if isinstance(value, list):
        for child in value:
            assert_no_public_geometry_keys(child, label)


def validate_json() -> dict:
    path = MOBILE_DIR / "privacy_safe_analysis.json"
    raw_text = path.read_text(encoding="utf-8")
    for pattern in FORBIDDEN_PUBLIC_JSON_PATTERNS:
        require(pattern not in raw_text, f"public JSON leaks local/private operational detail: {pattern}")
    data = json.loads(raw_text)
    assert_no_public_geometry_keys(data, "privacy_safe_analysis.json")
    require(data["privacy_mode"] == "synthetic_public_demo", "privacy_mode must remain synthetic_public_demo")
    require(data["public_artifacts_contain_real_camera_frames"] is False, "public artifacts must not contain camera frames")
    require(data["risk_summary"]["events_publishable"] is True, "risk summary must be publishable")
    require(data["risk_summary"]["contains_real_camera_pixels"] is False, "risk summary must not contain camera pixels")
    incidents = data.get("incidents")
    require(isinstance(incidents, list) and incidents, "expected at least one publishable incident")
    required_keys = {"event_id", "road_segment_id", "hazard_type", "severity", "confidence", "timestamp_ms", "action", "publishable", "contains_real_camera_pixels"}
    require(data["risk_summary"].get("incident_count") == len(incidents), "risk_summary incident_count must match incidents length")
    require(data.get("synthetic_demo", {}).get("detections") == len(incidents), "synthetic detection count must match publishable incidents in demo mode")
    for incident in incidents:
        require(required_keys.issubset(incident), f"incident missing keys: {incident}")
        require(incident["hazard_type"] in ALLOWED_HAZARDS, f"unknown hazard: {incident['hazard_type']}")
        require(incident["severity"] in ALLOWED_SEVERITIES, f"unknown severity: {incident['severity']}")
        require(incident["action"] in ALLOWED_ACTIONS, f"unknown action: {incident['action']}")
        require(isinstance(incident["confidence"], (int, float)) and 0 <= incident["confidence"] <= 1, f"invalid confidence: {incident['event_id']}")
        require(isinstance(incident["timestamp_ms"], int) and incident["timestamp_ms"] >= 0, f"invalid timestamp: {incident['event_id']}")
        require(incident["publishable"] is True, f"incident not publishable: {incident['event_id']}")
        require(incident["contains_real_camera_pixels"] is False, f"incident exposes pixels: {incident['event_id']}")
    return data


def validate_dashboard(data: dict) -> None:
    html = (MOBILE_DIR / "index.html").read_text(encoding="utf-8")
    hermes_html = (MOBILE_DIR / "hermes.html").read_text(encoding="utf-8")
    js = (MOBILE_DIR / "app.js").read_text(encoding="utf-8")
    hermes_js = (MOBILE_DIR / "hermes-dashboard.js").read_text(encoding="utf-8")
    svg = (MOBILE_DIR / "synthetic_road_preview.svg").read_text(encoding="utf-8")

    for token in ["hazard-filters", "severity-filters", "confidence-filters", "roi-filters", "merge-filters", "event-detail", "nav-payload-preview", "partner-alert-panel", "partner-alert-status", "partner-alert-summary", "partner-alert-list", "partner-alert-payload-preview", "private-capture-panel", "capture-status", "capture-summary"]:
        require(token in html, f"index.html missing dashboard token: {token}")
    require("project-status-panel" not in html, "project CCTV dashboard must not contain Hermes work status panel")
    for token in ["project-status-panel", "project-automation-list", "hermes-dashboard.js", "/api/v1/project-status", "자동 작업이 paused면"]:
        require(token in hermes_html, f"hermes.html missing status token: {token}")
    for token in ["filteredIncidents", "renderFilters", "renderDetail", "assertCaptureStatusPrivacySafe", "renderCaptureStatus", "buildApiEndpoint", "buildPartnerAlertsEndpoint", "refreshPartnerAlerts", "assertPartnerAlertsPrivacySafe", "partner-road-alerts.v1", "min_confidence", "merge_duplicates", "road_roi", "roi_filter", "redacted-road-roi-filter.v1", "hazard_type", "severity", "min_severity", "data-filter-group", "data-event-id"]:
        require(token in js, f"app.js missing interaction token: {token}")
    for token in ["renderStatus", "project-automation-list", "statusLabel", "자동작업 중지", "/api/v1/project-status"]:
        require(token in hermes_js, f"hermes-dashboard.js missing status token: {token}")
    for token in ["ALLOWED_EVENT_PRIVACY_MODES", "private_aggregate_only", "private_aggregate_adapter", "eventFeedModeLabel", "집계 이벤트 모드"]:
        require(token in js, f"app.js missing private aggregate UI policy token: {token}")
    require("fetch(buildApiEndpoint()" in js, "app.js must load same-origin canonical API with server query controls")
    require("/api/v1/road-hazard-events" in js, "app.js must reference canonical API endpoint")
    require("/api/v1/partner-road-alerts" in js, "app.js must reference same-origin partner alert endpoint")
    require("/api/v1/project-status" in hermes_js, "hermes-dashboard.js must reference same-origin project status endpoint")
    require("/api/v1/private-capture-status" in js, "app.js must reference same-origin private capture aggregate endpoint")
    require("fetch(\"privacy_safe_analysis.json\"" not in js, "app.js must not use legacy aggregate JSON as dashboard source of truth")
    require("contains_real_camera_pixels" in js, "app.js must enforce privacy flags")
    require("contains_private_paths" in js, "app.js must enforce private path privacy flag")
    require("publishes_frame_files" in js, "app.js must enforce private frame file privacy flag")
    require("path_redacted" in js, "app.js must enforce private capture path redaction")
    require("ALLOWED_EVENT_SOURCES" in js, "app.js must allowlist synthetic and private aggregate event sources")
    for forbidden_ui_token in ["input_dir", "private_capture_dir", "absolute_path", "file_path"]:
        require(forbidden_ui_token not in js, f"app.js must not expose private capture field token: {forbidden_ui_token}")
    require("PRIVACY-SAFE SYNTHETIC DEMO" in svg, "SVG must clearly identify synthetic demo")

    hazards_in_json = {incident["hazard_type"] for incident in data["incidents"]}
    labels_in_js = set(re.findall(r"\b(pothole|fallen_object|stopped_vehicle|trash|wild_animal|road_damage)\b", js))
    require(hazards_in_json.issubset(labels_in_js), "all JSON hazard labels need Korean UI labels")


def validate_no_public_media() -> None:
    media_files = [
        path.relative_to(PROJECT_ROOT)
        for path in MOBILE_DIR.rglob("*")
        if path.is_file() and path.suffix.lower() in FORBIDDEN_MEDIA_SUFFIXES
    ]
    require(not media_files, f"forbidden raster/video files in mobile_test: {media_files}")


def validate_api_contract_fixture(data: dict) -> None:
    from validate_api_contract import validate_payload

    api_path = MOBILE_DIR / "api" / "v1" / "road_hazard_events.sample.json"
    api_data = json.loads(api_path.read_text(encoding="utf-8"))
    assert_no_public_geometry_keys(api_data, "road_hazard_events.sample.json")
    validate_payload(api_data)
    require(api_data["schema_version"] == data["schema_version"], "API sample schema_version must match mobile analysis JSON")
    require(api_data["risk_summary"]["incident_count"] == len(data["incidents"]), "API sample event count must match mobile analysis incidents")


def main() -> int:
    data = validate_json()
    validate_dashboard(data)
    validate_no_public_media()
    validate_api_contract_fixture(data)
    print(f"PASS mobile artifacts validation: {len(data['incidents'])} publishable events, filters/detail UI present, API contract fixture valid, no public camera media")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"FAIL mobile artifacts validation: {exc}", file=sys.stderr)
        raise SystemExit(1)
