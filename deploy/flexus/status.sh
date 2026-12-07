#!/usr/bin/env bash
# Inspect HK Flexus services, cgroup memory, disk headroom, and queue status.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

echo "=== HK Flexus Node Status ==="
if [[ -n "${BOX_TOKEN:-}" ]]; then
  echo "BOX_TOKEN:         configured"
else
  echo "BOX_TOKEN:         NOT CONFIGURED (set in .env)"
fi
echo "HK_PROXY_PORT:     ${HK_PROXY_PORT:-10808} (enabled=${HK_PROXY_ENABLED:-true}, local_direct=${HK_PROXY_LOCAL_DIRECT:-true})"
echo "HK_PROXY_SRC_IPS:  ${HK_PROXY_ALLOWED_SOURCE_IPS:-<empty - rely on Huawei SG + ufw>}"
echo "WEB_UI:            enabled=${XDL_ENABLE_WEB_UI:-false} port=${XDL_WEB_PORT:-8765}"

echo ""
echo "--- Services ---"
if command -v systemctl >/dev/null 2>&1 && [[ -f /etc/systemd/system/xdl-scheduler.service ]]; then
  for unit in xdl-scheduler.service xdl-proxy.service xdl-web.service; do
    if [[ -f "/etc/systemd/system/${unit}" ]]; then
      state="$(systemctl is-active "$unit" 2>/dev/null || true)"
      mem="$(systemctl show "$unit" -p MemoryCurrent --value 2>/dev/null || echo "")"
      if [[ "$mem" =~ ^[0-9]+$ && "$mem" -gt 0 ]]; then
        mem_mb=$((mem / 1024 / 1024))
        printf '%-22s %s (MemoryCurrent=%s MiB)\n' "$unit" "$state" "$mem_mb"
      else
        printf '%-22s %s\n' "$unit" "$state"
      fi
    fi
  done
else
  for pair in \
    "flexus-scheduler:${XDL_RUN_DIR}/flexus-scheduler.pid" \
    "flexus-proxy:${XDL_RUN_DIR}/flexus-proxy.pid" \
    "flexus-webui:${XDL_RUN_DIR}/flexus-webui.pid"; do
    name="${pair%%:*}"
    pidfile="${pair#*:}"
    if xdl_pid_alive "$pidfile"; then
      pid="$(tr -d '[:space:]' < "$pidfile")"
      rss="$(ps -p "$pid" -o rss= 2>/dev/null | xargs || echo "?")"
      printf '%-22s RUNNING (PID %s, RSS %s KiB)\n' "$name" "$pid" "$rss"
    else
      printf '%-22s STOPPED\n' "$name"
    fi
  done
fi

echo ""
echo "--- Disk & Memory ---"
free -m 2>/dev/null || true
df -h "$XDL_HOME" 2>/dev/null || true

if xdl_detect_python 2>/dev/null; then
  echo ""
  echo "--- CLI Status ---"
  cd "$REPO_DIR"
  "$PYTHON_BIN" -m xdl.cli status || true
fi
