#!/usr/bin/env python3
"""Capture live CCTV frames every N seconds and compare model/overlay outputs.

This is a local-only diagnostic script. It stores sampled JPEG frames, same-frame
model detections, live API detections, rendered overlay JPEGs, and a JSON summary.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from vision_demo.model_inference import ModelConfig, draw_detections_on_jpeg, infer_detections_from_jpeg


@dataclass
class SampleResult:
    index: int
    captured_at: str
    frame_path: str
    overlay_path: str
    model_detections: list[dict[str, Any]]
    live_payload: dict[str, Any]
    error: str | None = None


def fetch_one_mjpeg_frame(url: str, timeout: float = 8.0) -> bytes:
    completed = subprocess.run(
        ["curl", "-fsS", "--max-time", str(timeout), url],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=timeout + 2,
    )
    # curl exits 28 on max-time for endless MJPEG streams; stdout still contains frames.
    buffer = completed.stdout
    start = buffer.find(b"\xff\xd8")
    end = buffer.find(b"\xff\xd9", start + 2 if start >= 0 else 0)
    if start >= 0 and end >= 0:
        return buffer[start:end + 2]
    next_start = buffer.find(b"\xff\xd8", start + 2 if start >= 0 else 0)
    if start >= 0 and next_start > start:
        frame = buffer[start:next_start]
        if not frame.endswith(b"\xff\xd9"):
            frame += b"\xff\xd9"
        return frame
    if completed.returncode not in (0, 28):
        raise RuntimeError(completed.stderr.decode("utf-8", errors="replace")[:300])
    raise RuntimeError("no JPEG frame found in MJPEG stream")


def fetch_json(url: str, timeout: float = 5.0) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", errors="replace"))


def parse_class_names(value: str | None) -> tuple[str, ...] | None:
    if not value:
        return None
    path = Path(value)
    if path.is_file():
        names: list[tuple[int, str]] = []
        in_names = False
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.rstrip()
            if line.strip() == "names:":
                in_names = True
                continue
            if not in_names or ":" not in line:
                continue
            left, right = line.strip().split(":", 1)
            if left.isdigit():
                names.append((int(left), right.strip().strip('"\'')))
        if names:
            return tuple(name for _idx, name in sorted(names))
    return tuple(name.strip() for name in value.split(",") if name.strip())


def detection_score(detection: dict[str, Any]) -> str:
    return f"{detection.get('hazard_type')}:{detection.get('model_class')}:{detection.get('confidence')}"


def summarize(samples: list[SampleResult], elapsed_sec: float) -> dict[str, Any]:
    ok = [sample for sample in samples if sample.error is None]
    direct_counts = [len(sample.model_detections) for sample in ok]
    live_counts = [len(sample.live_payload.get("detections") or []) for sample in ok]
    inference_ms = [float(((sample.live_payload.get("detector") or {}).get("inference_ms") or 0)) for sample in ok]
    detection_fps = [float(((sample.live_payload.get("detector") or {}).get("detection_fps") or 0)) for sample in ok]
    stream_fps = [float(((sample.live_payload.get("stream") or {}).get("stream_fps") or 0)) for sample in ok]
    output_fps = [float(((sample.live_payload.get("stream") or {}).get("output_fps") or 0)) for sample in ok]
    detector_age_ms = [float(((sample.live_payload.get("detector") or {}).get("updated_age_ms") or 999999)) for sample in ok]
    fresh_count = sum(1 for sample in ok if sample.live_payload.get("fresh") is True)
    same_frameish_count = 0
    frame_deltas: list[int] = []
    for sample in ok:
        stream_id = sample.live_payload.get("stream_frame_id")
        detector_id = sample.live_payload.get("detector_frame_id")
        if isinstance(stream_id, int) and isinstance(detector_id, int):
            delta = abs(stream_id - detector_id)
            frame_deltas.append(delta)
            if delta <= 20:
                same_frameish_count += 1
    hazard_counts: dict[str, int] = {}
    class_counts: dict[str, int] = {}
    for sample in ok:
        for det in sample.model_detections:
            hazard = str(det.get("hazard_type", "unknown"))
            model_class = str(det.get("model_class", "unknown"))
            hazard_counts[hazard] = hazard_counts.get(hazard, 0) + 1
            class_counts[model_class] = class_counts.get(model_class, 0) + 1
    def stats(values: list[float]) -> dict[str, float]:
        clean = [v for v in values if v >= 0]
        if not clean:
            return {"avg": 0.0, "min": 0.0, "max": 0.0}
        return {"avg": round(statistics.fmean(clean), 3), "min": round(min(clean), 3), "max": round(max(clean), 3)}
    return {
        "schema_version": "cctv-10min-analysis.v1",
        "elapsed_sec": round(elapsed_sec, 2),
        "sample_count": len(samples),
        "ok_sample_count": len(ok),
        "error_count": len(samples) - len(ok),
        "fresh_count": fresh_count,
        "fresh_ratio": round(fresh_count / max(1, len(ok)), 3),
        "same_frameish_count_delta_lte_20": same_frameish_count,
        "frame_delta_stats": stats([float(v) for v in frame_deltas]),
        "direct_detection_count_stats": stats([float(v) for v in direct_counts]),
        "live_detection_count_stats": stats([float(v) for v in live_counts]),
        "stream_fps_stats": stats(stream_fps),
        "output_fps_stats": stats(output_fps),
        "detector_fps_stats": stats(detection_fps),
        "inference_ms_stats": stats(inference_ms),
        "detector_age_ms_stats": stats(detector_age_ms),
        "hazard_counts_same_frame_model": hazard_counts,
        "model_class_counts_same_frame_model": class_counts,
        "samples": [sample.__dict__ for sample in samples],
    }


def build_contact_sheet(image_paths: list[Path], output_path: Path, cols: int = 5, thumb_width: int = 320) -> None:
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]
    except Exception:
        return
    thumbs = []
    for path in image_paths:
        img = cv2.imread(str(path))
        if img is None:
            continue
        h, w = img.shape[:2]
        scale = thumb_width / max(1, w)
        thumb = cv2.resize(img, (thumb_width, max(1, int(h * scale))))
        thumbs.append(thumb)
    if not thumbs:
        return
    max_h = max(t.shape[0] for t in thumbs)
    padded = []
    for t in thumbs:
        if t.shape[0] < max_h:
            pad = np.zeros((max_h - t.shape[0], t.shape[1], 3), dtype=t.dtype)
            t = np.vstack([t, pad])
        padded.append(t)
    rows = []
    for i in range(0, len(padded), cols):
        row = padded[i:i + cols]
        if len(row) < cols:
            row.extend([np.zeros_like(padded[0]) for _ in range(cols - len(row))])
        rows.append(np.hstack(row))
    sheet = np.vstack(rows)
    cv2.imwrite(str(output_path), sheet)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stream-url", default="http://127.0.0.1:9510/api/v1/cctv-stream")
    parser.add_argument("--live-url", default="http://127.0.0.1:9510/api/v1/live-detections")
    parser.add_argument("--model-path", default="runs/cpu_road_hazard/combined_20k_balanced_candidate30_img320_b1_from_candidate10/weights/best.onnx")
    parser.add_argument("--confidence", type=float, default=0.25)
    parser.add_argument("--input-size", type=int, default=320)
    parser.add_argument("--class-names", default="data/generated_aihub_yolo/road_hazard_combined_20k_balanced/dataset.yaml")
    parser.add_argument("--interval-sec", type=float, default=10.0)
    parser.add_argument("--duration-sec", type=float, default=600.0)
    parser.add_argument("--output-dir", default="logs/cctv_10min_analysis")
    args = parser.parse_args()

    out = Path(args.output_dir) / time.strftime("%Y%m%d_%H%M%S")
    frames = out / "frames"
    overlays = out / "overlays"
    json_dir = out / "json"
    frames.mkdir(parents=True, exist_ok=True)
    overlays.mkdir(parents=True, exist_ok=True)
    json_dir.mkdir(parents=True, exist_ok=True)

    config = ModelConfig(Path(args.model_path), confidence_threshold=args.confidence, input_size=args.input_size, class_names=parse_class_names(args.class_names))
    sample_count = int(args.duration_sec // args.interval_sec)
    samples: list[SampleResult] = []
    start = time.monotonic()
    for index in range(sample_count):
        target_time = start + index * args.interval_sec
        if index > 0:
            time.sleep(max(0.0, target_time - time.monotonic()))
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        frame_path = frames / f"sample_{index:03d}.jpg"
        overlay_path = overlays / f"sample_{index:03d}_overlay.jpg"
        try:
            frame = fetch_one_mjpeg_frame(args.stream_url, timeout=2.0)
            frame_path.write_bytes(frame)
            model_detections = infer_detections_from_jpeg(frame, config)
            overlay = draw_detections_on_jpeg(frame, model_detections)
            overlay_path.write_bytes(overlay)
            live_payload = fetch_json(args.live_url)
            (json_dir / f"sample_{index:03d}_live.json").write_text(json.dumps(live_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            (json_dir / f"sample_{index:03d}_direct.json").write_text(json.dumps(model_detections, ensure_ascii=False, indent=2), encoding="utf-8")
            samples.append(SampleResult(index, stamp, str(frame_path), str(overlay_path), model_detections, live_payload))
            print(f"sample={index:03d} ok direct={len(model_detections)} live={len(live_payload.get('detections') or [])} fresh={live_payload.get('fresh')} detector_fps={(live_payload.get('detector') or {}).get('detection_fps')}", flush=True)
        except Exception as exc:  # noqa: BLE001
            samples.append(SampleResult(index, stamp, str(frame_path), str(overlay_path), [], {}, type(exc).__name__ + ": " + str(exc)))
            print(f"sample={index:03d} error={type(exc).__name__}: {exc}", flush=True)

    elapsed = time.monotonic() - start
    summary = summarize(samples, elapsed)
    summary_path = out / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    build_contact_sheet(sorted(overlays.glob("*.jpg"))[:20], out / "overlay_contact_sheet_first20.jpg")
    build_contact_sheet(sorted(frames.glob("*.jpg"))[:20], out / "frame_contact_sheet_first20.jpg")
    print("SUMMARY_PATH", summary_path)
    print(json.dumps({k: v for k, v in summary.items() if k != "samples"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
