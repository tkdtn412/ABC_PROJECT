#!/usr/bin/env python3
import argparse
import json
import sys
import time


def list_ports():
    try:
        from serial.tools import list_ports
    except Exception as exc:
        print(f"pyserial is required: {exc}", file=sys.stderr)
        return []
    return list(list_ports.comports())


def payload_for(kind):
    if kind == "wildlife":
        return {
            "cmd": "alert",
            "kind": "wildlife",
            "line1": "WILDLIFE ALERT",
            "line2": "wild animal",
            "lcd": True,
            "led": True,
            "buzzer": True,
            "buzzer_ms": 2500,
            "sound": True,
            "sound_ms": 2500,
            "sound_track": 0,
            "led_seconds": 5,
        }
    if kind == "pothole":
        return {
            "cmd": "alert",
            "kind": "pothole",
            "line1": "POTHOLE DETECTED",
            "line2": "road hazard",
            "lcd": True,
            "led": False,
            "buzzer": False,
            "buzzer_ms": 0,
            "sound": False,
            "sound_ms": 0,
            "sound_track": 3,
            "led_seconds": 0,
        }
    return {
        "cmd": "alert",
        "kind": "trash",
        "line1": "TRASH DETECTED",
        "line2": "road debris",
        "lcd": True,
        "led": True,
        "buzzer": True,
        "buzzer_ms": 2500,
        "sound": True,
        "sound_ms": 2500,
        "sound_track": 0,
        "led_seconds": 5,
    }


def main():
    parser = argparse.ArgumentParser(description="Send a test alert to the Pico LCD/LED/sound bridge.")
    parser.add_argument("--port", help="Pico serial port, e.g. COM3")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--kind", choices=["trash", "pothole", "wildlife"], default="trash")
    parser.add_argument("--list", action="store_true", help="List serial ports and exit")
    args = parser.parse_args()

    if args.list or not args.port:
        for port in list_ports():
            print(f"{port.device}\t{port.description}")
        if not args.port:
            return 0 if args.list else 2

    try:
        import serial
    except Exception as exc:
        print(f"pyserial is required: {exc}", file=sys.stderr)
        return 2

    with serial.Serial(args.port, args.baud, timeout=1, write_timeout=2) as ser:
        time.sleep(0.2)
        line = json.dumps(payload_for(args.kind), separators=(",", ":")) + "\n"
        ser.write(line.encode("utf-8"))
        ser.flush()
    print(f"sent {args.kind} alert to {args.port}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
