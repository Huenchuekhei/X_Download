#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_init_paths

xdl_stop_pidfile "${XDL_RUN_DIR}/hk-proxy-watchdog.pid" "hk-proxy watchdog" 10
xdl_stop_pidfile "${XDL_RUN_DIR}/hk-proxy.pid" "hk-egress-proxy" 10
