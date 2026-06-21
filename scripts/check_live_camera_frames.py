#!/usr/bin/env python3
"""Local-only C920 frame-count startup check.

This script verifies that WSL/OpenCV can read enough frames from the camera for
live work to start. It is aggregate-only: it does not save, print, or publish
camera pixels, device paths, filenames, or capture commands.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.check_live_camera_readiness import ReadinessOptions, build_readiness_payload

_AUTO_CV2 = object()


@dataclass(frozen=True)
class FrameCheckOptions:
    camera_index: int = 0
    min_frames: int = 20
    target_frames: int = 30


def _normalized_options(options: FrameCheckOptions) -> FrameCheckOptions:
    min_frames = max(1, int(options.min_frames))
    target_frames = max(min_frames, int(options.target_frames))
    return FrameCheckOptions(
        camera_index=int(options.camera_index),
        min_frames=min_frames,
        target_frames=target_frames,
    )


def build_frame_check_payload(options: FrameCheckOptions, cv2_module: Any = _AUTO_CV2) -> dict[str, Any]:
    """Return aggregate frame-count check JSON.

    Status values:
    - frame_target_met: frames_read >= target_frames
    - frame_minimum_met_target_missed: min_frames <= frames_read < target_frames
    - frame_minimum_not_met: camera opened/read but frames_read < min_frames
    - readiness status passthrough: missing_opencv/camera_unavailable/etc.
    """
    options = _normalized_options(options)
    readiness_cv2 = cv2_module if cv2_module is not _AUTO_CV2 else object()
    if cv2_module is _AUTO_CV2:
        readiness = build_readiness_payload(
            ReadinessOptions(
                camera_index=options.camera_index,
                probe_camera=True,
                frames_to_probe=options.target_frames,
            )
        )
    else:
        readiness = build_readiness_payload(
            ReadinessOptions(
                camera_index=options.camera_index,
                probe_camera=True,
                frames_to_probe=options.target_frames,
            ),
            cv2_module=readiness_cv2,
        )

    payload = dict(readiness)
    payload["schema_version"] = "live-camera-frame-check.v1"
    payload["checks"] = dict(readiness.get("checks", {}))
    frames_read = int(payload["checks"].get("frames_read", 0) or 0)
    payload["checks"]["min_frames"] = options.min_frames
    payload["checks"]["target_frames"] = options.target_frames
    payload["checks"]["minimum_met"] = frames_read >= options.min_frames
    payload["checks"]["target_met"] = frames_read >= options.target_frames

    if readiness.get("status") == "ready_local_only":
        if payload["checks"]["target_met"]:
            payload["status"] = "frame_target_met"
            payload["safe_next_action"] = "Start live-c920-wsl work; target frame count was met without publishing pixels."
        elif payload["checks"]["minimum_met"]:
            payload["status"] = "frame_minimum_met_target_missed"
            payload["safe_next_action"] = "Live work may start cautiously; target frame count was missed, so monitor FPS and frame drops."
        else:
            payload["status"] = "frame_minimum_not_met"
            payload["safe_next_action"] = "Do not start live work; WSL camera did not read the minimum required frames."
    else:
        payload["safe_next_action"] = readiness.get("safe_next_action", "Resolve camera readiness before live work.")

    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Check WSL camera startup frame count without saving frames")
    parser.add_argument("--camera-index", type=int, default=0, help="OpenCV camera index to probe")
    parser.add_argument("--min-frames", type=int, default=20, help="Minimum frames required to pass startup")
    parser.add_argument("--target-frames", type=int, default=30, help="Target frames to attempt/read")
    args = parser.parse_args()

    payload = build_frame_check_payload(
        FrameCheckOptions(
            camera_index=args.camera_index,
            min_frames=args.min_frames,
            target_frames=args.target_frames,
        )
    )
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0 if payload["status"] in {"frame_target_met", "frame_minimum_met_target_missed"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
