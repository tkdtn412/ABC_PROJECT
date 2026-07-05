#!/usr/bin/env python3
"""Validate product DB migration safety without connecting to PostgreSQL.

Checks are static only: no network, no DB connection, no product-row creation.
"""
from __future__ import annotations

from pathlib import Path
import argparse
import datetime
import json
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MIGRATION = ROOT / 'product_db/migrations/001_initial_empty_product_schema.sql'
ALLOWED_CCTV_STATUS_VALUES = ['active', 'offline', 'inactive', 'pending_review']
FORBIDDEN_VALUE_HINTS = [
    'password=',
    'api_key=',
    'private_key=',
    'actual-secret-value',
    'secret_value',
]
RAW_VIDEO_HINTS = ['raw_video', 'video_blob', 'video_bytes', 'original_video']


def kst_now() -> str:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).strftime('%Y-%m-%d %H:%M:%S KST')


def _strip_sql_comments(sql: str) -> str:
    sql = re.sub(r'/\*.*?\*/', '', sql, flags=re.S)
    return '\n'.join(line.split('--', 1)[0] for line in sql.splitlines())


def _insert_statements(sql_without_comments: str) -> list[str]:
    return [stmt.strip() for stmt in re.findall(r'\binsert\s+into\b[^;]*;?', sql_without_comments, flags=re.I)]


def _extract_cctv_status_values(sql_without_comments: str) -> list[str]:
    match = re.search(r'cctv_cameras_status_check\s+CHECK\s*\(\s*status\s+IN\s*\(([^)]*)\)', sql_without_comments, flags=re.I | re.S)
    if not match:
        return []
    return re.findall(r"'([^']+)'", match.group(1))


def validate_migration(path: Path = DEFAULT_MIGRATION) -> dict:
    sql = path.read_text()
    lowered = sql.lower()
    sql_without_comments = _strip_sql_comments(sql)
    insert_statements = _insert_statements(sql_without_comments)
    migration_status_values = _extract_cctv_status_values(sql_without_comments)
    secret_hits = [hint for hint in FORBIDDEN_VALUE_HINTS if hint in lowered]
    raw_video_hits = [hint for hint in RAW_VIDEO_HINTS if hint in lowered]
    # The cctv status contract only binds migrations that define the cctv_cameras
    # table or its status check; follow-up migrations (RLS, triggers, publication)
    # have no status list to compare.
    defines_cctv_table = bool(re.search(r'create\s+table\s+(if\s+not\s+exists\s+)?cctv_cameras\b', sql_without_comments, flags=re.I))
    status_check_applicable = defines_cctv_table or bool(migration_status_values)
    status_contract_aligned = (migration_status_values == ALLOWED_CCTV_STATUS_VALUES) if status_check_applicable else True
    valid = not insert_statements and not secret_hits and not raw_video_hits and status_contract_aligned
    return {
        'resource': 'product-migration-safety-validation',
        'migration_path': str(path),
        'valid': valid,
        'creates_product_row': False,
        'insert_statements_found': insert_statements,
        'secret_values_detected': bool(secret_hits),
        'secret_hint_count': len(secret_hits),
        'raw_video_storage_enabled': bool(raw_video_hits),
        'raw_video_hint_count': len(raw_video_hits),
        'allowed_cctv_status_values': ALLOWED_CCTV_STATUS_VALUES,
        'migration_cctv_status_values': migration_status_values,
        'status_check_applicable': status_check_applicable,
        'status_contract_aligned': status_contract_aligned,
        'network_attempted': False,
        'db_connection_attempted': False,
        'updated_at_kst': kst_now(),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Validate product DB migration safety without connecting to a DB.')
    parser.add_argument('--migration', default=str(DEFAULT_MIGRATION))
    parser.add_argument('--json', action='store_true')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    payload = validate_migration(Path(args.migration))
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print('제품 DB migration 안전 검사:', '통과' if payload['valid'] else '실패')
        print('제품 DB seed 없음:', not payload['insert_statements_found'])
        print('status 계약 일치:', payload['status_contract_aligned'])
        print('DB 연결 시도:', payload['db_connection_attempted'])
    return 0 if payload['valid'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
