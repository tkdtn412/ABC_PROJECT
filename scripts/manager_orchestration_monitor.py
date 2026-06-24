#!/usr/bin/env python3
"""Server-manager orchestration monitor for ABC Road CCTV.

Runs on the background server. It observes server + camera sender state and
refreshes runtime control files for execution-only edge nodes.
"""
from __future__ import annotations

import json
import os
import signal
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
STATUS_PATH = RUNTIME / "manager_orchestration_status.json"
SENDER_CONTROL_PATH = RUNTIME / "c920_sender_control.json"
LOG_PATH = ROOT / "logs" / "manager_orchestration_monitor.log"
LIVE_STATE_URL = "http://127.0.0.1:9620/api/cctv/live-state"
HEALTH_URL = "http://127.0.0.1:9620/api/health"
STREAM_URL = "http://127.0.0.1:9620/api/cctv/stream.mjpg?fps=30"
TARGET = {
    "width": 1920,
    "height": 1080,
    "fps": 30,
    "min_accepted_fps": 29.0,
    "max_latency_ms": 100,
    "duplicate_count": 0,
    "consecutive_required": 3,
}
CONTROL_REFRESH_MIN_SECONDS = 120.0

running = True


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_json_url(url: str, timeout: float = 8.0) -> tuple[dict[str, Any] | None, str | None]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "replace")), None
    except Exception as exc:  # noqa: BLE001 - status file needs plain reason
        return None, f"{type(exc).__name__}: {exc}"


def measure_stream(seconds: float = 3.0) -> dict[str, Any]:
    import re

    start = time.time()
    data = b""
    try:
        with urllib.request.urlopen(STREAM_URL, timeout=seconds + 5) as response:
            while time.time() - start < seconds:
                chunk = response.read(65536)
                if not chunk:
                    break
                data += chunk
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "elapsed_seconds": round(time.time() - start, 2)}
    elapsed = max(time.time() - start, 0.001)
    ids = [int(x) for x in re.findall(br"X-ABC-Frame-ID: (\d+)", data)]
    latencies = [int(x) for x in re.findall(br"X-ABC-Latency-MS: (\d+)", data)]
    display_count_fps = round(len(ids) / elapsed, 2)
    display_frame_id_delta_fps = round(max(0, ids[-1] - ids[0]) / elapsed, 2) if len(ids) >= 2 else 0.0
    return {
        "ok": True,
        "elapsed_seconds": round(elapsed, 2),
        "bytes": len(data),
        "frames": len(ids),
        "unique_frames": len(set(ids)),
        "display_fps": max(display_count_fps, display_frame_id_delta_fps),
        "display_count_fps": display_count_fps,
        "display_frame_id_delta_fps": display_frame_id_delta_fps,
        "duplicate_count": len(ids) - len(set(ids)),
        "avg_latency_ms": round(statistics.mean(latencies), 1) if latencies else None,
        "max_latency_ms": max(latencies) if latencies else None,
        "last_frame_ids": ids[-5:],
    }


def parse_iso_epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def refresh_sender_control(reason: str) -> dict[str, Any]:
    existing: dict[str, Any] = {}
    try:
        loaded = json.loads(SENDER_CONTROL_PATH.read_text(encoding="utf-8"))
        existing = loaded if isinstance(loaded, dict) else {}
    except Exception:
        existing = {}
    issued_epoch = parse_iso_epoch(str(existing.get("issued_at") or "")) if existing else None
    age_seconds = None if issued_epoch is None else max(0.0, time.time() - issued_epoch)
    if existing and age_seconds is not None and age_seconds < CONTROL_REFRESH_MIN_SECONDS and "sender_mode" not in reason and "c920_frame_uploader" not in reason:
        suppressed = dict(existing)
        suppressed["last_observed_reason"] = reason
        suppressed["refresh_suppressed"] = True
        suppressed["refresh_suppressed_reason"] = "same camera gate failure; avoid notebook sender restart storm"
        suppressed["refresh_suppressed_age_seconds"] = round(age_seconds, 1)
        suppressed["restart_cooldown_seconds"] = CONTROL_REFRESH_MIN_SECONDS
        return suppressed
    control = {
        "action": "start_sender",
        "command": "start_camera_loop",
        "sender_action": "switch_to_raw_or_binary_sender_for_min_29fps",
        "issued_by": "background-server-manager",
        "issued_at": now_iso(),
        "reason": reason,
        "authority_policy": "server_edits_and_github_handoff_only; notebook_gpu_sender_nodes_execute_only",
        "width": TARGET["width"],
        "height": TARGET["height"],
        "fps": TARGET["fps"],
        "copy_camera_mjpeg": True,
        "execute_sender_requested": True,
        "receiver_execute_sender_required": True,
        "receiver_required_mode": "run existing scripts/c920_stream_sender.py directly; single long-lived /api/cctv/mjpeg-upload connection; ACK-only mode is insufficient",
        "supervision_required": True,
        "supervision_interval_seconds": 30,
        "restart_cooldown_seconds": CONTROL_REFRESH_MIN_SECONDS,
        "restart_policy": "do_not_restart_existing_sender_on_every_fps_miss; report status while cooldown is active",
        "expected_sender_status_file": "runtime/c920_stream_sender_status.json",
        "required_sender_ack_sources": [
            "command_ack: direct c920_stream_sender start requested",
            "sender_start_ack: c920_stream_sender process started",
            "sender_status: c920_stream_sender running and streaming /api/cctv/mjpeg-upload",
        ],
        "execution_mode": "direct_raw_mjpeg_stream_sender_start",
        "required_sender": "scripts/c920_stream_sender.py",
        "fallback_sender": "scripts/c920_binary_sender.py",
        "forbidden_sender": "scripts/c920_frame_uploader.py",
        "required_ingest_path": "/api/cctv/mjpeg-upload",
        "fallback_ingest_path": "/api/cctv/frame-binary",
        "http_control_endpoint": "http://54.87.186.216:9620/api/cctv/sender-control",
        "http_control_alias": "http://54.87.186.216:9620/api/c920/sender-control",
        "control_transport_policy": "HTTP pull is primary when SSH 22 is blocked; SSH is optional only",
        "sender_args": {
            "server_host": "54.87.186.216",
            "server_port": 9620,
            "camera_id": "c920-laptop-usb",
            "width": TARGET["width"],
            "height": TARGET["height"],
            "fps": TARGET["fps"],
            "windows_device_name": "HD Pro Webcam C920",
            "copy_camera_mjpeg": True,
        },
        "stop_old_sender": "stop c920_frame_uploader.py first; do not use per-frame JSON/base64 for the >=29fps gate. Start scripts/c920_stream_sender.py on /api/cctv/mjpeg-upload. If raw stream cannot run, start scripts/c920_binary_sender.py with --workers 1 --max-inflight 1 on /api/cctv/frame-binary.",
        "ack_required": True,
        "ack_when": "immediately_after_command_received_before_restart",
        "ack_endpoint": "/api/cameras/heartbeat",
        "ack_method": "POST",
        "ack_payload_example": {
            "camera_id": "c920-laptop-usb",
            "status": "online",
            "metadata": {
                "source": "command_ack: direct c920_stream_sender start requested",
                "available": True,
                "privacy": "metadata_only_no_frame_storage",
            },
        },
        "ack_message_ko": "명령 수신 즉시 짧은 확인 메시지(command_ack: direct c920_stream_sender start requested)를 /api/cameras/heartbeat 로 보내고, 곧바로 scripts/c920_stream_sender.py를 실행하세요.",
        "operator_instruction_ko": (
            "대시보드에서 0~1초 단위 이전 프레임/미세 정지가 관측되었습니다. "
            "원인은 병렬/순차 per-frame JSON/base64 POST가 서버에 지연 backlog를 만들고, 재시작 시 frame_id가 리셋되어 최신 캐시 반영을 방해하는 구조입니다. "
            "기존 c920_frame_uploader.py는 중지하고 scripts/c920_stream_sender.py를 54.87.186.216:9620 대상으로 실행해 /api/cctv/mjpeg-upload 단일 raw MJPEG 연결로 전환하세요. "
            "raw stream이 실패할 때만 scripts/c920_binary_sender.py --workers 1 --max-inflight 1 fallback을 사용하고, c920_frame_uploader.py로 되돌아가지 마세요. "
            "노트북은 코드 수정 없이 실행만 합니다. 최소 통과선은 1920x1080, 29fps 이상 유지, 중복 0, out_of_order 0, 지연 100ms 이하입니다."
        ),
    }
    write_json(SENDER_CONTROL_PATH, control)
    return control


def evaluate(live: dict[str, Any] | None, stream: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not live:
        return False, ["live-state unavailable"]
    camera = live.get("camera") or {}
    latest = live.get("latest_capture") or {}
    metrics = live.get("live_metrics") or {}
    health = camera.get("health") or {}
    latest_source = str(latest.get("source") or "")
    if latest_source == "frame_upload" and (metrics.get("actual_ingress_fps") or 0) < TARGET["min_accepted_fps"]:
        reasons.append("sender_mode c920_frame_uploader/frame_upload below_min_29fps_path")
    if health.get("is_stale"):
        reasons.append("camera stale")
    if (metrics.get("actual_ingress_fps") or 0) < TARGET["min_accepted_fps"]:
        reasons.append(f"ingress_fps {metrics.get('actual_ingress_fps')}")
    if latest.get("width") != TARGET["width"] or latest.get("height") != TARGET["height"]:
        reasons.append(f"resolution {latest.get('width')}x{latest.get('height')}")
    if (metrics.get("duplicate_count") or 0) != 0:
        reasons.append(f"ingress duplicate {metrics.get('duplicate_count')}")
    if (metrics.get("out_of_order_count") or 0) != 0:
        reasons.append(f"ingress out_of_order {metrics.get('out_of_order_count')}")
    if not stream.get("ok"):
        reasons.append(f"stream {stream.get('error')}")
    else:
        if (stream.get("display_fps") or 0) < TARGET["min_accepted_fps"]:
            reasons.append(f"display_fps {stream.get('display_fps')}")
        if (stream.get("duplicate_count") or 0) != 0:
            reasons.append(f"display duplicate {stream.get('duplicate_count')}")
        max_latency = stream.get("max_latency_ms")
        if max_latency is None or max_latency > TARGET["max_latency_ms"]:
            reasons.append(f"latency_ms {max_latency}")
    return not reasons, reasons


def handle_signal(signum, frame):  # noqa: ANN001, ARG001
    global running
    running = False


def main() -> int:
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    consecutive = 0
    refresh_sender_control("monitor_started_camera_target_loop_pending")
    while running:
        health, health_error = load_json_url(HEALTH_URL, timeout=5)
        live, live_error = load_json_url(LIVE_STATE_URL, timeout=8)
        stream = measure_stream(3.0)
        ok, reasons = evaluate(live, stream)
        consecutive = consecutive + 1 if ok else 0
        if not ok:
            control = refresh_sender_control("; ".join(reasons[:6]) or "camera_target_pending")
            work_state = "camera_target_loop_waiting"
        else:
            control = json.loads(SENDER_CONTROL_PATH.read_text(encoding="utf-8")) if SENDER_CONTROL_PATH.exists() else {}
            work_state = "camera_target_loop_passed" if consecutive >= TARGET["consecutive_required"] else "camera_target_loop_verifying"
        payload = {
            "updated_at": now_iso(),
            "state": work_state,
            "manager_role": "background_server_manager_controls_server_notebook_gpu_sender_progress",
            "source_of_truth_policy": "server_creates_edits_tests_and_github_handoff; edge_nodes_execute_only",
            "server_health_ok": bool(health and health.get("status") == "ok"),
            "server_health_error": health_error,
            "camera_live_error": live_error,
            "target": TARGET,
            "consecutive_passes": consecutive,
            "pass_required": TARGET["consecutive_required"],
            "target_passed": consecutive >= TARGET["consecutive_required"],
            "blocking_reasons": reasons,
            "camera_summary": {
                "health": ((live or {}).get("camera") or {}).get("health"),
                "last_seen_at": ((live or {}).get("camera") or {}).get("last_seen_at"),
                "latest_capture": (live or {}).get("latest_capture"),
                "live_metrics": (live or {}).get("live_metrics"),
            },
            "stream_measurement": stream,
            "current_sender_control": control,
            "next_action_ko": (
                "카메라 목표 루프 통과 후 다음 작업 시작 알림" if consecutive >= TARGET["consecutive_required"]
                else "노트북 sender/processor 재실행 지시 유지 및 서버/카메라 상태 재측정"
            ),
        }
        write_json(STATUS_PATH, payload)
        with LOG_PATH.open("a", encoding="utf-8") as log:
            log.write(json.dumps({"at": payload["updated_at"], "state": work_state, "reasons": reasons, "consecutive": consecutive}, ensure_ascii=False) + "\n")
        time.sleep(30)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
