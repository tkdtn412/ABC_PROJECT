#!/usr/bin/env python3
"""ABC ROAD CCTV GPU overlay worker.

Runs on the GPU server when approved. It receives JPEG frames from the camera
notebook sender, performs the analysis/overlay step, and forwards the processed
overlay packet to the CPU dashboard. It never writes raw video to disk.
"""
import argparse
import base64
import http.client
import json
import os
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

raw_video_storage_enabled = False

try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore
except Exception:  # pragma: no cover - optional runtime acceleration
    cv2 = None
    np = None

try:
    from ultralytics import YOLO  # type: ignore
except Exception:  # pragma: no cover - optional approved GPU runtime
    YOLO = None

MODEL = None
MODEL_STATUS = 'not_loaded_until_gpu_open'
# Project target events are road anomalies: accident scene, pothole, obstacle,
# wild animal appearance/carcass, and other road-inside hazards. Generic COCO
# labels are mapped conservatively to those operator event types; pothole/carcass
# need a custom model to be detected directly.
# ── COCO(현재 모델) 라벨 그룹 ──
ANIMAL_LABELS = {'bird','cat','dog','horse','sheep','cow','elephant','bear','zebra','giraffe'}
OBSTACLE_LABELS = {'backpack','umbrella','handbag','tie','suitcase','frisbee','skis','snowboard','sports ball','kite','baseball bat','baseball glove','skateboard','surfboard','tennis racket','bottle','wine glass','cup','fork','knife','spoon','bowl','chair','couch','potted plant','bed','dining table'}
VEHICLE_LABELS = {'car','truck','bus','motorcycle','bicycle'}
PEDESTRIAN_LABELS = {'person'}   # 사람은 '차량'이 아니라 '보행자'로 분리(정지-사고 로직에서도 제외)
# ── 커스텀 학습 대상 라벨 (현재 COCO 모델은 미출력. 학습된 모델 로드 시 코드 수정 없이 자동 반영되도록 미리 taxonomy에 포함) ──
CUSTOM_LABEL_EVENT = {
    'pothole':'pothole','road_damage':'road_damage','crack':'road_damage','road_crack':'road_damage',
    'debris':'obstacle','road_debris':'obstacle','fallen_object':'obstacle','tire':'obstacle','cargo':'obstacle','pallet':'obstacle','rock':'obstacle',
    'traffic_cone':'construction','cone':'construction','construction':'construction','road_work':'construction',
    'water_deer':'animal_appearance','roe_deer':'animal_appearance','deer':'animal_appearance','wild_boar':'animal_appearance','boar':'animal_appearance','raccoon_dog':'animal_appearance','wild_animal':'animal_appearance',
    'roadkill':'animal_dead','carcass':'animal_dead','dead_animal':'animal_dead',
    'damaged_vehicle':'accident','accident_vehicle':'accident','crashed_vehicle':'accident','crash':'accident','collision':'accident','overturned_vehicle':'accident','rollover':'accident',
}
# 라벨 → 프로젝트 이벤트 유형 통합 매핑(단일 소스)
LABEL_EVENT_MAP = {}
LABEL_EVENT_MAP.update({l:'pedestrian' for l in PEDESTRIAN_LABELS})
LABEL_EVENT_MAP.update({l:'vehicle' for l in VEHICLE_LABELS})
LABEL_EVENT_MAP.update({l:'animal_appearance' for l in ANIMAL_LABELS})
LABEL_EVENT_MAP.update({l:'obstacle' for l in OBSTACLE_LABELS})
LABEL_EVENT_MAP.update(CUSTOM_LABEL_EVENT)
ACCIDENT_CONTEXT_LABELS = VEHICLE_LABELS | PEDESTRIAN_LABELS   # 하위호환용 이름 유지
# 허용 라벨: COCO 매핑분 + 커스텀 라벨 전부(그 외 COCO 잡객체는 필터). 커스텀 모델 라벨이 걸러지지 않도록 포함.
ROAD_LABEL_ALLOWLIST = set(LABEL_EVENT_MAP)
# 이벤트 유형 → 한글 표시
_EVENT_KO = {
    'pedestrian':'보행자','vehicle':'차량','accident':'사고 의심',
    'animal_appearance':'야생동물','animal_dead':'로드킬(사체)',
    'pothole':'포트홀','road_damage':'도로 파손',
    'obstacle':'장애물 의심','construction':'공사/라바콘','other':'기타 이상객체',
}
# ── YOLO-World 프롬프트 → (표준 라벨, 한국어 그룹). 넓게 탐지 · 대분류 표시 ──
WORLD_MAP = {
    # 야생동물 (여러 종 → 하나)
    'wild animal': ('wild_animal', '야생동물'),
    'deer': ('wild_animal', '야생동물'),
    'wild boar': ('wild_animal', '야생동물'),
    'dog': ('wild_animal', '야생동물'),
    'cat': ('wild_animal', '야생동물'),
    'bird': ('wild_animal', '야생동물'),
    # 사고차량 (여러 표현 → 하나)
    'crashed car': ('damaged_vehicle', '사고차량'),
    'overturned car': ('damaged_vehicle', '사고차량'),
    'damaged car': ('damaged_vehicle', '사고차량'),
    'car accident': ('damaged_vehicle', '사고차량'),
    # 낙하물 (여러 물건 → 하나)
    'debris on road': ('debris', '낙하물'),
    'tire on road': ('debris', '낙하물'),
    'cardboard box on road': ('debris', '낙하물'),
    'fallen object on road': ('debris', '낙하물'),
    'trash on road': ('debris', '낙하물'),
    # 포트홀
    'pothole': ('pothole', '포트홀'),
    'road damage': ('road_damage', '포트홀'),
    'hole in road': ('pothole', '포트홀'),
}
FRAME_PROCESS_SEMAPHORE = threading.BoundedSemaphore(int(os.getenv('GPU_FRAME_PROCESS_CONCURRENCY', '1')))

# ── 정지 판정: 이동 중인 차량·사람은 정상 통행이므로 이벤트가 아니다 ──
# 같은 자리(IoU 기준)에 STOPPED_EVENT_SECONDS 이상 머무는 경우에만 이벤트 대상.
STOPPED_EVENT_SECONDS = float(os.getenv('STOPPED_EVENT_SECONDS', '10'))
STATIONARY_TRACKS = {}
STATIONARY_LOCK = threading.Lock()

# ── 이벤트 지속(persistence) 요건: 단발성 오탐 차단 ──
# 이벤트 후보(비차량: 동물·장애물·노면결함 등)는 같은 객체가 EVENT_MIN_PERSIST_SECONDS 이상 +
# EVENT_MIN_PERSIST_HITS 프레임 이상 '연속 감지'될 때만 이벤트로 인정. 표시(박스)는 항상.
EVENT_MIN_PERSIST_SECONDS = float(os.getenv('EVENT_MIN_PERSIST_SECONDS', '2.0'))
EVENT_MIN_PERSIST_HITS = int(os.getenv('EVENT_MIN_PERSIST_HITS', '3'))
EVENT_TRACKS = {}
EVENT_TRACK_LOCK = threading.Lock()

# 팟이 영상을 브라우저로 직접 서빙: 카메라별 최신 번인 프레임(bytes) 보관 → /stream/overlay.mjpg
LATEST_OVERLAY_BY_CAMERA = {}
_OVERLAY_FRAME_LOCK = threading.Lock()
# 수신 순서 시퀀스: 병렬 처리로 프레임 순서가 뒤바뀌어도 오래된 프레임이 최신을 덮지 않게(뒤섞임 방지)
_RECV_SEQ = {}
_RECV_SEQ_LOCK = threading.Lock()
def next_recv_seq(camera_id):
    with _RECV_SEQ_LOCK:
        n = _RECV_SEQ.get(camera_id, 0) + 1
        _RECV_SEQ[camera_id] = n
        return n


def _parse_analysis_roi(spec):
    """'camera_id=x,y x,y x,y|camera_id=...' (0~1 정규화 폴리곤) → {cid: [(x,y),...]}.

    주행차로만 사고 감시 대상으로 한정한다: ROI가 지정된 카메라는 폴리곤 밖
    (갓길 주차, 이면도로, 교차로 신호 대기열)의 정지 차량을 이벤트에서 제외.
    """
    result = {}
    for part in str(spec or '').split('|'):
        cid, _, pts = part.strip().partition('=')
        if not cid or not pts:
            continue
        poly = []
        for pair in pts.split():
            try:
                x, y = pair.split(',')
                poly.append((float(x), float(y)))
            except ValueError:
                continue
        if len(poly) >= 3:
            result[cid.strip()] = poly
    return result


ANALYSIS_ROI = _parse_analysis_roi(os.getenv('ANALYSIS_ROI', ''))


def _point_in_poly(x, y, poly):
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi + 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def _iou(a, b):
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / union if union > 0 else 0.0


def _center(b):
    return ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)


def stationary_seconds(camera_id, bbox, label):
    """이 박스가 실제로 같은 자리에 정지해 있은 시간.

    원근 소실점에서 서로 다른 차량이 같은 픽셀을 통과하면 IoU만으로는 '한 대 정지'로
    오인된다. 그래서 (1) IoU 매칭에 더해 중심 이동이 박스 대각선의 일정 비율을 넘으면
    같은 트랙으로 보지 않고, (2) 최초 관측 위치에서 누적으로 벗어나면 트랙을 리셋한다.
    """
    now = time.time()
    cx, cy = _center(bbox)
    diag = max(20.0, ((bbox[2] - bbox[0]) ** 2 + (bbox[3] - bbox[1]) ** 2) ** 0.5)
    with STATIONARY_LOCK:
        tracks = STATIONARY_TRACKS.setdefault(str(camera_id), [])
        best, best_score = None, 0.0
        for t in tracks:
            if t['label'] != label:
                continue
            overlap = _iou(t['bbox'], bbox)
            tcx, tcy = _center(t['bbox'])
            move = ((cx - tcx) ** 2 + (cy - tcy) ** 2) ** 0.5
            # 겹치더라도 중심이 박스 절반 이상 이동했으면 다른 차량(통과)으로 간주
            if overlap >= 0.5 and move <= diag * 0.35 and overlap > best_score:
                best, best_score = t, overlap
        if best is not None:
            # 최초 위치에서 누적 이동이 크면 '이동 중' — 트랙 리셋
            fx, fy = best['first_center']
            drift = ((cx - fx) ** 2 + (cy - fy) ** 2) ** 0.5
            if drift > diag * 0.4:
                best['first'] = now
                best['first_center'] = (cx, cy)
                best['event_fired'] = False
            best['bbox'] = bbox
            best['last'] = now
            duration = now - best['first']
            track = best
        else:
            track = {'bbox': bbox, 'label': label, 'first': now, 'last': now,
                     'first_center': (cx, cy), 'event_fired': False}
            tracks.append(track)
            duration = 0.0
        tracks[:] = [t for t in tracks if now - t['last'] < 20.0][-80:]
    return duration, track


def detection_persistence(camera_id, bbox, label):
    """이벤트 후보의 '연속 감지 지속시간'과 누적 히트. 단발성 오탐 차단용.

    프레임 간 IoU 또는 근접(중심 이동 ≤ 대각선*0.6)으로 같은 객체를 이어보고,
    최초 관측 이후 경과초와 누적 프레임수를 반환. 이동 객체도 이어지도록 IoU를
    느슨하게(≥0.3) 본다. stationary_seconds와 달리 '움직여도 계속 보이면' 누적된다.
    """
    now = time.time()
    cx, cy = _center(bbox)
    diag = max(20.0, ((bbox[2] - bbox[0]) ** 2 + (bbox[3] - bbox[1]) ** 2) ** 0.5)
    with EVENT_TRACK_LOCK:
        tracks = EVENT_TRACKS.setdefault(str(camera_id), [])
        best, best_score = None, -1.0
        for t in tracks:
            if t['label'] != label:
                continue
            overlap = _iou(t['bbox'], bbox)
            tcx, tcy = _center(t['bbox'])
            move = ((cx - tcx) ** 2 + (cy - tcy) ** 2) ** 0.5
            if (overlap >= 0.3 or move <= diag * 0.6) and overlap > best_score:
                best, best_score = t, overlap
        if best is not None:
            best['bbox'] = bbox
            best['last'] = now
            best['hits'] = best.get('hits', 1) + 1
            track = best
        else:
            track = {'bbox': bbox, 'label': label, 'first': now, 'last': now, 'hits': 1}
            tracks.append(track)
        # 5초 이상 안 보이면 트랙 종료(연속성 끊김) — 재등장 시 새 트랙으로 다시 지속 누적
        tracks[:] = [t for t in tracks if now - t['last'] < 5.0][-120:]
        return now - track['first'], track['hits']


def _project_event_type(label):
    return LABEL_EVENT_MAP.get(str(label), 'other')


def _project_display_label(label):
    return _EVENT_KO.get(_project_event_type(label), '기타 이상객체')


HLS_STATS = {}


class CpuForwarder:
    """Keep-alive parallel packet forwarder to the CPU dashboard.

    Forwarding must never sit inside the GPU inference critical section: a
    per-request TLS handshake over a cross-continent link caps the pipeline at
    a few FPS. Each worker thread owns one persistent connection and the queue
    drops the oldest packet when full, so analysis keeps pace with the camera.
    """

    def __init__(self, forward_url, token='', workers=4, timeout=5.0):
        self.forward_url = forward_url
        self.token = token
        self.workers = max(1, int(workers))
        self.timeout = float(timeout)
        self.pending = queue.Queue(maxsize=self.workers * 2)
        self.sent = 0
        self.dropped = 0
        self.last_error = ''
        parts = urllib.parse.urlsplit(forward_url) if forward_url else None
        self._secure = bool(parts and parts.scheme == 'https')
        self._host = parts.hostname if parts else ''
        self._port = (parts.port or (443 if self._secure else 80)) if parts else 0
        self._path = (parts.path + ('?' + parts.query if parts.query else '')) if parts else ''
        self._started = False

    def _connect(self):
        cls = http.client.HTTPSConnection if self._secure else http.client.HTTPConnection
        return cls(self._host, self._port, timeout=max(self.timeout, 3.0))

    def start(self):
        if self.forward_url and not self._started:
            self._started = True
            for _ in range(self.workers):
                threading.Thread(target=self._run, daemon=True).start()

    def submit(self, packet):
        if not self.forward_url:
            return {'queued': False, 'reason': 'forward_url_not_configured'}
        self.start()
        try:
            self.pending.put_nowait(packet)
        except queue.Full:
            try:
                self.pending.get_nowait()
                self.dropped += 1
            except queue.Empty:
                pass
            try:
                self.pending.put_nowait(packet)
            except queue.Full:
                self.dropped += 1
        return {'queued': True}

    def _run(self):
        conn = None
        headers = {'Content-Type': 'application/json; charset=utf-8', 'Connection': 'keep-alive'}
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        while True:
            packet = self.pending.get()
            body = json.dumps(packet, ensure_ascii=False).encode('utf-8')
            for _attempt in range(2):
                try:
                    if conn is None:
                        conn = self._connect()
                    conn.request('POST', self._path, body=body, headers=headers)
                    res = conn.getresponse()
                    res.read()
                    self.sent += 1
                    break
                except Exception as exc:
                    try:
                        if conn is not None:
                            conn.close()
                    except Exception:
                        pass
                    conn = None
                    self.last_error = str(exc)[:200]

    def stats(self):
        return {'sent': self.sent, 'dropped': self.dropped, 'queue_size': self.pending.qsize(), 'last_error': self.last_error, 'workers': self.workers}


def _process_camera_frame_background(frame_packet, gpu_node_id, forwarder):
    try:
        process_camera_frame(frame_packet, gpu_node_id, forwarder.submit)
    except Exception as exc:
        print(f'background frame processing failed: {exc}', flush=True)
    finally:
        try:
            FRAME_PROCESS_SEMAPHORE.release()
        except Exception:
            pass


def _now_ms() -> int:
    return int(time.time() * 1000)


def _safe_text(value, limit=160):
    return str(value or '').strip()[:limit]


def _load_model():
    global MODEL, MODEL_STATUS
    if MODEL is not None or YOLO is None:
        return MODEL
    model_path = os.getenv('YOLO_MODEL_PATH', 'yolo11n.pt')
    try:
        MODEL = YOLO(model_path)
        _wc = os.getenv('YOLO_WORLD_CLASSES', '').strip()
        if _wc:
            MODEL.set_classes([c.strip() for c in _wc.split(',') if c.strip()])
        MODEL_STATUS = 'loaded'
    except Exception as exc:
        MODEL_STATUS = f'load_failed:{str(exc)[:120]}'
        MODEL = None
    return MODEL


def _select_yolo_device():
    requested = os.getenv('YOLO_DEVICE', 'auto').strip().lower()
    if requested and requested != 'auto':
        return requested
    try:
        import torch  # type: ignore
        return '0' if torch.cuda.is_available() else 'cpu'
    except Exception:
        return 'cpu'


def _road_obstacle_candidates(frame):
    """Conservative local fallback for road-obstruction scenes (pallets/cardboard/debris)."""
    if cv2 is None or np is None or frame is None:
        return []
    height, width = frame.shape[:2]
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    road_roi = np.zeros((height, width), np.uint8)
    polygon = np.array([
        [0, int(height * 0.18)],
        [int(width * 0.74), int(height * 0.18)],
        [int(width * 0.64), height],
        [0, height],
    ], np.int32)
    cv2.fillPoly(road_roi, [polygon], 255)
    cardboard_or_wood = cv2.inRange(hsv, np.array([5, 12, 55]), np.array([38, 190, 235]))
    mask = cv2.bitwise_and(cardboard_or_wood, road_roi)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (13, 13)), iterations=2)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)), iterations=1)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    rects = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        area = float(cv2.contourArea(contour))
        if area < float(os.getenv('OBSTACLE_HEURISTIC_MIN_AREA', '5000')) or w < 50 or h < 40:
            continue
        if w * h > width * height * 0.22:
            continue
        rects.append([x, y, x + w, y + h, area])
    # Merge nearby cardboard/pallet pieces into a single obstruction cluster.
    changed = True
    while changed:
        changed = False
        merged = []
        used = [False] * len(rects)
        for idx, rect in enumerate(rects):
            if used[idx]:
                continue
            x1, y1, x2, y2, area = rect
            used[idx] = True
            for jdx, other in enumerate(rects):
                if used[jdx]:
                    continue
                ox1, oy1, ox2, oy2, oarea = other
                if not (x2 + 35 < ox1 or ox2 + 35 < x1 or y2 + 35 < oy1 or oy2 + 35 < y1):
                    x1, y1, x2, y2 = min(x1, ox1), min(y1, oy1), max(x2, ox2), max(y2, oy2)
                    area += oarea
                    used[jdx] = True
                    changed = True
            merged.append([x1, y1, x2, y2, area])
        rects = merged
    detections = []
    for x1, y1, x2, y2, area in rects:
        detections.append({
            'label': 'road_obstacle_candidate',
            'display_label': '도로 장애물 후보',
            'project_event_type': 'obstacle',
            'confidence': 0.55,
            'bbox_xyxy': [int(x1), int(y1), int(x2), int(y2)],
            'source': 'color_shape_heuristic',
            'candidate_area': round(float(area), 1),
        })
    return detections


def _event_color(event_type):
    # BGR — 사고 빨강 / 차량 초록 / 보행자 파랑 / 동물·로드킬 주황 / 노면결함 보라 / 공사 주황 / 장애물·기타 노랑
    if event_type in ('accident', 'accident_candidate'):
        return (60, 53, 224)
    if event_type == 'vehicle':
        return (110, 196, 49)
    if event_type == 'pedestrian':
        return (232, 158, 42)
    if event_type in ('animal_appearance', 'animal_dead'):
        return (26, 140, 255)
    if event_type in ('pothole', 'road_damage'):
        return (200, 60, 180)
    if event_type == 'construction':
        return (0, 140, 255)
    return (58, 177, 245)


def _draw_detection(frame, detection):
    x1, y1, x2, y2 = [int(v) for v in detection.get('bbox_xyxy', [0, 0, 0, 0])]
    event_type = detection.get('project_event_type') or _project_event_type(str(detection.get('label', '')))
    color = _event_color(event_type)
    thick = 3 if event_type in ('accident', 'accident_candidate') else 2
    cv2.rectangle(frame, (x1, y1), (x2, y2), color, thick)
    text = f"{detection.get('display_label') or detection.get('label')} {float(detection.get('confidence', 0)):.2f}"
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
    ly = max(th + 4, y1 - 4)
    cv2.rectangle(frame, (x1, ly - th - 4), (x1 + tw + 6, ly + 2), color, -1)
    cv2.putText(frame, text, (x1 + 3, ly - 2), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (20, 20, 20), 1, cv2.LINE_AA)


def _analyze_and_overlay(jpeg_base64, camera_id, frame_id, gpu_node_id, frame=None, draw_overlay=True):
    """Return (overlay_jpeg_base64, analysis) without storing raw video.

    frame(ndarray)이 주어지면 JPEG 디코딩을 건너뛴다 — GPU가 직접 수신한 HLS
    프레임을 재인코딩 없이 분석하기 위한 고속 경로.
    """
    analysis = {'detections': [], 'model_status': MODEL_STATUS, 'overlay_generated': False}
    if frame is None and not jpeg_base64:
        return '', analysis
    if cv2 is None or np is None:
        return jpeg_base64, analysis
    try:
        if frame is None:
            raw = base64.b64decode(jpeg_base64, validate=False)
            arr = np.frombuffer(raw, dtype=np.uint8)
            frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None:
            return jpeg_base64, analysis
        model = _load_model()
        detections = []
        model_status = MODEL_STATUS
        if model is not None:
            try:
                results = model.predict(frame, imgsz=int(os.getenv('YOLO_IMGSZ', '640')), conf=float(os.getenv('YOLO_CONF', '0.35')), verbose=False, device=_select_yolo_device())
                names = getattr(results[0], 'names', {}) if results else {}
                boxes = getattr(results[0], 'boxes', None) if results else None
                if boxes is not None:
                    for box in boxes:
                        cls_id = int(box.cls[0].item())
                        label = str(names.get(cls_id, cls_id))
                        _world = bool(os.getenv('YOLO_WORLD_CLASSES', '').strip())
                        _ko = None
                        if _world:
                            _canon, _ko = WORLD_MAP.get(label, (None, None))
                            if _canon is None:
                                continue
                            label = _canon
                        if label not in ROAD_LABEL_ALLOWLIST:
                            continue
                        conf = float(box.conf[0].item())
                        x1, y1, x2, y2 = [int(v) for v in box.xyxy[0].tolist()]
                        event_type = _project_event_type(label)
                        display_label = _ko if _ko else _project_display_label(label)
                        det = {'label': label, 'display_label': display_label, 'project_event_type': event_type, 'confidence': round(conf, 3), 'bbox_xyxy': [x1, y1, x2, y2], 'source': 'yolo', 'event_eligible': True}
                        # ROI·크기 게이트는 모든 유형 공통 (관제구역 밖·원거리 오인 제외)
                        fh, fw = frame.shape[:2]
                        roi = ANALYSIS_ROI.get(str(camera_id))
                        in_roi = True if roi is None else _point_in_poly(((x1 + x2) / 2.0) / fw, min(1.0, y2 / fh), roi)
                        big_enough = (y2 - y1) / float(fh) >= float(os.getenv('MIN_STATIONARY_BOX_RATIO', '0.08'))
                        det['in_analysis_roi'] = in_roi
                        det['near_field'] = big_enough
                        if event_type == 'vehicle':
                            # 차량은 '차량'으로만 표시, 이벤트 아님(기본).
                            det['display_label'] = '차량'
                            det['event_eligible'] = False
                            # 정지차량→'사고 의심' 휴리스틱은 단순정차·갓길주차 오탐이 커서 기본 비활성(일단 제거).
                            # 코드는 보존 — 향후 커스텀 모델의 실제 파손/사고차량(taxonomy의 'accident')으로 대체.
                            # 재활성: ACCIDENT_HEURISTIC_ENABLED=1 (+ 카메라별 주행차로 ANALYSIS_ROI 지정 권장).
                            if os.getenv('ACCIDENT_HEURISTIC_ENABLED', '0') == '1':
                                duration, track = stationary_seconds(camera_id, [x1, y1, x2, y2], label)
                                det['stationary_seconds'] = round(duration, 1)
                                stopped = duration >= STOPPED_EVENT_SECONDS and big_enough and in_roi
                                if stopped:
                                    det['project_event_type'] = 'accident'
                                    det['display_label'] = f'사고 의심 (정지 {int(duration)}초)'
                                    if track.get('event_fired'):
                                        det['event_eligible'] = False    # 같은 사고 차량 이벤트 1회만
                                    else:
                                        track['event_fired'] = True
                                        det['event_eligible'] = True
                        else:
                            # 비차량(보행자·동물·장애물·노면결함·공사): 관제구역 내 + 근거리 + '연속 감지 지속' 시에만 이벤트.
                            # 표시(박스)는 항상. ※포트홀/도로파손은 커스텀 모델 통합 시 정적·소형 특성에 맞게
                            #   near_field 게이트 재검토 필요(현 COCO 모델은 미출력).
                            if not in_roi or not big_enough:
                                det['event_eligible'] = False
                            else:
                                # 지속 요건: 같은 객체가 EVENT_MIN_PERSIST_SECONDS + EVENT_MIN_PERSIST_HITS 이상
                                # 연속 감지돼야 이벤트(단발 오탐 차단). 미달이면 표시만 하고 이벤트는 아님.
                                persist_secs, persist_hits = detection_persistence(camera_id, [x1, y1, x2, y2], label)
                                det['persist_seconds'] = round(persist_secs, 1)
                                det['persist_hits'] = persist_hits
                                if persist_secs < EVENT_MIN_PERSIST_SECONDS or persist_hits < EVENT_MIN_PERSIST_HITS:
                                    det['event_eligible'] = False
                        detections.append(det)
                model_status = MODEL_STATUS
            except Exception as exc:
                model_status = f'analysis_failed:{str(exc)[:120]}'
        if not detections and os.getenv('OBSTACLE_HEURISTIC_ENABLED', '1') == '1':
            detections = _road_obstacle_candidates(frame)
            if detections and (model_status == 'loaded' or model_status.startswith('analysis_failed')):
                model_status = f'{model_status};heuristic_obstacle_candidates'
        analysis_only = {'detections': detections, 'model_status': model_status, 'overlay_generated': False}
        if not draw_overlay:
            # (센더 debug 등 특수 경로에서만) 오버레이 미생성
            return '', analysis_only
        # 번인(burn-in): 분석·박스를 프레임에 직접 새겨 재송출 → 영상·박스 동일 프레임(싱크 0)
        for detection in detections:
            _draw_detection(frame, detection)
        max_width = int(os.getenv('OVERLAY_MAX_WIDTH', '960'))
        if max_width > 0 and frame.shape[1] > max_width:
            scale = max_width / float(frame.shape[1])
            frame = cv2.resize(frame, (max_width, max(1, int(frame.shape[0] * scale))), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(os.getenv('OVERLAY_JPEG_QUALITY', '70'))])
        analysis = {'detections': detections, 'model_status': model_status, 'overlay_generated': bool(ok), 'filtered_to_project_road_anomalies': True, 'target_event_types': ['accident_candidate','pothole_requires_custom_model','animal_appearance','animal_dead_requires_custom_model','obstacle','other']}
        if ok:
            return base64.b64encode(bytes(buf)).decode('ascii'), analysis
    except Exception as exc:
        analysis['model_status'] = f'analysis_failed:{str(exc)[:120]}'
        return jpeg_base64, analysis
    return jpeg_base64, analysis


def build_passthrough_packet(frame_packet, gpu_node_id):
    camera_id = _safe_text(frame_packet.get('camera_id'), 120)
    frame_id = _safe_text(frame_packet.get('frame_id') or f"frame-{_now_ms()}", 120)
    source_node_id = _safe_text(frame_packet.get('source_node_id'), 120)
    jpeg_base64 = str(frame_packet.get('jpeg_base64') or '')
    metrics = dict(frame_packet.get('metrics') or {})
    return {
        'camera_id': camera_id,
        'frame_id': frame_id,
        'source_node_id': source_node_id,
        'gpu_node_id': _safe_text(gpu_node_id, 120),
        'overlay_jpeg_base64': jpeg_base64,
        'analysis': {'detections': [], 'model_status': MODEL_STATUS, 'overlay_generated': False, 'passthrough_live_frame': True},
        'metrics': metrics,
        'raw_video_storage_enabled': raw_video_storage_enabled,
        'processed_at_epoch_ms': _now_ms(),
    }


def build_overlay_packet(frame_packet, gpu_node_id):
    camera_id = _safe_text(frame_packet.get('camera_id'), 120)
    frame_id = _safe_text(frame_packet.get('frame_id') or f"frame-{_now_ms()}", 120)
    source_node_id = _safe_text(frame_packet.get('source_node_id'), 120)
    jpeg_base64 = str(frame_packet.get('jpeg_base64') or '')
    metrics = dict(frame_packet.get('metrics') or {})
    frame_nd = frame_packet.pop('_frame', None)
    # WORKER_DRAW_OVERLAY=0(좌표 오버레이 모드): 번인·JPEG인코딩·서빙 생략 → 분석+좌표만 전송(초경량, 과부하 방지)
    _do_draw = os.getenv('WORKER_DRAW_OVERLAY', '1') == '1'
    overlay_jpeg_base64, analysis = _analyze_and_overlay(jpeg_base64, camera_id, frame_id, gpu_node_id, frame=frame_nd, draw_overlay=_do_draw)
    return {
        'camera_id': camera_id,
        'frame_id': frame_id,
        'source_node_id': source_node_id,
        'gpu_node_id': _safe_text(gpu_node_id, 120),
        'overlay_jpeg_base64': overlay_jpeg_base64,
        'analysis': analysis,
        'metrics': metrics,
        'raw_video_storage_enabled': raw_video_storage_enabled,
        'processed_at_epoch_ms': _now_ms(),
    }


def forward_to_cpu_dashboard(packet, forward_url, token='', timeout=5):
    body = json.dumps(packet, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(forward_url, data=body, method='POST')
    req.add_header('Content-Type', 'application/json; charset=utf-8')
    if token:
        req.add_header('Authorization', f'Bearer {token}')
    with urllib.request.urlopen(req, timeout=timeout) as res:
        data = res.read().decode('utf-8')
    try:
        return json.loads(data)
    except json.JSONDecodeError:
        return {'ok': True, 'status_text': data[:200]}


def default_webrtc_forward_url(forward_url):
    text = _safe_text(forward_url, 500)
    if text.endswith('/api/pipeline/overlay-ingest'):
        return text.rsplit('/api/pipeline/overlay-ingest', 1)[0] + '/api/pipeline/webrtc-overlay-session'
    return text


def process_camera_frame(frame_packet, gpu_node_id, forwarder):
    packet = build_overlay_packet(frame_packet, gpu_node_id)
    # 팟이 브라우저로 영상 직접 서빙 → 카메라별 최신 번인 프레임(bytes) 보관
    recv_seq = int(frame_packet.get('_recv_seq') or 0)
    enc = packet.get('overlay_jpeg_base64') or ''
    if enc:
        try:
            data = base64.b64decode(enc)
            cam = packet['camera_id']
            with _OVERLAY_FRAME_LOCK:
                cur = LATEST_OVERLAY_BY_CAMERA.get(cam)
                # 순서 가드: 이 프레임이 현재 저장분보다 최신일 때만 반영(늦게 온 오래된 프레임 무시)
                if (cur is None) or (recv_seq == 0) or (recv_seq >= cur.get('seq', -1)):
                    LATEST_OVERLAY_BY_CAMERA[cam] = {'data': data, 'ts': _now_ms(), 'seq': recv_seq}
        except Exception:
            pass
    # CPU로는 메타데이터만(프레임 제외) 전송 → 2vCPU CPU 부하 최소화. FORWARD_INCLUDE_JPEG=1이면 프레임 포함(구버전 호환)
    if enc and os.getenv('FORWARD_INCLUDE_JPEG', '0') != '1':
        fwd = dict(packet); fwd['overlay_jpeg_base64'] = ''
        result = forwarder(fwd)
    else:
        result = forwarder(packet)
    return {
        'processed': True,
        'forward_result': result,
        'raw_video_storage_enabled': raw_video_storage_enabled,
        'packet': packet,
    }


def hls_pull_loop(camera_id, hls_url, fps_target, gpu_node_id, forwarder):
    """세종 공개 HLS를 GPU가 직접 수신해 목표 fps로 분석한다 (원본 미저장)."""
    if cv2 is None:
        print(f'hls[{camera_id}]: opencv unavailable, loop disabled', flush=True)
        return
    stats = HLS_STATS.setdefault(camera_id, {'url_configured': True, 'frames_read': 0, 'analyzed': 0, 'dropped_gpu_busy': 0, 'paced_skips': 0, 'analyzed_fps': 0.0, 'read_fps': 0.0, 'process_every': 1, 'reconnects': 0, 'target_fps': float(fps_target)})
    # HLS는 세그먼트 단위 버스트로 도착하므로 벽시계 페이싱은 버스트를 통째로 버린다.
    # 대신 수신 fps를 10초 창으로 재서 프레임 수 기반으로 솎아낸다(목표 30이면 보통 전량 분석).
    seq = 0
    window_start = time.time()
    window_analyzed = 0
    window_read = 0
    process_every = 1
    while True:
        cap = cv2.VideoCapture(hls_url)
        if not cap.isOpened():
            stats['reconnects'] += 1
            print(f'hls[{camera_id}]: open failed, retry in 5s', flush=True)
            time.sleep(5)
            continue
        print(f'hls[{camera_id}]: stream opened, target {fps_target}fps', flush=True)
        # 로컬 파일/비라이브 소스(테스트 영상 등)는 최대속도로 읽혀 몇 배속 재생 + GPU 과점유가 됨.
        # → 원본 fps로 읽기를 페이싱해 실시간 재생. HLS/RTSP 라이브는 기존대로(버스트 수신).
        _is_live = str(hls_url).lower().startswith(('http://', 'https://', 'rtsp://', 'rtmp://'))
        try:
            _native_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        except Exception:
            _native_fps = 0.0
        _pace = (1.0 / _native_fps) if ((not _is_live) and _native_fps > 0) else 0.0
        _last_read = 0.0
        while True:
            if _pace > 0:
                _dt = time.time() - _last_read
                if _dt < _pace:
                    time.sleep(_pace - _dt)
                _last_read = time.time()
            ok, frame = cap.read()
            if not ok:
                break
            stats['frames_read'] += 1
            window_read += 1
            now = time.time()
            seq += 1
            if process_every > 1 and (seq % process_every) != 0:
                stats['paced_skips'] += 1
                continue
            if not FRAME_PROCESS_SEMAPHORE.acquire(blocking=False):
                stats['dropped_gpu_busy'] += 1
                continue
            max_w = int(os.getenv('HLS_ANALYSIS_WIDTH', '960'))
            if max_w > 0 and frame.shape[1] > max_w:
                scale = max_w / float(frame.shape[1])
                frame = cv2.resize(frame, (max_w, max(1, int(frame.shape[0] * scale))), interpolation=cv2.INTER_AREA)
            packet = {
                'camera_id': str(camera_id),
                'frame_id': f'hls-{camera_id}-{seq}',
                '_recv_seq': seq,
                'source_node_id': 'gpu-hls-pull',
                'jpeg_base64': '',
                '_frame': frame,
                'metrics': {'width': int(frame.shape[1]), 'height': int(frame.shape[0]), 'source': 'hls_pull'},
            }
            _process_camera_frame_background(packet, gpu_node_id, forwarder)
            stats['analyzed'] += 1
            window_analyzed += 1
            if now - window_start >= 10.0:
                elapsed = now - window_start
                stats['analyzed_fps'] = round(window_analyzed / elapsed, 1)
                stats['read_fps'] = round(window_read / elapsed, 1)
                process_every = max(1, int(round(stats['read_fps'] / max(float(fps_target), 1.0))))
                stats['process_every'] = process_every
                print(f"hls[{camera_id}]: read {stats['read_fps']}fps analyzed {stats['analyzed_fps']}fps every={process_every} gpu_busy_drops={stats['dropped_gpu_busy']}", flush=True)
                window_start = now
                window_analyzed = 0
                window_read = 0
        cap.release()
        stats['reconnects'] += 1
        print(f'hls[{camera_id}]: stream ended, reconnecting', flush=True)
        time.sleep(2)


def build_webrtc_overlay_session(offer, gpu_node_id):
    room_id = _safe_text(offer.get('room_id') or offer.get('webrtc_room_id') or offer.get('camera_id') or f"room-{_now_ms()}", 120)
    camera_id = _safe_text(offer.get('camera_id') or offer.get('source_ref') or room_id, 120)
    source_node_id = _safe_text(offer.get('source_node_id') or offer.get('node_id') or 'camera-sender', 120)
    return {
        'transport': 'webrtc',
        'camera_id': camera_id,
        'room_id': room_id,
        'source_node_id': source_node_id,
        'gpu_node_id': _safe_text(gpu_node_id, 120),
        'camera_to_gpu_endpoint': '/api/webrtc/camera-offer',
        'dashboard_transport': 'webrtc',
        'dashboard_view_url': f'webrtc://{room_id}/overlay',
        'answer': {
            'type': 'answer',
            'sdp': 'v=0\\n# placeholder until aiortc model runtime is enabled on approved GPU server',
        },
        'analysis': {
            'detections': [],
            'model_status': 'not_loaded_until_gpu_open',
            'overlay_generated': False,
        },
        'metrics': dict(offer.get('metrics') or {'target_width': 1920, 'target_height': 1080, 'target_fps': 30}),
        'raw_video_storage_enabled': raw_video_storage_enabled,
        'processed_at_epoch_ms': _now_ms(),
    }


def process_webrtc_offer(offer, gpu_node_id, forwarder):
    session = build_webrtc_overlay_session(offer, gpu_node_id)
    result = forwarder(session)
    return {
        'accepted': True,
        'transport': 'webrtc',
        'forward_result': result,
        'raw_video_storage_enabled': raw_video_storage_enabled,
        'session': session,
    }


class Handler(BaseHTTPRequestHandler):
    gpu_node_id = 'gpu-node'
    cpu_forward_url = ''
    cpu_webrtc_forward_url = ''
    cpu_token = ''

    def log_message(self, format, *args):
        print(format % args)

    def _send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        _p = urllib.parse.urlparse(self.path)
        if _p.path == '/stream/overlay.mjpg':
            self._serve_overlay_mjpeg(_p); return
        self._send_json({
            'service': 'abc_gpu_overlay_worker',
            'transport_primary': 'webrtc',
            'debug_fallback': 'mjpeg',
            'gpu_node_id': self.gpu_node_id,
            'cpu_forward_url_configured': bool(self.cpu_forward_url),
            'camera_to_gpu_endpoint': '/api/webrtc/camera-offer',
            'legacy_jpeg_endpoint': '/api/gpu/frame',
            'hls_sources': HLS_STATS,
            'cpu_forward': (self.forwarder.stats() if getattr(self, 'forwarder', None) else {}),
            'raw_video_storage_enabled': raw_video_storage_enabled,
        })

    def _serve_overlay_mjpeg(self, parsed):
        """카메라별 최신 번인 프레임을 multipart MJPEG로 브라우저에 직접 서빙."""
        cam = (urllib.parse.parse_qs(parsed.query).get('camera_id') or [''])[0]
        boundary = 'abcframe'
        try:
            self.send_response(200)
            self.send_header('Content-Type', f'multipart/x-mixed-replace; boundary={boundary}')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
        except Exception:
            return
        last_ts = -1
        idle = 0
        while True:
            data = None
            with _OVERLAY_FRAME_LOCK:
                e = LATEST_OVERLAY_BY_CAMERA.get(cam)
                if e and e['ts'] != last_ts:
                    data = e['data']; last_ts = e['ts']
            if data is not None:
                idle = 0
                try:
                    self.wfile.write((f'--{boundary}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(data)}\r\n\r\n').encode('ascii'))
                    self.wfile.write(data)
                    self.wfile.write(b'\r\n')
                except Exception:
                    return
            else:
                idle += 1
                if idle > 3000:  # ~90초 무프레임 → 연결 종료
                    return
            time.sleep(0.03)  # 최대 ~30fps

    def do_POST(self):
        if self.path == '/api/webrtc/camera-offer':
            try:
                raw = self.rfile.read(int(self.headers.get('Content-Length', '0'))).decode('utf-8')
                offer = json.loads(raw or '{}')
            except Exception as exc:
                self._send_json({'error': 'invalid_json', 'transport': 'webrtc', 'detail': str(exc), 'raw_video_storage_enabled': False}, 400)
                return
            if not self.cpu_forward_url:
                self._send_json({'error': 'cpu_forward_url_not_configured', 'transport': 'webrtc', 'raw_video_storage_enabled': False}, 503)
                return
            try:
                result = process_webrtc_offer(
                    offer,
                    self.gpu_node_id,
                    lambda session: forward_to_cpu_dashboard(session, self.cpu_webrtc_forward_url or default_webrtc_forward_url(self.cpu_forward_url), self.cpu_token),
                )
                self._send_json(result)
            except urllib.error.URLError as exc:
                self._send_json({'error': 'cpu_forward_failed', 'transport': 'webrtc', 'detail': str(exc), 'raw_video_storage_enabled': False}, 502)
            return
        if self.path != '/api/gpu/frame':
            self._send_json({'error': 'not_found'}, 404)
            return
        try:
            raw = self.rfile.read(int(self.headers.get('Content-Length', '0'))).decode('utf-8')
            frame_packet = json.loads(raw or '{}')
        except Exception as exc:
            self._send_json({'error': 'invalid_json', 'detail': str(exc), 'raw_video_storage_enabled': False}, 400)
            return
        # 수신 순서 부여(뒤섞임 방지) — 병렬 push여도 수신순으로 최신 판별
        frame_packet['_recv_seq'] = next_recv_seq(str(frame_packet.get('camera_id') or ''))
        if not self.cpu_forward_url:
            self._send_json({'error': 'cpu_forward_url_not_configured', 'raw_video_storage_enabled': False}, 503)
            return
        if not FRAME_PROCESS_SEMAPHORE.acquire(blocking=False):
            threading.Thread(
                target=lambda: self.forwarder.submit(build_passthrough_packet(frame_packet, self.gpu_node_id)),
                daemon=True,
            ).start()
            self._send_json({
                'accepted': True,
                'reason': 'gpu_busy_passthrough_live_frame',
                'queued_for_processing': False,
                'raw_video_storage_enabled': raw_video_storage_enabled,
            }, 202)
            return
        threading.Thread(
            target=_process_camera_frame_background,
            args=(frame_packet, self.gpu_node_id, self.forwarder),
            daemon=True,
        ).start()
        self._send_json({
            'accepted': True,
            'queued_for_processing': True,
            'frame_id': frame_packet.get('frame_id'),
            'camera_id': frame_packet.get('camera_id'),
            'model_status': MODEL_STATUS,
            'raw_video_storage_enabled': raw_video_storage_enabled,
        }, 202)


def main():
    ap = argparse.ArgumentParser(description='ABC ROAD CCTV GPU overlay worker')
    ap.add_argument('--host', default='0.0.0.0')
    ap.add_argument('--port', type=int, default=8775)
    ap.add_argument('--gpu-node-id', default=os.getenv('GPU_NODE_ID', 'gpu-node'))
    ap.add_argument('--cpu-forward-url', default=os.getenv('GPU_WEBRTC_CPU_FORWARD_URL', os.getenv('GPU_OVERLAY_FORWARD_URL', '')))
    ap.add_argument('--cpu-webrtc-forward-url', default=os.getenv('GPU_WEBRTC_SESSION_FORWARD_URL', ''))
    ap.add_argument('--cpu-token', default=os.getenv('CPU_PIPELINE_INGEST_TOKEN', ''))
    ap.add_argument('--hls-source', action='append', default=None, help='camera_id=HLS_URL (repeatable) — GPU pulls and analyzes directly')
    ap.add_argument('--hls-fps', type=float, default=float(os.getenv('HLS_ANALYSIS_FPS', '30')), help='target analysis fps per HLS source')
    ap.add_argument('--forward-workers', type=int, default=int(os.getenv('CPU_FORWARD_WORKERS', '4')))
    args = ap.parse_args()
    Handler.gpu_node_id = args.gpu_node_id
    Handler.cpu_forward_url = args.cpu_forward_url
    Handler.cpu_webrtc_forward_url = args.cpu_webrtc_forward_url or default_webrtc_forward_url(args.cpu_forward_url)
    Handler.cpu_token = args.cpu_token
    Handler.forwarder = CpuForwarder(args.cpu_forward_url, args.cpu_token, workers=args.forward_workers)
    _load_model()
    print(f'model status: {MODEL_STATUS} device: {_select_yolo_device()}', flush=True)
    for spec in (args.hls_source or []):
        camera_id, _, url = str(spec).partition('=')
        if not camera_id or not url:
            print(f'invalid --hls-source (camera_id=URL expected): {spec}', flush=True)
            continue
        threading.Thread(target=hls_pull_loop, args=(camera_id.strip(), url.strip(), args.hls_fps, args.gpu_node_id, Handler.forwarder), daemon=True).start()
    print(f'abc_gpu_overlay_worker.py serving http://{args.host}:{args.port}/api/gpu/frame')
    print('raw video storage: disabled')
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == '__main__':
    main()
