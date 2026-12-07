#!/usr/bin/env bash
# Nohup watchdog fallback supervisor for HK Flexus (scheduler | proxy | webui).
set -euo pipefail

ROLE="${1:-scheduler}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_detect_python
xdl_init_paths

case "$ROLE" in
  scheduler)
    LOCK_FILE="${XDL_RUN_DIR}/flexus-scheduler-sup.lock"
    SUP_PID_FILE="${XDL_RUN_DIR}/flexus-scheduler-sup.pid"
    CHILD_PID_FILE="${XDL_RUN_DIR}/flexus-scheduler.pid"
    LOG_FILE="${XDL_LOG_DIR}/flexus-scheduler.log"
    CMD=("$PYTHON_BIN" -m xdl.scheduler)
    ;;
  proxy)
    LOCK_FILE="${XDL_RUN_DIR}/flexus-proxy-sup.lock"
    SUP_PID_FILE="${XDL_RUN_DIR}/flexus-proxy-sup.pid"
    CHILD_PID_FILE="${XDL_RUN_DIR}/flexus-proxy.pid"
    LOG_FILE="${XDL_LOG_DIR}/flexus-egress-proxy.log"
    CMD=("$PYTHON_BIN" -m xdl.egress_proxy)
    ;;
  webui)
    LOCK_FILE="${XDL_RUN_DIR}/flexus-webui-sup.lock"
    SUP_PID_FILE="${XDL_RUN_DIR}/flexus-webui-sup.pid"
    CHILD_PID_FILE="${XDL_RUN_DIR}/flexus-webui.pid"
    LOG_FILE="${XDL_LOG_DIR}/flexus-webui.log"
    export XDL_CLOUD_MODE="${XDL_CLOUD_MODE:-true}"
    CMD=("$PYTHON_BIN" "${REPO_DIR}/xdl_gui.py" --web --cloud --headless --host "${XDL_WEB_HOST:-0.0.0.0}" --port "${XDL_WEB_PORT:-8765}")
    ;;
  *)
    xdl_err "Unknown supervisor role: ${ROLE} (expected scheduler | proxy | webui)"
    exit 2
    ;;
esac

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  xdl_err "Flexus ${ROLE} supervisor is already running (lock held: ${LOCK_FILE})."
  exit 1
fi

echo "$$" > "$SUP_PID_FILE"
chmod 600 "$SUP_PID_FILE" 2>/dev/null || true

STOP_REQUESTED=0
CHILD_PID=""

cleanup() {
  STOP_REQUESTED=1
  if [[ -n "$CHILD_PID" ]] && kill -0 "$CHILD_PID" 2>/dev/null; then
    xdl_log "Supervisor(${ROLE}) forwarding SIGTERM to PID ${CHILD_PID}..."
    kill -TERM "$CHILD_PID" 2>/dev/null || true
    local waited=0
    while kill -0 "$CHILD_PID" 2>/dev/null && [[ "$waited" -lt 15 ]]; do
      sleep 1
      waited=$((waited + 1))
    done
    if kill -0 "$CHILD_PID" 2>/dev/null; then
      kill -KILL "$CHILD_PID" 2>/dev/null || true
    fi
  fi
  rm -f "$CHILD_PID_FILE" "$SUP_PID_FILE"
}

on_signal() {
  STOP_REQUESTED=1
  if [[ -n "$CHILD_PID" ]] && kill -0 "$CHILD_PID" 2>/dev/null; then
    kill -TERM "$CHILD_PID" 2>/dev/null || true
  fi
}

trap on_signal SIGTERM SIGINT SIGHUP
trap cleanup EXIT

BACKOFF_SEC=5
MAX_BACKOFF_SEC=300
MIN_HEALTHY_UPTIME=60

cd "$REPO_DIR"
xdl_log "Flexus ${ROLE} supervisor started (PID $$, PYTHON_BIN=${PYTHON_BIN})."

while [[ "$STOP_REQUESTED" -eq 0 ]]; do
  start_ts="$(date +%s)"
  "${CMD[@]}" >> "$LOG_FILE" 2>&1 &
  CHILD_PID=$!
  echo "$CHILD_PID" > "$CHILD_PID_FILE"

  set +e
  wait "$CHILD_PID"
  exit_code=$?
  set -e

  rm -f "$CHILD_PID_FILE"
  CHILD_PID=""

  if [[ "$STOP_REQUESTED" -ne 0 ]]; then
    xdl_log "Flexus ${ROLE} supervisor exiting cleanly."
    break
  fi

  uptime_sec=$(( $(date +%s) - start_ts ))
  if [[ "$uptime_sec" -ge "$MIN_HEALTHY_UPTIME" ]]; then
    BACKOFF_SEC=5
  fi

  xdl_log "Flexus ${ROLE} exited (rc=${exit_code}, uptime=${uptime_sec}s); restarting in ${BACKOFF_SEC}s..."

  slept=0
  while [[ "$slept" -lt "$BACKOFF_SEC" && "$STOP_REQUESTED" -eq 0 ]]; do
    sleep 1
    slept=$((slept + 1))
  done

  BACKOFF_SEC=$((BACKOFF_SEC * 2))
  if [[ "$BACKOFF_SEC" -gt "$MAX_BACKOFF_SEC" ]]; then
    BACKOFF_SEC="$MAX_BACKOFF_SEC"
  fi
done
