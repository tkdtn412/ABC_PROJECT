#!/usr/bin/env bash
set -euo pipefail

ROOT="/home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4"
UNIT_DIR="${HOME}/.config/systemd/user"
UNIT_FILE="${UNIT_DIR}/abc-road-slack-codex-gateway.service"

mkdir -p "$UNIT_DIR"

cat > "$UNIT_FILE" <<UNIT
[Unit]
Description=ABC ROAD Codex Slack Gateway
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${ROOT}
ExecStart=${ROOT}/scripts/run_slack_codex_gateway.sh
Restart=always
RestartSec=5
KillSignal=SIGTERM
TimeoutStopSec=20

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable --now abc-road-slack-codex-gateway.service
systemctl --user --no-pager status abc-road-slack-codex-gateway.service
