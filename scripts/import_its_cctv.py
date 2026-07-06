#!/usr/bin/env python3
"""국가교통정보센터(ITS) OpenAPI에서 세종시 도로 CCTV를 가져와 등록한다.

목표 필터:
- 세종시 내부만: 좌표 범위 조회 + Kakao 좌표→행정구역으로 '세종특별자치시' 확정
- 도로 관련만: ITS API 자체가 도로 CCTV 전용 (국도 its + 고속도로 ex, cctvType=1 스트리밍)
- 기존 연동분과 중복 제거: 로컬 DB의 카메라와 좌표 150m 이내면 제외

등록 방식은 기존 세종 카메라와 동일: 로컬 SQLite(연결 번호 201번대, emd 구역 자동)
+ Supabase 미러(cctv_cameras/hls 엔드포인트). HLS URL은 브라우저가 직접 재생.

주의: ITS 스트림 URL에는 발급받은 인증키가 포함된다. DB에만 저장되고 git에는
올라가지 않지만, 대시보드 로그인 사용자는 DevTools에서 URL을 볼 수 있다.

실행 (서버에서, ITS_API_KEY는 .env.local에):
    python3 scripts/import_its_cctv.py            # dry-run (조회·필터 결과만)
    python3 scripts/import_its_cctv.py --apply
"""
from __future__ import annotations

from pathlib import Path
import argparse
import importlib.util
import json
import math
import os
import sqlite3
import urllib.parse
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
# 세종시 경계 상자 (여유 포함)
BBOX = {'minX': 127.05, 'maxX': 127.42, 'minY': 36.41, 'maxY': 36.73}
DUP_RADIUS_M = 150.0
CONNECTION_ID_BASE = 201  # 세종시망 1~48, 테스트 101과 분리된 대역


def load_server_module():
    spec = importlib.util.spec_from_file_location('ops_dashboard_server_its', ROOT / 'apps/ops_dashboard/server.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def distance_m(lat1, lng1, lat2, lng2):
    kx = math.cos(math.radians((lat1 + lat2) / 2)) * 111320.0
    return math.hypot((lat1 - lat2) * 110574.0, (lng1 - lng2) * kx)


def fetch_its(api_key: str, road_type: str) -> list[dict]:
    params = {
        'apiKey': api_key, 'type': road_type, 'cctvType': '1',
        'minX': BBOX['minX'], 'maxX': BBOX['maxX'], 'minY': BBOX['minY'], 'maxY': BBOX['maxY'],
        'getType': 'json',
    }
    url = 'https://openapi.its.go.kr:9443/cctvInfo?' + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=15) as res:
        payload = json.loads(res.read().decode('utf-8'))
    data = ((payload.get('response') or {}).get('data')) or []
    if isinstance(data, dict):
        data = [data]
    items = []
    for row in data:
        try:
            items.append({
                'name': str(row.get('cctvname') or '').strip(),
                'url': str(row.get('cctvurl') or '').strip(),
                'lat': float(row.get('coordy')),
                'lng': float(row.get('coordx')),
                'road_type': road_type,
            })
        except (TypeError, ValueError):
            continue
    return [i for i in items if i['name'] and i['url']]


def kakao_region(rest_key: str, lat: float, lng: float) -> dict:
    url = 'https://dapi.kakao.com/v2/local/geo/coord2regioncode.json?x={}&y={}'.format(lng, lat)
    req = urllib.request.Request(url, headers={'Authorization': 'KakaoAK ' + rest_key})
    with urllib.request.urlopen(req, timeout=10) as res:
        docs = json.load(res).get('documents') or []
    admin = next((d for d in docs if d.get('region_type') == 'H'), docs[0] if docs else {})
    return {'sido': str(admin.get('region_1depth_name') or ''), 'emd': str(admin.get('region_3depth_name') or ''),
            'address': ' '.join(x for x in [admin.get('region_1depth_name'), admin.get('region_2depth_name'), admin.get('region_3depth_name')] if x)}


def existing_cameras(server) -> list[dict]:
    return [c for c in server.operator_list('cctv') if c.get('lat') is not None and c.get('lng') is not None]


def next_connection_id(server) -> int:
    used = set()
    for c in server.operator_list('cctv'):
        cid = server.flat_camera_id(c)
        if cid.isdigit():
            used.add(int(cid))
    n = CONNECTION_ID_BASE
    while n in used:
        n += 1
    return n


def register_local(server, cam: dict, connection_id: str):
    now = server.kst_now()
    data = {'camera_connection_id': connection_id, 'emd': cam['emd'], 'hls_url': cam['url'],
            'source': 'its_openapi', 'its_road_type': cam['road_type'], 'has_stream': True}
    conn = sqlite3.connect(ROOT / 'data/product.db')
    conn.execute('INSERT INTO operator_records (id,kind,title,status,lat,lng,address_text,data_json,created_at_kst,updated_at_kst) VALUES (?,?,?,?,?,?,?,?,?,?)',
                 (str(uuid.uuid4()), 'cctv', cam['name'], 'active', cam['lat'], cam['lng'], cam['address'],
                  json.dumps(data, ensure_ascii=False), now, now))
    conn.commit()
    conn.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='ITS 세종 도로 CCTV 가져오기 (dry-run 기본)')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--limit', type=int, default=0, help='등록 수 제한 (0=전부)')
    parser.add_argument('--dump', default='', help='ITS 조회 결과를 파일로 저장만 (IP 제한 우회: 허용된 망에서 실행)')
    parser.add_argument('--input', default='', help='--dump 파일에서 읽기 (ITS 직접 조회 생략)')
    args = parser.parse_args(argv)

    fetched = []
    if args.input:
        fetched = json.load(open(args.input, encoding='utf-8'))
        print('입력 파일 사용: {}대'.format(len(fetched)))
    else:
        api_key = (os.getenv('ITS_API_KEY') or '').strip()
        if not api_key:
            print('ITS_API_KEY 없음 — .env.local에 추가 필요')
            return 1
        for road_type in ('its', 'ex'):
            try:
                rows = fetch_its(api_key, road_type)
                print('ITS 조회 [{}]: {}대'.format(road_type, len(rows)))
                fetched.extend(rows)
            except Exception as exc:
                print('ITS 조회 실패 [{}]: {}'.format(road_type, str(exc)[:200]))
    if args.dump:
        json.dump(fetched, open(args.dump, 'w', encoding='utf-8'), ensure_ascii=False)
        print('저장: {} ({}대) — 서버로 옮겨 --input 으로 사용'.format(args.dump, len(fetched)))
        return 0

    server = load_server_module()
    rest_key = (os.getenv('KAKAO_REST_API_KEY') or '').strip()
    if not rest_key:
        print('KAKAO_REST_API_KEY 없음 (행정구역 확정에 필요)')
        return 1

    # API 결과 내부 중복(같은 좌표) 정리
    unique = []
    for cam in fetched:
        if any(distance_m(cam['lat'], cam['lng'], u['lat'], u['lng']) < 30 for u in unique):
            continue
        unique.append(cam)

    existing = existing_cameras(server)
    kept, skipped_dup, skipped_region = [], 0, 0
    for cam in unique:
        if any(distance_m(cam['lat'], cam['lng'], float(e['lat']), float(e['lng'])) < DUP_RADIUS_M for e in existing):
            skipped_dup += 1
            continue
        region = kakao_region(rest_key, cam['lat'], cam['lng'])
        if not region['sido'].startswith('세종'):
            skipped_region += 1
            continue
        cam['emd'] = region['emd']
        cam['address'] = region['address']
        kept.append(cam)

    if args.limit:
        kept = kept[:args.limit]
    print('---')
    print('후보 {}대 → 기존 중복 제외 {}대, 세종 외 제외 {}대 → 신규 {}대'.format(len(unique), skipped_dup, skipped_region, len(kept)))
    for cam in kept:
        print('{} [{}] {} ({:.5f},{:.5f}) {}'.format('[dry-run]' if not args.apply else 'register',
              cam['road_type'], cam['name'], cam['lat'], cam['lng'], cam['emd']))

    if not args.apply:
        print('DRY-RUN — 목록 확인 후 --apply 로 등록 (로컬 + Supabase 백필 안내 출력)')
        return 0

    for cam in kept:
        cid = str(next_connection_id(server))
        register_local(server, cam, cid)
        print('registered local: {} (연결 번호 {})'.format(cam['name'], cid))
    print('---')
    print('APPLIED {}대. Supabase 미러는 다음 명령으로: python3 scripts/backfill_cctv_to_supabase.py --apply'.format(len(kept)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
