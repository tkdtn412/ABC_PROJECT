#!/usr/bin/env python3
"""Safe notebook-side command polling agent for ABC ROAD CCTV.

Allow-listed control loop only. It polls the CPU dashboard for node-agent
commands, supervises the local camera sender process, posts command results and
heartbeats, and never stores raw video.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SENDER = ROOT / "tools" / "camera_sender" / "abc_camera_sender.py"
RUNTIME = ROOT / "runtime"
RUNTIME.mkdir(exist_ok=True)
PID_PATH = RUNTIME / "abc_camera_sender.pid"
CONFIG_PATH = RUNTIME / "abc_notebook_agent_config.json"
DOWNLOAD_PATH = RUNTIME / "abc_camera_sender.download.py"
LOG_PATH = RUNTIME / "abc_camera_sender.log"
AGENT_LOG_PATH = RUNTIME / "abc_notebook_agent.log"
RAW_VIDEO_STORAGE_ENABLED = False
AGENT_VERSION = "local-safe-agent-2026-07-02"
ALLOWED = {
    "start_sender",
    "stop_sender",
    "restart_sender",
    "status_check",
    "set_gpu_ingest_url",
    "check_sender_update",
    "download_sender_update",
    "apply_sender_update",
    "rollback_sender",
}

DEFAULT_CONFIG = {
    # 기본 CPU 서버 주소. 리전/서버 이전 시 ABC_CPU_BASE_URL 환경변수 한 줄로 덮는다(아래 참조).
    "cpu_base_url": os.getenv("ABC_CPU_BASE_URL", "http://3.34.177.26:8001"),
    "node_id": "laptop-c920-node",
    "sender_node_id": "camera-notebook",
    "camera_id": "1",
    "camera_label": "HD Pro Webcam C920",
    "ffmpeg_device": "HD Pro Webcam C920",
    "host": "0.0.0.0",
    "port": 8765,
    "width": 1920,
    "height": 1080,
    "camera_fps": 30.0,
    "preview_fps": 30.0,
    "jpeg_quality": 80,
    "telemetry_interval": 5.0,
    "push_fps": 15.0,
    "transport": "webrtc",
    "webrtc_room_id": "1",
    "webrtc_signaling_url": "",  # 비우면 cpu_base_url에서 파생(호스트 중복 제거)
    "gpu_ingest_url": "",
    "debug_mjpeg_fallback": False,
}


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    with AGENT_LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception as exc:
            log(f"config_load_error {exc}")
    # 서버/리전 이전을 env 한 줄로: ABC_CPU_BASE_URL 이 있으면 CPU 호스트를 덮고
    # 파생 URL(webrtc)도 함께 갱신한다.
    env_base = os.getenv("ABC_CPU_BASE_URL")
    if env_base:
        cfg["cpu_base_url"] = env_base
        cfg["webrtc_signaling_url"] = ""
    # webrtc_signaling_url 미설정 시 cpu_base_url 에서 파생(호스트 하드코딩 중복 제거)
    if not cfg.get("webrtc_signaling_url"):
        cfg["webrtc_signaling_url"] = urllib.parse.urljoin(
            str(cfg["cpu_base_url"]).rstrip("/") + "/", "api/webrtc/camera-offer"
        )
    save_config(cfg)
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    cfg["raw_video_storage_enabled"] = False
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def sha256_path(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def http_json(url: str, payload: dict[str, Any] | None = None, timeout: float = 5.0) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST" if payload is not None else "GET")
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    with urllib.request.urlopen(req, timeout=timeout) as res:
        raw = res.read()
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8"))


def sender_pid() -> int | None:
    try:
        pid = int(PID_PATH.read_text().strip())
    except Exception:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return pid
    return pid


def find_ffmpeg_pid() -> int | None:
    try:
        out = subprocess.check_output(["ps", "-eo", "pid,cmd"], text=True, timeout=3)
    except Exception:
        return None
    for line in out.splitlines():
        if "ffmpeg.exe" in line and "HD Pro Webcam C920" in line and "abc_camera_sender.py" not in line:
            try:
                return int(line.strip().split(None, 1)[0])
            except Exception:
                pass
    return None


def local_status(timeout: float = 2.0) -> dict[str, Any]:
    cfg = load_config()
    url = f"http://127.0.0.1:{int(cfg['port'])}/status.json"
    try:
        data = http_json(url, timeout=timeout)
        if isinstance(data, dict):
            return data
    except Exception as exc:
        return {"ok": False, "message": f"local_status_error: {exc}", "raw_video_storage_enabled": False}
    return {"ok": False, "message": "local_status_invalid", "raw_video_storage_enabled": False}


def build_sender_command(cfg: dict[str, Any]) -> list[str]:
    cmd = [
        sys.executable,
        str(SENDER),
        "--capture-engine", "ffmpeg",
        "--ffmpeg-bin", "ffmpeg.exe",
        "--ffmpeg-device", str(cfg["ffmpeg_device"]),
        "--host", str(cfg["host"]),
        "--port", str(int(cfg["port"])),
        "--width", str(int(cfg["width"])),
        "--height", str(int(cfg["height"])),
        "--camera-fps", str(float(cfg["camera_fps"])),
        "--preview-fps", str(float(cfg["preview_fps"])),
        "--jpeg-quality", str(int(cfg["jpeg_quality"])),
        "--telemetry-url", urllib.parse.urljoin(str(cfg["cpu_base_url"]).rstrip("/") + "/", "api/camera-sender/telemetry"),
        "--telemetry-interval", str(float(cfg["telemetry_interval"])),
        "--node-id", str(cfg["sender_node_id"]),
        "--camera-id", str(cfg["camera_id"]),
        "--camera-label", str(cfg["camera_label"]),
        "--push-fps", str(float(cfg.get("push_fps", 15.0))),
        "--transport", str(cfg.get("transport") or "webrtc"),
        "--webrtc-room-id", str(cfg.get("webrtc_room_id") or cfg["camera_id"]),
        "--webrtc-signaling-url", str(cfg.get("webrtc_signaling_url") or ""),
    ]
    if cfg.get("debug_mjpeg_fallback"):
        cmd.append("--debug-mjpeg-fallback")
        if cfg.get("gpu_ingest_url"):
            cmd += ["--gpu-ingest-url", str(cfg["gpu_ingest_url"]), "--push-fps", "5"]
    return cmd


def stop_sender() -> dict[str, Any]:
    pid = sender_pid()
    if not pid:
        return {"ok": True, "message": "sender_not_running", "sender_pid": None}
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(20):
            time.sleep(0.2)
            if not sender_pid():
                break
        if sender_pid():
            os.kill(pid, signal.SIGKILL)
    except Exception as exc:
        return {"ok": False, "message": f"stop_error: {exc}", "sender_pid": pid}
    try:
        PID_PATH.unlink(missing_ok=True)
    except Exception:
        pass
    return {"ok": True, "message": "sender_stopped", "sender_pid": pid}


def start_sender(force: bool = False) -> dict[str, Any]:
    cfg = load_config()
    existing = sender_pid()
    if existing and not force:
        st = local_status()
        return {"ok": True, "message": "sender_already_running", "sender_pid": existing, **summarize_status(st)}
    if existing and force:
        stop_sender()
    cmd = build_sender_command(cfg)
    LOG_PATH.parent.mkdir(exist_ok=True)
    logf = LOG_PATH.open("ab")
    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
    PID_PATH.write_text(str(proc.pid), encoding="utf-8")
    time.sleep(3)
    st1 = local_status(timeout=3.0)
    frames1 = int(st1.get("frames") or 0)
    time.sleep(3)
    st2 = local_status(timeout=3.0)
    frames2 = int(st2.get("frames") or 0)
    ok = bool(st2.get("ok")) and frames2 > frames1
    msg = "sender_started_verified" if ok else f"sender_started_but_not_verified: {st2.get('message')} frames {frames1}->{frames2}"
    return {"ok": ok, "message": msg, "sender_pid": proc.pid, "ffmpeg_pid": find_ffmpeg_pid(), **summarize_status(st2)}


def summarize_status(st: dict[str, Any]) -> dict[str, Any]:
    return {
        "fps": st.get("fps"),
        "frames": st.get("frames"),
        "gpu_push_enabled": st.get("gpu_push_enabled"),
        "last_gpu_push_ok": st.get("last_gpu_push_ok"),
        "last_gpu_push_message": st.get("last_gpu_push_message"),
        "active_sender_command": " ".join(build_sender_command(load_config())),
    }


def check_update(cfg: dict[str, Any]) -> dict[str, Any]:
    manifest_url = urllib.parse.urljoin(str(cfg["cpu_base_url"]).rstrip("/") + "/", "api/node-agent/camera-sender-update-manifest")
    manifest = http_json(manifest_url)
    current = sha256_path(SENDER) if SENDER.exists() else ""
    return {
        "ok": True,
        "message": "update_available" if manifest.get("sha256") != current else "sender_up_to_date",
        "sender_sha256": current,
        "agent_sha256": sha256_path(Path(__file__)),
        "manifest_sha256": manifest.get("sha256"),
    }


def download_update(cfg: dict[str, Any]) -> dict[str, Any]:
    manifest = http_json(urllib.parse.urljoin(str(cfg["cpu_base_url"]).rstrip("/") + "/", "api/node-agent/camera-sender-update-manifest"))
    url = urllib.parse.urljoin(str(cfg["cpu_base_url"]).rstrip("/") + "/", str(manifest.get("download_url") or ""))
    with urllib.request.urlopen(url, timeout=10) as res:
        raw = res.read()
    DOWNLOAD_PATH.write_bytes(raw)
    got = sha256_path(DOWNLOAD_PATH)
    ok = bool(manifest.get("sha256")) and got == manifest.get("sha256")
    return {"ok": ok, "message": "download_verified" if ok else "download_hash_mismatch", "sender_sha256": got}


def apply_update(cfg: dict[str, Any]) -> dict[str, Any]:
    if not DOWNLOAD_PATH.exists():
        dl = download_update(cfg)
        if not dl.get("ok"):
            return dl
    new_hash = sha256_path(DOWNLOAD_PATH)
    old_hash = sha256_path(SENDER) if SENDER.exists() else ""
    if new_hash == old_hash:
        return {"ok": True, "message": "already_applied", "sender_sha256": old_hash}
    backup = SENDER.with_suffix(".py.bak")
    backup.write_bytes(SENDER.read_bytes())
    SENDER.write_bytes(DOWNLOAD_PATH.read_bytes())
    return {"ok": True, "message": "applied_sender_update", "sender_sha256": sha256_path(SENDER)}


def handle_command(command: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config()
    name = str(command.get("command") or "")
    args = command.get("args") if isinstance(command.get("args"), dict) else {}
    if name not in ALLOWED:
        return {"ok": False, "message": "command_not_allowed"}
    if name == "set_gpu_ingest_url":
        url = str(args.get("gpu_ingest_url") or args.get("url") or command.get("gpu_ingest_url") or "")
        if url and not url.startswith(("http://", "https://")):
            return {"ok": False, "message": "invalid_gpu_ingest_url"}
        cfg["gpu_ingest_url"] = url
        # Keep current final transport unless CPU explicitly asks debug fallback later.
        save_config(cfg)
        return {"ok": True, "message": "gpu_ingest_url_saved; restart_sender_required", **summarize_status(local_status())}
    if name == "status_check":
        st = local_status()
        pid = sender_pid()
        return {"ok": bool(st.get("ok")) and bool(pid), "message": str(st.get("message") or "status"), "sender_pid": pid, "ffmpeg_pid": find_ffmpeg_pid(), **summarize_status(st)}
    if name == "start_sender":
        return start_sender(force=False)
    if name == "stop_sender":
        return stop_sender()
    if name == "restart_sender":
        return start_sender(force=True)
    if name == "check_sender_update":
        return check_update(cfg)
    if name == "download_sender_update":
        return download_update(cfg)
    if name == "apply_sender_update":
        return apply_update(cfg)
    if name == "rollback_sender":
        backup = SENDER.with_suffix(".py.bak")
        if not backup.exists():
            return {"ok": False, "message": "rollback_backup_missing"}
        SENDER.write_bytes(backup.read_bytes())
        return {"ok": True, "message": "rollback_applied", "sender_sha256": sha256_path(SENDER)}
    return {"ok": False, "message": "unhandled_command"}


def post_result(cfg: dict[str, Any], command_id: str, result: dict[str, Any]) -> None:
    payload = {"command_id": command_id, "raw_video_storage_enabled": False, **result}
    url = urllib.parse.urljoin(str(cfg["cpu_base_url"]).rstrip("/") + "/", "api/node-agent/result")
    http_json(url, payload=payload, timeout=5)


def post_heartbeat(cfg: dict[str, Any], last: dict[str, Any] | None = None) -> None:
    pid = sender_pid()
    payload = {
        "node_id": cfg["node_id"],
        "agent_ok": True,
        "agent_version": AGENT_VERSION,
        "sender_running": bool(pid),
        "sender_pid": pid,
        "ffmpeg_pid": find_ffmpeg_pid(),
        "last_poll_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "sender_sha256": sha256_path(SENDER) if SENDER.exists() else "",
        "agent_sha256": sha256_path(Path(__file__)),
        "agent_config_sha256": sha256_path(CONFIG_PATH) if CONFIG_PATH.exists() else "",
        "active_sender_command": " ".join(build_sender_command(cfg)),
        "raw_video_storage_enabled": False,
    }
    if last:
        payload.update(last)
    url = urllib.parse.urljoin(str(cfg["cpu_base_url"]).rstrip("/") + "/", "api/node-agent/heartbeat")
    http_json(url, payload=payload, timeout=5)


def run_agent() -> None:
    cfg = load_config()
    log(f"agent_start version={AGENT_VERSION} node_id={cfg['node_id']}")
    last_hb = 0.0
    last_info: dict[str, Any] = {}
    while True:
        cfg = load_config()
        now = time.time()
        try:
            poll_url = urllib.parse.urljoin(str(cfg["cpu_base_url"]).rstrip("/") + "/", f"api/node-agent/poll?node_id={urllib.parse.quote(str(cfg['node_id']))}")
            p = http_json(poll_url, timeout=5)
            if p.get("has_command") and isinstance(p.get("command"), dict):
                cmd = p["command"]
                cid = str(cmd.get("id") or "")
                cname = str(cmd.get("command") or "")
                log(f"command_received id={cid} command={cname}")
                result = handle_command(cmd)
                last_info = {"last_command_id": cid, "last_command_status": "completed" if result.get("ok") else "failed"}
                try:
                    post_result(cfg, cid, result)
                    log(f"command_result id={cid} ok={result.get('ok')} message={result.get('message')}")
                except Exception as exc:
                    log(f"result_post_error id={cid} error={exc}")
            if now - last_hb >= 5:
                post_heartbeat(cfg, last_info)
                last_hb = now
        except Exception as exc:
            log(f"agent_loop_error {type(exc).__name__}: {exc}")
            try:
                post_heartbeat(cfg, {"last_command_status": "agent_loop_error"})
            except Exception:
                pass
            time.sleep(5)
        time.sleep(2)


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run_agent")
    sub.add_parser("start_sender")
    sub.add_parser("restart_sender")
    sub.add_parser("stop_sender")
    sub.add_parser("status_check")
    args = ap.parse_args()
    if args.cmd == "run_agent":
        run_agent(); return 0
    if args.cmd == "start_sender":
        print(json.dumps(start_sender(False), ensure_ascii=False, indent=2)); return 0
    if args.cmd == "restart_sender":
        print(json.dumps(start_sender(True), ensure_ascii=False, indent=2)); return 0
    if args.cmd == "stop_sender":
        print(json.dumps(stop_sender(), ensure_ascii=False, indent=2)); return 0
    if args.cmd == "status_check":
        print(json.dumps(handle_command({"command": "status_check"}), ensure_ascii=False, indent=2)); return 0
    ap.print_help()
    return 2

if __name__ == "__main__":
    raise SystemExit(main())
