#!/usr/bin/env python3
"""Wait for the AI Hub download process, then write a lightweight verification report.

This watcher sleeps while downloads/extraction run. After the download process exits,
it scans staged extracted data and reports counts without printing secrets.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

STAGING_ROOT = Path("/home/jjy_laptop/hrd/ABC_PROJECT_PENDING_DOWNLOADS")
REPORT_DIR = STAGING_ROOT / "reports"
DOWNLOAD_PID = int(sys.argv[1]) if len(sys.argv) > 1 else 16461
POLL_SECONDS = 60

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
LABEL_EXTS = {".json", ".txt", ".xml"}


def is_pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def disk_snapshot() -> dict:
    c = shutil.disk_usage("/mnt/c")
    w = shutil.disk_usage("/")
    return {
        "c_free_gb": round(c.free / 1024**3, 2),
        "c_total_gb": round(c.total / 1024**3, 2),
        "wsl_free_gb": round(w.free / 1024**3, 2),
    }


def file_counts(root: Path) -> dict:
    counts = Counter()
    dataset_counts: dict[str, Counter] = defaultdict(Counter)
    largest: list[tuple[int, str]] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        suffix = path.suffix.lower()
        rel = path.relative_to(root)
        dataset = rel.parts[0] if rel.parts else "unknown"
        counts["files"] += 1
        counts["bytes"] += size
        dataset_counts[dataset]["files"] += 1
        dataset_counts[dataset]["bytes"] += size
        if suffix in IMAGE_EXTS:
            counts["images"] += 1
            dataset_counts[dataset]["images"] += 1
        elif suffix in LABEL_EXTS:
            counts["labels_or_json"] += 1
            dataset_counts[dataset]["labels_or_json"] += 1
        elif suffix == ".zip":
            counts["zip_remaining"] += 1
            dataset_counts[dataset]["zip_remaining"] += 1
        elif path.name.startswith("download") and suffix == ".tar":
            counts["tar_remaining"] += 1
            dataset_counts[dataset]["tar_remaining"] += 1
        largest.append((size, str(path)))
    largest.sort(reverse=True)
    return {
        "total": dict(counts),
        "by_dataset": {k: dict(v) for k, v in sorted(dataset_counts.items())},
        "largest_files": [{"gb": round(s / 1024**3, 3), "path": p} for s, p in largest[:20]],
    }


def sample_json_shapes(root: Path, limit: int = 12) -> list[dict]:
    samples: list[dict] = []
    for path in root.rglob("*.json"):
        if len(samples) >= limit:
            break
        try:
            import json as json_module
            data = json_module.loads(path.read_text(errors="ignore")[:2_000_000])
            if isinstance(data, dict):
                keys = list(data.keys())[:20]
                categories = data.get("categories")
                annotations = data.get("annotations")
                images = data.get("images")
                samples.append({
                    "path": str(path),
                    "top_keys": keys,
                    "categories_len": len(categories) if isinstance(categories, list) else None,
                    "annotations_len": len(annotations) if isinstance(annotations, list) else None,
                    "images_len": len(images) if isinstance(images, list) else None,
                })
        except Exception as exc:
            samples.append({"path": str(path), "error": type(exc).__name__})
    return samples


def write_report() -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_json = REPORT_DIR / f"post_download_verification_{now}.json"
    report_md = REPORT_DIR / f"post_download_verification_{now}.md"
    data = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "staging_root": str(STAGING_ROOT),
        "disk": disk_snapshot(),
        "counts": file_counts(STAGING_ROOT),
        "json_samples": sample_json_shapes(STAGING_ROOT),
    }
    report_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    total = data["counts"]["total"]
    lines = [
        "# AI Hub 다운로드 후 자동 검증 보고서",
        "",
        f"생성시각: {data['created_at']}",
        f"staging: `{STAGING_ROOT}`",
        "",
        "## 요약",
        f"- 전체 파일: {total.get('files', 0):,}",
        f"- 이미지 파일: {total.get('images', 0):,}",
        f"- 라벨/JSON/XML/TXT: {total.get('labels_or_json', 0):,}",
        f"- 남은 zip: {total.get('zip_remaining', 0):,}",
        f"- 남은 tar: {total.get('tar_remaining', 0):,}",
        f"- C: 여유공간: {data['disk']['c_free_gb']}GB",
        "",
        "## 데이터셋별 카운트",
    ]
    for name, c in data["counts"]["by_dataset"].items():
        lines.append(f"- {name}: files {c.get('files',0):,}, images {c.get('images',0):,}, labels/json {c.get('labels_or_json',0):,}, size {c.get('bytes',0)/1024**3:.2f}GB")
    lines += ["", "## JSON 샘플 구조"]
    for s in data["json_samples"]:
        lines.append(f"- `{s.get('path')}` keys={s.get('top_keys')} categories={s.get('categories_len')} annotations={s.get('annotations_len')} images={s.get('images_len')}")
    lines += ["", f"JSON 상세 보고서: `{report_json}`", ""]
    report_md.write_text("\n".join(lines), encoding="utf-8")
    return report_md


def main() -> int:
    print(f"post-verifier waiting for pid={DOWNLOAD_PID}", flush=True)
    while is_pid_running(DOWNLOAD_PID):
        print(f"waiting {datetime.now().strftime('%H:%M:%S')} disk={disk_snapshot()}", flush=True)
        time.sleep(POLL_SECONDS)
    print("download process ended; starting verification", flush=True)
    report = write_report()
    print(f"verification_report={report}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
