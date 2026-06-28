from PIL import Image, ImageDraw, ImageFont, ImageFilter
from pathlib import Path
import math, random, textwrap

ROOT = Path('/home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.3')
OUT = ROOT / '사용자용_docs' / 'assets' / 'mockups'
OUT.mkdir(parents=True, exist_ok=True)
FONT_REG = '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'
FONT_BOLD = '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc'

def font(size, bold=False):
    return ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size)

def rr(d, box, radius, fill, outline=None, width=1):
    d.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)

def text(d, xy, s, size=24, fill='#111827', bold=False, anchor=None):
    d.text(xy, s, font=font(size, bold), fill=fill, anchor=anchor)

def wrap_text(d, s, max_px, size=22, bold=False):
    f = font(size, bold)
    lines=[]
    cur=''
    for ch in s:
        test = cur + ch
        if d.textlength(test, font=f) <= max_px or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = ch
    if cur: lines.append(cur)
    return lines

def card(d, x,y,w,h,title=None, subtitle=None, fill='#ffffff', outline='#E5E7EB'):
    rr(d, (x,y,x+w,y+h), 22, fill, outline)
    if title:
        text(d, (x+22,y+18), title, 24, '#111827', True)
    if subtitle:
        text(d, (x+22,y+50), subtitle, 17, '#6B7280')

def pill(d, x,y, label, color, bg=None, size=18):
    f=font(size, True)
    w=int(d.textlength(label, font=f))+24
    bg = bg or color
    rr(d,(x,y,x+w,y+34),17,bg)
    text(d,(x+12,y+4),label,size,'#ffffff',True)
    return w

def draw_header(d, title, active='실시간 관제'):
    rr(d,(24,18,1896,88),24,'#101827')
    text(d,(52,38),'ABC Road CCTV 0.3',27,'#FFFFFF',True)
    tabs=['실시간 관제','이벤트','카메라','처리 이력','설정']
    x=330
    for t in tabs:
        if t==active:
            rr(d,(x-14,31,x+int(d.textlength(t,font=font(19,True)))+18,75),16,'#2563EB')
            text(d,(x,42),t,19,'#FFFFFF',True)
        else:
            text(d,(x,42),t,19,'#CBD5E1')
        x += int(d.textlength(t,font=font(19,True))) + 54
    text(d,(1510,33),'근무자: staff003 · 청주 관제센터',18,'#CBD5E1')
    rr(d,(1760,31,1870,75),18,'#063F2D')
    text(d,(1780,42),'정상 감시',18,'#BBF7D0',True)

def draw_video(d,x,y,w,h):
    # video-like road scene
    rr(d,(x,y,x+w,y+h),18,'#1F2937')
    # sky/tree/road bands
    d.rectangle((x+6,y+6,x+w-6,y+h*0.35), fill='#64748B')
    d.rectangle((x+6,y+h*0.35,x+w-6,y+h*0.52), fill='#334155')
    d.polygon([(x+20,y+h-10),(x+w*0.42,y+h*0.52),(x+w*0.58,y+h*0.52),(x+w-20,y+h-10)], fill='#2C2F35')
    d.line((x+w*0.5,y+h*0.55,x+w*0.5,y+h-16), fill='#FACC15', width=4)
    for i in range(4):
        yy=y+h*0.60+i*70
        d.line((x+w*0.5,yy,x+w*0.5,yy+32), fill='#FDE68A', width=5)
    # cars
    for cx,cy,col in [(x+w*0.38,y+h*0.70,'#E11D48'),(x+w*0.62,y+h*0.78,'#38BDF8'),(x+w*0.53,y+h*0.61,'#F8FAFC')]:
        rr(d,(cx-36,cy-20,cx+36,cy+22),8,col)
        d.ellipse((cx-30,cy+14,cx-18,cy+26), fill='#111827')
        d.ellipse((cx+18,cy+14,cx+30,cy+26), fill='#111827')
    # ROI
    d.line([(x+w*0.27,y+h-18),(x+w*0.43,y+h*0.54),(x+w*0.58,y+h*0.54),(x+w*0.75,y+h-18)], fill='#22C55E', width=4, joint='curve')
    # yolo boxes
    boxes=[(x+w*0.34,y+h*0.66,x+w*0.44,y+h*0.75,'포트홀 87%','#F97316'),(x+w*0.58,y+h*0.74,x+w*0.69,y+h*0.84,'낙하물 74%','#EF4444')]
    for x1,y1,x2,y2,label,col in boxes:
        d.rectangle((x1,y1,x2,y2), outline=col, width=4)
        rr(d,(x1,y1-32,x1+140,y1-2),8,col)
        text(d,(x1+8,y1-31),label,17,'#fff',True)
    rr(d,(x+18,y+18,x+300,y+60),14,'#00000088')
    text(d,(x+36,y+28),'CCTV-청주-027 · LIVE',20,'#fff',True)
    rr(d,(x+w-175,y+18,x+w-22,y+60),14,'#064E3B')
    text(d,(x+w-155,y+28),'1080p · 29fps',18,'#D1FAE5',True)

def map_screen():
    im=Image.new('RGB',(1920,1080),'#F3F6FA')
    d=ImageDraw.Draw(im)
    draw_header(d,'지도 중심 관제','실시간 관제')
    # top status
    labels=[('전체 상태','정상 감시','#16A34A'),('수신 FPS','29.4','#2563EB'),('지연','72ms','#0EA5E9'),('중복','0','#16A34A'),('미처리','3건','#F97316')]
    x=24
    for title,val,col in labels:
        rr(d,(x,106,x+350,194),20,'#fff','#E5E7EB')
        text(d,(x+22,123),title,17,'#6B7280')
        text(d,(x+22,150),val,31,col,True)
        x+=374
    # map card
    card(d,24,214,1185,820,'지도 기반 실시간 관제','위험 이벤트와 CCTV 상태를 지도에서 먼저 확인')
    mx,my,mw,mh=50,286,1135,722
    rr(d,(mx,my,mx+mw,my+mh),24,'#E8F1EA','#D1D5DB')
    # terrain blocks
    random.seed(3)
    for i in range(26):
        x=random.randint(mx+20,mx+mw-160); y=random.randint(my+20,my+mh-100)
        w=random.randint(80,180); h=random.randint(36,90)
        col=random.choice(['#D9EAD7','#DCE7F7','#E8E2D3','#D7E7E4'])
        rr(d,(x,y,x+w,y+h),10,col)
    # roads
    for off,width,col in [(0,54,'#CBD5E1'),(0,28,'#F8FAFC')]:
        d.line([(mx+40,my+600),(mx+310,my+455),(mx+560,my+390),(mx+790,my+260),(mx+1090,my+140)],fill=col,width=width)
        d.line([(mx+100,my+120),(mx+350,my+250),(mx+650,my+330),(mx+900,my+520),(mx+1100,my+660)],fill=col,width=width)
        d.line([(mx+430,my+690),(mx+520,my+480),(mx+590,my+300),(mx+660,my+80)],fill=col,width=width)
    text(d,(mx+34,my+30),'청주시 흥덕구 / 서원구 관제 지도',24,'#334155',True)
    # markers
    markers=[(mx+320,my+455,'CCTV-027','#16A34A'),(mx+640,my+320,'CCTV-031','#F59E0B'),(mx+855,my+510,'EVENT-119','#EF4444'),(mx+520,my+490,'EVENT-118','#EF4444'),(mx+980,my+170,'CCTV-044','#6B7280')]
    for xx,yy,lab,col in markers:
        d.ellipse((xx-18,yy-18,xx+18,yy+18), fill=col, outline='#fff', width=5)
        rr(d,(xx+20,yy-22,xx+160,yy+16),12,'#111827')
        text(d,(xx+32,yy-17),lab,15,'#fff',True)
    # right panel
    card(d,1235,214,661,820,'선택된 CCTV / 이벤트','CCTV-청주-027 · 포트홀 의심 이벤트')
    draw_video(d,1260,292,610,330)
    # event summary
    y=646
    card(d,1260,y,292,126,'AI 위험 판단',None,'#FFF7ED','#FDBA74')
    text(d,(1282,y+48),'포트홀 의심',29,'#C2410C',True)
    text(d,(1282,y+86),'신뢰도 87% · ROI 내부',18,'#9A3412')
    card(d,1578,y,292,126,'추천 관할',None,'#EFF6FF','#93C5FD')
    text(d,(1600,y+48),'청주시 도로관리과',25,'#1D4ED8',True)
    text(d,(1600,y+86),'긴급 시 112 병행',18,'#1E40AF')
    # actions
    text(d,(1265,800),'관제사 즉시 조치',25,'#111827',True)
    actions=[('AI 추천 관할로 신고/전달','#2563EB'),('다른 관할 선택','#475569'),('오탐 표시','#DC2626'),('처리 완료','#16A34A')]
    ax,ay=1265,844
    for i,(a,c) in enumerate(actions):
        xx=ax+(i%2)*310; yy=ay+(i//2)*64
        rr(d,(xx,yy,xx+285,yy+48),16,c)
        text(d,(xx+20,yy+10),a,19,'#fff',True)
    # event list small
    rr(d,(1265,970,1870,1016),16,'#F9FAFB','#E5E7EB')
    text(d,(1285,980),'최근 이벤트: 15:00 포트홀 · 14:54 낙하물 · 14:42 균열',17,'#334155')
    im.save(OUT/'realistic_01_추천_지도중심_관제_MVP.png')


def video_screen():
    im=Image.new('RGB',(1920,1080),'#F6F7FB')
    d=ImageDraw.Draw(im)
    draw_header(d,'영상 안정성 우선','실시간 관제')
    rr(d,(24,106,1380,1018),26,'#111827')
    draw_video(d,54,146,1296,720)
    text(d,(54,900),'카메라 Gate 실시간 판정',30,'#fff',True)
    gates=[('해상도','1920×1080','통과','#16A34A'),('FPS','29.8','통과','#16A34A'),('지연','68ms','통과','#16A34A'),('중복','0','통과','#16A34A'),('순서 오류','0','통과','#16A34A')]
    x=54
    for g,v,st,c in gates:
        rr(d,(x,944,x+240,1002),18,'#1F2937','#374151')
        text(d,(x+18,957),g,16,'#9CA3AF')
        text(d,(x+92,952),v,26,'#fff',True)
        d.ellipse((x+198,960,x+220,982),fill=c)
        x+=258
    card(d,1410,106,486,304,'실시간 영상 품질','Watcher가 멈춤/지연을 계속 확인')
    for i,(k,v,c) in enumerate([('현재 상태','정상 수신','#16A34A'),('마지막 프레임','0.09초 전','#2563EB'),('최근 10초 FPS','29.6','#2563EB'),('버퍼 위험','낮음','#16A34A')]):
        y=180+i*52
        text(d,(1438,y),k,19,'#6B7280')
        text(d,(1680,y),v,21,c,True)
    card(d,1410,438,486,260,'Auditor 판정','완료 주장은 실제 지표 통과 후만 허용')
    checks=['브라우저 영상 표시 확인','API live-state 확인','프레임 ID 증가 확인','중복/역순 프레임 없음']
    for i,c in enumerate(checks):
        y=512+i*44
        d.ellipse((1438,y,1464,y+26), fill='#16A34A')
        text(d,(1446,y-1),'✓',18,'#fff',True,anchor='la')
        text(d,(1480,y-2),c,19,'#111827')
    card(d,1410,728,486,290,'다음 조치','영상 안정성 우선 MVP에서는 지도/AI보다 카메라 안정성을 먼저 완성')
    for i,line in enumerate(wrap_text(d,'문제가 생기면 Manager가 원인을 분류하고, Worker에게 수정 지시를 내린 뒤, Auditor가 다시 실제 화면 기준으로 검증한다.',420,20)):
        text(d,(1438,800+i*32),line,20,'#374151')
    im.save(OUT/'realistic_02_영상안정성_우선_MVP.png')


def event_screen():
    im=Image.new('RGB',(1920,1080),'#F4F6F8')
    d=ImageDraw.Draw(im)
    draw_header(d,'이벤트/AI 분석 중심','이벤트')
    card(d,24,106,610,912,'AI 이벤트 큐','위험 후보를 먼저 정리하고 관제사가 최종 판단')
    events=[('긴급','포트홀 의심','CCTV-청주-027','87%','청주시 도로관리과','#EF4444'),('높음','낙하물','CCTV-청주-031','74%','흥덕구청 건설과','#F97316'),('보통','노면 균열','CCTV-청주-018','68%','서원구청 도로팀','#EAB308'),('확인','오탐 가능','CCTV-청주-044','42%','검토 필요','#64748B')]
    y=190
    for sev,name,cam,conf,jur,col in events:
        rr(d,(52,y,606,y+148),22,'#fff','#E5E7EB')
        pill(d,76,y+22,sev,col,size=16)
        text(d,(76,y+66),name,27,'#111827',True)
        text(d,(76,y+104),f'{cam} · 신뢰도 {conf}',18,'#64748B')
        text(d,(360,y+32),jur,18,'#1D4ED8',True)
        y+=168
    card(d,662,106,760,912,'선택 이벤트 상세','EVENT-119 · 포트홀 의심')
    draw_video(d,690,180,704,420)
    rr(d,(690,632,1394,762),22,'#FFF7ED','#FDBA74')
    text(d,(720,656),'AI 판단 근거',23,'#9A3412',True)
    reasons=['도로 ROI 내부의 어두운 타원형 파손 후보','최근 3초 동안 같은 위치에서 반복 검출','차량/그림자 오탐 가능성 낮음']
    for i,r in enumerate(reasons):
        text(d,(730,700+i*28),f'• {r}',19,'#7C2D12')
    rr(d,(690,790,1394,960),22,'#EFF6FF','#93C5FD')
    text(d,(720,814),'추천 관할 및 신고 문구',23,'#1D4ED8',True)
    lines=['추천: 청주시 도로관리과', '보조: 긴급 교통 위험 시 112 병행', '문구: 청주 흥덕구 ○○로 인근 포트홀 의심. 현장 확인 요청.']
    for i,l in enumerate(lines): text(d,(730,858+i*30),l,20,'#1E3A8A')
    card(d,1450,106,446,912,'관제사 처리','AI는 추천, 최종 선택은 사람이 기록')
    actions=[('신고 문구 복사','#2563EB'),('전화번호 보기','#0F766E'),('다른 관할 선택','#475569'),('오탐 표시','#DC2626'),('보류/추가 확인','#F97316'),('처리 완료','#16A34A')]
    y=190
    for a,c in actions:
        rr(d,(1480,y,1864,y+58),18,c)
        text(d,(1505,y+14),a,22,'#fff',True)
        y+=78
    text(d,(1484,704),'처리 메모',22,'#111827',True)
    rr(d,(1480,742,1864,910),18,'#F9FAFB','#D1D5DB')
    for i,line in enumerate(['현장 확인 필요.','우천 후 파손 확대 가능성.','신고 후 처리완료 전까지 미처리 유지.']):
        text(d,(1510,772+i*36),line,19,'#374151')
    im.save(OUT/'realistic_03_이벤트_AI분석_중심_MVP.png')

map_screen(); video_screen(); event_screen()
print('\n'.join(str(p) for p in sorted(OUT.glob('realistic_*.png'))))
