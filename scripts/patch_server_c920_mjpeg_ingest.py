from pathlib import Path

p = Path('app/server.py')
s = p.read_text()
if 'import time' not in s.split('\n')[:30]:
    s = s.replace('import sqlite3\n', 'import sqlite3\nimport time\n')
if 'LIVE_STATUS_PATH = CAPTURE_DIR / "live_status.json"' not in s:
    s = s.replace('CAPTURE_DIR = ROOT / "local_storage" / "camera_frames"\n', 'CAPTURE_DIR = ROOT / "local_storage" / "camera_frames"\nLIVE_STATUS_PATH = CAPTURE_DIR / "live_status.json"\n')

marker = '\n\ndef latest_cctv_frame_bytes(capture_dir: Path = CAPTURE_DIR) -> tuple[bytes | None, str | None, str | None]:'
if 'def save_live_cctv_frame' not in s:
    helper = r'''

def _safe_camera_file_stem(camera_id: str) -> str:
    return "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(camera_id or "camera"))[:80] or "camera"


def read_live_cctv_status(capture_dir: Path = CAPTURE_DIR) -> dict[str, Any] | None:
    status_path = capture_dir / "live_status.json"
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(status, dict):
        return None
    file_name = Path(str(status.get("file_name") or "")).name
    if not file_name.lower().endswith((".jpg", ".jpeg")):
        return None
    frame_path = (capture_dir / file_name).resolve()
    try:
        safe_dir = capture_dir.resolve()
    except OSError:
        return None
    if safe_dir not in frame_path.parents or not frame_path.exists():
        return None
    return {
        "camera_id": str(status.get("camera_id") or C920_CAMERA_ID),
        "captured_at": str(status.get("captured_at") or utc_now()),
        "file_name": file_name,
        "size_bytes": frame_path.stat().st_size,
        "frame_count": int(status.get("frame_count") or 0),
        "received_fps": float(status.get("received_fps") or 0.0),
        "target": status.get("target") if isinstance(status.get("target"), dict) else {"width": C920_TARGET_WIDTH, "height": C920_TARGET_HEIGHT, "fps": C920_TARGET_FPS},
        "privacy": "server_private_live_latest_frame_only",
    }


def save_live_cctv_frame(camera_id: str, frame_bytes: bytes, *, frame_count: int, started_at: float, capture_dir: Path = CAPTURE_DIR) -> dict[str, Any]:
    if not frame_bytes.startswith(b"\xff\xd8") or not frame_bytes.endswith(b"\xff\xd9"):
        raise ValueError("invalid_jpeg_frame")
    safe_dir = capture_dir.resolve()
    safe_dir.mkdir(parents=True, exist_ok=True)
    file_name = f"{_safe_camera_file_stem(camera_id)}_live.jpg"
    frame_path = (safe_dir / file_name).resolve()
    if safe_dir not in frame_path.parents:
        raise ValueError("invalid_camera_id")
    tmp_path = frame_path.with_suffix(".jpg.tmp")
    tmp_path.write_bytes(frame_bytes)
    tmp_path.replace(frame_path)
    elapsed = max(0.001, time.time() - started_at)
    status = {
        "camera_id": camera_id,
        "captured_at": utc_now(),
        "file_name": file_name,
        "size_bytes": len(frame_bytes),
        "frame_count": frame_count,
        "received_fps": round(frame_count / elapsed, 2),
        "target": {"width": C920_TARGET_WIDTH, "height": C920_TARGET_HEIGHT, "fps": C920_TARGET_FPS},
        "source": "raw_mjpeg_stream_upload",
    }
    status_path = safe_dir / "live_status.json"
    tmp_status_path = status_path.with_suffix(".json.tmp")
    tmp_status_path.write_text(json.dumps(status, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    tmp_status_path.replace(status_path)
    return status
'''
    s = s.replace(marker, helper + marker)

old_latest = '''def latest_cctv_frame_bytes(capture_dir: Path = CAPTURE_DIR) -> tuple[bytes | None, str | None, str | None]:\n    """Read the newest uploaded CCTV frame for MJPEG dashboard streaming."""\n    summary = list_local_capture_records(capture_dir, limit=1)\n    records = summary.get("records", []) if isinstance(summary, dict) else []\n    if not records:\n        return None, None, None\n    file_name = Path(str(records[0].get("file_name") or "")).name\n'''
new_latest = '''def latest_cctv_frame_bytes(capture_dir: Path = CAPTURE_DIR) -> tuple[bytes | None, str | None, str | None]:\n    """Read the newest live/uploaded CCTV frame for MJPEG dashboard streaming."""\n    live_status = read_live_cctv_status(capture_dir)\n    if live_status:\n        file_name = Path(str(live_status.get("file_name") or "")).name\n        frame_path = (capture_dir / file_name).resolve()\n        body = frame_path.read_bytes()\n        return body, "image/jpeg", file_name\n    summary = list_local_capture_records(capture_dir, limit=1)\n    records = summary.get("records", []) if isinstance(summary, dict) else []\n    if not records:\n        return None, None, None\n    file_name = Path(str(records[0].get("file_name") or "")).name\n'''
s = s.replace(old_latest, new_latest)

old_state = '''    latest_capture_summary = list_local_capture_records(limit=1)\n    latest_capture = latest_capture_summary.get("records", []) if isinstance(latest_capture_summary, dict) else []\n    return {\n'''
new_state = '''    live_latest = read_live_cctv_status()\n    latest_capture_summary = list_local_capture_records(limit=1)\n    latest_capture = latest_capture_summary.get("records", []) if isinstance(latest_capture_summary, dict) else []\n    latest_record = live_latest or (latest_capture[0] if latest_capture else None)\n    return {\n'''
s = s.replace(old_state, new_state)
s = s.replace('        "latest_capture": latest_capture[0] if latest_capture else None,\n', '        "latest_capture": latest_record,\n')

route_marker = '        elif path == "/api/cctv/frame-upload":\n'
if 'elif path == "/api/cctv/mjpeg-upload"' not in s:
    route = r'''        elif path == "/api/cctv/mjpeg-upload":
            camera_id = str(params.get("camera_id", [C920_CAMERA_ID])[0] or C920_CAMERA_ID).strip()[:80]
            if not camera_id:
                camera_id = C920_CAMERA_ID
            name = str(params.get("name", [C920_CAMERA_NAME])[0] or C920_CAMERA_NAME)[:120]
            location = str(params.get("location", [C920_CAMERA_LOCATION])[0] or C920_CAMERA_LOCATION)[:160]
            camera = update_camera_heartbeat(self.db_path, camera_id=camera_id, status="online")
            if camera is None:
                camera = upsert_camera(self.db_path, camera_id=camera_id, name=name, location=location, status="online")
                camera = update_camera_heartbeat(self.db_path, camera_id=camera_id, status="online") or camera
            report = sanitize_probe_report(
                {
                    "source": "raw_mjpeg_stream_upload",
                    "probe": {"available": True, "backend": "raw_mjpeg_stream"},
                    "capture": {"available": True, "captured": True, "frame_saved": True, "backend": "raw_mjpeg_stream"},
                }
            )
            update_camera_settings(self.db_path, camera_id=camera_id, settings={"last_probe": report})
            started_at = time.time()
            frame_count = 0
            byte_count = 0
            buffer = bytearray()
            max_buffer = 16 * 1024 * 1024
            self.connection.settimeout(10)
            try:
                while True:
                    chunk = self.rfile.read(65536)
                    if not chunk:
                        break
                    byte_count += len(chunk)
                    buffer.extend(chunk)
                    while True:
                        start = buffer.find(b"\xff\xd8")
                        if start < 0:
                            if len(buffer) > max_buffer:
                                del buffer[:-2]
                            break
                        end = buffer.find(b"\xff\xd9", start + 2)
                        if end < 0:
                            if start > 0:
                                del buffer[:start]
                            if len(buffer) > max_buffer:
                                del buffer[:-2]
                            break
                        frame = bytes(buffer[start : end + 2])
                        del buffer[: end + 2]
                        frame_count += 1
                        live_status = save_live_cctv_frame(camera_id, frame, frame_count=frame_count, started_at=started_at)
                        if frame_count == 1 or frame_count % 30 == 0:
                            heartbeat_record = record_camera_heartbeat(
                                self.db_path,
                                camera_id=camera_id,
                                status="online",
                                available=True,
                                source="raw_mjpeg_stream_upload",
                                metadata=sanitize_heartbeat_metadata(
                                    {
                                        "source": "raw_mjpeg_stream_upload",
                                        "capture": {"available": True, "captured": True, "backend": "raw_mjpeg_stream", "file_name": live_status.get("file_name"), "size_bytes": live_status.get("size_bytes")},
                                        "received_fps": live_status.get("received_fps"),
                                    }
                                ),
                            )
            except (ConnectionResetError, BrokenPipeError, TimeoutError, OSError):
                pass
            elapsed = max(0.001, time.time() - started_at)
            self.send_json(
                {
                    "uploaded_stream": True,
                    "camera_id": camera_id,
                    "frames_received": frame_count,
                    "bytes_received": byte_count,
                    "received_fps": round(frame_count / elapsed, 2),
                    "policy": {"actual_frame_pixels_stored_on_server": True, "latest_frame_only": True, "api_response_contains_pixels": False},
                }
            )
'''
    s = s.replace(route_marker, route + route_marker)

p.write_text(s)
