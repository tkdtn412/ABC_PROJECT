#!/usr/bin/env python3
"""Inventory downloaded AI Hub ZIP structure without extracting source data."""
from __future__ import annotations

import argparse
import json
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT_ROOT = PROJECT_ROOT / "data" / "aihub_downloads"
DEFAULT_REPORT_JSON = PROJECT_ROOT / "data" / "generated_aihub_yolo" / "aihub_zip_inventory_20260616.json"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def _dataset_key(path: Path) -> str:
    for part in path.parts:
        if part.startswith("dataset_"):
            return part
    return "unknown_dataset"


def _is_label_like(path: Path) -> bool:
    text = path.as_posix().lower()
    return any(token in text for token in ("annotation", "annotations", "라벨링", "라벨링데이터", "/tl", "/vl"))


def _is_image_like(path: Path) -> bool:
    text = path.as_posix().lower()
    return any(token in text for token in ("images", "images_new", "원천데이터", "/ts", "/vs"))


def _annotation_image_stem(member_name: str) -> str:
    stem = Path(member_name).stem
    for suffix in ("_BBOX", "_PLINE"):
        if stem.endswith(suffix):
            return stem[: -len(suffix)]
    return stem


def build_inventory(input_root: Path, *, max_examples_per_dataset: int = 5) -> dict[str, Any]:
    datasets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "zip_files": 0,
            "label_like_zips": 0,
            "image_like_zips": 0,
            "json_members": 0,
            "image_members": 0,
            "bad_zips": 0,
            "examples": [],
            "_label_stems": set(),
            "_image_stems": set(),
        }
    )
    totals = {
        "zip_files": 0,
        "label_like_zips": 0,
        "image_like_zips": 0,
        "json_members": 0,
        "image_members": 0,
        "bad_zips": 0,
    }

    for zip_path in sorted(input_root.rglob("*.zip")):
        key = _dataset_key(zip_path)
        dataset = datasets[key]
        dataset["zip_files"] += 1
        totals["zip_files"] += 1
        label_like = _is_label_like(zip_path)
        image_like = _is_image_like(zip_path)
        if label_like:
            dataset["label_like_zips"] += 1
            totals["label_like_zips"] += 1
        if image_like:
            dataset["image_like_zips"] += 1
            totals["image_like_zips"] += 1

        try:
            with zipfile.ZipFile(zip_path) as zf:
                names = zf.namelist()
        except zipfile.BadZipFile:
            dataset["bad_zips"] += 1
            totals["bad_zips"] += 1
            continue

        json_members = [name for name in names if name.lower().endswith(".json")]
        image_members = [name for name in names if Path(name).suffix.lower() in IMAGE_SUFFIXES]
        dataset["json_members"] += len(json_members)
        dataset["image_members"] += len(image_members)
        if label_like:
            dataset["_label_stems"].update(_annotation_image_stem(name) for name in json_members)
        if image_like:
            dataset["_image_stems"].update(_annotation_image_stem(name) for name in image_members)
        totals["json_members"] += len(json_members)
        totals["image_members"] += len(image_members)
        if len(dataset["examples"]) < max_examples_per_dataset:
            try:
                zip_display = zip_path.relative_to(input_root).as_posix()
            except ValueError:
                zip_display = zip_path.as_posix()
            dataset["examples"].append(
                {
                    "zip": zip_display,
                    "json_members": len(json_members),
                    "image_members": len(image_members),
                    "sample_members": (json_members or image_members or names)[:3],
                }
            )

    cleaned_datasets: dict[str, dict[str, Any]] = {}
    for key in sorted(datasets):
        dataset = dict(datasets[key])
        label_stems = dataset.pop("_label_stems")
        image_stems = dataset.pop("_image_stems")
        label_only = sorted(label_stems - image_stems)
        image_only = sorted(image_stems - label_stems)
        dataset["member_stem_matching"] = {
            "label_stems": len(label_stems),
            "image_stems": len(image_stems),
            "intersection": len(label_stems & image_stems),
            "label_only": len(label_only),
            "image_only": len(image_only),
            "label_only_examples": label_only[:10],
            "image_only_examples": image_only[:10],
        }
        cleaned_datasets[key] = dataset

    return {
        "root": input_root.as_posix(),
        "totals": totals,
        "datasets": cleaned_datasets,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect AI Hub ZIP inventory without extracting archives")
    parser.add_argument("--input-root", type=Path, default=DEFAULT_INPUT_ROOT)
    parser.add_argument("--report-json", type=Path, default=DEFAULT_REPORT_JSON)
    parser.add_argument("--max-examples-per-dataset", type=int, default=5)
    args = parser.parse_args()
    if args.max_examples_per_dataset < 0:
        raise SystemExit("--max-examples-per-dataset must be >= 0")

    report = build_inventory(args.input_root, max_examples_per_dataset=args.max_examples_per_dataset)
    args.report_json.parent.mkdir(parents=True, exist_ok=True)
    args.report_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["totals"]["bad_zips"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
