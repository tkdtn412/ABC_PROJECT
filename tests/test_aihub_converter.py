#!/usr/bin/env python3
"""Tests for AI Hub ZIP-to-YOLO conversion helpers."""
from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.convert_aihub_to_yolo import _bbox_from_annotation, _to_yolo_line, _unified_class, convert_dataset
from scripts.convert_extracted_aihub_to_yolo import bbox_from_annotation as extracted_bbox_from_annotation
from scripts.convert_extracted_aihub_to_yolo import convert_extracted_dataset
from scripts.check_yolo_training_readiness import build_readiness_report
from scripts.create_yolo_balanced_subset import create_balanced_subset
from scripts.inspect_aihub_zip_inventory import build_inventory
from scripts.validate_yolo_dataset import validate_dataset


def _write_sample_pair(root: Path, source: str, split_dir: str, image_name: str, payload: dict, image_bytes: bytes = b"fake-png-bytes") -> None:
    dataset = root / source
    label_zip = dataset / "01.데이터" / split_dir / "1.Annotations" / "1.TOA" / "2.Highway" / f"{Path(image_name).stem}.zip"
    image_zip = dataset / "01.데이터" / split_dir / "2.Images_new_211012" / "1.TOA" / "2.Highway" / f"{Path(image_name).stem}.zip"
    label_zip.parent.mkdir(parents=True, exist_ok=True)
    image_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(label_zip, "w") as zf:
        zf.writestr(f"{Path(image_name).stem}.json", json.dumps(payload))
    with zipfile.ZipFile(image_zip, "w") as zf:
        zf.writestr(image_name, image_bytes)


class AihubYoloConverterTest(unittest.TestCase):
    def test_converter_reads_zip_labels_and_images_without_full_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            dataset = root / "dataset_179_road_obstacle_surface_highway_minimal"
            label_zip = dataset / "01.데이터" / "1.Training" / "1.Annotations" / "1.TOA" / "2.Highway" / "sample.zip"
            image_zip = dataset / "01.데이터" / "1.Training" / "2.Images_new_211012" / "1.TOA" / "2.Highway" / "sample.zip"
            label_zip.parent.mkdir(parents=True)
            image_zip.parent.mkdir(parents=True)

            payload = {
                "images": {"file_name": "road.png", "width": 100, "height": 50, "id": 1},
                "categories": [{"id": 8, "name": "Pothole on road"}],
                "annotations": [{"image_id": 1, "category_id": 8, "bbox": [10, 5, 20, 10]}],
            }
            with zipfile.ZipFile(label_zip, "w") as zf:
                zf.writestr("road.json", json.dumps(payload))
            with zipfile.ZipFile(image_zip, "w") as zf:
                zf.writestr("road.png", b"fake-png-bytes")

            output = root / "generated"
            stats = convert_dataset(root, output, max_images=2, dry_run=False, clean=True)

            self.assertEqual(stats.images_written, 1)
            self.assertEqual(stats.labels_written, 1)
            self.assertEqual(stats.class_counts["pothole"], 1)
            labels = list((output / "labels" / "train").glob("*.txt"))
            self.assertEqual(len(labels), 1)
            self.assertEqual(labels[0].read_text(encoding="utf-8").strip(), "1 0.200000 0.200000 0.200000 0.200000")
            self.assertTrue((output / "dataset.yaml").is_file())

    def test_bbox_clipping_keeps_yolo_values_in_range(self) -> None:
        line = _to_yolo_line("pothole", (-10, -5, 60, 40), width=100, height=50)

        self.assertEqual(line, "1 0.250000 0.350000 0.500000 0.700000")

    def test_polyline_segmentation_and_point_bbox_conversion(self) -> None:
        self.assertEqual(_bbox_from_annotation({"polyline": [[10, 20, 30, 40, 25, 35]]}), (10.0, 20.0, 20.0, 20.0))
        self.assertEqual(_bbox_from_annotation({"segmentation": [[5, 5, 40, 10, 30, 35]]}), (5.0, 5.0, 35.0, 30.0))
        self.assertEqual(_bbox_from_annotation({"point": [50, 30]}), (38.0, 18.0, 24.0, 24.0))

    def test_class_mapping_uses_label_text_before_dataset_path_hints(self) -> None:
        wildlife_source = "dataset_645_wildlife_gorani_boar_validation"

        self.assertEqual(_unified_class("scrofa", {}, wildlife_source), "wildlife_boar")
        self.assertEqual(_unified_class("Construction signs & Parking prohibited board", {}, wildlife_source), "traffic_safety_facility")
        self.assertEqual(_unified_class("시선유도봉 정상", {}, "dataset_71306_road_facility_damage_minimal"), "traffic_safety_facility")
        self.assertEqual(_unified_class("시선유도봉 파손", {}, "dataset_71306_road_facility_damage_minimal"), "road_facility_damage")

    def test_converter_handles_segmentation_polyline_and_wildlife_point(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            payload = {
                "images": {"file_name": "multi.png", "width": 100, "height": 100, "id": 1},
                "categories": [
                    {"id": 1, "name": "crack"},
                    {"id": 2, "name": "road obstacle"},
                    {"id": 3, "name": "고라니"},
                ],
                "annotations": [
                    {"image_id": 1, "category_id": 1, "polyline": [[10, 20, 30, 40, 25, 35]]},
                    {"image_id": 1, "category_id": 2, "segmentation": [[5, 5, 40, 10, 30, 35]]},
                    {"image_id": 1, "category_id": 3, "point": [50, 30]},
                ],
            }
            _write_sample_pair(root, "dataset_179_road_obstacle_surface_highway_minimal", "1.Training", "multi.png", payload)

            output = root / "generated"
            stats = convert_dataset(root, output, max_images=2, dry_run=False, clean=True)

            self.assertEqual(stats.images_written, 1)
            self.assertEqual(stats.labels_written, 3)
            self.assertEqual(stats.class_counts["crack"], 1)
            self.assertEqual(stats.class_counts["road_obstacle"], 1)
            self.assertEqual(stats.class_counts["wildlife_gorani"], 1)
            label_text = next((output / "labels" / "train").glob("*.txt")).read_text(encoding="utf-8")
            self.assertIn("0 0.200000 0.300000 0.200000 0.200000", label_text)
            self.assertIn("2 0.225000 0.200000 0.350000 0.300000", label_text)
            self.assertIn("3 0.500000 0.300000 0.240000 0.240000", label_text)

    def test_missing_image_is_reported_without_writing_empty_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            dataset = root / "dataset_179_road_obstacle_surface_highway_minimal"
            label_zip = dataset / "01.데이터" / "1.Training" / "1.Annotations" / "sample.zip"
            label_zip.parent.mkdir(parents=True)
            payload = {
                "images": {"file_name": "missing.png", "width": 100, "height": 100, "id": 1},
                "categories": [{"id": 1, "name": "pothole"}],
                "annotations": [{"image_id": 1, "category_id": 1, "bbox": [10, 10, 20, 20]}],
            }
            with zipfile.ZipFile(label_zip, "w") as zf:
                zf.writestr("missing.json", json.dumps(payload))

            output = root / "generated"
            stats = convert_dataset(root, output, max_images=2, dry_run=True, clean=False)

            self.assertEqual(stats.images_written, 0)
            self.assertEqual(stats.missing_images, 1)
            self.assertEqual(stats.missing_image_examples[0]["image_name"], "missing.png")

    def test_seeded_train_ratio_split_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            source = "dataset_179_road_obstacle_surface_highway_minimal"
            for idx in range(8):
                payload = {
                    "images": {"file_name": f"road-{idx}.png", "width": 100, "height": 100, "id": idx},
                    "categories": [{"id": 1, "name": "pothole"}],
                    "annotations": [{"image_id": idx, "category_id": 1, "bbox": [10, 10, 20, 20]}],
                }
                _write_sample_pair(root, source, "1.Training", f"road-{idx}.png", payload)

            first = convert_dataset(root, root / "out-a", max_images=8, dry_run=False, clean=True, train_ratio=0.5, seed=7)
            second = convert_dataset(root, root / "out-b", max_images=8, dry_run=False, clean=True, train_ratio=0.5, seed=7)

            self.assertEqual(dict(first.split_counts), dict(second.split_counts))
            first_labels = sorted(path.name for path in (root / "out-a" / "labels" / "train").glob("*.txt"))
            second_labels = sorted(path.name for path in (root / "out-b" / "labels" / "train").glob("*.txt"))
            self.assertEqual(first_labels, second_labels)
            self.assertGreater(first.split_counts["train"], 0)
            self.assertGreater(first.split_counts["val"], 0)

    def test_include_exclude_classes_filter_unified_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            payload = {
                "images": {"file_name": "classes.png", "width": 100, "height": 100, "id": 1},
                "categories": [{"id": 1, "name": "pothole"}, {"id": 2, "name": "crack"}],
                "annotations": [
                    {"image_id": 1, "category_id": 1, "bbox": [10, 10, 20, 20]},
                    {"image_id": 1, "category_id": 2, "bbox": [40, 40, 20, 20]},
                ],
            }
            _write_sample_pair(root, "dataset_179_road_obstacle_surface_highway_minimal", "1.Training", "classes.png", payload)

            output = root / "generated"
            stats = convert_dataset(root, output, max_images=2, dry_run=False, clean=True, include_classes={"pothole"}, exclude_classes=None)

            label_text = next((output / "labels" / "train").glob("*.txt")).read_text(encoding="utf-8")
            self.assertEqual(stats.labels_written, 1)
            self.assertTrue(label_text.startswith("1 "))

    def test_converter_keeps_duplicate_image_stems_from_distinct_json_members(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            source = "dataset_179_road_obstacle_surface_highway_minimal"
            for idx, x in enumerate((10, 40)):
                payload = {
                    "images": {"file_name": "same-name.png", "width": 100, "height": 100, "id": idx},
                    "categories": [{"id": 1, "name": "pothole"}],
                    "annotations": [{"image_id": idx, "category_id": 1, "bbox": [x, 10, 20, 20]}],
                }
                _write_sample_pair(root, source, f"1.Training/group-{idx}", "same-name.png", payload)

            output = root / "generated"
            stats = convert_dataset(root, output, max_images=2, dry_run=False, clean=True)

            self.assertEqual(stats.images_written, 2)
            self.assertEqual(len(list((output / "images" / "train").glob("*.png"))), 2)
            self.assertEqual(len(list((output / "labels" / "train").glob("*.txt"))), 2)

    def test_wildlife_source_quota_is_split_across_species_label_zips(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            source = "dataset_645_wildlife_gorani_boar_validation"
            dataset = root / source
            gorani_label_zip = dataset / "01._데이터" / "2.Validation" / "라벨링데이터" / "VL_01.고라니.zip"
            boar_label_zip = dataset / "01._데이터" / "2.Validation" / "라벨링데이터" / "VL_02.멧돼지.zip"
            gorani_image_zip = dataset / "01._데이터" / "2.Validation" / "원천데이터" / "VS_01.고라니.zip"
            boar_image_zip = dataset / "01._데이터" / "2.Validation" / "원천데이터" / "VS_02.멧돼지.zip"
            for path in (gorani_label_zip, boar_label_zip, gorani_image_zip, boar_image_zip):
                path.parent.mkdir(parents=True, exist_ok=True)

            def payload(image_name: str, category_name: str) -> dict:
                return {
                    "images": {"file_name": image_name, "width": 100, "height": 100, "id": 1},
                    "annotations": [{"image_id": 1, "category_name": category_name, "bbox": [[10, 10], [30, 30]]}],
                }

            with zipfile.ZipFile(gorani_label_zip, "w") as zf:
                zf.writestr("gorani-a.json", json.dumps(payload("gorani-a.jpg", "고라니")))
                zf.writestr("gorani-b.json", json.dumps(payload("gorani-b.jpg", "고라니")))
            with zipfile.ZipFile(boar_label_zip, "w") as zf:
                zf.writestr("boar-a.json", json.dumps(payload("boar-a.jpg", "scrofa")))
            with zipfile.ZipFile(gorani_image_zip, "w") as zf:
                zf.writestr("gorani-a.jpg", b"fake")
                zf.writestr("gorani-b.jpg", b"fake")
            with zipfile.ZipFile(boar_image_zip, "w") as zf:
                zf.writestr("boar-a.jpg", b"fake")

            stats = convert_dataset(root, root / "generated", max_images=2, dry_run=False, clean=True)

            self.assertEqual(stats.images_written, 2)
            self.assertEqual(stats.class_counts["wildlife_gorani"], 1)
            self.assertEqual(stats.class_counts["wildlife_boar"], 1)

    def test_generated_dataset_validation_reports_distribution(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            payload = {
                "images": {"file_name": "valid.png", "width": 100, "height": 100, "id": 1},
                "categories": [{"id": 1, "name": "pothole"}],
                "annotations": [{"image_id": 1, "category_id": 1, "bbox": [10, 10, 20, 20]}],
            }
            _write_sample_pair(root, "dataset_179_road_obstacle_surface_highway_minimal", "1.Training", "valid.png", payload)
            output = root / "generated"
            convert_dataset(root, output, max_images=1, dry_run=False, clean=True)

            report = validate_dataset(output / "dataset.yaml")

            self.assertEqual(report["errors"], [])
            self.assertEqual(report["totals"]["images"], 1)
            self.assertEqual(report["totals"]["objects"], 1)
            self.assertEqual(report["class_distribution"]["pothole"], 1)
            self.assertIn("class_imbalance", report)
            self.assertIn("zero_object_classes", report["class_imbalance"])
            self.assertIn("crack", report["class_imbalance"]["zero_object_classes"])

    def test_dataset_validation_fails_on_out_of_range_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            dataset = root / "dataset"
            (dataset / "images" / "train").mkdir(parents=True)
            (dataset / "labels" / "train").mkdir(parents=True)
            (dataset / "images" / "train" / "bad.png").write_bytes(b"fake")
            (dataset / "labels" / "train" / "bad.txt").write_text("99 1.2 0.5 0.1 0.1\n", encoding="utf-8")
            (dataset / "dataset.yaml").write_text(
                f"path: {dataset.as_posix()}\ntrain: images/train\nval: images/val\nnames:\n  0: pothole\n",
                encoding="utf-8",
            )

            report = validate_dataset(dataset / "dataset.yaml")

            self.assertEqual(report["totals"]["out_of_range_rows"], 1)
            self.assertTrue(report["errors"])

    def test_training_readiness_report_is_non_destructive(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            payload = {
                "images": {"file_name": "ready.png", "width": 100, "height": 100, "id": 1},
                "categories": [{"id": 1, "name": "pothole"}],
                "annotations": [{"image_id": 1, "category_id": 1, "bbox": [10, 10, 20, 20]}],
            }
            _write_sample_pair(root, "dataset_179_road_obstacle_surface_highway_minimal", "1.Training", "ready.png", payload)
            output = root / "generated"
            convert_dataset(root, output, max_images=1, dry_run=False, clean=True)

            report = build_readiness_report(output / "dataset.yaml", model="yolo11n.pt", epochs=1, imgsz=320, batch=1)

            self.assertEqual(report["schema_version"], "yolo-training-readiness.v1")
            self.assertEqual(report["dataset"]["images"], 1)
            self.assertIn("yolo detect train", report["smoke_train_command"])
            self.assertIn("python -m pip install ultralytics opencv-python", report["recommended_venv_commands"])

    def test_dry_run_can_write_summary_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            payload = {
                "images": {"file_name": "dry.png", "width": 100, "height": 100, "id": 1},
                "categories": [{"id": 1, "name": "pothole"}],
                "annotations": [{"image_id": 1, "category_id": 1, "bbox": [10, 10, 20, 20]}],
            }
            _write_sample_pair(root, "dataset_179_road_obstacle_surface_highway_minimal", "1.Training", "dry.png", payload)
            summary_path = root / "dry_summary.json"

            convert_dataset(root, root / "generated", max_images=1, dry_run=True, clean=False, summary_json=summary_path)

            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertTrue(summary["dry_run"])
            self.assertEqual(summary["images"], 1)
            self.assertEqual(summary["class_counts"]["pothole"], 1)

    def test_extracted_converter_hardlinks_flat_segmentation_facility_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            image_dir = root / "dataset_71786_road_facility_video" / "filekey_image" / "extracted" / "VS"
            label_dir = root / "dataset_71786_road_facility_video" / "filekey_label" / "extracted" / "VL"
            image_dir.mkdir(parents=True)
            label_dir.mkdir(parents=True)
            image_path = image_dir / "facility.jpg"
            image_path.write_bytes(b"fake-image")
            payload = {
                "images": [{"id": 1, "file_name": "facility.jpg", "width": 100, "height": 100}],
                "categories": [{"id": 13, "name": "방호울타리"}],
                "annotations": [{"image_id": 1, "category_id": 13, "bbox": [], "segmentation": [10, 10, 40, 10, 40, 30, 10, 30]}],
            }
            (label_dir / "facility.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

            output = root / "generated"
            stats = convert_extracted_dataset(root, output, max_images=1, mode="hardlink", clean=True, train_ratio=0.8, seed=3)
            validation = validate_dataset(output / "dataset.yaml")

            self.assertEqual(stats.images_written, 1)
            self.assertEqual(stats.class_counts["barrier"], 1)
            self.assertEqual(extracted_bbox_from_annotation(payload["annotations"][0]), (10.0, 10.0, 30.0, 20.0))
            generated_images = list((output / "images").glob("*/*.jpg"))
            self.assertEqual(len(generated_images), 1)
            self.assertEqual(generated_images[0].stat().st_ino, image_path.stat().st_ino)
            self.assertEqual(validation["errors"], [])

    def test_balanced_subset_prioritizes_rare_classes_without_rewriting_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            dataset = root / "dataset"
            for split in ("train", "val"):
                (dataset / "images" / split).mkdir(parents=True)
                (dataset / "labels" / split).mkdir(parents=True)
            (dataset / "dataset.yaml").write_text(
                f"path: {dataset.as_posix()}\ntrain: images/train\nval: images/val\nnames:\n  0: crack\n  1: pothole\n",
                encoding="utf-8",
            )
            for idx in range(4):
                (dataset / "images" / "train" / f"crack-{idx}.jpg").write_bytes(b"image")
                (dataset / "labels" / "train" / f"crack-{idx}.txt").write_text("0 0.5 0.5 0.2 0.2\n", encoding="utf-8")
            (dataset / "images" / "train" / "pothole-0.jpg").write_bytes(b"image")
            (dataset / "labels" / "train" / "pothole-0.txt").write_text("1 0.5 0.5 0.2 0.2\n", encoding="utf-8")

            output = root / "balanced"
            report = create_balanced_subset(dataset / "dataset.yaml", output, target_per_class=2, clean=True, mode="copy")
            validation = validate_dataset(output / "dataset.yaml")

            self.assertEqual(report["selected_image_counts_by_class"]["pothole"], 1)
            self.assertGreaterEqual(report["selected_image_counts_by_class"]["crack"], 1)
            self.assertEqual(validation["errors"], [])
            self.assertTrue((dataset / "images" / "train" / "crack-0.jpg").exists())

    def test_zip_inventory_counts_label_and_image_members_without_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            dataset = root / "dataset_179_road_obstacle_surface_highway_minimal"
            label_zip = dataset / "01.데이터" / "1.Training" / "1.Annotations" / "sample.zip"
            image_zip = dataset / "01.데이터" / "1.Training" / "2.Images_new_211012" / "sample.zip"
            label_zip.parent.mkdir(parents=True)
            image_zip.parent.mkdir(parents=True)
            with zipfile.ZipFile(label_zip, "w") as zf:
                zf.writestr("label-a.json", "{}")
                zf.writestr("label-b.json", "{}")
            with zipfile.ZipFile(image_zip, "w") as zf:
                zf.writestr("label-a.jpg", b"image")

            report = build_inventory(root, max_examples_per_dataset=1)
            dataset_report = report["datasets"]["dataset_179_road_obstacle_surface_highway_minimal"]

            self.assertEqual(report["totals"]["zip_files"], 2)
            self.assertEqual(report["totals"]["json_members"], 2)
            self.assertEqual(report["totals"]["image_members"], 1)
            self.assertEqual(dataset_report["label_like_zips"], 1)
            self.assertEqual(dataset_report["image_like_zips"], 1)
            self.assertEqual(dataset_report["bad_zips"], 0)
            self.assertEqual(len(dataset_report["examples"]), 1)
            self.assertEqual(
                dataset_report["member_stem_matching"],
                {
                    "label_stems": 2,
                    "image_stems": 1,
                    "intersection": 1,
                    "label_only": 1,
                    "image_only": 0,
                    "label_only_examples": ["label-b"],
                    "image_only_examples": [],
                },
            )


if __name__ == "__main__":
    unittest.main()
