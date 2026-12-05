#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

cd "$REPO_DIR"
xdl_log "Updating Box worker repository..."
git pull --ff-only

if xdl_detect_python 2>/dev/null; then
  xdl_log "Updating Python dependencies..."
  "$PYTHON_BIN" -m pip install --upgrade -r "${REPO_DIR}/requirements.txt"
fi

xdl_log "Box worker update complete."
