# Processor Contract

## Manager Loop

- Reads: `사용자용_docs/processor_harness/autonomous_backlog.json`, `runtime/auto_dev_backlog.json`, `runtime/worker_runner_queue.json`.
- Writes: `runtime/auto_dev_backlog.json`, `runtime/worker_runner_queue.json`, `runtime/manager_loop_status.json`.
- Rule: if no pending backlog exists, seed the next unfinished task from `autonomous_backlog.json`.
- Does not edit project source files directly.

## Worker Runner

- Reads: `runtime/worker_runner_queue.json`.
- Writes project files only through allow-listed task types.
- Supported task types: `safe_patch`, `append_text_once`, `write_file`, `append_autonomous_log`.
- Runs verification before marking a task done when `run_pytest=true`.
- Pushes to `main` only when `auto_commit=true` and verification passed.

## Background Processor

- Reads: process status files, HTTP `/ops`, HTTP `/api/ops/summary`, `harness_config.json`.
- Writes: `runtime/processor_status.json`.
- Purpose: factual status aggregation, not pretending to build.

## Auditor

- Completion claims require tests/API/screen evidence.
- Camera gate requires real 1920x1080/30fps/duplicate0/latency<=100ms repeated verification.
