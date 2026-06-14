#!/usr/bin/env python3
"""Privacy-safe local mock API and mobile dashboard server for ABC_PROJECT.

The server only returns validated synthetic public fixtures and an allowlisted
mobile dashboard bundle. It does not read private capture folders, camera
frames, credentials, or environment secrets.
"""
from __future__ import annotations

import argparse
import copy
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from scripts.validate_api_contract import validate_payload

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MOBILE_DIR = PROJECT_ROOT / "mobile_test"
FIXTURE_PATH = MOBILE_DIR / "api" / "v1" / "road_hazard_events.sample.json"

ALLOWED_HAZARD_TYPES = {"pothole", "fallen_object", "stopped_vehicle"}
ALLOWED_SEVERITIES = {"low", "medium", "high"}
MAX_LIMIT = 100

STATIC_ROUTES = {
    "/": (MOBILE_DIR / "index.html", "text/html; charset=utf-8"),
    "/index.html": (MOBILE_DIR / "index.html", "text/html; charset=utf-8"),
    "/app.js": (MOBILE_DIR / "app.js", "application/javascript; charset=utf-8"),
    "/synthetic_road_preview.svg": (MOBILE_DIR / "synthetic_road_preview.svg", "image/svg+xml; charset=utf-8"),
}
FORBIDDEN_RESPONSE_PATTERNS = (
    b"/home/",
    b"/mnt/",
    b"C:\\Users",
    b"ABC_PROJECT_PRIVATE",
    b"file://",
    b"Bearer ",
    b"ffmpeg -f dshow",
)


class ApiError(ValueError):
    """Client-safe API error with an HTTP status code."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def load_fixture() -> dict[str, Any]:
    """Load the synthetic public fixture and validate it before use."""
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    validate_payload(payload)
    return payload


def _single_query_value(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    if not values:
        return None
    if len(values) != 1:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"query parameter '{key}' must be provided at most once")
    return values[0]


def _parse_limit(query: dict[str, list[str]]) -> int | None:
    raw_limit = _single_query_value(query, "limit")
    if raw_limit is None:
        return None
    try:
        limit = int(raw_limit)
    except ValueError as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'limit' must be an integer") from exc
    if not 1 <= limit <= MAX_LIMIT:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"query parameter 'limit' must be between 1 and {MAX_LIMIT}")
    return limit


def build_response_payload(query: dict[str, list[str]]) -> dict[str, Any]:
    """Build a privacy-safe response, optionally filtered by query params."""
    payload = copy.deepcopy(load_fixture())

    hazard_type = _single_query_value(query, "hazard_type")
    if hazard_type is not None and hazard_type not in ALLOWED_HAZARD_TYPES:
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'hazard_type' is not supported")

    severity = _single_query_value(query, "severity")
    if severity is not None and severity not in ALLOWED_SEVERITIES:
        raise ApiError(HTTPStatus.BAD_REQUEST, "query parameter 'severity' is not supported")

    limit = _parse_limit(query)

    events = payload["events"]
    if hazard_type is not None:
        events = [event for event in events if event["hazard_type"] == hazard_type]
    if severity is not None:
        events = [event for event in events if event["severity"] == severity]
    if limit is not None:
        events = events[:limit]

    if not events:
        raise ApiError(HTTPStatus.NOT_FOUND, "no synthetic public demo events matched the requested filters")

    payload["events"] = events
    payload["risk_summary"] = dict(payload["risk_summary"])
    payload["risk_summary"]["incident_count"] = len(events)
    counts: dict[str, int] = {}
    for event in events:
        counts[event["hazard_type"]] = counts.get(event["hazard_type"], 0) + 1
    payload["risk_summary"]["top_hazard"] = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]

    validate_payload(payload)
    return payload


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8")


def _assert_public_response_safe(body: bytes, route: str) -> None:
    for pattern in FORBIDDEN_RESPONSE_PATTERNS:
        if pattern in body:
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, f"public response safety check failed for {route}")


class MockApiHandler(BaseHTTPRequestHandler):
    """HTTP handler exposing health, road hazard API, and dashboard assets."""

    server_version = "ABCProjectMockAPI/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - stdlib signature
        # Keep the default access log quiet to avoid leaking headers or local paths.
        return

    def _send_bytes(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = _json_bytes(payload)
        _assert_public_response_safe(body, "json")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_error_json(self, status: HTTPStatus, message: str) -> None:
        self._send_json(status, {"error": status.phrase, "message": message})

    def _send_static(self, path: str) -> bool:
        if "\\" in path or unquote(path) != path or ".." in path:
            raise ApiError(HTTPStatus.NOT_FOUND, "unknown endpoint")
        route = STATIC_ROUTES.get(path)
        if route is None:
            return False
        file_path, content_type = route
        resolved = file_path.resolve()
        if not resolved.is_file() or MOBILE_DIR.resolve() not in resolved.parents:
            raise ApiError(HTTPStatus.NOT_FOUND, "unknown endpoint")
        body = resolved.read_bytes()
        _assert_public_response_safe(body, path)
        self._send_bytes(HTTPStatus.OK, body, content_type)
        return True

    def do_GET(self) -> None:  # noqa: N802 - stdlib method name
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/healthz":
                self._send_json(HTTPStatus.OK, {
                    "status": "ok",
                    "service": "abc-project-mobile-mock-api",
                    "contract_version": "road-hazard-events.v1",
                    "dashboard": "same-origin",
                })
                return

            if parsed.path == "/api/v1/road-hazard-events":
                payload = build_response_payload(parse_qs(parsed.query, keep_blank_values=False))
                self._send_json(HTTPStatus.OK, payload)
                return

            if self._send_static(parsed.path):
                return
        except ApiError as exc:
            self._send_error_json(exc.status, exc.message)
            return
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "unknown endpoint")

    def do_POST(self) -> None:  # noqa: N802 - stdlib method name
        self._send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "mock API is read-only")

    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST


def run(host: str = "127.0.0.1", port: int = 8010) -> None:
    """Run the local mock API + dashboard server."""
    load_fixture()
    for route_path, (file_path, _content_type) in STATIC_ROUTES.items():
        if not file_path.is_file():
            raise FileNotFoundError(f"static route {route_path} missing file: {file_path}")
    server = ThreadingHTTPServer((host, port), MockApiHandler)
    print(f"ABC_PROJECT mobile dashboard + mock API listening on http://{host}:{port}/")
    print(f"Canonical API: http://{host}:{port}/api/v1/road-hazard-events")
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ABC_PROJECT privacy-safe mobile dashboard + mock API server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host; default keeps the API local-only")
    parser.add_argument("--port", type=int, default=8010, help="Bind port")
    args = parser.parse_args()
    run(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
