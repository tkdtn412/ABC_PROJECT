#!/usr/bin/env python3
"""Safely stage selected AI Hub road datasets with disk guards.

- Does not print API keys.
- Downloads only selected filekeys, never whole datasets by default.
- Can extract verified zip files and delete archives after successful extraction.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
AIHUBSHELL = PROJECT_ROOT / "tools" / "aihubshell"
DEFAULT_STAGING_ROOT = Path("/home/jjy_laptop/hrd/ABC_PROJECT_PENDING_DOWNLOADS")
DEFAULT_ENV_FILES = [
    Path("/home/jjy_laptop/hrd/ABC_PROJECT/env.txt"),
    Path("/mnt/c/Users/wjswp/OneDrive/Desktop/env.txt"),
    Path("/mnt/c/Users/wjswp/OneDrive/문서/카카오톡 받은 파일/헤르메스env.txt"),
]


@dataclass(frozen=True)
class DownloadItem:
    phase: int
    dataset_key: str
    dataset_name: str
    file_key: str
    label: str
    expected_size_gb: float
    priority: int
    useful_reason: str


ITEMS: list[DownloadItem] = [
    # Phase 1: selected source+label pairs for structure/YOLO compatibility.
    DownloadItem(1, "71583", "static_object_update", "490043", "Validation source VS.zip", 27.0, 10, "static road objects/road-state validation images"),
    DownloadItem(1, "71583", "static_object_update", "490044", "Validation label VL.zip", 0.015, 11, "matching validation labels"),
    DownloadItem(1, "71583", "static_object_update", "490042", "Training label TL.zip", 0.114, 12, "label schema check without 218GB split training source"),
    DownloadItem(1, "71786", "road_facility_video", "547017", "Validation local-road urban source", 0.079, 20, "small road-facility image shard"),
    DownloadItem(1, "71786", "road_facility_video", "547022", "Validation local-road urban label", 0.001, 21, "matching labels"),
    DownloadItem(1, "71786", "road_facility_video", "547007", "Training local-road urban source", 0.689, 22, "smallest training source shard"),
    DownloadItem(1, "71786", "road_facility_video", "547012", "Training local-road urban label", 0.001, 23, "matching labels"),
    DownloadItem(1, "71570", "day_expressway", "494804", "Validation source VS.zip", 34.0, 30, "day expressway generalization validation images"),
    DownloadItem(1, "71570", "day_expressway", "494805", "Validation label VL.zip", 0.023, 31, "matching validation labels"),
    DownloadItem(1, "71570", "day_expressway", "494803", "Training label TL.zip", 0.193, 32, "label schema check without 261GB split training source"),
    DownloadItem(1, "71567", "night_urban", "485829", "Validation source VS.zip", 27.0, 40, "night-road generalization validation images"),
    DownloadItem(1, "71567", "night_urban", "485828", "Validation label VL.zip", 0.030, 41, "matching validation labels"),
    DownloadItem(1, "71567", "night_urban", "485827", "Training label TL.zip", 0.234, 42, "label schema check without 211GB split training source"),
    DownloadItem(1, "71567", "night_urban", "485823", "Other metadata", 0.306, 43, "metadata/calibration class reference if present"),
    # Phase 2: additional medium 71786 validation shards only after small shard compatibility.
    DownloadItem(2, "71786", "road_facility_video", "547013", "Validation highway rural source", 6.0, 50, "highway facility coverage"),
    DownloadItem(2, "71786", "road_facility_video", "547018", "Validation highway rural label", 0.018, 51, "matching labels"),
    DownloadItem(2, "71786", "road_facility_video", "547015", "Validation national-road urban source", 1.0, 52, "urban national-road coverage"),
    DownloadItem(2, "71786", "road_facility_video", "547020", "Validation national-road urban label", 0.003, 53, "matching labels"),
    DownloadItem(2, "71786", "road_facility_video", "547016", "Validation local-road rural source", 2.0, 54, "rural local-road coverage"),
    DownloadItem(2, "71786", "road_facility_video", "547021", "Validation local-road rural label", 0.004, 55, "matching labels"),
    DownloadItem(2, "71786", "road_facility_video", "547014", "Validation national-road rural source", 10.0, 56, "larger national-road coverage if disk allows"),
    DownloadItem(2, "71786", "road_facility_video", "547019", "Validation national-road rural label", 0.027, 57, "matching labels"),
]

EXCLUDED_WHOLE_DATASET_ITEMS = [
    "71583 Training source split set: TS.z01 100GB + TS.z02 100GB + TS.zip 18GB",
    "71570 Training source split set: TS.z01 100GB + TS.z02 100GB + TS.zip 61GB",
    "71567 Training source split set: TS.z01 100GB + TS.z02 100GB + TS.zip 11GB",
    "71786 Other_1..Other_16: TB-scale and not target-priority for YOLO road hazard MVP",
]


def load_env_key(env_files: list[Path]) -> str | None:
    if os.environ.get("AIHUB_APIKEY"):
        return os.environ["AIHUB_APIKEY"].strip()
    if os.environ.get("AIHUB_API_KEY"):
        return os.environ["AIHUB_API_KEY"].strip()
    for path in env_files:
        if not path.exists():
            continue
        text = path.read_text(errors="ignore")
        raw_candidates: list[str] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            match = re.match(r"^(?:export\s+)?(AIHUB_APIKEY|AIHUB_API_KEY)\s*=\s*(.+)$", stripped)
            if match:
                return match.group(2).strip().strip("'\"")
            if "=" not in stripped and re.fullmatch(r"[A-Za-z0-9_\-]{30,}", stripped):
                raw_candidates.append(stripped)
        if len(raw_candidates) == 1:
            return raw_candidates[0]
    return None


def free_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / 1024**3


def dir_size_gb(path: Path) -> float:
    if not path.exists():
        return 0.0
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total / 1024**3


def remove_stale_tars(staging_root: Path, dry_run: bool) -> None:
    for pattern in ("download.tar", "download_*.tar"):
        for path in staging_root.rglob(pattern):
            print(f"stale_tar_candidate {path} {path.stat().st_size / 1024**3:.2f}GB")
            if not dry_run:
                path.unlink(missing_ok=True)


def zip_is_valid(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            bad = zf.testzip()
            return bad is None
    except zipfile.BadZipFile:
        return False


def extract_and_optionally_delete(target_dir: Path, delete_archives: bool, min_c_free_gb: float) -> bool:
    zip_files = sorted(p for p in target_dir.rglob("*.zip") if p.stat().st_size > 1024)
    if not zip_files:
        print(f"FAIL extract_no_zip target={target_dir}")
        return False
    extract_root = target_dir / "extracted"
    extract_root.mkdir(exist_ok=True)
    for zpath in zip_files:
        marker = extract_root / f".{zpath.stem}.extracted.ok"
        if marker.exists():
            print(f"SKIP extracted_existing zip={zpath.name}")
            if delete_archives and zpath.exists():
                zpath.unlink()
                print(f"DELETE archive_after_existing_extract zip={zpath.name}")
            continue
        if free_gb(Path("/mnt/c")) < min_c_free_gb:
            print(f"STOP extract_disk_guard c_free={free_gb(Path('/mnt/c')):.1f}GB min={min_c_free_gb:.1f}GB zip={zpath}")
            return False
        if not zip_is_valid(zpath):
            print(f"FAIL invalid_zip zip={zpath}")
            return False
        dest = extract_root / zpath.stem
        dest.mkdir(exist_ok=True)
        print(f"EXTRACT zip={zpath.name} dest={dest}")
        with zipfile.ZipFile(zpath) as zf:
            zf.extractall(dest)
        # Basic sanity: at least one extracted file.
        if not any(p.is_file() for p in dest.rglob("*")):
            print(f"FAIL empty_extract zip={zpath}")
            return False
        marker.write_text("ok\n", encoding="utf-8")
        if delete_archives:
            zpath.unlink()
            print(f"DELETE archive_after_extract zip={zpath.name}")
    return True


def existing_ok(target_dir: Path, require_extracted: bool) -> bool:
    if require_extracted and (target_dir / "extracted").exists() and any((target_dir / "extracted").rglob("*.ok")):
        return True
    return any(p.suffix.lower() == ".zip" and p.stat().st_size > 1024 for p in target_dir.rglob("*"))


def download_item(
    item: DownloadItem,
    key: str,
    staging_root: Path,
    min_c_free_gb: float,
    dry_run: bool,
    extract: bool,
    delete_archives: bool,
) -> bool:
    c_free = free_gb(Path("/mnt/c"))
    if c_free < min_c_free_gb + item.expected_size_gb * 1.8:
        print(
            f"STOP disk_guard dataset={item.dataset_key} filekey={item.file_key} "
            f"c_free={c_free:.1f}GB expected={item.expected_size_gb:.1f}GB min_c_free={min_c_free_gb:.1f}GB"
        )
        return False
    target_dir = staging_root / f"dataset_{item.dataset_key}_{item.dataset_name}" / f"filekey_{item.file_key}"
    target_dir.mkdir(parents=True, exist_ok=True)
    if existing_ok(target_dir, require_extracted=extract and delete_archives):
        print(f"SKIP existing dataset={item.dataset_key} filekey={item.file_key} path={target_dir}")
        return True
    cmd = [str(AIHUBSHELL), "-mode", "d", "-datasetkey", item.dataset_key, "-filekey", item.file_key, "-aihubapikey", key]
    print(
        f"START phase={item.phase} dataset={item.dataset_key} filekey={item.file_key} "
        f"label={item.label!r} c_free={c_free:.1f}GB target={target_dir}"
    )
    if dry_run:
        return True
    log_path = target_dir / "download.log"
    with log_path.open("w", encoding="utf-8", errors="ignore") as log:
        proc = subprocess.run(cmd, cwd=target_dir, stdout=log, stderr=subprocess.STDOUT, text=True)
    log_text = log_path.read_text(errors="ignore")[-4000:]
    if "인증실패" in log_text or "권한이 거부" in log_text:
        print(f"FAIL auth dataset={item.dataset_key} filekey={item.file_key} log={log_path}")
        return False
    if "신청 및 승인" in log_text:
        print(f"FAIL approval dataset={item.dataset_key} filekey={item.file_key} log={log_path}")
        return False
    zip_files = [p for p in target_dir.rglob("*.zip") if p.stat().st_size > 1024]
    if proc.returncode != 0 or not zip_files:
        print(f"FAIL no_verified_zip rc={proc.returncode} dataset={item.dataset_key} filekey={item.file_key} log={log_path}")
        return False
    for zpath in zip_files:
        if not zip_is_valid(zpath):
            print(f"FAIL invalid_zip dataset={item.dataset_key} filekey={item.file_key} zip={zpath}")
            return False
    print(
        f"DONE dataset={item.dataset_key} filekey={item.file_key} "
        f"zip_count={len(zip_files)} size={dir_size_gb(target_dir):.2f}GB c_free={free_gb(Path('/mnt/c')):.1f}GB"
    )
    if extract:
        return extract_and_optionally_delete(target_dir, delete_archives, min_c_free_gb)
    return True


def print_plan(phase: int) -> None:
    selected = [item for item in ITEMS if item.phase <= phase]
    total = sum(item.expected_size_gb for item in selected)
    print(f"selected_phase<= {phase}")
    print(f"estimated_selected_compressed_gb={total:.1f}")
    for item in sorted(selected, key=lambda x: (x.phase, x.priority)):
        print(
            f"phase={item.phase} dataset={item.dataset_key} filekey={item.file_key} "
            f"size={item.expected_size_gb:.3f}GB label={item.label} reason={item.useful_reason}"
        )
    print("excluded_whole_dataset_items:")
    for item in EXCLUDED_WHOLE_DATASET_ITEMS:
        print(f"- {item}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", type=int, default=1, choices=[1, 2, 3])
    parser.add_argument("--staging-root", type=Path, default=DEFAULT_STAGING_ROOT)
    parser.add_argument("--min-c-free-gb", type=float, default=80.0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--plan", action="store_true", help="Print selected filekeys without needing an API key")
    parser.add_argument("--extract", action="store_true", help="Extract valid zip files after download")
    parser.add_argument("--delete-archives-after-extract", action="store_true", help="Delete zip files only after successful extraction")
    parser.add_argument("--env-file", action="append", type=Path, default=[])
    args = parser.parse_args()

    if args.plan:
        print_plan(args.phase)
        return 0
    if not AIHUBSHELL.exists():
        print(f"missing aihubshell: {AIHUBSHELL}", file=sys.stderr)
        return 2
    key = load_env_key(args.env_file + DEFAULT_ENV_FILES)
    if not key:
        print("missing AIHUB_APIKEY: export it or put AIHUB_APIKEY=... in env file", file=sys.stderr)
        return 3
    args.staging_root.mkdir(parents=True, exist_ok=True)
    print(f"staging_root={args.staging_root}")
    print(f"c_free_start={free_gb(Path('/mnt/c')):.1f}GB wsl_free_start={free_gb(Path('/')):.1f}GB")
    remove_stale_tars(args.staging_root, dry_run=args.dry_run)

    selected = [item for item in ITEMS if item.phase <= args.phase]
    for item in sorted(selected, key=lambda x: (x.phase, x.priority)):
        if not download_item(
            item,
            key,
            args.staging_root,
            args.min_c_free_gb,
            args.dry_run,
            args.extract,
            args.delete_archives_after_extract,
        ):
            return 10
        time.sleep(1)
    print(f"complete c_free_end={free_gb(Path('/mnt/c')):.1f}GB staging_size={dir_size_gb(args.staging_root):.1f}GB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
