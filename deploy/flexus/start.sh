#!/usr/bin/env bash
# Start HK Flexus services: uses systemd if xdl-scheduler.service is installed,
# otherwise falls back to nohup setsid supervisor loops.
set -euo pipefail

USE_NOHUP=0
if [[ "${1:-}" == "--nohup" ]]; then
  USE_NOHUP=1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_detect_python
xdl_init_paths

export XDL_NODE_ROLE="${XDL_NODE_ROLE:-flexus}"

DB_FILE="${XDL_QUEUE_DB_PATH:-${XDL_HOME}/queue.sqlite3}"
if [[ ! -f "$DB_FILE" ]]; then
  xdl_log "WARNING: Queue DB ${DB_FILE} does not exist yet! Run Drive reseed before syncing to avoid re-downloading history:"
  xdl_log "  ${PYTHON_BIN} -m xdl.cli seed-from-drive --extra-root X_Download"
fi

if [[ -z "${BOX_TOKEN:-}" ]]; then
  xdl_log "WARNING: BOX_TOKEN is empty; heavy Box bursts and 14-day keepalive will fail until configured."
fi

if xdl_is_true "${HK_PROXY_ENABLED:-true}"; then
  if [[ -z "${HK_PROXY_USER:-}" || -z "${HK_PROXY_PASS:-}" ]]; then
    xdl_err "HK_PROXY_ENABLED=true requires HK_PROXY_USER and HK_PROXY_PASS in .env."
    exit 2
  fi
  if [[ -z "${HK_PROXY_ALLOWED_SOURCE_IPS:-}" ]]; then
    xdl_log "WARNING: HK_PROXY_ALLOWED_SOURCE_IPS is empty! Restrict TCP ${HK_PROXY_PORT:-10808} in Huawei SG/ufw and .env to Box egress IP(s) ONLY."
  fi
fi

# Prefer systemd when unit is installed
if [[ "$USE_NOHUP" -eq 0 ]] && command -v systemctl >/dev/null 2>&1 && [[ -f /etc/systemd/system/xdl-scheduler.service ]]; then
  xdl_log "Starting Flexus services via systemd..."
  systemctl start xdl-scheduler.service
  if [[ -f /etc/systemd/system/xdl-proxy.service ]] && xdl_is_true "${HK_PROXY_ENABLED:-true}"; then
    systemctl start xdl-proxy.service
  fi
  if [[ -f /etc/systemd/system/xdl-web.service ]] && xdl_is_true "${XDL_ENABLE_WEB_UI:-false}"; then
    systemctl start xdl-web.service
  fi
  xdl_log "systemd services started. Run 'bash ${SCRIPT_DIR}/status.sh' to inspect."
  exit 0
fi

# Fallback: nohup setsid supervisor loops
start_sup() {
  local role="$1"
  local pidfile="${XDL_RUN_DIR}/flexus-${role}-sup.pid"
  local logfile="${XDL_LOG_DIR}/flexus-${role}-sup.log"
  if xdl_pid_alive "$pidfile"; then
    xdl_log "Flexus ${role} supervisor already running (PID $(cat "$pidfile"))."
    return 0
  fi
  xdl_log "Starting Flexus ${role} supervisor via nohup setsid..."
  cd "$REPO_DIR"
  nohup setsid "${SCRIPT_DIR}/supervisor.sh" "$role" >> "$logfile" 2>&1 < /dev/null &
  sleep 1
  if xdl_pid_alive "$pidfile"; then
    xdl_log "Flexus ${role} supervisor started (PID $(cat "$pidfile"))."
  else
    xdl_err "Flexus ${role} supervisor failed to start; check ${logfile}"
    return 1
  fi
}

start_sup scheduler

if xdl_is_true "${HK_PROXY_ENABLED:-true}"; then
  start_sup proxy
else
  xdl_log "HK_PROXY_ENABLED is false; skipping proxy."
fi

if xdl_is_true "${XDL_ENABLE_WEB_UI:-false}"; then
  start_sup webui
else
  xdl_log "XDL_ENABLE_WEB_UI is false; skipping Web UI."
fi
