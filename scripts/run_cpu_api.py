from __future__ import annotations

import importlib.util
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
APP_PATH = ROOT / "apps" / "cpu-api" / "app" / "main.py"

spec = importlib.util.spec_from_file_location("abc_cpu_api_main", APP_PATH)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

if __name__ == "__main__":
    uvicorn.run(module.app, host="0.0.0.0", port=8000, log_level="info")
