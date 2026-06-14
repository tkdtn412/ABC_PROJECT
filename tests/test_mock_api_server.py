#!/usr/bin/env python3
"""Tests for the privacy-safe mock road hazard API server."""
from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from scripts.validate_api_contract import validate_payload

from mock_api.server import MockApiHandler, build_response_payload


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

    def test_empty_filter_combination_is_rejected_before_contract_validation(self) -> None:
        with self.assertRaises(ValueError):
            build_response_payload({"hazard_type": ["pothole"], "severity": ["high"]})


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

    def test_healthz_is_safe(self) -> None:
        status, content_type, body = self.fetch("/healthz")

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload, {
            "status": "ok",
            "service": "abc-project-mock-api",
            "contract_version": "road-hazard-events.v1",
        })

    def test_endpoint_returns_contract_json(self) -> None:
        status, content_type, body = self.fetch("/api/v1/road-hazard-events?severity=high&limit=3")

        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        validate_payload(payload)
        self.assertEqual(payload["risk_summary"]["incident_count"], len(payload["events"]))
        self.assertLessEqual(len(payload["events"]), 3)
        self.assertNotRegex(body, r"/home/|/mnt/|C:\\\\Users|ABC_PROJECT_PRIVATE|\.jpg|\.png|\.mp4|file://|Bearer\s+|ffmpeg\s+-f\s+dshow")

    def test_unknown_route_returns_404(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.fetch("/api/v1/unknown")

        self.assertEqual(ctx.exception.code, 404)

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
