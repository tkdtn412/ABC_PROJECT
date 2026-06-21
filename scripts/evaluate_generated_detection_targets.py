#!/usr/bin/env python3
"""Generate local synthetic road-hazard target images and run configured detectors.

This script does not publish raw private camera frames. It creates synthetic test
images under data/generated_detection_tests/ and evaluates the same local model
adapter used by the CCTV path.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from vision_demo.model_inference import ModelConfig, draw_detections_on_jpeg, infer_detections_from_jpeg

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = PROJECT_ROOT / "data" / "generated_detection_tests"
TARGETS = [
    "wild_animals_deer_crossing",
    "road_pothole",
    "fallen_object_boxes",
    "stopped_vehicle",
]


def _save_jpeg(image: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.convert("RGB").save(path, "JPEG", quality=92)


def _draw_road(draw: ImageDraw.ImageDraw, width: int, height: int) -> None:
    draw.rectangle((0, 0, width, height), fill=(135, 180, 215))
    draw.rectangle((0, int(height * 0.55), width, height), fill=(92, 92, 92))
    draw.polygon([(0, height), (width * 0.42, int(height * 0.55)), (width * 0.58, int(height * 0.55)), (width, height)], fill=(118, 118, 118))
    for x in range(-120, width + 120, 180):
        draw.line((x, int(height * 0.78), x + 100, int(height * 0.69)), fill=(235, 210, 80), width=5)
    draw.rectangle((0, int(height * 0.48), width, int(height * 0.56)), fill=(55, 120, 75))


def _draw_deer(draw: ImageDraw.ImageDraw, cx: int, cy: int, scale: float = 1.0) -> None:
    body = (90, 55, 32)
    dark = (35, 25, 18)
    w, h = int(90 * scale), int(34 * scale)
    draw.ellipse((cx - w // 2, cy - h // 2, cx + w // 2, cy + h // 2), fill=body)
    draw.ellipse((cx + int(38 * scale), cy - int(34 * scale), cx + int(66 * scale), cy - int(8 * scale)), fill=body)
    draw.line((cx + int(50 * scale), cy - int(34 * scale), cx + int(60 * scale), cy - int(58 * scale)), fill=dark, width=max(1, int(3 * scale)))
    draw.line((cx + int(53 * scale), cy - int(35 * scale), cx + int(75 * scale), cy - int(50 * scale)), fill=dark, width=max(1, int(3 * scale)))
    for lx in (-30, -8, 18, 38):
        draw.line((cx + int(lx * scale), cy + int(10 * scale), cx + int((lx - 10) * scale), cy + int(60 * scale)), fill=dark, width=max(1, int(5 * scale)))
    draw.line((cx - int(48 * scale), cy - int(8 * scale), cx - int(72 * scale), cy - int(22 * scale)), fill=dark, width=max(1, int(4 * scale)))


def make_wild_animals(path: Path) -> None:
    img = Image.new("RGB", (960, 540), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    _draw_road(draw, 960, 540)
    for cx, cy, sc in [(140, 340, 0.8), (320, 315, 0.95), (505, 330, 0.85), (650, 315, 0.75), (760, 340, 0.72)]:
        _draw_deer(draw, cx, cy, sc)
    _save_jpeg(img, path)


def make_pothole(path: Path) -> None:
    img = Image.new("RGB", (960, 540), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    _draw_road(draw, 960, 540)
    draw.ellipse((380, 330, 620, 440), fill=(25, 23, 21), outline=(10, 10, 10), width=8)
    draw.ellipse((425, 350, 580, 415), fill=(55, 52, 48))
    draw.arc((355, 310, 650, 460), 5, 175, fill=(160, 160, 160), width=4)
    _save_jpeg(img, path)


def make_fallen_object(path: Path) -> None:
    img = Image.new("RGB", (960, 540), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    _draw_road(draw, 960, 540)
    draw.polygon([(420, 350), (610, 330), (665, 430), (450, 455)], fill=(150, 100, 45), outline=(80, 50, 20))
    draw.line((420, 350, 665, 430), fill=(95, 60, 28), width=5)
    draw.rectangle((230, 390, 310, 450), fill=(40, 40, 45))
    _save_jpeg(img, path)


def make_stopped_vehicle(path: Path) -> None:
    img = Image.new("RGB", (960, 540), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    _draw_road(draw, 960, 540)
    draw.rectangle((350, 280, 640, 390), fill=(35, 65, 150), outline=(20, 30, 70), width=4)
    draw.polygon([(405, 230), (560, 230), (630, 280), (350, 280)], fill=(45, 85, 180), outline=(20, 30, 70))
    draw.rectangle((430, 242, 535, 276), fill=(170, 210, 235))
    draw.ellipse((390, 370, 460, 440), fill=(20, 20, 20))
    draw.ellipse((545, 370, 615, 440), fill=(20, 20, 20))
    _save_jpeg(img, path)


def generate_targets() -> dict[str, Path]:
    paths = {
        "wild_animal": OUT_DIR / "wild_animals_deer_crossing.jpg",
        "pothole": OUT_DIR / "road_pothole.jpg",
        "fallen_object": OUT_DIR / "fallen_object_boxes.jpg",
        "stopped_vehicle": OUT_DIR / "stopped_vehicle.jpg",
    }
    make_wild_animals(paths["wild_animal"])
    make_pothole(paths["pothole"])
    make_fallen_object(paths["fallen_object"])
    make_stopped_vehicle(paths["stopped_vehicle"])
    return paths


def evaluate(paths: dict[str, Path]) -> dict[str, Any]:
    models = [
        {
            "name": "general_yolo11n_coco_640_live",
            "config": ModelConfig(PROJECT_ROOT / "models" / "yolo11n.onnx", confidence_threshold=0.60, input_size=640),
        },
        {
            "name": "general_yolo11n_coco_320_fast",
            "config": ModelConfig(PROJECT_ROOT / "models" / "yolo11n_320.onnx", confidence_threshold=0.60, input_size=320),
        },
        {
            "name": "general_yolo11m_coco_640_heavy",
            "config": ModelConfig(PROJECT_ROOT / "models" / "yolo11m.onnx", confidence_threshold=0.60, input_size=640),
        },
        {
            "name": "pothole_yolo11_single_class",
            "config": ModelConfig(PROJECT_ROOT / "models" / "pothole_yolo11.onnx", confidence_threshold=0.60, class_names=("pothole",)),
        },
    ]
    results: dict[str, Any] = {"schema_version": "generated-target-detection-eval.v1", "outputs": {}}
    for target, path in paths.items():
        jpeg = path.read_bytes()
        target_result: dict[str, Any] = {"image": str(path.relative_to(PROJECT_ROOT)), "models": {}}
        for model in models:
            config: ModelConfig = model["config"]
            if config.model_path is None or not config.model_path.is_file():
                target_result["models"][model["name"]] = {"status": "model_missing", "detections": []}
                continue
            detections = infer_detections_from_jpeg(jpeg, config)
            annotated = draw_detections_on_jpeg(jpeg, detections)
            annotated_path = OUT_DIR / f"{path.stem}__{model['name']}__annotated.jpg"
            annotated_path.write_bytes(annotated)
            target_result["models"][model["name"]] = {
                "status": "ok",
                "annotated_image": str(annotated_path.relative_to(PROJECT_ROOT)),
                "detections": detections,
                "hazard_counts": dict(sorted({d["hazard_type"]: sum(1 for x in detections if x["hazard_type"] == d["hazard_type"]) for d in detections}.items())),
            }
        results["outputs"][target] = target_result
    return results


def main() -> int:
    paths = generate_targets()
    results = evaluate(paths)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    summary_path = OUT_DIR / "evaluation_summary.json"
    summary_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(summary_path)
    for target, result in results["outputs"].items():
        print(f"TARGET {target}: {result['image']}")
        for model_name, model_result in result["models"].items():
            detections = model_result.get("detections", [])
            print(f"  {model_name}: {len(detections)} detections {model_result.get('hazard_counts', {})}")
            for detection in detections[:5]:
                print(f"    {detection['label']} {detection['confidence']} {detection['model_class']} {detection['bbox_norm']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
