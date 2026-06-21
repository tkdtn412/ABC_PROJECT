#!/usr/bin/env python3
"""Aggregate-only readiness check for a local Windows-to-WSL camera bridge.

The bridge may point at a local HTTP/MJPEG endpoint produced outside this repo.
This script never prints the configured URL, command lines, file paths, frames, or
pixels. It only reports whether a local/private bridge can be opened and whether
a small number of frames can be counted in memory.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import socket
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse

_AUTO_CV2 = object()
LOCAL_HOSTNAMES = {"localhost"}
ALLOWED_SCHEMES = {"http", "https"}


@dataclass(frozen=True)
class BridgeReadinessOptions:
    bridge_url: str | None = None
    frames_to_probe: int = 3
    timeout_seconds: float = 3.0


class CaptureLike(Protocol):
    def isOpened(self) -> bool: ...
    def read(self) -> tuple[bool, Any]: ...
    def get(self, prop_id: int) -> float: ...
    def release(self) -> None: ...


def _base_payload(options: BridgeReadinessOptions) -> dict[str, Any]:
    return {
        "schema_version": "windows-wsl-camera-bridge-readiness.v1",
        "privacy": {
            "mode": "local_aggregate_only",
            "contains_real_camera_pixels": False,
            "contains_private_paths": False,
            "contains_private_filenames": False,
            "contains_private_media_urls": False,
            "contains_commands": False,
            "publishes_frame_files": False,
            "publishable": False,
            "path_redacted": True,
        },
        "checks": {
            "bridge_url_configured": bool(options.bridge_url),
            "bridge_host_local_only": False,
            "opencv_available": False,
            "bridge_opened": False,
            "frames_read": 0,
            "width": 0,
            "height": 0,
            "fps": 0,
            "timeout_seconds": max(1, int(options.timeout_seconds)),
        },
        "status": "bridge_unconfigured",
        "safe_next_action": "Configure a local/private Windows-to-WSL bridge URL, then probe aggregate readiness without saving frames.",
    }


def _safe_int(value: Any) -> int:
    try:
        numeric = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return numeric if numeric > 0 else 0


def _count_mjpeg_frames_from_http(bridge_url: str, frames_to_probe: int, timeout_seconds: float) -> int:
    """Count JPEG start markers from a local MJPEG bridge without decoding or saving frames."""
    request = urllib.request.Request(bridge_url, headers={"User-Agent": "ABC_PROJECT-local-bridge-readiness/1"})
    frames_read = 0
    buffer = b""
    max_bytes = 2_000_000
    with _suppress_native_stderr():
        with urllib.request.urlopen(request, timeout=max(1, timeout_seconds)) as response:
            while frames_read < max(1, frames_to_probe) and len(buffer) < max_bytes:
                chunk = response.read(8192)
                if not chunk:
                    break
                buffer += chunk
                frames_read = buffer.count(b"\xff\xd8")
    return frames_read


def _is_local_or_private_host(host: str | None) -> bool:
    if not host:
        return False
    normalized = host.strip().strip("[]").lower()
    if normalized in LOCAL_HOSTNAMES:
        return True
    try:
        ip = ipaddress.ip_address(normalized)
    except ValueError:
        try:
            infos = socket.getaddrinfo(normalized, None, type=socket.SOCK_STREAM)
        except socket.gaierror:
            return False
        return all(_is_local_or_private_host(info[4][0]) for info in infos)
    return bool(ip.is_loopback or ip.is_private or ip.is_link_local)


def validate_bridge_url_local_only(bridge_url: str | None) -> bool:
    """Return True only for credential-free HTTP(S) URLs on local/private hosts."""
    if not bridge_url:
        return False
    parsed = urlparse(bridge_url)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return False
    if not parsed.hostname or parsed.username or parsed.password:
        return False
    if parsed.hostname in {"0.0.0.0", "::"}:
        return False
    if not _is_local_or_private_host(parsed.hostname):
        return False
    return True


@contextmanager
def _suppress_native_stderr() -> Any:
    """Silence native OpenCV/FFmpeg messages that may include URLs or paths."""
    saved_fd = os.dup(2)
    try:
        with open(os.devnull, "wb") as devnull:
            os.dup2(devnull.fileno(), 2)
            yield
    finally:
        os.dup2(saved_fd, 2)
        os.close(saved_fd)


def build_bridge_readiness_payload(
    options: BridgeReadinessOptions,
    cv2_module: Any = _AUTO_CV2,
) -> dict[str, Any]:
    """Build redacted, aggregate-only readiness JSON for a local bridge."""
    payload = _base_payload(options)
    if not options.bridge_url:
        return payload
    if not validate_bridge_url_local_only(options.bridge_url):
        payload["status"] = "unsafe_bridge_url"
        payload["safe_next_action"] = "Use only credential-free HTTP(S) bridge URLs on loopback or private local hosts; never expose real frames publicly."
        return payload
    payload["checks"]["bridge_host_local_only"] = True

    if cv2_module is _AUTO_CV2:
        try:
            import cv2 as cv2_module  # type: ignore[import-not-found,no-redef]
        except ImportError:
            cv2_module = None
    elif cv2_module is None:
        cv2_module = None

    if cv2_module is None:
        try:
            frames_read = _count_mjpeg_frames_from_http(options.bridge_url, options.frames_to_probe, options.timeout_seconds)
        except (OSError, urllib.error.URLError, TimeoutError):
            payload["status"] = "bridge_unreachable"
            payload["safe_next_action"] = "Keep live stream disabled; verify the Windows bridge is running locally without exposing frames."
            return payload
        payload["checks"]["bridge_opened"] = frames_read > 0
        payload["checks"]["frames_read"] = frames_read
        if frames_read > 0:
            payload["status"] = "bridge_ready_local_only"
            payload["safe_next_action"] = "Bridge can feed local-only processing; do not route real frames through public tunnels."
        else:
            payload["status"] = "bridge_opened_no_frames"
            payload["safe_next_action"] = "Keep live stream disabled until the local bridge returns frames reliably."
        return payload

    payload["checks"]["opencv_available"] = True
    payload["checks"]["opencv_version"] = str(getattr(cv2_module, "__version__", "unknown"))
    capture: CaptureLike | None = None
    try:
        with _suppress_native_stderr():
            capture = cv2_module.VideoCapture(options.bridge_url)
            if hasattr(capture, "set"):
                timeout_prop = getattr(cv2_module, "CAP_PROP_OPEN_TIMEOUT_MSEC", None)
                if timeout_prop is not None:
                    capture.set(timeout_prop, max(1, int(options.timeout_seconds * 1000)))
            if not capture.isOpened():
                payload["status"] = "bridge_unreachable"
                payload["safe_next_action"] = "Keep live stream disabled; verify the Windows bridge is running locally without exposing frames."
                return payload
            payload["checks"]["bridge_opened"] = True
            prop_width = getattr(cv2_module, "CAP_PROP_FRAME_WIDTH", 3)
            prop_height = getattr(cv2_module, "CAP_PROP_FRAME_HEIGHT", 4)
            prop_fps = getattr(cv2_module, "CAP_PROP_FPS", 5)
            payload["checks"]["width"] = _safe_int(capture.get(prop_width))
            payload["checks"]["height"] = _safe_int(capture.get(prop_height))
            payload["checks"]["fps"] = _safe_int(capture.get(prop_fps))
            frames_read = 0
            for _ in range(max(1, options.frames_to_probe)):
                ok, _frame = capture.read()
                if ok:
                    frames_read += 1
        payload["checks"]["frames_read"] = frames_read
        if frames_read > 0:
            payload["status"] = "bridge_ready_local_only"
            payload["safe_next_action"] = "Bridge can feed local-only processing; do not route real frames through public tunnels."
        else:
            payload["status"] = "bridge_opened_no_frames"
            payload["safe_next_action"] = "Keep live stream disabled until the local bridge returns frames reliably."
        return payload
    finally:
        if capture is not None:
            capture.release()


def main() -> int:
    parser = argparse.ArgumentParser(description="Check local Windows-to-WSL bridge readiness without publishing frames")
    parser.add_argument("--bridge-url", default=os.environ.get("CAMERA_BRIDGE_URL"), help="Local/private HTTP(S) bridge URL; value is never printed")
    parser.add_argument("--frames", type=int, default=3, help="Number of frames to count in memory")
    parser.add_argument("--timeout-seconds", type=float, default=3.0, help="OpenCV open timeout hint")
    args = parser.parse_args()
    payload = build_bridge_readiness_payload(
        BridgeReadinessOptions(
            bridge_url=args.bridge_url,
            frames_to_probe=args.frames,
            timeout_seconds=args.timeout_seconds,
        )
    )
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0 if payload["status"] == "bridge_ready_local_only" else 2


if __name__ == "__main__":
    raise SystemExit(main())
