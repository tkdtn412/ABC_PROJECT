#!/usr/bin/env python3
from pathlib import Path
import sqlite3
ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / 'data' / 'auth.db'
DB.parent.mkdir(parents=True, exist_ok=True)
conn = sqlite3.connect(DB)
conn.execute("""CREATE TABLE IF NOT EXISTS employee_accounts (
    employee_id TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    role TEXT NOT NULL,
    display_name TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at_kst TEXT NOT NULL
)""")
conn.execute('DELETE FROM employee_accounts WHERE employee_id=?', ('operator01',))
conn.execute('INSERT INTO employee_accounts(employee_id,password_hash,salt,role,display_name,is_active,created_at_kst) VALUES (?,?,?,?,?,?,?)',
             ('operator01', '2445c07ef531a9f4fa7a2644c1a70bf6b608aa48e8d90d532f3ac15bbb5ff807', '329547c7a4d693bb0d3d5cf15e5ef877', 'supervisor', '초기 관리자', 1, '2026-06-30 03:12:45 KST'))
conn.commit()
print('initialized login db:', DB)
print('employee_id: operator01')
print('role: supervisor')
