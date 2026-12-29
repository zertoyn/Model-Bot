from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx
import psutil
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field, field_validator

from app.config import Settings
from app.busting.config import BustingConfig, detect_start_script_defaults
from app.db import bump_config_version, connect, migrate
from app.models import EndpointConfig
from app.acl.engine import (
    DEFAULT_ROLE_MAPPING,
    DEFAULT_ROLE_SETTINGS,
    validate_role_mapping,
    validate_role_settings,
)
from app.modules.config import validate_module_config
from app.security import SecretBox
from app.triggers import validate_bot_triggers

logger = logging.getLogger(__name__)
security = HTTPBasic(auto_error=False)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
UNSAFE_TEXT = re.compile(
    r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+|"
    r"(api[_-]?key|token|password|secret|authorization)(\s*[=:]\s*)[^\s,;]+"
)
SENSITIVE_CONFIG_FIELD = re.compile(r"(?i)(api[_-]?key|token|password|secret|authorization)")


class PromptUpdate(BaseModel):
    system_prompt: str = Field(max_length=3500)


class BotLifecycleUpdate(BaseModel):
    status_chat_id: int = 0
    startup_message: str = Field(default="", max_length=1000)
    shutdown_message: str = Field(default="", max_length=1000)
    reply_to_message: bool = True

    @field_validator("startup_message", "shutdown_message")
    @classmethod
    def validate_template(cls, value: str) -> str:
        supported = {
            "bot_name", "username", "bot_username", "id", "bot_id",
            "timestamp", "time", "reason",
        }
        placeholders = re.findall(r"\{([^{}]+)\}", value)
        unknown = sorted(set(placeholders) - supported)
        remainder = re.sub(
            r"\{(?:bot_name|username|bot_username|id|bot_id|timestamp|time|reason)\}",
            "",
            value,
        )
        if unknown or "{" in remainder or "}" in remainder:
            raise ValueError(
                "Templates support {bot_name}, {username}, {id}, {timestamp}, and {reason} "
                "(legacy aliases: {bot_username}, {bot_id}, {time})"
            )
        return value


class BotTriggersUpdate(BaseModel):
    triggers: list[dict[str, str]] = Field(default_factory=list, max_length=20)

    @field_validator("triggers")
    @classmethod
    def validate_triggers(cls, value: list[dict[str, str]]) -> list[dict[str, str]]:
        return validate_bot_triggers(value)


class EnabledUpdate(BaseModel):
    enabled: bool


class BustingScriptUpload(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1, max_length=88000)


class ACLUpdate(BaseModel):
    entry_type: Literal["allowed_users", "blocked_users", "allowed_chats"]
    entry_id: str = Field(min_length=1, max_length=64)


class MCPEnabledUpdate(BaseModel):
    enabled: bool


class MCPServerUpdate(BaseModel):
    server_id: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9._-]+$")
    name: str = Field(min_length=1, max_length=100)
    transport: Literal["stdio", "sse", "streamable_http"]
    endpoint: str = ""
    command: str = ""
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_sec: float = Field(default=15, gt=0, le=600)
    max_output_chars: int = Field(default=12000, ge=1, le=100000)
    enabled: bool = True
    clear_env: bool = False
    clear_headers: bool = False


class MCPSearchUpdate(BaseModel):
    engine: Literal["searxng", "tavily", "brave", "duckduckgo", "bing", "custom_http"] = "duckduckgo"
    base_url: str = ""
    endpoint: str = ""
    api_key: str = ""
    max_results: int = Field(default=5, ge=1, le=20)
    language: str = Field(default="en", min_length=2, max_length=12)
    safe_search: bool = True
    allowed_domains: list[str] = Field(default_factory=list)
    blocked_domains: list[str] = Field(default_factory=list)
    cache_ttl_sec: int = Field(default=300, ge=0, le=86400)
    enabled: bool = False


class ModuleUpdate(BaseModel):
    endpoint: str = ""
    api_key: str = ""
    enabled: bool = False
    config: dict[str, Any] = Field(default_factory=dict)


class LlamaRuntimeUpdate(BaseModel):
    auto_start: bool = False
    server_exe: str = Field(default=r".\llama-server.exe", max_length=1000)
    model_path: str = Field(default=r".\models\model.gguf", max_length=1000)
    mmproj_path: str = Field(default="", max_length=1000)
    mmproj_auto: bool = False
    port: int = Field(default=9912, ge=1, le=65535)
    context_size: int = Field(default=8192, ge=512, le=131072)

    @field_validator("server_exe", "model_path", "mmproj_path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        if any(char in value for char in "\r\n\""):
            raise ValueError("Paths cannot contain quotes or line breaks")
        return value.strip()


class EndpointDiscoveryUpdate(EndpointConfig):
    model_name: str = "model-discovery"


class GroupRoleMappingUpdate(BaseModel):
    mapping: dict[str, str]
    enabled: bool = True
    default_role: Literal["member"] = "member"
    unknown_status_fallback: Literal["member"] = "member"

    @field_validator("mapping")
    @classmethod
    def validate_mapping(cls, value: dict[str, str]) -> dict[str, str]:
        try:
            return validate_role_mapping(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


class MCPPermissionUpdate(BaseModel):
    allowlist: list[str] = Field(default_factory=list)
    denylist: list[str] = Field(default_factory=list)


class TrustedGroupUpdate(BaseModel):
    chat_id: int
    min_role: Literal["member", "admin", "creator"] = "member"
    allow_dm: bool = False
    sync_interval_sec: int = Field(default=3600, ge=60, le=86400)


class BotTokenUpdate(BaseModel):
    token: str = Field(pattern=r"^\d{6,12}:[A-Za-z0-9_-]{20,}$", max_length=128)


def _redact(value: str, secrets_to_hide: list[str] | None = None) -> str:
    for secret in secrets_to_hide or []:
        if secret:
            value = value.replace(secret, "[REDACTED]")

    def replace_match(match: re.Match[str]) -> str:
        if match.group(1):
            return f"{match.group(1)}[REDACTED]"
        return f"{match.group(2)}{match.group(3)}[REDACTED]"

    return UNSAFE_TEXT.sub(replace_match, value)


def _safe_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"}:
            return ""
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    except ValueError:
        return ""


def _process_snapshot() -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for process in psutil.process_iter(["pid", "ppid", "cmdline", "create_time"]):
        try:
            arguments = process.info.get("cmdline") or []
            command = " ".join(str(part) for part in arguments)
            if str(PROJECT_ROOT).lower() not in command.lower() and process.cwd().lower() != str(PROJECT_ROOT).lower():
                continue
            kind = None
            bot_id = None
            for index, argument in enumerate(arguments):
                if argument == "app.control_bot.main":
                    kind = "control"
                elif argument == "app.broker.main":
                    kind = "broker"
                elif argument == "app.dashboard.main":
                    kind = "dashboard"
                elif argument == "app.workers.tg_worker.main":
                    kind = "worker"
                    if index + 1 < len(arguments) and str(arguments[index + 1]).isdigit():
                        bot_id = str(arguments[index + 1])
            if kind:
                found.append({
                    "pid": process.info["pid"],
                    "ppid": process.info["ppid"],
                    "kind": kind,
                    "bot_id": bot_id,
                    "started_at": int(process.info.get("create_time") or 0),
                    "command": command,
                })
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            continue
    return found


def _known_secrets(control_db, secret_box: SecretBox, settings: Settings) -> list[str]:
    secrets_to_hide = [
        settings.master_key,
        settings.broker_admin_token,
        settings.control_bot_token,
    ]
    for table, column in (
        ("bots", "token_enc"),
        ("ai_endpoints", "api_key_enc"),
        ("mcp_servers", "env_enc"),
        ("mcp_servers", "headers_enc"),
        ("mcp_search_config", "api_key_enc"),
        ("module_settings", "api_key_enc"),
    ):
        rows = control_db.execute(f"SELECT {column} FROM {table}").fetchall()
        for row in rows:
            encrypted = row[column]
            if not encrypted:
                continue
            try:
                decrypted = secret_box.decrypt(encrypted)
            except (ValueError, TypeError):
                continue
            if decrypted:
                secrets_to_hide.append(decrypted)
                try:
                    decoded = json.loads(decrypted)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(decoded, dict):
                    secrets_to_hide.extend(
                        str(value) for value in decoded.values() if isinstance(value, str) and value
                    )
    return list(dict.fromkeys(secrets_to_hide))


def _decode_json(value: str | None) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _read_project_env(path: Path) -> tuple[list[str], dict[str, str]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    values: dict[str, str] = {}
    for line in lines:
        match = re.match(r"^\s*([^#=]+?)\s*=(.*)$", line)
        if not match:
            continue
        name, value = match.group(1).strip(), match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[name] = value
    return lines, values


def _update_project_env(path: Path, updates: dict[str, str]) -> None:
    lines, _ = _read_project_env(path)
    for name, value in updates.items():
        if any(char in value for char in "\r\n\""):
            raise ValueError(f"{name} cannot contain quotes or line breaks")
        pattern = re.compile(r"^\s*" + re.escape(name) + r"\s*=")
        replacement = f"{name}={value}"
        for index, line in enumerate(lines):
            if pattern.match(line):
                lines[index] = replacement
                break
        else:
            lines.append(replacement)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temporary.replace(path)


def _safe_config(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if SENSITIVE_CONFIG_FIELD.search(key) else _safe_config(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_safe_config(item) for item in value]
    return value


def _merge_redacted_config(current: Any, submitted: Any) -> Any:
    if isinstance(current, dict) and isinstance(submitted, dict):
        merged = dict(current)
        for key, value in submitted.items():
            if value == "[REDACTED]" and SENSITIVE_CONFIG_FIELD.search(key):
                continue
            merged[key] = _merge_redacted_config(current.get(key), value)
        return merged
    if isinstance(current, list) and isinstance(submitted, list):
        return [
            _merge_redacted_config(current[index] if index < len(current) else None, item)
            for index, item in enumerate(submitted)
        ]
    return submitted


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    dashboard_username = os.getenv("DASHBOARD_USERNAME", "admin").strip()
    dashboard_password = os.getenv("DASHBOARD_PASSWORD", "")
    dashboard_host = os.getenv("DASHBOARD_HOST", "127.0.0.1").strip()
    allow_lan = os.getenv("DASHBOARD_ALLOW_LAN", "false").lower() == "true"
    lan_cidr = os.getenv("DASHBOARD_LAN_CIDR", "").strip()
    if not dashboard_username or len(dashboard_password) < 4:
        raise RuntimeError("Set DASHBOARD_USERNAME and a DASHBOARD_PASSWORD of at least 4 characters.")
    try:
        host_ip = ipaddress.ip_address(dashboard_host.strip("[]")) if dashboard_host.lower() != "localhost" else None
        loopback_host = dashboard_host.lower() == "localhost" or bool(host_ip and host_ip.is_loopback)
        if not loopback_host:
            if not allow_lan or host_ip is None or not host_ip.is_private:
                raise RuntimeError("Non-loopback dashboard binding requires a private IP and DASHBOARD_ALLOW_LAN=true.")
            if not lan_cidr:
                raise RuntimeError("DASHBOARD_LAN_CIDR is required when LAN access is enabled.")
            lan_network = ipaddress.ip_network(lan_cidr, strict=False)
            if host_ip not in lan_network:
                raise RuntimeError("DASHBOARD_HOST must belong to DASHBOARD_LAN_CIDR.")
        else:
            lan_network = None
    except ValueError as exc:
        raise RuntimeError("Invalid DASHBOARD_HOST or DASHBOARD_LAN_CIDR.") from exc
    settings.ensure_directories()
    migrate(
        settings.base_data_dir / "admin" / "control.db",
        settings.base_data_dir / "audit" / "jobs.db",
    )
    secret_box = SecretBox(settings.master_key)
    app = FastAPI(title="Model Bot Dashboard", docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.secret_box = secret_box
    failed_auth: dict[str, list[float]] = {}

    @app.middleware("http")
    async def restrict_lan_clients(request: Request, call_next):
        if lan_network is not None:
            peer = request.client.host if request.client else ""
            try:
                peer_ip = ipaddress.ip_address(peer.split("%", 1)[0])
            except ValueError:
                return HTMLResponse("Forbidden", status_code=403)
            if not peer_ip.is_loopback and peer_ip not in lan_network:
                return HTMLResponse("Forbidden", status_code=403)
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def require_auth(
        request: Request,
        credentials: HTTPBasicCredentials | None = Depends(security),
    ) -> str:
        remote = request.client.host if request.client else "unknown"
        now = time.monotonic()
        attempts = [attempt for attempt in failed_auth.get(remote, []) if now - attempt < 60]
        if len(attempts) >= 5:
            raise HTTPException(status_code=429, detail="Too many failed sign-in attempts.")
        if (
            credentials is None
            or not hmac.compare_digest(credentials.username, dashboard_username)
            or not hmac.compare_digest(credentials.password, dashboard_password)
        ):
            attempts.append(now)
            failed_auth[remote] = attempts
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
                headers={"WWW-Authenticate": "Basic"},
            )
        failed_auth.pop(remote, None)
        return credentials.username

    async def require_csrf(
        request: Request,
        username: str = Depends(require_auth),
    ) -> str:
        if request.headers.get("X-Model-Bot-Request") != "dashboard":
            raise HTTPException(status_code=403, detail="Invalid dashboard request")
        return username

    def open_control_db():
        return connect(settings.base_data_dir / "admin" / "control.db")

    def open_jobs_db():
        return connect(settings.base_data_dir / "audit" / "jobs.db")

    def stop_worker_process(bot_id: str) -> bool:
        worker_processes = [
            process for process in _process_snapshot()
            if process["kind"] == "worker" and process["bot_id"] == bot_id
        ]
        if not worker_processes:
            return False
        matching_pids = {process["pid"] for process in worker_processes}
        roots = [
            process for process in worker_processes
            if process["ppid"] not in matching_pids
        ] or worker_processes[:1]
        to_stop: dict[int, psutil.Process] = {}
        for item in roots:
            try:
                root = psutil.Process(item["pid"])
                to_stop[root.pid] = root
                for child in root.children(recursive=True):
                    to_stop[child.pid] = child
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied as exc:
                raise HTTPException(status_code=403, detail="Permission denied stopping worker process.") from exc
        processes = list(to_stop.values())
        marker = settings.base_data_dir / "bots" / bot_id / "shutdown.request"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("dashboard requested graceful shutdown", encoding="utf-8")
        try:
            _, alive = psutil.wait_procs(processes, timeout=8)
            for process in alive:
                try:
                    process.terminate()
                except psutil.NoSuchProcess:
                    continue
                except psutil.AccessDenied as exc:
                    raise HTTPException(
                        status_code=403,
                        detail="Permission denied stopping worker process.",
                    ) from exc
            _, alive = psutil.wait_procs(alive, timeout=3)
            for process in alive:
                try:
                    process.kill()
                except psutil.NoSuchProcess:
                    continue
                except psutil.AccessDenied as exc:
                    raise HTTPException(
                        status_code=403,
                        detail="Permission denied stopping worker process.",
                    ) from exc
            _, alive = psutil.wait_procs(alive, timeout=2)
        finally:
            marker.unlink(missing_ok=True)
        if alive:
            raise HTTPException(status_code=500, detail="Worker process did not stop.")
        return True

    async def broker_request(
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout: float = 20,
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {settings.broker_admin_token}"}
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.request(
                    method,
                    f"{settings.broker_url.rstrip('/')}{path}",
                    headers=headers,
                    json=payload,
                )
                response.raise_for_status()
                return response
        except httpx.HTTPStatusError as exc:
            try:
                body = exc.response.json()
            except ValueError:
                body = {}
            detail = body.get("detail") if isinstance(body, dict) else None
            if not isinstance(detail, str) or not detail.strip():
                detail = f"Broker returned HTTP {exc.response.status_code}."
            raise HTTPException(
                status_code=exc.response.status_code,
                detail=detail[:500],
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=f"Broker request failed: {type(exc).__name__}") from exc

    async def probe(url: str) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=2.5) as client:
                response = await client.get(url)
            return {"online": response.is_success, "status_code": response.status_code}
        except httpx.HTTPError:
            return {"online": False, "status_code": None}

    async def run_restart_script(*arguments: str) -> dict[str, Any]:
        if os.name != "nt":
            raise HTTPException(
                status_code=501,
                detail="Web-triggered restarts currently require Windows PowerShell.",
            )
        powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
        if not powershell:
            raise HTTPException(status_code=503, detail="PowerShell is not available.")
        script = PROJECT_ROOT / "scripts" / arguments[0]
        command = [
            powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
            *arguments[1:],
        ]
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(PROJECT_ROOT),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=creation_flags,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
        except asyncio.TimeoutError as exc:
            process.kill()
            await process.wait()
            raise HTTPException(status_code=504, detail="Restart command timed out.") from exc
        except OSError as exc:
            raise HTTPException(status_code=503, detail="Could not start the restart command.") from exc
        if process.returncode:
            message = (stderr or stdout).decode(errors="replace")[-1500:]
            raise HTTPException(
                status_code=500,
                detail=_redact(message, [settings.master_key, settings.broker_admin_token]),
            )
        return {"success": True, "message": stdout.decode(errors="replace")[-1500:].strip()}

    @app.get("/", response_class=HTMLResponse)
    async def dashboard_home(_: str = Depends(require_auth)) -> HTMLResponse:
        page = Path(__file__).parent / "static" / "index.html"
        return HTMLResponse(page.read_text(encoding="utf-8"))

    @app.get("/api/overview")
    async def overview(_: str = Depends(require_auth)) -> dict[str, Any]:
        process_list = _process_snapshot()
        control_db = open_control_db()
        jobs_db = open_jobs_db()
        try:
            bots = control_db.execute(
                "SELECT bot_id,username,enabled FROM bots ORDER BY username,bot_id"
            ).fetchall()
            job_counts = {
                row["status"]: row["count"]
                for row in jobs_db.execute(
                    "SELECT status,COUNT(*) AS count FROM jobs GROUP BY status"
                ).fetchall()
            }
            total_jobs = sum(job_counts.values())
            failed_24h = jobs_db.execute(
                """SELECT COUNT(*) FROM jobs
                WHERE status='failed' AND created_at >= datetime('now','-1 day')"""
            ).fetchone()[0]
            memory_stats = jobs_db.execute(
                """SELECT
                (SELECT COUNT(*) FROM memory_entries) AS entries,
                (SELECT COUNT(*) FROM memory_summaries) AS summaries,
                (SELECT MAX(created_at) FROM memory_entries) AS latest_entry_at"""
            ).fetchone()
            config_version = control_db.execute(
                "SELECT value FROM system_meta WHERE key='config_version'"
            ).fetchone()
            try:
                broker = await probe(f"{settings.broker_url.rstrip('/')}/health")
                if broker["online"]:
                    async with httpx.AsyncClient(timeout=3) as client:
                        response = await client.get(f"{settings.broker_url.rstrip('/')}/health")
                    broker["details"] = response.json()
            except (httpx.HTTPError, ValueError):
                broker = {"online": False, "status_code": None}
            model_endpoint = control_db.execute(
                """SELECT host,port,enabled FROM ai_endpoints
                WHERE slot='llm_main'"""
            ).fetchone()
            if model_endpoint and model_endpoint["enabled"]:
                model_host = str(model_endpoint["host"]).rstrip("/")
                llama = await probe(
                    f"{model_host}:{int(model_endpoint['port'])}/health"
                )
            else:
                llama = {"online": False, "status_code": None}
            return {
                "services": {
                    "dashboard": {"online": True},
                    "broker": broker,
                    "llama": llama,
                    "control": {"online": any(p["kind"] == "control" for p in process_list)},
                },
                "config_version": int(config_version["value"]) if config_version else 0,
                "workers": [
                    {
                        "bot_id": row["bot_id"],
                        "username": row["username"] or "",
                        "enabled": bool(row["enabled"]),
                        "online": any(
                            p["kind"] == "worker" and p["bot_id"] == row["bot_id"]
                            for p in process_list
                        ),
                    }
                    for row in bots
                ],
                "jobs": {
                    "total": total_jobs,
                    "by_status": job_counts,
                    "failed_24h": failed_24h,
                },
                "memory": {
                    "entries": memory_stats["entries"],
                    "summaries": memory_stats["summaries"],
                    "latest_entry_at": memory_stats["latest_entry_at"],
                },
                "queue_size": (
                    broker.get("details", {}).get("queue_size")
                    if isinstance(broker.get("details"), dict) else None
                ),
                "updated_at": int(time.time()),
            }
        finally:
            control_db.close()
            jobs_db.close()

    @app.get("/api/config")
    async def config_summary(_: str = Depends(require_auth)) -> dict[str, Any]:
        control_db = open_control_db()
        try:
            endpoints = []
            for row in control_db.execute("SELECT * FROM ai_endpoints ORDER BY slot").fetchall():
                key = secret_box.decrypt(row["api_key_enc"]) if row["api_key_enc"] else ""
                endpoints.append({
                    "slot": row["slot"],
                    "enabled": bool(row["enabled"]),
                    "base_url": _safe_url(
                        f"{row['host'].rstrip('/')}:{row['port']}"
                        f"/{row['base_path'].strip('/')}" if row["base_path"].strip("/")
                        else f"{row['host'].rstrip('/')}:{row['port']}"
                    ),
                    "model_name": row["model_name"],
                    "has_api_key": bool(key),
                    "api_key_masked": "••••••••" if key else "",
                    "timeout_sec": row["timeout_sec"],
                    "max_retries": row["max_retries"],
                    "allow_fallback": bool(row["allow_fallback"]),
                })
            bots = []
            for row in control_db.execute(
                """SELECT bot_id,username,enabled,system_prompt,status_chat_id,
                startup_message,shutdown_message,reply_to_message,triggers_json,updated_at
                FROM bots ORDER BY username,bot_id"""
            ).fetchall():
                try:
                    triggers = validate_bot_triggers(json.loads(row["triggers_json"] or "[]"))
                except (json.JSONDecodeError, TypeError, ValueError):
                    logger.error("Invalid bot triggers in dashboard config bot_id=%s", row["bot_id"])
                    triggers = []
                bots.append({
                    "bot_id": row["bot_id"],
                    "username": row["username"] or "",
                    "enabled": bool(row["enabled"]),
                    "system_prompt": row["system_prompt"] or "",
                    "status_chat_id": row["status_chat_id"],
                    "startup_message": row["startup_message"] or "",
                    "shutdown_message": row["shutdown_message"] or "",
                    "reply_to_message": bool(row["reply_to_message"]),
                    "triggers": triggers,
                    "updated_at": row["updated_at"],
                })
            mcp_servers = []
            for row in control_db.execute(
                """SELECT server_id,name,transport,endpoint,command,enabled,tools_json,
                timeout_sec,max_output_chars FROM mcp_servers"""
            ).fetchall():
                permissions = control_db.execute(
                    "SELECT bot_id,allowlist,denylist FROM bot_mcp_permissions WHERE server_id=?",
                    (row["server_id"],),
                ).fetchall()
                mcp_servers.append({
                    "server_id": row["server_id"],
                    "name": row["name"],
                    "transport": row["transport"],
                    "endpoint": _safe_url(row["endpoint"] or ""),
                    "command_configured": bool(row["command"]),
                    "enabled": bool(row["enabled"]),
                    "tools": _decode_json(row["tools_json"]) or [],
                    "timeout_sec": row["timeout_sec"],
                    "max_output_chars": row["max_output_chars"],
                    "permissions": [
                        {
                            "bot_id": item["bot_id"],
                            "allowlist": _decode_json(item["allowlist"]) or [],
                            "denylist": _decode_json(item["denylist"]) or [],
                        }
                        for item in permissions
                    ],
                })
            acl = {}
            for table, identity in (
                ("allowed_users", "user_id"),
                ("blocked_users", "user_id"),
                ("allowed_chats", "chat_id"),
                ("trusted_groups", "chat_id"),
            ):
                acl[table] = [
                    dict(row) for row in control_db.execute(f"SELECT * FROM {table} ORDER BY {identity}").fetchall()
                ]
            admins = []
            for row in control_db.execute("SELECT * FROM admin_users ORDER BY user_id").fetchall():
                admins.append({
                    key: value for key, value in dict(row).items()
                    if not key.endswith("_enc") and key not in {"password", "token"}
                })
            module_rows = control_db.execute(
                """SELECT module_id,endpoint,api_key_enc,enabled,config_json
                FROM module_settings ORDER BY module_id"""
            ).fetchall()
            module_by_id = {row["module_id"]: row for row in module_rows}
            modules = []
            for module_id in ("memory", "media_docs", "stt", "image_gen", "tts"):
                row = module_by_id.get(module_id)
                modules.append({
                    "module": module_id,
                    "endpoint": _safe_url(row["endpoint"] or "") if row else "",
                    "has_api_key": bool(row["api_key_enc"]) if row else False,
                    "enabled": bool(row["enabled"]) if row else False,
                    "config": _safe_config(_decode_json(row["config_json"])) if row else {},
                })
            search = control_db.execute(
                """SELECT engine,base_url,endpoint,max_results,language,safe_search,enabled,
                api_key_enc,allowed_domains,blocked_domains,cache_ttl_sec
                FROM mcp_search_config WHERE id=1"""
            ).fetchone()
            search_config = None if search is None else {
                "engine": search["engine"],
                "base_url": _safe_url(search["base_url"] or ""),
                "endpoint": _safe_url(search["endpoint"] or ""),
                "max_results": search["max_results"],
                "language": search["language"],
                "safe_search": bool(search["safe_search"]),
                "enabled": bool(search["enabled"]),
                "has_api_key": bool(search["api_key_enc"]),
                "allowed_domains": _decode_json(search["allowed_domains"]) or [],
                "blocked_domains": _decode_json(search["blocked_domains"]) or [],
                "cache_ttl_sec": search["cache_ttl_sec"],
            }
            group_members = [
                dict(row) for row in control_db.execute(
                    """SELECT group_chat_id,user_id,username,full_name,role,status,updated_at
                    FROM group_members_cache ORDER BY group_chat_id,full_name LIMIT 500"""
                ).fetchall()
            ]
            mapping_row = control_db.execute(
                "SELECT value FROM system_meta WHERE key='group_role_mapping'"
            ).fetchone()
            try:
                group_role_mapping = validate_role_mapping(
                    _decode_json(mapping_row["value"]) if mapping_row else DEFAULT_ROLE_MAPPING
                )
            except (TypeError, ValueError):
                group_role_mapping = DEFAULT_ROLE_MAPPING
            settings_row = control_db.execute(
                "SELECT value FROM system_meta WHERE key='group_role_settings'"
            ).fetchone()
            try:
                group_role_settings = validate_role_settings(
                    _decode_json(settings_row["value"]) if settings_row else DEFAULT_ROLE_SETTINGS
                )
            except (TypeError, ValueError):
                group_role_settings = DEFAULT_ROLE_SETTINGS
            acl_audit = [
                dict(row) for row in control_db.execute(
                    """SELECT user_id,chat_id,decision,reason,created_at
                    FROM acl_audit_log ORDER BY id DESC LIMIT 100"""
                ).fetchall()
            ]
            return {
                "endpoints": endpoints,
                "bots": bots,
                "mcp_servers": mcp_servers,
                "acl": acl,
                "admins": admins,
                "modules": modules,
                "mcp_search": search_config,
                "group_members": group_members,
                "group_role_mapping": group_role_mapping,
                "group_role_settings": group_role_settings,
                "acl_audit": acl_audit,
                "config_version": int(control_db.execute(
                    "SELECT value FROM system_meta WHERE key='config_version'"
                ).fetchone()["value"]),
                "secrets_redacted": True,
            }
        finally:
            control_db.close()

    @app.get("/api/busting")
    async def busting_status(_: str = Depends(require_auth)) -> dict[str, Any]:
        response = await broker_request("GET", "/admin/busting")
        return response.json()

    @app.post("/api/busting/scripts")
    async def upload_busting_script(
        update: BustingScriptUpload,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        filename = Path(update.filename.replace("\\", "/")).name
        suffix = Path(filename).suffix.lower()
        if suffix not in {".bat", ".cmd"}:
            raise HTTPException(status_code=400, detail="Choose a Windows .bat or .cmd start file.")
        try:
            content = base64.b64decode(update.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(status_code=400, detail="The selected script could not be read.") from exc
        if not content or len(content) > 64 * 1024:
            raise HTTPException(status_code=413, detail="Start files must be between 1 byte and 64 KiB.")
        if b"\0" in content:
            raise HTTPException(status_code=400, detail="The selected file is not a text batch script.")

        script_directory = settings.base_data_dir / "admin" / "busting-scripts"
        script_directory.mkdir(parents=True, exist_ok=True)
        script_path = script_directory / f"{uuid.uuid4().hex}{suffix}"
        script_path.write_bytes(content)
        if os.name != "nt":
            script_path.chmod(0o600)
        detected = detect_start_script_defaults(filename, content)
        return {
            "name": filename,
            "start_script": str(script_path.resolve()),
            "detected": detected,
        }

    @app.put("/api/busting")
    async def save_busting(
        update: BustingConfig,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        response = await broker_request(
            "PUT", "/admin/busting", payload=update.model_dump(), timeout=30
        )
        return response.json()

    @app.get("/api/jobs")
    async def recent_jobs(
        _: str = Depends(require_auth),
        limit: int = Query(default=100, ge=1, le=200),
        status_filter: str | None = Query(default=None, alias="status"),
    ) -> dict[str, Any]:
        jobs_db = open_jobs_db()
        control_db = open_control_db()
        try:
            secrets_to_hide = _known_secrets(control_db, secret_box, settings)
            if status_filter:
                rows = jobs_db.execute(
                    """SELECT job_id,trace_id,hop_count,bot_id,chat_id,user_id,stage,status,priority,
                    payload_json,result_json,error_text,created_at,updated_at,finished_at
                    FROM jobs WHERE status=? ORDER BY created_at DESC LIMIT ?""",
                    (status_filter, limit),
                ).fetchall()
            else:
                rows = jobs_db.execute(
                    """SELECT job_id,trace_id,hop_count,bot_id,chat_id,user_id,stage,status,priority,
                    payload_json,result_json,error_text,created_at,updated_at,finished_at
                    FROM jobs ORDER BY created_at DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                for field in ("payload_json", "result_json"):
                    value = _decode_json(item.pop(field))
                    if value is not None:
                        item[field.removesuffix("_json")] = _redact(
                            json.dumps(value, ensure_ascii=False), secrets_to_hide
                        )[:8000]
                item["error_text"] = _redact(item["error_text"] or "", secrets_to_hide)
                items.append(item)
            return {"items": items}
        finally:
            jobs_db.close()
            control_db.close()

    @app.get("/api/logs")
    async def logs(
        _: str = Depends(require_auth),
        component: Literal["control", "broker", "worker"] = "control",
        bot_id: str | None = None,
        lines: int = Query(default=150, ge=10, le=500),
    ) -> dict[str, Any]:
        if component == "worker":
            if not bot_id or not bot_id.isdigit():
                raise HTTPException(status_code=400, detail="A numeric worker bot_id is required.")
            path = settings.base_data_dir / "bots" / bot_id / "bot.log"
        else:
            path = settings.base_data_dir / "admin" / "logs" / f"{component}.out.log"
        if not path.is_file():
            return {"path": path.name, "lines": [], "available": False}
        control_db = open_control_db()
        try:
            secrets_to_hide = _known_secrets(control_db, secret_box, settings)
            with path.open("r", encoding="utf-8", errors="replace") as stream:
                tail = stream.readlines()[-lines:]
            return {
                "path": path.name,
                "lines": [_redact(line.rstrip(), secrets_to_hide) for line in tail],
                "available": True,
            }
        finally:
            control_db.close()

    @app.get("/api/llama-runtime")
    async def llama_runtime(_: str = Depends(require_auth)) -> dict[str, Any]:
        _, values = _read_project_env(PROJECT_ROOT / ".env")
        return {
            "auto_start": values.get("AUTO_START_LLAMA", "false").lower() == "true",
            "server_exe": values.get("LLAMA_SERVER_EXE", r".\llama-server.exe"),
            "model_path": values.get("LLAMA_MODEL_PATH", r".\models\model.gguf"),
            "mmproj_path": values.get("LLAMA_MMPROJ_PATH", ""),
            "mmproj_auto": values.get("LLAMA_MMPROJ_AUTO", "false").lower() == "true",
            "port": int(values.get("LLAMA_PORT", "9912")),
            "context_size": int(values.get("LLAMA_CTX_SIZE", "8192")),
        }

    @app.put("/api/llama-runtime")
    async def save_llama_runtime(
        update: LlamaRuntimeUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        env_path = PROJECT_ROOT / ".env"
        try:
            _, current_values = _read_project_env(env_path)
            previously_managed = current_values.get("AUTO_START_LLAMA", "false").lower() == "true"
            _update_project_env(
                env_path,
                {
                    "AUTO_START_LLAMA": str(update.auto_start).lower(),
                    "LLAMA_SERVER_EXE": update.server_exe,
                    "LLAMA_MODEL_PATH": update.model_path,
                    "LLAMA_MMPROJ_PATH": update.mmproj_path,
                    "LLAMA_MMPROJ_AUTO": str(update.mmproj_auto).lower(),
                    "LLAMA_PORT": str(update.port),
                    "LLAMA_CTX_SIZE": str(update.context_size),
                },
            )
        except OSError as exc:
            raise HTTPException(status_code=500, detail="Could not save llama.cpp configuration.") from exc
        control_db = open_control_db()
        try:
            version = bump_config_version(control_db)
            control_db.commit()
        finally:
            control_db.close()
        restart_required = previously_managed or update.auto_start
        logger.info("Saved llama.cpp runtime configuration version=%s", version)
        return {
            "success": True,
            "config_version": version,
            "restart_required": restart_required,
            "restart_command": (
                (
                    r".\scripts\start-model-bot.ps1 -Stop; "
                    r".\scripts\start-model-bot.ps1"
                )
                if previously_managed and not update.auto_start
                else (r".\scripts\start-model-bot.ps1" if restart_required else None)
            ),
        }

    @app.put("/api/endpoints/{slot}")
    async def save_endpoint(
        slot: str,
        endpoint: EndpointConfig,
        _: str = Depends(require_csrf),
        test_connection: bool = Query(default=False),
    ) -> dict[str, Any]:
        if slot not in {"llm_main", "llm_fallback", "memory_llm"}:
            raise HTTPException(status_code=404, detail="Unknown endpoint slot.")
        control_db = open_control_db()
        try:
            current = control_db.execute(
                "SELECT api_key_enc FROM ai_endpoints WHERE slot=?", (slot,)
            ).fetchone()
            if not endpoint.api_key and current and current["api_key_enc"]:
                endpoint = endpoint.model_copy(
                    update={"api_key": secret_box.decrypt(current["api_key_enc"])}
                )
        finally:
            control_db.close()
        try:
            response = await broker_request(
                "PUT",
                f"/admin/endpoints/{slot}?test_connection={str(test_connection).lower()}",
                payload=endpoint.model_dump(mode="json"),
                timeout=max(30, endpoint.timeout_sec + 5),
            )
            return response.json()
        except HTTPException:
            raise

    @app.post("/api/endpoints/{slot}/models")
    async def discover_endpoint_models(
        slot: str,
        update: EndpointDiscoveryUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        if slot not in {"llm_main", "llm_fallback", "memory_llm"}:
            raise HTTPException(status_code=404, detail="Unknown endpoint slot.")
        control_db = open_control_db()
        try:
            current = control_db.execute(
                "SELECT api_key_enc FROM ai_endpoints WHERE slot=?", (slot,)
            ).fetchone()
            if not update.api_key and current and current["api_key_enc"]:
                update = update.model_copy(
                    update={"api_key": secret_box.decrypt(current["api_key_enc"])}
                )
        finally:
            control_db.close()
        response = await broker_request(
            "POST",
            "/admin/endpoints/discover",
            payload=update.model_dump(mode="json"),
            timeout=max(10, update.timeout_sec + 5),
        )
        return response.json()

    @app.post("/api/bots/{bot_id}/prompt")
    async def update_prompt(
        bot_id: str,
        update: PromptUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        control_db = open_control_db()
        try:
            cursor = control_db.execute(
                "UPDATE bots SET system_prompt=?,updated_at=CURRENT_TIMESTAMP WHERE bot_id=?",
                (update.system_prompt, bot_id),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Worker bot not found.")
            bump_config_version(control_db)
            control_db.commit()
        finally:
            control_db.close()
        return {"success": True, "config_version": _config_version()}

    @app.post("/api/bots/{bot_id}/lifecycle")
    async def update_bot_lifecycle(
        bot_id: str,
        update: BotLifecycleUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        control_db = open_control_db()
        try:
            cursor = control_db.execute(
                """UPDATE bots SET status_chat_id=?,startup_message=?,shutdown_message=?,
                reply_to_message=?,
                updated_at=CURRENT_TIMESTAMP WHERE bot_id=?""",
                (
                    update.status_chat_id,
                    update.startup_message.strip(),
                    update.shutdown_message.strip(),
                    int(update.reply_to_message),
                    bot_id,
                ),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Worker bot not found.")
            bump_config_version(control_db)
            control_db.commit()
        finally:
            control_db.close()
        return {"success": True, "config_version": _config_version()}

    @app.post("/api/bots/{bot_id}/triggers")
    async def update_bot_triggers(
        bot_id: str,
        update: BotTriggersUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        control_db = open_control_db()
        try:
            cursor = control_db.execute(
                "UPDATE bots SET triggers_json=?,updated_at=CURRENT_TIMESTAMP WHERE bot_id=?",
                (json.dumps(update.triggers, ensure_ascii=False), bot_id),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Worker bot not found.")
            version = bump_config_version(control_db)
            control_db.commit()
        finally:
            control_db.close()
        return {
            "success": True,
            "config_version": version,
            "triggers": update.triggers,
        }

    @app.post("/api/bots/{bot_id}/token")
    async def update_bot_token(
        bot_id: str,
        update: BotTokenUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        if not bot_id.isdigit():
            raise HTTPException(status_code=400, detail="Invalid worker bot ID.")
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(f"https://api.telegram.org/bot{update.token}/getMe")
                response.raise_for_status()
                telegram_result = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(status_code=502, detail="Telegram token validation failed.") from exc
        if not isinstance(telegram_result, dict):
            raise HTTPException(status_code=502, detail="Telegram returned an invalid token validation response.")
        bot_identity = telegram_result.get("result") if telegram_result.get("ok") else None
        if not isinstance(bot_identity, dict) or str(bot_identity.get("id")) != bot_id:
            raise HTTPException(status_code=422, detail="Token does not belong to this worker bot.")
        control_db = open_control_db()
        try:
            cursor = control_db.execute(
                """UPDATE bots SET token_enc=?,username=?,updated_at=CURRENT_TIMESTAMP
                WHERE bot_id=?""",
                (secret_box.encrypt(update.token), bot_identity.get("username") or "", bot_id),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Worker bot not found.")
            version = bump_config_version(control_db)
            control_db.commit()
        finally:
            control_db.close()
        stopped = stop_worker_process(bot_id)
        return {
            "success": True,
            "config_version": version,
            "worker_restart_requested": stopped,
        }

    @app.post("/api/bots/{bot_id}/enabled")
    async def update_bot_enabled(
        bot_id: str,
        update: EnabledUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        control_db = open_control_db()
        try:
            cursor = control_db.execute(
                "UPDATE bots SET enabled=?,updated_at=CURRENT_TIMESTAMP WHERE bot_id=?",
                (int(update.enabled), bot_id),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Worker bot not found.")
            bump_config_version(control_db)
            control_db.commit()
        finally:
            control_db.close()
        restart = await run_restart_script("restart-model-bot.ps1")
        return {"success": True, "config_version": _config_version(), "restart": restart}

    @app.post("/api/bots/{bot_id}/restart")
    async def restart_worker(
        bot_id: str,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        if not bot_id.isdigit():
            raise HTTPException(status_code=400, detail="Invalid worker bot ID.")
        control_db = open_control_db()
        try:
            bot = control_db.execute(
                "SELECT enabled FROM bots WHERE bot_id=?", (bot_id,)
            ).fetchone()
        finally:
            control_db.close()
        if bot is None or not bot["enabled"]:
            raise HTTPException(status_code=409, detail="Worker bot is not enabled.")
        stopped = stop_worker_process(bot_id)
        if not stopped:
            raise HTTPException(status_code=409, detail="Worker process is not running.")
        logger.info("Dashboard requested restart of worker bot_id=%s", bot_id)
        return {"success": True, "message": "Worker stopped; Control Bot watchdog will restart it."}

    @app.put("/api/acl")
    async def add_acl_entry(
        update: ACLUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        entry_id = update.entry_id.strip()
        if not entry_id.lstrip("-").isdigit():
            raise HTTPException(status_code=422, detail="Telegram user or chat ID must be numeric.")
        control_db = open_control_db()
        try:
            identity = "chat_id" if update.entry_type == "allowed_chats" else "user_id"
            if update.entry_type == "allowed_chats":
                control_db.execute(
                    "INSERT INTO allowed_chats(chat_id,response_mode) VALUES(?,'all') "
                    "ON CONFLICT(chat_id) DO NOTHING",
                    (entry_id,),
                )
            else:
                control_db.execute(
                    f"INSERT OR REPLACE INTO {update.entry_type}({identity}) VALUES(?)",
                    (entry_id,),
                )
            bump_config_version(control_db)
            control_db.commit()
            version = int(control_db.execute(
                "SELECT value FROM system_meta WHERE key='config_version'"
            ).fetchone()["value"])
        finally:
            control_db.close()
        return {"success": True, "config_version": version}

    @app.delete("/api/acl/{entry_type}/{entry_id}")
    async def delete_acl_entry(
        entry_type: Literal["allowed_users", "blocked_users", "allowed_chats"],
        entry_id: str,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        if not entry_id.lstrip("-").isdigit():
            raise HTTPException(status_code=422, detail="Telegram user or chat ID must be numeric.")
        identity = "chat_id" if entry_type == "allowed_chats" else "user_id"
        control_db = open_control_db()
        try:
            control_db.execute(f"DELETE FROM {entry_type} WHERE {identity}=?", (entry_id,))
            bump_config_version(control_db)
            control_db.commit()
        finally:
            control_db.close()
        return {"success": True, "config_version": _config_version()}

    @app.post("/api/mcp/{server_id}/enabled")
    async def update_mcp_enabled(
        server_id: str,
        update: MCPEnabledUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        response = await broker_request(
            "PATCH",
            f"/admin/mcp/{server_id}",
            payload={"enabled": update.enabled},
        )
        return response.json()

    @app.put("/api/mcp/{server_id}")
    async def save_mcp_server(
        server_id: str,
        update: MCPServerUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        if server_id != update.server_id:
            raise HTTPException(status_code=422, detail="Path server_id must match request server_id.")
        if (
            (not update.clear_env and not update.env)
            or (not update.clear_headers and not update.headers)
            or not update.command
            or not update.endpoint
        ):
            control_db = open_control_db()
            try:
                current = control_db.execute(
                    "SELECT env_enc,headers_enc,command,endpoint FROM mcp_servers WHERE server_id=?",
                    (server_id,),
                ).fetchone()
                if current:
                    if not update.clear_env and not update.env and current["env_enc"]:
                        update.env = _decode_json(secret_box.decrypt(current["env_enc"])) or {}
                    if not update.clear_headers and not update.headers and current["headers_enc"]:
                        update.headers = _decode_json(secret_box.decrypt(current["headers_enc"])) or {}
                    if not update.command:
                        update.command = current["command"]
                    if not update.endpoint:
                        update.endpoint = current["endpoint"]
            finally:
                control_db.close()
        payload = update.model_dump(exclude={"clear_env", "clear_headers"})
        response = await broker_request(
            "PUT", f"/admin/mcp/{server_id}", payload=payload, timeout=30
        )
        return response.json()

    @app.put("/api/mcp-search")
    async def save_mcp_search(
        update: MCPSearchUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        control_db = open_control_db()
        try:
            current = control_db.execute(
                "SELECT config_json FROM module_settings WHERE module_id=?",
                (module_id,),
            ).fetchone()
            if current:
                update.config = _merge_redacted_config(
                    _decode_json(current["config_json"]) or {},
                    update.config,
                )
        finally:
            control_db.close()
        if not update.api_key:
            control_db = open_control_db()
            try:
                current = control_db.execute(
                    "SELECT api_key_enc FROM mcp_search_config WHERE id=1"
                ).fetchone()
                if current and current["api_key_enc"]:
                    update.api_key = secret_box.decrypt(current["api_key_enc"])
            finally:
                control_db.close()
        response = await broker_request(
            "PUT", "/admin/mcp-search", payload=update.model_dump(), timeout=30
        )
        return response.json()

    @app.put("/api/mcp/{server_id}/permissions/{bot_id}")
    async def set_mcp_permissions(
        server_id: str,
        bot_id: str,
        update: MCPPermissionUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        response = await broker_request(
            "PUT",
            f"/admin/mcp/{server_id}/permissions/{bot_id}",
            payload=update.model_dump(),
        )
        return response.json()

    @app.put("/api/modules/{module_id}")
    async def save_module(
        module_id: Literal["memory", "media_docs", "stt", "image_gen", "tts"],
        update: ModuleUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        configured_base_url = update.config.pop("base_url", "")
        if configured_base_url:
            if update.endpoint and update.endpoint.rstrip("/") != configured_base_url.rstrip("/"):
                raise HTTPException(
                    status_code=422,
                    detail="Use either endpoint or config.base_url; conflicting values were supplied.",
                )
            update.endpoint = configured_base_url
        try:
            update.config = validate_module_config(module_id, update.config)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not update.api_key:
            control_db = open_control_db()
            try:
                current = control_db.execute(
                    "SELECT api_key_enc FROM module_settings WHERE module_id=?",
                    (module_id,),
                ).fetchone()
                if current and current["api_key_enc"]:
                    update.api_key = secret_box.decrypt(current["api_key_enc"])
            finally:
                control_db.close()
        response = await broker_request(
            "PUT", f"/admin/modules/{module_id}", payload=update.model_dump(), timeout=30
        )
        return response.json()

    @app.put("/api/group-role-mapping")
    async def update_group_role_mapping(
        update: GroupRoleMappingUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        control_db = open_control_db()
        try:
            control_db.execute(
                "UPDATE system_meta SET value=? WHERE key='group_role_mapping'",
                (json.dumps(update.mapping, sort_keys=True),),
            )
            role_settings = validate_role_settings(
                {
                    "enabled": update.enabled,
                    "default_role": update.default_role,
                    "unknown_status_fallback": update.unknown_status_fallback,
                }
            )
            control_db.execute(
                "UPDATE system_meta SET value=? WHERE key='group_role_settings'",
                (json.dumps(role_settings, sort_keys=True),),
            )
            effective_mapping = update.mapping if update.enabled else DEFAULT_ROLE_MAPPING
            for status, role in effective_mapping.items():
                control_db.execute(
                    "UPDATE group_members_cache SET role=? WHERE status=?",
                    (role, status),
                )
            bump_config_version(control_db)
            control_db.commit()
        finally:
            control_db.close()
        return {"success": True, "config_version": _config_version()}

    @app.put("/api/trusted-groups")
    async def add_trusted_group(
        update: TrustedGroupUpdate,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        control_db = open_control_db()
        try:
            control_db.execute(
                """INSERT INTO trusted_groups(chat_id,min_role,allow_dm,sync_interval_sec)
                VALUES(?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
                min_role=excluded.min_role,allow_dm=excluded.allow_dm,
                sync_interval_sec=excluded.sync_interval_sec""",
                (update.chat_id, update.min_role, int(update.allow_dm), update.sync_interval_sec),
            )
            bump_config_version(control_db)
            control_db.commit()
        finally:
            control_db.close()
        return {"success": True, "config_version": _config_version()}

    @app.delete("/api/trusted-groups/{chat_id}")
    async def delete_trusted_group(
        chat_id: int,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        control_db = open_control_db()
        try:
            control_db.execute("DELETE FROM trusted_groups WHERE chat_id=?", (chat_id,))
            bump_config_version(control_db)
            control_db.commit()
        finally:
            control_db.close()
        return {"success": True, "config_version": _config_version()}

    @app.post("/api/mcp/{server_id}/scan")
    async def rescan_mcp(
        server_id: str,
        _: str = Depends(require_csrf),
    ) -> dict[str, Any]:
        response = await broker_request("POST", f"/admin/mcp/{server_id}/tools/scan", timeout=60)
        return response.json()

    @app.post("/api/actions/restart-control")
    async def restart_control(_: str = Depends(require_csrf)) -> dict[str, Any]:
        logger.info("Dashboard requested Control Bot and worker restart")
        return await run_restart_script("restart-model-bot.ps1")

    @app.post("/api/actions/restart-broker")
    async def restart_broker(_: str = Depends(require_csrf)) -> dict[str, Any]:
        logger.info("Dashboard requested Broker restart")
        return await run_restart_script("start-model-bot.ps1", "-RestartBroker")

    def _config_version() -> int:
        control_db = open_control_db()
        try:
            return int(control_db.execute(
                "SELECT value FROM system_meta WHERE key='config_version'"
            ).fetchone()["value"])
        finally:
            control_db.close()

    return app


def main() -> None:
    host = os.getenv("DASHBOARD_HOST", "127.0.0.1")
    port = int(os.getenv("DASHBOARD_PORT", "8091"))
    uvicorn.run(create_app(), host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
