#!/usr/bin/env python3
"""ABC ROAD CCTV laptop camera sender.

Runs on the notebook/PC that has the camera. It opens the camera, serves a live
MJPEG preview and a JSON status endpoint. It does not write raw video to disk.
"""
import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import cv2
except ImportError:  # pragma: no cover - user-facing runtime message
    cv2 = None

raw_video_storage_enabled = False
LATEST = {"ok": False, "message": "starting", "width": 0, "height": 0, "fps": 0.0, "frames": 0}
LATEST_JPEG = None
LOCK = threading.Lock()


def capture_loop(camera_index: int, width: int, height: int):
    global LATEST_JPEG
    if cv2 is None:
        with LOCK:
            LATEST.update({"ok": False, "message": "opencv-python is required: python -m pip install opencv-python"})
        return
    cap = cv2.VideoCapture(camera_index)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    last = time.time()
    frames = 0
    while True:
        ok, frame = cap.read()
        now = time.time()
        if not ok:
            with LOCK:
                LATEST.update({"ok": False, "message": "camera read failed"})
            time.sleep(0.5)
            continue
        frames += 1
        if now - last >= 1.0:
            fps = frames / (now - last)
            frames = 0
            last = now
        else:
            fps = LATEST.get("fps", 0.0)
        ok, buf = cv2.imencode(".jpg", frame)
        if ok:
            with LOCK:
                LATEST_JPEG = bytes(buf)
                LATEST.update({
                    "ok": True,
                    "message": "streaming",
                    "width": int(frame.shape[1]),
                    "height": int(frame.shape[0]),
                    "fps": round(float(fps), 1),
                    "frames": int(LATEST.get("frames", 0)) + 1,
                    "raw_video_storage_enabled": raw_video_storage_enabled,
                })


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        print(format % args)

    def do_GET(self):
        if self.path.startswith("/status.json"):
            with LOCK:
                data = json.dumps(LATEST, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path.startswith("/video.mjpg"):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while True:
                with LOCK:
                    jpg = LATEST_JPEG
                if jpg:
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
                time.sleep(0.05)
            return
        body = ("ABC ROAD camera sender running\n"
                "status: /status.json\n"
                "video:  /video.mjpg\n"
                "raw video storage: disabled\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    ap = argparse.ArgumentParser(description="ABC ROAD CCTV laptop camera sender")
    ap.add_argument("--camera", type=int, default=0, help="camera index, usually 0")
    ap.add_argument("--host", default="127.0.0.1", help="127.0.0.1 for local test, 0.0.0.0 for same-LAN viewing")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    args = ap.parse_args()
    threading.Thread(target=capture_loop, args=(args.camera, args.width, args.height), daemon=True).start()
    print(f"abc_camera_sender.py serving http://{args.host}:{args.port}")
    print(f"CCTV source_ref example: http://<notebook-ip>:{args.port}/video.mjpg")
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
