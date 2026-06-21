#!/usr/bin/env python3
"""Validate the privacy-safe road hazard event API contract fixture."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = PROJECT_ROOT / "schemas" / "road_hazard_events_v1.schema.json"
SAMPLE_PATH = PROJECT_ROOT / "mobile_test" / "api" / "v1" / "road_hazard_events.sample.json"
PUBLIC_SCAN_ROOTS = [PROJECT_ROOT / "mobile_test", PROJECT_ROOT / "schemas"]

ALLOWED_TOP_LEVEL_KEYS = {
    "contract_version",
    "schema_version",
    "feed_type",
    "generated_at",
    "privacy",
    "risk_summary",
    "roi_filter",
    "events",
}
ALLOWED_PRIVACY_KEYS = {
    "mode",
    "synthetic_or_aggregate_only",
    "contains_real_camera_pixels",
    "contains_private_paths",
    "publishable",
}
ALLOWED_RISK_KEYS = {"overall_level", "top_hazard", "incident_count"}
ALLOWED_ROI_FILTER_KEYS = {
    "schema_version",
    "applied",
    "preset",
    "profile_id",
    "scope",
    "source",
    "candidate_count",
    "included_count",
    "excluded_count",
    "contains_roi_geometry",
    "contains_bounding_boxes",
    "contains_private_paths",
    "contains_media_references",
}
ALLOWED_ROI_PRESETS = {"all", "lower_road", "center_lane"}
ALLOWED_ROI_SCOPES = {"all", "road_surface", "lane_area"}
ALLOWED_EVENT_KEYS = {
    "event_id",
    "road_segment_id",
    "hazard_type",
    "severity",
    "confidence",
    "timestamp_ms",
    "source",
    "action",
}
ALLOWED_HAZARDS = {"pothole", "fallen_object", "stopped_vehicle", "trash", "wild_animal", "road_damage"}
ALLOWED_SEVERITIES = {"low", "medium", "high"}
ALLOWED_TOP_HAZARDS = ALLOWED_HAZARDS | {"none"}
ALLOWED_ACTIONS = {"slow_down", "monitor", "caution", "avoid_object", "lane_change_alert"}
ALLOWED_PRIVACY_MODES = {"synthetic_public_demo", "private_aggregate_only"}
ALLOWED_EVENT_SOURCES = {"synthetic_public_demo", "private_aggregate_adapter"}
FORBIDDEN_PUBLIC_MEDIA_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".mp4", ".avi", ".mov", ".mkv", ".webm"}
FORBIDDEN_PATTERNS = [
    ("unix_home", re.compile(r"/home/")),
    ("wsl_mount", re.compile(r"/mnt/")),
    ("windows_user_path", re.compile(r"[A-Za-z]:[\\/]+Users[\\/]", re.IGNORECASE)),
    ("private_project_dir", re.compile(r"ABC_PROJECT_PRIVATE", re.IGNORECASE)),
    ("camera_frame_filename", re.compile(r"frame[_-]?\d+\.(jpg|jpeg|png|bmp|webp)", re.IGNORECASE)),
    ("raw_media_reference", re.compile(r"\.(jpg|jpeg|png|bmp|webp|mp4|avi|mov|mkv|webm)\b", re.IGNORECASE)),
    ("data_image", re.compile(r"data:image/", re.IGNORECASE)),
    ("file_url", re.compile(r"file://", re.IGNORECASE)),
    ("credential_url", re.compile(r"https?://[^\s/]+:[^\s/]+@", re.IGNORECASE)),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)),
    ("jwt_like", re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("capture_command", re.compile(r"ffmpeg\s+-f\s+dshow|v4l2|avfoundation", re.IGNORECASE)),
]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def validate_schema_file() -> None:
    schema = load_json(SCHEMA_PATH)
    require(schema.get("title") == "ABC_PROJECT Road Hazard Events API v1", "unexpected schema title")
    require(schema.get("additionalProperties") is False, "schema must reject unknown top-level fields")
    event_schema = schema.get("$defs", {}).get("road_hazard_event", {})
    require(event_schema.get("additionalProperties") is False, "event schema must reject unknown fields")
    required = set(schema.get("required", []))
    require(ALLOWED_TOP_LEVEL_KEYS == required, "schema top-level required keys drifted from validator")


def validate_payload(data: dict[str, Any]) -> None:
    require(set(data) == ALLOWED_TOP_LEVEL_KEYS, f"unexpected top-level keys: {sorted(set(data) - ALLOWED_TOP_LEVEL_KEYS)}")
    require(data["contract_version"] == "road-hazard-events.v1", "contract version mismatch")
    require(data["schema_version"] == "0.5.0", "schema version mismatch")
    require(data["feed_type"] == "road_hazard_events", "feed_type mismatch")
    require(isinstance(data["generated_at"], str) and data["generated_at"].endswith("+00:00"), "generated_at must be UTC ISO string")

    privacy = data["privacy"]
    require(set(privacy) == ALLOWED_PRIVACY_KEYS, "privacy object keys mismatch")
    require(privacy["mode"] in ALLOWED_PRIVACY_MODES, "privacy mode is not publishable")
    require(privacy["synthetic_or_aggregate_only"] is True, "privacy must be synthetic or aggregate only")
    require(privacy["contains_real_camera_pixels"] is False, "payload must not contain real camera pixels")
    require(privacy["contains_private_paths"] is False, "payload must not contain private paths")
    require(privacy["publishable"] is True, "payload must be marked publishable")

    risk = data["risk_summary"]
    require(set(risk) == ALLOWED_RISK_KEYS, "risk_summary keys mismatch")
    require(risk["overall_level"] in ALLOWED_SEVERITIES, "invalid overall_level")
    require(risk["top_hazard"] in ALLOWED_TOP_HAZARDS, "invalid top_hazard")

    roi_filter = data["roi_filter"]
    require(set(roi_filter) == ALLOWED_ROI_FILTER_KEYS, "roi_filter keys mismatch")
    require(roi_filter["schema_version"] == "redacted-road-roi-filter.v1", "roi_filter schema mismatch")
    require(isinstance(roi_filter["applied"], bool), "roi_filter applied must be boolean")
    require(roi_filter["preset"] in ALLOWED_ROI_PRESETS, "roi_filter preset is not supported")
    require(re.fullmatch(r"[a-z0-9_\-]{1,64}", roi_filter["profile_id"]) is not None, "roi_filter profile_id is not public-safe")
    require(roi_filter["scope"] in ALLOWED_ROI_SCOPES, "roi_filter scope is not supported")
    require(roi_filter["source"] == "server_configured", "roi_filter source must be server_configured")
    for key in ("candidate_count", "included_count", "excluded_count"):
        require(isinstance(roi_filter[key], int) and roi_filter[key] >= 0, f"roi_filter {key} must be a non-negative integer")
    require(roi_filter["candidate_count"] >= roi_filter["included_count"], "roi_filter counts are inconsistent")
    require(roi_filter["excluded_count"] == roi_filter["candidate_count"] - roi_filter["included_count"], "roi_filter excluded_count is inconsistent")
    require(roi_filter["contains_roi_geometry"] is False, "payload must not contain ROI geometry")
    require(roi_filter["contains_bounding_boxes"] is False, "payload must not contain bounding boxes")
    require(roi_filter["contains_private_paths"] is False, "payload must not contain ROI private paths")
    require(roi_filter["contains_media_references"] is False, "payload must not contain ROI media references")

    events = data["events"]
    require(isinstance(events, list) and events, "events must be a non-empty list")
    require(risk["incident_count"] == len(events), "incident_count must equal len(events)")
    ids = set()
    for event in events:
        require(set(event) == ALLOWED_EVENT_KEYS, f"event keys mismatch: {event}")
        require(re.fullmatch(r"(syn|agg)-[0-9]{4}", event["event_id"]), f"invalid event_id: {event['event_id']}")
        require(event["event_id"] not in ids, f"duplicate event_id: {event['event_id']}")
        ids.add(event["event_id"])
        require(re.fullmatch(r"(synthetic|redacted)-segment-[0-9]{3}", event["road_segment_id"]), f"invalid road_segment_id: {event['road_segment_id']}")
        require(event["hazard_type"] in ALLOWED_HAZARDS, f"invalid hazard_type: {event['hazard_type']}")
        require(event["severity"] in ALLOWED_SEVERITIES, f"invalid severity: {event['severity']}")
        require(isinstance(event["confidence"], (int, float)) and 0 <= event["confidence"] <= 1, f"invalid confidence: {event['event_id']}")
        require(isinstance(event["timestamp_ms"], int) and event["timestamp_ms"] >= 0, f"invalid timestamp_ms: {event['event_id']}")
        require(event["source"] in ALLOWED_EVENT_SOURCES, f"invalid source: {event['event_id']}")
        require(event["action"] in ALLOWED_ACTIONS, f"invalid action: {event['action']}")


def scan_public_files() -> None:
    for root in PUBLIC_SCAN_ROOTS:
        require(root.exists(), f"public scan root missing: {root}")
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            require(path.suffix.lower() not in FORBIDDEN_PUBLIC_MEDIA_SUFFIXES, f"forbidden public media file: {path.relative_to(PROJECT_ROOT)}")
            if path.suffix.lower() not in {".json", ".html", ".js", ".svg", ".css", ".md"}:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for name, pattern in FORBIDDEN_PATTERNS:
                require(not pattern.search(text), f"public file contains forbidden {name}: {path.relative_to(PROJECT_ROOT)}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate road-hazard-events.v1 JSON and public artifacts.")
    parser.add_argument("--input", type=Path, default=SAMPLE_PATH, help="Payload JSON to validate; defaults to the mobile sample fixture.")
    parser.add_argument("--skip-public-scan", action="store_true", help="Validate only the input payload, not all public artifact files.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    validate_schema_file()
    data = load_json(args.input)
    validate_payload(data)
    if not args.skip_public_scan:
        scan_public_files()
    print(f"PASS road hazard event API contract: {len(data['events'])} events, schema/privacy checks passed")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"FAIL road hazard event API contract: {exc}", file=sys.stderr)
        raise SystemExit(1)
