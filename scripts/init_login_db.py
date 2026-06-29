#!/usr/bin/env python3
"""Initialize or update local employee login DB without storing plaintext passwords.

This script writes only to the local auth SQLite DB (default: data/auth.db). It never
prints or writes the supplied plaintext password; only a PBKDF2 hash and random salt
are stored.
"""
from __future__ import annotations

from pathlib import Path
import argparse
import datetime
import getpass
import hashlib
import hmac
import os
import secrets
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / os.getenv('OPS_DASHBOARD_DB_PATH', 'data/auth.db')
ALLOWED_ROLES = {'viewer', 'operator', 'cctv_manager', 'supervisor'}
PBKDF2_ITERATIONS = 310_000


def kst_now() -> str:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).strftime('%Y-%m-%d %H:%M:%S KST')


def hash_password(password: str, *, salt_hex: str | None = None) -> tuple[str, str]:
    if not password:
        raise ValueError('password must not be empty')
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, PBKDF2_ITERATIONS)
    return salt.hex(), digest.hex()


def verify_password(password: str, salt_hex: str, password_hash: str) -> bool:
    _, digest = hash_password(password, salt_hex=salt_hex)
    return hmac.compare_digest(digest, password_hash)


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS employee_accounts (
        employee_id TEXT PRIMARY KEY,
        password_hash TEXT NOT NULL,
        salt TEXT NOT NULL,
        hash_algorithm TEXT NOT NULL DEFAULT 'pbkdf2_sha256',
        hash_iterations INTEGER NOT NULL DEFAULT 310000,
        role TEXT NOT NULL,
        display_name TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at_kst TEXT NOT NULL,
        updated_at_kst TEXT NOT NULL
    )""")


def upsert_employee(db_path: Path, employee_id: str, password: str, role: str, display_name: str) -> dict:
    employee_id = employee_id.strip()
    display_name = display_name.strip()
    if not employee_id:
        raise ValueError('employee_id is required')
    if role not in ALLOWED_ROLES:
        raise ValueError(f'role must be one of: {", ".join(sorted(ALLOWED_ROLES))}')
    if not display_name:
        raise ValueError('display_name is required')
    salt, digest = hash_password(password)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    now = kst_now()
    conn = sqlite3.connect(db_path)
    try:
        ensure_schema(conn)
        conn.execute(
            """INSERT INTO employee_accounts(
                employee_id, password_hash, salt, hash_algorithm, hash_iterations,
                role, display_name, is_active, created_at_kst, updated_at_kst
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(employee_id) DO UPDATE SET
                password_hash=excluded.password_hash,
                salt=excluded.salt,
                hash_algorithm=excluded.hash_algorithm,
                hash_iterations=excluded.hash_iterations,
                role=excluded.role,
                display_name=excluded.display_name,
                is_active=1,
                updated_at_kst=excluded.updated_at_kst""",
            (employee_id, digest, salt, 'pbkdf2_sha256', PBKDF2_ITERATIONS, role, display_name, 1, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return {'db_path': str(db_path), 'employee_id': employee_id, 'role': role, 'display_name': display_name, 'updated_at_kst': now}


def read_password(args: argparse.Namespace) -> str:
    if args.password_stdin:
        return sys.stdin.readline().rstrip('\n')
    env_password = os.getenv('INITIAL_EMPLOYEE_PASSWORD')
    if env_password:
        return env_password
    return getpass.getpass('Initial employee password (not echoed): ')


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Create/update a local employee login account without exposing plaintext password.')
    parser.add_argument('--db-path', default=str(DEFAULT_DB), help='local SQLite auth DB path; default uses OPS_DASHBOARD_DB_PATH or data/auth.db')
    parser.add_argument('--employee-id', default=os.getenv('INITIAL_EMPLOYEE_ID', 'operator01'))
    parser.add_argument('--display-name', default=os.getenv('INITIAL_EMPLOYEE_DISPLAY_NAME', '초기 관리자'))
    parser.add_argument('--role', default=os.getenv('INITIAL_EMPLOYEE_ROLE', 'supervisor'), choices=sorted(ALLOWED_ROLES))
    parser.add_argument('--password-stdin', action='store_true', help='read password from stdin; never prints the value')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        result = upsert_employee(Path(args.db_path), args.employee_id, read_password(args), args.role, args.display_name)
    except Exception as exc:
        print(f'failed to initialize login db: {exc}', file=sys.stderr)
        return 1
    print('initialized login db:', result['db_path'])
    print('employee_id:', result['employee_id'])
    print('role:', result['role'])
    print('display_name:', result['display_name'])
    print('password_plaintext_printed: false')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
