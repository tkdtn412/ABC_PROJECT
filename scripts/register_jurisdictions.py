#!/usr/bin/env python3
"""Register real jurisdiction agencies (Sejong) with a unified test contact number.

Looks each agency up on Kakao Local (real name/address/coordinates — no fabricated
data), then writes to BOTH stores the dashboard uses:
- local SQLite operator_records (kind='jurisdiction')  ← 관할 기관 화면 목록
- Supabase jurisdictions + jurisdiction_contacts       ← 사건→카메라→관할→연락처 동선

The contact phone number is intentionally a single operator-supplied TEST number
(passed via --phone so no personal number lives in git). Real agency switchboard
numbers are NOT stored to avoid accidental live calls during testing.

Safety: dry-run by default (prints Kakao lookups only); writes with --apply.
Idempotent: upserts by agency name in both stores.

Run on the CPU server:
    python3 scripts/register_jurisdictions.py --phone 010-0000-0000            # dry-run
    python3 scripts/register_jurisdictions.py --phone 010-0000-0000 --apply
"""
from __future__ import annotations

from pathlib import Path
import argparse
import importlib.util
import json
import sqlite3
import urllib.parse
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]

# Real Sejong-area agencies; type follows OPERATOR_SELECT_OPTIONS jurisdiction_type.
AGENCIES = [
    {'query': '세종남부경찰서', 'jurisdiction_type': 'police'},
    {'query': '세종북부경찰서', 'jurisdiction_type': 'police'},
    {'query': '세종소방본부', 'jurisdiction_type': 'fire'},
    {'query': '세종특별자치시청', 'jurisdiction_type': 'local_gov'},
]
REGION = '세종특별자치시'
CONTACT_LABEL = '신고 연락처(테스트)'


def load_server_module():
    spec = importlib.util.spec_from_file_location('ops_dashboard_server_jur', ROOT / 'apps/ops_dashboard/server.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def kakao_lookup(rest_key: str, query: str) -> dict | None:
    url = 'https://dapi.kakao.com/v2/local/search/keyword.json?query=' + urllib.parse.quote(query)
    req = urllib.request.Request(url, headers={'Authorization': 'KakaoAK ' + rest_key})
    with urllib.request.urlopen(req, timeout=10) as resp:
        docs = json.load(resp).get('documents') or []
    compact = query.replace(' ', '')
    for doc in docs:
        if doc.get('place_name', '').replace(' ', '') == compact:
            return doc
    for doc in docs:
        if doc.get('place_name', '').replace(' ', '').startswith(compact):
            return doc
    return docs[0] if docs else None


def upsert_supabase(server, name: str, jtype: str, address: str, lat: float, lng: float, phone: str) -> str:
    q = 'name=eq.{}&select=id'.format(urllib.parse.quote(name, safe=''))
    existing, err = server.supabase_rest_json('GET', 'jurisdictions', query=q)
    if err:
        raise RuntimeError('jurisdictions select failed: {}'.format(err))
    payload = {'name': name, 'region': REGION, 'address_text': address, 'lat': lat, 'lng': lng,
               'geom': 'POINT({} {})'.format(lng, lat), 'is_active': True}
    if existing:
        jid = str(existing[0]['id'])
        _, err = server.supabase_rest_json('PATCH', 'jurisdictions', payload, query='id=eq.' + urllib.parse.quote(jid, safe=''))
        action = 'updated'
    else:
        saved, err = server.supabase_rest_json('POST', 'jurisdictions', payload)
        jid = str(saved[0]['id']) if saved else ''
        action = 'created'
    if err:
        raise RuntimeError('jurisdictions save failed: {}'.format(err))
    cq = 'jurisdiction_id=eq.{}&phone_ref=eq.{}&select=id'.format(urllib.parse.quote(jid, safe=''), urllib.parse.quote(phone, safe=''))
    contact_existing, err = server.supabase_rest_json('GET', 'jurisdiction_contacts', query=cq)
    if err:
        raise RuntimeError('contacts select failed: {}'.format(err))
    contact_payload = {'jurisdiction_id': jid, 'contact_label': CONTACT_LABEL, 'phone_ref': phone,
                       'priority_order': 1, 'is_active': True}
    if contact_existing:
        _, err = server.supabase_rest_json('PATCH', 'jurisdiction_contacts', contact_payload,
                                           query='id=eq.' + urllib.parse.quote(str(contact_existing[0]['id']), safe=''))
    else:
        _, err = server.supabase_rest_json('POST', 'jurisdiction_contacts', contact_payload)
    if err:
        raise RuntimeError('contacts save failed: {}'.format(err))
    return action


def upsert_local(server, name: str, jtype: str, address: str, lat: float, lng: float, phone: str) -> str:
    conn = sqlite3.connect(ROOT / 'data/product.db')
    conn.row_factory = sqlite3.Row
    now = server.kst_now()
    data = {'title': name, 'jurisdiction_type': jtype, 'region': REGION, 'address_text': address,
            'contact_label': CONTACT_LABEL, 'phone_ref': phone, 'source': 'kakao_local_lookup'}
    row = conn.execute("SELECT id FROM operator_records WHERE kind='jurisdiction' AND title=?", (name,)).fetchone()
    if row:
        conn.execute('UPDATE operator_records SET status=?, lat=?, lng=?, address_text=?, data_json=?, updated_at_kst=? WHERE id=?',
                     ('active', lat, lng, address, json.dumps(data, ensure_ascii=False), now, row['id']))
        action = 'updated'
    else:
        conn.execute('INSERT INTO operator_records (id,kind,title,status,lat,lng,address_text,data_json,created_at_kst,updated_at_kst) VALUES (?,?,?,?,?,?,?,?,?,?)',
                     (str(uuid.uuid4()), 'jurisdiction', name, 'active', lat, lng, address, json.dumps(data, ensure_ascii=False), now, now))
        action = 'created'
    conn.commit()
    conn.close()
    return action


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Register real Sejong jurisdictions with a unified test contact (dry-run by default).')
    parser.add_argument('--phone', required=True, help='unified TEST contact number (kept out of git)')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)

    server = load_server_module()
    import os
    rest_key = (os.getenv('KAKAO_REST_API_KEY') or '').strip()
    if not rest_key:
        print('KAKAO_REST_API_KEY missing — .env.local 로드 실패')
        return 1
    if args.apply:
        base, key = server.product_db_supabase_config()
        if not base or not key:
            print('SUPABASE env missing — .env.local 로드 실패')
            return 1

    results = []
    for agency in AGENCIES:
        doc = kakao_lookup(rest_key, agency['query'])
        if not doc:
            print('NOT FOUND on Kakao:', agency['query'])
            continue
        name = doc['place_name']
        address = doc.get('road_address_name') or doc.get('address_name') or ''
        lat, lng = float(doc['y']), float(doc['x'])
        print('{} [{}] {} ({}, {})'.format(name, agency['jurisdiction_type'], address, lat, lng))
        results.append((name, agency['jurisdiction_type'], address, lat, lng))

    if not args.apply:
        print('---')
        print('DRY-RUN — 위 실조회 결과 확인 후 --apply 로 저장 (연락처는 전부 {} 로 통일)'.format(args.phone))
        return 0

    for name, jtype, address, lat, lng in results:
        a1 = upsert_supabase(server, name, jtype, address, lat, lng, args.phone)
        a2 = upsert_local(server, name, jtype, address, lat, lng, args.phone)
        print('saved: {} (supabase {}, local {})'.format(name, a1, a2))
    print('---')
    print('APPLIED | jurisdictions: {}, 연락처 통일: {}'.format(len(results), args.phone))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
