#!/usr/bin/env python3
"""Dedicated C920 1920x1080@30 binary-frame sender for ABC ROAD CCTV.

Optimized fallback/final candidate: sends JPEG bytes directly to the server with
parallel binary POSTs. This avoids JSON/base64 overhead while keeping the AWS
server pull-free, which fits a laptop behind NAT/firewall.
"""
from __future__ import annotations

import argparse
import http.client
import json
import subprocess
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote


def build_ffmpeg_cmd(args):
    cmd = [args.ffmpeg_cmd, '-hide_banner', '-loglevel', 'warning', '-f', 'dshow', '-vcodec', 'mjpeg', '-video_size', f'{args.width}x{args.height}', '-framerate', str(args.fps), '-i', f'video={args.windows_device_name}', '-an']
    if args.copy_camera_mjpeg:
        cmd += ['-c:v', 'copy']
    else:
        cmd += ['-q:v', str(args.jpeg_quality), '-vcodec', 'mjpeg']
    return cmd + ['-f', 'image2pipe', '-']


def iter_jpeg_frames(stream):
    buf = bytearray()
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            start = buf.find(b'\xff\xd8')
            if start < 0:
                if len(buf) > 1024 * 1024:
                    del buf[:-2]
                break
            end = buf.find(b'\xff\xd9', start + 2)
            if end < 0:
                if start > 0:
                    del buf[:start]
                break
            frame = bytes(buf[start:end+2])
            del buf[:end+2]
            yield frame


def post_frame(args, frame: bytes, frame_number: int, started_at: float):
    query = f'camera_id={quote(args.camera_id)}&name={quote(args.name)}&location={quote(args.location)}&frame={frame_number}&started_at={started_at}'
    conn = http.client.HTTPConnection(args.server_host, args.server_port, timeout=args.timeout)
    conn.request('POST', f'/api/cctv/frame-binary?{query}', body=frame, headers={'Content-Type': 'image/jpeg', 'Content-Length': str(len(frame))})
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    if resp.status != 200:
        raise RuntimeError(f'HTTP {resp.status}: {data[:200]!r}')
    return json.loads(data.decode('utf-8'))


def write_status(path: Path, status: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--server-host', default='32.192.196.129')
    ap.add_argument('--server-port', type=int, default=9620)
    ap.add_argument('--camera-id', default='c920-laptop-usb')
    ap.add_argument('--name', default='Logitech C920 노트북 USB 카메라')
    ap.add_argument('--location', default='현재 노트북 USB')
    ap.add_argument('--windows-device-name', default='HD Pro Webcam C920')
    ap.add_argument('--ffmpeg-cmd', default='ffmpeg.exe')
    ap.add_argument('--width', type=int, default=1920)
    ap.add_argument('--height', type=int, default=1080)
    ap.add_argument('--fps', type=int, default=30)
    ap.add_argument('--copy-camera-mjpeg', action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument('--jpeg-quality', type=int, default=10)
    ap.add_argument('--workers', type=int, default=32)
    ap.add_argument('--max-inflight', type=int, default=64)
    ap.add_argument('--max-frames', type=int, default=0)
    ap.add_argument('--status-every', type=int, default=30)
    ap.add_argument('--timeout', type=float, default=5.0)
    ap.add_argument('--status-file', default='runtime/c920_binary_sender_status.json')
    args = ap.parse_args()

    proc = subprocess.Popen(build_ffmpeg_cmd(args), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert proc.stdout is not None
    started_at = time.time()
    captured = uploaded = errors = dropped = 0
    last_error = None
    last_frame_bytes = 0
    inflight = set()
    status_path = Path(args.status_file)
    print(f'c920 binary sender started pid={proc.pid} target={args.width}x{args.height}@{args.fps} workers={args.workers} copy={args.copy_camera_mjpeg}', flush=True)

    def finish(done):
        nonlocal uploaded, errors, last_error
        ok = 0
        for fut in done:
            try:
                result = fut.result()
                if result.get('uploaded'):
                    uploaded += 1
                    ok += 1
                    last_error = None
                else:
                    errors += 1
                    last_error = 'not_uploaded'
            except Exception as exc:
                errors += 1
                last_error = f'{type(exc).__name__}: {exc}'
        return ok

    def status():
        elapsed = max(0.001, time.time() - started_at)
        return {
            'updated_at': datetime.now(timezone.utc).isoformat(),
            'state': 'running',
            'mode': 'binary_frame_upload',
            'target': {'width': args.width, 'height': args.height, 'fps': args.fps},
            'captured_frames': captured,
            'uploaded_frames': uploaded,
            'upload_errors': errors,
            'dropped_frames': dropped,
            'inflight': len(inflight),
            'effective_capture_fps': round(captured / elapsed, 2),
            'effective_upload_fps': round(uploaded / elapsed, 2),
            'last_frame_bytes': last_frame_bytes,
            'last_error': last_error,
            'camera_id': args.camera_id,
        }

    try:
        with ThreadPoolExecutor(max_workers=max(1,args.workers)) as pool:
            for frame in iter_jpeg_frames(proc.stdout):
                captured += 1
                last_frame_bytes = len(frame)
                if len(inflight) >= max(1,args.max_inflight):
                    done, inflight = wait(inflight, timeout=0, return_when=FIRST_COMPLETED)
                    finish(done)
                if len(inflight) >= max(1,args.max_inflight):
                    dropped += 1
                else:
                    inflight.add(pool.submit(post_frame, args, frame, captured, started_at))
                done, inflight = wait(inflight, timeout=0, return_when=FIRST_COMPLETED)
                finish(done)
                if captured == 1 or captured % max(1,args.status_every) == 0:
                    st = status(); write_status(status_path, st); print(json.dumps(st, ensure_ascii=False), flush=True)
                if args.max_frames and captured >= args.max_frames:
                    break
            done, _ = wait(inflight, timeout=10)
            finish(done)
            st = status(); write_status(status_path, st); print(json.dumps(st, ensure_ascii=False), flush=True)
    finally:
        proc.terminate()
        try: proc.wait(timeout=3)
        except subprocess.TimeoutExpired: proc.kill()
    return 0 if errors == 0 else 2


if __name__ == '__main__':
    raise SystemExit(main())
