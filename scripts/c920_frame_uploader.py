#!/usr/bin/env python3
"""Upload Windows DirectShow C920 frames to the ABC server for dashboard MJPEG output."""
from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from urllib import request, error


def iter_jpeg_frames(stream):
    buf = bytearray()
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            start = buf.find(b"\xff\xd8")
            if start < 0:
                if len(buf) > 1024 * 1024:
                    del buf[:-2]
                break
            end = buf.find(b"\xff\xd9", start + 2)
            if end < 0:
                if start > 0:
                    del buf[:start]
                break
            frame = bytes(buf[start : end + 2])
            del buf[: end + 2]
            yield frame


def post_frame(server_url: str, camera_id: str, name: str, location: str, frame: bytes, index: int, started_at: float, timeout: float = 5.0):
    elapsed = max(0.001, time.time() - started_at)
    payload = {
        "camera_id": camera_id,
        "name": name,
        "location": location,
        "file_name": f"{camera_id}_live.jpg",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "image_base64": base64.b64encode(frame).decode("ascii"),
        "source": "c920_frame_uploader_1080p30",
        "frame_count": index,
        "fps": round(index / elapsed, 2),
    }
    body = json.dumps(payload).encode("utf-8")
    req = request.Request(
        server_url.rstrip("/") + "/api/cctv/frame-upload",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    with request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def build_ffmpeg_cmd(args):
    return [
        args.ffmpeg_cmd,
        "-hide_banner",
        "-loglevel",
        "warning",
        "-f",
        "dshow",
        "-vcodec",
        "mjpeg",
        "-video_size",
        f"{args.width}x{args.height}",
        "-framerate",
        str(args.fps),
        "-i",
        f"video={args.windows_device_name}",
        "-an",
        "-q:v",
        str(args.jpeg_quality),
        "-vcodec",
        "mjpeg",
        "-f",
        "image2pipe",
        "-",
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server-url", default="http://32.192.196.129:9620")
    ap.add_argument("--camera-id", default="c920-laptop-usb")
    ap.add_argument("--name", default="Logitech C920 노트북 USB 카메라")
    ap.add_argument("--location", default="현재 노트북 USB")
    ap.add_argument("--windows-device-name", default="HD Pro Webcam C920")
    ap.add_argument("--ffmpeg-cmd", default="ffmpeg.exe")
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--jpeg-quality", type=int, default=31)
    ap.add_argument("--max-frames", type=int, default=0)
    ap.add_argument("--status-file", default="runtime/c920_frame_uploader_status.json")
    ap.add_argument("--log-every", type=int, default=30)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--max-inflight", type=int, default=1)
    args = ap.parse_args()

    status_path = Path(args.status_file)
    status_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = build_ffmpeg_cmd(args)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert proc.stdout is not None
    started = time.time()
    captured = 0
    uploaded = 0
    errors = 0
    dropped = 0
    last_error = None
    last_frame_bytes = 0
    inflight = set()
    print(
        f"c920 frame uploader started pid={proc.pid} target={args.width}x{args.height}@{args.fps} "
        f"server={args.server_url} workers={args.workers} max_inflight={args.max_inflight}",
        flush=True,
    )

    def finish_done(done):
        nonlocal uploaded, errors, last_error
        last_uploaded = False
        for fut in done:
            try:
                result = fut.result()
                if result and result.get("uploaded"):
                    uploaded += 1
                    last_error = None
                    last_uploaded = True
                else:
                    errors += 1
                    last_error = "server_response_not_uploaded"
            except Exception as exc:
                errors += 1
                last_error = f"{type(exc).__name__}: {exc}"
        return last_uploaded

    def write_status(last_uploaded: bool):
        elapsed = max(0.001, time.time() - started)
        status = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "state": "running",
            "target": {"width": args.width, "height": args.height, "fps": args.fps},
            "captured_frames": captured,
            "uploaded_frames": uploaded,
            "upload_errors": errors,
            "dropped_frames": dropped,
            "effective_capture_fps": round(captured / elapsed, 2),
            "effective_upload_fps": round(uploaded / elapsed, 2),
            "inflight": len(inflight),
            "last_frame_bytes": last_frame_bytes,
            "last_error": last_error,
            "last_server_uploaded": last_uploaded,
            "server_url": args.server_url,
            "camera_id": args.camera_id,
        }
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if captured % max(1, args.log_every) == 0:
            print(json.dumps(status, ensure_ascii=False), flush=True)

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        try:
            for frame in iter_jpeg_frames(proc.stdout):
                captured += 1
                last_frame_bytes = len(frame)
                if len(inflight) >= max(1, args.max_inflight):
                    done, inflight = wait(inflight, timeout=0, return_when=FIRST_COMPLETED)
                    finish_done(done)
                if len(inflight) >= max(1, args.max_inflight):
                    dropped += 1
                    write_status(False)
                    continue
                fut = pool.submit(post_frame, args.server_url, args.camera_id, args.name, args.location, frame, captured, started)
                inflight.add(fut)
                done, inflight = wait(inflight, timeout=0, return_when=FIRST_COMPLETED)
                last_uploaded = finish_done(done)
                write_status(last_uploaded)
                if args.max_frames and captured >= args.max_frames:
                    break
            done, _ = wait(inflight, timeout=10)
            finish_done(done)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
    return 0 if errors == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
