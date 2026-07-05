#!/usr/bin/env python3
"""ABC ROAD CCTV laptop camera sender.

Runs on the notebook/PC that has the camera. It opens the camera, serves a live
MJPEG preview and a JSON status endpoint, and can optionally push JPEG frames to
an approved GPU ingest endpoint. It does not write raw video to disk.
"""
import argparse
import base64
import http.client
import json
import queue
import threading
import sys
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import cv2
    import numpy as np
except ImportError:  # pragma: no cover - user-facing runtime message
    cv2 = None
    np = None

raw_video_storage_enabled = False
LATEST = {
    "ok": False,
    "message": "starting",
    "selected_camera_index": None,
    "selected_camera_label": "",
    "width": 0,
    "height": 0,
    "fps": 0.0,
    "frames": 0,
    "gpu_push_enabled": False,
    "legacy_jpeg_ingest_enabled": False,
    "transport": "webrtc",
    "webrtc_ready": False,
    "webrtc_room_id": "",
    "webrtc_signaling_url": "",
    "last_gpu_push_ok": False,
}
LATEST_JPEG = None
LATEST_FRAME = None
LATEST_FRAME_ID = 0
JPEG_QUALITY = 80
LOCK = threading.Lock()
PREVIEW_INTERVAL_SECONDS = 1.0 / 30.0
TELEMETRY_CONFIG = {"url": "", "interval": 5.0, "node_id": "", "camera_id": ""}
PUSH_CONFIG = {"workers": 3}


class LatestGpuPushWorker:
    """Latest-frame pusher with keep-alive connections and parallel workers.

    Network timeouts must never block camera capture. The worker keeps only the
    newest pending frames and drops stale work when the endpoint is slow.
    Each worker thread owns one persistent HTTP(S) connection: over a
    high-latency path (cloudflare tunnel -> overseas CPU) a fresh TLS handshake
    per frame caps throughput at 1-2 FPS, while keep-alive plus a few parallel
    in-flight requests recovers most of the requested push rate.
    """

    def __init__(self, gpu_ingest_url: str, token: str, timeout: float = 0.35, workers: int = 3):
        self.gpu_ingest_url = gpu_ingest_url
        self.token = token
        self.timeout = timeout
        self.workers = max(1, int(workers or 1))
        self.pending: queue.Queue[dict] = queue.Queue(maxsize=self.workers)
        self.dropped_frames = 0
        self.started = False
        self.lock = threading.Lock()
        parts = urllib.parse.urlsplit(gpu_ingest_url) if gpu_ingest_url else None
        self._secure = bool(parts and parts.scheme == "https")
        self._host = parts.hostname if parts else ""
        self._port = (parts.port or (443 if self._secure else 80)) if parts else 0
        self._path = (parts.path + ("?" + parts.query if parts.query else "")) if parts else ""

    def _connect(self):
        if self._secure:
            return http.client.HTTPSConnection(self._host, self._port, timeout=max(self.timeout, 3.0))
        return http.client.HTTPConnection(self._host, self._port, timeout=max(self.timeout, 3.0))

    def start(self):
        if self.gpu_ingest_url and not self.started:
            self.started = True
            for _ in range(self.workers):
                threading.Thread(target=self._run, daemon=True).start()

    def submit(self, payload: dict):
        if not self.gpu_ingest_url:
            return
        self.start()
        try:
            self.pending.put_nowait(payload)
        except queue.Full:
            try:
                self.pending.get_nowait()
                with self.lock:
                    self.dropped_frames += 1
            except queue.Empty:
                pass
            try:
                self.pending.put_nowait(payload)
            except queue.Full:
                with self.lock:
                    self.dropped_frames += 1
        with LOCK:
            LATEST.update({
                "gpu_push_queue_size": self.pending.qsize(),
                "gpu_push_dropped_frames": self.dropped_frames,
                "gpu_push_timeout_seconds": self.timeout,
            })

    def _run(self):
        conn = None
        headers = {"Content-Type": "application/json; charset=utf-8", "Connection": "keep-alive"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        while True:
            payload = self.pending.get()
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            ok = False
            message = ""
            for attempt in range(2):  # 재시도 1회: 죽은 keep-alive 연결 교체용
                try:
                    if conn is None:
                        conn = self._connect()
                    conn.request("POST", self._path, body=body, headers=headers)
                    res = conn.getresponse()
                    raw = res.read().decode("utf-8", "replace")  # 연결 재사용을 위해 응답을 끝까지 읽는다
                    ok = 200 <= res.status < 300
                    message = (raw or f"http {res.status}")[:200]
                    break
                except Exception as exc:
                    try:
                        if conn is not None:
                            conn.close()
                    except Exception:
                        pass
                    conn = None
                    ok = False
                    message = str(exc)[:200]
            with LOCK:
                LATEST.update({
                    "last_gpu_push_ok": ok,
                    "last_gpu_push_message": message,
                    "last_gpu_push_at_epoch_ms": int(time.time() * 1000),
                    "gpu_push_queue_size": self.pending.qsize(),
                    "gpu_push_dropped_frames": self.dropped_frames,
                    "gpu_push_timeout_seconds": self.timeout,
                })


def _post_frame_to_gpu(gpu_ingest_url: str, token: str, payload: dict, timeout: float = 2.0):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(gpu_ingest_url, data=body, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as res:
        raw = res.read().decode("utf-8")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"ok": True, "status_text": raw[:200]}


def _derived_frame_push_url(webrtc_signaling_url: str) -> str:
    url = str(webrtc_signaling_url or "").strip()
    if url.endswith("/api/webrtc/camera-offer"):
        return url[: -len("/api/webrtc/camera-offer")] + "/api/gpu/frame"
    return ""




def _camera_backend_value(backend: str):
    if cv2 is None:
        return 0
    normalized = (backend or "auto").lower()
    if normalized == "dshow":
        return getattr(cv2, "CAP_DSHOW", 700)
    if normalized == "msmf":
        return getattr(cv2, "CAP_MSMF", 1400)
    return 0

def _open_capture(index: int, backend: str):
    api = _camera_backend_value(backend)
    if api:
        return cv2.VideoCapture(index, api)
    return cv2.VideoCapture(index)

def default_camera_backend():
    return "dshow" if sys.platform.startswith("win") else "auto"


def discover_camera_devices(max_index: int = 10, probe_width: int = 640, probe_height: int = 480, backend: str = "auto"):
    """Return locally available camera choices without storing video.

    OpenCV does not expose stable human-readable USB camera names on every OS,
    so the sender reports safe choices as index + operator label. The operator
    picks the intended webcam/attached camera by checking the preview for that
    index before starting the real sender.
    """
    if cv2 is None:
        return []
    devices = []
    for index in range(max(0, int(max_index))):
        cap = _open_capture(index, backend)
        try:
            if hasattr(cap, "set"):
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, probe_width)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, probe_height)
            opened = bool(cap.isOpened()) if hasattr(cap, "isOpened") else True
            ok = False
            frame = None
            if opened and hasattr(cap, "read"):
                ok, frame = cap.read()
            if opened or ok:
                width = 0
                height = 0
                if frame is not None and hasattr(frame, "shape") and len(frame.shape) >= 2:
                    height = int(frame.shape[0])
                    width = int(frame.shape[1])
                devices.append({
                    "index": index,
                    "label": f"카메라 {index}",
                    "backend": backend,
                    "description": "웹캠/장착 카메라 후보 - 미리보기로 원하는 카메라인지 확인",
                    "opened": opened,
                    "preview_read_ok": bool(ok),
                    "width": width,
                    "height": height,
                })
        finally:
            if hasattr(cap, "release"):
                cap.release()
    return devices

def _post_json(url: str, payload: dict, timeout: float = 2.0):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    with urllib.request.urlopen(req, timeout=timeout) as res:
        raw = res.read().decode("utf-8")
    try:
        return json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {"ok": True, "status_text": raw[:200]}

def telemetry_loop():
    while True:
        url = str(TELEMETRY_CONFIG.get("url") or "")
        interval = max(float(TELEMETRY_CONFIG.get("interval") or 5.0), 1.0)
        if not url:
            time.sleep(interval)
            continue
        with LOCK:
            payload = dict(LATEST)
        payload.update({
            "node_id": TELEMETRY_CONFIG.get("node_id") or "camera-notebook",
            "camera_id": TELEMETRY_CONFIG.get("camera_id") or payload.get("selected_camera_index") or "",
            "sent_at_epoch_ms": int(time.time() * 1000),
            "raw_video_storage_enabled": False,
        })
        try:
            _post_json(url, payload, timeout=2.0)
        except Exception as exc:
            print(f"Telemetry post failed: {exc}", flush=True)
        time.sleep(interval)

def _fourcc_to_text(value):
    try:
        value = int(value)
        chars = [chr((value >> (8 * i)) & 0xFF) for i in range(4)]
        return "".join(chars).strip()
    except Exception:
        return ""


def jpeg_encode_loop():
    global LATEST_JPEG
    last_encoded_frame_id = -1
    encoded = 0
    last = time.time()
    while True:
        with LOCK:
            frame = None if LATEST_FRAME is None else LATEST_FRAME.copy()
            frame_id = int(LATEST_FRAME_ID)
            quality = int(JPEG_QUALITY)
        if frame is not None and frame_id != last_encoded_frame_id:
            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), max(40, min(95, quality))])
            if ok:
                jpg_bytes = bytes(buf)
                encoded += 1
                now = time.time()
                encode_fps = 0.0
                if now - last >= 1.0:
                    encode_fps = encoded / (now - last)
                    encoded = 0
                    last = now
                with LOCK:
                    LATEST_JPEG = jpg_bytes
                    if encode_fps:
                        LATEST.update({"preview_encode_fps": round(float(encode_fps), 1)})
                last_encoded_frame_id = frame_id
        time.sleep(PREVIEW_INTERVAL_SECONDS)


def capture_loop(camera_index: int, width: int, height: int, gpu_ingest_url: str = "", gpu_ingest_token: str = "", node_id: str = "camera-notebook", camera_id: str = "operator-camera", push_fps: float = 5.0, camera_label: str = "", backend: str = "auto", camera_fps: float = 30.0, jpeg_quality: int = 80):
    global LATEST_FRAME, LATEST_FRAME_ID, JPEG_QUALITY
    JPEG_QUALITY = max(40, min(95, int(jpeg_quality)))
    if cv2 is None:
        with LOCK:
            LATEST.update({"ok": False, "message": "opencv-python is required: python -m pip install opencv-python"})
        return
    if not gpu_ingest_url:
        print("GPU push disabled: --gpu-ingest-url not set", flush=True)
    selected_label = camera_label or f"카메라 {camera_index}"
    with LOCK:
        LATEST.update({
            "ok": False,
            "selected_camera_index": int(camera_index),
            "selected_camera_label": selected_label,
            "message": f"opening {selected_label} with {backend}",
        })
    print(f"Opening camera index={camera_index} label={selected_label} backend={backend}", flush=True)
    cap = _open_capture(camera_index, backend)
    if hasattr(cap, "isOpened") and not cap.isOpened():
        with LOCK:
            LATEST.update({"ok": False, "message": f"camera open failed: index={camera_index} backend={backend}"})
        print(f"Camera open failed: index={camera_index} backend={backend}", flush=True)
        return
    with LOCK:
        LATEST.update({"ok": False, "message": f"camera opened, configuring: index={camera_index} backend={backend}"})
    try:
        # 1196444237 == 'MJPG'. Many Logitech C920 units need MJPG for 1080p/30 over USB.
        cap.set(cv2.CAP_PROP_FOURCC, 1196444237)
    except Exception:
        pass
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    cap.set(cv2.CAP_PROP_FPS, float(camera_fps or 30.0))
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    reported = {
        "camera_reported_width": int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0),
        "camera_reported_height": int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0),
        "camera_reported_fps": round(float(cap.get(cv2.CAP_PROP_FPS) or 0.0), 1),
        "camera_reported_fourcc": _fourcc_to_text(cap.get(cv2.CAP_PROP_FOURCC) or 0),
    }
    with LOCK:
        LATEST.update({"ok": False, "message": f"camera configured, waiting for first frame: index={camera_index} backend={backend}", **reported})
    print(f"Camera reported: {reported}", flush=True)
    threading.Thread(target=jpeg_encode_loop, daemon=True).start()
    last = time.time()
    last_push = 0.0
    frames = 0
    total_frames = 0
    push_interval = 1.0 / max(float(push_fps or 1.0), 0.1)
    gpu_worker = LatestGpuPushWorker(gpu_ingest_url, gpu_ingest_token, timeout=4.0, workers=int(PUSH_CONFIG.get('workers') or 3))
    gpu_worker.start()
    while True:
        ok, frame = cap.read()
        now = time.time()
        if not ok or frame is None:
            with LOCK:
                LATEST.update({"ok": False, "message": "camera read failed"})
            time.sleep(0.05)
            continue
        frames += 1
        total_frames += 1
        if now - last >= 1.0:
            fps = frames / (now - last)
            frames = 0
            last = now
        else:
            fps = LATEST.get("fps", 0.0)
        push_ok = bool(LATEST.get("last_gpu_push_ok", False))
        push_message = str(LATEST.get("last_gpu_push_message", ""))
        if gpu_ingest_url and now - last_push >= push_interval:
            last_push = now
            ok_jpg, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
            if ok_jpg:
                payload = {
                    "camera_id": camera_id,
                    "frame_id": f"{node_id}-{total_frames}",
                    "source_node_id": node_id,
                    "jpeg_base64": base64.b64encode(bytes(buf)).decode("ascii"),
                    "metrics": {
                        "width": int(frame.shape[1]),
                        "height": int(frame.shape[0]),
                        "fps": round(float(fps), 1),
                        "captured_at_epoch_ms": int(now * 1000),
                    },
                    "raw_video_storage_enabled": raw_video_storage_enabled,
                }
                gpu_worker.submit(payload)
        with LOCK:
            LATEST_FRAME = frame
            LATEST_FRAME_ID = total_frames
            LATEST.update({
                "ok": True,
                "message": "streaming",
                "selected_camera_index": int(camera_index),
                "selected_camera_label": selected_label,
                "camera_backend": backend,
                "target_camera_fps": float(camera_fps or 30.0),
                "jpeg_quality": JPEG_QUALITY,
                "width": int(frame.shape[1]),
                "height": int(frame.shape[0]),
                "fps": round(float(fps), 1),
                "frames": total_frames,
                "gpu_push_enabled": bool(gpu_ingest_url),
                "legacy_jpeg_ingest_enabled": bool(gpu_ingest_url),
                "transport": str(LATEST.get("transport") or ("mjpeg" if gpu_ingest_url else "webrtc")),
                "last_gpu_push_ok": push_ok,
                "last_gpu_push_message": push_message,
                "raw_video_storage_enabled": raw_video_storage_enabled,
                **reported,
            })


def _read_ffmpeg_stderr(proc):
    last = ""
    try:
        for raw in proc.stderr:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            last = line[:300]
            print(f"ffmpeg: {last}", flush=True)
            with LOCK:
                if not LATEST.get("ok"):
                    LATEST.update({"last_ffmpeg_message": last})
    except Exception as exc:
        print(f"ffmpeg stderr reader stopped: {exc}", flush=True)


def _prepare_analysis_jpeg(jpg: bytes, width: int, height: int, analysis_width: int, quality: int) -> tuple[bytes, int, int]:
    """Downscale only the GPU analysis upload; local preview keeps the camera JPEG."""
    if analysis_width <= 0 or width <= analysis_width or cv2 is None or np is None:
        return jpg, int(width), int(height)
    try:
        arr = np.frombuffer(jpg, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None:
            return jpg, int(width), int(height)
        scale = float(analysis_width) / float(frame.shape[1])
        resized_width = int(analysis_width)
        resized_height = max(1, int(frame.shape[0] * scale))
        resized = cv2.resize(frame, (resized_width, resized_height), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", resized, [int(cv2.IMWRITE_JPEG_QUALITY), max(35, min(95, int(quality)))])
        return (bytes(buf), resized_width, resized_height) if ok else (jpg, int(width), int(height))
    except Exception:
        return jpg, int(width), int(height)


def ffmpeg_capture_loop(width: int, height: int, camera_fps: float, camera_label: str, camera_id: str, node_id: str, ffmpeg_bin: str = "ffmpeg", ffmpeg_device: str = "", telemetry_only: bool = False, gpu_ingest_url: str = "", gpu_ingest_token: str = "", push_fps: float = 30.0, analysis_width: int = 960, analysis_jpeg_quality: int = 65):
    global LATEST_JPEG
    device = ffmpeg_device or camera_label or "HD Pro Webcam C920"
    binary = shutil.which(ffmpeg_bin) or ffmpeg_bin
    output_width = int(width)
    output_height = int(height)
    if gpu_ingest_url and int(analysis_width or 0) > 0 and int(width) > int(analysis_width):
        output_width = int(analysis_width)
        output_height = max(2, int(round(int(height) * (output_width / float(width)) / 2) * 2))
    cmd = [
        binary,
        "-hide_banner",
        "-loglevel", "warning",
        "-f", "dshow",
        # Gyan ffmpeg 8.x DirectShow uses -vcodec here for MJPG camera mode.
        # This was verified with C920 and keeps the camera in MJPG mode.
        "-vcodec", "mjpeg",
        "-video_size", f"{int(width)}x{int(height)}",
        "-framerate", str(int(camera_fps or 30)),
        "-i", f"video={device}",
        "-an",
        "-map", "0:v:0",
    ]
    if output_width != int(width):
        cmd += ["-vf", f"scale={output_width}:{output_height}", "-q:v", str(max(3, min(12, int(round((100 - int(analysis_jpeg_quality)) / 5)))))]
    else:
        cmd += ["-c:v", "copy"]
    cmd += ["-f", "mjpeg", "pipe:1"]
    with LOCK:
        LATEST.update({
            "ok": False,
            "message": f"starting ffmpeg MJPG capture: {device}",
            "capture_engine": "ffmpeg",
            "selected_camera_label": camera_label or device,
            "selected_camera_index": None,
            "width": int(output_width),
            "height": int(output_height),
            "target_camera_fps": float(camera_fps or 30.0),
            "camera_reported_fourcc": "MJPG(ffmpeg requested)",
            "raw_video_storage_enabled": False,
        })
    print("Starting ffmpeg capture:", " ".join(cmd), flush=True)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    except Exception as exc:
        with LOCK:
            LATEST.update({"ok": False, "message": f"ffmpeg start failed: {exc}"})
        print(f"ffmpeg start failed: {exc}", flush=True)
        return
    threading.Thread(target=_read_ffmpeg_stderr, args=(proc,), daemon=True).start()
    buf = bytearray()
    frames = 0
    last = time.time()
    fps = 0.0
    last_push = 0.0
    push_interval = 1.0 / max(float(push_fps or 1.0), 0.1)
    # ffmpeg stdout can deliver several JPEG frames in a burst. Wall-clock
    # throttling inside that burst collapses GPU pushes to ~1 FPS, so also use
    # a frame-count cadence derived from the requested camera/push rates.
    push_every_frames = max(1, int(round(float(camera_fps or 30.0) / max(float(push_fps or 1.0), 0.1))))
    gpu_worker = LatestGpuPushWorker(gpu_ingest_url, gpu_ingest_token, timeout=4.0, workers=int(PUSH_CONFIG.get('workers') or 3))
    gpu_worker.start()
    while True:
        chunk = proc.stdout.read(65536) if proc.stdout else b""
        if not chunk:
            code = proc.poll()
            if code is not None:
                with LOCK:
                    LATEST.update({"ok": False, "message": f"ffmpeg exited: {code}"})
                return
            time.sleep(0.01)
            continue
        buf.extend(chunk)
        while True:
            start = buf.find(b"\xff\xd8")
            if start < 0:
                if len(buf) > 2_000_000:
                    del buf[:-2]
                break
            end = buf.find(b"\xff\xd9", start + 2)
            if end < 0:
                if start > 0:
                    del buf[:start]
                break
            jpg = bytes(buf[start:end + 2])
            del buf[:end + 2]
            frames += 1
            now = time.time()
            if now - last >= 1.0:
                fps = frames / (now - last)
                frames = 0
                last = now
            payload = None
            with LOCK:
                previous_total = int(LATEST.get("frames", 0) or 0) + 1
                LATEST_JPEG = jpg
                if gpu_ingest_url and (
                    (previous_total % push_every_frames == 0)
                    or (now - last_push >= push_interval * 2)
                ):
                    last_push = now
                    analysis_jpg, analysis_actual_width, analysis_actual_height = _prepare_analysis_jpeg(jpg, int(output_width), int(output_height), int(analysis_width), int(analysis_jpeg_quality))
                    payload = {
                        "camera_id": camera_id,
                        "frame_id": f"{node_id}-{previous_total}",
                        "source_node_id": node_id,
                        "jpeg_base64": base64.b64encode(analysis_jpg).decode("ascii"),
                        "metrics": {"width": int(analysis_actual_width), "height": int(analysis_actual_height), "source_width": int(width), "source_height": int(height), "fps": round(float(fps), 1), "video_fps": round(float(fps), 1), "analysis_fps": round(float(push_fps or 0), 1), "push_fps": round(float(push_fps or 0), 1), "captured_at_epoch_ms": int(now * 1000), "analysis_upload_width": int(analysis_actual_width), "analysis_upload_height": int(analysis_actual_height), "analysis_upload_jpeg_bytes": len(analysis_jpg)}, 
                        "raw_video_storage_enabled": raw_video_storage_enabled,
                    }
                LATEST.update({
                    "ok": True,
                    "message": "streaming",
                    "capture_engine": "ffmpeg",
                    "selected_camera_label": camera_label or device,
                    "selected_camera_index": None,
                    "camera_id": camera_id,
                    "node_id": node_id,
                    "width": int(output_width),
                    "height": int(output_height),
                    "fps": round(float(fps), 1),
                    "preview_encode_fps": round(float(fps), 1),
                    "frames": previous_total,
                    "gpu_push_enabled": bool(gpu_ingest_url),
                    "legacy_jpeg_ingest_enabled": bool(gpu_ingest_url),
                    "transport": str(LATEST.get("transport") or ("mjpeg" if gpu_ingest_url else "webrtc")),
                    "last_gpu_push_ok": bool(LATEST.get("last_gpu_push_ok", False)),
                    "last_gpu_push_message": str(LATEST.get("last_gpu_push_message", "")),
                    "raw_video_storage_enabled": False,
                    "camera_reported_width": int(width),
                    "camera_reported_height": int(height),
                    "camera_reported_fps": float(camera_fps or 30.0),
                    "camera_reported_fourcc": "MJPG(ffmpeg)",
                    "jpeg_size_bytes": len(jpg),
                })
            if payload is not None:
                gpu_worker.submit(payload)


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
                time.sleep(PREVIEW_INTERVAL_SECONDS)
            return
        body = ("ABC ROAD camera sender running\n"
                "status: /status.json\n"
                "video:  /video.mjpg\n"
                "gpu push: optional --gpu-ingest-url http://GPU:8775/api/gpu/frame\n"
                "raw video storage: disabled\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    ap = argparse.ArgumentParser(description="ABC ROAD CCTV laptop camera sender")
    ap.add_argument("--camera", type=int, default=0, help="camera index selected by --list-cameras / 미리보기 확인 후 선택한 번호")
    ap.add_argument("--camera-label", default="", help="operator label for the selected camera, e.g. Logitech C920 or notebook built-in")
    ap.add_argument("--list-cameras", action="store_true", help="list available local camera indexes, then exit without starting sender")
    ap.add_argument("--scan-limit", type=int, default=10, help="maximum camera index to probe for --list-cameras")
    ap.add_argument("--camera-backend", choices=["auto", "dshow", "msmf"], default=default_camera_backend(), help="Windows usually works best with dshow; default is dshow on Windows")
    ap.add_argument("--capture-engine", choices=["opencv", "ffmpeg"], default="opencv", help="opencv is simple debug mode; ffmpeg is recommended for C920 1080p30 MJPG")
    ap.add_argument("--ffmpeg-bin", default="ffmpeg", help="ffmpeg executable path/name for --capture-engine ffmpeg")
    ap.add_argument("--ffmpeg-device", default="", help="Windows DirectShow video device name, e.g. HD Pro Webcam C920")
    ap.add_argument("--host", default="127.0.0.1", help="127.0.0.1 for local test, 0.0.0.0 for same-LAN viewing")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--camera-fps", type=float, default=30.0, help="requested camera capture FPS")
    ap.add_argument("--preview-fps", type=float, default=30.0, help="local MJPEG preview FPS cap")
    ap.add_argument("--jpeg-quality", type=int, default=80, help="MJPEG/JPEG quality 40-95; lower can improve FPS")
    ap.add_argument("--telemetry-url", default="", help="optional dashboard URL to receive status only, e.g. https://HOST/api/camera-sender/telemetry")
    ap.add_argument("--telemetry-interval", type=float, default=5.0, help="seconds between status-only telemetry posts")
    ap.add_argument("--transport", choices=['webrtc', 'mjpeg'], default="webrtc", help="final transport is webrtc; mjpeg is debug fallback only")
    ap.add_argument("--webrtc-signaling-url", default="", help="final WebRTC GPU signaling endpoint, e.g. http://GPU:8775/api/webrtc/camera-offer")
    ap.add_argument("--webrtc-room-id", default="", help="WebRTC room/session id for this camera")
    ap.add_argument("--debug-mjpeg-fallback", action="store_true", help="enable legacy MJPEG/JPEG frame push fallback for debugging")
    ap.add_argument("--gpu-ingest-url", default="", help="legacy MJPEG/JPEG debug endpoint, e.g. http://GPU:8775/api/gpu/frame")
    ap.add_argument("--gpu-ingest-token", default="", help="optional bearer token for the GPU ingest endpoint")
    ap.add_argument("--node-id", default="camera-notebook", help="camera notebook node id")
    ap.add_argument("--camera-id", default="operator-camera", help="operator CCTV/camera id")
    ap.add_argument("--push-fps", type=float, default=30.0, help="frame push rate to GPU ingest endpoint")
    ap.add_argument("--push-workers", type=int, default=3, help="parallel keep-alive push connections (high-latency links benefit from 2-4)")
    ap.add_argument("--analysis-width", type=int, default=960, help="downscale GPU analysis upload width; local preview remains full size")
    ap.add_argument("--analysis-jpeg-quality", type=int, default=65, help="JPEG quality for GPU analysis upload")
    args = ap.parse_args()
    global PREVIEW_INTERVAL_SECONDS
    PREVIEW_INTERVAL_SECONDS = 1.0 / max(float(args.preview_fps or 30.0), 1.0)
    TELEMETRY_CONFIG.update({"url": args.telemetry_url, "interval": args.telemetry_interval, "node_id": args.node_id, "camera_id": args.camera_id})
    PUSH_CONFIG.update({"workers": max(1, int(args.push_workers or 3))})
    if args.list_cameras:
        devices = discover_camera_devices(args.scan_limit, backend=args.camera_backend)
        print(json.dumps({
            "raw_video_storage_enabled": raw_video_storage_enabled,
            "camera_attempted": False,
            "sender_started": False,
            "camera_backend": args.camera_backend,
            "devices": devices,
            "next_step": "원하는 웹캠/장착 카메라의 index를 확인한 뒤 --camera 번호로 실행",
        }, ensure_ascii=False, indent=2))
        return
    if args.transport == "webrtc" and not args.debug_mjpeg_fallback:
        print("Final transport: WebRTC")
        gpu_ingest_url = _derived_frame_push_url(args.webrtc_signaling_url)
        if gpu_ingest_url:
            print("Analysis frame relay enabled through CPU /api/gpu/frame while WebRTC control remains primary")
        else:
            print("MJPEG debug fallback disabled unless --debug-mjpeg-fallback is set")
        with LOCK:
            LATEST.update({
                "transport": "webrtc",
                "legacy_jpeg_ingest_enabled": bool(gpu_ingest_url),
                "gpu_push_enabled": bool(gpu_ingest_url),
                "webrtc_ready": bool(args.webrtc_signaling_url and (args.webrtc_room_id or args.camera_id)),
                "webrtc_room_id": args.webrtc_room_id or args.camera_id,
                "webrtc_signaling_url": args.webrtc_signaling_url,
                "analysis_frame_relay_url": gpu_ingest_url,
            })
        if args.webrtc_signaling_url:
            print(f"WebRTC signaling target: {args.webrtc_signaling_url}")
        else:
            print("WebRTC signaling URL not set: use --webrtc-signaling-url http://CPU:8001/api/webrtc/camera-offer")
    else:
        gpu_ingest_url = args.gpu_ingest_url
        print("Debug fallback transport: MJPEG/JPEG")
        with LOCK:
            LATEST.update({
                "transport": "mjpeg",
                "legacy_jpeg_ingest_enabled": bool(gpu_ingest_url),
                "gpu_push_enabled": bool(gpu_ingest_url),
            })
    if args.capture_engine == "ffmpeg":
        threading.Thread(target=ffmpeg_capture_loop, args=(args.width, args.height, args.camera_fps, args.camera_label, args.camera_id, args.node_id, args.ffmpeg_bin, args.ffmpeg_device, False, gpu_ingest_url, args.gpu_ingest_token, args.push_fps, args.analysis_width, args.analysis_jpeg_quality), daemon=True).start()
    else:
        threading.Thread(target=capture_loop, args=(args.camera, args.width, args.height, gpu_ingest_url, args.gpu_ingest_token, args.node_id, args.camera_id, args.push_fps, args.camera_label, args.camera_backend, args.camera_fps, args.jpeg_quality), daemon=True).start()
    if args.telemetry_url:
        threading.Thread(target=telemetry_loop, daemon=True).start()
        print(f"Telemetry enabled: {args.telemetry_url} interval={args.telemetry_interval}s", flush=True)
    print(f"Selected camera: index={args.camera} label={args.camera_label or ('카메라 ' + str(args.camera))} backend={args.camera_backend} engine={args.capture_engine} target_fps={args.camera_fps} preview_fps={args.preview_fps} jpeg_quality={args.jpeg_quality}", flush=True)
    print(f"abc_camera_sender.py serving http://{args.host}:{args.port}", flush=True)
    print(f"CCTV source_ref example: webrtc://{args.webrtc_room_id or args.camera_id}/live", flush=True)
    if gpu_ingest_url:
        print(f"Legacy GPU ingest enabled: {gpu_ingest_url}", flush=True)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()

