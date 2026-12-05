#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

WAS_RUNNING=0
if xdl_pid_alive "${XDL_RUN_DIR}/hk-proxy-watchdog.pid"; then
  WAS_RUNNING=1
fi

cd "$REPO_DIR"
xdl_log "Pulling latest repository changes..."
git pull --ff-only

if [[ "$WAS_RUNNING" -eq 1 ]]; then
  xdl_log "Restarting HK egress proxy..."
  "${SCRIPT_DIR}/stop.sh"
  "${SCRIPT_DIR}/start.sh"
else
  xdl_log "HK egress proxy was not running; update complete."
fi
