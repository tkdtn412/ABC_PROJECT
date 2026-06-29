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

<!-- CONTINUOUS-AUTONOMY-POLICY -->

## 무중단 자동 진행 정책

Manager Loop는 static/generated backlog가 비어도 즉시 종료하지 않는다. 안전한 코드/문서/테스트 작업 후보가 남아 있으면 `runtime/auto_dev_backlog.json`에 다음 작업을 생성한다. GPU, 실제 카메라, 비용, 외부 배포처럼 승인 필요한 항목만 남으면 `user_action_required`에 승인 요청을 표시하고 Slack 보고 대상 상태로 전환한다.
