#!/usr/bin/env bash
set -Eeuo pipefail

PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"
ENV_FILE="$PROJECT_ROOT/.env"
[[ -f "$ENV_FILE" ]] || { echo ".env missing; run ./scripts/install-linux.sh first." >&2; exit 1; }
PYTHON="$PROJECT_ROOT/.venv/bin/python"
[[ -x "$PYTHON" ]] || { echo ".venv missing; run ./scripts/install-linux.sh first." >&2; exit 1; }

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
LOG_DIR="$DATA_DIR/admin/logs"
mkdir -p "$RUNTIME_DIR" "$LOG_DIR"

start_service() {
  local name="$1" module="$2" pid_file="$RUNTIME_DIR/$1.pid" pid
  if [[ -f "$pid_file" ]]; then
    pid="$(<"$pid_file")"
    if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
      if [[ -r "/proc/$pid/cmdline" ]] && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -Fq -- "$module"; then
        echo "$name already running (PID $pid)."
        return
      fi
      echo "PID file for $name points to another process; refusing to replace it." >&2
      return 1
    fi
    rm -f -- "$pid_file"
  fi
  nohup "$PYTHON" -m "$module" >>"$LOG_DIR/$name.out.log" 2>>"$LOG_DIR/$name.err.log" </dev/null &
  pid=$!
  printf '%s\n' "$pid" > "$pid_file"
  sleep 1
  if ! kill -0 "$pid" 2>/dev/null; then
    rm -f -- "$pid_file"
    echo "$name failed to start; inspect $LOG_DIR/$name.err.log" >&2
    return 1
  fi
  echo "Started $name (PID $pid)."
}

start_service broker app.broker.main
start_service control app.control_bot.main
start_service dashboard app.dashboard.main
echo "Worker bots are started and managed by the Control Bot."
echo "External llama-server was not started."
