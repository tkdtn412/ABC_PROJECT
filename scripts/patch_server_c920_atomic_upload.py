from pathlib import Path
p=Path('app/server.py')
s=p.read_text()
old='''    frame_path = (safe_dir / file_name).resolve()
    if safe_dir not in frame_path.parents:
        raise ValueError("invalid_file_name")
    frame_path.write_bytes(frame_bytes)
    captured_at = str(payload.get("captured_at") or utc_now())
    width, height = image_dimensions_from_bytes(frame_bytes, content_type)
'''
new='''    frame_path = (safe_dir / file_name).resolve()
    if safe_dir not in frame_path.parents:
        raise ValueError("invalid_file_name")
    tmp_path = frame_path.with_name(f".{frame_path.name}.upload.{time.time_ns()}.tmp")
    tmp_path.write_bytes(frame_bytes)
    tmp_path.replace(frame_path)
    captured_at = str(payload.get("captured_at") or utc_now())
    width, height = image_dimensions_from_bytes(frame_bytes, content_type)
'''
if old not in s: raise SystemExit('upload write block not found')
s=s.replace(old,new,1)
old2='''    record["frame_quality"] = frame_quality_summary(record)
    manifest_path = safe_dir / "capture_manifest.jsonl"
'''
new2='''    record["frame_quality"] = frame_quality_summary(record)
    # When the sender uses a stable *_live.jpg name, keep live_status in sync so
    # /cctv-live does not prefer stale metadata from an older sender.
    if frame_path.name.endswith("_live.jpg"):
        live_status = {
            "camera_id": camera_id,
            "captured_at": captured_at,
            "file_name": frame_path.name,
            "size_bytes": record["size_bytes"],
            "frame_count": int(payload.get("frame_count") or 0),
            "received_fps": float(payload.get("fps") or payload.get("received_fps") or 0.0),
            "target": {"width": C920_TARGET_WIDTH, "height": C920_TARGET_HEIGHT, "fps": C920_TARGET_FPS},
            "source": "frame_upload",
        }
        status_path = safe_dir / "live_status.json"
        tmp_status_path = status_path.with_name(f".{status_path.name}.upload.{time.time_ns()}.tmp")
        tmp_status_path.write_text(json.dumps(live_status, ensure_ascii=False, sort_keys=True) + "\\n", encoding="utf-8")
        tmp_status_path.replace(status_path)
    manifest_path = safe_dir / "capture_manifest.jsonl"
'''
if old2 not in s: raise SystemExit('manifest marker not found')
s=s.replace(old2,new2,1)
p.write_text(s)
