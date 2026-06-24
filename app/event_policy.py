from __future__ import annotations

"""Privacy-safe event policy helpers for local metadata-only detections.

The policy accepts only metadata (for example normalized bounding boxes) and
camera settings. It never accepts frame bytes, image paths, or stream URLs.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any


@dataclass(frozen=True)
class EventPolicyDecision:
    should_emit: bool
    status: str
    details: dict[str, Any]


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _bbox_center(metadata: dict[str, Any]) -> tuple[float, float] | None:
    bbox = metadata.get("bbox")
    if isinstance(bbox, dict):
        x = _number(bbox.get("x"), -1.0)
        y = _number(bbox.get("y"), -1.0)
        w = _number(bbox.get("w"), 0.0)
        h = _number(bbox.get("h"), 0.0)
        cx = x + (w / 2.0)
        cy = y + (h / 2.0)
    else:
        xyxy = metadata.get("bbox_normalized")
        if isinstance(xyxy, dict):
            x1 = _number(xyxy.get("x1"), -1.0)
            y1 = _number(xyxy.get("y1"), -1.0)
            x2 = _number(xyxy.get("x2"), -1.0)
            y2 = _number(xyxy.get("y2"), -1.0)
        elif isinstance(xyxy, (list, tuple)) and len(xyxy) >= 4:
            x1 = _number(xyxy[0], -1.0)
            y1 = _number(xyxy[1], -1.0)
            x2 = _number(xyxy[2], -1.0)
            y2 = _number(xyxy[3], -1.0)
        else:
            return None
        if x2 < x1:
            x1, x2 = x2, x1
        if y2 < y1:
            y1, y2 = y2, y1
        cx = x1 + ((x2 - x1) / 2.0)
        cy = y1 + ((y2 - y1) / 2.0)
    if not (0.0 <= cx <= 1.0 and 0.0 <= cy <= 1.0):
        return None
    return (round(cx, 4), round(cy, 4))


def _normalized_point(value: Any) -> tuple[float, float] | None:
    if isinstance(value, dict):
        x = _number(value.get("x"), -1.0)
        y = _number(value.get("y"), -1.0)
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        x = _number(value[0], -1.0)
        y = _number(value[1], -1.0)
    else:
        return None
    if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
        return None
    return (round(x, 4), round(y, 4))


def _roi_polygon(roi: dict[str, Any]) -> list[tuple[float, float]]:
    raw_points = roi.get("polygon")
    if not isinstance(raw_points, list):
        return []
    points = []
    for raw_point in raw_points:
        point = _normalized_point(raw_point)
        if point is not None:
            points.append(point)
    return points if len(points) >= 3 else []


def _point_in_polygon(point: tuple[float, float], polygon: list[tuple[float, float]]) -> bool:
    x, y = point
    inside = False
    previous_x, previous_y = polygon[-1]
    for current_x, current_y in polygon:
        if (current_y > y) != (previous_y > y):
            crossing_x = (previous_x - current_x) * (y - current_y) / (previous_y - current_y) + current_x
            if x <= crossing_x:
                inside = not inside
        previous_x, previous_y = current_x, current_y
    return inside


def _roi_decision(camera_settings: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    roi = camera_settings.get("roi")
    if not isinstance(roi, dict):
        return {"configured": False, "matched": True}
    center = _bbox_center(metadata)
    if center is None:
        # No usable bbox means we cannot safely reject; keep metadata-only flow alive.
        return {"configured": True, "matched": True, "reason": "no_normalized_bbox", "roi": roi}
    polygon = _roi_polygon(roi)
    if polygon:
        matched = _point_in_polygon(center, polygon)
        return {
            "configured": True,
            "type": "polygon",
            "matched": matched,
            "center": {"x": center[0], "y": center[1]},
            "polygon": [{"x": point[0], "y": point[1]} for point in polygon],
        }
    x1 = max(0.0, min(1.0, _number(roi.get("x1"), 0.0)))
    y1 = max(0.0, min(1.0, _number(roi.get("y1"), 0.0)))
    x2 = max(0.0, min(1.0, _number(roi.get("x2"), 1.0)))
    y2 = max(0.0, min(1.0, _number(roi.get("y2"), 1.0)))
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    matched = x1 <= center[0] <= x2 and y1 <= center[1] <= y2
    return {
        "configured": True,
        "type": "rectangle",
        "matched": matched,
        "center": {"x": center[0], "y": center[1]},
        "roi": {"x1": x1, "y1": y1, "x2": x2, "y2": y2},
    }


def _is_duplicate(
    *,
    camera_id: str,
    label: str,
    risk: str,
    recent_events: list[dict[str, Any]],
    cooldown_seconds: int,
    now: datetime,
) -> bool:
    if cooldown_seconds <= 0:
        return False
    for event in recent_events:
        if str(event.get("camera_id") or "") != camera_id:
            continue
        if str(event.get("label") or "") != label:
            continue
        if str(event.get("risk") or "") != risk:
            continue
        created_at = _parse_time(event.get("created_at"))
        if created_at is None:
            continue
        age_seconds = (now - created_at).total_seconds()
        if age_seconds <= cooldown_seconds:
            return True
    return False


def apply_event_policy(
    *,
    camera_settings: dict[str, Any] | None,
    metadata: dict[str, Any] | None,
    label: str,
    risk: str,
    recent_events: list[dict[str, Any]] | None,
    camera_id: str = "",
    now: datetime | None = None,
) -> EventPolicyDecision:
    """Apply ROI and dedup/cooldown rules to a synthetic metadata event."""
    settings = camera_settings if isinstance(camera_settings, dict) else {}
    metadata = metadata if isinstance(metadata, dict) else {}
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    roi = _roi_decision(settings, metadata)
    details = {
        "privacy": "metadata_only_no_frame_storage",
        "roi": roi,
        "dedup": {"configured": False, "matched": False},
    }

    if roi.get("configured") and not roi.get("matched"):
        return EventPolicyDecision(False, "filtered_outside_roi", details)

    cooldown_seconds = max(0, int(_number(settings.get("event_cooldown_seconds"), 0)))
    duplicate = _is_duplicate(
        camera_id=camera_id,
        label=label,
        risk=risk,
        recent_events=recent_events or [],
        cooldown_seconds=cooldown_seconds,
        now=now,
    )
    details["dedup"] = {
        "configured": cooldown_seconds > 0,
        "matched": duplicate,
        "cooldown_seconds": cooldown_seconds,
    }
    if duplicate:
        return EventPolicyDecision(False, "deduped_cooldown", details)

    return EventPolicyDecision(True, "emit", details)
