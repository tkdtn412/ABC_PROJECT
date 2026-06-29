#!/usr/bin/env python3
"""Laptop/notebook camera sender for ABC Road CCTV 0.3.

Usage examples:
  python scripts/camera_sender.py --server https://...trycloudflare.com --source 0
  python scripts/camera_sender.py --server http://127.0.0.1:8000 --synthetic --frames 3

The sender posts frame metadata to /api/camera/frame. It does not upload raw images,
so it is safe for bandwidth/privacy while the gate contract is being validated.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from datetime import datetime, timezone
from typing import Any
from urllib.request import Request, urlopen


def post_json(url: str, payload: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def synthetic_frame_metrics(frame_id: int, fps: float) -> dict[str, Any]:
    return {
        "frame_id": f"synthetic-{frame_id:06d}",
        "width": 1920,
        "height": 1080,
        "fps": fps,
        "latency_ms": 1.0,
        "duplicate_count": 0,
        "captured_at": datetime.now(timezone.utc).isoformat(),
    }


def run_synthetic(args: argparse.Namespace) -> None:
    endpoint = args.server.rstrip("/") + "/api/camera/frame"
    frame_interval = 1.0 / max(args.fps, 1.0)
    sent = 0
    while args.frames <= 0 or sent < args.frames:
        sent += 1
        payload = {"camera_id": args.camera_id, "source": "synthetic-notebook-sender", **synthetic_frame_metrics(sent, args.fps)}
        started = time.time()
        result = post_json(endpoint, payload)
        elapsed_ms = round((time.time() - started) * 1000, 1)
        print(f"sent={payload['frame_id']} gate={result['gate']['status']} post_ms={elapsed_ms}", flush=True)
        time.sleep(frame_interval)


def run_camera(args: argparse.Namespace) -> None:
    try:
        import cv2  # type: ignore
    except ImportError as exc:  # pragma: no cover - depends on laptop env
        raise SystemExit("opencv-python이 필요합니다. 노트북에서 `pip install opencv-python` 후 다시 실행하세요.") from exc

    source: int | str
    source = int(args.source) if str(args.source).isdigit() else args.source
    cap = cv2.VideoCapture(source)
    if not cap.isOpened():
        raise SystemExit(f"카메라 소스를 열 수 없습니다: {args.source}")

    endpoint = args.server.rstrip("/") + "/api/camera/frame"
    frame_count = 0
    duplicate_count = 0
    last_hash = None
    window_started = time.time()
    fps = 0.0
    try:
        while args.frames <= 0 or frame_count < args.frames:
            captured_at = datetime.now(timezone.utc)
            ok, frame = cap.read()
            if not ok or frame is None:
                raise SystemExit("프레임 읽기 실패: 카메라/권한/RTSP 상태를 확인하세요.")
            frame_count += 1
            height, width = frame.shape[:2]
            digest = hashlib.sha1(frame[::32, ::32].tobytes()).hexdigest()
            if digest == last_hash:
                duplicate_count += 1
            else:
                duplicate_count = 0
            last_hash = digest
            elapsed = time.time() - window_started
            if elapsed >= 1.0:
                fps = frame_count / elapsed
            payload = {
                "camera_id": args.camera_id,
                "frame_id": f"{args.camera_id}-{frame_count:06d}",
                "width": width,
                "height": height,
                "fps": round(fps or cap.get(cv2.CAP_PROP_FPS) or 0.0, 2),
                "latency_ms": round((datetime.now(timezone.utc) - captured_at).total_seconds() * 1000, 1),
                "duplicate_count": duplicate_count,
                "source": str(args.source),
                "captured_at": captured_at.isoformat(),
            }
            result = post_json(endpoint, payload)
            print(
                f"sent={payload['frame_id']} {width}x{height} fps={payload['fps']} "
                f"latency={payload['latency_ms']}ms duplicate={duplicate_count} gate={result['gate']['status']}",
                flush=True,
            )
            if args.sleep > 0:
                time.sleep(args.sleep)
    finally:
        cap.release()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ABC Road CCTV notebook camera sender")
    parser.add_argument("--server", required=True, help="CPU API base URL, e.g. https://...trycloudflare.com")
    parser.add_argument("--source", default="0", help="OpenCV source: 0, /dev/video0, or RTSP URL")
    parser.add_argument("--camera-id", default="CAM-001")
    parser.add_argument("--frames", type=int, default=0, help="0 means run until stopped")
    parser.add_argument("--sleep", type=float, default=0.0, help="optional delay between camera frames")
    parser.add_argument("--synthetic", action="store_true", help="send synthetic passing metrics without opening camera")
    parser.add_argument("--fps", type=float, default=30.0, help="synthetic FPS value")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.synthetic:
        run_synthetic(args)
    else:
        run_camera(args)


if __name__ == "__main__":
    main()
