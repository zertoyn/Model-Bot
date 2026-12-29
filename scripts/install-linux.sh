#!/usr/bin/env bash
set -Eeuo pipefail

PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required (Python 3.11+)." >&2
  exit 1
fi
python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else "Python 3.11+ is required")'

if [[ ! -x .venv/bin/python ]]; then
  python3 -m venv .venv
fi
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .

if [[ ! -f .env ]]; then
  cp .env.example .env
  chmod 600 .env
fi

read_env_value() {
  local wanted="$1" line key value
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" =~ ^[[:space:]]*# ]] && continue
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    [[ "$key" == "$wanted" ]] || continue
    value="${line#*=}"
    value="${value%$'\r'}"
    if [[ ${#value} -ge 2 && ( "${value:0:1}" == '"' || "${value:0:1}" == "'" ) ]]; then
      value="${value:1:${#value}-2}"
    fi
    printf '%s' "$value"
    return
  done < .env
}

CONTROL_TOKEN="$(read_env_value CONTROL_BOT_TOKEN)"
if [[ -z "$CONTROL_TOKEN" ]]; then
  read -r -s -p "Telegram Control Bot token (from @BotFather): " CONTROL_TOKEN
  printf '\n'
fi
OWNER_IDS="$(read_env_value CONTROL_OWNER_IDS)"
if [[ -z "$OWNER_IDS" ]]; then
  read -r -p "Telegram numeric owner user ID(s), comma-separated: " OWNER_IDS
fi
if [[ -z "$CONTROL_TOKEN" || ! "$OWNER_IDS" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
  echo "A Control Bot token and numeric CONTROL_OWNER_IDS are required." >&2
  exit 1
fi

export MODEL_BOT_ROOT="$PROJECT_ROOT"
export MODEL_BOT_CONTROL_TOKEN="$CONTROL_TOKEN"
export MODEL_BOT_OWNER_IDS="$OWNER_IDS"
DASHBOARD_PASSWORD="$(
  .venv/bin/python - <<'PY'
import os
import secrets
from pathlib import Path
from cryptography.fernet import Fernet

env_path = Path(os.environ["MODEL_BOT_ROOT"]) / ".env"
lines = env_path.read_text(encoding="utf-8").splitlines()
values = {}
for line in lines:
    stripped = line.strip()
    if stripped and not stripped.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("\"'")
generated_password = values.get("DASHBOARD_PASSWORD", "")
updates = {
    "CONTROL_BOT_TOKEN": os.environ["MODEL_BOT_CONTROL_TOKEN"],
    "CONTROL_OWNER_IDS": os.environ["MODEL_BOT_OWNER_IDS"],
    "MASTER_KEY": values.get("MASTER_KEY") or Fernet.generate_key().decode("ascii"),
    "BROKER_ADMIN_TOKEN": values.get("BROKER_ADMIN_TOKEN") or secrets.token_urlsafe(36),
    "DASHBOARD_USERNAME": values.get("DASHBOARD_USERNAME") or "admin",
    "DASHBOARD_PASSWORD": generated_password or secrets.token_urlsafe(24),
}
new_lines = []
seen = set()
for line in lines:
    if line.strip() and not line.lstrip().startswith("#") and "=" in line:
        key = line.split("=", 1)[0].strip()
        if key in updates:
            new_lines.append(f"{key}={updates[key]}")
            seen.add(key)
            continue
    new_lines.append(line)
for key, value in updates.items():
    if key not in seen:
        new_lines.append(f"{key}={value}")
env_path.write_text("\n".join(new_lines).rstrip() + "\n", encoding="utf-8")
env_path.chmod(0o600)
print(updates["DASHBOARD_PASSWORD"])
PY
)"
unset CONTROL_TOKEN OWNER_IDS MODEL_BOT_CONTROL_TOKEN MODEL_BOT_OWNER_IDS

echo
echo "Install complete."
echo "Start services: ./scripts/start-model-bot.sh"
echo "Dashboard username: $(read_env_value DASHBOARD_USERNAME)"
echo "Dashboard password (shown once; also stored in .env): $DASHBOARD_PASSWORD"
echo "llama-server is external by default; configure llm_main in the Control Bot."
