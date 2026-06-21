#!/usr/bin/env python3
"""Smoke tests for the local-only private aggregate mobile API script."""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

FORBIDDEN_PUBLIC_PATTERN = re.compile(
    r"/home/|/mnt/|C:\\\\Users|ABC_PROJECT_PRIVATE|\.jpg|\.jpeg|\.png|\.bmp|\.webp|\.mp4|\.avi|\.mov|\.mkv|\.webm|file://|data:image/|Bearer\s+|ffmpeg\s+-f\s+dshow|v4l2|avfoundation",
    re.IGNORECASE,
)


class PrivateAggregateMobileSmokeScriptTest(unittest.TestCase):
    def test_script_runs_local_only_without_leaking_private_references(self) -> None:
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            ["bash", "scripts/smoke_private_aggregate_mobile_api.sh"],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )

        combined_output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, combined_output)
        self.assertIn("PASS smoke private aggregate mobile API", result.stdout)
        self.assertIn("local-only 127.0.0.1:", result.stdout)
        self.assertIn("private_aggregate_only events", result.stdout)
        self.assertIn("redacted capture status", result.stdout)
        self.assertNotRegex(combined_output, FORBIDDEN_PUBLIC_PATTERN)


if __name__ == "__main__":
    unittest.main()
