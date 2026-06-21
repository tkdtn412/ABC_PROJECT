#!/usr/bin/env python3
"""Check multiple V4L2 cameras with ffmpeg frame-count probes.

This is for WSL USB/IP cameras that may not behave reliably through OpenCV.
It reads aggregate frame counts only and never stores camera frames.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FRAME_RE = re.compile(r"frame=\s*(\d+)")


@dataclass(frozen=True)
class CameraProbe:
    device: str
    size: str
    fps: int
    pixel_format: str = "mjpeg"


def _parse_probe(spec: str) -> CameraProbe:
    # /dev/video2:160x120:15:mjpeg
    parts = spec.split(":")
    if len(parts) not in {3, 4}:
        raise ValueError(f"invalid camera spec: {spec}")
    return CameraProbe(
        device=parts[0],
        size=parts[1],
        fps=int(parts[2]),
        pixel_format=parts[3] if len(parts) == 4 else "mjpeg",
    )


def _latest_frame_count(text: str) -> int:
    matches = FRAME_RE.findall(text)
    return max((int(match) for match in matches), default=0)


def build_payload(probes: list[CameraProbe], min_frames: int, target_frames: int, timeout_seconds: float) -> dict[str, Any]:
    start = time.monotonic()
    processes: list[tuple[CameraProbe, subprocess.Popen[str]]] = []
    for probe in probes:
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "info",
            "-f",
            "v4l2",
            "-input_format",
            probe.pixel_format,
            "-video_size",
            probe.size,
            "-framerate",
            str(probe.fps),
            "-i",
            probe.device,
            "-frames:v",
            str(target_frames),
            "-an",
            "-f",
            "null",
            "-",
        ]
        processes.append((probe, subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)))

    cameras: list[dict[str, Any]] = []
    deadline = start + timeout_seconds
    for probe, process in processes:
        remaining = max(0.1, deadline - time.monotonic())
        timed_out = False
        try:
            _stdout, stderr = process.communicate(timeout=remaining)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            _stdout, stderr = process.communicate()
        frames = _latest_frame_count(stderr or "")
        cameras.append({
            "device_redacted": True,
            "device_label": f"camera_{len(cameras)}",
            "size": probe.size,
            "fps": probe.fps,
            "pixel_format": probe.pixel_format,
            "frames_read": frames,
            "minimum_met": frames >= min_frames,
            "target_met": frames >= target_frames,
            "returncode": process.returncode,
            "timed_out": timed_out,
        })

    all_min = all(camera["minimum_met"] for camera in cameras)
    all_target = all(camera["target_met"] for camera in cameras)
    status = "multi_ffmpeg_target_met" if all_target else "multi_ffmpeg_minimum_met_target_missed" if all_min else "multi_ffmpeg_minimum_not_met"
    return {
        "schema_version": "multi-ffmpeg-camera-frame-check.v1",
        "status": status,
        "checks": {
            "camera_count_requested": len(probes),
            "min_frames": min_frames,
            "target_frames": target_frames,
            "timeout_seconds": timeout_seconds,
            "elapsed_seconds": round(time.monotonic() - start, 2),
            "all_minimum_met": all_min,
            "all_target_met": all_target,
        },
        "cameras": cameras,
        "privacy": {
            "mode": "local_aggregate_only",
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "publishes_frame_files": False,
            "publishable": False,
        },
        "safe_next_action": "Two-camera ffmpeg probe met the minimum frame target." if all_min else "Do not start two-camera live work yet; at least one camera missed the minimum frame count.",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--camera", action="append", required=True, help="device:size:fps[:format], e.g. /dev/video2:160x120:15:mjpeg")
    parser.add_argument("--min-frames", type=int, default=20)
    parser.add_argument("--target-frames", type=int, default=20)
    parser.add_argument("--timeout-seconds", type=float, default=40.0)
    args = parser.parse_args()
    probes = [_parse_probe(spec) for spec in args.camera]
    payload = build_payload(probes, args.min_frames, max(args.min_frames, args.target_frames), args.timeout_seconds)
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0 if payload["checks"]["all_minimum_met"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
