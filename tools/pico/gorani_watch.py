"""
고라니(야생동물) 인식 → 피코 경고음 — 최소 실행 스크립트
========================================================

어느 컴퓨터에서든 이 파일 하나만 실행하면 됩니다. 와이파이/서버/터널 불필요.
노트북 웹캠으로 동물을 인식하면 USB로 연결된 피코(pico_main.py 실행 중)에
wildlife 알림을 보내 DFPlayer 경고음(mp3 랜덤 트랙) + LED를 울립니다.

준비 (새 컴퓨터에서 1회):
    pip install ultralytics opencv-python pyserial
    # 피코에는 tools/pico/pico_main.py 가 main.py 로 올라가 있어야 함 (Thonny/mpremote)

실행:
    python tools/pico/gorani_watch.py            # 기본 웹캠(0), 자동 포트 탐지
    python tools/pico/gorani_watch.py --show     # 감지 화면 보기
    python tools/pico/gorani_watch.py --camera 1 --port COM5 --conf 0.4
    python tools/pico/gorani_watch.py --test     # 카메라 없이 경고음 1회 테스트

참고:
- COCO 사전학습 모델에는 '고라니' 클래스가 없어 horse/dog/cow/sheep 등
  동물 클래스로 잡힙니다(프로젝트 실측: 야생동물류 94% 탐지).
- 커스텀 모델(best.pt)이 생기면 --model 로 교체하면 됩니다.
"""
import argparse
import json
import sys
import time

try:
    import serial
    import serial.tools.list_ports
except ImportError:
    sys.exit("pyserial 필요:  pip install pyserial")

# COCO 동물 클래스 (고라니는 이 중 하나로 잡힘: 주로 horse/dog/cow/sheep)
ANIMAL_CLASS_IDS = {14, 15, 16, 17, 18, 19, 20, 21, 22, 23}
# bird cat dog horse sheep cow elephant bear zebra giraffe

PICO_VID = 0x2E8A  # Raspberry Pi (MicroPython USB)

WILDLIFE_PAYLOAD = {
    "cmd": "alert",
    "kind": "wildlife",
    "line1": "WILDLIFE ALERT",
    "line2": "gorani",
    "lcd": True,
    "led": True,
    "buzzer": True,
    "buzzer_ms": 2500,
    "sound": True,
    "sound_ms": 2500,
    "sound_track": 0,   # 0 = 랜덤 트랙 (pico_main.py의 wildlife 랜덤 재생)
    "led_seconds": 5,
}


def find_pico_port():
    for p in serial.tools.list_ports.comports():
        if p.vid == PICO_VID:
            return p.device
    return None


def open_pico(port=None):
    port = port or find_pico_port()
    if not port:
        return None
    try:
        ser = serial.Serial(port, 115200, timeout=1, write_timeout=2)
        time.sleep(0.3)
        print(f"[피코] 연결됨: {port}")
        return ser
    except Exception as e:
        print(f"[피코] 연결 실패({port}): {e}")
        return None


def send_wildlife_alert(ser, label, conf):
    payload = dict(WILDLIFE_PAYLOAD)
    payload["line2"] = f"{label} {conf:.2f}"[:16]
    line = json.dumps(payload, separators=(",", ":")) + "\n"
    ser.write(line.encode("utf-8"))
    ser.flush()
    print(f"[알림] {label} ({conf:.2f}) -> 경고음 전송")


def main():
    ap = argparse.ArgumentParser(description="고라니 인식 → 피코 경고음")
    ap.add_argument("--camera", type=int, default=0, help="웹캠 번호 (기본 0)")
    ap.add_argument("--port", default=None, help="피코 COM 포트 (기본: 자동)")
    ap.add_argument("--conf", type=float, default=0.35, help="탐지 신뢰도 문턱")
    ap.add_argument("--cooldown", type=float, default=10.0, help="경고음 재발동 대기(초)")
    ap.add_argument("--model", default="yolo11n.pt", help="YOLO 모델 경로")
    ap.add_argument("--show", action="store_true", help="감지 화면 표시")
    ap.add_argument("--test", action="store_true", help="카메라 없이 경고음 1회 테스트")
    args = ap.parse_args()

    ser = open_pico(args.port)
    if not ser:
        sys.exit("피코를 찾지 못했습니다. USB 연결과 main.py(=pico_main.py) 업로드를 확인하세요.")

    if args.test:
        send_wildlife_alert(ser, "test", 1.0)
        for _ in range(6):
            resp = ser.readline().decode(errors="ignore").strip()
            if resp:
                print("[피코 응답]", resp)
        return

    try:
        import cv2
        from ultralytics import YOLO
    except ImportError:
        sys.exit("필요 패키지:  pip install ultralytics opencv-python")

    model = YOLO(args.model)
    names = model.names
    cap = cv2.VideoCapture(args.camera)
    if not cap.isOpened():
        sys.exit(f"웹캠 {args.camera}을 열 수 없습니다. --camera 번호를 바꿔보세요.")

    print("[시작] 동물 감지 대기 중... (Ctrl+C 종료)")
    last_alert = 0.0
    frame_i = 0
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                time.sleep(0.1)
                continue
            frame_i += 1
            if frame_i % 3:  # 3프레임에 1번만 추론 (CPU 부담 감소)
                continue

            results = model.predict(frame, conf=args.conf, verbose=False)
            hit = None
            for b in results[0].boxes:
                cls = int(b.cls[0])
                if cls in ANIMAL_CLASS_IDS:
                    c = float(b.conf[0])
                    if hit is None or c > hit[1]:
                        hit = (names.get(cls, str(cls)), c)

            if hit and time.time() - last_alert >= args.cooldown:
                try:
                    send_wildlife_alert(ser, hit[0], hit[1])
                except Exception as e:
                    print(f"[피코] 전송 실패, 재연결 시도: {e}")
                    try:
                        ser.close()
                    except Exception:
                        pass
                    ser = open_pico(args.port) or ser
                last_alert = time.time()

            if args.show:
                cv2.imshow("gorani_watch", results[0].plot())
                if cv2.waitKey(1) & 0xFF == ord("q"):
                    break
    except KeyboardInterrupt:
        print("\n[종료]")
    finally:
        cap.release()
        if args.show:
            cv2.destroyAllWindows()
        ser.close()


if __name__ == "__main__":
    main()
