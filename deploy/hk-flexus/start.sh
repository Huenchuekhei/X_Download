#!/usr/bin/env bash
# Start the HK Flexus pure allowlist egress proxy via a nohup setsid watchdog.
# Stops any legacy xdl.service or xdl_gui.py processes first.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_detect_python
xdl_init_paths

export XDL_NODE_ROLE="hk-proxy"

PROXY_BIND_HOST="${HK_PROXY_BIND_HOST:-0.0.0.0}"
PROXY_PORT="${HK_PROXY_PORT:-10808}"
WATCHDOG_PID_FILE="${XDL_RUN_DIR}/hk-proxy-watchdog.pid"
PROXY_PID_FILE="${XDL_RUN_DIR}/hk-proxy.pid"
WATCHDOG_LOCK_FILE="${XDL_RUN_DIR}/hk-proxy-watchdog.lock"
PROXY_LOG="${XDL_LOG_DIR}/hk-egress-proxy.log"

# 1. Stop any legacy xdl.service or xdl_gui.py processes on HK node
if command -v systemctl >/dev/null 2>&1; then
  if systemctl list-unit-files 2>/dev/null | grep -q '^xdl\.service'; then
    xdl_log "Stopping and disabling legacy xdl.service..."
    systemctl stop xdl.service 2>/dev/null || true
    systemctl disable xdl.service 2>/dev/null || true
  fi
fi

if pgrep -f 'xdl_gui\.py' >/dev/null 2>&1; then
  xdl_log "Stopping legacy xdl_gui.py process(es)..."
  pkill -TERM -f 'xdl_gui\.py' 2>/dev/null || true
  sleep 2
  pkill -KILL -f 'xdl_gui\.py' 2>/dev/null || true
fi

# 2. Validate mandatory credentials (never echo credentials)
if [[ -z "${HK_PROXY_USER:-}" || -z "${HK_PROXY_PASS:-}" ]]; then
  xdl_err "HK_PROXY_USER and HK_PROXY_PASS must be configured (non-empty) in .env or environment."
  exit 2
fi

# 3. Prominent security-group warning
cat >&2 <<EOF
================================================================================
SECURITY WARNING (HK Flexus Egress Proxy - Port ${PROXY_PORT})
--------------------------------------------------------------------------------
- Restrict your cloud Security Group / Firewall on TCP port ${PROXY_PORT} to
  sg-1 and Box egress source IPs ONLY!
- NEVER open TCP port ${PROXY_PORT} to 0.0.0.0/0!
- Also configure HK_PROXY_ALLOWED_SOURCE_IPS in .env for defense-in-depth.
================================================================================
EOF

if [[ -z "${HK_PROXY_ALLOWED_SOURCE_IPS:-}" ]]; then
  xdl_log "WARNING: HK_PROXY_ALLOWED_SOURCE_IPS is empty; relying on cloud Security Group + proxy auth."
fi

if xdl_pid_alive "$WATCHDOG_PID_FILE"; then
  xdl_log "HK egress proxy watchdog is already running (PID $(cat "$WATCHDOG_PID_FILE"))."
  exit 0
fi

# 4. Launch nohup setsid watchdog loop
xdl_log "Starting HK egress proxy watchdog on ${PROXY_BIND_HOST}:${PROXY_PORT}..."
cd "$REPO_DIR"

nohup setsid bash -c '
set -euo pipefail
REPO_DIR="$1"
PYTHON_BIN="$2"
LOCK_FILE="$3"
WATCHDOG_PID_FILE="$4"
PROXY_PID_FILE="$5"
PROXY_LOG="$6"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  exit 0
fi

echo "$$" > "$WATCHDOG_PID_FILE"
chmod 600 "$WATCHDOG_PID_FILE" 2>/dev/null || true

STOP_REQUESTED=0
CHILD_PID=""

cleanup() {
  STOP_REQUESTED=1
  if [[ -n "$CHILD_PID" ]] && kill -0 "$CHILD_PID" 2>/dev/null; then
    kill -TERM "$CHILD_PID" 2>/dev/null || true
    waited=0
    while kill -0 "$CHILD_PID" 2>/dev/null && [[ "$waited" -lt 10 ]]; do
      sleep 1
      waited=$((waited + 1))
    done
    if kill -0 "$CHILD_PID" 2>/dev/null; then
      kill -KILL "$CHILD_PID" 2>/dev/null || true
    fi
  fi
  rm -f "$PROXY_PID_FILE" "$WATCHDOG_PID_FILE"
}

on_signal() {
  STOP_REQUESTED=1
  if [[ -n "$CHILD_PID" ]] && kill -0 "$CHILD_PID" 2>/dev/null; then
    kill -TERM "$CHILD_PID" 2>/dev/null || true
  fi
}

trap on_signal SIGTERM SIGINT SIGHUP
trap cleanup EXIT

BACKOFF_SEC=3
MAX_BACKOFF_SEC=120

cd "$REPO_DIR"
while [[ "$STOP_REQUESTED" -eq 0 ]]; do
  start_ts="$(date +%s)"
  "$PYTHON_BIN" -m xdl.egress_proxy >> "$PROXY_LOG" 2>&1 &
  CHILD_PID=$!
  echo "$CHILD_PID" > "$PROXY_PID_FILE"

  set +e
  wait "$CHILD_PID"
  rc=$?
  set -e

  rm -f "$PROXY_PID_FILE"
  CHILD_PID=""

  if [[ "$STOP_REQUESTED" -ne 0 ]]; then
    break
  fi

  uptime_sec=$(( $(date +%s) - start_ts ))
  if [[ "$uptime_sec" -ge 60 ]]; then
    BACKOFF_SEC=3
  fi
  printf "[%s] hk-proxy exited (rc=%s, uptime=%ss); restarting in %ss\n" \
    "$(date "+%Y-%m-%d %H:%M:%S")" "$rc" "$uptime_sec" "$BACKOFF_SEC" >> "$PROXY_LOG"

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
' _ "$REPO_DIR" "$PYTHON_BIN" "$WATCHDOG_LOCK_FILE" "$WATCHDOG_PID_FILE" "$PROXY_PID_FILE" "$PROXY_LOG" >> "$PROXY_LOG" 2>&1 < /dev/null &

sleep 1
if xdl_pid_alive "$WATCHDOG_PID_FILE"; then
  xdl_log "HK egress proxy started (watchdog PID $(cat "$WATCHDOG_PID_FILE"), log=${PROXY_LOG})."
else
  xdl_err "HK egress proxy failed to start; check ${PROXY_LOG}"
  exit 1
fi
