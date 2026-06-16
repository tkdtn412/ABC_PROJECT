#!/usr/bin/env python3
"""Convert sampled AI Hub road CCTV datasets into a unified YOLO dataset.

The converter reads JSON and image files directly from AI Hub ZIP archives and
copies only a small requested sample. It intentionally avoids unpacking the full
downloaded datasets.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT_ROOT = PROJECT_ROOT / "data" / "aihub_downloads"
DEFAULT_OUTPUT_ROOT = PROJECT_ROOT / "data" / "generated_aihub_yolo" / "road_hazard_sample"

YOLO_CLASSES = [
    "crack",
    "pothole",
    "road_obstacle",
    "wildlife_gorani",
    "wildlife_boar",
    "manhole",
    "barrier",
    "traffic_safety_facility",
    "road_facility_damage",
]
CLASS_TO_ID = {name: idx for idx, name in enumerate(YOLO_CLASSES)}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


@dataclass(frozen=True)
class ZipMember:
    zip_path: Path
    member_name: str


@dataclass
class ConversionStats:
    label_zips: int = 0
    image_zips: int = 0
    json_files_seen: int = 0
    images_written: int = 0
    labels_written: int = 0
    missing_images: int = 0
    invalid_boxes: int = 0
    skipped_categories: int = 0
    class_counts: Counter[str] | None = None
    source_counts: Counter[str] | None = None
    split_counts: Counter[str] | None = None
    raw_category_counts: Counter[str] | None = None
    mapped_category_counts: Counter[str] | None = None
    missing_image_examples: list[dict[str, str]] | None = None

    def __post_init__(self) -> None:
        self.class_counts = self.class_counts or Counter()
        self.source_counts = self.source_counts or Counter()
        self.split_counts = self.split_counts or Counter()
        self.raw_category_counts = self.raw_category_counts or Counter()
        self.mapped_category_counts = self.mapped_category_counts or Counter()
        self.missing_image_examples = self.missing_image_examples or []


@dataclass(frozen=True)
class ConversionOptions:
    input_root: Path
    output_root: Path
    max_images: int
    dry_run: bool = False
    clean: bool = False
    per_source_quota: dict[str, int] | None = None
    train_ratio: float | None = None
    include_classes: set[str] | None = None
    exclude_classes: set[str] | None = None
    seed: int = 20260616
    summary_json: Path | None = None


def _is_label_zip(path: Path) -> bool:
    text = path.as_posix().lower()
    return any(token in text for token in ("annotation", "annotations", "라벨링", "라벨링데이터", "/tl", "/vl"))


def _is_image_zip(path: Path) -> bool:
    text = path.as_posix().lower()
    return any(token in text for token in ("images", "images_new", "원천데이터", "/ts", "/vs"))


def _split_for_path(path: Path) -> str:
    text = path.as_posix().lower()
    if "validation" in text or "2.validation" in text or "/vl" in text:
        return "val"
    return "train"


def _deterministic_split(key: str, train_ratio: float, seed: int) -> str:
    digest = hashlib.sha256(f"{seed}:{key}".encode("utf-8")).hexdigest()
    bucket = int(digest[:12], 16) / float(16**12 - 1)
    return "train" if bucket < train_ratio else "val"


def _dataset_key(path: Path) -> str:
    for part in path.parts:
        if part.startswith("dataset_"):
            return part
    return "unknown_dataset"


def _safe_stem(value: str) -> str:
    return Path(value.lstrip("/")).stem


def _stable_output_stem(source: str, split: str, label_zip: Path, json_member: str, image_name: str) -> str:
    key = f"{source}|{label_zip.as_posix()}|{json_member}|{image_name}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    return f"{source}__{split}__{_safe_stem(image_name)}__{digest}"


def _read_json_from_zip(zf: zipfile.ZipFile, member: str) -> dict[str, Any] | None:
    try:
        return json.loads(zf.read(member).decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError):
        return None


def _image_records(data: dict[str, Any]) -> list[dict[str, Any]]:
    images = data.get("images")
    if isinstance(images, dict):
        return [images]
    if isinstance(images, list):
        return [item for item in images if isinstance(item, dict)]
    return []


def _category_lookup(data: dict[str, Any]) -> dict[int, str]:
    categories = data.get("categories") or []
    lookup: dict[int, str] = {}
    if isinstance(categories, list):
        for category in categories:
            if not isinstance(category, dict):
                continue
            try:
                lookup[int(category["id"])] = str(category.get("name") or category.get("category_name") or "")
            except (KeyError, TypeError, ValueError):
                continue
    return lookup


def _unified_class(raw_name: str, annotation: dict[str, Any], source_hint: str) -> str | None:
    text = " ".join(
        str(value)
        for value in [
            raw_name,
            annotation.get("category_name"),
            annotation.get("name"),
            annotation.get("label"),
            annotation.get("type"),
            annotation.get("object_class"),
            annotation.get("species"),
            annotation.get("class"),
            annotation.get("family"),
            annotation.get("damage"),
            annotation.get("attributes"),
        ]
        if value
    ).lower()

    if "고라니" in text or "inermis" in text or "gorani" in text:
        return "wildlife_gorani"
    if "멧돼지" in text or re.search(r"\bboar\b", text) or "scrofa" in text:
        return "wildlife_boar"
    if "crack" in text or "균열" in text:
        return "crack"
    if "pothole" in text or "포트홀" in text:
        return "pothole"
    if "manhole" in text or "맨홀" in text:
        return "manhole"
    if "파손" in text or "damage" in text or "broken" in text:
        return "road_facility_damage"
    if "방호벽" in text or "barrier" in text or "중앙분리대" in text:
        return "barrier"
    if any(token in text for token in ("안내봉", "시선유도봉", "라바콘", "cone", "sign", "표지", "fence", "휀스", "제설함", "입간판", "pe드럼")):
        return "traffic_safety_facility"
    if any(token in text for token in ("stone", "box", "garbage", "sack", "doll", "road obstacle", "toa", "construction", "낙하", "적재", "쓰레기", "장애물")):
        return "road_obstacle"
    source_text = source_hint.lower()
    if "crack" in source_text or "균열" in source_text:
        return "crack"
    if "pothole" in source_text or "포트홀" in source_text:
        return "pothole"
    return None


def _bbox_from_annotation(annotation: dict[str, Any]) -> tuple[float, float, float, float] | None:
    bbox = annotation.get("bbox")
    if isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(v, (int, float)) for v in bbox):
        x, y, w, h = map(float, bbox)
        return x, y, w, h
    if (
        isinstance(bbox, list)
        and len(bbox) == 2
        and all(isinstance(point, list) and len(point) == 2 for point in bbox)
    ):
        x1, y1 = map(float, bbox[0])
        x2, y2 = map(float, bbox[1])
        return min(x1, x2), min(y1, y2), abs(x2 - x1), abs(y2 - y1)
    polyline = annotation.get("polyline")
    points: list[float] = []
    if isinstance(polyline, list):
        for line in polyline:
            if isinstance(line, list):
                points.extend(float(v) for v in line if isinstance(v, (int, float)))
    if len(points) >= 4:
        xs = points[0::2]
        ys = points[1::2]
        return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
    segmentation = annotation.get("segmentation")
    points = []
    if isinstance(segmentation, list):
        for segment in segmentation:
            if isinstance(segment, list):
                points.extend(float(v) for v in segment if isinstance(v, (int, float)))
    if len(points) >= 4:
        xs = points[0::2]
        ys = points[1::2]
        return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
    point = annotation.get("point") or annotation.get("points")
    if isinstance(point, list):
        if len(point) == 2 and all(isinstance(v, (int, float)) for v in point):
            x, y = map(float, point)
            return x - 12.0, y - 12.0, 24.0, 24.0
        flat_points: list[float] = []
        for item in point:
            if isinstance(item, list):
                flat_points.extend(float(v) for v in item if isinstance(v, (int, float)))
            elif isinstance(item, (int, float)):
                flat_points.append(float(item))
        if len(flat_points) == 2:
            x, y = flat_points
            return x - 12.0, y - 12.0, 24.0, 24.0
        if len(flat_points) >= 4:
            xs = flat_points[0::2]
            ys = flat_points[1::2]
            return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)
    return None


def _to_yolo_line(class_name: str, bbox: tuple[float, float, float, float], width: float, height: float) -> str | None:
    x, y, w, h = bbox
    if width <= 0 or height <= 0 or w <= 0 or h <= 0:
        return None
    x1 = max(0.0, min(width, x))
    y1 = max(0.0, min(height, y))
    x2 = max(0.0, min(width, x + w))
    y2 = max(0.0, min(height, y + h))
    clipped_w = x2 - x1
    clipped_h = y2 - y1
    if clipped_w <= 1 or clipped_h <= 1:
        return None
    cx = (x1 + x2) / 2 / width
    cy = (y1 + y2) / 2 / height
    nw = clipped_w / width
    nh = clipped_h / height
    return f"{CLASS_TO_ID[class_name]} {cx:.6f} {cy:.6f} {nw:.6f} {nh:.6f}"


def build_image_index(input_root: Path) -> tuple[dict[str, list[ZipMember]], int]:
    index: dict[str, list[ZipMember]] = defaultdict(list)
    image_zip_count = 0
    for zip_path in sorted(input_root.rglob("*.zip")):
        if not _is_image_zip(zip_path):
            continue
        image_zip_count += 1
        try:
            with zipfile.ZipFile(zip_path) as zf:
                for member in zf.namelist():
                    if Path(member).suffix.lower() in IMAGE_SUFFIXES:
                        index[Path(member).name].append(ZipMember(zip_path=zip_path, member_name=member))
        except zipfile.BadZipFile:
            continue
    return dict(index), image_zip_count


def resolve_image_member(image_index: dict[str, list[ZipMember]], image_name: str, source: str) -> ZipMember | None:
    candidates = image_index.get(Path(image_name).name, [])
    if not candidates:
        return None
    same_source = [candidate for candidate in candidates if _dataset_key(candidate.zip_path) == source]
    return same_source[0] if same_source else candidates[0]


def iter_label_zips(input_root: Path) -> list[Path]:
    return [path for path in sorted(input_root.rglob("*.zip")) if _is_label_zip(path)]


def convert_dataset(
    input_root: Path,
    output_root: Path,
    max_images: int,
    dry_run: bool,
    clean: bool,
    *,
    per_source_quota: dict[str, int] | None = None,
    train_ratio: float | None = None,
    include_classes: set[str] | None = None,
    exclude_classes: set[str] | None = None,
    seed: int = 20260616,
    summary_json: Path | None = None,
) -> ConversionStats:
    stats = ConversionStats()
    image_index, stats.image_zips = build_image_index(input_root)
    label_zips = iter_label_zips(input_root)
    stats.label_zips = len(label_zips)
    source_keys = sorted({_dataset_key(path) for path in label_zips}) or ["unknown_dataset"]
    per_source_limit = max(1, max_images // len(source_keys))
    source_limits = {source: per_source_limit for source in source_keys}
    for source, quota in (per_source_quota or {}).items():
        source_limits[source] = quota
    split_written: defaultdict[str, int] = defaultdict(int)
    source_written: defaultdict[str, int] = defaultdict(int)
    label_zip_written: defaultdict[Path, int] = defaultdict(int)
    label_zips_by_source: defaultdict[str, list[Path]] = defaultdict(list)
    for label_zip in label_zips:
        label_zips_by_source[_dataset_key(label_zip)].append(label_zip)
    fixed_quota_sources = set((per_source_quota or {}).keys())
    processed_members: set[tuple[Path, str]] = set()

    if not dry_run:
        if clean and output_root.exists():
            shutil.rmtree(output_root)
        for split in ("train", "val"):
            (output_root / "images" / split).mkdir(parents=True, exist_ok=True)
            (output_root / "labels" / split).mkdir(parents=True, exist_ok=True)

    open_image_zips: dict[Path, zipfile.ZipFile] = {}
    try:
        pass_number = 1
        while stats.images_written < max_images:
            wrote_this_pass = 0
            effective_source_limits = {
                source: (limit if source in fixed_quota_sources else min(max_images, per_source_limit * pass_number))
                for source, limit in source_limits.items()
            }
            wildlife_zip_limits = {
                label_zip: max(1, math.ceil(effective_source_limits[_dataset_key(label_zip)] / len(paths)))
                for source, paths in label_zips_by_source.items()
                if "wildlife" in source.lower() and len(paths) > 1
                for label_zip in paths
            }
            for label_zip in label_zips:
                source = _dataset_key(label_zip)
                if stats.images_written >= max_images:
                    break
                if source_written[source] >= effective_source_limits.get(source, per_source_limit):
                    continue
                wildlife_zip_limit = wildlife_zip_limits.get(label_zip)
                if wildlife_zip_limit is not None and label_zip_written[label_zip] >= wildlife_zip_limit:
                    continue
                try:
                    with zipfile.ZipFile(label_zip) as zf:
                        json_members = [name for name in zf.namelist() if name.lower().endswith(".json")]
                        for member in json_members:
                            if stats.images_written >= max_images:
                                break
                            if (label_zip, member) in processed_members:
                                continue
                            if source_written[source] >= effective_source_limits.get(source, per_source_limit):
                                break
                            if wildlife_zip_limit is not None and label_zip_written[label_zip] >= wildlife_zip_limit:
                                break
                            processed_members.add((label_zip, member))
                            stats.json_files_seen += 1
                            data = _read_json_from_zip(zf, member)
                            if not data:
                                continue
                            images = _image_records(data)
                            if not images:
                                continue
                            image = images[0]
                            image_name = str(image.get("file_name") or f"{_safe_stem(member)}.jpg")
                            image_member = resolve_image_member(image_index, image_name, source)
                            if image_member is None:
                                stats.missing_images += 1
                                if len(stats.missing_image_examples or []) < 20:
                                    stats.missing_image_examples.append({
                                        "source": source,
                                        "label_zip": label_zip.relative_to(input_root).as_posix() if label_zip.is_relative_to(input_root) else label_zip.name,
                                        "json_member": member,
                                        "image_name": Path(image_name).name,
                                    })
                                continue
                            width = float(image.get("width") or 0)
                            height = float(image.get("height") or 0)
                            category_lookup = _category_lookup(data)
                            label_lines: list[str] = []
                            for annotation in data.get("annotations") or []:
                                if not isinstance(annotation, dict):
                                    continue
                                raw_category = category_lookup.get(int(annotation.get("category_id") or 0), "")
                                if not raw_category:
                                    raw_category = str(annotation.get("category_name") or annotation.get("name") or annotation.get("label") or "")
                                if raw_category:
                                    stats.raw_category_counts[raw_category] += 1
                                class_name = _unified_class(raw_category, annotation, label_zip.as_posix())
                                if class_name is None:
                                    stats.skipped_categories += 1
                                    continue
                                stats.mapped_category_counts[f"{raw_category or '(source_hint)'} -> {class_name}"] += 1
                                if include_classes is not None and class_name not in include_classes:
                                    stats.skipped_categories += 1
                                    continue
                                if exclude_classes is not None and class_name in exclude_classes:
                                    stats.skipped_categories += 1
                                    continue
                                bbox = _bbox_from_annotation(annotation)
                                line = _to_yolo_line(class_name, bbox, width, height) if bbox else None
                                if line is None:
                                    stats.invalid_boxes += 1
                                    continue
                                label_lines.append(line)
                                stats.class_counts[class_name] += 1
                            if not label_lines:
                                continue
                            split = _deterministic_split(f"{source}:{member}:{image_name}", train_ratio, seed) if train_ratio is not None else _split_for_path(label_zip)
                            if not dry_run:
                                image_zip = open_image_zips.get(image_member.zip_path)
                                if image_zip is None:
                                    image_zip = zipfile.ZipFile(image_member.zip_path)
                                    open_image_zips[image_member.zip_path] = image_zip
                                suffix = Path(image_name).suffix.lower() or ".jpg"
                                out_stem = _stable_output_stem(source, split, label_zip, member, image_name)
                                image_out = output_root / "images" / split / f"{out_stem}{suffix}"
                                label_out = output_root / "labels" / split / f"{out_stem}.txt"
                                image_out.write_bytes(image_zip.read(image_member.member_name))
                                label_out.write_text("\n".join(label_lines) + "\n", encoding="utf-8")
                            split_written[split] += 1
                            source_written[source] += 1
                            label_zip_written[label_zip] += 1
                            stats.images_written += 1
                            stats.labels_written += len(label_lines)
                            stats.source_counts[source] += 1
                            stats.split_counts[split] += 1
                            wrote_this_pass += 1
                except zipfile.BadZipFile:
                    continue
            if wrote_this_pass == 0:
                break
            pass_number += 1
    finally:
        for zf in open_image_zips.values():
            zf.close()

    summary_options = {
        "input_root": input_root.as_posix(),
        "output_root": output_root.as_posix(),
        "max_images": max_images,
        "seed": seed,
        "train_ratio": train_ratio,
        "include_classes": sorted(include_classes) if include_classes else None,
        "exclude_classes": sorted(exclude_classes) if exclude_classes else None,
        "per_source_quota": per_source_quota or {},
    }
    if not dry_run:
        _write_dataset_yaml(output_root)
        _write_summary(summary_json or output_root / "conversion_summary.json", stats, dry_run=False, options=summary_options)
    elif summary_json is not None:
        _write_summary(summary_json, stats, dry_run=True, options=summary_options)
    return stats


def _write_dataset_yaml(output_root: Path) -> None:
    names = "\n".join(f"  {idx}: {name}" for idx, name in enumerate(YOLO_CLASSES))
    content = (
        "path: .\n"
        "train: images/train\n"
        "val: images/val\n"
        f"names:\n{names}\n"
    )
    (output_root / "dataset.yaml").write_text(content, encoding="utf-8")


def _write_summary(summary_path: Path, stats: ConversionStats, dry_run: bool, options: dict[str, Any] | None = None) -> None:
    payload = {
        "dry_run": dry_run,
        "options": options or {},
        "label_zips": stats.label_zips,
        "image_zips": stats.image_zips,
        "json_files_seen": stats.json_files_seen,
        "images": stats.images_written,
        "labels": stats.labels_written,
        "missing_images": stats.missing_images,
        "invalid_boxes": stats.invalid_boxes,
        "skipped_categories": stats.skipped_categories,
        "class_counts": dict(sorted((stats.class_counts or Counter()).items())),
        "source_counts": dict(sorted((stats.source_counts or Counter()).items())),
        "split_counts": dict(sorted((stats.split_counts or Counter()).items())),
        "raw_category_counts": dict(sorted((stats.raw_category_counts or Counter()).items())),
        "mapped_category_counts": dict(sorted((stats.mapped_category_counts or Counter()).items())),
        "missing_image_examples": stats.missing_image_examples or [],
    }
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def print_summary(stats: ConversionStats, dry_run: bool) -> None:
    print(f"dry_run={dry_run}")
    print(f"label_zips={stats.label_zips} image_zips={stats.image_zips} json_files_seen={stats.json_files_seen}")
    print(f"images={stats.images_written} labels={stats.labels_written}")
    print(f"missing_images={stats.missing_images} invalid_boxes={stats.invalid_boxes} skipped_categories={stats.skipped_categories}")
    print("split_counts=" + json.dumps(dict(stats.split_counts or {}), ensure_ascii=False, sort_keys=True))
    print("class_counts=" + json.dumps(dict(stats.class_counts or {}), ensure_ascii=False, sort_keys=True))
    print("source_counts=" + json.dumps(dict(stats.source_counts or {}), ensure_ascii=False, sort_keys=True))
    if stats.missing_image_examples:
        print("missing_image_examples=" + json.dumps(stats.missing_image_examples[:5], ensure_ascii=False, sort_keys=True))


def _parse_class_set(raw_values: list[str] | None, option_name: str) -> set[str] | None:
    if not raw_values:
        return None
    values: set[str] = set()
    for raw in raw_values:
        values.update(item.strip() for item in raw.split(",") if item.strip())
    unknown = sorted(values - set(YOLO_CLASSES))
    if unknown:
        raise SystemExit(f"{option_name} contains unknown classes: {', '.join(unknown)}")
    return values


def _parse_per_source_quota(raw_values: list[str] | None) -> dict[str, int]:
    quotas: dict[str, int] = {}
    for raw in raw_values or []:
        if "=" not in raw:
            raise SystemExit("--per-source-quota values must use SOURCE=N")
        source, value = raw.split("=", 1)
        source = source.strip()
        try:
            quota = int(value)
        except ValueError as exc:
            raise SystemExit(f"invalid quota for {source}: {value}") from exc
        if not source or quota < 1:
            raise SystemExit("--per-source-quota source must be non-empty and quota must be >= 1")
        quotas[source] = quota
    return quotas


def main() -> int:
    parser = argparse.ArgumentParser(description="Sample AI Hub road datasets into YOLO format without full extraction")
    parser.add_argument("--input-root", type=Path, default=DEFAULT_INPUT_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--max-images", type=int, default=80, help="Total sampled images across train/val")
    parser.add_argument("--dry-run", action="store_true", help="Inspect labels and image matches without writing dataset files")
    parser.add_argument("--clean", action="store_true", help="Delete the previous generated output before writing")
    parser.add_argument("--per-source-quota", action="append", default=[], metavar="SOURCE=N", help="Override max samples for a dataset key; can be repeated")
    parser.add_argument("--train-ratio", type=float, default=None, help="Deterministically split samples by this train ratio instead of AI Hub train/val folders")
    parser.add_argument("--include-class", action="append", default=[], help="Only include these unified classes; comma-separated or repeated")
    parser.add_argument("--exclude-class", action="append", default=[], help="Exclude these unified classes; comma-separated or repeated")
    parser.add_argument("--seed", type=int, default=20260616, help="Seed for deterministic train/val split when --train-ratio is used")
    parser.add_argument("--summary-json", type=Path, default=None, help="Write conversion summary JSON to this path")
    args = parser.parse_args()
    if args.max_images < 1:
        raise SystemExit("--max-images must be at least 1")
    if args.train_ratio is not None and not 0.0 < args.train_ratio < 1.0:
        raise SystemExit("--train-ratio must be greater than 0 and less than 1")
    include_classes = _parse_class_set(args.include_class, "--include-class")
    exclude_classes = _parse_class_set(args.exclude_class, "--exclude-class")
    if include_classes and exclude_classes and include_classes & exclude_classes:
        raise SystemExit("--include-class and --exclude-class cannot overlap")
    stats = convert_dataset(
        args.input_root,
        args.output_root,
        args.max_images,
        args.dry_run,
        args.clean,
        per_source_quota=_parse_per_source_quota(args.per_source_quota),
        train_ratio=args.train_ratio,
        include_classes=include_classes,
        exclude_classes=exclude_classes,
        seed=args.seed,
        summary_json=args.summary_json,
    )
    print_summary(stats, args.dry_run)
    if stats.images_written == 0:
        raise SystemExit("no samples were converted; inspect dataset ZIP layout")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
