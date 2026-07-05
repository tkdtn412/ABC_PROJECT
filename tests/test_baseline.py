from pathlib import Path
import importlib.util
import json
import sys
import types

ROOT = Path(__file__).resolve().parents[1]


def load_server_module():
    spec = importlib.util.spec_from_file_location('ops_dashboard_server', ROOT / 'apps/ops_dashboard/server.py')
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_gpu_overlay_worker_module():
    spec = importlib.util.spec_from_file_location(
        'abc_gpu_overlay_worker', ROOT / 'tools/gpu_overlay_worker/abc_gpu_overlay_worker.py'
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_slack_gateway_module():
    fake_slack = types.ModuleType('slack_sdk')
    fake_slack.WebClient = object
    fake_socket_mode = types.ModuleType('slack_sdk.socket_mode')
    fake_socket_mode.SocketModeClient = object
    fake_socket_response = types.ModuleType('slack_sdk.socket_mode.response')
    fake_socket_response.SocketModeResponse = object
    old_modules = {
        name: sys.modules.get(name)
        for name in ['slack_sdk', 'slack_sdk.socket_mode', 'slack_sdk.socket_mode.response']
    }
    sys.modules['slack_sdk'] = fake_slack
    sys.modules['slack_sdk.socket_mode'] = fake_socket_mode
    sys.modules['slack_sdk.socket_mode.response'] = fake_socket_response
    try:
        spec = importlib.util.spec_from_file_location(
            'slack_codex_gateway',
            ROOT / 'scripts/slack_codex_gateway.py',
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    finally:
        for name, old_module in old_modules.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module


def test_final_webrtc_preflight_uses_cpu_signaling_and_blocks_legacy_mjpeg():
    server = load_server_module()
    payload = server.video_pipeline_readiness_payload()
    assert payload['transport_primary'] == 'webrtc'
    assert payload['debug_fallback_enabled_by_default'] is False
    assert payload['camera_to_gpu_endpoint'] == '/api/webrtc/camera-offer'
    assert payload['gpu_to_dashboard_endpoint'] == '/api/webrtc/dashboard-offer'
    assert payload['legacy_jpeg_ingest_endpoint'] == '/api/gpu/frame'
    assert payload['legacy_jpeg_ingest_enabled'] is False
    assert payload['websocket_or_polling_signaling_ready'] is True
    assert payload['gpu_server_started'] is False
    assert payload['raw_video_storage_enabled'] is False


def test_gpu_webrtc_overlay_session_defaults_camera_identity_for_cpu_acceptance():
    server = load_server_module()
    gpu_worker = load_gpu_overlay_worker_module()
    assert gpu_worker.default_webrtc_forward_url(
        'http://127.0.0.1:8000/api/pipeline/overlay-ingest'
    ) == 'http://127.0.0.1:8000/api/pipeline/webrtc-overlay-session'
    session = gpu_worker.build_webrtc_overlay_session({
        'room_id': '1',
        'node_id': 'laptop-c920-node',
        'metrics': {'target_width': 1920, 'target_height': 1080, 'target_fps': 30},
    }, 'cpu-local-overlay-worker')
    assert session['camera_id'] == '1'
    assert session['room_id'] == '1'
    assert session['source_node_id'] == 'laptop-c920-node'
    assert server.validate_webrtc_overlay_session(session) == []
    assert session['raw_video_storage_enabled'] is False


def test_gpu_worker_defaults_yolo_device_to_cpu_without_cuda(monkeypatch):
    gpu_worker = load_gpu_overlay_worker_module()
    monkeypatch.delenv('YOLO_DEVICE', raising=False)
    assert gpu_worker._select_yolo_device() in {'cpu', '0'}
    monkeypatch.setenv('YOLO_DEVICE', 'cpu')
    assert gpu_worker._select_yolo_device() == 'cpu'


def test_gpu_worker_has_road_obstacle_candidate_fallback():
    gpu_worker = load_gpu_overlay_worker_module()
    assert 'road_obstacle_candidate' in gpu_worker._road_obstacle_candidates.__code__.co_consts


def test_cpu_webrtc_camera_offer_public_ingress_forwards_to_gpu(monkeypatch):
    server = load_server_module()
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return json.dumps({'accepted': True, 'transport': 'webrtc'}).encode('utf-8')

    def fake_urlopen(req, timeout=0):
        captured['url'] = req.full_url
        captured['body'] = json.loads(req.data.decode('utf-8'))
        captured['timeout'] = timeout
        return FakeResponse()

    monkeypatch.setattr(server.urllib.request, 'urlopen', fake_urlopen)
    result = server.forward_camera_offer_to_gpu({'room_id': '1', 'node_id': 'camera-notebook'})
    assert result['accepted'] is True
    assert result['forward_target'] == 'gpu_worker_camera_offer'
    assert captured['url'] == 'http://127.0.0.1:8775/api/webrtc/camera-offer'
    assert captured['body']['room_id'] == '1'
    assert result['raw_video_storage_enabled'] is False


def test_cpu_gpu_frame_public_ingress_forwards_to_gpu_worker(monkeypatch):
    server = load_server_module()
    captured = {}

    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self): return json.dumps({'accepted': True, 'queued_for_processing': True}).encode('utf-8')

    def fake_urlopen(req, timeout=0):
        captured['url'] = req.full_url
        captured['body'] = json.loads(req.data.decode('utf-8'))
        return FakeResponse()

    monkeypatch.setattr(server.urllib.request, 'urlopen', fake_urlopen)
    result = server.forward_gpu_frame_to_worker({'camera_id': '1', 'frame_id': 'f1', 'jpeg_base64': 'abc'})
    assert result['accepted'] is True
    assert result['forward_target'] == 'gpu_worker_frame'
    assert captured['url'] == 'http://127.0.0.1:8775/api/gpu/frame'
    assert captured['body']['camera_id'] == '1'
    assert result['raw_video_storage_enabled'] is False


def test_cpu_webrtc_signaling_broker_round_trip_without_video_storage(tmp_path):
    server = load_server_module()
    old_path = server.WEBRTC_SIGNALING_PATH
    server.WEBRTC_SIGNALING_PATH = tmp_path / 'webrtc_signaling_messages.json'
    room_id = '1'
    try:
        camera_offer = server.accept_webrtc_signal({
            'room_id': room_id,
            'role': 'camera_sender',
            'message_type': 'offer',
            'sdp': 'v=0 webrtc camera offer',
        })
        assert camera_offer['accepted'] is True
        assert camera_offer['raw_video_storage_enabled'] is False
        gpu_poll = server.poll_webrtc_signal({'room_id': room_id, 'role': 'gpu_worker'})
        assert gpu_poll['has_messages'] is True
        assert gpu_poll['messages'][0]['role'] == 'camera_sender'
        assert gpu_poll['messages'][0]['message_type'] == 'offer'
        gpu_answer = server.accept_webrtc_signal({
            'room_id': room_id,
            'role': 'gpu_worker',
            'message_type': 'answer',
            'sdp': 'v=0 webrtc gpu answer',
        })
        assert gpu_answer['accepted'] is True
        camera_poll = server.poll_webrtc_signal({'room_id': room_id, 'role': 'camera_sender'})
        assert camera_poll['has_messages'] is True
        assert camera_poll['messages'][0]['role'] == 'gpu_worker'
    finally:
        server.WEBRTC_SIGNALING_PATH = old_path


def test_downloaded_sender_defaults_to_webrtc_and_no_direct_dashboard_mjpeg():
    server = load_server_module()
    body = server.camera_sender_download_body()
    assert '--transport' in body
    assert 'default="webrtc"' in body
    assert 'analysis frame relay enabled through cpu /api/gpu/frame' in body.lower()
    assert 'legacy_jpeg_ingest_enabled' in body
    assert 'source_ref example: webrtc://' in body


def test_camera_sender_derives_cpu_frame_relay_from_camera_offer_url():
    sender_spec = importlib.util.spec_from_file_location(
        'abc_camera_sender', ROOT / 'tools/camera_sender/abc_camera_sender.py'
    )
    assert sender_spec is not None
    assert sender_spec.loader is not None
    sender = importlib.util.module_from_spec(sender_spec)
    sender_spec.loader.exec_module(sender)
    assert sender._derived_frame_push_url(
        'http://54.87.186.216:8001/api/webrtc/camera-offer'
    ) == 'http://54.87.186.216:8001/api/gpu/frame'


def test_camera_sender_analysis_upload_reports_analysis_coordinate_metrics():
    body = (ROOT / 'tools/camera_sender/abc_camera_sender.py').read_text()
    assert 'analysis_jpg, analysis_actual_width, analysis_actual_height' in body
    assert '"fps": round(float(fps), 1)' in body
    assert '"video_fps": round(float(fps), 1)' in body
    assert '"source_width": int(width)' in body
    assert '"source_height": int(height)' in body
    assert '"analysis_fps": round(float(push_fps or 0), 1)' in body
    assert 'push_fps: float = 30.0' in body
    assert 'scale={output_width}:{output_height}' in body


def test_operator_dashboard_does_not_bypass_gpu_with_direct_sender_mjpeg():
    server = load_server_module()
    html = server.operator_dashboard_page({'display_name': '검증', 'role': 'supervisor'})
    assert '127.0.0.1:8765/video.mjpg' not in html
    assert '/video.mjpg' not in html
    assert 'GPU 분석 결과 대기' in html


def test_operator_dashboard_streams_overlay_video_and_shows_analysis_status():
    server = load_server_module()
    html = server.operator_dashboard_page({'display_name': '검증', 'role': 'supervisor'})
    assert '/stream/dashboard-overlay.mjpg' in html
    assert 'data-streaming-overlay="mjpeg"' in html
    assert 'const targetVideoFps=25, targetAnalysisFps=15' in html
    assert 'liveFrameTelemetry' in html
    assert 'setInterval(tick, 1000)' not in html
    assert "streamNonce=Date.now()" in html
    assert "setStream(selectedCameraId);" in html
    assert "const next='/stream/dashboard-overlay.mjpg?camera_id='+encodeURIComponent(normalized)+'&fps=30&ts='+streamNonce" in html
    assert "Number(m.analysis_fps||m.push_fps||0)" in html
    assert 'model_status' in html
    assert "감지 '+String(dets.length)+'건" in html


def test_overlay_stream_decodes_latest_overlay_frame(tmp_path):
    server = load_server_module()
    old_path = server.LATEST_OVERLAY_PACKET_PATH
    old_latest = server.LATEST_OVERLAY_PACKET
    try:
        server.LATEST_OVERLAY_PACKET = None
        server.LATEST_OVERLAY_PACKET_PATH = tmp_path / 'latest_overlay_packet.json'
        server.LATEST_OVERLAY_PACKET_PATH.write_text(json.dumps({
            'camera_id': '1',
            'frame_id': 'frame-stream',
            'source_node_id': 'notebook-a',
            'gpu_node_id': 'gpu-a',
            'overlay_jpeg_base64': 'YWJjMTIz',
            'analysis': {'detections': [], 'model_status': 'ready'},
            'metrics': {'width': 960, 'height': 540, 'fps': 16, 'video_fps': 26, 'analysis_fps': 16},
            'accepted_at_kst': server.kst_now(),
            'raw_video_storage_enabled': False,
        }), encoding='utf-8')
        data, payload = server.latest_overlay_frame_for_stream('1')
        assert data == b'abc123'
        assert payload['has_overlay_frame'] is True
        assert server.latest_overlay_frame_for_stream('2')[0] is None
    finally:
        server.LATEST_OVERLAY_PACKET_PATH = old_path
        server.LATEST_OVERLAY_PACKET = old_latest


def test_dashboard_stream_prefers_latest_live_sender_frame_in_memory():
    server = load_server_module()
    old_live = getattr(server, 'LATEST_LIVE_FRAME_PACKET', None)
    try:
        result = server.accept_live_frame_packet({
            'camera_id': '1',
            'frame_id': 'live-1',
            'source_node_id': 'notebook-a',
            'jpeg_base64': 'bGl2ZTEyMw==',
            'metrics': {'width': 1920, 'height': 1080, 'fps': 28.5},
        })
        assert result['accepted'] is True
        data, frame = server.latest_live_frame_for_stream('1')
        assert data == b'live123'
        assert frame['frame_id'] == 'live-1'
        assert server.latest_live_frame_for_stream('2')[0] is None
        stats = server.live_video_stats_payload()
        assert stats['has_live_frame'] is True
        assert stats['raw_video_storage_enabled'] is False
    finally:
        setattr(server, 'LATEST_LIVE_FRAME_PACKET', old_live)


def test_stale_overlay_is_not_reported_as_live_frame(tmp_path):
    server = load_server_module()
    old_path = server.LATEST_OVERLAY_PACKET_PATH
    old_latest = server.LATEST_OVERLAY_PACKET
    try:
        server.LATEST_OVERLAY_PACKET = None
        server.LATEST_OVERLAY_PACKET_PATH = tmp_path / 'latest_overlay_packet.json'
        server.LATEST_OVERLAY_PACKET_PATH.write_text(json.dumps({
            'camera_id': '1',
            'frame_id': 'old-frame',
            'source_node_id': 'notebook-a',
            'gpu_node_id': 'gpu-a',
            'overlay_jpeg_base64': 'abc',
            'analysis': {'detections': []},
            'metrics': {'width': 1920, 'height': 1080, 'fps': 30},
            'accepted_at_kst': '2026-01-01 00:00:00 KST',
            'raw_video_storage_enabled': False,
        }), encoding='utf-8')
        payload = server.latest_overlay_payload()
        assert payload['has_overlay_frame'] is False
        assert payload['overlay_fresh'] is False
    finally:
        server.LATEST_OVERLAY_PACKET_PATH = old_path
        server.LATEST_OVERLAY_PACKET = old_latest


def test_server_comm_channel_exposes_mutual_node_agent_replies(tmp_path):
    server = load_server_module()
    old_commands = getattr(server, 'NODE_AGENT_COMMANDS_PATH')
    old_heartbeat = getattr(server, 'NODE_AGENT_HEARTBEAT_PATH')
    old_sender = getattr(server, 'CAMERA_SENDER_TELEMETRY_PATH')
    try:
        setattr(server, 'NODE_AGENT_COMMANDS_PATH', tmp_path / 'node_agent_commands.json')
        setattr(server, 'NODE_AGENT_HEARTBEAT_PATH', tmp_path / 'node_agent_heartbeat.json')
        setattr(server, 'CAMERA_SENDER_TELEMETRY_PATH', tmp_path / 'camera_sender_telemetry.json')
        getattr(server, 'NODE_AGENT_COMMANDS_PATH').write_text(json.dumps({
            'resource': 'node-agent-commands',
            'items': [{
                'id': 'cmd-1',
                'node_id': 'laptop-c920-node',
                'command': 'status_check',
                'status': 'completed',
                'created_at_kst': '2026-07-02 10:00:00 KST',
                'dispatched_at_kst': '2026-07-02 10:00:01 KST',
                'result_at_kst': '2026-07-02 10:00:03 KST',
                'result': {'ok': True, 'message': 'ok', 'fps': 29.4, 'last_gpu_push_ok': False},
                'raw_video_storage_enabled': False,
            }],
            'raw_video_storage_enabled': False,
        }), encoding='utf-8')
        getattr(server, 'NODE_AGENT_HEARTBEAT_PATH').write_text(json.dumps({
            'resource': 'node-agent-heartbeat',
            'received': True,
            'latest': {'node_id': 'laptop-c920-node', 'agent_ok': True, 'sender_running': True, 'received_at_kst': '2026-07-02 10:00:04 KST', 'raw_video_storage_enabled': False},
            'raw_video_storage_enabled': False,
        }), encoding='utf-8')
        getattr(server, 'CAMERA_SENDER_TELEMETRY_PATH').write_text(json.dumps({
            'resource': 'camera-sender-telemetry',
            'received': True,
            'latest': {'node_id': 'laptop-c920-node', 'camera_id': '1', 'width': 1920, 'height': 1080, 'fps': 29.8, 'frames': 100, 'ok': True, 'message': 'streaming', 'received_at_kst': '2026-07-02 10:00:05 KST', 'raw_video_storage_enabled': False},
            'raw_video_storage_enabled': False,
        }), encoding='utf-8')
        payload = server.server_comm_channel_payload()
        assert payload['resource'] == 'server-comm-channel'
        assert payload['viewer_url'] == '/server-comm'
        labels = [item['label'] for item in payload['timeline']]
        assert '서버 → Notebook Agent 명령' in labels
        assert 'Notebook Agent → 서버 heartbeat' in labels
        assert 'Notebook/Sender → 서버 송출 텔레메트리' in labels
        assert any(item.get('reply_summary', {}).get('message') == 'ok' for item in payload['timeline'])
        html = server.server_comm_channel_page({'display_name': '검증', 'role': 'supervisor'})
        assert '서버간 통신 채널' in html
        assert '서로간 답변 타임라인' in html
        assert '원본 영상' in html
    finally:
        setattr(server, 'NODE_AGENT_COMMANDS_PATH', old_commands)
        setattr(server, 'NODE_AGENT_HEARTBEAT_PATH', old_heartbeat)
        setattr(server, 'CAMERA_SENDER_TELEMETRY_PATH', old_sender)


def test_required_files_exist():
    for rel in [
        'README.md',
        'AGENTS.md',
        '.gitignore',
        '.env.example',
        'harness/state.template.json',
        'harness/runtime_nodes.template.json',
        'apps/ops_dashboard/server.py',
        'releases/README.md',
        'releases/current.template.json',
    ]:
        assert (ROOT / rel).exists(), rel


def test_slack_gateway_uses_cpu_server_codex_profile_by_default():
    gateway = load_slack_gateway_module()
    cmd = gateway.build_codex_command('codex', gateway.DEFAULT_CODEX_PROFILE, '요청')
    assert cmd[:4] == [
        'codex',
        'exec',
        '--dangerously-bypass-approvals-and-sandbox',
        '--profile',
    ]
    assert cmd[4] == 'cpu-server'
    assert cmd[5:7] == ['-C', str(ROOT)]


def test_slack_gateway_ignores_runtime_profile_override():
    gateway = load_slack_gateway_module()
    assert gateway.locked_codex_profile({'SLACK_CODEX_PROFILE': 'unsafe-profile'}) == 'cpu-server'


def test_slack_gateway_only_accepts_locked_operator_dm():
    gateway = load_slack_gateway_module()
    valid_event = {
        'type': 'message',
        'user': gateway.LOCKED_OPERATOR_USER_ID,
        'channel': gateway.LOCKED_OPERATOR_DM_CHANNEL_ID,
        'text': '상태 확인',
        'ts': str(gateway.GATEWAY_STARTED_AT + 1),
    }
    assert gateway.should_handle_event(valid_event, 'BOT_USER') is True

    wrong_user = dict(valid_event, user='U_OTHER')
    wrong_channel = dict(valid_event, channel='C_PUBLIC')
    assert gateway.should_handle_event(wrong_user, 'BOT_USER') is False
    assert gateway.should_handle_event(wrong_channel, 'BOT_USER') is False


def test_release_manifest_template_is_safe_and_inactive():
    manifest = json.loads((ROOT / 'releases' / 'current.template.json').read_text())
    assert manifest['active'] is False
    assert manifest['git_commit'] == 'COMMIT_HASH_AFTER_TESTS'
    assert manifest['rollback_commit'] == 'ROLLBACK_COMMIT_HASH'
    assert manifest['requires_gpu_approval'] is True
    assert manifest['requires_camera_approval'] is True
    assert manifest['requires_external_public_access_approval'] is True
    assert manifest['raw_video_storage_enabled'] is False
    assert manifest['product_db_seed_enabled'] is False
    assert manifest['allowed_runners']['gpu'] == []
    encoded = json.dumps(manifest, ensure_ascii=False).lower()
    for forbidden in ['password', 'secret_value', 'private key', 'api_key', 'insert into', 'sample', 'fake']:
        assert forbidden not in encoded


def test_release_manifest_readme_keeps_nodes_execute_only_and_secret_free():
    body = (ROOT / 'releases' / 'README.md').read_text()
    for required in ['노트북/GPU 실행 노드', '실제 노드 pull 실행 없음', 'GPU 실행 없음', 'secret/deploy key/private key 값 저장 금지', '지정 commit만 pull']:
        assert required in body
    lowered = body.lower()
    for forbidden in ['password=', 'actual-secret-value', 'insert into', 'sample', 'fake']:
        assert forbidden not in lowered


def test_node_pull_agent_dry_run_contract_exists_and_is_secret_free():
    script = ROOT / 'scripts' / 'node_pull_agent.py'
    assert script.exists()
    body = script.read_text().lower()
    for required in ['dry_run', 'no_network', 'no_gpu', 'raw_video_storage_enabled']:
        assert required in body
    for forbidden in ['password=', 'actual-secret-value', 'private_key=', 'insert into', 'sample', 'fake']:
        assert forbidden not in body


def test_node_pull_agent_blocks_inactive_template_without_network_or_gpu():
    spec = importlib.util.spec_from_file_location('node_pull_agent', ROOT / 'scripts' / 'node_pull_agent.py')
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    manifest = json.loads((ROOT / 'releases' / 'current.template.json').read_text())
    result = module.evaluate_manifest_for_node(manifest, 'camera_laptop', dry_run=True)
    assert result['dry_run'] is True
    assert result['network_attempted'] is False
    assert result['gpu_attempted'] is False
    assert result['raw_video_storage_enabled'] is False
    assert result['may_pull'] is False
    assert result['blocked_reason'] == 'manifest_not_active'


def test_release_readme_mentions_node_pull_agent_dry_run_only():
    body = (ROOT / 'releases' / 'README.md').read_text()
    for required in ['node_pull_agent.py', 'dry-run', '네트워크 pull 실행 없음', '원본 영상 저장 없음']:
        assert required in body


def test_runtime_files_are_ignored():
    gi = (ROOT / '.gitignore').read_text()
    assert 'harness/state.json' in gi
    assert 'harness/runtime_nodes.json' in gi
    assert '.env.*' in gi
    assert 'data/*.db.bak.*' in gi
    assert 'data/initial_login.txt' in gi


def test_templates_are_valid_json_and_secret_free():
    for rel in ['harness/state.template.json', 'harness/runtime_nodes.template.json']:
        data = json.loads((ROOT / rel).read_text())
        txt = json.dumps(data)
        assert 'KAKAO_REST_API_KEY' not in txt
        assert 'AWS_SECRET_ACCESS_KEY' not in txt


def test_backlog_and_state_do_not_disagree_on_completed_items():
    state_path = ROOT / 'harness/state.json'
    if not state_path.exists():
        return
    state = json.loads(state_path.read_text())
    backlog = json.loads((ROOT / 'harness/backlog.json').read_text())
    completed_ids = {item['id'] for item in state.get('completed_tasks', [])}
    pending_ids = {item['id'] for item in backlog.get('items', []) if item.get('status') == 'pending'}
    assert completed_ids.isdisjoint(pending_ids), completed_ids & pending_ids


def test_baseline_002_state_and_backlog_are_consistent():
    state_path = ROOT / 'harness/state.json'
    if not state_path.exists():
        return
    state = json.loads(state_path.read_text())
    backlog = json.loads((ROOT / 'harness/backlog.json').read_text())
    completed_ids = {item['id'] for item in state['completed_tasks']}
    backlog_status = {item['id']: item['status'] for item in backlog['items']}
    assert 'baseline-002' in completed_ids
    assert backlog_status['baseline-002'] == 'completed'




def test_operator_geocode_to_cctv_saves_first_kakao_result_without_raw_video(tmp_path=None):
    import os
    import tempfile

    server = load_server_module()
    old_db_path = server.PRODUCT_DB_PATH
    old_key = os.environ.get('KAKAO_REST_API_KEY')
    old_urlopen = server.urllib.request.urlopen

    class FakeResponse:
        def __enter__(self):
            return self
        def __exit__(self, exc_type, exc, tb):
            return False
        def read(self):
            return json.dumps({
                'documents': [
                    {'address_name': '충청남도 천안시 서북구 번영로 156', 'x': '127.1139', 'y': '36.8151'}
                ]
            }).encode()

    def fake_urlopen(req, timeout=5):
        assert timeout == 5
        assert 'dapi.kakao.com' in req.full_url
        return FakeResponse()

    with tempfile.TemporaryDirectory() as td:
        try:
            setattr(server, 'PRODUCT_DB_PATH', Path(td) / 'product.db')
            os.environ['KAKAO_REST_API_KEY'] = 'unit-test-kakao-key'
            server.urllib.request.urlopen = fake_urlopen
            payload = server.operator_geocode_to_cctv({
                'operator_label': '북문 실제 CCTV',
                'address_text': '천안시 서북구 번영로 156',
                'location_note': '정문 방향',
                'source_ref': 'operator-provided-camera-ref',
                'status': 'active',
            })
            assert payload['valid'] is True
            assert payload['creates_product_row'] is True
            assert payload['external_call_attempted'] is True
            assert payload['raw_video_storage_enabled'] is False
            assert payload['seed_product_data_inserted'] is False
            assert payload['address_save_flow'] == 'kakao_result_saved_to_cctv'
            item = payload['item']
            assert item['operator_label'] == '북문 실제 CCTV'
            assert item['address_text'] == '충청남도 천안시 서북구 번영로 156'
            assert item['lat'] == 36.8151
            assert item['lng'] == 127.1139
            assert item['source_ref'] == 'operator-provided-camera-ref'
            assert item['camera_connection_id'] == 'operator-provided-camera-ref'
            assert item['camera_id'] == 'operator-provided-camera-ref'
            assert item['webrtc_room_id'] == 'operator-provided-camera-ref'
            assert item['sender_command_camera_id'] == 'operator-provided-camera-ref'
            assert item['sender_command_webrtc_room_id'] == 'operator-provided-camera-ref'
            assert item['status'] == 'pending_connection'
            map_payload = server.operator_api('map')
            assert map_payload['items'][0]['label'] == '북문 실제 CCTV'
            assert map_payload['external_call_attempted'] is False
        finally:
            setattr(server, 'PRODUCT_DB_PATH', old_db_path)
            server.urllib.request.urlopen = old_urlopen
            if old_key is None:
                os.environ.pop('KAKAO_REST_API_KEY', None)
            else:
                os.environ['KAKAO_REST_API_KEY'] = old_key

def test_operator_map_page_links_kakao_result_to_cctv_save_form():
    server = load_server_module()
    body = server.operator_product_section_page({'display_name': '관제 사용자'}, 'map')
    for required in ['주소 변환 후 CCTV로 저장', '/api/operator/geocode-to-cctv', 'Kakao 주소 결과로 CCTV 저장']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body




def test_operator_product_page_has_product_menus_and_no_internal_terms():
    server = load_server_module()
    body = server.operator_product_menu_page({'display_name': '관제 사용자'})
    for label in ['지도', 'CCTV 관리', '이벤트', '조치 로그', '관할/연락처', '보고서', '설정']:
        assert label in body
    assert '/operator/product' in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body

def test_product_api_skeleton_returns_empty_real_data_only():
    server = load_server_module()
    for resource in ['cctv', 'events', 'action-logs', 'jurisdictions', 'reports', 'settings']:
        payload = server.product_api_payload(resource)
        encoded = json.dumps(payload).lower()
        assert payload['items'] == []
        assert payload['data_policy'] == 'real_user_entered_data_only'
        assert 'sample' not in encoded
        assert 'fake' not in encoded


def test_operator_menu_contract_returns_safe_routes_without_product_rows():
    server = load_server_module()
    payload = server.product_api_payload('operator-menus')
    assert payload['resource'] == 'operator-menus'
    assert payload['items'] == []
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['data_policy'] == 'real_user_entered_data_only'
    labels = [item['label'] for item in payload['menu_contract']['routes']]
    assert labels == ['지도', 'CCTV 관리', '이벤트', '조치 로그', '관할/연락처', '보고서', '설정']
    for route in payload['menu_contract']['routes']:
        assert route['href'].startswith('/operator/product#')
        assert route['empty_state_only'] is True
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_map_markers_contract_returns_empty_without_product_db_or_kakao_call():
    server = load_server_module()
    payload = server.product_api_payload('map-markers')
    contract = payload['marker_contract']
    assert payload['resource'] == 'map-markers'
    assert payload['items'] == []
    assert payload['cctv_markers'] == []
    assert payload['event_markers'] == []
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['external_call_attempted'] is False
    assert contract['marker_sources'] == ['registered_real_cctv', 'received_real_events']
    assert contract['allowed_current_behavior'] == 'empty_marker_contract_only_no_product_db_read_no_kakao_call'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_product_schema_and_docs_expose_map_markers_contract_without_fake_data():
    server = load_server_module()
    schema = server.product_schema_payload()
    assert schema['map_markers_contract']['reads_product_row'] is False
    assert schema['map_markers_contract']['external_call_attempted'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['지도 표시 항목 준비', '등록된 CCTV 위치와 실제 이벤트 위치만 표시합니다.', '현재 지도 표시 항목은 비어 있습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/map-markers', '지도 표시 항목 API 계약', 'cctv_markers: []', 'event_markers: []', 'reads_product_row: false', 'external_call_attempted: false']:
            assert required in doc


def test_operator_product_page_exposes_menu_anchor_routes_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['href="#map"', 'href="#cctv"', 'href="#events"', 'id="map"', 'id="settings"']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_events_filter_contract_returns_empty_items_and_never_writes():
    server = load_server_module()
    payload = server.product_api_payload('events', {'event_status': 'open', 'event_type': 'pothole', 'camera_id': 'real-camera-id-after-registration'})
    contract = payload['filter_contract']
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['valid_filter'] is True
    assert payload['normalized_filter']['event_status'] == 'open'
    for field in ['event_status', 'event_type', 'camera_id', 'occurred_from', 'occurred_to']:
        assert field in contract['allowed_query_fields']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_events_filter_validation_rejects_unknown_status_without_product_rows():
    server = load_server_module()
    payload = server.validate_events_filter({'event_status': 'unknown', 'event_type': 'accident'})
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['valid_filter'] is False
    assert {err['field'] for err in payload['errors']} == {'event_status'}


def test_events_status_update_contract_is_disabled_until_real_event_ready():
    server = load_server_module()
    payload = server.product_api_payload('events-status-update')
    contract = payload['update_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['required_fields'] == ['event_id', 'event_status', 'operator_id']
    assert contract['requires_before_enable'] == ['postgresql_postgis_connection', 'authenticated_operator_context', 'operator_selected_real_event']
    assert contract['disabled_reason'] == 'real_event_status_storage_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_events_status_update_validation_never_writes_now():
    server = load_server_module()
    missing = server.validate_events_status_update({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'event_id', 'event_status', 'operator_id'}
    valid = server.validate_events_status_update({
        'event_id': 'real-event-id-after-pipeline',
        'event_status': 'resolved',
        'operator_id': 'real-operator-id',
        'status_note': '실제 상태 변경 메모 입력 예정',
    })
    assert valid['valid'] is True
    assert valid['update_status'] == 'blocked_until_real_event_status_storage_ready'
    assert valid['updates_product_row'] is False


def test_events_assignment_save_contract_is_disabled_until_real_event_ready():
    server = load_server_module()
    payload = server.product_api_payload('events-assignment-save')
    contract = payload['save_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['required_fields'] == ['event_id', 'assignee_operator_id', 'assigned_by']
    assert contract['requires_before_enable'] == ['postgresql_postgis_connection', 'authenticated_operator_context', 'operator_selected_real_event', 'assignee_operator_confirmed']
    assert contract['disabled_reason'] == 'real_event_assignment_storage_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_events_assignment_save_validation_never_writes_now():
    server = load_server_module()
    missing = server.validate_events_assignment_save({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'event_id', 'assignee_operator_id', 'assigned_by'}
    valid = server.validate_events_assignment_save({
        'event_id': 'real-event-id-after-pipeline',
        'assignee_operator_id': 'real-operator-id',
        'assigned_by': 'real-supervisor-id',
        'jurisdiction_id': 'real-jurisdiction-id-after-registration',
        'assignment_note': '실제 담당 배정 메모 입력 예정',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_real_event_assignment_storage_ready'
    assert valid['updates_product_row'] is False
    assert valid['creates_product_row'] is False


def test_operator_product_page_includes_event_assignment_disabled_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['이벤트 담당 배정 준비', '배정 대상 이벤트', '배정받을 담당자', '이벤트 담당 배정 저장은 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_events_escalation_save_contract_is_disabled_until_real_event_ready():
    server = load_server_module()
    payload = server.product_api_payload('events-escalation-save')
    contract = payload['save_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['required_fields'] == ['event_id', 'escalation_target', 'requested_by']
    assert contract['requires_before_enable'] == ['postgresql_postgis_connection', 'authenticated_operator_context', 'operator_selected_real_event', 'confirmed_escalation_contact']
    assert contract['disabled_reason'] == 'real_event_escalation_storage_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_events_escalation_save_validation_never_writes_now():
    server = load_server_module()
    missing = server.validate_events_escalation_save({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'event_id', 'escalation_target', 'requested_by'}
    valid = server.validate_events_escalation_save({
        'event_id': 'real-event-id-after-pipeline',
        'escalation_target': 'real-jurisdiction-contact-id',
        'requested_by': 'real-supervisor-id',
        'escalation_note': '실제 관할 이관 메모 입력 예정',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_real_event_escalation_storage_ready'
    assert valid['updates_product_row'] is False
    assert valid['creates_product_row'] is False


def test_operator_product_page_includes_event_escalation_disabled_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['이벤트 관할 이관 준비', '이관 대상 이벤트', '이관할 관할/연락처', '이벤트 관할 이관 저장은 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_events_follow_up_save_contract_is_disabled_until_real_event_ready():
    server = load_server_module()
    payload = server.product_api_payload('events-follow-up-save')
    contract = payload['save_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['required_fields'] == ['event_id', 'follow_up_at', 'requested_by']
    assert contract['requires_before_enable'] == ['postgresql_postgis_connection', 'authenticated_operator_context', 'operator_selected_real_event', 'operator_confirmed_follow_up']
    assert contract['disabled_reason'] == 'real_event_follow_up_storage_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_events_follow_up_save_validation_never_writes_now():
    server = load_server_module()
    missing = server.validate_events_follow_up_save({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'event_id', 'follow_up_at', 'requested_by'}
    valid = server.validate_events_follow_up_save({
        'event_id': 'real-event-id-after-pipeline',
        'follow_up_at': '2026-06-30T18:00:00+09:00',
        'requested_by': 'real-operator-id',
        'follow_up_note': '실제 후속 확인 메모 입력 예정',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_real_event_follow_up_storage_ready'
    assert valid['updates_product_row'] is False
    assert valid['creates_product_row'] is False


def test_operator_product_page_includes_event_follow_up_disabled_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['이벤트 후속 확인 준비', '후속 확인 대상 이벤트', '후속 확인 시간', '이벤트 후속 확인 저장은 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_events_detail_contract_returns_empty_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('events-detail', {'event_id': 'real-event-id-after-pipeline'})
    contract = payload['detail_contract']
    assert payload['item'] is None
    assert payload['items'] == []
    assert payload['found'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['valid_query'] is True
    assert payload['normalized_query']['event_id'] == 'real-event-id-after-pipeline'
    assert contract['required_query_fields'] == ['event_id']
    assert contract['empty_state'] == 'selected_real_event_not_found'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_events_detail_validation_rejects_missing_or_long_id_without_db_read():
    server = load_server_module()
    missing = server.validate_events_detail({})
    assert missing['valid_query'] is False
    assert missing['reads_product_row'] is False
    assert missing['found'] is False
    assert {err['field'] for err in missing['errors']} == {'event_id'}
    too_long = server.validate_events_detail({'event_id': 'x' * 121})
    assert too_long['valid_query'] is False
    assert too_long['reads_product_row'] is False
    assert too_long['errors'][0]['field'] == 'event_id'


def test_operator_product_page_includes_event_detail_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['이벤트 상세 확인 준비', '선택한 실제 이벤트가 없습니다.', '상세 정보는 실제 이벤트 수신 후 표시합니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_product_page_includes_event_status_update_disabled_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['이벤트 상태 변경 준비', '상태 변경 대상 이벤트', '변경할 상태', '이벤트 상태 저장은 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_action_logs_filter_contract_returns_empty_items_and_never_writes():
    server = load_server_module()
    payload = server.product_api_payload('action-logs', {'action_type': 'report', 'event_id': 'real-event-id-after-registration', 'operator_id': 'real-operator-id'})
    contract = payload['filter_contract']
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['valid_filter'] is True
    assert payload['normalized_filter']['action_type'] == 'report'
    for field in ['action_type', 'event_id', 'operator_id', 'created_from', 'created_to']:
        assert field in contract['allowed_query_fields']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_action_logs_filter_validation_rejects_unknown_action_type_without_product_rows():
    server = load_server_module()
    payload = server.validate_action_logs_filter({'action_type': 'unknown', 'event_id': 'real-event-id-after-registration'})
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['valid_filter'] is False
    assert {err['field'] for err in payload['errors']} == {'action_type'}


def test_action_log_detail_contract_returns_empty_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('action-log-detail', {'action_log_id': 'real-action-log-id-after-operator-action'})
    contract = payload['detail_contract']
    assert payload['item'] is None
    assert payload['items'] == []
    assert payload['found'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['valid_query'] is True
    assert payload['normalized_query']['action_log_id'] == 'real-action-log-id-after-operator-action'
    assert contract['required_query_fields'] == ['action_log_id']
    assert contract['empty_state'] == 'selected_real_action_log_not_found'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_action_log_detail_validation_rejects_missing_or_long_id_without_db_read():
    server = load_server_module()
    missing = server.validate_action_log_detail({})
    assert missing['valid_query'] is False
    assert missing['reads_product_row'] is False
    assert missing['found'] is False
    assert {err['field'] for err in missing['errors']} == {'action_log_id'}
    too_long = server.validate_action_log_detail({'action_log_id': 'x' * 121})
    assert too_long['valid_query'] is False
    assert too_long['reads_product_row'] is False
    assert too_long['errors'][0]['field'] == 'action_log_id'


def test_action_log_save_contract_is_disabled_until_real_operator_action_ready():
    server = load_server_module()
    payload = server.product_api_payload('action-log-save')
    contract = payload['save_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['required_fields'] == ['event_id', 'operator_id', 'action_type', 'action_note']
    assert contract['requires_before_enable'] == ['postgresql_postgis_connection', 'authenticated_operator_context', 'operator_selected_real_event']
    assert contract['disabled_reason'] == 'real_operator_action_storage_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_action_log_save_validation_never_writes_now():
    server = load_server_module()
    missing = server.validate_action_log_save({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'event_id', 'operator_id', 'action_type', 'action_note'}
    valid = server.validate_action_log_save({
        'event_id': 'real-event-id-after-registration',
        'operator_id': 'real-operator-id',
        'action_type': 'report',
        'action_note': '실제 조치 내용 입력 예정',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_real_operator_action_storage_ready'
    assert valid['creates_product_row'] is False
    assert valid['updates_product_row'] is False


def test_operator_product_page_includes_action_log_save_disabled_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['조치 작성 준비', '조치 대상 이벤트', '조치 내용', '현재는 작성 전 확인만 준비되어 있습니다.', '조치 저장은 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_jurisdictions_filter_contract_returns_empty_items_and_never_writes():
    server = load_server_module()
    payload = server.product_api_payload('jurisdictions', {'jurisdiction_type': 'police', 'region': 'chungcheong', 'is_active': 'true'})
    contract = payload['filter_contract']
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['valid_filter'] is True
    assert payload['normalized_filter']['jurisdiction_type'] == 'police'
    for field in ['jurisdiction_type', 'region', 'is_active', 'name']:
        assert field in contract['allowed_query_fields']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_jurisdictions_filter_validation_rejects_unknown_type_without_product_rows():
    server = load_server_module()
    payload = server.validate_jurisdictions_filter({'jurisdiction_type': 'unknown', 'region': 'chungcheong'})
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['valid_filter'] is False
    assert {err['field'] for err in payload['errors']} == {'jurisdiction_type'}


def test_jurisdictions_registration_save_contract_is_disabled_until_real_operator_flow_ready():
    server = load_server_module()
    payload = server.product_api_payload('jurisdictions-registration-save')
    contract = payload['save_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['required_fields'] == ['name', 'jurisdiction_type', 'region', 'address_text', 'contact_label', 'phone_ref']
    assert contract['requires_before_enable'] == ['postgresql_postgis_connection', 'authenticated_operator_context', 'operator_confirmed_real_jurisdiction']
    assert contract['disabled_reason'] == 'real_jurisdiction_storage_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_jurisdictions_registration_save_validation_never_writes_now():
    server = load_server_module()
    missing = server.validate_jurisdictions_registration_save({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'name', 'jurisdiction_type', 'region', 'address_text', 'contact_label', 'phone_ref'}
    valid = server.validate_jurisdictions_registration_save({
        'name': '실제 관할명 입력 예정',
        'jurisdiction_type': 'police',
        'region': '충청',
        'address_text': '충청 지역 실제 주소 입력 예정',
        'contact_label': '상황실',
        'phone_ref': 'runtime-contact-ref',
        'priority_order': '1',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_real_jurisdiction_storage_ready'
    assert valid['creates_product_row'] is False
    assert valid['updates_product_row'] is False


def test_jurisdiction_statistics_contract_returns_empty_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('jurisdiction-statistics')
    contract = payload['statistics_contract']
    assert payload['resource'] == 'jurisdiction-statistics'
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['statistics'] == {
        'police': 0,
        'fire': 0,
        'road_management': 0,
        'local_government': 0,
        'other': 0,
        'active': 0,
        'inactive': 0,
    }
    assert contract['jurisdiction_type_metrics'] == ['police', 'fire', 'road_management', 'local_government', 'other']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_operator_product_page_includes_jurisdiction_statistics_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['관할 통계 준비', '경찰 0 / 소방 0 / 도로관리 0 / 지자체 0 / 기타 0', '실제 관할 등록 전에는 통계가 모두 0입니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_jurisdiction_statistics_docs_describe_empty_contract_without_fake_data():
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/jurisdiction-statistics', '관할 통계 API 계약', 'reads_product_row: false']:
            assert required in doc


def test_jurisdiction_detail_contract_returns_empty_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('jurisdictions-detail', {'jurisdiction_id': 'real-jurisdiction-id-after-operator-registration'})
    contract = payload['detail_contract']
    assert payload['item'] is None
    assert payload['items'] == []
    assert payload['found'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['valid_query'] is True
    assert payload['normalized_query']['jurisdiction_id'] == 'real-jurisdiction-id-after-operator-registration'
    assert contract['required_query_fields'] == ['jurisdiction_id']
    assert contract['empty_state'] == 'selected_real_jurisdiction_not_found'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_jurisdiction_detail_validation_rejects_missing_or_long_id_without_db_read():
    server = load_server_module()
    missing = server.validate_jurisdiction_detail({})
    assert missing['valid_query'] is False
    assert missing['reads_product_row'] is False
    assert missing['found'] is False
    assert {err['field'] for err in missing['errors']} == {'jurisdiction_id'}
    too_long = server.validate_jurisdiction_detail({'jurisdiction_id': 'x' * 121})
    assert too_long['valid_query'] is False
    assert too_long['reads_product_row'] is False
    assert too_long['errors'][0]['field'] == 'jurisdiction_id'


def test_operator_product_page_includes_jurisdiction_detail_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['관할 상세 확인 준비', '선택한 실제 관할 정보가 없습니다.', '상세 내용은 실제 관할 등록 후 표시합니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_reports_filter_contract_returns_empty_items_and_zero_summary_never_writes():
    server = load_server_module()
    payload = server.product_api_payload('reports', {'report_type': 'daily', 'period_start': '2026-06-30', 'period_end': '2026-06-30'})
    contract = payload['filter_contract']
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['valid_filter'] is True
    assert payload['normalized_filter']['report_type'] == 'daily'
    assert payload['summary'] == {
        'cctv_count': 0,
        'event_count': 0,
        'action_count': 0,
        'open_event_count': 0,
        'unassigned_jurisdiction_count': 0,
    }
    for field in ['report_type', 'period_start', 'period_end', 'created_by']:
        assert field in contract['allowed_query_fields']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_reports_filter_validation_rejects_unknown_type_without_product_rows():
    server = load_server_module()
    payload = server.validate_reports_filter({'report_type': 'unknown', 'created_by': 'real-operator-id'})
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['valid_filter'] is False
    assert {err['field'] for err in payload['errors']} == {'report_type'}


def test_report_detail_contract_returns_empty_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('reports-detail', {'report_id': 'real-report-id-after-operator-request'})
    contract = payload['detail_contract']
    assert payload['item'] is None
    assert payload['items'] == []
    assert payload['found'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['valid_query'] is True
    assert payload['normalized_query']['report_id'] == 'real-report-id-after-operator-request'
    assert contract['required_query_fields'] == ['report_id']
    assert contract['empty_state'] == 'selected_real_report_not_found'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_report_detail_validation_rejects_missing_or_long_id_without_db_read():
    server = load_server_module()
    missing = server.validate_report_detail({})
    assert missing['valid_query'] is False
    assert missing['reads_product_row'] is False
    assert missing['found'] is False
    assert {err['field'] for err in missing['errors']} == {'report_id'}
    too_long = server.validate_report_detail({'report_id': 'x' * 121})
    assert too_long['valid_query'] is False
    assert too_long['reads_product_row'] is False
    assert too_long['errors'][0]['field'] == 'report_id'


def test_report_request_save_contract_is_disabled_until_real_operational_data_ready():
    server = load_server_module()
    payload = server.product_api_payload('reports-request-save')
    contract = payload['save_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['required_fields'] == ['report_type', 'period_start', 'period_end', 'created_by']
    assert contract['requires_before_enable'] == ['postgresql_postgis_connection', 'authenticated_operator_context', 'real_operational_data_available']
    assert contract['disabled_reason'] == 'real_report_request_storage_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_report_request_save_validation_never_writes_now():
    server = load_server_module()
    missing = server.validate_report_request_save({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'report_type', 'period_start', 'period_end', 'created_by'}
    valid = server.validate_report_request_save({
        'report_type': 'daily',
        'period_start': '2026-06-30',
        'period_end': '2026-06-30',
        'created_by': 'real-operator-id',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_real_report_request_storage_ready'
    assert valid['creates_product_row'] is False
    assert valid['updates_product_row'] is False


def test_operator_product_page_includes_report_detail_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['보고서 상세 확인 준비', '선택한 실제 보고서가 없습니다.', '상세 내용은 실제 운영 보고서 생성 후 표시합니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_product_page_includes_report_request_save_disabled_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['보고서 생성 요청 준비', '보고서 유형', '보고 기간 시작', '보고 기간 종료', '요청자', '보고서 생성 요청 저장은 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_settings_filter_contract_returns_empty_items_and_never_writes():
    server = load_server_module()
    payload = server.product_api_payload('settings', {'setting_key': 'map_view', 'scope': 'personal', 'operator_id': 'real-operator-id'})
    contract = payload['filter_contract']
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['valid_filter'] is True
    assert payload['normalized_filter']['setting_key'] == 'map_view'
    for field in ['operator_id', 'setting_key', 'scope']:
        assert field in contract['allowed_query_fields']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_settings_filter_validation_rejects_unknown_key_without_product_rows():
    server = load_server_module()
    payload = server.validate_settings_filter({'setting_key': 'unknown', 'scope': 'personal'})
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['valid_filter'] is False
    assert {err['field'] for err in payload['errors']} == {'setting_key'}


def test_settings_detail_contract_returns_empty_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('settings-detail', {'setting_id': 'real-setting-id-after-operator-save'})
    contract = payload['detail_contract']
    assert payload['item'] is None
    assert payload['items'] == []
    assert payload['found'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['valid_query'] is True
    assert payload['normalized_query']['setting_id'] == 'real-setting-id-after-operator-save'
    assert contract['required_query_fields'] == ['setting_id']
    assert contract['empty_state'] == 'selected_real_operator_setting_not_found'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_settings_detail_validation_rejects_missing_or_long_id_without_db_read():
    server = load_server_module()
    missing = server.validate_settings_detail({})
    assert missing['valid_query'] is False
    assert missing['reads_product_row'] is False
    assert missing['found'] is False
    assert {err['field'] for err in missing['errors']} == {'setting_id'}
    too_long = server.validate_settings_detail({'setting_id': 'x' * 121})
    assert too_long['valid_query'] is False
    assert too_long['reads_product_row'] is False
    assert too_long['errors'][0]['field'] == 'setting_id'


def test_operator_product_page_includes_settings_detail_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['설정 상세 확인 준비', '선택한 실제 설정이 없습니다.', '상세 내용은 실제 관제 설정 저장 후 표시합니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_settings_save_contract_is_disabled_until_real_operator_flow_ready():
    server = load_server_module()
    payload = server.product_api_payload('settings-save')
    contract = payload['save_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['requires_before_enable'] == ['postgresql_postgis_connection', 'authenticated_operator_context', 'operator_confirmed_setting_change']
    assert contract['disabled_reason'] == 'real_operator_settings_storage_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_settings_save_validation_never_writes_now():
    server = load_server_module()
    missing = server.validate_settings_save({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'operator_id', 'setting_key', 'scope', 'setting_value'}
    valid = server.validate_settings_save({
        'operator_id': 'real-operator-id',
        'setting_key': 'map_view',
        'scope': 'personal',
        'setting_value': 'default',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_real_operator_settings_storage_ready'
    assert valid['updates_product_row'] is False


def test_operator_product_page_includes_settings_save_disabled_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['설정 저장 준비', '현재는 저장 전 확인만 준비되어 있습니다.', '설정 저장은 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_product_page_includes_events_filter_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['상태별 보기', '접수', '배정', '해결', '오탐', '이벤트 유형별 보기', '실제 이벤트 수신 전에는 목록과 집계가 비어 있습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_product_page_includes_action_logs_filter_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['조치 유형별 보기', '신고', '대체관할', '보류', '실제 조치 전에는 목록과 집계가 비어 있습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_product_page_includes_action_log_detail_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['조치 상세 확인 준비', '선택한 실제 조치 기록이 없습니다.', '상세 내용은 실제 조치 기록 생성 후 표시합니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_product_page_includes_jurisdictions_filter_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['관할 유형별 보기', '경찰', '소방', '도로관리', '실제 관할 등록 전에는 목록과 연락처가 비어 있습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_product_page_includes_jurisdictions_registration_disabled_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['관할 등록 준비', '관할명', '관할 유형', '담당 지역', '연락처 참조', '현재는 등록 전 확인만 준비되어 있습니다.', '관할 등록은 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_product_page_includes_reports_filter_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['기간별 보기', '일간', '주간', '월간', 'CCTV 수', '이벤트 수', '조치 수', '미처리 수', '관할 미등록 수', '실제 운영 데이터가 생기기 전에는 목록과 집계가 비어 있습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_product_page_includes_settings_filter_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['설정 항목별 보기', '지도 보기', '이벤트 알림', '영상 배치', '보고서 기본 기간', '실제 관제 설정 전에는 목록과 적용 상태가 비어 있습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_cctv_registration_contract_has_required_fields_and_no_rows():
    server = load_server_module()
    payload = server.product_api_payload('cctv')
    required_fields = [field['name'] for field in payload['registration_contract']['required_fields']]
    for field in ['operator_label', 'address_text', 'location_note', 'lat', 'lng', 'source_ref']:
        assert field in required_fields
    assert payload['items'] == []
    assert payload['registration_contract']['writes_enabled'] is False
    assert payload['registration_contract']['storage_target'] == 'postgresql_postgis_after_approval'


def test_operator_product_page_includes_cctv_registration_form_skeleton():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for label in ['CCTV 등록 준비', 'CCTV 이름', '주소', '설치 위치 설명', '실시간 영상 연결 참조', '위도', '경도']:
        assert label in body
    assert '<form' in body
    assert '현재는 등록 양식 검토 단계이며 저장은 아직 연결하지 않았습니다.' in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_cctv_registration_preview_contract_is_validation_only_and_no_rows():
    server = load_server_module()
    payload = server.product_api_payload('cctv-registration-preview')
    contract = payload['preview_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    for field in ['operator_label', 'address_text', 'location_note', 'lat', 'lng', 'source_ref']:
        assert field in contract['required_fields']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_cctv_registration_preview_validation_has_no_product_write_side_effect():
    server = load_server_module()
    missing = server.validate_cctv_registration_preview({})
    assert missing['valid'] is False
    assert missing['creates_product_row'] is False
    assert missing['writes_enabled'] is False
    assert {err['field'] for err in missing['errors']} >= {'operator_label', 'address_text', 'location_note', 'lat', 'lng', 'source_ref'}
    valid = server.validate_cctv_registration_preview({
        'operator_label': '정문 CCTV',
        'address_text': '충청 지역 실제 주소 입력 예정',
        'location_note': '교차로 북측',
        'lat': '36.5',
        'lng': '127.3',
        'source_ref': 'runtime-camera-ref',
    })
    assert valid['valid'] is True
    assert valid['preview_status'] == 'ready_for_review_without_save'
    assert valid['creates_product_row'] is False


def test_cctv_registration_save_contract_is_disabled_until_real_infra_ready():
    server = load_server_module()
    payload = server.product_api_payload('cctv-registration-save')
    contract = payload['save_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['requires_before_enable'] == ['postgresql_postgis_connection', 'kakao_local_key', 'operator_confirmed_real_cctv']
    assert contract['disabled_reason'] == 'real_infrastructure_and_operator_confirmation_required'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_cctv_registration_save_validation_reuses_preview_and_never_writes_now():
    server = load_server_module()
    blocked = server.validate_cctv_registration_save({})
    assert blocked['valid'] is False
    assert blocked['writes_enabled'] is False
    assert blocked['creates_product_row'] is False
    assert blocked['save_status'] == 'blocked_until_real_infrastructure_ready'
    assert {err['field'] for err in blocked['errors']} >= {'operator_label', 'address_text', 'location_note', 'lat', 'lng', 'source_ref'}
    valid = server.validate_cctv_registration_save({
        'operator_label': '정문 CCTV',
        'address_text': '충청 지역 실제 주소 입력 예정',
        'location_note': '교차로 북측',
        'lat': '36.5',
        'lng': '127.3',
        'source_ref': 'runtime-camera-ref',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_real_infrastructure_ready'
    assert valid['creates_product_row'] is False


def test_cctv_edit_contract_is_disabled_until_real_infra_ready_and_secret_free():
    server = load_server_module()
    payload = server.product_api_payload('cctv-edit')
    contract = payload['edit_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['updates_product_row'] is False
    assert contract['deactivates_product_row'] is False
    assert contract['requires_existing_real_cctv'] is True
    for field in ['camera_id', 'operator_label', 'address_text', 'location_note', 'lat', 'lng', 'source_ref', 'status']:
        assert field in contract['allowed_update_fields']
    assert contract['allowed_status_values'] == ['active', 'inactive']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_cctv_edit_validation_never_writes_and_requires_real_camera_id():
    server = load_server_module()
    missing = server.validate_cctv_edit({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['updates_product_row'] is False
    assert missing['deactivates_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'camera_id', 'operator_label', 'address_text', 'location_note', 'lat', 'lng', 'source_ref', 'status'}
    valid = server.validate_cctv_edit({
        'camera_id': 'cctv-real-id-after-db',
        'operator_label': '정문 CCTV',
        'address_text': '충청 지역 실제 주소 입력 예정',
        'location_note': '교차로 북측',
        'lat': '36.5',
        'lng': '127.3',
        'source_ref': 'runtime-camera-ref',
        'status': 'inactive',
    })
    assert valid['valid'] is True
    assert valid['edit_status'] == 'blocked_until_real_infrastructure_ready'
    assert valid['updates_product_row'] is False
    assert valid['deactivates_product_row'] is False


def test_cctv_detail_contract_returns_empty_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('cctv-detail', {'camera_id': 'cctv-real-id-after-db'})
    contract = payload['detail_contract']
    assert payload['item'] is None
    assert payload['items'] == []
    assert payload['found'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['valid_query'] is True
    assert payload['normalized_query']['camera_id'] == 'cctv-real-id-after-db'
    assert contract['required_query_fields'] == ['camera_id']
    assert contract['empty_state'] == 'selected_real_cctv_not_found'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_cctv_detail_validation_rejects_missing_or_long_id_without_db_read():
    server = load_server_module()
    missing = server.validate_cctv_detail({})
    assert missing['valid_query'] is False
    assert missing['reads_product_row'] is False
    assert missing['found'] is False
    assert {err['field'] for err in missing['errors']} == {'camera_id'}
    too_long = server.validate_cctv_detail({'camera_id': 'x' * 121})
    assert too_long['valid_query'] is False
    assert too_long['reads_product_row'] is False
    assert too_long['errors'][0]['field'] == 'camera_id'


def test_operator_product_page_includes_cctv_detail_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['CCTV 상세 확인 준비', '선택한 실제 CCTV가 없습니다.', '상세 내용은 실제 CCTV 등록 후 표시합니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_cctv_list_filter_contract_returns_empty_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('cctv', {
        'status': 'active',
        'region': '충청',
        'operator_label': '정문',
    })
    contract = payload['filter_contract']
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['valid_filter'] is True
    assert payload['normalized_filter']['status'] == 'active'
    for field in ['status', 'region', 'operator_label', 'include_inactive']:
        assert field in contract['allowed_query_fields']
    assert contract['empty_state'] == 'registered_real_cctv_not_found'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_cctv_list_filter_validation_rejects_unknown_status_without_db_read():
    server = load_server_module()
    payload = server.validate_cctv_filter({'status': 'unknown', 'include_inactive': 'maybe'})
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['valid_filter'] is False
    assert {err['field'] for err in payload['errors']} == {'status', 'include_inactive'}


def test_operator_product_page_includes_cctv_list_filter_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['CCTV 상태별 보기', '정상', '오프라인', '비활성 포함', '실제 CCTV 등록 전에는 목록과 위치가 비어 있습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_cctv_local_crud_saves_updates_and_deletes_real_user_rows(tmp_path=None):
    import tempfile
    server = load_server_module()
    with tempfile.TemporaryDirectory() as td:
        server.PRODUCT_DB_PATH = Path(td) / 'operator-product.db'
        created = server.operator_save('cctv', {
            'operator_label': '정문 CCTV',
            'address_text': '충청 실제 주소',
            'location_note': '교차로 북측',
            'lat': '36.5',
            'lng': '127.3',
            'source_ref': 'runtime-camera-ref',
            'status': 'active',
        })
        assert created['valid'] is True
        assert created['creates_product_row'] is True
        record_id = created['item']['id']
        assert server.operator_api('cctv')['items'][0]['operator_label'] == '정문 CCTV'
        assert server.operator_api('map')['items'][0]['label'] == '정문 CCTV'

        updated = server.operator_update('cctv', record_id, {
            'operator_label': '후문 CCTV',
            'address_text': '충청 실제 주소',
            'location_note': '교차로 남측',
            'lat': '36.6',
            'lng': '127.4',
            'source_ref': 'runtime-camera-ref-2',
            'status': 'inactive',
        })
        assert updated['valid'] is True
        assert updated['updates_product_row'] is True
        assert updated['item']['operator_label'] == '후문 CCTV'
        assert updated['item']['status'] == 'inactive'

        deleted = server.operator_delete('cctv', record_id)
        assert deleted['valid'] is True
        assert deleted['deletes_product_row'] is True
        assert server.operator_api('cctv')['items'] == []


def test_operator_cctv_section_exposes_edit_and_delete_forms_without_internal_terms(tmp_path=None):
    import tempfile
    server = load_server_module()
    with tempfile.TemporaryDirectory() as td:
        server.PRODUCT_DB_PATH = Path(td) / 'operator-product.db'
        server.operator_save('cctv', {
            'operator_label': '정문 CCTV',
            'address_text': '충청 실제 주소',
            'location_note': '교차로 북측',
            'lat': '36.5',
            'lng': '127.3',
            'source_ref': 'runtime-camera-ref',
            'status': 'active',
        })
        body = server.operator_product_section_page({'display_name': '관제 사용자'}, 'cctv')
    for required in ['정문 CCTV', '수정 저장', '삭제', '/update', '/delete']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_summary_counts_real_user_entered_rows_only(tmp_path=None):
    import tempfile
    server = load_server_module()
    with tempfile.TemporaryDirectory() as td:
        server.PRODUCT_DB_PATH = Path(td) / 'operator-product.db'
        server.operator_save('cctv', {
            'operator_label': '정문 CCTV',
            'address_text': '충청 실제 주소',
            'location_note': '교차로 북측',
            'lat': '36.5',
            'lng': '127.3',
            'source_ref': 'runtime-camera-ref',
            'status': 'active',
        })
        server.operator_save('events', {
            'title': '실제 접수 이벤트',
            'event_type': 'obstacle',
            'event_status': 'open',
            'address_text': '충청 실제 주소',
            'operator_note': '관제사가 입력한 이벤트',
        })
        server.operator_save('action-logs', {
            'title': '실제 조치',
            'action_type': 'report',
            'operator_note': '관제사가 입력한 조치',
            'status': 'resolved',
        })
        payload = server.operator_summary()
        body = server.operator_product_menu_page({'display_name': '관제 사용자'})
    assert payload['resource'] == 'operator-summary'
    assert payload['data_policy'] == 'real_user_entered_data_only'
    assert payload['seed_product_data_inserted'] is False
    assert payload['summary']['registered_cctv_count'] == 1
    assert payload['summary']['active_cctv_count'] == 1
    assert payload['summary']['event_count'] == 1
    assert payload['summary']['open_event_count'] == 1
    assert payload['summary']['action_count'] == 1
    for required in ['운영 요약', '등록 CCTV 1', '진행 중 이벤트 1', '조치 로그 1']:
        assert required in body
    encoded = json.dumps(payload, ensure_ascii=False).lower() + body.lower()
    for forbidden in ['worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_operator_product_page_includes_cctv_edit_deactivate_skeleton_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['CCTV 수정 준비', '선택한 CCTV가 없습니다', '수정 저장 준비 중', '비활성화 준비 중']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_product_db_runtime_config_contract_names_only_and_secret_free():
    server = load_server_module()
    contract = server.product_db_runtime_config_contract()
    assert contract['writes_enabled'] is False
    assert contract['connection_status'] == 'not_configured_in_git'
    assert contract['required_runtime_env'] == ['PRODUCT_DB_DSN', 'PRODUCT_DB_SSLMODE', 'PRODUCT_DB_SCHEMA']
    assert contract['local_only_files'] == ['.env.local', 'harness/runtime_nodes.json']
    encoded = json.dumps(contract, ensure_ascii=False).lower()
    for forbidden_value_hint in ['postgres://user:', 'password=', 'actual-secret-value', 'insert into', 'sample', 'fake']:
        assert forbidden_value_hint not in encoded


def test_product_schema_api_includes_runtime_config_contract():
    server = load_server_module()
    payload = server.product_schema_payload()
    runtime_config = payload['runtime_config']
    assert runtime_config['env_prefix'] == 'PRODUCT_DB_'
    assert runtime_config['allowed_current_behavior'] == 'declare_names_only_no_connection_attempt'
    assert runtime_config['requires_user_supplied_values'] is True


def test_product_db_readiness_api_reports_names_and_presence_only(monkeypatch):
    for name in ['PRODUCT_DB_DSN', 'PRODUCT_DB_SSLMODE', 'PRODUCT_DB_SCHEMA']:
        monkeypatch.delenv(name, raising=False)
    server = load_server_module()
    payload = server.product_db_readiness_payload()
    assert payload['resource'] == 'product-db-readiness'
    assert payload['connection_attempted'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['data_policy'] == 'real_user_entered_data_only'
    assert payload['required_runtime_env'] == [
        {'name': 'PRODUCT_DB_DSN', 'present': False},
        {'name': 'PRODUCT_DB_SSLMODE', 'present': False},
        {'name': 'PRODUCT_DB_SCHEMA', 'present': False},
    ]
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['postgres://user:', 'password=', 'actual-secret-value', 'insert into', 'sample', 'fake']:
        assert forbidden not in encoded


def test_product_db_readiness_is_exposed_from_schema_without_values():
    server = load_server_module()
    payload = server.product_schema_payload()
    readiness = payload['db_readiness']
    assert readiness['resource'] == 'product-db-readiness'
    assert readiness['allowed_current_behavior'] == 'presence_check_only_no_connection_attempt'
    assert readiness['requires_user_supplied_values'] is True


def test_kakao_runtime_config_contract_names_only_and_secret_free():
    server = load_server_module()
    contract = server.kakao_runtime_config_contract()
    assert contract['writes_enabled'] is False
    assert contract['connection_status'] == 'not_configured_in_git'
    assert contract['required_runtime_env'] == ['KAKAO_JAVASCRIPT_KEY', 'KAKAO_REST_API_KEY']
    assert contract['allowed_current_behavior'] == 'declare_names_only_no_external_call'
    encoded = json.dumps(contract, ensure_ascii=False).lower()
    for forbidden_value_hint in ['actual-secret-value', 'javascript-key-value', 'rest-api-key-value', 'password=', 'sample', 'fake']:
        assert forbidden_value_hint not in encoded


def test_kakao_readiness_api_reports_names_and_presence_only(monkeypatch):
    for name in ['KAKAO_JAVASCRIPT_KEY', 'KAKAO_REST_API_KEY']:
        monkeypatch.delenv(name, raising=False)
    server = load_server_module()
    payload = server.kakao_readiness_payload()
    assert payload['resource'] == 'kakao-readiness'
    assert payload['external_call_attempted'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['required_runtime_env'] == [
        {'name': 'KAKAO_JAVASCRIPT_KEY', 'present': False},
        {'name': 'KAKAO_REST_API_KEY', 'present': False},
    ]
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual-secret-value', 'javascript-key-value', 'rest-api-key-value', 'password=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_product_schema_exposes_kakao_readiness_without_values():
    server = load_server_module()
    payload = server.product_schema_payload()
    readiness = payload['kakao_readiness']
    assert readiness['resource'] == 'kakao-readiness'
    assert readiness['allowed_current_behavior'] == 'presence_check_only_no_external_call'
    assert readiness['requires_user_supplied_values'] is True


def test_kakao_geocode_preview_contract_is_validation_only_and_secret_free():
    server = load_server_module()
    payload = server.product_api_payload('kakao-geocode-preview')
    contract = payload['geocode_preview_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['external_call_attempted'] is False
    assert contract['required_fields'] == ['address_text']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual-secret-value', 'javascript-key-value', 'rest-api-key-value', 'password=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_kakao_geocode_preview_validation_never_calls_external_service_or_writes():
    server = load_server_module()
    missing = server.validate_kakao_geocode_preview({})
    assert missing['valid'] is False
    assert missing['external_call_attempted'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['normalized']['address_text'] == ''
    valid = server.validate_kakao_geocode_preview({'address_text': '충청 지역 실제 주소 입력 예정'})
    assert valid['valid'] is True
    assert valid['preview_status'] == 'ready_for_kakao_lookup_after_key_approval'
    assert valid['candidate_coordinates'] == []
    assert valid['external_call_attempted'] is False


def test_operator_product_page_includes_address_lookup_preview_button_and_status():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['주소 변환 확인', '주소 확인 상태', '주소를 입력하면 저장 전 위치 확인을 준비합니다.', '실제 위치 후보 없음']:
        assert required in body
    assert 'external_call_attempted' not in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_operator_product_page_includes_safe_map_placeholder_without_sdk_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['주소 확인용 지도 영역', '지도 사용 준비 전입니다', '저장 전 위치 확인 영역', '등록된 CCTV 위치만 표시합니다']:
        assert required in body
    for forbidden in ['SDK', 'external_call_attempted', 'API debug', 'Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_env_example_declares_product_db_runtime_names_without_values():
    body = (ROOT / '.env.example').read_text()
    for required in ['PRODUCT_DB_DSN=', 'PRODUCT_DB_SSLMODE=', 'PRODUCT_DB_SCHEMA=public']:
        assert required in body
    assert 'PRODUCT_DB_SYNC_ENABLED=false' in body
    for forbidden in ['postgres://user:', 'password=real-value', 'actual-secret-value']:
        assert forbidden not in body.lower()


def test_env_example_keeps_confirmed_provider_names_only_without_values():
    # Confirmed provider direction (2026-07-03 docs): Supabase. Env example may list
    # Supabase variable NAMES but never values; other providers stay out.
    body = (ROOT / '.env.example').read_text()
    encoded = body.lower()
    for forbidden in ['neon', 'rds_', 'cloud_sql']:
        assert forbidden not in encoded
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.upper().startswith(('SUPABASE_', 'NEXT_PUBLIC_SUPABASE_')):
            name, _, value = stripped.partition('=')
            assert value in ('', '10'), f'{name} must stay empty (or a plain timeout number) in .env.example'


def test_product_db_schema_doc_mentions_runtime_config_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['실제 DB 연결 전용 런타임 설정 계약', 'PRODUCT_DB_DSN', 'PRODUCT_DB_SSLMODE', 'PRODUCT_DB_SCHEMA', '값은 git/문서에 저장하지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_kakao_runtime_config_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['Kakao Map/Local 런타임 설정 계약', 'KAKAO_JAVASCRIPT_KEY', 'KAKAO_REST_API_KEY', '실제 키 값은 git/문서/API 응답에 저장하지 않는다', '/api/kakao/readiness', 'Kakao 주소 변환 preview API 계약', '/api/product/kakao-geocode-preview']:
        assert required in body


def test_product_db_schema_doc_mentions_cctv_registration_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['CCTV 등록 API 계약', '저장 전 preview API 계약', 'CCTV 등록 저장 API 계약', 'CCTV 수정/비활성화 API 계약', '/api/product/cctv-edit', 'updates_product_row: false', 'deactivates_product_row: false', 'operator_label', 'address_text', 'location_note', 'source_ref', '저장 비활성']:
        assert required in body


def test_product_db_schema_doc_mentions_cctv_detail_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['CCTV 상세 조회 API 계약', '/api/product/cctv-detail', 'item: null', 'found: false', 'reads_product_row: false', 'camera_id', '상세 CCTV 행을 읽지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_cctv_list_filter_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['CCTV 목록/상태 필터 API 계약', '/api/product/cctv', 'status', 'region', 'operator_label', 'include_inactive', '실제 CCTV 등록 전까지 빈 목록', '제품 DB에서 CCTV 행을 읽거나 만들지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_action_logs_filter_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['조치 로그 목록/유형 필터 API 계약', '/api/product/action-logs', 'action_type', 'event_id', 'operator_id', 'created_from', 'created_to', '실제 운영자 조치가 생기기 전까지 빈 목록', '제품 DB에서 조치 로그를 읽거나 만들지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_action_log_detail_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['조치 로그 상세 조회 API 계약', '/api/product/action-log-detail', 'item: null', 'found: false', 'reads_product_row: false', 'action_log_id', '상세 조치 행을 읽지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_events_status_update_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['이벤트 상태 변경 API 계약', '/api/product/events-status-update', 'event_id', 'event_status', 'operator_id', 'writes_enabled: false', 'updates_product_row: false', '상태 변경을 저장하지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_events_assignment_save_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['이벤트 담당 배정 저장 API 계약', '/api/product/events-assignment-save', 'assignee_operator_id', 'assigned_by', 'writes_enabled: false', 'updates_product_row: false', '담당 배정이나 조치 기록을 저장하지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_events_detail_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['이벤트 상세 조회 API 계약', '/api/product/events-detail', 'item: null', 'found: false', 'reads_product_row: false', 'event_id', '상세 행을 읽지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_action_log_save_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['조치 로그 작성 저장 API 계약', '/api/product/action-log-save', 'action_note', 'writes_enabled: false', 'creates_product_row: false', '조치 로그 행을 만들지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_jurisdictions_filter_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['관할/연락처 목록/유형 필터 API 계약', '/api/product/jurisdictions', 'jurisdiction_type', 'region', 'is_active', 'name', '실제 관할 정보가 등록되기 전까지 빈 목록', '제품 DB에서 관할 정보를 읽거나 만들지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_jurisdictions_registration_save_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['관할/연락처 등록 저장 API 계약', '/api/product/jurisdictions-registration-save', 'name', 'jurisdiction_type', 'contact_label', 'phone_ref', 'writes_enabled: false', 'creates_product_row: false', '관할 정보를 만들지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_jurisdiction_detail_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['관할/연락처 상세 조회 API 계약', '/api/product/jurisdictions-detail', 'item: null', 'found: false', 'reads_product_row: false', 'jurisdiction_id', '상세 관할/연락처 행을 읽지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_reports_filter_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['보고서 목록/기간 필터 API 계약', '/api/product/reports', 'report_type', 'period_start', 'period_end', 'created_by', '실제 운영 데이터가 생기기 전까지 빈 목록', '제품 DB에서 보고서를 읽거나 만들지 않는다', 'summary.cctv_count: 0']:
        assert required in body


def test_product_db_schema_doc_mentions_report_detail_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['보고서 상세 조회 API 계약', '/api/product/reports-detail', 'item: null', 'found: false', 'reads_product_row: false', 'report_id', '상세 보고서 행을 읽지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_settings_filter_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['설정 메뉴/항목 필터 API 계약', '/api/product/settings', 'operator_id', 'setting_key', 'scope', '실제 관제 설정이 생기기 전까지 빈 목록', '제품 DB에서 설정을 읽거나 만들지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_settings_detail_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['설정 상세 조회 API 계약', '/api/product/settings-detail', 'item: null', 'found: false', 'reads_product_row: false', 'setting_id', '상세 설정 행을 읽지 않는다']:
        assert required in body


def test_product_db_readme_mentions_cctv_form_skeleton_without_seed_data():
    body = (ROOT / 'product_db' / 'README.md').read_text()
    for required in ['CCTV 등록 폼', '저장 비활성', '저장 API도 비활성', '관제사 입력 전까지 행 생성 없음', 'CCTV 수정/비활성화', '/api/product/cctv-edit', '제품 DB 행을 수정하거나 비활성화하지 않는다']:
        assert required in body


def test_product_db_schema_doc_defines_empty_real_data_contract():
    doc_path = ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md'
    assert doc_path.exists()
    body = doc_path.read_text()
    for table in [
        'cctv_cameras',
        'cctv_stream_endpoints',
        'road_events',
        'operator_action_logs',
        'jurisdictions',
        'jurisdiction_contacts',
        'report_requests',
        'operator_settings',
    ]:
        assert table in body
    for required in ['PostGIS', 'lat', 'lng', 'geom', '빈 DB', '제품 DB에 INSERT 금지']:
        assert required in body
    lowered = body.lower()
    assert 'sample' not in lowered
    assert 'fake' not in lowered


def test_product_schema_api_contract_is_secret_free_and_no_seed_data():
    server = load_server_module()
    payload = server.product_schema_payload()
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    assert payload['data_policy'] == 'real_user_entered_data_only'
    assert payload['seed_policy'] == 'no_product_seed_data'
    assert payload['infrastructure_required'] is True
    assert payload['approval_required_for'] == ['kakao_keys', 'postgis_connection']
    for table in ['cctv_cameras', 'road_events', 'jurisdictions', 'operator_action_logs']:
        assert table in payload['tables']
    for forbidden in ['sample', 'fake', 'password', 'actual-secret-value']:
        assert forbidden not in encoded


def test_product_migration_skeleton_exists_and_has_expected_tables():
    migration = ROOT / 'product_db' / 'migrations' / '001_initial_empty_product_schema.sql'
    assert migration.exists()
    body = migration.read_text()
    for required in [
        'CREATE EXTENSION IF NOT EXISTS postgis',
        'CREATE TABLE IF NOT EXISTS cctv_cameras',
        'CREATE TABLE IF NOT EXISTS cctv_stream_endpoints',
        'CREATE TABLE IF NOT EXISTS road_events',
        'CREATE TABLE IF NOT EXISTS operator_action_logs',
        'CREATE TABLE IF NOT EXISTS jurisdictions',
        'CREATE TABLE IF NOT EXISTS jurisdiction_contacts',
        'CREATE TABLE IF NOT EXISTS report_requests',
        'CREATE TABLE IF NOT EXISTS operator_settings',
        'geometry(Point, 4326)',
    ]:
        assert required in body


def test_product_migration_contains_no_seed_or_secret_values():
    migration = ROOT / 'product_db' / 'migrations' / '001_initial_empty_product_schema.sql'
    body = migration.read_text()
    lowered = body.lower()
    for forbidden in ['insert into', 'sample', 'fake', 'demo', 'password', 'secret', 'api_key']:
        assert forbidden not in lowered
    assert 'COMMENT ON DATABASE' not in body


def test_product_migration_readme_declares_empty_db_policy():
    readme = ROOT / 'product_db' / 'README.md'
    assert readme.exists()
    body = readme.read_text()
    for required in ['빈 DB', '제품 데이터 seed 금지', '001_initial_empty_product_schema.sql', 'PostGIS']:
        assert required in body
    lowered = body.lower()
    assert 'sample' not in lowered
    assert 'fake' not in lowered


def test_camera_connection_contract_returns_empty_without_external_or_db_work():
    server = load_server_module()
    payload = server.product_api_payload('camera-connections')
    contract = payload['connection_contract']
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['external_call_attempted'] is False
    assert payload['raw_video_storage_enabled'] is False
    assert contract['transport_target'] == 'webrtc'
    assert contract['debug_fallback_candidate'] == 'mjpeg'
    assert contract['required_fields'] == ['camera_id', 'source_ref', 'transport', 'connection_label']
    assert contract['requires_before_enable'] == ['registered_real_cctv', 'approved_camera_sender', 'operator_confirmed_live_view']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_operator_product_page_includes_live_video_connection_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['실시간 영상 연결 준비', '연결된 실제 카메라가 없습니다.', '원본 영상 저장 없이 실시간 보기만 준비합니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_product_db_schema_doc_mentions_camera_connection_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['/api/product/camera-connections', '실시간 영상 연결 API 계약', 'items: []', 'external_call_attempted: false', 'raw_video_storage_enabled: false', '원본 영상을 저장하지 않는다']:
        assert required in body


def test_camera_connection_preview_contract_is_disabled_until_real_sender_ready():
    server = load_server_module()
    payload = server.product_api_payload('camera-connection-preview')
    contract = payload['preview_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['external_call_attempted'] is False
    assert contract['raw_video_storage_enabled'] is False
    assert contract['required_fields'] == ['camera_id', 'source_ref', 'transport', 'connection_label']
    assert contract['requires_before_enable'] == ['registered_real_cctv', 'approved_camera_sender', 'operator_confirmed_live_view']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_camera_connection_preview_validation_never_calls_sender_or_writes():
    server = load_server_module()
    missing = server.validate_camera_connection_preview({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert missing['external_call_attempted'] is False
    assert missing['raw_video_storage_enabled'] is False
    assert {err['field'] for err in missing['errors']} >= {'camera_id', 'source_ref', 'transport', 'connection_label'}
    valid = server.validate_camera_connection_preview({
        'camera_id': 'real-camera-id-after-registration',
        'source_ref': 'runtime-camera-ref',
        'transport': 'webrtc',
        'connection_label': '관제 실시간 보기',
    })
    assert valid['valid'] is True
    assert valid['preview_status'] == 'blocked_until_real_camera_sender_approved'
    assert valid['external_call_attempted'] is False
    assert valid['raw_video_storage_enabled'] is False


def test_camera_nodes_contract_returns_empty_without_sender_or_product_db_work():
    server = load_server_module()
    payload = server.product_api_payload('camera-nodes')
    contract = payload['node_contract']
    assert payload['resource'] == 'camera-nodes'
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['external_call_attempted'] is False
    assert payload['raw_video_storage_enabled'] is False
    assert contract['node_role_target'] == 'camera_laptop_sender'
    assert contract['allowed_transports'] == ['webrtc', 'mjpeg']
    assert contract['requires_before_enable'] == ['operator_registered_real_cctv', 'approved_camera_device', 'runtime_sender_secret_configured']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret_value', 'api_key']:
        assert forbidden not in encoded


def test_operator_product_page_includes_camera_device_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['카메라 장치 준비', '등록된 실제 카메라 장치가 없습니다.', '장치 등록 전에는 연결 상태를 표시하지 않습니다.', '원본 영상 저장은 사용하지 않습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_product_schema_payload_includes_camera_nodes_contract():
    server = load_server_module()
    payload = server.product_schema_payload()
    contract = payload['camera_nodes_contract']
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['external_call_attempted'] is False
    assert contract['raw_video_storage_enabled'] is False


def test_product_db_docs_mention_camera_nodes_contract():
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for body in [schema_doc, readme]:
        for required in ['/api/product/camera-nodes', '카메라 장치 등록/상태 API 계약', 'external_call_attempted: false', 'raw_video_storage_enabled: false', '제품 DB 행을 조회하거나 만들지 않는다']:
            assert required in body


def test_camera_node_registration_save_contract_is_disabled_until_real_sender_ready():
    server = load_server_module()
    payload = server.product_api_payload('camera-node-registration-save')
    contract = payload['save_contract']
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['external_call_attempted'] is False
    assert contract['raw_video_storage_enabled'] is False
    assert contract['required_fields'] == ['node_id', 'device_label', 'camera_index', 'camera_label', 'transport', 'source_ref']
    assert contract['requires_before_enable'] == ['operator_registered_real_cctv', 'approved_camera_device', 'runtime_sender_configured']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret_value', 'api_key']:
        assert forbidden not in encoded


def test_camera_node_registration_save_validation_never_calls_sender_or_writes():
    server = load_server_module()
    missing = server.validate_camera_node_registration_save({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert missing['external_call_attempted'] is False
    assert missing['raw_video_storage_enabled'] is False
    assert {err['field'] for err in missing['errors']} >= {'node_id', 'device_label', 'camera_index', 'camera_label', 'transport', 'source_ref'}
    valid = server.validate_camera_node_registration_save({
        'node_id': 'camera-laptop-real-01',
        'device_label': '관제 노트북 카메라 1',
        'camera_index': '1',
        'camera_label': 'USB 웹캠',
        'transport': 'webrtc',
        'source_ref': 'runtime-camera-device-ref',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_real_camera_device_storage_ready'
    assert valid['external_call_attempted'] is False
    assert valid['raw_video_storage_enabled'] is False


def test_product_schema_payload_includes_camera_node_registration_save_contract():
    server = load_server_module()
    payload = server.product_schema_payload()
    contract = payload['camera_node_registration_save_contract']
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['external_call_attempted'] is False
    assert contract['raw_video_storage_enabled'] is False


def test_product_db_docs_mention_camera_node_registration_save_contract():
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for body in [schema_doc, readme]:
        for required in ['/api/product/camera-node-registration-save', '카메라 장치 등록 저장 API 비활성 계약', 'external_call_attempted: false', 'raw_video_storage_enabled: false', '제품 DB 행을 만들거나 수정하지 않는다']:
            assert required in body


def test_operator_product_page_includes_camera_connection_preview_disabled_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['실시간 연결 확인 준비', '연결 대상 CCTV', '연결 방식', '연결 표시명', '카메라 연결 확인은 아직 실행하지 않습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_product_db_schema_doc_mentions_camera_connection_preview_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['/api/product/camera-connection-preview', '실시간 연결 확인 preview API 계약', 'camera_id', 'source_ref', 'transport', 'connection_label', 'external_call_attempted: false', 'raw_video_storage_enabled: false']:
        assert required in body


def test_login_default_dashboard_goes_straight_to_realtime_control_room():
    server = load_server_module()
    body = server.operator_dashboard_page({'display_name': '초기 관리자', 'role': 'supervisor'})
    assert '지도 중심 집중 모드' in body
    assert '실시간 영상' in body
    assert '객체 분석 오버레이' not in body
    assert '현재 작업 현황' not in body
    assert '작업 현황' not in body


def test_ai_recommendations_contract_returns_empty_without_gpu_or_fake_data():
    server = load_server_module()
    payload = server.product_api_payload('ai-recommendations', {'event_id': 'real-event-id-after-pipeline'})
    contract = payload['recommendation_contract']
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['gpu_attempted'] is False
    assert payload['valid_query'] is True
    assert payload['normalized_query']['event_id'] == 'real-event-id-after-pipeline'
    assert contract['required_query_fields'] == ['event_id']
    assert contract['allowed_recommendation_types'] == ['report', 'alternate_jurisdiction', 'dismissed', 'hold', 'resolved']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['sample', 'fake', 'password', 'secret', 'api_key']:
        assert forbidden not in encoded


def test_ai_recommendations_validation_rejects_missing_or_long_event_without_gpu():
    server = load_server_module()
    missing = server.validate_ai_recommendations({})
    assert missing['valid_query'] is False
    assert missing['gpu_attempted'] is False
    assert missing['items'] == []
    assert {err['field'] for err in missing['errors']} == {'event_id'}
    too_long = server.validate_ai_recommendations({'event_id': 'x' * 121})
    assert too_long['valid_query'] is False
    assert too_long['gpu_attempted'] is False
    assert too_long['errors'][0]['field'] == 'event_id'


def test_operator_product_page_includes_ai_recommendations_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['AI 추천 준비', '추천에 필요한 실제 이벤트가 없습니다.', '관제사가 최종 선택합니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_product_db_schema_doc_mentions_ai_recommendations_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['/api/product/ai-recommendations', 'AI 추천 API 계약', 'gpu_attempted: false', 'items: []', '추천에 필요한 데이터가 아직 없습니다']:
        assert required in body


def test_auth_policy_contract_is_login_only_and_secret_free():
    server = load_server_module()
    payload = server.auth_policy_payload()
    assert payload['login_required'] is True
    assert payload['signup_enabled'] is False
    assert payload['external_login_enabled'] is False
    assert payload['allowed_account_source'] == 'pre_registered_employee_accounts'
    assert payload['password_storage'] == 'hash_only'
    assert payload['plaintext_password_storage_enabled'] is False
    assert payload['login_attempt_log_storage_enabled'] is False
    assert payload['account_lockout_enabled'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['returns_secret_values'] is False
    assert payload['roles'] == ['viewer', 'operator', 'cctv_manager', 'supervisor']
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual-secret-value', 'private_key=', 'insert into', 'sample', 'fake']:
        assert forbidden not in encoded


def test_operator_product_page_includes_auth_policy_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['로그인/권한 안내', '등록된 사원 계정으로만 접속합니다.', '회원가입과 외부 로그인은 사용하지 않습니다.', '비밀번호 원문은 저장하지 않고 권한에 따라 메뉴를 사용합니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_product_db_schema_doc_mentions_auth_policy_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['/api/auth/policy', '로그인/권한 정책 API 계약', 'login_required: true', 'signup_enabled: false', 'external_login_enabled: false', 'password_storage: hash_only', 'secret 값을 반환하지 않는다']:
        assert required in body


def test_product_db_readme_mentions_auth_policy_without_product_rows():
    body = (ROOT / 'product_db' / 'README.md').read_text()
    for required in ['로그인/권한 정책 현재 범위', '/api/auth/policy', '회원가입과 외부 로그인은 비활성', '제품 DB 행을 만들거나 수정하지 않는다', 'secret 값을 반환하지 않는다']:
        assert required in body


def test_auth_session_payload_returns_current_user_without_secret_or_product_rows():
    server = load_server_module()
    user = {'employee_id': 'operator-login', 'role': 'operator', 'display_name': '관제 담당자', 'login_at_kst': '2026-06-30 07:30:00 KST'}
    payload = server.auth_session_payload(user)
    assert payload['authenticated'] is True
    assert payload['employee_id'] == 'operator-login'
    assert payload['display_name'] == '관제 담당자'
    assert payload['role'] == 'operator'
    assert payload['allowed_roles'] == ['viewer', 'operator', 'cctv_manager', 'supervisor']
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['returns_secret_values'] is False
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['password_value', 'actual-secret-value', 'api_key', 'private_key', 'sample', 'fake']:
        assert forbidden not in encoded


def test_auth_session_payload_rejects_missing_user_without_product_rows():
    server = load_server_module()
    payload = server.auth_session_payload(None)
    assert payload['authenticated'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['returns_secret_values'] is False
    assert 'employee_id' not in payload


def test_logout_session_invalidation_removes_server_side_session_without_product_rows():
    server = load_server_module()
    token = 'test-logout-token'
    server.SESSIONS[token] = {
        'employee_id': 'operator-login',
        'role': 'operator',
        'display_name': '관제 담당자',
        'login_at_kst': '2026-06-30 07:40:00 KST',
    }
    result = server.invalidate_session_from_cookie(f'other=value; ops_session={token}; theme=dark')
    assert result['invalidated'] is True
    assert result['writes_enabled'] is False
    assert result['creates_product_row'] is False
    assert result['updates_product_row'] is False
    assert result['returns_secret_values'] is False
    assert token not in server.SESSIONS
    encoded = json.dumps(result, ensure_ascii=False).lower()
    for forbidden in ['password_value', 'actual-secret-value', 'api_key', 'private_key', 'sample', 'fake']:
        assert forbidden not in encoded


def test_logout_session_invalidation_is_safe_without_cookie():
    server = load_server_module()
    result = server.invalidate_session_from_cookie('')
    assert result['invalidated'] is False
    assert result['writes_enabled'] is False
    assert result['creates_product_row'] is False
    assert result['updates_product_row'] is False
    assert result['returns_secret_values'] is False


def test_product_db_schema_doc_mentions_auth_session_contract():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['/api/auth/session', '현재 로그인 사원 확인 API 계약', 'authenticated: true', 'returns_secret_values: false', '제품 DB 행을 만들거나 수정하지 않는다']:
        assert required in body


def test_product_db_schema_doc_mentions_logout_session_invalidation():
    body = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    for required in ['/logout', '현재 사원 세션 종료 경로', '서버 메모리의 세션 토큰도 제거', '비밀번호/API key/secret 값을 반환하지 않는다']:
        assert required in body


def test_product_db_readme_mentions_auth_session_without_secret_values():
    body = (ROOT / 'product_db' / 'README.md').read_text()
    for required in ['/api/auth/session', '현재 로그인 사원 확인', '비밀번호/API key/secret 값을 반환하지 않는다', '제품 DB 행을 만들거나 수정하지 않는다']:
        assert required in body


def test_product_db_readme_mentions_logout_session_invalidation_without_secret_values():
    body = (ROOT / 'product_db' / 'README.md').read_text()
    for required in ['/logout', '현재 사원 세션 종료 경로', '서버 메모리 세션 토큰 제거', '비밀번호/API key/secret 값을 반환하지 않는다']:
        assert required in body


def test_init_login_db_hashes_password_without_printing_or_storing_plaintext():
    import tempfile
    spec = importlib.util.spec_from_file_location('init_login_db', ROOT / 'scripts/init_login_db.py')
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / 'auth.db'
        result = module.upsert_employee(db_path, 'operator-real', 'do-not-print-this-password', 'operator', '실제 관제사')
        assert result['employee_id'] == 'operator-real'
        conn = module.sqlite3.connect(db_path)
        conn.row_factory = module.sqlite3.Row
        row = conn.execute('SELECT * FROM employee_accounts WHERE employee_id=?', ('operator-real',)).fetchone()
        conn.close()
    assert row is not None
    assert row['password_hash'] != 'do-not-print-this-password'
    assert row['salt'] != 'do-not-print-this-password'
    assert row['hash_algorithm'] == 'pbkdf2_sha256'
    assert row['hash_iterations'] == module.PBKDF2_ITERATIONS
    assert module.verify_password('do-not-print-this-password', row['salt'], row['password_hash']) is True
    assert module.verify_password('wrong-password', row['salt'], row['password_hash']) is False
    encoded = ''.join(str(row[key]) for key in row.keys())
    assert 'do-not-print-this-password' not in encoded


def test_init_login_db_account_can_log_in_through_dashboard_verify_user():
    import tempfile
    init_spec = importlib.util.spec_from_file_location('init_login_db', ROOT / 'scripts/init_login_db.py')
    assert init_spec is not None
    init_module = importlib.util.module_from_spec(init_spec)
    assert init_spec.loader is not None
    init_spec.loader.exec_module(init_module)
    server = load_server_module()
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / 'auth.db'
        init_module.upsert_employee(db_path, 'operator-login', 'login-password-not-printed', 'supervisor', '로그인 담당자')
        old_db_path = server.DB_PATH
        server.DB_PATH = db_path
        try:
            user = server.verify_user('operator-login', 'login-password-not-printed')
            wrong = server.verify_user('operator-login', 'wrong-password')
        finally:
            server.DB_PATH = old_db_path
    assert user is not None
    assert user['employee_id'] == 'operator-login'
    assert user['role'] == 'supervisor'
    assert wrong is None


def test_init_login_db_script_has_no_embedded_static_account_hash_or_plaintext_secret():
    body = (ROOT / 'scripts' / 'init_login_db.py').read_text().lower()
    for forbidden in [
        '2445c07ef531a9f4fa7a2644c1a70bf6b608aa48e8d90d532f3ac15bbb5ff807',
        '329547c7a4d693bb0d3d5cf15e5ef877',
        'delete from employee_accounts',
        'password=',
        'actual-secret-value',
        'private_key=',
    ]:
        assert forbidden not in body


def test_show_login_accounts_lists_safe_account_status_only():
    import tempfile
    init_spec = importlib.util.spec_from_file_location('init_login_db', ROOT / 'scripts/init_login_db.py')
    assert init_spec is not None
    init_module = importlib.util.module_from_spec(init_spec)
    assert init_spec.loader is not None
    init_spec.loader.exec_module(init_module)
    show_spec = importlib.util.spec_from_file_location('show_login_accounts', ROOT / 'scripts/show_login_accounts.py')
    assert show_spec is not None
    show_module = importlib.util.module_from_spec(show_spec)
    assert show_spec.loader is not None
    show_spec.loader.exec_module(show_module)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / 'auth.db'
        init_module.upsert_employee(db_path, 'operator-visible', 'never-return-this-password', 'operator', '조회 담당자')
        payload = show_module.list_accounts(db_path)
    assert payload['account_count'] == 1
    assert payload['accounts'] == [{
        'employee_id': 'operator-visible',
        'role': 'operator',
        'display_name': '조회 담당자',
        'is_active': 1,
        'created_at_kst': payload['accounts'][0]['created_at_kst'],
        'updated_at_kst': payload['accounts'][0]['updated_at_kst'],
    }]
    assert payload['returns_secret_values'] is False
    assert payload['password_plaintext_returned'] is False
    assert payload['password_hash_returned'] is False
    assert payload['salt_returned'] is False
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['never-return-this-password', 'actual-secret-value', 'api_key', 'private_key']:
        assert forbidden not in encoded


def test_show_login_accounts_text_includes_url_and_no_secret_values():
    import tempfile
    show_spec = importlib.util.spec_from_file_location('show_login_accounts', ROOT / 'scripts/show_login_accounts.py')
    assert show_spec is not None
    show_module = importlib.util.module_from_spec(show_spec)
    assert show_spec.loader is not None
    show_spec.loader.exec_module(show_module)
    with tempfile.TemporaryDirectory() as tmpdir:
        payload = show_module.list_accounts(Path(tmpdir) / 'missing-auth.db')
    body = show_module.format_text(payload, 'http://127.0.0.1:8000')
    assert '접속 주소: http://127.0.0.1:8000' in body
    assert '등록 계정 수: 0' in body
    assert '비밀번호/해시/salt 출력: 없음' in body
    for forbidden in ['actual-secret-value', 'api_key', 'private_key']:
        assert forbidden not in body.lower()


def test_product_operational_summary_contract_returns_zero_metrics_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('operational-summary')
    expected_metrics = [
        'registered_cctv_count', 'active_cctv_count', 'offline_cctv_count', 'inactive_cctv_count',
        'event_count', 'action_count', 'open_event_count', 'unassigned_jurisdiction_count',
    ]
    assert payload['resource'] == 'operational-summary'
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['summary'] == {metric: 0 for metric in expected_metrics}
    assert payload['summary_contract']['metrics'] == expected_metrics
    assert payload['data_policy'] == 'real_user_entered_data_only'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_product_schema_payload_includes_operational_summary_contract():
    server = load_server_module()
    payload = server.product_schema_payload()
    contract = payload['operational_summary_contract']
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['reads_product_row'] is False
    assert 'registered_cctv_count' in contract['metrics']
    assert 'unassigned_jurisdiction_count' in contract['metrics']


def test_product_db_docs_mention_operational_summary_contract():
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for body in [schema_doc, readme]:
        for required in ['/api/product/operational-summary', '운영 요약 지표', 'reads_product_row: false', '제품 DB 행을 조회하거나 만들지 않는다']:
            assert required in body


def test_product_migration_validator_rejects_seed_or_secret_sql_and_matches_runtime_status_contract():
    spec = importlib.util.spec_from_file_location('validate_product_migration', ROOT / 'scripts/validate_product_migration.py')
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    payload = module.validate_migration(ROOT / 'product_db/migrations/001_initial_empty_product_schema.sql')
    assert payload['valid'] is True
    assert payload['creates_product_row'] is False
    assert payload['raw_video_storage_enabled'] is False
    assert payload['secret_values_detected'] is False
    assert payload['status_contract_aligned'] is True
    assert payload['allowed_cctv_status_values'] == ['active', 'offline', 'inactive', 'pending_review']
    assert payload['insert_statements_found'] == []
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_product_db_docs_mention_migration_safety_validator():
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for body in [schema_doc, readme]:
        for required in ['scripts/validate_product_migration.py', '제품 DB seed 없음', 'status 계약 일치']:
            assert required in body


def test_camera_sender_readiness_contract_reports_names_only_without_camera_or_network():
    server = load_server_module()
    payload = server.camera_sender_readiness_payload()
    assert payload['resource'] == 'camera-sender-readiness'
    assert payload['camera_attempted'] is False
    assert payload['sender_started'] is False
    assert payload['network_attempted'] is False
    assert payload['raw_video_storage_enabled'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['required_runtime_env'] == [
        {'name': 'CAMERA_SENDER_NODE_ID', 'present': False},
        {'name': 'CAMERA_SENDER_SOURCE_REF', 'present': False},
        {'name': 'CAMERA_SENDER_TRANSPORT', 'present': False},
    ]
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_product_schema_payload_includes_camera_sender_readiness_contract():
    server = load_server_module()
    payload = server.product_schema_payload()
    contract = payload['camera_sender_readiness_contract']
    assert contract['allowed_current_behavior'] == 'presence_check_only_no_camera_open_no_sender_start_no_network'
    assert contract['requires_user_supplied_values'] is True
    assert contract['raw_video_storage_enabled'] is False


def test_product_api_exposes_camera_sender_readiness_empty_contract():
    server = load_server_module()
    payload = server.product_api_payload('camera-sender-readiness')
    assert payload['resource'] == 'camera-sender-readiness'
    assert payload['camera_attempted'] is False
    assert payload['sender_started'] is False
    assert payload['network_attempted'] is False
    assert payload['raw_video_storage_enabled'] is False


def test_operator_product_page_includes_camera_sender_readiness_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['카메라 송신 준비', '실제 카메라 연결은 아직 실행하지 않았습니다.', '장치 식별자와 연결 참조가 준비되면 확인합니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_product_db_docs_mention_camera_sender_readiness_contract():
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for body in [schema_doc, readme]:
        for required in ['/api/product/camera-sender-readiness', '카메라 sender 준비상태 API 계약', 'camera_attempted: false', 'sender_started: false', 'raw_video_storage_enabled: false', '실제 카메라를 열지 않는다']:
            assert required in body


def test_webrtc_signaling_readiness_contract_reports_names_only_without_network_or_camera():
    server = load_server_module()
    payload = server.webrtc_signaling_readiness_payload()
    assert payload['resource'] == 'webrtc-signaling-readiness'
    assert payload['network_attempted'] is False
    assert payload['camera_attempted'] is False
    assert payload['sender_started'] is False
    assert payload['raw_video_storage_enabled'] is False
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['required_runtime_env'] == [
        {'name': 'WEBRTC_SIGNALING_URL', 'present': False},
        {'name': 'WEBRTC_ROOM_ID', 'present': False},
        {'name': 'WEBRTC_AUTH_REF', 'present': False},
    ]
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_product_schema_and_api_expose_webrtc_signaling_readiness_contract():
    server = load_server_module()
    schema = server.product_schema_payload()
    contract = schema['webrtc_signaling_readiness_contract']
    assert contract['allowed_current_behavior'] == 'presence_check_only_no_network_no_camera_no_sender'
    assert contract['requires_user_supplied_values'] is True
    assert contract['raw_video_storage_enabled'] is False
    payload = server.product_api_payload('webrtc-signaling-readiness')
    assert payload['resource'] == 'webrtc-signaling-readiness'
    assert payload['network_attempted'] is False
    assert payload['camera_attempted'] is False


def test_operator_product_page_includes_webrtc_signaling_readiness_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['실시간 연결 중계 준비', '중계 서버 연결은 아직 실행하지 않았습니다.', '주소와 방 식별자가 준비되면 연결 전 상태만 확인합니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_product_db_docs_mention_webrtc_signaling_readiness_contract():
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for body in [schema_doc, readme]:
        for required in ['/api/product/webrtc-signaling-readiness', '실시간 연결 중계 준비상태 API 계약', 'network_attempted: false', 'camera_attempted: false', 'raw_video_storage_enabled: false', '외부 중계 서버에 연결하지 않는다']:
            assert required in body


def test_webrtc_session_preview_contract_validates_inputs_without_network_or_camera():
    server = load_server_module()
    payload = server.validate_webrtc_session_preview({
        'camera_id': 'real-camera-after-registration',
        'signaling_room_id': 'operator-room-01',
        'connection_mode': 'viewer',
    })
    assert payload['resource'] == 'webrtc-session-preview'
    assert payload['valid'] is True
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['network_attempted'] is False
    assert payload['camera_attempted'] is False
    assert payload['sender_started'] is False
    assert payload['raw_video_storage_enabled'] is False
    assert payload['preview_status'] == 'blocked_until_private_signaling_and_real_camera_approved'
    assert payload['requires_before_enable'] == [
        'registered_real_cctv',
        'approved_webrtc_signaling_endpoint',
        'runtime_signaling_configured',
        'operator_confirmed_private_access',
    ]
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_product_schema_and_api_expose_webrtc_session_preview_contract():
    server = load_server_module()
    schema = server.product_schema_payload()
    contract = schema['webrtc_session_preview_contract']
    assert contract['allowed_current_behavior'] == 'validate_input_only_no_network_no_camera_no_sender_no_product_db_write'
    assert contract['network_attempted'] is False
    assert contract['raw_video_storage_enabled'] is False
    payload = server.product_api_payload('webrtc-session-preview')
    assert payload['resource'] == 'webrtc-session-preview'
    assert payload['preview_contract'] == contract


def test_product_db_docs_mention_webrtc_session_preview_contract():
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for body in [schema_doc, readme]:
        for required in ['/api/product/webrtc-session-preview', '실시간 연결 세션 preview API 계약', 'network_attempted: false', 'sender_started: false', 'raw_video_storage_enabled: false', '제품 DB에 연결 세션을 만들지 않는다']:
            assert required in body


def test_live_view_quality_gate_contract_declares_thresholds_without_camera_or_gpu():
    server = load_server_module()
    payload = server.product_api_payload('live-view-quality-gate')
    contract = payload['quality_gate_contract']
    assert payload['resource'] == 'live-view-quality-gate'
    assert payload['items'] == []
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['network_attempted'] is False
    assert payload['camera_attempted'] is False
    assert payload['sender_started'] is False
    assert payload['gpu_attempted'] is False
    assert payload['raw_video_storage_enabled'] is False
    assert contract['video_pass_fps'] == 25
    assert contract['video_target_fps'] == 30
    assert contract['input_resolution'] == '1920x1080'
    assert contract['duplicate_frame_target'] == 0
    assert contract['latency_target_ms'] == 100
    assert contract['real_gate_status'] == 'not_attempted'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_product_schema_exposes_live_view_quality_gate_contract():
    server = load_server_module()
    payload = server.product_schema_payload()
    contract = payload['live_view_quality_gate_contract']
    assert contract['camera_attempted'] is False
    assert contract['gpu_attempted'] is False
    assert contract['raw_video_storage_enabled'] is False
    assert contract['allowed_current_behavior'] == 'declare_acceptance_thresholds_only_no_camera_no_network_no_gpu'


def test_operator_product_page_includes_live_view_quality_gate_empty_state_without_internal_terms():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['영상 품질 확인 기준', '실제 카메라 품질 확인은 아직 실행하지 않았습니다.', '통과 기준 25fps / 목표 30fps', '1920×1080 입력 유지']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_product_db_docs_mention_live_view_quality_gate_contract():
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for body in [schema_doc, readme]:
        for required in ['/api/product/live-view-quality-gate', '실시간 영상 품질 확인 기준 API 계약', 'video_pass_fps: 25', 'video_target_fps: 30', 'camera_attempted: false', 'gpu_attempted: false', 'raw_video_storage_enabled: false']:
            assert required in body


def test_live_view_quality_evidence_preview_validates_metrics_without_camera_or_storage():
    server = load_server_module()
    payload = server.validate_live_view_quality_evidence_preview({
        'camera_id': 'real-camera-after-registration',
        'observed_resolution': '1920x1080',
        'observed_fps': '30',
        'duplicate_frames': '0',
        'latency_ms': '80',
        'check_rounds': '3',
    })
    assert payload['resource'] == 'live-view-quality-evidence-preview'
    assert payload['valid'] is True
    assert payload['gate_status'] == 'blocked_until_real_camera_gate_approved'
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['network_attempted'] is False
    assert payload['camera_attempted'] is False
    assert payload['sender_started'] is False
    assert payload['gpu_attempted'] is False
    assert payload['raw_video_storage_enabled'] is False
    assert payload['normalized']['observed_fps'] == 30.0
    assert payload['normalized']['duplicate_frames'] == 0
    assert payload['normalized']['latency_ms'] == 80.0
    assert payload['normalized']['check_rounds'] == 3
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_live_view_quality_evidence_preview_rejects_bad_metrics_without_claiming_real_gate_pass():
    server = load_server_module()
    payload = server.validate_live_view_quality_evidence_preview({
        'camera_id': '',
        'observed_resolution': '1280x720',
        'observed_fps': '12',
        'duplicate_frames': '2',
        'latency_ms': '200',
        'check_rounds': '1',
    })
    assert payload['valid'] is False
    assert payload['real_gate_passed'] is False
    assert payload['gate_status'] == 'blocked_until_required_inputs'
    assert {err['field'] for err in payload['errors']} >= {
        'camera_id', 'observed_resolution', 'observed_fps', 'duplicate_frames', 'latency_ms', 'check_rounds'
    }
    assert payload['camera_attempted'] is False
    assert payload['gpu_attempted'] is False
    assert payload['raw_video_storage_enabled'] is False


def test_product_schema_api_and_docs_expose_live_view_quality_evidence_preview_contract():
    server = load_server_module()
    schema = server.product_schema_payload()
    contract = schema['live_view_quality_evidence_preview_contract']
    assert contract['required_fields'] == ['camera_id', 'observed_resolution', 'observed_fps', 'duplicate_frames', 'latency_ms', 'check_rounds']
    assert contract['real_gate_can_pass_in_this_endpoint'] is False
    assert contract['allowed_current_behavior'] == 'validate_declared_metrics_only_no_camera_no_network_no_gpu_no_storage'
    payload = server.product_api_payload('live-view-quality-evidence-preview')
    assert payload['resource'] == 'live-view-quality-evidence-preview'
    assert payload['preview_contract'] == contract
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['품질 확인 결과 입력 준비', '실제 통과 판정은 아직 하지 않습니다.', '반복 확인 횟수']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/live-view-quality-evidence-preview', '실시간 영상 품질 확인 결과 preview API 계약', 'real_gate_passed: false', 'camera_attempted: false', 'gpu_attempted: false', 'raw_video_storage_enabled: false']:
            assert required in doc


def test_live_view_gate_approval_checklist_contract_blocks_real_camera_actions():
    server = load_server_module()
    payload = server.product_api_payload('live-view-gate-approval-checklist')
    contract = payload['approval_checklist_contract']
    assert payload['resource'] == 'live-view-gate-approval-checklist'
    assert payload['items'] == []
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['network_attempted'] is False
    assert payload['camera_attempted'] is False
    assert payload['sender_started'] is False
    assert payload['gpu_attempted'] is False
    assert payload['raw_video_storage_enabled'] is False
    assert payload['real_gate_passed'] is False
    assert contract['required_operator_inputs'] == ['registered_real_cctv', 'approved_camera_device', 'runtime_sender_configured', 'operator_confirmed_live_view', 'repeated_real_camera_evidence']
    assert contract['approval_required_for'] == ['real_camera_access', 'camera_sender_start', 'private_live_view_connection']
    assert contract['allowed_current_behavior'] == 'checklist_only_no_camera_no_network_no_gpu_no_storage'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_product_schema_and_operator_page_expose_live_view_gate_checklist_without_internal_terms():
    server = load_server_module()
    schema = server.product_schema_payload()
    contract = schema['live_view_gate_approval_checklist_contract']
    assert contract['camera_attempted'] is False
    assert contract['sender_started'] is False
    assert contract['gpu_attempted'] is False
    assert contract['raw_video_storage_enabled'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['실제 카메라 확인 전 필요 조건', '사용자 승인과 실제 CCTV 등록이 필요합니다.', '현재는 확인 목록만 표시하며 카메라, 중계, GPU, 원본 저장은 실행하지 않습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body


def test_product_db_docs_mention_live_view_gate_approval_checklist_contract():
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/live-view-gate-approval-checklist', '실제 카메라 확인 전 필요 조건 API 계약', 'camera_attempted: false', 'sender_started: false', 'gpu_attempted: false', 'raw_video_storage_enabled: false', '실제 카메라 품질 통과 판정을 하지 않는다']:
            assert required in doc


def test_live_view_storage_policy_contract_keeps_storage_disabled():
    server = load_server_module()
    payload = server.product_api_payload('live-view-storage-policy')
    contract = payload['storage_policy_contract']
    assert payload['resource'] == 'live-view-storage-policy'
    assert payload['items'] == []
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['network_attempted'] is False
    assert payload['camera_attempted'] is False
    assert payload['sender_started'] is False
    assert payload['gpu_attempted'] is False
    assert payload['raw_video_storage_enabled'] is False
    assert payload['frame_snapshot_storage_enabled'] is False
    assert payload['clip_export_enabled'] is False
    assert payload['retention_policy_enabled'] is False
    assert contract['allowed_current_behavior'] == 'policy_status_only_no_camera_no_network_no_gpu_no_storage'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_schema_operator_page_and_docs_expose_live_view_storage_policy_without_internal_terms():
    server = load_server_module()
    schema = server.product_schema_payload()
    assert schema['live_view_storage_policy_contract']['raw_video_storage_enabled'] is False
    assert schema['live_view_storage_policy_contract']['clip_export_enabled'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['영상 저장 정책 준비', '원본 영상 저장은 현재 사용하지 않습니다.', '프레임 캡처, 클립 내보내기, 보관 기간 정책도 비활성 상태입니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/live-view-storage-policy', '영상 저장 정책 API 계약', 'raw_video_storage_enabled: false', 'frame_snapshot_storage_enabled: false', 'clip_export_enabled: false', 'retention_policy_enabled: false']:
            assert required in doc


def test_event_clip_request_disabled_contract_never_stores_video_or_rows():
    server = load_server_module()
    payload = server.product_api_payload('event-clip-request-save')
    contract = payload['save_contract']
    assert payload['resource'] == 'event-clip-request-save'
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['raw_video_storage_enabled'] is False
    assert contract['clip_export_enabled'] is False
    assert contract['required_fields'] == ['event_id', 'camera_id', 'requested_by', 'clip_window_seconds']
    assert contract['disabled_reason'] == 'event_clip_storage_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_event_clip_request_validation_accepts_shape_but_never_writes():
    server = load_server_module()
    missing = server.validate_event_clip_request_save({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['raw_video_storage_enabled'] is False
    assert {err['field'] for err in missing['errors']} >= {'event_id', 'camera_id', 'requested_by', 'clip_window_seconds'}
    valid = server.validate_event_clip_request_save({
        'event_id': 'real-event-id-after-pipeline',
        'camera_id': 'real-camera-id-after-registration',
        'requested_by': 'real-operator-id',
        'clip_window_seconds': '20',
        'request_note': '실제 이벤트 전후 클립 요청 검토 예정',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_event_clip_storage_policy_approved'
    assert valid['creates_product_row'] is False
    assert valid['raw_video_storage_enabled'] is False
    assert valid['clip_export_enabled'] is False


def test_schema_operator_page_and_docs_expose_event_clip_request_without_internal_terms():
    server = load_server_module()
    schema = server.product_schema_payload()
    assert schema['event_clip_request_save_contract']['raw_video_storage_enabled'] is False
    assert schema['event_clip_request_save_contract']['clip_export_enabled'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['이벤트 클립 요청 준비', '이벤트 전후 클립 저장은 아직 사용하지 않습니다.', '승인 전에는 원본 영상이나 클립을 저장하지 않습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/event-clip-request-save', '이벤트 클립 요청 저장 API 비활성 계약', 'raw_video_storage_enabled: false', 'clip_export_enabled: false', '제품 DB 행을 만들지 않는다']:
            assert required in doc

def test_events_review_note_save_contract_is_disabled_until_real_event_ready():
    server = load_server_module()
    payload = server.product_api_payload('events-review-note-save')
    contract = payload['save_contract']
    assert payload['resource'] == 'events-review-note-save'
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['required_fields'] == ['event_id', 'reviewed_by', 'review_note']
    assert contract['allowed_review_status_values'] == ['needs_check', 'confirmed', 'dismissed', 'resolved']
    assert contract['disabled_reason'] == 'real_event_review_note_storage_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_events_review_note_save_validation_never_writes_now():
    server = load_server_module()
    missing = server.validate_events_review_note_save({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'event_id', 'reviewed_by', 'review_note'}
    valid = server.validate_events_review_note_save({
        'event_id': 'real-event-id-after-pipeline',
        'reviewed_by': 'real-operator-id',
        'review_status': 'confirmed',
        'review_note': '실제 이벤트 검토 메모 입력 예정',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_real_event_review_note_storage_ready'
    assert valid['updates_product_row'] is False
    assert valid['creates_product_row'] is False


def test_schema_operator_page_and_docs_expose_events_review_note_without_internal_terms():
    server = load_server_module()
    schema = server.product_schema_payload()
    assert schema['events_review_note_save_contract']['writes_enabled'] is False
    assert schema['events_review_note_save_contract']['updates_product_row'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['이벤트 검토 메모 준비', '검토 대상 이벤트', '검토한 담당자', '이벤트 검토 메모 저장은 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/events-review-note-save', '이벤트 검토 메모 저장 API 비활성 계약', 'writes_enabled: false', 'updates_product_row: false', '조치 기록을 만들지 않는다']:
            assert required in doc


def test_reports_export_request_contract_is_disabled_until_real_report_ready():
    server = load_server_module()
    payload = server.product_api_payload('reports-export-request')
    contract = payload['export_contract']
    assert payload['resource'] == 'reports-export-request'
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['reads_product_row'] is False
    assert contract['export_file_created'] is False
    assert contract['required_fields'] == ['report_id', 'export_format', 'requested_by']
    assert contract['allowed_export_formats'] == ['pdf', 'csv']
    assert contract['disabled_reason'] == 'real_report_export_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_reports_export_request_validation_never_writes_or_creates_file_now():
    server = load_server_module()
    missing = server.validate_reports_export_request({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert missing['reads_product_row'] is False
    assert missing['export_file_created'] is False
    assert {err['field'] for err in missing['errors']} >= {'report_id', 'export_format', 'requested_by'}
    valid = server.validate_reports_export_request({
        'report_id': 'real-report-id-after-generation',
        'export_format': 'pdf',
        'requested_by': 'real-operator-id',
        'export_note': '실제 보고서 내보내기 요청 메모 입력 예정',
    })
    assert valid['valid'] is True
    assert valid['export_status'] == 'blocked_until_real_report_export_ready'
    assert valid['export_file_created'] is False
    assert valid['reads_product_row'] is False


def test_schema_operator_page_and_docs_expose_reports_export_request_without_internal_terms():
    server = load_server_module()
    schema = server.product_schema_payload()
    assert schema['reports_export_request_contract']['writes_enabled'] is False
    assert schema['reports_export_request_contract']['export_file_created'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['보고서 내보내기 준비', '내보낼 보고서', '내보내기 형식', '보고서 파일 생성은 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/reports-export-request', '보고서 내보내기 요청 API 비활성 계약', 'export_file_created: false', 'reads_product_row: false', '제품 DB 행을 조회하거나 파일을 만들지 않는다']:
            assert required in doc


def test_jurisdictions_edit_contract_is_disabled_until_real_jurisdiction_ready():
    server = load_server_module()
    payload = server.product_api_payload('jurisdictions-edit')
    contract = payload['edit_contract']
    assert payload['resource'] == 'jurisdictions-edit'
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['deactivates_product_row'] is False
    assert contract['required_fields'] == ['jurisdiction_id', 'name', 'jurisdiction_type', 'region', 'address_text', 'contact_label', 'phone_ref', 'is_active']
    assert contract['disabled_reason'] == 'real_jurisdiction_edit_storage_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_jurisdictions_edit_validation_never_updates_or_deactivates_now():
    server = load_server_module()
    missing = server.validate_jurisdictions_edit({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert missing['deactivates_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'jurisdiction_id', 'name', 'jurisdiction_type', 'region', 'address_text', 'contact_label', 'phone_ref', 'is_active'}
    valid = server.validate_jurisdictions_edit({
        'jurisdiction_id': 'real-jurisdiction-id-after-registration',
        'name': '실제 관할명 입력 예정',
        'jurisdiction_type': 'road_management',
        'region': '충청',
        'address_text': '충청 지역 실제 주소 입력 예정',
        'contact_label': '상황실',
        'phone_ref': 'runtime-contact-ref',
        'is_active': 'false',
        'priority_order': '1',
    })
    assert valid['valid'] is True
    assert valid['save_status'] == 'blocked_until_real_jurisdiction_edit_storage_ready'
    assert valid['updates_product_row'] is False
    assert valid['deactivates_product_row'] is False


def test_schema_operator_page_and_docs_expose_jurisdictions_edit_without_internal_terms():
    server = load_server_module()
    schema = server.product_schema_payload()
    assert schema['jurisdictions_edit_contract']['writes_enabled'] is False
    assert schema['jurisdictions_edit_contract']['deactivates_product_row'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['관할 수정 준비', '수정 대상 관할', '활성 여부', '관할 수정과 비활성화 저장은 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/jurisdictions-edit', '관할/연락처 수정 API 비활성 계약', 'updates_product_row: false', 'deactivates_product_row: false', '제품 DB 행을 수정하거나 비활성화하지 않는다']:
            assert required in doc


def test_settings_reset_contract_is_disabled_until_real_operator_flow_ready():
    server = load_server_module()
    payload = server.product_api_payload('settings-reset')
    contract = payload['reset_contract']
    assert payload['resource'] == 'settings-reset'
    assert payload['items'] == []
    assert contract['writes_enabled'] is False
    assert contract['creates_product_row'] is False
    assert contract['updates_product_row'] is False
    assert contract['deletes_product_row'] is False
    assert contract['required_fields'] == ['operator_id', 'setting_key', 'scope', 'requested_by']
    assert contract['disabled_reason'] == 'real_operator_settings_reset_not_enabled'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_settings_reset_validation_never_updates_or_deletes_now():
    server = load_server_module()
    missing = server.validate_settings_reset({})
    assert missing['valid'] is False
    assert missing['writes_enabled'] is False
    assert missing['creates_product_row'] is False
    assert missing['updates_product_row'] is False
    assert missing['deletes_product_row'] is False
    assert {err['field'] for err in missing['errors']} >= {'operator_id', 'setting_key', 'scope', 'requested_by'}
    valid = server.validate_settings_reset({
        'operator_id': 'real-operator-id',
        'setting_key': 'map_view',
        'scope': 'personal',
        'requested_by': 'real-supervisor-id',
        'reset_note': '실제 설정 초기화 요청 메모 입력 예정',
    })
    assert valid['valid'] is True
    assert valid['reset_status'] == 'blocked_until_real_operator_settings_reset_ready'
    assert valid['updates_product_row'] is False
    assert valid['deletes_product_row'] is False


def test_schema_operator_page_and_docs_expose_settings_reset_without_internal_terms():
    server = load_server_module()
    schema = server.product_schema_payload()
    assert schema['settings_reset_contract']['writes_enabled'] is False
    assert schema['settings_reset_contract']['deletes_product_row'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['설정 초기화 준비', '초기화 대상 사원', '초기화할 설정', '설정 초기화는 아직 연결하지 않았습니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/settings-reset', '설정 초기화 API 비활성 계약', 'updates_product_row: false', 'deletes_product_row: false', '제품 DB 설정 행을 수정하거나 삭제하지 않는다']:
            assert required in doc


def test_cctv_statistics_empty_contract_returns_zero_counts_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('cctv-statistics')
    contract = payload['statistics_contract']
    assert payload['resource'] == 'cctv-statistics'
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['statistics'] == {
        'active': 0,
        'offline': 0,
        'inactive': 0,
        'pending_review': 0,
    }
    assert contract['allowed_current_behavior'] == 'return_zero_cctv_statistics_only_no_product_db_read_or_write'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_schema_operator_page_and_docs_expose_cctv_statistics_without_internal_terms():
    server = load_server_module()
    schema = server.product_schema_payload()
    assert schema['cctv_statistics_contract']['reads_product_row'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['CCTV 통계 준비', '정상 0', '오프라인 0', '비활성 0', '검토중 0', '실제 CCTV 등록 전에는 통계가 모두 0입니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/cctv-statistics', 'CCTV 통계 API 계약', 'reads_product_row: false', '실제 CCTV 등록 전에는 통계가 모두 0']:
            assert required in doc


def test_event_statistics_empty_contract_returns_zero_counts_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('event-statistics')
    contract = payload['statistics_contract']
    assert payload['resource'] == 'event-statistics'
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['gpu_attempted'] is False
    assert payload['statistics'] == {
        'open': 0,
        'assigned': 0,
        'resolved': 0,
        'dismissed': 0,
        'accident': 0,
        'pothole': 0,
        'animal_dead': 0,
        'animal_appearance': 0,
        'obstacle': 0,
        'other': 0,
    }
    assert contract['allowed_current_behavior'] == 'return_zero_statistics_only_no_product_db_read_or_write_no_gpu'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_schema_operator_page_and_docs_expose_event_statistics_without_internal_terms():
    server = load_server_module()
    schema = server.product_schema_payload()
    assert schema['event_statistics_contract']['reads_product_row'] is False
    assert schema['event_statistics_contract']['gpu_attempted'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['이벤트 통계 준비', '접수 0', '배정 0', '해결 0', '오탐 0', '실제 이벤트 수신 전에는 통계가 모두 0입니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/event-statistics', '이벤트 통계 API 계약', 'reads_product_row: false', 'gpu_attempted: false', '실제 이벤트 수신 전에는 통계가 모두 0']:
            assert required in doc

def test_action_log_statistics_empty_contract_returns_zero_counts_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('action-log-statistics')
    contract = payload['statistics_contract']
    assert payload['resource'] == 'action-log-statistics'
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['statistics'] == {
        'report': 0,
        'alternate_jurisdiction': 0,
        'dismissed': 0,
        'hold': 0,
        'resolved': 0,
    }
    assert contract['allowed_current_behavior'] == 'return_zero_action_statistics_only_no_product_db_read_or_write'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_schema_operator_page_and_docs_expose_action_log_statistics_without_internal_terms():
    server = load_server_module()
    schema = server.product_schema_payload()
    assert schema['action_log_statistics_contract']['reads_product_row'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['조치 통계 준비', '신고 0', '대체관할 0', '오탐 0', '보류 0', '해결 0', '실제 조치 기록 생성 전에는 통계가 모두 0입니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/action-log-statistics', '조치 로그 통계 API 계약', 'reads_product_row: false', '실제 조치 기록 생성 전에는 통계가 모두 0']:
            assert required in doc


def test_report_statistics_empty_contract_returns_zero_counts_without_product_db_read():
    server = load_server_module()
    payload = server.product_api_payload('report-statistics')
    contract = payload['statistics_contract']
    assert payload['resource'] == 'report-statistics'
    assert payload['items'] == []
    assert payload['total_count'] == 0
    assert payload['writes_enabled'] is False
    assert payload['creates_product_row'] is False
    assert payload['updates_product_row'] is False
    assert payload['reads_product_row'] is False
    assert payload['statistics'] == {
        'daily': 0,
        'weekly': 0,
        'monthly': 0,
        'requested': 0,
        'ready': 0,
        'exported': 0,
    }
    assert contract['allowed_current_behavior'] == 'return_zero_report_statistics_only_no_product_db_read_or_write_no_file_create'
    encoded = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ['actual' + '-secret-value', 'pass' + 'word=', 'api' + '_key=', 'private' + '_key=', 'sample', 'fake']:
        assert forbidden not in encoded


def test_schema_operator_page_and_docs_expose_report_statistics_without_internal_terms():
    server = load_server_module()
    schema = server.product_schema_payload()
    assert schema['report_statistics_contract']['reads_product_row'] is False
    assert schema['report_statistics_contract']['export_file_created'] is False
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in ['보고서 통계 준비', '일간 0', '주간 0', '월간 0', '요청 0', '완료 0', '내보내기 0', '실제 보고서 생성 전에는 통계가 모두 0입니다.']:
        assert required in body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body
    schema_doc = (ROOT / '사용자용_docs' / '01_ver0.4_product_db_schema.md').read_text()
    readme = (ROOT / 'product_db' / 'README.md').read_text()
    for doc in [schema_doc, readme]:
        for required in ['/api/product/report-statistics', '보고서 통계 API 계약', 'reads_product_row: false', 'export_file_created: false', '실제 보고서 생성 전에는 통계가 모두 0']:
            assert required in doc


def test_operator_screen_is_operator_first_and_usage_is_separate_md():
    server = load_server_module()
    body = server.operator_product_page({'display_name': '관제 사용자'})
    for required in [
        '관제사가 지도에서 CCTV를 찾고, 등록하고, 영상을 확인하고, 이벤트를 처리하는 화면입니다.',
        '관제사가 할 일',
        'CCTV 등록',
        '카메라 장치 등록',
        '센더 받기 / 연결 방법',
        '연결 상태',
        '복잡한 설정값은 관제 화면에 보이지 않게 합니다.',
        '관제사 CCTV 등록 · 카메라 연결 사용법',
    ]:
        assert required in body
    for forbidden in ['CAMERA_SENDER_NODE_ID', 'WEBRTC_SIGNALING_URL', 'writes_enabled', 'product_db', 'release manifest', 'Worker', 'git', 'test', 'harness', 'processor']:
        assert forbidden not in body
    guide = (ROOT / '사용자용_docs' / '02_관제사_CCTV등록_센더사용법.md').read_text()
    for required in [
        '# 관제사 CCTV 등록 · 카메라 연결 사용법',
        '관제사가 실제 화면에서 따라 할 순서',
        '센더 받기',
        'CCTV 등록 시 입력할 내용',
        '카메라 장치 등록 시 입력할 내용',
        '아직 관제사가 직접 못 하는 부분',
    ]:
        assert required in guide


def test_ops_dashboard_exposes_real_implementation_status_fields():
    server = load_server_module()
    payload = server.ops_status_payload()
    assert 'headline' in payload
    assert 'active_process_count' in payload
    assert 'last_completed' in payload
    for required in ['headline', 'active_process_count', 'last_completed', 'daemon_cycle']:
        assert required in payload


def test_operator_shell_has_no_work_status_nav_link():
    server = load_server_module()
    body = server.operator_dashboard_page({'display_name': '관제 사용자'})
    assert '작업 현황' not in body
    assert 'href="/">' not in body


def test_daemon_prompt_forbids_skeleton_only_and_requests_gpu_camera_immediately():
    prompt = (ROOT / 'scripts' / 'abc_safe_impl_daemon_prompt.md').read_text()
    assert '계약/빈 골격만 반복하지 말고' in prompt
    assert '사용자 화면에서 보이는 실제 동작' in prompt
    assert 'GPU/카메라/비용/외부 공개가 필요하면 즉시 요청' in prompt
    assert '실제 입력/저장/조회/수정/삭제 단위로 구현' in prompt


def test_agents_records_current_user_approval_without_fake_data_or_secret_leak():
    body = (ROOT / 'AGENTS.md').read_text()
    assert 'Current user approval (2026-06-30 KST)' in body
    assert 'Local product DB CRUD' in body
    assert 'Fake/sample product rows, secrets in git, and raw video storage remain forbidden' in body



def test_operator_product_visible_routes_are_split_by_menu():
    server = load_server_module()
    user = {'display_name': '관제 사용자'}
    menu = server.operator_product_menu_page(user)
    assert '<a href="/operator/dashboard">실시간 관제</a>' in menu
    assert '/operator/cctv-management' in menu
    assert '/operator/events' in menu
    assert menu.count('<article') <= 4
    cctv = server.operator_product_section_page(user, 'cctv')
    assert 'CCTV 등록/조회 전용 화면입니다.' in cctv
    assert '실제 CCTV 저장' in cctv
    assert '보고서 통계 준비' not in cctv
    reports = server.operator_product_section_page(user, 'reports')
    assert '보고서 통계 준비' in reports
    assert 'CCTV 등록/조회 전용 화면입니다.' not in reports



def test_operator_map_page_renders_kakao_javascript_map_when_key_present():
    import os
    server = load_server_module()
    old_key = os.environ.get('KAKAO_JAVASCRIPT_KEY')
    try:
        os.environ['KAKAO_JAVASCRIPT_KEY'] = 'unit-test-js-key'
        body = server.operator_product_section_page({'display_name': '관제 사용자'}, 'map')
        assert 'dapi.kakao.com/v2/maps/sdk.js' in body
        assert 'appkey=unit-test-js-key' in body
        assert 'id="operatorMap"' in body
        assert 'new kakao.maps.Map' in body
    finally:
        if old_key is None:
            os.environ.pop('KAKAO_JAVASCRIPT_KEY', None)
        else:
            os.environ['KAKAO_JAVASCRIPT_KEY'] = old_key



def test_camera_sender_download_script_exists_and_avoids_raw_video_storage():
    sender = ROOT / 'tools' / 'camera_sender' / 'abc_camera_sender.py'
    assert sender.exists()
    body = sender.read_text()
    for required in ['argparse', 'cv2.VideoCapture', 'ThreadingHTTPServer', '/video.mjpg', '/status.json', 'raw_video_storage_enabled = False']:
        assert required in body
    for forbidden in ['VideoWriter', '.mp4', '.avi', 'open("frame', "open('frame"]:
        assert forbidden not in body


def test_server_exposes_camera_sender_download_and_operator_map_event_actions():
    server = load_server_module()
    user = {'display_name': '관제 사용자'}
    body = server.operator_product_section_page(user, 'map')
    for required in ['센더 받기', '/downloads/camera-sender.py', '지도에서 이벤트 신고', '/api/operator/events', '지도에서 조치/신고 처리', '/api/operator/action-logs']:
        assert required in body
    sender_body = server.camera_sender_download_body()
    assert 'abc_camera_sender.py' in sender_body
    assert 'raw_video_storage_enabled = False' in sender_body
    for forbidden in ['Worker', 'git', 'test', 'harness', 'sample', 'demo', 'fake', 'processor']:
        assert forbidden not in body



def test_operator_map_has_visible_server_side_fallback_markers_when_sdk_blank():
    import os
    import tempfile
    server = load_server_module()
    old_db_path = server.PRODUCT_DB_PATH
    old_key = os.environ.get('KAKAO_JAVASCRIPT_KEY')
    try:
        with tempfile.TemporaryDirectory() as td:
            server.PRODUCT_DB_PATH = Path(td) / 'product.db'
            os.environ['KAKAO_JAVASCRIPT_KEY'] = 'unit-test-js-key'
            server.operator_save('cctv', {
                'operator_label': '지도 표시 CCTV',
                'address_text': '청주시 검증 주소',
                'location_note': '교차로',
                'lat': '36.642',
                'lng': '127.489',
                'source_ref': 'local-camera-ref',
                'status': 'active',
            })
            body = server.operator_product_section_page({'display_name': '관제 사용자'}, 'map')
            assert '지도 로딩 전 좌표 표시' in body
            assert 'fallbackMarker' in body
            assert '지도 표시 CCTV' in body
            assert '36.642,127.489' in body
    finally:
        server.PRODUCT_DB_PATH = old_db_path
        if old_key is None:
            os.environ.pop('KAKAO_JAVASCRIPT_KEY', None)
        else:
            os.environ['KAKAO_JAVASCRIPT_KEY'] = old_key



def test_operator_dashboard_uses_planned_control_room_wireframe():
    server = load_server_module()
    body = server.operator_dashboard_page({'display_name': '관제 사용자'})
    for required in [
        '실시간 관제',
        '왼쪽 지도',
        '실시간 영상',
        '운영자 조치 로그',
        'control-room-layout',
        'map-pane',
        'action-dock',
        'live-video-large',
        'videoModal',
        'openVideoModal',
        'sidebarToggle',
        'toggleSidebar',
        'sidebar-collapsed',
        'transition:grid-template-columns',
        'modal-dashboard-shell',
        'modal-event-panel',
        '이벤트 처리',
        '관할 신고',
        '오탐 처리',
        '해결 완료',
        '조치 메모',
    ]:
        assert required in body
    for forbidden in [
        'Worker', 'git', 'test', 'harness', 'processor', 'product_db', 'writes_enabled',
        '지도 도구', '선택한 CCTV 상세 패널', '주변 이벤트', 'AI 추천',
        '현재 영상 미연결', '미연결', '분석 프레임 수신 대기', '분석 중', '객체 분석 오버레이',
        'liveOverlayStatus', 'liveOverlayEmpty',
    ]:
        assert forbidden not in body


def test_operator_menu_is_simplified_to_planned_routes():
    server = load_server_module()
    body = server.operator_product_menu_page({'display_name': '관제 사용자'})
    for required in [
        '/operator/dashboard',
        '/operator/cctv-management',
        '/operator/events',
        '/operator/actions',
        '/operator/jurisdictions',
        '/operator/reports',
        '/operator/settings',
        '실시간 관제',
        '지도 · 영상 · 이벤트를 한 화면에서 처리',
    ]:
        assert required in body
    assert body.count('<article') <= 4
    for removed in ['한 창에 모든 기능을 펼치지 않습니다.', '서버 노드', '완료 기록']:
        assert removed not in body


def test_camera_to_gpu_to_cpu_pipeline_contract_exists_without_gpu_side_effects():
    server = load_server_module()
    payload = server.video_pipeline_readiness_payload()
    assert payload['resource'] == 'camera-gpu-cpu-video-pipeline'
    assert payload['flow'] == ['camera_notebook_sender_webrtc', 'gpu_webrtc_overlay_processor', 'cpu_dashboard_webrtc_overlay_view']
    assert payload['gpu_server_started'] is False
    assert payload['camera_attempted'] is False
    assert payload['raw_video_storage_enabled'] is False
    assert payload['requires_before_gpu_open'] == ['CPU_PIPELINE_INGEST_TOKEN', 'WEBRTC_SIGNALING_URL', 'CAMERA_SENDER_WEBRTC_ROOM_ID', 'GPU_WEBRTC_INGEST_URL']


def test_cpu_dashboard_accepts_valid_overlay_packet_in_memory_only():
    server = load_server_module()
    packet = {
        'camera_id': '1',
        'frame_id': 'frame-001',
        'source_node_id': 'notebook-a',
        'gpu_node_id': 'gpu-a',
        'overlay_jpeg_base64': 'abc123',
        'analysis': {'detections': []},
        'metrics': {'width': 1920, 'height': 1080, 'fps': 30.0, 'latency_ms': 80, 'duplicate_frames': 0},
    }
    result = server.accept_overlay_packet(packet, expected_token='unit-token', provided_token='unit-token')
    assert result['accepted'] is True
    assert result['writes_product_db'] is False


def test_cpu_dashboard_accepts_downscaled_gpu_overlay_display_packet():
    server = load_server_module()
    packet = {
        'camera_id': '1',
        'frame_id': 'frame-002',
        'source_node_id': 'notebook-a',
        'gpu_node_id': 'aws-g5-a10g-1',
        'overlay_jpeg_base64': 'abc123',
        'analysis': {'detections': []},
        'metrics': {'width': 960, 'height': 540, 'fps': 15.0, 'source_width': 1920, 'source_height': 1080},
    }
    result = server.accept_overlay_packet(packet, expected_token='unit-token', provided_token='unit-token')
    assert result['accepted'] is True
    assert result['latest']['gpu_node_id'] == 'aws-g5-a10g-1'


def test_cpu_dashboard_rejects_overlay_without_metrics_object():
    server = load_server_module()
    packet = {
        'camera_id': '1',
        'frame_id': 'frame-missing-metrics',
        'source_node_id': 'notebook-a',
        'gpu_node_id': 'aws-g5-a10g-1',
        'overlay_jpeg_base64': 'abc123',
        'analysis': {'detections': []},
        'metrics': 'not-object',
    }
    result = server.accept_overlay_packet(packet, expected_token='unit-token', provided_token='unit-token')
    assert result['accepted'] is False
    assert any(error['field'] == 'metrics' for error in result['errors'])


def test_gpu_overlay_worker_forwards_analyzed_overlay_without_raw_storage():
    spec = importlib.util.spec_from_file_location('abc_gpu_overlay_worker', ROOT / 'tools/gpu_overlay_worker/abc_gpu_overlay_worker.py')
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    forwarded = []
    frame_packet = {
        'camera_id': 'real-operator-camera-1',
        'frame_id': 'frame-0001',
        'source_node_id': 'notebook-a',
        'jpeg_base64': 'ZmFrZS1qcGVn',
        'metrics': {'width': 1920, 'height': 1080, 'fps': 30.0},
    }
    result = module.process_camera_frame(frame_packet, 'gpu-a', lambda packet: forwarded.append(packet) or {'ok': True})
    assert result['processed'] is True
    assert result['raw_video_storage_enabled'] is False
    assert forwarded[0]['gpu_node_id'] == 'gpu-a'
    assert forwarded[0]['overlay_jpeg_base64']
    assert forwarded[0]['analysis']['model_status'] == 'not_loaded_until_gpu_open'


def test_camera_sender_exposes_gpu_push_options_without_starting_gpu():
    sender = (ROOT / 'tools/camera_sender/abc_camera_sender.py').read_text()
    for required in ['--gpu-ingest-url', '--node-id', '--camera-id', '--push-fps', '--list-cameras', '--camera-label', '--camera-backend', '--camera-fps', '--preview-fps', '--jpeg-quality', '--telemetry-url', 'api/camera-sender/telemetry', '--capture-engine', '--ffmpeg-device', 'ffmpeg_capture_loop', 'CAP_DSHOW', 'CAP_PROP_FOURCC', 'raw_video_storage_enabled = False']:
        assert required in sender
    assert 'GPU push disabled: --gpu-ingest-url not set' in sender


def test_camera_sender_gpu_push_uses_latest_frame_worker_not_capture_loop_network():
    sender = (ROOT / 'tools/camera_sender/abc_camera_sender.py').read_text()
    assert 'class LatestGpuPushWorker' in sender
    # 한정 큐 = 워커 수: 가득 차면 가장 오래된 프레임을 버려 캡처를 막지 않는다 (keep-alive 병렬화 이후)
    assert 'queue.Queue(maxsize=self.workers)' in sender
    assert 'self.workers = max(1, int(workers or 1))' in sender
    assert 'gpu_push_dropped_frames' in sender
    capture_body = sender.split('def capture_loop(', 1)[1].split('\ndef _read_ffmpeg_stderr', 1)[0]
    assert '_post_frame_to_gpu(' not in capture_body
    assert 'gpu_worker.submit(payload)' in capture_body


def test_final_video_pipeline_uses_webrtc_as_primary_transport():
    server = load_server_module()
    payload = server.video_pipeline_readiness_payload()
    assert payload['transport_primary'] == 'webrtc'
    assert payload['debug_fallback'] == 'mjpeg'
    assert payload['debug_fallback_enabled_by_default'] is False
    assert payload['flow'] == [
        'camera_notebook_sender_webrtc',
        'gpu_webrtc_overlay_processor',
        'cpu_dashboard_webrtc_overlay_view',
    ]
    assert payload['camera_to_gpu_endpoint'] == '/api/webrtc/camera-offer'
    assert payload['gpu_to_cpu_endpoint'] == '/api/pipeline/webrtc-overlay-session'


def test_camera_sender_defaults_to_webrtc_final_transport_and_keeps_mjpeg_debug_only():
    sender = (ROOT / 'tools/camera_sender/abc_camera_sender.py').read_text()
    assert '--transport' in sender
    assert "choices=['webrtc', 'mjpeg']" in sender
    assert 'default="webrtc"' in sender
    assert '--webrtc-signaling-url' in sender
    assert '--debug-mjpeg-fallback' in sender
    assert 'MJPEG debug fallback disabled unless --debug-mjpeg-fallback is set' in sender


def test_gpu_worker_exposes_webrtc_offer_contract_without_raw_storage():
    spec = importlib.util.spec_from_file_location('abc_gpu_overlay_worker', ROOT / 'tools/gpu_overlay_worker/abc_gpu_overlay_worker.py')
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    session = module.build_webrtc_overlay_session({
        'camera_id': 'real-operator-camera-1',
        'room_id': 'room-1',
        'sdp': 'v=0\n',
        'source_node_id': 'notebook-a',
    }, gpu_node_id='gpu-a')
    assert session['transport'] == 'webrtc'
    assert session['camera_to_gpu_endpoint'] == '/api/webrtc/camera-offer'
    assert session['dashboard_transport'] == 'webrtc'
    assert session['raw_video_storage_enabled'] is False
    assert session['analysis']['model_status'] == 'not_loaded_until_gpu_open'


def test_cpu_dashboard_accepts_webrtc_overlay_session_in_memory_only():
    server = load_server_module()
    session = {
        'camera_id': 'real-operator-camera-1',
        'room_id': 'room-1',
        'gpu_node_id': 'gpu-a',
        'dashboard_view_url': 'webrtc://room-1/overlay',
        'analysis': {'model_status': 'not_loaded_until_gpu_open'},
        'metrics': {'width': 1920, 'height': 1080, 'target_fps': 30},
    }
    result = server.accept_webrtc_overlay_session(session, expected_token='unit-token', provided_token='unit-token')
    assert result['accepted'] is True
    assert result['transport'] == 'webrtc'
    assert result['writes_product_db'] is False
    assert result['raw_video_storage_enabled'] is False
    latest = server.latest_webrtc_overlay_session_payload()
    assert latest['has_session'] is True
    assert latest['latest']['dashboard_view_url'] == 'webrtc://room-1/overlay'


def test_cpu_dashboard_accepts_gpu_webrtc_session_without_dashboard_url():
    server = load_server_module()
    session = {
        'camera_id': '1',
        'room_id': '1',
        'source_node_id': 'camera-notebook',
        'gpu_node_id': 'aws-g5-a10g-1',
        'analysis': {'model_status': 'active'},
        'metrics': {'width': 1920, 'height': 1080, 'target_fps': 30},
    }
    result = server.accept_webrtc_overlay_session(session, expected_token='unit-token', provided_token='unit-token')
    assert result['accepted'] is True
    assert result['latest']['gpu_node_id'] == 'aws-g5-a10g-1'


def test_cpu_dashboard_accepts_webrtc_session_from_approved_gpu_ip_token_bypass(monkeypatch):
    server = load_server_module()
    monkeypatch.setenv('CPU_PIPELINE_INGEST_TOKEN', 'current-token')
    session = {'camera_id': '1', 'room_id': '1', 'gpu_node_id': 'aws-g5-a10g-1'}
    result = server.accept_webrtc_overlay_session(session, expected_token='__trusted_gpu_source__', provided_token='stale-token')
    assert result['accepted'] is True


def test_cpu_dashboard_accepts_overlay_packet_from_approved_gpu_token_bypass(monkeypatch):
    server = load_server_module()
    monkeypatch.setenv('CPU_PIPELINE_INGEST_TOKEN', 'current-token')
    packet = {
        'camera_id': '1', 'frame_id': 'frame-gpu', 'source_node_id': 'camera-notebook',
        'gpu_node_id': 'aws-g5-a10g-1', 'overlay_jpeg_base64': 'abc123',
        'analysis': {'detections': []}, 'metrics': {'width': 960, 'height': 540, 'fps': 15},
    }
    result = server.accept_overlay_packet(packet, expected_token='__trusted_gpu_source__', provided_token='stale-token')
    assert result['accepted'] is True
    assert server.latest_overlay_payload()['has_overlay_frame'] is True


def test_cpu_dashboard_normalizes_minimal_webrtc_session_from_approved_gpu(monkeypatch):
    server = load_server_module()
    monkeypatch.setenv('CPU_PIPELINE_INGEST_TOKEN', 'current-token')
    result = server.accept_webrtc_overlay_session({'node_id': 'aws-g5-a10g-1'}, expected_token='__trusted_gpu_source__', provided_token='')
    assert result['accepted'] is True
    assert result['latest']['gpu_node_id'] == 'aws-g5-a10g-1'


def test_operator_cctv_registration_uses_placeholders_and_dropdowns_for_storage_safe_fields():
    server = load_server_module()
    body = server.operator_cctv_management_page({'display_name': '관제 사용자'})
    for required in [
        'placeholder="예: 충북대 정문 CCTV"',
        'placeholder="예: 충북 청주시 서원구 충대로 1"',
        'placeholder="예: 정문 앞 교차로 북측 폴대"',
        '카메라 연결 번호',
        '자동 발급',
        '주소 확인으로 Kakao 좌표를 자동 저장합니다',
        '위도·경도는 운영자가 직접 입력하지 않습니다',
        '상태</b>는 직접 고르지 않습니다',
        '연결 대기',
    ]:
        assert required in body
    assert '<select name="status" required>' not in body
    assert body.count('<h2>새 CCTV 등록</h2>') == 1
    assert 'Kakao 주소 확인 후 CCTV 저장' not in body
    assert '<label>위도' not in body
    assert '<label>경도' not in body
    assert 'placeholder="예: 36.6285"' not in body
    assert 'placeholder="예: 127.4574"' not in body
    assert 'name="status" value="active"' not in body


def test_operator_camera_node_registration_uses_transport_dropdown_not_free_text():
    server = load_server_module()
    body = server.operator_records_table_page({'display_name': '관제 사용자'}, 'camera-nodes', 'cctv', '카메라 등록')
    assert '<select name="transport" required>' in body
    assert '<option value="webrtc">WebRTC</option>' in body
    assert '<option value="mjpeg">MJPEG fallback</option>' in body
    assert 'name="transport" required></label>' not in body


def test_operator_save_rejects_invalid_dropdown_values_before_db_write():
    server = load_server_module()
    result = server.operator_save('cctv', {
        'operator_label': '정문 CCTV',
        'address_text': '충청 지역 실제 주소',
        'location_note': '정문 앞',
        'lat': '36.6285',
        'lng': '127.4574',
        'source_ref': 'webrtc://cctv-cbnu-main/live',
        'status': 'free-text-bad-status',
    })
    assert result['valid'] is False
    assert any(err['field'] == 'status' for err in result['errors'])
    assert result['db_storage_policy']['status_indexed_column'] is True
    assert result['db_storage_policy']['lat_lng_real_columns'] is True


def test_operator_visible_text_inputs_have_placeholders_on_main_forms():
    import re
    server = load_server_module()
    pages = [
        server.operator_cctv_management_page({'display_name': '관제 사용자'}),
        server.operator_map_page({'display_name': '관제 사용자'}),
        server.operator_records_table_page({'display_name': '관제 사용자'}, 'events', 'events', '이벤트 조회'),
        server.operator_records_table_page({'display_name': '관제 사용자'}, 'action-logs', 'action-logs', '조치 기록'),
    ]
    for body in pages:
        inputs = re.findall(r'<input[^>]*>', body)
        visible_inputs = [x for x in inputs if 'type="hidden"' not in x]
        assert visible_inputs
        assert all('placeholder=' in x or 'type="password"' in x for x in visible_inputs), visible_inputs


def test_camera_sender_lists_and_labels_selectable_cameras_without_starting_sender():
    spec = importlib.util.spec_from_file_location('abc_camera_sender', ROOT / 'tools/camera_sender/abc_camera_sender.py')
    sender = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(sender)
    body = (ROOT / 'tools/camera_sender/abc_camera_sender.py').read_text()
    for required in ['discover_camera_devices', '--list-cameras', '--camera-label', '--camera-backend', 'selected_camera_index', 'selected_camera_label']:
        assert required in body
    assert sender.raw_video_storage_enabled is False


def test_operator_cctv_registration_explains_webcam_or_attached_camera_selection():
    server = load_server_module()
    body = server.operator_product_section_page({'display_name': '관제 사용자'}, 'cctv')
    for required in ['선택한 카메라 번호', '선택한 카메라 이름', '노트북 내장 카메라', 'USB 웹캠', '원하는 화면이 보이는 번호']:
        assert required in body


def test_sender_user_guide_covers_download_list_select_run_flow():
    body = (ROOT / '사용자용_docs' / '02_관제사_CCTV등록_센더사용법.md').read_text()
    for required in ['센더 받기', 'python abc_camera_sender.py --list-cameras', '--camera 선택한_카메라번호', '--camera-label "선택한 카메라 이름"', '웹캠', '장착 카메라']:
        assert required in body


def test_operator_cctv_registration_uses_auto_numeric_connection_and_auto_status():
    import os
    import tempfile
    server = load_server_module()
    old_db_path = server.PRODUCT_DB_PATH
    old_key = os.environ.get('KAKAO_REST_API_KEY')
    old_urlopen = server.urllib.request.urlopen

    class FakeResponse:
        def __enter__(self): return self
        def __exit__(self, exc_type, exc, tb): return False
        def read(self):
            return json.dumps({'documents': [{'address_name': '세종특별자치시 조치원읍 세종로 2511', 'x': '127.291', 'y': '36.610'}]}).encode()

    def fake_urlopen(req, timeout=5):
        return FakeResponse()

    with tempfile.TemporaryDirectory() as td:
        try:
            server.PRODUCT_DB_PATH = Path(td) / 'product.db'
            os.environ['KAKAO_REST_API_KEY'] = 'unit-test-kakao-key'
            server.urllib.request.urlopen = fake_urlopen
            payload = server.operator_geocode_to_cctv({
                'operator_label': '고려대 세종캠퍼스 CCTV',
                'address_text': '세종특별자치시 조치원읍 세종로 2511',
                'location_note': '학술정보원 앞',
                'camera_index': '1',
                'camera_label': 'USB 웹캠',
            })
            assert payload['valid'] is True
            assert payload['item']['source_ref'] == '1'
            assert payload['item']['status'] == 'pending_connection'
            assert server.status_label(payload['item']['status']) == '연결 대기'
        finally:
            server.PRODUCT_DB_PATH = old_db_path
            server.urllib.request.urlopen = old_urlopen
            if old_key is None:
                os.environ.pop('KAKAO_REST_API_KEY', None)
            else:
                os.environ['KAKAO_REST_API_KEY'] = old_key


def test_operator_cctv_form_hides_manual_status_and_connection_value_fields():
    import tempfile
    server = load_server_module()
    old_db_path = server.PRODUCT_DB_PATH
    try:
        with tempfile.TemporaryDirectory() as td:
            server.PRODUCT_DB_PATH = Path(td) / 'product.db'
            body = server.operator_product_section_page({'display_name': '관제 사용자'}, 'cctv')
    finally:
        server.PRODUCT_DB_PATH = old_db_path
    for required in ['카메라 연결 번호', '자동 발급', '상태</b>는 직접 고르지 않습니다', '연결 대기']:
        assert required in body
    assert 'name="source_ref"' not in body
    assert 'name="status"' not in body


def test_camera_sender_telemetry_accepts_status_without_raw_video_storage(tmp_path, monkeypatch):
    server = load_server_module()
    telemetry_path = tmp_path / 'camera_sender_telemetry.json'
    monkeypatch.setattr(server, 'CAMERA_SENDER_TELEMETRY_PATH', telemetry_path)
    result = server.accept_camera_sender_telemetry({
        'ok': True,
        'message': 'streaming',
        'selected_camera_index': 1,
        'selected_camera_label': 'C920',
        'fps': 24.5,
        'frames': 120,
        'width': 1280,
        'height': 720,
        'node_id': 'laptop-1',
        'camera_id': '1',
    })
    assert result['accepted'] is True
    payload = server.load_camera_sender_telemetry()
    assert payload['received'] is True
    assert payload['latest']['selected_camera_label'] == 'C920'
    assert payload['latest']['fps'] == 24.5
    assert payload['raw_video_storage_enabled'] is False
    assert payload['stores_frame_bytes'] is False
    assert 'jpeg_base64' not in json.dumps(payload, ensure_ascii=False)


def test_camera_sender_includes_ffmpeg_engine_for_c920_mjpg_1080p30():
    sender = ROOT / 'tools' / 'camera_sender' / 'abc_camera_sender.py'
    body = sender.read_text()
    for required in ['--capture-engine', 'ffmpeg_capture_loop', '-vcodec', 'mjpeg', '-video_size', '-framerate', '-c:v', 'copy', 'MJPG(ffmpeg)']:
        assert required in body
    assert '-input_format' not in body
    assert 'raw_video_storage_enabled = False' in body


def test_operator_cctv_save_syncs_metadata_to_product_db_when_configured():
    server = load_server_module()
    body = (ROOT / 'apps' / 'ops_dashboard' / 'server.py').read_text()
    for required in ['sync_cctv_to_product_db', 'SUPABASE_URL', 'SUPABASE_SERVICE_ROLE_KEY', 'cctv_cameras', 'cctv_stream_endpoints', "'geom':'POINT({} {})'", 'raw_video_storage_enabled']:
        assert required in body
    sync_body = body[body.index('def sync_cctv_to_product_db'):body.index('def operator_save')]
    assert 'frame_bytes' not in sync_body
    assert 'raw_video' not in sync_body.lower().replace('raw_video_storage_enabled', '')
    assert server.normalize_cctv_status_for_product_db('pending_connection') == 'pending_review'
    assert server.normalize_cctv_status_for_product_db('active') == 'active'


def test_operator_cctv_sync_uses_supabase_rest_without_exposing_secret(monkeypatch):
    import io
    server = load_server_module()
    calls = []

    class FakeResponse:
        status = 201
        def __init__(self, body):
            self.body = body
        def __enter__(self):
            return self
        def __exit__(self, exc_type, exc, tb):
            return False
        def read(self):
            return self.body

    def fake_urlopen(request, timeout=0):
        calls.append(request)
        if request.get_method() == 'GET':
            return FakeResponse(b'[]')
        if request.full_url.endswith('/cctv_cameras'):
            return FakeResponse(b'[{"id":"unit-supabase-cctv-id","source_ref":"unit-camera-1"}]')
        return FakeResponse(b'[{"id":"unit-endpoint-id"}]')

    monkeypatch.setenv('ALLOW_PRODUCT_DB_SYNC_DURING_TESTS', '1')
    monkeypatch.setenv('SUPABASE_REST_URL', 'https://unit-project.supabase.co/rest/v1')
    monkeypatch.setenv('SUPABASE_URL', 'https://unit-project.supabase.co')
    monkeypatch.setenv('SUPABASE_SERVICE_ROLE_KEY', 'unit-service-role-secret')
    monkeypatch.delenv('PRODUCT_DB_DSN', raising=False)
    monkeypatch.setattr(server.urllib.request, 'urlopen', fake_urlopen)

    result = server.sync_cctv_to_product_db({
        'operator_label': '실제 등록 CCTV',
        'address_text': '세종 실제 주소',
        'location_note': '정문 앞',
        'lat': '36.6116',
        'lng': '127.2910',
        'source_ref': 'unit-camera-1',
        'status': 'pending_connection',
        'camera_index': '1',
        'camera_label': 'C920 USB 카메라',
    })

    assert result['synced'] is True
    assert result['camera_id'] == 'unit-supabase-cctv-id'
    assert result['raw_video_storage_enabled'] is False
    assert calls
    assert calls[0].full_url == 'https://unit-project.supabase.co/rest/v1/cctv_cameras?source_ref=eq.unit-camera-1&select=id,source_ref'
    assert calls[1].full_url == 'https://unit-project.supabase.co/rest/v1/cctv_cameras'
    assert calls[1].headers['Authorization'] == 'Bearer unit-service-role-secret'
    body = calls[1].data.decode('utf-8')
    assert '실제 등록 CCTV' in body
    assert 'unit-service-role-secret' not in json.dumps(result, ensure_ascii=False)


def test_operator_cctv_page_includes_supabase_browser_realtime(monkeypatch):
    server = load_server_module()
    monkeypatch.setenv('NEXT_PUBLIC_SUPABASE_URL', 'https://example.supabase.co')
    monkeypatch.setenv('NEXT_PUBLIC_SUPABASE_ANON_KEY', 'public-anon-key')
    body = server.operator_cctv_management_page({'display_name': '관제 사용자'})
    assert 'Supabase 브라우저 실시간' in body
    assert '@supabase/supabase-js@2' in body
    assert 'postgres_changes' in body
    assert 'cctv_cameras' in body
    assert 'cctv_stream_endpoints' in body
    assert 'SERVICE_ROLE' not in body
    assert 'SUPABASE_SECRET_KEY' not in body


def test_operator_dashboard_applies_map_focus_mode_and_target_frame_work():
    server = load_server_module()
    body = server.operator_dashboard_page({'display_name': '관제 사용자'})
    for required in [
        '지도 중심 집중 모드',
        'focus-map-layout',
        'CCTV',
        '이벤트',
        '실시간 영상',
        'live-video-large',
        'videoModal',
        'openVideoModal',
        '실시간 이벤트 목록',
    ]:
        assert required in body
    for removed in ['지도 도구', '레이어', '교통', '지형', '선택한 CCTV 상세 패널', '목표 프레임', '분석 프레임 수신 대기', '현재 영상 미연결', '객체 분석 오버레이']:
        assert removed not in body
    assert body.index('operatorMap') < body.index('실시간 영상') < body.index('실시간 이벤트 목록')


def test_latest_overlay_payload_exposes_target_frame_policy_without_raw_storage():
    server = load_server_module()
    payload = server.latest_overlay_payload()
    policy = payload['target_frame_policy']
    assert policy['live_video_target_fps'] == 25
    assert policy['analysis_overlay_target_fps'] == 15
    assert policy['camera_capture_target_fps'] == 30
    assert policy['raw_video_storage_enabled'] is False
    assert payload['raw_video_storage_enabled'] is False
