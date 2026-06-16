#!/usr/bin/env python3
"""Check whether the generated YOLO dataset is ready for a local training smoke run."""
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.validate_yolo_dataset import validate_dataset


def build_readiness_report(dataset_yaml: Path, model: str, epochs: int, imgsz: int, batch: int) -> dict:
    dataset_report = validate_dataset(dataset_yaml)
    ultralytics_available = importlib.util.find_spec("ultralytics") is not None
    yolo_cli = shutil.which("yolo")
    command = [
        "yolo",
        "detect",
        "train",
        f"model={model}",
        f"data={dataset_yaml.as_posix()}",
        f"epochs={epochs}",
        f"imgsz={imgsz}",
        f"batch={batch}",
        "workers=0",
    ]
    blockers = []
    if dataset_report["errors"]:
        blockers.extend(dataset_report["errors"])
    if not ultralytics_available:
        blockers.append("Python package 'ultralytics' is not installed in the active environment")
    if yolo_cli is None:
        blockers.append("YOLO CLI is not available on PATH")
    return {
        "schema_version": "yolo-training-readiness.v1",
        "dataset_yaml": dataset_yaml.as_posix(),
        "dataset": dataset_report["totals"],
        "class_distribution": dataset_report["class_distribution"],
        "ultralytics_available": ultralytics_available,
        "yolo_cli_available": yolo_cli is not None,
        "recommended_venv_commands": [
            "python3 -m venv .venv",
            ". .venv/bin/activate",
            "python -m pip install --upgrade pip",
            "python -m pip install ultralytics opencv-python",
        ],
        "smoke_train_command": " ".join(command),
        "blockers": blockers,
        "ready": not blockers,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Check local YOLO training readiness without starting long GPU training")
    parser.add_argument("--dataset-yaml", type=Path, default=Path("data/generated_aihub_yolo/road_hazard_sample/dataset.yaml"))
    parser.add_argument("--model", default="yolo11n.pt")
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--imgsz", type=int, default=640)
    parser.add_argument("--batch", type=int, default=2)
    parser.add_argument("--report-json", type=Path, default=None)
    args = parser.parse_args()

    report = build_readiness_report(args.dataset_yaml, args.model, args.epochs, args.imgsz, args.batch)
    if args.report_json:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ready"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
