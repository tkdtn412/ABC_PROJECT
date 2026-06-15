#!/usr/bin/env python3
"""Evaluate open-vocabulary object detection models on target road-hazard images.

This is for offline/model-selection evaluation, not default live CCTV streaming.
It can detect target labels missing from COCO, such as "deer".
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODEL_ID = "google/owlvit-base-patch32"
DEFAULT_LABELS = ["deer", "wild animal", "pothole", "road damage", "fallen object", "stopped car", "truck", "person"]


def _norm_box(box: list[float], width: int, height: int) -> list[float]:
    x1, y1, x2, y2 = box
    return [
        round(max(0.0, min(1.0, x1 / max(1, width))), 3),
        round(max(0.0, min(1.0, y1 / max(1, height))), 3),
        round(max(0.0, min(1.0, (x2 - x1) / max(1, width))), 3),
        round(max(0.0, min(1.0, (y2 - y1) / max(1, height))), 3),
    ]


def _area(box: list[float]) -> float:
    return max(0.0, box[2]) * max(0.0, box[3])


def _iou(left: list[float], right: list[float]) -> float:
    lx1, ly1, lw, lh = left
    rx1, ry1, rw, rh = right
    lx2, ly2 = lx1 + lw, ly1 + lh
    rx2, ry2 = rx1 + rw, ry1 + rh
    ix1, iy1 = max(lx1, rx1), max(ly1, ry1)
    ix2, iy2 = min(lx2, rx2), min(ly2, ry2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    union = _area(left) + _area(right) - inter
    return 0.0 if union <= 0 else inter / union


def _nms(detections: list[dict[str, Any]], iou_threshold: float = 0.75) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for detection in sorted(detections, key=lambda item: item["confidence"], reverse=True):
        if any(
            detection["label"] == existing["label"]
            and _iou(detection["bbox_norm"], existing["bbox_norm"]) >= iou_threshold
            for existing in kept
        ):
            continue
        kept.append(detection)
    return kept


def _draw(image: Image.Image, detections: list[dict[str, Any]], out_path: Path) -> None:
    canvas = image.convert("RGB").copy()
    draw = ImageDraw.Draw(canvas)
    width, height = canvas.size
    for detection in detections:
        x, y, w, h = detection["bbox_norm"]
        x1, y1, x2, y2 = int(x * width), int(y * height), int((x + w) * width), int((y + h) * height)
        draw.rectangle((x1, y1, x2, y2), outline=(167, 139, 250), width=3)
        label = f"{detection['label']} {int(detection['confidence'] * 100)}%"
        text_w = max(100, int(len(label) * 8))
        draw.rectangle((x1, max(0, y1 - 24), x1 + text_w, y1), fill=(167, 139, 250))
        draw.text((x1 + 4, max(0, y1 - 21)), label, fill=(255, 255, 255))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, "JPEG", quality=92)


def evaluate_image(image_path: Path, labels: list[str], model_id: str, threshold: float, out_dir: Path) -> dict[str, Any]:
    import torch
    from transformers import AutoModelForZeroShotObjectDetection, AutoProcessor

    image = Image.open(image_path).convert("RGB")
    width, height = image.size
    load_start = time.perf_counter()
    processor = AutoProcessor.from_pretrained(model_id)
    model = AutoModelForZeroShotObjectDetection.from_pretrained(model_id)
    load_seconds = time.perf_counter() - load_start
    inputs = processor(text=[labels], images=image, return_tensors="pt")
    infer_start = time.perf_counter()
    with torch.no_grad():
        outputs = model(**inputs)
    infer_seconds = time.perf_counter() - infer_start
    result = processor.post_process_grounded_object_detection(outputs, threshold=threshold, target_sizes=[(height, width)])[0]
    detections: list[dict[str, Any]] = []
    for score, label_id, box in zip(result["scores"], result["labels"], result["boxes"]):
        label = labels[int(label_id)]
        detections.append({
            "label": label,
            "confidence": round(float(score), 3),
            "bbox_norm": _norm_box([float(x) for x in box.tolist()], width, height),
        })
    detections = _nms(detections)
    annotated = out_dir / f"{image_path.stem}__open_vocab__annotated.jpg"
    _draw(image, detections, annotated)
    return {
        "image": str(image_path),
        "model_id": model_id,
        "labels": labels,
        "threshold": threshold,
        "load_seconds": round(load_seconds, 3),
        "inference_seconds": round(infer_seconds, 3),
        "annotated_image": str(annotated),
        "detections": detections,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate open-vocabulary target detection on one image")
    parser.add_argument("image", type=Path, help="Image to evaluate")
    parser.add_argument("--labels", default=",".join(DEFAULT_LABELS), help="Comma-separated text labels")
    parser.add_argument("--model-id", default=DEFAULT_MODEL_ID)
    parser.add_argument("--threshold", type=float, default=0.10)
    parser.add_argument("--out-dir", type=Path, default=PROJECT_ROOT / "data" / "generated_detection_tests")
    args = parser.parse_args()
    labels = [label.strip() for label in args.labels.split(",") if label.strip()]
    result = evaluate_image(args.image, labels, args.model_id, args.threshold, args.out_dir)
    out_json = args.out_dir / f"{args.image.stem}__open_vocab__summary.json"
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(out_json)
    print("detections", len(result["detections"]), "infer_seconds", result["inference_seconds"])
    for detection in result["detections"]:
        print(detection["label"], detection["confidence"], detection["bbox_norm"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
