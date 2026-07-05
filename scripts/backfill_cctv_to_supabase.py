#!/usr/bin/env python3
"""Backfill locally registered CCTV cameras into the Supabase product DB.

The dashboard's camera sync runs only on register/update, so cameras that were
seeded straight into the local SQLite (e.g. the 48 Sejong public-HLS cameras)
never reached Supabase. This script mirrors them once:

- cctv_cameras: upsert by source_ref (= local camera_connection_id)
- cctv_stream_endpoints: hls_url -> transport 'hls' (active),
  rtsp_url -> transport 'rtsp' (inactive, registry only)

Safety:
- Dry-run by default; writes only with --apply.
- Mirrors REAL operator-registered rows only (kind='cctv'); events are never
  backfilled (bulk auto-generated rows stay local by policy).
- Uses server-side service-role env from .env.local via server.py's loader;
  never prints key values.
- No frame bytes, no raw video, metadata only.

Run on the CPU server:
    python3 scripts/backfill_cctv_to_supabase.py            # dry-run
    python3 scripts/backfill_cctv_to_supabase.py --apply
"""
from __future__ import annotations

from pathlib import Path
import argparse
import importlib.util
import json
import sqlite3
import sys
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]


def load_server_module():
    spec = importlib.util.spec_from_file_location('ops_dashboard_server_backfill', ROOT / 'apps/ops_dashboard/server.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def local_cctv_rows(db_path: Path) -> list[dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM operator_records WHERE kind='cctv' ORDER BY id").fetchall()
    conn.close()
    items = []
    for row in rows:
        data = json.loads(row['data_json']) if row['data_json'] else {}
        items.append({
            'title': row['title'],
            'status': row['status'],
            'lat': row['lat'],
            'lng': row['lng'],
            'address_text': row['address_text'] or '',
            'data': data,
        })
    return items


def camera_payload(server, item: dict) -> tuple[str | None, dict | None, str]:
    """Return (source_ref, payload, skip_reason)."""
    data = item['data']
    source_ref = str(data.get('source_ref') or data.get('camera_connection_id') or '').strip()
    if not source_ref:
        return None, None, 'source_ref/camera_connection_id missing'
    if item['lat'] is None or item['lng'] is None:
        return source_ref, None, 'lat/lng missing'
    note_bits = ['backfill=local_sqlite']
    for key in ('emd', 'ctlr_id', 'source'):
        if data.get(key):
            note_bits.append('{}={}'.format(key, data[key]))
    payload = {
        'operator_label': str(item['title'] or 'CCTV').strip(),
        'status': server.normalize_cctv_status_for_product_db(str(item['status'] or 'pending_review')),
        'address_text': str(item['address_text'] or ''),
        'location_note': str(data.get('emd') or ''),
        'lat': float(item['lat']),
        'lng': float(item['lng']),
        'geom': 'POINT({} {})'.format(item['lng'], item['lat']),
        'source_ref': source_ref,
        'operator_note': '; '.join(note_bits),
    }
    return source_ref, payload, ''


def endpoint_plans(data: dict) -> list[dict]:
    plans = []
    if data.get('hls_url'):
        plans.append({'transport': 'hls', 'endpoint_ref': str(data['hls_url']), 'is_active': True})
    if data.get('rtsp_url'):
        plans.append({'transport': 'rtsp', 'endpoint_ref': str(data['rtsp_url']), 'is_active': False})
    return plans


def upsert_camera(server, source_ref: str, payload: dict) -> tuple[str, str]:
    """Upsert by source_ref (GET then PATCH/POST). Returns (camera_uuid, action)."""
    query = 'source_ref=eq.{}&select=id'.format(urllib.parse.quote(source_ref, safe=''))
    existing, err = server.supabase_rest_json('GET', 'cctv_cameras', query=query)
    if err:
        raise RuntimeError('camera select failed: {}'.format(err))
    if existing:
        camera_id = str(existing[0]['id'])
        _, err = server.supabase_rest_json('PATCH', 'cctv_cameras', payload, query='id=eq.{}'.format(urllib.parse.quote(camera_id, safe='')))
        action = 'updated'
    else:
        saved, err = server.supabase_rest_json('POST', 'cctv_cameras', payload)
        camera_id = str(saved[0]['id']) if saved else ''
        action = 'created'
    if err:
        raise RuntimeError('camera save failed: {}'.format(err))
    return camera_id, action


def upsert_endpoint(server, camera_id: str, plan: dict) -> str:
    query = 'camera_id=eq.{}&transport=eq.{}&select=id'.format(
        urllib.parse.quote(camera_id, safe=''), urllib.parse.quote(plan['transport'], safe=''))
    existing, err = server.supabase_rest_json('GET', 'cctv_stream_endpoints', query=query)
    if err:
        raise RuntimeError('endpoint select failed: {}'.format(err))
    payload = {'camera_id': camera_id, **plan}
    if existing:
        _, err = server.supabase_rest_json('PATCH', 'cctv_stream_endpoints', payload, query='id=eq.{}'.format(urllib.parse.quote(str(existing[0]['id']), safe='')))
        action = 'updated'
    else:
        _, err = server.supabase_rest_json('POST', 'cctv_stream_endpoints', payload)
        action = 'created'
    if err:
        raise RuntimeError('endpoint save failed: {}'.format(err))
    return action


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Backfill local CCTV rows into Supabase (dry-run by default).')
    parser.add_argument('--db', default=str(ROOT / 'data/product.db'))
    parser.add_argument('--apply', action='store_true', help='actually write to Supabase')
    args = parser.parse_args(argv)

    server = load_server_module()
    base, key = server.product_db_supabase_config()
    if args.apply and (not base or not key):
        print('SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY missing — .env.local 로드 실패')
        return 1

    items = local_cctv_rows(Path(args.db))
    print('local cctv rows: {}'.format(len(items)))
    stats = {'cameras': 0, 'created': 0, 'updated': 0, 'endpoints': 0, 'skipped': []}
    for item in items:
        source_ref, payload, skip = camera_payload(server, item)
        plans = endpoint_plans(item['data'])
        if skip:
            stats['skipped'].append('{} ({})'.format(item['title'], skip))
            continue
        if not args.apply:
            print('[dry-run] {} (source_ref={}) endpoints: {}'.format(
                payload['operator_label'], source_ref, ','.join(p['transport'] for p in plans) or '-'))
            continue
        camera_id, action = upsert_camera(server, source_ref, payload)
        stats['cameras'] += 1
        stats[action] += 1
        for plan in plans:
            upsert_endpoint(server, camera_id, plan)
            stats['endpoints'] += 1
        print('{} {} (source_ref={}, endpoints={})'.format(action, payload['operator_label'], source_ref, len(plans)))
    print('---')
    mode = 'APPLIED' if args.apply else 'DRY-RUN (재실행 시 --apply)'
    print('{} | cameras synced: {} (created {}, updated {}), endpoints: {}, skipped: {}'.format(
        mode, stats['cameras'], stats['created'], stats['updated'], stats['endpoints'], len(stats['skipped'])))
    for line in stats['skipped']:
        print('  skipped:', line)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
