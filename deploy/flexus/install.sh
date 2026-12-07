#!/usr/bin/env bash
# Install X_Download primary node dependencies on HK Flexus (2C 2G).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

xdl_log "Installing HK Flexus primary node dependencies in ${REPO_DIR}..."

missing_tools=()
for tool in ffmpeg rclone flock setsid; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    missing_tools+=("$tool")
  fi
done
if [[ ${#missing_tools[@]} -gt 0 ]]; then
  xdl_log "WARNING: Missing recommended system tools: ${missing_tools[*]}"
  xdl_log "Install via apt (e.g. apt-get install -y ffmpeg rclone util-linux python3-venv)."
fi

# Check Box CLI availability (simular-box or npx)
BOX_CLI="${BOX_CLI_BIN:-simular-box}"
if ! command -v "${BOX_CLI%% *}" >/dev/null 2>&1; then
  xdl_log "WARNING: Box CLI '${BOX_CLI}' not found on PATH. Install @simular-ai/box (npm i -g @simular-ai/box) so Flexus can wake/sleep Box."
fi

PY_BASE=""
for cand in python3.12 python3 python; do
  if command -v "$cand" >/dev/null 2>&1; then
    PY_BASE="$(command -v "$cand")"
    break
  fi
done
if [[ -z "$PY_BASE" ]]; then
  xdl_err "Python 3 not found. Please install Python 3.12+ first."
  exit 1
fi

VENV_DIR="${REPO_DIR}/.venv"
if [[ ! -d "$VENV_DIR" ]]; then
  xdl_log "Creating virtualenv at ${VENV_DIR} using ${PY_BASE}..."
  "$PY_BASE" -m venv "$VENV_DIR"
fi

"${VENV_DIR}/bin/python" -m pip install --upgrade pip
"${VENV_DIR}/bin/python" -m pip install -r "${REPO_DIR}/requirements.txt"

if [[ ! -f "${REPO_DIR}/.env" && -f "${REPO_DIR}/.env.example" ]]; then
  cp "${REPO_DIR}/.env.example" "${REPO_DIR}/.env"
  chmod 600 "${REPO_DIR}/.env"
  xdl_log "Created ${REPO_DIR}/.env from .env.example (chmod 600). Edit it before starting services."
fi

# Pre-flight boolean checks (never print secret values)
if [[ -z "${BOX_TOKEN:-}" ]]; then
  xdl_log "WARNING: BOX_TOKEN is NOT set in .env! Configure BOX_TOKEN independently on Flexus so scheduler can wake/sleep Box."
fi

cat <<EOF

================ HK Flexus Migration Pre-Flight Checklist ================
1. [BOX_TOKEN] Ensure BOX_TOKEN is configured in ${REPO_DIR}/.env (and simular-box works).
2. [Reseed DB] Before first start, rebuild SQLite from existing Google Drive to avoid re-downloading history:
     ${VENV_DIR}/bin/python -m xdl.cli seed-from-drive --extra-root X_Download --dry-run
     ${VENV_DIR}/bin/python -m xdl.cli seed-from-drive --extra-root X_Download
3. [Box Proxy Allowlist] Remove old sg-1 IP and add Box egress IP to:
   - Huawei Cloud Security Group (TCP port ${HK_PROXY_PORT:-10808})
   - ufw (e.g. ufw allow from <BOX_IP> to any port ${HK_PROXY_PORT:-10808} proto tcp)
   - ${REPO_DIR}/.env -> HK_PROXY_ALLOWED_SOURCE_IPS=<BOX_IP>
4. [Web UI & iOS Shortcut] Ports 443 (mtg), 27183 (BT panel), and 48081 (DSH) are occupied.
   Set XDL_ENABLE_WEB_UI=true in .env, open XDL_WEB_PORT (${XDL_WEB_PORT:-8765}) or reverse-proxy via BT Nginx.
5. [Systemd Memory Guardrails] Install systemd services (recommended):
     bash ${SCRIPT_DIR}/install_systemd.sh
========================================================================
EOF
