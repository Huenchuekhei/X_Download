#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

xdl_log "Installing sg-1 node dependencies in ${REPO_DIR}..."

# Check required system tools
missing_tools=()
for tool in ffmpeg rclone flock setsid; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    missing_tools+=("$tool")
  fi
done
if [[ ${#missing_tools[@]} -gt 0 ]]; then
  xdl_log "WARNING: Missing optional/recommended system tools: ${missing_tools[*]}"
  xdl_log "Install via apt/dnf (e.g. apt-get install -y ffmpeg rclone util-linux python3-venv)."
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
  xdl_log "Created ${REPO_DIR}/.env from .env.example (chmod 600). Edit it with your real credentials before starting."
fi

xdl_log "sg-1 installation complete."
xdl_log "Runtime dirs: XDL_HOME=${XDL_HOME} XDL_LOG_DIR=${XDL_LOG_DIR} XDL_TEMP_DIR=${XDL_TEMP_DIR}"
