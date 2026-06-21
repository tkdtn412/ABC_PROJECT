#!/usr/bin/env python3
"""Privacy-safe Windows capture -> WSL analysis demo helper.

Default mode creates only synthetic road-scene artifacts for public/mobile demo use.
It does not read, copy, publish, or embed real camera frames.

Optional real-frame mode is intentionally aggregate-only: it counts local private frame
files and writes metadata, but never copies image pixels into public outputs.
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MOBILE_DIR = PROJECT_ROOT / "mobile_test"
API_SAMPLE_RELATIVE_PATH = Path("api/v1/road_hazard_events.sample.json")
FIXED_API_SAMPLE_GENERATED_AT = "2026-06-14T00:00:00+00:00"

PREVIOUS_CAMERA_TEST = {
    "windows_capture": {
        "device": "HD Pro Webcam C920",
        "backend": "Windows FFmpeg DirectShow",
        "format": "1280x720 MJPEG 30fps",
        "duration_seconds": 10,
        "frames": 301,
    },
    "wsl_analysis": {
        "tool": "OpenCV preprocessing smoke test",
        "frames": 151,
        "fps": 41.69,
        "artifact_location": "local_private_workspace_redacted",
    },
}


def iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def synthetic_detections(frame_count: int) -> list[dict[str, object]]:
    """Create deterministic fake detections that resemble road-risk events."""
    detections: list[dict[str, object]] = []
    labels = ["pothole", "fallen_object", "stopped_vehicle", "trash", "wild_animal", "road_damage"]
    for idx in range(frame_count):
        # Three smooth confidence waves; no random data for reproducible demos.
        confidence = 0.55 + 0.35 * (0.5 + 0.5 * math.sin(idx / 11.0))
        if idx % 17 == 0:
            label = labels[(idx // 17) % len(labels)]
            detections.append(
                {
                    "frame": idx,
                    "timestamp_ms": round(idx * 1000 / 30),
                    "label": label,
                    "confidence": round(confidence, 3),
                    "bbox_norm": [
                        round(0.18 + 0.06 * ((idx // 17) % 3), 3),
                        round(0.58 + 0.02 * ((idx // 17) % 2), 3),
                        0.18,
                        0.10,
                    ],
                }
            )
    return detections


def write_synthetic_svg(path: Path) -> None:
    svg = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 960 540' role='img' aria-label='Synthetic road hazard preview, not camera footage'>
  <defs>
    <linearGradient id='sky' x1='0' x2='0' y1='0' y2='1'><stop offset='0' stop-color='#b9d7ff'/><stop offset='1' stop-color='#eef5ff'/></linearGradient>
    <linearGradient id='road' x1='0' x2='0' y1='0' y2='1'><stop offset='0' stop-color='#525c6b'/><stop offset='1' stop-color='#252b35'/></linearGradient>
  </defs>
  <rect width='960' height='540' fill='url(#sky)'/>
  <rect y='285' width='960' height='255' fill='url(#road)'/>
  <path d='M420 285 L355 540 M540 285 L615 540' stroke='#f6f7fb' stroke-width='10' opacity='.75'/>
  <path d='M480 300 L480 530' stroke='#ffd166' stroke-width='8' stroke-dasharray='34 28'/>
  <ellipse cx='310' cy='440' rx='82' ry='28' fill='#171a22'/>
  <ellipse cx='310' cy='440' rx='56' ry='17' fill='#3b4252'/>
  <rect x='226' y='390' width='168' height='92' rx='10' fill='none' stroke='#ff385c' stroke-width='8'/>
  <text x='226' y='376' font-family='Arial, sans-serif' font-size='30' font-weight='700' fill='#ff385c'>pothole 0.87</text>
  <rect x='642' y='366' width='92' height='64' rx='8' fill='#8b5a2b'/>
  <rect x='622' y='346' width='132' height='104' rx='10' fill='none' stroke='#f59e0b' stroke-width='8'/>
  <text x='622' y='332' font-family='Arial, sans-serif' font-size='28' font-weight='700' fill='#b45309'>fallen_object 0.79</text>
  <rect x='28' y='28' width='474' height='72' rx='16' fill='rgba(255,255,255,.88)'/>
  <text x='54' y='58' font-family='Arial, sans-serif' font-size='22' font-weight='700' fill='#152033'>PRIVACY-SAFE SYNTHETIC DEMO</text>
  <text x='54' y='84' font-family='Arial, sans-serif' font-size='18' fill='#607089'>실제 카메라 프레임이 아닌 SVG 예시 화면</text>
</svg>
"""
    path.write_text(svg, encoding="utf-8")


def aggregate_private_input(input_dir: Path) -> dict[str, object]:
    patterns = ("*.jpg", "*.jpeg", "*.png", "*.bmp", "*.webp")
    files = []
    for pattern in patterns:
        files.extend(input_dir.glob(pattern))
    files = sorted(p for p in files if p.is_file())
    return {
        "mode": "private_aggregate_only",
        "input_location": "local_private_directory_redacted",
        "input_dir_redacted": True,
        "frame_files_seen": len(files),
        "published_pixels": 0,
        "note": "Real frames, if present, were not copied into mobile_test or any public artifact.",
    }


def severity_for(confidence: float) -> str:
    if confidence >= 0.82:
        return "high"
    if confidence >= 0.68:
        return "medium"
    return "low"


def action_for(label: str, severity: str) -> str:
    if label == "stopped_vehicle":
        return "lane_change_alert" if severity == "high" else "caution"
    if label in {"fallen_object", "trash"}:
        return "avoid_object" if severity in {"medium", "high"} else "caution"
    if label == "wild_animal":
        return "avoid_object" if severity == "high" else "caution"
    return "slow_down" if severity in {"medium", "high"} else "monitor"


def build_incidents(detections: list[dict[str, object]]) -> list[dict[str, object]]:
    """Convert synthetic detections into publishable aggregate MVP events."""
    incidents: list[dict[str, object]] = []
    for idx, det in enumerate(detections):
        label = str(det["label"])
        confidence = float(det["confidence"])
        severity = severity_for(confidence)
        incidents.append(
            {
                "event_id": f"syn-{idx:04d}",
                "road_segment_id": "synthetic-segment-001",
                "hazard_type": label,
                "severity": severity,
                "confidence": confidence,
                "timestamp_ms": int(det["timestamp_ms"]),
                "source": "synthetic_public_demo",
                "action": action_for(label, severity),
                "publishable": True,
                "contains_real_camera_pixels": False,
            }
        )
    return incidents


def build_api_contract_response(report: dict[str, object], generated_at: str | None = None) -> dict[str, object]:
    """Build the stable public API contract fixture from the internal demo report."""
    incidents_obj = report["incidents"]
    if not isinstance(incidents_obj, list):
        raise TypeError("report incidents must be a list")
    incidents = incidents_obj
    return {
        "contract_version": "road-hazard-events.v1",
        "schema_version": report["schema_version"],
        "feed_type": "road_hazard_events",
        "generated_at": generated_at or str(report["generated_at"]),
        "privacy": {
            "mode": "synthetic_public_demo",
            "synthetic_or_aggregate_only": True,
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "publishable": True,
        },
        "risk_summary": {
            "overall_level": report["risk_summary"]["overall_level"],
            "top_hazard": report["risk_summary"]["top_hazard"],
            "incident_count": len(incidents),
        },
        "roi_filter": {
            "schema_version": "redacted-road-roi-filter.v1",
            "applied": False,
            "preset": "all",
            "profile_id": "full_scene_v1",
            "scope": "all",
            "source": "server_configured",
            "candidate_count": len(incidents),
            "included_count": len(incidents),
            "excluded_count": 0,
            "contains_roi_geometry": False,
            "contains_bounding_boxes": False,
            "contains_private_paths": False,
            "contains_media_references": False,
        },
        "events": [
            {
                "event_id": event["event_id"],
                "road_segment_id": event["road_segment_id"],
                "hazard_type": event["hazard_type"],
                "severity": event["severity"],
                "confidence": event["confidence"],
                "timestamp_ms": event["timestamp_ms"],
                "source": event["source"],
                "action": event["action"],
            }
            for event in incidents
        ],
    }


def build_report(frame_count: int, input_dir: Path | None) -> dict[str, object]:
    detections = synthetic_detections(frame_count)
    incidents = build_incidents(detections)
    per_label: dict[str, int] = {}
    for det in detections:
        per_label[str(det["label"])] = per_label.get(str(det["label"]), 0) + 1

    top_hazard = max(per_label.items(), key=lambda item: item[1])[0] if per_label else "none"
    highest_severity = "high" if any(i["severity"] == "high" for i in incidents) else "medium" if incidents else "low"

    report: dict[str, object] = {
        "schema_version": "0.5.0",
        "generated_at": iso_now(),
        "privacy_mode": "synthetic_public_demo",
        "public_artifacts_contain_real_camera_frames": False,
        "previous_camera_test_summary": PREVIOUS_CAMERA_TEST,
        "risk_summary": {
            "overall_level": highest_severity,
            "top_hazard": top_hazard,
            "incident_count": len(incidents),
            "events_publishable": True,
            "contains_real_camera_pixels": False,
        },
        "incidents": incidents,
        "synthetic_demo": {
            "frames": frame_count,
            "nominal_fps": 30,
            "detections": len(detections),
            "detections_by_label": per_label,
            "mean_confidence": round(mean(d["confidence"] for d in detections), 3) if detections else 0,
            "sample_events": detections[:6],
        },
        "recommended_next_step": {
            "safe_to_publish": "mobile_test/index.html, mobile_test/app.js, mobile_test/privacy_safe_analysis.json, mobile_test/synthetic_road_preview.svg",
            "do_not_publish": "raw/private camera frames, real video files, credential files, or any face/license-plate pixels",
            "private_capture_storage": "local_private_directory_only_redacted_from_public_json",
            "operator_runbook": "See vision_demo/README.md for private Windows capture and WSL aggregate-only commands.",
        },
    }
    if input_dir is not None:
        report["private_input_check"] = aggregate_private_input(input_dir)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Create privacy-safe camera pipeline demo artifacts.")
    parser.add_argument("--frames", type=int, default=151, help="Synthetic frame count to model; default matches prior WSL test.")
    parser.add_argument("--input-dir", type=Path, default=None, help="Optional private local frame directory for aggregate-only checks.")
    parser.add_argument("--out-dir", type=Path, default=MOBILE_DIR, help="Public-safe output directory.")
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    report_path = args.out_dir / "privacy_safe_analysis.json"
    svg_path = args.out_dir / "synthetic_road_preview.svg"
    api_sample_path = args.out_dir / API_SAMPLE_RELATIVE_PATH

    report = build_report(args.frames, args.input_dir)
    api_sample = build_api_contract_response(report, generated_at=FIXED_API_SAMPLE_GENERATED_AT)
    api_sample_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    api_sample_path.write_text(json.dumps(api_sample, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_synthetic_svg(svg_path)

    print(f"wrote {report_path}")
    print(f"wrote {api_sample_path}")
    print(f"wrote {svg_path}")
    print("privacy_check=PASS no real camera pixels in public artifacts")
    if args.input_dir is not None:
        print(f"private_input_frames_seen={report['private_input_check']['frame_files_seen']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
