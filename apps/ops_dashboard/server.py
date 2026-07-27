#!/usr/bin/env python3
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import argparse, base64, collections, datetime, hashlib, html, http.client, json, os, queue, secrets, sqlite3, subprocess, threading, time, uuid, urllib.request, urllib.parse, urllib.error
ROOT=Path(__file__).resolve().parents[2]
DB_PATH=ROOT/os.getenv('OPS_DASHBOARD_DB_PATH','data/auth.db')
PRODUCT_DB_PATH=ROOT/os.getenv('OPS_DASHBOARD_PRODUCT_DB_PATH','data/product.db')
STATE_PATH=ROOT/os.getenv('OPS_DASHBOARD_STATE_PATH','harness/state.json')
STATE_TEMPLATE=ROOT/'harness/state.template.json'
RUNTIME_PATH=ROOT/os.getenv('OPS_DASHBOARD_RUNTIME_NODES_PATH','harness/runtime_nodes.json')
RUNTIME_TEMPLATE=ROOT/'harness/runtime_nodes.template.json'
SESSIONS={}
LATEST_OVERLAY_PACKET=None
LATEST_WEBRTC_OVERLAY_SESSION=None
LATEST_LIVE_FRAME_PACKET=None
OVERLAY_BOXES_BY_CAMERA={}
OVERLAY_FRAME_BY_CAMERA={}   # 카메라별 최신 번인 오버레이 프레임(bytes) — 휘발, 재송출용
OVERLAY_PLAYOUT={}   # HLS 버스트 평활용 카메라별 재생버퍼(jitter buffer): cam -> {'frames':deque,'counter':int}
OVERLAY_SOURCE={}    # cam -> source_node_id ('gpu-hls-pull'이면 재생버퍼로 서빙)
# 영상은 GPU 팟이 직접 서빙: 설정 시 분석 카메라 셀이 이 베이스의 /stream/overlay.mjpg 를 재생(빈값이면 로컬 재송출)
GPU_STREAM_BASE_URL=(os.getenv('GPU_STREAM_BASE_URL','') or '').rstrip('/')
GPU_STREAM_PROXY_BASE_URL=(os.getenv('GPU_STREAM_PROXY_BASE_URL','') or os.getenv('GPU_PROXY_BASE_URL','') or 'http://127.0.0.1:8775').rstrip('/')
_GPU_STREAM_RUNTIME=['']   # 팟이 런타임에 등록(cloudflared URL 등) — env보다 우선
def current_gpu_stream_base():
    env_base=(os.getenv('GPU_STREAM_BASE_URL','') or '').rstrip('/')
    return (_GPU_STREAM_RUNTIME[0] or env_base or GPU_STREAM_BASE_URL).rstrip('/')
def current_gpu_stream_proxy_base():
    return (os.getenv('GPU_STREAM_PROXY_BASE_URL','') or GPU_STREAM_PROXY_BASE_URL).rstrip('/')
# 30fps 수신 핫패스 경량화: 이벤트 판정·디스크쓰기는 스로틀(위험은 수초 지속 → 매 프레임 불필요)
_LAST_EVENT_CHECK_BY_CAMERA={}
_EVENT_CHECK_MIN_INTERVAL=float(os.getenv('EVENT_CHECK_MIN_INTERVAL','0.7'))
_LAST_OVERLAY_DISK_WRITE=[0.0]
_OVERLAY_DISK_WRITE_INTERVAL=float(os.getenv('OVERLAY_DISK_WRITE_INTERVAL','1.0'))
LIVE_FRAME_LOCK=threading.Lock()
CAMERA_SENDER_TELEMETRY_PATH=ROOT/os.getenv('OPS_DASHBOARD_CAMERA_SENDER_TELEMETRY_PATH','harness/camera_sender_telemetry.json')
LATEST_OVERLAY_PACKET_PATH=ROOT/os.getenv('OPS_DASHBOARD_LATEST_OVERLAY_PACKET_PATH','harness/latest_overlay_packet.json')
NODE_AGENT_COMMANDS_PATH=ROOT/os.getenv('OPS_DASHBOARD_NODE_AGENT_COMMANDS_PATH','harness/node_agent_commands.json')
NODE_AGENT_HEARTBEAT_PATH=ROOT/os.getenv('OPS_DASHBOARD_NODE_AGENT_HEARTBEAT_PATH','harness/node_agent_heartbeat.json')
WEBRTC_SIGNALING_PATH=ROOT/os.getenv('OPS_DASHBOARD_WEBRTC_SIGNALING_PATH','harness/webrtc_signaling_messages.json')
NODE_AGENT_ALLOWED_COMMANDS={'start_sender','stop_sender','restart_sender','status_check','set_gpu_ingest_url','check_sender_update','download_sender_update','apply_sender_update','rollback_sender'}
AUTO_LOGIN_FALSE_VALUES={'0','false','no','off','disabled'}
PICO_ALERT_QUEUE=queue.Queue(maxsize=100)
PICO_ALERT_STATE={'worker_started':False,'sent':0,'dropped':0,'last_error':'','last_payload':None,'last_sent_at_kst':'','last_kind':''}
PICO_ALERT_DEDUP={}
PICO_WIFI_ALERTS=collections.deque(maxlen=500)
PICO_WIFI_STATE={'queued':0,'delivered':0,'dropped':0,'last_error':'','last_payload':None,'last_queued_at_kst':'','last_delivered_at_kst':'','last_poll_at_kst':'','last_node_id':''}
PHONE_CAMERA_STATE={'sent':0,'failed':0,'last_frame_id':'','last_camera_id':'phone-trash-camera','last_status':'idle','last_error':'','last_forward_base':'','last_result':None,'last_sent_at_kst':'','last_width':0,'last_height':0}

def load_local_env_for_server():
    env_path=ROOT/'.env.local'
    if not env_path.exists():
        return
    for raw in env_path.read_text().splitlines():
        line=raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key,value=line.split('=',1)
        key=key.strip(); value=value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key]=value

KST=datetime.timezone(datetime.timedelta(hours=9))
# 지도 초기 중심 (등록 카메라가 없을 때의 fallback) — 세종시 대략 중심. env로 조절 가능.
SEJONG_MAP_CENTER_LAT=float(os.getenv('MAP_CENTER_LAT','36.59'))
SEJONG_MAP_CENTER_LNG=float(os.getenv('MAP_CENTER_LNG','127.26'))
def kst_now(): return datetime.datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S KST')
def kst_age_seconds(value):
    try:
        text=str(value or '').replace(' KST','')
        dt=datetime.datetime.strptime(text,'%Y-%m-%d %H:%M:%S').replace(tzinfo=KST)
        return max(0.0,(datetime.datetime.now(KST)-dt).total_seconds())
    except Exception:
        return None
def load_json(path,fallback):
    try: return json.loads((path if path.exists() else fallback).read_text())
    except Exception as e: return {'error':str(e),'updated_at_kst':kst_now()}
def verify_user(employee_id,password):
    if not DB_PATH.exists(): return None
    conn=sqlite3.connect(DB_PATH); conn.row_factory=sqlite3.Row
    row=conn.execute('SELECT * FROM employee_accounts WHERE employee_id=? AND is_active=1',(employee_id,)).fetchone()
    conn.close()
    if not row: return None
    columns=set(row.keys())
    if 'hash_algorithm' in columns and row['hash_algorithm']=='pbkdf2_sha256':
        digest=hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(row['salt']), int(row['hash_iterations'])).hex()
    else:
        digest=hashlib.sha256((row['salt']+password).encode()).hexdigest()
    return dict(row) if secrets.compare_digest(digest,row['password_hash']) else None

def active_user_by_employee_id(employee_id):
    employee_id=str(employee_id or '').strip()
    if not employee_id or not DB_PATH.exists():
        return None
    try:
        conn=sqlite3.connect(DB_PATH); conn.row_factory=sqlite3.Row
        row=conn.execute('SELECT * FROM employee_accounts WHERE employee_id=? AND is_active=1',(employee_id,)).fetchone()
        conn.close()
        if not row:
            return None
        return {
            'employee_id':row['employee_id'],
            'role':row['role'],
            'display_name':row['display_name'],
        }
    except Exception:
        return None

def is_loopback_address(address):
    text=str(address or '').strip().lower()
    return text in {'localhost','::1'} or text.startswith('127.')

def auto_login_user_for_request(remote_address=''):
    mode=str(os.getenv('OPS_DASHBOARD_AUTO_LOGIN','local') or '').strip().lower()
    if mode in AUTO_LOGIN_FALSE_VALUES:
        return None
    if mode in {'local','localhost','loopback','1','true','yes','on'} and not is_loopback_address(remote_address):
        return None
    employee_id=(os.getenv('OPS_DASHBOARD_AUTO_LOGIN_EMPLOYEE_ID') or 'operator01').strip()
    user=active_user_by_employee_id(employee_id)
    if user:
        user=dict(user)
        user.setdefault('login_at_kst', kst_now())
        user['auto_login']=True
        return user
    role=(os.getenv('OPS_DASHBOARD_AUTO_LOGIN_ROLE') or 'supervisor').strip()
    if role not in AUTH_POLICY_CONTRACT['roles']:
        role='supervisor'
    return {
        'employee_id':employee_id or 'local-auto',
        'role':role,
        'display_name':os.getenv('OPS_DASHBOARD_AUTO_LOGIN_DISPLAY_NAME','Local Auto Operator'),
        'login_at_kst':kst_now(),
        'auto_login':True,
    }

def _env_bool(name, default=False):
    raw=os.getenv(name)
    if raw is None:
        return default
    return str(raw).strip().lower() not in AUTO_LOGIN_FALSE_VALUES

def _env_csv(name, default):
    raw=os.getenv(name)
    text=raw if raw is not None else default
    return [x.strip().lower() for x in str(text or '').split(',') if x.strip()]

def _env_int(name, default, lo=None, hi=None):
    try:
        value=int(str(os.getenv(name, default)).strip())
    except Exception:
        value=int(default)
    if lo is not None:
        value=max(lo,value)
    if hi is not None:
        value=min(hi,value)
    return value

def pico_alert_config():
    port=str(os.getenv('PICO_SERIAL_PORT','') or '').strip()
    enabled_raw=str(os.getenv('PICO_ALERT_ENABLED','auto') or 'auto').strip().lower()
    enabled=(bool(port) if enabled_raw=='auto' else enabled_raw not in AUTO_LOGIN_FALSE_VALUES)
    return {
        'enabled':enabled and bool(port),
        'configured_enabled':enabled,
        'port':port,
        'baud':_env_int('PICO_SERIAL_BAUD',115200,1200,1000000),
        'dedup_seconds':_env_int('PICO_ALERT_DEDUP_SECONDS',10,0,3600),
        'lcd_only':_env_bool('PICO_ALERT_LCD_ONLY', False),
        'buzzer_ms':_env_int('PICO_ALERT_BUZZER_MS',2500,0,30000),
        'led_seconds':_env_int('PICO_ALERT_LED_SECONDS',5,0,120),
        'trash_buzzer_enabled':_env_bool('PICO_ALERT_TRASH_BUZZER_ENABLED', False),
        'trash_led_enabled':_env_bool('PICO_ALERT_TRASH_LED_ENABLED', False),
        'trash_buzzer_ms':_env_int('PICO_ALERT_TRASH_BUZZER_MS',0,0,30000),
        'trash_led_seconds':_env_int('PICO_ALERT_TRASH_LED_SECONDS',0,0,120),
        'pothole_event_types':set(_env_csv('PICO_ALERT_POTHOLE_EVENT_TYPES','pothole,road_damage')),
        'pothole_labels':set(_env_csv('PICO_ALERT_POTHOLE_LABELS','pothole,road_damage,road_crack,crack')),
        'trash_event_types':set(_env_csv('PICO_ALERT_TRASH_EVENT_TYPES','obstacle')),
        'trash_labels':set(_env_csv('PICO_ALERT_TRASH_LABELS','trash,trash_candidate,garbage,litter,waste,debris,road_debris,road_obstacle_candidate,obstacle')),
        'wildlife_event_types':set(_env_csv('PICO_ALERT_WILDLIFE_EVENT_TYPES','animal_appearance,animal_dead')),
    }

def pico_wifi_config():
    token=str(os.getenv('PICO_WIFI_TOKEN','') or '').strip()
    enabled_raw=str(os.getenv('PICO_WIFI_ENABLED','auto') or 'auto').strip().lower()
    enabled=(bool(token) if enabled_raw=='auto' else enabled_raw not in AUTO_LOGIN_FALSE_VALUES)
    queue_max=_env_int('PICO_WIFI_QUEUE_MAX',50,1,500)
    return {'enabled':enabled and bool(token),'configured_enabled':enabled,'token_configured':bool(token),'queue_max':queue_max}

def queue_pico_wifi_alert(payload):
    cfg=pico_wifi_config()
    if not cfg['enabled']:
        return {'wifi_queued':False,'wifi_reason':'disabled_or_no_token','wifi_token_configured':cfg['token_configured']}
    if len(PICO_WIFI_ALERTS)>=cfg['queue_max']:
        PICO_WIFI_ALERTS.popleft()
        PICO_WIFI_STATE['dropped']+=1
    item=dict(payload)
    item['queued_at_kst']=kst_now()
    item['delivery']='wifi_poll'
    PICO_WIFI_ALERTS.append(item)
    PICO_WIFI_STATE['queued']+=1
    PICO_WIFI_STATE['last_error']=''
    PICO_WIFI_STATE['last_payload']=item
    PICO_WIFI_STATE['last_queued_at_kst']=item['queued_at_kst']
    return {'wifi_queued':True,'wifi_queue_size':len(PICO_WIFI_ALERTS)}

def pico_wifi_poll_payload(query):
    cfg=pico_wifi_config()
    node_id=str((query or {}).get('node_id') or 'pico2w-alert').strip()[:80]
    token=str((query or {}).get('token') or '').strip()
    PICO_WIFI_STATE['last_poll_at_kst']=kst_now()
    PICO_WIFI_STATE['last_node_id']=node_id
    if not cfg['enabled']:
        return {'ok':False,'error':'pico_wifi_disabled_or_token_missing','has_alert':False,'updated_at_kst':kst_now()},503
    expected=str(os.getenv('PICO_WIFI_TOKEN','') or '').strip()
    if not expected or not secrets.compare_digest(token, expected):
        PICO_WIFI_STATE['last_error']='invalid wifi token'
        return {'ok':False,'error':'invalid_token','has_alert':False,'updated_at_kst':kst_now()},403
    if not PICO_WIFI_ALERTS:
        return {'ok':True,'has_alert':False,'queue_size':0,'node_id':node_id,'updated_at_kst':kst_now()},200
    alert=PICO_WIFI_ALERTS.popleft()
    PICO_WIFI_STATE['delivered']+=1
    PICO_WIFI_STATE['last_delivered_at_kst']=kst_now()
    PICO_WIFI_STATE['last_error']=''
    return {'ok':True,'has_alert':True,'alert':alert,'queue_size':len(PICO_WIFI_ALERTS),'node_id':node_id,'updated_at_kst':PICO_WIFI_STATE['last_delivered_at_kst']},200

def pico_detection_alert_kind(event_type, detection):
    cfg=pico_alert_config()
    event_type=str(event_type or '').strip().lower()
    if event_type in cfg['wildlife_event_types']:
        return 'wildlife'
    label_text=' '.join(str(detection.get(k) or '').lower() for k in ('label','display_label','project_event_type','source_model_label'))
    if event_type in cfg['pothole_event_types'] or any(token and token in label_text for token in cfg['pothole_labels']):
        return 'pothole'
    if event_type in cfg['trash_event_types'] or any(token and token in label_text for token in cfg['trash_labels']):
        return 'trash'
    return ''

TRASH_DETECTION_LABELS={'trash','trash_candidate','garbage','litter','waste','debris','road_debris','road_obstacle_candidate','stationary_unknown_object','plastic_bag','paper','cardboard','can','bottle'}

def detection_is_trash(detection):
    if not isinstance(detection, dict):
        return False
    if detection.get('in_analysis_roi') is False or detection.get('event_eligible') is False:
        return False
    event_type=str(detection.get('project_event_type') or '').strip().lower()
    if event_type=='obstacle':
        return True
    values=[str(detection.get(k) or '').strip().lower() for k in ('label','display_label','source_model_label','source')]
    return any(value in TRASH_DETECTION_LABELS or any(token and token in value for token in TRASH_DETECTION_LABELS) for value in values if value)

def fresh_trash_detection_by_camera(max_age_ms=None):
    now_ms=int(time.time()*1000)
    max_age_ms=ANALYZING_FRESH_MS if max_age_ms is None else int(max_age_ms)
    cameras={}
    for cid,entry in OVERLAY_BOXES_BY_CAMERA.items():
        try:
            age_ms=now_ms-int(entry.get('epoch_ms') or 0)
        except Exception:
            continue
        if age_ms<0 or age_ms>=max_age_ms:
            continue
        detections=[d for d in (entry.get('detections') or []) if detection_is_trash(d)]
        if detections:
            cameras[str(cid)]={'trash_count':len(detections),'age_ms':age_ms,'frame_id':entry.get('frame_id','')}
    return cameras

def pico_alert_payload(kind, camera_id, event_id, event_type, detection, frame_id):
    label=str(detection.get('display_label') or detection.get('label') or event_type or kind).strip()
    try:
        confidence=float(detection.get('confidence')) if detection.get('confidence') is not None else None
    except Exception:
        confidence=None
    cfg=pico_alert_config()
    is_wildlife=kind=='wildlife'
    is_trash=kind=='trash'
    lcd_only=bool(cfg.get('lcd_only'))
    buzzer=False if lcd_only else bool(is_wildlife or (is_trash and cfg['trash_buzzer_enabled']))
    led=False if lcd_only else bool(is_wildlife or (is_trash and cfg['trash_led_enabled']))
    if is_wildlife:
        buzzer_ms=cfg['buzzer_ms'] if buzzer else 0
        led_seconds=cfg['led_seconds'] if led or buzzer else 0
    elif is_trash:
        buzzer_ms=cfg['trash_buzzer_ms'] if buzzer else 0
        led_seconds=cfg['trash_led_seconds'] if led or buzzer else 0
    else:
        buzzer_ms=0
        led_seconds=0
    line1={'wildlife':'WILDLIFE ALERT','pothole':'POTHOLE DETECTED','trash':'TRASH DETECTED'}.get(kind, 'ROAD ALERT')
    fallback_line2={'wildlife':'WILDLIFE','pothole':'POTHOLE','trash':'ROAD DEBRIS'}.get(kind, str(camera_id or 'CAMERA'))
    raw_line2=label or str(camera_id or 'camera')
    line2=raw_line2 if raw_line2 and all(32 <= ord(ch) <= 126 for ch in raw_line2) else fallback_line2
    line2=' '.join(str(line2 or fallback_line2).split())[:16]
    return {
        'cmd':'alert',
        'kind':kind,
        'line1':line1,
        'line2':line2,
        'camera_id':str(camera_id or ''),
        'event_id':str(event_id or ''),
        'event_type':str(event_type or ''),
        'frame_id':str(frame_id or ''),
        'confidence':confidence,
        'lcd':True,
        'led':led,
        'buzzer':buzzer,
        'buzzer_ms':buzzer_ms,
        'sound':buzzer,
        'sound_ms':buzzer_ms,
        'sound_track':{'wildlife':0,'trash':0,'pothole':3}.get(kind,0),
        'led_seconds':led_seconds,
        'node_id':'pico-alert-node',
        'raw_video_storage_enabled':False,
    }

def _pico_alert_worker():
    while True:
        payload=PICO_ALERT_QUEUE.get()
        try:
            cfg=pico_alert_config()
            if not cfg['enabled']:
                PICO_ALERT_STATE['last_error']='PICO_SERIAL_PORT not configured'
                continue
            try:
                import serial
            except Exception as exc:
                PICO_ALERT_STATE['last_error']='pyserial unavailable: '+str(exc)[:160]
                continue
            line=(json.dumps(payload, ensure_ascii=True, separators=(',',':'))+'\n').encode('utf-8')
            try:
                with serial.Serial(cfg['port'], cfg['baud'], timeout=1, write_timeout=2) as ser:
                    ser.write(line); ser.flush()
                PICO_ALERT_STATE['sent']+=1
                PICO_ALERT_STATE['last_error']=''
                PICO_ALERT_STATE['last_payload']=payload
                PICO_ALERT_STATE['last_sent_at_kst']=kst_now()
                PICO_ALERT_STATE['last_kind']=payload.get('kind','')
            except Exception as exc:
                PICO_ALERT_STATE['last_error']='serial send failed: '+str(exc)[:180]
        finally:
            try:
                PICO_ALERT_QUEUE.task_done()
            except Exception:
                pass

def ensure_pico_alert_worker():
    if PICO_ALERT_STATE.get('worker_started'):
        return
    PICO_ALERT_STATE['worker_started']=True
    threading.Thread(target=_pico_alert_worker, name='pico-alert-worker', daemon=True).start()

def queue_pico_alert(payload):
    cfg=pico_alert_config()
    wifi_result={}
    wifi_cfg=pico_wifi_config()
    if not cfg['enabled'] and not wifi_cfg['enabled']:
        return {'queued':False,'reason':'disabled_or_no_port','configured_enabled':cfg['configured_enabled'],'port':cfg['port'],**queue_pico_wifi_alert(payload)}
    key=(payload.get('kind',''),payload.get('camera_id',''),payload.get('event_type',''))
    now=time.time()
    last=PICO_ALERT_DEDUP.get(key,0)
    if cfg['dedup_seconds'] and now-last<cfg['dedup_seconds']:
        return {'queued':False,'reason':'deduped','dedup_seconds':cfg['dedup_seconds'],'wifi_queued':False,'wifi_reason':'deduped'}
    PICO_ALERT_DEDUP[key]=now
    wifi_result=queue_pico_wifi_alert(payload)
    if not cfg['enabled']:
        return {'queued':False,'reason':'disabled_or_no_port','configured_enabled':cfg['configured_enabled'],'port':cfg['port'],**wifi_result}
    ensure_pico_alert_worker()
    try:
        PICO_ALERT_QUEUE.put_nowait(payload)
        return {'queued':True,'queue_size':PICO_ALERT_QUEUE.qsize(),**wifi_result}
    except queue.Full:
        PICO_ALERT_STATE['dropped']+=1
        PICO_ALERT_STATE['last_error']='pico alert queue full'
        return {'queued':False,'reason':'queue_full',**wifi_result}

def is_phone_camera_packet(packet):
    return str(packet.get('source_node_id') or '')=='phone-browser-camera' or str(packet.get('camera_id') or '').startswith('phone-')

def queue_phone_detection_pico_alerts(packet):
    if not is_phone_camera_packet(packet):
        return []
    analysis=packet.get('analysis') or {}
    detections=analysis.get('detections') or []
    if not detections:
        return []
    camera_id=str(packet.get('camera_id') or 'phone-trash-camera')
    frame_id=str(packet.get('frame_id') or '')
    queued=[]
    for det in detections[:10]:
        event_type=str(det.get('project_event_type') or 'other')
        kind=pico_detection_alert_kind(event_type, det)
        if not kind:
            continue
        payload=pico_alert_payload(kind, camera_id, 'phone:'+frame_id, event_type, det, frame_id)
        payload['source']='phone-camera'
        payload['source_node_id']=str(packet.get('source_node_id') or '')
        payload['phone_camera_alert']=True
        result=queue_pico_alert(payload)
        queued.append({
            'kind':kind,
            'label':str(det.get('display_label') or det.get('label') or ''),
            'event_type':event_type,
            'line1':payload.get('line1',''),
            'led':bool(payload.get('led')),
            'buzzer':bool(payload.get('buzzer')),
            'buzzer_ms':payload.get('buzzer_ms',0),
            'sound':bool(payload.get('sound')),
            'sound_ms':payload.get('sound_ms',0),
            'sound_track':payload.get('sound_track',0),
            **result,
        })
    return queued

def pico_alert_status_payload():
    cfg=pico_alert_config()
    wifi_cfg=pico_wifi_config()
    visible_cfg={k:v for k,v in cfg.items() if not isinstance(v,set)}
    visible_cfg['trash_event_types']=sorted(cfg['trash_event_types'])
    visible_cfg['pothole_event_types']=sorted(cfg['pothole_event_types'])
    visible_cfg['wildlife_event_types']=sorted(cfg['wildlife_event_types'])
    return {'resource':'pico-alert-status','config':visible_cfg,'state':dict(PICO_ALERT_STATE),'queue_size':PICO_ALERT_QUEUE.qsize(),
        'wifi':{'config':wifi_cfg,'state':dict(PICO_WIFI_STATE),'queue_size':len(PICO_WIFI_ALERTS)},
        'updated_at_kst':kst_now()}
CSS='''body{margin:0;font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#0b1020;color:#eef3ff}header{display:flex;justify-content:space-between;align-items:center;padding:16px 24px;background:#121a32;border-bottom:1px solid #263250}header div{display:flex;gap:16px;flex-wrap:wrap;align-items:center}nav{display:flex;gap:10px;flex-wrap:wrap}nav a{padding:8px 10px;border:1px solid #334263;border-radius:999px;text-decoration:none}a{color:#8bd3ff}.login{max-width:430px;margin:10vh auto;background:#121a32;padding:28px;border:1px solid #263250;border-radius:18px}label{display:block;margin:14px 0}input{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #41506f;background:#0b1020;color:#fff}button{width:100%;padding:12px;border:0;border-radius:10px;background:#39b5ff;color:#001528;font-weight:700}.error{color:#ff9a9a}.hero{padding:28px 24px;background:linear-gradient(135deg,#142147,#152f30)}main{max-width:1180px;margin:0 auto}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:16px;padding:24px}article{background:#121a32;border:1px solid #263250;border-radius:16px;padding:18px}.empty{border:1px dashed #51617f;background:#0d1428;color:#cbd7ef;border-radius:14px;padding:16px}pre{white-space:pre-wrap;word-break:break-word;background:#080d1c;padding:12px;border-radius:10px;max-height:360px;overflow:auto}h1,h2{margin-top:0}'''
def active_implementation_processes():
    try:
        out=subprocess.check_output(['ps','-eo','pid,etime,cmd'], text=True, timeout=2)
    except Exception:
        return []
    return [line.strip() for line in out.splitlines() if 'abc-road-cctv-daemon' in line.lower() or 'abc_safe_impl_daemon' in line.lower()][:8]

def ops_status_payload():
    state=load_json(STATE_PATH,STATE_TEMPLATE); nodes=load_json(RUNTIME_PATH,RUNTIME_TEMPLATE)
    active=active_implementation_processes(); last_completed=(state.get('completed_tasks') or [])[-1:]; daemon=state.get('daemon_cycle') or {}
    if active: headline='실시간 코드 작성/검증 프로세스 실행 중'
    elif state.get('current_task') or state.get('active_workers'): headline='작업 상태 파일 기준 진행 중'
    elif daemon.get('last_result'): headline='최근 작업 완료 후 다음 사이클 대기'
    else: headline='작업 상태 확인 필요'
    return {'now_kst':kst_now(),'headline':headline,'active_process_count':len(active),'active_processes':active,'state':state,'runtime_nodes':nodes,'last_completed':last_completed,'daemon_cycle':daemon}



def load_camera_sender_telemetry():
    if not CAMERA_SENDER_TELEMETRY_PATH.exists():
        return {'resource':'camera-sender-telemetry','received':False,'items':[],'updated_at_kst':kst_now(),'raw_video_storage_enabled':False}
    try:
        payload=json.loads(CAMERA_SENDER_TELEMETRY_PATH.read_text())
        payload.setdefault('resource','camera-sender-telemetry')
        payload.setdefault('received',True)
        payload.setdefault('raw_video_storage_enabled',False)
        return payload
    except Exception as exc:
        return {'resource':'camera-sender-telemetry','received':False,'error':str(exc),'items':[],'updated_at_kst':kst_now(),'raw_video_storage_enabled':False}

def accept_camera_sender_telemetry(params):
    allowed={'ok','message','selected_camera_index','selected_camera_label','camera_backend','target_camera_fps','jpeg_quality','width','height','fps','frames','gpu_push_enabled','last_gpu_push_ok','last_gpu_push_message','raw_video_storage_enabled','node_id','camera_id','sent_at_epoch_ms'}
    item={k:params.get(k) for k in allowed if k in params}
    item['received_at_kst']=kst_now()
    item['raw_video_storage_enabled']=False
    existing=load_camera_sender_telemetry()
    items=[item]+[x for x in existing.get('items',[]) if isinstance(x,dict)][:29]
    payload={'resource':'camera-sender-telemetry','received':True,'latest':item,'items':items,'updated_at_kst':item['received_at_kst'],'raw_video_storage_enabled':False,'writes_product_db':False,'stores_frame_bytes':False}
    CAMERA_SENDER_TELEMETRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    CAMERA_SENDER_TELEMETRY_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    return {'accepted':True,'resource':'camera-sender-telemetry','updated_at_kst':item['received_at_kst'],'raw_video_storage_enabled':False,'stores_frame_bytes':False}

def load_node_agent_commands():
    if not NODE_AGENT_COMMANDS_PATH.exists():
        return {'resource':'node-agent-commands','items':[],'updated_at_kst':kst_now(),'raw_video_storage_enabled':False}
    try:
        data=json.loads(NODE_AGENT_COMMANDS_PATH.read_text())
        data.setdefault('resource','node-agent-commands')
        data.setdefault('items',[])
        data.setdefault('raw_video_storage_enabled',False)
        return data
    except Exception as exc:
        return {'resource':'node-agent-commands','items':[],'error':str(exc),'updated_at_kst':kst_now(),'raw_video_storage_enabled':False}

def save_node_agent_commands(data):
    NODE_AGENT_COMMANDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    data['updated_at_kst']=kst_now()
    data['raw_video_storage_enabled']=False
    NODE_AGENT_COMMANDS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2))

def enqueue_node_agent_command(params):
    node_id=str(params.get('node_id') or 'laptop-c920-node').strip()[:120]
    command=str(params.get('command') or '').strip()
    if command not in NODE_AGENT_ALLOWED_COMMANDS:
        return {'accepted':False,'error':'command_not_allowed','allowed_commands':sorted(NODE_AGENT_ALLOWED_COMMANDS),'raw_video_storage_enabled':False}
    args=params.get('args') if isinstance(params.get('args'),dict) else {}
    if command=='set_gpu_ingest_url':
        url=str(args.get('gpu_ingest_url') or params.get('gpu_ingest_url') or '').strip()
        if url and not url.startswith(('http://','https://')):
            return {'accepted':False,'error':'invalid_gpu_ingest_url','raw_video_storage_enabled':False}
        args={'gpu_ingest_url':url}
    item={'id':str(uuid.uuid4()),'node_id':node_id,'command':command,'args':args,'status':'queued','created_at_kst':kst_now(),'raw_video_storage_enabled':False}
    data=load_node_agent_commands()
    data['items']=[item]+[x for x in data.get('items',[]) if isinstance(x,dict)][:99]
    save_node_agent_commands(data)
    return {'accepted':True,'resource':'node-agent-command','command':item,'raw_video_storage_enabled':False}

def poll_node_agent_command(query):
    node_id=str(query.get('node_id') or 'laptop-c920-node').strip()[:120]
    data=load_node_agent_commands()
    for item in data.get('items',[]):
        if item.get('node_id')==node_id and item.get('status')=='queued':
            item['status']='dispatched'; item['dispatched_at_kst']=kst_now()
            save_node_agent_commands(data)
            return {'resource':'node-agent-command','has_command':True,'command':item,'raw_video_storage_enabled':False}
    return {'resource':'node-agent-command','has_command':False,'node_id':node_id,'updated_at_kst':kst_now(),'raw_video_storage_enabled':False}

def accept_node_agent_result(params):
    command_id=str(params.get('command_id') or params.get('id') or '').strip()
    data=load_node_agent_commands(); updated=False
    requested_status=str(params.get('status') or '').strip().lower()
    for item in data.get('items',[]):
        if item.get('id')==command_id:
            if requested_status in {'acknowledged','running','completed','failed','timeout'}:
                item['status']=requested_status
            else:
                item['status']='completed' if params.get('ok', True) else 'failed'
            item['result']={k:params.get(k) for k in ['ok','message','status','fps','frames','last_gpu_push_ok','last_gpu_push_message','gpu_push_enabled','sender_pid','ffmpeg_pid','agent_version','sender_sha256','agent_sha256','active_sender_command'] if k in params}
            item['result_at_kst']=kst_now(); updated=True; break
    if updated: save_node_agent_commands(data)
    return {'accepted':True,'updated':updated,'command_id':command_id,'raw_video_storage_enabled':False}

def load_node_agent_heartbeat():
    if not NODE_AGENT_HEARTBEAT_PATH.exists():
        return {'resource':'node-agent-heartbeat','received':False,'updated_at_kst':kst_now(),'raw_video_storage_enabled':False}
    try:
        data=json.loads(NODE_AGENT_HEARTBEAT_PATH.read_text())
        data.setdefault('resource','node-agent-heartbeat')
        data.setdefault('raw_video_storage_enabled',False)
        return data
    except Exception as exc:
        return {'resource':'node-agent-heartbeat','received':False,'error':str(exc),'updated_at_kst':kst_now(),'raw_video_storage_enabled':False}

def accept_node_agent_heartbeat(params):
    allowed={'node_id','agent_ok','agent_version','sender_running','sender_pid','ffmpeg_pid','last_poll_at','last_command_id','last_command_status','sender_sha256','agent_sha256','agent_config_sha256','active_sender_command','raw_video_storage_enabled'}
    item={k:params.get(k) for k in allowed if k in params}
    item['node_id']=str(item.get('node_id') or 'laptop-c920-node')[:120]
    item['received_at_kst']=kst_now()
    item['raw_video_storage_enabled']=False
    existing=load_node_agent_heartbeat()
    items=[item]+[x for x in existing.get('items',[]) if isinstance(x,dict)][:49]
    payload={'resource':'node-agent-heartbeat','received':True,'latest':item,'items':items,'updated_at_kst':item['received_at_kst'],'raw_video_storage_enabled':False}
    NODE_AGENT_HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
    NODE_AGENT_HEARTBEAT_PATH.write_text(json.dumps(payload,ensure_ascii=False,indent=2))
    return {'accepted':True,'resource':'node-agent-heartbeat','updated_at_kst':item['received_at_kst'],'raw_video_storage_enabled':False}

def node_agent_status_payload():
    hb=load_node_agent_heartbeat(); sender=load_camera_sender_telemetry(); cmds=load_node_agent_commands(); overlay=latest_overlay_payload()
    latest_cmds=[x for x in cmds.get('items',[]) if isinstance(x,dict)][:10]
    pending=[x for x in latest_cmds if x.get('status') in {'queued','dispatched','acknowledged','running'}]
    latest_sender=sender.get('latest') or {}
    latest_hb=hb.get('latest') or {}
    latest_overlay=(overlay.get('latest') or {})
    hb_age=kst_age_seconds(latest_hb.get('received_at_kst'))
    sender_age=kst_age_seconds(latest_sender.get('received_at_kst'))
    overlay_age=kst_age_seconds(latest_overlay.get('accepted_at_kst'))
    sender_fps=float(latest_sender.get('fps') or 0)
    camera_fps_ok=sender_fps>=25
    checks={'agent_heartbeat_received':bool(hb.get('received')),'agent_heartbeat_fresh':hb_age is not None and hb_age<=15,'sender_telemetry_received':bool(sender.get('received')),'sender_telemetry_fresh':sender_age is not None and sender_age<=15,'sender_ok':bool(latest_sender.get('ok')),'camera_fps_ok':camera_fps_ok,'gpu_push_ok':bool(latest_sender.get('last_gpu_push_ok')),'overlay_fresh':overlay_age is not None and overlay_age<=15}
    recommended=[]
    if not checks['agent_heartbeat_fresh']: recommended.append('restart_notebook_agent_or_enable_heartbeat')
    if checks['sender_telemetry_fresh'] and not checks['sender_ok']: recommended.append('restart_sender')
    if checks['sender_ok'] and not checks['gpu_push_ok']: recommended.append('check_sender_gpu_push_async_update_or_gpu_endpoint')
    if checks['sender_ok'] and not camera_fps_ok: recommended.append('reduce_sender_resolution_or_camera_load')
    return {'resource':'node-agent-status','updated_at_kst':kst_now(),'agent_heartbeat':latest_hb,'sender_telemetry':latest_sender,'latest_overlay':{'accepted_at_kst':latest_overlay.get('accepted_at_kst'),'age_seconds':overlay_age,'frame_id':latest_overlay.get('frame_id'),'detections':len((latest_overlay.get('analysis') or {}).get('detections') or []),'camera_fps':(latest_overlay.get('metrics') or {}).get('fps')},'ages_seconds':{'agent_heartbeat':hb_age,'sender_telemetry':sender_age,'latest_overlay':overlay_age},'pending_or_running_commands':pending,'recent_commands':latest_cmds,'checks':checks,'recommended_actions':recommended,'raw_video_storage_enabled':False}

def server_comm_channel_payload():
    """Human-visible server↔notebook communication timeline.

    This is intentionally metadata-only: commands, ACK/result summaries, heartbeat,
    and sender telemetry. It never stores or exposes raw video bytes.
    """
    status=node_agent_status_payload()
    timeline=[]
    for cmd in status.get('recent_commands') or []:
        result=cmd.get('result') or {}
        timeline.append({
            'direction':'server_to_notebook',
            'label':'서버 → Notebook Agent 명령',
            'at_kst':cmd.get('created_at_kst'),
            'node_id':cmd.get('node_id'),
            'message':cmd.get('command'),
            'status':cmd.get('status'),
            'dispatched_at_kst':cmd.get('dispatched_at_kst'),
            'reply_at_kst':cmd.get('result_at_kst'),
            'reply_summary':{k:result.get(k) for k in ['ok','message','fps','frames','last_gpu_push_ok','last_gpu_push_message','gpu_push_enabled'] if k in result},
            'raw_video_storage_enabled':False,
        })
    hb=status.get('agent_heartbeat') or {}
    if hb:
        timeline.append({
            'direction':'notebook_to_server',
            'label':'Notebook Agent → 서버 heartbeat',
            'at_kst':hb.get('received_at_kst'),
            'node_id':hb.get('node_id'),
            'message':'agent heartbeat',
            'status':'fresh' if status.get('checks',{}).get('agent_heartbeat_fresh') else 'stale',
            'reply_summary':{k:hb.get(k) for k in ['agent_ok','sender_running','last_command_id','last_command_status','agent_version','sender_pid','ffmpeg_pid'] if k in hb},
            'raw_video_storage_enabled':False,
        })
    sender=status.get('sender_telemetry') or {}
    if sender:
        timeline.append({
            'direction':'notebook_to_server',
            'label':'Notebook/Sender → 서버 송출 텔레메트리',
            'at_kst':sender.get('received_at_kst'),
            'node_id':sender.get('node_id'),
            'message':'camera sender telemetry',
            'status':'fresh' if status.get('checks',{}).get('sender_telemetry_fresh') else 'stale',
            'reply_summary':{k:sender.get(k) for k in ['camera_id','width','height','fps','frames','ok','message','last_gpu_push_ok','last_gpu_push_message'] if k in sender},
            'raw_video_storage_enabled':False,
        })
    timeline=[x for x in timeline if x.get('at_kst')]
    timeline.sort(key=lambda x: x.get('at_kst') or '', reverse=True)
    return {'resource':'server-comm-channel','title':'서버간 통신 채널','updated_at_kst':kst_now(),'viewer_url':'/server-comm','node_id':(status.get('sender_telemetry') or status.get('agent_heartbeat') or {}).get('node_id','laptop-c920-node'),'checks':status.get('checks',{}),'recommended_actions':status.get('recommended_actions',[]),'timeline':timeline[:30],'raw_video_storage_enabled':False}

def server_comm_channel_page(user):
    payload=server_comm_channel_payload()
    rows=''.join('<tr><td>{}</td><td>{}</td><td>{}</td><td><b>{}</b><br><small>{}</small></td><td><pre>{}</pre></td></tr>'.format(
        html.escape(str(item.get('at_kst') or '시간 정보 없음')),
        html.escape(str(item.get('label') or '')),
        html.escape(str(item.get('node_id') or '')),
        html.escape(str(item.get('message') or '')),
        html.escape('상태: {} / dispatch: {} / reply: {}'.format(item.get('status') or '-', item.get('dispatched_at_kst') or '-', item.get('reply_at_kst') or '-')),
        html.escape(json.dumps(item.get('reply_summary') or {}, ensure_ascii=False, indent=2)),
    ) for item in payload.get('timeline',[])) or '<tr><td colspan="5"><div class="empty-state">아직 표시할 서버간 통신 기록이 없습니다.</div></td></tr>'
    body='<h1 class="page-title">서버간 통신 채널</h1><div class="empty-state">Manager 서버와 ABC Notebook Agent가 주고받은 명령·ACK·결과·heartbeat를 운영자가 같이 확인하는 화면입니다. 원본 영상은 저장/표시하지 않습니다.</div><section class="summary"><div class="summary-card {}">Agent heartbeat<br><b>{}</b></div><div class="summary-card {}">Sender telemetry<br><b>{}</b></div><div class="summary-card {}">카메라 FPS<br><b>{}</b></div><div class="summary-card {}">GPU push<br><b>{}</b></div></section><section class="card section-gap"><h2>서로간 답변 타임라인</h2><table class="table"><thead><tr><th>시간</th><th>방향</th><th>노드</th><th>명령/메시지</th><th>답변 내용</th></tr></thead><tbody>{}</tbody></table></section><section class="card section-gap"><h2>현재 판정</h2><pre>{}</pre></section>'.format(
        'ok' if payload['checks'].get('agent_heartbeat_fresh') else 'danger', '정상' if payload['checks'].get('agent_heartbeat_fresh') else 'stale',
        'ok' if payload['checks'].get('sender_telemetry_fresh') else 'danger', '정상' if payload['checks'].get('sender_telemetry_fresh') else 'stale',
        'ok' if payload['checks'].get('camera_fps_ok') else 'warn', '통과' if payload['checks'].get('camera_fps_ok') else '미통과',
        'ok' if payload['checks'].get('gpu_push_ok') else 'warn', '정상' if payload['checks'].get('gpu_push_ok') else '실패/대기',
        rows,
        html.escape(json.dumps({'checks':payload.get('checks'), 'recommended_actions':payload.get('recommended_actions'), 'updated_at_kst':payload.get('updated_at_kst')}, ensure_ascii=False, indent=2)),
    )
    return operator_shell(user, '서버간 통신 채널', body, 'server-comm')

def dashboard_page(user):
    payload=ops_status_payload(); state=payload['state']; nodes=payload['runtime_nodes']
    last_completed=payload['last_completed'][0] if payload['last_completed'] else {}
    worker_rows=[{'name':'구현 Worker','status':payload['headline'],'evidence':f"활성 프로세스 {payload['active_process_count']}개"},{'name':'검증','status':(state.get('last_check_result') or {}).get('status','확인 중'),'evidence':'; '.join((state.get('last_check_result') or {}).get('evidence',[])[:2])},{'name':'다음 전환','status':state.get('next_task','확인 중'),'evidence':(state.get('daemon_cycle') or {}).get('last_finished_at_kst','시간 정보 없음')}]
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ABC ROAD 작업 현황</title><style>{CSS}.status{{font-size:1.35rem;font-weight:800;color:#8bd3ff}}.pill{{display:inline-block;padding:6px 10px;border-radius:999px;background:#173252;border:1px solid #32618f;margin:3px}}</style></head><body><header><div><strong>ABC ROAD CCTV ver 0.4</strong><span>로그인: {html.escape(user['display_name'])} / {html.escape(user['role'])}</span></div><nav><a href="/">작업 현황</a><a href="/operator/product">관제 화면</a><a href="/logout">로그아웃</a></nav></header><main><section class="hero"><h1>현재 작업 현황</h1><p id="now">{payload['now_kst']}</p><p class="status" id="headline">{html.escape(payload['headline'])}</p><p>지금 실제 구현 여부, 최근 완료, 다음 작업, 승인 필요 항목을 바로 보이게 한 작업 현황 대시보드입니다. 관제사 제품 화면이 아닙니다.</p></section><section class="grid"><article><h2>지금 실제로 하는 일</h2><p id="goal">{html.escape(str(state.get('current_goal','확인 중')))}</p><p><span class="pill" id="proc">활성 구현 프로세스 {payload['active_process_count']}개</span><span class="pill" id="updated">상태 갱신 {html.escape(str(state.get('updated_at_kst','시간 정보 없음')))}</span></p><p><b>다음:</b> <span id="next">{html.escape(str(state.get('next_task','확인 중')))}</span></p></article><article><h2>최근 완료</h2><p id="lastDone"><b>{html.escape(str(last_completed.get('id','없음')))}</b><br>{html.escape(str(last_completed.get('title','아직 완료 기록 없음')))}<br>{html.escape(str(last_completed.get('completed_at_kst','시간 정보 없음')))}</p></article><article><h2>사용자 조치</h2><p id="action">{'필요' if state.get('needs_user_action') else '없음'}</p><p>GPU/실제 카메라/비용/외부 공개가 필요하면 즉시 요청하도록 전환했습니다.</p></article><article><h2>작업자 상태</h2><pre id="workers">{html.escape(json.dumps(worker_rows, ensure_ascii=False, indent=2))}</pre></article><article><h2>서버 노드</h2><pre id="nodes">{html.escape(json.dumps(nodes, ensure_ascii=False, indent=2))}</pre></article><article><h2>완료 기록</h2><pre id="completed">{html.escape(json.dumps((state.get('completed_tasks') or [])[-12:], ensure_ascii=False, indent=2))}</pre></article></section></main><script>async function tick(){{try{{const r=await fetch('/api/status',{{cache:'no-store'}});if(!r.ok)return;const d=await r.json();now.textContent=d.now_kst;headline.textContent=d.headline;goal.textContent=d.state.current_goal||'확인 중';next.textContent=d.state.next_task||'확인 중';action.textContent=d.state.needs_user_action?'필요':'없음';proc.textContent='활성 구현 프로세스 '+d.active_process_count+'개';updated.textContent='상태 갱신 '+(d.state.updated_at_kst||'시간 정보 없음');const lc=(d.last_completed&&d.last_completed[0])||{{}};lastDone.innerHTML='<b>'+ (lc.id||'없음') +'</b><br>'+ (lc.title||'아직 완료 기록 없음') +'<br>'+ (lc.completed_at_kst||'시간 정보 없음');workers.textContent=JSON.stringify([{{name:'구현 Worker',status:d.headline,evidence:'활성 프로세스 '+d.active_process_count+'개'}},{{name:'검증',status:(d.state.last_check_result||{{}}).status||'확인 중',evidence:((d.state.last_check_result||{{}}).evidence||[]).slice(0,2).join('; ')}},{{name:'다음 전환',status:d.state.next_task||'확인 중',evidence:(d.daemon_cycle||{{}}).last_finished_at_kst||'시간 정보 없음'}}],null,2);nodes.textContent=JSON.stringify(d.runtime_nodes,null,2);completed.textContent=JSON.stringify((d.state.completed_tasks||[]).slice(-12),null,2);}}catch(e){{}}}}setInterval(tick,5000);</script></body></html>'''

PRODUCT_RESOURCES={'operator-menus','map-markers','operational-summary','cctv','cctv-detail','cctv-statistics','sejong-cctv-status','detection-mechanism','model-adaptation','camera-nodes','camera-node-registration-save','camera-sender-readiness','webrtc-signaling-readiness','webrtc-session-preview','live-view-quality-gate','live-view-quality-evidence-preview','live-view-gate-approval-checklist','live-view-storage-policy','camera-gpu-cpu-video-pipeline','dashboard-overlay-latest','overlay-boxes','dashboard-webrtc-overlay-session-latest','event-clip-request-save','camera-connections','camera-connection-preview','events','events-detail','event-statistics','action-log-statistics','events-status-update','events-assignment-save','events-escalation-save','events-review-note-save','events-follow-up-save','ai-recommendations','action-logs','action-log-detail','action-log-save','jurisdictions','jurisdiction-statistics','jurisdictions-detail','jurisdictions-registration-save','jurisdictions-edit','reports','reports-detail','reports-request-save','report-statistics','reports-export-request','settings','settings-detail','settings-save','settings-reset','cctv-registration-preview','cctv-registration-save','cctv-edit','kakao-geocode-preview'}
OPERATOR_MENU_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'operator_product_menu_anchor_routes_until_real_data_exists',
    'routes':[
        {'label':'지도','href':'/operator/product#map','empty_state_only':True},
        {'label':'CCTV 관리','href':'/operator/product#cctv','empty_state_only':True},
        {'label':'이벤트','href':'/operator/product#events','empty_state_only':True},
        {'label':'조치 로그','href':'/operator/product#action-logs','empty_state_only':True},
        {'label':'관할/연락처','href':'/operator/product#jurisdictions','empty_state_only':True},
        {'label':'보고서','href':'/operator/product#reports','empty_state_only':True},
        {'label':'설정','href':'/operator/product#settings','empty_state_only':True},
    ],
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'menu_routes_only_no_product_db_read_or_write',
}
MAP_MARKERS_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'external_call_attempted':False,
    'marker_sources':['registered_real_cctv','received_real_events'],
    'marker_groups':['cctv_markers','event_markers'],
    'empty_state':'registered_real_map_markers_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'empty_marker_contract_only_no_product_db_read_no_kakao_call',
}
AUTH_POLICY_CONTRACT={
    'resource':'auth-policy',
    'login_required':True,
    'signup_enabled':False,
    'external_login_enabled':False,
    'allowed_account_source':'pre_registered_employee_accounts',
    'password_storage':'hash_only',
    'plaintext_password_storage_enabled':False,
    'login_attempt_log_storage_enabled':False,
    'account_lockout_enabled':False,
    'roles':['viewer','operator','cctv_manager','supervisor'],
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'returns_secret_values':False,
    'allowed_current_behavior':'policy_status_only_no_account_write_no_secret_value_return',
}
PRODUCT_TABLES={
    'cctv_cameras':['id','operator_label','status','address_text','lat','lng','geom','created_at','updated_at'],
    'cctv_stream_endpoints':['id','camera_id','transport','endpoint_ref','is_active','last_checked_at'],
    'road_events':['id','camera_id','event_type','event_status','occurred_at','lat','lng','geom'],
    'operator_action_logs':['id','event_id','operator_id','action_type','action_note','created_at'],
    'jurisdictions':['id','name','region','address_text','lat','lng','geom','is_active'],
    'jurisdiction_contacts':['id','jurisdiction_id','contact_label','phone_ref','priority_order','is_active'],
    'report_requests':['id','report_type','period_start','period_end','created_by','created_at'],
    'operator_settings':['id','operator_id','setting_key','setting_value','updated_at'],
}
CCTV_REGISTRATION_CONTRACT={
    'writes_enabled':False,
    'storage_target':'postgresql_postgis_after_approval',
    'required_fields':[
        {'name':'operator_label','label':'CCTV 이름','source':'operator_input'},
        {'name':'address_text','label':'주소','source':'operator_input'},
        {'name':'location_note','label':'설치 위치 설명','source':'operator_input'},
        {'name':'lat','label':'위도','source':'map_or_address_lookup'},
        {'name':'lng','label':'경도','source':'map_or_address_lookup'},
        {'name':'source_ref','label':'실시간 영상 연결 참조','source':'runtime_reference'},
    ],
    'optional_fields':[
        {'name':'jurisdiction_id','label':'관할 정보','empty_label':'관할 정보 미등록'},
        {'name':'operator_note','label':'담당 메모'},
    ],
    'empty_state':'registered_cctv_not_found',
}
CCTV_FILTER_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'empty_cctv_list_and_status_filter_contract_until_real_operator_registration',
    'allowed_query_fields':['status','region','operator_label','include_inactive'],
    'allowed_status_values':['active','offline','inactive','pending_review'],
    'allowed_include_inactive_values':['true','false'],
    'empty_state':'registered_real_cctv_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'filter_shape_only_no_product_db_read_or_write',
}
CCTV_PREVIEW_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'purpose':'validate_before_save_only',
    'required_fields':['operator_label','address_text','location_note','lat','lng','source_ref'],
    'validation_rules':{
        'operator_label':'required_text_max_80',
        'address_text':'required_text_max_240',
        'location_note':'required_text_max_240',
        'lat':'number_between_minus_90_and_90',
        'lng':'number_between_minus_180_and_180',
        'source_ref':'required_runtime_reference_max_120',
    },
    'approval_required_before_save':['postgresql_postgis_connection','kakao_local_key','operator_confirmed_real_cctv'],
}
CCTV_SAVE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'purpose':'disabled_save_contract_until_real_infrastructure_ready',
    'requires_before_enable':['postgresql_postgis_connection','kakao_local_key','operator_confirmed_real_cctv'],
    'disabled_reason':'real_infrastructure_and_operator_confirmation_required',
    'allowed_current_behavior':'validate_input_only_no_product_db_write',
}
CCTV_EDIT_CONTRACT={
    'writes_enabled':False,
    'updates_product_row':False,
    'deactivates_product_row':False,
    'requires_existing_real_cctv':True,
    'purpose':'disabled_edit_and_deactivate_contract_until_real_infrastructure_ready',
    'allowed_update_fields':['camera_id','operator_label','address_text','location_note','lat','lng','source_ref','status'],
    'allowed_status_values':['active','inactive'],
    'requires_before_enable':['postgresql_postgis_connection','operator_selected_existing_real_cctv'],
    'disabled_reason':'real_infrastructure_and_existing_cctv_required',
    'allowed_current_behavior':'validate_input_only_no_product_db_update',
}
CCTV_DETAIL_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'empty_cctv_detail_contract_until_real_operator_registration',
    'required_query_fields':['camera_id'],
    'detail_fields':['id','operator_label','status','address_text','location_note','lat','lng','source_ref','jurisdiction_id','created_at','updated_at'],
    'empty_state':'selected_real_cctv_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'validate_camera_id_only_no_product_db_read_or_write',
}
CCTV_STATISTICS_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'empty_cctv_statistics_contract_until_real_operator_registration',
    'status_metrics':['active','offline','inactive','pending_review'],
    'empty_state':'registered_real_cctv_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'return_zero_cctv_statistics_only_no_product_db_read_or_write',
}
CAMERA_CONNECTION_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'external_call_attempted':False,
    'raw_video_storage_enabled':False,
    'transport_target':'webrtc',
    'debug_fallback_candidate':'mjpeg',
    'required_fields':['camera_id','source_ref','transport','connection_label'],
    'allowed_transports':['webrtc','mjpeg'],
    'requires_before_enable':['registered_real_cctv','approved_camera_sender','operator_confirmed_live_view'],
    'empty_state':'connected_real_camera_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'contract_only_no_sender_call_no_product_db_write_no_raw_video_storage',
}
CAMERA_NODES_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'external_call_attempted':False,
    'raw_video_storage_enabled':False,
    'node_role_target':'camera_laptop_sender',
    'allowed_transports':['webrtc','mjpeg'],
    'required_fields':['node_id','device_label','camera_index','camera_label','transport','source_ref'],
    'empty_state':'registered_real_camera_device_not_found',
    'requires_before_enable':['operator_registered_real_cctv','approved_camera_device','runtime_sender_secret_configured'],
    'allowed_current_behavior':'empty_camera_device_registry_contract_only_no_sender_call_no_product_db_read_or_write',
    'data_policy':'real_user_entered_data_only',
}
CAMERA_NODE_REGISTRATION_SAVE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'external_call_attempted':False,
    'raw_video_storage_enabled':False,
    'purpose':'disabled_camera_device_registration_contract_until_real_sender_ready',
    'required_fields':['node_id','device_label','camera_index','camera_label','transport','source_ref'],
    'allowed_transports':['webrtc','mjpeg'],
    'requires_before_enable':['operator_registered_real_cctv','approved_camera_device','runtime_sender_configured'],
    'disabled_reason':'real_camera_device_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_sender_call_no_product_db_write_no_raw_video_storage',
    'data_policy':'real_user_entered_data_only',
}
CAMERA_SENDER_READINESS_CONTRACT={
    'required_runtime_env':['CAMERA_SENDER_NODE_ID','CAMERA_SENDER_SOURCE_REF','CAMERA_SENDER_TRANSPORT'],
    'optional_runtime_env':['CAMERA_SENDER_HEALTHCHECK_URL','CAMERA_SENDER_TIMEOUT_SECONDS'],
    'camera_attempted':False,
    'sender_started':False,
    'network_attempted':False,
    'raw_video_storage_enabled':False,
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'requires_user_supplied_values':True,
    'requires_before_enable':['approved_camera_device','runtime_sender_configured','operator_confirmed_live_view'],
    'allowed_current_behavior':'presence_check_only_no_camera_open_no_sender_start_no_network',
    'data_policy':'real_user_entered_data_only',
}
WEBRTC_SIGNALING_READINESS_CONTRACT={
    'required_runtime_env':['WEBRTC_SIGNALING_URL','WEBRTC_ROOM_ID','WEBRTC_AUTH_REF'],
    'optional_runtime_env':['WEBRTC_SIGNALING_TIMEOUT_SECONDS'],
    'network_attempted':False,
    'camera_attempted':False,
    'sender_started':False,
    'raw_video_storage_enabled':False,
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'requires_user_supplied_values':True,
    'requires_before_enable':['approved_webrtc_signaling_endpoint','runtime_signaling_configured','operator_confirmed_private_access'],
    'allowed_current_behavior':'presence_check_only_no_network_no_camera_no_sender',
    'data_policy':'real_user_entered_data_only',
}
WEBRTC_SESSION_PREVIEW_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'network_attempted':False,
    'camera_attempted':False,
    'sender_started':False,
    'raw_video_storage_enabled':False,
    'purpose':'validate_webrtc_view_session_inputs_before_private_signaling_and_real_camera_approval',
    'required_fields':['camera_id','signaling_room_id','connection_mode'],
    'allowed_connection_modes':['viewer','operator_review'],
    'requires_before_enable':['registered_real_cctv','approved_webrtc_signaling_endpoint','runtime_signaling_configured','operator_confirmed_private_access'],
    'disabled_reason':'private_signaling_and_real_camera_not_approved',
    'allowed_current_behavior':'validate_input_only_no_network_no_camera_no_sender_no_product_db_write',
    'data_policy':'real_user_entered_data_only',
}
LIVE_VIEW_QUALITY_GATE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'network_attempted':False,
    'camera_attempted':False,
    'sender_started':False,
    'gpu_attempted':False,
    'raw_video_storage_enabled':False,
    'purpose':'declare_live_view_acceptance_thresholds_before_real_camera_gate',
    'input_resolution':'1920x1080',
    'video_pass_fps':25,
    'video_target_fps':30,
    'analysis_pass_fps':15,
    'analysis_target_fps':30,
    'duplicate_frame_target':0,
    'latency_target_ms':100,
    'real_gate_status':'not_attempted',
    'requires_before_enable':['registered_real_cctv','approved_camera_sender','runtime_signaling_configured','operator_confirmed_live_view'],
    'allowed_current_behavior':'declare_acceptance_thresholds_only_no_camera_no_network_no_gpu',
    'data_policy':'real_user_entered_data_only',
}
LIVE_VIEW_QUALITY_EVIDENCE_PREVIEW_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'network_attempted':False,
    'camera_attempted':False,
    'sender_started':False,
    'gpu_attempted':False,
    'raw_video_storage_enabled':False,
    'real_gate_can_pass_in_this_endpoint':False,
    'purpose':'validate_operator_entered_quality_metrics_before_approved_real_camera_gate',
    'required_fields':['camera_id','observed_resolution','observed_fps','duplicate_frames','latency_ms','check_rounds'],
    'expected_resolution':'1920x1080',
    'minimum_observed_fps':25,
    'target_observed_fps':30,
    'duplicate_frame_target':0,
    'latency_target_ms':100,
    'minimum_check_rounds':3,
    'requires_before_enable':['registered_real_cctv','approved_camera_sender','runtime_signaling_configured','operator_confirmed_live_view','repeated_real_camera_evidence'],
    'disabled_reason':'real_camera_gate_not_approved',
    'allowed_current_behavior':'validate_declared_metrics_only_no_camera_no_network_no_gpu_no_storage',
    'data_policy':'real_user_entered_data_only',
}
LIVE_VIEW_GATE_APPROVAL_CHECKLIST_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'network_attempted':False,
    'camera_attempted':False,
    'sender_started':False,
    'gpu_attempted':False,
    'raw_video_storage_enabled':False,
    'real_gate_passed':False,
    'purpose':'show_operator_safe_prerequisites_before_real_camera_quality_gate',
    'required_operator_inputs':['registered_real_cctv','approved_camera_device','runtime_sender_configured','operator_confirmed_live_view','repeated_real_camera_evidence'],
    'approval_required_for':['real_camera_access','camera_sender_start','private_live_view_connection'],
    'blocked_until':['operator_registered_real_cctv','user_approved_real_camera_sender','runtime_values_supplied'],
    'allowed_current_behavior':'checklist_only_no_camera_no_network_no_gpu_no_storage',
    'data_policy':'real_user_entered_data_only',
}
LIVE_VIEW_STORAGE_POLICY_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'network_attempted':False,
    'camera_attempted':False,
    'sender_started':False,
    'gpu_attempted':False,
    'raw_video_storage_enabled':False,
    'frame_snapshot_storage_enabled':False,
    'clip_export_enabled':False,
    'retention_policy_enabled':False,
    'purpose':'declare_live_view_no_raw_storage_policy_before_real_camera_enablement',
    'allowed_current_behavior':'policy_status_only_no_camera_no_network_no_gpu_no_storage',
    'requires_before_enable':['explicit_raw_storage_policy_decision','approved_retention_period','security_review','operator_confirmed_real_camera_use'],
    'data_policy':'real_user_entered_data_only',
}
EVENT_CLIP_REQUEST_SAVE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'network_attempted':False,
    'camera_attempted':False,
    'sender_started':False,
    'gpu_attempted':False,
    'raw_video_storage_enabled':False,
    'clip_export_enabled':False,
    'retention_policy_enabled':False,
    'purpose':'disabled_event_clip_request_contract_until_real_storage_policy_approved',
    'required_fields':['event_id','camera_id','requested_by','clip_window_seconds'],
    'optional_fields':['request_note'],
    'allowed_clip_window_seconds':[10,20,30,60],
    'requires_before_enable':['explicit_clip_storage_policy_decision','approved_retention_period','registered_real_cctv','real_event_available','operator_confirmed_clip_request'],
    'disabled_reason':'event_clip_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_video_storage_no_clip_export_no_product_db_write',
    'data_policy':'real_user_entered_data_only',
}
CAMERA_CONNECTION_PREVIEW_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'external_call_attempted':False,
    'raw_video_storage_enabled':False,
    'purpose':'validate_live_connection_inputs_before_approved_sender_only',
    'required_fields':['camera_id','source_ref','transport','connection_label'],
    'allowed_transports':['webrtc','mjpeg'],
    'requires_before_enable':['registered_real_cctv','approved_camera_sender','operator_confirmed_live_view'],
    'disabled_reason':'real_camera_sender_not_approved',
    'allowed_current_behavior':'validate_input_only_no_sender_call_no_product_db_write_no_raw_video_storage',
    'data_policy':'real_user_entered_data_only',
}
EVENTS_FILTER_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'empty_events_list_and_filter_contract_until_real_event_pipeline_ready',
    'allowed_query_fields':['event_status','event_type','camera_id','occurred_from','occurred_to'],
    'allowed_status_values':['open','assigned','resolved','dismissed'],
    'allowed_event_types':['accident','pothole','animal_dead','animal_appearance','obstacle','other'],
    'empty_state':'received_real_events_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'filter_shape_only_no_product_db_read_or_write',
}
EVENT_STATISTICS_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'gpu_attempted':False,
    'purpose':'empty_event_statistics_contract_until_real_event_pipeline_ready',
    'status_metrics':['open','assigned','resolved','dismissed'],
    'event_type_metrics':['accident','pothole','animal_dead','animal_appearance','obstacle','other'],
    'empty_state':'received_real_events_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'return_zero_statistics_only_no_product_db_read_or_write_no_gpu',
}
EVENTS_STATUS_UPDATE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'disabled_event_status_update_contract_until_real_event_pipeline_ready',
    'required_fields':['event_id','event_status','operator_id'],
    'optional_fields':['status_note'],
    'allowed_status_values':['open','assigned','resolved','dismissed'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','operator_selected_real_event'],
    'disabled_reason':'real_event_status_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_update',
    'data_policy':'real_user_entered_data_only',
}
EVENTS_ASSIGNMENT_SAVE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'disabled_event_assignment_contract_until_real_event_and_operator_flow_ready',
    'required_fields':['event_id','assignee_operator_id','assigned_by'],
    'optional_fields':['jurisdiction_id','assignment_note'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','operator_selected_real_event','assignee_operator_confirmed'],
    'disabled_reason':'real_event_assignment_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_update_no_action_log_create',
    'data_policy':'real_user_entered_data_only',
}
EVENTS_ESCALATION_SAVE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'disabled_event_escalation_contract_until_real_event_and_contact_flow_ready',
    'required_fields':['event_id','escalation_target','requested_by'],
    'optional_fields':['escalation_note'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','operator_selected_real_event','confirmed_escalation_contact'],
    'disabled_reason':'real_event_escalation_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_update_no_action_log_create',
    'data_policy':'real_user_entered_data_only',
}
EVENTS_REVIEW_NOTE_SAVE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'disabled_event_review_note_contract_until_real_event_review_flow_ready',
    'required_fields':['event_id','reviewed_by','review_note'],
    'optional_fields':['review_status'],
    'allowed_review_status_values':['needs_check','confirmed','dismissed','resolved'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','operator_selected_real_event','operator_confirmed_review_note'],
    'disabled_reason':'real_event_review_note_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_update_no_action_log_create',
    'data_policy':'real_user_entered_data_only',
}
EVENTS_FOLLOW_UP_SAVE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'disabled_event_follow_up_contract_until_real_event_follow_up_flow_ready',
    'required_fields':['event_id','follow_up_at','requested_by'],
    'optional_fields':['follow_up_note'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','operator_selected_real_event','operator_confirmed_follow_up'],
    'disabled_reason':'real_event_follow_up_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_update_no_action_log_create',
    'data_policy':'real_user_entered_data_only',
}
EVENTS_DETAIL_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'empty_event_detail_contract_until_real_event_pipeline_ready',
    'required_query_fields':['event_id'],
    'detail_fields':['id','camera_id','event_type','event_status','occurred_at','lat','lng','jurisdiction_hint','latest_action_status'],
    'empty_state':'selected_real_event_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'validate_event_id_only_no_product_db_read_or_write',
}
AI_RECOMMENDATIONS_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'gpu_attempted':False,
    'purpose':'empty_ai_recommendations_contract_until_real_event_and_approved_gpu_pipeline_ready',
    'required_query_fields':['event_id'],
    'allowed_recommendation_types':['report','alternate_jurisdiction','dismissed','hold','resolved'],
    'empty_state':'real_event_recommendations_not_ready',
    'data_policy':'real_user_entered_data_only',
    'requires_before_enable':['real_event_available','approved_ai_pipeline','gpu_or_cpu_inference_approved'],
    'allowed_current_behavior':'validate_event_id_only_no_gpu_no_product_db_read_or_write',
}
ACTION_LOGS_FILTER_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'empty_action_logs_list_and_filter_contract_until_real_operator_actions_exist',
    'allowed_query_fields':['action_type','event_id','operator_id','created_from','created_to'],
    'allowed_action_types':['report','alternate_jurisdiction','dismissed','hold','resolved'],
    'empty_state':'real_operator_action_logs_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'filter_shape_only_no_product_db_read_or_write',
}
ACTION_LOG_STATISTICS_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'empty_action_log_statistics_contract_until_real_operator_actions_exist',
    'action_type_metrics':['report','alternate_jurisdiction','dismissed','hold','resolved'],
    'empty_state':'real_operator_action_logs_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'return_zero_action_statistics_only_no_product_db_read_or_write',
}
ACTION_LOG_DETAIL_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'empty_action_log_detail_contract_until_real_operator_actions_exist',
    'required_query_fields':['action_log_id'],
    'detail_fields':['id','event_id','operator_id','action_type','action_note','jurisdiction_id','follow_up_at','created_at'],
    'empty_state':'selected_real_action_log_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'validate_action_log_id_only_no_product_db_read_or_write',
}
ACTION_LOG_SAVE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'disabled_action_log_save_contract_until_real_operator_action_flow_ready',
    'required_fields':['event_id','operator_id','action_type','action_note'],
    'optional_fields':['jurisdiction_id','follow_up_at'],
    'allowed_action_types':['report','alternate_jurisdiction','dismissed','hold','resolved'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','operator_selected_real_event'],
    'disabled_reason':'real_operator_action_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_write',
    'data_policy':'real_user_entered_data_only',
}
JURISDICTIONS_FILTER_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'empty_jurisdictions_and_contacts_list_filter_contract_until_real_operator_registration',
    'allowed_query_fields':['jurisdiction_type','region','is_active','name'],
    'allowed_jurisdiction_types':['police','fire','road_management','local_government','other'],
    'allowed_active_values':['true','false'],
    'empty_state':'real_jurisdictions_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'filter_shape_only_no_product_db_read_or_write',
}
JURISDICTION_STATISTICS_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'empty_jurisdiction_statistics_contract_until_real_operator_registration',
    'jurisdiction_type_metrics':['police','fire','road_management','local_government','other'],
    'active_state_metrics':['active','inactive'],
    'empty_state':'real_jurisdictions_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'return_zero_jurisdiction_statistics_only_no_product_db_read_or_write',
}
JURISDICTION_DETAIL_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'empty_jurisdiction_detail_contract_until_real_operator_registration',
    'required_query_fields':['jurisdiction_id'],
    'detail_fields':['id','name','jurisdiction_type','region','address_text','lat','lng','contact_label','phone_ref','priority_order','is_active'],
    'empty_state':'selected_real_jurisdiction_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'validate_jurisdiction_id_only_no_product_db_read_or_write',
}
JURISDICTIONS_SAVE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'disabled_jurisdictions_registration_contract_until_real_operator_flow_ready',
    'required_fields':['name','jurisdiction_type','region','address_text','contact_label','phone_ref'],
    'optional_fields':['priority_order','service_note'],
    'allowed_jurisdiction_types':['police','fire','road_management','local_government','other'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','operator_confirmed_real_jurisdiction'],
    'disabled_reason':'real_jurisdiction_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_write',
    'data_policy':'real_user_entered_data_only',
}
JURISDICTIONS_EDIT_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'deactivates_product_row':False,
    'purpose':'disabled_jurisdictions_edit_and_deactivate_contract_until_real_operator_flow_ready',
    'required_fields':['jurisdiction_id','name','jurisdiction_type','region','address_text','contact_label','phone_ref','is_active'],
    'optional_fields':['priority_order','service_note'],
    'allowed_jurisdiction_types':['police','fire','road_management','local_government','other'],
    'allowed_active_values':['true','false'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','operator_selected_existing_real_jurisdiction'],
    'disabled_reason':'real_jurisdiction_edit_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_update_or_deactivate',
    'data_policy':'real_user_entered_data_only',
}
REPORTS_FILTER_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'empty_reports_list_and_period_filter_contract_until_real_operational_data_exists',
    'allowed_query_fields':['report_type','period_start','period_end','created_by'],
    'allowed_report_types':['daily','weekly','monthly'],
    'empty_state':'real_reports_not_found',
    'summary_metrics':['cctv_count','event_count','action_count','open_event_count','unassigned_jurisdiction_count'],
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'filter_shape_only_no_product_db_read_or_write',
}
OPERATIONAL_SUMMARY_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'empty_operational_summary_contract_until_real_product_db_is_connected',
    'metrics':[
        'registered_cctv_count','active_cctv_count','offline_cctv_count','inactive_cctv_count',
        'event_count','action_count','open_event_count','unassigned_jurisdiction_count'
    ],
    'empty_state':'real_operational_data_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'return_zero_metrics_only_no_product_db_read_or_write',
}
REPORTS_DETAIL_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'empty_report_detail_contract_until_real_operational_reports_exist',
    'required_query_fields':['report_id'],
    'detail_fields':['id','report_type','period_start','period_end','created_by','created_at','summary'],
    'empty_state':'selected_real_report_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'validate_report_id_only_no_product_db_read_or_write',
}
REPORTS_REQUEST_SAVE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'disabled_report_request_contract_until_real_operational_data_ready',
    'required_fields':['report_type','period_start','period_end','created_by'],
    'optional_fields':['report_note'],
    'allowed_report_types':['daily','weekly','monthly'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','real_operational_data_available'],
    'disabled_reason':'real_report_request_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_write',
    'data_policy':'real_user_entered_data_only',
}
REPORT_STATISTICS_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'export_file_created':False,
    'purpose':'empty_report_statistics_contract_until_real_reports_exist',
    'report_type_metrics':['daily','weekly','monthly'],
    'request_state_metrics':['requested','ready','exported'],
    'empty_state':'real_reports_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'return_zero_report_statistics_only_no_product_db_read_or_write_no_file_create',
}
REPORTS_EXPORT_REQUEST_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'export_file_created':False,
    'purpose':'disabled_report_export_request_contract_until_real_report_ready',
    'required_fields':['report_id','export_format','requested_by'],
    'optional_fields':['export_note'],
    'allowed_export_formats':['pdf','csv'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','selected_real_report','approved_report_file_storage_policy'],
    'disabled_reason':'real_report_export_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_read_no_file_create',
    'data_policy':'real_user_entered_data_only',
}
SETTINGS_FILTER_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'empty_operator_settings_list_filter_contract_until_real_operator_preferences_exist',
    'allowed_query_fields':['operator_id','setting_key','scope'],
    'allowed_setting_keys':['map_view','event_notification','video_layout','report_default_period'],
    'allowed_scopes':['personal','team'],
    'empty_state':'real_operator_settings_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'filter_shape_only_no_product_db_read_or_write',
}
SETTINGS_DETAIL_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'reads_product_row':False,
    'purpose':'empty_operator_setting_detail_contract_until_real_operator_preferences_exist',
    'required_query_fields':['setting_id'],
    'detail_fields':['id','operator_id','setting_key','scope','setting_value','updated_at'],
    'empty_state':'selected_real_operator_setting_not_found',
    'data_policy':'real_user_entered_data_only',
    'allowed_current_behavior':'validate_setting_id_only_no_product_db_read_or_write',
}
SETTINGS_SAVE_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'purpose':'disabled_settings_save_contract_until_real_operator_settings_storage_ready',
    'required_fields':['operator_id','setting_key','scope','setting_value'],
    'allowed_setting_keys':['map_view','event_notification','video_layout','report_default_period'],
    'allowed_scopes':['personal','team'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','operator_confirmed_setting_change'],
    'disabled_reason':'real_operator_settings_storage_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_write',
}
SETTINGS_RESET_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'updates_product_row':False,
    'deletes_product_row':False,
    'purpose':'disabled_settings_reset_contract_until_real_operator_settings_storage_ready',
    'required_fields':['operator_id','setting_key','scope','requested_by'],
    'optional_fields':['reset_note'],
    'allowed_setting_keys':['map_view','event_notification','video_layout','report_default_period'],
    'allowed_scopes':['personal','team'],
    'requires_before_enable':['postgresql_postgis_connection','authenticated_operator_context','operator_confirmed_setting_reset'],
    'disabled_reason':'real_operator_settings_reset_not_enabled',
    'allowed_current_behavior':'validate_input_only_no_product_db_update_or_delete',
    'data_policy':'real_user_entered_data_only',
}
PRODUCT_DB_RUNTIME_CONFIG_CONTRACT={
    'env_prefix':'PRODUCT_DB_',
    'required_runtime_env':['PRODUCT_DB_DSN','PRODUCT_DB_SSLMODE','PRODUCT_DB_SCHEMA'],
    'optional_runtime_env':['PRODUCT_DB_CONNECT_TIMEOUT_SECONDS'],
    'local_only_files':['.env.local','harness/runtime_nodes.json'],
    'connection_status':'not_configured_in_git',
    'writes_enabled':False,
    'requires_user_supplied_values':True,
    'allowed_current_behavior':'declare_names_only_no_connection_attempt',
    'approval_required_before_connection':['postgresql_postgis_connection','operator_confirmed_real_data_policy'],
    'data_policy':'real_user_entered_data_only',
}
KAKAO_RUNTIME_CONFIG_CONTRACT={
    'env_prefix':'KAKAO_',
    'required_runtime_env':['KAKAO_JAVASCRIPT_KEY','KAKAO_REST_API_KEY'],
    'optional_runtime_env':['KAKAO_ALLOWED_BROWSER_ORIGINS','KAKAO_LOCAL_TIMEOUT_SECONDS'],
    'local_only_files':['.env.local','harness/runtime_nodes.json'],
    'connection_status':'not_configured_in_git',
    'writes_enabled':False,
    'creates_product_row':False,
    'requires_user_supplied_values':True,
    'allowed_current_behavior':'declare_names_only_no_external_call',
    'approval_required_before_external_call':['kakao_key_values_supplied','allowed_browser_origins_confirmed'],
    'data_policy':'real_user_entered_data_only',
}
KAKAO_GEOCODE_PREVIEW_CONTRACT={
    'writes_enabled':False,
    'creates_product_row':False,
    'external_call_attempted':False,
    'purpose':'validate_address_before_kakao_lookup_only',
    'required_fields':['address_text'],
    'validation_rules':{
        'address_text':'required_text_max_240',
    },
    'approval_required_before_external_call':['kakao_key_values_supplied','allowed_browser_origins_confirmed'],
    'allowed_current_behavior':'validate_input_only_no_external_call',
}
def product_db_runtime_config_contract():
    return dict(PRODUCT_DB_RUNTIME_CONFIG_CONTRACT)
def kakao_runtime_config_contract():
    return dict(KAKAO_RUNTIME_CONFIG_CONTRACT)
def kakao_readiness_payload():
    required_names=KAKAO_RUNTIME_CONFIG_CONTRACT['required_runtime_env']
    required_status=[{'name':name,'present':bool(os.getenv(name))} for name in required_names]
    optional_status=[{'name':name,'present':bool(os.getenv(name))} for name in KAKAO_RUNTIME_CONFIG_CONTRACT['optional_runtime_env']]
    all_required_present=all(item['present'] for item in required_status)
    return {
        'resource':'kakao-readiness',
        'data_policy':'real_user_entered_data_only',
        'required_runtime_env':required_status,
        'optional_runtime_env':optional_status,
        'all_required_present':all_required_present,
        'ready_for_external_call_review':all_required_present,
        'external_call_attempted':False,
        'writes_enabled':False,
        'creates_product_row':False,
        'allowed_current_behavior':'presence_check_only_no_external_call',
        'requires_user_supplied_values':True,
        'next_required_step':'supply_runtime_values_then_run_separate_kakao_connection_check_with_approval',
        'updated_at_kst':kst_now(),
    }
def product_db_readiness_payload():
    required_names=PRODUCT_DB_RUNTIME_CONFIG_CONTRACT['required_runtime_env']
    required_status=[{'name':name,'present':bool(os.getenv(name))} for name in required_names]
    optional_status=[{'name':name,'present':bool(os.getenv(name))} for name in PRODUCT_DB_RUNTIME_CONFIG_CONTRACT['optional_runtime_env']]
    all_required_present=all(item['present'] for item in required_status)
    return {
        'resource':'product-db-readiness',
        'data_policy':'real_user_entered_data_only',
        'required_runtime_env':required_status,
        'optional_runtime_env':optional_status,
        'all_required_present':all_required_present,
        'ready_for_connection_review':all_required_present,
        'connection_attempted':False,
        'writes_enabled':False,
        'creates_product_row':False,
        'allowed_current_behavior':'presence_check_only_no_connection_attempt',
        'requires_user_supplied_values':True,
        'next_required_step':'supply_runtime_values_then_run_separate_connection_check_with_approval',
        'updated_at_kst':kst_now(),
    }
def camera_sender_readiness_payload():
    required_status=[{'name':name,'present':bool(os.getenv(name))} for name in CAMERA_SENDER_READINESS_CONTRACT['required_runtime_env']]
    optional_status=[{'name':name,'present':bool(os.getenv(name))} for name in CAMERA_SENDER_READINESS_CONTRACT['optional_runtime_env']]
    all_required_present=all(item['present'] for item in required_status)
    return {
        'resource':'camera-sender-readiness',
        'data_policy':'real_user_entered_data_only',
        'required_runtime_env':required_status,
        'optional_runtime_env':optional_status,
        'all_required_present':all_required_present,
        'ready_for_sender_review':all_required_present,
        'camera_attempted':False,
        'sender_started':False,
        'network_attempted':False,
        'raw_video_storage_enabled':False,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'allowed_current_behavior':CAMERA_SENDER_READINESS_CONTRACT['allowed_current_behavior'],
        'requires_user_supplied_values':True,
        'next_required_step':'supply_runtime_values_then_run_separate_camera_sender_check_with_approval',
        'updated_at_kst':kst_now(),
    }
def webrtc_signaling_readiness_payload():
    required_status=[{'name':name,'present':bool(os.getenv(name))} for name in WEBRTC_SIGNALING_READINESS_CONTRACT['required_runtime_env']]
    optional_status=[{'name':name,'present':bool(os.getenv(name))} for name in WEBRTC_SIGNALING_READINESS_CONTRACT['optional_runtime_env']]
    all_required_present=all(item['present'] for item in required_status)
    return {
        'resource':'webrtc-signaling-readiness',
        'data_policy':'real_user_entered_data_only',
        'required_runtime_env':required_status,
        'optional_runtime_env':optional_status,
        'all_required_present':all_required_present,
        'ready_for_signaling_review':all_required_present,
        'network_attempted':False,
        'camera_attempted':False,
        'sender_started':False,
        'raw_video_storage_enabled':False,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'allowed_current_behavior':WEBRTC_SIGNALING_READINESS_CONTRACT['allowed_current_behavior'],
        'requires_user_supplied_values':True,
        'next_required_step':'supply_runtime_values_then_run_separate_private_signaling_check_with_approval',
        'updated_at_kst':kst_now(),
    }
def live_view_quality_gate_payload():
    return {
        'resource':'live-view-quality-gate',
        'items':[],
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'network_attempted':False,
        'camera_attempted':False,
        'sender_started':False,
        'gpu_attempted':False,
        'raw_video_storage_enabled':False,
        'quality_gate_contract':LIVE_VIEW_QUALITY_GATE_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }

def video_pipeline_readiness_payload():
    required=['CPU_PIPELINE_INGEST_TOKEN','WEBRTC_SIGNALING_URL','CAMERA_SENDER_WEBRTC_ROOM_ID','GPU_WEBRTC_INGEST_URL']
    optional=['GPU_NODE_ID','CAMERA_SENDER_NODE_ID','CAMERA_SENDER_SOURCE_REF','CAMERA_SENDER_TRANSPORT','WEBRTC_STUN_URLS','WEBRTC_TURN_URLS']
    return {
        'resource':'camera-gpu-cpu-video-pipeline',
        'transport_primary':'webrtc',
        'debug_fallback':'mjpeg',
        'debug_fallback_enabled_by_default':False,
        'legacy_jpeg_ingest_enabled':False,
        'websocket_or_polling_signaling_ready':True,
        'flow':['camera_notebook_sender_webrtc','gpu_webrtc_overlay_processor','cpu_dashboard_webrtc_overlay_view'],
        'required_runtime_env':[{'name':name,'present':bool(os.getenv(name))} for name in required],
        'optional_runtime_env':[{'name':name,'present':bool(os.getenv(name))} for name in optional],
        'requires_before_gpu_open':required,
        'camera_attempted':False,
        'gpu_server_started':False,
        'network_attempted':False,
        'raw_video_storage_enabled':False,
        'writes_product_db':False,
        'latest_overlay':latest_overlay_payload(),
        'latest_webrtc_session':latest_webrtc_overlay_session_payload(),
        'webrtc_signal_post_endpoint':'/api/webrtc/signal',
        'webrtc_signal_poll_endpoint':'/api/webrtc/poll?room_id=1&role=gpu_worker',
        'download_sender_path':'/downloads/camera-sender.py',
        'gpu_worker_script':'tools/gpu_overlay_worker/abc_gpu_overlay_worker.py',
        'camera_to_gpu_endpoint':'/api/webrtc/camera-offer',
        'gpu_to_cpu_endpoint':'/api/pipeline/webrtc-overlay-session',
        'gpu_to_dashboard_endpoint':'/api/webrtc/dashboard-offer',
        'legacy_jpeg_ingest_endpoint':'/api/gpu/frame',
        'allowed_current_behavior':'webrtc_final_structure_ready_no_gpu_server_start_no_camera_open',
        'next_required_step':'open_gpu_server_then_run_webrtc_signaling_and_real_camera_sender',
        'updated_at_kst':kst_now(),
    }

def load_webrtc_signaling_messages():
    if not WEBRTC_SIGNALING_PATH.exists():
        return {'resource':'webrtc-signaling-messages','items':[],'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    try:
        data=json.loads(WEBRTC_SIGNALING_PATH.read_text())
        data.setdefault('resource','webrtc-signaling-messages')
        data.setdefault('items',[])
        data.setdefault('raw_video_storage_enabled',False)
        return data
    except Exception as exc:
        return {'resource':'webrtc-signaling-messages','items':[],'error':str(exc),'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}

def save_webrtc_signaling_messages(data):
    WEBRTC_SIGNALING_PATH.parent.mkdir(parents=True, exist_ok=True)
    data['updated_at_kst']=kst_now()
    data['raw_video_storage_enabled']=False
    WEBRTC_SIGNALING_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def forward_camera_offer_to_gpu(offer):
    """CPU public ingress for notebook camera offers; forwards metadata-only WebRTC offer to GPU worker."""
    target=os.getenv('GPU_CAMERA_OFFER_FORWARD_URL','http://127.0.0.1:8775/api/webrtc/camera-offer')
    if not target.startswith(('http://','https://')):
        return {'accepted':False,'transport':'webrtc','error':'invalid_gpu_camera_offer_forward_url','raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    body=json.dumps(offer, ensure_ascii=False).encode('utf-8')
    req=urllib.request.Request(target, data=body, method='POST')
    req.add_header('Content-Type','application/json; charset=utf-8')
    try:
        with urllib.request.urlopen(req, timeout=float(os.getenv('GPU_CAMERA_OFFER_FORWARD_TIMEOUT','3'))) as res:
            response_body=res.read().decode('utf-8')
        try:
            payload=json.loads(response_body)
        except json.JSONDecodeError:
            payload={'accepted':True,'response_text':response_body[:300]}
        return {'accepted':bool(payload.get('accepted', True)),'transport':'webrtc','forward_url_configured':True,'forward_target':'gpu_worker_camera_offer','forward_result':payload,'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    except urllib.error.HTTPError as exc:
        detail=exc.read().decode('utf-8', errors='replace')[:500]
        return {'accepted':False,'transport':'webrtc','error':'gpu_camera_offer_http_error','status':exc.code,'detail':detail,'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    except Exception as exc:
        return {'accepted':False,'transport':'webrtc','error':'gpu_camera_offer_forward_failed','detail':str(exc)[:300],'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}


def accept_live_frame_packet(frame_packet):
    """Keep only the newest sender JPEG in memory for the dashboard stream; never write raw video to disk."""
    global LATEST_LIVE_FRAME_PACKET
    if not isinstance(frame_packet, dict):
        return {'accepted':False,'error':'frame_packet_object_required','raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    encoded=str(frame_packet.get('jpeg_base64') or '')
    if not encoded:
        return {'accepted':False,'error':'jpeg_base64_required','raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    normalized={
        'camera_id':str(frame_packet.get('camera_id') or '')[:120],
        'frame_id':str(frame_packet.get('frame_id') or '')[:160],
        'source_node_id':str(frame_packet.get('source_node_id') or '')[:120],
        'jpeg_base64':encoded,
        'metrics':frame_packet.get('metrics') if isinstance(frame_packet.get('metrics'),dict) else {},
        'accepted_at_epoch_ms':int(time.time()*1000),
        'accepted_at_kst':kst_now(),
        'raw_video_storage_enabled':False,
    }
    with LIVE_FRAME_LOCK:
        LATEST_LIVE_FRAME_PACKET=normalized
    return {'accepted':True,'resource':'live-video-frame','frame_id':normalized['frame_id'],'camera_id':normalized['camera_id'],'raw_video_storage_enabled':False,'updated_at_kst':normalized['accepted_at_kst']}

def latest_live_frame_for_stream(camera_id=''):
    with LIVE_FRAME_LOCK:
        frame=dict(LATEST_LIVE_FRAME_PACKET or {})
    if not frame:
        return None, None
    if camera_id and str(frame.get('camera_id') or '') != str(camera_id):
        return None, frame
    encoded=str(frame.get('jpeg_base64') or '')
    if not encoded:
        return None, frame
    try:
        data=base64.b64decode(encoded, validate=False)
    except Exception:
        return None, frame
    return (data if data else None), frame

def live_video_stats_payload():
    with LIVE_FRAME_LOCK:
        latest=dict(LATEST_LIVE_FRAME_PACKET or {})
    age=None
    if latest.get('accepted_at_epoch_ms'):
        age=max(0.0, time.time()-(float(latest.get('accepted_at_epoch_ms'))/1000.0))
    return {'resource':'live-video-frame','has_live_frame':bool(latest),'latest':{k:latest.get(k) for k in ['camera_id','frame_id','source_node_id','metrics','accepted_at_kst','raw_video_storage_enabled']} if latest else None,'live_frame_age_seconds':age,'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}

GPU_RELAY_PENDING=queue.Queue(maxsize=4)
GPU_RELAY_STATS={'sent':0,'dropped':0,'last_error':'','started':False}
GPU_RELAY_LOCK=threading.Lock()


def _gpu_relay_worker():
    """서울→GPU 프레임 중계 전용 스레드 (keep-alive 지속 연결).

    수신 핸들러 안에서 동기로 중계하면 센더의 push 응답이 원거리 GPU 왕복에
    묶여 대시보드 표시 fps까지 무너진다. 저장은 즉시, 중계는 이 큐가 흡수하고
    밀리면 오래된 프레임부터 버린다.
    """
    conn=None; conn_key=None
    while True:
        packet=GPU_RELAY_PENDING.get()
        target=os.getenv('GPU_FRAME_FORWARD_URL','')
        if not target.startswith(('http://','https://')):
            continue
        parts=urllib.parse.urlsplit(target)
        key=(parts.scheme, parts.hostname, parts.port)
        body=json.dumps(packet, ensure_ascii=False).encode('utf-8')
        for attempt in range(2):
            try:
                if conn is None or conn_key!=key:
                    try:
                        if conn is not None: conn.close()
                    except Exception: pass
                    cls=http.client.HTTPSConnection if parts.scheme=='https' else http.client.HTTPConnection
                    conn=cls(parts.hostname, parts.port or (443 if parts.scheme=='https' else 80), timeout=3.0)
                    conn_key=key
                conn.request('POST', parts.path or '/', body=body, headers={'Content-Type':'application/json; charset=utf-8','Connection':'keep-alive'})
                res=conn.getresponse(); res.read()
                GPU_RELAY_STATS['sent']+=1
                break
            except Exception as exc:
                try:
                    if conn is not None: conn.close()
                except Exception: pass
                conn=None
                GPU_RELAY_STATS['last_error']=str(exc)[:200]


def _ensure_gpu_relay_workers():
    with GPU_RELAY_LOCK:
        if GPU_RELAY_STATS['started']:
            return
        GPU_RELAY_STATS['started']=True
        for _ in range(int(os.getenv('GPU_RELAY_WORKERS','3'))):
            threading.Thread(target=_gpu_relay_worker, daemon=True).start()


def forward_gpu_frame_to_worker(frame_packet):
    """CPU public frame ingress for the notebook; updates live dashboard memory, then queues GPU relay without blocking the sender."""
    live_result=accept_live_frame_packet(frame_packet)
    if not live_result.get('accepted'):
        return live_result
    target=os.getenv('GPU_FRAME_FORWARD_URL','http://127.0.0.1:8775/api/gpu/frame')
    if not target.startswith(('http://','https://')):
        return {'accepted':False,'error':'invalid_gpu_frame_forward_url','raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    _ensure_gpu_relay_workers()
    try:
        GPU_RELAY_PENDING.put_nowait(frame_packet)
    except queue.Full:
        try:
            GPU_RELAY_PENDING.get_nowait()
            GPU_RELAY_STATS['dropped']+=1
        except queue.Empty:
            pass
        try:
            GPU_RELAY_PENDING.put_nowait(frame_packet)
        except queue.Full:
            GPU_RELAY_STATS['dropped']+=1
    return {'accepted':True,'forward_target':'gpu_worker_frame','live_frame':live_result,
        'forward_result':{'accepted':True,'queued_async':True,'relay_sent':GPU_RELAY_STATS['sent'],'relay_dropped':GPU_RELAY_STATS['dropped'],'relay_last_error':GPU_RELAY_STATS['last_error']},
        'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}

def accept_webrtc_signal(params):
    room_id=str(params.get('room_id') or params.get('camera_id') or '').strip()[:120]
    role=str(params.get('role') or '').strip()[:80]
    message_type=str(params.get('message_type') or params.get('type') or '').strip()[:80]
    allowed_roles={'camera_sender','gpu_worker','dashboard_viewer'}
    allowed_types={'offer','answer','candidate','status','bye'}
    if not room_id or role not in allowed_roles or message_type not in allowed_types:
        return {'accepted':False,'error':'invalid_webrtc_signal_fields','allowed_roles':sorted(allowed_roles),'allowed_message_types':sorted(allowed_types),'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    item={
        'id':str(uuid.uuid4()),
        'room_id':room_id,
        'role':role,
        'message_type':message_type,
        'sdp':str(params.get('sdp') or '')[:200000],
        'candidate':params.get('candidate') if isinstance(params.get('candidate'),dict) else None,
        'target_role':str(params.get('target_role') or '')[:80],
        'created_at_kst':kst_now(),
        'raw_video_storage_enabled':False,
    }
    data=load_webrtc_signaling_messages()
    data['items']=[item]+[x for x in data.get('items',[]) if isinstance(x,dict)][:199]
    save_webrtc_signaling_messages(data)
    return {'accepted':True,'resource':'webrtc-signal','signal':item,'raw_video_storage_enabled':False,'updated_at_kst':item['created_at_kst']}

def poll_webrtc_signal(query):
    room_id=str(query.get('room_id') or query.get('camera_id') or '').strip()[:120]
    role=str(query.get('role') or '').strip()[:80]
    since_id=str(query.get('since_id') or '').strip()
    data=load_webrtc_signaling_messages()
    messages=[]
    seen_since=not bool(since_id)
    for item in reversed([x for x in data.get('items',[]) if isinstance(x,dict)]):
        if item.get('id')==since_id:
            seen_since=True
            continue
        if not seen_since:
            continue
        if room_id and item.get('room_id')!=room_id:
            continue
        if role and item.get('role')==role:
            continue
        target=item.get('target_role') or ''
        if target and role and target!=role:
            continue
        messages.append(item)
    return {'resource':'webrtc-signal-poll','room_id':room_id,'role':role,'has_messages':bool(messages),'messages':messages[-20:],'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}


def _overlay_packet_error(field, message):
    return {'field':field,'message':message}

def validate_overlay_packet(packet):
    errors=[]
    if not isinstance(packet, dict):
        return [_overlay_packet_error('packet','JSON object is required')]
    for field in ['camera_id','frame_id','source_node_id','gpu_node_id']:
        value=str(packet.get(field,'')).strip()
        if not value:
            errors.append(_overlay_packet_error(field,'required'))
        elif len(value)>160:
            errors.append(_overlay_packet_error(field,'too_long'))
    # overlay_jpeg_base64는 선택: HLS 소스는 좌표만 보내고 브라우저가 영상 위에 그린다.
    ov=str(packet.get('overlay_jpeg_base64','') or '')
    if len(ov)>2000000:
        errors.append(_overlay_packet_error('overlay_jpeg_base64','too_long'))
    metrics=packet.get('metrics') or {}
    if not isinstance(metrics, dict):
        errors.append(_overlay_packet_error('metrics','object required'))
    return errors

def accept_overlay_packet(packet, expected_token=None, provided_token=None):
    global LATEST_OVERLAY_PACKET
    trusted_gpu_source = expected_token == '__trusted_gpu_source__'
    expected_token = expected_token if expected_token is not None else os.getenv('CPU_PIPELINE_INGEST_TOKEN','')
    if trusted_gpu_source:
        expected_token = os.getenv('CPU_PIPELINE_INGEST_TOKEN','') or '__trusted_gpu_source__'
        provided_token = expected_token
    if expected_token and provided_token != expected_token:
        return {'accepted':False,'errors':[{'field':'authorization','message':'invalid token'}],'writes_product_db':False,'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    if not expected_token:
        return {'accepted':False,'needs_user_action':True,'blocked_item':'CPU_PIPELINE_INGEST_TOKEN','errors':[{'field':'CPU_PIPELINE_INGEST_TOKEN','message':'required before GPU overlay ingest'}],'writes_product_db':False,'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    errors=validate_overlay_packet(packet)
    if errors:
        return {'accepted':False,'errors':errors,'writes_product_db':False,'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    normalized=dict(packet)
    normalized['accepted_at_kst']=kst_now()
    normalized['raw_video_storage_enabled']=False
    LATEST_OVERLAY_PACKET=normalized
    # 카메라별 경량 박스 캐시 (이미지 제외 좌표만) — 대시보드 고빈도 폴링용
    try:
        cam_key=str(packet.get('camera_id') or '')
        if cam_key:
            OVERLAY_BOXES_BY_CAMERA[cam_key]={
                'detections':[{k:d.get(k) for k in ('label','display_label','project_event_type','confidence','bbox_xyxy','event_eligible','stationary_seconds','in_analysis_roi','near_field')} for d in ((packet.get('analysis') or {}).get('detections') or [])[:20]],
                'metrics':dict(packet.get('metrics') or {}),
                'frame_id':str(packet.get('frame_id') or ''),
                'epoch_ms':int(time.time()*1000),
            }
            if len(OVERLAY_BOXES_BY_CAMERA)>200:
                oldest=min(OVERLAY_BOXES_BY_CAMERA, key=lambda k: OVERLAY_BOXES_BY_CAMERA[k]['epoch_ms'])
                OVERLAY_BOXES_BY_CAMERA.pop(oldest, None)
            # 카메라별 번인 오버레이 프레임(bytes) 저장 — 재송출(MJPEG)용, 최신 1장만 휘발
            enc=str(packet.get('overlay_jpeg_base64') or '')
            if enc:
                try:
                    fb=base64.b64decode(enc, validate=False)
                except Exception:
                    fb=b''
                if fb:
                    OVERLAY_FRAME_BY_CAMERA[cam_key]={'data':fb,'frame_id':str(packet.get('frame_id') or ''),'epoch_ms':int(time.time()*1000)}
                    if len(OVERLAY_FRAME_BY_CAMERA)>60:
                        old=min(OVERLAY_FRAME_BY_CAMERA, key=lambda k: OVERLAY_FRAME_BY_CAMERA[k]['epoch_ms'])
                        OVERLAY_FRAME_BY_CAMERA.pop(old, None)
                    # HLS(gpu-hls-pull) 소스는 세그먼트 버스트로 도착 → 재생버퍼에 순서대로 적재(서빙에서 일정속도로 뽑음)
                    _src=str(packet.get('source_node_id') or '')
                    OVERLAY_SOURCE[cam_key]=_src
                    if _src=='gpu-hls-pull':
                        _po=OVERLAY_PLAYOUT.setdefault(cam_key,{'frames':collections.deque(maxlen=240),'counter':0})
                        # 프레임 시퀀스(frame_id='hls-<cam>-<seq>')로 정렬 → forward-workers>1 재정렬에도 순서 보존
                        _fid=str(packet.get('frame_id') or '')
                        try: _idx=int(_fid.rsplit('-',1)[-1])
                        except Exception: _po['counter']+=1; _idx=_po['counter']
                        _po['frames'].append({'idx':_idx,'data':fb})
    except Exception:
        pass
    now_s=time.time()
    # 디스크 쓰기 스로틀(디버그용 파일 — 초당 1회면 충분)
    if now_s - _LAST_OVERLAY_DISK_WRITE[0] >= _OVERLAY_DISK_WRITE_INTERVAL:
        _LAST_OVERLAY_DISK_WRITE[0]=now_s
        try:
            LATEST_OVERLAY_PACKET_PATH.parent.mkdir(parents=True, exist_ok=True)
            LATEST_OVERLAY_PACKET_PATH.write_text(json.dumps(normalized, ensure_ascii=False))
        except Exception:
            pass
    # 이벤트 판정(DB질의+Supabase)은 카메라별 스로틀 — 매 프레임(30fps) DB 질의 방지
    cam_k=str(packet.get('camera_id') or '')
    if now_s - _LAST_EVENT_CHECK_BY_CAMERA.get(cam_k, 0.0) >= _EVENT_CHECK_MIN_INTERVAL:
        _LAST_EVENT_CHECK_BY_CAMERA[cam_k]=now_s
        event_result=persist_overlay_detections_as_events(normalized)
    else:
        event_result={'created_count':0,'reason':'throttled'}
    phone_pico_alerts=queue_phone_detection_pico_alerts(normalized)
    return {'accepted':True,'errors':[],'writes_product_db':bool(event_result.get('created_count')),'raw_video_storage_enabled':False,'latest':normalized,'event_persistence':event_result,'phone_pico_alerts':phone_pico_alerts,'updated_at_kst':normalized['accepted_at_kst']}

def _vlm_enrich_event_async(event_id, event_type, frame_bytes, camera_label=''):
    """이벤트 확정 프레임을 VLM(Gemini)로 분석 → 결과를 이벤트 data_json에 첨부(비동기). 실패는 무시."""
    def _run():
        try:
            import vlm_enrich
            if not vlm_enrich.enabled():
                return
            res = vlm_enrich.analyze_event_frame(event_type, frame_bytes, camera_label or '')
            if not res:
                return
            c = operator_db_conn()
            try:
                row = c.execute("SELECT data_json FROM operator_records WHERE id=?", (event_id,)).fetchone()
                if row:
                    d = json.loads(row['data_json'] or '{}')
                    d['vlm'] = res
                    c.execute("UPDATE operator_records SET data_json=?, updated_at_kst=? WHERE id=?", (json.dumps(d, ensure_ascii=False), kst_now(), event_id))
                    c.commit()
            finally:
                c.close()
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


def persist_overlay_detections_as_events(packet):
    analysis=packet.get('analysis') or {}
    detections=analysis.get('detections') or []
    if not detections:
        return {'created_count':0,'reason':'no_detections'}
    try:
        min_confidence=float(os.getenv('EVENT_MIN_CONFIDENCE','0.5'))
        dedup_window=int(os.getenv('EVENT_DEDUP_WINDOW_SECONDS','300'))
        conn=operator_db_conn()
        now=kst_now(); created=[]; supabase_payloads=[]; pico_alerts=[]
        suppressed={'low_confidence':0,'duplicate':0}
        camera_id=str(packet.get('camera_id') or '')
        frame_id=str(packet.get('frame_id') or '')
        metrics=packet.get('metrics') or {}
        # 이벤트 위치 = 카메라 설치 지점 (지도 표시·반경 질의용)
        cam=next((c for c in operator_list('cctv') if flat_camera_id(c)==camera_id), None) if camera_id else None
        cam_lat=cam.get('lat') if cam else None
        cam_lng=cam.get('lng') if cam else None
        cam_addr=(cam.get('address_text') or None) if cam else None
        # 중복 억제: 같은 카메라·같은 유형은 dedup_window 안에 1건만
        cutoff=(datetime.datetime.now(KST)-datetime.timedelta(seconds=dedup_window)).strftime('%Y-%m-%d %H:%M:%S KST')
        recent_types=set()
        if camera_id:
            for row in conn.execute("SELECT data_json FROM operator_records WHERE kind='event' AND created_at_kst>=?", (cutoff,)):
                try:
                    rd=json.loads(row['data_json'] or '{}')
                except Exception:
                    continue
                if str(rd.get('camera_id') or '')==camera_id:
                    recent_types.add(str(rd.get('event_type') or 'other'))
        for det in detections[:10]:
            label=str(det.get('label') or 'object')
            display_label=str(det.get('display_label') or label)
            event_type=str(det.get('project_event_type') or 'other')
            if event_type=='accident_candidate':
                event_type='accident'
            if event_type not in {'accident','pothole','animal_dead','animal_appearance','obstacle','other'}:
                event_type='other'
            if det.get('event_eligible') is False:
                suppressed['moving_object']=suppressed.get('moving_object',0)+1
                continue  # 이동 중인 차량·사람 — 박스 표시 대상일 뿐 이벤트 아님
            conf=det.get('confidence')
            if conf is not None:
                try:
                    if float(conf)<min_confidence:
                        suppressed['low_confidence']+=1
                        continue
                except (TypeError, ValueError):
                    pass
            alert_kind=pico_detection_alert_kind(event_type, det)
            if event_type in recent_types:
                suppressed['duplicate']+=1
                if alert_kind:
                    pico_payload=pico_alert_payload(alert_kind, camera_id, '', event_type, det, frame_id)
                    pico_alerts.append({'event_id':'','kind':alert_kind,'duplicate_event_suppressed':True,**queue_pico_alert(pico_payload)})
                continue
            recent_types.add(event_type)  # 같은 패킷 안의 중복도 1건으로
            event_id=str(uuid.uuid4())
            title=f'AI 감지: {display_label}'
            event_id=str(uuid.uuid4())
            data={'title':title,'event_type':event_type,'source_model_label':label,'display_label':display_label,'event_status':'open','camera_id':camera_id,'frame_id':frame_id,'confidence':conf,'bbox_xyxy':det.get('bbox_xyxy'),'metrics':metrics,'gpu_node_id':packet.get('gpu_node_id'),'raw_video_storage_enabled':False}
            conn.execute('INSERT INTO operator_records (id,kind,title,status,lat,lng,address_text,data_json,created_at_kst,updated_at_kst) VALUES (?,?,?,?,?,?,?,?,?,?)', (event_id,'event',title,'open',cam_lat,cam_lng,cam_addr,json.dumps(data,ensure_ascii=False),now,now))
            created.append(event_id)
            # 이벤트 스틸 1장 저장 + VLM 지능화(비동기). 실패해도 이벤트엔 영향 없음.
            try:
                _ent = OVERLAY_FRAME_BY_CAMERA.get(camera_id) if camera_id else None
                if _ent and _ent.get('data'):
                    import event_frames as _ef
                    if _ef.save(event_id, _ent['data']):
                        data['event_frame_saved'] = True
                        conn.execute('UPDATE operator_records SET data_json=? WHERE id=?', (json.dumps(data, ensure_ascii=False), event_id))
                    _vlm_enrich_event_async(event_id, event_type, _ent['data'], (cam.get('title') if cam else camera_id))
            except Exception:
                pass
            supabase_payloads.append(road_event_payload_from_record(event_id, data, occurred_at_kst=now, lat=cam_lat, lng=cam_lng))
            if alert_kind:
                pico_payload=pico_alert_payload(alert_kind, camera_id, event_id, event_type, det, frame_id)
                pico_alerts.append({'event_id':event_id,'kind':alert_kind,**queue_pico_alert(pico_payload)})
        conn.commit(); conn.close()
        supabase_sync=sync_road_events_to_product_db(supabase_payloads)
        return {'created_count':len(created),'event_ids':created,'suppressed':suppressed,
            'dedup_window_seconds':dedup_window,'min_confidence':min_confidence,
            'event_position_source':'camera_location' if cam_lat is not None else 'none',
            'storage':'local_operator_records','supabase_road_events_synced':bool(supabase_sync.get('synced')),'supabase_sync':supabase_sync,'pico_alerts':pico_alerts,'raw_video_storage_enabled':False}
    except Exception as exc:
        return {'created_count':0,'error':str(exc)[:240],'raw_video_storage_enabled':False}


def target_frame_policy():
    return {
        'camera_capture_target_fps': 30,
        'live_video_target_fps': 25,
        'analysis_overlay_target_fps': 15,
        'event_overlay_policy': 'project_target_events_only',
        'raw_video_storage_enabled': False,
    }



ANALYZING_FRESH_MS=int(os.getenv('ANALYZING_FRESH_MS','6000'))


def analyzing_camera_ids():
    """최근 분석 메타데이터가 도착한 카메라 = GPU 분석 대상.
    (영상은 팟이 직접 서빙하므로 CPU엔 프레임이 아닌 메타데이터만 오지만, 분석 여부는 이걸로 판별)"""
    now_ms=int(time.time()*1000)
    ids={cid for cid,v in OVERLAY_BOXES_BY_CAMERA.items() if now_ms-v.get('epoch_ms',0) < ANALYZING_FRESH_MS}
    # 구경로(프레임 포함 전송) 호환
    ids|={cid for cid,v in OVERLAY_FRAME_BY_CAMERA.items() if now_ms-v.get('epoch_ms',0) < ANALYZING_FRESH_MS}
    return ids


def latest_overlay_frame_for_stream(camera_id=''):
    payload=latest_overlay_payload()
    cam_key=str(camera_id or '')
    now_ms=int(time.time()*1000)
    # 카메라별 번인 프레임 우선 (재송출용)
    entry=OVERLAY_FRAME_BY_CAMERA.get(cam_key) if cam_key else None
    if entry and entry.get('data') and now_ms-entry.get('epoch_ms',0) < ANALYZING_FRESH_MS:
        return entry['data'], payload
    # 폴백: 단일 최신 패킷 (카메라 미지정/센더 경로)
    frame=payload.get('latest') or {}
    if not payload.get('has_overlay_frame') or not isinstance(frame, dict):
        return None, payload
    if cam_key and str(frame.get('camera_id') or '') != cam_key:
        return None, payload
    encoded=str(frame.get('overlay_jpeg_base64') or '')
    if not encoded:
        return None, payload
    try:
        data=base64.b64decode(encoded, validate=False)
    except Exception:
        return None, payload
    if not data:
        return None, payload
    return data, payload

def latest_overlay_payload():
    latest=LATEST_OVERLAY_PACKET
    if latest is None and LATEST_OVERLAY_PACKET_PATH.exists():
        try:
            latest=json.loads(LATEST_OVERLAY_PACKET_PATH.read_text())
        except Exception:
            latest=None
    overlay_age=kst_age_seconds((latest or {}).get('accepted_at_kst') if isinstance(latest, dict) else None)
    overlay_fresh=overlay_age is not None and overlay_age<=15
    return {
        'resource':'dashboard-overlay-latest',
        'has_overlay_frame':bool(latest) and overlay_fresh,
        'overlay_fresh':overlay_fresh,
        'overlay_age_seconds':overlay_age,
        'latest':latest if overlay_fresh else None,
        'stale_latest':latest if latest and not overlay_fresh else None,
        'writes_product_db':False,
        'raw_video_storage_enabled':False,
        'target_frame_policy':target_frame_policy(),
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }

def validate_webrtc_overlay_session(session):
    errors=[]
    if not isinstance(session, dict):
        return [{'field':'session','message':'JSON object is required'}]
    for field in ['camera_id','room_id','gpu_node_id']:
        value=str(session.get(field,'')).strip()
        if not value:
            errors.append({'field':field,'message':'required'})
        elif len(value)>240:
            errors.append({'field':field,'message':'too_long'})
    dashboard_view_url=str(session.get('dashboard_view_url','')).strip()
    if dashboard_view_url and len(dashboard_view_url)>240:
        errors.append({'field':'dashboard_view_url','message':'too_long'})
    metrics=session.get('metrics') or {}
    if metrics and not isinstance(metrics, dict):
        errors.append({'field':'metrics','message':'object required'})
    return errors

def _approved_gpu_ingest_ips():
    return {ip.strip() for ip in os.getenv('APPROVED_GPU_INGEST_IPS', '44.203.52.57').split(',') if ip.strip()}


def accept_webrtc_overlay_session(session, expected_token=None, provided_token=None):
    global LATEST_WEBRTC_OVERLAY_SESSION
    trusted_gpu_source = expected_token == '__trusted_gpu_source__'
    expected_token = expected_token if expected_token is not None else os.getenv('CPU_PIPELINE_INGEST_TOKEN','')
    if trusted_gpu_source:
        expected_token = os.getenv('CPU_PIPELINE_INGEST_TOKEN','') or '__trusted_gpu_source__'
        provided_token = expected_token
    if expected_token and provided_token != expected_token:
        return {'accepted':False,'transport':'webrtc','errors':[{'field':'authorization','message':'invalid token'}],'writes_product_db':False,'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    if not expected_token:
        return {'accepted':False,'transport':'webrtc','needs_user_action':True,'blocked_item':'CPU_PIPELINE_INGEST_TOKEN','errors':[{'field':'CPU_PIPELINE_INGEST_TOKEN','message':'required before WebRTC overlay session ingest'}],'writes_product_db':False,'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    errors=validate_webrtc_overlay_session(session)
    if errors and trusted_gpu_source and isinstance(session, dict):
        session = dict(session)
        session.setdefault('camera_id', session.get('room_id') or session.get('camera') or '1')
        session.setdefault('room_id', session.get('camera_id') or '1')
        session.setdefault('gpu_node_id', session.get('node_id') or session.get('source_node_id') or 'approved-gpu')
        session.setdefault('dashboard_view_url', '')
        errors=validate_webrtc_overlay_session(session)
    if errors:
        return {'accepted':False,'transport':'webrtc','errors':errors,'writes_product_db':False,'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}
    normalized=dict(session)
    normalized['transport']='webrtc'
    normalized['accepted_at_kst']=kst_now()
    normalized['raw_video_storage_enabled']=False
    normalized['writes_product_db']=False
    LATEST_WEBRTC_OVERLAY_SESSION=normalized
    return {'accepted':True,'transport':'webrtc','errors':[],'writes_product_db':False,'raw_video_storage_enabled':False,'latest':normalized,'updated_at_kst':normalized['accepted_at_kst']}

def latest_webrtc_overlay_session_payload():
    latest=LATEST_WEBRTC_OVERLAY_SESSION
    return {
        'resource':'dashboard-webrtc-overlay-session-latest',
        'transport':'webrtc',
        'has_session':bool(latest),
        'latest':latest,
        'writes_product_db':False,
        'raw_video_storage_enabled':False,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def _parse_float_metric(value, field, errors, minimum=None, maximum=None):
    try:
        parsed=float(str(value).strip())
    except (TypeError, ValueError):
        errors.append({'field':field,'message':'숫자 값이 필요합니다.'})
        return None
    if minimum is not None and parsed<minimum:
        errors.append({'field':field,'message':f'{minimum:g} 이상이어야 합니다.'})
    if maximum is not None and parsed>maximum:
        errors.append({'field':field,'message':f'{maximum:g} 이하여야 합니다.'})
    return parsed
def _parse_int_metric(value, field, errors, minimum=None, maximum=None):
    try:
        parsed=int(str(value).strip())
    except (TypeError, ValueError):
        errors.append({'field':field,'message':'정수 값이 필요합니다.'})
        return None
    if minimum is not None and parsed<minimum:
        errors.append({'field':field,'message':f'{minimum:g} 이상이어야 합니다.'})
    if maximum is not None and parsed>maximum:
        errors.append({'field':field,'message':f'{maximum:g} 이하여야 합니다.'})
    return parsed
def validate_live_view_quality_evidence_preview(form):
    camera_id=str(form.get('camera_id','')).strip()
    observed_resolution=str(form.get('observed_resolution','')).strip().lower().replace('×','x')
    errors=[]
    if not camera_id:
        errors.append({'field':'camera_id','message':'품질 확인 대상 CCTV 선택이 필요합니다.'})
    elif len(camera_id)>120:
        errors.append({'field':'camera_id','message':'CCTV 식별자는 120자 이하여야 합니다.'})
    if observed_resolution != LIVE_VIEW_QUALITY_EVIDENCE_PREVIEW_CONTRACT['expected_resolution']:
        errors.append({'field':'observed_resolution','message':'해상도는 1920x1080이어야 합니다.'})
    observed_fps=_parse_float_metric(form.get('observed_fps',''), 'observed_fps', errors, minimum=LIVE_VIEW_QUALITY_EVIDENCE_PREVIEW_CONTRACT['minimum_observed_fps'])
    duplicate_frames=_parse_int_metric(form.get('duplicate_frames',''), 'duplicate_frames', errors, minimum=0, maximum=LIVE_VIEW_QUALITY_EVIDENCE_PREVIEW_CONTRACT['duplicate_frame_target'])
    latency_ms=_parse_float_metric(form.get('latency_ms',''), 'latency_ms', errors, minimum=0, maximum=LIVE_VIEW_QUALITY_EVIDENCE_PREVIEW_CONTRACT['latency_target_ms'])
    check_rounds=_parse_int_metric(form.get('check_rounds',''), 'check_rounds', errors, minimum=LIVE_VIEW_QUALITY_EVIDENCE_PREVIEW_CONTRACT['minimum_check_rounds'])
    return {
        'resource':'live-view-quality-evidence-preview',
        'items':[],
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'network_attempted':False,
        'camera_attempted':False,
        'sender_started':False,
        'gpu_attempted':False,
        'raw_video_storage_enabled':False,
        'real_gate_passed':False,
        'valid':not errors,
        'errors':errors,
        'normalized':{
            'camera_id':camera_id,
            'observed_resolution':observed_resolution,
            'observed_fps':observed_fps,
            'duplicate_frames':duplicate_frames,
            'latency_ms':latency_ms,
            'check_rounds':check_rounds,
        },
        'gate_status':'blocked_until_real_camera_gate_approved' if not errors else 'blocked_until_required_inputs',
        'requires_before_enable':LIVE_VIEW_QUALITY_EVIDENCE_PREVIEW_CONTRACT['requires_before_enable'],
        'disabled_reason':LIVE_VIEW_QUALITY_EVIDENCE_PREVIEW_CONTRACT['disabled_reason'],
        'preview_contract':LIVE_VIEW_QUALITY_EVIDENCE_PREVIEW_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_event_clip_request_save(form):
    normalized={}
    errors=[]
    text_limits={'event_id':120,'camera_id':120,'requested_by':120,'request_note':240}
    labels={'event_id':'이벤트 식별자','camera_id':'CCTV 식별자','requested_by':'요청자','clip_window_seconds':'클립 요청 범위','request_note':'요청 메모'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in EVENT_CLIP_REQUEST_SAVE_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}은 {limit}자 이하여야 합니다.'})
    raw_window=str(form.get('clip_window_seconds','')).strip()
    normalized['clip_window_seconds']=raw_window
    try:
        parsed_window=int(raw_window)
    except (TypeError, ValueError):
        parsed_window=None
        errors.append({'field':'clip_window_seconds','message':'클립 요청 범위는 초 단위 정수여야 합니다.'})
    if parsed_window is not None and parsed_window not in EVENT_CLIP_REQUEST_SAVE_CONTRACT['allowed_clip_window_seconds']:
        errors.append({'field':'clip_window_seconds','message':'클립 요청 범위는 10, 20, 30, 60초 중 하나여야 합니다.'})
    return {
        'resource':'event-clip-request-save',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'network_attempted':False,
        'camera_attempted':False,
        'sender_started':False,
        'gpu_attempted':False,
        'raw_video_storage_enabled':False,
        'clip_export_enabled':False,
        'retention_policy_enabled':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'save_status':'blocked_until_event_clip_storage_policy_approved' if not errors else 'blocked_until_required_inputs',
        'requires_before_enable':EVENT_CLIP_REQUEST_SAVE_CONTRACT['requires_before_enable'],
        'disabled_reason':EVENT_CLIP_REQUEST_SAVE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }

def auth_policy_payload():
    payload=dict(AUTH_POLICY_CONTRACT)
    payload['updated_at_kst']=kst_now()
    return payload

def auth_session_payload(user):
    base={
        'resource':'auth-session',
        'authenticated':bool(user),
        'allowed_roles':AUTH_POLICY_CONTRACT['roles'],
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'returns_secret_values':False,
        'allowed_current_behavior':'current_session_identity_only_no_product_db_write_no_secret_value_return',
        'updated_at_kst':kst_now(),
    }
    if not user:
        return base
    base.update({
        'employee_id':str(user.get('employee_id','')),
        'display_name':str(user.get('display_name','')),
        'role':str(user.get('role','')),
        'login_at_kst':str(user.get('login_at_kst','')),
    })
    return base

def extract_session_token(cookie_header):
    for part in str(cookie_header or '').split(';'):
        part=part.strip()
        if part.startswith('ops_session='):
            return part.split('=',1)[1]
    return None

def invalidate_session_from_cookie(cookie_header):
    token=extract_session_token(cookie_header)
    invalidated=False
    if token and token in SESSIONS:
        del SESSIONS[token]
        invalidated=True
    return {
        'resource':'auth-logout',
        'invalidated':invalidated,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'returns_secret_values':False,
        'allowed_current_behavior':'server_side_session_token_removed_no_product_db_write_no_secret_value_return',
        'updated_at_kst':kst_now(),
    }

def validate_kakao_geocode_preview(form):
    address_text=str(form.get('address_text','')).strip()
    errors=[]
    if not address_text:
        errors.append({'field':'address_text','message':'주소 입력이 필요합니다.'})
    elif len(address_text)>240:
        errors.append({'field':'address_text','message':'주소는 240자 이하여야 합니다.'})
    return {
        'resource':'kakao-geocode-preview',
        'writes_enabled':False,
        'creates_product_row':False,
        'external_call_attempted':False,
        'valid':not errors,
        'errors':errors,
        'normalized':{'address_text':address_text},
        'candidate_coordinates':[],
        'preview_status':'ready_for_kakao_lookup_after_key_approval' if not errors else 'blocked_until_required_inputs',
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_cctv_registration_preview(form):
    normalized={}
    errors=[]
    text_limits={'operator_label':80,'address_text':240,'location_note':240,'source_ref':120}
    labels={'operator_label':'CCTV 이름','address_text':'주소','location_note':'설치 위치 설명','source_ref':'실시간 영상 연결 참조','lat':'위도','lng':'경도'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}은 {limit}자 이하여야 합니다.'})
    for field,minimum,maximum in [('lat',-90,90),('lng',-180,180)]:
        raw=str(form.get(field,'')).strip()
        try:
            value=float(raw)
            normalized[field]=value
            if value<minimum or value>maximum:
                errors.append({'field':field,'message':f'{labels[field]} 범위를 확인하세요.'})
        except ValueError:
            normalized[field]=raw
            errors.append({'field':field,'message':f'{labels[field]} 숫자 입력이 필요합니다.'})
    return {
        'resource':'cctv-registration-preview',
        'writes_enabled':False,
        'creates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'preview_status':'ready_for_review_without_save' if not errors else 'blocked_until_required_inputs',
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_cctv_registration_save(form):
    preview=validate_cctv_registration_preview(form)
    return {
        'resource':'cctv-registration-save',
        'writes_enabled':False,
        'creates_product_row':False,
        'valid':preview['valid'],
        'errors':preview['errors'],
        'normalized':preview['normalized'],
        'save_status':'blocked_until_real_infrastructure_ready',
        'requires_before_enable':CCTV_SAVE_CONTRACT['requires_before_enable'],
        'disabled_reason':CCTV_SAVE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_cctv_edit(form):
    preview=validate_cctv_registration_preview(form)
    normalized=dict(preview['normalized'])
    errors=list(preview['errors'])
    camera_id=str(form.get('camera_id','')).strip()
    status=str(form.get('status','')).strip()
    normalized['camera_id']=camera_id
    normalized['status']=status
    if not camera_id:
        errors.append({'field':'camera_id','message':'수정할 CCTV 선택이 필요합니다.'})
    elif len(camera_id)>120:
        errors.append({'field':'camera_id','message':'CCTV 식별자는 120자 이하여야 합니다.'})
    if status not in CCTV_EDIT_CONTRACT['allowed_status_values']:
        errors.append({'field':'status','message':'상태는 active 또는 inactive만 가능합니다.'})
    return {
        'resource':'cctv-edit',
        'writes_enabled':False,
        'updates_product_row':False,
        'deactivates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'edit_status':'blocked_until_real_infrastructure_ready',
        'requires_before_enable':CCTV_EDIT_CONTRACT['requires_before_enable'],
        'disabled_reason':CCTV_EDIT_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_cctv_detail(query):
    camera_id=str(query.get('camera_id','')).strip()
    errors=[]
    if not camera_id:
        errors.append({'field':'camera_id','message':'상세 확인 대상 CCTV 선택이 필요합니다.'})
    elif len(camera_id)>120:
        errors.append({'field':'camera_id','message':'CCTV 식별자는 120자 이하여야 합니다.'})
    return {
        'resource':'cctv-detail',
        'item':None,
        'items':[],
        'found':False,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'valid_query':not errors,
        'errors':errors,
        'normalized_query':{'camera_id':camera_id},
        'detail_contract':CCTV_DETAIL_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_cctv_filter(query):
    normalized={}
    errors=[]
    for field in CCTV_FILTER_CONTRACT['allowed_query_fields']:
        value=str(query.get(field,'')).strip()
        if value:
            normalized[field]=value
    status=normalized.get('status')
    if status and status not in CCTV_FILTER_CONTRACT['allowed_status_values']:
        errors.append({'field':'status','message':'CCTV 상태 필터 값을 확인하세요.'})
    include_inactive=normalized.get('include_inactive')
    if include_inactive and include_inactive not in CCTV_FILTER_CONTRACT['allowed_include_inactive_values']:
        errors.append({'field':'include_inactive','message':'비활성 포함 여부는 true 또는 false만 가능합니다.'})
    for field in ['region','operator_label']:
        if field in normalized and len(normalized[field])>120:
            errors.append({'field':field,'message':'필터 값은 120자 이하여야 합니다.'})
    return {
        'resource':'cctv',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'valid_filter':not errors,
        'errors':errors,
        'normalized_filter':normalized,
        'filter_contract':CCTV_FILTER_CONTRACT,
        'registration_contract':CCTV_REGISTRATION_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def cctv_statistics_payload():
    return {
        'resource':'cctv-statistics',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'statistics':{metric:0 for metric in CCTV_STATISTICS_CONTRACT['status_metrics']},
        'statistics_contract':CCTV_STATISTICS_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_camera_node_registration_save(form):
    normalized={}
    errors=[]
    text_limits={'node_id':120,'device_label':120,'camera_index':20,'camera_label':120,'source_ref':120}
    labels={'node_id':'카메라 장치 식별자','device_label':'카메라 장치 표시명','camera_index':'선택한 카메라 번호','camera_label':'선택한 카메라 이름','transport':'연결 방식','source_ref':'실시간 영상 연결 참조'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in CAMERA_NODE_REGISTRATION_SAVE_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}은 {limit}자 이하여야 합니다.'})
    transport=str(form.get('transport','')).strip()
    normalized['transport']=transport
    if transport not in CAMERA_NODE_REGISTRATION_SAVE_CONTRACT['allowed_transports']:
        errors.append({'field':'transport','message':'연결 방식은 webrtc 또는 mjpeg만 가능합니다.'})
    camera_index=normalized.get('camera_index','')
    if camera_index and not camera_index.isdigit():
        errors.append({'field':'camera_index','message':'카메라 번호는 센더의 카메라 찾기 결과에 나온 숫자로 입력하세요.'})
    return {
        'resource':'camera-node-registration-save',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'external_call_attempted':False,
        'raw_video_storage_enabled':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'save_status':'blocked_until_real_camera_device_storage_ready',
        'requires_before_enable':CAMERA_NODE_REGISTRATION_SAVE_CONTRACT['requires_before_enable'],
        'disabled_reason':CAMERA_NODE_REGISTRATION_SAVE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_camera_connection_preview(form):
    normalized={}
    errors=[]
    text_limits={'camera_id':120,'source_ref':120,'connection_label':120}
    labels={'camera_id':'연결 대상 CCTV','source_ref':'실시간 영상 연결 참조','transport':'연결 방식','connection_label':'연결 표시명'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in CAMERA_CONNECTION_PREVIEW_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}은 {limit}자 이하여야 합니다.'})
    transport=str(form.get('transport','')).strip()
    normalized['transport']=transport
    if transport not in CAMERA_CONNECTION_PREVIEW_CONTRACT['allowed_transports']:
        errors.append({'field':'transport','message':'연결 방식은 webrtc 또는 mjpeg만 가능합니다.'})
    return {
        'resource':'camera-connection-preview',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'external_call_attempted':False,
        'raw_video_storage_enabled':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'preview_status':'blocked_until_real_camera_sender_approved' if not errors else 'blocked_until_required_inputs',
        'requires_before_enable':CAMERA_CONNECTION_PREVIEW_CONTRACT['requires_before_enable'],
        'disabled_reason':CAMERA_CONNECTION_PREVIEW_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_webrtc_session_preview(form):
    normalized={}
    errors=[]
    text_limits={'camera_id':120,'signaling_room_id':120}
    labels={'camera_id':'연결 대상 CCTV','signaling_room_id':'중계 방 식별자','connection_mode':'확인 방식'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}은 {limit}자 이하여야 합니다.'})
    connection_mode=str(form.get('connection_mode','')).strip()
    normalized['connection_mode']=connection_mode
    if connection_mode not in WEBRTC_SESSION_PREVIEW_CONTRACT['allowed_connection_modes']:
        errors.append({'field':'connection_mode','message':'확인 방식 값을 확인하세요.'})
    return {
        'resource':'webrtc-session-preview',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'network_attempted':False,
        'camera_attempted':False,
        'sender_started':False,
        'raw_video_storage_enabled':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'preview_status':'blocked_until_private_signaling_and_real_camera_approved' if not errors else 'blocked_until_required_inputs',
        'requires_before_enable':WEBRTC_SESSION_PREVIEW_CONTRACT['requires_before_enable'],
        'disabled_reason':WEBRTC_SESSION_PREVIEW_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_events_filter(query):
    normalized={}
    errors=[]
    for field in EVENTS_FILTER_CONTRACT['allowed_query_fields']:
        value=str(query.get(field,'')).strip()
        if value:
            normalized[field]=value
    status=normalized.get('event_status')
    if status and status not in EVENTS_FILTER_CONTRACT['allowed_status_values']:
        errors.append({'field':'event_status','message':'이벤트 상태 필터 값을 확인하세요.'})
    event_type=normalized.get('event_type')
    if event_type and event_type not in EVENTS_FILTER_CONTRACT['allowed_event_types']:
        errors.append({'field':'event_type','message':'이벤트 유형 필터 값을 확인하세요.'})
    for field in ['camera_id','occurred_from','occurred_to']:
        if field in normalized and len(normalized[field])>120:
            errors.append({'field':field,'message':'필터 값은 120자 이하여야 합니다.'})
    return {
        'resource':'events',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid_filter':not errors,
        'errors':errors,
        'normalized_filter':normalized,
        'filter_contract':EVENTS_FILTER_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_events_status_update(form):
    normalized={}
    errors=[]
    text_limits={'event_id':120,'operator_id':120,'status_note':500}
    labels={'event_id':'상태 변경 대상 이벤트','event_status':'변경할 상태','operator_id':'담당자','status_note':'상태 변경 메모'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in EVENTS_STATUS_UPDATE_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}는 {limit}자 이하여야 합니다.'})
    event_status=str(form.get('event_status','')).strip()
    normalized['event_status']=event_status
    if event_status not in EVENTS_STATUS_UPDATE_CONTRACT['allowed_status_values']:
        errors.append({'field':'event_status','message':'변경할 상태 값을 확인하세요.'})
    return {
        'resource':'events-status-update',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'update_status':'blocked_until_real_event_status_storage_ready',
        'requires_before_enable':EVENTS_STATUS_UPDATE_CONTRACT['requires_before_enable'],
        'disabled_reason':EVENTS_STATUS_UPDATE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_events_assignment_save(form):
    normalized={}
    errors=[]
    text_limits={'event_id':120,'assignee_operator_id':120,'assigned_by':120,'jurisdiction_id':120,'assignment_note':500}
    labels={'event_id':'배정 대상 이벤트','assignee_operator_id':'배정받을 담당자','assigned_by':'배정한 담당자','jurisdiction_id':'관할 정보','assignment_note':'배정 메모'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in EVENTS_ASSIGNMENT_SAVE_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}는 {limit}자 이하여야 합니다.'})
    return {
        'resource':'events-assignment-save',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'save_status':'blocked_until_real_event_assignment_storage_ready',
        'requires_before_enable':EVENTS_ASSIGNMENT_SAVE_CONTRACT['requires_before_enable'],
        'disabled_reason':EVENTS_ASSIGNMENT_SAVE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_events_escalation_save(form):
    normalized={}
    errors=[]
    text_limits={'event_id':120,'escalation_target':120,'requested_by':120,'escalation_note':500}
    labels={'event_id':'이관 대상 이벤트','escalation_target':'이관할 관할/연락처','requested_by':'이관 요청자','escalation_note':'이관 메모'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in EVENTS_ESCALATION_SAVE_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}는 {limit}자 이하여야 합니다.'})
    return {
        'resource':'events-escalation-save',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'save_status':'blocked_until_real_event_escalation_storage_ready',
        'requires_before_enable':EVENTS_ESCALATION_SAVE_CONTRACT['requires_before_enable'],
        'disabled_reason':EVENTS_ESCALATION_SAVE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_events_review_note_save(form):
    normalized={}
    errors=[]
    text_limits={'event_id':120,'reviewed_by':120,'review_note':500,'review_status':120}
    labels={'event_id':'검토 대상 이벤트','reviewed_by':'검토한 담당자','review_note':'검토 메모','review_status':'검토 상태'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in EVENTS_REVIEW_NOTE_SAVE_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}는 {limit}자 이하여야 합니다.'})
    review_status=normalized.get('review_status')
    if review_status and review_status not in EVENTS_REVIEW_NOTE_SAVE_CONTRACT['allowed_review_status_values']:
        errors.append({'field':'review_status','message':'검토 상태 값을 확인하세요.'})
    return {
        'resource':'events-review-note-save',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'save_status':'blocked_until_real_event_review_note_storage_ready',
        'requires_before_enable':EVENTS_REVIEW_NOTE_SAVE_CONTRACT['requires_before_enable'],
        'disabled_reason':EVENTS_REVIEW_NOTE_SAVE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_events_follow_up_save(form):
    normalized={}
    errors=[]
    text_limits={'event_id':120,'follow_up_at':120,'requested_by':120,'follow_up_note':500}
    labels={'event_id':'후속 확인 대상 이벤트','follow_up_at':'후속 확인 시간','requested_by':'요청자','follow_up_note':'후속 확인 메모'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in EVENTS_FOLLOW_UP_SAVE_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}은 {limit}자 이하여야 합니다.'})
    return {
        'resource':'events-follow-up-save',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'save_status':'blocked_until_real_event_follow_up_storage_ready',
        'requires_before_enable':EVENTS_FOLLOW_UP_SAVE_CONTRACT['requires_before_enable'],
        'disabled_reason':EVENTS_FOLLOW_UP_SAVE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_events_detail(query):
    event_id=str(query.get('event_id','')).strip()
    errors=[]
    if not event_id:
        errors.append({'field':'event_id','message':'상세 확인 대상 이벤트 선택이 필요합니다.'})
    elif len(event_id)>120:
        errors.append({'field':'event_id','message':'이벤트 식별자는 120자 이하여야 합니다.'})
    return {
        'resource':'events-detail',
        'item':None,
        'items':[],
        'found':False,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'valid_query':not errors,
        'errors':errors,
        'normalized_query':{'event_id':event_id},
        'detail_contract':EVENTS_DETAIL_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_ai_recommendations(query):
    event_id=str(query.get('event_id','')).strip()
    errors=[]
    if not event_id:
        errors.append({'field':'event_id','message':'추천 대상 이벤트 선택이 필요합니다.'})
    elif len(event_id)>120:
        errors.append({'field':'event_id','message':'이벤트 식별자는 120자 이하여야 합니다.'})
    return {
        'resource':'ai-recommendations',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'gpu_attempted':False,
        'valid_query':not errors,
        'errors':errors,
        'normalized_query':{'event_id':event_id},
        'recommendation_contract':AI_RECOMMENDATIONS_CONTRACT,
        'empty_message':'추천에 필요한 데이터가 아직 없습니다',
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_action_logs_filter(query):
    normalized={}
    errors=[]
    for field in ACTION_LOGS_FILTER_CONTRACT['allowed_query_fields']:
        value=str(query.get(field,'')).strip()
        if value:
            normalized[field]=value
    action_type=normalized.get('action_type')
    if action_type and action_type not in ACTION_LOGS_FILTER_CONTRACT['allowed_action_types']:
        errors.append({'field':'action_type','message':'조치 유형 필터 값을 확인하세요.'})
    for field in ['event_id','operator_id','created_from','created_to']:
        if field in normalized and len(normalized[field])>120:
            errors.append({'field':field,'message':'필터 값은 120자 이하여야 합니다.'})
    return {
        'resource':'action-logs',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid_filter':not errors,
        'errors':errors,
        'normalized_filter':normalized,
        'filter_contract':ACTION_LOGS_FILTER_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def action_log_statistics_payload():
    return {
        'resource':'action-log-statistics',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'statistics':{metric:0 for metric in ACTION_LOG_STATISTICS_CONTRACT['action_type_metrics']},
        'statistics_contract':ACTION_LOG_STATISTICS_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_action_log_detail(query):
    action_log_id=str(query.get('action_log_id','')).strip()
    errors=[]
    if not action_log_id:
        errors.append({'field':'action_log_id','message':'상세 확인 대상 조치 기록 선택이 필요합니다.'})
    elif len(action_log_id)>120:
        errors.append({'field':'action_log_id','message':'조치 기록 식별자는 120자 이하여야 합니다.'})
    return {
        'resource':'action-log-detail',
        'item':None,
        'items':[],
        'found':False,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'valid_query':not errors,
        'errors':errors,
        'normalized_query':{'action_log_id':action_log_id},
        'detail_contract':ACTION_LOG_DETAIL_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_action_log_save(form):
    normalized={}
    errors=[]
    text_limits={'event_id':120,'operator_id':120,'action_note':500,'jurisdiction_id':120,'follow_up_at':120}
    labels={'event_id':'조치 대상 이벤트','operator_id':'담당자','action_type':'조치 유형','action_note':'조치 내용','jurisdiction_id':'관할 정보','follow_up_at':'후속 확인 시간'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in ACTION_LOG_SAVE_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}은 {limit}자 이하여야 합니다.'})
    action_type=str(form.get('action_type','')).strip()
    normalized['action_type']=action_type
    if action_type not in ACTION_LOG_SAVE_CONTRACT['allowed_action_types']:
        errors.append({'field':'action_type','message':'조치 유형 값을 확인하세요.'})
    return {
        'resource':'action-log-save',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'save_status':'blocked_until_real_operator_action_storage_ready',
        'requires_before_enable':ACTION_LOG_SAVE_CONTRACT['requires_before_enable'],
        'disabled_reason':ACTION_LOG_SAVE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_jurisdictions_filter(query):
    normalized={}
    errors=[]
    for field in JURISDICTIONS_FILTER_CONTRACT['allowed_query_fields']:
        value=str(query.get(field,'')).strip()
        if value:
            normalized[field]=value
    jurisdiction_type=normalized.get('jurisdiction_type')
    if jurisdiction_type and jurisdiction_type not in JURISDICTIONS_FILTER_CONTRACT['allowed_jurisdiction_types']:
        errors.append({'field':'jurisdiction_type','message':'관할 유형 필터 값을 확인하세요.'})
    is_active=normalized.get('is_active')
    if is_active and is_active not in JURISDICTIONS_FILTER_CONTRACT['allowed_active_values']:
        errors.append({'field':'is_active','message':'활성 여부 필터 값을 확인하세요.'})
    for field in ['region','name']:
        if field in normalized and len(normalized[field])>120:
            errors.append({'field':field,'message':'필터 값은 120자 이하여야 합니다.'})
    return {
        'resource':'jurisdictions',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid_filter':not errors,
        'errors':errors,
        'normalized_filter':normalized,
        'filter_contract':JURISDICTIONS_FILTER_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def jurisdiction_statistics_payload():
    metrics=JURISDICTION_STATISTICS_CONTRACT['jurisdiction_type_metrics']+JURISDICTION_STATISTICS_CONTRACT['active_state_metrics']
    return {
        'resource':'jurisdiction-statistics',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'statistics':{metric:0 for metric in metrics},
        'statistics_contract':JURISDICTION_STATISTICS_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_jurisdiction_detail(query):
    jurisdiction_id=str(query.get('jurisdiction_id','')).strip()
    errors=[]
    if not jurisdiction_id:
        errors.append({'field':'jurisdiction_id','message':'상세 확인 대상 관할 정보 선택이 필요합니다.'})
    elif len(jurisdiction_id)>120:
        errors.append({'field':'jurisdiction_id','message':'관할 식별자는 120자 이하여야 합니다.'})
    return {
        'resource':'jurisdictions-detail',
        'item':None,
        'items':[],
        'found':False,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'valid_query':not errors,
        'errors':errors,
        'normalized_query':{'jurisdiction_id':jurisdiction_id},
        'detail_contract':JURISDICTION_DETAIL_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_jurisdictions_registration_save(form):
    normalized={}
    errors=[]
    text_limits={'name':120,'region':120,'address_text':240,'contact_label':120,'phone_ref':120,'priority_order':20,'service_note':240}
    labels={'name':'관할명','jurisdiction_type':'관할 유형','region':'담당 지역','address_text':'주소','contact_label':'연락처 표시명','phone_ref':'연락처 참조','priority_order':'우선순위','service_note':'메모'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in JURISDICTIONS_SAVE_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}은 {limit}자 이하여야 합니다.'})
    jurisdiction_type=str(form.get('jurisdiction_type','')).strip()
    normalized['jurisdiction_type']=jurisdiction_type
    if jurisdiction_type not in JURISDICTIONS_SAVE_CONTRACT['allowed_jurisdiction_types']:
        errors.append({'field':'jurisdiction_type','message':'관할 유형 값을 확인하세요.'})
    priority=normalized.get('priority_order')
    if priority:
        try:
            if int(priority)<1:
                errors.append({'field':'priority_order','message':'우선순위는 1 이상이어야 합니다.'})
        except ValueError:
            errors.append({'field':'priority_order','message':'우선순위는 숫자여야 합니다.'})
    return {
        'resource':'jurisdictions-registration-save',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'save_status':'blocked_until_real_jurisdiction_storage_ready',
        'requires_before_enable':JURISDICTIONS_SAVE_CONTRACT['requires_before_enable'],
        'disabled_reason':JURISDICTIONS_SAVE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_jurisdictions_edit(form):
    normalized={}
    errors=[]
    text_limits={'jurisdiction_id':120,'name':120,'region':120,'address_text':240,'contact_label':120,'phone_ref':120,'priority_order':20,'service_note':240}
    labels={'jurisdiction_id':'수정 대상 관할','name':'관할명','jurisdiction_type':'관할 유형','region':'담당 지역','address_text':'주소','contact_label':'연락처 표시명','phone_ref':'연락처 참조','is_active':'활성 여부','priority_order':'우선순위','service_note':'메모'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in JURISDICTIONS_EDIT_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}은 {limit}자 이하여야 합니다.'})
    jurisdiction_type=str(form.get('jurisdiction_type','')).strip()
    normalized['jurisdiction_type']=jurisdiction_type
    if jurisdiction_type not in JURISDICTIONS_EDIT_CONTRACT['allowed_jurisdiction_types']:
        errors.append({'field':'jurisdiction_type','message':'관할 유형 값을 확인하세요.'})
    is_active=str(form.get('is_active','')).strip()
    normalized['is_active']=is_active
    if is_active not in JURISDICTIONS_EDIT_CONTRACT['allowed_active_values']:
        errors.append({'field':'is_active','message':'활성 여부 값을 확인하세요.'})
    priority=normalized.get('priority_order')
    if priority:
        try:
            if int(priority)<1:
                errors.append({'field':'priority_order','message':'우선순위는 1 이상이어야 합니다.'})
        except ValueError:
            errors.append({'field':'priority_order','message':'우선순위는 숫자여야 합니다.'})
    return {
        'resource':'jurisdictions-edit',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'deactivates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'save_status':'blocked_until_real_jurisdiction_edit_storage_ready',
        'requires_before_enable':JURISDICTIONS_EDIT_CONTRACT['requires_before_enable'],
        'disabled_reason':JURISDICTIONS_EDIT_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_reports_filter(query):
    normalized={}
    errors=[]
    for field in REPORTS_FILTER_CONTRACT['allowed_query_fields']:
        value=str(query.get(field,'')).strip()
        if value:
            normalized[field]=value
    report_type=normalized.get('report_type')
    if report_type and report_type not in REPORTS_FILTER_CONTRACT['allowed_report_types']:
        errors.append({'field':'report_type','message':'보고서 유형 필터 값을 확인하세요.'})
    for field in ['period_start','period_end','created_by']:
        if field in normalized and len(normalized[field])>120:
            errors.append({'field':field,'message':'필터 값은 120자 이하여야 합니다.'})
    return {
        'resource':'reports',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid_filter':not errors,
        'errors':errors,
        'normalized_filter':normalized,
        'filter_contract':REPORTS_FILTER_CONTRACT,
        'summary':{metric:0 for metric in REPORTS_FILTER_CONTRACT['summary_metrics']},
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def operational_summary_payload():
    return {
        'resource':'operational-summary',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'summary':{metric:0 for metric in OPERATIONAL_SUMMARY_CONTRACT['metrics']},
        'summary_contract':OPERATIONAL_SUMMARY_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def event_statistics_payload():
    metrics=EVENT_STATISTICS_CONTRACT['status_metrics']+EVENT_STATISTICS_CONTRACT['event_type_metrics']
    return {
        'resource':'event-statistics',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'gpu_attempted':False,
        'statistics':{metric:0 for metric in metrics},
        'statistics_contract':EVENT_STATISTICS_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_report_detail(query):
    report_id=str(query.get('report_id','')).strip()
    errors=[]
    if not report_id:
        errors.append({'field':'report_id','message':'상세 확인 대상 보고서 선택이 필요합니다.'})
    elif len(report_id)>120:
        errors.append({'field':'report_id','message':'보고서 식별자는 120자 이하여야 합니다.'})
    return {
        'resource':'reports-detail',
        'item':None,
        'items':[],
        'found':False,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'valid_query':not errors,
        'errors':errors,
        'normalized_query':{'report_id':report_id},
        'detail_contract':REPORTS_DETAIL_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def report_statistics_payload():
    report_types=REPORT_STATISTICS_CONTRACT['report_type_metrics']
    states=REPORT_STATISTICS_CONTRACT['request_state_metrics']
    metrics={metric:0 for metric in report_types+states}
    return {
        'resource':'report-statistics',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'export_file_created':False,
        'statistics':metrics,
        'statistics_contract':REPORT_STATISTICS_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_report_request_save(form):
    normalized={}
    errors=[]
    text_limits={'period_start':120,'period_end':120,'created_by':120,'report_note':500}
    labels={'report_type':'보고서 유형','period_start':'보고 기간 시작','period_end':'보고 기간 종료','created_by':'요청자','report_note':'요청 메모'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in REPORTS_REQUEST_SAVE_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}는 {limit}자 이하여야 합니다.'})
    report_type=str(form.get('report_type','')).strip()
    normalized['report_type']=report_type
    if report_type not in REPORTS_REQUEST_SAVE_CONTRACT['allowed_report_types']:
        errors.append({'field':'report_type','message':'보고서 유형 값을 확인하세요.'})
    return {
        'resource':'reports-request-save',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'save_status':'blocked_until_real_report_request_storage_ready',
        'requires_before_enable':REPORTS_REQUEST_SAVE_CONTRACT['requires_before_enable'],
        'disabled_reason':REPORTS_REQUEST_SAVE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_reports_export_request(form):
    normalized={}
    errors=[]
    text_limits={'report_id':120,'requested_by':120,'export_note':500}
    labels={'report_id':'내보낼 보고서','export_format':'내보내기 형식','requested_by':'요청자','export_note':'내보내기 메모'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in REPORTS_EXPORT_REQUEST_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}는 {limit}자 이하여야 합니다.'})
    export_format=str(form.get('export_format','')).strip()
    normalized['export_format']=export_format
    if export_format not in REPORTS_EXPORT_REQUEST_CONTRACT['allowed_export_formats']:
        errors.append({'field':'export_format','message':'내보내기 형식을 확인하세요.'})
    return {
        'resource':'reports-export-request',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'export_file_created':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'export_status':'blocked_until_real_report_export_ready',
        'requires_before_enable':REPORTS_EXPORT_REQUEST_CONTRACT['requires_before_enable'],
        'disabled_reason':REPORTS_EXPORT_REQUEST_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_settings_filter(query):
    normalized={}
    errors=[]
    for field in SETTINGS_FILTER_CONTRACT['allowed_query_fields']:
        value=str(query.get(field,'')).strip()
        if value:
            normalized[field]=value
    setting_key=normalized.get('setting_key')
    if setting_key and setting_key not in SETTINGS_FILTER_CONTRACT['allowed_setting_keys']:
        errors.append({'field':'setting_key','message':'설정 항목 필터 값을 확인하세요.'})
    scope=normalized.get('scope')
    if scope and scope not in SETTINGS_FILTER_CONTRACT['allowed_scopes']:
        errors.append({'field':'scope','message':'설정 범위 필터 값을 확인하세요.'})
    if 'operator_id' in normalized and len(normalized['operator_id'])>120:
        errors.append({'field':'operator_id','message':'필터 값은 120자 이하여야 합니다.'})
    return {
        'resource':'settings',
        'items':[],
        'total_count':0,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid_filter':not errors,
        'errors':errors,
        'normalized_filter':normalized,
        'filter_contract':SETTINGS_FILTER_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_settings_detail(query):
    setting_id=str(query.get('setting_id','')).strip()
    errors=[]
    if not setting_id:
        errors.append({'field':'setting_id','message':'상세 확인 대상 설정 선택이 필요합니다.'})
    elif len(setting_id)>120:
        errors.append({'field':'setting_id','message':'설정 식별자는 120자 이하여야 합니다.'})
    return {
        'resource':'settings-detail',
        'item':None,
        'items':[],
        'found':False,
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'reads_product_row':False,
        'valid_query':not errors,
        'errors':errors,
        'normalized_query':{'setting_id':setting_id},
        'detail_contract':SETTINGS_DETAIL_CONTRACT,
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_settings_save(form):
    normalized={}
    errors=[]
    operator_id=str(form.get('operator_id','')).strip()
    setting_key=str(form.get('setting_key','')).strip()
    scope=str(form.get('scope','')).strip()
    setting_value=str(form.get('setting_value','')).strip()
    normalized.update({'operator_id':operator_id,'setting_key':setting_key,'scope':scope,'setting_value':setting_value})
    if not operator_id:
        errors.append({'field':'operator_id','message':'사원 식별자 확인이 필요합니다.'})
    elif len(operator_id)>120:
        errors.append({'field':'operator_id','message':'사원 식별자는 120자 이하여야 합니다.'})
    if setting_key not in SETTINGS_SAVE_CONTRACT['allowed_setting_keys']:
        errors.append({'field':'setting_key','message':'설정 항목 값을 확인하세요.'})
    if scope not in SETTINGS_SAVE_CONTRACT['allowed_scopes']:
        errors.append({'field':'scope','message':'설정 범위 값을 확인하세요.'})
    if not setting_value:
        errors.append({'field':'setting_value','message':'설정 값 입력이 필요합니다.'})
    elif len(setting_value)>240:
        errors.append({'field':'setting_value','message':'설정 값은 240자 이하여야 합니다.'})
    return {
        'resource':'settings-save',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'save_status':'blocked_until_real_operator_settings_storage_ready',
        'requires_before_enable':SETTINGS_SAVE_CONTRACT['requires_before_enable'],
        'disabled_reason':SETTINGS_SAVE_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def validate_settings_reset(form):
    normalized={}
    errors=[]
    text_limits={'operator_id':120,'requested_by':120,'reset_note':500}
    labels={'operator_id':'초기화 대상 사원','setting_key':'초기화할 설정','scope':'설정 범위','requested_by':'요청자','reset_note':'초기화 메모'}
    for field,limit in text_limits.items():
        value=str(form.get(field,'')).strip()
        normalized[field]=value
        if field in SETTINGS_RESET_CONTRACT['required_fields'] and not value:
            errors.append({'field':field,'message':f'{labels[field]} 입력이 필요합니다.'})
        elif value and len(value)>limit:
            errors.append({'field':field,'message':f'{labels[field]}는 {limit}자 이하여야 합니다.'})
    setting_key=str(form.get('setting_key','')).strip()
    scope=str(form.get('scope','')).strip()
    normalized['setting_key']=setting_key
    normalized['scope']=scope
    if setting_key not in SETTINGS_RESET_CONTRACT['allowed_setting_keys']:
        errors.append({'field':'setting_key','message':'초기화할 설정 값을 확인하세요.'})
    if scope not in SETTINGS_RESET_CONTRACT['allowed_scopes']:
        errors.append({'field':'scope','message':'설정 범위 값을 확인하세요.'})
    return {
        'resource':'settings-reset',
        'writes_enabled':False,
        'creates_product_row':False,
        'updates_product_row':False,
        'deletes_product_row':False,
        'valid':not errors,
        'errors':errors,
        'normalized':normalized,
        'reset_status':'blocked_until_real_operator_settings_reset_ready',
        'requires_before_enable':SETTINGS_RESET_CONTRACT['requires_before_enable'],
        'disabled_reason':SETTINGS_RESET_CONTRACT['disabled_reason'],
        'data_policy':'real_user_entered_data_only',
        'updated_at_kst':kst_now(),
    }
def product_schema_payload():
    return {
        'schema_version':'0.4.0',
        'data_policy':'real_user_entered_data_only',
        'seed_policy':'no_product_seed_data',
        'database':'postgresql_postgis',
        'initial_state':'empty_database',
        'infrastructure_required':True,
        'approval_required_for':['kakao_keys','postgis_connection'],
        'runtime_config':product_db_runtime_config_contract(),
        'db_readiness':product_db_readiness_payload(),
        'kakao_runtime_config':kakao_runtime_config_contract(),
        'kakao_readiness':kakao_readiness_payload(),
        'kakao_geocode_preview_contract':KAKAO_GEOCODE_PREVIEW_CONTRACT,
        'operator_menu_contract':OPERATOR_MENU_CONTRACT,
        'map_markers_contract':MAP_MARKERS_CONTRACT,
        'operational_summary_contract':OPERATIONAL_SUMMARY_CONTRACT,
        'event_statistics_contract':EVENT_STATISTICS_CONTRACT,
        'action_log_statistics_contract':ACTION_LOG_STATISTICS_CONTRACT,
        'jurisdiction_statistics_contract':JURISDICTION_STATISTICS_CONTRACT,
        'report_statistics_contract':REPORT_STATISTICS_CONTRACT,
        'cctv_filter_contract':CCTV_FILTER_CONTRACT,
        'cctv_detail_contract':CCTV_DETAIL_CONTRACT,
        'cctv_statistics_contract':CCTV_STATISTICS_CONTRACT,
        'camera_connection_contract':CAMERA_CONNECTION_CONTRACT,
        'camera_nodes_contract':CAMERA_NODES_CONTRACT,
        'camera_node_registration_save_contract':CAMERA_NODE_REGISTRATION_SAVE_CONTRACT,
        'camera_sender_readiness_contract':CAMERA_SENDER_READINESS_CONTRACT,
        'webrtc_signaling_readiness_contract':WEBRTC_SIGNALING_READINESS_CONTRACT,
        'webrtc_session_preview_contract':WEBRTC_SESSION_PREVIEW_CONTRACT,
        'live_view_quality_gate_contract':LIVE_VIEW_QUALITY_GATE_CONTRACT,
        'live_view_quality_evidence_preview_contract':LIVE_VIEW_QUALITY_EVIDENCE_PREVIEW_CONTRACT,
        'live_view_gate_approval_checklist_contract':LIVE_VIEW_GATE_APPROVAL_CHECKLIST_CONTRACT,
        'live_view_storage_policy_contract':LIVE_VIEW_STORAGE_POLICY_CONTRACT,
        'event_clip_request_save_contract':EVENT_CLIP_REQUEST_SAVE_CONTRACT,
        'events_assignment_save_contract':EVENTS_ASSIGNMENT_SAVE_CONTRACT,
        'events_escalation_save_contract':EVENTS_ESCALATION_SAVE_CONTRACT,
        'events_review_note_save_contract':EVENTS_REVIEW_NOTE_SAVE_CONTRACT,
        'events_follow_up_save_contract':EVENTS_FOLLOW_UP_SAVE_CONTRACT,
        'camera_connection_preview_contract':CAMERA_CONNECTION_PREVIEW_CONTRACT,
        'ai_recommendations_contract':AI_RECOMMENDATIONS_CONTRACT,
        'report_detail_contract':REPORTS_DETAIL_CONTRACT,
        'settings_detail_contract':SETTINGS_DETAIL_CONTRACT,
        'reports_request_save_contract':REPORTS_REQUEST_SAVE_CONTRACT,
        'reports_export_request_contract':REPORTS_EXPORT_REQUEST_CONTRACT,
        'settings_reset_contract':SETTINGS_RESET_CONTRACT,
        'jurisdiction_detail_contract':JURISDICTION_DETAIL_CONTRACT,
        'jurisdictions_registration_save_contract':JURISDICTIONS_SAVE_CONTRACT,
        'jurisdictions_edit_contract':JURISDICTIONS_EDIT_CONTRACT,
        'tables':PRODUCT_TABLES,
        'updated_at_kst':kst_now(),
    }

def gpu_status_payload_for_dashboard():
    bases=[]
    configured=current_gpu_stream_base()
    if configured:
        bases.append(configured)
    bases.append('http://127.0.0.1:8775')
    seen=set()
    errors=[]
    for base in bases:
        base=str(base or '').rstrip('/')
        if not base or base in seen:
            continue
        seen.add(base)
        try:
            req=urllib.request.Request(base + '/api/gpu/status', headers={'User-Agent':'abc-ops-dashboard'})
            with urllib.request.urlopen(req, timeout=2.0) as res:
                payload=json.loads(res.read().decode('utf-8'))
            payload['_status_base_url']=base
            return payload
        except Exception as exc:
            errors.append({'base_url':base,'error':str(exc)[:160]})
    return {'model_status':'unreachable','inference_device':'','hls_sources':{},'cpu_forward':{},'_status_errors':errors}

def model_adaptation_status_payload():
    gpu=gpu_status_payload_for_dashboard()
    now_ms=int(time.time()*1000)
    cameras={}
    direct_total=0
    candidate_total=0
    eligible_total=0
    context_total=0
    hls_sources=gpu.get('hls_sources') if isinstance(gpu.get('hls_sources'), dict) else {}
    camera_ids=sorted(set(hls_sources) | set(OVERLAY_BOXES_BY_CAMERA))
    for cid in camera_ids:
        stats=hls_sources.get(cid) or {}
        overlay=OVERLAY_BOXES_BY_CAMERA.get(cid) or {}
        age_ms=now_ms-int(overlay.get('epoch_ms') or 0) if overlay else None
        detections=list(overlay.get('detections') or [])
        direct=[d for d in detections if str(d.get('label') or '').lower() in {'road_debris','debris','trash','litter'} or str(d.get('source_model_label') or '').lower() in {'road_debris','debris','trash','litter'}]
        candidates=[d for d in detections if str(d.get('label') or '').lower()=='trash_candidate' or str(d.get('source_model_label') or '').lower() in {'stationary_unknown_object','road_obstacle_candidate'}]
        eligible=[d for d in detections if d.get('event_eligible') is True]
        context=[d for d in detections if str(d.get('project_event_type') or '') in {'vehicle','ignored_context'}]
        direct_total+=len(direct)
        candidate_total+=len(candidates)
        eligible_total+=len(eligible)
        context_total+=len(context)
        cameras[cid]={
            'camera_id':cid,
            'stream_connected':bool(stats.get('url_configured')),
            'frames_read':int(stats.get('frames_read') or 0),
            'frames_analyzed':int(stats.get('analyzed') or 0),
            'analyzed_fps':stats.get('analyzed_fps',0),
            'target_fps':stats.get('target_fps',0),
            'fresh_overlay':age_ms is not None and age_ms < 10000,
            'age_ms':age_ms,
            'frame_id':overlay.get('frame_id',''),
            'detection_count':len(detections),
            'direct_model_detection_count':len(direct),
            'stationary_candidate_count':len(candidates),
            'event_eligible_count':len(eligible),
            'context_ignore_count':len(context),
            'latest_detections':[{
                'label':str(d.get('label') or ''),
                'display_label':str(d.get('display_label') or d.get('label') or ''),
                'project_event_type':str(d.get('project_event_type') or ''),
                'confidence':d.get('confidence'),
                'event_eligible':bool(d.get('event_eligible')),
                'source':str(d.get('source') or ''),
                'source_model_label':str(d.get('source_model_label') or ''),
            } for d in detections[:12]],
        }
    model_loaded=str(gpu.get('model_status') or '')=='loaded'
    active_camera_count=sum(1 for item in cameras.values() if item['stream_connected'] and item['frames_analyzed']>0)
    return {
        'resource':'model-adaptation-status',
        'adaptation_status':'applied' if model_loaded and active_camera_count else 'not_applied',
        'model_loaded':model_loaded,
        'model_status':gpu.get('model_status',''),
        'model_path':gpu.get('model_path',''),
        'model_names':gpu.get('model_names',{}),
        'detection_profile':gpu.get('detection_profile',''),
        'inference_device':gpu.get('inference_device',''),
        'context_model_status':gpu.get('context_model_status',''),
        'status_base_url':gpu.get('_status_base_url',''),
        'active_camera_count':active_camera_count,
        'camera_count':len(cameras),
        'direct_model_detection_count':direct_total,
        'stationary_candidate_count':candidate_total,
        'event_eligible_count':eligible_total,
        'context_ignore_count':context_total,
        'cameras':cameras,
        'explanation':{
            'road_debris':'trained model direct output from the loaded road-debris YOLO model',
            'trash_candidate':'stationary unknown road object candidate after vehicle/text context is ignored',
            'vehicle_or_ignored_context':'context model output used to avoid treating cars or road text as trash',
        },
        'gpu_status_errors':gpu.get('_status_errors',[]),
        'raw_video_storage_enabled':False,
        'updated_at_kst':kst_now(),
    }

def phone_camera_gpu_bases():
    bases=[]
    configured=(os.getenv('PHONE_CAMERA_GPU_BASE_URL','') or '').rstrip('/')
    if configured:
        bases.append(configured)
    bases.append('http://127.0.0.1:8775')
    stream_base=current_gpu_stream_base()
    if stream_base:
        bases.append(stream_base)
    result=[]
    seen=set()
    for base in bases:
        base=str(base or '').rstrip('/')
        if base and base not in seen:
            seen.add(base); result.append(base)
    return result

def _strip_data_url_base64(value):
    text=str(value or '').strip()
    if ',' in text and text[:64].lower().startswith('data:image'):
        text=text.split(',',1)[1]
    return text

def _limited_phone_text(value, limit=120):
    return str(value or '').strip()[:limit]

def phone_camera_status_payload(camera_id=''):
    camera_id=_limited_phone_text(camera_id or PHONE_CAMERA_STATE.get('last_camera_id') or 'phone-trash-camera')
    overlay=OVERLAY_BOXES_BY_CAMERA.get(camera_id) or {}
    detections=list(overlay.get('detections') or [])
    trash_labels={'road_debris','debris','trash','trash_candidate','litter','garbage','waste','plastic_bag','paper','cardboard','can','bottle'}
    trash=[d for d in detections if str(d.get('label') or '').lower() in trash_labels or str(d.get('source_model_label') or '').lower() in {'road_debris','debris','trash','litter','stationary_unknown_object','road_obstacle_candidate'} or str(d.get('project_event_type') or '').lower()=='obstacle']
    age_ms=None
    if overlay:
        age_ms=int(time.time()*1000)-int(overlay.get('epoch_ms') or 0)
    metrics=dict(overlay.get('metrics') or {})
    state=dict(PHONE_CAMERA_STATE)
    state['camera_id']=camera_id
    state['fresh_detection']=age_ms is not None and age_ms<8000
    state['overlay_age_ms']=age_ms
    state['detection_count']=len(detections)
    state['trash_detected']=bool(trash) and state['fresh_detection']
    state['trash_count']=len(trash) if state['fresh_detection'] else 0
    state['frame_width']=int(metrics.get('width') or state.get('last_width') or 0)
    state['frame_height']=int(metrics.get('height') or state.get('last_height') or 0)
    state['latest_detections']=[{
        'label':str(d.get('label') or ''),
        'display_label':str(d.get('display_label') or d.get('label') or ''),
        'project_event_type':str(d.get('project_event_type') or ''),
        'confidence':d.get('confidence'),
        'bbox_xyxy':d.get('bbox_xyxy') if isinstance(d.get('bbox_xyxy'), list) else [],
        'event_eligible':bool(d.get('event_eligible')),
        'source':str(d.get('source') or ''),
        'source_model_label':str(d.get('source_model_label') or ''),
    } for d in detections[:12]] if state['fresh_detection'] else []
    pico_cfg=pico_alert_config()
    wifi_cfg=pico_wifi_config()
    state['pico_alert']={
        'enabled':bool(pico_cfg['enabled'] or wifi_cfg['enabled']),
        'phone_test_mode':_env_bool('PHONE_CAMERA_PICO_TEST_ALERT', False),
        'phone_test_min_seconds':_env_int('PHONE_CAMERA_PICO_TEST_MIN_SECONDS',15,1,3600),
        'serial_enabled':pico_cfg['enabled'],
        'wifi_enabled':wifi_cfg['enabled'],
        'port':pico_cfg['port'],
        'sent':PICO_ALERT_STATE.get('sent',0),
        'dropped':PICO_ALERT_STATE.get('dropped',0),
        'wifi_queued':PICO_WIFI_STATE.get('queued',0),
        'wifi_delivered':PICO_WIFI_STATE.get('delivered',0),
        'wifi_queue_size':len(PICO_WIFI_ALERTS),
        'last_poll_at_kst':PICO_WIFI_STATE.get('last_poll_at_kst',''),
        'last_error':PICO_ALERT_STATE.get('last_error',''),
        'last_kind':PICO_ALERT_STATE.get('last_kind',''),
        'last_sent_at_kst':PICO_ALERT_STATE.get('last_sent_at_kst',''),
    }
    state['gpu_bases']=phone_camera_gpu_bases()
    state['raw_video_storage_enabled']=False
    state['updated_at_kst']=kst_now()
    return state

def queue_phone_camera_test_pico_alert(packet):
    if not _env_bool('PHONE_CAMERA_PICO_TEST_ALERT', False):
        return {'test_pico_alert_enabled':False}
    camera_id=str(packet.get('camera_id') or 'phone-trash-camera')
    now=time.time()
    min_seconds=_env_int('PHONE_CAMERA_PICO_TEST_MIN_SECONDS',15,1,3600)
    last=float(PHONE_CAMERA_STATE.get('last_test_pico_alert_epoch') or 0)
    if now-last<min_seconds:
        return {'test_pico_alert_enabled':True,'test_pico_alert_queued':False,'reason':'rate_limited','min_seconds':min_seconds}
    detection={'label':'trash','display_label':'phone camera','confidence':1.0,'project_event_type':'obstacle'}
    payload=pico_alert_payload('trash', camera_id, 'phone-test:'+str(packet.get('frame_id') or ''), 'obstacle', detection, packet.get('frame_id',''))
    payload['line1']='PHONE TEST'
    payload['line2']='CAMERA ALERT'
    payload['source']='phone-camera-test'
    payload['phone_camera_test_alert']=True
    result=queue_pico_alert(payload)
    PHONE_CAMERA_STATE['last_test_pico_alert_epoch']=now
    PHONE_CAMERA_STATE['last_test_pico_alert_at_kst']=kst_now()
    return {'test_pico_alert_enabled':True,'test_pico_alert_queued':bool(result.get('queued') or result.get('wifi_queued')),'min_seconds':min_seconds,**result}

def forward_phone_camera_frame(packet):
    body=json.dumps(packet, ensure_ascii=False).encode('utf-8')
    errors=[]
    for base in phone_camera_gpu_bases():
        try:
            req=urllib.request.Request(base + '/api/gpu/frame', data=body, method='POST')
            req.add_header('Content-Type','application/json; charset=utf-8')
            with urllib.request.urlopen(req, timeout=float(os.getenv('PHONE_CAMERA_GPU_TIMEOUT','3.0'))) as res:
                payload=json.loads(res.read().decode('utf-8') or '{}')
            PHONE_CAMERA_STATE.update({
                'sent':int(PHONE_CAMERA_STATE.get('sent') or 0)+1,
                'last_status':'accepted' if payload.get('accepted') else 'sent',
                'last_error':'',
                'last_forward_base':base,
                'last_result':payload,
                'last_sent_at_kst':kst_now(),
                'last_frame_id':packet.get('frame_id',''),
                'last_camera_id':packet.get('camera_id',''),
                'last_width':int((packet.get('metrics') or {}).get('width') or 0),
                'last_height':int((packet.get('metrics') or {}).get('height') or 0),
            })
            return {'accepted':True,'forward_base':base,'gpu_result':payload,'phone_camera':phone_camera_status_payload(packet.get('camera_id'))}
        except Exception as exc:
            errors.append({'base_url':base,'error':str(exc)[:220]})
    PHONE_CAMERA_STATE.update({
        'failed':int(PHONE_CAMERA_STATE.get('failed') or 0)+1,
        'last_status':'failed',
        'last_error':errors[-1]['error'] if errors else 'gpu_unreachable',
        'last_result':{'errors':errors},
        'last_sent_at_kst':kst_now(),
        'last_frame_id':packet.get('frame_id',''),
        'last_camera_id':packet.get('camera_id',''),
    })
    return {'accepted':False,'errors':errors,'phone_camera':phone_camera_status_payload(packet.get('camera_id'))}

def accept_phone_camera_frame(payload, user=None, remote_address=''):
    if not isinstance(payload, dict):
        return {'accepted':False,'error':'json_object_required','raw_video_storage_enabled':False},400
    jpeg=_strip_data_url_base64(payload.get('jpeg_base64') or payload.get('image') or payload.get('data_url'))
    if not jpeg:
        return {'accepted':False,'error':'jpeg_base64_required','raw_video_storage_enabled':False},400
    max_len=int(os.getenv('PHONE_CAMERA_MAX_BASE64_BYTES','1800000'))
    if len(jpeg)>max_len:
        return {'accepted':False,'error':'image_too_large','max_base64_bytes':max_len,'raw_video_storage_enabled':False},413
    camera_id=_limited_phone_text(payload.get('camera_id') or 'phone-trash-camera')
    frame_id=_limited_phone_text(payload.get('frame_id') or ('phone-' + str(int(time.time()*1000))))
    metrics=dict(payload.get('metrics') or {})
    for key in ['width','height','capture_interval_ms','client_epoch_ms']:
        if key in payload and key not in metrics:
            metrics[key]=payload.get(key)
    metrics.update({
        'source':'phone_camera',
        'remote_address':_limited_phone_text(remote_address,80),
        'operator_id':_limited_phone_text((user or {}).get('employee_id',''),80),
    })
    packet={
        'camera_id':camera_id,
        'frame_id':frame_id,
        'source_node_id':'phone-browser-camera',
        'jpeg_base64':jpeg,
        'metrics':metrics,
        'raw_video_storage_enabled':False,
    }
    test_pico_alert=queue_phone_camera_test_pico_alert(packet)
    result=forward_phone_camera_frame(packet)
    result['test_pico_alert']=test_pico_alert
    if not result.get('accepted') and test_pico_alert.get('test_pico_alert_queued'):
        result['accepted']=True
        result['gpu_unreachable_but_test_pico_alert_queued']=True
        result['phone_camera']=phone_camera_status_payload(camera_id)
    return result,202 if result.get('accepted') else 502

def product_api_payload(resource, query=None):
    if resource not in PRODUCT_RESOURCES:
        return {'error':'unknown resource','items':[],'data_policy':'real_user_entered_data_only'}
    if resource=='operator-menus':
        return {'resource':resource,'items':[],'writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'reads_product_row':False,'data_policy':'real_user_entered_data_only','menu_contract':OPERATOR_MENU_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='map-markers':
        return {'resource':resource,'items':[],'cctv_markers':[],'event_markers':[],'writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'reads_product_row':False,'external_call_attempted':False,'data_policy':'real_user_entered_data_only','marker_contract':MAP_MARKERS_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='operational-summary':
        return operational_summary_payload()
    if resource=='cctv-registration-preview':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','preview_contract':CCTV_PREVIEW_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='cctv-registration-save':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','save_contract':CCTV_SAVE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='cctv-edit':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','edit_contract':CCTV_EDIT_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='cctv-detail':
        return validate_cctv_detail(query or {})
    if resource=='cctv-statistics':
        return cctv_statistics_payload()
    if resource=='sejong-cctv-status':
        return sejong_cctv_status_payload()
    if resource=='detection-mechanism':
        return detection_mechanism_payload()
    if resource=='model-adaptation':
        return model_adaptation_status_payload()
    if resource=='camera-nodes':
        return {'resource':resource,'items':[],'total_count':0,'writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'reads_product_row':False,'external_call_attempted':False,'raw_video_storage_enabled':False,'data_policy':'real_user_entered_data_only','node_contract':CAMERA_NODES_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='camera-node-registration-save':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','save_contract':CAMERA_NODE_REGISTRATION_SAVE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='camera-sender-readiness':
        return camera_sender_readiness_payload()
    if resource=='webrtc-signaling-readiness':
        return webrtc_signaling_readiness_payload()
    if resource=='webrtc-session-preview':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','preview_contract':WEBRTC_SESSION_PREVIEW_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='live-view-quality-gate':
        return live_view_quality_gate_payload()
    if resource=='live-view-quality-evidence-preview':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','preview_contract':LIVE_VIEW_QUALITY_EVIDENCE_PREVIEW_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='live-view-gate-approval-checklist':
        return {'resource':resource,'items':[],'writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'network_attempted':False,'camera_attempted':False,'sender_started':False,'gpu_attempted':False,'raw_video_storage_enabled':False,'real_gate_passed':False,'data_policy':'real_user_entered_data_only','approval_checklist_contract':LIVE_VIEW_GATE_APPROVAL_CHECKLIST_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='live-view-storage-policy':
        return {'resource':resource,'items':[],'writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'network_attempted':False,'camera_attempted':False,'sender_started':False,'gpu_attempted':False,'raw_video_storage_enabled':False,'frame_snapshot_storage_enabled':False,'clip_export_enabled':False,'retention_policy_enabled':False,'data_policy':'real_user_entered_data_only','storage_policy_contract':LIVE_VIEW_STORAGE_POLICY_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='camera-gpu-cpu-video-pipeline':
        return video_pipeline_readiness_payload()
    if resource=='overlay-boxes':
        now_ms=int(time.time()*1000)
        display_min_stationary=float(os.getenv('DISPLAY_MIN_STATIONARY_SECONDS','3'))
        def _display_worthy(d):
            # 관제구역(ROI) 밖만 표시 제외. 원거리 작은 차량도 '차량' 박스로 표시하고,
            # 이벤트 승격(사고)은 워커가 근거리+정지 게이트로 별도 판정한다.
            event_type=str(d.get('project_event_type') or '')
            if event_type in ('animal_appearance','animal_dead') and d.get('outside_road_roi_allowed') is True:
                return True
            if d.get('in_analysis_roi') is False:
                return False
            return event_type in ('obstacle','animal_appearance','pothole','animal_dead','vehicle','accident','accident_candidate','ignored_context')
        cameras={}
        for cid,v in OVERLAY_BOXES_BY_CAMERA.items():
            if now_ms-v['epoch_ms']>=3000:
                continue
            shown=[d for d in (v['detections'] or []) if _display_worthy(d)]
            trash=[d for d in shown if detection_is_trash(d)]
            cameras[cid]={'detections':shown,'metrics':v['metrics'],'frame_id':v['frame_id'],'age_ms':now_ms-v['epoch_ms'],'trash_detected':bool(trash),'trash_detection_count':len(trash)}
        return {'resource':'overlay-boxes','cameras':cameras,'updated_at_kst':kst_now(),'raw_video_storage_enabled':False}
    if resource=='dashboard-overlay-latest':
        return latest_overlay_payload()
    if resource=='dashboard-webrtc-overlay-session-latest':
        return latest_webrtc_overlay_session_payload()
    if resource=='event-clip-request-save':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','save_contract':EVENT_CLIP_REQUEST_SAVE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='camera-connections':
        return {'resource':resource,'items':[],'total_count':0,'writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'external_call_attempted':False,'raw_video_storage_enabled':False,'data_policy':'real_user_entered_data_only','connection_contract':CAMERA_CONNECTION_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='camera-connection-preview':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','preview_contract':CAMERA_CONNECTION_PREVIEW_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='events':
        return validate_events_filter(query or {})
    if resource=='events-detail':
        return validate_events_detail(query or {})
    if resource=='event-statistics':
        return event_statistics_payload()
    if resource=='ai-recommendations':
        return validate_ai_recommendations(query or {})
    if resource=='events-status-update':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','update_contract':EVENTS_STATUS_UPDATE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='events-assignment-save':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','save_contract':EVENTS_ASSIGNMENT_SAVE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='events-escalation-save':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','save_contract':EVENTS_ESCALATION_SAVE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='events-review-note-save':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','save_contract':EVENTS_REVIEW_NOTE_SAVE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='events-follow-up-save':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','save_contract':EVENTS_FOLLOW_UP_SAVE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='action-logs':
        return validate_action_logs_filter(query or {})
    if resource=='action-log-statistics':
        return action_log_statistics_payload()
    if resource=='action-log-detail':
        return validate_action_log_detail(query or {})
    if resource=='action-log-save':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','save_contract':ACTION_LOG_SAVE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='jurisdictions':
        return validate_jurisdictions_filter(query or {})
    if resource=='jurisdiction-statistics':
        return jurisdiction_statistics_payload()
    if resource=='jurisdictions-detail':
        return validate_jurisdiction_detail(query or {})
    if resource=='jurisdictions-registration-save':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','save_contract':JURISDICTIONS_SAVE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='jurisdictions-edit':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','edit_contract':JURISDICTIONS_EDIT_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='reports':
        return validate_reports_filter(query or {})
    if resource=='reports-detail':
        return validate_report_detail(query or {})
    if resource=='reports-request-save':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','save_contract':REPORTS_REQUEST_SAVE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='report-statistics':
        return report_statistics_payload()
    if resource=='reports-export-request':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','export_contract':REPORTS_EXPORT_REQUEST_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='settings':
        return validate_settings_filter(query or {})
    if resource=='settings-detail':
        return validate_settings_detail(query or {})
    if resource=='settings-save':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','save_contract':SETTINGS_SAVE_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='settings-reset':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','reset_contract':SETTINGS_RESET_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='kakao-geocode-preview':
        return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','geocode_preview_contract':KAKAO_GEOCODE_PREVIEW_CONTRACT,'updated_at_kst':kst_now()}
    if resource=='cctv':
        return validate_cctv_filter(query or {})
    return {'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','updated_at_kst':kst_now()}
def operator_product_page(user):
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ABC ROAD 관제 화면</title><style>{CSS}</style></head><body><header><div><strong>ABC ROAD CCTV</strong><span>로그인: {html.escape(user['display_name'])}</span></div><nav><a href="/operator/dashboard">실시간 관제</a><a href="/operator/product">관제 메뉴</a><a href="/logout">로그아웃</a></nav></header><main><section class="hero"><h1>관제 화면</h1><p>관제사가 지도에서 CCTV를 찾고, 등록하고, 영상을 확인하고, 이벤트를 처리하는 화면입니다.</p><p>사용법은 별도 문서로 분리했습니다: 관제사 CCTV 등록 · 카메라 연결 사용법</p></section><nav aria-label="관제 메뉴 바로가기"><a href="#map">지도</a><a href="#cctv">CCTV 관리</a><a href="#events">이벤트</a><a href="#action-logs">조치 로그</a><a href="#jurisdictions">관할/연락처</a><a href="#reports">보고서</a><a href="#settings">설정</a></nav><section class="grid" aria-label="관제 메뉴"><article><h2>로그인/권한 안내</h2><div class="empty">등록된 사원 계정으로만 접속합니다.<br>회원가입과 외부 로그인은 사용하지 않습니다.<br>비밀번호 원문은 저장하지 않고 권한에 따라 메뉴를 사용합니다.</div></article><article id="map"><h2>지도</h2><div class="empty"><b>주소 확인용 지도 영역</b><br>지도 사용 준비 전입니다.<br>저장 전 위치 확인 영역이며, 등록된 CCTV 위치만 표시합니다.</div></article><article><h2>지도 표시 항목 준비</h2><div class="empty">등록된 CCTV 위치와 실제 이벤트 위치만 표시합니다.<br>현재 지도 표시 항목은 비어 있습니다.<br>지도 키 연결 전에는 외부 지도 호출 없이 표시 항목 계약만 준비합니다.</div></article><article id="cctv"><h2>CCTV 관리</h2><div class="empty"><b>관제사가 할 일</b><br>1. CCTV 이름을 정합니다.<br>2. 주소와 설치 위치를 입력합니다.<br>3. 지도에서 위치를 확인합니다.<br>4. 연결할 카메라 장치를 선택합니다.<br><br>등록된 실제 카메라 목록이 없습니다.<br>CCTV 상태별 보기: 전체 / 정상 / 오프라인 / 검토중<br>비활성 포함: 선택 전<br>실제 CCTV 등록 전에는 목록과 위치가 비어 있습니다.<br>현재 등록된 CCTV가 없어 목록은 비어 있습니다.</div></article><article><h2>CCTV 등록</h2><form method="post" action="/api/product/cctv-registration-save" class="empty"><b>CCTV 등록</b><br><label>CCTV 이름<input name="operator_label" required></label><label>주소<input name="address_text" required></label><label>설치 위치 설명<input name="location_note" required></label><label>위도<input name="lat" required></label><label>경도<input name="lng" required></label><label>실시간 영상 연결 참조<input name="source_ref" required></label><button>실제 CCTV 저장</button></form></article><article><h2>CCTV 통계 준비</h2><div class="empty">정상 0 / 오프라인 0 / 비활성 0 / 검토중 0<br>실제 CCTV 등록 전에는 통계가 모두 0입니다.<br>제품 DB 조회 없이 빈 상태 계약만 준비합니다.</div></article><article><h2>CCTV 상세 확인 준비</h2><div class="empty">선택한 실제 CCTV가 없습니다.<br>상세 내용은 실제 CCTV 등록 후 표시합니다.<br>현재는 CCTV 식별자 확인만 준비되어 있습니다.</div></article><article><h2>실시간 영상 연결 준비</h2><div class="empty">연결된 실제 카메라가 없습니다.<br>연결된 실제 카메라가 없습니다.<br>원본 영상 저장 없이 실시간 보기만 준비합니다.<br>카메라가 연결되면 이 자리에서 실시간 영상을 확인합니다.<br>초기에는 원본 영상을 저장하지 않습니다.</div></article><article><h2>카메라 장치 준비</h2><div class="empty"><b>관제사가 고를 항목</b><br>카메라 장치 등록<br>등록된 실제 카메라 장치가 없습니다.<br>장치 등록 전에는 연결 상태를 표시하지 않습니다.<br>원본 영상 저장은 사용하지 않습니다.<br>장치 이름: 예) 노트북-1<br>카메라 이름: 예) 로지텍 C920 USB 카메라 / 노트북 내장 카메라<br>설치 위치: 예) 사무실 확인 / 교차로 북측<br><br>등록된 실제 카메라 장치가 없어 현재 목록은 비어 있습니다.</div></article><article><h2>카메라 송신 준비</h2><div class="empty">센더 받기 / 연결 방법<br>센더는 카메라가 연결된 노트북에서 실행하는 작은 도구입니다.<br>최종 화면에는 “센더 받기”, “연결 방법 보기”, “카메라 연결 확인” 버튼을 둡니다.<br>실제 카메라 연결은 아직 실행하지 않았습니다.<br>장치 식별자와 연결 참조가 준비되면 확인합니다.<br>사용법 문서: 관제사 CCTV 등록 · 카메라 연결 사용법</div></article><article><h2>실시간 연결 중계 준비</h2><div class="empty">중계 서버 연결은 아직 실행하지 않았습니다.<br>주소와 방 식별자가 준비되면 연결 전 상태만 확인합니다.<br>아직 연결된 카메라가 없습니다.<br>카메라가 연결되면 정상 / 끊김 / 확인 필요 상태로 표시합니다.<br>복잡한 설정값은 관제 화면에 보이지 않게 합니다.<br>연결 상태: 연결 전</div></article><article><h2>실시간 연결 확인 준비</h2><p class="empty">현재는 연결 전 입력 확인만 준비되어 있습니다. 카메라 연결 확인은 아직 실행하지 않습니다.</p><form method="post" action="#"><label>연결 대상 CCTV<input name="camera_id" disabled></label><label>실시간 영상 연결 참조<input name="source_ref" disabled></label><label>연결 방식<input name="transport" disabled></label><label>연결 표시명<input name="connection_label" disabled></label><button type="button" disabled>연결 확인 준비 중</button></form></article><article><h2>영상 품질 확인 기준</h2><div class="empty">실제 카메라 품질 확인은 아직 실행하지 않았습니다.<br>통과 기준 25fps / 목표 30fps<br>1920×1080 입력 유지, 중복 프레임 0 목표, 지연 100ms 목표를 분리해 표시합니다.</div></article><article><h2>품질 확인 결과 입력 준비</h2><p class="empty">현재는 품질 수치 입력 확인만 준비되어 있습니다. 실제 통과 판정은 아직 하지 않습니다.</p><form method="post" action="#"><label>확인 대상 CCTV<input name="camera_id" disabled></label><label>확인 해상도<input name="observed_resolution" disabled></label><label>확인 FPS<input name="observed_fps" disabled></label><label>중복 프레임<input name="duplicate_frames" disabled></label><label>지연 시간(ms)<input name="latency_ms" disabled></label><label>반복 확인 횟수<input name="check_rounds" disabled></label><button type="button" disabled>결과 확인 준비 중</button></form></article><article><h2>실제 카메라 확인 전 필요 조건</h2><div class="empty">실제 카메라 품질 통과 판정 전에는 사용자 승인과 실제 CCTV 등록이 필요합니다.<br>현재는 확인 목록만 표시하며 카메라, 중계, GPU, 원본 저장은 실행하지 않습니다.<br>필요 조건: 실제 CCTV 등록, 카메라 장치 승인, 송신 설정 준비, 반복 확인 증거.</div></article><article><h2>영상 저장 정책 준비</h2><div class="empty">원본 영상 저장은 현재 사용하지 않습니다.<br>프레임 캡처, 클립 내보내기, 보관 기간 정책도 비활성 상태입니다.<br>별도 승인 전에는 실시간 보기 정책만 표시합니다.</div></article><article><h2>이벤트 클립 요청 준비</h2><div class="empty">이벤트 전후 클립 저장은 아직 사용하지 않습니다.<br>승인 전에는 원본 영상이나 클립을 저장하지 않습니다.<br>현재는 요청 입력 조건만 확인하고 저장은 연결하지 않습니다.</div></article><article id="events"><h2>이벤트</h2><div class="empty">수신된 실제 이벤트가 없습니다.<br>상태별 보기: 전체 / 접수 / 배정 / 해결 / 오탐<br>이벤트 유형별 보기: 사고 / 포트홀 / 야생동물 / 장애물 / 기타<br>실제 이벤트 수신 전에는 목록과 집계가 비어 있습니다.</div></article><article><h2>이벤트 통계 준비</h2><div class="empty">접수 0 / 배정 0 / 해결 0 / 오탐 0<br>사고 0 / 포트홀 0 / 야생동물 0 / 장애물 0 / 기타 0<br>실제 이벤트 수신 전에는 통계가 모두 0입니다.</div></article><article><h2>이벤트 상세 확인 준비</h2><div class="empty">선택한 실제 이벤트가 없습니다.<br>상세 정보는 실제 이벤트 수신 후 표시합니다.<br>현재는 이벤트 식별자 확인만 준비되어 있습니다.</div></article><article><h2>AI 추천 준비</h2><div class="empty">추천에 필요한 실제 이벤트가 없습니다.<br>추천에 필요한 데이터가 아직 없습니다.<br>AI는 추천만 제공하고 관제사가 최종 선택합니다.</div></article><article><h2>이벤트 상태 변경 준비</h2><p class="empty">현재는 변경 전 확인만 준비되어 있습니다. 이벤트 상태 저장은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>상태 변경 대상 이벤트<input name="event_id" disabled></label><label>변경할 상태<input name="event_status" disabled></label><label>담당자<input name="operator_id" disabled></label><label>상태 변경 메모<input name="status_note" disabled></label><button type="button" disabled>변경 준비 중</button></form></article><article><h2>이벤트 담당 배정 준비</h2><p class="empty">현재는 배정 전 확인만 준비되어 있습니다. 이벤트 담당 배정 저장은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>배정 대상 이벤트<input name="event_id" disabled></label><label>배정받을 담당자<input name="assignee_operator_id" disabled></label><label>배정한 담당자<input name="assigned_by" disabled></label><label>배정 메모<input name="assignment_note" disabled></label><button type="button" disabled>배정 준비 중</button></form></article><article><h2>이벤트 관할 이관 준비</h2><p class="empty">현재는 이관 전 확인만 준비되어 있습니다. 이벤트 관할 이관 저장은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>이관 대상 이벤트<input name="event_id" disabled></label><label>이관할 관할/연락처<input name="escalation_target" disabled></label><label>이관 요청자<input name="requested_by" disabled></label><label>이관 메모<input name="escalation_note" disabled></label><button type="button" disabled>이관 준비 중</button></form></article><article><h2>이벤트 검토 메모 준비</h2><p class="empty">현재는 검토 메모 입력 형태만 준비되어 있습니다. 이벤트 검토 메모 저장은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>검토 대상 이벤트<input name="event_id" disabled></label><label>검토한 담당자<input name="reviewed_by" disabled></label><label>검토 상태<input name="review_status" disabled></label><label>검토 메모<input name="review_note" disabled></label><button type="button" disabled>검토 메모 준비 중</button></form></article><article><h2>이벤트 후속 확인 준비</h2><p class="empty">현재는 후속 확인 입력 형태만 준비되어 있습니다. 이벤트 후속 확인 저장은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>후속 확인 대상 이벤트<input name="event_id" disabled></label><label>후속 확인 시간<input name="follow_up_at" disabled></label><label>요청자<input name="requested_by" disabled></label><label>후속 확인 메모<input name="follow_up_note" disabled></label><button type="button" disabled>후속 확인 준비 중</button></form></article><article id="action-logs"><h2>조치 로그</h2><div class="empty">기록된 실제 조치 내역이 없습니다.<br>조치 유형별 보기: 신고 / 대체관할 / 오탐 / 보류 / 해결<br>실제 조치 전에는 목록과 집계가 비어 있습니다.</div></article><article><h2>조치 통계 준비</h2><div class="empty">신고 0 / 대체관할 0 / 오탐 0 / 보류 0 / 해결 0<br>실제 조치 기록 생성 전에는 통계가 모두 0입니다.</div></article><article><h2>조치 상세 확인 준비</h2><div class="empty">선택한 실제 조치 기록이 없습니다.<br>상세 내용은 실제 조치 기록 생성 후 표시합니다.<br>현재는 조치 기록 식별자 확인만 준비되어 있습니다.</div></article><article><h2>조치 작성 준비</h2><p class="empty">현재는 작성 전 확인만 준비되어 있습니다. 조치 저장은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>조치 대상 이벤트<input name="event_id" disabled></label><label>조치 유형<input name="action_type" disabled></label><label>담당자<input name="operator_id" disabled></label><label>조치 내용<input name="action_note" disabled></label><button type="button" disabled>저장 준비 중</button></form></article><article id="jurisdictions"><h2>관할/연락처</h2><div class="empty">등록된 실제 관할 정보가 없습니다.<br>관할 유형별 보기: 경찰 / 소방 / 도로관리 / 지자체 / 기타<br>실제 관할 등록 전에는 목록과 연락처가 비어 있습니다.</div></article><article><h2>관할 통계 준비</h2><div class="empty">경찰 0 / 소방 0 / 도로관리 0 / 지자체 0 / 기타 0<br>활성 0 / 비활성 0<br>실제 관할 등록 전에는 통계가 모두 0입니다.</div></article><article><h2>관할 상세 확인 준비</h2><div class="empty">선택한 실제 관할 정보가 없습니다.<br>상세 내용은 실제 관할 등록 후 표시합니다.<br>현재는 관할 식별자 확인만 준비되어 있습니다.</div></article><article><h2>관할 등록 준비</h2><p class="empty">현재는 등록 전 확인만 준비되어 있습니다. 관할 등록은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>관할명<input name="name" disabled></label><label>관할 유형<input name="jurisdiction_type" disabled></label><label>담당 지역<input name="region" disabled></label><label>주소<input name="address_text" disabled></label><label>연락처 표시명<input name="contact_label" disabled></label><label>연락처 참조<input name="phone_ref" disabled></label><button type="button" disabled>등록 준비 중</button></form></article><article><h2>관할 수정 준비</h2><p class="empty">현재는 수정 전 확인만 준비되어 있습니다. 관할 수정과 비활성화 저장은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>수정 대상 관할<input name="jurisdiction_id" disabled></label><label>관할명<input name="name" disabled></label><label>활성 여부<input name="is_active" disabled></label><button type="button" disabled>수정 준비 중</button></form></article><article id="reports"><h2>보고서</h2><div class="empty">생성된 실제 보고서가 없습니다.<br>기간별 보기: 일간 / 주간 / 월간<br>기본 항목: CCTV 수 / 이벤트 수 / 조치 수 / 미처리 수 / 관할 미등록 수<br>실제 운영 데이터가 생기기 전에는 목록과 집계가 비어 있습니다.</div></article><article><h2>보고서 상세 확인 준비</h2><div class="empty">선택한 실제 보고서가 없습니다.<br>상세 내용은 실제 운영 보고서 생성 후 표시합니다.<br>현재는 보고서 식별자 확인만 준비되어 있습니다.</div></article><article><h2>보고서 생성 요청 준비</h2><p class="empty">현재는 요청 전 확인만 준비되어 있습니다. 보고서 생성 요청 저장은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>보고서 유형<input name="report_type" disabled></label><label>보고 기간 시작<input name="period_start" disabled></label><label>보고 기간 종료<input name="period_end" disabled></label><label>요청자<input name="created_by" disabled></label><button type="button" disabled>요청 준비 중</button></form></article><article><h2>보고서 통계 준비</h2><div class="empty">일간 0 / 주간 0 / 월간 0<br>요청 0 / 완료 0 / 내보내기 0<br>실제 보고서 생성 전에는 통계가 모두 0입니다.</div></article><article><h2>보고서 내보내기 준비</h2><p class="empty">현재는 내보내기 입력 형태만 준비되어 있습니다. 보고서 파일 생성은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>내보낼 보고서<input name="report_id" disabled></label><label>내보내기 형식<input name="export_format" disabled></label><label>요청자<input name="requested_by" disabled></label><label>내보내기 메모<input name="export_note" disabled></label><button type="button" disabled>내보내기 준비 중</button></form></article><article id="settings"><h2>설정</h2><div class="empty">적용된 관제 설정이 없습니다.<br>설정 항목별 보기: 지도 보기 / 이벤트 알림 / 영상 배치 / 보고서 기본 기간<br>실제 관제 설정 전에는 목록과 적용 상태가 비어 있습니다.</div></article><article><h2>설정 상세 확인 준비</h2><div class="empty">선택한 실제 설정이 없습니다.<br>상세 내용은 실제 관제 설정 저장 후 표시합니다.<br>현재는 설정 식별자 확인만 준비되어 있습니다.</div></article><article><h2>설정 저장 준비</h2><p class="empty">현재는 저장 전 확인만 준비되어 있습니다. 설정 저장은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>설정 항목<input name="setting_key" disabled></label><label>설정 범위<input name="scope" disabled></label><label>설정 값<input name="setting_value" disabled></label><button type="button" disabled>저장 준비 중</button></form></article><article><h2>설정 초기화 준비</h2><p class="empty">설정 초기화는 아직 연결하지 않았습니다. 현재는 초기화 대상과 설정 항목 확인만 준비되어 있습니다.</p><form method="post" action="#"><label>초기화 대상 사원<input name="operator_id" disabled></label><label>초기화할 설정<input name="setting_key" disabled></label><label>설정 범위<input name="scope" disabled></label><button type="button" disabled>초기화 준비 중</button></form></article></section><section class="grid" aria-label="CCTV 등록"><article><h2>CCTV 등록 준비</h2><p class="empty">현재는 등록 양식 검토 단계이며 저장은 아직 연결하지 않았습니다. 저장 전 입력 확인만 준비되어 있습니다.</p><form method="post" action="#"><label>CCTV 이름<input name="operator_label" disabled></label><label>주소<input name="address_text" disabled></label><button type="button" disabled>주소 변환 확인</button><p class="empty"><b>주소 확인 상태</b><br>주소를 입력하면 저장 전 위치 확인을 준비합니다.<br>실제 위치 후보 없음</p><label>설치 위치 설명<input name="location_note" disabled></label><label>위도<input name="lat" disabled></label><label>경도<input name="lng" disabled></label><label>실시간 영상 연결 참조<input name="source_ref" disabled></label><button type="button" disabled>입력 확인 준비 중</button><button type="button" disabled>저장 준비 중</button></form></article><article><h2>CCTV 수정 준비</h2><p class="empty">선택한 CCTV가 없습니다. 실제 등록된 CCTV를 선택한 뒤 이름, 주소, 위치, 연결 참조, 상태를 수정할 수 있게 준비합니다.</p><form method="post" action="#"><label>선택한 CCTV<input name="camera_id" disabled></label><label>상태<select name="status" disabled><option>active</option><option>inactive</option></select></label><button type="button" disabled>수정 저장 준비 중</button><button type="button" disabled>비활성화 준비 중</button></form></article></section></main></body></html>'''


# Real operator-facing local functionality. Existing /api/product/* contract endpoints stay
# conservative for backwards-compatible safety tests; the menu pages below use /api/operator/*.
OPERATOR_FEATURES={
    'cctv': {'label':'CCTV 관리','kind':'cctv','required':['operator_label','address_text','location_note','lat','lng','source_ref','status'],'fields':[('operator_label','CCTV 이름'),('address_text','주소'),('location_note','설치 위치'),('lat','위도'),('lng','경도'),('camera_index','선택한 카메라 번호'),('camera_label','선택한 카메라 이름'),('source_ref','카메라 연결 번호'),('status','상태')]},
    'camera-nodes': {'label':'카메라 등록','kind':'camera-node','required':['device_label','camera_index','camera_label','source_ref','transport'],'fields':[('device_label','장치 이름'),('camera_index','선택한 카메라 번호'),('camera_label','선택한 카메라 이름'),('source_ref','카메라 연결 번호'),('transport','연결 방식'),('location_note','설치 위치')]},
    'events': {'label':'이벤트','kind':'event','required':['title','event_type','event_status'],'fields':[('title','이벤트 제목'),('event_type','유형'),('event_status','상태'),('address_text','위치/주소'),('operator_note','메모')]},
    'action-logs': {'label':'조치 로그','kind':'action-log','required':['title','action_type','operator_note'],'fields':[('title','조치 제목'),('action_type','조치 유형'),('operator_note','조치 내용'),('status','상태')]},
    'jurisdictions': {'label':'관할/연락처','kind':'jurisdiction','required':['title','jurisdiction_type','contact_label'],'fields':[('title','관할명'),('jurisdiction_type','관할 유형'),('region','담당 지역'),('address_text','주소'),('contact_label','연락처 표시명'),('phone_ref','연락처')]},
    'reports': {'label':'보고서','kind':'report','required':['title','report_type','period_start','period_end'],'fields':[('title','보고서명'),('report_type','보고서 유형'),('period_start','기간 시작'),('period_end','기간 종료'),('operator_note','요청 메모')]},
    'settings': {'label':'설정','kind':'setting','required':['setting_key','setting_value'],'fields':[('setting_key','설정 항목'),('setting_value','설정 값'),('scope','적용 범위'),('operator_note','메모')]},
}
OPERATOR_FIELD_PLACEHOLDERS={
    'operator_label':'예: 충북대 정문 CCTV',
    'address_text':'예: 충북 청주시 서원구 충대로 1',
    'location_note':'예: 정문 앞 교차로 북측 폴대',
    'lat':'예: 36.6285',
    'lng':'예: 127.4574',
    'source_ref':'예: 1  (등록 시 자동 발급되는 카메라 연결 번호)',
    'device_label':'예: 정문 노트북 카메라',
    'camera_index':'예: 0',
    'camera_label':'예: 노트북 내장 카메라 또는 C920 USB 카메라',
    'title':'예: 교차로 낙하물 신고',
    'operator_note':'예: 관제사가 확인 후 담당 기관에 전달',
    'region':'예: 청주 서원구',
    'contact_label':'예: 교통상황실 주간 담당',
    'phone_ref':'예: 043-000-0000',
    'setting_key':'예: 영상 표시 방식',
    'setting_value':'예: 지도 우선 표시',
    'period_start':'예: 2026-07-01',
    'period_end':'예: 2026-07-31',
    'transport':'연결 방식을 선택하세요',
    'event_type':'이벤트 유형을 선택하세요',
    'event_status':'처리 상태를 선택하세요',
    'action_type':'조치 유형을 선택하세요',
    'status':'상태를 선택하세요',
}
OPERATOR_FIELD_HELP={
    'operator_label':'목록과 지도에서 보이는 CCTV 이름입니다.',
    'address_text':'주소 확인 버튼을 누르면 Kakao 주소 결과로 위도·경도를 자동 저장합니다.',
    'location_note':'주소보다 더 구체적인 설치 지점입니다. 예: 정문 앞 교차로 북측 폴대.',
    'source_ref':'관제 DB와 센더를 묶는 카메라 연결 번호입니다. 예: DB source_ref=1이면 센더도 --camera-id 1 --webrtc-room-id 1로 실행합니다.',
    'camera_index':'센더의 카메라 찾기 결과에서 원하는 화면이 보이는 번호입니다.',
    'camera_label':'관제사가 구분할 수 있는 이름입니다. 예: 노트북 내장 카메라, USB 웹캠, C920 USB 카메라.',
    'status':'현재 운영 상태입니다. 직접 입력하지 말고 목록에서 선택합니다.',
}
OPERATOR_SELECT_OPTIONS={
    'status':[('pending_connection','연결 대기'),('active','정상'),('offline','연결 끊김'),('review','확인 필요'),('inactive','사용 안 함'),('resolved','완료'),('reported','전달 완료')],
    'transport':[('webrtc','WebRTC'),('mjpeg','MJPEG fallback')],
    'event_type':[('accident','사고'),('obstacle','장애물'),('congestion','정체'),('hazard','위험물'),('weather','기상'),('other','기타')],
    'event_status':[('open','미확인'),('assigned','담당 배정'),('resolved','완료'),('dismissed','오인')],
    'action_type':[('report','신고 전달'),('dispatch','출동 요청'),('monitor','모니터링'),('close','종결')],
    'jurisdiction_type':[('police','경찰'),('fire','소방'),('road','도로관리'),('local_gov','지자체'),('other','기타')],
    'report_type':[('daily','일일'),('weekly','주간'),('incident','사건'),('custom','사용자 지정')],
    'scope':[('personal','개인'),('team','팀'),('center','센터')],
}
OPERATOR_DB_STORAGE_POLICY={
    'status_indexed_column':True,
    'lat_lng_real_columns':True,
    'kind_indexed_column':True,
    'flexible_payload_column':'data_json',
    'reason':'자주 검색/지도 표시하는 kind/status/lat/lng/address는 컬럼으로 분리하고, 메뉴별 추가값만 JSON에 보관합니다.',
}

def operator_field_html(name, label, required=False, value=''):
    req=' required' if required else ''
    placeholder=OPERATOR_FIELD_PLACEHOLDERS.get(name,'')
    help_text=OPERATOR_FIELD_HELP.get(name,'')
    help_html='<small class="field-help">{}</small>'.format(html.escape(help_text)) if help_text else ''
    if name in OPERATOR_SELECT_OPTIONS:
        opts=[]
        for opt_value,opt_label in OPERATOR_SELECT_OPTIONS[name]:
            selected=' selected' if str(value or '')==opt_value else ''
            opts.append('<option value="{}"{}>{}</option>'.format(html.escape(opt_value), selected, html.escape(opt_label)))
        prompt='<option value="">{}</option>'.format(html.escape(placeholder or '선택하세요'))
        return '<label>{}<select name="{}"{}>{}{}</select>{}</label>'.format(html.escape(label), html.escape(name), req, prompt, ''.join(opts), help_html)
    inputmode=' inputmode="decimal"' if name in ('lat','lng') else ''
    ph=' placeholder="{}"'.format(html.escape(placeholder, quote=True)) if placeholder else ''
    val=' value="{}"'.format(html.escape(str(value), quote=True)) if value else ''
    return '<label>{}<input name="{}"{}{}{}{}>{}</label>'.format(html.escape(label), html.escape(name), req, ph, inputmode, val, help_html)

def operator_db_conn():
    PRODUCT_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn=sqlite3.connect(PRODUCT_DB_PATH)
    conn.row_factory=sqlite3.Row
    conn.execute('CREATE TABLE IF NOT EXISTS operator_records (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL, lat REAL, lng REAL, address_text TEXT, data_json TEXT NOT NULL, created_at_kst TEXT NOT NULL, updated_at_kst TEXT NOT NULL)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_operator_records_kind ON operator_records(kind)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_operator_records_status ON operator_records(kind,status)')
    conn.commit()
    return conn

def operator_row_to_item(row):
    data=json.loads(row['data_json']) if row['data_json'] else {}
    if row['kind']=='cctv':
        connection_id=str(data.get('source_ref') or '').strip()
        if connection_id:
            data.setdefault('camera_connection_id', connection_id)
            data.setdefault('camera_id', connection_id)
            data.setdefault('webrtc_room_id', connection_id)
            data.setdefault('sender_command_camera_id', connection_id)
            data.setdefault('sender_command_webrtc_room_id', connection_id)
    data.update({'id':row['id'],'kind':row['kind'],'title':row['title'],'status':row['status'],'lat':row['lat'],'lng':row['lng'],'address_text':row['address_text'],'created_at_kst':row['created_at_kst'],'updated_at_kst':row['updated_at_kst']})
    return data

def operator_list(kind):
    conn=operator_db_conn()
    try:
        rows=conn.execute('SELECT * FROM operator_records WHERE kind=? ORDER BY updated_at_kst DESC, title ASC',(kind,)).fetchall()
        return [operator_row_to_item(r) for r in rows]
    finally:
        conn.close()

def operator_get(record_id):
    conn=operator_db_conn()
    try:
        row=conn.execute('SELECT * FROM operator_records WHERE id=?',(record_id,)).fetchone()
        return operator_row_to_item(row) if row else None
    finally:
        conn.close()

SEJONG_TEXT='\uc138\uc885'
SEJONG_CCTV_BBOX={'min_lng':127.05,'max_lng':127.42,'min_lat':36.41,'max_lat':36.73}
SEJONG_CCTV_PUBLIC_DATA_URL='https://www.data.go.kr/data/15098288/openapi.do'
ITS_CCTV_OPEN_DATA_URL='https://www.its.go.kr/opendata/opendataList?service=cctv'
SEJONG_TRAFFIC_CCTV_PAGE_URL='https://bis.sejong.go.kr/web/atms/atms_map.view?type=1'

def _has_env_any(names):
    return any(bool((os.getenv(name) or '').strip()) for name in names)

def _in_sejong_bbox(lat, lng):
    try:
        lat=float(lat); lng=float(lng)
    except (TypeError, ValueError):
        return False
    return (SEJONG_CCTV_BBOX['min_lat'] <= lat <= SEJONG_CCTV_BBOX['max_lat']
        and SEJONG_CCTV_BBOX['min_lng'] <= lng <= SEJONG_CCTV_BBOX['max_lng'])

def is_sejong_cctv_item(item):
    text=' '.join(str(item.get(k) or '') for k in ('title','operator_label','address_text','emd','region','location_note'))
    return SEJONG_TEXT in text or _in_sejong_bbox(item.get('lat'), item.get('lng'))

def sejong_cctv_status_payload():
    cctv=operator_list('cctv')
    sejong=[item for item in cctv if is_sejong_cctv_item(item)]
    analyzing=set(analyzing_camera_ids())
    stream_ready=_has_env_any(['ITS_API_KEY'])
    inventory_ready=_has_env_any(['SEJONG_CCTV_SERVICE_KEY','DATA_GO_KR_SERVICE_KEY','PUBLIC_DATA_SERVICE_KEY'])
    samples=[]
    stream_connected_count=0
    for item in sejong[:8]:
        camera_id=flat_camera_id(item)
        live_analyzing=bool(camera_id and camera_id in analyzing)
        has_stream=bool(item.get('hls_url') or item.get('webrtc_room_id') or item.get('camera_label') or live_analyzing)
        if has_stream:
            stream_connected_count+=1
        samples.append({
            'camera_id':camera_id,
            'title':item.get('title',''),
            'status':item.get('status',''),
            'address_text':item.get('address_text') or '',
            'lat':item.get('lat'),
            'lng':item.get('lng'),
            'source':item.get('source') or item.get('data_source') or '',
            'has_stream':has_stream,
            'is_live_analyzing':live_analyzing,
        })
    for item in sejong[8:]:
        camera_id=flat_camera_id(item)
        if item.get('hls_url') or item.get('webrtc_room_id') or item.get('camera_label') or (camera_id and camera_id in analyzing):
            stream_connected_count+=1
    runtime_stream_ready=stream_connected_count>0
    return {
        'resource':'sejong-cctv-status',
        'target_region':'Sejong Special Self-Governing City',
        'bounding_box_wgs84':dict(SEJONG_CCTV_BBOX),
        'registered_cctv_count':len(cctv),
        'registered_sejong_cctv_count':len(sejong),
        'active_sejong_cctv_count':sum(1 for item in sejong if item.get('status')=='active'),
        'stream_connected_sejong_cctv_count':stream_connected_count,
        'currently_analyzing_sejong_camera_ids':sorted(camera_id for camera_id in analyzing if any(flat_camera_id(item)==camera_id for item in sejong)),
        'items_preview':samples,
        'import_readiness':{
            'its_stream_import_ready':stream_ready,
            'its_stream_required_env':['ITS_API_KEY'],
            'its_stream_optional_env':['KAKAO_REST_API_KEY'],
            'its_stream_import_command':'python scripts/import_its_cctv.py --apply',
            'sejong_bis_live_page_url':SEJONG_TRAFFIC_CCTV_PAGE_URL,
            'sejong_bis_live_requires_env':[],
            'sejong_bis_live_currently_connected':runtime_stream_ready,
            'sejong_bis_live_import_command':'python scripts/import_sejong_bis_cctv.py --apply',
            'sejong_inventory_import_ready':inventory_ready,
            'sejong_inventory_required_env':['SEJONG_CCTV_SERVICE_KEY'],
            'sejong_inventory_import_command':'python scripts/import_sejong_cctv.py --apply',
        },
        'official_sources':[
            {'label':'Sejong public CCTV inventory','url':SEJONG_CCTV_PUBLIC_DATA_URL,'purpose':'location and management metadata'},
            {'label':'ITS CCTV video open data','url':ITS_CCTV_OPEN_DATA_URL,'purpose':'road CCTV HLS stream metadata'},
            {'label':'Sejong traffic CCTV page','url':SEJONG_TRAFFIC_CCTV_PAGE_URL,'purpose':'live traffic CCTV list and HLS playback'},
        ],
        'needs_user_action':not (stream_ready or inventory_ready or runtime_stream_ready),
        'blocked_item':'official API key or active Sejong HLS worker required' if not (stream_ready or inventory_ready or runtime_stream_ready) else '',
        'data_policy':'real_public_or_operator_entered_cctv_only',
        'seed_product_data_inserted':False,
        'raw_video_storage_enabled':False,
        'updated_at_kst':kst_now(),
    }

def detection_mechanism_payload():
    try:
        min_confidence=float(os.getenv('EVENT_MIN_CONFIDENCE','0.5'))
    except (TypeError, ValueError):
        min_confidence=0.5
    try:
        dedup_window=int(os.getenv('EVENT_DEDUP_WINDOW_SECONDS','300'))
    except (TypeError, ValueError):
        dedup_window=300
    overlay=latest_overlay_payload()
    event_types=['accident','obstacle','pothole','animal_dead','animal_appearance','other']
    return {
        'resource':'detection-mechanism',
        'pipeline_steps':[
            {'step':'camera_ingest','summary':'A registered CCTV sender or stream provides live frames to the CPU dashboard/gateway.'},
            {'step':'gpu_analysis','summary':'The GPU worker analyzes frames and returns labels, confidence, boxes, ROI flags, and event eligibility metadata.'},
            {'step':'overlay_display','summary':'The dashboard shows fresh boxes for project event classes only; raw video bytes are not stored.'},
            {'step':'event_persistence','summary':'Eligible detections become operator event rows after confidence and duplicate checks.'},
            {'step':'operator_action','summary':'The operator reviews, dismisses, assigns, resolves, or reports each event; actions are audit records.'},
        ],
        'event_creation_rules':{
            'accepted_event_types':event_types,
            'min_confidence':min_confidence,
            'dedup_window_seconds':dedup_window,
            'event_eligible_false':'suppressed as non-event motion or non-actionable object',
            'duplicate_rule':'same camera and event type creates at most one event inside the dedup window',
            'event_position_source':'registered camera location',
        },
        'display_rules':{
            'fresh_overlay_window_ms':ANALYZING_FRESH_MS,
            'target_frame_policy':target_frame_policy(),
            'shown_project_types':['obstacle','animal_appearance','pothole','animal_dead','vehicle','accident','accident_candidate'],
        },
        'current_status':{
            'latest_overlay_received':bool(overlay.get('has_overlay_frame')),
            'latest_overlay_fresh':bool(overlay.get('overlay_fresh')),
            'analyzing_camera_ids':sorted(analyzing_camera_ids()),
        },
        'storage_policy':{
            'raw_video_storage_enabled':False,
            'stored_detection_fields':['camera_id','frame_id','event_type','confidence','bbox_xyxy','metrics','gpu_node_id'],
        },
        'updated_at_kst':kst_now(),
    }


# ── ITS 오픈API 스트림 URL 자동 갱신 ──
# ITS(cctvsec.ktict.co.kr) URL은 호출마다 회전하는 서명 토큰이라 저장분이 TTL 후 만료된다.
# 주기적으로 재조회해 source='its_openapi' 카메라의 hls_url을 최신화한다. (세종 정적 URL은 대상 아님)
ITS_REFRESH_BBOX={'minX':127.05,'maxX':127.42,'minY':36.41,'maxY':36.73}
ITS_REFRESH_INTERVAL_SEC=int(os.getenv('ITS_REFRESH_INTERVAL_SEC','1800'))  # 30분 (토큰 TTL보다 짧게)

def _fetch_its_stream_map():
    """ITS OpenAPI에서 세종 bbox CCTV의 {이름: 최신 hls_url} 반환."""
    key=(os.getenv('ITS_API_KEY') or '').strip()
    if not key:
        return {}, 'ITS_API_KEY_missing'
    import ssl as _ssl
    ctx=_ssl.create_default_context(); ctx.check_hostname=False; ctx.verify_mode=_ssl.CERT_NONE
    out={}
    for road_type in ('its','ex'):
        params={'apiKey':key,'type':road_type,'cctvType':'1',
                'minX':ITS_REFRESH_BBOX['minX'],'maxX':ITS_REFRESH_BBOX['maxX'],
                'minY':ITS_REFRESH_BBOX['minY'],'maxY':ITS_REFRESH_BBOX['maxY'],'getType':'json'}
        url='https://openapi.its.go.kr:9443/cctvInfo?'+urllib.parse.urlencode(params)
        try:
            with urllib.request.urlopen(url, timeout=20, context=ctx) as res:
                payload=json.loads(res.read().decode('utf-8'))
        except Exception:
            continue
        data=((payload.get('response') or {}).get('data')) or []
        if isinstance(data, dict): data=[data]
        for row in data:
            name=str(row.get('cctvname') or '').strip()
            u=str(row.get('cctvurl') or '').strip()
            if name and u:
                out[name]=u
    return out, ('ok' if out else 'empty')

def refresh_its_stream_urls():
    """저장된 ITS 카메라의 hls_url을 최신 토큰 URL로 교체. (반환: 통계)"""
    stream_map, status=_fetch_its_stream_map()
    if not stream_map:
        return {'updated':0,'status':status}
    conn=operator_db_conn()
    updated=0
    try:
        rows=conn.execute("SELECT id,title,data_json FROM operator_records WHERE kind='cctv'").fetchall()
        now=kst_now()
        for r in rows:
            try: d=json.loads(r['data_json'] or '{}')
            except Exception: continue
            if str(d.get('source') or '')!='its_openapi':
                continue
            new_url=stream_map.get(str(r['title'] or '').strip())
            if new_url and new_url!=str(d.get('hls_url') or ''):
                d['hls_url']=new_url
                d['stream_url_refreshed_at_kst']=now
                conn.execute("UPDATE operator_records SET data_json=?, updated_at_kst=? WHERE id=?",
                             (json.dumps(d, ensure_ascii=False), now, r['id']))
                updated+=1
        conn.commit()
    finally:
        conn.close()
    return {'updated':updated,'status':status,'source_streams':len(stream_map)}

def _its_refresh_loop():
    while True:
        try:
            res=refresh_its_stream_urls()
            if res.get('updated') or res.get('status')!='ok':
                print(f"{kst_now()} ITS stream URL refresh: {res}", flush=True)
        except Exception as exc:
            print(f"{kst_now()} ITS refresh error: {str(exc)[:200]}", flush=True)
        time.sleep(max(300, ITS_REFRESH_INTERVAL_SEC))

def start_its_refresh_thread():
    if (os.getenv('ITS_API_KEY') or '').strip():
        threading.Thread(target=_its_refresh_loop, daemon=True).start()
        print(f"{kst_now()} ITS stream URL auto-refresh enabled (every {ITS_REFRESH_INTERVAL_SEC}s)", flush=True)
    else:
        print(f"{kst_now()} ITS refresh disabled (ITS_API_KEY not set)", flush=True)


def normalize_cctv_status_for_product_db(status):
    return 'active' if status in ('active','streaming','normal') else 'offline' if status in ('offline','disconnected') else 'inactive' if status=='inactive' else 'pending_review'


def product_db_supabase_config():
    base=(os.getenv('SUPABASE_REST_URL') or '').strip().rstrip('/')
    if not base:
        project_url=(os.getenv('SUPABASE_URL') or os.getenv('NEXT_PUBLIC_SUPABASE_URL') or '').strip().rstrip('/')
        base=(project_url + '/rest/v1').rstrip('/') if project_url else ''
    key=(os.getenv('SUPABASE_SERVICE_ROLE_KEY') or os.getenv('SUPABASE_SECRET_KEY') or '').strip()
    return base, key


def supabase_rest_json(method, path, payload=None, query='', prefer='return=representation'):
    base,key=product_db_supabase_config()
    if not base or not key:
        return None, {'reason':'SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY missing'}
    url=base.rstrip('/') + '/' + path.lstrip('/') + (('?' + query.lstrip('?')) if query else '')
    body=json.dumps(payload, ensure_ascii=False).encode('utf-8') if payload is not None else None
    headers={'apikey':key,'Authorization':'Bearer '+key,'Accept':'application/json'}
    if payload is not None:
        headers['Content-Type']='application/json; charset=utf-8'
        headers['Prefer']=prefer
    req=urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=int(os.getenv('SUPABASE_REST_TIMEOUT_SECONDS','10'))) as resp:
            raw=resp.read().decode('utf-8','replace')
            return json.loads(raw) if raw else None, None
    except urllib.error.HTTPError as exc:
        raw=exc.read().decode('utf-8','replace')[:500]
        return None, {'reason':'supabase rest http error','status':exc.code,'body':raw}
    except Exception as exc:
        return None, {'reason':'supabase rest request failed','error':str(exc)[:240]}


def sync_cctv_to_product_db(data):
    """Mirror operator CCTV metadata to Supabase/PostGIS product DB.

    Stores metadata only: no frame bytes and no raw video. Uses server-side service-role
    credentials from runtime env; the response never returns secret values.
    """
    if os.getenv('PYTEST_CURRENT_TEST') and os.getenv('ALLOW_PRODUCT_DB_SYNC_DURING_TESTS')!='1':
        return {'enabled':False,'synced':False,'reason':'disabled during pytest','raw_video_storage_enabled':False}
    try:
        lat=float(data.get('lat'))
        lng=float(data.get('lng'))
    except Exception:
        return {'enabled':True,'synced':False,'reason':'lat/lng invalid','raw_video_storage_enabled':False}
    source_ref=str(data.get('source_ref') or data.get('camera_connection_id') or '').strip()
    if not source_ref:
        return {'enabled':True,'synced':False,'reason':'source_ref missing','raw_video_storage_enabled':False}
    base,key=product_db_supabase_config()
    if not base or not key:
        return {'enabled':False,'synced':False,'reason':'SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY missing','raw_video_storage_enabled':False}
    operator_label=str(data.get('operator_label') or data.get('title') or 'CCTV').strip()
    address_text=str(data.get('address_text') or '').strip()
    location_note=str(data.get('location_note') or '').strip()
    status=normalize_cctv_status_for_product_db(str(data.get('status') or 'pending_review'))
    operator_note='camera_connection_id={}; camera_index={}; camera_label={}'.format(source_ref, str(data.get('camera_index') or ''), str(data.get('camera_label') or ''))
    camera_payload={
        'operator_label':operator_label,
        'status':status,
        'address_text':address_text,
        'location_note':location_note,
        'lat':lat,
        'lng':lng,
        'geom':'POINT({} {})'.format(lng, lat),
        'source_ref':source_ref,
        'operator_note':operator_note,
    }
    query='source_ref=eq.{}&select=id,source_ref'.format(urllib.parse.quote(source_ref, safe=''))
    existing,err=supabase_rest_json('GET','cctv_cameras',query=query)
    if err:
        return {'enabled':True,'synced':False,'reason':err.get('reason','supabase select failed'),'error':str(err)[:240],'raw_video_storage_enabled':False}
    if existing:
        camera_id=str(existing[0].get('id'))
        patch_query='id=eq.{}&select=id,source_ref'.format(urllib.parse.quote(camera_id, safe=''))
        saved,err=supabase_rest_json('PATCH','cctv_cameras',camera_payload,query=patch_query)
    else:
        saved,err=supabase_rest_json('POST','cctv_cameras',camera_payload)
    if err:
        return {'enabled':True,'synced':False,'reason':err.get('reason','supabase save failed'),'error':str(err)[:240],'raw_video_storage_enabled':False}
    row=(saved or existing or [{}])[0]
    camera_id=str(row.get('id') or '')
    endpoint_sync={'attempted':False,'synced':False}
    if camera_id:
        endpoint_payload={'camera_id':camera_id,'transport':'webrtc','endpoint_ref':source_ref,'is_active':True}
        endpoint_sync={'attempted':True,'synced':False}
        endpoint_query='camera_id=eq.{}&endpoint_ref=eq.{}&transport=eq.webrtc&select=id'.format(urllib.parse.quote(camera_id, safe=''), urllib.parse.quote(source_ref, safe=''))
        endpoint_existing,endpoint_err=supabase_rest_json('GET','cctv_stream_endpoints',query=endpoint_query)
        if endpoint_err:
            endpoint_sync['error']=str(endpoint_err)[:200]
        elif endpoint_existing:
            endpoint_id=str(endpoint_existing[0].get('id'))
            _,endpoint_err=supabase_rest_json('PATCH','cctv_stream_endpoints',endpoint_payload,query='id=eq.{}'.format(urllib.parse.quote(endpoint_id, safe='')))
            endpoint_sync['synced']=not bool(endpoint_err)
            if endpoint_err:
                endpoint_sync['error']=str(endpoint_err)[:200]
        else:
            _,endpoint_err=supabase_rest_json('POST','cctv_stream_endpoints',endpoint_payload)
            endpoint_sync['synced']=not bool(endpoint_err)
            if endpoint_err:
                endpoint_sync['error']=str(endpoint_err)[:200]
    return {'enabled':True,'synced':True,'camera_id':camera_id,'source_ref':source_ref,'endpoint_sync':endpoint_sync,'raw_video_storage_enabled':False}


ROAD_EVENT_STATUS_MAP={'open':'open','assigned':'assigned','resolved':'resolved','dismissed':'resolved'}
_SUPABASE_CAMERA_UUID_CACHE={}


def supabase_camera_uuid_for_connection(source_ref):
    """Resolve a local camera connection number to the Supabase cctv_cameras uuid."""
    source_ref=str(source_ref or '').strip()
    if not source_ref:
        return None
    if source_ref in _SUPABASE_CAMERA_UUID_CACHE:
        return _SUPABASE_CAMERA_UUID_CACHE[source_ref]
    rows,err=supabase_rest_json('GET','cctv_cameras',query='source_ref=eq.{}&select=id'.format(urllib.parse.quote(source_ref, safe='')))
    if err or not rows:
        return None
    camera_uuid=str(rows[0].get('id') or '') or None
    if camera_uuid:
        _SUPABASE_CAMERA_UUID_CACHE[source_ref]=camera_uuid
    return camera_uuid


def kst_text_to_iso(value):
    text=str(value or '').replace(' KST','').strip()
    try:
        return datetime.datetime.strptime(text,'%Y-%m-%d %H:%M:%S').replace(tzinfo=KST).isoformat()
    except Exception:
        return datetime.datetime.now(KST).isoformat()


def road_event_payload_from_record(record_id, data, occurred_at_kst=None, lat=None, lng=None):
    """Build a Supabase road_events row from a local event record (metadata only).

    The local record uuid is reused as road_events.id so later status updates and
    deletes can address the mirrored row without a mapping table.
    """
    event_status=ROAD_EVENT_STATUS_MAP.get(str(data.get('event_status') or data.get('status') or 'open').strip(),'open')
    payload={
        'id':str(record_id),
        'event_type':str(data.get('event_type') or 'other').strip() or 'other',
        'event_status':event_status,
        'occurred_at':kst_text_to_iso(occurred_at_kst),
    }
    camera_uuid=supabase_camera_uuid_for_connection(data.get('camera_id') or data.get('camera_connection_id') or data.get('source_ref'))
    if camera_uuid:
        payload['camera_id']=camera_uuid
    if lat is not None and lng is not None:
        payload['lat']=lat
        payload['lng']=lng
    return payload


def sync_road_events_to_product_db(payloads):
    """Mirror local event rows to Supabase road_events with one id-preserving upsert.

    Metadata only: no frame bytes and no raw video. Service-role credentials come
    from runtime env; the response never returns secret values.
    """
    if not payloads:
        return {'enabled':False,'synced':False,'reason':'no_payloads','raw_video_storage_enabled':False}
    if os.getenv('PYTEST_CURRENT_TEST') and os.getenv('ALLOW_PRODUCT_DB_SYNC_DURING_TESTS')!='1':
        return {'enabled':False,'synced':False,'reason':'disabled during pytest','raw_video_storage_enabled':False}
    base,key=product_db_supabase_config()
    if not base or not key:
        return {'enabled':False,'synced':False,'reason':'SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY missing','raw_video_storage_enabled':False}
    saved,err=supabase_rest_json('POST','road_events',payloads,query='on_conflict=id',prefer='resolution=merge-duplicates,return=representation')
    if err:
        return {'enabled':True,'synced':False,'reason':err.get('reason','supabase save failed'),'error':str(err)[:240],'raw_video_storage_enabled':False}
    return {'enabled':True,'synced':True,'synced_count':len(saved or payloads),'raw_video_storage_enabled':False}


def update_road_event_in_product_db(record_id, data, lat=None, lng=None):
    """PATCH the mirrored road_events row for a local event update (id match only)."""
    base,key=product_db_supabase_config()
    if not base or not key:
        return {'enabled':False,'synced':False,'reason':'SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY missing','raw_video_storage_enabled':False}
    if os.getenv('PYTEST_CURRENT_TEST') and os.getenv('ALLOW_PRODUCT_DB_SYNC_DURING_TESTS')!='1':
        return {'enabled':False,'synced':False,'reason':'disabled during pytest','raw_video_storage_enabled':False}
    fields={
        'event_type':str(data.get('event_type') or 'other').strip() or 'other',
        'event_status':ROAD_EVENT_STATUS_MAP.get(str(data.get('event_status') or data.get('status') or 'open').strip(),'open'),
    }
    if lat is not None and lng is not None:
        fields['lat']=lat
        fields['lng']=lng
    saved,err=supabase_rest_json('PATCH','road_events',fields,query='id=eq.{}&select=id'.format(urllib.parse.quote(str(record_id), safe='')))
    if err:
        return {'enabled':True,'synced':False,'reason':err.get('reason','supabase update failed'),'error':str(err)[:240],'raw_video_storage_enabled':False}
    return {'enabled':True,'synced':bool(saved),'reason':None if saved else 'row_not_mirrored_yet','raw_video_storage_enabled':False}


def delete_road_event_from_product_db(record_id):
    """DELETE the mirrored road_events row when the local event record is deleted."""
    base,key=product_db_supabase_config()
    if not base or not key:
        return {'enabled':False,'synced':False,'reason':'SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY missing','raw_video_storage_enabled':False}
    if os.getenv('PYTEST_CURRENT_TEST') and os.getenv('ALLOW_PRODUCT_DB_SYNC_DURING_TESTS')!='1':
        return {'enabled':False,'synced':False,'reason':'disabled during pytest','raw_video_storage_enabled':False}
    _,err=supabase_rest_json('DELETE','road_events',query='id=eq.{}'.format(urllib.parse.quote(str(record_id), safe='')))
    if err:
        return {'enabled':True,'synced':False,'reason':err.get('reason','supabase delete failed'),'error':str(err)[:240],'raw_video_storage_enabled':False}
    return {'enabled':True,'synced':True,'raw_video_storage_enabled':False}


def sync_action_log_to_product_db(event_id, operator_id, action_type, note):
    """Mirror one operator action log row to Supabase (append-only audit trail)."""
    base,key=product_db_supabase_config()
    if not base or not key:
        return {'enabled':False,'synced':False,'reason':'SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY missing'}
    if os.getenv('PYTEST_CURRENT_TEST') and os.getenv('ALLOW_PRODUCT_DB_SYNC_DURING_TESTS')!='1':
        return {'enabled':False,'synced':False,'reason':'disabled during pytest'}
    payload={'event_id':str(event_id),'operator_id':str(operator_id or 'operator'),'action_type':str(action_type),'action_note':str(note or '')}
    _,err=supabase_rest_json('POST','operator_action_logs',payload)
    if err:
        return {'enabled':True,'synced':False,'reason':err.get('reason','supabase save failed'),'error':str(err)[:240]}
    return {'enabled':True,'synced':True}


# ── 이벤트 유형 → 관할 추천 규칙 (실무 전파 체계 매핑, 데이터로 유지) ──
EVENT_TYPE_LABELS={'accident':'사고','obstacle':'장애물','congestion':'정체','hazard':'위험물','weather':'기상','pothole':'포트홀','animal_dead':'로드킬','animal_appearance':'동물 출현','other':'기타'}
EVENT_JURISDICTION_ROUTING={
    'accident':['police','fire'],
    'congestion':['police'],
    'obstacle':['local_gov','police'],
    'pothole':['local_gov'],
    'animal_dead':['local_gov'],
    'weather':['local_gov','fire'],
    'animal_appearance':['fire','local_gov'],
    'hazard':['fire','police'],
    'other':[],
}
JURISDICTION_TYPE_LABELS={'police':'경찰','fire':'소방','road':'도로관리','local_gov':'지자체(도로관리)','other':'기타'}
# 조치 버튼 → 이벤트 상태 (memo는 상태 불변, 기록만 추가)
EVENT_ACTION_STATUS={'self_handle':'assigned','report':'assigned','dismiss':'dismissed','resolve':'resolved','memo':None}
EVENT_ACTION_LABELS={'self_handle':'자체 처리','report':'신고 전달','dismiss':'오탐 처리','resolve':'해결 완료','memo':'메모'}
EVENT_ACTION_LOG_TYPE={'self_handle':'dispatch','report':'report','dismiss':'close','resolve':'close','memo':'monitor'}


def flat_camera_id(item):
    """Camera connection id from a flattened operator_list item (data_json merged to top level)."""
    return str(item.get('camera_connection_id') or item.get('camera_id') or item.get('source_ref') or '').strip()


def recommended_jurisdictions_for_event(event_type, lat=None, lng=None):
    """Return registered jurisdictions ordered by routing priority (nearest first within a type)."""
    routing=EVENT_JURISDICTION_ROUTING.get(str(event_type or 'other'), [])
    if not routing:
        return []
    pool=operator_list('jurisdiction')
    def dist(item):
        try:
            return (float(item.get('lat'))-float(lat))**2 + (float(item.get('lng'))-float(lng))**2
        except Exception:
            return 1e9
    out=[]
    for jtype in routing:
        matches=[j for j in pool if str(j.get('jurisdiction_type') or '')==jtype]
        if lat is not None and lng is not None:
            matches.sort(key=dist)
        for j in matches[:1]:
            out.append({'name':j.get('title',''),'jurisdiction_type':jtype,
                'type_label':JURISDICTION_TYPE_LABELS.get(jtype,jtype),
                'phone_ref':str(j.get('phone_ref') or ''),'contact_label':str(j.get('contact_label') or ''),
                'recommended':not out})
    return out


def event_summary_for_panel(event):
    etype=str(event.get('event_type') or 'other')
    return {'id':event.get('id'),'title':event.get('title',''),'event_type':etype,
        'event_type_label':EVENT_TYPE_LABELS.get(etype,etype),
        'event_status':str(event.get('event_status') or event.get('status') or 'open'),
        'confidence':event.get('confidence'),'source':str(event.get('source') or ('manual_operator' if event.get('operator_id') else 'ai_detection')),
        'created_at_kst':event.get('created_at_kst',''),'updated_at_kst':event.get('updated_at_kst',''),
        'image_url':(('/api/event-image?id=' + str(event.get('id'))) if event.get('event_frame_saved') else None),
        'vlm':event.get('vlm'),
        'display_label':event.get('display_label') or event.get('source_model_label') or '',
        'frame_id':event.get('frame_id') or '',
        'bbox_xyxy':event.get('bbox_xyxy'),
        'metrics':event.get('metrics') or {},
        'raw_video_storage_enabled':False}


def detection_visual_evidence_payload(camera_id):
    camera_id=str(camera_id or '').strip()
    if not camera_id:
        return {'available':False,'raw_video_storage_enabled':False,'frame_snapshot_storage_enabled':False}
    encoded=urllib.parse.quote(camera_id, safe='')
    image_url='/stream/dashboard-overlay.mjpg?camera_id=' + encoded + '&fps=2&pbuf=1'
    now_ms=int(time.time()*1000)
    entry=OVERLAY_BOXES_BY_CAMERA.get(camera_id) or {}
    age_ms=(now_ms-int(entry.get('epoch_ms',0))) if entry.get('epoch_ms') else None
    detections=entry.get('detections') or []
    metrics=entry.get('metrics') or {}
    return {
        'available':bool(image_url),
        'preview_image_url':image_url,
        'preview_transport':'live_mjpeg_overlay',
        'overlay_fresh':age_ms is not None and age_ms < ANALYZING_FRESH_MS,
        'age_ms':age_ms,
        'frame_id':entry.get('frame_id') or '',
        'detections':detections[:10],
        'detection_count':len(detections),
        'metrics':metrics,
        'raw_video_storage_enabled':False,
        'frame_snapshot_storage_enabled':False,
        'data_policy':'live_preview_only_no_frame_storage',
    }


def operator_camera_panel_payload(camera_id, event_id=''):
    """Everything the fullscreen viewer side panel needs, in one call."""
    camera_id=str(camera_id or '').strip()
    event_id=str(event_id or '').strip()
    cams=operator_list('cctv')
    cam=next((c for c in cams if flat_camera_id(c)==camera_id), None)
    if not cam:
        return {'error':'camera not found','camera_id':camera_id}
    events=[e for e in operator_list('event') if str(e.get('camera_id') or '').strip()==camera_id]
    events.sort(key=lambda e: e.get('created_at_kst',''), reverse=True)
    open_events=[e for e in events if str(e.get('event_status') or e.get('status')) in ('open','assigned')]
    selected=next((e for e in events if str(e.get('id') or '')==event_id), None) if event_id else None
    active=selected or (open_events[0] if open_events else None)
    payload={
        'resource':'operator-camera-panel',
        'camera':{'camera_id':camera_id,'title':cam.get('title',''),'status':cam.get('status',''),
            'status_label':status_label(cam.get('status')),'region':str(cam.get('emd') or ''),
            'address_text':cam.get('address_text') or '','transport':'hls' if cam.get('hls_url') else 'webrtc',
            'lat':cam.get('lat'),'lng':cam.get('lng')},
        'open_event_count':len(open_events),
        'selected_event_id':str(active.get('id') or '') if active else '',
        'active_event':event_summary_for_panel(active) if active else None,
        'recent_events':[event_summary_for_panel(e) for e in events[:5]],
        'recommendations':[],
        'action_logs':[],
        'visual_evidence':detection_visual_evidence_payload(camera_id),
        'event_type_options':[{'value':k,'label':v} for k,v in EVENT_TYPE_LABELS.items()],
        'updated_at_kst':kst_now(),
    }
    if active:
        payload['recommendations']=recommended_jurisdictions_for_event(active.get('event_type'), cam.get('lat'), cam.get('lng'))
        logs=[l for l in operator_list('action-log') if str(l.get('event_id') or '')==str(active.get('id'))]
        logs.sort(key=lambda l: l.get('created_at_kst',''), reverse=True)
        payload['action_logs']=[{'title':l.get('title',''),'note':str(l.get('operator_note') or ''),
            'created_at_kst':l.get('created_at_kst','')} for l in logs[:6]]
    return payload


def operator_event_queue_payload(limit=30):
    """진행 중(미확인·담당 배정) 이벤트 큐 — 관제 화면 우측 상단 표시용."""
    cams={flat_camera_id(c):c.get('title','') for c in operator_list('cctv')}
    items=[]
    for e in operator_list('event'):
        status=str(e.get('event_status') or e.get('status') or '')
        if status not in ('open','assigned'):
            continue
        etype=str(e.get('event_type') or 'other')
        cid=str(e.get('camera_id') or '').strip()
        items.append({
            'id':e.get('id'),
            'event_type':etype,
            'event_type_label':EVENT_TYPE_LABELS.get(etype,etype),
            'event_status':status,
            'camera_id':cid,
            'camera_title':cams.get(cid,''),
            'source':str(e.get('source') or ('manual_operator' if e.get('operator_id') else 'ai_detection')),
            'created_at_kst':e.get('created_at_kst',''),
        })
    items.sort(key=lambda x: x['created_at_kst'], reverse=True)
    items.sort(key=lambda x: x['event_status']!='open')  # 미확인 먼저, 각 그룹 안은 최신순
    return {'resource':'operator-event-queue','items':items[:int(limit)],'open_count':sum(1 for x in items if x['event_status']=='open'),'assigned_count':sum(1 for x in items if x['event_status']=='assigned'),'total_active':len(items),'updated_at_kst':kst_now()}


def operator_event_action(params, user):
    """Apply an operator action to an event: status transition + append-only action log + Supabase mirror."""
    now=kst_now()
    event_id=str(params.get('event_id') or '').strip()
    action=str(params.get('action') or '').strip()
    memo=str(params.get('memo') or '').strip()[:500]
    if action not in EVENT_ACTION_STATUS:
        return {'resource':'operator-event-action','valid':False,'errors':[{'field':'action','message':'허용되지 않는 조치입니다.'}],'updated_at_kst':now}
    if action=='memo' and not memo:
        return {'resource':'operator-event-action','valid':False,'errors':[{'field':'memo','message':'메모 내용을 입력하세요.'}],'updated_at_kst':now}
    conn=operator_db_conn()
    try:
        row=conn.execute("SELECT title, data_json FROM operator_records WHERE id=? AND kind='event'",(event_id,)).fetchone()
        if not row:
            return {'resource':'operator-event-action','valid':False,'errors':[{'field':'event_id','message':'이벤트를 찾을 수 없습니다.'}],'updated_at_kst':now}
        event_title=row['title']
        data=json.loads(row['data_json']) if row['data_json'] else {}
        new_status=EVENT_ACTION_STATUS[action]
        if new_status:
            data['event_status']=new_status
            conn.execute('UPDATE operator_records SET status=?, data_json=?, updated_at_kst=? WHERE id=? AND kind=?',
                (new_status, json.dumps(data, ensure_ascii=False), now, event_id, 'event'))
            conn.commit()
    finally:
        conn.close()
    operator_id=str((user or {}).get('display_name') or (user or {}).get('employee_id') or 'operator')
    action_label=EVENT_ACTION_LABELS[action]
    log_id=str(uuid.uuid4())
    log_data={'title':'{}: {}'.format(action_label, event_title or '이벤트'),'action_type':EVENT_ACTION_LOG_TYPE[action],
        'operator_note':memo,'event_id':event_id,'operator_id':operator_id,'event_action':action}
    conn=operator_db_conn()
    try:
        conn.execute('INSERT INTO operator_records (id,kind,title,status,lat,lng,address_text,data_json,created_at_kst,updated_at_kst) VALUES (?,?,?,?,?,?,?,?,?,?)',
            (log_id,'action-log',log_data['title'],'reported',None,None,None,json.dumps(log_data,ensure_ascii=False),now,now))
        conn.commit()
    finally:
        conn.close()
    event_sync={'enabled':False,'synced':False}
    if new_status:
        event_sync=update_road_event_in_product_db(event_id, {'event_type':data.get('event_type'),'event_status':new_status})
    log_sync=sync_action_log_to_product_db(event_id, operator_id, action, memo or action_label)
    return {'resource':'operator-event-action','valid':True,'event_id':event_id,'action':action,
        'event_status':new_status or str(data.get('event_status') or 'open'),
        'action_log_id':log_id,'product_db_sync':{'event':event_sync,'action_log':log_sync},'updated_at_kst':now}


def operator_manual_event(params, user):
    """Operator registers an event manually while watching the camera; camera/time/position auto-filled."""
    now=kst_now()
    camera_id=str(params.get('camera_id') or '').strip()
    event_type=str(params.get('event_type') or '').strip()
    note=str(params.get('operator_note') or '').strip()[:500]
    if event_type not in EVENT_TYPE_LABELS:
        return {'resource':'operator-manual-event','valid':False,'errors':[{'field':'event_type','message':'이벤트 유형을 선택하세요.'}],'updated_at_kst':now}
    cam=next((c for c in operator_list('cctv') if flat_camera_id(c)==camera_id), None)
    if not cam:
        return {'resource':'operator-manual-event','valid':False,'errors':[{'field':'camera_id','message':'카메라를 찾을 수 없습니다.'}],'updated_at_kst':now}
    operator_id=str((user or {}).get('display_name') or (user or {}).get('employee_id') or 'operator')
    event_id=str(uuid.uuid4())
    title='수동 접수: {}'.format(EVENT_TYPE_LABELS[event_type])
    data={'title':title,'event_type':event_type,'event_status':'open','camera_id':camera_id,
        'operator_note':note,'operator_id':operator_id,'source':'manual_operator','raw_video_storage_enabled':False}
    conn=operator_db_conn()
    try:
        conn.execute('INSERT INTO operator_records (id,kind,title,status,lat,lng,address_text,data_json,created_at_kst,updated_at_kst) VALUES (?,?,?,?,?,?,?,?,?,?)',
            (event_id,'event',title,'open',cam.get('lat'),cam.get('lng'),cam.get('address_text'),json.dumps(data,ensure_ascii=False),now,now))
        conn.commit()
    finally:
        conn.close()
    sync=sync_road_events_to_product_db([road_event_payload_from_record(event_id, data, occurred_at_kst=now, lat=cam.get('lat'), lng=cam.get('lng'))])
    return {'resource':'operator-manual-event','valid':True,'event_id':event_id,'title':title,
        'event_status':'open','product_db_sync':sync,'updated_at_kst':now}


def operator_save(section, params):
    if section not in OPERATOR_FEATURES:
        return {'error':'unknown operator section','section':section}
    spec=OPERATOR_FEATURES[section]; now=kst_now(); errors=[]; data={}
    for field,label in spec['fields']:
        value=str(params.get(field,'')).strip()
        data[field]=value
        if field in spec['required'] and not value:
            errors.append({'field':field,'message':label+' 입력이 필요합니다.'})
        if value and field in OPERATOR_SELECT_OPTIONS and value not in {opt[0] for opt in OPERATOR_SELECT_OPTIONS[field]}:
            errors.append({'field':field,'message':label+' 선택값을 확인하세요.'})
    lat=lng=None
    for fld,lo,hi in [('lat',-90,90),('lng',-180,180)]:
        if data.get(fld):
            try:
                val=float(data[fld])
                if val<lo or val>hi: errors.append({'field':fld,'message':fld+' 범위를 확인하세요.'})
                if fld=='lat': lat=val
                else: lng=val
            except ValueError:
                errors.append({'field':fld,'message':fld+' 숫자 입력이 필요합니다.'})
    if errors:
        return {'resource':'operator-'+section,'valid':False,'errors':errors,'writes_enabled':True,'creates_product_row':False,'items':operator_list(spec['kind']),'db_storage_policy':OPERATOR_DB_STORAGE_POLICY,'updated_at_kst':now}
    title=data.get('title') or data.get('operator_label') or data.get('device_label') or data.get('setting_key') or spec['label']
    status=data.get('status') or data.get('event_status') or 'active'
    if section=='cctv':
        connection_id=str(data.get('source_ref') or '').strip()
        if connection_id:
            data['camera_connection_id']=connection_id
            data['camera_id']=connection_id
            data['webrtc_room_id']=connection_id
            data['sender_command_camera_id']=connection_id
            data['sender_command_webrtc_room_id']=connection_id
    rec_id=str(uuid.uuid4())
    conn=operator_db_conn()
    try:
        product_db_sync={'enabled':False,'synced':False}
        if section=='cctv':
            product_db_sync=sync_cctv_to_product_db(data)
            data['product_db_sync']=product_db_sync
        elif section=='events':
            product_db_sync=sync_road_events_to_product_db([road_event_payload_from_record(rec_id, data, occurred_at_kst=now, lat=lat, lng=lng)])
            data['product_db_sync']=product_db_sync
        conn.execute('INSERT INTO operator_records (id,kind,title,status,lat,lng,address_text,data_json,created_at_kst,updated_at_kst) VALUES (?,?,?,?,?,?,?,?,?,?)', (rec_id,spec['kind'],title,status,lat,lng,data.get('address_text'),json.dumps(data,ensure_ascii=False),now,now))
        conn.commit()
    finally:
        conn.close()
    return {'resource':'operator-'+section,'valid':True,'writes_enabled':True,'creates_product_row':True,'item':operator_get(rec_id),'items':operator_list(spec['kind']),'db_storage_policy':OPERATOR_DB_STORAGE_POLICY,'data_policy':'real_user_entered_data_only','seed_product_data_inserted':False,'raw_video_storage_enabled':False,'updated_at_kst':now}

def operator_validate_data(section, params):
    if section not in OPERATOR_FEATURES:
        return None, None, None, [{'field':'section','message':'알 수 없는 메뉴입니다.'}]
    spec=OPERATOR_FEATURES[section]; errors=[]; data={}
    for field,label in spec['fields']:
        value=str(params.get(field,'')).strip()
        data[field]=value
        if field in spec['required'] and not value:
            errors.append({'field':field,'message':label+' 입력이 필요합니다.'})
        if value and field in OPERATOR_SELECT_OPTIONS and value not in {opt[0] for opt in OPERATOR_SELECT_OPTIONS[field]}:
            errors.append({'field':field,'message':label+' 선택값을 확인하세요.'})
    lat=lng=None
    for fld,lo,hi in [('lat',-90,90),('lng',-180,180)]:
        if data.get(fld):
            try:
                val=float(data[fld])
                if val<lo or val>hi: errors.append({'field':fld,'message':fld+' 범위를 확인하세요.'})
                if fld=='lat': lat=val
                else: lng=val
            except ValueError:
                errors.append({'field':fld,'message':fld+' 숫자 입력이 필요합니다.'})
    return data, lat, lng, errors

def operator_update(section, record_id, params):
    now=kst_now()
    if section not in OPERATOR_FEATURES:
        return {'error':'unknown operator section','section':section}
    spec=OPERATOR_FEATURES[section]
    data, lat, lng, errors=operator_validate_data(section, params)
    if not record_id:
        errors.append({'field':'id','message':'수정할 항목 선택이 필요합니다.'})
    if errors:
        return {'resource':'operator-'+section+'-update','valid':False,'errors':errors,'writes_enabled':True,'updates_product_row':False,'updated_at_kst':now}
    title=data.get('title') or data.get('operator_label') or data.get('device_label') or data.get('setting_key') or spec['label']
    status=data.get('status') or data.get('event_status') or 'active'
    conn=operator_db_conn()
    try:
        if section=='cctv':
            connection_id=str(data.get('source_ref') or '').strip()
            if connection_id:
                data['camera_connection_id']=connection_id
                data['camera_id']=connection_id
                data['webrtc_room_id']=connection_id
                data['sender_command_camera_id']=connection_id
                data['sender_command_webrtc_room_id']=connection_id
                data['product_db_sync']=sync_cctv_to_product_db(data)
        elif section=='events':
            data['product_db_sync']=update_road_event_in_product_db(record_id, data, lat=lat, lng=lng)
        cur=conn.execute('UPDATE operator_records SET title=?, status=?, lat=?, lng=?, address_text=?, data_json=?, updated_at_kst=? WHERE id=? AND kind=?', (title,status,lat,lng,data.get('address_text'),json.dumps(data,ensure_ascii=False),now,record_id,spec['kind']))
        conn.commit()
    finally:
        conn.close()
    item=operator_get(record_id)
    return {'resource':'operator-'+section+'-update','valid':bool(cur.rowcount),'writes_enabled':True,'updates_product_row':bool(cur.rowcount),'item':item,'items':operator_list(spec['kind']),'updated_at_kst':now}

def operator_delete(section, record_id):
    now=kst_now()
    if section not in OPERATOR_FEATURES:
        return {'error':'unknown operator section','section':section}
    spec=OPERATOR_FEATURES[section]
    conn=operator_db_conn()
    try:
        cur=conn.execute('DELETE FROM operator_records WHERE id=? AND kind=?',(record_id,spec['kind']))
        conn.commit()
    finally:
        conn.close()
    product_db_sync={'enabled':False,'synced':False}
    if section=='events' and cur.rowcount:
        product_db_sync=delete_road_event_from_product_db(record_id)
    return {'resource':'operator-'+section+'-delete','valid':bool(cur.rowcount),'writes_enabled':True,'deletes_product_row':bool(cur.rowcount),'product_db_sync':product_db_sync,'items':operator_list(spec['kind']),'updated_at_kst':now}

def operator_api(section):
    if section=='map':
        cctv=operator_list('cctv'); events=operator_list('event')
        markers=[{'id':x['id'],'label':x['title'],'lat':x.get('lat'),'lng':x.get('lng'),'status':x.get('status'),'kind':x.get('kind')} for x in cctv+events if x.get('lat') is not None and x.get('lng') is not None]
        return {'resource':'operator-map','items':markers,'map_provider':'kakao_if_key_configured_else_local_coordinates','external_call_attempted':False,'updated_at_kst':kst_now()}
    if section=='summary':
        return operator_summary()
    if section=='sejong-cctv-status':
        return sejong_cctv_status_payload()
    if section=='detection-mechanism':
        return detection_mechanism_payload()
    if section=='model-adaptation':
        return model_adaptation_status_payload()
    if section not in OPERATOR_FEATURES:
        return {'error':'unknown operator section','section':section}
    spec=OPERATOR_FEATURES[section]
    return {'resource':'operator-'+section,'items':operator_list(spec['kind']),'writes_enabled':True,'reads_product_row':True,'data_policy':'real_user_entered_data_only','updated_at_kst':kst_now()}


def operator_summary():
    cctv=operator_list('cctv')
    events=operator_list('event')
    actions=operator_list('action-log')
    jurisdictions=operator_list('jurisdiction')
    reports=operator_list('report')
    settings=operator_list('setting')
    summary={
        'registered_cctv_count':len(cctv),
        'active_cctv_count':sum(1 for item in cctv if item.get('status')=='active'),
        'offline_cctv_count':sum(1 for item in cctv if item.get('status')=='offline'),
        'inactive_cctv_count':sum(1 for item in cctv if item.get('status')=='inactive'),
        'event_count':len(events),
        'open_event_count':sum(1 for item in events if item.get('status') in ('open','pending','review')),
        'action_count':len(actions),
        'jurisdiction_count':len(jurisdictions),
        'report_count':len(reports),
        'setting_count':len(settings),
    }
    return {'resource':'operator-summary','summary':summary,'writes_enabled':False,'reads_product_row':True,'data_policy':'real_user_entered_data_only','seed_product_data_inserted':False,'raw_video_storage_enabled':False,'updated_at_kst':kst_now()}

def operator_geocode(params):
    address=str(params.get('address_text','')).strip()
    if not address:
        return {'valid':False,'errors':[{'field':'address_text','message':'주소 입력이 필요합니다.'}], 'external_call_attempted':False, 'items':[]}
    key=os.getenv('KAKAO_REST_API_KEY') or os.getenv('KAKAO_LOCAL_REST_API_KEY')
    if not key:
        return {'valid':True,'address_text':address,'items':[],'external_call_attempted':False,'needs_user_action':True,'blocked_item':'KAKAO_REST_API_KEY 필요','message':'Kakao 주소 API 키가 없어 실제 주소 변환은 대기 중입니다. 키를 환경변수로 설정하면 바로 호출합니다.'}
    url='https://dapi.kakao.com/v2/local/search/address.json?'+urllib.parse.urlencode({'query':address})
    req=urllib.request.Request(url,headers={'Authorization':'KakaoAK '+key})
    try:
        with urllib.request.urlopen(req,timeout=5) as r:
            doc=json.loads(r.read().decode())
        items=[{'address_name':d.get('address_name'),'lat':d.get('y'),'lng':d.get('x')} for d in doc.get('documents',[])[:5]]
        return {'valid':True,'address_text':address,'items':items,'external_call_attempted':True,'updated_at_kst':kst_now()}
    except Exception as e:
        return {'valid':False,'address_text':address,'items':[],'external_call_attempted':True,'error':str(e),'updated_at_kst':kst_now()}

def next_camera_connection_id():
    existing=[]
    for item in operator_list('cctv'):
        value=str(item.get('source_ref') or '').strip()
        if value.isdigit():
            existing.append(int(value))
    return str(max(existing, default=0) + 1)

def operator_geocode_to_cctv(params):
    """Convert an operator-entered address with Kakao and persist the chosen result as a real user-entered CCTV row.

    This stores only the operator's label/address/coordinates/reference in the local product DB.
    It never stores raw video and never fabricates rows when Kakao returns no candidate.
    """
    now=kst_now()
    lookup=operator_geocode(params)
    base={'resource':'operator-geocode-to-cctv','writes_enabled':True,'creates_product_row':False,'data_policy':'real_user_entered_data_only','seed_product_data_inserted':False,'raw_video_storage_enabled':False,'updated_at_kst':now,'geocode':lookup}
    errors=[]
    for field,label in [('operator_label','CCTV 이름'),('location_note','설치 위치 설명')]:
        if not str(params.get(field,'')).strip():
            errors.append({'field':field,'message':label+' 입력이 필요합니다.'})
    if not lookup.get('valid'):
        errors.extend(lookup.get('errors') or [{'field':'address_text','message':'주소 변환에 실패했습니다.'}])
    if lookup.get('needs_user_action'):
        base.update({'valid':False,'errors':errors,'needs_user_action':True,'blocked_item':lookup.get('blocked_item'),'message':lookup.get('message'),'items':operator_list('cctv')})
        return base
    if not lookup.get('items'):
        errors.append({'field':'address_text','message':'저장할 Kakao 주소 변환 결과가 없습니다.'})
    if errors:
        base.update({'valid':False,'errors':errors,'items':operator_list('cctv')})
        return base
    selected=lookup['items'][0]
    save_params={
        'operator_label':str(params.get('operator_label','')).strip(),
        'address_text':selected.get('address_name') or str(params.get('address_text','')).strip(),
        'location_note':str(params.get('location_note','')).strip(),
        'lat':str(selected.get('lat','')),
        'lng':str(selected.get('lng','')),
        'camera_index':str(params.get('camera_index','')).strip(),
        'camera_label':str(params.get('camera_label','')).strip(),
        'source_ref':str(params.get('source_ref','')).strip() or next_camera_connection_id(),
        'status':'pending_connection',
    }
    save_params['camera_connection_id']=save_params['source_ref']
    save_params['camera_id']=save_params['source_ref']
    save_params['webrtc_room_id']=save_params['source_ref']
    saved=operator_save('cctv', save_params)
    saved.update({'resource':'operator-geocode-to-cctv','geocode':lookup,'external_call_attempted':lookup.get('external_call_attempted',False),'address_save_flow':'kakao_result_saved_to_cctv','raw_video_storage_enabled':False,'seed_product_data_inserted':False})
    return saved

def camera_sender_download_body():
    sender_path=ROOT/'tools/camera_sender/abc_camera_sender.py'
    return sender_path.read_text()

def camera_sender_update_manifest_payload():
    body=camera_sender_download_body().encode('utf-8')
    return {
        'resource':'camera-sender-update-manifest',
        'filename':'abc_camera_sender.py',
        'download_url':'/downloads/node-agent/camera-sender.py',
        'sha256':hashlib.sha256(body).hexdigest(),
        'bytes':len(body),
        'transport_primary':'webrtc',
        'legacy_jpeg_ingest_enabled':False,
        'raw_video_storage_enabled':False,
        'updated_at_kst':kst_now(),
    }


def operator_form(section):
    spec=OPERATOR_FEATURES[section]
    if section=='cctv':
        intro='CCTV 등록/조회 전용 화면입니다.'
    elif section=='reports':
        intro='보고서 전용 화면입니다. 보고서 통계 준비'
    else:
        intro=spec['label']+' 전용 화면입니다.'
    inputs=''.join(operator_field_html(name, label, name in spec['required']) for name,label in spec['fields'])
    button='실제 CCTV 저장' if section=='cctv' else '저장'
    return '<article><h2>{}</h2><div class="empty">{}</div><form method="post" action="/api/operator/{}" class="empty">{}<button>{}</button></form></article>'.format(html.escape(spec['label']+' 입력'), html.escape(intro), html.escape(section), inputs, button)

def operator_fallback_map_html(markers):
    if markers:
        lats=[float(m['lat']) for m in markers if m.get('lat') is not None]
        lngs=[float(m['lng']) for m in markers if m.get('lng') is not None]
    else:
        lats=[]; lngs=[]
    min_lat,max_lat=(min(lats),max(lats)) if lats else (35.5,38.5)
    min_lng,max_lng=(min(lngs),max(lngs)) if lngs else (126.0,129.5)
    if max_lat==min_lat: max_lat+=0.01; min_lat-=0.01
    if max_lng==min_lng: max_lng+=0.01; min_lng-=0.01
    dots=[]
    for m in markers:
        if m.get('lat') is None or m.get('lng') is None:
            continue
        lat=float(m['lat']); lng=float(m['lng'])
        left=max(4,min(96,((lng-min_lng)/(max_lng-min_lng))*92+4))
        top=max(4,min(96,(1-((lat-min_lat)/(max_lat-min_lat)))*88+6))
        label=html.escape(str(m.get('label','좌표')))
        coord=html.escape(str(m.get('lat'))+','+str(m.get('lng')))
        cls=str(m.get('status_class') or status_class(m.get('status')))
        color={'ok':'#22c55e','danger':'#ef4444','warn':'#f59e0b','off':'#64748b'}.get(cls,'#64748b')
        badge='LIVE' if m.get('live_connected') else ('이벤트 {}'.format(m.get('event_count')) if int(m.get('event_count') or 0)>0 else status_label(m.get('status')))
        dots.append('<div class="fallbackMarker" style="position:absolute;left:{:.1f}%;top:{:.1f}%;transform:translate(-50%,-50%);"><span title="{}" style="display:inline-flex;align-items:center;justify-content:center;min-width:24px;height:24px;border-radius:999px;background:{};color:white;border:3px solid white;box-shadow:0 0 14px {};font-size:11px;font-weight:900">{}</span><b style="display:block;margin-top:4px;background:#09111f;border:1px solid {};border-radius:8px;padding:4px 7px;white-space:nowrap;color:white">{}<br><small>{} · {}</small></b></div>'.format(left,top,html.escape(str(badge)),color,color,html.escape(str(m.get('event_count') or '')),color,label,html.escape(str(badge)),coord))
    if not dots:
        dots.append('<div style="position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);color:#8bd3ff">표시할 CCTV/이벤트 좌표가 없습니다.</div>')
    return '<div class="fallbackMap" style="position:absolute;inset:0;background:linear-gradient(135deg,#0b2336,#123b3a);overflow:hidden"><div style="position:absolute;left:12px;top:10px;background:#09111f;border:1px solid #3b6b9a;border-radius:10px;padding:6px 10px;color:#dbeafe">지도 로딩 전 좌표 표시</div>{}</div>'.format(''.join(dots))

def operator_list_html(section):
    if section=='map':
        payload=operator_api('map')
        rows=''.join('<li>{label} · {lat},{lng} · {status}</li>'.format(label=html.escape(str(i['label'])),lat=html.escape(str(i['lat'])),lng=html.escape(str(i['lng'])),status=html.escape(str(i['status']))) for i in payload['items']) or '<li>지도에 표시할 좌표가 없습니다.</li>'
        js_key=os.getenv('KAKAO_JAVASCRIPT_KEY','').strip()
        markers_json=json.dumps(payload['items'], ensure_ascii=False)
        fallback_map=operator_fallback_map_html(payload['items'])
        if js_key:
            map_block='<div id="operatorMap" style="position:relative;height:420px;border-radius:14px;border:1px solid #26415f;background:#0c1522;overflow:hidden">{}</div><script src="https://dapi.kakao.com/v2/maps/sdk.js?appkey={}"></script><script>const operatorMarkers={};if(window.kakao&&kakao.maps){{const center=operatorMarkers.find(m=>m.lat!==null&&m.lng!==null)||{{lat:36.5,lng:127.8}};const map=new kakao.maps.Map(document.getElementById("operatorMap"),{{center:new kakao.maps.LatLng(Number(center.lat),Number(center.lng)),level:7}});operatorMarkers.forEach(m=>{{if(m.lat===null||m.lng===null)return;const marker=new kakao.maps.Marker({{position:new kakao.maps.LatLng(Number(m.lat),Number(m.lng)),map}});const iw=new kakao.maps.InfoWindow({{content:"<div style=\\"padding:6px;color:#111\\">"+String(m.label)+"</div>"}});kakao.maps.event.addListener(marker,"click",()=>iw.open(map,marker));}});}}</script>'.format(fallback_map, html.escape(js_key, quote=True), markers_json)
        else:
            map_block='<div id="operatorMap" style="position:relative;height:420px;border-radius:14px;border:1px solid #26415f;background:#0c1522;overflow:hidden">{}</div><div class="empty">Kakao JavaScript 키가 없으면 위 좌표 지도를 먼저 표시합니다.</div>'.format(fallback_map)
        return '<article><h2>지도 표시</h2><div class="empty">Kakao 지도 API로 등록 CCTV/이벤트 좌표를 지도에 표시하고, Kakao 주소 변환 결과를 CCTV 저장 흐름에 바로 연결합니다. 저장되는 값은 관제사가 입력한 CCTV 이름/주소/좌표/연결 참조뿐입니다.</div>{}<ul>{}</ul><p><a href="/downloads/camera-sender.py">센더 받기</a></p><div class="empty">노트북에서 센더를 실행한 뒤 CCTV의 카메라/영상 연결 참조에 <b>http://노트북IP:8765/video.mjpg</b> 형식으로 입력합니다. 원본 영상은 저장하지 않습니다.</div><form method="post" action="/api/operator/geocode" class="empty"><label>주소<input name="address_text" required></label><button>주소 좌표 찾기</button></form><form method="post" action="/api/operator/geocode-to-cctv" class="empty"><b>주소 변환 후 CCTV로 저장</b><label>CCTV 이름<input name="operator_label" required></label><label>주소<input name="address_text" required></label><label>설치 위치 설명<input name="location_note" required></label><label>카메라/영상 연결 참조<input name="source_ref" required></label><label>상태<input name="status" value="active"></label><button>Kakao 주소 결과로 CCTV 저장</button></form><form method="post" action="/api/operator/events" class="empty"><b>지도에서 이벤트 신고</b><label>이벤트 제목<input name="title" required></label><label>유형<input name="event_type" value="accident" required></label><label>상태<input name="event_status" value="open" required></label><label>위치/주소<input name="address_text"></label><label>메모<input name="operator_note"></label><button>이벤트 신고</button></form><form method="post" action="/api/operator/action-logs" class="empty"><b>지도에서 조치/신고 처리</b><label>조치 제목<input name="title" required></label><label>조치 유형<input name="action_type" value="report" required></label><label>조치 내용<input name="operator_note" required></label><label>상태<input name="status" value="reported"></label><button>조치 기록</button></form></article>'.format(map_block, rows)
    spec=OPERATOR_FEATURES[section]; items=operator_list(spec['kind'])
    def item_controls(i):
        hidden='<input type="hidden" name="id" value="{}">'.format(html.escape(str(i.get('id',''))))
        carried=''.join('<input type="hidden" name="{}" value="{}">'.format(html.escape(name), html.escape(str(i.get(name,'')))) for name,_ in spec['fields'])
        return '<li><b>{}</b> · {} · {}<form method="post" action="/api/operator/{}/update" class="empty">{}{}<button>수정 저장</button></form><form method="post" action="/api/operator/{}/delete" class="empty">{}<button>삭제</button></form></li>'.format(html.escape(str(i.get('title',''))), html.escape(str(i.get('status',''))), html.escape(str(i.get('updated_at_kst',''))), html.escape(section), hidden, carried, html.escape(section), hidden)
    rows=''.join(item_controls(i) for i in items) or '<li>등록된 실제 데이터가 없습니다.</li>'
    return '<article><h2>{} 목록</h2><ul>{}</ul></article>'.format(html.escape(spec['label']), rows)

PRODUCT_SECTION_LINKS=[
    ('dashboard','실시간 관제','지도 · 영상 · 이벤트를 한 화면에서 처리','/operator/dashboard'),
    ('cctv','CCTV 관리','CCTV 등록, 목록, 상태 확인','/operator/cctv-management'),
    ('events','이벤트 관리','이벤트 접수, 상태, 추천 확인','/operator/events'),
    ('action-logs','조치 로그','관제 조치 작성과 이력 확인','/operator/actions'),
    ('jurisdictions','관할/연락처','관할 기관과 연락처 관리','/operator/jurisdictions'),
    ('reports','보고서','보고서 요청, 통계, 내보내기','/operator/reports'),
    ('settings','설정','관제 화면 개인/팀 설정','/operator/settings'),
]
OPERATOR_ROUTE_ALIASES={
    '/operator/dashboard':'dashboard',
    '/operator/cctv-management':'cctv',
    '/operator/events':'events',
    '/operator/actions':'action-logs',
    '/operator/jurisdictions':'jurisdictions',
    '/operator/reports':'reports',
    '/operator/settings':'settings',
}
def operator_section_intro(section):
    if section=='map':
        return operator_list_html('map')
    if section in OPERATOR_FEATURES:
        return operator_form(section)+operator_list_html(section)
    return '<article><h2>없는 메뉴</h2><div class="empty">선택한 메뉴를 찾을 수 없습니다.</div></article>'








# Image-based operator UI rebuild: light control-room layout backed only by real local DB rows.
def status_label(status):
    mapping={'pending_connection':'연결 대기','active':'정상','normal':'정상','open':'미확인','pending':'처리 중','review':'확인 필요','resolved':'완료','reported':'전달 완료','offline':'연결 끊김','inactive':'사용 안 함','warning':'주의','urgent':'긴급','emergency':'긴급'}
    return mapping.get(str(status or '').lower(), str(status or '상태 없음'))

def status_class(status):
    s=str(status or '').lower()
    if s in ('active','normal','resolved','reported'): return 'ok'
    if s in ('open','urgent','emergency'): return 'danger'
    if s in ('warning','pending','review','pending_connection'): return 'warn'
    if s in ('offline','inactive'): return 'off'
    return 'off'

def operator_marker_payload():
    markers=[]
    events=operator_list('event')
    latest_id=latest_live_camera_id()
    event_counts={}
    for ev in events:
        cid=event_camera_id(ev)
        if cid:
            event_counts[cid]=event_counts.get(cid,0)+1
    for item in operator_list('cctv'):
        if item.get('lat') is None or item.get('lng') is None:
            continue
        cid=item_camera_id(item)
        cls=status_class(item.get('status'))
        live=(cid and cid==latest_id)
        markers.append({'id':item['id'],'label':item.get('title') or item.get('operator_label') or '이름 없음','lat':item.get('lat'),'lng':item.get('lng'),'status':item.get('status'),'status_class':'ok' if live else cls,'kind':'cctv','camera_id':cid,'live_connected':bool(live),'event_count':event_counts.get(cid,0),'address':item.get('address_text') or ''})
    for item in events:
        if item.get('lat') is None or item.get('lng') is None:
            continue
        markers.append({'id':item['id'],'label':item.get('title') or '이벤트','lat':item.get('lat'),'lng':item.get('lng'),'status':item.get('status'),'status_class':'danger','kind':'event','camera_id':event_camera_id(item),'live_connected':False,'event_count':1,'address':item.get('address_text') or ''})
    return markers

def operator_kakao_map_block(markers, height=520):
    js_key=os.getenv('KAKAO_JAVASCRIPT_KEY','').strip()
    fallback=operator_fallback_map_html(markers)
    markers_json=json.dumps(markers, ensure_ascii=False)
    container='<div id="operatorMap" class="kakao-map" style="height:{}px">{}</div>'.format(int(height), fallback)
    if not js_key:
        return container + '<div class="notice">Kakao JavaScript 키 미설정: DB 좌표 fallback 지도만 표시합니다.</div>'
    script='''<script src="https://dapi.kakao.com/v2/maps/sdk.js?appkey={key}"></script><script>
(function(){{
  const markers={markers};
  const el=document.getElementById('operatorMap');
  if(!el || !window.kakao || !kakao.maps) return;
  const center=markers.find(m=>m.lat!==null&&m.lng!==null)||{{lat:36.6424,lng:127.4890}};
  el.innerHTML='';
  const map=new kakao.maps.Map(el,{{center:new kakao.maps.LatLng(Number(center.lat),Number(center.lng)),level:6}});window.__opMap=map;
  markers.forEach(m=>{{
    if(m.lat===null||m.lng===null) return;
    const cls=String(m.status_class||'off');
    const color={{ok:'#22c55e',danger:'#ef4444',warn:'#f59e0b',off:'#64748b'}}[cls]||'#64748b';
    const count=Number(m.event_count||0);
    const badge=m.live_connected?'LIVE':(count>0?String(count):'');
    const marker=new kakao.maps.CustomOverlay({{position:new kakao.maps.LatLng(Number(m.lat),Number(m.lng)),map,content:'<button type="button" class="map-cctv-pick" data-camera-id="'+String(m.camera_id||'')+'" style="border:0;background:transparent;padding:0;cursor:pointer"><div style="position:relative;transform:translate(-50%,-50%);"><div style="min-width:28px;height:28px;border-radius:999px;background:'+color+';border:3px solid white;box-shadow:0 0 14px '+color+';color:white;font-weight:900;font-size:11px;display:flex;align-items:center;justify-content:center">'+badge+'</div></div></button>'}});
    const iw=new kakao.maps.InfoWindow({{content:'<div style="padding:8px 10px;color:#0f172a;font-weight:800">'+String(m.label)+'<br><small>상태 '+String(m.status||'')+' · 이벤트 '+count+'건</small></div>'}});
  }});
}})();</script>'''.format(key=html.escape(js_key, quote=True), markers=markers_json)
    return container + script

def operator_kakao_map_control(cams, height=400):
    js_key=os.getenv('KAKAO_JAVASCRIPT_KEY','').strip()
    fallback=operator_fallback_map_html(cams)
    container='<div id="operatorMap" class="kakao-map" style="height:{}px">{}</div>'.format(int(height), fallback)
    if not js_key:
        return container + '<div class="notice">Kakao 키 미설정: fallback 지도만 표시.</div>'
    payload=json.dumps({'cams':cams}, ensure_ascii=False)
    tpl=r'''<script src="https://dapi.kakao.com/v2/maps/sdk.js?appkey=__KEY__"></script>
<script>
(function(){
  var DATA=__PAYLOAD__;
  var el=document.getElementById('operatorMap');
  if(!el||!window.kakao||!kakao.maps){return;}
  var cams=(DATA.cams||[]).filter(function(c){return c.lat!=null&&c.lng!=null;});
  var first=cams[0]||{lat:__CENTER_LAT__,lng:__CENTER_LNG__};
  el.innerHTML='';
  var map=new kakao.maps.Map(el,{center:new kakao.maps.LatLng(Number(first.lat),Number(first.lng)),level:7});
  window.__opMap=map;
  var SEV={ok:'#1b9459',warn:'#c07d0c',danger:'#e0353c',off:'#8792a4'};
  var tip=document.createElement('div');
  tip.style.cssText='position:absolute;z-index:30;display:none;pointer-events:none;background:#0a0f1a;color:#eef3fb;border-radius:10px;padding:9px 12px;font-size:12px;font-weight:700;box-shadow:0 6px 20px rgba(0,0,0,.4);min-width:160px';
  el.appendChild(tip);
  el.addEventListener('mousemove',function(e){var b=el.getBoundingClientRect();tip.style.left=(e.clientX-b.left+14)+'px';tip.style.top=(e.clientY-b.top+14)+'px';});
  function road(c){return c.road_name||(c.road_ref?('국도'+c.road_ref+'호선'):'도로 미상');}
  function showTip(c){var sv=c.severity||'off';var sc=SEV[sv]||SEV.off;
    tip.innerHTML='<div style="font-size:13px;font-weight:800;margin-bottom:3px">'+String(c.label||'CCTV')+'</div>'+
      '<div style="color:#9fb0c6">'+road(c)+'</div>'+
      '<div style="color:'+sc+';margin-top:3px">'+({ok:'정상',warn:'주의',danger:'위험/이벤트',off:'끊김'}[sv]||sv)+(c.event_count>0?(' · 이벤트 '+c.event_count+'건'):'')+'</div>';
    tip.style.display='block';}
  function hideTip(){tip.style.display='none';}
  function pick(id){if(window.rcCamera)window.rcCamera(id);}
  var THRESH=8;
  function lineW(){return map.getLevel()>=THRESH?7:5;}
  var lines=[], dots=[];
  cams.forEach(function(c){
    var color=SEV[c.severity||'off']||SEV.off;
    if(c.seg&&c.seg.length>=2){
      var path=c.seg.map(function(p){return new kakao.maps.LatLng(Number(p[0]),Number(p[1]));});
      var pl=new kakao.maps.Polyline({path:path,strokeWeight:c.event_count>0?7:5,strokeColor:color,strokeOpacity:0.92,strokeStyle:'solid'});
      pl.setMap(map);
      (function(cc){
        kakao.maps.event.addListener(pl,'mouseover',function(){pl.setOptions({strokeWeight:9});showTip(cc);});
        kakao.maps.event.addListener(pl,'mouseout',function(){pl.setOptions({strokeWeight:lineW()+(cc.event_count>0?2:0)});hideTip();});
        kakao.maps.event.addListener(pl,'click',function(){pick(cc.camera_id);});
      })(c);
      lines.push({pl:pl,c:c});
    }
    var arrow=(c.bearing!=null)?'<div style="position:absolute;left:50%;top:50%;transform:translate(-50%,-50%) rotate('+Number(c.bearing)+'deg)"><div style="width:0;height:0;border-left:5px solid transparent;border-right:5px solid transparent;border-bottom:12px solid '+color+';position:absolute;left:-5px;top:-15px;filter:drop-shadow(0 0 2px rgba(0,0,0,.45))"></div></div>':'';
    var badge=c.event_count>0?('<div style="position:absolute;left:50%;top:50%;transform:translate(6px,-16px);background:#e0353c;color:#fff;font-size:9px;font-weight:900;border-radius:6px;padding:0 4px">'+c.event_count+'</div>'):'';
    var dot=new kakao.maps.CustomOverlay({position:new kakao.maps.LatLng(Number(c.lat),Number(c.lng)),zIndex:6,
      content:'<button type="button" class="map-cctv-pick" data-camera-id="'+String(c.camera_id||'')+'" title="'+String(c.label||'')+'" style="border:0;background:transparent;padding:0;cursor:pointer"><div style="position:relative;transform:translate(-50%,-50%);width:14px;height:14px">'+arrow+'<div style="position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);width:11px;height:11px;border-radius:50%;background:'+color+';border:2px solid #fff;box-shadow:0 0 6px '+color+'"></div>'+badge+'</div></button>'});
    dot.setMap(map); dots.push(dot);
  });
  function applyLOD(){
    var out=map.getLevel()>=THRESH;
    dots.forEach(function(d){d.setMap(out?null:map);});
    lines.forEach(function(o){o.pl.setOptions({strokeWeight:(out?7:5)+(o.c.event_count>0?2:0),strokeOpacity:out?0.98:0.9});});
  }
  kakao.maps.event.addListener(map,'zoom_changed',applyLOD);
  applyLOD();
})();
</script>'''
    return container + (tpl.replace('__KEY__', html.escape(js_key, quote=True)).replace('__PAYLOAD__', payload)
        .replace('__CENTER_LAT__', repr(SEJONG_MAP_CENTER_LAT)).replace('__CENTER_LNG__', repr(SEJONG_MAP_CENTER_LNG)))

OPERATOR_LIGHT_CSS='''
:root{--nav:#071326;--blue:#2563eb;--text:#0f172a;--muted:#64748b;--line:#dbe3ef;--bg:#f4f7fb;--card:#ffffff;--green:#059669;--red:#ef4444;--amber:#f59e0b;--gray:#64748b}
body.operator-light{margin:0;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,Segoe UI,sans-serif}.app{min-height:100vh;display:grid;grid-template-columns:280px 1fr}.sidebar{background:linear-gradient(180deg,#081426,#0d1b33);color:#dbeafe;padding:26px 20px}.brand{font-size:25px;font-weight:900;margin-bottom:42px;color:white}.side-caption{font-size:12px;letter-spacing:.08em;color:#93a4bd;margin-bottom:14px}.side-link{display:flex;gap:12px;align-items:center;color:#e5edf7;text-decoration:none;padding:15px 18px;border-radius:12px;margin:8px 0;font-weight:700}.side-link.active,.side-link:hover{background:linear-gradient(135deg,#1d4ed8,#2563eb);color:white}.topbar{height:70px;background:white;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;padding:0 34px}.pill{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:8px 15px;background:#f1f5f9;color:#0f172a;font-weight:800}.alert-pill{background:#fee2e2;color:#dc2626}.logout{background:#0f172a;color:white;text-decoration:none;border-radius:12px;padding:10px 18px;font-weight:800}.content{padding:28px 36px 42px}.page-title{font-size:34px;font-weight:900;margin:0 0 20px}.card{background:white;border:1px solid var(--line);border-radius:18px;box-shadow:0 8px 28px rgba(15,23,42,.07);padding:24px}.toolbar{display:flex;gap:16px;align-items:center;margin-bottom:18px}.search{flex:1;border:1px solid var(--line);border-radius:13px;background:white;padding:16px 18px;color:var(--text)}.btn{border:0;border-radius:12px;background:var(--blue);color:white;font-weight:900;padding:13px 24px;text-decoration:none;display:inline-block}.btn.dark{background:#0f172a}.chips{display:flex;gap:16px;flex-wrap:wrap;margin:0 0 20px}.chip{border-radius:999px;padding:8px 20px;font-weight:900;border:1px solid var(--line);background:white}.chip.ok{background:#dcfce7;color:#047857}.chip.danger{background:#fee2e2;color:#dc2626}.chip.warn{background:#fef3c7;color:#b45309}.chip.off{background:#e2e8f0;color:#475569}.dash-grid{display:grid;grid-template-columns:minmax(520px,1.7fr) minmax(330px,.85fr);gap:24px}.kakao-map{position:relative;border:1px solid var(--line);border-radius:18px;background:#eef4f8;overflow:hidden}.notice{margin-top:10px;color:#64748b;font-size:13px}.status-dot{display:inline-block;width:11px;height:11px;border-radius:50%;margin-right:8px;background:#64748b}.status-dot.ok{background:var(--green)}.status-dot.danger{background:var(--red)}.status-dot.warn{background:var(--amber)}.status-dot.off{background:var(--gray)}.video-box{height:170px;border-radius:14px;background:linear-gradient(135deg,#172554,#334155);color:white;display:flex;align-items:center;justify-content:center;text-align:center;font-weight:800}.table{width:100%;border-collapse:collapse;background:white;border-radius:16px;overflow:hidden}.table th,.table td{padding:16px 18px;border-bottom:1px solid var(--line);text-align:left}.table th{background:#f8fafc;color:#475569;font-size:14px}.summary{display:grid;grid-template-columns:repeat(4,minmax(160px,1fr));gap:18px;margin-top:24px}.summary-card{border-radius:18px;padding:26px;background:white;border:1px solid var(--line);box-shadow:0 8px 24px rgba(15,23,42,.05)}.summary-card b{font-size:34px}.summary-card.ok{background:#ecfdf5;color:#047857}.summary-card.danger{background:#fef2f2;color:#dc2626}.summary-card.warn{background:#fffbeb;color:#b45309}.summary-card.off{background:#f1f5f9;color:#475569}.empty-state{border:1px dashed #b8c4d6;background:#f8fafc;border-radius:16px;padding:28px;text-align:center;color:#64748b}.form-grid{display:grid;grid-template-columns:repeat(2,minmax(220px,1fr));gap:14px}.form-grid label{display:block;color:#334155;font-weight:800}.form-grid input{width:100%;box-sizing:border-box;margin-top:7px;border:1px solid var(--line);border-radius:11px;padding:12px;background:white;color:#0f172a}.section-gap{margin-top:24px}@media(max-width:1000px){.app{grid-template-columns:1fr}.sidebar{display:none}.dash-grid,.summary,.form-grid{grid-template-columns:1fr}.topbar{padding:0 16px}.content{padding:22px 16px}}
'''

def operator_sidebar(active):
    groups=[
        ('감시', [('dashboard','실시간 관제','/operator/dashboard','\U0001F5A5')]),
        ('이력', [('events','이벤트 이력','/operator/events','\U0001F551'), ('action-logs','조치 기록','/operator/actions','✎')]),
        ('관리', [('cctv','CCTV 관리','/operator/cctv-management','\U0001F3A5'), ('jurisdictions','관할 기관','/operator/jurisdictions','\U0001F3E2'), ('settings','설정','/operator/settings','⚙')]),
        ('보고', [('reports','보고서','/operator/reports','\U0001F4CA')]),
        ('시스템', [('server-comm','서버 통신','/server-comm','\U0001F50C')]),
    ]
    blocks=[]
    for cap, items in groups:
        links=''.join('<a class="side-link {}" href="{}" title="{}"><span class="side-ico">{}</span><span class="side-text">{}</span></a>'.format('active' if key==active else '', href, html.escape(label, quote=True), icon, html.escape(label)) for key,label,href,icon in items)
        blocks.append('<div class="side-caption">{}</div>{}'.format(cap, links))
    return '<aside class="sidebar"><button id="sidebarToggle" class="sidebar-toggle" type="button" onclick="toggleSidebar()" aria-label="메뉴 최소화">☰</button><div class="brand">ABC Road CCTV<br><small>관제 시스템</small></div>{}</aside>'.format(''.join(blocks))

def operator_shell(user, title, body, active='dashboard'):
    top='<div class="topbar"><div>{}</div><div style="display:flex;gap:14px;align-items:center"><span class="pill">{} 관제요원</span><span class="pill alert-pill">알림 {}</span><a class="logout" href="/logout">로그아웃</a></div></div>'.format(kst_now().replace(' KST',''), html.escape(user.get('display_name','관제 사용자')), operator_summary()['summary']['open_event_count'])
    field_help_css='.field-help{display:block;margin-top:7px;color:#64748b;font-size:12px;line-height:1.45;font-weight:600}.form-guide{margin:14px 0 20px;padding:14px 16px;border-radius:14px;background:#eef6ff;color:#0f3f8f;font-weight:700;line-height:1.55}.form-guide b{color:#0f172a}.app{transition:grid-template-columns .28s ease}.app.sidebar-collapsed{grid-template-columns:82px 1fr}.sidebar{transition:width .28s ease,padding .28s ease}.sidebar-toggle{width:44px;height:44px;border:0;border-radius:14px;background:#1d4ed8;color:white;font-size:20px;font-weight:900;cursor:pointer;margin-bottom:18px;box-shadow:0 10px 24px rgba(37,99,235,.28)}.side-text,.brand small,.side-caption{transition:opacity .22s ease,transform .22s ease}.app.sidebar-collapsed .sidebar{padding-left:14px;padding-right:14px}.app.sidebar-collapsed .brand{font-size:0;margin-bottom:22px}.app.sidebar-collapsed .brand small,.app.sidebar-collapsed .side-caption,.app.sidebar-collapsed .side-text{opacity:0;transform:translateX(-8px);pointer-events:none}.app.sidebar-collapsed .side-link{justify-content:center;padding:11px 10px}.app.sidebar-collapsed .side-caption{display:none;margin:0;height:0}.side-ico{font-size:16px;line-height:1;width:22px;min-width:22px;text-align:center;display:inline-block;flex:none}.modal-dashboard-shell{display:grid;grid-template-columns:minmax(720px,1fr) 360px;gap:18px;width:min(96vw,1580px);height:min(88vh,920px);background:#f4f7fb;border-radius:24px;padding:18px;box-shadow:0 28px 90px rgba(0,0,0,.45)}.modal-dashboard-shell .modal-video-frame{height:100%;width:100%;background:#020617}.modal-event-panel{background:white;border:1px solid #dbe3ef;border-radius:20px;padding:22px;color:#0f172a;box-shadow:0 8px 28px rgba(15,23,42,.08);display:flex;flex-direction:column;gap:14px}.modal-event-panel h2{margin:0;font-size:24px}.modal-event-actions{display:grid;grid-template-columns:1fr 1fr;gap:10px}.modal-event-actions button,.modal-event-panel .modal-save{border:0;border-radius:12px;background:#2563eb;color:white;font-weight:900;padding:13px;cursor:pointer}.modal-event-actions button:nth-child(2){background:#f59e0b;color:#111827}.modal-event-actions button:nth-child(3){background:#64748b}.modal-event-actions button:nth-child(4){background:#059669}.modal-event-panel textarea{min-height:130px;border:1px solid #cbd5e1;border-radius:14px;padding:12px;font:inherit}.control-room-layout.focus-map-layout{display:grid;grid-template-columns:190px minmax(640px,1fr) 390px;gap:20px;align-items:start}.focus-map-layout .map-pane{min-height:720px}.focus-map-layout .kakao-map{min-height:640px}.map-tools{position:sticky;top:86px}.tool-block{display:grid;gap:10px;margin-top:14px}.tool-block label{font-weight:800;color:#334155}@media(max-width:1200px){.control-room-layout.focus-map-layout{grid-template-columns:1fr}.map-tools{position:static}.modal-dashboard-shell{grid-template-columns:1fr;height:auto}.modal-event-panel{min-height:260px}}'
    shell_js='<script>function toggleSidebar(){document.getElementById("operatorApp").classList.toggle("sidebar-collapsed");setTimeout(function(){try{if(window.__opMap&&window.__opMap.relayout){window.__opMap.relayout();}}catch(e){}try{window.dispatchEvent(new Event("resize"));}catch(e){}},320);}</script>'
    return '<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ABC Road CCTV {}</title><style>{}{}</style></head><body class="operator-light"><div id="operatorApp" class="app">{}<div>{}<main class="content">{}</main></div></div>{}</body></html>'.format(html.escape(title), OPERATOR_LIGHT_CSS, field_help_css, operator_sidebar(active), top, body, shell_js)

def status_counts(cctv):
    return {'all':len(cctv),'ok':sum(1 for x in cctv if status_class(x.get('status'))=='ok'),'danger':sum(1 for x in cctv if status_class(x.get('status'))=='danger'),'warn':sum(1 for x in cctv if status_class(x.get('status'))=='warn'),'off':sum(1 for x in cctv if status_class(x.get('status'))=='off')}

def item_data(item):
    raw=item.get('data_json') if isinstance(item, dict) else None
    if isinstance(raw, str):
        try: return json.loads(raw)
        except Exception: return {}
    return raw if isinstance(raw, dict) else {}

def item_camera_id(item):
    data=item_data(item)
    return str(data.get('camera_id') or data.get('camera_connection_id') or data.get('source_ref') or item.get('source_ref') or '').strip()

def latest_live_camera_id():
    latest=(load_camera_sender_telemetry().get('latest') or {})
    return str(latest.get('camera_id') or '').strip()

def event_camera_id(event):
    data=item_data(event)
    return str(data.get('camera_id') or event.get('camera_id') or '').strip()

def choose_dashboard_cctv(cctv, selected_camera_id=''):
    selected_camera_id=str(selected_camera_id or '').strip()
    live_id=latest_live_camera_id()
    for target in [selected_camera_id, live_id]:
        if target:
            for item in cctv:
                if item_camera_id(item)==target:
                    return item
    return cctv[0] if cctv else None




def operator_records_table_page(user, section, active, title):
    spec=OPERATOR_FEATURES[section]; items=operator_list(spec['kind'])
    rows=''.join('<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>'.format(html.escape(i.get('updated_at_kst','')), html.escape(i.get('title','')), html.escape(status_label(i.get('status'))), html.escape(i.get('address_text') or i.get('operator_note') or '')) for i in items) or '<tr><td colspan="4"><div class="empty-state">등록된 실제 데이터가 없습니다.</div></td></tr>'
    inputs=''.join(operator_field_html(name, label, name in spec['required']) for name,label in spec['fields'])
    body='<h1 class="page-title">{}</h1><section class="card"><table class="table"><thead><tr><th>시간</th><th>이름/제목</th><th>상태</th><th>내용</th></tr></thead><tbody>{}</tbody></table></section><form method="post" action="/api/operator/{}" class="card section-gap"><h2>새 항목 등록</h2><div class="form-grid">{}</div><p><button class="btn">저장</button></p></form>'.format(html.escape(title), rows, html.escape(section), inputs)
    return operator_shell(user, title, body, active)

def operator_reports_page(user):
    summary=operator_summary()['summary']
    body='<h1 class="page-title">보고서</h1><section class="summary"><div class="summary-card">오늘 발생 이벤트<br><b>{}</b></div><div class="summary-card danger">진행 이벤트<br><b>{}</b></div><div class="summary-card ok">처리 완료<br><b>{}</b></div><div class="summary-card warn">처리 대기<br><b>{}</b></div></section><section class="card section-gap"><div class="empty-state">보고서 통계 준비<br>보고서 수치는 실제 DB 등록 이벤트/조치 기록에서만 계산합니다. 등록 데이터가 없으면 0으로 표시합니다.</div></section>'.format(summary['event_count'], summary['open_event_count'], summary['action_count'], max(0, summary['event_count']-summary['action_count']))
    return operator_shell(user, '보고서', body, 'reports')

def operator_settings_page(user):
    summary=operator_summary()['summary']
    sb_base,sb_key=product_db_supabase_config()
    sb_anon=(os.getenv('NEXT_PUBLIC_SUPABASE_ANON_KEY') or os.getenv('SUPABASE_ANON_KEY') or '').strip()
    body='<h1 class="page-title">설정</h1><section class="dash-grid"><article class="card"><h2>내 계정 정보</h2><table class="table"><tr><th>이름</th><td>{}</td></tr><tr><th>소속</th><td>관제센터</td></tr><tr><th>저장 CCTV</th><td>{}</td></tr></table></article><article class="card"><h2>지도/DB 상태</h2><p><span class="status-dot {}"></span>Kakao JavaScript 키 {}</p><p><span class="status-dot {}"></span>Kakao REST 키 {}</p><p><span class="status-dot ok"></span>로컬 DB 연결됨</p><p><span class="status-dot {}"></span>Supabase 미러(서버 동기화) {}</p><p><span class="status-dot {}"></span>Supabase 실시간(브라우저) {}</p></article></section>'.format(html.escape(user.get('display_name','관제 사용자')), summary['registered_cctv_count'], 'ok' if os.getenv('KAKAO_JAVASCRIPT_KEY') else 'off', '설정됨' if os.getenv('KAKAO_JAVASCRIPT_KEY') else '없음', 'ok' if os.getenv('KAKAO_REST_API_KEY') else 'off', '설정됨' if os.getenv('KAKAO_REST_API_KEY') else '없음', 'ok' if (sb_base and sb_key) else 'off', '연결 설정됨' if (sb_base and sb_key) else '미설정', 'ok' if sb_anon else 'off', '연결 설정됨' if sb_anon else '미설정')
    return operator_shell(user, '설정', body, 'settings')


def login_page(error=''):
    err='<p class="error">'+html.escape(error)+'</p>' if error else ''
    css='''body{margin:0;min-height:100vh;font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:linear-gradient(120deg,#f8fbff,#eef4fb);color:#0f172a;display:flex;align-items:center;justify-content:center}body:before{content:"";position:fixed;inset:0;background:repeating-linear-gradient(60deg,transparent 0,transparent 42px,rgba(148,163,184,.18) 43px,transparent 44px)}.wrap{position:relative;width:min(720px,92vw);text-align:center}.title{font-size:42px;font-weight:900;margin-bottom:42px}.login{background:white;border:1px solid #dbe3ef;border-radius:20px;box-shadow:0 20px 55px rgba(15,23,42,.13);padding:50px 58px;text-align:left}.login h1{text-align:center;font-size:36px;margin:0 0 28px}label{display:block;font-weight:800;margin:20px 0 8px}input{width:100%;box-sizing:border-box;border:1px solid #cbd5e1;border-radius:12px;padding:16px 18px;font-size:18px}button{width:100%;margin-top:28px;border:0;border-radius:12px;padding:16px;background:#0b63f6;color:white;font-size:20px;font-weight:900}.help{text-align:center;color:#64748b}.error{color:#dc2626;text-align:center;font-weight:800}'''
    return '<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ABC Road CCTV 로그인</title><style>{}</style></head><body><main class="wrap"><div class="title">ABC Road CCTV 관제 시스템</div><section class="login"><h1>로그인</h1>{}<form method="post" action="/login"><label>아이디</label><input name="employee_id" placeholder="아이디를 입력하세요" autocomplete="username" required><label>비밀번호</label><input name="password" type="password" placeholder="비밀번호를 입력하세요" autocomplete="current-password" required><button>로그인</button></form><p class="help">계정이 없거나 비밀번호를 잊으셨다면 관리자에게 문의하세요.</p></section></main></body></html>'.format(css, err)



# Compatibility refinements for existing regression expectations while keeping the image-style UI.
DASHBOARD_PANEL_QUEUE_JS=r'''
      /* ── 조치 패널 ── */
      var fsPanel=document.getElementById('rcFsPanel');
      function hEsc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(ch){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch];});}
      function statusChip(st){var lab={open:'미확인',assigned:'담당 배정',resolved:'완료',dismissed:'오탐'}[st]||st;return '<span class="fsp-chip '+hEsc(st)+'">'+hEsc(lab)+'</span>';}
      function panelUrl(id,eventId){return '/api/operator/camera-panel?camera_id='+encodeURIComponent(id)+(eventId?('&event_id='+encodeURIComponent(eventId)):'');}
      function withTs(url){var sep=String(url||'').indexOf('?')>=0?'&':'?';return String(url||'')+sep+'_='+Date.now();}
      function visualEvidenceHtml(p){
        var v=(p&&p.visual_evidence)||{};if(!v.preview_image_url)return '';
        var dets=v.detections||[],top=dets[0]||{},label=top.display_label||top.label||'detection';
        return '<div class="fsp-sec"><p class="fsp-eyebrow">Detection image</p><div class="fsp-shotwrap"><img class="fsp-shot" alt="Detection preview" src="'+hEsc(withTs(v.preview_image_url))+'"></div>'
          +'<p class="fsp-meta">Frame <b>'+hEsc(v.frame_id||'live')+'</b><br>Boxes <b>'+hEsc(v.detection_count||dets.length||0)+'</b>'+(label?(' · '+hEsc(label)):'')+'<br><span>live preview only · no frame storage</span></p></div>';
      }
      window.fsPanelLoad=function(id,eventId){fsPanelLoad(id,eventId);};
      function fsPanelLoad(id,eventId){if(!fsPanel)return;eventId=eventId||'';window.__panelCam=id;window.__panelEvent=eventId;fsPanel.innerHTML='<div class="fsp-empty">불러오는 중…</div>';
        fetch(panelUrl(id,eventId),{cache:'no-store',credentials:'same-origin'})
          .then(function(r){return r.json();})
          .then(function(p){if(window.__panelCam===id&&window.__panelEvent===eventId)fsPanelRender(p);})
          .catch(function(){if(window.__panelCam===id&&window.__panelEvent===eventId)fsPanel.innerHTML='<div class="fsp-empty">패널을 불러오지 못했습니다</div>';});}
      function fsPanelRender(p){
        if(p.error){fsPanel.innerHTML='<div class="fsp-empty">'+hEsc(p.error)+'</div>';return;}
        var cam=p.camera||{},ev=p.active_event,html='';
        if(ev){
          var closed=(ev.event_status==='resolved'||ev.event_status==='dismissed');
          html+='<div class="fsp-sec"><p class="fsp-eyebrow">이벤트</p><div class="fsp-head"><span class="fsp-type">🟡 '+hEsc(ev.event_type_label)+'</span>'+statusChip(ev.event_status)+'</div>'
            +'<p class="fsp-meta">접수 <b>'+hEsc(ev.created_at_kst)+'</b><br>'
            +(ev.confidence?('AI 신뢰도 <b>'+hEsc(Number(ev.confidence).toFixed(2))+'</b> · '):'')
            +(ev.source==='manual_operator'?'수동 접수':'AI 감지')+' · 카메라 <b>'+hEsc(cam.title)+'</b></p></div>';
          if(ev.image_url){ html+='<div class="fsp-sec"><p class="fsp-eyebrow">캡처</p><img src="'+ev.image_url+'" alt="event" style="width:100%;border-radius:8px;display:block"></div>'; }
          if(ev.vlm){ var v=ev.vlm; if(!v._error&&!v._skipped){ html+='<div class="fsp-sec"><p class="fsp-eyebrow">AI 상세 분석</p><p class="fsp-meta">'+(v['객체']?('<b>'+hEsc(v['객체'])+'</b>'):'')+(v['상태']?(' · '+hEsc(v['상태'])):'')+(v['심각도']?(' · 심각도 <b>'+hEsc(v['심각도'])+'</b>'):'')+'<br>'+(v['상황']?hEsc(v['상황']):'')+'</p>'+(v['추천대응']?('<p class="fsp-meta" style="margin-top:6px">💡 <b>추천대응</b> '+hEsc(v['추천대응'])+'</p>'):'')+'</div>'; } }
          html+=visualEvidenceHtml(p);
          if((p.recommendations||[]).length){
            html+='<div class="fsp-sec"><p class="fsp-eyebrow">추천 관할 · 연락처</p><div class="fsp-juri">'
              +p.recommendations.map(function(j){return '<div class="fsp-jrow'+(j.recommended?' rec':'')+'"><span><span class="fsp-jname">'+hEsc(j.name)+'</span><br><span class="fsp-jsub">'+hEsc(j.type_label)+' · '+hEsc(j.phone_ref)+(j.contact_label?(' ('+hEsc(j.contact_label)+')'):'')+'</span></span>'+(j.recommended?'<span class="fsp-jtag">추천</span>':'')+'</div>';}).join('')
              +'</div></div>';}
          html+='<div class="fsp-sec"><p class="fsp-eyebrow">조치</p><div class="fsp-acts">'
            +'<button type="button" class="fsp-act primary" data-evt-action="self_handle" data-evt-id="'+hEsc(ev.id)+'"'+(closed?' disabled':'')+'>🛠 자체 처리<small>순찰·보수반 요청</small></button>'
            +'<button type="button" class="fsp-act" data-evt-action="report" data-evt-id="'+hEsc(ev.id)+'"'+(closed?' disabled':'')+'>🚨 신고 전달<small>추천 관할 통보</small></button>'
            +'<button type="button" class="fsp-act" data-evt-action="dismiss" data-evt-id="'+hEsc(ev.id)+'"'+(closed?' disabled':'')+'>❌ 오탐<small>AI 학습 피드백</small></button>'
            +'<button type="button" class="fsp-act done" data-evt-action="resolve" data-evt-id="'+hEsc(ev.id)+'"'+(closed?' disabled':'')+'>✅ 해결<small>상황 종료</small></button>'
            +'</div><div class="fsp-memo"><input type="text" id="fspMemo" placeholder="조치 메모 (선택)" maxlength="500"><button type="button" data-evt-action="memo" data-evt-id="'+hEsc(ev.id)+'">메모 저장</button></div><div class="fsp-msg" id="fspMsg"></div></div>';
          html+='<div class="fsp-sec"><p class="fsp-eyebrow">조치 기록 — 수정 불가, 시간순</p>'
            +((p.action_logs||[]).length?('<ul class="fsp-log">'+p.action_logs.map(function(l){return '<li><b>'+hEsc(l.title)+'</b>'+(l.note?(' — '+hEsc(l.note)):'')+'<time>'+hEsc(l.created_at_kst.slice(11,19))+'</time></li>';}).join('')+'</ul>'):'<div class="fsp-empty" style="padding:8px">아직 조치 기록이 없습니다</div>')+'</div>';
        }else{
          html+='<div class="fsp-sec"><p class="fsp-eyebrow">카메라 정보</p><div class="fsp-head"><span class="fsp-type">'+hEsc(cam.title)+'</span>'+statusChip(cam.status==='active'?'ok':'off')+'</div>'
            +'<p class="fsp-meta">구역 <b>'+hEsc(cam.region||'-')+'</b> · 연결 번호 <b>'+hEsc(cam.camera_id)+'</b><br>전송 <b>'+hEsc((cam.transport||'').toUpperCase())+'</b> · 상태 <b>'+hEsc(cam.status_label||cam.status)+'</b><br>'+hEsc(cam.address_text||'')+'</p></div>';
          html+=visualEvidenceHtml(p);
          html+='<div class="fsp-sec"><p class="fsp-eyebrow">이 카메라의 최근 이벤트</p>'
            +((p.recent_events||[]).length?('<ul class="fsp-log">'+p.recent_events.map(function(e){return '<li><b>'+hEsc(e.event_type_label)+'</b> · '+statusChip(e.event_status)+'<time>'+hEsc(e.created_at_kst)+'</time></li>';}).join('')+'</ul>')
              :'<div class="fsp-note" style="text-align:center;padding:18px 12px">🟢 최근 이벤트 없음<br><span style="color:#5f7191">정상 감시 중입니다</span></div>')+'</div>';
          html+='<div class="fsp-sec"><p class="fsp-eyebrow">수동 접수</p>'
            +'<select class="fsp-select" id="fspType">'+(p.event_type_options||[]).map(function(o){return '<option value="'+hEsc(o.value)+'">'+hEsc(o.label)+'</option>';}).join('')+'</select>'
            +'<div class="fsp-memo"><input type="text" id="fspManualNote" placeholder="상황 설명 (선택)" maxlength="500"><button type="button" id="fspManualBtn">이벤트 등록</button></div>'
            +'<p style="margin:9px 0 0;font-size:11px;color:#5f7191;line-height:1.6">카메라·시각·위치는 자동으로 채워집니다.<br>AI가 감지하지 못한 상황을 직접 접수하세요.</p><div class="fsp-msg" id="fspMsg"></div></div>';
        }
        fsPanel.innerHTML=html;
      }
      function fspSay(t,err){var m=document.getElementById('fspMsg');if(m){m.textContent=t;m.classList.toggle('err',!!err);}}
      function fspPost(url,body,okText){
        fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},credentials:'same-origin',body:JSON.stringify(body)})
          .then(function(r){return r.json();})
          .then(function(res){
            if(res&&res.valid){fspSay(okText);setTimeout(function(){if(window.__panelCam)fsPanelLoad(window.__panelCam,window.__panelEvent||'');},600);if(window.rcEqRefresh)rcEqRefresh();if(window.bcSend)bcSend({type:'events-changed'});}
            else{fspSay((res&&res.errors&&res.errors[0]&&res.errors[0].message)||'요청이 거부되었습니다',true);}
          }).catch(function(){fspSay('서버 통신 실패',true);});}
      /* ── 이벤트 큐 ── */
      var eqItems=document.getElementById('rcEqItems'),eqCount=document.getElementById('rcEqCount');
      function eqRender(p){
        if(!eqItems)return;
        var items=p.items||[];
        if(eqCount)eqCount.textContent=items.length?('미확인 '+p.open_count+' · 배정 '+p.assigned_count):'';
        if(!items.length){eqItems.innerHTML='<div class="rc-eq-empty">🟢 진행 중 이벤트 없음<br><small>정상 감시 중입니다</small></div>';return;}
        eqItems.innerHTML=items.map(function(it){
          var st=it.event_status==='open'?'미확인':'배정';
          var tm=String(it.created_at_kst||'').slice(11,16);
          return '<button type="button" class="rc-eqi '+hEsc(it.event_status)+'" data-eq-cam="'+hEsc(it.camera_id)+'" data-eq-id="'+hEsc(it.id||'')+'">'
            +'<span class="t">'+(it.event_status==='open'?'🔴':'🟡')+' '+hEsc(it.event_type_label)+'</span>'
            +'<span class="c">'+hEsc(it.camera_title||it.camera_id||'-')+(it.source==='manual_operator'?' · 수동':'')+'</span>'
            +'<span class="st '+hEsc(it.event_status)+'">'+st+'</span><time>'+hEsc(tm)+'</time></button>';
        }).join('');
      }
      window.rcEqRefresh=function(){
        fetch('/api/operator/event-queue',{cache:'no-store',credentials:'same-origin'})
          .then(function(r){return r.json();}).then(eqRender)
          .catch(function(){if(eqItems)eqItems.innerHTML='<div class="rc-eq-empty">큐를 불러오지 못했습니다</div>';});
      };
      if(eqItems){
        eqItems.addEventListener('click',function(e){
          var it=e.target.closest('[data-eq-cam]');if(!it)return;
          var cid=it.getAttribute('data-eq-cam');if(!cid)return;
          window.rcEqOpen(cid,it.getAttribute('data-eq-id')||'');
        });
        rcEqRefresh();
        setInterval(function(){rcEqRefresh();},10000);
      }
      fsPanel.addEventListener('click',function(e){
        var act=e.target.closest('[data-evt-action]');
        if(act&&!act.disabled){
          var memoEl=document.getElementById('fspMemo');
          var labels={self_handle:'자체 처리 지시됨',report:'신고 전달 기록됨',dismiss:'오탐 처리됨',resolve:'해결 완료됨',memo:'메모 저장됨'};
          fspPost('/api/operator/events/action',{event_id:act.getAttribute('data-evt-id'),action:act.getAttribute('data-evt-action'),memo:memoEl?memoEl.value.trim():''},labels[act.getAttribute('data-evt-action')]||'처리됨');
          return;}
        if(e.target.closest('#fspManualBtn')){
          var t=document.getElementById('fspType'),n=document.getElementById('fspManualNote');
          fspPost('/api/operator/events/manual',{camera_id:window.__panelCam,event_type:t?t.value:'other',operator_note:n?n.value.trim():''},'이벤트가 접수되었습니다');
          return;}
      });
'''

DASHBOARD_BC_JS=r'''
      /* ── 창 간 동기화 (BroadcastChannel) ── */
      var bc=null;try{bc=new BroadcastChannel('abc-ops');}catch(e){}
      var bcApplying=false;
      window.bcSend=function(m){if(bcApplying)return;try{bc&&bc.postMessage(m);}catch(e){}};
'''


def operator_dashboard_page(user, selected_camera_id='', view=''):
    view=view if view in ('video','console','map') else ''
    cctv=operator_list('cctv'); events=operator_list('event'); markers=operator_marker_payload(); counts=status_counts(cctv)
    import re as _re
    def _camid(it):
        return str(it.get('camera_connection_id') or it.get('camera_id') or it.get('source_ref') or '')
    def _cls(status):
        try: return status_class(status)
        except Exception: return 'off'
    def _region(it):
        if it.get('emd'): return it['emd']
        a=(it.get('address_text') or '').strip()
        for t in a.split():
            t2=_re.sub(r'[0-9\-]+$','',t)
            if t2.endswith(('읍','면','동')): return t2
        return a.split()[0] if a.split() else '미분류'
    open_cams=set(x for x in (event_camera_id(e) for e in events if str(e.get('status'))=='open') if x)
    trash_detection_state=fresh_trash_detection_by_camera()
    trash_camera_ids=set(trash_detection_state)
    _analyzing_ids=analyzing_camera_ids()
    cctv=sorted(cctv, key=lambda it: (
        0 if str(_camid(it)) in _analyzing_ids else 1,
        0 if str(_camid(it)) in trash_camera_ids else 1,
        _region(it),
        str(_camid(it)),
    ))
    import collections as _c
    region_groups=_c.OrderedDict()
    analyzing_items=[it for it in cctv if str(_camid(it)) in _analyzing_ids]
    trash_priority_items=[it for it in cctv if str(_camid(it)) in trash_camera_ids and str(_camid(it)) not in _analyzing_ids]
    regular_items=[it for it in cctv if str(_camid(it)) not in _analyzing_ids and str(_camid(it)) not in trash_camera_ids]
    for it in regular_items:
        region_groups.setdefault(_region(it), []).append(it)
    # ── 도로 구간 매칭 데이터 로드(카메라별 감시 도로) ──
    try:
        _segp=os.path.join(os.path.dirname(os.path.abspath(__file__)),'road_segments.json')
        _segs=json.load(open(_segp,encoding='utf-8'))
    except Exception:
        _segs={}
    cams=[]
    for it in cctv:
        if it.get('lat') is None or it.get('lng') is None: continue
        cid=_camid(it) or ''
        sc=_cls(it.get('status')); ec=1 if (cid in open_cams) else 0
        sev=('danger' if (ec>0 or sc=='danger') else ('warn' if sc=='warn' else ('off' if sc=='off' else 'ok')))
        sg=_segs.get(cid) or {}
        cams.append({'camera_id':cid,'label':it.get('title','CCTV'),'lat':it.get('lat'),'lng':it.get('lng'),
            'status_class':sc,'event_count':ec,'severity':sev,
            'seg':sg.get('seg'),'bearing':sg.get('bearing'),'road_name':sg.get('name'),'road_ref':sg.get('ref')})
    _analyzing_ids=analyzing_camera_ids()   # AI 분석중 카메라(필터·배지용)
    def _cli(it, region=''):
        cid=_camid(it) or ''
        has_ev=1 if cid in open_cams else 0
        is_ana=1 if cid in _analyzing_ids else 0
        has_trash=1 if cid in trash_camera_ids else 0
        nm=it.get('title','CCTV')
        tail=('<span class="rc-evt">이벤트</span>' if has_ev else '<span class="rc-cli-s">'+html.escape(cid or '-')+'</span>')
        badge='<span class="rc-ai" title="AI 분석중">AI</span>' if is_ana else ''
        return '<button type="button" class="rc-cli" data-pick-cam="{cid}" data-region="{reg}" data-name="{dn}" data-ev="{ev}" data-ana="{ana}" data-trash="{trash}"><i class="rc-d {cls}"></i><span class="rc-cli-t">{name}</span>{badge}<span class="rc-trash">TRASH</span>{tail}</button>'.format(cid=html.escape(cid, quote=True), reg=html.escape(region, quote=True), dn=html.escape((nm+' '+region+' '+cid).lower(), quote=True), ev=has_ev, ana=is_ana, trash=has_trash, cls=_cls(it.get('status')), name=html.escape(nm), badge=badge, tail=tail)
    if cctv:
        parts=['<div class="rc-clgrp rc-clall"><span>전체 <b>'+str(len(cctv))+'</b>대</span><button type="button" class="rc-grpview" onclick="rcAll()">전체</button></div>']
        if analyzing_items:
            parts.append('<div class="rc-clgrp rc-aigrp"><span>AI 분석중 <b>'+str(len(analyzing_items))+'</b>대</span><button type="button" class="rc-grpview" onclick="rcAnalyzingOnly()">보기</button></div>')
            parts.extend(_cli(it, _region(it)) for it in analyzing_items)
        if trash_camera_ids:
            parts.append('<div class="rc-clgrp rc-trashgrp"><span>TRASH detected <b>'+str(len(trash_camera_ids))+'</b></span><button type="button" class="rc-grpview" onclick="rcTrashOnly()">View</button></div>')
            parts.extend(_cli(it, _region(it)) for it in trash_priority_items)
        for region, items in region_groups.items():
            parts.append('<div class="rc-clgrp" data-region="{ra}"><span>{r} <b>{n}</b></span><button type="button" class="rc-grpview" data-region="{ra}" onclick="rcRegion(this)">구역 보기</button></div>'.format(r=html.escape(region), n=len(items), ra=html.escape(region, quote=True)))
            parts.extend(_cli(it, region) for it in items)
        cam_items=''.join(parts)
    else:
        cam_items='<div class="rc-empty-s">등록된 CCTV가 없습니다.<br><small>CCTV 관리에서 실제 주소로 등록하세요.</small></div>'
    analyzing=_analyzing_ids   # GPU 번인 분석 대상 → 원본 HLS 대신 오버레이 MJPEG 재생
    camera_ids=[_camid(it) or '' for it in cctv]
    boot_camera_id=selected_camera_id if selected_camera_id in camera_ids else next((cid for cid in camera_ids if cid in analyzing), next((cid for cid in camera_ids if cid in trash_camera_ids), ''))
    cells=[]
    for it in cctv:
        cid=_camid(it) or ''; hasev='1' if (cid in open_cams) else '0'; region=_region(it); hls=(it.get('hls_url') or '')
        is_ana='1' if cid in analyzing else '0'
        hastrash='1' if cid in trash_camera_ids else '0'
        hls_eff=('' if is_ana=='1' else hls)   # 분석 카메라=번인 MJPEG(동일출처, 재생버퍼로 부드럽게)·비분석=소스 HLS 직접재생
        media=('<video class="rc-vid" muted playsinline></video>' if hls_eff else '<img class="rc-stream" alt="">')
        cells.append('<div class="rc-cam" data-camera-id="{cid}" data-region="{reg}" data-has-event="{hv}" data-hls="{hls}" data-analyzing="{ana}" data-name="{name}">{media}<div class="rc-boxes"></div><div class="rc-ph">영상 대기</div><span class="rc-live"><i></i>LIVE</span>{aibadge}{badge}<button type="button" class="rc-fsbtn" title="전체화면" data-fs="{cid}">⛶</button><div class="rc-lab"><i class="rc-d {cls}"></i>{name}<span class="rc-fps"></span></div></div>'.format(
            cid=html.escape(cid, quote=True), reg=html.escape(region, quote=True), hv=hasev, hls=html.escape(hls_eff, quote=True), ana=is_ana, media=media, cls=_cls(it.get('status')), name=html.escape(it.get('title','CCTV')),
            aibadge=('<span class="rc-aibadge">AI 분석</span>' if is_ana=='1' else ''),
            badge=('<span class="rc-cambadge">이벤트</span>' if hasev=='1' else '')))
    if not cells:
        cells.append('<div class="rc-cam rc-cam-empty"><span>＋ 등록된 CCTV가 없습니다<br><small>CCTV 관리에서 실제 주소로 등록하면 여기에 영상이 표시됩니다</small></span></div>')
    grid_cells=''.join(cells)
    for _trash_cid in trash_camera_ids:
        _needle='data-camera-id="{}"'.format(html.escape(str(_trash_cid), quote=True))
        grid_cells=grid_cells.replace(_needle, _needle + ' data-trash="1"', 1)
    style='''<style>
    *{box-sizing:border-box}
    .rc-d{width:9px;height:9px;border-radius:50%;display:inline-block;flex:none;background:#8792a4}
    .rc-d.ok{background:#1b9459}.rc-d.warn{background:#c07d0c}.rc-d.danger{background:#e0353c}.rc-d.off{background:#8792a4}
    .rc-wrap{display:grid;grid-template-columns:236px minmax(0,1.62fr) minmax(340px,1fr);gap:10px;align-items:stretch;height:calc(100vh - 20px);min-height:520px}
    .rc-camlist{background:#fff;border:1px solid #d7deea;border-radius:14px;display:flex;flex-direction:column;min-height:0;overflow:hidden}
    .rc-clh{display:flex;align-items:center;gap:8px;padding:13px 14px 9px;font-size:14px;font-weight:800;border-bottom:1px solid #eef1f6}
    .rc-clh .rc-n{margin-left:auto;font-size:11px;color:#8a95a8;font-weight:700}
    .rc-leg{display:flex;gap:9px;flex-wrap:wrap;padding:9px 14px;border-bottom:1px solid #eef1f6}
    .rc-leg span{display:inline-flex;align-items:center;gap:5px;font-size:11px;font-weight:700;color:#586479}
    .rc-leg b{font-variant-numeric:tabular-nums;color:#16202e}
    .rc-clitems{overflow:auto;padding:4px 8px 10px;display:flex;flex-direction:column;gap:2px}
    .rc-clgrp{display:flex;align-items:center;gap:6px;padding:9px 6px 3px;font-size:11px;font-weight:800;color:#586479}
    .rc-clgrp b{color:#16202e}
    .rc-clgrp span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .rc-clall{border-bottom:1px solid #eef1f6;margin-bottom:3px;padding-top:2px}
    .rc-grpview{border:1px solid #d7deea;background:#fff;color:#1f6feb;font-size:10px;font-weight:800;border-radius:6px;padding:2px 7px;cursor:pointer;white-space:nowrap}
    .rc-grpview:hover{background:#e6efff}
    .rc-aigrp{background:#e9f8ef;border-bottom:1px solid #9fd8b5;border-radius:8px;margin:4px 0 2px}
    .rc-cli{display:flex;align-items:center;gap:8px;padding:7px 9px;border-radius:9px;font-size:12.5px;font-weight:600;cursor:pointer;border:1px solid transparent;background:transparent;text-align:left;color:#16202e;width:100%}
    .rc-cli:hover{background:#f4f6fa}
    .rc-cli.sel{background:#e6efff;color:#1f6feb}
    .rc-cli-t{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
    .rc-cli-s{margin-left:auto;font-size:10.5px;color:#8a95a8;font-weight:700}
    .rc-evt{margin-left:auto;font-size:9.5px;font-weight:800;color:#fff;background:#e0353c;border-radius:5px;padding:1px 5px}
    .rc-ai{font-size:9px;font-weight:800;color:#0a7d34;background:#d6f5e2;border-radius:5px;padding:1px 4px;margin-left:auto}
    .rc-ai + .rc-evt,.rc-ai + .rc-cli-s{margin-left:6px}
    .rc-cli[data-ana="1"]{background:#f2fbf5;border-color:#b8e2c6}
    .rc-trash{display:none;font-size:9px;font-weight:900;color:#8a4b00;background:#fff1cc;border-radius:5px;padding:1px 4px;margin-left:auto}
    .rc-cli[data-trash="1"]{background:#fff8e6;border-color:#f1cd6d}
    .rc-cli[data-trash="1"] .rc-trash{display:inline-block}
    .rc-trashgrp{background:#fff8e6;border-bottom:1px solid #f1cd6d;border-radius:8px;margin:4px 0 2px}
    .rc-cam[data-trash="1"]{border-color:#f5b13a;box-shadow:0 0 0 3px rgba(245,177,58,.28)}
    .rc-cam[data-trash="1"]:after{content:"TRASH";position:absolute;top:36px;right:8px;z-index:3;font-size:9.5px;font-weight:900;color:#1a1300;background:#f5b13a;border-radius:5px;padding:2px 6px}
    .rc-search{padding:6px 8px;border-bottom:1px solid #e6ebf2;display:flex;flex-direction:column;gap:6px}
    .rc-search input{width:100%;padding:6px 9px;border:1px solid #d4dae4;border-radius:8px;font-size:12.5px;box-sizing:border-box}
    .rc-fchips{display:flex;gap:4px}
    .rc-fchip{flex:1;padding:5px 4px;border:1px solid #d4dae4;border-radius:7px;background:#fff;font-size:11px;font-weight:700;color:#586479;cursor:pointer}
    .rc-fchip.on{background:#1f6feb;border-color:#1f6feb;color:#fff}
    .rc-fcount{font-size:10.5px;color:#8a95a8;font-weight:700;min-height:12px}
    .rc-stage{background:#eef1f6;border:1px solid #d7deea;border-radius:14px;display:grid;grid-template-rows:auto 1fr;min-height:0;overflow:hidden}
    .rc-stagehead{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:10px 13px;border-bottom:1px solid #d7deea;background:#fff}
    .rc-h{font-size:14px;margin:0;font-weight:800}
    .rc-scope{font-size:12px;font-weight:800;color:#1f6feb;background:#e6efff;padding:5px 11px;border-radius:8px}
    .rc-back{border:1px solid #d7deea;background:#fff;color:#586479;font-size:12px;font-weight:700;padding:6px 10px;border-radius:8px;cursor:pointer}
    .rc-fullbtn{border:1px solid #1f6feb;background:#1f6feb;color:#fff;font-size:12px;font-weight:800;padding:6px 12px;border-radius:8px;cursor:pointer;display:none}
    .rc-fullbtn:hover{background:#155ec9}
    .rc-ctl{border:1px solid #d7deea;background:#fff;color:#586479;font-size:12px;font-weight:700;padding:6px 10px;border-radius:8px;cursor:pointer;margin-left:auto}
    .rc-wall{padding:12px;display:grid;gap:10px;grid-template-columns:repeat(3,minmax(0,1fr));align-content:start;overflow:auto}
    .rc-wall.fit{align-content:stretch;overflow:hidden}
    .rc-wall.fit .rc-cam{aspect-ratio:auto;min-height:0}
    .rc-cam{aspect-ratio:16/9;background:#0a0f1a;border:2px solid #1c2634;border-radius:11px;position:relative;overflow:hidden;cursor:pointer}
    .rc-cam[data-has-event="1"]{border-color:#e0353c;box-shadow:0 0 0 3px rgba(224,53,61,.22)}
    .rc-stream{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;background:#0a0f1a;color:transparent;font-size:0}
    .rc-vid{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;background:#0a0f1a}
    .rc-boxes{position:absolute;inset:0;pointer-events:none}
    .obox{position:absolute;border:2px solid #f5b13a;border-radius:4px;transition:left .08s linear,top .08s linear,width .08s linear,height .08s linear}.obox>b{position:absolute;top:-17px;left:-2px;font-size:10px;font-weight:800;padding:1px 5px;border-radius:4px;white-space:nowrap;color:#111}.obox.ev-acc{border-color:#e0353c;box-shadow:0 0 10px rgba(224,53,60,.6)}.obox.ev-acc>b{background:#e0353c;color:#fff}.obox.ev-veh{border-color:#31c46e;box-shadow:0 0 7px rgba(49,196,110,.4)}.obox.ev-veh>b{background:#31c46e;color:#062a16}.obox.ev-ani{border-color:#ff8c1a;box-shadow:0 0 9px rgba(255,140,26,.5)}.obox.ev-ani>b{background:#ff8c1a}.obox.ev-obs{border-color:#f5b13a;box-shadow:0 0 8px rgba(245,177,58,.5)}.obox.ev-obs>b{background:#f5b13a}
    .obox b{position:absolute;top:-19px;left:-2px;background:#f5b13a;color:#1a1300;font-size:10px;font-weight:800;padding:1px 5px;border-radius:4px;white-space:nowrap}
    .rc-ph{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#cbd5e1;font-size:12px;font-weight:700;background:rgba(2,6,23,.42);text-align:center;padding:12px}
    .rc-live{position:absolute;top:8px;left:8px;display:flex;align-items:center;gap:5px;font-size:10px;font-weight:800;color:#fff;background:rgba(0,0,0,.45);padding:3px 7px;border-radius:6px;z-index:2}
    .rc-live i{width:7px;height:7px;border-radius:50%;background:#e0353c}
    .rc-cambadge{position:absolute;top:8px;right:38px;z-index:2;font-size:9.5px;font-weight:800;color:#fff;background:#e0353c;border-radius:5px;padding:2px 6px}
    .rc-aibadge{position:absolute;top:8px;left:56px;z-index:2;font-size:9.5px;font-weight:800;color:#062a16;background:#31c46e;border-radius:5px;padding:2px 6px}
    .rc-fsbtn{position:absolute;top:6px;right:6px;z-index:3;width:26px;height:26px;border:0;border-radius:7px;background:rgba(0,0,0,.5);color:#fff;font-size:13px;cursor:pointer;display:none;align-items:center;justify-content:center}
    .rc-cam:hover .rc-fsbtn{display:flex}
    .rc-fsbtn:hover{background:#1f6feb}
    .rc-lab{position:absolute;left:0;right:0;bottom:0;display:flex;align-items:center;gap:7px;padding:6px 9px;background:linear-gradient(transparent,rgba(0,0,0,.72));color:#eef3fb;font-size:11.5px;font-weight:700}
    .rc-fps{margin-left:auto;font-size:10px;color:#9fb0c6;font-weight:700}
    .rc-cam-empty{border-style:dashed;display:grid;place-items:center;cursor:default}
    .rc-cam-empty span{color:#8a95a8;font-size:12.5px;font-weight:700;text-align:center;padding:14px}
    .rc-right{display:flex;flex-direction:column;gap:10px;min-height:0}
    .rc-eqwrap{flex:none;max-height:34%;background:#fff;border:1px solid #d7deea;border-radius:14px;display:flex;flex-direction:column;overflow:hidden}
    .rc-eqh{display:flex;align-items:center;gap:8px;padding:11px 13px 8px;font-size:12.5px;font-weight:800;border-bottom:1px solid #eef1f6}
    .rc-eqn{font-size:11px;color:#8a95a8;font-weight:700}
    .rc-eqh .rc-grpview{margin-left:auto}
    .rc-eqitems{overflow-y:auto;padding:6px 8px 9px;display:flex;flex-direction:column;gap:4px}
    .rc-eqi{display:flex;align-items:center;gap:8px;padding:7px 9px;border:1px solid #eef1f6;border-radius:9px;background:#fff;cursor:pointer;text-align:left;font-family:inherit;width:100%}
    .rc-eqi:hover{border-color:#1f6feb;background:#f4f8ff}
    .rc-eqi.open{border-left:3px solid #e0353c}
    .rc-eqi.assigned{border-left:3px solid #c07d0c}
    .rc-eqi .t{font-size:12px;font-weight:800;color:#16202e;white-space:nowrap}
    .rc-eqi .c{font-size:11px;color:#586479;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
    .rc-eqi .st{font-size:9.5px;font-weight:800;border-radius:5px;padding:1px 6px;flex:none}
    .rc-eqi .st.open{background:#fde8e9;color:#c22a30}
    .rc-eqi .st.assigned{background:#fdf3e0;color:#9a6408}
    .rc-eqi time{font-size:10px;color:#8a95a8;font-variant-numeric:tabular-nums;flex:none}
    .rc-eq-empty{padding:14px 10px;text-align:center;color:#8a95a8;font-size:12px;font-weight:600}
    .rc-mapwrap{flex:1;background:#fff;border:1px solid #d7deea;border-radius:14px;position:relative;overflow:hidden;min-height:0}
    .rc-mapwrap .kakao-map{position:absolute!important;inset:0!important;min-height:0!important;height:100%!important;width:100%!important;border:0!important;border-radius:0!important}
    .rc-mh{position:absolute;top:0;left:0;right:0;z-index:5;padding:10px 13px;font-size:12px;font-weight:800;color:#16202e;background:linear-gradient(#fff,rgba(255,255,255,0));pointer-events:none}
    .rc-empty-s{padding:22px 14px;text-align:center;color:#8a95a8;font-size:12.5px;font-weight:600}
    .notice{padding:8px 12px;color:#8a95a8;font-size:12px}
    .rc-fs{position:fixed;inset:0;z-index:9999;background:#05070d;display:none;flex-direction:column}
    .rc-fs.on{display:flex}
    .rc-fshead{display:flex;align-items:center;gap:12px;padding:12px 18px;color:#eef3fb;background:#0a0f1a;border-bottom:1px solid #1c2634}
    .rc-fshead b{font-size:15px;font-weight:800}
    .rc-fslive{display:inline-flex;align-items:center;gap:6px;font-size:11px;font-weight:800;background:rgba(224,53,61,.18);color:#ff6b70;padding:3px 9px;border-radius:6px}
    .rc-fslive i{width:8px;height:8px;border-radius:50%;background:#e0353c}
    .rc-fshint{font-size:11.5px;color:#8a97ad;font-weight:700}
    .rc-fszoom{font-size:11.5px;color:#cdd8e8;font-weight:800;font-variant-numeric:tabular-nums;background:#141d2e;border:1px solid #33415a;border-radius:7px;padding:4px 9px}
    .rc-fsclose{margin-left:auto;border:1px solid #33415a;background:#141d2e;color:#eef3fb;font-size:13px;font-weight:800;padding:8px 16px;border-radius:9px;cursor:pointer}
    .rc-fsclose:hover{background:#1c2942}
    .rc-fsmain{flex:1;display:flex;min-height:0}
    .rc-fsbody{flex:1;position:relative;min-height:0;overflow:hidden}
    .rc-fsstage{position:absolute;inset:0;transform-origin:0 0;cursor:grab}
    .rc-fsstage.drag{cursor:grabbing}
    .rc-fspanel{width:344px;flex:none;background:#141d2e;border-left:1px solid #1c2634;color:#e7eef9;display:flex;flex-direction:column;min-height:0;overflow-y:auto}
    @media (max-width:900px){.rc-fsmain{flex-direction:column}.rc-fspanel{width:auto;border-left:0;border-top:1px solid #1c2634;max-height:46vh}}
    .fsp-sec{padding:13px 15px;border-bottom:1px solid #1c2634}
    .fsp-eyebrow{font-size:10.5px;font-weight:800;letter-spacing:.08em;color:#5f7191;text-transform:uppercase;margin:0 0 8px}
    .fsp-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
    .fsp-type{font-size:15px;font-weight:900}
    .fsp-chip{font-size:10.5px;font-weight:800;border-radius:6px;padding:2px 8px}
    .fsp-chip.open{background:rgba(224,53,60,.16);color:#ff8a8e;border:1px solid rgba(224,53,60,.45)}
    .fsp-chip.assigned{background:rgba(192,125,12,.16);color:#f0b45a;border:1px solid rgba(192,125,12,.5)}
    .fsp-chip.resolved,.fsp-chip.ok{background:rgba(27,148,89,.16);color:#57cf95;border:1px solid rgba(27,148,89,.5)}
    .fsp-chip.dismissed,.fsp-chip.off{background:rgba(135,146,164,.16);color:#aab6c8;border:1px solid rgba(135,146,164,.5)}
    .fsp-meta{margin:7px 0 0;font-size:12px;color:#93a3bc;line-height:1.7}
    .fsp-meta b{color:#e7eef9;font-weight:700;font-variant-numeric:tabular-nums}
    .fsp-shotwrap{margin-top:8px;border:1px solid #33415a;border-radius:10px;overflow:hidden;background:#05070d}
    .fsp-shot{display:block;width:100%;aspect-ratio:16/9;object-fit:contain;background:#05070d}
    .fsp-note{margin:9px 0 0;padding:9px 11px;border-radius:9px;background:#0f1726;border:1px solid #1c2634;font-size:12px;color:#93a3bc;line-height:1.65}
    .fsp-note b{color:#f0c464}
    .fsp-juri{display:flex;flex-direction:column;gap:8px}
    .fsp-jrow{display:flex;align-items:center;gap:9px;padding:9px 11px;border-radius:9px;background:#0f1726;border:1px solid #1c2634}
    .fsp-jrow.rec{border-color:rgba(31,111,235,.55);box-shadow:0 0 0 1px rgba(31,111,235,.25)}
    .fsp-jname{font-size:12.5px;font-weight:800}
    .fsp-jsub{font-size:11px;color:#93a3bc;font-variant-numeric:tabular-nums}
    .fsp-jtag{margin-left:auto;font-size:10px;font-weight:900;color:#7fb0ff;border:1px solid rgba(31,111,235,.55);border-radius:5px;padding:1px 6px;flex:none}
    .fsp-acts{display:grid;grid-template-columns:1fr 1fr;gap:8px}
    .fsp-act{border:1px solid #33415a;border-radius:10px;padding:10px 8px;cursor:pointer;background:#0f1726;color:#e7eef9;font-weight:800;font-size:12.5px;display:flex;flex-direction:column;align-items:center;gap:3px;font-family:inherit}
    .fsp-act small{font-weight:600;font-size:10px;color:#5f7191}
    .fsp-act:hover{border-color:#5f7191}
    .fsp-act.primary{background:#1f6feb;border-color:#1f6feb}
    .fsp-act.primary small{color:#cfe1ff}
    .fsp-act.primary:hover{background:#155ec9}
    .fsp-act.done{background:rgba(27,148,89,.14);border-color:rgba(27,148,89,.5)}
    .fsp-act[disabled]{opacity:.45;cursor:not-allowed}
    .fsp-memo{display:flex;gap:8px;margin-top:10px}
    .fsp-memo input,.fsp-select{background:#0f1726;border:1px solid #33415a;border-radius:9px;color:#e7eef9;padding:9px 11px;font-size:12.5px;font-family:inherit}
    .fsp-memo input{flex:1;min-width:0}
    .fsp-memo input::placeholder{color:#5f7191}
    .fsp-memo button{border:1px solid #33415a;background:#0f1726;color:#e7eef9;border-radius:9px;padding:0 14px;font-weight:800;font-size:12px;cursor:pointer;font-family:inherit}
    .fsp-memo button:hover{border-color:#1f6feb;color:#7fb0ff}
    .fsp-select{width:100%;margin-bottom:8px}
    .fsp-log{list-style:none;margin:0;padding:0}
    .fsp-log li{position:relative;padding:0 0 11px 17px;font-size:11.5px;color:#93a3bc;line-height:1.55}
    .fsp-log li:before{content:"";position:absolute;left:4px;top:5px;width:7px;height:7px;border-radius:50%;background:#5f7191}
    .fsp-log li:after{content:"";position:absolute;left:7px;top:14px;bottom:-2px;width:1px;background:#1c2634}
    .fsp-log li:last-child:after{display:none}
    .fsp-log b{color:#e7eef9;font-weight:700}
    .fsp-log time{color:#5f7191;font-variant-numeric:tabular-nums;margin-left:5px;font-size:10.5px}
    .fsp-empty{padding:22px 14px;text-align:center;color:#5f7191;font-size:12.5px;font-weight:600}
    .fsp-msg{margin-top:8px;font-size:11.5px;font-weight:700;color:#57cf95;min-height:15px}
    .fsp-msg.err{color:#ff8a8e}
    .rc-fsvid{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;background:#05070d}
    .rc-fsboxes{position:absolute;inset:0;pointer-events:none}
    @media (max-width:1180px){.rc-wrap{grid-template-columns:1fr minmax(300px,.9fr)}.rc-camlist{display:none}}
    @media (max-width:820px){.rc-wrap{grid-template-columns:1fr;height:auto}.rc-mapwrap{height:320px}.rc-wall{grid-template-columns:1fr!important}}
    </style>'''
    script='''<script>
    (function(){
      function esc(v){try{return CSS.escape(String(v));}catch(e){return String(v);}}
      var wall=document.getElementById('rcWall');
      var baseOrder=[];
      wall.querySelectorAll('.rc-cam[data-camera-id]').forEach(function(c,i){baseOrder.push(c.getAttribute('data-camera-id'));c.setAttribute('data-order',String(i));});
      var currentRegion=null, currentSingle=null;
      function scope(t){var el=document.getElementById('rcScope');if(el)el.textContent=t;}
      function back(show){var el=document.getElementById('rcBack');if(el)el.style.display=show?'':'none';}
      function fullBtn(show){var el=document.getElementById('rcFullBtn');if(el)el.style.display=show?'':'none';}
      function ready(c){var ph=c.querySelector('.rc-ph');if(ph)ph.style.display='none';}
      function mjpgUrl(id){return '/stream/dashboard-overlay.mjpg?camera_id='+encodeURIComponent(id)+'&fps=8&pbuf=1&_='+Date.now();}
      function initCell(c){var url=c.getAttribute('data-hls');var v=c.querySelector('.rc-vid');
        if(!url){var img=c.querySelector('.rc-stream');if(!img||c._mjt)return;var cid=c.getAttribute('data-camera-id');
          img.onload=function(){ready(c);};
          img.onerror=function(){setTimeout(function(){if(c.style.display!=='none')img.src=mjpgUrl(cid);},1500);};
          img.src=mjpgUrl(cid);ready(c);
          c._mjt=setInterval(function(){if(c.style.display==='none')return;img.src=mjpgUrl(cid);ready(c);},30000);return;}
        if(!v||c._hls||v.dataset.native)return;
        if(v.canPlayType('application/vnd.apple.mpegurl')){v.dataset.native='1';v.src=url;v.addEventListener('loadeddata',function(){ready(c);});v.play().catch(function(){});return;}
        if(window.Hls&&Hls.isSupported()){var h=new Hls({maxBufferLength:30,maxMaxBufferLength:60,liveSyncDurationCount:5,backBufferLength:30,lowLatencyMode:false,manifestLoadingTimeOut:15000});h.loadSource(url);h.attachMedia(v);h.on(Hls.Events.FRAG_LOADED,function(){ready(c);});
          h.on(Hls.Events.ERROR,function(e,d){if(!d||!d.fatal)return;
            try{if(d.type==='networkError'){h.startLoad();return;}if(d.type==='mediaError'){h.recoverMediaError();return;}}catch(x){}
            try{h.destroy();}catch(x){}c._hls=null;setTimeout(function(){if(c.style.display!=='none')initCell(c);},2500);  // 치명 오류 시 재생성(멈춤·새로고침 문제 방지)
          });v.play().catch(function(){});c._hls=h;}}
      function destroyCell(c){var v=c.querySelector('.rc-vid');var ph=c.querySelector('.rc-ph');if(c._hls){try{c._hls.destroy();}catch(e){}c._hls=null;}if(c._mjt){clearInterval(c._mjt);c._mjt=null;}var img=c.querySelector('.rc-stream');if(img){img.onload=null;img.removeAttribute('src');}if(v){v.removeAttribute('src');try{v.load();}catch(e){}v.dataset.native='';}if(ph){ph.style.display='flex';ph.textContent='영상 대기';}}
      function fit(n){var cols=(n<=1)?1:Math.min(5,Math.ceil(Math.sqrt(n)));var rows=Math.max(1,Math.ceil(n/cols));wall.style.gridTemplateColumns='repeat('+cols+',minmax(0,1fr))';wall.style.gridTemplateRows='repeat('+rows+',minmax(0,1fr))';wall.classList.add('fit');}
      function only(cells,doPlay){var s=new Set(cells);wall.querySelectorAll('.rc-cam').forEach(function(c){if(s.has(c)){c.style.display='';}else{c.style.display='none';destroyCell(c);}});fit(cells.length);if(doPlay)cells.forEach(initCell);}
      window.rcAnalyzingOnly=function(){var cells=Array.prototype.slice.call(wall.querySelectorAll('.rc-cam[data-analyzing="1"]'));if(!cells.length)return;only(cells,true);scope('AI 분석중 '+cells.length+'대');back(false);fullBtn(false);currentRegion=null;currentSingle=null;selCli(null);};
      window.rcTrashOnly=function(){var cells=Array.prototype.slice.call(wall.querySelectorAll('.rc-cam[data-trash="1"]'));if(!cells.length)return;only(cells,true);scope('TRASH detected '+cells.length);back(false);fullBtn(false);currentRegion=null;currentSingle=null;selCli(null);};
      window.rcAll=function(){var all=Array.prototype.slice.call(wall.querySelectorAll('.rc-cam'));all.forEach(function(c){c.style.display='';destroyCell(c);});wall.classList.remove('fit');wall.style.gridTemplateRows='';wall.style.gridTemplateColumns='repeat(6,minmax(0,1fr))';scope('전체 '+all.length+'대 · 구역/카메라 선택 시 재생');back(false);fullBtn(false);currentRegion=null;currentSingle=null;selCli(null);};
      function regionByName(name){var cells=Array.prototype.slice.call(wall.querySelectorAll('.rc-cam[data-region="'+esc(name)+'"]'));only(cells,true);scope(name+' · '+cells.length+'대');back(false);fullBtn(false);currentRegion=name;currentSingle=null;selCli(null);};
      window.rcRegion=function(btn){regionByName(btn.getAttribute('data-region'));};
      window.rcCamera=function(id){var c=wall.querySelector('.rc-cam[data-camera-id="'+esc(id)+'"]');if(!c)return;only([c],true);var nm=c.getAttribute('data-name')||id;scope('단일 · '+nm);back(true);fullBtn(true);currentSingle=id;selCli(id);if(window.bcSend)bcSend({type:'camera-selected',camera_id:String(id)});};
      window.rcBack=function(){if(currentRegion)regionByName(currentRegion);else rcAll();};
      function selCli(id){document.querySelectorAll('.rc-cli').forEach(function(c){c.classList.toggle('sel',c.getAttribute('data-pick-cam')===String(id));});}
      /* ── 구역/카메라 검색·필터 ── */
      var rcFmode='all';
      window.rcSetF=function(b){rcFmode=b.getAttribute('data-f');document.querySelectorAll('.rc-fchip').forEach(function(c){c.classList.toggle('on',c===b);});rcFilter();};
      window.rcFilter=function(){
        var el=document.getElementById('rcSearch');var q=(el?el.value:'').trim().toLowerCase();
        var seen={},shown=0;
        document.querySelectorAll('.rc-camlist .rc-cli').forEach(function(c){
          var nm=c.getAttribute('data-name')||'';
          var ev=c.getAttribute('data-ev')==='1',ana=c.getAttribute('data-ana')==='1';
          var okT=!q||nm.indexOf(q)>=0;
          var okF=(rcFmode==='all')||(rcFmode==='ev'&&ev)||(rcFmode==='ana'&&ana);
          var show=okT&&okF;c.style.display=show?'':'none';
          if(show){seen[c.getAttribute('data-region')||'']=1;shown++;}
        });
        document.querySelectorAll('.rc-camlist .rc-clgrp').forEach(function(g){
          if(g.classList.contains('rc-clall')){g.style.display='';return;}
          g.style.display=seen[g.getAttribute('data-region')||'']?'':'none';
        });
        var fc=document.getElementById('rcFcount');
        if(fc)fc.textContent=(q||rcFmode!=='all')?(shown+'대 표시'):'';
      };
      /* ── 전체화면 + 휠 줌 ── */
      var fs=document.getElementById('rcFs'),fsVid=document.getElementById('rcFsVid'),fsStage=document.getElementById('rcFsStage'),fsBody=document.getElementById('rcFsBody'),fsHls=null,fsCam=null;
      var fz=1,fx=0,fy=0;
      function fsApply(){fsStage.style.transform='translate('+fx+'px,'+fy+'px) scale('+fz+')';var z=document.getElementById('rcFsZoom');if(z)z.textContent=Math.round(fz*100)+'%';}
      function fsReset(){fz=1;fx=0;fy=0;fsApply();}
      function fsStop(){if(fsHls){try{fsHls.destroy();}catch(e){}fsHls=null;}if(fsVid){fsVid.removeAttribute('src');try{fsVid.load();}catch(e){}fsVid.dataset.native='';}}
      window.rcFull=function(id,eventId){id=id||currentSingle;if(!id)return;eventId=eventId||'';var c=wall.querySelector('.rc-cam[data-camera-id="'+esc(id)+'"]');if(!c)return;fsCam=id;fsReset();
        document.getElementById('rcFsName').textContent=c.getAttribute('data-name')||id;
        var url=c.getAttribute('data-hls');fsStop();
        var fsImg=document.getElementById('rcFsImg');
        if(url&&fsVid){fsVid.style.display='';if(fsImg){fsImg.style.display='none';fsImg.removeAttribute('src');}
          if(fsVid.canPlayType('application/vnd.apple.mpegurl')){fsVid.dataset.native='1';fsVid.src=url;fsVid.play().catch(function(){});}
          else if(window.Hls&&Hls.isSupported()){fsHls=new Hls({maxBufferLength:30,maxMaxBufferLength:60,liveSyncDurationCount:5,backBufferLength:30,lowLatencyMode:false});fsHls.loadSource(url);fsHls.attachMedia(fsVid);fsVid.play().catch(function(){});}}
        else if(fsImg){fsVid.style.display='none';fsImg.style.display='';fsImg.src=mjpgUrl(id);}
        fs.classList.add('on');document.body.style.overflow='hidden';fsPanelLoad(id,eventId);};
      window.rcFsClose=function(){fs.classList.remove('on');document.body.style.overflow='';fsStop();fsCam=null;fsReset();var bl=document.getElementById('rcFsBoxes');if(bl)bl.innerHTML='';var pn=document.getElementById('rcFsPanel');if(pn)pn.innerHTML='';var fi=document.getElementById('rcFsImg');if(fi){fi.style.display='none';fi.removeAttribute('src');}};
      window.rcEqOpen=function(cid,eventId){rcCamera(cid);rcFull(cid,eventId||'');if(window.bcSend)bcSend({type:'event-open',camera_id:String(cid),event_id:String(eventId||'')});};
__PANEL_QUEUE_JS__
      fsBody.addEventListener('wheel',function(e){e.preventDefault();var b=fsBody.getBoundingClientRect();var px=e.clientX-b.left,py=e.clientY-b.top;var d=e.deltaY<0?1.15:1/1.15;var nz=Math.min(8,Math.max(1,fz*d));var k=nz/fz;fx=px-(px-fx)*k;fy=py-(py-fy)*k;fz=nz;if(fz<=1.001){fx=0;fy=0;fz=1;}fsApply();},{passive:false});
      var dg=false,lx=0,ly=0;
      fsBody.addEventListener('mousedown',function(e){if(fz<=1)return;dg=true;lx=e.clientX;ly=e.clientY;fsStage.classList.add('drag');});
      window.addEventListener('mousemove',function(e){if(!dg)return;fx+=e.clientX-lx;fy+=e.clientY-ly;lx=e.clientX;ly=e.clientY;fsApply();});
      window.addEventListener('mouseup',function(){dg=false;fsStage.classList.remove('drag');});
      fsBody.addEventListener('dblclick',function(){fsReset();});
      document.addEventListener('keydown',function(e){if(e.key==='Escape'&&fs.classList.contains('on'))rcFsClose();});
      document.addEventListener('click',function(e){
        var fsb=e.target.closest('.rc-fsbtn[data-fs]');if(fsb){e.stopPropagation();rcCamera(fsb.getAttribute('data-fs'));rcFull(fsb.getAttribute('data-fs'));return;}
        var gv=e.target.closest('.rc-grpview[data-region]');if(gv){rcRegion(gv);return;}
        var cli=e.target.closest('.rc-cli[data-pick-cam]');if(cli){rcCamera(cli.getAttribute('data-pick-cam'));return;}
        var mp=e.target.closest('.map-cctv-pick');if(mp){e.preventDefault();rcCamera(mp.getAttribute('data-camera-id'));return;}
        var cam=e.target.closest('.rc-cam[data-camera-id]');if(cam){var cid=cam.getAttribute('data-camera-id');rcCamera(cid);rcFull(cid);return;}
      });
      wall.addEventListener('dblclick',function(e){var cam=e.target.closest('.rc-cam[data-camera-id]');if(cam)rcFull(cam.getAttribute('data-camera-id'));});
      function oboxCls(d){var et=String(d.project_event_type||'');return et==='accident'||et==='accident_candidate'?'ev-acc':et==='vehicle'?'ev-veh':et==='animal_appearance'||et==='animal_dead'?'ev-ani':'ev-obs';}function renderBoxes(layer,img,dets,m){if(!layer||!img)return;var mw=Number(m.width||1920),mh=Number(m.height||1080);var b=img.getBoundingClientRect();if(!b.width){layer.innerHTML='';return;}var s=Math.max(b.width/mw,b.height/mh),ox=(b.width-mw*s)/2,oy=(b.height-mh*s)/2;layer.innerHTML=dets.map(function(d){var q=d.bbox_xyxy||[0,0,0,0];var x=ox+q[0]*s,y=oy+q[1]*s,w=(q[2]-q[0])*s,h=(q[3]-q[1])*s;var label=(d.display_label||d.label||'객체');return '<div class="obox '+oboxCls(d)+'" style="left:'+x+'px;top:'+y+'px;width:'+w+'px;height:'+h+'px"><b>'+label+'</b></div>';}).join('');}
      function renderBoxesContain(layer,vid,dets,m){if(!layer||!vid)return;var vw=vid.offsetWidth,vh=vid.offsetHeight;if(!vw){layer.innerHTML='';return;}var mw=Number(m.width||1920),mh=Number(m.height||1080);var s=Math.min(vw/mw,vh/mh);var ox=(vw-mw*s)/2,oy=(vh-mh*s)/2;layer.innerHTML=dets.map(function(d){var q=d.bbox_xyxy||[0,0,0,0];var x=ox+q[0]*s,y=oy+q[1]*s,w=(q[2]-q[0])*s,h=(q[3]-q[1])*s;var label=(d.display_label||d.label||'객체');return '<div class="obox '+oboxCls(d)+'" style="left:'+x+'px;top:'+y+'px;width:'+w+'px;height:'+h+'px"><b>'+label+'</b></div>';}).join('');}
      var busy=false;
      var coordHist=[];         /* {t, cams} 수신시각별 좌표 버퍼 */
      var WORKER_LAG_MS=4000;   /* 워커의 라이브 대비 분석 지연(대략 상수). ?workerlag=ms 로 조정 */
      var BOX_DELAY_FIX=0;      /* ?boxdelay=ms 주면 측정지연 대신 고정 지연(디버그) */
      try{var _q=new URLSearchParams(location.search);var _wl=_q.get('workerlag');if(_wl)WORKER_LAG_MS=parseInt(_wl)||WORKER_LAG_MS;var _bd=_q.get('boxdelay');if(_bd)BOX_DELAY_FIX=parseInt(_bd)||0;}catch(e){}
      function updateTrashOrder(cams){cams=cams||{};var trash={};Object.keys(cams).forEach(function(id){if(cams[id]&&cams[id].trash_detected)trash[id]=1;});
        wall.querySelectorAll('.rc-cam[data-camera-id]').forEach(function(c){var on=!!trash[c.getAttribute('data-camera-id')];c.setAttribute('data-trash',on?'1':'0');});
        document.querySelectorAll('.rc-cli[data-pick-cam]').forEach(function(c){var on=!!trash[c.getAttribute('data-pick-cam')];c.setAttribute('data-trash',on?'1':'0');});
        var cells=Array.prototype.slice.call(wall.querySelectorAll('.rc-cam[data-camera-id]'));
        cells.sort(function(a,b){var aa=a.getAttribute('data-analyzing')==='1'?0:1,ba=b.getAttribute('data-analyzing')==='1'?0:1;if(aa!==ba)return aa-ba;var at=a.getAttribute('data-trash')==='1'?0:1,bt=b.getAttribute('data-trash')==='1'?0:1;if(at!==bt)return at-bt;return Number(a.getAttribute('data-order')||0)-Number(b.getAttribute('data-order')||0);});
        cells.forEach(function(c){wall.appendChild(c);});}
      async function poll(){if(busy)return;busy=true;try{var r=await fetch('/api/product/overlay-boxes',{cache:'no-store',credentials:'same-origin'});var p=await r.json();updateTrashOrder(p.cameras||{});coordHist.push({t:Date.now(),cams:p.cameras||{}});while(coordHist.length>300)coordHist.shift();}catch(e){}finally{busy=false;}}
      function camsAt(t){var best=null,bd=1e12;for(var i=0;i<coordHist.length;i++){var d=Math.abs(coordHist[i].t-t);if(d<bd){bd=d;best=coordHist[i];}}return (best&&best.cams)||{};}
      function delayMs(hlsInst){if(BOX_DELAY_FIX>0)return BOX_DELAY_FIX;var L=(hlsInst&&typeof hlsInst.latency==='number'&&hlsInst.latency>0)?hlsInst.latency*1000:13000;return Math.max(0,L-WORKER_LAG_MS);}
      function drawBoxes(){var now=Date.now();
        wall.querySelectorAll('.rc-cam[data-camera-id]').forEach(function(c){if(c.style.display==='none')return;var bl=c.querySelector('.rc-boxes');if(!bl)return;
          var vid=c.querySelector('.rc-vid');if(!vid){bl.innerHTML='';return;}  /* MJPEG(번인) 카메라는 좌표 그리기 스킵(이미 영상에 박스) */
          var e=camsAt(now-delayMs(c._hls))[c.getAttribute('data-camera-id')];if(e){renderBoxes(bl,vid,e.detections||[],e.metrics||{});}else{bl.innerHTML='';}});
        if(fs.classList.contains('on')&&fsCam){var layer=document.getElementById('rcFsBoxes');var vidOn=(fsVid&&fsVid.style.display!=='none');
          if(!vidOn){if(layer)layer.innerHTML='';}  /* 전체화면 MJPEG(번인)도 스킵 */
          else{var fe=camsAt(now-delayMs(fsHls))[String(fsCam)];if(fe){renderBoxesContain(layer,fsVid,fe.detections||[],fe.metrics||{});}else if(layer){layer.innerHTML='';}}}
      }
      var fg=document.querySelector('.rc-grpview[data-region]');
      var bootCamera=__BOOT_CAMERA_ID__;
      function boot(){if(bootCamera&&wall.querySelector('.rc-cam[data-camera-id="'+esc(bootCamera)+'"]')){rcCamera(bootCamera);return;}if(fg)regionByName(fg.getAttribute('data-region'));else rcAll();}
      boot();
      if(bc)bc.onmessage=function(ev){var m=ev.data||{};bcApplying=true;try{
        if(m.type==='event-open'&&m.camera_id){rcCamera(String(m.camera_id));rcFull(String(m.camera_id),String(m.event_id||''));}
        else if(m.type==='camera-selected'&&m.camera_id){rcCamera(String(m.camera_id));}
        else if(m.type==='events-changed'&&window.rcEqRefresh){rcEqRefresh();}
      }finally{bcApplying=false;}};
      window.rcOpenConsole=function(){window.open(location.pathname+'?view=console','abcConsole','width=560,height=940');};
      window.rcOpenMap=function(){window.open(location.pathname+'?view=map','abcMap','width=980,height=820');};
      window.rcOpenHistory=function(){window.open('/operator/product/events','abcHistory','width=1150,height=820');};
      window.rcOpenManage=function(){window.open('/operator/manage','abcManage','width=1150,height=820');};
      window.rcMerge=function(){['abcConsole','abcMap'].forEach(function(n){try{var w=window.open('',n);if(w)w.close();}catch(e){}});location.href=location.pathname;};
      window.rcSplit=function(){rcOpenConsole();rcOpenMap();location.href=location.pathname+'?view=video';};
      if(!window.Hls){var t=setInterval(function(){if(window.Hls){clearInterval(t);wall.querySelectorAll('.rc-cam').forEach(function(c){if(c.style.display!=='none')initCell(c);});}},400);setTimeout(function(){clearInterval(t);},4000);}
      poll();setInterval(poll,200);setInterval(drawBoxes,120);  /* 좌표 폴링(버퍼) + 지연 그리기(영상 지연에 싱크) */
    })();
    </script>'''
    leg=('<div class="rc-leg">'
        '<span><i class="rc-d danger"></i>긴급 <b>{danger}</b></span>'
        '<span><i class="rc-d warn"></i>주의 <b>{warn}</b></span>'
        '<span><i class="rc-d ok"></i>정상 <b>{ok}</b></span>'
        '<span><i class="rc-d off"></i>끊김 <b>{off}</b></span>'
        '</div>').format(**counts)
    queue_wrap=('<div class="rc-eqwrap"><div class="rc-eqh">\U0001F514 이벤트 큐<span class="rc-eqn" id="rcEqCount"></span><button type="button" class="rc-grpview" onclick="rcEqRefresh()">새로고침</button></div><div class="rc-eqitems" id="rcEqItems"><div class="rc-eq-empty">불러오는 중…</div></div></div>')
    map_block=('<div class="rc-mapwrap"><div class="rc-mh">\U0001F5FA️ 지도 · 도로 구간=심각도 · 확대 시 카메라·방향</div>' + operator_kakao_map_control(cams, 400) + '</div>')
    realtime_chip=('<div class="rc-rt">' + supabase_browser_realtime_html(reload_delay_ms=1500, min_reload_interval_ms=120000, soft_refresh=True) + '</div>')
    base_css=('<style>html,body{margin:0;height:100%}body{background:#e5eaf1;color:#16202e;font-family:system-ui,-apple-system,Segoe UI,sans-serif}.rc-page{padding:10px}.kakao-map{position:relative}'
      + '.rc-rt{display:none}'
      + '.rc-wrap.cols2{grid-template-columns:236px minmax(0,1fr)}'
      + '.rc-console{display:grid;grid-template-rows:minmax(0,1fr) minmax(0,1.25fr);gap:10px;height:calc(100vh - 20px)}'
      + '.rc-console .rc-eqwrap{max-height:none;flex:1}'
      + '.rc-console .rc-fspanel{width:auto;border:0;border-radius:14px;overflow-y:auto}'
      + '.rc-maponly{height:calc(100vh - 20px)}.rc-maponly .rc-mapwrap{height:100%}</style>')

    if view=='console':
        body=('<div class="rc-console">' + queue_wrap
          + '<aside class="rc-fspanel" id="rcFsPanel" aria-label="카메라 정보 · 이벤트 조치"><div class="fsp-empty" style="padding-top:40px">영상 창에서 카메라를 선택하거나<br>위 이벤트 큐를 클릭하세요</div></aside></div>')
        console_js=('<script>(function(){'
          + DASHBOARD_BC_JS
          + "window.rcEqOpen=function(cid,eventId){if(!cid)return;eventId=eventId||'';fsPanelLoad(String(cid),String(eventId));if(window.bcSend)bcSend({type:'event-open',camera_id:String(cid),event_id:String(eventId)});};"
          + DASHBOARD_PANEL_QUEUE_JS
          + "if(bc)bc.onmessage=function(ev){var m=ev.data||{};bcApplying=true;try{"
          + "if((m.type==='camera-selected'||m.type==='event-open')&&m.camera_id){fsPanelLoad(String(m.camera_id),String(m.event_id||''));}"
          + "else if(m.type==='events-changed'&&window.rcEqRefresh){rcEqRefresh();}"
          + "}finally{bcApplying=false;}};"
          + '})();</script>')
        return ('<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ABC 관제 콘솔 · 이벤트/조치</title>'
          + base_css + style + '</head><body><div class="rc-page">' + body + '</div>' + realtime_chip + console_js + '</body></html>')

    if view=='map':
        campos_json=json.dumps({c['camera_id']:[c['lat'],c['lng']] for c in cams if c.get('camera_id')}, ensure_ascii=False)
        map_js=('<script>(function(){'
          + DASHBOARD_BC_JS
          + 'var CAMPOS=' + campos_json + ';'
          + "window.rcCamera=function(id){if(window.bcSend)bcSend({type:'camera-selected',camera_id:String(id)});focusCam(String(id));};"
          + 'function focusCam(id){var pos=CAMPOS[id];if(pos&&window.__opMap&&window.kakao&&kakao.maps){__opMap.panTo(new kakao.maps.LatLng(Number(pos[0]),Number(pos[1])));if(__opMap.getLevel()>4)__opMap.setLevel(4);}}'
          + 'function relayout(){if(window.__opMap&&__opMap.relayout){__opMap.relayout();}}'
          + 'setTimeout(relayout,300);setTimeout(relayout,1200);window.addEventListener("resize",relayout);'
          + "if(bc)bc.onmessage=function(ev){var m=ev.data||{};bcApplying=true;try{if((m.type==='camera-selected'||m.type==='event-open')&&m.camera_id){focusCam(String(m.camera_id));}}finally{bcApplying=false;}};"
          + '})();</script>')
        return ('<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ABC 상황 지도</title>'
          + base_css + style + '</head><body><div class="rc-page"><div class="rc-maponly">' + map_block + '</div></div>' + map_js + '</body></html>')

    aux_btn=('<button type="button" class="rc-ctl" onclick="rcOpenHistory()" title="이벤트 이력을 새 창으로">\U0001F4DC 이력</button>'
      + '<button type="button" class="rc-ctl" onclick="rcOpenManage()" title="관리(등록·설정)를 새 창으로">⚙ 관리</button>')
    if view=='video':
        # 분리 모드: 창별 개별 열기(팝업 차단 회피) + 합치기 복귀
        split_btn=('<button type="button" class="rc-ctl" onclick="rcOpenConsole()">\U0001F39B 콘솔 창</button>'
          + '<button type="button" class="rc-ctl" onclick="rcOpenMap()">\U0001F5FA 지도 창</button>'
          + aux_btn
          + '<button type="button" class="rc-ctl" onclick="rcMerge()" title="분리 창을 닫고 통합 화면으로">\U0001F5D7 창 합치기</button>')
    else:
        split_btn=aux_btn+'<button type="button" class="rc-ctl" onclick="rcSplit()" title="콘솔·지도 창을 분리해 멀티 모니터로 배치">\U0001F5A5 창 분리</button>'
    body=('<div class="rc-wrap' + (' cols2' if view=='video' else '') + '">'
      +   '<aside class="rc-camlist"><div class="rc-clh">구역 · 카메라<span class="rc-n">' + str(len(cctv)) + '대</span></div>'
      +     '<div class="rc-search"><input id="rcSearch" type="search" placeholder="이름·구역·번호 검색" oninput="rcFilter()" autocomplete="off">'
      +       '<div class="rc-fchips"><button type="button" class="rc-fchip on" data-f="all" onclick="rcSetF(this)">전체</button>'
      +       '<button type="button" class="rc-fchip" data-f="ev" onclick="rcSetF(this)">이상상황</button>'
      +       '<button type="button" class="rc-fchip" data-f="ana" onclick="rcSetF(this)">AI 분석중</button></div>'
      +       '<div class="rc-fcount" id="rcFcount"></div></div>'
      +     leg + '<div class="rc-clitems">' + cam_items + '</div></aside>'
      +   '<section class="rc-stage"><div class="rc-stagehead"><h2 class="rc-h">영상</h2><span class="rc-scope" id="rcScope">구역 선택</span><button type="button" class="rc-back" id="rcBack" onclick="rcBack()" style="display:none">◀ 구역</button><button type="button" class="rc-fullbtn" id="rcFullBtn" onclick="rcFull()">⛶ 전체화면</button><button type="button" class="rc-ctl" onclick="rcAll()">전체 카메라</button>' + split_btn + '</div><div class="rc-wall" id="rcWall">' + grid_cells + '</div></section>'
      +   ('' if view=='video' else '<aside class="rc-right">' + queue_wrap + map_block + '</aside>')
      + '</div>'
      + '<div class="rc-fs" id="rcFs"><div class="rc-fshead"><span class="rc-fslive"><i></i>LIVE</span><b id="rcFsName">카메라</b><span class="rc-fszoom" id="rcFsZoom">100%</span><span class="rc-fshint">휠: 확대/축소 · 드래그: 이동 · 더블클릭: 원래대로</span><button type="button" class="rc-fsclose" onclick="rcFsClose()">✕ 닫기 (Esc)</button></div><div class="rc-fsmain"><div class="rc-fsbody" id="rcFsBody"><div class="rc-fsstage" id="rcFsStage"><video class="rc-fsvid" id="rcFsVid" muted playsinline></video><img class="rc-fsvid" id="rcFsImg" alt="" style="display:none"><div class="rc-fsboxes" id="rcFsBoxes"></div></div></div><aside class="rc-fspanel" id="rcFsPanel" aria-label="카메라 정보 · 이벤트 조치"></aside></div></div>')
    page=('<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>' + ('ABC 영상 월' if view=='video' else 'ABC 실시간 관제') + '</title>'
      + base_css
      + style
      + '</head><body><div class="rc-page">' + body + '</div>'
      + realtime_chip
      + '<script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.15/dist/hls.min.js"></script>'
      + script + '</body></html>')
    page=page.replace('__PANEL_QUEUE_JS__', DASHBOARD_BC_JS+DASHBOARD_PANEL_QUEUE_JS)
    page=page.replace('__GPU_STREAM_BASE__', json.dumps(current_gpu_stream_base()))
    page=page.replace('__BOOT_CAMERA_ID__', json.dumps(boot_camera_id))
    return page


def operator_map_page(user):
    body=operator_dashboard_page(user)
    cctv_form='{}{}{}{}{}'.format(operator_field_html('operator_label','CCTV 이름',True), operator_field_html('address_text','주소',True), operator_field_html('location_note','설치 위치 설명',True), operator_field_html('camera_index','선택한 카메라 번호',False,'0'), operator_field_html('camera_label','선택한 카메라 이름',False,'노트북 내장 카메라 또는 USB 웹캠'))
    event_form='{}{}{}{}'.format(operator_field_html('title','이벤트 제목',True), operator_field_html('event_type','유형',True,'accident'), operator_field_html('event_status','상태',True,'open'), operator_field_html('address_text','위치/주소',False))
    action_form='{}{}{}'.format(operator_field_html('title','조치 제목',True), operator_field_html('action_type','조치 유형',True,'report'), operator_field_html('operator_note','조치 내용',True))
    extra='<section class="card section-gap"><h2>주소 변환 후 CCTV로 저장</h2><p><a href="/downloads/camera-sender.py">센더 받기</a></p><form method="post" action="/api/operator/geocode-to-cctv" class="form-grid">{}<p><button class="btn">Kakao 주소 결과로 CCTV 저장</button></p></form></section><section class="card section-gap"><h2>지도에서 이벤트 신고</h2><form method="post" action="/api/operator/events" class="form-grid">{}<p><button class="btn">이벤트 신고</button></p></form></section><section class="card section-gap"><h2>지도에서 조치/신고 처리</h2><form method="post" action="/api/operator/action-logs" class="form-grid">{}<p><button class="btn">조치 기록</button></p></form></section>'.format(cctv_form, event_form, action_form)
    return body.replace('</main>', extra+'</main>')

def operator_product_menu_page(user):
    summary=operator_summary()['summary']
    cards='<a href="/operator/dashboard">실시간 관제</a><span>지도 · 영상 · 이벤트를 한 화면에서 처리</span><a href="/operator/product/map">지도</a>' + ''.join('<a href="{}"><b>{}</b><br><small>{}</small></a>'.format(href,label,desc) for _,label,desc,href in PRODUCT_SECTION_LINKS if href!='/operator/dashboard') + '<a href="/operator/product">관제 메뉴</a>'
    body='<h1 class="page-title">관제 메뉴</h1><section class="card"><h2>업무 메뉴</h2><div class="menu-actions">{}</div></section><section class="summary" aria-label="운영 요약"><div class="summary-card ok">등록 CCTV {}<br><b>{}</b></div><div class="summary-card danger">진행 중 이벤트 {}<br><b>{}</b></div><div class="summary-card warn">조치 로그 {}<br><b>{}</b></div><div class="summary-card off">관할 기관<br><b>{}</b></div></section>'.format(cards, summary['registered_cctv_count'], summary['registered_cctv_count'], summary['open_event_count'], summary['open_event_count'], summary['action_count'], summary['action_count'], summary['jurisdiction_count'])
    return operator_shell(user, '관제 메뉴', body, 'dashboard')


def supabase_browser_realtime_html(reload_delay_ms=1200, min_reload_interval_ms=0, soft_refresh=False):
    """Return browser-side Supabase Realtime wiring with public anon config only.

    reload_delay_ms: debounce after the last received change before refreshing.
    min_reload_interval_ms: floor between refreshes so busy tables (AI events)
    cannot reload the control room into unusability.
    soft_refresh: 관제 화면용 — road_events 변동은 페이지 리로드 대신 이벤트 큐·조치
    패널만 갱신한다 (AI 분석 중 30초마다 화면이 통째로 새로고침되는 문제 방지).
    """
    project_url=(os.getenv('NEXT_PUBLIC_SUPABASE_URL') or os.getenv('SUPABASE_URL') or '').strip().rstrip('/')
    anon_key=(os.getenv('NEXT_PUBLIC_SUPABASE_ANON_KEY') or os.getenv('SUPABASE_PUBLISHABLE_KEY') or os.getenv('SUPABASE_ANON_KEY') or '').strip()
    if not project_url or not anon_key:
        return '<div class="empty-state" id="supabaseRealtimeStatus">Supabase 브라우저 실시간: 대기 - 공개 URL/anon key 필요</div>'
    template = """<div class="empty-state" id="supabaseRealtimeStatus">Supabase 브라우저 실시간: 연결 시도 중</div>
<script src="https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2"></script>
<script>
(function(){
  const statusEl=document.getElementById('supabaseRealtimeStatus');
  const supabaseUrl=__URL__;
  const supabaseAnonKey=__KEY__;
  const reloadDelayMs=__RELOAD_DELAY_MS__;
  const minReloadIntervalMs=__MIN_RELOAD_INTERVAL_MS__;
  if(!window.supabase||!supabaseUrl||!supabaseAnonKey){ if(statusEl) statusEl.textContent='Supabase 브라우저 실시간: SDK/설정 없음'; return; }
  const client=window.supabase.createClient(supabaseUrl, supabaseAnonKey);
  let reloadTimer=null;
  let lastReloadAt=0;
  try{ lastReloadAt=Number(sessionStorage.getItem('sbRealtimeLastReloadAt')||0); }catch(e){}
  function mark(text){ if(statusEl) statusEl.textContent=text; }
  function scheduleRefresh(payload){
    mark('Supabase 브라우저 실시간: 변경 수신 - 화면 갱신 예약 ('+(payload.table||'table')+')');
    const wait=Math.max(reloadDelayMs, minReloadIntervalMs-(Date.now()-lastReloadAt));
    if(reloadTimer) clearTimeout(reloadTimer);
    reloadTimer=setTimeout(function(){
      try{ sessionStorage.setItem('sbRealtimeLastReloadAt', String(Date.now())); }catch(e){}
      window.location.reload();
    }, wait);
  }
  var SOFT=__SOFT__;
  function onEventsChange(payload){
    if(!SOFT){ scheduleRefresh(payload); return; }
    mark('Supabase 브라우저 실시간: 이벤트 변동 수신');
    try{ if(window.rcEqRefresh) rcEqRefresh(); }catch(e){}
    try{ if(window.__panelCam && window.fsPanelLoad) fsPanelLoad(window.__panelCam); }catch(e){}
  }
  client.channel('operator-product-browser-realtime')
    .on('postgres_changes',{event:'*',schema:'public',table:'cctv_cameras'},scheduleRefresh)
    .on('postgres_changes',{event:'*',schema:'public',table:'cctv_stream_endpoints'},scheduleRefresh)
    .on('postgres_changes',{event:'*',schema:'public',table:'road_events'},onEventsChange)
    .subscribe(function(status){ mark('Supabase 브라우저 실시간: '+status); });
})();
</script>"""
    return (template
        .replace('__URL__', json.dumps(project_url))
        .replace('__KEY__', json.dumps(anon_key))
        .replace('__RELOAD_DELAY_MS__', str(int(reload_delay_ms)))
        .replace('__MIN_RELOAD_INTERVAL_MS__', str(int(min_reload_interval_ms)))
        .replace('__SOFT__', 'true' if soft_refresh else 'false'))

def sejong_cctv_status_html():
    payload=sejong_cctv_status_payload()
    readiness=payload['import_readiness']
    source_links=''.join('<a href="{url}" target="_blank" rel="noopener">{label}</a>'.format(
        url=html.escape(src['url'],quote=True), label=html.escape(src['label'])) for src in payload['official_sources'])
    preview=''.join('<li><b>{}</b><span>{}</span><small>{}</small></li>'.format(
        html.escape(item.get('title') or item.get('camera_id') or 'CCTV'),
        html.escape(item.get('address_text') or 'No address'),
        html.escape('stream' if item.get('has_stream') else 'metadata only')) for item in payload['items_preview'])
    if not preview:
        preview='<li><b>No Sejong CCTV rows loaded</b><span>Official API key required before automated import.</span><small>no synthetic rows inserted</small></li>'
    ready_label='ready' if readiness['its_stream_import_ready'] or readiness['sejong_inventory_import_ready'] or readiness.get('sejong_bis_live_currently_connected') else 'needs key'
    return '''<section class="card sejong-panel">
      <div class="panel-head"><div><h2>Sejong CCTV coverage</h2><p>Registered Sejong CCTV rows are counted from real local records inside the Sejong WGS84 box or Sejong addresses.</p></div><span class="ready-pill {ready_cls}">{ready}</span></div>
      <div class="metric-strip"><span><b>{registered}</b> Sejong rows</span><span><b>{active}</b> active</span><span><b>{streamed}</b> stream connected</span></div>
      <ul class="mini-list">{preview}</ul>
      <div class="source-line">{sources}</div>
      <pre class="command-line">{bis_cmd}
{inventory_cmd}
{stream_cmd}</pre>
    </section>'''.format(
        ready_cls='ok' if ready_label=='ready' else 'warn',
        ready=html.escape(ready_label),
        registered=payload['registered_sejong_cctv_count'],
        active=payload['active_sejong_cctv_count'],
        streamed=payload['stream_connected_sejong_cctv_count'],
        preview=preview,
        sources=source_links,
        bis_cmd=html.escape(readiness['sejong_bis_live_import_command']),
        inventory_cmd=html.escape(readiness['sejong_inventory_import_command']),
        stream_cmd=html.escape(readiness['its_stream_import_command']))

def detection_mechanism_html():
    payload=detection_mechanism_payload()
    rules=payload['event_creation_rules']
    steps=''.join('<li><b>{}</b><span>{}</span></li>'.format(html.escape(step['step']), html.escape(step['summary'])) for step in payload['pipeline_steps'])
    current=payload['current_status']
    return '''<section class="card detection-panel">
      <div class="panel-head"><div><h2>Detection mechanism</h2><p>Frame analysis creates events only after confidence, eligibility, and duplicate checks pass.</p></div><span class="ready-pill ok">raw video off</span></div>
      <ol class="mini-list ordered">{steps}</ol>
      <div class="metric-strip"><span><b>{confidence}</b> min confidence</span><span><b>{dedup}s</b> duplicate window</span><span><b>{fresh}ms</b> overlay freshness</span></div>
      <p class="mechanism-note">Event position comes from the registered camera location. Stored fields are detection metadata only: camera, frame, event type, confidence, box, metrics, and GPU node.</p>
      <p class="mechanism-note">Current overlay: {overlay}; analyzing cameras: {cams}</p>
    </section>'''.format(
        steps=steps,
        confidence=html.escape(str(rules['min_confidence'])),
        dedup=html.escape(str(rules['dedup_window_seconds'])),
        fresh=html.escape(str(payload['display_rules']['fresh_overlay_window_ms'])),
        overlay='fresh' if current['latest_overlay_fresh'] else 'not fresh',
        cams=html.escape(', '.join(current['analyzing_camera_ids']) or 'none'))

def operator_cctv_management_page(user, query=None):
    cctv=operator_list('cctv'); counts=status_counts(cctv)
    def row(i):
        cid=flat_camera_id(i)
        transport='HLS' if i.get('hls_url') else ('센더' if i.get('camera_label') or i.get('webrtc_room_id') else '-')
        region=str(i.get('emd') or '')
        rec_id=html.escape(str(i.get('id','')))
        del_form=('<form method="post" action="/api/operator/cctv/delete" onsubmit="return confirm(\'{}을(를) 삭제할까요?\')" style="display:inline">'
            '<input type="hidden" name="id" value="{}"><input type="hidden" name="redirect_to" value="/operator/cctv-management">'
            '<button class="cctv-del" type="submit">삭제</button></form>').format(html.escape(i.get('title',''),quote=True), rec_id)
        view_btn='<a class="cctv-view" href="/operator/dashboard?camera_id={}" title="관제 화면에서 보기">\U0001F4FA 보기</a>'.format(html.escape(cid,quote=True))
        carried=''.join('<input type="hidden" name="{}" value="{}">'.format(html.escape(name), html.escape(str(i.get(name,'') or ''),quote=True)) for name in ('lat','lng','camera_index','camera_label','source_ref','status'))
        edit_form=('<details class="cctv-edit"><summary>✎ 수정</summary>'
            '<form method="post" action="/api/operator/cctv/update" class="cctv-edit-form">'
            '<input type="hidden" name="id" value="{rid}"><input type="hidden" name="redirect_to" value="/operator/cctv-management">{carried}'
            '<label>이름<input name="operator_label" value="{t}" required></label>'
            '<label>주소<input name="address_text" value="{a}" required></label>'
            '<label>설치 위치<input name="location_note" value="{ln}" required></label>'
            '<button type="submit">수정 저장</button></form></details>').format(
            rid=rec_id, carried=carried, t=html.escape(i.get('operator_label') or i.get('title',''),quote=True),
            a=html.escape(i.get('address_text') or '',quote=True), ln=html.escape(str(i.get('location_note') or ''),quote=True))
        return '<tr class="cctv-row" data-search="{search}"><td><span class="status-dot {cls}"></span>{slabel}</td><td><b>{title}</b>{edit}</td><td>{region}</td><td>{addr}</td><td class="mono">{cid}</td><td><span class="cctv-tp {tpcls}">{tp}</span></td><td>{view} {dele}</td></tr>'.format(
            search=html.escape((i.get('title','')+' '+(i.get('address_text') or '')+' '+region+' '+cid).lower(), quote=True),
            cls=status_class(i.get('status')), slabel=html.escape(status_label(i.get('status'))),
            title=html.escape(i.get('title','')), edit=edit_form, region=html.escape(region or '-'),
            addr=html.escape(i.get('address_text') or ''), cid=html.escape(cid or '-'),
            tpcls='hls' if transport=='HLS' else 'etc', tp=transport, view=view_btn, dele=del_form)
    rows=''.join(row(i) for i in cctv) or '<tr><td colspan="7"><div class="empty-state">등록된 실제 CCTV가 없습니다. 아래 양식으로 실제 주소/좌표를 저장하세요.</div></td></tr>'
    cctv_inputs='{}{}{}{}{}'.format(
        operator_field_html('operator_label','CCTV 이름',True),
        operator_field_html('address_text','주소',True),
        operator_field_html('location_note','설치 위치 설명',True),
        operator_field_html('camera_index','선택한 카메라 번호',False,'0'),
        operator_field_html('camera_label','선택한 카메라 이름',False,'노트북 내장 카메라 또는 USB 웹캠'),
    )
    guide='<div class="form-guide"><b>등록은 하나로 통합했습니다.</b><br>주소 확인으로 Kakao 좌표를 자동 저장합니다. 위도·경도는 운영자가 직접 입력하지 않습니다.<br><b>카메라 연결 번호</b>는 저장할 때 1, 2, 3처럼 자동 발급됩니다. 관제사가 직접 만들거나 찾지 않습니다.<br><b>상태</b>는 직접 고르지 않습니다. 등록 직후에는 연결 대기, 센더 영상이 확인되면 정상, 끊기면 연결 끊김으로 자동 전환하는 구조입니다.<br><b>카메라 선택</b>은 센더 실행 전 카메라 찾기로 확인한 번호/이름을 적습니다. 노트북 내장 카메라와 USB 웹캠이 같이 있으면 원하는 화면이 보이는 번호를 선택합니다.</div>'
    form='<form method="post" action="/api/operator/geocode-to-cctv" class="card section-gap"><h2>새 CCTV 등록</h2>{}<div class="form-grid">{}</div><p><button class="btn dark">실제 CCTV 저장</button></p></form>'.format(guide, cctv_inputs)
    realtime=supabase_browser_realtime_html()
    css='''<style>
    .info-panels{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px;margin:14px 0}
    .panel-head{display:flex;justify-content:space-between;gap:14px;align-items:flex-start}
    .panel-head h2{margin-bottom:4px}.panel-head p{margin:0;color:#586479;font-size:12.5px;line-height:1.45}
    .ready-pill{border-radius:999px;padding:5px 9px;font-size:11px;font-weight:900;text-transform:uppercase;white-space:nowrap}
    .ready-pill.ok{background:#e2f5eb;color:#116b41}.ready-pill.warn{background:#fdf3e0;color:#9a6408}
    .metric-strip{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
    .metric-strip span{background:#f4f7fb;border:1px solid #dbe3ef;border-radius:8px;padding:7px 10px;font-size:12px;color:#586479}
    .metric-strip b{font-size:15px;color:#0f172a}
    .mini-list{list-style:none;margin:10px 0 0;padding:0;display:flex;flex-direction:column;gap:6px}
    .mini-list li{display:flex;gap:8px;justify-content:space-between;align-items:center;border:1px solid #eef1f6;border-radius:9px;padding:8px 10px;font-size:12.5px}
    .mini-list li b{font-size:12.5px}.mini-list li span{flex:1;color:#586479}.mini-list li small{color:#8a95a8;font-weight:800}
    .mini-list.ordered{list-style:decimal;margin-left:20px}.mini-list.ordered li{display:list-item;padding:8px 10px}
    .source-line{display:flex;gap:10px;flex-wrap:wrap;margin-top:10px;font-size:12px;font-weight:800}
    .command-line{margin:10px 0 0;background:#0f172a;color:#e5eefb;border-radius:9px;padding:9px 11px;font-size:12px;white-space:pre-wrap}
    .mechanism-note{font-size:12.5px;color:#586479;line-height:1.5;margin:8px 0 0}
    .cctv-tp{font-size:11px;font-weight:800;border-radius:6px;padding:2px 8px}
    .cctv-tp.hls{background:#e6efff;color:#1d4ed8}.cctv-tp.etc{background:#edf0f4;color:#5a6577}
    .cctv-del{border:1px solid #f1c7ca;background:#fff;color:#c22a30;font-size:11px;font-weight:700;border-radius:7px;padding:4px 9px;cursor:pointer;margin-left:6px}
    .cctv-del:hover{background:#fde8e9}
    .cctv-view{font-size:12px;font-weight:700;color:#2563eb;text-decoration:none}
    td.mono{font-variant-numeric:tabular-nums;color:#586479}
    .cctv-edit summary{font-size:11.5px;color:#2563eb;font-weight:700;cursor:pointer;margin-top:4px;list-style:none}
    .cctv-edit summary::-webkit-details-marker{display:none}
    .cctv-edit-form{display:flex;flex-direction:column;gap:6px;margin-top:8px;padding:10px;background:#f4f7fb;border-radius:10px}
    .cctv-edit-form label{font-size:11.5px;font-weight:700;color:#586479;display:flex;flex-direction:column;gap:3px}
    .cctv-edit-form input{border:1px solid #cbd5e1;border-radius:8px;padding:7px 9px;font:inherit;font-size:12.5px}
    .cctv-edit-form button{border:0;border-radius:8px;background:#2563eb;color:#fff;font-weight:800;padding:8px;cursor:pointer;font-size:12px}
    </style>'''
    search_js='''<script>document.getElementById('cctvSearch').addEventListener('input',function(){
      var q=this.value.trim().toLowerCase();
      document.querySelectorAll('.cctv-row').forEach(function(r){r.style.display=(!q||r.getAttribute('data-search').indexOf(q)>=0)?'':'none';});
    });</script>'''
    info_panels='<div class="info-panels">{}{}</div>'.format(sejong_cctv_status_html(), detection_mechanism_html())
    body='<h1 class="page-title">CCTV 관리</h1><p style="color:#586479;font-size:13px;margin-top:-6px">CCTV 등록/조회 전용 화면입니다.</p>{banner}{css}{realtime}<div class="toolbar"><input class="search" id="cctvSearch" placeholder="이름, 구역, 주소, 연결 번호 검색"><a class="btn" href="#new-cctv">새 CCTV 등록</a></div>{info_panels}<section class="card"><table class="table"><thead><tr><th>상태</th><th>CCTV 이름</th><th>구역</th><th>주소</th><th>연결 번호</th><th>전송</th><th>관리</th></tr></thead><tbody>{rows}</tbody></table></section><section class="summary"><div class="summary-card ok">정상<br><b>{ok}대</b></div><div class="summary-card danger">긴급<br><b>{danger}대</b></div><div class="summary-card warn">주의/연결 대기<br><b>{warn}대</b></div><div class="summary-card off">연결 끊김<br><b>{off}대</b></div></section><div id="new-cctv">{form}</div>{search_js}'.format(banner=saved_banner(query), css=css, rows=rows, form=form, realtime=realtime, info_panels=info_panels, search_js=search_js, **counts)
    return operator_shell(user, 'CCTV 관리', body, 'cctv')

def operator_event_history_page(user, query=None):
    """이벤트 이력 — 기간·유형·상태·카메라 필터 + 조치 타임라인."""
    query=query or {}
    f_from=str(query.get('date_from') or '').strip()
    f_to=str(query.get('date_to') or '').strip()
    f_type=str(query.get('event_type') or '').strip()
    f_status=str(query.get('event_status') or '').strip()
    f_cam=str(query.get('camera_id') or '').strip()
    cams={flat_camera_id(c):c.get('title','') for c in operator_list('cctv') if flat_camera_id(c)}
    logs_by_event={}
    for l in operator_list('action-log'):
        eid=str(l.get('event_id') or '')
        if eid:
            logs_by_event.setdefault(eid, []).append(l)
    def status_of(e):
        return str(e.get('event_status') or e.get('status') or 'open')
    events=[]
    for e in operator_list('event'):
        day=str(e.get('created_at_kst') or '')[:10]
        if f_from and day<f_from: continue
        if f_to and day>f_to: continue
        if f_type and str(e.get('event_type') or 'other')!=f_type: continue
        if f_status and status_of(e)!=f_status: continue
        if f_cam and str(e.get('camera_id') or '')!=f_cam: continue
        events.append(e)
    events.sort(key=lambda e: e.get('created_at_kst',''), reverse=True)
    total=len(events); events=events[:200]
    counts={'open':0,'assigned':0,'resolved':0,'dismissed':0}
    for e in events:
        st=status_of(e)
        if st in counts: counts[st]+=1
    chip={'open':'<span class="hist-chip open">미확인</span>','assigned':'<span class="hist-chip assigned">배정</span>','resolved':'<span class="hist-chip resolved">완료</span>','dismissed':'<span class="hist-chip dismissed">오탐</span>'}
    rows=[]
    for e in events:
        eid=str(e.get('id') or '')
        etype=str(e.get('event_type') or 'other')
        st=status_of(e)
        logs=sorted(logs_by_event.get(eid, []), key=lambda l: l.get('created_at_kst',''))
        detail=''.join('<li><b>{}</b>{}<time>{}</time></li>'.format(html.escape(l.get('title','')), (' — '+html.escape(str(l.get('operator_note') or ''))) if l.get('operator_note') else '', html.escape(l.get('created_at_kst',''))) for l in logs) or '<li class="none">조치 기록 없음</li>'
        conf=e.get('confidence')
        src='수동' if str(e.get('source') or '')=='manual_operator' or (e.get('operator_id') and not e.get('frame_id')) else 'AI'
        rows.append('<details class="hist-row"><summary><span class="c-time">{}</span><span class="c-type">{}</span><span class="c-cam">{}</span><span class="c-src">{}</span><span class="c-st">{}</span><span class="c-n">조치 {}건</span></summary><ul class="hist-log">{}</ul></details>'.format(
            html.escape(str(e.get('created_at_kst',''))[:16]), html.escape(EVENT_TYPE_LABELS.get(etype,etype)),
            html.escape(cams.get(str(e.get('camera_id') or ''), str(e.get('camera_id') or '-'))),
            src+((' · '+format(float(conf),'.2f')) if conf else ''), chip.get(st, html.escape(st)), len(logs), detail))
    type_opts='<option value="">유형 전체</option>'+''.join('<option value="{}"{}>{}</option>'.format(k,' selected' if k==f_type else '',v) for k,v in EVENT_TYPE_LABELS.items())
    status_opts='<option value="">상태 전체</option>'+''.join('<option value="{}"{}>{}</option>'.format(k,' selected' if k==f_status else '',v) for k,v in [('open','미확인'),('assigned','배정'),('resolved','완료'),('dismissed','오탐')])
    cam_opts='<option value="">카메라 전체</option>'+''.join('<option value="{}"{}>{}</option>'.format(html.escape(cid,quote=True),' selected' if cid==f_cam else '',html.escape(t)) for cid,t in sorted(cams.items(), key=lambda x:x[1]))
    css='''<style>
    .hist-filter{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:14px}
    .hist-filter input,.hist-filter select{border:1px solid #cbd5e1;border-radius:9px;padding:8px 10px;font:inherit;font-size:13px}
    .hist-filter button{border:0;border-radius:9px;background:#2563eb;color:#fff;font-weight:800;padding:9px 16px;cursor:pointer}
    .hist-sum{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px;font-size:13px;font-weight:700;color:#586479}
    .hist-sum b{color:#0f172a}
    .hist-chip{font-size:11px;font-weight:800;border-radius:6px;padding:2px 8px}
    .hist-chip.open{background:#fde8e9;color:#c22a30}.hist-chip.assigned{background:#fdf3e0;color:#9a6408}
    .hist-chip.resolved{background:#e2f5eb;color:#116b41}.hist-chip.dismissed{background:#edf0f4;color:#5a6577}
    .hist-row{background:#fff;border:1px solid #e2e8f2;border-radius:10px;margin-bottom:6px}
    .hist-row summary{display:flex;gap:12px;align-items:center;padding:10px 14px;cursor:pointer;font-size:13px;list-style:none}
    .hist-row summary::-webkit-details-marker{display:none}
    .hist-row .c-time{font-variant-numeric:tabular-nums;color:#586479;width:120px;flex:none}
    .hist-row .c-type{font-weight:800;width:90px;flex:none}
    .hist-row .c-cam{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .hist-row .c-src{color:#8a95a8;font-size:12px;width:80px;flex:none}
    .hist-row .c-n{color:#8a95a8;font-size:12px;width:70px;flex:none;text-align:right}
    .hist-log{margin:0;padding:4px 16px 12px 36px;border-top:1px solid #eef1f6;font-size:12.5px;color:#475569}
    .hist-log li{padding:4px 0}.hist-log time{color:#94a3b8;margin-left:8px;font-size:11.5px}
    .hist-log li.none{color:#94a3b8}
    </style>'''
    form=('<form method="get" class="hist-filter">'
      +'<input type="date" name="date_from" value="{}"> ~ <input type="date" name="date_to" value="{}">'.format(html.escape(f_from,quote=True), html.escape(f_to,quote=True))
      +'<select name="event_type">{}</select><select name="event_status">{}</select><select name="camera_id">{}</select>'.format(type_opts,status_opts,cam_opts)
      +'<button>조회</button></form>')
    summary='<div class="hist-sum"><span>조회 <b>{}</b>건{}</span><span>미확인 <b>{}</b></span><span>배정 <b>{}</b></span><span>완료 <b>{}</b></span><span>오탐 <b>{}</b></span></div>'.format(
        total, ' (최근 200건 표시)' if total>200 else '', counts['open'], counts['assigned'], counts['resolved'], counts['dismissed'])
    body='<h1 class="page-title">이벤트 이력</h1>{}{}{}{}'.format(css, form, summary,
        ''.join(rows) or '<div class="empty-state">조건에 맞는 이벤트가 없습니다.</div>')
    return operator_shell(user, '이벤트 이력', body, 'events')


def saved_banner(query):
    """폼 저장/삭제 후 복귀 시 결과 배너 (redirect_to 흐름과 한 쌍)."""
    query=query or {}
    css='<style>.save-banner{margin:0 0 14px;padding:11px 15px;border-radius:11px;font-size:13.5px;font-weight:800}.save-banner.ok{background:#e2f5eb;color:#116b41;border:1px solid #bfe8d2}.save-banner.err{background:#fde8e9;color:#c22a30;border:1px solid #f6c6c9}</style>'
    if query.get('saved') or query.get('registered'):
        return css+'<div class="save-banner ok">✓ 저장되었습니다.</div>'
    if query.get('deleted'):
        return css+'<div class="save-banner ok">✓ 삭제되었습니다.</div>'
    if query.get('error'):
        return css+'<div class="save-banner err">✕ {}</div>'.format(html.escape(str(query['error'])[:180]))
    return ''


JURISDICTION_TYPE_BADGES={'police':('\U0001F693','경찰','#1d4ed8'),'fire':('\U0001F692','소방','#dc2626'),'road':('\U0001F6E3','도로관리','#0f766e'),'local_gov':('\U0001F3DB','지자체','#7c3aed'),'other':('\U0001F3E2','기타','#64748b')}


def operator_jurisdictions_page(user, query=None):
    """관할 기관 — 유형 배지·연락처·담당 카메라 수를 보여주는 전용 화면."""
    items=operator_list('jurisdiction')
    cams=[c for c in operator_list('cctv') if c.get('lat') is not None and c.get('lng') is not None]
    # 담당 카메라 수: 최근접 관할 근사 (Supabase 연결과 같은 기준)
    counts={}
    located=[(j, float(j['lat']), float(j['lng'])) for j in items if j.get('lat') is not None and j.get('lng') is not None]
    for c in cams:
        if not located: break
        nearest=min(located, key=lambda t:(t[1]-float(c['lat']))**2+(t[2]-float(c['lng']))**2)
        counts[nearest[0]['id']]=counts.get(nearest[0]['id'],0)+1
    def card(j):
        jtype=str(j.get('jurisdiction_type') or 'other')
        ico,tlabel,color=JURISDICTION_TYPE_BADGES.get(jtype, JURISDICTION_TYPE_BADGES['other'])
        phone=str(j.get('phone_ref') or '-'); clabel=str(j.get('contact_label') or '연락처')
        n=counts.get(j.get('id'),0)
        del_form=('<form method="post" action="/api/operator/jurisdictions/delete" onsubmit="return confirm(\'{}을(를) 삭제할까요? 연락처도 함께 삭제됩니다.\')">'
            '<input type="hidden" name="id" value="{}"><input type="hidden" name="redirect_to" value="/operator/jurisdictions">'
            '<button class="jur-del" type="submit">삭제</button></form>').format(html.escape(j.get('title',''),quote=True), html.escape(str(j.get('id','')),quote=True))
        return ('<div class="jur-card"><div class="jur-head"><span class="jur-badge" style="background:{c}1a;color:{c}">{i} {t}</span><b>{name}</b>{d}</div>'
            '<div class="jur-meta">{addr}</div>'
            '<div class="jur-contact">\U0001F4DE <b>{phone}</b> <span>({cl})</span><span class="jur-n">담당 카메라 {n}대</span></div></div>').format(
            c=color, i=ico, t=tlabel, name=html.escape(j.get('title','')), d=del_form,
            addr=html.escape(j.get('address_text') or '주소 미입력'),
            phone=html.escape(phone), cl=html.escape(clabel), n=n)
    cards=''.join(card(j) for j in items) or '<div class="empty-state">등록된 관할 기관이 없습니다. 아래 양식으로 실제 기관을 등록하세요.</div>'
    css='''<style>
    .jur-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:12px;margin-bottom:22px}
    .jur-card{background:#fff;border:1px solid #dbe3ef;border-radius:14px;padding:15px 17px;display:flex;flex-direction:column;gap:8px}
    .jur-head{display:flex;align-items:center;gap:9px}.jur-head b{font-size:15px;flex:1}
    .jur-badge{font-size:11px;font-weight:800;border-radius:7px;padding:3px 8px;white-space:nowrap}
    .jur-meta{font-size:12.5px;color:#586479}
    .jur-contact{display:flex;align-items:center;gap:6px;font-size:13px;color:#334155}
    .jur-contact span{color:#8a95a8;font-size:12px}
    .jur-n{margin-left:auto;font-weight:800;color:#2563eb!important;font-size:12px!important}
    .jur-del{border:1px solid #f1c7ca;background:#fff;color:#c22a30;font-size:11px;font-weight:700;border-radius:7px;padding:4px 9px;cursor:pointer}
    .jur-del:hover{background:#fde8e9}
    </style>'''
    inputs=''.join(operator_field_html(name,label,name in OPERATOR_FEATURES['jurisdictions']['required']) for name,label in OPERATOR_FEATURES['jurisdictions']['fields'])
    form=('<form method="post" action="/api/operator/jurisdictions" class="card section-gap"><h2>새 관할 기관 등록</h2>'
        '<div class="form-guide">실제 기관 정보만 등록합니다. 담당 카메라는 위치 기준 최근접으로 자동 배정되고, 이벤트 조치 패널의 "추천 관할"에 사용됩니다.</div>'
        '<input type="hidden" name="redirect_to" value="/operator/jurisdictions"><div class="form-grid">{}</div><p><button class="btn">저장</button></p></form>').format(inputs)
    body='<h1 class="page-title">관할 기관</h1>{}{}<div class="jur-grid">{}</div>{}'.format(saved_banner(query), css, cards, form)
    return operator_shell(user, '관할 기관', body, 'jurisdictions')


def operator_action_logs_page(user, query=None):
    """조치 기록 — 자동 저장되는 감사 타임라인 (읽기 전용)."""
    logs=sorted(operator_list('action-log'), key=lambda l:l.get('created_at_kst',''), reverse=True)[:150]
    events={str(e.get('id')):e for e in operator_list('event')}
    action_ico={'self_handle':'\U0001F6E0','report':'\U0001F6A8','dismiss':'❌','resolve':'✅','memo':'\U0001F4DD'}
    def row(l):
        act=str(l.get('event_action') or '')
        ev=events.get(str(l.get('event_id') or ''))
        ev_txt=('{} · {}'.format(EVENT_TYPE_LABELS.get(str(ev.get('event_type') or 'other'),'기타'), ev.get('title','')) if ev else (str(l.get('event_id') or '수기 기록')[:8]))
        return ('<li><span class="al-ico">{}</span><div class="al-body"><b>{}</b><span class="al-ev">{}</span>{}<div class="al-sub">{} · {}</div></div></li>').format(
            action_ico.get(act,'\U0001F4CB'), html.escape(l.get('title','')), html.escape(ev_txt),
            ('<div class="al-note">"{}"</div>'.format(html.escape(str(l.get('operator_note'))))) if l.get('operator_note') else '',
            html.escape(str(l.get('operator_id') or '관제')), html.escape(l.get('created_at_kst','')))
    css='''<style>
    .al-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px}
    .al-list li{display:flex;gap:12px;background:#fff;border:1px solid #dbe3ef;border-radius:12px;padding:13px 16px}
    .al-ico{font-size:18px;flex:none;width:26px;text-align:center}
    .al-body{flex:1;min-width:0}.al-body b{font-size:13.5px}
    .al-ev{display:block;font-size:12px;color:#586479;margin-top:2px}
    .al-note{margin-top:5px;font-size:12.5px;color:#334155;background:#f4f7fb;border-radius:8px;padding:6px 10px}
    .al-sub{margin-top:5px;font-size:11.5px;color:#8a95a8;font-variant-numeric:tabular-nums}
    </style>'''
    body=('<h1 class="page-title">조치 기록</h1>'
        '<div class="form-guide">조치 기록은 이벤트 조치 시 <b>자동으로 저장되는 감사 자료</b>입니다. 수정·삭제할 수 없으며, 정정이 필요하면 해당 이벤트에서 메모를 추가하세요.</div>'
        +css+'<ul class="al-list">{}</ul>'.format(''.join(row(l) for l in logs) or '<div class="empty-state">조치 기록이 아직 없습니다. 이벤트를 조치하면 여기에 자동으로 쌓입니다.</div>'))
    return operator_shell(user, '조치 기록', body, 'action-logs')


def operator_manage_page(user):
    """관리 허브 — 등록·설정 폼들을 한 메뉴로 묶은 진입 화면 (별도 창으로도 사용)."""
    summary=operator_summary()['summary']
    cards=[
        ('/operator/cctv-management','📹 CCTV 관리','카메라 등록·수정·상태 확인','등록 {}대'.format(summary['registered_cctv_count'])),
        ('/operator/product/jurisdictions','🏛 관할 기관','관할서·연락처 등록 (신고 대상)','등록 {}곳'.format(summary['jurisdiction_count'])),
        ('/operator/product/action-logs','📋 조치 기록','감사용 조치 이력 (수정 불가)','{}건'.format(summary['action_count'])),
        ('/operator/product/reports','📊 보고서','기간별 요약·통계','준비'),
        ('/operator/product/settings','⚙️ 설정','계정·지도 키·DB 연결 상태',''),
        ('/server-comm','🖥 서버 통신','노트북·GPU 노드 연결 상태',''),
    ]
    card_html=''.join('<a class="mng-card" href="{}"><b>{}</b><span>{}</span><small>{}</small></a>'.format(href, html.escape(t), html.escape(d), html.escape(n)) for href,t,d,n in cards)
    css='''<style>
    .mng-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:14px;margin-top:6px}
    .mng-card{display:flex;flex-direction:column;gap:6px;background:#fff;border:1px solid #dbe3ef;border-radius:14px;padding:18px;text-decoration:none;color:#0f172a;box-shadow:0 4px 14px rgba(15,23,42,.05)}
    .mng-card:hover{border-color:#2563eb;box-shadow:0 8px 22px rgba(37,99,235,.14)}
    .mng-card b{font-size:16px}.mng-card span{font-size:12.5px;color:#586479;line-height:1.5}
    .mng-card small{font-size:12px;font-weight:800;color:#2563eb}
    </style>'''
    body='<h1 class="page-title">관리</h1><p style="color:#586479;font-size:13px;margin-top:-6px">등록·설정 업무를 모아둔 메뉴입니다. 실시간 관제·이벤트 이력은 별도 화면을 사용하세요.</p>{}<div class="mng-grid">{}</div>'.format(css, card_html)
    return operator_shell(user, '관리', body, 'settings')


def operator_product_section_page(user, section, selected_camera_id='', view='', query=None):
    if section=='dashboard': return operator_dashboard_page(user, selected_camera_id, view)
    if section=='map': return operator_map_page(user)
    if section=='cctv': return operator_cctv_management_page(user, query)
    if section=='events': return operator_event_history_page(user, query)
    if section=='action-logs': return operator_action_logs_page(user, query)
    if section=='jurisdictions': return operator_jurisdictions_page(user, query)
    if section=='reports': return operator_reports_page(user)
    if section=='settings': return operator_settings_page(user)
    return operator_shell(user, '관제 메뉴', '<section class="card"><div class="empty-state">선택한 메뉴를 찾을 수 없습니다.</div></section>', 'dashboard')

def operator_model_adaptation_page(user):
    body='''<h1 class="page-title">Model Adaptation</h1>
<section class="card"><div class="adapt-head"><div><b id="adaptStatus">checking</b><span id="adaptSub">waiting for worker status</span></div><div style="display:flex;gap:8px;flex-wrap:wrap"><a class="logout" href="/operator/phone-camera">Phone camera</a><a class="logout" href="/operator/mobile">Mobile CCTV</a></div></div></section>
<section class="adapt-grid">
  <article class="card"><h2>Loaded Model</h2><dl class="adapt-dl"><dt>Status</dt><dd id="modelStatus">-</dd><dt>Class</dt><dd id="modelNames">-</dd><dt>Device</dt><dd id="device">-</dd><dt>Profile</dt><dd id="profile">-</dd><dt>Path</dt><dd id="modelPath">-</dd></dl></article>
  <article class="card"><h2>Current Counts</h2><dl class="adapt-dl"><dt>Cameras</dt><dd id="cameraCount">-</dd><dt>Direct model detections</dt><dd id="directCount">-</dd><dt>Stationary candidates</dt><dd id="candidateCount">-</dd><dt>Event eligible</dt><dd id="eligibleCount">-</dd></dl></article>
</section>
<section class="card"><h2>Camera Adaptation Check</h2><div id="cameraRows" class="adapt-table">loading</div></section>
<section class="card"><h2>Meaning</h2><p class="adapt-note"><b>road_debris</b> means the trained model directly produced a detection. <b>trash_candidate</b> means the app treated a stationary unknown road object as trash/road debris after ignoring vehicles and road text.</p></section>
<style>
.adapt-head{display:flex;justify-content:space-between;gap:12px;align-items:center}.adapt-head b{display:block;font-size:26px}.adapt-head span{display:block;color:#64748b;font-weight:700;margin-top:4px}
.adapt-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px;margin:16px 0}.adapt-dl{display:grid;grid-template-columns:130px 1fr;gap:10px;font-size:14px}.adapt-dl dt{color:#64748b;font-weight:900}.adapt-dl dd{margin:0;font-weight:800;word-break:break-word}
.adapt-table{display:grid;gap:10px}.adapt-row{display:grid;grid-template-columns:minmax(160px,1.2fr) repeat(5,minmax(72px,.55fr));gap:8px;align-items:center;border:1px solid #dbe3ef;border-radius:12px;padding:12px;background:#fff}.adapt-row b{word-break:break-word}.adapt-row span{font-size:12px;color:#64748b;font-weight:800}.adapt-ok{color:#15803d}.adapt-warn{color:#b45309}.adapt-bad{color:#b91c1c}.adapt-note{color:#334155;line-height:1.6}
@media(max-width:760px){.adapt-row{grid-template-columns:1fr 1fr}.adapt-head{align-items:flex-start;flex-direction:column}.adapt-dl{grid-template-columns:1fr}}
</style>
<script>
function esc(v){return String(v==null?'-':v).replace(/[&<>"']/g,s=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[s]));}
function namesText(names){if(!names)return '-'; if(Array.isArray(names))return names.join(', '); return Object.keys(names).map(k=>k+': '+names[k]).join(', ');}
const adaptStatus=document.getElementById('adaptStatus');
const adaptSub=document.getElementById('adaptSub');
const modelStatus=document.getElementById('modelStatus');
const modelNames=document.getElementById('modelNames');
const device=document.getElementById('device');
const profile=document.getElementById('profile');
const modelPath=document.getElementById('modelPath');
const cameraCount=document.getElementById('cameraCount');
const directCount=document.getElementById('directCount');
const candidateCount=document.getElementById('candidateCount');
const eligibleCount=document.getElementById('eligibleCount');
const cameraRows=document.getElementById('cameraRows');
async function refreshAdapt(){
  try{
    const r=await fetch('/api/model-adaptation/status',{cache:'no-store'});
    const d=await r.json();
    const ok=d.adaptation_status==='applied';
    adaptStatus.textContent=ok?'Applied to CCTV':'Not applied';
    adaptStatus.className=ok?'adapt-ok':'adapt-bad';
    adaptSub.textContent=(d.active_camera_count||0)+' active camera(s), updated '+(d.updated_at_kst||'-');
    modelStatus.textContent=d.model_status||'-';
    modelNames.textContent=namesText(d.model_names);
    device.textContent=d.inference_device||'-';
    profile.textContent=d.detection_profile||'-';
    modelPath.textContent=d.model_path||'-';
    cameraCount.textContent=(d.active_camera_count||0)+' / '+(d.camera_count||0);
    directCount.textContent=d.direct_model_detection_count||0;
    candidateCount.textContent=d.stationary_candidate_count||0;
    eligibleCount.textContent=d.event_eligible_count||0;
    const cams=d.cameras||{};
    const rows=Object.keys(cams).sort().map(cid=>{
      const c=cams[cid]||{};
      const live=c.fresh_overlay?'live':'stale';
      return '<div class="adapt-row"><b>'+esc(cid)+'</b><span class="'+(c.fresh_overlay?'adapt-ok':'adapt-warn')+'">'+live+'</span><span>fps '+esc(c.analyzed_fps)+'</span><span>model '+esc(c.direct_model_detection_count)+'</span><span>candidate '+esc(c.stationary_candidate_count)+'</span><span>eligible '+esc(c.event_eligible_count)+'</span></div>';
    }).join('');
    cameraRows.innerHTML=rows||'<div class="empty-state">No active CCTV adaptation yet.</div>';
  }catch(e){
    adaptStatus.textContent='offline'; adaptStatus.className='adapt-bad'; adaptSub.textContent=String(e);
  }
}
refreshAdapt(); setInterval(refreshAdapt,3000);
</script>'''
    return operator_shell(user, 'Model Adaptation', body, 'dashboard')

def operator_mobile_page(user, camera_id='sejong-CC1618002'):
    camera_id=str(camera_id or 'sejong-CC1618002').strip()[:120]
    encoded_camera_id=urllib.parse.quote(camera_id, safe='')
    stream='/stream/dashboard-overlay.mjpg?camera_id={}&fps=2&pbuf=3'.format(encoded_camera_id)
    page='''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ABC Mobile CCTV</title><style>
body{margin:0;background:#070b12;color:#edf4ff;font-family:system-ui,-apple-system,Segoe UI,sans-serif}
header{position:sticky;top:0;z-index:2;background:#101827;border-bottom:1px solid #25344d;padding:12px 14px}
h1{font-size:18px;margin:0 0 4px}.sub{font-size:12px;color:#9fb0c6}.wrap{padding:10px;display:grid;gap:10px}
.video{background:#000;border:1px solid #25344d;border-radius:10px;overflow:hidden;min-height:210px;display:flex;align-items:center;justify-content:center}
.video img{display:block;width:100%;height:auto;max-height:72vh;object-fit:contain}
.panel{background:#101827;border:1px solid #25344d;border-radius:10px;padding:12px}
.row{display:flex;justify-content:space-between;gap:10px;border-bottom:1px solid #1e2a3d;padding:7px 0;font-size:13px}
.row:last-child{border-bottom:0}.ok{color:#4ade80}.warn{color:#fbbf24}.bad{color:#fb7185}
.det{font-size:13px;line-height:1.45;padding:8px 0;border-bottom:1px solid #1e2a3d}.det:last-child{border-bottom:0}
a{color:#93c5fd}</style></head><body><header><h1>ABC Mobile CCTV</h1><div class="sub">__USER__ / __CAMERA__</div></header><main class="wrap"><section class="video"><img src="__STREAM__" alt="live cctv overlay"></section><section class="panel"><div class="row"><span>Analysis</span><b id="fresh" class="warn">checking</b></div><div class="row"><span>Camera count</span><b id="cams">-</b></div><div class="row"><span>Latest frame</span><b id="frame">-</b></div><div class="row"><span>Updated</span><b id="updated">-</b></div></section><section class="panel"><div class="row"><span>Model adaptation</span><b id="adapt" class="warn">checking</b></div><div class="row"><span>Model class</span><b id="adaptClass">-</b></div><div class="row"><span>Direct / candidate</span><b id="adaptCounts">-</b></div><div class="sub"><a href="/operator/model-adaptation">open model check</a></div></section><section class="panel"><b>Detections</b><div id="detections" class="sub" style="margin-top:8px">loading</div></section><section class="panel sub">Heavy dashboard: <a href="/operator/dashboard">open full dashboard</a></section></main><script>
const cameraId = __CAMERA_JSON__;
const camsEl=document.getElementById('cams');
const fresh=document.getElementById('fresh');
const frame=document.getElementById('frame');
const updated=document.getElementById('updated');
const detections=document.getElementById('detections');
const adapt=document.getElementById('adapt');
const adaptClass=document.getElementById('adaptClass');
const adaptCounts=document.getElementById('adaptCounts');
async function tick(){
  try{
    const r=await fetch('/api/product/overlay-boxes',{cache:'no-store'});
    const d=await r.json();
    const cams=d.cameras||{};
    const keys=Object.keys(cams);
    const cam=cams[cameraId]||cams[keys[0]]||{};
    const age=Number(cam.age_ms||999999);
    camsEl.textContent=keys.length;
    frame.textContent=cam.frame_id||'-';
    updated.textContent=d.updated_at_kst||'-';
    fresh.textContent=age<5000?'live':'slow';
    fresh.className=age<5000?'ok':'warn';
    const dets=cam.detections||[];
    detections.innerHTML=dets.length?dets.map(x=>'<div class="det"><b>'+esc(x.display_label||x.label||'unknown')+'</b><br>type '+esc(x.project_event_type||'-')+' / conf '+esc(x.confidence||'-')+' / eligible '+esc(x.event_eligible)+'</div>').join(''):'no detections';
  }catch(e){fresh.textContent='offline';fresh.className='bad';detections.textContent=String(e);}
}
function esc(v){return String(v).replace(/[&<>"']/g,s=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[s]));}
async function tickAdapt(){
  try{
    const r=await fetch('/api/model-adaptation/status',{cache:'no-store'});
    const d=await r.json();
    const ok=d.adaptation_status==='applied';
    adapt.textContent=ok?'applied':'not applied';
    adapt.className=ok?'ok':'bad';
    adaptClass.textContent=Object.keys(d.model_names||{}).map(k=>d.model_names[k]).join(', ')||'-';
    adaptCounts.textContent=(d.direct_model_detection_count||0)+' / '+(d.stationary_candidate_count||0);
  }catch(e){adapt.textContent='offline'; adapt.className='bad';}
}
tick(); setInterval(tick,2000);
tickAdapt(); setInterval(tickAdapt,3000);
</script></body></html>'''
    return (page
        .replace('__USER__', html.escape(str(user.get('display_name','Operator'))))
        .replace('__CAMERA__', html.escape(camera_id))
        .replace('__STREAM__', html.escape(stream, quote=True))
        .replace('__CAMERA_JSON__', json.dumps(camera_id)))

def operator_phone_camera_page(user, camera_id='phone-trash-camera'):
    camera_id=str(camera_id or 'phone-trash-camera').strip()[:120]
    encoded_camera_id=urllib.parse.quote(camera_id, safe='')
    stream='/stream/dashboard-overlay.mjpg?camera_id={}&fps=1&pbuf=1'.format(encoded_camera_id)
    page='''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ABC Phone Trash Camera</title><style>
body{margin:0;background:#07111f;color:#edf4ff;font-family:system-ui,-apple-system,Segoe UI,sans-serif}
header{position:sticky;top:0;z-index:4;background:#0d1727;border-bottom:1px solid #26344d;padding:12px 14px}
h1{font-size:18px;margin:0 0 4px}.sub{font-size:12px;color:#9fb0c6}.wrap{display:grid;gap:10px;padding:10px}
.hero{border:1px solid #26344d;border-radius:12px;overflow:hidden;background:#000;position:relative;min-height:230px}
.video-shell{position:relative;background:#000}.video-shell video{display:block;width:100%;height:auto;max-height:48vh;object-fit:contain;background:#000}.box-layer{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}.overlay{display:none;width:100%;height:auto;max-height:48vh;object-fit:contain;background:#000;border-top:1px solid #26344d}
.badge{position:absolute;left:10px;top:10px;border-radius:999px;padding:8px 11px;font-weight:900;background:#334155;color:#e2e8f0}
.badge.ok{background:#14532d;color:#bbf7d0}.badge.bad{background:#7f1d1d;color:#fecaca}.badge.warn{background:#713f12;color:#fde68a}
.panel{background:#0d1727;border:1px solid #26344d;border-radius:12px;padding:12px}.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.row{display:flex;justify-content:space-between;gap:10px;border-bottom:1px solid #1e2a3d;padding:8px 0;font-size:13px}.row:last-child{border-bottom:0}
button{border:0;border-radius:12px;padding:13px 14px;font-weight:900;background:#2563eb;color:white}button.stop{background:#475569}button:disabled{background:#334155;color:#94a3b8}
.ok{color:#4ade80}.warn{color:#fbbf24}.bad{color:#fb7185}.det{font-size:13px;line-height:1.45;padding:8px 0;border-bottom:1px solid #1e2a3d}.det:last-child{border-bottom:0}a{color:#93c5fd}
</style></head><body><header><h1>Phone Trash Detection</h1><div class="sub">__USER__ / __CAMERA__</div></header><main class="wrap">
<section class="hero"><span id="trashBadge" class="badge warn">Ready</span><div class="video-shell"><video id="phoneVideo" autoplay muted playsinline></video><canvas id="boxLayer" class="box-layer"></canvas></div><img id="overlayImg" class="overlay" data-src="__STREAM__" alt="detected overlay"></section>
<section class="grid"><button id="startBtn" type="button">Start</button><button id="stopBtn" class="stop" type="button" disabled>Stop</button><button id="overlayBtn" class="stop" type="button">Overlay off</button></section>
<section class="panel"><div class="row"><span>Camera permission</span><b id="cameraState" class="warn">waiting</b></div><div class="row"><span>Sending frames</span><b id="sendState" class="warn">idle</b></div><div class="row"><span>Data mode</span><b class="ok">Demo 720px / 1s</b></div><div class="row"><span>Pico alert</span><b id="picoState" class="warn">checking</b></div><div class="row"><span>Trash result</span><b id="trashState" class="warn">not checked</b></div><div class="row"><span>Last frame</span><b id="frameId">-</b></div></section>
<section class="panel"><b>Detections</b><div id="detections" class="sub" style="margin-top:8px">no result yet</div></section>
<section class="panel sub"><a href="/operator/model-adaptation">Model adaptation</a> · <a href="/operator/dashboard">Full dashboard</a></section>
<canvas id="captureCanvas" style="display:none"></canvas>
</main><script>
const cameraId=__CAMERA_JSON__;
const video=document.getElementById('phoneVideo');
const boxLayer=document.getElementById('boxLayer');
const canvas=document.getElementById('captureCanvas');
const startBtn=document.getElementById('startBtn');
const stopBtn=document.getElementById('stopBtn');
const overlayBtn=document.getElementById('overlayBtn');
const overlayImg=document.getElementById('overlayImg');
const cameraState=document.getElementById('cameraState');
const sendState=document.getElementById('sendState');
const picoState=document.getElementById('picoState');
const trashState=document.getElementById('trashState');
const trashBadge=document.getElementById('trashBadge');
const frameId=document.getElementById('frameId');
const detections=document.getElementById('detections');
let stream=null;
let running=false;
let sending=false;
let overlayOn=false;
let intervalMs=1000;
const CAPTURE_WIDTH=720;
const JPEG_QUALITY=0.58;
function esc(v){return String(v==null?'-':v).replace(/[&<>"']/g,s=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[s]));}
function setClass(el,cls){el.className=cls;}
function clearBoxes(){
  const ctx=boxLayer.getContext('2d');
  ctx.clearRect(0,0,boxLayer.width||1,boxLayer.height||1);
}
function drawBoxes(d){
  const list=(d.latest_detections||[]).filter(x=>Array.isArray(x.bbox_xyxy)&&x.bbox_xyxy.length===4);
  const cssW=video.clientWidth||video.getBoundingClientRect().width;
  const cssH=video.clientHeight||video.getBoundingClientRect().height;
  if(!cssW||!cssH){return;}
  const ratio=window.devicePixelRatio||1;
  const targetW=Math.max(1,Math.round(cssW*ratio));
  const targetH=Math.max(1,Math.round(cssH*ratio));
  if(boxLayer.width!==targetW||boxLayer.height!==targetH){
    boxLayer.width=targetW; boxLayer.height=targetH;
    boxLayer.style.width=cssW+'px'; boxLayer.style.height=cssH+'px';
  }
  const ctx=boxLayer.getContext('2d');
  ctx.setTransform(ratio,0,0,ratio,0,0);
  ctx.clearRect(0,0,cssW,cssH);
  if(!list.length){return;}
  const srcW=Number(d.frame_width||d.last_width||CAPTURE_WIDTH)||CAPTURE_WIDTH;
  const srcH=Number(d.frame_height||d.last_height||Math.round(CAPTURE_WIDTH*0.75))||Math.round(CAPTURE_WIDTH*0.75);
  const sx=cssW/srcW, sy=cssH/srcH;
  ctx.font='13px system-ui, -apple-system, Segoe UI, sans-serif';
  ctx.textBaseline='top';
  list.forEach(x=>{
    const b=x.bbox_xyxy.map(Number);
    if(b.some(v=>!Number.isFinite(v))){return;}
    const left=Math.max(0,b[0]*sx), top=Math.max(0,b[1]*sy);
    const width=Math.max(1,(b[2]-b[0])*sx), height=Math.max(1,(b[3]-b[1])*sy);
    const label=(x.display_label||x.label||'Trash').toString();
    const score=x.confidence==null?'':(' '+Number(x.confidence).toFixed(2));
    const text=(label+score).slice(0,34);
    const tw=ctx.measureText(text).width+10;
    ctx.lineWidth=3;
    ctx.strokeStyle='#fb7185';
    ctx.fillStyle='rgba(127,29,29,.78)';
    ctx.strokeRect(left,top,width,height);
    const labelY=Math.max(0,top-24);
    ctx.fillRect(left,labelY,Math.min(tw,cssW-left),22);
    ctx.fillStyle='#fff';
    ctx.fillText(text,left+5,labelY+4);
  });
}
async function startCamera(){
  if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){
    cameraState.textContent='blocked: use HTTPS'; setClass(cameraState,'bad'); return;
  }
  try{
    stream=await navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'},width:{ideal:1280},height:{ideal:720}},audio:false});
    video.srcObject=stream;
    running=true; startBtn.disabled=true; stopBtn.disabled=false;
    cameraState.textContent=window.isSecureContext?'on':'on, insecure page'; setClass(cameraState,window.isSecureContext?'ok':'warn');
    captureLoop();
  }catch(e){
    cameraState.textContent='permission denied'; setClass(cameraState,'bad');
    detections.textContent='Camera could not open. On phone browser, open this page with HTTPS if permission is blocked.';
  }
}
function stopCamera(){
  running=false; startBtn.disabled=false; stopBtn.disabled=true;
  if(stream){stream.getTracks().forEach(t=>t.stop()); stream=null;}
  cameraState.textContent='stopped'; setClass(cameraState,'warn');
  clearBoxes();
}
async function captureLoop(){
  if(!running){return;}
  if(!sending&&video.videoWidth>0){
    sending=true;
    try{
      const srcW=video.videoWidth, srcH=video.videoHeight;
      const w=Math.min(CAPTURE_WIDTH,srcW), h=Math.max(1,Math.round(srcH*w/srcW));
      canvas.width=w; canvas.height=h;
      canvas.getContext('2d').drawImage(video,0,0,w,h);
      const image=canvas.toDataURL('image/jpeg',JPEG_QUALITY);
      const fid='phone-'+Date.now();
      const r=await fetch('/api/phone-camera/frame',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({camera_id:cameraId,frame_id:fid,jpeg_base64:image,width:w,height:h,capture_interval_ms:intervalMs,client_epoch_ms:Date.now()})});
      const d=await r.json();
      sendState.textContent=d.accepted?'sent':'failed'; setClass(sendState,d.accepted?'ok':'bad');
      frameId.textContent=fid;
      if(d.phone_camera){renderStatus(d.phone_camera);}
    }catch(e){sendState.textContent='failed'; setClass(sendState,'bad');}
    sending=false;
  }
  setTimeout(captureLoop,intervalMs);
}
function renderStatus(d){
  const found=!!d.trash_detected;
  trashState.textContent=found?'TRASH DETECTED':'no trash';
  setClass(trashState,found?'bad':'ok');
  trashBadge.textContent=found?'Trash detected':'No trash';
  trashBadge.className='badge '+(found?'bad':'ok');
  const list=d.latest_detections||[];
  drawBoxes(d);
  if(d.pico_alert){
    const pico=d.pico_alert;
    picoState.textContent=pico.enabled?('on '+(pico.port||'')):(pico.last_error||'disabled');
    setClass(picoState,pico.enabled?'ok':'warn');
  }
  detections.innerHTML=list.length?list.map(x=>'<div class="det"><b>'+esc(x.display_label||x.label||'unknown')+'</b><br>type '+esc(x.project_event_type||'-')+' / conf '+esc(x.confidence||'-')+' / source '+esc(x.source_model_label||x.source||'-')+'</div>').join(''):'no detections';
}
function toggleOverlay(){
  overlayOn=!overlayOn;
  overlayBtn.textContent=overlayOn?'Overlay on':'Overlay off';
  if(overlayOn){
    overlayImg.style.display='block';
    overlayImg.src=overlayImg.dataset.src;
  }else{
    overlayImg.removeAttribute('src');
    overlayImg.style.display='none';
  }
}
async function pollStatus(){
  try{
    const r=await fetch('/api/phone-camera/status?camera_id='+encodeURIComponent(cameraId),{cache:'no-store'});
    const d=await r.json();
    renderStatus(d);
    if(d.last_status){sendState.textContent=d.last_status; setClass(sendState,d.last_status==='failed'?'bad':(d.last_status==='idle'?'warn':'ok'));}
    if(d.last_frame_id){frameId.textContent=d.last_frame_id;}
  }catch(e){}
}
startBtn.addEventListener('click',startCamera);
stopBtn.addEventListener('click',stopCamera);
overlayBtn.addEventListener('click',toggleOverlay);
pollStatus(); setInterval(pollStatus,2500);
if(!window.isSecureContext){cameraState.textContent='needs HTTPS on many phones'; setClass(cameraState,'warn');}
</script></body></html>'''
    return (page
        .replace('__USER__', html.escape(str(user.get('display_name','Operator'))))
        .replace('__CAMERA__', html.escape(camera_id))
        .replace('__STREAM__', html.escape(stream, quote=True))
        .replace('__CAMERA_JSON__', json.dumps(camera_id)))

class Handler(BaseHTTPRequestHandler):
    server_version='ABCRoadOps/0.4'
    def proxy_gpu_overlay_stream(self, camera_id):
        base=current_gpu_stream_proxy_base()
        if not base:
            return False
        target=base.rstrip('/') + '/stream/overlay.mjpg?camera_id=' + urllib.parse.quote(str(camera_id or ''), safe='')
        upstream=None
        sent_headers=False
        try:
            req=urllib.request.Request(target, headers={'User-Agent':'abc-ops-dashboard-proxy'})
            upstream=urllib.request.urlopen(req, timeout=float(os.getenv('GPU_STREAM_PROXY_TIMEOUT','8')))
            self.send_response(200)
            self.send_header('Content-Type', upstream.headers.get('Content-Type') or 'multipart/x-mixed-replace; boundary=abcframe')
            self.send_header('Cache-Control','no-store, no-cache, must-revalidate')
            self.send_header('Pragma','no-cache')
            self.end_headers()
            sent_headers=True
            deadline=time.time()+float(os.getenv('OPS_DASHBOARD_STREAM_MAX_SECONDS','120'))
            while time.time()<deadline:
                chunk=upstream.read(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError):
            return True
        except Exception as exc:
            print(kst_now(),'gpu_stream_proxy_failed',str(camera_id or ''),str(exc)[:200],flush=True)
            return True if sent_headers else False
        finally:
            try:
                if upstream:
                    upstream.close()
            except Exception:
                pass

    def stream_dashboard_overlay(self):
        if not self.get_user():
            self.send_json({'error':'login required'},401); return
        parsed=urlparse(self.path)
        query={key:values[0] if values else '' for key,values in parse_qs(parsed.query).items()}
        camera_id=str(query.get('camera_id') or '').strip()[:120]
        if query.get('noproxy')!='1' and self.proxy_gpu_overlay_stream(camera_id):
            return
        try:
            fps=max(1.0,min(30.0,float(query.get('fps') or 30.0)))
        except (TypeError, ValueError):
            fps=30.0
        interval=1.0/fps
        boundary='abcroadframe'
        self.send_response(200)
        self.send_header('Content-Type','multipart/x-mixed-replace; boundary='+boundary)
        self.send_header('Cache-Control','no-store, no-cache, must-revalidate')
        self.send_header('Pragma','no-cache')
        self.end_headers()
        idle_deadline=time.time()+float(os.getenv('OPS_DASHBOARD_STREAM_MAX_SECONDS','120'))
        sequence=0
        # HLS 재생버퍼(jitter buffer): 버스트로 쌓인 프레임을 일정 fps로 뽑아 끊김 제거
        play_idx=[None]
        try:
            pbuf=max(1,min(45,int(query.get('pbuf') or os.getenv('OVERLAY_PLAYOUT_PREBUFFER','45'))))
        except (TypeError, ValueError):
            pbuf=45
        try:
            pfps=max(1.0,min(15.0,float(query.get('fps') or os.getenv('OVERLAY_PLAYOUT_FPS','15'))))
        except (TypeError, ValueError):
            pfps=15.0
        while time.time()<idle_deadline:
            data=None; frame={}; source='live'; step=interval
            po=OVERLAY_PLAYOUT.get(camera_id)
            if po and OVERLAY_SOURCE.get(camera_id)=='gpu-hls-pull' and len(po['frames'])>0:
                frames=sorted(po['frames'], key=lambda f:f['idx'])   # forward 재정렬 대비 시퀀스 정렬
                first=frames[0]['idx']; last=frames[-1]['idx']
                if play_idx[0] is None or play_idx[0]<first:
                    play_idx[0]=max(first, last-pbuf)          # 프리버퍼만큼 뒤에서 시작
                if last-play_idx[0]>pbuf*3:                     # 지연 과다 → 따라잡기(작은 점프)
                    play_idx[0]=last-pbuf
                fr=None
                for f in frames:
                    if f['idx']>=play_idx[0]: fr=f; break
                if fr is None: fr=frames[-1]                    # 언더런: 마지막 프레임 유지
                data=fr['data']; frame={'frame_id':'playout-%d'%fr['idx']}; source='playout'
                play_idx[0]=fr['idx']+1
                step=1.0/pfps
            if data is None:
                data, frame=latest_live_frame_for_stream(camera_id)
                source='live'
                if not data:
                    data,payload=latest_overlay_frame_for_stream(camera_id)
                    frame=(payload.get('latest') or {}) if isinstance(payload, dict) else {}
                    source='overlay'
            if data:
                frame_id=str((frame or {}).get('frame_id') or '')
                sequence+=1
                header=(f'--{boundary}\r\nContent-Type: image/jpeg\r\nX-Frame-Id: {frame_id}\r\nX-Frame-Sequence: {sequence}\r\nX-Frame-Source: {source}\r\nContent-Length: {len(data)}\r\n\r\n').encode('ascii', errors='ignore')
                try:
                    self.wfile.write(header); self.wfile.write(data); self.wfile.write(b'\r\n'); self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
            time.sleep(step)
        try:
            self.wfile.write(f'--{boundary}--\r\n'.encode('ascii')); self.wfile.flush()
        except Exception:
            pass

    def log_message(self,fmt,*args): print(f"{kst_now()} {self.client_address[0]} {fmt%args}")
    def get_user(self):
        token=extract_session_token(self.headers.get('Cookie',''))
        user=SESSIONS.get(token)
        if user:
            return user
        return auto_login_user_for_request(self.client_address[0] if self.client_address else '')
    def send_html(self,body,code=200):
        data=body.encode(); self.send_response(code); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Cache-Control','no-store, no-cache, must-revalidate'); self.send_header('Pragma','no-cache'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
    def send_json(self,obj,code=200):
        data=json.dumps(obj,ensure_ascii=False,indent=2).encode(); self.send_response(code); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
    def redirect(self,path): self.send_response(302); self.send_header('Location',path); self.end_headers()
    def do_GET(self):
        if self.path.startswith('/api/health'):
            self.send_json({'ok':True,'service':'abc_ops_dashboard','updated_at_kst':kst_now(),'raw_video_storage_enabled':False}); return
        if self.path.startswith('/stream/dashboard-overlay.mjpg'):
            self.stream_dashboard_overlay(); return
        if self.path.startswith('/api/live-video/stats'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            self.send_json(live_video_stats_payload()); return
        if self.path.startswith('/api/node-agent/camera-sender-update-manifest'):
            self.send_json(camera_sender_update_manifest_payload()); return
        if urlparse(self.path).path=='/downloads/node-agent/camera-sender.py':
            body=camera_sender_download_body().encode()
            self.send_response(200); self.send_header('Content-Type','text/x-python; charset=utf-8'); self.send_header('Content-Disposition','attachment; filename=abc_camera_sender.py'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if self.path.startswith('/api/status'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            self.send_json(ops_status_payload()); return
        if self.path.startswith('/api/auth/policy'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            self.send_json(auth_policy_payload()); return
        if self.path.startswith('/api/auth/session'):
            user=self.get_user()
            if not user: self.send_json(auth_session_payload(None),401); return
            self.send_json(auth_session_payload(user)); return
        if self.path.startswith('/api/pico-alert/wifi-poll') or self.path.startswith('/api/pico-alert/poll'):
            parsed_url=urlparse(self.path)
            query={key:values[0] if values else '' for key,values in parse_qs(parsed_url.query).items()}
            payload,code=pico_wifi_poll_payload(query)
            self.send_json(payload,code); return
        if self.path.startswith('/api/pico-alert/status'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            self.send_json(pico_alert_status_payload()); return
        if self.path.startswith('/api/model-adaptation/status'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            self.send_json(model_adaptation_status_payload()); return
        if self.path.startswith('/api/phone-camera/status'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            parsed_url=urlparse(self.path)
            query={key:values[0] if values else '' for key,values in parse_qs(parsed_url.query).items()}
            self.send_json(phone_camera_status_payload(query.get('camera_id',''))); return
        if self.path.startswith('/api/product-schema'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            self.send_json(product_schema_payload()); return
        if self.path.startswith('/api/camera-sender/latest'):
            self.send_json(load_camera_sender_telemetry()); return
        if self.path.startswith('/api/node-agent/poll'):
            parsed_url=urlparse(self.path)
            query={key:values[0] if values else '' for key,values in parse_qs(parsed_url.query).items()}
            self.send_json(poll_node_agent_command(query)); return
        if self.path.startswith('/api/node-agent/commands'):
            self.send_json(load_node_agent_commands()); return
        if self.path.startswith('/api/node-agent/heartbeat'):
            self.send_json(load_node_agent_heartbeat()); return
        if self.path.startswith('/api/node-agent/status'):
            self.send_json(node_agent_status_payload()); return
        if self.path.startswith('/api/server-comm/channel'):
            self.send_json(server_comm_channel_payload()); return
        if self.path.startswith('/api/webrtc/poll'):
            parsed_url=urlparse(self.path)
            query={key:values[0] if values else '' for key,values in parse_qs(parsed_url.query).items()}
            self.send_json(poll_webrtc_signal(query)); return
        if self.path.startswith('/api/webrtc/messages'):
            self.send_json(load_webrtc_signaling_messages()); return
        if self.path.startswith('/api/operator/camera-panel'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            parsed_url=urlparse(self.path)
            query={key:values[0] if values else '' for key,values in parse_qs(parsed_url.query).items()}
            payload=operator_camera_panel_payload(query.get('camera_id',''), query.get('event_id',''))
            self.send_json(payload,404 if 'error' in payload else 200); return
        if self.path.startswith('/api/operator/event-queue'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            self.send_json(operator_event_queue_payload()); return
        if self.path.startswith('/api/event-image'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            _q={k:(v[0] if v else '') for k,v in parse_qs(urlparse(self.path).query).items()}
            import event_frames as _ef
            _b=_ef.read(_q.get('id',''))
            if not _b: self.send_json({'error':'not found'},404); return
            self.send_response(200)
            self.send_header('Content-Type','image/jpeg')
            self.send_header('Content-Length',str(len(_b)))
            self.send_header('Cache-Control','private, max-age=3600')
            self.end_headers()
            self.wfile.write(_b); return
        if self.path.startswith('/api/operator/'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            parsed_url=urlparse(self.path)
            section=parsed_url.path.split('/api/operator/',1)[1]
            payload=operator_api(section)
            self.send_json(payload,404 if 'error' in payload else 200); return
        if self.path.startswith('/api/product-db/readiness'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            self.send_json(product_db_readiness_payload()); return
        if self.path.startswith('/api/kakao/readiness'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            self.send_json(kakao_readiness_payload()); return
        if self.path.startswith('/api/product/'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            parsed_url=urlparse(self.path)
            resource=parsed_url.path.split('/api/product/',1)[1]
            query={key:values[0] if values else '' for key,values in parse_qs(parsed_url.query).items()}
            payload=product_api_payload(resource, query)
            self.send_json(payload,404 if 'error' in payload else 200); return
        if self.path.startswith('/logout'):
            invalidate_session_from_cookie(self.headers.get('Cookie',''))
            self.send_response(302); self.send_header('Set-Cookie','ops_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax'); self.send_header('Location','/operator/dashboard' if self.get_user() else '/login'); self.end_headers(); return
        if self.path.startswith('/login'):
            if self.get_user(): self.redirect('/operator/dashboard'); return
            self.send_html(login_page()); return
        if urlparse(self.path).path=='/downloads/gpu-worker.py':
            # GPU 팟이 인증 없이 워커를 받도록(공개). 코드 파일만 제공, 비밀값 없음.
            try:
                _wb=(ROOT/'tools/gpu_overlay_worker/abc_gpu_overlay_worker.py').read_bytes()
            except Exception:
                self.send_response(404); self.end_headers(); return
            self.send_response(200); self.send_header('Content-Type','text/x-python; charset=utf-8'); self.send_header('Content-Length',str(len(_wb))); self.end_headers(); self.wfile.write(_wb); return
        if urlparse(self.path).path=='/downloads/pod-start.sh':
            # GPU 팟 부팅 스크립트(공개, 비밀값 없음 — 비밀은 팟 env로 전달)
            try:
                _sb=(ROOT/'tools/gpu_overlay_worker/pod_start.sh').read_bytes()
            except Exception:
                self.send_response(404); self.end_headers(); return
            self.send_response(200); self.send_header('Content-Type','text/x-shellscript; charset=utf-8'); self.send_header('Content-Length',str(len(_sb))); self.end_headers(); self.wfile.write(_sb); return
        if not self.get_user(): self.redirect('/login'); return
        parsed_path=urlparse(self.path).path
        if parsed_path in {'/model-adaptation','/operator/model-adaptation'}:
            self.send_html(operator_model_adaptation_page(self.get_user())); return
        if parsed_path in {'/phone-camera','/operator/phone-camera'}:
            route_query=parse_qs(urlparse(self.path).query)
            camera_id=(route_query.get('camera_id') or ['phone-trash-camera'])[0]
            self.send_html(operator_phone_camera_page(self.get_user(), camera_id)); return
        if parsed_path in {'/mobile','/operator/mobile'}:
            route_query=parse_qs(urlparse(self.path).query)
            camera_id=(route_query.get('camera_id') or ['sejong-CC1618002'])[0]
            self.send_html(operator_mobile_page(self.get_user(), camera_id)); return
        if parsed_path=='/downloads/camera-sender.py':
            body=camera_sender_download_body().encode()
            self.send_response(200); self.send_header('Content-Type','text/x-python; charset=utf-8'); self.send_header('Content-Disposition','attachment; filename=abc_camera_sender.py'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body); return
        if parsed_path=='/operator/manage':
            self.send_html(operator_manage_page(self.get_user())); return
        if parsed_path in OPERATOR_ROUTE_ALIASES:
            section=OPERATOR_ROUTE_ALIASES[parsed_path]
            if not self.get_user(): self.redirect('/login'); return
            route_query=parse_qs(urlparse(self.path).query)
            flat_query={key:values[0] if values else '' for key,values in route_query.items()}
            selected_camera_id=flat_query.get('camera_id','')
            view=flat_query.get('view','')
            self.send_html(operator_product_section_page(self.get_user(), section, selected_camera_id, view, flat_query)); return
        if parsed_path=='/operator/product':
            self.send_html(operator_product_menu_page(self.get_user())); return
        if parsed_path in {'/server-comm','/operator/server-comm'}:
            self.send_html(server_comm_channel_page(self.get_user())); return
        if parsed_path.startswith('/operator/product/'):
            section=parsed_path.rsplit('/',1)[-1]
            route_query=parse_qs(urlparse(self.path).query)
            flat_query={key:values[0] if values else '' for key,values in route_query.items()}
            selected_camera_id=flat_query.get('camera_id','')
            view=flat_query.get('view','')
            self.send_html(operator_product_section_page(self.get_user(), section, selected_camera_id, view, flat_query)); return
        fallback_view=(parse_qs(urlparse(self.path).query).get('view') or [''])[0]
        self.send_html(operator_dashboard_page(self.get_user(), view=fallback_view))
    def do_POST(self):
        parsed_path=urlparse(self.path).path
        if parsed_path=='/api/gpu/register-stream-url':
            # 팟이 자체 cloudflared 스트림 URL을 등록 → 대시보드 분석셀이 이 주소에서 영상 수신
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            auth=self.headers.get('Authorization','')
            provided=auth.split(' ',1)[1] if auth.startswith('Bearer ') else ''
            expected=os.getenv('CPU_PIPELINE_INGEST_TOKEN','')
            if expected and provided!=expected:
                self.send_json({'accepted':False,'error':'invalid token'},403); return
            try:
                body=json.loads(raw or '{}')
            except json.JSONDecodeError:
                self.send_json({'accepted':False,'error':'invalid json'},400); return
            _GPU_STREAM_RUNTIME[0]=str(body.get('stream_base_url') or '').strip().rstrip('/')
            print(kst_now(),'gpu_stream_registered',_GPU_STREAM_RUNTIME[0],flush=True)
            self.send_json({'accepted':True,'stream_base_url':_GPU_STREAM_RUNTIME[0]}); return
        if parsed_path=='/api/pipeline/overlay-ingest':
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            try:
                params=json.loads(raw or '{}')
            except json.JSONDecodeError:
                self.send_json({'accepted':False,'error':'invalid json','writes_product_db':False,'raw_video_storage_enabled':False},400); return
            auth=self.headers.get('Authorization','')
            provided_token=auth.split(' ',1)[1] if auth.startswith('Bearer ') else ''
            result=accept_overlay_packet(params, provided_token=provided_token)
            self.send_json(result,200 if result.get('accepted') else 403 if result.get('errors',[{}])[0].get('field')=='authorization' else 503 if result.get('needs_user_action') else 400); return
        if parsed_path=='/api/pipeline/webrtc-overlay-session':
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            try:
                params=json.loads(raw or '{}')
            except json.JSONDecodeError:
                self.send_json({'accepted':False,'transport':'webrtc','error':'invalid json','writes_product_db':False,'raw_video_storage_enabled':False},400); return
            auth=self.headers.get('Authorization','')
            provided_token=auth.split(' ',1)[1] if auth.startswith('Bearer ') else ''
            trusted = self.client_address[0] in _approved_gpu_ingest_ips()
            if isinstance(params, dict) and params.get('overlay_jpeg_base64'):
                result=accept_overlay_packet(params, expected_token='__trusted_gpu_source__' if trusted else None, provided_token=provided_token)
                self.send_json(result,200 if result.get('accepted') else 403 if result.get('errors',[{}])[0].get('field')=='authorization' else 503 if result.get('needs_user_action') else 400); return
            result=accept_webrtc_overlay_session(params, expected_token='__trusted_gpu_source__' if trusted else None, provided_token=provided_token)
            if not result.get('accepted') and trusted:
                try:
                    print(kst_now(), 'trusted_gpu_webrtc_reject', json.dumps({'errors': result.get('errors'), 'keys': sorted(list(params.keys()))[:40], 'body_prefix': raw[:500]}, ensure_ascii=False), flush=True)
                except Exception:
                    pass
            self.send_json(result,200 if result.get('accepted') else 403 if result.get('errors',[{}])[0].get('field')=='authorization' else 503 if result.get('needs_user_action') else 400); return
        if parsed_path=='/api/gpu/frame':
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            try:
                params=json.loads(raw or '{}')
            except json.JSONDecodeError:
                self.send_json({'accepted':False,'error':'invalid json','raw_video_storage_enabled':False},400); return
            result=forward_gpu_frame_to_worker(params)
            self.send_json(result,200 if result.get('accepted') else 502); return
        if parsed_path=='/api/phone-camera/frame':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            try:
                params=json.loads(raw or '{}')
            except json.JSONDecodeError:
                self.send_json({'accepted':False,'error':'invalid json','raw_video_storage_enabled':False},400); return
            result,status=accept_phone_camera_frame(params, self.get_user(), self.client_address[0] if self.client_address else '')
            self.send_json(result,status); return
        if parsed_path=='/api/webrtc/camera-offer':
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            try:
                params=json.loads(raw or '{}')
            except json.JSONDecodeError:
                self.send_json({'accepted':False,'transport':'webrtc','error':'invalid json','raw_video_storage_enabled':False},400); return
            result=forward_camera_offer_to_gpu(params)
            self.send_json(result,200 if result.get('accepted') else 502); return
        if parsed_path=='/api/webrtc/signal':
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            try:
                params=json.loads(raw or '{}')
            except json.JSONDecodeError:
                self.send_json({'accepted':False,'error':'invalid json','raw_video_storage_enabled':False},400); return
            result=accept_webrtc_signal(params)
            self.send_json(result,200 if result.get('accepted') else 400); return
        if parsed_path=='/api/camera-sender/telemetry':
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            try:
                params=json.loads(raw or '{}')
            except json.JSONDecodeError:
                self.send_json({'accepted':False,'error':'invalid json','raw_video_storage_enabled':False},400); return
            self.send_json(accept_camera_sender_telemetry(params)); return
        if parsed_path=='/api/node-agent/command':
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            try:
                params=json.loads(raw or '{}')
            except json.JSONDecodeError:
                self.send_json({'accepted':False,'error':'invalid json','raw_video_storage_enabled':False},400); return
            result=enqueue_node_agent_command(params)
            self.send_json(result,200 if result.get('accepted') else 400); return
        if parsed_path=='/api/node-agent/result':
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            try:
                params=json.loads(raw or '{}')
            except json.JSONDecodeError:
                self.send_json({'accepted':False,'error':'invalid json','raw_video_storage_enabled':False},400); return
            self.send_json(accept_node_agent_result(params)); return
        if parsed_path=='/api/node-agent/heartbeat':
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            try:
                params=json.loads(raw or '{}')
            except json.JSONDecodeError:
                self.send_json({'accepted':False,'error':'invalid json','raw_video_storage_enabled':False},400); return
            self.send_json(accept_node_agent_heartbeat(params)); return
        if parsed_path.startswith('/api/operator/'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json'},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            section=parsed_path.split('/api/operator/',1)[1]
            # 브라우저 폼 제출(redirect_to 지정)은 JSON 대신 원래 화면으로 복귀
            redirect_to=str(params.get('redirect_to') or '').strip()
            def form_redirect(result):
                if not redirect_to.startswith('/') or self.headers.get('Content-Type','').startswith('application/json'):
                    return False
                sep='&' if '?' in redirect_to else '?'
                if result.get('valid'):
                    flag='deleted=1' if result.get('resource','').endswith('-delete') else 'saved=1'
                    self.redirect(redirect_to+sep+flag)
                else:
                    msg=((result.get('errors') or [{}])[0].get('message') or '저장에 실패했습니다.')
                    self.redirect(redirect_to+sep+'error='+urllib.parse.quote(msg[:180]))
                return True
            if section=='events/action':
                result=operator_event_action(params, self.get_user())
                self.send_json(result, 200 if result.get('valid') else 400); return
            if section=='events/manual':
                result=operator_manual_event(params, self.get_user())
                self.send_json(result, 200 if result.get('valid') else 400); return
            if section=='geocode':
                self.send_json(operator_geocode(params)); return
            if section=='geocode-to-cctv':
                result=operator_geocode_to_cctv(params)
                if not self.headers.get('Content-Type','').startswith('application/json') and result.get('valid'):
                    self.redirect('/operator/cctv-management?registered=1'); return
                self.send_json(result); return
            if section.endswith('/update'):
                base_section=section.rsplit('/',1)[0]
                result=operator_update(base_section, str(params.get('id','')).strip(), params)
                if base_section in OPERATOR_FEATURES and form_redirect(result): return
                self.send_json(result, 404 if base_section not in OPERATOR_FEATURES else 200); return
            if section.endswith('/delete'):
                base_section=section.rsplit('/',1)[0]
                result=operator_delete(base_section, str(params.get('id','')).strip())
                if base_section in OPERATOR_FEATURES and form_redirect(result): return
                self.send_json(result, 404 if base_section not in OPERATOR_FEATURES else 200); return
            result=operator_save(section, params)
            if section in OPERATOR_FEATURES and form_redirect(result): return
            self.send_json(result, 404 if section not in OPERATOR_FEATURES else 200); return
        if self.path=='/api/product/event-clip-request-save':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'raw_video_storage_enabled':False,'clip_export_enabled':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_event_clip_request_save(params)); return
        if self.path=='/api/product/webrtc-session-preview':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'network_attempted':False,'camera_attempted':False,'sender_started':False,'raw_video_storage_enabled':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_webrtc_session_preview(params)); return
        if self.path=='/api/product/camera-node-registration-save':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'external_call_attempted':False,'raw_video_storage_enabled':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_camera_node_registration_save(params)); return
        if self.path=='/api/product/camera-connection-preview':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'external_call_attempted':False,'raw_video_storage_enabled':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_camera_connection_preview(params)); return
        if self.path=='/api/product/events-status-update':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_events_status_update(params)); return
        if self.path=='/api/product/events-assignment-save':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_events_assignment_save(params)); return
        if self.path=='/api/product/events-escalation-save':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_events_escalation_save(params)); return
        if self.path=='/api/product/events-review-note-save':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_events_review_note_save(params)); return
        if self.path=='/api/product/events-follow-up-save':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_events_follow_up_save(params)); return
        if self.path=='/api/product/action-log-save':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_action_log_save(params)); return
        if self.path=='/api/product/jurisdictions-registration-save':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_jurisdictions_registration_save(params)); return
        if self.path=='/api/product/jurisdictions-edit':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'deactivates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_jurisdictions_edit(params)); return
        if self.path=='/api/product/reports-request-save':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_report_request_save(params)); return
        if self.path=='/api/product/reports-export-request':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'reads_product_row':False,'export_file_created':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_reports_export_request(params)); return
        if self.path=='/api/product/settings-save':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_settings_save(params)); return
        if self.path=='/api/product/settings-reset':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'updates_product_row':False,'deletes_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_settings_reset(params)); return
        if self.path=='/api/product/cctv-edit':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'updates_product_row':False,'deactivates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_cctv_edit(params)); return
        if self.path=='/api/product/kakao-geocode-preview':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False,'external_call_attempted':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_kakao_geocode_preview(params)); return
        if self.path=='/api/product/cctv-registration-save':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_cctv_registration_save(params)); return
        if self.path=='/api/product/cctv-registration-preview':
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            raw=self.rfile.read(int(self.headers.get('Content-Length','0'))).decode()
            if self.headers.get('Content-Type','').startswith('application/json'):
                try: params=json.loads(raw or '{}')
                except json.JSONDecodeError: self.send_json({'error':'invalid json','writes_enabled':False,'creates_product_row':False},400); return
            else:
                parsed=parse_qs(raw)
                params={key:values[0] if values else '' for key,values in parsed.items()}
            self.send_json(validate_cctv_registration_preview(params)); return
        if self.path!='/login': self.send_response(404); self.end_headers(); return
        if self.get_user(): self.redirect('/operator/dashboard'); return
        params=parse_qs(self.rfile.read(int(self.headers.get('Content-Length','0'))).decode())
        user=verify_user(params.get('employee_id',[''])[0],params.get('password',[''])[0])
        if not user: self.send_html(login_page('아이디 또는 비밀번호가 맞지 않습니다.'),401); return
        token=secrets.token_urlsafe(32); SESSIONS[token]={'employee_id':user['employee_id'],'role':user['role'],'display_name':user['display_name'],'login_at_kst':kst_now()}
        self.send_response(302); self.send_header('Set-Cookie',f'ops_session={token}; Path=/; HttpOnly; SameSite=Lax'); self.send_header('Location','/operator/dashboard'); self.end_headers()
if __name__=='__main__':
    load_local_env_for_server()
    start_its_refresh_thread()   # ITS 토큰 URL 주기 갱신(만료 방지) — 즉시 1회 후 주기 반복
    ap=argparse.ArgumentParser(); ap.add_argument('--host',default='127.0.0.1'); ap.add_argument('--port',type=int,default=8000); args=ap.parse_args()
    print(f'{kst_now()} serving http://{args.host}:{args.port} root={ROOT}')
    ThreadingHTTPServer((args.host,args.port),Handler).serve_forever()
