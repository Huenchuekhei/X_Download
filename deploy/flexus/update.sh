#!/usr/bin/env bash
# Update HK Flexus repo via git pull, sync Python deps, and restart running services.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

WAS_RUNNING=0
if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet xdl-scheduler.service 2>/dev/null; then
  WAS_RUNNING=1
elif xdl_pid_alive "${XDL_RUN_DIR}/flexus-scheduler-sup.pid" || xdl_pid_alive "${XDL_RUN_DIR}/flexus-proxy-sup.pid"; then
  WAS_RUNNING=1
fi

cd "$REPO_DIR"
xdl_log "Pulling latest repository changes..."
git pull --ff-only

if xdl_detect_python 2>/dev/null; then
  xdl_log "Updating Python dependencies..."
  "$PYTHON_BIN" -m pip install --upgrade -r "${REPO_DIR}/requirements.txt"
fi

if [[ "$WAS_RUNNING" -eq 1 ]]; then
  xdl_log "Restarting HK Flexus services..."
  "${SCRIPT_DIR}/stop.sh"
  "${SCRIPT_DIR}/start.sh"
else
  xdl_log "Services were not running; update complete."
fi
