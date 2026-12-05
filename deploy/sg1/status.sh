#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

print_proc_status() {
  local name="$1"
  local pidfile="$2"
  if xdl_pid_alive "$pidfile"; then
    local pid
    pid="$(tr -d '[:space:]' < "$pidfile")"
    local etime
    etime="$(ps -p "$pid" -o etime= 2>/dev/null | xargs || echo "?")"
    printf '%-18s RUNNING (PID %s, uptime %s)\n' "${name}:" "$pid" "$etime"
  else
    printf '%-18s STOPPED\n' "${name}:"
  fi
}

print_proc_status "sg1-supervisor" "${XDL_RUN_DIR}/sg1-supervisor.pid"
print_proc_status "sg1-scheduler" "${XDL_RUN_DIR}/sg1-scheduler.pid"
print_proc_status "sg1-webui" "${XDL_RUN_DIR}/sg1-webui.pid"

if xdl_detect_python 2>/dev/null; then
  DB_PATH="${XDL_HOME}/queue.sqlite3"
  if [[ -f "$DB_PATH" ]]; then
    echo "--- Queue summary (${DB_PATH}) ---"
    "$PYTHON_BIN" -c '
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
try:
    rows = conn.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status ORDER BY status").fetchall()
    for st, cnt in rows:
        print(f"  {st}: {cnt}")
except Exception as exc:
    print(f"  (unavailable: {exc})")
finally:
    conn.close()
' "$DB_PATH" || true
  fi
fi

SCHED_LOG="${XDL_LOG_DIR}/sg1-scheduler.log"
if [[ -f "$SCHED_LOG" ]]; then
  echo "--- Last 15 lines of ${SCHED_LOG} ---"
  tail -n 15 "$SCHED_LOG"
fi
