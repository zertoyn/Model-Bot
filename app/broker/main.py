from __future__ import annotations

import hmac
import json
import logging
import asyncio
import time
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from app.config import Settings
from app.busting.config import BustingConfig
from app.db import bump_config_version, migrate
from app.models import EndpointConfig, JobRequest, JobResponse
from app.modules.mcp.sanitize import sanitize_output
from app.modules.config import validate_module_config
from app.security import SecretBox, mask_secret
from app.broker.runtime import BrokerRuntime

logger = logging.getLogger("app.broker")


class MCPServerInput(BaseModel):
    server_id: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=100)
    transport: Literal["stdio", "sse", "streamable_http"]
    endpoint: str = ""
    command: str = ""
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_sec: float = Field(default=15, gt=0, le=600)
    max_output_chars: int = Field(default=12000, ge=1, le=100000)
    enabled: bool = True


class SearchConfigInput(BaseModel):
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


class EndpointDiscoveryInput(EndpointConfig):
    model_name: str = "model-discovery"


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or Settings.from_env()
    config.ensure_directories()
    control_path = config.base_data_dir / "admin" / "control.db"
    jobs_path = config.base_data_dir / "audit" / "jobs.db"
    migrate(control_path, jobs_path)
    if not config.master_key:
        raise RuntimeError("MASTER_KEY is required. Generate a Fernet key; see .env.example.")
    secret_box = SecretBox(config.master_key)
    runtime = BrokerRuntime(config, secret_box)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await runtime.start()
        async def purge_artifacts() -> None:
            while True:
                await asyncio.sleep(300)
                runtime.artifacts.purge_expired()
                runtime.control_db.execute(
                    "DELETE FROM mcp_search_cache WHERE expires_at<=?",
                    (time.time(),),
                )
                runtime.control_db.commit()

        purge_task = asyncio.create_task(purge_artifacts(), name="artifact-ttl-cleaner")
        try:
            yield
        finally:
            purge_task.cancel()
            await asyncio.gather(purge_task, return_exceptions=True)
            await runtime.stop()
            runtime.close()

    app = FastAPI(title="Model Bot Inference Broker", version="0.1.0", lifespan=lifespan)
    app.state.runtime = runtime

    async def authenticate(authorization: Annotated[str | None, Header()] = None) -> None:
        if not config.broker_admin_token:
            raise HTTPException(503, "BROKER_ADMIN_TOKEN is not configured")
        expected = f"Bearer {config.broker_admin_token}"
        if authorization is None or not hmac.compare_digest(authorization, expected):
            raise HTTPException(401, "Unauthorized")

    auth = Depends(authenticate)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return runtime.health()

    @app.get("/admin/busting")
    async def get_busting(_: Any = auth) -> dict[str, Any]:
        return {
            "config": runtime.busting.public_config(),
            "status": runtime.busting.status(runtime.queue.qsize()),
            "config_version": runtime.current_config_version(),
        }

    @app.put("/admin/busting")
    async def save_busting(value: BustingConfig, _: Any = auth) -> dict[str, Any]:
        version = await runtime.save_busting_config(value)
        return {
            "config": runtime.busting.public_config(),
            "status": runtime.busting.status(runtime.queue.qsize()),
            "config_version": version,
        }

    @app.post("/v1/jobs", response_model=JobResponse, status_code=202)
    async def submit_job(payload: JobRequest, _: Any = auth) -> dict[str, Any]:
        try:
            runtime.submit(payload)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"job_id": payload.job_id, "trace_id": payload.trace_id, "status": "queued"}

    @app.get("/v1/jobs/{job_id}")
    async def get_job(job_id: str, _: Any = auth) -> dict[str, Any]:
        result = runtime.job(job_id)
        if result is None:
            raise HTTPException(404, "Job not found")
        return result

    @app.post("/admin/reload")
    async def reload_config(_: Any = auth) -> dict[str, int]:
        return {"config_version": runtime.reload_config()}

    @app.put("/admin/endpoints/{slot}")
    async def update_endpoint(
        slot: str,
        endpoint: EndpointConfig,
        test_connection: bool = Query(default=False),
        _: Any = auth,
    ) -> dict[str, Any]:
        if test_connection:
            if not endpoint.enabled:
                raise HTTPException(422, "Cannot test a disabled endpoint")
            headers = {"Authorization": f"Bearer {endpoint.api_key}"} if endpoint.api_key else {}
            try:
                async with httpx.AsyncClient(timeout=endpoint.timeout_sec) as client:
                    response = await client.get(f"{endpoint.base_url}/models", headers=headers)
                    response.raise_for_status()
            except httpx.HTTPError as exc:
                raise HTTPException(502, "Endpoint connection test failed") from exc
        version = runtime.save_endpoint(slot, endpoint)
        return {"slot": slot, "config_version": version, "api_key": mask_secret(endpoint.api_key)}

    @app.post("/admin/endpoints/discover")
    async def discover_endpoint_models(
        endpoint: EndpointDiscoveryInput,
        _: Any = auth,
    ) -> dict[str, list[str]]:
        headers = {"Authorization": f"Bearer {endpoint.api_key}"} if endpoint.api_key else {}
        try:
            async with httpx.AsyncClient(timeout=endpoint.timeout_sec) as client:
                response = await client.get(
                    f"{endpoint.base_url}/models",
                    headers=headers,
                )
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                502,
                f"Model listing endpoint returned HTTP {exc.response.status_code}.",
            ) from exc
        except (httpx.RequestError, ValueError) as exc:
            raise HTTPException(
                502,
                "Could not read models. Verify the endpoint address and that its server is running.",
            ) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise HTTPException(502, "Endpoint returned an invalid models response.")
        models = sorted({
            item["id"].strip()
            for item in payload["data"]
            if isinstance(item, dict)
            and isinstance(item.get("id"), str)
            and item["id"].strip()
        }, key=str.casefold)
        return {"models": models}

    @app.get("/admin/endpoints/{slot}")
    async def read_endpoint(slot: str, _: Any = auth) -> dict[str, Any]:
        try:
            config_value = runtime.get_endpoint(slot)
        except RuntimeError as exc:
            raise HTTPException(404, "Endpoint not found") from exc
        data = config_value.model_dump(exclude={"api_key"})
        data["api_key"] = mask_secret(config_value.api_key)
        return data

    @app.put("/admin/presets/{preset_id}")
    async def save_preset(preset_id: str, value: EndpointConfig, _: Any = auth) -> dict[str, Any]:
        safe_config = value.model_copy(update={"api_key": ""})
        runtime.control_db.execute(
            """INSERT INTO ai_endpoint_presets(preset_id,name,config_json,api_key_enc,updated_at)
            VALUES(?,?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(preset_id) DO UPDATE SET
            name=excluded.name,config_json=excluded.config_json,api_key_enc=excluded.api_key_enc,
            updated_at=CURRENT_TIMESTAMP""",
            (preset_id, preset_id, safe_config.model_dump_json(), secret_box.encrypt(value.api_key)),
        )
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        runtime.reload_config()
        return {"preset_id": preset_id, "config_version": version}

    @app.post("/admin/presets/{preset_id}/capture")
    async def capture_preset(
        preset_id: str, slot: str = "llm_main", _: Any = auth
    ) -> dict[str, Any]:
        try:
            endpoint = runtime.get_endpoint(slot)
        except RuntimeError as exc:
            raise HTTPException(404, "Endpoint not found") from exc
        safe_config = endpoint.model_copy(update={"api_key": ""})
        runtime.control_db.execute(
            """INSERT INTO ai_endpoint_presets(preset_id,name,config_json,api_key_enc,updated_at)
            VALUES(?,?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(preset_id) DO UPDATE SET
            name=excluded.name,config_json=excluded.config_json,api_key_enc=excluded.api_key_enc,
            updated_at=CURRENT_TIMESTAMP""",
            (preset_id, preset_id, safe_config.model_dump_json(), secret_box.encrypt(endpoint.api_key)),
        )
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        runtime.reload_config()
        return {"preset_id": preset_id, "config_version": version}

    @app.post("/admin/presets/{preset_id}/apply")
    async def apply_preset(
        preset_id: str,
        slot: str = "llm_main",
        test_connection: bool = Query(default=False),
        _: Any = auth,
    ) -> dict[str, Any]:
        row = runtime.control_db.execute(
            "SELECT config_json,api_key_enc FROM ai_endpoint_presets WHERE preset_id=?", (preset_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Preset not found")
        config_data = json.loads(row["config_json"])
        config_data["api_key"] = secret_box.decrypt(row["api_key_enc"])
        endpoint = EndpointConfig.model_validate(config_data)
        if test_connection:
            if not endpoint.enabled:
                raise HTTPException(422, "Cannot test a disabled endpoint")
            headers = {"Authorization": f"Bearer {endpoint.api_key}"} if endpoint.api_key else {}
            try:
                async with httpx.AsyncClient(timeout=endpoint.timeout_sec) as client:
                    response = await client.get(f"{endpoint.base_url}/models", headers=headers)
                    response.raise_for_status()
            except httpx.HTTPError as exc:
                raise HTTPException(502, "Endpoint connection test failed") from exc
        return {"config_version": runtime.save_endpoint(slot, endpoint), "slot": slot}

    @app.put("/admin/mcp/{server_id}")
    async def save_mcp(server_id: str, value: MCPServerInput, _: Any = auth) -> dict[str, Any]:
        if server_id != value.server_id:
            raise HTTPException(422, "Path server_id must match request server_id")
        if value.enabled and value.transport == "stdio" and not value.command.strip():
            raise HTTPException(422, "Enabled stdio server requires a command")
        if value.enabled and value.transport != "stdio":
            parsed_endpoint = urlsplit(value.endpoint)
            if (
                parsed_endpoint.scheme not in {"http", "https"}
                or not parsed_endpoint.hostname
                or parsed_endpoint.username
            ):
                raise HTTPException(422, "MCP HTTP endpoint must use HTTP(S) without embedded credentials")
        runtime.control_db.execute(
            """INSERT INTO mcp_servers
            (server_id,name,transport,endpoint,command,env_enc,headers_enc,enabled,timeout_sec,max_output_chars,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(server_id) DO UPDATE SET name=excluded.name,transport=excluded.transport,
            endpoint=excluded.endpoint,command=excluded.command,env_enc=excluded.env_enc,
            headers_enc=excluded.headers_enc,enabled=excluded.enabled,
            timeout_sec=excluded.timeout_sec,max_output_chars=excluded.max_output_chars,
            updated_at=CURRENT_TIMESTAMP""",
            (
                value.server_id, value.name, value.transport, value.endpoint, value.command,
                secret_box.encrypt(json.dumps(value.env)), secret_box.encrypt(json.dumps(value.headers)),
                int(value.enabled), value.timeout_sec, value.max_output_chars,
            ),
        )
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        runtime.reload_config()
        return {"server_id": server_id, "config_version": version}

    @app.delete("/admin/mcp/{server_id}")
    async def delete_mcp(server_id: str, _: Any = auth) -> dict[str, Any]:
        runtime.control_db.execute("DELETE FROM mcp_servers WHERE server_id=?", (server_id,))
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        runtime.reload_config()
        return {"deleted": server_id, "config_version": version}

    @app.patch("/admin/mcp/{server_id}")
    async def set_mcp_enabled(
        server_id: str, value: dict[str, bool], _: Any = auth
    ) -> dict[str, Any]:
        if "enabled" not in value or not isinstance(value["enabled"], bool):
            raise HTTPException(422, "enabled must be a boolean")
        cursor = runtime.control_db.execute(
            "UPDATE mcp_servers SET enabled=?,updated_at=CURRENT_TIMESTAMP WHERE server_id=?",
            (int(value["enabled"]), server_id),
        )
        if cursor.rowcount == 0:
            raise HTTPException(404, "MCP server not found")
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        return {"server_id": server_id, "enabled": value["enabled"], "config_version": version}

    @app.post("/admin/mcp/{server_id}/tools/scan")
    async def scan_mcp_tools(server_id: str, _: Any = auth) -> dict[str, Any]:
        try:
            tools = await runtime.mcp.list_tools(server_id)
        except Exception as exc:
            logger.warning("MCP tools/list failed server_id=%s", server_id)
            raise HTTPException(502, "MCP tool scan failed") from exc
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        return {"tools": tools, "config_version": version}

    @app.put("/admin/mcp-search")
    async def configure_search(value: SearchConfigInput, _: Any = auth) -> dict[str, int]:
        if value.enabled:
            required_url = value.base_url if value.engine == "searxng" else value.endpoint
            if value.engine not in {"duckduckgo", "bing"} and not required_url.startswith(("http://", "https://")):
                raise HTTPException(422, "Selected search engine requires an HTTP(S) URL")
        runtime.control_db.execute(
            """INSERT INTO mcp_search_config
            (id,engine,base_url,endpoint,api_key_enc,max_results,language,safe_search,allowed_domains,
             blocked_domains,cache_ttl_sec,enabled)
            VALUES(1,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            engine=excluded.engine,base_url=excluded.base_url,endpoint=excluded.endpoint,
            api_key_enc=excluded.api_key_enc,
            max_results=excluded.max_results,language=excluded.language,safe_search=excluded.safe_search,
            allowed_domains=excluded.allowed_domains,blocked_domains=excluded.blocked_domains,
            cache_ttl_sec=excluded.cache_ttl_sec,enabled=excluded.enabled""",
            (
                value.engine, value.base_url, value.endpoint,
                secret_box.encrypt(value.api_key), value.max_results,
                value.language, int(value.safe_search),
                json.dumps(value.allowed_domains),
                json.dumps(value.blocked_domains),
                value.cache_ttl_sec, int(value.enabled),
            ),
        )
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        runtime.reload_config()
        return {"config_version": version}

    @app.put("/admin/modules/{module_id}")
    async def configure_module(module_id: str, value: dict[str, Any], _: Any = auth) -> dict[str, Any]:
        supported = {"memory", "media_docs", "stt", "image_gen", "tts"}
        if module_id not in supported:
            raise HTTPException(404, "Unknown configurable module")
        endpoint = str(value.get("endpoint", "")).strip()
        module_config = value.get("config", {})
        if not isinstance(module_config, dict):
            raise HTTPException(422, "config must be an object")
        enabled = value.get("enabled", False)
        if not isinstance(enabled, bool):
            raise HTTPException(422, "enabled must be a boolean")
        try:
            module_config = validate_module_config(module_id, module_config)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        provider = str(module_config.get("provider", "http"))
        endpoint_required = provider not in {"builtin", "llama_cpp"}
        if module_id == "media_docs" and provider == "openai_compatible" and not endpoint:
            endpoint_required = False
        if enabled and endpoint_required and not endpoint.startswith(
            ("http://", "https://")
        ):
            raise HTTPException(422, "Enabled module requires an HTTP(S) endpoint")
        if (
            enabled
            and provider == "openai_compatible"
            and not str(module_config.get("model_name", "")).strip()
            and module_id != "media_docs"
        ):
            raise HTTPException(422, "OpenAI-compatible modules require config.model_name")
        if enabled and provider == "builtin" and module_id not in {"memory", "media_docs"}:
            raise HTTPException(422, "The built-in provider is only available for memory and media_docs")
        try:
            module_config["timeout_sec"] = float(module_config.get("timeout_sec", 30))
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, "timeout_sec must be numeric") from exc
        try:
            module_config = validate_module_config(module_id, module_config)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        runtime.control_db.execute(
            """INSERT INTO module_settings(module_id,endpoint,api_key_enc,config_json,enabled,updated_at)
            VALUES(?,?,?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(module_id) DO UPDATE SET
            endpoint=excluded.endpoint,api_key_enc=excluded.api_key_enc,
            config_json=excluded.config_json,enabled=excluded.enabled,
            updated_at=CURRENT_TIMESTAMP""",
            (
                module_id, endpoint, secret_box.encrypt(str(value.get("api_key", ""))),
                json.dumps(module_config), int(enabled),
            ),
        )
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        runtime.reload_config()
        return {
            "module_id": module_id,
            "enabled": enabled,
            "api_key": mask_secret(str(value.get("api_key", ""))),
            "config_version": version,
        }

    @app.put("/admin/mcp/{server_id}/permissions/{bot_id}")
    async def set_mcp_permissions(
        server_id: str,
        bot_id: str,
        value: dict[str, Any],
        _: Any = auth,
    ) -> dict[str, Any]:
        if runtime.control_db.execute(
            "SELECT 1 FROM mcp_servers WHERE server_id=?", (server_id,)
        ).fetchone() is None:
            raise HTTPException(404, "MCP server not found")
        allowlist = value.get("allowlist", [])
        denylist = value.get("denylist", [])
        if (
            not isinstance(allowlist, list) or not isinstance(denylist, list)
            or not all(isinstance(item, str) for item in allowlist + denylist)
        ):
            raise HTTPException(422, "allowlist and denylist must be lists of tool names")
        runtime.control_db.execute(
            """INSERT INTO bot_mcp_permissions(bot_id,server_id,allowlist,denylist)
            VALUES(?,?,?,?) ON CONFLICT(bot_id,server_id) DO UPDATE SET
            allowlist=excluded.allowlist,denylist=excluded.denylist""",
            (bot_id, server_id, json.dumps(allowlist), json.dumps(denylist)),
        )
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        return {"config_version": version}

    @app.post("/admin/mcp/{server_id}/tools/test")
    async def test_mcp_tool(server_id: str, value: dict[str, Any], _: Any = auth) -> dict[str, Any]:
        tool = str(value.get("tool", ""))
        bot_id = str(value.get("bot_id", ""))
        arguments = value.get("arguments", {})
        if not tool or not bot_id or not isinstance(arguments, dict):
            raise HTTPException(422, "tool, bot_id, and object arguments are required")
        try:
            result = await runtime.mcp.call_tool(server_id, tool, arguments, bot_id=bot_id)
        except Exception as exc:
            logger.warning("MCP test invocation failed server_id=%s", server_id)
            raise HTTPException(502, "MCP tool test failed") from exc
        return {"result": sanitize_output(result)}

    @app.put("/admin/acl/{entry_type}/{entry_id}")
    async def update_acl(
        entry_type: str,
        entry_id: int,
        value: dict[str, Any],
        _: Any = auth,
    ) -> dict[str, Any]:
        allowed_types = {"allowed_users", "blocked_users", "allowed_chats", "trusted_groups"}
        if entry_type not in allowed_types:
            raise HTTPException(404, "Unsupported ACL entry type")
        if entry_type == "allowed_chats":
            mode = str(value.get("response_mode", "all"))
            if mode not in {"all", "mention", "reply"}:
                raise HTTPException(422, "response_mode must be all, mention, or reply")
            runtime.control_db.execute(
                "INSERT INTO allowed_chats(chat_id,response_mode) VALUES(?,?) ON CONFLICT(chat_id) DO UPDATE SET response_mode=excluded.response_mode",
                (entry_id, mode),
            )
        elif entry_type == "trusted_groups":
            min_role = str(value.get("min_role", "member"))
            if min_role not in {"member", "admin", "creator"}:
                raise HTTPException(422, "Invalid minimum group role")
            runtime.control_db.execute(
                """INSERT INTO trusted_groups(chat_id,min_role,allow_dm,sync_interval_sec)
                VALUES(?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
                min_role=excluded.min_role,allow_dm=excluded.allow_dm,
                sync_interval_sec=excluded.sync_interval_sec""",
                (entry_id, min_role, int(bool(value.get("allow_dm", False))), max(60, int(value.get("sync_interval_sec", 3600)))),
            )
        else:
            runtime.control_db.execute(
                f"INSERT OR IGNORE INTO {entry_type}(user_id) VALUES(?)", (entry_id,)
            )
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        return {"entry_type": entry_type, "entry_id": entry_id, "config_version": version}

    @app.delete("/admin/acl/{entry_type}/{entry_id}")
    async def delete_acl(entry_type: str, entry_id: int, _: Any = auth) -> dict[str, Any]:
        tables = {
            "allowed_users": ("allowed_users", "user_id"),
            "blocked_users": ("blocked_users", "user_id"),
            "allowed_chats": ("allowed_chats", "chat_id"),
            "trusted_groups": ("trusted_groups", "chat_id"),
        }
        if entry_type not in tables:
            raise HTTPException(404, "Unsupported ACL entry type")
        table, column = tables[entry_type]
        runtime.control_db.execute(f"DELETE FROM {table} WHERE {column}=?", (entry_id,))
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        return {"deleted": entry_id, "config_version": version}

    @app.put("/admin/acl/default-policy")
    async def set_default_policy(value: dict[str, str], _: Any = auth) -> dict[str, Any]:
        policy = value.get("policy")
        if policy not in {"allow", "deny"}:
            raise HTTPException(422, "policy must be 'allow' or 'deny'")
        runtime.control_db.execute(
            """INSERT INTO system_meta(key,value) VALUES('default_policy',?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (policy,),
        )
        version = bump_config_version(runtime.control_db)
        runtime.control_db.commit()
        return {"default_policy": policy, "config_version": version}

    @app.post("/admin/artifacts/purge")
    async def purge_artifacts(_: Any = auth) -> dict[str, int]:
        return {"removed": runtime.artifacts.purge_expired()}

    return app


def run() -> None:
    import uvicorn

    settings = Settings.from_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(settings), host=settings.broker_host, port=settings.broker_port)


if __name__ == "__main__":
    run()
