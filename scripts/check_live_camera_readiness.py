#!/usr/bin/env python3
"""Local-only OpenCV/CCTV readiness check for ABC_PROJECT.

This script is intentionally aggregate-only: it never writes, prints, or serves
camera frames, filenames, device paths, local paths, or capture commands. Use it
before starting the mock API with ENABLE_LIVE_CAMERA=1.
"""
from __future__ import annotations

import argparse
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol


_AUTO_CV2 = object()


@dataclass(frozen=True)
class ReadinessOptions:
    camera_index: int = 0
    probe_camera: bool = False
    frames_to_probe: int = 3


class CaptureLike(Protocol):
    def isOpened(self) -> bool: ...
    def read(self) -> tuple[bool, Any]: ...
    def get(self, prop_id: int) -> float: ...
    def release(self) -> None: ...


def _base_payload(options: ReadinessOptions) -> dict[str, Any]:
    return {
        "schema_version": "live-camera-readiness.v1",
        "privacy": {
            "mode": "local_aggregate_only",
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_private_filenames": False,
            "contains_private_media_urls": False,
            "contains_commands": False,
            "publishes_frame_files": False,
            "publishable": False,
        },
        "checks": {
            "opencv_available": False,
            "camera_probe_requested": options.probe_camera,
            "camera_opened": False,
            "frames_read": 0,
            "width": 0,
            "height": 0,
            "fps": 0,
        },
        "status": "missing_opencv",
        "safe_next_action": "Install local OpenCV in a virtual environment before enabling live camera streaming.",
    }


def _safe_int(value: Any) -> int:
    try:
        numeric = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return numeric if numeric > 0 else 0


@contextmanager
def _suppress_native_stderr() -> Any:
    """Silence native camera backend warnings that may include device paths."""
    saved_fd = os.dup(2)
    try:
        with open(os.devnull, "wb") as devnull:
            os.dup2(devnull.fileno(), 2)
            yield
    finally:
        os.dup2(saved_fd, 2)
        os.close(saved_fd)


def build_readiness_payload(options: ReadinessOptions, cv2_module: Any = _AUTO_CV2) -> dict[str, Any]:
    """Build aggregate-only readiness JSON, optionally using an injected cv2 module for tests."""
    payload = _base_payload(options)
    if cv2_module is _AUTO_CV2:
        try:
            import cv2 as cv2_module  # type: ignore[import-not-found,no-redef]
        except ImportError:
            return payload
    elif cv2_module is None:
        return payload

    payload["checks"]["opencv_available"] = True
    payload["checks"]["opencv_version"] = str(getattr(cv2_module, "__version__", "unknown"))
    if not options.probe_camera:
        payload["status"] = "opencv_ready_probe_not_requested"
        payload["safe_next_action"] = "Run again with --probe-camera locally to verify camera access without saving frames."
        return payload

    capture: CaptureLike | None = None
    try:
        with _suppress_native_stderr():
            capture = cv2_module.VideoCapture(options.camera_index)
            if not capture.isOpened():
                payload["status"] = "camera_unavailable"
                payload["safe_next_action"] = "Keep live stream disabled; verify WSL /dev/video* devices, usbipd attach state, video group/udev permissions, and try another camera index such as 0 or 2."
                return payload
            payload["checks"]["camera_opened"] = True
            prop_width = getattr(cv2_module, "CAP_PROP_FRAME_WIDTH", 3)
            prop_height = getattr(cv2_module, "CAP_PROP_FRAME_HEIGHT", 4)
            prop_fps = getattr(cv2_module, "CAP_PROP_FPS", 5)
            payload["checks"]["width"] = _safe_int(capture.get(prop_width))
            payload["checks"]["height"] = _safe_int(capture.get(prop_height))
            payload["checks"]["fps"] = _safe_int(capture.get(prop_fps))
            frames_read = 0
            for _ in range(max(1, options.frames_to_probe)):
                ok, _frame = capture.read()
                if ok:
                    frames_read += 1
        payload["checks"]["frames_read"] = frames_read
        if frames_read > 0:
            payload["status"] = "ready_local_only"
            payload["safe_next_action"] = "Live camera can be tested on loopback only; do not expose real frames through a public tunnel."
        else:
            payload["status"] = "camera_opened_no_frames"
            payload["safe_next_action"] = "Keep live stream disabled until local camera frame reads succeed."
        return payload
    finally:
        if capture is not None:
            capture.release()


def main() -> int:
    parser = argparse.ArgumentParser(description="Check local OpenCV/CCTV readiness without publishing frames")
    parser.add_argument("--camera-index", type=int, default=0, help="OpenCV camera index to probe locally")
    parser.add_argument("--probe-camera", action="store_true", help="Open the local camera and count a few frames without saving them")
    parser.add_argument("--frames", type=int, default=3, help="Number of frames to count when --probe-camera is set")
    args = parser.parse_args()
    payload = build_readiness_payload(ReadinessOptions(camera_index=args.camera_index, probe_camera=args.probe_camera, frames_to_probe=args.frames))
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0 if payload["status"] in {"opencv_ready_probe_not_requested", "ready_local_only"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
