#!/usr/bin/env bash
set -euo pipefail
systemctl --user disable --now model-monitoring.service
rm -f "$HOME/.config/systemd/user/model-monitoring.service"
systemctl --user daemon-reload
echo 'Monitoring service removed; project and historical data preserved.'
