#!/usr/bin/env bash
set -Eeuo pipefail

PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"
ENV_FILE="$PROJECT_ROOT/.env"
[[ -f "$ENV_FILE" ]] || { echo ".env missing." >&2; exit 1; }

while IFS= read -r line || [[ -n "$line" ]]; do
  [[ "$line" =~ ^[[:space:]]*# ]] && continue
  [[ "$line" == *=* ]] || continue
  name="${line%%=*}"
  value="${line#*=}"
  name="${name//[[:space:]]/}"
  [[ "$name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
  value="${value%$'\r'}"
  if [[ ${#value} -ge 2 && ( "${value:0:1}" == '"' || "${value:0:1}" == "'" ) ]]; then
    value="${value:1:${#value}-2}"
  fi
  export "$name=$value"
done < "$ENV_FILE"

DATA_DIR="${BASE_DATA_DIR:-./data}"
[[ "$DATA_DIR" = /* ]] || DATA_DIR="$PROJECT_ROOT/$DATA_DIR"
RUNTIME_DIR="$DATA_DIR/admin/runtime"

stop_service() {
  local name="$1" module="$2" pid_file="$RUNTIME_DIR/$1.pid" pid command attempt
  [[ -f "$pid_file" ]] || { echo "$name is not running (no PID file)."; return; }
  pid="$(<"$pid_file")"
  if [[ ! "$pid" =~ ^[0-9]+$ ]] || ! kill -0 "$pid" 2>/dev/null; then
    rm -f -- "$pid_file"
    echo "Removed stale PID marker for $name."
    return
  fi
  if [[ ! -r "/proc/$pid/cmdline" || ! -r "/proc/$pid/cwd" ]]; then
    echo "Cannot verify ownership of PID $pid; leaving it untouched." >&2
    return 1
  fi
  command="$(tr '\0' ' ' < "/proc/$pid/cmdline")"
  if [[ "$(readlink -f "/proc/$pid/cwd")" != "$PROJECT_ROOT" || "$command" != *"$module"* ]]; then
    echo "PID file for $name points to another process; leaving it untouched." >&2
    return 1
  fi
  kill -TERM "$pid"
  for attempt in {1..20}; do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  if kill -0 "$pid" 2>/dev/null; then
    command="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)"
    if [[ "$(readlink -f "/proc/$pid/cwd" 2>/dev/null || true)" == "$PROJECT_ROOT" && "$command" == *"$module"* ]]; then
      kill -KILL "$pid"
    else
      echo "Process identity changed; refusing to force-stop PID $pid." >&2
      return 1
    fi
  fi
  rm -f -- "$pid_file"
  echo "Stopped $name."
}

stop_service control app.control_bot.main
stop_service dashboard app.dashboard.main
stop_service broker app.broker.main
echo "External llama-server was left untouched."
