#!/usr/bin/env bash
# Execute a single heavy-task batch on Altare via stdin JSON and exit cleanly.
# Cleans up per-batch temporary directory on EXIT/INT/TERM. Zero persistent daemons.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_detect_python
xdl_init_paths

export XDL_NODE_ROLE="altare"
export HK_PROXY_ENABLED="false"

BATCH_TEMP_DIR="$(mktemp -d "${XDL_TEMP_DIR:-/tmp}/xdl-altare-batch.XXXXXX")"
export XDL_TEMP_DIR="$BATCH_TEMP_DIR"

cleanup() {
  local rc=$?
  if [[ -n "${BATCH_TEMP_DIR:-}" && -d "${BATCH_TEMP_DIR}" ]]; then
    rm -rf "${BATCH_TEMP_DIR}"
  fi
  exit "$rc"
}
trap cleanup EXIT INT TERM

cd "$REPO_DIR"
exec "$PYTHON_BIN" -m xdl.worker --batch-stdin "$@"
