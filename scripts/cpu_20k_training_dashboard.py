#!/usr/bin/env python3
"""Read-only CPU 20k YOLO training dashboard."""
from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import time
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

PROJECT = Path('/home/jjy_laptop/hrd/ABC_PROJECT/project_file')
DATASET = Path(os.environ.get(
    'ABC_TRAIN_DATASET',
    PROJECT / 'data/generated_aihub_yolo/road_hazard_combined_20k_balanced',
)).resolve()
RUN_DIR = Path(os.environ.get(
    'ABC_TRAIN_RUN_DIR',
    PROJECT / 'runs/cpu_road_hazard/combined_20k_balanced_smoke_img320_b1',
)).resolve()
LOG_DIR = PROJECT / 'logs/cpu_training'
REPORTS = Path('/home/jjy_laptop/hrd/ABC_PROJECT_PENDING_DOWNLOADS/reports')
PORT = int(os.environ.get('ABC_20K_TRAIN_DASHBOARD_PORT', '9523'))


def sh(cmd: str, timeout: int = 5) -> str:
    try:
        return subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=timeout).strip()
    except Exception:
        return ''


def latest_log() -> Path | None:
    if not LOG_DIR.exists():
        return None
    run_hint = RUN_DIR.name
    candidates = [
        *LOG_DIR.glob(f'*{run_hint}*.log'),
        *LOG_DIR.glob('*balanced*candidate*.log'),
        *LOG_DIR.glob('*20k*.log'),
        *LOG_DIR.glob('*.log'),
    ]
    logs = sorted(set(candidates), key=lambda p: p.stat().st_mtime, reverse=True)
    return logs[0] if logs else None


def tail(path: Path | None, lines: int = 40, chars: int = 5000) -> str:
    if path is None or not path.exists():
        return ''
    try:
        text = '\n'.join(path.read_text(encoding='utf-8', errors='ignore').splitlines()[-lines:])
    except Exception:
        return ''
    return text[-chars:]


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}


def latest_metrics() -> dict:
    csv_path = RUN_DIR / 'results.csv'
    if not csv_path.exists():
        return {}
    try:
        rows = list(csv.DictReader(csv_path.read_text(encoding='utf-8').splitlines()))
    except Exception:
        return {}
    if not rows:
        return {}
    row = rows[-1]
    return {k.strip(): v.strip() for k, v in row.items()}


def parse_progress(log_text: str) -> dict:
    # Ultralytics tqdm lines often contain:
    # 1/10 ... 3889/5888 3.9it/s 14:21<8:31
    def fmt_seconds(seconds: float) -> str:
        seconds = max(0, int(seconds))
        h, rem = divmod(seconds, 3600)
        m, s = divmod(rem, 60)
        if h:
            return f'{h}시간 {m}분 {s}초'
        if m:
            return f'{m}분 {s}초'
        return f'{s}초'

    progress = {
        'epoch': '', 'batch': '', 'total': '', 'pct': '', 'epoch_pct': '',
        'speed': '', 'elapsed': '', 'eta': '', 'eta_epoch': '', 'raw': ''
    }
    for line in reversed(log_text.splitlines()):
        if ('it/s' in line or 's/it' in line) and '/' in line:
            progress['raw'] = line[-300:]
            epoch_match = re.search(r'\b(\d+)/(\d+)\b', line)
            batch_match = re.search(r'(\d+)/(\d+)\s+([0-9.]+(?:it/s|s/it))', line)
            pct_match = re.search(r'(\d+)%', line)
            time_match = re.search(r'([0-9:.a-zA-Z]+)<([0-9:.a-zA-Z]+)', line)
            if epoch_match:
                progress['epoch'] = f"{epoch_match.group(1)}/{epoch_match.group(2)}"
            if batch_match:
                progress['batch'] = batch_match.group(1)
                progress['total'] = batch_match.group(2)
                progress['speed'] = batch_match.group(3)
            if pct_match:
                progress['epoch_pct'] = pct_match.group(1)
                progress['pct'] = pct_match.group(1)
            if time_match:
                progress['elapsed'] = time_match.group(1)
                progress['eta_epoch'] = time_match.group(2)
                progress['eta'] = time_match.group(2)
            if epoch_match and batch_match:
                epoch_cur = int(epoch_match.group(1))
                epoch_total = int(epoch_match.group(2))
                batch_cur = int(batch_match.group(1))
                batch_total = max(1, int(batch_match.group(2)))
                progress['epoch_pct'] = str(round(batch_cur / batch_total * 100, 1))
                overall = ((epoch_cur - 1) + batch_cur / batch_total) / max(1, epoch_total) * 100
                progress['pct'] = str(round(overall, 1))
                speed_text = batch_match.group(3)
                try:
                    if speed_text.endswith('it/s'):
                        iter_per_sec = float(speed_text[:-4])
                    elif speed_text.endswith('s/it'):
                        iter_per_sec = 1.0 / max(0.001, float(speed_text[:-4]))
                    else:
                        iter_per_sec = 0.0
                    remaining_batches = (epoch_total - epoch_cur) * batch_total + max(0, batch_total - batch_cur)
                    if iter_per_sec > 0:
                        progress['eta'] = fmt_seconds(remaining_batches / iter_per_sec)
                except Exception:
                    pass
            break
    return progress


def build_status() -> dict:
    val = read_json(DATASET / 'validation_report.json')
    summary = read_json(DATASET / 'combined_summary.json')
    log_path = latest_log()
    log_text = tail(log_path)
    yolo_proc = sh("ps -eo pid,etime,cmd | grep -E 'yolo detect train|ultralytics' | grep -v grep | head -20")
    metrics = latest_metrics()
    status = 'running' if yolo_proc else 'waiting_or_done'
    weights = {
        'best': (RUN_DIR / 'weights/best.pt').exists(),
        'last': (RUN_DIR / 'weights/last.pt').exists(),
    }
    if weights['last'] and ('Results saved to' in log_text or 'epochs completed' in log_text):
        status = 'done'
    if 'Traceback' in log_text or 'ERROR' in log_text or 'RuntimeError' in log_text:
        status = 'check'
    c_free = sh("df -BG /mnt/c | awk 'NR==2{gsub(/G/,\"\",$4); print $4}'")
    wsl_free = sh("df -BG / | awk 'NR==2{gsub(/G/,\"\",$4); print $4}'")
    memory = sh("free -h | sed -n '2,3p'")
    warnings = []
    try:
        if float(c_free or 999) < 100:
            warnings.append('C: 여유공간이 100GB 미만입니다.')
    except Exception:
        pass
    if 'Swap:' in memory:
        # shown as text; avoid brittle parsing, leave visible to user
        pass
    totals = val.get('totals') or summary.get('totals') or {}
    return {
        'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'status': status,
        'plain_stage': {
            'running': os.environ.get('ABC_TRAIN_RUNNING_TEXT', 'AI가 balanced 도로 데이터셋을 반복 학습 중입니다.'),
            'done': os.environ.get('ABC_TRAIN_DONE_TEXT', 'balanced 후보 학습이 끝났습니다. 결과 모델 파일을 확인할 수 있습니다.'),
            'check': '학습 로그에 오류가 보입니다. 원인 확인이 필요합니다.',
            'waiting_or_done': '현재 감지된 학습 프로세스가 없습니다. 시작 직전이거나 방금 종료됐을 수 있습니다.',
        }.get(status, status),
        'dataset': {
            'path': str(DATASET),
            'size': sh(f"du -sh {DATASET} 2>/dev/null | cut -f1"),
            'totals': totals,
            'class_distribution': val.get('class_distribution') or summary.get('class_counts') or {},
            'errors': val.get('errors'),
        },
        'training': {
            'run_dir': str(RUN_DIR),
            'log': str(log_path) if log_path else '',
            'processes': yolo_proc.splitlines() if yolo_proc else [],
            'metrics': metrics,
            'weights': weights,
            'progress': parse_progress(log_text),
            'log_tail': log_text,
        },
        'system': {'c_free_gb': c_free, 'wsl_free_gb': wsl_free, 'memory': memory},
        'warnings': warnings,
        'estimate': {
            'purpose': os.environ.get('ABC_TRAIN_PURPOSE', 'balanced 데이터셋 CPU 학습 진행 상황 확인'),
            'expected': os.environ.get('ABC_TRAIN_EXPECTED', '기준 실측 1 epoch 약 22분 44초. 설정/부하에 따라 달라질 수 있습니다.'),
        }
    }


def html(status: dict) -> bytes:
    metrics_rows = ''.join(f'<tr><td>{escape(k)}</td><td>{escape(v)}</td></tr>' for k, v in status['training']['metrics'].items()) or '<tr><td colspan=2>아직 학습 지표 없음</td></tr>'
    class_rows = ''.join(f'<tr><td>{escape(str(k))}</td><td>{escape(str(v))}</td></tr>' for k, v in status['dataset']['class_distribution'].items())
    procs = '\n'.join(status['training']['processes']) or '현재 감지된 yolo 학습 프로세스 없음'
    warnings = '<br>'.join(map(escape, status['warnings'])) or '경고 없음'
    progress = status['training'].get('progress', {})
    pct = escape(progress.get('pct') or '0')
    batch = escape(progress.get('batch') or '-')
    total = escape(progress.get('total') or '-')
    eta = escape(progress.get('eta') or '계산 중')
    speed = escape(progress.get('speed') or '-')
    elapsed = escape(progress.get('elapsed') or '-')
    raw_progress = escape(progress.get('raw') or '아직 진행률 로그 없음')
    body = f"""<!doctype html><meta charset='utf-8'><meta http-equiv='refresh' content='5'>
<title>ABC_PROJECT 20k CPU 학습</title>
<style>body{{font-family:system-ui,Segoe UI,sans-serif;background:#0f172a;color:#e5e7eb;margin:24px}}.card{{background:#111827;border:1px solid #334155;border-radius:14px;padding:18px;margin:14px 0}}table{{width:100%;border-collapse:collapse}}td,th{{border-bottom:1px solid #334155;padding:8px;text-align:left}}code{{color:#93c5fd}}pre{{white-space:pre-wrap;background:#020617;border:1px solid #334155;border-radius:10px;padding:10px;max-height:340px;overflow:auto}}.ok{{color:#22c55e}}.run{{color:#38bdf8}}.bad{{color:#f87171}}.bar{{height:28px;background:#334155;border-radius:999px;overflow:hidden}}.fill{{height:100%;width:{pct}%;background:linear-gradient(90deg,#22c55e,#38bdf8)}}.big{{font-size:28px;font-weight:800}}</style>
<h1>ABC_PROJECT 20k CPU YOLO 학습 대시보드</h1>
<div class='card'><h2>현재 상태: <span class='run'>{escape(status['status'])}</span></h2><p>{escape(status['plain_stage'])}</p><p>갱신: {escape(status['updated_at'])}</p></div>
<div class='card'><h2>직관적 진행도</h2><div class='bar'><div class='fill'></div></div><p class='big'>{pct}% 완료</p><p>현재 배치: <b>{batch} / {total}</b> · 남은 예상 시간: <b>{eta}</b> · 처리속도: <b>{speed}</b> · 경과: <b>{elapsed}</b></p><p>쉽게 말하면: 1 epoch 학습 문제집 중 {pct}%를 풀었고, 현재 속도 기준 약 {eta} 정도 남았습니다.</p><pre>{raw_progress}</pre></div>
<div class='card'><h2>이번 학습 목적</h2><p>{escape(status['estimate']['purpose'])}</p><p>{escape(status['estimate']['expected'])}</p></div>
<div class='card'><h2>데이터셋</h2><p><code>{escape(status['dataset']['path'])}</code></p><p>용량: {escape(status['dataset']['size'])}</p><pre>{escape(json.dumps(status['dataset']['totals'], ensure_ascii=False, indent=2))}</pre><h3>클래스 분포</h3><table>{class_rows}</table></div>
<div class='card'><h2>학습 실행</h2><p>run dir: <code>{escape(status['training']['run_dir'])}</code></p><p>log: <code>{escape(status['training']['log'])}</code></p><p>best.pt: {status['training']['weights']['best']} / last.pt: {status['training']['weights']['last']}</p><pre>{escape(procs)}</pre></div>
<div class='card'><h2>최근 학습 지표</h2><table><tr><th>항목</th><th>값</th></tr>{metrics_rows}</table></div>
<div class='card'><h2>시스템</h2><p>C: 여유 {escape(status['system']['c_free_gb'])}GB / WSL 여유 {escape(status['system']['wsl_free_gb'])}GB</p><pre>{escape(status['system']['memory'])}</pre><p>{warnings}</p></div>
<div class='card'><h2>최근 로그</h2><pre>{escape(status['training']['log_tail'])}</pre></div>
"""
    return body.encode('utf-8')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return
    def do_GET(self):
        status = build_status()
        parsed = urlparse(self.path)
        if parsed.path == '/api/status':
            body = json.dumps(status, ensure_ascii=False, indent=2).encode('utf-8')
            ctype = 'application/json; charset=utf-8'
        else:
            body = html(status)
            ctype = 'text/html; charset=utf-8'
        try:
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except BrokenPipeError:
            return


if __name__ == '__main__':
    print(f'ABC 20k training dashboard: http://127.0.0.1:{PORT}', flush=True)
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
