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
