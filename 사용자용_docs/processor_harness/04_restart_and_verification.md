# Restart and Verification Runbook

## Restart order

```bash
pkill -f 'python scripts/manager_loop.py' || true
pkill -f 'python scripts/worker_runner.py' || true
pkill -f 'python scripts/background_processor.py' || true
pkill -f 'python scripts/run_cpu_api.py' || true
. .venv/bin/activate && python scripts/run_cpu_api.py
. .venv/bin/activate && python scripts/manager_loop.py
. .venv/bin/activate && python scripts/worker_runner.py
. .venv/bin/activate && python scripts/background_processor.py
```

Use Hermes-managed background processes for long-lived processes.

## Verification

```bash
. .venv/bin/activate && pytest -q
curl -fsS http://127.0.0.1:8000/api/ops/summary >/dev/null
curl -fsS http://127.0.0.1:8000/ops >/dev/null
curl -fsS http://127.0.0.1:8000/operator >/dev/null
git status --short
```

## Reporting

Report in Korean. Include KST time, actual test/API results, current Worker state, next action, and whether user action is needed.
