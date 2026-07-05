#!/usr/bin/env python3
"""Link each Supabase camera to its nearest registered jurisdiction.

Completes the 사건 → 카메라 → 관할 → 연락처 chain: cameras backfilled from the
local DB have jurisdiction_id NULL, so the normalized DB cannot answer
"이 카메라 담당 기관" until linked. Nearest is computed from real registered
coordinates (both sides came from Kakao lookups / city data — no fabricated rows).

Safety: dry-run by default (prints the plan); writes with --apply.
Idempotent: only touches cameras whose jurisdiction_id is NULL unless --relink.

Run on the CPU server:
    python3 scripts/link_cameras_to_jurisdictions.py            # dry-run
    python3 scripts/link_cameras_to_jurisdictions.py --apply
"""
from __future__ import annotations

from pathlib import Path
import argparse
import importlib.util
import math
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]


def load_server_module():
    spec = importlib.util.spec_from_file_location('ops_dashboard_server_link', ROOT / 'apps/ops_dashboard/server.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def distance_km(lat1, lng1, lat2, lng2):
    # 소구역(세종시) 최근접 비교용 등장방형 근사 — 순위 결정에 충분
    kx = math.cos(math.radians((lat1 + lat2) / 2)) * 111.32
    return math.hypot((lat1 - lat2) * 110.57, (lng1 - lng2) * kx)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Link cameras to nearest jurisdiction (dry-run by default).')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--relink', action='store_true', help='already-linked cameras too')
    args = parser.parse_args(argv)

    server = load_server_module()
    base, key = server.product_db_supabase_config()
    if not base or not key:
        print('SUPABASE env missing — .env.local 로드 실패')
        return 1

    jurisdictions, err = server.supabase_rest_json('GET', 'jurisdictions', query='is_active=eq.true&select=id,name,lat,lng')
    if err or not jurisdictions:
        print('관할 조회 실패 또는 0건:', err)
        return 1
    jurisdictions = [j for j in jurisdictions if j.get('lat') is not None and j.get('lng') is not None]
    cameras, err = server.supabase_rest_json('GET', 'cctv_cameras', query='select=id,operator_label,lat,lng,jurisdiction_id&order=source_ref')
    if err:
        print('카메라 조회 실패:', err)
        return 1

    linked = 0
    skipped = 0
    per_jurisdiction = {}
    for cam in cameras:
        if cam.get('jurisdiction_id') and not args.relink:
            skipped += 1
            continue
        if cam.get('lat') is None or cam.get('lng') is None:
            print('skip (위치 없음):', cam.get('operator_label'))
            continue
        nearest = min(jurisdictions, key=lambda j: distance_km(float(cam['lat']), float(cam['lng']), float(j['lat']), float(j['lng'])))
        dist = distance_km(float(cam['lat']), float(cam['lng']), float(nearest['lat']), float(nearest['lng']))
        per_jurisdiction[nearest['name']] = per_jurisdiction.get(nearest['name'], 0) + 1
        if args.apply:
            _, err = server.supabase_rest_json('PATCH', 'cctv_cameras', {'jurisdiction_id': nearest['id']},
                                               query='id=eq.' + urllib.parse.quote(str(cam['id']), safe=''))
            if err:
                print('FAIL:', cam.get('operator_label'), err)
                continue
        print('{} {} → {} ({:.1f}km)'.format('linked' if args.apply else '[dry-run]', cam.get('operator_label'), nearest['name'], dist))
        linked += 1
    print('---')
    mode = 'APPLIED' if args.apply else 'DRY-RUN (재실행 시 --apply)'
    print('{} | 연결 {}대, 기존 유지 {}대 | 분포: {}'.format(mode, linked, skipped, per_jurisdiction))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
