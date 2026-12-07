#!/usr/bin/env bash
# Shared deployment helpers for X_Download nodes (HK Flexus primary, Box worker).
# Safe to source multiple times. Never echoes secret values.

if [[ -z "${_XDL_COMMON_SH_LOADED:-}" ]]; then
  _XDL_COMMON_SH_LOADED=1

  _XDL_COMMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  REPO_DIR="${REPO_DIR:-$(cd "${_XDL_COMMON_DIR}/.." && pwd)}"
  export REPO_DIR

  xdl_log() {
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
  }

  xdl_err() {
    printf '[%s] ERROR: %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >&2
  }

  xdl_is_true() {
    local val="${1:-}"
    val="$(printf '%s' "$val" | tr '[:upper:]' '[:lower:]')"
    case "$val" in
      1|true|yes|on) return 0 ;;
      *) return 1 ;;
    esac
  }

  # Safe .env loader: parses KEY=VALUE without executing shell code or printing values.
  # Respects already-exported environment variables (does not override them).
  xdl_load_env() {
    local env_file="${1:-${XDL_ENV_FILE:-${REPO_DIR}/.env}}"
    if [[ ! -f "$env_file" ]]; then
      return 0
    fi

    local line key val first_ch last_ch
    while IFS= read -r line || [[ -n "$line" ]]; do
      line="${line%$'\r'}"
      # Trim leading whitespace
      line="${line#"${line%%[![:space:]]*}"}"
      [[ -z "$line" || "${line:0:1}" == "#" ]] && continue

      if [[ "$line" == export[[:space:]]* ]]; then
        line="${line#export}"
        line="${line#"${line%%[![:space:]]*}"}"
      fi

      [[ "$line" != *=* ]] && continue
      key="${line%%=*}"
      val="${line#*=}"

      # Trim whitespace around key
      key="${key%"${key##*[![:space:]]}"}"
      key="${key#"${key%%[![:space:]]*}"}"
      [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && continue

      # Trim leading/trailing whitespace around value
      val="${val#"${val%%[![:space:]]*}"}"
      val="${val%"${val##*[![:space:]]}"}"

      if [[ ${#val} -ge 2 ]]; then
        first_ch="${val:0:1}"
        last_ch="${val: -1}"
        if [[ ( "$first_ch" == '"' && "$last_ch" == '"' ) || ( "$first_ch" == "'" && "$last_ch" == "'" ) ]]; then
          val="${val:1:${#val}-2}"
        else
          # Strip inline comment preceded by whitespace
          if [[ "$val" =~ ^(.*[^[:space:]])[[:space:]]+#.*$ ]]; then
            val="${BASH_REMATCH[1]}"
            val="${val%"${val##*[![:space:]]}"}"
          fi
        fi
      fi

      if [[ -z "${!key+x}" ]]; then
        export "${key}=${val}"
      fi
    done < "$env_file"
  }

  xdl_detect_python() {
    if [[ -n "${PYTHON_BIN:-}" && -x "${PYTHON_BIN}" ]]; then
      export PYTHON_BIN
      return 0
    fi

    local candidates=(
      "${REPO_DIR}/.venv/bin/python"
      "${REPO_DIR}/venv/bin/python"
      "$(command -v python3 2>/dev/null || true)"
      "$(command -v python 2>/dev/null || true)"
    )

    local cand
    for cand in "${candidates[@]}"; do
      if [[ -n "$cand" && -x "$cand" ]]; then
        PYTHON_BIN="$cand"
        export PYTHON_BIN
        return 0
      fi
    done

    xdl_err "No Python interpreter found (checked .venv/bin/python, venv/bin/python, python3, python)"
    return 1
  }

  xdl_init_paths() {
    XDL_HOME="${XDL_HOME:-${REPO_DIR}/data}"
    XDL_TEMP_DIR="${XDL_TEMP_DIR:-${XDL_HOME}/tmp}"
    XDL_LOG_DIR="${XDL_LOG_DIR:-${XDL_HOME}/logs}"
    XDL_RUN_DIR="${XDL_RUN_DIR:-${XDL_HOME}/run}"
    export XDL_HOME XDL_TEMP_DIR XDL_LOG_DIR XDL_RUN_DIR

    mkdir -p "$XDL_HOME" "$XDL_TEMP_DIR" "$XDL_LOG_DIR" "$XDL_RUN_DIR"
    chmod 700 "$XDL_HOME" "$XDL_RUN_DIR" 2>/dev/null || true
  }

  xdl_pid_alive() {
    local pidfile="$1"
    [[ -f "$pidfile" ]] || return 1
    local pid
    pid="$(tr -d '[:space:]' < "$pidfile" 2>/dev/null || true)"
    [[ "$pid" =~ ^[0-9]+$ ]] || return 1
    kill -0 "$pid" 2>/dev/null
  }

  xdl_stop_pidfile() {
    local pidfile="$1"
    local label="${2:-process}"
    local timeout_sec="${3:-15}"

    if [[ ! -f "$pidfile" ]]; then
      return 0
    fi

    local pid
    pid="$(tr -d '[:space:]' < "$pidfile" 2>/dev/null || true)"
    if [[ ! "$pid" =~ ^[0-9]+$ ]]; then
      rm -f "$pidfile"
      return 0
    fi

    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$pidfile"
      return 0
    fi

    xdl_log "Stopping ${label} (PID ${pid})..."
    kill -TERM "$pid" 2>/dev/null || true

    local waited=0
    while kill -0 "$pid" 2>/dev/null && [[ "$waited" -lt "$timeout_sec" ]]; do
      sleep 1
      waited=$((waited + 1))
    done

    if kill -0 "$pid" 2>/dev/null; then
      xdl_log "Force-killing ${label} (PID ${pid})..."
      kill -KILL "$pid" 2>/dev/null || true
      sleep 1
    fi

    rm -f "$pidfile"
    xdl_log "${label} stopped."
  }
fi
