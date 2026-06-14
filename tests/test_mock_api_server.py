#!/usr/bin/env python3
"""Tests for the privacy-safe mock road hazard API and dashboard server."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from http.server import ThreadingHTTPServer

from scripts.validate_api_contract import validate_payload
from scripts.adapt_private_aggregate_to_events import build_contract_payload
from scripts.check_live_camera_readiness import ReadinessOptions, build_readiness_payload
from scripts.check_windows_wsl_camera_bridge_readiness import (
    BridgeReadinessOptions,
    build_bridge_readiness_payload,
    validate_bridge_url_local_only,
)

from mock_api.server import (
    EventFeedConfig,
    MockApiHandler,
    build_partner_alerts_payload,
    build_private_capture_status_payload,
    build_response_payload,
    load_event_feed,
    merge_duplicate_events,
    run,
    validate_partner_alerts_payload,
)

FORBIDDEN_PUBLIC_PATTERN = r"/home/|/mnt/|C:\\\\Users|ABC_PROJECT_PRIVATE|\.jpg|\.jpeg|\.png|\.bmp|\.webp|\.mp4|\.avi|\.mov|\.mkv|\.webm|file://|Bearer\s+|ffmpeg\s+-f\s+dshow"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _private_aggregate_contract_payload() -> dict:
    return build_contract_payload(
        {
            "schema_version": "private-aggregate-events.v1",
            "privacy_mode": "private_aggregate_only",
            "incidents": [
                {"hazard_type": "pothole", "confidence": 0.91, "timestamp_ms": 1000, "road_segment_id": "redacted-segment-001"},
                {"hazard_type": "pothole", "confidence": 0.72, "timestamp_ms": 1400, "road_segment_id": "redacted-segment-001"},
                {"hazard_type": "fallen_object", "confidence": 0.83, "timestamp_ms": 2400, "road_segment_id": "redacted-segment-002"},
            ],
        },
        generated_at="2026-06-14T00:00:00+00:00",
    )


class FakeCapture:
    def __init__(self, opened: bool = True, successful_reads: int = 3) -> None:
        self.opened = opened
        self.successful_reads = successful_reads
        self.read_calls = 0
        self.released = False

    def isOpened(self) -> bool:  # noqa: N802 - mirrors OpenCV
        return self.opened

    def read(self) -> tuple[bool, object | None]:
        self.read_calls += 1
        return self.read_calls <= self.successful_reads, object()

    def get(self, prop_id: int) -> float:
        return {3: 1280.0, 4: 720.0, 5: 30.0}.get(prop_id, 0.0)

    def release(self) -> None:
        self.released = True


class FakeCv2:
    __version__ = "test-opencv"
    CAP_PROP_FRAME_WIDTH = 3
    CAP_PROP_FRAME_HEIGHT = 4
    CAP_PROP_FPS = 5

    def __init__(self, capture: FakeCapture) -> None:
        self.capture = capture

    def VideoCapture(self, _camera_index: int) -> FakeCapture:  # noqa: N802 - mirrors OpenCV
        return self.capture


class WindowsWslCameraBridgeReadinessTest(unittest.TestCase):
    def test_bridge_url_validator_allows_only_local_private_http_urls(self) -> None:
        self.assertTrue(validate_bridge_url_local_only("http://127.0.0.1:8090/stream"))
        self.assertTrue(validate_bridge_url_local_only("http://localhost:8090/stream"))
        self.assertTrue(validate_bridge_url_local_only("http://192.168.10.20:8090/stream"))
        for unsafe_url in [
            None,
            "",
            "file:///tmp/stream.mjpg",
            "http://0.0.0.0:8090/stream",
            "http://user:pass@127.0.0.1:8090/stream",
            "http://8.8.8.8:8090/stream",
            "https://example.com/stream",
        ]:
            with self.subTest(url=unsafe_url):
                self.assertFalse(validate_bridge_url_local_only(unsafe_url))

    def test_bridge_unconfigured_and_unsafe_outputs_are_redacted(self) -> None:
        for payload in [
            build_bridge_readiness_payload(BridgeReadinessOptions(), cv2_module=None),
            build_bridge_readiness_payload(BridgeReadinessOptions(bridge_url="http://user:pass@127.0.0.1:8090/stream"), cv2_module=None),
            build_bridge_readiness_payload(BridgeReadinessOptions(bridge_url="http://8.8.8.8:8090/stream"), cv2_module=None),
        ]:
            body = json.dumps(payload, ensure_ascii=False)
            self.assertEqual(payload["schema_version"], "windows-wsl-camera-bridge-readiness.v1")
            self.assertFalse(payload["privacy"]["contains_real_camera_pixels"])
            self.assertFalse(payload["privacy"]["publishable"])
            self.assertTrue(payload["privacy"]["path_redacted"])
            self.assertNotIn("user", body)
            self.assertNotIn("pass", body)
            self.assertNotIn("8.8.8.8", body)
            self.assertNotIn("127.0.0.1:8090", body)
            self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_bridge_probe_counts_frames_without_returning_pixels(self) -> None:
        capture = FakeCapture(opened=True, successful_reads=2)
        payload = build_bridge_readiness_payload(
            BridgeReadinessOptions(bridge_url="http://127.0.0.1:8090/stream", frames_to_probe=3),
            cv2_module=FakeCv2(capture),
        )
        body = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(payload["status"], "bridge_ready_local_only")
        self.assertTrue(payload["checks"]["bridge_host_local_only"])
        self.assertTrue(payload["checks"]["opencv_available"])
        self.assertTrue(payload["checks"]["bridge_opened"])
        self.assertEqual(payload["checks"]["frames_read"], 2)
        self.assertEqual(payload["checks"]["width"], 1280)
        self.assertEqual(payload["checks"]["height"], 720)
        self.assertTrue(capture.released)
        self.assertNotIn("object at", body)
        self.assertNotIn("127.0.0.1:8090", body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_bridge_probe_fails_closed_when_no_frames(self) -> None:
        capture = FakeCapture(opened=True, successful_reads=0)
        payload = build_bridge_readiness_payload(
            BridgeReadinessOptions(bridge_url="http://127.0.0.1:8090/stream", frames_to_probe=2),
            cv2_module=FakeCv2(capture),
        )

        self.assertEqual(payload["status"], "bridge_opened_no_frames")
        self.assertTrue(payload["checks"]["bridge_opened"])
        self.assertEqual(payload["checks"]["frames_read"], 0)
        self.assertTrue(capture.released)


class LiveCameraReadinessTest(unittest.TestCase):
    def test_readiness_without_opencv_is_aggregate_only(self) -> None:
        payload = build_readiness_payload(ReadinessOptions(), cv2_module=None)
        body = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(payload["schema_version"], "live-camera-readiness.v1")
        self.assertFalse(payload["privacy"]["contains_real_camera_pixels"])
        self.assertFalse(payload["privacy"]["publishable"])
        self.assertEqual(payload["status"], "missing_opencv")
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_readiness_probe_counts_frames_without_returning_pixels(self) -> None:
        capture = FakeCapture(opened=True, successful_reads=2)
        payload = build_readiness_payload(
            ReadinessOptions(probe_camera=True, frames_to_probe=3),
            cv2_module=FakeCv2(capture),
        )
        body = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(payload["status"], "ready_local_only")
        self.assertTrue(payload["checks"]["opencv_available"])
        self.assertTrue(payload["checks"]["camera_opened"])
        self.assertEqual(payload["checks"]["frames_read"], 2)
        self.assertEqual(payload["checks"]["width"], 1280)
        self.assertEqual(payload["checks"]["height"], 720)
        self.assertTrue(capture.released)
        self.assertNotIn("object at", body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_readiness_probe_fails_closed_when_camera_unavailable(self) -> None:
        capture = FakeCapture(opened=False, successful_reads=0)
        payload = build_readiness_payload(
            ReadinessOptions(probe_camera=True),
            cv2_module=FakeCv2(capture),
        )
        body = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(payload["status"], "camera_unavailable")
        self.assertFalse(payload["checks"]["camera_opened"])
        self.assertEqual(payload["checks"]["frames_read"], 0)
        self.assertTrue(capture.released)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)


class LiveCameraStartupGuardTest(unittest.TestCase):
    def test_mock_server_refuses_live_camera_on_non_loopback_host(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            run(host="0.0.0.0", port=0, event_feed_config=EventFeedConfig(), enable_live_camera=True)

        self.assertIn("loopback", str(ctx.exception))
        self.assertNotRegex(str(ctx.exception), FORBIDDEN_PUBLIC_PATTERN)

    def test_start_scripts_keep_live_camera_loopback_only(self) -> None:
        mobile_script = (PROJECT_ROOT / "scripts" / "start_mobile_test_server.sh").read_text(encoding="utf-8")
        mock_script = (PROJECT_ROOT / "scripts" / "start_mock_api_server.sh").read_text(encoding="utf-8")

        for script_body in (mobile_script, mock_script):
            self.assertIn("Refusing live camera on non-loopback", script_body)
            self.assertIn("--enable-live-camera", script_body)
            self.assertIn("--camera-index", script_body)
            self.assertIn("CAMERA_SOURCE", script_body)
            self.assertIn("CAMERA_BRIDGE_URL", script_body)
            self.assertIn("--camera-source", script_body)
            self.assertIn("--camera-bridge-url", script_body)
            self.assertIn("check_windows_wsl_camera_bridge_readiness.py", script_body)
        self.assertIn("check_live_camera_readiness.py", mobile_script)

    def test_start_mock_script_refuses_public_live_camera_before_server_launch(self) -> None:
        env = {
            **os.environ,
            "HOST": "0.0.0.0",
            "ENABLE_LIVE_CAMERA": "1",
            "PORT": "0",
        }
        completed = subprocess.run(
            ["bash", "scripts/start_mock_api_server.sh"],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("Refusing live camera on non-loopback", completed.stderr)
        self.assertNotRegex(completed.stdout + completed.stderr, FORBIDDEN_PUBLIC_PATTERN)


class MockApiPayloadTest(unittest.TestCase):
    def test_default_payload_matches_public_contract(self) -> None:
        payload = build_response_payload({})

        validate_payload(payload)
        self.assertEqual(payload["contract_version"], "road-hazard-events.v1")
        self.assertEqual(payload["privacy"]["contains_real_camera_pixels"], False)
        self.assertEqual(payload["privacy"]["contains_private_paths"], False)

    def test_filters_update_incident_count_without_breaking_contract(self) -> None:
        payload = build_response_payload({"hazard_type": ["pothole"], "severity": ["medium"], "limit": ["2"]})

        validate_payload(payload)
        self.assertLessEqual(len(payload["events"]), 2)
        self.assertEqual(payload["risk_summary"]["incident_count"], len(payload["events"]))
        self.assertTrue(payload["events"])
        self.assertTrue(all(event["hazard_type"] == "pothole" for event in payload["events"]))
        self.assertTrue(all(event["severity"] == "medium" for event in payload["events"]))

    def test_invalid_filter_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            build_response_payload({"hazard_type": ["face"]})

    def test_confidence_threshold_filters_events_and_updates_summary(self) -> None:
        payload = build_response_payload({"min_confidence": ["0.75"]})

        validate_payload(payload)
        self.assertTrue(payload["events"])
        self.assertTrue(all(event["confidence"] >= 0.75 for event in payload["events"]))
        self.assertEqual(payload["risk_summary"]["incident_count"], len(payload["events"]))
        self.assertEqual(payload["risk_summary"]["overall_level"], "high")

    def test_invalid_confidence_threshold_is_rejected(self) -> None:
        for value in ["abc", "-0.1", "1.1", "NaN", "Infinity"]:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    build_response_payload({"min_confidence": [value]})
        with self.assertRaises(ValueError):
            build_response_payload({"min_confidence": ["0.5", "0.6"]})

    def test_merge_duplicate_events_keeps_contract_shape_and_highest_signal(self) -> None:
        events = [
            {"event_id": "syn-9000", "road_segment_id": "synthetic-segment-001", "hazard_type": "pothole", "severity": "low", "confidence": 0.6, "timestamp_ms": 1000, "source": "synthetic_public_demo", "action": "monitor"},
            {"event_id": "syn-9001", "road_segment_id": "synthetic-segment-001", "hazard_type": "pothole", "severity": "high", "confidence": 0.91, "timestamp_ms": 1600, "source": "synthetic_public_demo", "action": "slow_down"},
            {"event_id": "syn-9002", "road_segment_id": "synthetic-segment-001", "hazard_type": "fallen_object", "severity": "medium", "confidence": 0.82, "timestamp_ms": 1700, "source": "synthetic_public_demo", "action": "avoid_object"},
        ]

        merged = merge_duplicate_events(events)

        self.assertEqual(len(merged), 2)
        pothole = merged[0]
        self.assertEqual(pothole["event_id"], "syn-9000")
        self.assertEqual(pothole["severity"], "high")
        self.assertEqual(pothole["confidence"], 0.91)
        self.assertEqual(pothole["timestamp_ms"], 1000)
        self.assertEqual(pothole["action"], "slow_down")
        self.assertNotIn("merged_count", pothole)

    def test_merge_duplicates_query_composes_with_threshold_and_limit(self) -> None:
        payload = build_response_payload({"hazard_type": ["pothole"], "min_confidence": ["0.70"], "merge_duplicates": ["true"], "limit": ["2"]})
        body = json.dumps(payload, ensure_ascii=False)

        validate_payload(payload)
        self.assertLessEqual(len(payload["events"]), 2)
        self.assertTrue(all(event["hazard_type"] == "pothole" for event in payload["events"]))
        self.assertTrue(all(event["confidence"] >= 0.70 for event in payload["events"]))
        self.assertEqual(payload["risk_summary"]["incident_count"], len(payload["events"]))
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_invalid_merge_duplicates_query_is_rejected(self) -> None:
        for query in [{"merge_duplicates": ["maybe"]}, {"merge_duplicates": ["true", "false"]}]:
            with self.subTest(query=query):
                with self.assertRaises(ValueError):
                    build_response_payload(query)

    def test_empty_filter_combination_is_rejected_before_contract_validation(self) -> None:
        with self.assertRaises(ValueError):
            build_response_payload({"hazard_type": ["pothole"], "severity": ["high"]})

    def test_event_feed_loader_defaults_to_synthetic_fixture(self) -> None:
        payload = load_event_feed(EventFeedConfig())
        body = json.dumps(payload, ensure_ascii=False)

        validate_payload(payload)
        self.assertEqual(payload["privacy"]["mode"], "synthetic_public_demo")
        self.assertTrue(all(event["source"] == "synthetic_public_demo" for event in payload["events"]))
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_event_feed_loader_accepts_private_aggregate_adapter_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "events.json"
            path.write_text(json.dumps(_private_aggregate_contract_payload(), ensure_ascii=False), encoding="utf-8")
            payload = load_event_feed(EventFeedConfig(mode="private_aggregate", aggregate_events_path=path))
            body = json.dumps(payload, ensure_ascii=False)

        validate_payload(payload)
        self.assertEqual(payload["privacy"]["mode"], "private_aggregate_only")
        self.assertTrue(all(event["event_id"].startswith("agg-") for event in payload["events"]))
        self.assertTrue(all(event["source"] == "private_aggregate_adapter" for event in payload["events"]))
        self.assertNotIn(tmp_dir, body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_private_aggregate_mode_requires_path_without_leaking_path(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            load_event_feed(EventFeedConfig(mode="private_aggregate"))

        self.assertIn("not configured", str(ctx.exception))
        self.assertNotRegex(str(ctx.exception), FORBIDDEN_PUBLIC_PATTERN)

    def test_event_feed_loader_rejects_raw_private_aggregate_input(self) -> None:
        raw_private_aggregate = {
            "schema_version": "private-aggregate-events.v1",
            "privacy_mode": "private_aggregate_only",
            "incidents": [{"hazard_type": "pothole", "confidence": 0.91, "timestamp_ms": 1000}],
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "raw.json"
            path.write_text(json.dumps(raw_private_aggregate), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                load_event_feed(EventFeedConfig(mode="private_aggregate", aggregate_events_path=path))

        self.assertIn("contract validation", str(ctx.exception))
        self.assertNotIn(tmp_dir, str(ctx.exception))

    def test_event_feed_loader_rejects_private_path_or_wrong_source(self) -> None:
        payload = _private_aggregate_contract_payload()
        payload["events"][0]["source"] = "raw_camera"
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "events.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_event_feed(EventFeedConfig(mode="private_aggregate", aggregate_events_path=path))

    def test_build_response_payload_uses_private_aggregate_feed_with_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "events.json"
            path.write_text(json.dumps(_private_aggregate_contract_payload(), ensure_ascii=False), encoding="utf-8")
            payload = build_response_payload(
                {"min_confidence": ["0.80"], "merge_duplicates": ["true"]},
                EventFeedConfig(mode="private_aggregate", aggregate_events_path=path),
            )
            body = json.dumps(payload, ensure_ascii=False)

        validate_payload(payload)
        self.assertEqual(payload["privacy"]["mode"], "private_aggregate_only")
        self.assertEqual(payload["risk_summary"]["incident_count"], len(payload["events"]))
        self.assertTrue(all(event["source"] == "private_aggregate_adapter" for event in payload["events"]))
        self.assertTrue(all(event["confidence"] >= 0.80 for event in payload["events"]))
        self.assertNotIn(tmp_dir, body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_partner_alerts_payload_derives_navigation_and_authority_feed(self) -> None:
        payload = build_partner_alerts_payload({"audience": ["navigation"], "min_severity": ["medium"], "min_confidence": ["0.70"], "limit": ["3"]})
        body = json.dumps(payload, ensure_ascii=False)

        validate_partner_alerts_payload(payload)
        self.assertEqual(payload["contract_version"], "partner-road-alerts.v1")
        self.assertEqual(payload["audience"], "navigation")
        self.assertLessEqual(len(payload["alerts"]), 3)
        self.assertEqual(payload["summary"]["alert_count"], len(payload["alerts"]))
        self.assertTrue(all(alert["severity"] in {"medium", "high"} for alert in payload["alerts"]))
        self.assertTrue(all(alert["confidence"] >= 0.70 for alert in payload["alerts"]))
        self.assertTrue(all(alert["status"] == "active" for alert in payload["alerts"]))
        self.assertTrue(all(alert["source_event_ids"][0].startswith("syn-") for alert in payload["alerts"]))
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_partner_alerts_payload_supports_private_aggregate_mode_without_leaking_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "events.json"
            path.write_text(json.dumps(_private_aggregate_contract_payload(), ensure_ascii=False), encoding="utf-8")
            payload = build_partner_alerts_payload(
                {"audience": ["road_authority"], "hazard_type": ["fallen_object"], "merge_duplicates": ["true"]},
                EventFeedConfig(mode="private_aggregate", aggregate_events_path=path),
            )
            body = json.dumps(payload, ensure_ascii=False)

        validate_partner_alerts_payload(payload)
        self.assertEqual(payload["privacy"]["mode"], "private_aggregate_only")
        self.assertEqual(payload["audience"], "road_authority")
        self.assertTrue(all(alert["hazard_type"] == "fallen_object" for alert in payload["alerts"]))
        self.assertTrue(all(alert["source_event_ids"][0].startswith("agg-") for alert in payload["alerts"]))
        self.assertNotIn(tmp_dir, body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_partner_alerts_reject_invalid_query_safely(self) -> None:
        for query in [
            {"audience": ["public-internet"]},
            {"min_severity": ["critical"]},
            {"merge_duplicates": ["maybe"]},
            {"limit": ["101"]},
        ]:
            with self.subTest(query=query):
                with self.assertRaises(ValueError) as ctx:
                    build_partner_alerts_payload(query)
                self.assertNotRegex(str(ctx.exception), FORBIDDEN_PUBLIC_PATTERN)

    def test_unknown_event_feed_mode_is_rejected_safely(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            load_event_feed(EventFeedConfig(mode="/mnt/c/ABC_PROJECT_PRIVATE/frame.jpg"))

        self.assertEqual(str(ctx.exception), "event feed mode is not supported")
        self.assertNotRegex(str(ctx.exception), FORBIDDEN_PUBLIC_PATTERN)

    def test_private_capture_status_unconfigured_is_aggregate_only(self) -> None:
        payload = build_private_capture_status_payload()
        body = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(payload["schema_version"], "private-capture-status.v1")
        self.assertFalse(payload["capture_status"]["configured"])
        self.assertEqual(payload["capture_status"]["status"], "unconfigured")
        self.assertTrue(payload["capture_status"]["path_redacted"])
        self.assertEqual(payload["capture_status"]["published_pixels"], 0)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_private_capture_status_counts_supported_files_without_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            for name in ["frame-a.jpg", "frame-b.jpeg", "frame-c.png", "ignore.txt", "clip.mp4"]:
                (root / name).write_text("placeholder", encoding="utf-8")

            payload = build_private_capture_status_payload(root)
            body = json.dumps(payload, ensure_ascii=False)

        self.assertTrue(payload["capture_status"]["configured"])
        self.assertTrue(payload["capture_status"]["folder_available"])
        self.assertEqual(payload["capture_status"]["status"], "ready")
        self.assertEqual(payload["capture_status"]["frame_count"], 3)
        self.assertEqual(payload["capture_status"]["supported_image_count"], 3)
        self.assertNotIn(tmp_dir, body)
        for leaked_token in ["frame-a", "frame-b", "frame-c", "clip"]:
            self.assertNotIn(leaked_token, body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_private_capture_status_missing_directory_redacts_path(self) -> None:
        path = Path(tempfile.gettempdir()) / "abc-project-private-missing-test"
        payload = build_private_capture_status_payload(path)
        body = json.dumps(payload, ensure_ascii=False)

        self.assertTrue(payload["capture_status"]["configured"])
        self.assertFalse(payload["capture_status"]["folder_available"])
        self.assertEqual(payload["capture_status"]["status"], "missing")
        self.assertNotIn(str(path), body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)


class MockApiHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), MockApiHandler)
        cls.port = cls.server.server_port
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def fetch(self, path: str) -> tuple[int, str, str]:
        url = f"http://127.0.0.1:{self.port}{path}"
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.headers.get("Content-Type", ""), response.read().decode("utf-8")

    def assert_no_public_leak(self, body: str) -> None:
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_healthz_is_safe(self) -> None:
        status, content_type, body = self.fetch("/healthz")

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload, {
            "status": "ok",
            "service": "abc-project-mobile-mock-api",
            "contract_version": "road-hazard-events.v1",
            "dashboard": "same-origin",
        })
        self.assert_no_public_leak(body)

    def test_endpoint_returns_contract_json(self) -> None:
        status, content_type, body = self.fetch("/api/v1/road-hazard-events?severity=high&limit=3")

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        validate_payload(payload)
        self.assertEqual(payload["risk_summary"]["incident_count"], len(payload["events"]))
        self.assertLessEqual(len(payload["events"]), 3)
        self.assert_no_public_leak(body)

    def test_endpoint_supports_confidence_threshold_and_duplicate_merge(self) -> None:
        status, content_type, body = self.fetch("/api/v1/road-hazard-events?min_confidence=0.75&merge_duplicates=true")

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        validate_payload(payload)
        self.assertTrue(all(event["confidence"] >= 0.75 for event in payload["events"]))
        self.assertEqual(payload["risk_summary"]["incident_count"], len(payload["events"]))
        self.assert_no_public_leak(body)

    def test_partner_road_alerts_endpoint_returns_publishable_feed(self) -> None:
        status, content_type, body = self.fetch("/api/v1/partner-road-alerts?audience=all&min_severity=medium&min_confidence=0.70&merge_duplicates=true&limit=5")

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        validate_partner_alerts_payload(payload)
        self.assertEqual(payload["contract_version"], "partner-road-alerts.v1")
        self.assertEqual(payload["audience"], "all")
        self.assertLessEqual(len(payload["alerts"]), 5)
        self.assertTrue(all(alert["severity"] in {"medium", "high"} for alert in payload["alerts"]))
        self.assertTrue(all(alert["confidence"] >= 0.70 for alert in payload["alerts"]))
        self.assert_no_public_leak(body)

    def test_partner_road_alerts_endpoint_rejects_invalid_audience_safely(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.fetch("/api/v1/partner-road-alerts?audience=/mnt/c/ABC_PROJECT_PRIVATE/frame.jpg")

        self.assertEqual(ctx.exception.code, 400)
        body = ctx.exception.read().decode("utf-8")
        self.assertIn("audience", body)
        self.assertNotIn("ABC_PROJECT_PRIVATE", body)
        self.assert_no_public_leak(body)

    def test_endpoint_can_serve_configured_private_aggregate_adapter_output(self) -> None:
        original_config = getattr(self.server, "event_feed_config", EventFeedConfig())
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "events.json"
            path.write_text(json.dumps(_private_aggregate_contract_payload(), ensure_ascii=False), encoding="utf-8")
            self.server.event_feed_config = EventFeedConfig(mode="private_aggregate", aggregate_events_path=path)
            try:
                status, content_type, body = self.fetch("/api/v1/road-hazard-events?min_confidence=0.80")
            finally:
                self.server.event_feed_config = original_config

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        validate_payload(payload)
        self.assertEqual(payload["privacy"]["mode"], "private_aggregate_only")
        self.assertTrue(all(event["source"] == "private_aggregate_adapter" for event in payload["events"]))
        self.assertTrue(all(event["confidence"] >= 0.80 for event in payload["events"]))
        self.assertNotIn(tmp_dir, body)
        self.assert_no_public_leak(body)

    def test_endpoint_rejects_invalid_confidence_threshold_safely(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.fetch("/api/v1/road-hazard-events?min_confidence=private-frame.jpg")

        self.assertEqual(ctx.exception.code, 400)
        body = ctx.exception.read().decode("utf-8")
        self.assertIn("min_confidence", body)
        self.assert_no_public_leak(body)

    def test_project_status_endpoint_returns_mobile_safe_work_state(self) -> None:
        status, content_type, body = self.fetch("/api/v1/project-status")

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload["schema_version"], "project-status.v1")
        self.assertEqual(payload["project"], "ABC_PROJECT")
        self.assertEqual(payload["privacy"]["contains_real_camera_pixels"], False)
        self.assertEqual(payload["privacy"]["contains_private_paths"], False)
        self.assertEqual(payload["overall_status"], "working")
        self.assertTrue(payload["updated_at_kst"])
        self.assertGreaterEqual(len(payload["tasks"]), 3)
        self.assertTrue(any(task["status"] == "in_progress" for task in payload["tasks"]))
        self.assertIn("git", payload)
        self.assertIn("branch", payload["git"])
        self.assertIn("last_commit", payload["git"])
        self.assertNotIn("--enable-live-camera", body)
        self.assert_no_public_leak(body)

    def test_private_capture_status_endpoint_returns_aggregate_only_state(self) -> None:
        status, content_type, body = self.fetch("/api/v1/private-capture-status")

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload["schema_version"], "private-capture-status.v1")
        self.assertEqual(payload["privacy"]["contains_real_camera_pixels"], False)
        self.assertEqual(payload["privacy"]["contains_private_paths"], False)
        self.assertEqual(payload["privacy"]["publishes_frame_files"], False)
        self.assertEqual(payload["capture_status"]["status"], "unconfigured")
        self.assertEqual(payload["capture_status"]["published_pixels"], 0)
        self.assertTrue(payload["capture_status"]["path_redacted"])
        self.assert_no_public_leak(body)

    def test_root_serves_public_browser_launcher(self) -> None:
        status, content_type, body = self.fetch("/")

        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        for token in ["ABC_PROJECT 브라우저 선택", "프로젝트 브라우저", "헤르메스 프로젝트 현황", "/project", "/hermes"]:
            self.assertIn(token, body)
        self.assert_no_public_leak(body)

    def test_project_route_serves_live_video_detection_dashboard(self) -> None:
        status, content_type, body = self.fetch("/project")

        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        for token in ["CCTV 객체탐지 대시보드", "작업 PC Logitech CCTV", "객체 탐지", "/api/v1/cctv-stream", "project-live-video", "detection-overlay", "responsive-shell", "app.js", "/api/v1/road-hazard-events"]:
            self.assertIn(token, body)
        self.assertNotIn("getUserMedia", body)
        self.assert_no_public_leak(body)

    def test_hermes_route_serves_question_only_chatbot(self) -> None:
        status, content_type, body = self.fetch("/hermes")

        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        for token in ["헤르메스 프로젝트 현황", "질문만 가능", "민감정보", "hermes-chat-form", "hermes-chatbot.js", "/api/v1/hermes-chatbot"]:
            self.assertIn(token, body)
        self.assert_no_public_leak(body)

    def test_index_html_serves_mobile_dashboard(self) -> None:
        status, content_type, body = self.fetch("/project")

        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        self.assertIn("ABC_PROJECT CCTV 객체탐지 대시보드", body)
        self.assert_no_public_leak(body)

    def test_app_js_served_and_uses_canonical_api(self) -> None:
        status, content_type, body = self.fetch("/app.js")

        self.assertEqual(status, 200)
        self.assertIn("application/javascript", content_type)
        self.assertIn('fetch(buildApiEndpoint()', body)
        self.assertIn('/api/v1/road-hazard-events', body)
        self.assertIn('min_confidence', body)
        self.assertIn('merge_duplicates', body)
        self.assertIn('/api/v1/project-status', body)
        self.assertIn('/api/v1/private-capture-status', body)
        self.assertIn('renderProjectStatus', body)
        self.assertIn('assertCaptureStatusPrivacySafe', body)
        self.assertIn('renderCaptureStatus', body)
        self.assertIn('project-live-video', body)
        self.assertIn('detection-overlay', body)
        self.assertIn('startProjectCamera', body)
        self.assertIn('/api/v1/cctv-stream', body)
        self.assertNotIn('getUserMedia', body)
        self.assertNotIn('navigator.mediaDevices', body)
        self.assertNotIn('fetch("privacy_safe_analysis.json"', body)
        self.assertIn("contains_real_camera_pixels", body)
        self.assertIn("contains_private_paths", body)
        self.assertIn("publishes_frame_files", body)
        self.assert_no_public_leak(body)

    def test_hermes_chatbot_js_is_question_only(self) -> None:
        status, content_type, body = self.fetch("/hermes-chatbot.js")

        self.assertEqual(status, 200)
        self.assertIn("application/javascript", content_type)
        self.assertIn("/api/v1/hermes-chatbot", body)
        self.assertIn("question", body)
        self.assertIn("민감정보", body)
        self.assert_no_public_leak(body)

    def test_hermes_chatbot_answers_project_status_but_refuses_sensitive_questions(self) -> None:
        status, content_type, status_body = self.fetch("/api/v1/hermes-chatbot?q=status")
        sensitive_status, _, sensitive_body = self.fetch("/api/v1/hermes-chatbot?q=api%20key%20password%20token")

        self.assertEqual(status, 200)
        self.assertEqual(sensitive_status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(status_body)
        refusal_payload = json.loads(sensitive_body)
        self.assertEqual(payload["schema_version"], "hermes-chatbot.v1")
        self.assertEqual(payload["mode"], "question_only")
        self.assertFalse(payload["refused"])
        self.assertIn("ABC_PROJECT", payload["answer"])
        self.assertTrue(refusal_payload["refused"])
        self.assertIn("민감정보", refusal_payload["answer"])
        self.assert_no_public_leak(status_body)
        self.assert_no_public_leak(sensitive_body)

    def test_static_asset_serves_synthetic_svg(self) -> None:
        status, content_type, body = self.fetch("/synthetic_road_preview.svg")

        self.assertEqual(status, 200)
        self.assertIn("image/svg+xml", content_type)
        self.assertIn("PRIVACY-SAFE SYNTHETIC DEMO", body)
        self.assert_no_public_leak(body)

    def test_dashboard_and_api_share_origin(self) -> None:
        dashboard_status, _, dashboard_body = self.fetch("/")
        api_status, _, api_body = self.fetch("/api/v1/road-hazard-events")

        self.assertEqual(dashboard_status, 200)
        self.assertEqual(api_status, 200)
        self.assertIn("/api/v1/road-hazard-events", dashboard_body)
        validate_payload(json.loads(api_body))

    def test_static_path_traversal_is_rejected(self) -> None:
        for path in ["/../AGENTS.md", "/%2e%2e/AGENTS.md", "/mobile_test/../AGENTS.md", "/scripts/start_mock_api_server.sh", "/.env"]:
            with self.subTest(path=path):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self.fetch(path)
                self.assertEqual(ctx.exception.code, 404)

    def test_static_api_fixture_is_not_served_directly(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.fetch("/api/v1/road_hazard_events.sample.json")

        self.assertEqual(ctx.exception.code, 404)

    def test_unknown_route_returns_404(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.fetch("/api/v1/unknown")

        self.assertEqual(ctx.exception.code, 404)

    def test_live_cctv_stream_is_disabled_by_default(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.fetch("/api/v1/cctv-stream")

        self.assertEqual(ctx.exception.code, 403)
        self.assertIn("application/json", ctx.exception.headers.get("Content-Type", ""))
        self.assertNotIn("multipart/x-mixed-replace", ctx.exception.headers.get("Content-Type", ""))
        body = ctx.exception.read().decode("utf-8")
        payload = json.loads(body)
        self.assertIn("disabled", payload["message"])
        self.assertNotIn("camera_index", body)
        self.assertNotIn("--enable-live-camera", body)
        self.assert_no_public_leak(body)

    def test_live_cctv_stream_post_is_not_allowed(self) -> None:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/v1/cctv-stream",
            data=b"{}",
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)

        self.assertEqual(ctx.exception.code, 405)
        body = ctx.exception.read().decode("utf-8")
        self.assert_no_public_leak(body)

    def test_post_is_not_allowed(self) -> None:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/v1/road-hazard-events",
            data=b"{}",
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)

        self.assertEqual(ctx.exception.code, 405)


if __name__ == "__main__":
    unittest.main()
