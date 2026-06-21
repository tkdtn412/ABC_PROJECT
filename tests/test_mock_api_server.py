#!/usr/bin/env python3
"""Tests for the privacy-safe mock road hazard API and dashboard server."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from http.server import ThreadingHTTPServer

from scripts.validate_api_contract import validate_payload
from scripts.adapt_private_aggregate_to_events import build_contract_payload
from scripts.check_live_camera_readiness import ReadinessOptions, build_readiness_payload
from scripts.check_windows_wsl_camera_bridge_readiness import (
    BridgeReadinessOptions,
    build_bridge_readiness_payload,
    validate_bridge_url_local_only,
)
from vision_demo.model_inference import (
    COCO_CLASS_NAMES,
    ModelConfig,
    build_model_status_payload,
    draw_detections_on_jpeg,
    detections_to_contract_events,
    filter_detections_by_road_roi,
    infer_detections_from_jpeg,
    parse_yolov8_output,
)

from mock_api.server import (
    EventFeedConfig,
    MockApiHandler,
    _assert_public_json_structure_safe,
    _next_pipeline_task_status,
    build_partner_alerts_payload,
    build_private_capture_status_payload,
    build_project_status_payload,
    build_response_payload,
    load_event_feed,
    merge_duplicate_events,
    run,
    stabilize_live_detections,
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


class FakeDnnNet:
    def __init__(self) -> None:
        self.input_seen = False

    def setInput(self, _blob: object) -> None:  # noqa: N802 - OpenCV API shape
        self.input_seen = True

    def forward(self) -> list[list[list[float]]]:
        output = [[[0.0] for _ in range(84)]]
        output[0][0] = [320.0]
        output[0][1] = [240.0]
        output[0][2] = [160.0]
        output[0][3] = [80.0]
        output[0][4 + 24] = [0.88]  # backpack -> fallen_object
        return output


class FakeDnn:
    def __init__(self) -> None:
        self.net = FakeDnnNet()

    def readNetFromONNX(self, _path: str) -> FakeDnnNet:  # noqa: N802 - OpenCV API shape
        return self.net

    def blobFromImage(self, _frame: object, _scale: float, _size: tuple[int, int], swapRB: bool, crop: bool) -> object:  # noqa: N802 - OpenCV API shape
        self.swap_rb = swapRB
        self.crop = crop
        return {"blob": True}


class FakeCv2ForInference:
    IMREAD_COLOR = 1

    def __init__(self) -> None:
        self.dnn = FakeDnn()

    def imdecode(self, _buffer: object, _flags: int) -> object:
        class Frame:
            shape = (480, 640, 3)
        return Frame()


class FakeNpForInference:
    uint8 = "uint8"

    def frombuffer(self, data: bytes, dtype: object) -> object:
        return {"data_len": len(data), "dtype": dtype}


class ModelInferenceAdapterTest(unittest.TestCase):
    def test_model_status_without_path_fails_closed_without_leaking_pixels(self) -> None:
        payload = build_model_status_payload(ModelConfig(model_path=None), cv2_module=None)
        body = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(payload["schema_version"], "model-inference-status.v1")
        self.assertEqual(payload["status"], "model_unconfigured")
        self.assertFalse(payload["checks"]["model_configured"])
        self.assertFalse(payload["privacy"]["contains_real_camera_pixels"])
        self.assertFalse(payload["privacy"]["contains_private_paths"])
        self.assertFalse(payload["privacy"]["publishes_frame_files"])
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_model_status_redacts_configured_model_path(self) -> None:
        payload = build_model_status_payload(
            ModelConfig(model_path=Path("/mnt/c/ABC_PROJECT_PRIVATE/models/yolov8n.onnx")),
            cv2_module=None,
        )
        body = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(payload["status"], "opencv_unavailable")
        self.assertTrue(payload["checks"]["model_configured"])
        self.assertTrue(payload["checks"]["model_path_redacted"])
        self.assertNotIn("ABC_PROJECT_PRIVATE", body)
        self.assertNotIn("yolov8n.onnx", body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_yolov8_output_parser_maps_vehicle_to_road_hazard_event(self) -> None:
        # YOLOv8 ONNX shape: [1, 84, N]. Class 2 is COCO car.
        output = [[[0.0, 0.0] for _ in range(84)]]
        output[0][0] = [320.0, 120.0]
        output[0][1] = [240.0, 80.0]
        output[0][2] = [160.0, 80.0]
        output[0][3] = [80.0, 40.0]
        output[0][4 + 2] = [0.92, 0.40]

        detections = parse_yolov8_output(output, frame_width=640, frame_height=480, confidence_threshold=0.7)

        self.assertEqual(len(detections), 1)
        self.assertEqual(detections[0]["hazard_type"], "stopped_vehicle")
        self.assertEqual(detections[0]["model_class"], "car")
        self.assertEqual(detections[0]["confidence"], 0.92)
        self.assertEqual(detections[0]["bbox_norm"], [0.375, 0.417, 0.25, 0.167])

    def test_single_class_pothole_model_output_maps_to_pothole(self) -> None:
        output = [[[0.0, 0.0] for _ in range(5)]]
        output[0][0] = [320.0, 200.0]
        output[0][1] = [240.0, 200.0]
        output[0][2] = [160.0, 80.0]
        output[0][3] = [80.0, 40.0]
        output[0][4] = [0.91, 0.40]

        detections = parse_yolov8_output(output, frame_width=640, frame_height=480, confidence_threshold=0.6, class_names=["pothole"])

        self.assertEqual(len(detections), 1)
        self.assertEqual(detections[0]["hazard_type"], "pothole")
        self.assertEqual(detections[0]["label"], "포트홀 후보")

    def test_yolov8_output_parser_accepts_numpy_like_tolist_shape(self) -> None:
        class NumpyLikeOutput:
            def tolist(self) -> list[list[list[float]]]:
                output = [[[0.0] for _ in range(84)]]
                output[0][0] = [320.0]
                output[0][1] = [240.0]
                output[0][2] = [160.0]
                output[0][3] = [80.0]
                output[0][4 + 24] = [0.88]
                return output

        detections = parse_yolov8_output(NumpyLikeOutput(), frame_width=640, frame_height=480, confidence_threshold=0.7)

        self.assertEqual(len(detections), 1)
        self.assertEqual(detections[0]["hazard_type"], "fallen_object")
        self.assertEqual(detections[0]["label"], "낙하물 후보")

    def test_yolov8_output_parser_maps_screen_photo_to_object_candidate(self) -> None:
        output = [[[0.0] for _ in range(84)]]
        output[0][0] = [320.0]
        output[0][1] = [240.0]
        output[0][2] = [200.0]
        output[0][3] = [150.0]
        output[0][4 + 62] = [0.12]  # tv/screen-like photo shown to camera

        detections = parse_yolov8_output(output, frame_width=640, frame_height=480, confidence_threshold=0.10)

        self.assertEqual(len(detections), 1)
        self.assertEqual(detections[0]["hazard_type"], "fallen_object")
        self.assertEqual(detections[0]["label"], "낙하물 후보")
        self.assertEqual(detections[0]["model_class"], "tv")

    def test_yolov8_output_parser_suppresses_duplicate_tv_background_but_keeps_large_object_candidates(self) -> None:
        output = [[[0.0, 0.0, 0.0, 0.0, 0.0] for _ in range(84)]]
        output[0][0] = [320.0, 322.0, 320.0, 320.0, 320.0]
        output[0][1] = [240.0, 242.0, 240.0, 240.0, 240.0]
        output[0][2] = [635.0, 630.0, 620.0, 120.0, 350.0]
        output[0][3] = [470.0, 468.0, 470.0, 90.0, 280.0]
        output[0][4 + 62] = [0.45, 0.40, 0.0, 0.0, 0.0]  # full-screen tv/background boxes should be ignored
        output[0][4 + 63] = [0.0, 0.0, 0.0, 0.0, 0.61]  # large laptop/monitor background should be ignored
        output[0][4 + 67] = [0.0, 0.0, 0.38, 0.0, 0.0]  # large phone/photo object should remain visible
        output[0][4 + 65] = [0.0, 0.0, 0.0, 0.51, 0.0]  # remote-like obstacle should remain

        detections = parse_yolov8_output(output, frame_width=640, frame_height=480, confidence_threshold=0.10)

        self.assertEqual([d["model_class"] for d in detections], ["remote", "cell phone"])
        self.assertTrue(all(d["hazard_type"] == "fallen_object" for d in detections))

    def test_yolov8_output_parser_suppresses_tiny_edge_noise_boxes(self) -> None:
        output = [[[0.0, 0.0] for _ in range(84)]]
        output[0][0] = [20.0, 320.0]
        output[0][1] = [10.0, 240.0]
        output[0][2] = [40.0, 120.0]
        output[0][3] = [25.0, 90.0]
        output[0][4 + 36] = [0.73, 0.0]  # tiny top-edge skateboard noise
        output[0][4 + 65] = [0.0, 0.51]

        detections = parse_yolov8_output(output, frame_width=640, frame_height=480, confidence_threshold=0.08)

        self.assertEqual([d["model_class"] for d in detections], ["remote"])

    def test_yolov8_output_parser_keeps_unmapped_coco_objects_as_generic_candidates(self) -> None:
        output = [[[0.0] for _ in range(84)]]
        output[0][0] = [320.0]
        output[0][1] = [240.0]
        output[0][2] = [200.0]
        output[0][3] = [150.0]
        output[0][4 + 72] = [0.18]  # refrigerator is not road-specific but should still show as a generic object candidate

        detections = parse_yolov8_output(output, frame_width=640, frame_height=480, confidence_threshold=0.08)

        self.assertEqual(len(detections), 1)
        self.assertEqual(detections[0]["hazard_type"], "object_candidate")
        self.assertEqual(detections[0]["label"], "객체 후보")

    def test_draw_detections_on_jpeg_renders_current_frame_overlay(self) -> None:
        try:
            import cv2
            import numpy as np
        except ModuleNotFoundError as exc:
            raise unittest.SkipTest("OpenCV/numpy are not installed in this Python environment") from exc

        frame = np.zeros((100, 200, 3), dtype=np.uint8)
        ok, encoded = cv2.imencode(".jpg", frame)
        self.assertTrue(ok)

        annotated = draw_detections_on_jpeg(
            encoded.tobytes(),
            [{"bbox_norm": [0.25, 0.25, 0.5, 0.5], "label": "야생동물 후보", "confidence": 0.89, "hazard_type": "wild_animal"}],
            cv2_module=cv2,
            np_module=np,
        )
        decoded = cv2.imdecode(np.frombuffer(annotated, dtype=np.uint8), cv2.IMREAD_COLOR)

        self.assertIsNotNone(decoded)
        self.assertGreater(int(decoded.sum()), 0)

    def test_live_detection_stabilizer_does_not_hold_empty_dropouts(self) -> None:
        detection = {"hazard_type": "fallen_object", "confidence": 0.2, "bbox_norm": [0.1, 0.1, 0.2, 0.2]}

        current, snapshot, held = stabilize_live_detections([detection], None, now=10.0)
        self.assertEqual(current, [detection])
        self.assertFalse(held)

        current, snapshot, held = stabilize_live_detections([], snapshot, now=10.1)
        self.assertEqual(current, [])
        self.assertFalse(held)

    def test_live_detection_roi_filter_uses_local_boxes_without_exposing_geometry_config(self) -> None:
        detections = [
            {"hazard_type": "fallen_object", "confidence": 0.93, "bbox_norm": [0.45, 0.64, 0.12, 0.12]},
            {"hazard_type": "fallen_object", "confidence": 0.82, "bbox_norm": [0.08, 0.12, 0.18, 0.18]},
            {"hazard_type": "stopped_vehicle", "confidence": 0.88, "bbox_norm": [0.76, 0.70, 0.10, 0.10]},
        ]

        lower_road = filter_detections_by_road_roi(detections, "lower_road")
        center_lane = filter_detections_by_road_roi(detections, "center_lane")

        self.assertEqual([item["confidence"] for item in lower_road], [0.93, 0.88])
        self.assertEqual([item["confidence"] for item in center_lane], [0.93])
        with self.assertRaises(ValueError) as ctx:
            filter_detections_by_road_roi(detections, "/mnt/c/ABC_PROJECT_PRIVATE/roi.json")
        self.assertIn("road_roi", str(ctx.exception))
        self.assertNotIn("ABC_PROJECT_PRIVATE", str(ctx.exception))
        self.assertNotIn("roi.json", str(ctx.exception))

    def test_jpeg_inference_can_apply_center_lane_roi_before_returning_overlay_metadata(self) -> None:
        cv2_module = FakeCv2ForInference()
        detections = infer_detections_from_jpeg(
            b"fake-jpeg-bytes",
            ModelConfig(model_path=Path("/mnt/c/ABC_PROJECT_PRIVATE/models/yolov8n-center-lane-test.onnx"), confidence_threshold=0.45),
            cv2_module=cv2_module,
            np_module=FakeNpForInference(),
            road_roi="center_lane",
        )
        body = json.dumps(detections, ensure_ascii=False)

        self.assertEqual(len(detections), 1)
        self.assertEqual(detections[0]["hazard_type"], "fallen_object")
        self.assertNotIn("ABC_PROJECT_PRIVATE", body)
        self.assertNotIn("polygon", body)
        self.assertNotIn("mask", body)

    def test_detections_convert_to_public_contract_events_without_boxes_or_paths(self) -> None:
        events = detections_to_contract_events([
            {"hazard_type": "stopped_vehicle", "confidence": 0.91, "model_class": "car", "bbox_norm": [0.1, 0.2, 0.3, 0.4]},
            {"hazard_type": "fallen_object", "confidence": 0.73, "model_class": "backpack", "bbox_norm": [0.2, 0.3, 0.1, 0.1]},
        ])
        body = json.dumps(events, ensure_ascii=False)

        self.assertEqual(events[0]["event_id"], "model-0000")
        self.assertEqual(events[0]["hazard_type"], "stopped_vehicle")
        self.assertEqual(events[0]["source"], "local_model_adapter")
        self.assertNotIn("bbox", body)
        self.assertNotIn("car", body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_jpeg_inference_returns_live_overlay_boxes_without_private_data(self) -> None:
        cv2_module = FakeCv2ForInference()
        detections = infer_detections_from_jpeg(
            b"fake-jpeg-bytes",
            ModelConfig(model_path=Path("/mnt/c/ABC_PROJECT_PRIVATE/models/yolov8n.onnx"), confidence_threshold=0.45),
            cv2_module=cv2_module,
            np_module=FakeNpForInference(),
        )
        body = json.dumps(detections, ensure_ascii=False)

        self.assertEqual(len(detections), 1)
        self.assertEqual(detections[0]["hazard_type"], "fallen_object")
        self.assertEqual(detections[0]["label"], "낙하물 후보")
        self.assertEqual(detections[0]["confidence"], 0.88)
        self.assertEqual(detections[0]["bbox_norm"], [0.375, 0.417, 0.25, 0.167])
        self.assertTrue(cv2_module.dnn.net.input_seen)
        self.assertNotIn("ABC_PROJECT_PRIVATE", body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_yolov8_output_parser_adds_action_centered_risk_metadata(self) -> None:
        rows = [
            [320, 260, 280, 220, *([0.0] * 80)],
            [120, 420, 55, 40, *([0.0] * 80)],
            [500, 420, 220, 120, *([0.0] * 80)],
        ]
        rows[0][4 + COCO_CLASS_NAMES.index("cow")] = 0.72
        rows[1][4 + COCO_CLASS_NAMES.index("bottle")] = 0.70
        rows[2][4 + COCO_CLASS_NAMES.index("suitcase")] = 0.76

        detections = parse_yolov8_output(rows, frame_width=640, frame_height=480, confidence_threshold=0.4)

        by_class = {detection["model_class"]: detection for detection in detections}
        animal = by_class["cow"]
        light_trash = by_class["bottle"]
        obstacle = by_class["suitcase"]
        self.assertEqual(animal["risk_group"], "animal_on_road")
        self.assertEqual(animal["recommended_action"], "slow_down_watch")
        self.assertEqual(animal["fine_class_policy"], "debug_only")
        self.assertEqual(light_trash["risk_group"], "light_debris")
        self.assertEqual(light_trash["recommended_action"], "monitor")
        self.assertEqual(light_trash["severity"], "low")
        self.assertEqual(obstacle["risk_group"], "solid_obstacle")
        self.assertEqual(obstacle["recommended_action"], "avoid_object")
        self.assertIn("risk_reason", obstacle)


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
            self.assertIn("LIVE_DETECTOR_TARGET_FPS", script_body)
            self.assertIn("--live-detector-target-fps", script_body)
            self.assertIn("--camera-source", script_body)
            self.assertIn("--camera-bridge-url", script_body)
            self.assertIn("check_windows_wsl_camera_bridge_readiness.py", script_body)
        self.assertIn("check_live_camera_frames.py", mobile_script)
        self.assertIn("CAMERA_MIN_FRAMES", mobile_script)
        self.assertIn("CAMERA_TARGET_FRAMES", mobile_script)

    def test_cloudflared_mobile_helper_tunnels_only_safe_local_dashboard(self) -> None:
        script = (PROJECT_ROOT / "scripts" / "start_cloudflared_mobile.ps1").read_text(encoding="utf-8")

        self.assertIn('$AllowedLocalUrl = "http://127.0.0.1:9510"', script)
        self.assertIn('cloudflared', script)
        self.assertIn('"tunnel", "--url", $AllowedLocalUrl', script)
        self.assertIn('check_mobile_link.sh', script)
        self.assertIn('cctv-stream', script)
        self.assertIn('synthetic/aggregate/status only', script)
        self.assertNotIn('ENABLE_LIVE_CAMERA=1', script)
        self.assertNotIn('ALLOW_PUBLIC_LIVE_CAMERA=1', script)
        self.assertNotIn('ALLOW_PUBLIC_BIND=1', script)
        self.assertNotIn('python -m http.server', script)
        self.assertNotIn('CAMERA_BRIDGE_URL=', script)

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

    def test_detection_model_taxonomy_includes_obstacle_classes(self) -> None:
        payload = build_response_payload({})

        validate_payload(payload)
        hazards = {event["hazard_type"] for event in payload["events"]}
        self.assertGreaterEqual(hazards, {"trash", "wild_animal", "road_damage"})

        for hazard_type in ["trash", "wild_animal", "road_damage"]:
            filtered = build_response_payload({"hazard_type": [hazard_type], "limit": ["2"]})
            validate_payload(filtered)
            self.assertTrue(filtered["events"])
            self.assertTrue(all(event["hazard_type"] == hazard_type for event in filtered["events"]))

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

    def test_road_roi_filter_is_privacy_safe_and_updates_summary(self) -> None:
        payload = build_response_payload({"road_roi": ["center_lane"], "min_confidence": ["0.70"], "merge_duplicates": ["true"]})
        body = json.dumps(payload, ensure_ascii=False)

        validate_payload(payload)
        self.assertEqual(payload["roi_filter"]["schema_version"], "redacted-road-roi-filter.v1")
        self.assertTrue(payload["roi_filter"]["applied"])
        self.assertEqual(payload["roi_filter"]["preset"], "center_lane")
        self.assertGreater(payload["roi_filter"]["excluded_count"], 0)
        self.assertEqual(payload["roi_filter"]["included_count"], 3)
        self.assertEqual(payload["risk_summary"]["incident_count"], len(payload["events"]))
        self.assertTrue({event["event_id"] for event in payload["events"]}.issubset({"syn-0000", "syn-0002", "syn-0006"}))
        self.assertNotIn("bbox", body)
        self.assertNotIn("polygon", body)
        self.assertNotRegex(body, FORBIDDEN_PUBLIC_PATTERN)

    def test_legacy_roi_filter_bool_maps_to_lower_road(self) -> None:
        payload = build_response_payload({"roi_filter": ["true"]})

        validate_payload(payload)
        self.assertEqual(payload["roi_filter"]["preset"], "lower_road")
        self.assertEqual(payload["roi_filter"]["candidate_count"], 9)
        self.assertEqual(payload["roi_filter"]["included_count"], 6)
        self.assertEqual(payload["risk_summary"]["incident_count"], 6)

    def test_invalid_road_roi_filter_is_rejected_safely(self) -> None:
        for query in [{"road_roi": ["/mnt/c/ABC_PROJECT_PRIVATE/roi.json"]}, {"road_roi": ["lower_road", "center_lane"]}, {"roi_filter": ["maybe"]}]:
            with self.subTest(query=query):
                with self.assertRaises(ValueError) as ctx:
                    build_response_payload(query)
                self.assertNotRegex(str(ctx.exception), FORBIDDEN_PUBLIC_PATTERN)

    def test_private_aggregate_roi_filter_does_not_require_public_geometry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "events.json"
            path.write_text(json.dumps(_private_aggregate_contract_payload(), ensure_ascii=False), encoding="utf-8")
            payload = build_response_payload({"road_roi": ["lower_road"]}, EventFeedConfig(mode="private_aggregate", aggregate_events_path=path))
            body = json.dumps(payload, ensure_ascii=False)

        validate_payload(payload)
        self.assertEqual(payload["privacy"]["mode"], "private_aggregate_only")
        self.assertTrue(payload["roi_filter"]["applied"])
        self.assertEqual(payload["roi_filter"]["candidate_count"], len(payload["events"]))
        self.assertEqual(payload["roi_filter"]["excluded_count"], 0)
        self.assertNotIn(tmp_dir, body)
        self.assertNotIn("bbox", body)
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
        try:
            cls.server = ThreadingHTTPServer(("127.0.0.1", 0), MockApiHandler)
        except PermissionError as exc:
            raise unittest.SkipTest("loopback socket creation is not permitted in this sandbox") from exc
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

    def test_endpoint_supports_road_roi_filter_without_geometry_leak(self) -> None:
        status, content_type, body = self.fetch("/api/v1/road-hazard-events?road_roi=lower_road&min_confidence=0.70&merge_duplicates=true")

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        validate_payload(payload)
        self.assertTrue(payload["roi_filter"]["applied"])
        self.assertEqual(payload["roi_filter"]["preset"], "lower_road")
        self.assertGreater(payload["roi_filter"]["excluded_count"], 0)
        self.assertNotIn("bbox", body)
        self.assertNotIn("polygon", body)
        self.assert_no_public_leak(body)

    def test_endpoint_rejects_unsafe_road_roi_without_echoing_value(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.fetch("/api/v1/road-hazard-events?road_roi=/mnt/c/ABC_PROJECT_PRIVATE/frame.jpg")

        self.assertEqual(ctx.exception.code, 400)
        body = ctx.exception.read().decode("utf-8")
        self.assertIn("road_roi", body)
        self.assertNotIn("ABC_PROJECT_PRIVATE", body)
        self.assertNotIn("frame.jpg", body)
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
        self.assertIn(payload["overall_status"], {"paused", "idle", "working", "unknown"})
        self.assertTrue(payload["updated_at_kst"])
        self.assertIn("automation", payload)
        self.assertIn("active_count", payload["automation"])
        self.assertIn("paused_count", payload["automation"])
        self.assertIn("camera_readiness", payload)
        camera = payload["camera_readiness"]
        self.assertEqual(camera["schema_version"], "redacted-camera-readiness-summary.v1")
        self.assertIn(camera["status"], {"ready", "partial", "not_ready", "unknown"})
        self.assertEqual(camera["privacy"]["contains_real_camera_pixels"], False)
        self.assertEqual(camera["privacy"]["contains_private_paths"], False)
        self.assertEqual(camera["privacy"]["contains_device_details"], False)
        self.assertEqual(camera["privacy"]["publishes_frame_files"], False)
        self.assertTrue(camera["privacy"]["publishable"])
        self.assertIn("model_live_readiness", payload)
        model_live = payload["model_live_readiness"]
        self.assertEqual(model_live["schema_version"], "redacted-model-live-readiness-summary.v1")
        self.assertIn(model_live["status"], {"ready", "partial", "not_ready", "unknown"})
        self.assertTrue(model_live["model_path_redacted"])
        self.assertFalse(model_live["privacy"]["contains_real_camera_pixels"])
        self.assertFalse(model_live["privacy"]["contains_private_paths"])
        self.assertFalse(model_live["privacy"]["contains_private_filenames"])
        self.assertFalse(model_live["privacy"]["contains_private_media_urls"])
        self.assertFalse(model_live["privacy"]["contains_device_details"])
        self.assertFalse(model_live["privacy"]["contains_commands"])
        self.assertFalse(model_live["privacy"]["publishes_frame_files"])
        self.assertFalse(model_live["privacy"]["publishes_detection_boxes"])
        self.assertTrue(model_live["privacy"]["publishable"])
        self.assertGreaterEqual(len(payload["tasks"]), 3)
        if payload["overall_status"] == "paused":
            self.assertFalse(any(task["status"] == "in_progress" for task in payload["tasks"]))
        self.assertIn("git", payload)
        self.assertIn("branch", payload["git"])
        self.assertIn("last_commit", payload["git"])
        self.assertNotIn("--enable-live-camera", body)
        self.assert_no_public_leak(body)

    def test_next_pipeline_status_tracks_automation_state(self) -> None:
        cases = {
            "working": "in_progress",
            "paused": "paused",
            "idle": "queued",
            "unknown": "queued",
        }
        for automation_status, expected_task_status in cases.items():
            with self.subTest(automation_status=automation_status):
                self.assertEqual(_next_pipeline_task_status(automation_status), expected_task_status)

    def test_project_status_task_state_is_consistent_when_cron_paused(self) -> None:
        previous = os.environ.get("HERMES_MANAGER_CRON_JOBS_JSON")
        with tempfile.TemporaryDirectory() as tmp_dir:
            cron_path = Path(tmp_dir) / "jobs.json"
            cron_path.write_text(
                json.dumps({"jobs": [{"id": "auto-manager", "name": "ABC manager", "enabled": False, "state": "paused", "last_status": "success"}]}),
                encoding="utf-8",
            )
            os.environ["HERMES_MANAGER_CRON_JOBS_JSON"] = str(cron_path)
            try:
                payload = build_project_status_payload()
            finally:
                if previous is None:
                    os.environ.pop("HERMES_MANAGER_CRON_JOBS_JSON", None)
                else:
                    os.environ["HERMES_MANAGER_CRON_JOBS_JSON"] = previous

        body = json.dumps(payload, ensure_ascii=False)
        next_pipeline = next(task for task in payload["tasks"] if task["id"] == "next-pipeline")
        self.assertEqual(payload["overall_status"], "paused")
        self.assertEqual(next_pipeline["status"], "paused")
        self.assertFalse(any(task["status"] == "in_progress" for task in payload["tasks"]))
        self.assert_no_public_leak(body)

    def test_project_status_redacts_configured_multi_camera_readiness(self) -> None:
        raw_payload = {
            "schema_version": "multi-live-camera-frame-check.v1",
            "status": "multi_camera_target_met",
            "checks": {
                "camera_count_requested": 2,
                "camera_indexes": [0, 2],
                "all_minimum_met": True,
                "all_target_met": True,
            },
            "cameras": [
                {"camera_index": 0, "frames_read": 31, "width": 1280, "height": 720, "fps": 30},
                {"camera_index": 2, "frames_read": 30, "width": 1280, "height": 720, "fps": 30},
            ],
            "privacy": {"publishable": False, "contains_real_camera_pixels": False},
        }
        previous = os.environ.get("ABC_CAMERA_READINESS_STATUS_JSON")
        with tempfile.TemporaryDirectory() as tmp_dir:
            readiness_path = Path(tmp_dir) / "private-readiness.json"
            readiness_path.write_text(json.dumps(raw_payload), encoding="utf-8")
            os.environ["ABC_CAMERA_READINESS_STATUS_JSON"] = str(readiness_path)
            try:
                status, content_type, body = self.fetch("/api/v1/project-status")
            finally:
                if previous is None:
                    os.environ.pop("ABC_CAMERA_READINESS_STATUS_JSON", None)
                else:
                    os.environ["ABC_CAMERA_READINESS_STATUS_JSON"] = previous

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        camera = payload["camera_readiness"]
        self.assertEqual(camera["status"], "ready")
        self.assertEqual(camera["camera_count_requested"], 2)
        self.assertEqual(camera["camera_count_ready"], 2)
        self.assertEqual(camera["min_frames_observed"], 30)
        self.assertEqual(camera["total_frames_read"], 61)
        self.assertTrue(camera["all_target_met"])
        for forbidden in [str(readiness_path), tmp_dir, "camera_index", "camera_indexes", "127.0.0.1", "/dev/video", "1280", "720", "private-readiness"]:
            self.assertNotIn(forbidden, body)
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

    def test_model_status_endpoint_returns_redacted_model_readiness(self) -> None:
        status, content_type, body = self.fetch("/api/v1/model-status")

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload["schema_version"], "model-inference-status.v1")
        self.assertIn(payload["status"], {"model_unconfigured", "opencv_unavailable", "model_file_missing", "model_ready_local_only", "model_load_failed", "opencv_dnn_unavailable"})
        self.assertFalse(payload["privacy"]["contains_real_camera_pixels"])
        self.assertFalse(payload["privacy"]["contains_private_paths"])
        self.assertTrue(payload["checks"]["model_path_redacted"])
        self.assert_no_public_leak(body)

    def test_live_detections_endpoint_is_available_for_real_overlay(self) -> None:
        status, content_type, body = self.fetch("/api/v1/live-detections")

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload["schema_version"], "live-detections.v1")
        self.assertFalse(payload["privacy"]["contains_private_paths"])
        self.assertFalse(payload["privacy"]["contains_real_camera_pixels"])
        self.assertFalse(payload["fresh"])
        self.assertFalse(payload["held_previous_detections"])
        self.assertIsNone(payload["frame_id"])
        self.assertIsNone(payload["stream_frame_id"])
        self.assertIsNone(payload["detector_frame_id"])
        self.assertEqual(payload["stream"], {})
        self.assertEqual(payload["detector"], {})
        self.assertIsInstance(payload["server_time_ms"], int)
        self.assertIn("detections", payload)
        self.assert_no_public_leak(body)

    def test_public_json_structure_guard_rejects_geometry_and_fine_classes(self) -> None:
        for forbidden_payload in [
            {"detections": [{"bbox_norm": [0.1, 0.2, 0.3, 0.4]}]},
            {"detections": [{"model_class": "car"}]},
            {"roi": {"polygon": [[0, 0], [1, 1]]}},
        ]:
            with self.subTest(payload=forbidden_payload):
                with self.assertRaises(ValueError):
                    _assert_public_json_structure_safe(forbidden_payload, "unit-test")

    def test_latest_overlay_detections_expire_after_ttl(self) -> None:
        detection = {"hazard_type": "fallen_object", "confidence": 0.8, "bbox_norm": [0.1, 0.1, 0.2, 0.2]}

        class FakeHandler:
            server = type("Server", (), {})()

        handler = FakeHandler()
        handler.server.latest_stream_detections = [detection]
        handler.server.latest_stream_detections_at = time.monotonic()
        self.assertEqual(MockApiHandler._latest_overlay_detections(handler, ttl_seconds=1.0), [detection])

        handler.server.latest_stream_detections_at = time.monotonic() - 1.5
        self.assertEqual(MockApiHandler._latest_overlay_detections(handler, ttl_seconds=1.0), [])

    def test_live_detections_response_clears_stale_overlay_boxes(self) -> None:
        detection = {"hazard_type": "fallen_object", "confidence": 0.8, "bbox_norm": [0.1, 0.1, 0.2, 0.2]}

        class FakeRelay:
            def stats(self) -> dict:
                return {"frame_id": 42, "stream_fps": 20.0, "last_error": "ok"}

        class FakeHandler:
            _send_live_detections = MockApiHandler._send_live_detections
            _latest_overlay_detections = MockApiHandler._latest_overlay_detections

            def __init__(self) -> None:
                self.server = SimpleNamespace()
                self.sent: tuple[int, dict] | None = None

            def _send_json(self, status: int, payload: dict) -> None:
                self.sent = (status, payload)

            def _get_bridge_relay(self, _bridge_url: str) -> FakeRelay:
                return FakeRelay()

            def _ensure_live_detector(self, _relay: FakeRelay) -> None:
                return None

            def _run_detection_once_from_relay(self, _relay: FakeRelay) -> None:
                return None

        handler = FakeHandler()
        handler.server.enable_live_camera = True
        handler.server.model_path = object()
        handler.server.camera_source = "bridge_url"
        handler.server.camera_bridge_url = "http://127.0.0.1:8090/stream"
        handler.server.latest_stream_detections = [detection]
        handler.server.latest_stream_detections_at = time.monotonic() - 1.5
        handler.server.latest_detector_stats = {"frame_id": 41, "detection_fps": 1.0}

        handler._send_live_detections()

        self.assertIsNotNone(handler.sent)
        status, payload = handler.sent
        self.assertEqual(status, 200)
        self.assertEqual(payload["schema_version"], "live-detections.v1")
        self.assertFalse(payload["fresh"])
        self.assertFalse(payload["held_previous_detections"])
        self.assertEqual(payload["detections"], [])
        self.assertEqual(payload["status"], "ok_no_fresh_detections")
        self.assertEqual(payload["stream_frame_id"], 42)
        self.assertEqual(payload["detector_frame_id"], 41)
        self.assertGreaterEqual(payload["detector"]["updated_age_ms"], 1000)

    def test_live_detections_endpoint_filters_road_roi_without_geometry_config_leak(self) -> None:
        detections = [
            {"hazard_type": "fallen_object", "confidence": 0.8, "model_class": "backpack", "bbox_norm": [0.1, 0.1, 0.2, 0.2]},
            {"hazard_type": "pothole", "confidence": 0.9, "model_class": "pothole_class", "bbox_norm": [0.45, 0.70, 0.1, 0.1]},
        ]

        class FakeRelay:
            def stats(self) -> dict:
                return {"frame_id": 42, "stream_fps": 20.0, "last_error": "ok"}

        class FakeHandler:
            _send_live_detections = MockApiHandler._send_live_detections
            _latest_overlay_detections = MockApiHandler._latest_overlay_detections

            def __init__(self) -> None:
                self.server = SimpleNamespace()
                self.sent: tuple[int, dict] | None = None

            def _send_json(self, status: int, payload: dict) -> None:
                self.sent = (status, payload)

            def _get_bridge_relay(self, _bridge_url: str) -> FakeRelay:
                return FakeRelay()

            def _ensure_live_detector(self, _relay: FakeRelay) -> None:
                return None

            def _run_detection_once_from_relay(self, _relay: FakeRelay) -> None:
                return None

        handler = FakeHandler()
        handler.server.enable_live_camera = True
        handler.server.model_path = object()
        handler.server.camera_source = "bridge_url"
        handler.server.camera_bridge_url = "http://127.0.0.1:8090/stream"
        handler.server.latest_stream_detections = detections
        handler.server.latest_stream_detections_at = time.monotonic()
        handler.server.latest_detector_stats = {"frame_id": 41, "detection_fps": 1.0}

        handler._send_live_detections({"road_roi": ["center_lane"]})

        self.assertIsNotNone(handler.sent)
        status, payload = handler.sent
        body = json.dumps(payload, ensure_ascii=False)
        self.assertEqual(status, 200)
        self.assertEqual(payload["schema_version"], "live-detections.v1")
        self.assertTrue(payload["fresh"])
        self.assertEqual([item["hazard_type"] for item in payload["detections"]], ["pothole"])
        self.assertEqual(payload["detections"][0]["confidence"], 0.9)
        self.assertTrue(payload["detections"][0]["redaction"]["geometry_removed"])
        self.assertTrue(payload["detections"][0]["redaction"]["fine_model_class_removed"])
        self.assertFalse(payload["privacy"]["contains_bounding_boxes"])
        self.assertFalse(payload["privacy"]["contains_roi_geometry"])
        self.assertFalse(payload["privacy"]["contains_fine_model_classes"])
        self.assertNotIn("bbox", body)
        self.assertNotIn("bbox_norm", body)
        self.assertNotIn("pothole_class", body)
        self.assertNotIn("backpack", body)
        self.assertNotIn("polygon", body)
        self.assertEqual(payload["roi_filter"]["schema_version"], "redacted-road-roi-filter.v1")
        self.assertEqual(payload["roi_filter"]["preset"], "center_lane")
        self.assertEqual(payload["roi_filter"]["candidate_count"], 2)
        self.assertEqual(payload["roi_filter"]["included_count"], 1)
        self.assertFalse(payload["roi_filter"]["contains_roi_geometry"])
        self.assertFalse(payload["roi_filter"]["contains_bounding_boxes"])
        self.assertFalse(payload["roi_filter"]["contains_private_paths"])
        self.assertFalse(payload["roi_filter"]["contains_media_references"])
        self.assertNotIn("polygon", body)
        self.assertNotIn("mask", body)
        self.assertNotIn("/mnt", body)

    def test_project_status_includes_privacy_safe_model_and_live_detection_summaries(self) -> None:
        payload = build_project_status_payload()
        body = json.dumps(payload, ensure_ascii=False)

        self.assertEqual(payload["schema_version"], "project-status.v1")
        self.assertEqual(payload["model_status"]["schema_version"], "redacted-model-status-summary.v1")
        self.assertEqual(payload["live_detection"]["schema_version"], "redacted-live-detection-summary.v1")
        self.assertFalse(payload["model_status"]["privacy"]["contains_real_camera_pixels"])
        self.assertFalse(payload["model_status"]["privacy"]["contains_private_paths"])
        self.assertFalse(payload["live_detection"]["privacy"]["contains_real_camera_pixels"])
        self.assertFalse(payload["live_detection"]["privacy"]["contains_private_paths"])
        self.assertFalse(payload["live_detection"]["privacy"]["contains_bounding_boxes"])
        self.assertFalse(payload["live_detection"]["privacy"]["contains_fine_model_classes"])
        self.assertNotIn("bbox_norm", body)
        self.assert_no_public_leak(body)

    def test_project_status_redacts_model_path_from_model_summary(self) -> None:
        server = SimpleNamespace(
            model_path=Path("/mnt/c/ABC_PROJECT_PRIVATE/models/yolov8n.onnx"),
            model_confidence_threshold=0.6,
            model_input_size=640,
            model_class_names=None,
            enable_live_camera=False,
        )

        payload = build_project_status_payload(server)
        body = json.dumps(payload, ensure_ascii=False)

        self.assertTrue(payload["model_status"]["model_configured"])
        self.assertNotIn("ABC_PROJECT_PRIVATE", body)
        self.assertNotIn("yolov8n.onnx", body)
        self.assert_no_public_leak(body)

    def test_project_status_live_detection_summary_drops_boxes_and_fine_classes(self) -> None:
        server = SimpleNamespace(
            enable_live_camera=True,
            model_path=object(),
            model_confidence_threshold=0.6,
            model_input_size=640,
            model_class_names=None,
            latest_stream_detections=[
                {
                    "hazard_type": "fallen_object",
                    "confidence": 0.88,
                    "bbox_norm": [0.1, 0.2, 0.3, 0.4],
                    "model_class": "backpack",
                }
            ],
            latest_stream_detections_at=time.monotonic(),
            latest_detector_stats={"detection_fps": 2.0, "inference_ms": 40},
            latest_stream_stats={"stream_fps": 20.0},
        )

        payload = build_project_status_payload(server)
        body = json.dumps(payload, ensure_ascii=False)
        summary = payload["live_detection"]

        self.assertEqual(summary["status"], "fresh_detections")
        self.assertEqual(summary["detection_count"], 1)
        self.assertEqual(summary["detections_by_hazard_type"]["fallen_object"], 1)
        self.assertEqual(summary["max_confidence_percent"], 88)
        self.assertNotIn("bbox_norm", body)
        self.assertNotIn("backpack", body)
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
        for token in ["CCTV 객체탐지 대시보드", "작업 PC Logitech CCTV", "객체 탐지", "/api/v1/cctv-stream", "/api/v1/model-status", "project-live-video", "detection-overlay", "model-status", "responsive-shell", "app.js", "/api/v1/road-hazard-events"]:
            self.assertIn(token, body)
        self.assertNotIn("project-status-panel", body)
        self.assertNotIn("작업 상태 표시창", body)
        self.assertNotIn("getUserMedia", body)
        self.assert_no_public_leak(body)

    def test_hermes_route_serves_question_only_chatbot(self) -> None:
        status, content_type, body = self.fetch("/hermes")

        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        for token in ["헤르메스 프로젝트 현황", "작업 상태 표시창", "모델 상태", "라이브 탐지 집계", "질문만 가능", "민감정보", "hermes-chat-form", "hermes-dashboard.js", "hermes-chatbot.js", "/api/v1/hermes-chatbot", "/api/v1/project-status"]:
            self.assertIn(token, body)
        self.assertNotIn("project-live-video", body)
        self.assertNotIn("detection-overlay", body)
        self.assertNotIn("/api/v1/cctv-stream", body)
        self.assert_no_public_leak(body)

    def test_index_html_serves_mobile_dashboard(self) -> None:
        status, content_type, body = self.fetch("/project")

        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        self.assertIn("ABC_PROJECT CCTV 객체탐지 대시보드", body)
        for token in ["partner-alert-panel", "partner-alert-status", "partner-alert-summary", "partner-alert-list", "partner-alert-payload-preview", "파트너 도로 알림 피드"]:
            self.assertIn(token, body)
        self.assert_no_public_leak(body)

    def test_app_js_served_and_uses_canonical_api(self) -> None:
        status, content_type, body = self.fetch("/app.js")

        self.assertEqual(status, 200)
        self.assertIn("application/javascript", content_type)
        self.assertIn('fetch(buildApiEndpoint()', body)
        self.assertIn('/api/v1/road-hazard-events', body)
        self.assertIn('/api/v1/partner-road-alerts', body)
        self.assertIn('buildPartnerAlertsEndpoint', body)
        self.assertIn('assertPartnerAlertsPrivacySafe', body)
        self.assertIn('partner-road-alerts.v1', body)
        self.assertIn('hazard_type', body)
        self.assertIn('severity', body)
        self.assertIn('min_severity', body)
        self.assertIn('min_confidence', body)
        self.assertIn('merge_duplicates', body)
        self.assertIn('/api/v1/private-capture-status', body)
        self.assertNotIn('renderProjectStatus', body)
        self.assertIn('assertCaptureStatusPrivacySafe', body)
        self.assertIn('renderCaptureStatus', body)
        self.assertIn('project-live-video', body)
        self.assertIn('detection-overlay', body)
        self.assertIn('startProjectCamera', body)
        self.assertIn('/api/v1/cctv-stream', body)
        self.assertIn('/api/v1/model-status', body)
        self.assertIn('/api/v1/live-detections', body)
        self.assertIn('latestFrameMeta.fresh && Array.isArray(payload.detections) ? payload.detections : []', body)
        self.assertIn('payloadAgeMs <= STALE_OVERLAY_MS && detectorAgeMs <= STALE_OVERLAY_MS', body)
        self.assertIn('위치 박스 없이 집계만 표시', body)
        self.assertIn('fresh 탐지 없음, 오버레이 비움', body)
        self.assertNotIn('bbox_norm', body)
        self.assertNotIn('model_class', body)
        self.assertIn('refreshModelStatus', body)
        self.assertNotIn('currentDemoDetections', body)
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

    def test_hermes_dashboard_js_uses_project_status_api(self) -> None:
        status, content_type, body = self.fetch("/hermes-dashboard.js")

        self.assertEqual(status, 200)
        self.assertIn("application/javascript", content_type)
        self.assertIn("/api/v1/project-status", body)
        self.assertIn("project-automation-list", body)
        self.assertIn("자동작업 중지", body)
        self.assertIn("renderStatus", body)
        self.assertIn("redacted-camera-readiness-summary.v1", body)
        self.assertIn("2대 카메라 준비", body)
        self.assertIn("redacted-model-live-readiness-summary.v1", body)
        self.assertIn("모델/라이브 탐지", body)
        self.assertIn("publishes_detection_boxes", body)
        self.assertIn("contains_device_details", body)
        self.assertIn("publishes_frame_files", body)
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
