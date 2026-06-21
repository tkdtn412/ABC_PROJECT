#!/usr/bin/env python3
"""Validate a generated YOLO detection dataset without importing training libs."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def _parse_dataset_yaml(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = {}
    names: dict[int, str] = {}
    current_section: str | None = None
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not raw_line.startswith(" ") and ":" in line:
            key, value = line.split(":", 1)
            key = key.strip()
            value = value.strip()
            current_section = key if key == "names" else None
            if key != "names":
                data[key] = value
            continue
        if current_section == "names" and ":" in line:
            key, value = line.split(":", 1)
            names[int(key.strip())] = value.strip().strip("\"'")
    data["names"] = names
    return data


def _image_by_stem(image_dir: Path) -> dict[str, Path]:
    images: dict[str, Path] = {}
    if not image_dir.exists():
        return images
    for path in sorted(image_dir.iterdir()):
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
            images[path.stem] = path
    return images


def validate_dataset(dataset_yaml: Path) -> dict[str, Any]:
    config = _parse_dataset_yaml(dataset_yaml)
    dataset_root = Path(config.get("path") or dataset_yaml.parent)
    if not dataset_root.is_absolute():
        dataset_root = (dataset_yaml.parent / dataset_root).resolve()
    names = config.get("names") or {}
    if not names:
        raise ValueError("dataset.yaml must define names")

    class_ids = set(names)
    report: dict[str, Any] = {
        "dataset_yaml": dataset_yaml.as_posix(),
        "dataset_root": dataset_root.as_posix(),
        "class_count": len(names),
        "classes": names,
        "splits": {},
        "totals": {
            "images": 0,
            "label_files": 0,
            "objects": 0,
            "empty_label_files": 0,
            "missing_label_files": 0,
            "orphan_label_files": 0,
            "invalid_label_rows": 0,
            "out_of_range_rows": 0,
        },
        "class_distribution": {},
        "errors": [],
    }
    class_distribution: Counter[str] = Counter()

    for split in ("train", "val"):
        image_dir = dataset_root / "images" / split
        label_dir = dataset_root / "labels" / split
        images = _image_by_stem(image_dir)
        labels = {path.stem: path for path in sorted(label_dir.glob("*.txt"))} if label_dir.exists() else {}
        missing_label_stems = sorted(set(images) - set(labels))
        orphan_label_stems = sorted(set(labels) - set(images))
        empty_labels = 0
        invalid_rows = 0
        out_of_range_rows = 0
        objects = 0

        for stem, label_path in labels.items():
            rows = [line.strip() for line in label_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            if not rows:
                empty_labels += 1
            for row in rows:
                parts = row.split()
                if len(parts) != 5:
                    invalid_rows += 1
                    continue
                try:
                    class_id = int(parts[0])
                    values = [float(value) for value in parts[1:]]
                except ValueError:
                    invalid_rows += 1
                    continue
                if class_id not in class_ids or any(value < 0.0 or value > 1.0 for value in values) or values[2] <= 0.0 or values[3] <= 0.0:
                    out_of_range_rows += 1
                    continue
                objects += 1
                class_distribution[names[class_id]] += 1

        split_report = {
            "images": len(images),
            "label_files": len(labels),
            "objects": objects,
            "empty_label_files": empty_labels,
            "missing_label_files": len(missing_label_stems),
            "orphan_label_files": len(orphan_label_stems),
            "invalid_label_rows": invalid_rows,
            "out_of_range_rows": out_of_range_rows,
            "missing_label_examples": missing_label_stems[:10],
            "orphan_label_examples": orphan_label_stems[:10],
        }
        report["splits"][split] = split_report
        for key in ("images", "label_files", "objects", "empty_label_files", "missing_label_files", "orphan_label_files", "invalid_label_rows", "out_of_range_rows"):
            report["totals"][key] += split_report[key]

    report["class_distribution"] = dict(sorted(class_distribution.items()))
    positive_counts = {name: class_distribution.get(name, 0) for _, name in sorted(names.items())}
    present_counts = [count for count in positive_counts.values() if count > 0]
    max_count = max(present_counts) if present_counts else 0
    min_count = min(present_counts) if present_counts else 0
    rare_threshold = max(1, int(max_count * 0.05)) if max_count else 0
    report["class_imbalance"] = {
        "max_objects": max_count,
        "min_present_objects": min_count,
        "max_to_min_present_ratio": round(max_count / min_count, 2) if min_count else None,
        "zero_object_classes": [name for name, count in positive_counts.items() if count == 0],
        "rare_classes_below_5pct_of_max": [
            name for name, count in positive_counts.items() if 0 < count < rare_threshold
        ],
    }
    if report["totals"]["images"] <= 0:
        report["errors"].append("dataset has no images")
    if report["totals"]["objects"] <= 0:
        report["errors"].append("dataset has no valid objects")
    for key in ("missing_label_files", "orphan_label_files", "invalid_label_rows", "out_of_range_rows"):
        if report["totals"][key] > 0:
            report["errors"].append(f"dataset has {report['totals'][key]} {key}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate generated YOLO dataset files and labels")
    parser.add_argument("--dataset-yaml", type=Path, default=Path("data/generated_aihub_yolo/road_hazard_sample/dataset.yaml"))
    parser.add_argument("--report-json", type=Path, default=None, help="Optional path to write a validation report JSON")
    args = parser.parse_args()

    report = validate_dataset(args.dataset_yaml)
    if args.report_json:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report["errors"]:
        raise SystemExit("; ".join(report["errors"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
