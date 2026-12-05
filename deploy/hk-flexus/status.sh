#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

PROXY_PORT="${HK_PROXY_PORT:-10808}"
WATCHDOG_PID_FILE="${XDL_RUN_DIR}/hk-proxy-watchdog.pid"
PROXY_PID_FILE="${XDL_RUN_DIR}/hk-proxy.pid"
PROXY_LOG="${XDL_LOG_DIR}/hk-egress-proxy.log"

if xdl_pid_alive "$WATCHDOG_PID_FILE"; then
  printf 'hk-proxy-watchdog: RUNNING (PID %s)\n' "$(tr -d '[:space:]' < "$WATCHDOG_PID_FILE")"
else
  printf 'hk-proxy-watchdog: STOPPED\n'
fi

if xdl_pid_alive "$PROXY_PID_FILE"; then
  printf 'hk-egress-proxy:   RUNNING (PID %s, port %s)\n' "$(tr -d '[:space:]' < "$PROXY_PID_FILE")" "$PROXY_PORT"
else
  printf 'hk-egress-proxy:   STOPPED\n'
fi

if command -v ss >/dev/null 2>&1; then
  echo "--- Listening socket check (:${PROXY_PORT}) ---"
  ss -ltnp 2>/dev/null | grep -E ":${PROXY_PORT}\b" || echo "  (not listening on :${PROXY_PORT})"
fi

if [[ -f "$PROXY_LOG" ]]; then
  echo "--- Last 20 lines of ${PROXY_LOG} ---"
  tail -n 20 "$PROXY_LOG"
fi
