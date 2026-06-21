#!/usr/bin/env python3
"""Tiny real-time dashboard for selected AI Hub downloads.

Serves a Korean, auto-refreshing HTML dashboard. It never prints API keys and
only scans staging files/logs.
"""
from __future__ import annotations

import html
import json
import shutil
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

STAGING_ROOT = Path("/home/jjy_laptop/hrd/ABC_PROJECT_PENDING_DOWNLOADS")
PROJECT_ROOT = Path("/home/jjy_laptop/hrd/ABC_PROJECT/project_file")
PORT = 9522
MIN_C_FREE_GB = 80.0


@dataclass(frozen=True)
class Item:
    phase: int
    dataset_key: str
    dataset_name: str
    file_key: str
    expected_gb: float
    label_ko: str


ITEMS = [
    Item(1, "71583", "static_object_update", "490043", 27.0, "71583 정적객체 Validation 원천 다운로드/해제"),
    Item(1, "71583", "static_object_update", "490044", 0.015, "71583 정적객체 Validation 라벨"),
    Item(1, "71583", "static_object_update", "490042", 0.114, "71583 정적객체 Training 라벨 구조 확인용"),
    Item(1, "71786", "road_facility_video", "547017", 0.079, "71786 도로시설물 Validation 지방도 도시부 원천"),
    Item(1, "71786", "road_facility_video", "547022", 0.001, "71786 도로시설물 Validation 지방도 도시부 라벨"),
    Item(1, "71786", "road_facility_video", "547007", 0.689, "71786 도로시설물 Training 지방도 도시부 원천"),
    Item(1, "71786", "road_facility_video", "547012", 0.001, "71786 도로시설물 Training 지방도 도시부 라벨"),
    Item(1, "71570", "day_expressway", "494804", 34.0, "71570 주간 자동차전용도로 Validation 원천"),
    Item(1, "71570", "day_expressway", "494805", 0.023, "71570 주간 자동차전용도로 Validation 라벨"),
    Item(1, "71570", "day_expressway", "494803", 0.193, "71570 주간 자동차전용도로 Training 라벨 구조 확인용"),
    Item(1, "71567", "night_urban", "485829", 27.0, "71567 야간 도심도로 Validation 원천"),
    Item(1, "71567", "night_urban", "485828", 0.030, "71567 야간 도심도로 Validation 라벨"),
    Item(1, "71567", "night_urban", "485827", 0.234, "71567 야간 도심도로 Training 라벨 구조 확인용"),
    Item(1, "71567", "night_urban", "485823", 0.306, "71567 야간 도심도로 Other 메타데이터"),
    Item(2, "71786", "road_facility_video", "547013", 6.0, "71786 도로시설물 Validation 고속도로 비도시부 원천"),
    Item(2, "71786", "road_facility_video", "547018", 0.018, "71786 도로시설물 Validation 고속도로 비도시부 라벨"),
    Item(2, "71786", "road_facility_video", "547015", 1.0, "71786 도로시설물 Validation 국도 도시부 원천"),
    Item(2, "71786", "road_facility_video", "547020", 0.003, "71786 도로시설물 Validation 국도 도시부 라벨"),
    Item(2, "71786", "road_facility_video", "547016", 2.0, "71786 도로시설물 Validation 지방도 비도시부 원천"),
    Item(2, "71786", "road_facility_video", "547021", 0.004, "71786 도로시설물 Validation 지방도 비도시부 라벨"),
    Item(2, "71786", "road_facility_video", "547014", 10.0, "71786 도로시설물 Validation 국도 비도시부 원천"),
    Item(2, "71786", "road_facility_video", "547019", 0.027, "71786 도로시설물 Validation 국도 비도시부 라벨"),
]

HISTORY: list[tuple[float, float]] = []


def bytes_to_gb(n: int | float) -> float:
    return float(n) / 1024**3


def dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def item_dir(item: Item) -> Path:
    return STAGING_ROOT / f"dataset_{item.dataset_key}_{item.dataset_name}" / f"filekey_{item.file_key}"


def item_state(item: Item) -> dict:
    tdir = item_dir(item)
    size_gb = bytes_to_gb(dir_size(tdir))
    extracted = tdir / "extracted"
    ok_markers = list(extracted.rglob("*.extracted.ok")) if extracted.exists() else []
    zips = [p for p in tdir.rglob("*.zip") if p.is_file() and p.stat().st_size > 1024]
    tars = [p for p in tdir.rglob("download*.tar") if p.is_file()]
    log = tdir / "download.log"
    log_tail = ""
    if log.exists():
        try:
            log_tail = log.read_text(errors="ignore")[-1200:]
        except OSError:
            log_tail = ""

    if ok_markers and not zips:
        status = "완료"
        detail = "압축 해제 완료, zip 삭제 완료"
        progress_gb = item.expected_gb
        pct = 100.0
    elif ok_markers and zips:
        status = "정리중"
        detail = "압축 해제 완료, zip 삭제 대기/진행"
        progress_gb = item.expected_gb
        pct = 98.0
    elif zips:
        status = "압축해제 대기/진행"
        detail = f"zip {len(zips)}개 확인, 압축 해제 단계"
        progress_gb = min(item.expected_gb * 0.95, max(size_gb, item.expected_gb * 0.85))
        pct = min(95.0, progress_gb / max(item.expected_gb, 0.001) * 100)
    elif tars or size_gb > 0.001:
        status = "다운로드중"
        active_name = tars[0].name if tars else "파일 수신중"
        detail = f"{active_name} 수신중"
        progress_gb = min(size_gb, item.expected_gb)
        pct = min(99.0, progress_gb / max(item.expected_gb, 0.001) * 100)
    else:
        status = "대기"
        detail = "아직 시작 전"
        progress_gb = 0.0
        pct = 0.0

    if "FAIL auth" in log_tail or "인증실패" in log_tail:
        status = "실패"
        detail = "AI Hub 인증 실패"
    elif "FAIL approval" in log_tail or "신청 및 승인" in log_tail:
        status = "승인 필요"
        detail = "AI Hub 데이터셋 승인 필요"
    elif "FAIL" in log_tail:
        status = "실패"
        detail = "로그 확인 필요"

    return {
        "phase": item.phase,
        "dataset": item.dataset_key,
        "filekey": item.file_key,
        "label": item.label_ko,
        "expected_gb": item.expected_gb,
        "size_gb": size_gb,
        "progress_gb": progress_gb,
        "pct": pct,
        "status": status,
        "detail": detail,
        "path": str(tdir),
    }


def disk_state() -> dict:
    c = shutil.disk_usage("/mnt/c")
    w = shutil.disk_usage("/")
    return {
        "c_free_gb": bytes_to_gb(c.free),
        "c_total_gb": bytes_to_gb(c.total),
        "wsl_free_gb": bytes_to_gb(w.free),
        "guard_gb": MIN_C_FREE_GB,
    }


def snapshot() -> dict:
    states = [item_state(i) for i in ITEMS]
    total_expected = sum(i.expected_gb for i in ITEMS)
    progress = sum(s["progress_gb"] for s in states)
    pct = progress / total_expected * 100 if total_expected else 0
    active = next((s for s in states if s["status"] in {"다운로드중", "압축해제 대기/진행", "정리중", "실패", "승인 필요"}), None)
    completed = sum(1 for s in states if s["status"] == "완료")

    now = time.time()
    HISTORY.append((now, progress))
    while len(HISTORY) > 120:
        HISTORY.pop(0)
    # Use last 3+ minutes if possible, otherwise first/last.
    base = HISTORY[0]
    for h in HISTORY:
        if now - h[0] >= 180:
            base = h
    dt = max(now - base[0], 0.001)
    rate_gb_h = max((progress - base[1]) / dt * 3600, 0.0)
    remaining_gb = max(total_expected - progress, 0.0)
    eta_h = remaining_gb / rate_gb_h if rate_gb_h > 0.01 else None

    logs = sorted((STAGING_ROOT / "logs").glob("download_additional_aihub_*.log"), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    log_tail = ""
    if logs:
        try:
            log_tail = logs[0].read_text(errors="ignore")[-4000:]
        except OSError:
            pass

    return {
        "now": now,
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "total_expected_gb": total_expected,
        "progress_gb": progress,
        "remaining_gb": remaining_gb,
        "pct": pct,
        "rate_gb_h": rate_gb_h,
        "eta_h": eta_h,
        "active": active,
        "completed": completed,
        "total_items": len(states),
        "disk": disk_state(),
        "items": states,
        "log_tail": log_tail,
    }


def fmt_h(hours: float | None) -> str:
    if hours is None:
        return "계산중"
    minutes = int(hours * 60)
    if minutes < 60:
        return f"약 {minutes}분"
    return f"약 {minutes // 60}시간 {minutes % 60}분"


def render_html(data: dict) -> bytes:
    active = data["active"] or {"label": "대기", "status": "대기", "detail": "다음 작업 대기"}
    rows = []
    for s in data["items"]:
        cls = {
            "완료": "done",
            "다운로드중": "active",
            "압축해제 대기/진행": "active",
            "정리중": "active",
            "실패": "fail",
            "승인 필요": "fail",
        }.get(s["status"], "pending")
        rows.append(
            f"<tr class='{cls}'><td>Phase {s['phase']}</td><td>{html.escape(s['label'])}</td>"
            f"<td>{s['status']}</td><td>{s['pct']:.1f}%</td>"
            f"<td>{s['progress_gb']:.2f}/{s['expected_gb']:.2f} GB</td><td>{html.escape(s['detail'])}</td></tr>"
        )
    eta = fmt_h(data["eta_h"])
    log_tail = html.escape(data.get("log_tail", ""))
    c_free = data["disk"]["c_free_gb"]
    guard = data["disk"]["guard_gb"]
    html_doc = f"""<!doctype html>
<html lang='ko'><head><meta charset='utf-8'><meta http-equiv='refresh' content='10'>
<title>AI Hub 다운로드 대시보드</title>
<style>
body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#0f172a;color:#e5e7eb;margin:24px}}
.card{{background:#111827;border:1px solid #334155;border-radius:14px;padding:18px;margin-bottom:14px}}
.big{{font-size:30px;font-weight:800}} .muted{{color:#94a3b8}}
.bar{{height:24px;background:#334155;border-radius:999px;overflow:hidden;margin:10px 0}}
.fill{{height:100%;background:linear-gradient(90deg,#38bdf8,#22c55e);width:{data['pct']:.2f}%}}
table{{width:100%;border-collapse:collapse;font-size:14px}} td,th{{padding:8px;border-bottom:1px solid #243244;text-align:left}}
.done td{{color:#86efac}} .active td{{color:#facc15}} .fail td{{color:#fca5a5}} .pending td{{color:#cbd5e1}}
pre{{white-space:pre-wrap;background:#020617;padding:12px;border-radius:10px;max-height:260px;overflow:auto}}
.warn{{color:#fbbf24}}
</style></head><body>
<div class='card'><div class='big'>AI Hub 선별 다운로드 진행률 {data['pct']:.1f}%</div>
<div class='bar'><div class='fill'></div></div>
<div>현재 작업: <b>{html.escape(active['label'])}</b> — <span class='warn'>{html.escape(active['status'])}</span> ({html.escape(active['detail'])})</div>
<div class='muted'>완료 항목 {data['completed']}/{data['total_items']} · 남은 작업량 {data['remaining_gb']:.1f}GB · 속도 {data['rate_gb_h']:.1f}GB/h · 예상 남은 시간 {eta}</div>
<div class='muted'>업데이트: {data['updated']} · 10초마다 자동 새로고침</div></div>
<div class='card'><b>저장공간</b><br>C: 여유 {c_free:.1f}GB / 가드 {guard:.0f}GB · WSL 여유 {data['disk']['wsl_free_gb']:.1f}GB</div>
<div class='card'><table><thead><tr><th>단계</th><th>작업</th><th>상태</th><th>%</th><th>진행량</th><th>설명</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>
<div class='card'><b>최근 로그</b><pre>{log_tail}</pre></div>
</body></html>"""
    return html_doc.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlparse(self.path).path
        data = snapshot()
        if path == "/api/status":
            body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = render_html(data)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def main() -> int:
    STAGING_ROOT.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"AI Hub dashboard: http://127.0.0.1:{PORT}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
