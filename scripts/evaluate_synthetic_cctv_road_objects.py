#!/usr/bin/env python3
"""Create CCTV-style synthetic road test images and evaluate the current road-hazard ONNX model.

Outputs are local/ignored under data/generated_detection_tests/synthetic_cctv_road_objects/.
This is a model-only test: no camera, no browser overlay, no private frames.
"""
from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from vision_demo.model_inference import ModelConfig, draw_detections_on_jpeg, infer_detections_from_jpeg

OUT_DIR = PROJECT_ROOT / "data" / "generated_detection_tests" / "synthetic_cctv_road_objects"
IMAGE_DIR = OUT_DIR / "images"
OVERLAY_DIR = OUT_DIR / "overlays"
MODEL_PATH = PROJECT_ROOT / "runs" / "cpu_road_hazard" / "combined_20k_balanced_candidate30_img320_b1_from_candidate10" / "weights" / "best.onnx"
CLASS_NAMES = (
    "crack",
    "pothole",
    "road_obstacle",
    "wildlife_gorani",
    "wildlife_boar",
    "manhole",
    "barrier",
    "traffic_safety_facility",
    "road_facility_damage",
)
TARGET_CLASSES = list(CLASS_NAMES)


@dataclass
class SyntheticCase:
    case_id: str
    expected_class: str | None
    image_path: str
    gt_bbox_norm: list[float] | None
    description: str


def norm_box(box: tuple[int, int, int, int], w: int = 960, h: int = 540) -> list[float]:
    x1, y1, x2, y2 = box
    return [round(x1 / w, 4), round(y1 / h, 4), round((x2 - x1) / w, 4), round((y2 - y1) / h, 4)]


def denorm_box(b: list[float], w: int = 960, h: int = 540) -> tuple[float, float, float, float]:
    return (b[0] * w, b[1] * h, (b[0] + b[2]) * w, (b[1] + b[3]) * h)


def iou_norm(a: list[float], b: list[float]) -> float:
    ax1, ay1, ax2, ay2 = denorm_box(a)
    bx1, by1, bx2, by2 = denorm_box(b)
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return round(inter / union, 4) if union else 0.0


def draw_cctv_road(draw: ImageDraw.ImageDraw, variant: int) -> None:
    w, h = 960, 540
    # sky / distant terrain
    draw.rectangle((0, 0, w, h), fill=(168, 181, 190))
    draw.rectangle((0, 210, w, 300), fill=(80, 105, 82))
    draw.rectangle((0, 290, w, h), fill=(105, 105, 102))
    # perspective road surface
    road = [(70, h), (380, 265), (590, 265), (910, h)]
    draw.polygon(road, fill=(116, 116, 113))
    draw.polygon([(0, h), (70, h), (380, 265), (310, 270)], fill=(70, 92, 66))
    draw.polygon([(910, h), (960, h), (650, 270), (590, 265)], fill=(70, 92, 66))
    # lane / edges
    for i in range(7):
        y = 305 + i * 35
        t = (y - 265) / (h - 265)
        cx = 480
        half = 8 + 40 * t
        seg_h = 18 + 22 * t
        if i % 2 == variant % 2:
            draw.polygon([(cx - half, y), (cx + half, y), (cx + half + 8, y + seg_h), (cx - half - 8, y + seg_h)], fill=(225, 215, 140))
    draw.line((380, 265, 70, h), fill=(230, 230, 220), width=4)
    draw.line((590, 265, 910, h), fill=(230, 230, 220), width=4)
    # guardrails
    draw.line((70, 300, 350, 265), fill=(140, 150, 150), width=7)
    draw.line((615, 265, 920, 305), fill=(140, 150, 150), width=7)
    for x in range(95, 360, 48):
        draw.line((x, 296, x - 5, 335), fill=(90, 90, 90), width=4)
    for x in range(650, 925, 48):
        draw.line((x, 270 + (x - 650) // 12, x + 6, 320 + (x - 650) // 10), fill=(90, 90, 90), width=4)
    # CCTV vignette / timestamp-like bar
    draw.rectangle((0, 0, w, 26), fill=(28, 31, 35))
    draw.text((18, 6), f"SYNTHETIC CCTV ROAD TEST CAM-{variant+1}", fill=(220, 225, 230))


def add_camera_artifacts(img: Image.Image, variant: int) -> Image.Image:
    draw = ImageDraw.Draw(img, "RGBA")
    w, h = img.size
    # mild compression/noise-like scan lines
    for y in range(0, h, 6):
        alpha = 12 if (y // 6 + variant) % 2 else 5
        draw.line((0, y, w, y), fill=(255, 255, 255, alpha), width=1)
    # dark lens corners
    draw.rectangle((0, 0, w, h), outline=(0, 0, 0, 35), width=8)
    return img.filter(ImageFilter.GaussianBlur(radius=0.35))


def save_case(img: Image.Image, case_id: str) -> Path:
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    path = IMAGE_DIR / f"{case_id}.jpg"
    add_camera_artifacts(img, hash(case_id) % 3).convert("RGB").save(path, "JPEG", quality=90)
    return path


def draw_deer(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int]) -> None:
    x1, y1, x2, y2 = box
    brown = (88, 53, 34)
    dark = (28, 22, 16)
    draw.ellipse((x1 + 18, y1 + 28, x2 - 28, y2 - 28), fill=brown)
    draw.ellipse((x2 - 55, y1 + 12, x2 - 8, y1 + 54), fill=brown)
    for lx in [x1 + 42, x1 + 75, x2 - 75, x2 - 48]:
        draw.line((lx, y2 - 42, lx - 16, y2 - 2), fill=dark, width=5)
    draw.line((x2 - 25, y1 + 12, x2 - 8, y1 - 20), fill=dark, width=3)
    draw.line((x2 - 20, y1 + 14, x2 + 18, y1 - 4), fill=dark, width=3)
    draw.line((x1 + 25, y1 + 46, x1 - 12, y1 + 20), fill=dark, width=4)


def draw_boar(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int]) -> None:
    x1, y1, x2, y2 = box
    body = (58, 45, 38)
    dark = (25, 20, 18)
    draw.ellipse((x1 + 12, y1 + 35, x2 - 20, y2 - 20), fill=body)
    draw.polygon([(x2 - 45, y1 + 45), (x2 - 5, y1 + 58), (x2 - 38, y1 + 82)], fill=body)
    for lx in [x1 + 45, x1 + 85, x2 - 75, x2 - 40]:
        draw.line((lx, y2 - 38, lx - 6, y2 - 3), fill=dark, width=5)
    for sx in range(x1 + 25, x2 - 40, 15):
        draw.line((sx, y1 + 38, sx + 4, y1 + 20), fill=(70, 65, 58), width=2)


def make_case(target: str | None, variant: int) -> SyntheticCase:
    img = Image.new("RGB", (960, 540), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw_cctv_road(draw, variant)
    gt: tuple[int, int, int, int] | None = None
    desc = "정상 도로: 위험 객체 없음"

    if target == "crack":
        points = [(315, 388), (350, 405), (390, 398), (430, 430), (475, 438), (530, 480)] if variant == 0 else [(545, 350), (520, 375), (535, 410), (500, 438), (508, 492)]
        draw.line(points, fill=(25, 25, 24), width=5)
        for p in points[1:-1:2]:
            draw.line((p[0], p[1], p[0] + 45, p[1] - 18), fill=(30, 30, 29), width=3)
        xs, ys = zip(*points)
        gt = (min(xs) - 20, min(ys) - 20, max(xs) + 20, max(ys) + 20)
        desc = "노면 균열"
    elif target == "pothole":
        gt = (390, 380, 585, 475) if variant == 0 else (530, 340, 695, 420)
        draw.ellipse(gt, fill=(31, 29, 26), outline=(13, 13, 12), width=8)
        inset = (gt[0] + 35, gt[1] + 18, gt[2] - 30, gt[3] - 20)
        draw.ellipse(inset, fill=(68, 65, 59))
        desc = "포트홀"
    elif target == "road_obstacle":
        gt = (390, 360, 565, 455) if variant == 0 else (600, 360, 760, 455)
        draw.polygon([(gt[0], gt[1] + 25), (gt[2] - 25, gt[1]), (gt[2], gt[3] - 20), (gt[0] + 25, gt[3])], fill=(145, 95, 42), outline=(70, 45, 25))
        draw.line((gt[0], gt[1] + 25, gt[2], gt[3] - 20), fill=(85, 55, 28), width=5)
        desc = "도로 위 낙하물/장애물"
    elif target == "wildlife_gorani":
        gt = (510, 325, 725, 485) if variant == 0 else (240, 345, 455, 500)
        draw_deer(draw, gt)
        desc = "고라니 형태 야생동물"
    elif target == "wildlife_boar":
        gt = (485, 350, 705, 475) if variant == 0 else (255, 370, 470, 495)
        draw_boar(draw, gt)
        desc = "멧돼지 형태 야생동물"
    elif target == "manhole":
        gt = (430, 382, 565, 460) if variant == 0 else (605, 355, 720, 425)
        draw.ellipse(gt, fill=(55, 58, 56), outline=(25, 25, 25), width=5)
        draw.ellipse((gt[0] + 18, gt[1] + 12, gt[2] - 18, gt[3] - 12), outline=(90, 92, 88), width=3)
        draw.line((gt[0] + 25, (gt[1] + gt[3]) // 2, gt[2] - 25, (gt[1] + gt[3]) // 2), fill=(88, 90, 87), width=3)
        desc = "도로 맨홀"
    elif target == "barrier":
        gt = (135, 285, 410, 335) if variant == 0 else (590, 270, 865, 325)
        draw.rectangle(gt, fill=(180, 185, 182), outline=(80, 80, 80), width=3)
        for x in range(gt[0] + 20, gt[2], 50):
            draw.line((x, gt[1], x - 10, gt[3] + 35), fill=(85, 85, 85), width=4)
        desc = "방호벽/가드레일"
    elif target == "traffic_safety_facility":
        gt = (620, 315, 690, 445) if variant == 0 else (285, 325, 355, 455)
        draw.rectangle((gt[0] + 25, gt[1] + 45, gt[0] + 38, gt[3]), fill=(70, 70, 70))
        draw.polygon([(gt[0] + 32, gt[1]), (gt[2], gt[1] + 45), (gt[0] + 32, gt[1] + 90), (gt[0], gt[1] + 45)], fill=(230, 70, 55), outline=(245, 245, 245))
        draw.polygon([(gt[0] + 32, gt[1] + 20), (gt[2] - 18, gt[1] + 45), (gt[0] + 32, gt[1] + 70), (gt[0] + 18, gt[1] + 45)], fill=(245, 245, 245))
        desc = "교통 안전 표지/시설"
    elif target == "road_facility_damage":
        gt = (575, 295, 850, 385) if variant == 0 else (115, 305, 390, 400)
        draw.line((gt[0], gt[1] + 40, gt[0] + 85, gt[1] + 18, gt[0] + 150, gt[1] + 60, gt[2], gt[1] + 30), fill=(145, 145, 145), width=9)
        draw.line((gt[0] + 110, gt[1] + 55, gt[0] + 75, gt[3]), fill=(90, 90, 90), width=5)
        draw.line((gt[0] + 165, gt[1] + 45, gt[0] + 210, gt[3] - 10), fill=(90, 90, 90), width=5)
        draw.line((gt[0] + 100, gt[1] + 15, gt[0] + 135, gt[1] + 80), fill=(220, 80, 65), width=4)
        desc = "파손된 도로 시설물"

    if target is None:
        case_id = f"normal_road_{variant + 1:02d}"
        expected = None
    else:
        case_id = f"{target}_{variant + 1:02d}"
        expected = target
    path = save_case(img, case_id)
    return SyntheticCase(case_id, expected, str(path.relative_to(PROJECT_ROOT)), norm_box(gt) if gt else None, desc)


def build_contact_sheet(paths: list[Path], out: Path, thumb_w: int = 320, thumb_h: int = 180) -> None:
    cols = 4
    rows = math.ceil(len(paths) / cols)
    sheet = Image.new("RGB", (cols * thumb_w, rows * thumb_h), (22, 22, 24))
    draw = ImageDraw.Draw(sheet)
    for i, p in enumerate(paths):
        img = Image.open(p).convert("RGB")
        img.thumbnail((thumb_w, thumb_h - 22))
        x = (i % cols) * thumb_w
        y = (i // cols) * thumb_h
        sheet.paste(img, (x, y + 22))
        draw.text((x + 6, y + 4), p.stem[:38], fill=(245, 245, 245))
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, "JPEG", quality=88)


def evaluate(cases: list[SyntheticCase]) -> dict[str, Any]:
    config = ModelConfig(MODEL_PATH, confidence_threshold=0.25, input_size=320, class_names=CLASS_NAMES)
    results: list[dict[str, Any]] = []
    OVERLAY_DIR.mkdir(parents=True, exist_ok=True)
    for case in cases:
        img_path = PROJECT_ROOT / case.image_path
        jpeg = img_path.read_bytes()
        detections = infer_detections_from_jpeg(jpeg, config)
        overlay = draw_detections_on_jpeg(jpeg, detections)
        overlay_path = OVERLAY_DIR / f"{case.case_id}__candidate30_overlay.jpg"
        overlay_path.write_bytes(overlay)
        expected = case.expected_class
        matched = False
        best_iou = 0.0
        expected_hits = []
        for det in detections:
            if expected and det.get("model_class") == expected:
                matched = True
                if case.gt_bbox_norm:
                    best_iou = max(best_iou, iou_norm(case.gt_bbox_norm, det.get("bbox_norm", [0, 0, 0, 0])))
                expected_hits.append(det)
        false_positive_on_normal = expected is None and len(detections) > 0
        results.append({
            **asdict(case),
            "overlay_path": str(overlay_path.relative_to(PROJECT_ROOT)),
            "detection_count": len(detections),
            "detections": detections,
            "expected_class_detected": matched if expected else None,
            "best_expected_iou": best_iou if expected else None,
            "false_positive_on_normal": false_positive_on_normal,
            "verdict": (
                "false_positive" if false_positive_on_normal else
                "hit_good_box" if matched and best_iou >= 0.3 else
                "hit_poor_box" if matched else
                "miss" if expected else
                "clean_normal"
            ),
        })
    return {
        "schema_version": "synthetic-cctv-road-object-eval.v1",
        "purpose": "model-only synthetic CCTV-road object recognition check; no camera/browser involved",
        "model": "candidate30 road-hazard ONNX",
        "model_path": str(MODEL_PATH.relative_to(PROJECT_ROOT)),
        "confidence_threshold": 0.25,
        "input_size": 320,
        "class_names": CLASS_NAMES,
        "case_count": len(cases),
        "results": results,
    }


def write_report(summary: dict[str, Any]) -> None:
    rows = summary["results"]
    by_class: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        key = r["expected_class"] or "normal"
        by_class.setdefault(key, []).append(r)

    lines = [
        "# Synthetic CCTV Road Object Model-Only Evaluation",
        "",
        "이 평가는 카메라/브라우저 오버레이를 제외하고 candidate30 모델 자체만 확인하기 위한 로컬 합성 이미지 테스트입니다.",
        "",
        f"- cases: {summary['case_count']}",
        f"- model: `{summary['model_path']}`",
        f"- confidence threshold: {summary['confidence_threshold']}",
        f"- input size: {summary['input_size']}",
        "",
        "## Class summary",
        "",
        "| expected | cases | hits | good boxes(IoU>=0.3) | misses | normal false positives |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for key in [*TARGET_CLASSES, "normal"]:
        items = by_class.get(key, [])
        hits = sum(1 for r in items if r.get("expected_class_detected"))
        good = sum(1 for r in items if (r.get("best_expected_iou") or 0) >= 0.3)
        misses = sum(1 for r in items if r.get("verdict") == "miss")
        fps = sum(1 for r in items if r.get("false_positive_on_normal"))
        lines.append(f"| {key} | {len(items)} | {hits} | {good} | {misses} | {fps} |")

    lines += ["", "## Per-case details", ""]
    for r in rows:
        det_text = ", ".join(f"{d.get('model_class')} {float(d.get('confidence', 0)):.2f} box={d.get('bbox_norm')}" for d in r["detections"][:5]) or "none"
        lines.append(f"- `{r['case_id']}` expected={r['expected_class'] or 'normal'} verdict={r['verdict']} iou={r.get('best_expected_iou')} detections={det_text}")

    lines += [
        "",
        "## Important interpretation",
        "",
        "Synthetic images are useful to separate model-only behavior from camera/browser overlay issues, but they are not a replacement for real road validation.",
        "If the model misses these simple synthetic targets, it means the model does not generalize to drawn/CG-like objects. If it hits but boxes are poor, bbox quality needs work. If normal roads trigger detections, false positives are a risk.",
    ]
    (OUT_DIR / "evaluation_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    cases: list[SyntheticCase] = []
    for target in TARGET_CLASSES:
        for variant in range(2):
            cases.append(make_case(target, variant))
    for variant in range(5):
        cases.append(make_case(None, variant))

    summary = evaluate(cases)
    (OUT_DIR / "evaluation_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    write_report(summary)
    build_contact_sheet([PROJECT_ROOT / c.image_path for c in cases], OUT_DIR / "synthetic_inputs_contact_sheet.jpg")
    build_contact_sheet([PROJECT_ROOT / r["overlay_path"] for r in summary["results"]], OUT_DIR / "candidate30_overlays_contact_sheet.jpg")

    print(OUT_DIR / "evaluation_report.md")
    for r in summary["results"]:
        classes = [(d.get("model_class"), round(float(d.get("confidence", 0)), 3)) for d in r["detections"]]
        print(f"{r['case_id']}: expected={r['expected_class'] or 'normal'} verdict={r['verdict']} detections={classes}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
