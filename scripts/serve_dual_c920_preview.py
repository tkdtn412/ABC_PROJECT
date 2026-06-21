#!/usr/bin/env python3
"""Local-only dual C920 preview server for manual browser confirmation.

Streams /dev/video0 and /dev/video2 through MJPEG endpoints without writing
frames to disk. Intended for trusted loopback testing only.
"""
from __future__ import annotations

import argparse
import ipaddress
import html
import os
import select
import subprocess
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

CAMERAS = {
    "/cam2.mjpg": {"label": "Camera 2 /dev/video2 - 20+ frame verified baseline", "device": "/dev/video2", "size": "160x120", "fps": "1"},
    "/cam0.mjpg": {"label": "Camera 1 /dev/video0 - 20+ frame verified baseline", "device": "/dev/video0", "size": "160x120", "fps": "1"},
}


def _read_jpeg(process: subprocess.Popen[bytes], buffer: bytes, timeout_seconds: float) -> tuple[bytes | None, bytes]:
    stdout = process.stdout
    if stdout is None:
        return None, buffer
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        start = buffer.find(b"\xff\xd8")
        end = buffer.find(b"\xff\xd9", start + 2 if start >= 0 else 0)
        if start >= 0 and end >= 0:
            return buffer[start:end + 2], buffer[end + 2:]
        if process.poll() is not None:
            return None, buffer
        readable, _, _ = select.select([stdout], [], [], min(0.25, max(0.05, deadline - time.monotonic())))
        if not readable:
            continue
        chunk = os.read(stdout.fileno(), 8192)
        if not chunk:
            return None, buffer
        buffer += chunk
        if len(buffer) > 4_000_000:
            buffer = buffer[-1_000_000:]
    return None, buffer


def _is_loopback_host(host: str) -> bool:
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class DualPreviewHandler(BaseHTTPRequestHandler):
    server_version = "ABCDualC920Preview/1.0"

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        path = urlparse(self.path).path
        if path in {"/", "/dual"}:
            self._send_index()
            return
        if path == "/healthz":
            self._send_bytes(HTTPStatus.OK, b'{"status":"ok"}\n', "application/json")
            return
        if path in CAMERAS:
            self._send_camera(path)
            return
        self._send_bytes(HTTPStatus.NOT_FOUND, b"not found\n", "text/plain; charset=utf-8")

    def _send_bytes(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_index(self) -> None:
        cards = []
        for endpoint, cfg in CAMERAS.items():
            label = html.escape(cfg["label"])
            src_attr = f'src="{endpoint}?t={int(time.time())}"' if endpoint == "/cam2.mjpg" else f'data-src="{endpoint}?t={int(time.time())}"'
            cards.append(f"""
            <section class="card">
              <h2>{label}</h2>
              <img {src_attr} alt="{label} live preview" />
              <p>새로고침 후 5초 안에 영상이 안 나오면 해당 카메라는 프레임 미수신 상태입니다.</p>
            </section>
            """)
        body = f"""<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>ABC_PROJECT WSL C920 2대 확인</title>
  <style>
    body {{ margin: 0; font-family: system-ui, sans-serif; background: #111827; color: #e5e7eb; }}
    header {{ padding: 16px 20px; background: #020617; border-bottom: 1px solid #334155; }}
    main {{ display: grid; grid-template-columns: repeat(2, minmax(320px, 1fr)); gap: 16px; padding: 16px; }}
    .card {{ background: #1f2937; border: 1px solid #374151; border-radius: 14px; padding: 14px; }}
    img {{ width: 100%; min-height: 240px; background: #000; border-radius: 10px; object-fit: contain; }}
    h1 {{ margin: 0; font-size: 20px; }}
    h2 {{ margin: 0 0 10px; font-size: 16px; }}
    p {{ color: #cbd5e1; font-size: 13px; }}
    @media (max-width: 760px) {{ main {{ grid-template-columns: 1fr; }} }}
  </style>
</head>
<body>
  <header><h1>ABC_PROJECT WSL C920 2대 직접 확인</h1></header>
  <main>{''.join(cards)}</main>
  <script>
    setTimeout(() => {{
      document.querySelectorAll('img[data-src]').forEach((img) => {{ img.src = img.dataset.src; }});
    }}, 3000);
  </script>
</body>
</html>""".encode("utf-8")
        self._send_bytes(HTTPStatus.OK, body, "text/html; charset=utf-8")

    def _send_camera(self, path: str) -> None:
        device = CAMERAS[path]["device"]
        if not os.path.exists(device):
            self._send_bytes(HTTPStatus.SERVICE_UNAVAILABLE, b"camera device missing\n", "text/plain; charset=utf-8")
            return
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "v4l2", "-input_format", "mjpeg",
            "-video_size", CAMERAS[path].get("size", "160x120"), "-framerate", CAMERAS[path].get("fps", "20"),
            "-i", device,
            "-an", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "5", "-",
        ]
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        except FileNotFoundError:
            self._send_bytes(HTTPStatus.SERVICE_UNAVAILABLE, b"ffmpeg missing\n", "text/plain; charset=utf-8")
            return
        buffer = b""
        first, buffer = _read_jpeg(process, buffer, timeout_seconds=30.0)
        if first is None:
            process.kill()
            self._send_bytes(HTTPStatus.SERVICE_UNAVAILABLE, b"camera opened but no frames received\n", "text/plain; charset=utf-8")
            return
        boundary = "abcdualframe"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        frame = first
        try:
            while frame is not None:
                self.wfile.write(f"--{boundary}\r\n".encode("ascii"))
                self.wfile.write(b"Content-Type: image/jpeg\r\n")
                self.wfile.write(f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii"))
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
                frame, buffer = _read_jpeg(process, buffer, timeout_seconds=3.0)
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            process.kill()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9512)
    parser.add_argument("--allow-non-loopback", action="store_true", help="DANGEROUS: allow binding real-camera preview outside loopback for a trusted local lab only")
    args = parser.parse_args()
    if not _is_loopback_host(args.host) and not args.allow_non_loopback:
        raise SystemExit("Refusing to bind real-camera preview outside loopback. Use --allow-non-loopback only for a trusted local lab; never tunnel this server.")
    server = ThreadingHTTPServer((args.host, args.port), DualPreviewHandler)
    print(f"dual C920 preview: http://{args.host}:{args.port}/dual", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
