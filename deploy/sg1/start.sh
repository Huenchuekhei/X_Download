#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_detect_python
xdl_init_paths

SUP_PID_FILE="${XDL_RUN_DIR}/sg1-supervisor.pid"
WEB_PID_FILE="${XDL_RUN_DIR}/sg1-webui.pid"
SUP_LOG="${XDL_LOG_DIR}/sg1-supervisor.log"
WEB_LOG="${XDL_LOG_DIR}/sg1-webui.log"

if xdl_pid_alive "$SUP_PID_FILE"; then
  xdl_log "sg-1 supervisor already running (PID $(cat "$SUP_PID_FILE"))."
else
  xdl_log "Starting sg-1 supervisor via nohup setsid..."
  cd "$REPO_DIR"
  nohup setsid "${SCRIPT_DIR}/supervisor.sh" >> "$SUP_LOG" 2>&1 < /dev/null &
  sleep 1
  if xdl_pid_alive "$SUP_PID_FILE"; then
    xdl_log "sg-1 supervisor started (PID $(cat "$SUP_PID_FILE"))."
  else
    xdl_err "sg-1 supervisor failed to start; check ${SUP_LOG}"
    exit 1
  fi
fi

# Only launch xdl_gui.py when XDL_ENABLE_WEB_UI=true
if xdl_is_true "${XDL_ENABLE_WEB_UI:-false}"; then
  if xdl_pid_alive "$WEB_PID_FILE"; then
    xdl_log "sg-1 Web UI already running (PID $(cat "$WEB_PID_FILE"))."
  else
    xdl_log "XDL_ENABLE_WEB_UI=true -> starting xdl_gui.py Web UI on ${XDL_WEB_HOST:-0.0.0.0}:${XDL_WEB_PORT:-8765}..."
    cd "$REPO_DIR"
    export XDL_CLOUD_MODE="${XDL_CLOUD_MODE:-true}"
    nohup setsid "$PYTHON_BIN" "${REPO_DIR}/xdl_gui.py" --web --host "${XDL_WEB_HOST:-0.0.0.0}" --port "${XDL_WEB_PORT:-8765}" >> "$WEB_LOG" 2>&1 < /dev/null &
    echo "$!" > "$WEB_PID_FILE"
    sleep 1
    if xdl_pid_alive "$WEB_PID_FILE"; then
      xdl_log "sg-1 Web UI started (PID $(cat "$WEB_PID_FILE"))."
    else
      xdl_err "sg-1 Web UI failed to start; check ${WEB_LOG}"
      rm -f "$WEB_PID_FILE"
    fi
  fi
else
  xdl_log "XDL_ENABLE_WEB_UI is disabled; skipping xdl_gui.py."
fi
