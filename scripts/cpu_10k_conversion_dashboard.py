#!/usr/bin/env python3
"""Read-only dashboard for ABC_PROJECT new dataset conversion/10k CPU plan."""
from __future__ import annotations

import json
import os
import subprocess
import time
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

PROJECT = Path('/home/jjy_laptop/hrd/ABC_PROJECT/project_file')
STAGING = Path('/home/jjy_laptop/hrd/ABC_PROJECT_PENDING_DOWNLOADS')
REPORTS = STAGING / 'reports'
STATUS_PATH = REPORTS / 'cpu_10k_conversion_status.json'
PORT = int(os.environ.get('ABC_10K_DASHBOARD_PORT', '9523'))
LOG_DIR = PROJECT / 'logs' / 'cpu_conversion'

STAGES = [
    ('schema_analysis', '데이터 구조 분석', '사진 정답지(JSON)가 어떤 모양인지 확인합니다.', 10),
    ('matching_analysis', '사진-정답지 매칭 분석', '사진과 정답지가 서로 짝이 맞는지 확인합니다.', 10),
    ('class_mapping', '클래스 매핑 분석', '원본 라벨을 포트홀/균열/장애물 같은 우리 이름으로 바꿀 수 있는지 봅니다.', 10),
    ('converter_ready', 'YOLO 변환기 준비', 'AI 학습기가 읽을 수 있는 문제집 변환 도구를 준비합니다.', 20),
    ('probe_conversion', '1,000장 시험 변환', '작은 문제집을 먼저 만들어 오류가 없는지 검사합니다.', 15),
    ('cpu_10k_dataset', '10,000장 학습 데이터 생성', 'CPU 학습용 1만 장 문제집을 만듭니다.', 20),
    ('training_ready', '학습 준비 점검', '학습 도구와 실행 명령을 확인합니다.', 15),
]


def sh(cmd: str) -> str:
    try:
        return subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL, timeout=5).strip()
    except Exception:
        return ''


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}


def file_status(path: Path) -> str:
    if not path.exists():
        return 'waiting'
    try:
        text = path.read_text(encoding='utf-8', errors='ignore')[-4000:].lower()
    except Exception:
        text = ''
    if 'failed' in text or 'traceback' in text or 'error' in text:
        return 'check'
    return 'done'


def read_tail(path: Path | None, max_lines: int = 8, max_chars: int = 1200) -> str:
    if path is None or not path.exists():
        return ''
    try:
        lines = path.read_text(encoding='utf-8', errors='ignore').splitlines()
    except Exception:
        return ''
    useful = [line.strip() for line in lines if line.strip()]
    return '\n'.join(useful[-max_lines:])[-max_chars:]


def latest_log(pattern: str) -> Path | None:
    if not pattern or not LOG_DIR.exists():
        return None
    matches = sorted(LOG_DIR.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    return matches[0] if matches else None


def build_process_details(stage_states: dict, reports: dict[str, Path]) -> list[dict[str, str]]:
    log_patterns = {
        'schema_analysis': 'schema_analysis_*.log',
        'matching_analysis': 'matching_analysis_*.log',
        'class_mapping': 'class_mapping_*.log',
        'converter_ready': 'converter_worker_*.log',
        'probe_conversion': 'converter_worker_*.log',
        'cpu_10k_dataset': 'converter_worker_*.log',
        'training_ready': 'converter_worker_*.log',
    }
    goals = {
        'schema_analysis': '데이터셋의 정답지 구조와 카테고리 이름을 조사합니다.',
        'matching_analysis': '사진 파일과 정답지 파일이 서로 맞는지 계산합니다.',
        'class_mapping': '원본 라벨 이름을 우리 프로젝트의 9개 위험 종류로 연결합니다.',
        'converter_ready': '새로 받은 데이터를 YOLO 문제집 형식으로 바꾸는 도구를 준비합니다.',
        'probe_conversion': '전체 변환 전에 1,000장만 시험 변환해 오류를 찾습니다.',
        'cpu_10k_dataset': 'CPU 학습에 쓸 1만 장 데이터셋을 만듭니다.',
        'training_ready': '실제 학습을 시작하기 전 필요한 명령과 예상 시간을 정리합니다.',
    }
    details = []
    for key, item in stage_states.items():
        log_path = latest_log(log_patterns.get(key, ''))
        summary = read_tail(reports[key], max_lines=6, max_chars=900) or read_tail(log_path, max_lines=8, max_chars=900)
        details.append({
            'key': key,
            'label': item['label'],
            'status': item['status'],
            'goal': goals.get(key, item['explanation']),
            'report': str(reports[key]),
            'log': str(log_path) if log_path else '',
            'summary': summary or '아직 세부 결과가 없습니다.',
        })
    return details


def build_status() -> dict:
    REPORTS.mkdir(parents=True, exist_ok=True)
    manual = read_json(STATUS_PATH)
    reports = {
        'schema_analysis': REPORTS / 'schema_category_analysis.md',
        'matching_analysis': REPORTS / 'image_label_matching_analysis.md',
        'class_mapping': REPORTS / 'class_mapping_proposal.md',
        'converter_ready': REPORTS / 'converter_10k_implementation_result.md',
        'probe_conversion': REPORTS / 'probe_1k_conversion_result.md',
        'cpu_10k_dataset': REPORTS / 'cpu_10k_dataset_result.md',
        'training_ready': REPORTS / 'local_10k_training_env_result.md',
    }
    stage_states = {}
    pct = 0
    for key, label, desc, weight in STAGES:
        state = manual.get('stages', {}).get(key) or file_status(reports[key])
        stage_states[key] = {'label': label, 'explanation': desc, 'status': state, 'report': str(reports[key])}
        if state == 'done':
            pct += weight
        elif state in {'running', 'check'}:
            pct += weight * 0.5
    running = sh("ps -eo pid,etime,cmd | grep -E 'analyze_aihub_staging|convert_extracted_aihub|yolo detect train|cpu_10k' | grep -v grep | sed -E 's/apikey:[^ ]+/apikey:<redacted>/g' | head -20")
    if running:
        for key in stage_states:
            if key in running and stage_states[key]['status'] == 'waiting':
                stage_states[key]['status'] = 'running'
    details = build_process_details(stage_states, reports)
    disk_c = sh("df -BG /mnt/c | awk 'NR==2{gsub(/G/,\"\",$4); print $4}'")
    disk_wsl = sh("df -BG / | awk 'NR==2{gsub(/G/,\"\",$4); print $4}'")
    mem = sh("free -h | sed -n '2,3p'")
    generated = sh(f"du -sh {PROJECT/'data/generated_aihub_yolo'} 2>/dev/null | cut -f1")
    staging_size = sh(f"du -sh {STAGING} 2>/dev/null | cut -f1")
    probe_yaml = PROJECT / 'data/generated_aihub_yolo/additional_road_hazard_probe/dataset.yaml'
    cpu10_yaml = PROJECT / 'data/generated_aihub_yolo/road_hazard_cpu_10k/dataset.yaml'
    current = next((s for s in STAGES if stage_states[s[0]]['status'] != 'done'), STAGES[-1])
    warnings = []
    try:
        if float(disk_c or 999) < 100:
            warnings.append('C: 여유공간이 100GB 미만입니다. 변환/학습을 중단해야 합니다.')
    except Exception:
        pass
    return {
        'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'overall_pct': round(pct, 1),
        'current_stage': current[0],
        'current_stage_label': current[1],
        'plain_explanation': current[2],
        'stages': stage_states,
        'process_details': details,
        'running_processes': running.splitlines() if running else [],
        'data': {
            'staging_size': staging_size,
            'generated_yolo_size': generated,
            'probe_dataset_exists': probe_yaml.exists(),
            'cpu_10k_dataset_exists': cpu10_yaml.exists(),
        },
        'system': {'c_free_gb': disk_c, 'wsl_free_gb': disk_wsl, 'memory': mem},
        'warnings': warnings,
        'next_step': '대기 중인 다음 단계를 실행하거나, 진행 중인 작업 완료를 기다립니다.',
    }


def render_html(status: dict) -> bytes:
    rows = []
    for key, item in status['stages'].items():
        color = {'done': '#16a34a', 'running': '#2563eb', 'waiting': '#64748b', 'check': '#dc2626'}.get(item['status'], '#64748b')
        rows.append(f"<tr><td>{item['label']}</td><td style='color:{color};font-weight:700'>{item['status']}</td><td>{item['explanation']}</td></tr>")
    detail_cards = []
    for item in status.get('process_details', []):
        color = {'done': '#16a34a', 'running': '#2563eb', 'waiting': '#64748b', 'check': '#dc2626'}.get(item['status'], '#64748b')
        detail_cards.append(
            f"<details class='detail' open><summary><b>{escape(item['label'])}</b> "
            f"<span style='color:{color};font-weight:700'>({escape(item['status'])})</span></summary>"
            f"<p>{escape(item['goal'])}</p>"
            f"<p>보고서: <code>{escape(item['report'])}</code></p>"
            f"<p>로그: <code>{escape(item['log'] or '아직 없음')}</code></p>"
            f"<pre>{escape(item['summary'])}</pre></details>"
        )
    procs = '<br>'.join(status['running_processes']) or '현재 실행 중인 변환/학습 프로세스 없음'
    warnings = '<br>'.join(status['warnings']) or '경고 없음'
    html = f"""<!doctype html><meta charset='utf-8'><meta http-equiv='refresh' content='5'>
<title>ABC_PROJECT 10k YOLO 진행</title>
<style>body{{font-family:system-ui,Segoe UI,sans-serif;background:#0f172a;color:#e5e7eb;margin:24px}}.card{{background:#111827;border:1px solid #334155;border-radius:14px;padding:18px;margin:14px 0}}.bar{{height:22px;background:#334155;border-radius:999px;overflow:hidden}}.fill{{height:100%;width:{status['overall_pct']}%;background:#38bdf8}}table{{width:100%;border-collapse:collapse}}td,th{{border-bottom:1px solid #334155;padding:8px;text-align:left}}code{{color:#93c5fd}}pre{{white-space:pre-wrap;background:#020617;border:1px solid #334155;border-radius:10px;padding:10px;max-height:220px;overflow:auto}}.detail{{background:#0b1220;border:1px solid #334155;border-radius:12px;padding:12px;margin:10px 0}}summary{{cursor:pointer}}</style>
<h1>ABC_PROJECT 10k YOLO 학습 준비 대시보드</h1>
<div class='card'><h2>전체 진행률: {status['overall_pct']}%</h2><div class='bar'><div class='fill'></div></div><p><b>현재 단계:</b> {status['current_stage_label']}</p><p>{status['plain_explanation']}</p><p><b>갱신:</b> {status['updated_at']}</p></div>
<div class='card'><h2>단계별 상황</h2><table><tr><th>단계</th><th>상태</th><th>쉬운 설명</th></tr>{''.join(rows)}</table></div>
<div class='card'><h2>프로세스별 작업 상세 요약</h2>{''.join(detail_cards)}</div>
<div class='card'><h2>데이터/시스템</h2><p>새 staging: <code>{status['data']['staging_size']}</code> / YOLO 생성 폴더: <code>{status['data']['generated_yolo_size']}</code></p><p>1k probe 존재: {status['data']['probe_dataset_exists']} / 10k 데이터셋 존재: {status['data']['cpu_10k_dataset_exists']}</p><p>C: 여유: {status['system']['c_free_gb']}GB / WSL 여유: {status['system']['wsl_free_gb']}GB</p><pre>{status['system']['memory']}</pre></div>
<div class='card'><h2>실행 중 프로세스</h2><pre>{procs}</pre></div>
<div class='card'><h2>경고</h2><p>{warnings}</p></div>
"""
    return html.encode('utf-8')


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
            body = render_html(status)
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
    REPORTS.mkdir(parents=True, exist_ok=True)
    print(f'ABC 10k dashboard: http://127.0.0.1:{PORT}', flush=True)
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
