#!/usr/bin/env python3
"""Tests for live camera frame-count threshold checks."""
from __future__ import annotations

import json
import unittest

from scripts.check_live_camera_frames import FrameCheckOptions, build_frame_check_payload


class FakeCapture:
    def __init__(self, opened: bool = True, successful_reads: int = 30) -> None:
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
        return {3: 640.0, 4: 480.0, 5: 30.0}.get(prop_id, 0.0)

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


class LiveCameraFrameThresholdTest(unittest.TestCase):
    def test_target_30_frames_passes(self) -> None:
        capture = FakeCapture(successful_reads=30)
        payload = build_frame_check_payload(
            FrameCheckOptions(camera_index=0, min_frames=20, target_frames=30),
            cv2_module=FakeCv2(capture),
        )

        self.assertEqual(payload["status"], "frame_target_met")
        self.assertEqual(payload["checks"]["frames_read"], 30)
        self.assertEqual(payload["checks"]["min_frames"], 20)
        self.assertEqual(payload["checks"]["target_frames"], 30)
        self.assertTrue(payload["checks"]["target_met"])
        self.assertTrue(payload["checks"]["minimum_met"])
        self.assertTrue(capture.released)

    def test_minimum_20_frames_passes_with_warning_when_target_missed(self) -> None:
        capture = FakeCapture(successful_reads=24)
        payload = build_frame_check_payload(
            FrameCheckOptions(camera_index=0, min_frames=20, target_frames=30),
            cv2_module=FakeCv2(capture),
        )

        self.assertEqual(payload["status"], "frame_minimum_met_target_missed")
        self.assertEqual(payload["checks"]["frames_read"], 24)
        self.assertTrue(payload["checks"]["minimum_met"])
        self.assertFalse(payload["checks"]["target_met"])
        self.assertTrue(capture.released)

    def test_under_20_frames_fails_closed(self) -> None:
        capture = FakeCapture(successful_reads=19)
        payload = build_frame_check_payload(
            FrameCheckOptions(camera_index=0, min_frames=20, target_frames=30),
            cv2_module=FakeCv2(capture),
        )

        self.assertEqual(payload["status"], "frame_minimum_not_met")
        self.assertEqual(payload["checks"]["frames_read"], 19)
        self.assertFalse(payload["checks"]["minimum_met"])
        self.assertFalse(payload["checks"]["target_met"])
        self.assertTrue(capture.released)

    def test_output_is_aggregate_only(self) -> None:
        capture = FakeCapture(successful_reads=30)
        payload = build_frame_check_payload(
            FrameCheckOptions(camera_index=0, min_frames=20, target_frames=30),
            cv2_module=FakeCv2(capture),
        )
        body = json.dumps(payload, ensure_ascii=False)

        self.assertFalse(payload["privacy"]["contains_real_camera_pixels"])
        self.assertFalse(payload["privacy"]["publishes_frame_files"])
        self.assertFalse(payload["privacy"]["publishable"])
        self.assertNotIn("object at", body)
        self.assertNotIn("/home/", body)
        self.assertNotIn("/dev/video", body)


if __name__ == "__main__":
    unittest.main()
