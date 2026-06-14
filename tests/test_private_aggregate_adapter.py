#!/usr/bin/env python3
"""Tests for the privacy-safe private aggregate to API contract adapter."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.adapt_private_aggregate_to_events import AdapterError, build_contract_payload
from scripts.validate_api_contract import validate_payload

FORBIDDEN_PUBLIC_PATTERN = r"/home/|/mnt/|C:\\\\Users|ABC_PROJECT_PRIVATE|\.jpg|\.jpeg|\.png|\.bmp|\.webp|\.mp4|\.avi|\.mov|\.mkv|\.webm|file://|Bearer\s+|ffmpeg\s+-f\s+dshow"


class PrivateAggregateAdapterTest(unittest.TestCase):
    def aggregate(self) -> dict[str, object]:
        return {
            "schema_version": "private-aggregate.v1",
            "generated_at": "2026-06-14T00:00:00+00:00",
            "privacy_mode": "private_aggregate_only",
            "incidents": [
                {"hazard_type": "pothole", "confidence": 0.83, "timestamp_ms": 1200},
                {"hazard_type": "fallen_object", "confidence": 0.72, "timestamp_ms": 900, "road_segment_id": "redacted-segment-002"},
                {"hazard_type": "stopped_vehicle", "confidence": 0.91, "timestamp_ms": 1800},
            ],
        }

    def test_converts_private_aggregate_to_valid_contract(self) -> None:
        payload = build_contract_payload(self.aggregate(), generated_at="2026-06-14T00:00:00+00:00")
        body = json.dumps(payload, ensure_ascii=False)

        validate_payload(payload)
        self.assertEqual(payload["privacy"]["mode"], "private_aggregate_only")
        self.assertEqual(payload["events"][0]["event_id"], "agg-0000")
        self.assertEqual(payload["events"][0]["source"], "private_aggregate_adapter")
        self.assertEqual(payload["events"][0]["road_segment_id"], "redacted-segment-002")
        self.assertEqual(payload["risk_summary"]["incident_count"], len(payload["events"]))
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_threshold_and_summary_are_recomputed(self) -> None:
        payload = build_contract_payload(self.aggregate(), min_confidence=0.80, generated_at="2026-06-14T00:00:00+00:00")

        validate_payload(payload)
        self.assertEqual(len(payload["events"]), 2)
        self.assertTrue(all(event["confidence"] >= 0.80 for event in payload["events"]))
        self.assertEqual(payload["risk_summary"]["overall_level"], "high")
        self.assertEqual(payload["risk_summary"]["incident_count"], 2)

    def test_duplicate_merge_uses_only_public_fields(self) -> None:
        data = {
            "schema_version": "private-aggregate.v1",
            "generated_at": "2026-06-14T00:00:00+00:00",
            "privacy_mode": "private_aggregate_only",
            "incidents": [
                {"hazard_type": "pothole", "confidence": 0.70, "timestamp_ms": 1000, "road_segment_id": "redacted-segment-001"},
                {"hazard_type": "pothole", "confidence": 0.91, "timestamp_ms": 1500, "road_segment_id": "redacted-segment-001"},
                {"hazard_type": "fallen_object", "confidence": 0.88, "timestamp_ms": 1600, "road_segment_id": "redacted-segment-001"},
            ],
        }

        payload = build_contract_payload(data, merge_duplicates=True, merge_window_ms=1000, generated_at="2026-06-14T00:00:00+00:00")
        body = json.dumps(payload, ensure_ascii=False)

        validate_payload(payload)
        self.assertEqual(len(payload["events"]), 2)
        pothole = payload["events"][0]
        self.assertEqual(pothole["hazard_type"], "pothole")
        self.assertEqual(pothole["confidence"], 0.91)
        self.assertEqual(pothole["severity"], "high")
        self.assertNotIn("merged_count", body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_rejects_private_paths_media_names_and_unsupported_fields(self) -> None:
        unsafe_cases = [
            {**self.aggregate(), "input_dir": "/mnt/c/ABC_PROJECT_PRIVATE/camera_frames"},
            {**self.aggregate(), "incidents": [{"hazard_type": "pothole", "confidence": 0.9, "timestamp_ms": 1, "frame_file": "frame_0001.jpg"}]},
            {**self.aggregate(), "incidents": [{"hazard_type": "face", "confidence": 0.9, "timestamp_ms": 1}]},
            {**self.aggregate(), "incidents": [{"hazard_type": "pothole", "confidence": float("nan"), "timestamp_ms": 1}]},
        ]

        for data in unsafe_cases:
            with self.subTest(data=data):
                with self.assertRaises(AdapterError):
                    build_contract_payload(data, generated_at="2026-06-14T00:00:00+00:00")

    def test_empty_result_fails_safely(self) -> None:
        with self.assertRaises(AdapterError):
            build_contract_payload(self.aggregate(), min_confidence=0.99, generated_at="2026-06-14T00:00:00+00:00")

    def test_cli_writes_valid_output_and_validator_accepts_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            input_path = root / "aggregate.json"
            output_path = root / "events.json"
            input_path.write_text(json.dumps(self.aggregate(), ensure_ascii=False), encoding="utf-8")

            result = subprocess.run(
                [
                    "python3",
                    "scripts/adapt_private_aggregate_to_events.py",
                    "--input",
                    str(input_path),
                    "--output",
                    str(output_path),
                    "--min-confidence",
                    "0.70",
                    "--merge-duplicates",
                ],
                cwd=Path(__file__).resolve().parents[1],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(output_path.read_text(encoding="utf-8"))
            validate_payload(payload)

            validator = subprocess.run(
                ["python3", "scripts/validate_api_contract.py", "--input", str(output_path), "--skip-public-scan"],
                cwd=Path(__file__).resolve().parents[1],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(validator.returncode, 0, validator.stderr)


if __name__ == "__main__":
    unittest.main()
