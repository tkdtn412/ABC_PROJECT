#!/usr/bin/env python3
"""ABC ROAD CCTV GPU overlay worker.

Runs on the GPU server when approved. It receives JPEG frames from the camera
notebook sender, performs the analysis/overlay step, and forwards the processed
overlay packet to the CPU dashboard. It never writes raw video to disk.
"""
import argparse
import base64
import json
import os
import threading
import time
import urllib.error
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
ANIMAL_LABELS = {'bird','cat','dog','horse','sheep','cow','elephant','bear','zebra','giraffe'}
OBSTACLE_LABELS = {'backpack','umbrella','handbag','tie','suitcase','frisbee','skis','snowboard','sports ball','kite','baseball bat','baseball glove','skateboard','surfboard','tennis racket','bottle','wine glass','cup','fork','knife','spoon','bowl','chair','couch','potted plant','bed','dining table'}
ACCIDENT_CONTEXT_LABELS = {'person','car','truck','bus','motorcycle','bicycle'}
ROAD_LABEL_ALLOWLIST = ANIMAL_LABELS | OBSTACLE_LABELS | ACCIDENT_CONTEXT_LABELS
FRAME_PROCESS_SEMAPHORE = threading.BoundedSemaphore(int(os.getenv('GPU_FRAME_PROCESS_CONCURRENCY', '1')))


def _project_event_type(label):
    if label in ANIMAL_LABELS:
        return 'animal_appearance'
    if label in OBSTACLE_LABELS:
        return 'obstacle'
    if label in ACCIDENT_CONTEXT_LABELS:
        return 'accident_candidate'
    return 'other'


def _project_display_label(label):
    mapping={'animal_appearance':'야생동물 출몰 의심','obstacle':'장애물 의심','accident_candidate':'사고현장 후보','other':'기타 이상객체'}
    return mapping.get(_project_event_type(label),'기타 이상객체')


def _process_camera_frame_background(frame_packet, gpu_node_id, cpu_forward_url, cpu_token):
    try:
        process_camera_frame(
            frame_packet,
            gpu_node_id,
            lambda packet: forward_to_cpu_dashboard(packet, cpu_forward_url, cpu_token),
        )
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


def _draw_detection(frame, detection):
    x1, y1, x2, y2 = [int(v) for v in detection.get('bbox_xyxy', [0, 0, 0, 0])]
    event_type = detection.get('project_event_type') or _project_event_type(str(detection.get('label', '')))
    color = (0, 80, 255) if event_type == 'accident_candidate' else ((0, 0, 255) if event_type == 'animal_appearance' else (0, 180, 255))
    cv2.rectangle(frame, (x1, y1), (x2, y2), color, 3)
    text = f"{detection.get('display_label') or detection.get('label')} {float(detection.get('confidence', 0)):.2f}"
    cv2.putText(frame, text, (x1, max(24, y1 - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.75, color, 2, cv2.LINE_AA)


def _analyze_and_overlay(jpeg_base64, camera_id, frame_id, gpu_node_id):
    """Return (overlay_jpeg_base64, analysis) without storing raw video."""
    analysis = {'detections': [], 'model_status': MODEL_STATUS, 'overlay_generated': False}
    if not jpeg_base64:
        return '', analysis
    if cv2 is None or np is None:
        return jpeg_base64, analysis
    try:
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
                        if label not in ROAD_LABEL_ALLOWLIST:
                            continue
                        conf = float(box.conf[0].item())
                        x1, y1, x2, y2 = [int(v) for v in box.xyxy[0].tolist()]
                        event_type = _project_event_type(label)
                        display_label = _project_display_label(label)
                        detections.append({'label': label, 'display_label': display_label, 'project_event_type': event_type, 'confidence': round(conf, 3), 'bbox_xyxy': [x1, y1, x2, y2], 'source': 'yolo'})
                model_status = MODEL_STATUS
            except Exception as exc:
                model_status = f'analysis_failed:{str(exc)[:120]}'
        if not detections and os.getenv('OBSTACLE_HEURISTIC_ENABLED', '1') == '1':
            detections = _road_obstacle_candidates(frame)
            if detections and (model_status == 'loaded' or model_status.startswith('analysis_failed')):
                model_status = f'{model_status};heuristic_obstacle_candidates'
        for detection in detections:
            _draw_detection(frame, detection)
        label = f"ABC ROAD {camera_id} {frame_id} GPU:{gpu_node_id} detections:{len(detections)}"
        cv2.rectangle(frame, (12, 12), (min(frame.shape[1] - 1, 980), 58), (0, 0, 0), -1)
        cv2.putText(frame, label, (22, 45), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (57, 181, 255), 2, cv2.LINE_AA)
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
    overlay_jpeg_base64, analysis = _analyze_and_overlay(jpeg_base64, camera_id, frame_id, gpu_node_id)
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
    result = forwarder(packet)
    return {
        'processed': True,
        'forward_result': result,
        'raw_video_storage_enabled': raw_video_storage_enabled,
        'packet': packet,
    }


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
        self._send_json({
            'service': 'abc_gpu_overlay_worker',
            'transport_primary': 'webrtc',
            'debug_fallback': 'mjpeg',
            'gpu_node_id': self.gpu_node_id,
            'cpu_forward_url_configured': bool(self.cpu_forward_url),
            'camera_to_gpu_endpoint': '/api/webrtc/camera-offer',
            'legacy_jpeg_endpoint': '/api/gpu/frame',
            'raw_video_storage_enabled': raw_video_storage_enabled,
        })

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
        if not self.cpu_forward_url:
            self._send_json({'error': 'cpu_forward_url_not_configured', 'raw_video_storage_enabled': False}, 503)
            return
        if not FRAME_PROCESS_SEMAPHORE.acquire(blocking=False):
            threading.Thread(
                target=lambda: forward_to_cpu_dashboard(build_passthrough_packet(frame_packet, self.gpu_node_id), self.cpu_forward_url, self.cpu_token, timeout=1),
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
            args=(frame_packet, self.gpu_node_id, self.cpu_forward_url, self.cpu_token),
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
    args = ap.parse_args()
    Handler.gpu_node_id = args.gpu_node_id
    Handler.cpu_forward_url = args.cpu_forward_url
    Handler.cpu_webrtc_forward_url = args.cpu_webrtc_forward_url or default_webrtc_forward_url(args.cpu_forward_url)
    Handler.cpu_token = args.cpu_token
    print(f'abc_gpu_overlay_worker.py serving http://{args.host}:{args.port}/api/gpu/frame')
    print('raw video storage: disabled')
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == '__main__':
    main()
