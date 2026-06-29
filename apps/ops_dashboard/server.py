#!/usr/bin/env python3
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs
import argparse, datetime, hashlib, html, json, os, secrets, sqlite3
ROOT=Path(__file__).resolve().parents[2]
DB_PATH=ROOT/os.getenv('OPS_DASHBOARD_DB_PATH','data/auth.db')
STATE_PATH=ROOT/os.getenv('OPS_DASHBOARD_STATE_PATH','harness/state.json')
STATE_TEMPLATE=ROOT/'harness/state.template.json'
RUNTIME_PATH=ROOT/os.getenv('OPS_DASHBOARD_RUNTIME_NODES_PATH','harness/runtime_nodes.json')
RUNTIME_TEMPLATE=ROOT/'harness/runtime_nodes.template.json'
SESSIONS={}
def kst_now(): return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).strftime('%Y-%m-%d %H:%M:%S KST')
def load_json(path,fallback):
    try: return json.loads((path if path.exists() else fallback).read_text())
    except Exception as e: return {'error':str(e),'updated_at_kst':kst_now()}
def verify_user(employee_id,password):
    if not DB_PATH.exists(): return None
    conn=sqlite3.connect(DB_PATH); conn.row_factory=sqlite3.Row
    row=conn.execute('SELECT * FROM employee_accounts WHERE employee_id=? AND is_active=1',(employee_id,)).fetchone()
    if not row: return None
    digest=hashlib.sha256((row['salt']+password).encode()).hexdigest()
    return dict(row) if secrets.compare_digest(digest,row['password_hash']) else None
CSS='''body{margin:0;font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#0b1020;color:#eef3ff}header{display:flex;justify-content:space-between;align-items:center;padding:16px 24px;background:#121a32;border-bottom:1px solid #263250}header div{display:flex;gap:16px;flex-wrap:wrap;align-items:center}nav{display:flex;gap:10px;flex-wrap:wrap}nav a{padding:8px 10px;border:1px solid #334263;border-radius:999px;text-decoration:none}a{color:#8bd3ff}.login{max-width:430px;margin:10vh auto;background:#121a32;padding:28px;border:1px solid #263250;border-radius:18px}label{display:block;margin:14px 0}input{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #41506f;background:#0b1020;color:#fff}button{width:100%;padding:12px;border:0;border-radius:10px;background:#39b5ff;color:#001528;font-weight:700}.error{color:#ff9a9a}.hero{padding:28px 24px;background:linear-gradient(135deg,#142147,#152f30)}main{max-width:1180px;margin:0 auto}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:16px;padding:24px}article{background:#121a32;border:1px solid #263250;border-radius:16px;padding:18px}.empty{border:1px dashed #51617f;background:#0d1428;color:#cbd7ef;border-radius:14px;padding:16px}pre{white-space:pre-wrap;word-break:break-word;background:#080d1c;padding:12px;border-radius:10px;max-height:360px;overflow:auto}h1,h2{margin-top:0}'''
def login_page(error=''):
    err='<p class="error">'+html.escape(error)+'</p>' if error else ''
    return f'<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ABC ROAD 로그인</title><style>{CSS}</style></head><body><main class="login"><h1>ABC ROAD 관제 작업 현황</h1><p>등록된 사원 계정으로만 접근 가능합니다.</p>{err}<form method="post" action="/login"><label>사원 아이디<input name="employee_id" autocomplete="username" required></label><label>비밀번호<input name="password" type="password" autocomplete="current-password" required></label><button>로그인</button></form></main></body></html>'
def dashboard_page(user):
    state=load_json(STATE_PATH,STATE_TEMPLATE); nodes=load_json(RUNTIME_PATH,RUNTIME_TEMPLATE)
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ABC ROAD 작업 현황</title><style>{CSS}</style></head><body><header><div><strong>ABC ROAD CCTV ver 0.4</strong><span>로그인: {html.escape(user['display_name'])} / {html.escape(user['role'])}</span></div><nav><a href="/">작업 현황</a><a href="/operator/product">관제 화면</a><a href="/logout">로그아웃</a></nav></header><main><section class="hero"><h1>현재 작업 현황</h1><p id="now">{kst_now()}</p><p>구현/검증/차단 상태를 구분해서 보여주는 작업 현황 대시보드입니다. 관제사 제품 화면이 아닙니다.</p></section><section class="grid"><article><h2>지금 하는 일</h2><p id="goal">{html.escape(str(state.get('current_goal','확인 중')))}</p><p><b>다음:</b> <span id="next">{html.escape(str(state.get('next_task','확인 중')))}</span></p></article><article><h2>사용자 조치</h2><p id="action">{'필요' if state.get('needs_user_action') else '없음'}</p><p>GPU/외부 공개/secret/비용 작업은 승인 전 진행하지 않습니다.</p></article><article><h2>서버 노드</h2><pre id="nodes">{html.escape(json.dumps(nodes, ensure_ascii=False, indent=2))}</pre></article><article><h2>완료 기록</h2><pre id="completed">{html.escape(json.dumps(state.get('completed_tasks', []), ensure_ascii=False, indent=2))}</pre></article></section></main><script>async function tick(){{try{{const r=await fetch('/api/status',{{cache:'no-store'}});if(!r.ok)return;const d=await r.json();now.textContent=d.now_kst;goal.textContent=d.state.current_goal||'확인 중';next.textContent=d.state.next_task||'확인 중';action.textContent=d.state.needs_user_action?'필요':'없음';nodes.textContent=JSON.stringify(d.runtime_nodes,null,2);completed.textContent=JSON.stringify(d.state.completed_tasks||[],null,2);}}catch(e){{}}}}setInterval(tick,5000);</script></body></html>'''
PRODUCT_RESOURCES={'cctv','events','action-logs','jurisdictions','reports','settings'}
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
def product_schema_payload():
    return {
        'schema_version':'0.4.0',
        'data_policy':'real_user_entered_data_only',
        'seed_policy':'no_product_seed_data',
        'database':'postgresql_postgis',
        'initial_state':'empty_database',
        'infrastructure_required':True,
        'approval_required_for':['kakao_keys','postgis_connection'],
        'tables':PRODUCT_TABLES,
        'updated_at_kst':kst_now(),
    }
def product_api_payload(resource):
    if resource not in PRODUCT_RESOURCES:
        return {'error':'unknown resource','items':[],'data_policy':'real_user_entered_data_only'}
    payload={'resource':resource,'items':[],'data_policy':'real_user_entered_data_only','updated_at_kst':kst_now()}
    if resource=='cctv':
        payload['registration_contract']=CCTV_REGISTRATION_CONTRACT
    return payload
def operator_product_page(user):
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ABC ROAD 관제 화면</title><style>{CSS}</style></head><body><header><div><strong>ABC ROAD CCTV</strong><span>로그인: {html.escape(user['display_name'])}</span></div><nav><a href="/operator/product">관제 화면</a><a href="/">작업 현황</a><a href="/logout">로그아웃</a></nav></header><main><section class="hero"><h1>관제 화면</h1><p>승인된 실제 연동 정보가 준비되기 전까지 등록된 CCTV, 이벤트, 장소 데이터만 표시합니다.</p></section><section class="grid" aria-label="관제 메뉴"><article><h2>지도</h2><div class="empty">아직 연결된 실제 지도/카메라 정보가 없습니다.</div></article><article><h2>CCTV 관리</h2><div class="empty">등록된 실제 카메라 목록이 없습니다.</div></article><article><h2>이벤트</h2><div class="empty">수신된 실제 이벤트가 없습니다.</div></article><article><h2>조치 로그</h2><div class="empty">기록된 실제 조치 내역이 없습니다.</div></article><article><h2>관할/연락처</h2><div class="empty">등록된 실제 관할 정보가 없습니다.</div></article><article><h2>보고서</h2><div class="empty">생성된 실제 보고서가 없습니다.</div></article><article><h2>설정</h2><div class="empty">적용된 관제 설정이 없습니다.</div></article></section><section class="grid" aria-label="CCTV 등록"><article><h2>CCTV 등록 준비</h2><p class="empty">현재는 등록 양식 검토 단계이며 저장은 아직 연결하지 않았습니다.</p><form method="post" action="#"><label>CCTV 이름<input name="operator_label" disabled></label><label>주소<input name="address_text" disabled></label><label>설치 위치 설명<input name="location_note" disabled></label><label>위도<input name="lat" disabled></label><label>경도<input name="lng" disabled></label><label>실시간 영상 연결 참조<input name="source_ref" disabled></label><button type="button" disabled>저장 준비 중</button></form></article></section></main></body></html>'''
class Handler(BaseHTTPRequestHandler):
    server_version='ABCRoadOps/0.4'
    def log_message(self,fmt,*args): print(f"{kst_now()} {self.client_address[0]} {fmt%args}")
    def get_user(self):
        token=None
        for part in self.headers.get('Cookie','').split(';'):
            part=part.strip()
            if part.startswith('ops_session='): token=part.split('=',1)[1]
        return SESSIONS.get(token)
    def send_html(self,body,code=200):
        data=body.encode(); self.send_response(code); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
    def send_json(self,obj,code=200):
        data=json.dumps(obj,ensure_ascii=False,indent=2).encode(); self.send_response(code); self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
    def redirect(self,path): self.send_response(302); self.send_header('Location',path); self.end_headers()
    def do_GET(self):
        if self.path.startswith('/api/status'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            self.send_json({'now_kst':kst_now(),'state':load_json(STATE_PATH,STATE_TEMPLATE),'runtime_nodes':load_json(RUNTIME_PATH,RUNTIME_TEMPLATE)}); return
        if self.path.startswith('/api/product-schema'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            self.send_json(product_schema_payload()); return
        if self.path.startswith('/api/product/'):
            if not self.get_user(): self.send_json({'error':'login required'},401); return
            resource=self.path.split('/api/product/',1)[1].split('?',1)[0]
            payload=product_api_payload(resource)
            self.send_json(payload,404 if 'error' in payload else 200); return
        if self.path.startswith('/logout'):
            self.send_response(302); self.send_header('Set-Cookie','ops_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax'); self.send_header('Location','/login'); self.end_headers(); return
        if self.path.startswith('/login'): self.send_html(login_page()); return
        if not self.get_user(): self.redirect('/login'); return
        if self.path.startswith('/operator/product'):
            self.send_html(operator_product_page(self.get_user())); return
        self.send_html(dashboard_page(self.get_user()))
    def do_POST(self):
        if self.path!='/login': self.send_response(404); self.end_headers(); return
        params=parse_qs(self.rfile.read(int(self.headers.get('Content-Length','0'))).decode())
        user=verify_user(params.get('employee_id',[''])[0],params.get('password',[''])[0])
        if not user: self.send_html(login_page('아이디 또는 비밀번호가 맞지 않습니다.'),401); return
        token=secrets.token_urlsafe(32); SESSIONS[token]={'employee_id':user['employee_id'],'role':user['role'],'display_name':user['display_name'],'login_at_kst':kst_now()}
        self.send_response(302); self.send_header('Set-Cookie',f'ops_session={token}; Path=/; HttpOnly; SameSite=Lax'); self.send_header('Location','/'); self.end_headers()
if __name__=='__main__':
    ap=argparse.ArgumentParser(); ap.add_argument('--host',default='127.0.0.1'); ap.add_argument('--port',type=int,default=8000); args=ap.parse_args()
    print(f'{kst_now()} serving http://{args.host}:{args.port} root={ROOT}')
    ThreadingHTTPServer((args.host,args.port),Handler).serve_forever()
