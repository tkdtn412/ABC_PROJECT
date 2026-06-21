#!/usr/bin/env python3
"""Local-only simultaneous frame-count check for multiple WSL cameras.

The script opens all requested OpenCV camera indexes at the same time and counts
frames from each camera without saving, printing, or serving camera pixels.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

_AUTO_CV2 = object()


class CaptureLike(Protocol):
    def isOpened(self) -> bool: ...
    def read(self) -> tuple[bool, Any]: ...
    def get(self, prop_id: int) -> float: ...
    def release(self) -> None: ...


@dataclass(frozen=True)
class MultiFrameCheckOptions:
    camera_indexes: tuple[int, ...] = (0, 2)
    min_frames: int = 20
    target_frames: int = 30
    timeout_seconds: float = 8.0


@contextmanager
def _suppress_native_stderr() -> Any:
    saved_fd = os.dup(2)
    try:
        with open(os.devnull, "wb") as devnull:
            os.dup2(devnull.fileno(), 2)
            yield
    finally:
        os.dup2(saved_fd, 2)
        os.close(saved_fd)


def _safe_int(value: Any) -> int:
    try:
        numeric = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return numeric if numeric > 0 else 0


def _base_payload(options: MultiFrameCheckOptions) -> dict[str, Any]:
    return {
        "schema_version": "multi-live-camera-frame-check.v1",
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
            "camera_count_requested": len(options.camera_indexes),
            "camera_indexes": list(options.camera_indexes),
            "min_frames": options.min_frames,
            "target_frames": options.target_frames,
            "timeout_seconds": options.timeout_seconds,
            "all_opened": False,
            "all_minimum_met": False,
            "all_target_met": False,
        },
        "cameras": [],
        "status": "missing_opencv",
        "safe_next_action": "Install local OpenCV in the WSL virtual environment before multi-camera live testing.",
    }


def build_multi_frame_check_payload(
    options: MultiFrameCheckOptions,
    cv2_module: Any = _AUTO_CV2,
) -> dict[str, Any]:
    min_frames = max(1, int(options.min_frames))
    target_frames = max(min_frames, int(options.target_frames))
    timeout_seconds = max(1.0, float(options.timeout_seconds))
    indexes = tuple(dict.fromkeys(int(index) for index in options.camera_indexes))
    options = MultiFrameCheckOptions(indexes, min_frames, target_frames, timeout_seconds)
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
    prop_width = getattr(cv2_module, "CAP_PROP_FRAME_WIDTH", 3)
    prop_height = getattr(cv2_module, "CAP_PROP_FRAME_HEIGHT", 4)
    prop_fps = getattr(cv2_module, "CAP_PROP_FPS", 5)

    captures: dict[int, CaptureLike] = {}
    states: dict[int, dict[str, Any]] = {}
    try:
        with _suppress_native_stderr():
            for index in indexes:
                capture = cv2_module.VideoCapture(index)
                opened = bool(capture.isOpened())
                states[index] = {
                    "camera_index": index,
                    "camera_opened": opened,
                    "frames_read": 0,
                    "width": _safe_int(capture.get(prop_width)) if opened else 0,
                    "height": _safe_int(capture.get(prop_height)) if opened else 0,
                    "fps": _safe_int(capture.get(prop_fps)) if opened else 0,
                    "minimum_met": False,
                    "target_met": False,
                }
                captures[index] = capture

            if not captures or not all(state["camera_opened"] for state in states.values()):
                payload["cameras"] = list(states.values())
                payload["status"] = "camera_unavailable"
                payload["safe_next_action"] = "At least one requested camera index did not open; verify usbipd attach state and real /dev/video* indexes."
                return payload

            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline:
                if all(state["frames_read"] >= target_frames for state in states.values()):
                    break
                for index, capture in captures.items():
                    if states[index]["frames_read"] >= target_frames:
                        continue
                    ok, _frame = capture.read()
                    if ok:
                        states[index]["frames_read"] += 1

        for state in states.values():
            state["minimum_met"] = state["frames_read"] >= min_frames
            state["target_met"] = state["frames_read"] >= target_frames
        payload["cameras"] = list(states.values())
        payload["checks"]["all_opened"] = all(state["camera_opened"] for state in states.values())
        payload["checks"]["all_minimum_met"] = all(state["minimum_met"] for state in states.values())
        payload["checks"]["all_target_met"] = all(state["target_met"] for state in states.values())
        if payload["checks"]["all_target_met"]:
            payload["status"] = "multi_camera_target_met"
            payload["safe_next_action"] = "Two-camera WSL live work can start; all requested cameras met the target frame count."
        elif payload["checks"]["all_minimum_met"]:
            payload["status"] = "multi_camera_minimum_met_target_missed"
            payload["safe_next_action"] = "Two-camera live work may start cautiously; at least one camera missed the target frame count."
        else:
            payload["status"] = "multi_camera_minimum_not_met"
            payload["safe_next_action"] = "Do not start two-camera live work; at least one camera missed the minimum frame count."
        return payload
    finally:
        for capture in captures.values():
            capture.release()


def main() -> int:
    parser = argparse.ArgumentParser(description="Check simultaneous WSL camera frame counts without saving frames")
    parser.add_argument("--camera-indexes", default="0,2", help="Comma-separated OpenCV camera indexes, e.g. 0,2")
    parser.add_argument("--min-frames", type=int, default=20, help="Minimum frames required per camera")
    parser.add_argument("--target-frames", type=int, default=30, help="Target frames to read per camera")
    parser.add_argument("--timeout-seconds", type=float, default=8.0, help="Maximum time for all cameras to reach target")
    args = parser.parse_args()
    indexes = tuple(int(part.strip()) for part in args.camera_indexes.split(",") if part.strip())
    payload = build_multi_frame_check_payload(
        MultiFrameCheckOptions(indexes, args.min_frames, args.target_frames, args.timeout_seconds)
    )
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0 if payload["status"] in {"multi_camera_target_met", "multi_camera_minimum_met_target_missed"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
