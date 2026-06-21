#!/usr/bin/env python3
"""Merge YOLO detection datasets with hardlinks and prefixed filenames."""
from __future__ import annotations

import argparse
import json
import os
import shutil
from collections import Counter, defaultdict
from pathlib import Path

IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.bmp', '.webp'}
NAMES = {
    0: 'crack',
    1: 'pothole',
    2: 'road_obstacle',
    3: 'wildlife_gorani',
    4: 'wildlife_boar',
    5: 'manhole',
    6: 'barrier',
    7: 'traffic_safety_facility',
    8: 'road_facility_damage',
}


def link_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def find_image(images_dir: Path, stem: str) -> Path | None:
    for ext in IMAGE_EXTS:
        p = images_dir / f'{stem}{ext}'
        if p.exists():
            return p
        p2 = images_dir / f'{stem}{ext.upper()}'
        if p2.exists():
            return p2
    matches = list(images_dir.glob(stem + '.*'))
    for m in matches:
        if m.suffix.lower() in IMAGE_EXTS:
            return m
    return None


def count_label(path: Path, class_counts: Counter[str]) -> int:
    n = 0
    for line in path.read_text(encoding='utf-8', errors='ignore').splitlines():
        parts = line.split()
        if len(parts) >= 5:
            try:
                cls = int(float(parts[0]))
            except ValueError:
                continue
            class_counts[NAMES.get(cls, str(cls))] += 1
            n += 1
    return n


def merge_dataset(src_root: Path, prefix: str, out_root: Path, summary: dict) -> None:
    for split in ('train', 'val'):
        src_img_dir = src_root / 'images' / split
        src_lbl_dir = src_root / 'labels' / split
        if not src_lbl_dir.exists():
            continue
        for lbl in sorted(src_lbl_dir.glob('*.txt')):
            img = find_image(src_img_dir, lbl.stem)
            if img is None:
                summary['missing_images'].append(str(lbl))
                continue
            new_stem = f'{prefix}_{lbl.stem}'
            out_img = out_root / 'images' / split / f'{new_stem}{img.suffix.lower()}'
            out_lbl = out_root / 'labels' / split / f'{new_stem}.txt'
            link_file(img, out_img)
            link_file(lbl, out_lbl)
            objects = count_label(lbl, summary['class_counts'])
            summary['datasets'][prefix]['images'] += 1
            summary['datasets'][prefix]['labels'] += 1
            summary['datasets'][prefix]['objects'] += objects
            summary['split_counts'][split]['images'] += 1
            summary['split_counts'][split]['labels'] += 1
            summary['split_counts'][split]['objects'] += objects


def write_yaml(out_root: Path) -> None:
    lines = ['path: .', 'train: images/train', 'val: images/val', 'names:']
    for idx, name in NAMES.items():
        lines.append(f'  {idx}: {name}')
    (out_root / 'dataset.yaml').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', action='append', required=True, help='prefix=path')
    parser.add_argument('--output-root', required=True)
    parser.add_argument('--clean', action='store_true')
    parser.add_argument('--summary-json')
    args = parser.parse_args()

    out_root = Path(args.output_root).resolve()
    if args.clean and out_root.exists():
        shutil.rmtree(out_root)
    out_root.mkdir(parents=True, exist_ok=True)

    summary = {
        'output_root': str(out_root),
        'sources': [],
        'datasets': defaultdict(lambda: {'images': 0, 'labels': 0, 'objects': 0}),
        'split_counts': defaultdict(lambda: {'images': 0, 'labels': 0, 'objects': 0}),
        'class_counts': Counter(),
        'missing_images': [],
    }
    for source in args.source:
        if '=' not in source:
            raise SystemExit(f'--source must be prefix=path: {source}')
        prefix, path_text = source.split('=', 1)
        src = Path(path_text).resolve()
        if not (src / 'dataset.yaml').exists():
            raise SystemExit(f'missing dataset.yaml: {src}')
        summary['sources'].append({'prefix': prefix, 'path': str(src)})
        merge_dataset(src, prefix, out_root, summary)

    write_yaml(out_root)
    summary['datasets'] = dict(summary['datasets'])
    summary['split_counts'] = dict(summary['split_counts'])
    summary['class_counts'] = dict(summary['class_counts'].most_common())
    summary['totals'] = {
        'images': sum(v['images'] for v in summary['split_counts'].values()),
        'labels': sum(v['labels'] for v in summary['split_counts'].values()),
        'objects': sum(v['objects'] for v in summary['split_counts'].values()),
        'missing_images': len(summary['missing_images']),
    }
    summary_path = Path(args.summary_json) if args.summary_json else out_root / 'combined_summary.json'
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(summary['totals'], ensure_ascii=False))
    print(f'wrote {summary_path}')


if __name__ == '__main__':
    main()
