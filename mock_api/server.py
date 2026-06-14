#!/usr/bin/env python3
"""Privacy-safe local mock API for ABC_PROJECT road hazard events.

The server only returns the already-validated synthetic public fixture. It does
not read private capture folders, camera frames, credentials, or environment
secrets.
"""
from __future__ import annotations

import argparse
import copy
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from scripts.validate_api_contract import validate_payload

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = PROJECT_ROOT / "mobile_test" / "api" / "v1" / "road_hazard_events.sample.json"

ALLOWED_HAZARD_TYPES = {"pothole", "fallen_object", "stopped_vehicle"}
ALLOWED_SEVERITIES = {"low", "medium", "high"}
MAX_LIMIT = 100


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


class MockApiHandler(BaseHTTPRequestHandler):
    """HTTP handler exposing only health and road hazard event endpoints."""

    server_version = "ABCProjectMockAPI/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - stdlib signature
        # Keep the default access log quiet to avoid leaking headers or local paths.
        return

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = _json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: HTTPStatus, message: str) -> None:
        self._send_json(status, {"error": status.phrase, "message": message})

    def do_GET(self) -> None:  # noqa: N802 - stdlib method name
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            self._send_json(HTTPStatus.OK, {
                "status": "ok",
                "service": "abc-project-mock-api",
                "contract_version": "road-hazard-events.v1",
            })
            return

        if parsed.path == "/api/v1/road-hazard-events":
            try:
                payload = build_response_payload(parse_qs(parsed.query, keep_blank_values=False))
            except ApiError as exc:
                self._send_error_json(exc.status, exc.message)
                return
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
                return
            self._send_json(HTTPStatus.OK, payload)
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "unknown endpoint")

    def do_POST(self) -> None:  # noqa: N802 - stdlib method name
        self._send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "mock API is read-only")

    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST


def run(host: str = "127.0.0.1", port: int = 8010) -> None:
    """Run the local mock API server."""
    load_fixture()
    server = ThreadingHTTPServer((host, port), MockApiHandler)
    print(f"ABC_PROJECT mock API listening on http://{host}:{port}/api/v1/road-hazard-events")
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ABC_PROJECT privacy-safe mock API server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host; default keeps the API local-only")
    parser.add_argument("--port", type=int, default=8010, help="Bind port")
    args = parser.parse_args()
    run(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
