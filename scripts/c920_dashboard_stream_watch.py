#!/usr/bin/env python3
from __future__ import annotations
import json, time, urllib.request, hashlib
from datetime import datetime, timezone
from pathlib import Path

BASE='http://32.192.196.129:9620'
OUT=Path('runtime/c920_dashboard_stream_watch_status.json')

def get_json(path, timeout=5):
    return json.load(urllib.request.urlopen(BASE+path, timeout=timeout))

def sample_stream(timeout=8, max_bytes=1200000):
    with urllib.request.urlopen(BASE+'/api/cctv/stream.mjpg?fps=30', timeout=timeout) as r:
        t0=time.time(); data=r.read(max_bytes); dt=time.time()-t0
    frames=[]
    for part in data.split(b'--abcroadframe'):
        s=part.find(b'\xff\xd8'); e=part.find(b'\xff\xd9',s+2)
        if s>=0 and e>=0: frames.append(part[s:e+2])
    hashes=[hashlib.md5(f).hexdigest() for f in frames]
    return {'bytes':len(data),'seconds':round(dt,3),'frames':len(frames),'unique_frames':len(set(hashes)),'duplicate_frames':len(frames)-len(set(hashes)),'first_sizes':[len(f) for f in frames[:8]]}

while True:
    status={'updated_at':datetime.now(timezone.utc).isoformat(),'state':'checking'}
    try:
        live=get_json('/api/cctv/live-state')
        status['latest_capture']=live.get('latest_capture')
        status['connection']=(live.get('camera') or {}).get('connection')
        status['stream_sample']=sample_stream()
        latest=status.get('latest_capture') or {}
        sample=status['stream_sample']
        age=float(latest.get('age_seconds') or 999)
        ok=(age <= 2.0 and sample.get('frames',0) >= 3 and sample.get('unique_frames',0) >= max(1, sample.get('frames',0)-1))
        status['state']='ok' if ok else 'degraded'
        status['blockers']=[] if ok else ['stream_stale_or_repeating_or_empty']
    except Exception as exc:
        status['state']='error'; status['error']=f'{type(exc).__name__}: {exc}'; status['blockers']=['stream_unreachable']
    OUT.parent.mkdir(parents=True,exist_ok=True)
    tmp=OUT.with_suffix('.json.tmp'); tmp.write_text(json.dumps(status,ensure_ascii=False,indent=2)+'\n',encoding='utf-8'); tmp.replace(OUT)
    print(json.dumps(status,ensure_ascii=False), flush=True)
    time.sleep(10)
