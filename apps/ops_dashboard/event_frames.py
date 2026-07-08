# -*- coding: utf-8 -*-
"""이벤트 스틸 이미지 저장/서빙/정리 (1건당 1장).

이벤트 확정 시 그 카메라의 번인 프레임 1장을 저장 → 조치 화면에서 <img>로 표시.
연속 영상은 저장하지 않음(원칙 유지). 이벤트 순간 스틸 1장씩만, N일 보관 후 자동 삭제.

환경변수:
  EVENT_FRAMES_DIR         (기본 data/event_frames)
  EVENT_FRAMES_RETAIN_DAYS (기본 7)
"""
from __future__ import annotations
import os, re, time, threading

_DIR = os.getenv("EVENT_FRAMES_DIR", "data/event_frames")
_RETAIN_DAYS = float(os.getenv("EVENT_FRAMES_RETAIN_DAYS", "7"))
_SAFE = re.compile(r"[^A-Za-z0-9_-]")
_started = False
_lock = threading.Lock()


def _safe_id(event_id: str) -> str:
    """경로 traversal 방지: 안전문자만 허용."""
    s = _SAFE.sub("_", str(event_id))[:80]
    return s or "unknown"


def _ensure_dir():
    os.makedirs(_DIR, exist_ok=True)


def save(event_id: str, image_bytes: bytes) -> str | None:
    """이벤트 스틸 1장 저장 → 상대경로 반환. 실패 시 None(이벤트엔 영향 없음)."""
    if not image_bytes or len(image_bytes) < 500:
        return None
    try:
        _ensure_dir()
        p = os.path.join(_DIR, _safe_id(event_id) + ".jpg")
        with open(p, "wb") as f:
            f.write(image_bytes)
        _maybe_start_cleanup()
        return p
    except Exception:
        return None


def path(event_id: str) -> str | None:
    """저장된 파일 경로(존재 시). 서빙 전 확인용."""
    p = os.path.join(_DIR, _safe_id(event_id) + ".jpg")
    return p if os.path.isfile(p) else None


def read(event_id: str) -> bytes | None:
    """서빙용 bytes 반환(존재 시)."""
    p = path(event_id)
    if not p:
        return None
    try:
        with open(p, "rb") as f:
            return f.read()
    except Exception:
        return None


def cleanup(days: float = None) -> int:
    """N일 지난 파일 삭제 → 삭제 개수."""
    days = _RETAIN_DAYS if days is None else days
    cutoff = time.time() - days * 86400
    n = 0
    try:
        if not os.path.isdir(_DIR):
            return 0
        for fn in os.listdir(_DIR):
            fp = os.path.join(_DIR, fn)
            try:
                if os.path.isfile(fp) and os.path.getmtime(fp) < cutoff:
                    os.remove(fp)
                    n += 1
            except Exception:
                pass
    except Exception:
        pass
    return n


def _cleanup_loop():
    while True:
        cleanup()
        time.sleep(6 * 3600)  # 6시간마다


def _maybe_start_cleanup():
    global _started
    with _lock:
        if _started:
            return
        _started = True
        t = threading.Thread(target=_cleanup_loop, daemon=True)
        t.start()


if __name__ == "__main__":
    # 자가 테스트
    import sys
    eid = sys.argv[1] if len(sys.argv) > 1 else "testevt-123"
    p = save(eid, b"\xff\xd8\xff" + b"0" * 2000)  # 더미 JPEG
    print("saved:", p)
    print("path:", path(eid))
    print("read len:", len(read(eid) or b""))
    print("cleanup(0) removed:", cleanup(0))
