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

status_service() {
  local name="$1" module="$2" pid_file="$RUNTIME_DIR/$1.pid" pid
  if [[ ! -f "$pid_file" ]]; then
    echo "$name: stopped"
    return
  fi
  pid="$(<"$pid_file")"
  if [[ "$pid" =~ ^[0-9]+$ && -r "/proc/$pid/cmdline" ]] \
    && [[ "$(readlink -f "/proc/$pid/cwd")" == "$PROJECT_ROOT" ]] \
    && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -Fq -- "$module"; then
    echo "$name: running (PID $pid)"
  else
    echo "$name: stopped or PID marker does not match this service"
  fi
}
status_service broker app.broker.main
status_service control app.control_bot.main
status_service dashboard app.dashboard.main
echo "Worker bots: see Control Bot → Рабочие боты."
echo "llama-server: external; see its own process/service and llm_main endpoint health."
