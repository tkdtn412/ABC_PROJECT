from pathlib import Path
p=Path('app/server.py')
s=p.read_text()
old = '''def read_live_cctv_status(capture_dir: Path = CAPTURE_DIR) -> dict[str, Any] | None:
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
'''
new = '''def read_live_cctv_status(capture_dir: Path = CAPTURE_DIR) -> dict[str, Any] | None:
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
    stat = frame_path.stat()
    age_seconds = max(0.0, time.time() - stat.st_mtime)
    return {
        "camera_id": str(status.get("camera_id") or C920_CAMERA_ID),
        "captured_at": str(status.get("captured_at") or utc_now()),
        "file_name": file_name,
        "size_bytes": stat.st_size,
        "frame_count": int(status.get("frame_count") or 0),
        "received_fps": float(status.get("received_fps") or 0.0),
        "age_seconds": round(age_seconds, 3),
        "mtime": stat.st_mtime,
        "source": str(status.get("source") or "live_latest"),
        "target": status.get("target") if isinstance(status.get("target"), dict) else {"width": C920_TARGET_WIDTH, "height": C920_TARGET_HEIGHT, "fps": C920_TARGET_FPS},
        "privacy": "server_private_live_latest_frame_only",
    }
'''
if old not in s: raise SystemExit('read_live_cctv_status block not found')
s=s.replace(old,new)
old2 = '''def latest_cctv_frame_bytes(capture_dir: Path = CAPTURE_DIR) -> tuple[bytes | None, str | None, str | None]:
    """Read the newest live/uploaded CCTV frame for MJPEG dashboard streaming."""
    live_status = read_live_cctv_status(capture_dir)
    if live_status:
        file_name = Path(str(live_status.get("file_name") or "")).name
        frame_path = (capture_dir / file_name).resolve()
        body = frame_path.read_bytes()
        return body, "image/jpeg", file_name
    summary = list_local_capture_records(capture_dir, limit=1)
    records = summary.get("records", []) if isinstance(summary, dict) else []
    if not records:
        return None, None, None
    file_name = Path(str(records[0].get("file_name") or "")).name
    if not file_name.lower().endswith((".jpg", ".jpeg", ".png")):
        return None, None, None
    frame_path = (capture_dir / file_name).resolve()
    if capture_dir.resolve() not in frame_path.parents or not frame_path.exists():
        return None, None, None
    body = frame_path.read_bytes()
    content_type = "image/png" if file_name.lower().endswith(".png") else "image/jpeg"
    return body, content_type, file_name
'''
new2 = '''def _read_safe_frame(capture_dir: Path, file_name: str) -> tuple[bytes | None, str | None, str | None, float]:
    file_name = Path(str(file_name or "")).name
    if not file_name.lower().endswith((".jpg", ".jpeg", ".png")):
        return None, None, None, 0.0
    frame_path = (capture_dir / file_name).resolve()
    if capture_dir.resolve() not in frame_path.parents or not frame_path.exists():
        return None, None, None, 0.0
    body = frame_path.read_bytes()
    if not body.startswith((b"\\xff\\xd8", b"\\x89PNG")):
        return None, None, None, 0.0
    content_type = "image/png" if file_name.lower().endswith(".png") else "image/jpeg"
    return body, content_type, file_name, frame_path.stat().st_mtime


def latest_cctv_frame_bytes(capture_dir: Path = CAPTURE_DIR) -> tuple[bytes | None, str | None, str | None]:
    """Read the freshest CCTV frame; avoid stale live_status after sender switches."""
    now = time.time()
    live_status = read_live_cctv_status(capture_dir)
    live_candidate = None
    if live_status and float(live_status.get("age_seconds") or 999.0) <= 2.0:
        live_candidate = _read_safe_frame(capture_dir, str(live_status.get("file_name") or ""))
    summary = list_local_capture_records(capture_dir, limit=1)
    records = summary.get("records", []) if isinstance(summary, dict) else []
    manifest_candidate = None
    if records:
        manifest_candidate = _read_safe_frame(capture_dir, str(records[0].get("file_name") or ""))
    candidates = [c for c in (live_candidate, manifest_candidate) if c and c[0] is not None]
    if not candidates:
        return None, None, None
    body, content_type, file_name, _mtime = max(candidates, key=lambda item: item[3])
    return body, content_type, file_name
'''
if old2 not in s: raise SystemExit('latest_cctv_frame_bytes block not found')
s=s.replace(old2,new2)
old3 = '''    live_latest = read_live_cctv_status(effective_capture_dir)
    latest_capture_summary = list_local_capture_records(effective_capture_dir, limit=1)
    latest_capture = latest_capture_summary.get("records", []) if isinstance(latest_capture_summary, dict) else []
    latest_record = live_latest or (latest_capture[0] if latest_capture else None)
'''
new3 = '''    live_latest = read_live_cctv_status(effective_capture_dir)
    latest_capture_summary = list_local_capture_records(effective_capture_dir, limit=1)
    latest_capture = latest_capture_summary.get("records", []) if isinstance(latest_capture_summary, dict) else []
    manifest_latest = latest_capture[0] if latest_capture else None
    latest_record = live_latest if live_latest and float(live_latest.get("age_seconds") or 999.0) <= 2.0 else manifest_latest or live_latest
'''
if old3 not in s: raise SystemExit('cctv_live_state selection block not found')
s=s.replace(old3,new3)
old4 = '''            frame_interval = 1.0 / stream_fps
            # Keep one browser stream open. Repeat the newest received 1080p frame at target fps.
            while True:
                frame, content_type, file_name = latest_cctv_frame_bytes(self.capture_dir)
                if frame is None:
                    time.sleep(frame_interval)
                    continue
                try:
                    self.wfile.write(f"--{boundary}\\r\\n".encode("ascii"))
                    self.wfile.write(f"Content-Type: {content_type}\\r\\n".encode("ascii"))
                    self.wfile.write(f"Content-Length: {len(frame)}\\r\\n".encode("ascii"))
                    self.wfile.write(f"X-ABC-Frame-Name: {file_name}\\r\\n".encode("utf-8"))
                    self.wfile.write(f"X-ABC-Target-FPS: {stream_fps}\\r\\n\\r\\n".encode("ascii"))
                    self.wfile.write(frame)
                    self.wfile.write(b"\\r\\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    break
                time.sleep(frame_interval)
'''
new4 = '''            frame_interval = 1.0 / stream_fps
            last_signature = None
            last_send_at = 0.0
            sequence = 0
            # Send only fresh/new frames at up to target fps. Avoid repeating stale frames at 30fps,
            # which makes the browser buffer old images and appear delayed/black after sender switches.
            while True:
                frame, content_type, file_name = latest_cctv_frame_bytes(self.capture_dir)
                if frame is None:
                    time.sleep(min(0.1, frame_interval))
                    continue
                signature = (file_name, len(frame), frame[:32], frame[-32:])
                now = time.time()
                if signature == last_signature and now - last_send_at < 0.5:
                    time.sleep(min(0.02, frame_interval))
                    continue
                sleep_needed = frame_interval - (now - last_send_at)
                if sleep_needed > 0:
                    time.sleep(min(sleep_needed, frame_interval))
                sequence += 1
                try:
                    self.wfile.write(f"--{boundary}\\r\\n".encode("ascii"))
                    self.wfile.write(f"Content-Type: {content_type}\\r\\n".encode("ascii"))
                    self.wfile.write(f"Content-Length: {len(frame)}\\r\\n".encode("ascii"))
                    self.wfile.write(f"X-ABC-Frame-Name: {file_name}\\r\\n".encode("utf-8"))
                    self.wfile.write(f"X-ABC-Frame-Sequence: {sequence}\\r\\n".encode("ascii"))
                    self.wfile.write(f"X-ABC-Target-FPS: {stream_fps}\\r\\n\\r\\n".encode("ascii"))
                    self.wfile.write(frame)
                    self.wfile.write(b"\\r\\n")
                    self.wfile.flush()
                    last_signature = signature
                    last_send_at = time.time()
                except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                    break
'''
if old4 not in s: raise SystemExit('stream loop block not found')
s=s.replace(old4,new4)
# UI restart on stream errors and status stale
old5 = '''      if (img.dataset.streamStarted !== '1') {{
        img.src = `/api/cctv/stream.mjpg?fps=30&t=${{Date.now()}}`;
        img.dataset.streamStarted = '1';
      }}
'''
new5 = '''      if (img.dataset.streamStarted !== '1') {{
        img.src = `/api/cctv/stream.mjpg?fps=30&t=${{Date.now()}}`;
        img.dataset.streamStarted = '1';
        img.onerror = () => {{ img.dataset.streamStarted = '0'; setTimeout(refreshCctvLive, 500); }};
      }}
'''
if old5 in s:
    s=s.replace(old5,new5)
p.write_text(s)
