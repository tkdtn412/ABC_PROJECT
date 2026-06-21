#!/usr/bin/env python3
"""Convert redacted private aggregate detections into road-hazard-events.v1.

This adapter is intentionally metadata-only. It accepts a strict aggregate JSON
shape, rejects private paths/media references/secrets, and emits only the stable
public event contract used by the mobile mock API. It never reads image/video
files and never carries raw filenames, paths, camera IDs, frame IDs, or boxes
into the public feed.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.validate_api_contract import validate_payload  # noqa: E402

ALLOWED_TOP_LEVEL_KEYS = {"schema_version", "generated_at", "privacy_mode", "incidents", "aggregate_events"}
ALLOWED_INPUT_EVENT_KEYS = {"hazard_type", "confidence", "timestamp_ms", "first_seen_ms", "road_segment_id"}
ALLOWED_HAZARDS = {"pothole", "fallen_object", "stopped_vehicle", "trash", "wild_animal", "road_damage"}
ALLOWED_SEGMENT_PATTERN = re.compile(r"^(synthetic|redacted)-segment-[0-9]{3}$")
FORBIDDEN_INPUT_PATTERNS = [
    ("private_path", re.compile(r"/home/|/mnt/|[A-Za-z]:[\\/]+Users[\\/]|ABC_PROJECT_PRIVATE", re.IGNORECASE)),
    ("media_reference", re.compile(r"\.(jpg|jpeg|png|bmp|webp|mp4|avi|mov|mkv|webm)\b", re.IGNORECASE)),
    ("frame_filename", re.compile(r"frame[_-]?\d+\.(jpg|jpeg|png|bmp|webp)", re.IGNORECASE)),
    ("data_image", re.compile(r"data:image/", re.IGNORECASE)),
    ("file_url", re.compile(r"file://", re.IGNORECASE)),
    ("credential", re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{12,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}", re.IGNORECASE)),
    ("capture_command", re.compile(r"ffmpeg\s+-f\s+dshow|v4l2|avfoundation", re.IGNORECASE)),
]
SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}


class AdapterError(ValueError):
    """Client-safe adapter error that must not include private input text."""


def _safe_fail(message: str) -> None:
    raise AdapterError(message)


def load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AdapterError("input aggregate JSON could not be read") from exc
    if not isinstance(data, dict):
        _safe_fail("input aggregate must be a JSON object")
    return data


def assert_no_forbidden_strings(value: Any) -> None:
    """Fail closed if any input string looks like a private/media/secret leak."""
    if isinstance(value, dict):
        for key, child in value.items():
            assert_no_forbidden_strings(key)
            assert_no_forbidden_strings(child)
        return
    if isinstance(value, list):
        for child in value:
            assert_no_forbidden_strings(child)
        return
    if isinstance(value, str):
        for _name, pattern in FORBIDDEN_INPUT_PATTERNS:
            if pattern.search(value):
                _safe_fail("input aggregate contains a non-publishable reference")


def severity_for(confidence: float) -> str:
    if confidence >= 0.82:
        return "high"
    if confidence >= 0.68:
        return "medium"
    return "low"


def action_for(hazard_type: str, severity: str) -> str:
    if hazard_type == "stopped_vehicle":
        return "lane_change_alert" if severity == "high" else "caution"
    if hazard_type in {"fallen_object", "trash"}:
        return "avoid_object" if severity in {"medium", "high"} else "caution"
    if hazard_type == "wild_animal":
        return "avoid_object" if severity == "high" else "caution"
    return "slow_down" if severity in {"medium", "high"} else "monitor"


def parse_confidence(value: Any) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        _safe_fail("event confidence must be a finite number between 0 and 1")
    confidence = float(value)
    if not math.isfinite(confidence) or not 0 <= confidence <= 1:
        _safe_fail("event confidence must be a finite number between 0 and 1")
    return round(confidence, 3)


def parse_timestamp(event: dict[str, Any]) -> int:
    value = event.get("timestamp_ms", event.get("first_seen_ms"))
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        _safe_fail("event timestamp_ms must be a non-negative integer")
    return value


def normalize_segment(value: Any) -> str:
    if value is None:
        return "redacted-segment-001"
    if isinstance(value, str) and ALLOWED_SEGMENT_PATTERN.fullmatch(value):
        return value
    return "redacted-segment-001"


def extract_input_events(data: dict[str, Any]) -> list[dict[str, Any]]:
    unexpected = set(data) - ALLOWED_TOP_LEVEL_KEYS
    if unexpected:
        _safe_fail("input aggregate contains unsupported top-level fields")
    if data.get("privacy_mode") != "private_aggregate_only":
        _safe_fail("input aggregate must declare privacy_mode=private_aggregate_only")
    raw_events = data.get("incidents", data.get("aggregate_events"))
    if not isinstance(raw_events, list) or not raw_events:
        _safe_fail("input aggregate must contain at least one aggregate event")

    events: list[dict[str, Any]] = []
    for raw_event in raw_events:
        if not isinstance(raw_event, dict):
            _safe_fail("aggregate events must be JSON objects")
        if set(raw_event) - ALLOWED_INPUT_EVENT_KEYS:
            _safe_fail("aggregate event contains unsupported fields")
        hazard_type = raw_event.get("hazard_type")
        if hazard_type not in ALLOWED_HAZARDS:
            _safe_fail("aggregate event has unsupported hazard_type")
        confidence = parse_confidence(raw_event.get("confidence"))
        timestamp_ms = parse_timestamp(raw_event)
        events.append(
            {
                "road_segment_id": normalize_segment(raw_event.get("road_segment_id")),
                "hazard_type": hazard_type,
                "confidence": confidence,
                "timestamp_ms": timestamp_ms,
            }
        )
    return sorted(events, key=lambda item: (item["timestamp_ms"], item["hazard_type"], -item["confidence"]))


def merge_duplicate_events(events: list[dict[str, Any]], window_ms: int) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    active: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def flush(group: list[dict[str, Any]]) -> None:
        representative = min(group, key=lambda event: (event["timestamp_ms"], event["hazard_type"]))
        best_confidence = max(float(event["confidence"]) for event in group)
        merged.append(
            {
                "road_segment_id": representative["road_segment_id"],
                "hazard_type": representative["hazard_type"],
                "confidence": round(best_confidence, 3),
                "timestamp_ms": min(int(event["timestamp_ms"]) for event in group),
            }
        )

    for event in events:
        key = (event["road_segment_id"], event["hazard_type"])
        group = active.get(key)
        if group is None or int(event["timestamp_ms"]) - int(group[0]["timestamp_ms"]) > window_ms:
            if group:
                flush(group)
            active[key] = [event]
        else:
            group.append(event)
    for group in active.values():
        flush(group)
    return sorted(merged, key=lambda item: (item["timestamp_ms"], item["hazard_type"], -item["confidence"]))


def build_contract_payload(
    data: dict[str, Any],
    *,
    min_confidence: float = 0.0,
    merge_duplicates: bool = False,
    merge_window_ms: int = 1000,
    generated_at: str | None = None,
) -> dict[str, Any]:
    assert_no_forbidden_strings(data)
    events = [event for event in extract_input_events(data) if event["confidence"] >= min_confidence]
    if merge_duplicates:
        events = merge_duplicate_events(events, merge_window_ms)
    if not events:
        _safe_fail("no publishable aggregate events after filtering")

    public_events: list[dict[str, Any]] = []
    for idx, event in enumerate(events):
        severity = severity_for(float(event["confidence"]))
        hazard_type = str(event["hazard_type"])
        public_events.append(
            {
                "event_id": f"agg-{idx:04d}",
                "road_segment_id": str(event["road_segment_id"]),
                "hazard_type": hazard_type,
                "severity": severity,
                "confidence": float(event["confidence"]),
                "timestamp_ms": int(event["timestamp_ms"]),
                "source": "private_aggregate_adapter",
                "action": action_for(hazard_type, severity),
            }
        )

    counts: dict[str, int] = {}
    for event in public_events:
        counts[event["hazard_type"]] = counts.get(event["hazard_type"], 0) + 1
    top_hazard = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]
    overall_level = max((event["severity"] for event in public_events), key=lambda value: SEVERITY_RANK[value])

    payload = {
        "contract_version": "road-hazard-events.v1",
        "schema_version": "0.5.0",
        "feed_type": "road_hazard_events",
        "generated_at": generated_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "privacy": {
            "mode": "private_aggregate_only",
            "synthetic_or_aggregate_only": True,
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "publishable": True,
        },
        "risk_summary": {
            "overall_level": overall_level,
            "top_hazard": top_hazard,
            "incident_count": len(public_events),
        },
        "roi_filter": {
            "schema_version": "redacted-road-roi-filter.v1",
            "applied": False,
            "preset": "all",
            "profile_id": "full_scene_v1",
            "scope": "all",
            "source": "server_configured",
            "candidate_count": len(public_events),
            "included_count": len(public_events),
            "excluded_count": 0,
            "contains_roi_geometry": False,
            "contains_bounding_boxes": False,
            "contains_private_paths": False,
            "contains_media_references": False,
        },
        "events": public_events,
    }
    validate_payload(payload)
    return payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Adapt redacted private aggregate detections to road-hazard-events.v1 JSON.")
    parser.add_argument("--input", required=True, type=Path, help="Strict private aggregate JSON input; metadata only.")
    parser.add_argument("--output", required=True, type=Path, help="Output road-hazard-events.v1 JSON path.")
    parser.add_argument("--min-confidence", type=float, default=0.0, help="Drop events below this confidence threshold (0..1).")
    parser.add_argument("--merge-duplicates", action="store_true", help="Merge same-segment/same-hazard events within the time window.")
    parser.add_argument("--merge-window-ms", type=int, default=1000, help="Duplicate merge window in milliseconds.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not math.isfinite(args.min_confidence) or not 0 <= args.min_confidence <= 1:
        print("FAIL private aggregate adapter: invalid confidence threshold", file=sys.stderr)
        return 1
    if args.merge_window_ms < 0:
        print("FAIL private aggregate adapter: invalid merge window", file=sys.stderr)
        return 1
    try:
        data = load_json(args.input)
        payload = build_contract_payload(
            data,
            min_confidence=args.min_confidence,
            merge_duplicates=args.merge_duplicates,
            merge_window_ms=args.merge_window_ms,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except AdapterError as exc:
        print(f"FAIL private aggregate adapter: {exc}", file=sys.stderr)
        return 1
    except AssertionError:
        print("FAIL private aggregate adapter: generated payload failed public contract validation", file=sys.stderr)
        return 1
    print(f"PASS private aggregate adapter: wrote {len(payload['events'])} publishable aggregate events")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
