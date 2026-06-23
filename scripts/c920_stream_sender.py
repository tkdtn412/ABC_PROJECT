#!/usr/bin/env python3
"""Dedicated C920 1920x1080@30 raw MJPEG sender for ABC ROAD CCTV.

This is the optimized laptop-side sender. It keeps one HTTP connection open to the
server and streams JPEG frames directly from Windows DirectShow/ffmpeg, avoiding
per-frame JSON/base64 POST overhead.
"""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote


def build_ffmpeg_cmd(args: argparse.Namespace) -> list[str]:
    cmd = [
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
    ]
    if args.copy_camera_mjpeg:
        cmd += ["-c:v", "copy"]
    else:
        cmd += ["-q:v", str(args.jpeg_quality), "-vcodec", "mjpeg"]
    cmd += ["-f", "image2pipe", "-"]
    return cmd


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


def open_stream_socket(args: argparse.Namespace) -> socket.socket:
    query = (
        f"camera_id={quote(args.camera_id)}&name={quote(args.name)}&location={quote(args.location)}"
        f"&width={args.width}&height={args.height}&fps={args.fps}"
    )
    path = f"/api/cctv/mjpeg-upload?{query}"
    sock = socket.create_connection((args.server_host, args.server_port), timeout=10)
    sock.settimeout(10)
    request_headers = (
        f"POST {path} HTTP/1.0\r\n"
        f"Host: {args.server_host}:{args.server_port}\r\n"
        "Content-Type: application/octet-stream\r\n"
        "Connection: close\r\n"
        "X-ABC-CCTV-Mode: raw-mjpeg-stream\r\n"
        "\r\n"
    )
    sock.sendall(request_headers.encode("ascii", "replace"))
    sock.settimeout(None)
    return sock


def write_status(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def run_once(args: argparse.Namespace) -> int:
    cmd = build_ffmpeg_cmd(args)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert proc.stdout is not None
    sock = open_stream_socket(args)
    started = time.time()
    sent = 0
    bytes_sent = 0
    last_frame_bytes = 0
    status_path = Path(args.status_file)
    print(
        f"c920 raw stream sender started pid={proc.pid} target={args.width}x{args.height}@{args.fps} "
        f"server={args.server_host}:{args.server_port} copy_camera_mjpeg={args.copy_camera_mjpeg}",
        flush=True,
    )
    try:
        for frame in iter_jpeg_frames(proc.stdout):
            sent += 1
            last_frame_bytes = len(frame)
            sock.sendall(frame)
            bytes_sent += len(frame)
            elapsed = max(0.001, time.time() - started)
            status = {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "state": "running",
                "mode": "raw_mjpeg_stream",
                "target": {"width": args.width, "height": args.height, "fps": args.fps},
                "sent_frames": sent,
                "sent_bytes": bytes_sent,
                "effective_send_fps": round(sent / elapsed, 2),
                "effective_mbps": round((bytes_sent * 8 / elapsed) / 1_000_000, 2),
                "last_frame_bytes": last_frame_bytes,
                "server_host": args.server_host,
                "server_port": args.server_port,
                "camera_id": args.camera_id,
                "copy_camera_mjpeg": args.copy_camera_mjpeg,
            }
            if sent == 1 or sent % max(1, args.status_every) == 0:
                write_status(status_path, status)
                print(json.dumps(status, ensure_ascii=False), flush=True)
            if args.max_frames and sent >= args.max_frames:
                break
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server-host", default="32.192.196.129")
    ap.add_argument("--server-port", type=int, default=9620)
    ap.add_argument("--camera-id", default="c920-laptop-usb")
    ap.add_argument("--name", default="Logitech C920 노트북 USB 카메라")
    ap.add_argument("--location", default="현재 노트북 USB")
    ap.add_argument("--windows-device-name", default="HD Pro Webcam C920")
    ap.add_argument("--ffmpeg-cmd", default="ffmpeg.exe")
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--jpeg-quality", type=int, default=10)
    ap.add_argument("--copy-camera-mjpeg", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--max-frames", type=int, default=0)
    ap.add_argument("--status-every", type=int, default=30)
    ap.add_argument("--status-file", default="runtime/c920_stream_sender_status.json")
    args = ap.parse_args()
    return run_once(args)


if __name__ == "__main__":
    raise SystemExit(main())
