#!/usr/bin/env python3
"""Show local login account status without exposing password hashes, salts, or secrets.

This is a user/operator support command for confirming which employee IDs are
registered in the local auth DB. It is read-only and intentionally omits all
credential material.
"""
from __future__ import annotations

from pathlib import Path
import argparse
import datetime
import json
import os
import sqlite3

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / os.getenv('OPS_DASHBOARD_DB_PATH', 'data/auth.db')
DEFAULT_URL = os.getenv('OPS_DASHBOARD_PUBLIC_URL') or os.getenv('OPS_DASHBOARD_LOCAL_URL') or 'http://127.0.0.1:8000'
SAFE_COLUMNS = ['employee_id', 'role', 'display_name', 'is_active', 'created_at_kst', 'updated_at_kst']


def kst_now() -> str:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).strftime('%Y-%m-%d %H:%M:%S KST')


def list_accounts(db_path: Path) -> dict:
    result = {
        'resource': 'login-account-status',
        'db_path': str(db_path),
        'db_exists': db_path.exists(),
        'accounts': [],
        'account_count': 0,
        'returns_secret_values': False,
        'password_plaintext_returned': False,
        'password_hash_returned': False,
        'salt_returned': False,
        'writes_enabled': False,
        'creates_product_row': False,
        'updates_product_row': False,
        'updated_at_kst': kst_now(),
    }
    if not db_path.exists():
        return result
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='employee_accounts'"
        ).fetchone()
        if not table:
            return result
        columns = {row['name'] for row in conn.execute('PRAGMA table_info(employee_accounts)').fetchall()}
        select_columns = [column for column in SAFE_COLUMNS if column in columns]
        if not select_columns:
            return result
        rows = conn.execute(
            f"SELECT {', '.join(select_columns)} FROM employee_accounts ORDER BY employee_id"
        ).fetchall()
    finally:
        conn.close()
    accounts = []
    for row in rows:
        account = {key: row[key] if key in row.keys() else '' for key in SAFE_COLUMNS}
        account['is_active'] = account['is_active'] if account['is_active'] != '' else 1
        accounts.append(account)
    result['accounts'] = accounts
    result['account_count'] = len(result['accounts'])
    return result


def format_text(payload: dict, access_url: str) -> str:
    lines = [
        f"접속 주소: {access_url}",
        f"로그인 DB 확인: {'있음' if payload['db_exists'] else '없음'}",
        f"등록 계정 수: {payload['account_count']}",
        "비밀번호/해시/salt 출력: 없음",
    ]
    if payload['accounts']:
        lines.append('등록 계정:')
        for account in payload['accounts']:
            active = '활성' if account['is_active'] else '비활성'
            lines.append(
                f"- {account['employee_id']} / {account['display_name']} / {account['role']} / {active} / updated {account['updated_at_kst']}"
            )
    else:
        lines.append('등록 계정: 없음')
    return '\n'.join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Show login account status without exposing credential values.')
    parser.add_argument('--db-path', default=str(DEFAULT_DB), help='local SQLite auth DB path; default uses OPS_DASHBOARD_DB_PATH or data/auth.db')
    parser.add_argument('--access-url', default=DEFAULT_URL, help='URL to display for the dashboard; defaults to runtime env or localhost')
    parser.add_argument('--json', action='store_true', help='print machine-readable JSON status')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    payload = list_accounts(Path(args.db_path))
    payload['access_url'] = args.access_url
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_text(payload, args.access_url))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
