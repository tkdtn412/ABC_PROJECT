#!/usr/bin/env python3
"""Create a smaller class-balanced YOLO subset from an existing detection dataset."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.validate_yolo_dataset import IMAGE_SUFFIXES, _parse_dataset_yaml


def _resolve_dataset_root(dataset_yaml: Path) -> tuple[Path, dict[int, str]]:
    config = _parse_dataset_yaml(dataset_yaml)
    dataset_root = Path(config.get("path") or dataset_yaml.parent)
    if not dataset_root.is_absolute():
        dataset_root = (dataset_yaml.parent / dataset_root).resolve()
    names = config.get("names") or {}
    if not names:
        raise ValueError("dataset.yaml must define names")
    return dataset_root, names


def _find_image(image_dir: Path, stem: str) -> Path | None:
    for suffix in IMAGE_SUFFIXES:
        candidate = image_dir / f"{stem}{suffix}"
        if candidate.exists():
            return candidate
    matches = sorted(path for path in image_dir.glob(f"{stem}.*") if path.suffix.lower() in IMAGE_SUFFIXES)
    return matches[0] if matches else None


def _classes_for_label(label_path: Path, names: dict[int, str]) -> set[str]:
    classes: set[str] = set()
    for row in label_path.read_text(encoding="utf-8").splitlines():
        parts = row.split()
        if len(parts) != 5:
            continue
        try:
            class_id = int(parts[0])
        except ValueError:
            continue
        if class_id in names:
            classes.add(names[class_id])
    return classes


def _link_or_copy(src: Path, dst: Path, mode: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if mode == "copy":
        shutil.copy2(src, dst)
        return
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _write_dataset_yaml(output_root: Path, names: dict[int, str]) -> None:
    class_lines = "\n".join(f"  {idx}: {name}" for idx, name in sorted(names.items()))
    (output_root / "dataset.yaml").write_text(
        "path: .\n"
        "train: images/train\n"
        "val: images/val\n"
        f"names:\n{class_lines}\n",
        encoding="utf-8",
    )


def create_balanced_subset(
    dataset_yaml: Path,
    output_root: Path,
    target_per_class: int,
    *,
    clean: bool = False,
    mode: str = "hardlink",
) -> dict[str, Any]:
    dataset_root, names = _resolve_dataset_root(dataset_yaml)
    if clean and output_root.exists():
        shutil.rmtree(output_root)
    for split in ("train", "val"):
        (output_root / "images" / split).mkdir(parents=True, exist_ok=True)
        (output_root / "labels" / split).mkdir(parents=True, exist_ok=True)

    selected: set[tuple[str, str]] = set()
    selected_counts: Counter[str] = Counter()
    available_counts: Counter[str] = Counter()
    copied_by_split: Counter[str] = Counter()
    image_classes: dict[tuple[str, str], set[str]] = {}

    for split in ("train", "val"):
        label_dir = dataset_root / "labels" / split
        for label_path in sorted(label_dir.glob("*.txt")):
            classes = _classes_for_label(label_path, names)
            if not classes:
                continue
            key = (split, label_path.stem)
            image_classes[key] = classes
            for class_name in classes:
                available_counts[class_name] += 1

    by_class: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
    for key, classes in image_classes.items():
        for class_name in classes:
            by_class[class_name].append(key)

    for class_name in sorted(names.values(), key=lambda name: available_counts.get(name, 0)):
        for key in by_class.get(class_name, []):
            if selected_counts[class_name] >= target_per_class:
                break
            if key in selected:
                continue
            selected.add(key)
            for present_class in image_classes[key]:
                selected_counts[present_class] += 1

    for split, stem in sorted(selected):
        src_label = dataset_root / "labels" / split / f"{stem}.txt"
        src_image = _find_image(dataset_root / "images" / split, stem)
        if src_image is None:
            continue
        _link_or_copy(src_image, output_root / "images" / split / src_image.name, mode)
        _link_or_copy(src_label, output_root / "labels" / split / src_label.name, mode)
        copied_by_split[split] += 1

    _write_dataset_yaml(output_root, names)
    report = {
        "source_dataset_yaml": dataset_yaml.as_posix(),
        "output_root": output_root.as_posix(),
        "target_per_class": target_per_class,
        "mode": mode,
        "selected_images": sum(copied_by_split.values()),
        "split_counts": dict(sorted(copied_by_split.items())),
        "available_image_counts_by_class": dict(sorted(available_counts.items())),
        "selected_image_counts_by_class": dict(sorted(selected_counts.items())),
    }
    (output_root / "balanced_subset_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a hardlinked/copy YOLO subset that prioritizes rare classes")
    parser.add_argument("--dataset-yaml", type=Path, default=Path("data/generated_aihub_yolo/road_hazard_sample/dataset.yaml"))
    parser.add_argument("--output-root", type=Path, default=Path("data/generated_aihub_yolo/road_hazard_balanced_subset"))
    parser.add_argument("--target-per-class", type=int, default=1000)
    parser.add_argument("--clean", action="store_true")
    parser.add_argument("--mode", choices=["hardlink", "copy"], default="hardlink")
    args = parser.parse_args()
    if args.target_per_class < 1:
        raise SystemExit("--target-per-class must be at least 1")
    report = create_balanced_subset(
        args.dataset_yaml,
        args.output_root,
        args.target_per_class,
        clean=args.clean,
        mode=args.mode,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
