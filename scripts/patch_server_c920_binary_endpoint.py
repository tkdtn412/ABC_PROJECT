from pathlib import Path
p=Path('app/server.py')
s=p.read_text()
s=s.replace('if path == "/api/cctv/mjpeg-upload":\n            payload = {}', 'if path in {"/api/cctv/mjpeg-upload", "/api/cctv/frame-binary"}:\n            payload = {}')
marker='        elif path == "/api/cctv/mjpeg-upload":\n'
if 'elif path == "/api/cctv/frame-binary"' not in s:
    route='''        elif path == "/api/cctv/frame-binary":
            camera_id = str(params.get("camera_id", [C920_CAMERA_ID])[0] or C920_CAMERA_ID).strip()[:80] or C920_CAMERA_ID
            name = str(params.get("name", [C920_CAMERA_NAME])[0] or C920_CAMERA_NAME)[:120]
            location = str(params.get("location", [C920_CAMERA_LOCATION])[0] or C920_CAMERA_LOCATION)[:160]
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                self.send_json({"error": "invalid_content_length"}, status=400)
                return
            if length <= 0 or length > 8 * 1024 * 1024:
                self.send_json({"error": "invalid_frame_size", "max_bytes": 8 * 1024 * 1024}, status=400)
                return
            frame_bytes = self.rfile.read(length)
            frame_number = _bounded_int(params.get("frame", ["1"])[0], minimum=1, maximum=10_000_000) or 1
            stream_started_at = _bounded_float(params.get("started_at", [str(time.time())])[0], minimum=0.0, maximum=time.time() + 3600) or time.time()
            try:
                live_status = save_live_cctv_frame(camera_id, frame_bytes, frame_count=frame_number, started_at=stream_started_at)
            except ValueError as exc:
                self.send_json({"error": str(exc)}, status=400)
                return
            camera = update_camera_heartbeat(self.db_path, camera_id=camera_id, status="online")
            if camera is None:
                camera = upsert_camera(self.db_path, camera_id=camera_id, name=name, location=location, status="online")
                camera = update_camera_heartbeat(self.db_path, camera_id=camera_id, status="online") or camera
            if frame_number == 1 or frame_number % 30 == 0:
                report = sanitize_probe_report({"source": "binary_frame_upload", "probe": {"available": True, "backend": "binary_frame_upload"}, "capture": {"available": True, "captured": True, "frame_saved": True, "backend": "binary_frame_upload", "file_name": live_status.get("file_name"), "size_bytes": live_status.get("size_bytes")}})
                update_camera_settings(self.db_path, camera_id=camera_id, settings={"last_probe": report})
                record_camera_heartbeat(self.db_path, camera_id=camera_id, status="online", available=True, source="binary_frame_upload", metadata=sanitize_heartbeat_metadata({"source": "binary_frame_upload", "capture": report.get("capture"), "received_fps": live_status.get("received_fps")}))
            self.send_json({"uploaded": True, "frame": live_status, "policy": {"actual_frame_pixels_stored_on_server": True, "latest_frame_only": True, "api_response_contains_pixels": False}})
'''
    if marker not in s:
        raise SystemExit('mjpeg marker not found')
    s=s.replace(marker, route+marker)
p.write_text(s)
