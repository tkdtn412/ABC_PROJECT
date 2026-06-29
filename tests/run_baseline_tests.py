#!/usr/bin/env python3
"""Dependency-free test runner for the current baseline checks."""
import importlib.util
import inspect
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> int:
    spec = importlib.util.spec_from_file_location('test_baseline', ROOT / 'tests' / 'test_baseline.py')
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    tests = [
        (name, obj)
        for name, obj in inspect.getmembers(module, inspect.isfunction)
        if name.startswith('test_')
    ]
    failures = []
    for name, func in tests:
        try:
            func()
            print(f'PASS {name}')
        except Exception as exc:  # pragma: no cover - runner diagnostics
            failures.append((name, exc))
            print(f'FAIL {name}: {exc}')
            traceback.print_exc()
    print(f'\n{len(tests) - len(failures)} passed, {len(failures)} failed')
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
