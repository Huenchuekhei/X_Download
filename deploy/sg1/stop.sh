#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

xdl_stop_pidfile "${XDL_RUN_DIR}/sg1-supervisor.pid" "sg-1 supervisor" 15
xdl_stop_pidfile "${XDL_RUN_DIR}/sg1-scheduler.pid" "sg-1 scheduler" 10
xdl_stop_pidfile "${XDL_RUN_DIR}/sg1-webui.pid" "sg-1 Web UI" 10
