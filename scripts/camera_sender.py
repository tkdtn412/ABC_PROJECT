from __future__ import annotations

"""Local camera sender skeleton for ABC_ROAD_CCTV_PROJECT.

Safe default: register camera metadata and optionally send heartbeat events only.
It does not store frames or video. OpenCV probing is optional and disabled unless
--probe-camera is passed on a machine that has cv2 and a camera device.
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote
from urllib import error, request


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CAMERA_ID = "laptop-cam-1"
DEFAULT_CAMERA_NAME = "노트북 카메라"
DEFAULT_CAMERA_LOCATION = "local laptop"
DEFAULT_CAPTURE_DIR = PROJECT_ROOT / "local_storage" / "camera_frames"
DEFAULT_CAPTURE_MANIFEST = PROJECT_ROOT / "local_storage" / "camera_frames" / "capture_manifest.jsonl"
ALLOWED_CAPTURE_ROOTS = (
    PROJECT_ROOT / "local_storage",
    PROJECT_ROOT / "data" / "private_captures",
)


@dataclass
class CameraConfig:
    camera_id: str
    name: str
    location: str
    server_url: str
    stream_url: str | None = None
    status: str = "online"


def post_json(server_url: str, path: str, payload: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
    url = server_url.rstrip("/") + path
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json; charset=utf-8"})
    with request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_json(server_url: str, path: str, timeout: float = 5.0) -> dict[str, Any]:
    url = server_url.rstrip("/") + path
    req = request.Request(url, method="GET")
    with request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def register_camera(config: CameraConfig) -> dict[str, Any]:
    return post_json(
        config.server_url,
        "/api/cameras",
        {
            "camera_id": config.camera_id,
            "name": config.name,
            "location": config.location,
            "status": config.status,
            "stream_url": config.stream_url,
        },
    )


def fetch_camera_config(config: CameraConfig) -> dict[str, Any]:
    """Fetch privacy-safe camera policy from the local API."""
    quoted_id = quote(config.camera_id, safe="")
    return get_json(config.server_url, f"/api/cameras/config?camera_id={quoted_id}")


def sender_runtime_settings(config_response: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize sender-consumable settings while rejecting unsafe fields."""
    camera_config = config_response.get("camera_config") if isinstance(config_response, dict) else {}
    if not isinstance(camera_config, dict):
        camera_config = {}
    settings = camera_config.get("settings") if isinstance(camera_config.get("settings"), dict) else {}
    heartbeat_interval = _positive_number(camera_config.get("heartbeat_interval_seconds"), default=30.0)
    return {
        "heartbeat_interval_seconds": heartbeat_interval,
        "fps": _positive_number(settings.get("fps"), default=30.0),
        "width": int(_positive_number(settings.get("width"), default=1920.0)),
        "height": int(_positive_number(settings.get("height"), default=1080.0)),
        "confidence_threshold": _bounded_number(settings.get("confidence_threshold"), default=0.55, minimum=0.0, maximum=1.0),
        "event_cooldown_seconds": max(0.0, _positive_number(settings.get("event_cooldown_seconds"), default=0.0)),
        "roi": settings.get("roi") if isinstance(settings.get("roi"), dict) else None,
        "privacy": "metadata_only_no_stream_reference_no_private_path",
    }


def sync_sender_settings(config: CameraConfig) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fetch server-side camera settings without making camera checks depend on it."""
    try:
        config_response = fetch_camera_config(config)
    except error.URLError as exc:
        return {}, {
            "synced": False,
            "reason": type(exc).__name__,
            "privacy": "metadata_only_no_stream_reference_no_private_path",
        }
    settings = sender_runtime_settings(config_response)
    return settings, {
        "synced": True,
        "settings": settings,
        "privacy": "metadata_only_no_stream_reference_no_private_path",
    }


def _positive_number(value: Any, *, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _bounded_number(value: Any, *, default: float, minimum: float, maximum: float) -> float:
    parsed = _positive_number(value, default=default)
    return parsed if minimum <= parsed <= maximum else default


def probe_camera(device_index: int) -> dict[str, Any]:
    """Return a metadata-only camera probe. Never saves or returns a frame."""
    try:
        import cv2  # type: ignore
    except Exception as exc:  # pragma: no cover - depends on optional local install
        return {"available": False, "reason": f"opencv_unavailable:{type(exc).__name__}"}

    cap = cv2.VideoCapture(device_index)
    try:
        if not cap.isOpened():
            return {"available": False, "reason": "camera_not_opened"}
        ok, _frame = cap.read()
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        return {"available": bool(ok), "width": width, "height": height, "fps": fps, "frame_saved": False}
    finally:
        cap.release()


def parse_windows_directshow_devices(ffmpeg_output: str) -> list[dict[str, str]]:
    """Parse ffmpeg DirectShow device listing into metadata-only records."""
    devices: list[dict[str, str]] = []
    pending_name: str | None = None
    for line in ffmpeg_output.splitlines():
        stripped = line.strip()
        if '"' not in stripped:
            continue
        before, quote, rest = stripped.partition('"')
        if not quote:
            continue
        name, _, suffix = rest.partition('"')
        if not name:
            continue
        if "(video)" in suffix:
            pending_name = name
            devices.append({"name": name, "kind": "video"})
        elif "(audio)" in suffix:
            pending_name = name
            devices.append({"name": name, "kind": "audio"})
        elif "Alternative name" in before and pending_name and devices:
            devices[-1]["alternative_name"] = name
    return devices


def list_windows_directshow_devices(
    *,
    ffmpeg_cmd: str = "ffmpeg",
    runner: Any = subprocess.run,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """List Windows DirectShow devices via ffmpeg without capturing pixels."""
    cmd = [ffmpeg_cmd, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"]
    try:
        completed = runner(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return {"available": False, "reason": "ffmpeg_not_found", "devices": [], "privacy": "metadata_only_no_frame_storage"}
    except subprocess.TimeoutExpired:
        return {"available": False, "reason": "ffmpeg_probe_timeout", "devices": [], "privacy": "metadata_only_no_frame_storage"}
    output = "\n".join(str(part or "") for part in (getattr(completed, "stdout", ""), getattr(completed, "stderr", "")))
    devices = parse_windows_directshow_devices(output)
    video_devices = [device for device in devices if device.get("kind") == "video"]
    return {
        "available": bool(video_devices),
        "reason": "ok" if video_devices else "no_video_devices_found",
        "devices": video_devices,
        "device_count": len(video_devices),
        "privacy": "metadata_only_no_frame_storage",
    }


def probe_windows_directshow_camera(
    *,
    device_name: str | None = None,
    ffmpeg_cmd: str = "ffmpeg",
    runner: Any = subprocess.run,
) -> dict[str, Any]:
    """Select one Windows DirectShow camera by name, or the first video device."""
    listing = list_windows_directshow_devices(ffmpeg_cmd=ffmpeg_cmd, runner=runner)
    devices = listing.get("devices", [])
    selected = None
    if isinstance(devices, list):
        if device_name:
            selected = next((device for device in devices if device.get("name") == device_name), None)
        elif devices:
            selected = devices[0]
    if selected is None:
        reason = "requested_windows_camera_not_found" if device_name and listing.get("available") else listing.get("reason", "no_video_devices_found")
        return {
            "available": False,
            "backend": "ffmpeg_directshow",
            "reason": reason,
            "requested_device_name": device_name,
            "devices": devices,
            "frame_saved": False,
            "privacy": "metadata_only_no_frame_storage",
        }
    return {
        "available": True,
        "backend": "ffmpeg_directshow",
        "device_name": selected.get("name"),
        "requested_device_name": device_name,
        "device_count": listing.get("device_count", len(devices)),
        "frame_saved": False,
        "privacy": "metadata_only_no_frame_storage",
    }


def _safe_capture_dir(capture_dir: str | Path | None) -> Path:
    requested = Path(capture_dir or DEFAULT_CAPTURE_DIR)
    if not requested.is_absolute():
        requested = PROJECT_ROOT / requested
    resolved = requested.resolve()
    allowed = [root.resolve() for root in ALLOWED_CAPTURE_ROOTS]
    under_project_allowed_root = any(resolved == root or root in resolved.parents for root in allowed)
    parts = resolved.parts
    under_named_local_storage = "local_storage" in parts
    under_named_private_captures = "data" in parts and "private_captures" in parts
    if not (under_project_allowed_root or under_named_local_storage or under_named_private_captures):
        raise ValueError("capture_dir_must_be_under_local_storage_or_data_private_captures")
    return resolved


def _capture_manifest_path(capture_dir: str | Path | None) -> Path:
    return _safe_capture_dir(capture_dir) / "capture_manifest.jsonl"


def write_capture_manifest(
    *,
    capture_dir: str | Path | None,
    camera_id: str,
    frame_path: str | Path,
    captured_at: datetime | None = None,
) -> dict[str, Any]:
    """Append privacy-limited metadata for a locally stored development frame."""
    safe_dir = _safe_capture_dir(capture_dir)
    frame = Path(frame_path).resolve()
    if not (frame == safe_dir or safe_dir in frame.parents):
        raise ValueError("frame_path_must_be_under_capture_dir")
    record = {
        "camera_id": camera_id,
        "captured_at": (captured_at or datetime.now(timezone.utc)).isoformat(),
        "file_name": frame.name,
        "size_bytes": frame.stat().st_size if frame.exists() else 0,
        "privacy": "local_private_frame_storage_manifest_only",
    }
    manifest_path = _capture_manifest_path(safe_dir)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    with manifest_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record


def capture_camera_frame(
    *,
    device_index: int,
    camera_id: str,
    capture_dir: str | Path | None = None,
    timestamp: datetime | None = None,
) -> dict[str, Any]:
    """Capture one local development frame into ignored private storage."""
    safe_dir = _safe_capture_dir(capture_dir)
    try:
        import cv2  # type: ignore
    except Exception as exc:  # pragma: no cover - depends on optional local install
        return {
            "available": False,
            "captured": False,
            "frame_saved": False,
            "reason": f"opencv_unavailable:{type(exc).__name__}",
            "capture_dir": str(safe_dir),
            "privacy": "local_private_frame_storage",
        }

    cap = cv2.VideoCapture(device_index)
    try:
        if not cap.isOpened():
            return {
                "available": False,
                "captured": False,
                "frame_saved": False,
                "reason": "camera_not_opened",
                "capture_dir": str(safe_dir),
                "privacy": "local_private_frame_storage",
            }
        ok, frame = cap.read()
        if not ok or frame is None:
            return {
                "available": False,
                "captured": False,
                "frame_saved": False,
                "reason": "frame_read_failed",
                "capture_dir": str(safe_dir),
                "privacy": "local_private_frame_storage",
            }
        safe_dir.mkdir(parents=True, exist_ok=True)
        ts = (timestamp or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
        safe_camera_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in camera_id)[:80] or "camera"
        frame_path = safe_dir / f"{safe_camera_id}_{ts}.jpg"
        written = bool(cv2.imwrite(str(frame_path), frame))
        manifest = None
        if written:
            manifest = write_capture_manifest(capture_dir=safe_dir, camera_id=camera_id, frame_path=frame_path)
        return {
            "available": True,
            "captured": written,
            "frame_saved": written,
            "frame_path": str(frame_path) if written else None,
            "capture_dir": str(safe_dir),
            "manifest": manifest,
            "privacy": "local_private_frame_storage",
        }
    finally:
        cap.release()


def capture_windows_directshow_frame(
    *,
    device_name: str,
    camera_id: str,
    capture_dir: str | Path | None = None,
    ffmpeg_cmd: str = "ffmpeg",
    timestamp: datetime | None = None,
    runner: Any = subprocess.run,
) -> dict[str, Any]:
    """Capture one Windows DirectShow frame through ffmpeg into ignored private storage."""
    safe_dir = _safe_capture_dir(capture_dir)
    safe_dir.mkdir(parents=True, exist_ok=True)
    ts = (timestamp or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    safe_camera_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in camera_id)[:80] or "camera"
    frame_path = safe_dir / f"{safe_camera_id}_{ts}.jpg"
    cmd = [
        ffmpeg_cmd,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "dshow",
        "-i",
        f"video={device_name}",
        "-frames:v",
        "1",
        str(frame_path),
    ]
    try:
        completed = runner(cmd, capture_output=True, text=True, timeout=20, check=False)
    except FileNotFoundError:
        return {
            "available": False,
            "captured": False,
            "frame_saved": False,
            "reason": "ffmpeg_not_found",
            "capture_dir": str(safe_dir),
            "privacy": "local_private_frame_storage",
        }
    except subprocess.TimeoutExpired:
        return {
            "available": False,
            "captured": False,
            "frame_saved": False,
            "reason": "ffmpeg_capture_timeout",
            "capture_dir": str(safe_dir),
            "privacy": "local_private_frame_storage",
        }
    if getattr(completed, "returncode", 1) != 0 or not frame_path.exists():
        return {
            "available": False,
            "captured": False,
            "frame_saved": False,
            "reason": "ffmpeg_capture_failed",
            "capture_dir": str(safe_dir),
            "privacy": "local_private_frame_storage",
        }
    manifest = write_capture_manifest(capture_dir=safe_dir, camera_id=camera_id, frame_path=frame_path)
    return {
        "available": True,
        "captured": True,
        "frame_saved": True,
        "frame_path": str(frame_path),
        "capture_dir": str(safe_dir),
        "backend": "ffmpeg_directshow",
        "device_name": device_name,
        "manifest": manifest,
        "privacy": "local_private_frame_storage",
    }


def send_heartbeat_event(
    config: CameraConfig,
    probe: dict[str, Any] | None = None,
    capture: dict[str, Any] | None = None,
    runtime_settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    settings = runtime_settings if isinstance(runtime_settings, dict) else {}
    return post_json(
        config.server_url,
        "/api/cameras/heartbeat",
        {
            "camera_id": config.camera_id,
            "status": "online" if (probe or {}).get("available", True) is not False else "offline",
            "metadata": {
                "source": "camera_sender_skeleton",
                "probe": probe or {"available": "not_probed"},
                "capture": public_capture_metadata(capture),
                "sender_settings": {
                    key: settings[key]
                    for key in ("fps", "width", "height", "confidence_threshold", "event_cooldown_seconds", "roi")
                    if key in settings and settings[key] is not None
                },
                "available": (probe or {}).get("available", True),
                "privacy": "metadata_only_api_local_private_capture_optional",
            },
        },
    )


def send_probe_report(
    config: CameraConfig,
    probe: dict[str, Any] | None = None,
    capture: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Publish camera connection/capture status without sending local paths."""
    return post_json(
        config.server_url,
        "/api/cameras/probe-report",
        {
            "camera_id": config.camera_id,
            "name": config.name,
            "location": config.location,
            "status": "online" if (probe or {}).get("available", True) is not False else "offline",
            "source": "camera_sender_probe_report",
            "probe": public_probe_metadata(probe),
            "capture": public_capture_metadata(capture),
        },
    )


def send_metadata_detection(config: CameraConfig, metadata: dict[str, Any]) -> dict[str, Any]:
    return post_json(
        config.server_url,
        "/api/detect-metadata",
        {
            "camera_id": config.camera_id,
            "metadata": metadata,
        },
    )


def upload_captured_frame(config: CameraConfig, capture: dict[str, Any]) -> dict[str, Any]:
    """Upload one captured frame to the server live-frame endpoint.

    The local private path is used only for reading bytes and is never included in
    the outgoing payload or stdout summary.
    """
    if not isinstance(capture, dict) or not capture.get("frame_saved"):
        return {"uploaded": False, "reason": "no_saved_frame"}
    frame_path_value = capture.get("frame_path")
    if not frame_path_value:
        return {"uploaded": False, "reason": "frame_path_missing"}
    frame_path = Path(str(frame_path_value))
    if not frame_path.exists() or not frame_path.is_file():
        return {"uploaded": False, "reason": "frame_file_missing"}
    manifest = capture.get("manifest") if isinstance(capture.get("manifest"), dict) else {}
    payload = {
        "camera_id": config.camera_id,
        "file_name": str(manifest.get("file_name") or frame_path.name),
        "captured_at": str(manifest.get("captured_at") or datetime.now(timezone.utc).isoformat()),
        "image_base64": base64.b64encode(frame_path.read_bytes()).decode("ascii"),
    }
    result = post_json(config.server_url, "/api/cctv/frame-upload", payload, timeout=10.0)
    result_uploaded = result.get("uploaded", True) if isinstance(result, dict) else True
    return {
        "uploaded": bool(result_uploaded),
        "file_name": payload["file_name"],
        "size_bytes": int(manifest.get("size_bytes") or frame_path.stat().st_size),
        "privacy": "server_upload_no_local_path_in_status",
    }


def public_probe_metadata(probe: dict[str, Any] | None) -> dict[str, Any]:
    """Return probe metadata safe to send to the API."""
    if not isinstance(probe, dict):
        return {"available": "not_probed", "privacy": "metadata_only_no_private_path"}
    safe: dict[str, Any] = {
        "available": probe.get("available"),
        "backend": str(probe.get("backend") or "") or None,
        "reason": str(probe.get("reason") or "") or None,
        "device_count": int(probe.get("device_count") or 0) if probe.get("device_count") is not None else None,
        "width": int(probe.get("width") or 0) if probe.get("width") is not None else None,
        "height": int(probe.get("height") or 0) if probe.get("height") is not None else None,
        "fps": float(probe.get("fps") or 0.0) if probe.get("fps") is not None else None,
        "frame_saved": bool(probe.get("frame_saved")) if "frame_saved" in probe else None,
        "privacy": "metadata_only_no_private_path",
    }
    return {key: value for key, value in safe.items() if value is not None}


def public_capture_metadata(capture: dict[str, Any] | None) -> dict[str, Any]:
    """Return capture metadata safe to send to the API.

    Local frame storage is allowed for development, but API events and dashboard
    polling should never need absolute local paths. The manifest already keeps a
    filename-only record for recent capture display.
    """
    if not isinstance(capture, dict):
        return {"captured": False, "frame_saved": False, "privacy": "metadata_only_no_private_capture_path"}
    manifest = capture.get("manifest") if isinstance(capture.get("manifest"), dict) else {}
    safe: dict[str, Any] = {
        "available": bool(capture.get("available")) if "available" in capture else None,
        "captured": bool(capture.get("captured")),
        "frame_saved": bool(capture.get("frame_saved")),
        "backend": str(capture.get("backend") or "") or None,
        "reason": str(capture.get("reason") or "") or None,
        "file_name": str(manifest.get("file_name") or "") or None,
        "size_bytes": int(manifest.get("size_bytes") or 0) if manifest.get("size_bytes") is not None else None,
        "captured_at": str(manifest.get("captured_at") or "") or None,
        "privacy": "metadata_only_no_private_capture_path",
    }
    return {key: value for key, value in safe.items() if value is not None}


def build_config(args: argparse.Namespace) -> CameraConfig:
    return CameraConfig(
        camera_id=args.camera_id or os.getenv("CAMERA_ID", DEFAULT_CAMERA_ID),
        name=args.name or os.getenv("CAMERA_NAME", DEFAULT_CAMERA_NAME),
        location=args.location or os.getenv("CAMERA_LOCATION", DEFAULT_CAMERA_LOCATION),
        server_url=args.server_url or os.getenv("ANALYSIS_SERVER_URL", "http://127.0.0.1:9620"),
        stream_url=args.stream_url or os.getenv("CAMERA_STREAM_URL") or None,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Register a local camera and send metadata-only heartbeat events.")
    parser.add_argument("--server-url", default=None)
    parser.add_argument("--camera-id", default=None)
    parser.add_argument("--name", default=None)
    parser.add_argument("--location", default=None)
    parser.add_argument("--stream-url", default=None)
    parser.add_argument("--device-index", type=int, default=int(os.getenv("CAMERA_DEVICE_INDEX", "0")))
    parser.add_argument("--probe-camera", action="store_true", help="Probe camera metadata with OpenCV; no frames are stored.")
    parser.add_argument("--windows-dshow", action="store_true", help="Use Windows ffmpeg DirectShow for probe/capture instead of OpenCV.")
    parser.add_argument("--windows-device-name", default=os.getenv("CAMERA_WINDOWS_DEVICE_NAME"))
    parser.add_argument("--ffmpeg-cmd", default=os.getenv("FFMPEG_CMD", "ffmpeg"))
    parser.add_argument("--list-windows-cameras", action="store_true", help="List Windows DirectShow video devices with ffmpeg.")
    parser.add_argument("--capture-frame", action="store_true", help="Capture one local development frame into ignored private storage.")
    parser.add_argument("--upload-frame", action="store_true", help="Upload the captured frame to /api/cctv/frame-upload for live display.")
    parser.add_argument("--capture-dir", default=os.getenv("CAMERA_CAPTURE_DIR", str(DEFAULT_CAPTURE_DIR)))
    parser.add_argument(
        "--dev-camera-check",
        action="store_true",
        help="One-shot local camera check: register, probe, capture one private frame, send probe report, and heartbeat.",
    )
    parser.add_argument("--register", action="store_true", help="Register/update camera metadata with the local API.")
    parser.add_argument("--heartbeat", action="store_true", help="Send one metadata-only heartbeat event after optional registration.")
    parser.add_argument("--probe-report", action="store_true", help="Send one privacy-safe probe/capture status report to the local API.")
    parser.add_argument("--detect-metadata", action="store_true", help="Send one CPU fallback metadata detection request; no frames are sent.")
    parser.add_argument("--sync-settings", action="store_true", help="Fetch privacy-safe camera settings from the local API before sending.")
    parser.add_argument("--motion-score", type=float, default=0.0)
    parser.add_argument("--obstruction-score", type=float, default=0.0)
    parser.add_argument("--loop", action="store_true", help="Keep sending heartbeat events every --interval seconds.")
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--dry-run", action="store_true")
    return parser


def selected_actions(args: argparse.Namespace) -> dict[str, bool]:
    """Return explicit sender actions; preserve old safe default of register-only."""
    dev_check = bool(args.dev_camera_check)
    any_action = bool(
        args.register
        or args.heartbeat
        or args.probe_report
        or args.detect_metadata
        or args.loop
        or args.capture_frame
        or args.upload_frame
        or args.list_windows_cameras
        or args.sync_settings
        or dev_check
    )
    return {
        "register": bool(args.register or dev_check or not any_action),
        "heartbeat": bool(args.heartbeat or args.loop or dev_check),
        "probe_report": bool(args.probe_report or dev_check),
        "detect_metadata": bool(args.detect_metadata),
        "loop": bool(args.loop),
        "probe_camera": bool(args.probe_camera or dev_check),
        "capture_frame": bool(args.capture_frame or args.upload_frame or dev_check),
        "upload_frame": bool(args.upload_frame),
        "windows_dshow": bool(args.windows_dshow),
        "list_windows_cameras": bool(args.list_windows_cameras),
        "sync_settings": bool(args.sync_settings or dev_check),
        "dev_camera_check": dev_check,
    }


def metadata_payload(args: argparse.Namespace, probe: dict[str, Any], runtime_settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = runtime_settings if isinstance(runtime_settings, dict) else {}
    return {
        "motion_score": args.motion_score,
        "obstruction_score": args.obstruction_score,
        "camera_available": (probe or {}).get("available") is not False,
        "sender_settings": {
            key: settings[key]
            for key in ("fps", "width", "height", "confidence_threshold", "event_cooldown_seconds", "roi")
            if key in settings and settings[key] is not None
        },
        "source": "camera_sender_cli_metadata_only",
        "privacy": "metadata_only_no_frame_storage",
    }


def run(args: argparse.Namespace) -> int:
    config = build_config(args)
    actions = selected_actions(args)
    probe = {"available": "not_probed"}
    runtime_settings: dict[str, Any] = {}
    if actions["list_windows_cameras"]:
        probe = list_windows_directshow_devices(ffmpeg_cmd=args.ffmpeg_cmd)
    elif actions["probe_camera"] and actions["windows_dshow"]:
        probe = probe_windows_directshow_camera(device_name=args.windows_device_name, ffmpeg_cmd=args.ffmpeg_cmd)
    elif actions["probe_camera"]:
        probe = probe_camera(args.device_index)
    try:
        capture_dir = _safe_capture_dir(args.capture_dir)
    except ValueError as exc:
        print(f"camera_sender_error: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        print(
            json.dumps(
                {
                    "config": asdict(config),
                    "probe": probe,
                    "actions": actions,
                    "capture_dir": str(capture_dir),
                    "windows_device_name": args.windows_device_name,
                    "metadata": metadata_payload(args, probe, runtime_settings) if actions["detect_metadata"] else None,
                    "dry_run": True,
                    "privacy": "metadata_only_api_local_private_capture_optional",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    try:
        capture = None
        if actions["sync_settings"]:
            runtime_settings, sync_report = sync_sender_settings(config)
            print(json.dumps({"synced_settings": sync_report}, ensure_ascii=False), flush=True)
            if args.loop:
                args.interval = float(runtime_settings.get("heartbeat_interval_seconds", args.interval))
        if actions["list_windows_cameras"]:
            print(json.dumps({"windows_directshow": probe}, ensure_ascii=False), flush=True)
        if actions["capture_frame"]:
            if actions["windows_dshow"]:
                device_name = args.windows_device_name or probe.get("device_name")
                if not device_name:
                    windows_probe = probe_windows_directshow_camera(ffmpeg_cmd=args.ffmpeg_cmd)
                    device_name = windows_probe.get("device_name")
                    if probe.get("available") == "not_probed":
                        probe = windows_probe
                if not device_name:
                    capture = {
                        "available": False,
                        "captured": False,
                        "frame_saved": False,
                        "reason": "windows_directshow_device_required",
                        "privacy": "local_private_frame_storage",
                    }
                else:
                    capture = capture_windows_directshow_frame(
                        device_name=str(device_name),
                        camera_id=config.camera_id,
                        capture_dir=capture_dir,
                        ffmpeg_cmd=args.ffmpeg_cmd,
                    )
            else:
                capture = capture_camera_frame(device_index=args.device_index, camera_id=config.camera_id, capture_dir=capture_dir)
            print(json.dumps({"capture": public_capture_metadata(capture)}, ensure_ascii=False), flush=True)
        if actions["upload_frame"]:
            upload = upload_captured_frame(config, capture or {})
            print(json.dumps({"frame_upload": upload}, ensure_ascii=False), flush=True)
        if actions["register"]:
            registered = register_camera(config)
            print(json.dumps({"registered": registered, "probe": probe}, ensure_ascii=False), flush=True)
        if actions["heartbeat"]:
            while True:
                result = send_heartbeat_event(config, probe, capture, runtime_settings)
                print(json.dumps({"heartbeat": result}, ensure_ascii=False), flush=True)
                if not actions["loop"]:
                    break
                time.sleep(args.interval)
        if actions["probe_report"]:
            result = send_probe_report(config, probe, capture)
            print(json.dumps({"probe_report": result}, ensure_ascii=False), flush=True)
        if actions["detect_metadata"]:
            result = send_metadata_detection(config, metadata_payload(args, probe, runtime_settings))
            print(json.dumps({"metadata_detection": result}, ensure_ascii=False), flush=True)
    except error.URLError as exc:
        print(f"camera_sender_error: {exc}", file=sys.stderr)
        return 2
    return 0


def main() -> int:
    return run(build_parser().parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
