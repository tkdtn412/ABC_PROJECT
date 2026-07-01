#!/usr/bin/env python3
"""ABC CCTV notebook node watchdog.

Checks CPU server node-agent status and queues safe control commands when the edge node is stale.
No raw video is read or stored.
"""
import json
import os
import time
import urllib.request
from pathlib import Path

BASE_URL = os.environ.get("ABC_CPU_BASE_URL", "http://127.0.0.1:8001").rstrip("/")
NODE_ID = os.environ.get("ABC_NODE_ID", "laptop-c920-node")
STATE_PATH = Path(os.environ.get("ABC_NODE_WATCHDOG_STATE", "/tmp/abc_node_watchdog_state.json"))
COOLDOWN_SECONDS = int(os.environ.get("ABC_NODE_WATCHDOG_COOLDOWN", "90"))


def http_json(path, payload=None, timeout=5):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_state():
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {}


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2))


def can_send(state, key):
    now = time.time()
    return now - float(state.get(key, 0)) >= COOLDOWN_SECONDS


def mark(state, key):
    state[key] = time.time()


def enqueue(command, args=None):
    return http_json("/api/node-agent/command", {"node_id": NODE_ID, "command": command, "args": args or {}})


def main():
    state = load_state()
    status = http_json("/api/node-agent/status")
    checks = status.get("checks") or {}
    actions = []

    if not checks.get("agent_heartbeat_fresh"):
        # Safe probe; does not restart anything. Confirms command channel and result POST.
        if can_send(state, "status_check"):
            actions.append(enqueue("status_check"))
            mark(state, "status_check")

    if checks.get("sender_telemetry_fresh") and not checks.get("sender_ok"):
        if can_send(state, "restart_sender"):
            actions.append(enqueue("restart_sender"))
            mark(state, "restart_sender")

    # If camera is healthy but GPU push remains down, ask the agent for fresh evidence.
    if checks.get("sender_ok") and not checks.get("gpu_push_ok"):
        if can_send(state, "gpu_status_check"):
            actions.append(enqueue("status_check"))
            mark(state, "gpu_status_check")

    save_state(state)
    if actions:
        print(json.dumps({"watchdog": "queued_actions", "actions": actions, "checks": checks}, ensure_ascii=False))


if __name__ == "__main__":
    main()
