"""Supabase road_events mirror + browser realtime wiring tests.

Static and local-only: no network calls, no real Supabase project needed.
supabase_rest_json is monkeypatched wherever a call would leave the process.
"""
from pathlib import Path
import importlib.util
import os
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_002 = ROOT / 'product_db/migrations/002_realtime_rls_and_triggers.sql'
PRODUCT_TABLES = [
    'cctv_cameras', 'cctv_stream_endpoints', 'jurisdictions', 'jurisdiction_contacts',
    'road_events', 'operator_action_logs', 'report_requests', 'operator_settings',
]
REALTIME_TABLES = ['cctv_cameras', 'cctv_stream_endpoints', 'road_events']

SUPABASE_ENV_KEYS = [
    'SUPABASE_URL', 'SUPABASE_REST_URL', 'SUPABASE_SERVICE_ROLE_KEY', 'SUPABASE_SECRET_KEY',
    'NEXT_PUBLIC_SUPABASE_URL', 'NEXT_PUBLIC_SUPABASE_ANON_KEY', 'SUPABASE_PUBLISHABLE_KEY',
    'SUPABASE_ANON_KEY', 'PYTEST_CURRENT_TEST', 'ALLOW_PRODUCT_DB_SYNC_DURING_TESTS',
]


def load_server_module(tmpdir):
    os.environ['OPS_DASHBOARD_PRODUCT_DB_PATH'] = str(Path(tmpdir) / 'product_test.db')
    os.environ['OPS_DASHBOARD_DB_PATH'] = str(Path(tmpdir) / 'auth_test.db')
    spec = importlib.util.spec_from_file_location('ops_dashboard_server_sbtest', ROOT / 'apps/ops_dashboard/server.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EnvSandbox:
    def __enter__(self):
        self.saved = {key: os.environ.get(key) for key in SUPABASE_ENV_KEYS}
        for key in SUPABASE_ENV_KEYS:
            os.environ.pop(key, None)
        return self

    def __exit__(self, *exc):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False


class Migration002Test(unittest.TestCase):
    def setUp(self):
        self.sql = MIGRATION_002.read_text()

    def test_no_product_rows_created(self):
        self.assertNotRegex(self.sql.lower(), r'\binsert\s+into\b')

    def test_rls_enabled_on_all_product_tables(self):
        for table in PRODUCT_TABLES:
            self.assertIn(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;', self.sql, table)

    def test_anon_read_policies_limited_to_dashboard_tables(self):
        self.assertIn("ARRAY['cctv_cameras','cctv_stream_endpoints','road_events']", self.sql)
        self.assertIn('FOR SELECT TO anon, authenticated USING (true)', self.sql)

    def test_realtime_publication_guarded(self):
        self.assertIn("pg_publication WHERE pubname = 'supabase_realtime'", self.sql)
        self.assertIn('ALTER PUBLICATION supabase_realtime ADD TABLE', self.sql)
        self.assertIn('pg_publication_tables', self.sql)

    def test_triggers_defined(self):
        self.assertIn('CREATE OR REPLACE FUNCTION set_updated_at()', self.sql)
        self.assertIn('CREATE OR REPLACE FUNCTION sync_point_geom()', self.sql)
        self.assertIn('ST_SetSRID(ST_MakePoint(NEW.lng, NEW.lat), 4326)', self.sql)


class RoadEventSyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        with EnvSandbox():
            cls.server = load_server_module(cls.tmpdir.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_kst_text_to_iso(self):
        self.assertEqual(self.server.kst_text_to_iso('2026-07-05 13:00:00 KST'), '2026-07-05T13:00:00+09:00')

    def test_payload_reuses_local_uuid_and_maps_status(self):
        with EnvSandbox():
            payload = self.server.road_event_payload_from_record(
                'rec-1', {'event_type': 'obstacle', 'event_status': 'dismissed', 'camera_id': '1'},
                occurred_at_kst='2026-07-05 13:00:00 KST', lat=36.5, lng=127.2)
        self.assertEqual(payload['id'], 'rec-1')
        self.assertEqual(payload['event_status'], 'resolved')  # dismissed has no Supabase counterpart
        self.assertEqual(payload['event_type'], 'obstacle')
        self.assertEqual(payload['occurred_at'], '2026-07-05T13:00:00+09:00')
        self.assertEqual((payload['lat'], payload['lng']), (36.5, 127.2))
        self.assertNotIn('camera_id', payload)  # no Supabase env -> uuid unresolvable -> omitted

    def test_payload_unknown_status_falls_back_to_open(self):
        with EnvSandbox():
            payload = self.server.road_event_payload_from_record('rec-2', {'event_status': 'weird'})
        self.assertEqual(payload['event_status'], 'open')

    def test_sync_disabled_without_env(self):
        with EnvSandbox():
            result = self.server.sync_road_events_to_product_db([{'id': 'x'}])
        self.assertFalse(result['enabled'])
        self.assertIn('missing', result['reason'])

    def test_sync_skips_empty_payloads(self):
        result = self.server.sync_road_events_to_product_db([])
        self.assertEqual(result['reason'], 'no_payloads')

    def test_sync_upserts_batch_with_id_conflict(self):
        calls = []

        def fake_rest(method, path, payload=None, query='', prefer='return=representation'):
            calls.append({'method': method, 'path': path, 'payload': payload, 'query': query, 'prefer': prefer})
            return payload, None

        with EnvSandbox():
            os.environ['SUPABASE_URL'] = 'https://example.supabase.co'
            os.environ['SUPABASE_SERVICE_ROLE_KEY'] = 'test-service-key'
            original = self.server.supabase_rest_json
            self.server.supabase_rest_json = fake_rest
            try:
                result = self.server.sync_road_events_to_product_db([{'id': 'a'}, {'id': 'b'}])
            finally:
                self.server.supabase_rest_json = original
        self.assertTrue(result['synced'])
        self.assertEqual(result['synced_count'], 2)
        self.assertEqual(len(calls), 1)  # one batch call, not one per event
        self.assertEqual(calls[0]['method'], 'POST')
        self.assertEqual(calls[0]['path'], 'road_events')
        self.assertEqual(calls[0]['query'], 'on_conflict=id')
        self.assertIn('resolution=merge-duplicates', calls[0]['prefer'])

    def test_update_and_delete_target_mirrored_row_by_id(self):
        calls = []

        def fake_rest(method, path, payload=None, query='', prefer='return=representation'):
            calls.append({'method': method, 'path': path, 'payload': payload, 'query': query})
            return [{'id': 'rec-9'}], None

        with EnvSandbox():
            os.environ['SUPABASE_URL'] = 'https://example.supabase.co'
            os.environ['SUPABASE_SERVICE_ROLE_KEY'] = 'test-service-key'
            original = self.server.supabase_rest_json
            self.server.supabase_rest_json = fake_rest
            try:
                updated = self.server.update_road_event_in_product_db('rec-9', {'event_type': 'obstacle', 'event_status': 'assigned'})
                deleted = self.server.delete_road_event_from_product_db('rec-9')
            finally:
                self.server.supabase_rest_json = original
        self.assertTrue(updated['synced'])
        self.assertTrue(deleted['synced'])
        self.assertEqual(calls[0]['method'], 'PATCH')
        self.assertIn('id=eq.rec-9', calls[0]['query'])
        self.assertEqual(calls[0]['payload']['event_status'], 'assigned')
        self.assertEqual(calls[1]['method'], 'DELETE')
        self.assertIn('id=eq.rec-9', calls[1]['query'])

    def test_overlay_detections_report_supabase_sync_state(self):
        packet = {
            'camera_id': '1', 'frame_id': 'f-1',
            'analysis': {'detections': [{'label': 'obstacle', 'project_event_type': 'obstacle', 'confidence': 0.9}]},
        }
        with EnvSandbox():
            result = self.server.persist_overlay_detections_as_events(packet)
        self.assertEqual(result['created_count'], 1)
        self.assertFalse(result['supabase_road_events_synced'])  # env missing -> local only
        self.assertIn('supabase_sync', result)


class CctvBackfillScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        spec = importlib.util.spec_from_file_location('backfill_script', ROOT / 'scripts/backfill_cctv_to_supabase.py')
        cls.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.script)
        with EnvSandbox():
            cls.server = load_server_module(cls.tmpdir.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_camera_payload_uses_connection_id_and_normalizes(self):
        item = {'title': '조치원역 로타리', 'status': 'active', 'lat': 36.6, 'lng': 127.29,
                'address_text': '세종 조치원읍', 'data': {'camera_connection_id': '1', 'emd': '조치원읍', 'ctlr_id': 'C-1'}}
        source_ref, payload, skip = self.script.camera_payload(self.server, item)
        self.assertEqual(skip, '')
        self.assertEqual(source_ref, '1')
        self.assertEqual(payload['status'], 'active')
        self.assertEqual(payload['location_note'], '조치원읍')
        self.assertIn('backfill=local_sqlite', payload['operator_note'])
        self.assertEqual(payload['geom'], 'POINT(127.29 36.6)')

    def test_camera_payload_skips_without_position_or_ref(self):
        no_ref = {'title': 'x', 'status': 'active', 'lat': 1.0, 'lng': 2.0, 'address_text': '', 'data': {}}
        _, payload, skip = self.script.camera_payload(self.server, no_ref)
        self.assertIsNone(payload)
        self.assertIn('missing', skip)
        no_pos = {'title': 'x', 'status': 'active', 'lat': None, 'lng': None, 'address_text': '', 'data': {'camera_connection_id': '7'}}
        _, payload, skip = self.script.camera_payload(self.server, no_pos)
        self.assertIsNone(payload)
        self.assertIn('lat/lng', skip)

    def test_endpoint_plans_map_hls_active_rtsp_inactive(self):
        plans = self.script.endpoint_plans({'hls_url': 'https://x/i.m3u8', 'rtsp_url': 'rtsp://x/1'})
        self.assertEqual([(p['transport'], p['is_active']) for p in plans], [('hls', True), ('rtsp', False)])

    def test_migration_003_allows_hls_transport(self):
        sql = (ROOT / 'product_db/migrations/003_add_hls_transport.sql').read_text()
        self.assertIn("'webrtc','mjpeg','rtsp','hls'", sql)
        self.assertNotRegex(sql.lower(), r'\binsert\s+into\b')


class EventActionFlowTest(unittest.TestCase):
    """수동 접수 → 조치(상태 전환+기록) → 패널 반영까지의 관제사 동선."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        with EnvSandbox():
            cls.server = load_server_module(cls.tmpdir.name)
        import json as _json
        import uuid as _uuid
        conn = cls.server.operator_db_conn()
        conn.execute(
            "INSERT INTO operator_records (id,kind,title,status,lat,lng,address_text,data_json,created_at_kst,updated_at_kst) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (str(_uuid.uuid4()), 'cctv', '너비뜰교차로', 'active', 36.5, 127.25, '세종 고운동',
             _json.dumps({'camera_connection_id': '23', 'emd': '고운동', 'hls_url': 'https://x/i.m3u8'}, ensure_ascii=False),
             cls.server.kst_now(), cls.server.kst_now()))
        conn.execute(
            "INSERT INTO operator_records (id,kind,title,status,lat,lng,address_text,data_json,created_at_kst,updated_at_kst) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (str(_uuid.uuid4()), 'jurisdiction', '세종특별자치시청', 'active', 36.48, 127.289, '세종 한누리대로 2130',
             _json.dumps({'jurisdiction_type': 'local_gov', 'phone_ref': '010-0000-0000', 'contact_label': '테스트'}, ensure_ascii=False),
             cls.server.kst_now(), cls.server.kst_now()))
        conn.commit()
        conn.close()
        cls.user = {'display_name': '테스트 관제'}

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_routing_covers_every_event_type(self):
        for etype in self.server.EVENT_TYPE_LABELS:
            self.assertIn(etype, self.server.EVENT_JURISDICTION_ROUTING)

    def test_unknown_camera_returns_error(self):
        payload = self.server.operator_camera_panel_payload('no-such-cam')
        self.assertIn('error', payload)

    def test_manual_event_then_actions_flow(self):
        with EnvSandbox():
            idle = self.server.operator_camera_panel_payload('23')
            self.assertIsNone(idle['active_event'])
            self.assertEqual(idle['camera']['transport'], 'hls')

            created = self.server.operator_manual_event(
                {'camera_id': '23', 'event_type': 'obstacle', 'operator_note': '차로에 상자'}, self.user)
            self.assertTrue(created['valid'])

            panel = self.server.operator_camera_panel_payload('23')
            self.assertEqual(panel['active_event']['event_status'], 'open')
            self.assertEqual(panel['active_event']['source'], 'manual_operator')
            self.assertTrue(panel['recommendations'])
            self.assertEqual(panel['recommendations'][0]['name'], '세종특별자치시청')  # obstacle → local_gov 우선

            eid = panel['active_event']['id']
            acted = self.server.operator_event_action({'event_id': eid, 'action': 'self_handle', 'memo': '보수반'}, self.user)
            self.assertEqual(acted['event_status'], 'assigned')
            panel = self.server.operator_camera_panel_payload('23')
            self.assertIsNotNone(panel['active_event'])  # 배정 상태도 패널에 남아 종결 가능해야 함
            self.assertEqual(len(panel['action_logs']), 1)

            done = self.server.operator_event_action({'event_id': eid, 'action': 'resolve'}, self.user)
            self.assertEqual(done['event_status'], 'resolved')
            panel = self.server.operator_camera_panel_payload('23')
            self.assertIsNone(panel['active_event'])
            self.assertTrue(panel['recent_events'])

    def test_invalid_inputs_rejected(self):
        with EnvSandbox():
            self.assertFalse(self.server.operator_event_action({'event_id': 'x', 'action': 'hack'}, self.user)['valid'])
            self.assertFalse(self.server.operator_event_action({'event_id': 'no-such', 'action': 'resolve'}, self.user)['valid'])
            self.assertFalse(self.server.operator_manual_event({'camera_id': '23', 'event_type': 'bogus'}, self.user)['valid'])

    def test_dashboard_page_includes_panel_container(self):
        with EnvSandbox():
            page = self.server.operator_dashboard_page({'display_name': '테스트'})
        self.assertIn('rcFsPanel', page)
        self.assertIn('camera-panel', page)

    def test_event_queue_lists_active_open_first_and_drops_closed(self):
        with EnvSandbox():
            first = self.server.operator_manual_event({'camera_id': '23', 'event_type': 'obstacle'}, self.user)
            second = self.server.operator_manual_event({'camera_id': '23', 'event_type': 'accident'}, self.user)
            self.server.operator_event_action({'event_id': first['event_id'], 'action': 'self_handle'}, self.user)
            queue = self.server.operator_event_queue_payload()
            self.assertEqual(queue['open_count'], 1)
            self.assertEqual(queue['assigned_count'], 1)
            self.assertEqual(queue['items'][0]['event_status'], 'open')  # 미확인이 항상 위
            self.assertEqual(queue['items'][0]['camera_title'], '너비뜰교차로')
            self.server.operator_event_action({'event_id': first['event_id'], 'action': 'dismiss'}, self.user)
            self.server.operator_event_action({'event_id': second['event_id'], 'action': 'resolve'}, self.user)
            self.assertEqual(self.server.operator_event_queue_payload()['total_active'], 0)

    def test_dashboard_page_includes_event_queue(self):
        with EnvSandbox():
            page = self.server.operator_dashboard_page({'display_name': '테스트'})
        self.assertIn('rcEqItems', page)
        self.assertIn('event-queue', page)

    def test_multi_monitor_views_split_correctly(self):
        user = {'display_name': '테스트'}
        with EnvSandbox():
            full = self.server.operator_dashboard_page(user)
            video = self.server.operator_dashboard_page(user, view='video')
            console = self.server.operator_dashboard_page(user, view='console')
            mapv = self.server.operator_dashboard_page(user, view='map')
        # 통합: 전부 + 창 분리 버튼
        for key in ('rcWall', '<div class="rc-eqwrap">', 'operatorMap', '창 분리'):
            self.assertIn(key, full)
        # video: 목록+월만, 큐/지도 DOM 없음
        self.assertIn('rcWall', video)
        self.assertNotIn('<div class="rc-eqwrap">', video)
        self.assertNotIn('operatorMap', video)
        # console: 큐+조치 패널만, 영상 요소·HLS 로드 없음 (중복 재생 방지 원칙)
        for key in ('rcEqItems', 'rcFsPanel', 'fsPanelRender'):
            self.assertIn(key, console)
        self.assertNotIn('<video', console)
        self.assertNotIn('hls.min.js', console)
        self.assertNotIn('rcWall', console)
        # map: 지도만 + 카메라 좌표 사전
        self.assertIn('operatorMap', mapv)
        self.assertIn('CAMPOS', mapv)
        self.assertNotIn('<video', mapv)
        # 창 간 동기화는 네 화면 모두
        for page in (full, video, console, mapv):
            self.assertIn('BroadcastChannel', page)
            self.assertNotIn('__PANEL_QUEUE_JS__', page)

    def test_unknown_view_falls_back_to_integrated(self):
        with EnvSandbox():
            page = self.server.operator_dashboard_page({'display_name': '테스트'}, view='hacky')
        self.assertIn('operatorMap', page)
        self.assertIn('rcWall', page)

    def test_ai_detections_deduped_and_positioned(self):
        with EnvSandbox():
            packet = {'camera_id': '23', 'frame_id': 'dd-1', 'analysis': {'detections': [
                {'label': 'a', 'project_event_type': 'pothole', 'confidence': 0.9},
                {'label': 'b', 'project_event_type': 'pothole', 'confidence': 0.8},   # 같은 패킷 중복
                {'label': 'c', 'project_event_type': 'hazard', 'confidence': 0.2},    # 저신뢰
            ]}}
            first = self.server.persist_overlay_detections_as_events(packet)
            self.assertEqual(first['created_count'], 1)
            self.assertEqual(first['suppressed'], {'low_confidence': 1, 'duplicate': 1})
            self.assertEqual(first['event_position_source'], 'camera_location')
            again = self.server.persist_overlay_detections_as_events(
                {'camera_id': '23', 'frame_id': 'dd-2', 'analysis': {'detections': [
                    {'label': 'a', 'project_event_type': 'pothole', 'confidence': 0.95}]}})
            self.assertEqual(again['created_count'], 0)  # 5분 창 내 같은 카메라·유형
            self.assertEqual(again['suppressed']['duplicate'], 1)
            event = next(e for e in self.server.operator_list('event') if e.get('event_type') == 'pothole')
            self.assertEqual(event.get('lat'), 36.5)  # 카메라 위치 복사 → 지도 표시 가능
            self.server.operator_event_action({'event_id': event['id'], 'action': 'dismiss'}, self.user)

    def test_event_history_page_filters_and_shows_action_logs(self):
        with EnvSandbox():
            created = self.server.operator_manual_event({'camera_id': '23', 'event_type': 'weather'}, self.user)
            self.server.operator_event_action({'event_id': created['event_id'], 'action': 'resolve', 'memo': '제설 완료'}, self.user)
            page = self.server.operator_event_history_page(self.user, {})
            for key in ('이벤트 이력', '기상', '너비뜰교차로', '제설 완료', 'hist-filter'):
                self.assertIn(key, page)
            open_only = self.server.operator_event_history_page(self.user, {'event_status': 'open'})
            self.assertNotIn('제설 완료', open_only)

    def test_admin_pages_redesigned(self):
        with EnvSandbox():
            import json as _json
            import uuid as _uuid
            conn = self.server.operator_db_conn()
            conn.execute(
                "INSERT INTO operator_records (id,kind,title,status,lat,lng,address_text,data_json,created_at_kst,updated_at_kst) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (str(_uuid.uuid4()), 'jurisdiction', '세종특별자치시청', 'active', 36.48, 127.289, '세종 한누리대로 2130',
                 _json.dumps({'jurisdiction_type': 'local_gov', 'phone_ref': '010-0000-0000', 'contact_label': '테스트'}, ensure_ascii=False),
                 self.server.kst_now(), self.server.kst_now()))
            conn.commit(); conn.close()
            jur = self.server.operator_jurisdictions_page(self.user, {'saved': '1'})
            for key in ('지자체', '담당 카메라', '저장되었습니다', 'confirm'):
                self.assertIn(key, jur)
            logs = self.server.operator_action_logs_page(self.user)
            self.assertIn('감사 자료', logs)
            self.assertNotIn('새 항목 등록', logs)  # 수기 폼 제거 (자동 기록 원칙)
            cctv = self.server.operator_cctv_management_page(self.user, {'registered': '1'})
            for key in ('저장되었습니다', 'cctvSearch', 'data-search', 'redirect_to'):
                self.assertIn(key, cctv)

    def test_manage_hub_page_links_admin_menus(self):
        with EnvSandbox():
            page = self.server.operator_manage_page(self.user)
        for key in ('CCTV 관리', '관할 기관', '조치 기록', '설정', '/operator/cctv-management'):
            self.assertIn(key, page)

    def test_dashboard_header_opens_history_and_manage_windows(self):
        with EnvSandbox():
            full = self.server.operator_dashboard_page(self.user)
            video = self.server.operator_dashboard_page(self.user, view='video')
        for page in (full, video):
            self.assertIn('rcOpenHistory', page)
            self.assertIn('rcOpenManage', page)
            self.assertIn('/operator/manage', page)


class BrowserRealtimeHtmlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        with EnvSandbox():
            cls.server = load_server_module(cls.tmpdir.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmpdir.cleanup()

    def test_waits_without_public_config(self):
        with EnvSandbox():
            html = self.server.supabase_browser_realtime_html()
        self.assertIn('대기', html)
        self.assertNotIn('createClient', html)

    def test_subscribes_to_road_events_and_never_leaks_service_key(self):
        with EnvSandbox():
            os.environ['NEXT_PUBLIC_SUPABASE_URL'] = 'https://example.supabase.co'
            os.environ['NEXT_PUBLIC_SUPABASE_ANON_KEY'] = 'public-anon-key'
            os.environ['SUPABASE_SERVICE_ROLE_KEY'] = 'secret-service-key'
            html = self.server.supabase_browser_realtime_html(reload_delay_ms=1500, min_reload_interval_ms=30000)
        for table in REALTIME_TABLES:
            self.assertIn("table:'%s'" % table, html)
        self.assertIn('public-anon-key', html)
        self.assertNotIn('secret-service-key', html)
        self.assertIn('const reloadDelayMs=1500;', html)
        self.assertIn('const minReloadIntervalMs=30000;', html)

    def test_dashboard_page_carries_realtime_chip(self):
        with EnvSandbox():
            page = self.server.operator_dashboard_page({'display_name': '테스트 관제'})
        self.assertIn('rc-rt', page)
        self.assertIn('supabaseRealtimeStatus', page)


if __name__ == '__main__':
    unittest.main()
