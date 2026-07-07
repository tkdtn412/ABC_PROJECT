"""
도로 CCTV 실시간 정체 단계 분류 데모 (독립 실행)
================================================
- 입력(--source): HLS(.m3u8) URL | 로컬 영상 파일 | 웹캠 index(0,1,...)
- CNN      : YOLOv8n 으로 차량 검출 (car/bus/truck/motorcycle) -> "밀도"
- OpenCV   : VideoCapture(입력) + Farneback optical flow(평균 이동속도) + 오버레이/저장
- 판정     : 밀도 + 속도 규칙으로 원활 / 서행 / 정체 3단계 (이동평균으로 안정화)
- 출력     : 실시간 화면 표시 + (옵션) mp4 저장 + N초마다 JSON 이벤트 콘솔 출력

이 데모는 메인 관제 시스템과 분리된 독립 실행이지만,
입력으로 실제 대시보드가 쓰는 CCTV 의 HLS(.m3u8) URL 을 그대로 넣을 수 있다.

실행 예:
    python congestion_demo.py --source "https://xxx/cctv.m3u8"
    python congestion_demo.py --source road.mp4 --save out.mp4
    python congestion_demo.py --source 0            # 웹캠
"""
import argparse
import collections
import json
import time

import cv2
import numpy as np

# COCO 클래스 id -> 차량 종류 (YOLOv8 기본 가중치는 COCO 학습)
VEHICLE_CLASSES = {2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}

LEVELS = ["원활", "서행", "정체"]
LEVEL_COLOR = {  # BGR
    "원활": (80, 200, 90),
    "서행": (0, 190, 255),
    "정체": (60, 60, 235),
}


def parse_args():
    p = argparse.ArgumentParser(description="도로 CCTV 정체 단계 분류 데모")
    p.add_argument("--source", required=True,
                   help="HLS(.m3u8) URL / 영상파일 경로 / 웹캠 index(예: 0)")
    p.add_argument("--model", default="yolov8n.pt",
                   help="YOLO 가중치 (기본 yolov8n.pt, 첫 실행 시 자동 다운로드)")
    p.add_argument("--conf", type=float, default=0.35, help="검출 신뢰도 임계값")
    p.add_argument("--proc-width", type=int, default=960,
                   help="처리용 프레임 폭(픽셀). 작을수록 빠름")
    p.add_argument("--save", default="", help="결과 저장 mp4 경로(비우면 저장 안 함)")
    p.add_argument("--no-show", action="store_true", help="화면 표시 끄기(서버/헤드리스)")
    p.add_argument("--event-interval", type=float, default=5.0,
                   help="JSON 이벤트를 콘솔에 출력하는 주기(초)")
    p.add_argument("--smooth", type=int, default=15,
                   help="이동평균 창 크기(프레임). 클수록 판정이 안정적")
    # --- 정체 판정 임계값 (장면에 맞게 보정) ---
    p.add_argument("--cnt-mid", type=float, default=6, help="서행으로 볼 최소 차량 수")
    p.add_argument("--cnt-high", type=float, default=12, help="정체로 볼 최소 차량 수")
    p.add_argument("--spd-slow", type=float, default=0.6,
                   help="이 속도(픽셀/프레임) 이하이면 느린 흐름으로 간주")
    return p.parse_args()


def open_capture(source):
    """--source 를 웹캠 index 또는 URL/파일로 해석해 VideoCapture 를 연다."""
    if source.isdigit():
        cap = cv2.VideoCapture(int(source))
    else:
        # HLS/RTSP/파일 모두 동일하게 처리 (opencv-python 은 FFMPEG 백엔드 포함)
        cap = cv2.VideoCapture(source, cv2.CAP_FFMPEG)
    return cap


def classify(count, speed, args):
    """차량 수(밀도) + 평균 이동속도 -> 3단계 정체 등급.

    직관: '차 많고(밀도 높음) + 느리다(속도 낮음)' => 정체.
    실제 교통공학의 서비스수준(LOS) 정의와 같은 방향이라 설명이 된다.
    """
    slow = speed <= args.spd_slow
    if count >= args.cnt_high and slow:
        return "정체"
    if count >= args.cnt_high:            # 차는 많지만 아직 흐름 있음
        return "서행"
    if count >= args.cnt_mid and slow:
        return "서행"
    return "원활"


def mean_flow_speed(prev_gray, gray):
    """두 프레임 사이 Farneback optical flow 의 평균 이동 크기(픽셀/프레임)."""
    flow = cv2.calcOpticalFlowFarneback(
        prev_gray, gray, None,
        pyr_scale=0.5, levels=3, winsize=15,
        iterations=3, poly_n=5, poly_sigma=1.2, flags=0)
    mag = np.sqrt(flow[..., 0] ** 2 + flow[..., 1] ** 2)
    return float(mag.mean())


def draw_overlay(frame, boxes, level, count, speed, fps):
    for (x1, y1, x2, y2, name) in boxes:
        cv2.rectangle(frame, (x1, y1), (x2, y2), (230, 180, 60), 2)
    color = LEVEL_COLOR[level]
    h, w = frame.shape[:2]
    # 상단 배지
    cv2.rectangle(frame, (0, 0), (w, 46), (30, 30, 30), -1)
    cv2.putText(frame, f"[{level}]", (12, 33),
                cv2.FONT_HERSHEY_SIMPLEX, 1.0, color, 3, cv2.LINE_AA)
    info = f"vehicles={count}  speed={speed:.2f}px/f  {fps:.1f}fps"
    cv2.putText(frame, info, (170, 32),
                cv2.FONT_HERSHEY_SIMPLEX, 0.7, (230, 230, 230), 2, cv2.LINE_AA)
    return frame


def main():
    args = parse_args()

    # YOLO 로드 (첫 실행 시 가중치 자동 다운로드)
    try:
        from ultralytics import YOLO
    except ImportError:
        raise SystemExit("ultralytics 가 없습니다.  pip install -r requirements.txt")
    print(f"[load] YOLO model = {args.model}")
    model = YOLO(args.model)

    cap = open_capture(args.source)
    if not cap.isOpened():
        raise SystemExit(f"[error] 영상 소스를 열 수 없습니다: {args.source}\n"
                         f"        - HLS URL 이 만료됐거나, 네트워크/FFMPEG 문제일 수 있습니다.")

    writer = None
    prev_gray = None
    cnt_hist = collections.deque(maxlen=args.smooth)
    spd_hist = collections.deque(maxlen=args.smooth)

    frames, t0, fps = 0, time.time(), 0.0
    last_event = time.time()
    print("[run] q 또는 ESC 로 종료")

    while True:
        ok, frame = cap.read()
        if not ok or frame is None:
            print("[warn] 프레임 없음 -> 스트림 종료/끊김")
            break

        # 처리용으로 축소 (속도 확보)
        if args.proc_width and frame.shape[1] > args.proc_width:
            scale = args.proc_width / frame.shape[1]
            frame = cv2.resize(frame, (args.proc_width, int(frame.shape[0] * scale)))

        # 1) CNN 차량 검출
        res = model.predict(frame, conf=args.conf, verbose=False)[0]
        boxes = []
        for b in res.boxes:
            cls = int(b.cls[0])
            if cls in VEHICLE_CLASSES:
                x1, y1, x2, y2 = map(int, b.xyxy[0])
                boxes.append((x1, y1, x2, y2, VEHICLE_CLASSES[cls]))
        count = len(boxes)

        # 2) OpenCV optical flow 로 평균 이동속도
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        speed = mean_flow_speed(prev_gray, gray) if prev_gray is not None else 0.0
        prev_gray = gray

        # 3) 이동평균으로 안정화 후 판정
        cnt_hist.append(count)
        spd_hist.append(speed)
        avg_cnt = sum(cnt_hist) / len(cnt_hist)
        avg_spd = sum(spd_hist) / len(spd_hist)
        level = classify(avg_cnt, avg_spd, args)

        # fps 측정
        frames += 1
        if frames % 10 == 0:
            now = time.time()
            fps = 10 / (now - t0)
            t0 = now

        draw_overlay(frame, boxes, level, count, speed, fps)

        # 결과 저장
        if args.save:
            if writer is None:
                h, w = frame.shape[:2]
                writer = cv2.VideoWriter(
                    args.save, cv2.VideoWriter_fourcc(*"mp4v"), 20.0, (w, h))
            writer.write(frame)

        # N초마다 이벤트(JSON) 콘솔 출력 -> 나중에 대시보드 이벤트로 연결 가능
        if time.time() - last_event >= args.event_interval:
            last_event = time.time()
            print(json.dumps({
                "resource": "traffic-congestion",
                "level": level,
                "vehicle_count": round(avg_cnt, 1),
                "avg_speed_px": round(avg_spd, 2),
                "fps": round(fps, 1),
            }, ensure_ascii=False))

        if not args.no_show:
            cv2.imshow("congestion demo (q/ESC to quit)", frame)
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27):
                break

    cap.release()
    if writer is not None:
        writer.release()
    cv2.destroyAllWindows()
    print("[done]")


if __name__ == "__main__":
    main()
