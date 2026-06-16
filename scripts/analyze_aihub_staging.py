#!/usr/bin/env python3
"""Parallel read-only analysis tasks for extracted AI Hub staging datasets."""
from __future__ import annotations

import argparse
import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

STAGING = Path('/home/jjy_laptop/hrd/ABC_PROJECT_PENDING_DOWNLOADS')
REPORTS = STAGING / 'reports'
IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.bmp', '.webp'}
LABEL_EXTS = {'.json', '.xml', '.txt'}
TARGET_CLASSES = [
    'crack', 'pothole', 'road_obstacle', 'wildlife_gorani', 'wildlife_boar',
    'manhole', 'barrier', 'traffic_safety_facility', 'road_facility_damage'
]


def iter_dataset_dirs(root: Path):
    for p in sorted(root.iterdir()):
        if p.is_dir() and p.name.startswith('dataset_'):
            yield p


def limited_files(root: Path, suffixes: set[str], limit: int | None = None):
    count = 0
    for p in root.rglob('*'):
        if p.is_file() and p.suffix.lower() in suffixes:
            yield p
            count += 1
            if limit is not None and count >= limit:
                return


def load_json(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding='utf-8', errors='ignore'))
    except Exception:
        return None


def get_categories(data: Any) -> list[str]:
    out: list[str] = []
    if isinstance(data, dict):
        cats = data.get('categories') or data.get('category') or data.get('classes')
        if isinstance(cats, list):
            for c in cats:
                if isinstance(c, dict):
                    name = c.get('name') or c.get('category_name') or c.get('class') or c.get('label')
                    if name:
                        out.append(str(name))
                elif isinstance(c, str):
                    out.append(c)
        for key in ('annotations', 'objects', 'labels'):
            vals = data.get(key)
            if isinstance(vals, list):
                for obj in vals[:200]:
                    if isinstance(obj, dict):
                        for k in ('category_name', 'class_name', 'label', 'name', 'category'):
                            if obj.get(k):
                                out.append(str(obj[k]))
    return out


def json_shape(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {'type': type(data).__name__}
    ann_value = data.get('annotations')
    img_value = data.get('images')
    cat_value = data.get('categories')
    ann = ann_value if isinstance(ann_value, list) else []
    imgs = img_value if isinstance(img_value, list) else []
    cats = cat_value if isinstance(cat_value, list) else []
    sample_ann = ann[0] if ann and isinstance(ann[0], dict) else {}
    sample_img = imgs[0] if imgs and isinstance(imgs[0], dict) else {}
    return {
        'keys': sorted(map(str, data.keys())),
        'images_count': len(imgs),
        'annotations_count': len(ann),
        'categories_count': len(cats),
        'annotation_keys': sorted(map(str, sample_ann.keys())),
        'image_keys': sorted(map(str, sample_img.keys())),
        'has_bbox': 'bbox' in sample_ann,
        'has_segmentation': 'segmentation' in sample_ann,
    }


def task_schema() -> None:
    result = {'datasets': {}, 'target_classes': TARGET_CLASSES}
    md = ['# 새 AI Hub 데이터셋 구조/category 분석', '']
    for ds in iter_dataset_dirs(STAGING):
        cat_counter: Counter[str] = Counter()
        shapes = []
        samples = []
        for jp in limited_files(ds, {'.json'}, limit=300):
            data = load_json(jp)
            if data is None:
                continue
            cats = get_categories(data)
            cat_counter.update(cats)
            if len(shapes) < 8:
                shapes.append({'path': str(jp), **json_shape(data)})
                samples.append(str(jp))
        result['datasets'][ds.name] = {
            'sampled_json_files': len(list(limited_files(ds, {'.json'}, limit=300))),
            'categories': dict(cat_counter.most_common()),
            'shapes': shapes,
        }
        md += [f'## {ds.name}', f'- category 후보 수: {len(cat_counter)}', '- 상위 category:']
        for name, cnt in cat_counter.most_common(40):
            md.append(f'  - {name}: {cnt}')
        md.append('- JSON 구조 샘플:')
        for s in shapes[:5]:
            md.append(f"  - `{s['path']}` keys={s.get('keys')} ann_keys={s.get('annotation_keys')} has_bbox={s.get('has_bbox')} has_segmentation={s.get('has_segmentation')}")
        md.append('')
    write_reports('schema_category_analysis', result, md)


def image_stems(ds: Path) -> tuple[set[str], int]:
    stems = set(); total = 0
    for p in limited_files(ds, IMAGE_EXTS):
        stems.add(p.stem); total += 1
    return stems, total


def label_refs_from_json(path: Path, data: Any) -> set[str]:
    refs = {path.stem}
    if isinstance(data, dict):
        imgs = data.get('images')
        if isinstance(imgs, list):
            for im in imgs:
                if isinstance(im, dict):
                    for k in ('file_name', 'filename', 'path', 'image_path', 'name'):
                        if im.get(k):
                            refs.add(Path(str(im[k])).stem)
        for k in ('image', 'imagePath', 'image_path', 'file_name', 'filename'):
            if data.get(k):
                refs.add(Path(str(data[k])).stem)
    return refs


def task_matching() -> None:
    result = {'datasets': {}}
    md = ['# 새 AI Hub 이미지-라벨 매칭 분석', '']
    for ds in iter_dataset_dirs(STAGING):
        stems, image_count = image_stems(ds)
        json_count = 0; matched = 0; refs_total = 0; examples = []
        for jp in limited_files(ds, {'.json'}):
            json_count += 1
            data = load_json(jp)
            refs = label_refs_from_json(jp, data)
            refs_total += len(refs)
            ok = any(r in stems for r in refs)
            if ok:
                matched += 1
            elif len(examples) < 20:
                examples.append({'json': str(jp), 'refs': sorted(list(refs))[:5]})
        rate = round((matched / json_count * 100), 2) if json_count else 0
        result['datasets'][ds.name] = {
            'images': image_count, 'json_labels': json_count, 'matched_json': matched,
            'match_rate_pct': rate, 'unmatched_examples': examples,
        }
        md += [f'## {ds.name}', f'- 이미지: {image_count}', f'- JSON 라벨: {json_count}', f'- 매칭 성공 JSON: {matched}', f'- 매칭률: {rate}%', '- 실패 예시:']
        for ex in examples[:10]:
            md.append(f"  - `{ex['json']}` refs={ex['refs']}")
        md.append('')
    write_reports('image_label_matching_analysis', result, md)


def propose_mapping(name: str) -> tuple[str, str, str]:
    s = name.lower().replace(' ', '_')
    hangul = name
    rules = [
        (r'pot|pothole|포트|파임|꺼짐', 'pothole', 'high'),
        (r'crack|균열|종방향|횡방향|거북등', 'crack', 'high'),
        (r'고라니|gorani|deer|노루', 'wildlife_gorani', 'high'),
        (r'멧돼지|boar|wild_boar', 'wildlife_boar', 'high'),
        (r'manhole|맨홀', 'manhole', 'high'),
        (r'barrier|방호|가드레일|guardrail|중앙분리', 'barrier', 'medium'),
        (r'표지|sign|신호|signal|볼라드|bollard|안전|facility|시설', 'traffic_safety_facility', 'medium'),
        (r'파손|damage|broken|훼손', 'road_facility_damage', 'medium'),
        (r'obstacle|장애|낙하|debris|fallen', 'road_obstacle', 'medium'),
    ]
    both = s + ' ' + hangul
    for pat, target, conf in rules:
        if re.search(pat, both):
            return target, conf, f'pattern:{pat}'
    return 'review_needed', 'low', 'no direct rule'


def task_mapping() -> None:
    cats = Counter()
    by_dataset: dict[str, Counter[str]] = defaultdict(Counter)
    for ds in iter_dataset_dirs(STAGING):
        for jp in limited_files(ds, {'.json'}, limit=1000):
            data = load_json(jp)
            for c in get_categories(data):
                cats[c] += 1; by_dataset[ds.name][c] += 1
    proposals = []
    for name, cnt in cats.most_common():
        target, conf, reason = propose_mapping(name)
        proposals.append({'source_category': name, 'count_seen': cnt, 'proposed_yolo_class': target, 'confidence': conf, 'decision': 'include' if target in TARGET_CLASSES and conf != 'low' else 'review_needed', 'reason': reason})
    result = {'target_classes': TARGET_CLASSES, 'proposals': proposals, 'by_dataset': {k: dict(v.most_common()) for k, v in by_dataset.items()}}
    md = ['# 새 AI Hub 클래스 매핑 초안', '', '| source | count | proposed | confidence | decision | reason |', '|---|---:|---|---|---|---|']
    for p in proposals[:300]:
        md.append(f"| {p['source_category']} | {p['count_seen']} | {p['proposed_yolo_class']} | {p['confidence']} | {p['decision']} | {p['reason']} |")
    write_reports('class_mapping_proposal', result, md)


def write_reports(stem: str, result: dict, md_lines: list[str]) -> None:
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / f'{stem}.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    (REPORTS / f'{stem}.md').write_text('\n'.join(md_lines) + '\n', encoding='utf-8')
    print(f'wrote {REPORTS / (stem + ".md")}')


def update_status(task: str, status: str) -> None:
    path = REPORTS / 'cpu_10k_conversion_status.json'
    data = {}
    if path.exists():
        try: data = json.loads(path.read_text(encoding='utf-8'))
        except Exception: data = {}
    data.setdefault('stages', {})[task] = status
    data['updated_at'] = __import__('time').strftime('%Y-%m-%d %H:%M:%S')
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('task', choices=['schema_analysis', 'matching_analysis', 'class_mapping'])
    args = parser.parse_args()
    update_status(args.task, 'running')
    try:
        if args.task == 'schema_analysis': task_schema()
        elif args.task == 'matching_analysis': task_matching()
        elif args.task == 'class_mapping': task_mapping()
    except Exception:
        update_status(args.task, 'check')
        raise
    update_status(args.task, 'done')


if __name__ == '__main__':
    main()
