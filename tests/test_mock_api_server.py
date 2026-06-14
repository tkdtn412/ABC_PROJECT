#!/usr/bin/env python3
"""Tests for the privacy-safe mock road hazard API and dashboard server."""
from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from scripts.validate_api_contract import validate_payload

from mock_api.server import MockApiHandler, build_response_payload

FORBIDDEN_PUBLIC_PATTERN = r"/home/|/mnt/|C:\\\\Users|ABC_PROJECT_PRIVATE|\.jpg|\.png|\.mp4|file://|Bearer\s+|ffmpeg\s+-f\s+dshow"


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

    def test_root_serves_mobile_dashboard(self) -> None:
        status, content_type, body = self.fetch("/")

        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        for token in ["ABC_PROJECT 모바일 테스트", "app.js", "도로 위험 이벤트 대시보드", "hazard-filters", "event-detail", "/api/v1/road-hazard-events"]:
            self.assertIn(token, body)
        self.assert_no_public_leak(body)

    def test_index_html_serves_mobile_dashboard(self) -> None:
        status, content_type, body = self.fetch("/index.html")

        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        self.assertIn("ABC_PROJECT 모바일 테스트", body)
        self.assert_no_public_leak(body)

    def test_app_js_served_and_uses_canonical_api(self) -> None:
        status, content_type, body = self.fetch("/app.js")

        self.assertEqual(status, 200)
        self.assertIn("application/javascript", content_type)
        self.assertIn('fetch(API_ENDPOINT', body)
        self.assertIn('/api/v1/road-hazard-events', body)
        self.assertNotIn('fetch("privacy_safe_analysis.json"', body)
        self.assertIn("contains_real_camera_pixels", body)
        self.assert_no_public_leak(body)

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
