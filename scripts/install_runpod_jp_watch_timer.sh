#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_DIR="${HOME}/.config/runpod-auto"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"

mkdir -p "${CONFIG_DIR}" "${SYSTEMD_USER_DIR}"
chmod 700 "${CONFIG_DIR}"

if [[ ! -f "${CONFIG_DIR}/env" ]]; then
  cat > "${CONFIG_DIR}/env" <<'ENV'
# Secrets stay outside git. Fill RUNPOD_API_KEY before starting the timer.
RUNPOD_API_KEY=
RUNPOD_DATACENTER=AP-JP-1
RUNPOD_MAX_USD_PER_HR=2.00
RUNPOD_SPOT=true
RUNPOD_SECURE_CLOUD=true
RUNPOD_MIN_VCPU=2
RUNPOD_MIN_MEMORY_GB=8
RUNPOD_MIN_DISK_GB=20
RUNPOD_GPU_IDS="NVIDIA GeForce RTX 4090,NVIDIA GeForce RTX 3090,NVIDIA L40S,NVIDIA L4,NVIDIA RTX A5000,NVIDIA RTX A4500,NVIDIA RTX A4000,NVIDIA A40"
# Optional Slack incoming webhook URL. Leave empty for journal-only notification.
RUNPOD_NOTIFY_WEBHOOK_URL=
ENV
  chmod 600 "${CONFIG_DIR}/env"
fi

cat > "${SYSTEMD_USER_DIR}/runpod-jp-watch.service" <<SERVICE
[Unit]
Description=RunPod Japan GPU availability notification
Documentation=https://docs.runpod.io/references/graphql-spec

[Service]
Type=oneshot
WorkingDirectory=${PROJECT_DIR}
ExecStart=/usr/bin/python3 ${PROJECT_DIR}/scripts/runpod_jp_availability_watch.py --env-file ${CONFIG_DIR}/env
SERVICE

cat > "${SYSTEMD_USER_DIR}/runpod-jp-watch.timer" <<'TIMER'
[Unit]
Description=Run RunPod Japan GPU availability notification every 10 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=10min
AccuracySec=30s
Persistent=true
Unit=runpod-jp-watch.service

[Install]
WantedBy=timers.target
TIMER

systemctl --user daemon-reload
systemctl --user enable --now runpod-jp-watch.timer
systemctl --user list-timers runpod-jp-watch.timer
