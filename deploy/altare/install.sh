#!/usr/bin/env bash
# Install X_Download worker dependencies on Altare us-1 container.
# Altare runs in an Ubuntu 24.04 container (tini as PID 1) as an SSH-triggered batch worker; zero persistent daemons are registered.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

xdl_log "Installing Altare worker dependencies in ${REPO_DIR} (zero persistent daemons)..."

missing_tools=()
for tool in ffmpeg rclone; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    missing_tools+=("$tool")
  fi
done
if [[ ${#missing_tools[@]} -gt 0 ]]; then
  xdl_log "WARNING: Missing recommended system tools: ${missing_tools[*]}"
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
  xdl_log "Created ${REPO_DIR}/.env from .env.example (chmod 600)."
fi

xdl_log "Altare worker installation complete (no persistent daemons registered)."
