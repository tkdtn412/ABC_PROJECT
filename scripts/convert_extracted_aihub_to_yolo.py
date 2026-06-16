#!/usr/bin/env python3
"""Convert extracted/staged AI Hub road datasets into YOLO format.

This converter is intentionally filesystem-based for
/home/.../ABC_PROJECT_PENDING_DOWNLOADS style staging folders. It hardlinks
source images by default so large extracted data is not copied.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.convert_aihub_to_yolo import CLASS_TO_ID, IMAGE_SUFFIXES, YOLO_CLASSES, _deterministic_split, _to_yolo_line

DEFAULT_INPUT_ROOT = Path("/home/jjy_laptop/hrd/ABC_PROJECT_PENDING_DOWNLOADS")
DEFAULT_OUTPUT_ROOT = PROJECT_ROOT / "data" / "generated_aihub_yolo" / "additional_road_hazard_probe"
REPORTS_ROOT = Path("/home/jjy_laptop/hrd/ABC_PROJECT_PENDING_DOWNLOADS/reports")
STATUS_PATH = REPORTS_ROOT / "cpu_10k_conversion_status.json"

RARE_PRIORITY = {
    "pothole": 0,
    "crack": 1,
    "road_obstacle": 2,
    "road_facility_damage": 3,
    "wildlife_gorani": 4,
    "wildlife_boar": 5,
    "manhole": 6,
    "barrier": 7,
    "traffic_safety_facility": 8,
}


@dataclass
class ExtractedStats:
    json_files_seen: int = 0
    json_parse_errors: int = 0
    images_considered: int = 0
    images_written: int = 0
    labels_written: int = 0
    missing_images: int = 0
    invalid_boxes: int = 0
    skipped_categories: int = 0
    unknown_categories: Counter[str] = field(default_factory=Counter)
    raw_category_counts: Counter[str] = field(default_factory=Counter)
    class_counts: Counter[str] = field(default_factory=Counter)
    split_counts: Counter[str] = field(default_factory=Counter)
    source_counts: Counter[str] = field(default_factory=Counter)
    missing_image_examples: list[dict[str, str]] = field(default_factory=list)
    skipped_examples: list[dict[str, str]] = field(default_factory=list)
    mode: str = "hardlink"


def update_status(stage: str, value: str, extra: dict[str, Any] | None = None) -> None:
    from datetime import datetime

    REPORTS_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(STATUS_PATH.read_text(encoding="utf-8")) if STATUS_PATH.exists() else {}
    except json.JSONDecodeError:
        data = {}
    data.setdefault("stages", {})
    for key in ("converter_ready", "probe_conversion", "cpu_10k_dataset", "training_ready"):
        data["stages"].setdefault(key, "waiting")
    data["stages"][stage] = value
    data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if extra:
        data.setdefault("details", {}).update(extra)
    STATUS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def dataset_key(path: Path) -> str:
    for part in path.parts:
        if part.startswith("dataset_"):
            return part
    return "unknown_dataset"


def is_label_json(path: Path) -> bool:
    lower = path.as_posix().lower()
    if "/reports/" in lower:
        return False
    # Current additional staging analysis found YOLO object annotations only in
    # dataset_71786_road_facility_video. The other staged datasets are metadata,
    # lidar, or shape files without convertible road-hazard categories, and
    # parsing hundreds of thousands of those JSONs would waste hours on CPU.
    if any(skip in lower for skip in ("dataset_71567_night_urban", "dataset_71570_day_expressway", "dataset_71583_static_object_update")):
        return False
    return path.suffix.lower() == ".json"


def build_image_index(input_root: Path) -> dict[str, list[Path]]:
    index: dict[str, list[Path]] = defaultdict(list)
    for path in sorted(input_root.rglob("*")):
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
            index[path.name].append(path)
            index[path.stem].append(path)
    return dict(index)


def image_records(data: dict[str, Any], json_path: Path) -> list[dict[str, Any]]:
    images = data.get("images")
    if isinstance(images, list):
        return [item for item in images if isinstance(item, dict)]
    if isinstance(images, dict):
        return [images]
    image_path = data.get("imagePath")
    if image_path:
        return [{"id": 1, "file_name": image_path, "width": data.get("imageWidth"), "height": data.get("imageHeight")}]
    return [{"id": 1, "file_name": f"{json_path.stem}.jpg", "width": data.get("width"), "height": data.get("height")}]


def category_lookup(data: dict[str, Any]) -> dict[int, str]:
    lookup: dict[int, str] = {}
    categories = data.get("categories") or []
    if isinstance(categories, list):
        for item in categories:
            if not isinstance(item, dict):
                continue
            try:
                lookup[int(item["id"])] = str(item.get("name") or item.get("category_name") or "")
            except (KeyError, TypeError, ValueError):
                continue
    return lookup


def flatten_points(value: Any) -> list[float]:
    points: list[float] = []
    if isinstance(value, (int, float)):
        return [float(value)]
    if isinstance(value, list):
        for item in value:
            points.extend(flatten_points(item))
    return points


def bbox_from_annotation(annotation: dict[str, Any]) -> tuple[float, float, float, float] | None:
    bbox = annotation.get("bbox")
    if isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(v, (int, float)) for v in bbox):
        x, y, w, h = map(float, bbox)
        if w > 0 and h > 0:
            return x, y, w, h
    if isinstance(bbox, list) and len(bbox) == 2 and all(isinstance(p, list) and len(p) == 2 for p in bbox):
        x1, y1 = map(float, bbox[0])
        x2, y2 = map(float, bbox[1])
        return min(x1, x2), min(y1, y2), abs(x2 - x1), abs(y2 - y1)
    for key in ("segmentation", "polyline", "points", "point"):
        pts = flatten_points(annotation.get(key))
        if len(pts) >= 4:
            xs = pts[0::2]
            ys = pts[1::2]
            return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
        if len(pts) == 2:
            x, y = pts
            return x - 12.0, y - 12.0, 24.0, 24.0
    return None


def unified_class(raw_name: str, annotation: dict[str, Any], source_hint: str) -> str | None:
    state = str(annotation.get("state") or annotation.get("damage") or annotation.get("status") or "")
    text = " ".join(str(v) for v in [raw_name, annotation.get("name"), annotation.get("label"), state, source_hint] if v).lower()
    if any(token in text for token in ("파손", "손상", "damage", "broken")) and "정상" not in text:
        return "road_facility_damage"
    if any(token in text for token in ("고라니", "gorani", "inermis")):
        return "wildlife_gorani"
    if any(token in text for token in ("멧돼지", "boar", "scrofa")):
        return "wildlife_boar"
    if any(token in text for token in ("포트홀", "pothole")):
        return "pothole"
    if any(token in text for token in ("균열", "crack")):
        return "crack"
    if any(token in text for token in ("맨홀", "manhole")):
        return "manhole"
    if any(token in text for token in ("방호", "중앙분리", "가드레일", "guardrail", "barrier", "울타리", "낙석방지울타리")):
        return "barrier"
    if any(token in text for token in ("장애물", "낙하", "적재", "쓰레기", "road obstacle", "debris", "garbage", "stone")):
        return "road_obstacle"
    if any(token in text for token in (
        "표지", "신호", "signal", "sign", "시선유도", "조명", "충격흡수", "표지병",
        "긴급연락", "cctv", "전광", "이정표", "도로명판", "반사경", "과속방지턱",
        "볼라드", "bollard", "라바콘", "cone", "시설",
    )):
        return "traffic_safety_facility"
    return None


def annotations_by_image(data: dict[str, Any]) -> dict[int | str, list[dict[str, Any]]]:
    grouped: dict[int | str, list[dict[str, Any]]] = defaultdict(list)
    annotations = data.get("annotations")
    if isinstance(annotations, list):
        for ann in annotations:
            if isinstance(ann, dict):
                grouped[ann.get("image_id") or 1].append(ann)
    shapes = data.get("shapes")
    if isinstance(shapes, list):
        for idx, shape in enumerate(shapes, start=1):
            if not isinstance(shape, dict):
                continue
            ann = {
                "id": idx,
                "image_id": 1,
                "name": shape.get("label"),
                "points": shape.get("points"),
                "shape_type": shape.get("shape_type"),
            }
            grouped[1].append(ann)
    return grouped


def resolve_image(image_index: dict[str, list[Path]], image_name: str, json_path: Path) -> Path | None:
    candidates = image_index.get(Path(image_name).name) or image_index.get(Path(image_name).stem) or []
    if not candidates:
        return None
    source = dataset_key(json_path)
    same_source = [p for p in candidates if dataset_key(p) == source]
    candidates = same_source or candidates
    json_parts = set(json_path.parts)
    scored = []
    for path in candidates:
        score = len(json_parts & set(path.parts))
        scored.append((score, len(path.parts), path))
    return sorted(scored, key=lambda item: (-item[0], item[1], item[2].as_posix()))[0][2]


def output_stem(source: str, split: str, json_path: Path, image_path: Path) -> str:
    key = f"{source}|{json_path.as_posix()}|{image_path.as_posix()}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    return f"{source}__{split}__{image_path.stem}__{digest}"


def link_or_copy(src: Path, dst: Path, mode: str) -> None:
    if dst.exists():
        dst.unlink()
    if mode == "hardlink":
        try:
            os.link(src, dst)
            return
        except OSError:
            shutil.copy2(src, dst)
            return
    if mode == "copy":
        shutil.copy2(src, dst)
        return
    raise ValueError(f"unsupported mode: {mode}")


def iter_candidates(input_root: Path, image_index: dict[str, list[Path]], stats: ExtractedStats, train_ratio: float, seed: int) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for json_path in sorted(path for path in input_root.rglob("*.json") if is_label_json(path)):
        stats.json_files_seen += 1
        try:
            data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            stats.json_parse_errors += 1
            continue
        categories = category_lookup(data)
        grouped = annotations_by_image(data)
        for image in image_records(data, json_path):
            image_name = str(image.get("file_name") or image.get("path") or f"{json_path.stem}.jpg")
            image_path = resolve_image(image_index, image_name, json_path)
            if image_path is None:
                stats.missing_images += 1
                if len(stats.missing_image_examples) < 20:
                    stats.missing_image_examples.append({"json": json_path.as_posix(), "image_name": image_name})
                continue
            stats.images_considered += 1
            width = float(image.get("width") or data.get("imageWidth") or data.get("width") or 0)
            height = float(image.get("height") or data.get("imageHeight") or data.get("height") or 0)
            image_id = image.get("id")
            anns = grouped.get(image_id) if image_id is not None else None
            anns = anns or grouped.get(1) or []
            label_lines: list[str] = []
            raw_names: list[str] = []
            classes_in_image: set[str] = set()
            for ann in anns:
                raw = categories.get(int(ann.get("category_id") or 0), "") if ann.get("category_id") is not None else ""
                raw = raw or str(ann.get("category_name") or ann.get("name") or ann.get("label") or "")
                if raw:
                    raw_names.append(raw)
                    stats.raw_category_counts[raw] += 1
                cls = unified_class(raw, ann, json_path.as_posix())
                if cls is None:
                    stats.skipped_categories += 1
                    if raw:
                        stats.unknown_categories[raw] += 1
                    continue
                bbox = bbox_from_annotation(ann)
                line = _to_yolo_line(cls, bbox, width, height) if bbox else None
                if line is None:
                    stats.invalid_boxes += 1
                    continue
                label_lines.append(line)
                classes_in_image.add(cls)
            if not label_lines:
                if len(stats.skipped_examples) < 20:
                    stats.skipped_examples.append({"json": json_path.as_posix(), "raw_names": ", ".join(sorted(set(raw_names)))[:200]})
                continue
            split = _deterministic_split(f"{json_path.as_posix()}:{image_name}", train_ratio, seed)
            priority = min(RARE_PRIORITY.get(cls, 99) for cls in classes_in_image)
            candidates.append({
                "priority": priority,
                "random_key": hashlib.sha1(f"{seed}:{json_path.as_posix()}".encode("utf-8")).hexdigest(),
                "source": dataset_key(json_path),
                "split": split,
                "json_path": json_path,
                "image_path": image_path,
                "label_lines": label_lines,
                "classes": sorted(classes_in_image),
            })
    return candidates


def write_dataset_yaml(output_root: Path) -> None:
    names = "\n".join(f"  {idx}: {name}" for idx, name in enumerate(YOLO_CLASSES))
    (output_root / "dataset.yaml").write_text(f"path: .\ntrain: images/train\nval: images/val\nnames:\n{names}\n", encoding="utf-8")


def write_summary(path: Path, stats: ExtractedStats, options: dict[str, Any]) -> None:
    payload = {
        "schema_version": "extracted-aihub-yolo-conversion.v1",
        "options": options,
        "json_files_seen": stats.json_files_seen,
        "json_parse_errors": stats.json_parse_errors,
        "images_considered": stats.images_considered,
        "images": stats.images_written,
        "labels": stats.images_written,
        "objects": stats.labels_written,
        "missing_images": stats.missing_images,
        "invalid_boxes": stats.invalid_boxes,
        "skipped_categories": stats.skipped_categories,
        "unknown_categories": dict(stats.unknown_categories.most_common()),
        "raw_category_counts": dict(stats.raw_category_counts.most_common()),
        "class_counts": dict(sorted(stats.class_counts.items())),
        "split_counts": dict(sorted(stats.split_counts.items())),
        "source_counts": dict(sorted(stats.source_counts.items())),
        "missing_image_examples": stats.missing_image_examples,
        "skipped_examples": stats.skipped_examples,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def convert_extracted_dataset(input_root: Path, output_root: Path, max_images: int, mode: str, clean: bool, train_ratio: float, seed: int, summary_json: Path | None = None) -> ExtractedStats:
    stats = ExtractedStats(mode=mode)
    if clean and output_root.exists():
        shutil.rmtree(output_root)
    for split in ("train", "val"):
        (output_root / "images" / split).mkdir(parents=True, exist_ok=True)
        (output_root / "labels" / split).mkdir(parents=True, exist_ok=True)

    image_index = build_image_index(input_root)
    candidates = iter_candidates(input_root, image_index, stats, train_ratio, seed)
    candidates.sort(key=lambda item: (item["priority"], item["random_key"]))
    for item in candidates[:max_images]:
        image_path: Path = item["image_path"]
        stem = output_stem(item["source"], item["split"], item["json_path"], image_path)
        out_image = output_root / "images" / item["split"] / f"{stem}{image_path.suffix.lower()}"
        out_label = output_root / "labels" / item["split"] / f"{stem}.txt"
        link_or_copy(image_path, out_image, mode)
        out_label.write_text("\n".join(item["label_lines"]) + "\n", encoding="utf-8")
        stats.images_written += 1
        stats.labels_written += len(item["label_lines"])
        stats.split_counts[item["split"]] += 1
        stats.source_counts[item["source"]] += 1
        for line in item["label_lines"]:
            class_id = int(line.split()[0])
            stats.class_counts[YOLO_CLASSES[class_id]] += 1
    write_dataset_yaml(output_root)
    write_summary(summary_json or output_root / "conversion_summary.json", stats, {
        "input_root": input_root.as_posix(),
        "output_root": output_root.as_posix(),
        "max_images": max_images,
        "mode": mode,
        "clean": clean,
        "train_ratio": train_ratio,
        "seed": seed,
    })
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert extracted AI Hub staging data to YOLO using hardlinks")
    parser.add_argument("--input-root", type=Path, default=DEFAULT_INPUT_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--max-images", type=int, default=1000)
    parser.add_argument("--mode", choices=("hardlink", "copy"), default="hardlink")
    parser.add_argument("--clean", action="store_true")
    parser.add_argument("--train-ratio", type=float, default=0.8)
    parser.add_argument("--seed", type=int, default=20260616)
    parser.add_argument("--summary-json", type=Path, default=None)
    args = parser.parse_args()
    if args.max_images < 1:
        raise SystemExit("--max-images must be >= 1")
    if not 0.0 < args.train_ratio < 1.0:
        raise SystemExit("--train-ratio must be between 0 and 1")
    if args.output_root.name in {"road_hazard_sample", "road_hazard_balanced_subset"}:
        raise SystemExit("refusing to overwrite protected generated dataset")
    stats = convert_extracted_dataset(args.input_root, args.output_root, args.max_images, args.mode, args.clean, args.train_ratio, args.seed, args.summary_json)
    print(json.dumps({
        "images": stats.images_written,
        "labels": stats.images_written,
        "objects": stats.labels_written,
        "class_counts": dict(sorted(stats.class_counts.items())),
        "split_counts": dict(sorted(stats.split_counts.items())),
        "missing_images": stats.missing_images,
        "invalid_boxes": stats.invalid_boxes,
        "skipped_categories": stats.skipped_categories,
    }, ensure_ascii=False, indent=2))
    if stats.images_written == 0:
        raise SystemExit("no images converted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
