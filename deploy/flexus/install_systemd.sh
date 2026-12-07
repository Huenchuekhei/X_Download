#!/usr/bin/env bash
# Install systemd units with cgroup memory guardrails for HK Flexus (2C 2G).
# Units: xdl-scheduler.service, xdl-proxy.service (when HK_PROXY_ENABLED=true),
#        xdl-web.service (when XDL_ENABLE_WEB_UI=true).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_detect_python
xdl_init_paths

if ! command -v systemctl >/dev/null 2>&1 || [[ ! -d /etc/systemd/system ]]; then
  xdl_err "systemd is not available on this host. Use 'bash deploy/flexus/start.sh --nohup' instead."
  exit 1
fi

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  xdl_err "install_systemd.sh must be run as root (to write /etc/systemd/system/*.service)."
  exit 1
fi

ENV_FILE="${XDL_ENV_FILE:-${REPO_DIR}/.env}"
if [[ ! -f "$ENV_FILE" ]]; then
  xdl_err "Missing ${ENV_FILE}. Copy .env.example to .env and configure it first."
  exit 2
fi

# Stop and disable legacy monolithic xdl.service if present
if systemctl list-unit-files 2>/dev/null | grep -q '^xdl\.service'; then
  xdl_log "Stopping and disabling legacy monolithic xdl.service..."
  systemctl stop xdl.service 2>/dev/null || true
  systemctl disable xdl.service 2>/dev/null || true
fi

# Stop any stray nohup processes before switching to systemd
"${SCRIPT_DIR}/stop.sh" >/dev/null 2>&1 || true

# 1. Primary scheduler service (MemoryHigh=700M, MemoryMax=950M)
cat > /etc/systemd/system/xdl-scheduler.service <<EOF
[Unit]
Description=X_Download Primary Scheduler (HK Flexus 2C2G)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${REPO_DIR}
EnvironmentFile=${ENV_FILE}
Environment=XDL_NODE_ROLE=flexus
Environment=PYTHONUNBUFFERED=1
ExecStart=${PYTHON_BIN} -m xdl.scheduler
Restart=on-failure
RestartSec=5s
TimeoutStopSec=30s
MemoryHigh=700M
MemoryMax=950M
StandardOutput=append:${XDL_LOG_DIR}/flexus-scheduler.log
StandardError=append:${XDL_LOG_DIR}/flexus-scheduler.log

[Install]
WantedBy=multi-user.target
EOF
xdl_log "Wrote /etc/systemd/system/xdl-scheduler.service (MemoryHigh=700M, MemoryMax=950M)."

# 2. Box egress proxy service (MemoryHigh=128M, MemoryMax=256M)
if xdl_is_true "${HK_PROXY_ENABLED:-true}"; then
  if [[ -z "${HK_PROXY_USER:-}" || -z "${HK_PROXY_PASS:-}" ]]; then
    xdl_err "HK_PROXY_ENABLED=true requires non-empty HK_PROXY_USER and HK_PROXY_PASS in ${ENV_FILE}."
    exit 2
  fi
  cat > /etc/systemd/system/xdl-proxy.service <<EOF
[Unit]
Description=X_Download HK Flexus Authenticated Egress Proxy (Box Only)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${REPO_DIR}
EnvironmentFile=${ENV_FILE}
Environment=PYTHONUNBUFFERED=1
ExecStart=${PYTHON_BIN} -m xdl.egress_proxy
Restart=on-failure
RestartSec=3s
TimeoutStopSec=15s
MemoryHigh=128M
MemoryMax=256M
StandardOutput=append:${XDL_LOG_DIR}/flexus-egress-proxy.log
StandardError=append:${XDL_LOG_DIR}/flexus-egress-proxy.log

[Install]
WantedBy=multi-user.target
EOF
  xdl_log "Wrote /etc/systemd/system/xdl-proxy.service (MemoryHigh=128M, MemoryMax=256M)."
  cat >&2 <<EOF
--------------------------------------------------------------------------------
SECURITY REMINDER (xdl-proxy port ${HK_PROXY_PORT:-10808}):
- Restrict Huawei Cloud Security Group & ufw on TCP ${HK_PROXY_PORT:-10808} to
  Box egress IP(s) ONLY (remove old sg-1 IP, NEVER open 0.0.0.0/0).
- Set HK_PROXY_ALLOWED_SOURCE_IPS=<BOX_IP> in ${ENV_FILE}.
--------------------------------------------------------------------------------
EOF
else
  rm -f /etc/systemd/system/xdl-proxy.service
  xdl_log "HK_PROXY_ENABLED is false; skipped xdl-proxy.service."
fi

# 3. Optional Web UI & iOS Shortcut service (MemoryHigh=384M, MemoryMax=512M)
if xdl_is_true "${XDL_ENABLE_WEB_UI:-false}"; then
  WEB_HOST="${XDL_WEB_HOST:-0.0.0.0}"
  WEB_PORT="${XDL_WEB_PORT:-8765}"
  cat > /etc/systemd/system/xdl-web.service <<EOF
[Unit]
Description=X_Download Web Workspace & iOS Shortcut Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${REPO_DIR}
EnvironmentFile=${ENV_FILE}
Environment=XDL_CLOUD_MODE=${XDL_CLOUD_MODE:-true}
Environment=PYTHONUNBUFFERED=1
ExecStart=${PYTHON_BIN} ${REPO_DIR}/xdl_gui.py --web --cloud --headless --host ${WEB_HOST} --port ${WEB_PORT}
Restart=on-failure
RestartSec=5s
TimeoutStopSec=20s
MemoryHigh=384M
MemoryMax=512M
StandardOutput=append:${XDL_LOG_DIR}/flexus-webui.log
StandardError=append:${XDL_LOG_DIR}/flexus-webui.log

[Install]
WantedBy=multi-user.target
EOF
  xdl_log "Wrote /etc/systemd/system/xdl-web.service (port=${WEB_PORT}, MemoryHigh=384M, MemoryMax=512M)."
  xdl_log "REMINDER: Ports 443 (mtg), 27183 (BT), 48081 (DSH) are occupied; ensure port ${WEB_PORT} is opened in Huawei SG + ufw (or reverse-proxied)."
else
  systemctl disable xdl-web.service 2>/dev/null || true
  rm -f /etc/systemd/system/xdl-web.service
  xdl_log "XDL_ENABLE_WEB_UI is false; skipped xdl-web.service (enable in .env if using iOS Shortcut)."
fi

systemctl daemon-reload
systemctl enable xdl-scheduler.service
if [[ -f /etc/systemd/system/xdl-proxy.service ]]; then
  systemctl enable xdl-proxy.service
fi
if [[ -f /etc/systemd/system/xdl-web.service ]]; then
  systemctl enable xdl-web.service
fi

xdl_log "systemd units installed and enabled."
DB_FILE="${XDL_QUEUE_DB_PATH:-${XDL_HOME}/queue.sqlite3}"
if [[ ! -f "$DB_FILE" ]]; then
  xdl_log "IMPORTANT: Queue DB (${DB_FILE}) not found yet. Run Drive reseed BEFORE starting:"
  xdl_log "  ${PYTHON_BIN} -m xdl.cli seed-from-drive --extra-root X_Download"
fi
xdl_log "Start services with: bash ${SCRIPT_DIR}/start.sh"
