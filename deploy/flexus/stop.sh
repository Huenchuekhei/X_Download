#!/usr/bin/env bash
# Stop HK Flexus services (both systemd units if installed and nohup pidfiles).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

if command -v systemctl >/dev/null 2>&1; then
  for unit in xdl-web.service xdl-proxy.service xdl-scheduler.service; do
    if systemctl is-active --quiet "$unit" 2>/dev/null; then
      xdl_log "Stopping systemd unit ${unit}..."
      systemctl stop "$unit"
    fi
  done
fi

xdl_stop_pidfile "${XDL_RUN_DIR}/flexus-webui-sup.pid" "flexus webui supervisor" 10
xdl_stop_pidfile "${XDL_RUN_DIR}/flexus-webui.pid" "flexus webui" 10
xdl_stop_pidfile "${XDL_RUN_DIR}/flexus-proxy-sup.pid" "flexus proxy supervisor" 10
xdl_stop_pidfile "${XDL_RUN_DIR}/flexus-proxy.pid" "flexus proxy" 10
xdl_stop_pidfile "${XDL_RUN_DIR}/flexus-scheduler-sup.pid" "flexus scheduler supervisor" 15
xdl_stop_pidfile "${XDL_RUN_DIR}/flexus-scheduler.pid" "flexus scheduler" 10
