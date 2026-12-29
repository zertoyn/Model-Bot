from __future__ import annotations

import asyncio
import base64
import json
import os
import time

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.acl.engine import (
    ACLEngine,
    DEFAULT_ROLE_MAPPING,
    role_for_status,
    validate_role_mapping,
)
from app.artifacts import ArtifactStore
from app.busting.config import BustingConfig, BustingProfile
from app.broker.runtime import BrokerRuntime, UNAVAILABLE
from app.broker import main as broker_main
from app.broker import runtime as runtime_module
from app.broker.main import create_app
from app.config import Settings
from app.db import bump_config_version, connect, migrate
from app.models import EndpointConfig, JobRequest, JobStep
from app.modules.mcp import search as search_module
from app.modules.mcp.gateway import MCPGateway
from app.modules import llm as llm_module
from app.security import SecretBox


def build_settings(tmp_path) -> Settings:
    return Settings(
        base_data_dir=tmp_path / "data",
        broker_host="127.0.0.1",
        broker_port=8000,
        broker_url="http://127.0.0.1:8000",
        broker_admin_token="test-token",
        master_key=Fernet.generate_key().decode(),
        llama_base_url="http://127.0.0.1:9912",
        llama_model="test-model",
        llama_timeout_sec=10,
        max_hops=4,
        artifact_ttl_sec=10,
        control_bot_token="",
        control_owner_ids=(),
    )


def build_runtime(tmp_path) -> BrokerRuntime:
    settings = build_settings(tmp_path)
    settings.ensure_directories()
    migrate(settings.base_data_dir / "admin" / "control.db", settings.base_data_dir / "audit" / "jobs.db")
    return BrokerRuntime(settings, SecretBox(settings.master_key))


def test_migration_adds_per_bot_prompt_to_existing_database(tmp_path):
    control_path = tmp_path / "control.db"
    legacy = connect(control_path)
    legacy.execute(
        """CREATE TABLE bots(
        bot_id TEXT PRIMARY KEY, token_enc TEXT NOT NULL, username TEXT,
        enabled INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    legacy.execute(
        "INSERT INTO bots(bot_id,token_enc,username) VALUES('worker-1','encrypted','worker')"
    )
    legacy.commit()
    legacy.close()

    migrate(control_path, tmp_path / "jobs.db")
    database = connect(control_path)
    columns = {row["name"] for row in database.execute("PRAGMA table_info(bots)")}
    prompt = database.execute(
        "SELECT system_prompt FROM bots WHERE bot_id='worker-1'"
    ).fetchone()["system_prompt"]
    version = database.execute(
        "SELECT MAX(version) FROM schema_migrations"
    ).fetchone()[0]

    assert "system_prompt" in columns
    assert {
        "status_chat_id",
        "startup_message",
        "shutdown_message",
        "reply_to_message",
    } <= columns
    assert prompt == ""
    assert version >= 7
    server = database.execute(
        "SELECT transport,command,enabled FROM mcp_servers WHERE server_id='duckduckgo'"
    ).fetchone()
    assert tuple(server) == ("stdio", "duckduckgo-mcp-server", 1)
    permission = database.execute(
        """SELECT allowlist FROM bot_mcp_permissions
        WHERE bot_id='worker-1' AND server_id='duckduckgo'"""
    ).fetchone()
    assert permission["allowlist"] == '["search","fetch_content","expand_link"]'
    database.close()


@pytest.mark.asyncio
async def test_mcp_stdio_reader_skips_notifications_until_matching_response():
    stream = asyncio.StreamReader()
    stream.feed_data(
        b'{"jsonrpc":"2.0","method":"notifications/message","params":{"level":"info"}}\n'
        b'{"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":1}}\n'
        b'{"jsonrpc":"2.0","id":7,"result":{"tools":[]}}\n'
    )
    stream.feed_eof()

    response = await MCPGateway._read_stdio_response(stream, expected_id=7, timeout=1)

    assert response == {"jsonrpc": "2.0", "id": 7, "result": {"tools": []}}


@pytest.mark.asyncio
async def test_mcp_tool_scan_persists_discovered_schema(tmp_path):
    control_path = tmp_path / "control.db"
    migrate(control_path, tmp_path / "jobs.db")
    db = connect(control_path)
    gateway = MCPGateway(db, SecretBox(Fernet.generate_key().decode()))
    tools = [{"name": "search", "inputSchema": {"type": "object"}}]

    async def fake_request(server, method, params):
        assert server["server_id"] == "duckduckgo"
        assert method == "tools/list"
        return {"tools": tools}

    gateway._request = fake_request
    try:
        assert await gateway.list_tools("duckduckgo") == tools
    finally:
        db.close()

    reopened = connect(control_path)
    cached = reopened.execute(
        "SELECT tools_json FROM mcp_servers WHERE server_id='duckduckgo'"
    ).fetchone()["tools_json"]
    assert json.loads(cached) == tools
    reopened.close()


def test_acl_priority_and_trusted_group(tmp_path):
    database = connect(tmp_path / "control.db")
    migrate(tmp_path / "control.db", tmp_path / "jobs.db")
    database.execute("INSERT INTO blocked_users(user_id) VALUES(7)")
    database.execute("INSERT INTO allowed_users(user_id) VALUES(7)")
    database.execute("INSERT INTO trusted_groups(chat_id,min_role,allow_dm) VALUES(-100,'admin',1)")
    acl = ACLEngine(database)
    acl.cache_member(-100, 8, "member", "Member", "member", "member")
    acl.cache_member(-100, 9, "admin", "Admin", "admin", "administrator")
    assert not acl.check(7, -100, is_private=False).allowed
    assert acl.check(8, -100, is_private=False).allowed is False
    assert acl.check(9, -100, is_private=True).allowed
    database.close()


def test_group_role_mapping_can_only_keep_or_lower_telegram_privilege(tmp_path):
    database = connect(tmp_path / "control.db")
    migrate(tmp_path / "control.db", tmp_path / "jobs.db")
    mapping = dict(DEFAULT_ROLE_MAPPING)
    mapping["administrator"] = "member"
    database.execute(
        "UPDATE system_meta SET value=? WHERE key='group_role_mapping'",
        (json.dumps(mapping),),
    )
    assert role_for_status(database, "administrator") == "member"
    database.execute(
        "UPDATE system_meta SET value=? WHERE key='group_role_settings'",
        (json.dumps({"enabled": False}),),
    )
    assert role_for_status(database, "administrator") == "admin"
    assert role_for_status(database, "future_telegram_status") == "member"
    acl = ACLEngine(database)
    acl.cache_member(-100, 11, "future", "Future Status", "member", "unknown")
    assert not acl.check(11, -100, is_private=False).allowed
    database.close()

    unsafe = dict(DEFAULT_ROLE_MAPPING)
    unsafe["member"] = "admin"
    with pytest.raises(ValueError, match="cannot escalate"):
        validate_role_mapping(unsafe)


@pytest.mark.asyncio
async def test_builtin_memory_is_persistent_and_isolated_per_user(tmp_path):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """INSERT INTO module_settings(module_id,endpoint,config_json,enabled)
        VALUES('memory','','{"provider":"builtin","max_results":3}',1)"""
    )
    runtime.control_db.commit()
    runtime.reload_config()
    request = JobRequest(
        bot_id="worker-memory",
        chat_id=10,
        user_id=42,
        steps=[JobStep(module="memory")],
    )
    await runtime._run_step(
        JobStep(module="memory", action="store", params={"query": "My favorite color is blue"}),
        request,
        {"text": "Your favorite color is blue."},
    )

    recalled = await runtime._run_step(
        JobStep(module="memory", action="retrieve", params={"query": "What color do I like?"}),
        request,
        {},
    )
    other_user = await runtime._run_step(
        JobStep(module="memory", action="retrieve", params={"query": "What color do I like?"}),
        request.model_copy(update={"user_id": 99}),
        {},
    )

    assert "favorite color is blue" in recalled["text"]
    assert other_user == {}
    assert runtime.jobs_db.execute(
        "SELECT COUNT(*) FROM memory_entries WHERE bot_id='worker-memory' AND user_id=42"
    ).fetchone()[0] == 1
    runtime.close()


@pytest.mark.asyncio
async def test_builtin_memory_scopes_by_chat_or_user_and_expires_entries(tmp_path):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """INSERT INTO module_settings(module_id,endpoint,config_json,enabled)
        VALUES('memory','','{"provider":"builtin","memory_scope":"chat","ttl_days":30}',1)"""
    )
    runtime.control_db.commit()
    runtime.reload_config()
    request = JobRequest(
        bot_id="worker-memory",
        chat_id=10,
        user_id=42,
        steps=[JobStep(module="memory")],
    )
    runtime._run_builtin_memory(
        JobStep(module="memory", action="store", params={"query": "My office is in Oslo"}),
        request,
        {"text": "The office location is Oslo."},
    )

    isolated = runtime._run_builtin_memory(
        JobStep(module="memory", action="retrieve", params={"query": "Where is the office?"}),
        request.model_copy(update={"chat_id": 20}),
        {},
    )
    assert isolated == {}

    runtime.control_db.execute(
        """UPDATE module_settings SET config_json=?
        WHERE module_id='memory'""",
        ('{"provider":"builtin","memory_scope":"user","ttl_days":30}',),
    )
    runtime.control_db.commit()
    runtime.reload_config()
    shared = runtime._run_builtin_memory(
        JobStep(module="memory", action="retrieve", params={"query": "Where is the office?"}),
        request.model_copy(update={"chat_id": 20}),
        {},
    )
    assert "Oslo" in shared["text"]

    runtime.jobs_db.execute(
        "UPDATE memory_entries SET created_at=datetime('now','-60 days')"
    )
    runtime.jobs_db.commit()
    runtime._run_builtin_memory(
        JobStep(module="memory", action="retrieve", params={"query": "Where is the office?"}),
        request,
        {},
    )
    assert runtime.jobs_db.execute("SELECT COUNT(*) FROM memory_entries").fetchone()[0] == 0
    runtime.close()


def test_builtin_memory_can_be_shared_only_within_one_bot(tmp_path):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """INSERT INTO module_settings(module_id,endpoint,config_json,enabled)
        VALUES('memory','','{"provider":"builtin","memory_scope":"bot","ttl_days":0}',1)"""
    )
    runtime.control_db.commit()
    runtime.reload_config()
    request = JobRequest(
        bot_id="shared-worker",
        chat_id=10,
        user_id=42,
        steps=[JobStep(module="memory")],
    )
    runtime._run_builtin_memory(
        JobStep(module="memory", action="store", params={"query": "Project code is amber"}),
        request,
        {"text": "The project code is amber."},
    )

    shared = runtime._run_builtin_memory(
        JobStep(module="memory", action="retrieve", params={"query": "What is the project code?"}),
        request.model_copy(update={"user_id": 99, "chat_id": 20}),
        {},
    )
    other_bot = runtime._run_builtin_memory(
        JobStep(module="memory", action="retrieve", params={"query": "What is the project code?"}),
        request.model_copy(update={"bot_id": "different-worker"}),
        {},
    )

    assert "amber" in shared["text"]
    assert other_bot == {}
    runtime.close()


@pytest.mark.asyncio
async def test_builtin_memory_summarizes_after_configured_threshold(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    runtime.save_endpoint(
        "llm_main",
        EndpointConfig(
            host="http://127.0.0.1",
            port=9912,
            model_name="memory-summary-model",
            max_retries=0,
        ),
    )
    runtime.control_db.execute(
        """INSERT INTO module_settings(module_id,endpoint,config_json,enabled)
        VALUES('memory','','{"provider":"builtin","summarize_enabled":true,"summarize_after":4}',1)"""
    )
    runtime.control_db.commit()
    runtime.reload_config()

    async def summarize(config, messages):
        assert "factual memory summary" in messages[0]["content"]
        return "User prefers short Russian answers and lives in Oslo."

    monkeypatch.setattr(runtime_module, "chat", summarize)
    request = JobRequest(
        bot_id="summary-worker",
        chat_id=10,
        user_id=42,
        steps=[JobStep(module="memory")],
    )
    for number in range(4):
        runtime._run_builtin_memory(
            JobStep(
                module="memory",
                action="store",
                params={"query": f"Preference {number}"},
            ),
            request,
            {"text": f"Stable fact {number}"},
        )

    await runtime._run_step(
        JobStep(module="memory", action="summarize"),
        request,
        {},
    )
    summary = runtime.jobs_db.execute(
        "SELECT summary,last_entry_id FROM memory_summaries WHERE bot_id=? AND user_id=?",
        ("summary-worker", 42),
    ).fetchone()
    assert summary["summary"].endswith("Oslo.")
    assert summary["last_entry_id"] == 4
    runtime.close()


@pytest.mark.asyncio
async def test_module_step_uses_configured_backend_fallback(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """INSERT INTO module_settings(module_id,endpoint,config_json,enabled)
        VALUES('stt','http://primary.local/run',
        '{"provider":"http","fallback_backend":"openai_compatible"}',1)"""
    )
    runtime.control_db.commit()
    runtime.reload_config()
    calls = []

    async def fake_module(self, module, step, state, provider_override=None):
        calls.append(provider_override or "http")
        if provider_override is None:
            raise RuntimeError("primary backend unavailable")
        return {**state, "text": "fallback transcript"}

    monkeypatch.setattr(BrokerRuntime, "_run_http_module", fake_module)
    request = JobRequest(
        bot_id="fallback-worker",
        chat_id=1,
        user_id=2,
        steps=[JobStep(module="stt")],
    )
    result = await runtime._run_step(request.steps[0], request, {})

    assert calls == ["http", "openai_compatible"]
    assert result["text"] == "fallback transcript"
    runtime.close()


@pytest.mark.asyncio
async def test_image_gen_runtime_dispatches_to_stable_diffusion_adapter(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """INSERT INTO module_settings(module_id,endpoint,config_json,enabled)
        VALUES('image_gen','http://127.0.0.1:7860/v1',
        '{"provider":"stable_diffusion_webui","timeout_sec":600}',1)"""
    )
    runtime.control_db.commit()
    runtime.reload_config()
    observed = {}

    async def fake_adapter(module, endpoint, api_key, config, step, state, artifacts):
        observed.update(module=module, endpoint=endpoint, config=config)
        return {
            **state,
            "artifact_base64": base64.b64encode(b"generated-png").decode("ascii"),
            "artifact_category": "images",
            "artifact_suffix": ".png",
        }

    monkeypatch.setattr(runtime_module, "run_openai_compatible_module", fake_adapter)
    result = await runtime._run_http_module_impl(
        "image_gen",
        JobStep(module="image_gen"),
        {"text": "a cat in space"},
    )

    assert observed["module"] == "image_gen"
    assert observed["endpoint"] == "http://127.0.0.1:7860/v1"
    assert observed["config"]["provider"] == "stable_diffusion_webui"
    assert result["artifacts"][0]["category"] == "images"
    runtime.close()


def test_endpoint_hot_reload_encrypts_and_versions(tmp_path):
    runtime = build_runtime(tmp_path)
    initial = runtime.current_config_version()
    version = runtime.save_endpoint(
        "llm_main",
        EndpointConfig(host="http://127.0.0.1", port=9912, model_name="new", api_key="secret-key"),
    )
    assert version == initial + 1
    assert runtime.get_endpoint("llm_main").api_key == "secret-key"
    stored = runtime.control_db.execute(
        "SELECT api_key_enc FROM ai_endpoints WHERE slot='llm_main'"
    ).fetchone()["api_key_enc"]
    assert stored != "secret-key"
    runtime.control_db.execute(
        "INSERT INTO mcp_servers(server_id,name,transport) VALUES('search','Search','stdio')"
    )
    runtime.control_db.execute(
        "UPDATE mcp_servers SET env_enc=? WHERE server_id='search'",
        (runtime.secrets.encrypt('{"API_TOKEN":"secret"}'),),
    )
    mcp_version = bump_config_version(runtime.control_db)
    runtime.control_db.commit()
    stored_env = runtime.control_db.execute(
        "SELECT env_enc FROM mcp_servers WHERE server_id='search'"
    ).fetchone()["env_enc"]
    assert stored_env != '{"API_TOKEN":"secret"}'
    assert mcp_version == runtime.current_config_version()
    runtime.control_db.execute("UPDATE mcp_servers SET enabled=0 WHERE server_id='search'")
    runtime.close()


def test_admin_api_lists_models_reported_by_configured_local_server(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    app = create_app(settings)
    requests = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "object": "list",
                "data": [
                    {"id": "local-vision", "object": "model"},
                    {"id": "local-chat", "object": "model"},
                ],
            }

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, headers):
            requests.append((url, headers))
            return FakeResponse()

    monkeypatch.setattr(broker_main.httpx, "AsyncClient", FakeAsyncClient)
    with TestClient(app) as client:
        response = client.post(
            "/admin/endpoints/discover",
            headers={"Authorization": "Bearer test-token"},
            json={
                "host": "http://127.0.0.1",
                "port": 9912,
                "base_path": "/v1",
                "model_name": "model-discovery",
                "api_key": "local-key",
                "timeout_sec": 12,
            },
        )

    assert response.status_code == 200
    assert response.json()["models"] == ["local-chat", "local-vision"]
    assert requests == [
        (
            "http://127.0.0.1:9912/v1/models",
            {"Authorization": "Bearer local-key"},
        )
    ]


def test_admin_api_lists_models_reported_by_configured_local_server(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    app = create_app(settings)
    requests = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "object": "list",
                "data": [
                    {"id": "local-vision", "object": "model"},
                    {"id": "local-chat", "object": "model"},
                ],
            }

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, headers):
            requests.append((url, headers))
            return FakeResponse()

    monkeypatch.setattr(broker_main.httpx, "AsyncClient", FakeAsyncClient)
    with TestClient(app) as client:
        response = client.post(
            "/admin/endpoints/discover",
            headers={"Authorization": "Bearer test-token"},
            json={
                "host": "http://127.0.0.1",
                "port": 9912,
                "base_path": "/v1",
                "api_key": "local-key",
                "timeout_sec": 12,
            },
        )

    assert response.status_code == 200
    assert response.json()["models"] == ["local-chat", "local-vision"]
    assert requests == [
        (
            "http://127.0.0.1:9912/v1/models",
            {"Authorization": "Bearer local-key"},
        )
    ]


def test_broker_admin_api_persists_busting_profiles_and_status(tmp_path):
    app = create_app(build_settings(tmp_path))
    headers = {"Authorization": "Bearer test-token"}
    profile = {
        "enabled": True,
        "profiles": [{
            "id": "vision",
            "name": "Vision",
            "modules": ["media_docs"],
            "start_script": r"C:\models\vision.bat",
            "endpoint": "http://127.0.0.1:9914/v1",
            "health_url": "http://127.0.0.1:9914/health",
            "model_name": "vision-model",
            "startup_timeout_sec": 180,
            "shutdown_timeout_sec": 20,
        }],
    }

    with TestClient(app) as client:
        before = client.get("/admin/busting", headers=headers)
        assert before.status_code == 200
        assert before.json()["config"]["enabled"] is False

        saved = client.put("/admin/busting", headers=headers, json=profile)
        assert saved.status_code == 200
        assert saved.json()["config_version"] > before.json()["config_version"]

        current = client.get("/admin/busting", headers=headers)
        assert current.json()["config"]["profiles"][0]["modules"] == ["media_docs"]
        assert current.json()["status"]["buffered_jobs"] == 0
        assert client.get("/health").json()["busting"]["enabled"] is True

        invalid = client.put(
            "/admin/busting",
            headers=headers,
            json={
                "enabled": True,
                "profiles": [
                    {"id": "one", "name": "One", "modules": ["llm_main"], "start_script": "one.bat"},
                    {"id": "two", "name": "Two", "modules": ["llm_main"], "start_script": "two.bat"},
                ],
            },
        )
        assert invalid.status_code == 422


@pytest.mark.asyncio
async def test_runtime_chat_routes_to_the_assigned_busting_endpoint(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    settings.ensure_directories()
    migrate(
        settings.base_data_dir / "admin" / "control.db",
        settings.base_data_dir / "audit" / "jobs.db",
    )
    runtime = BrokerRuntime(settings, SecretBox(settings.master_key))
    runtime.busting.save(BustingConfig(
        enabled=True,
        profiles=[BustingProfile(
            id="text",
            name="Text model",
            modules=["llm_main"],
            start_script="text.bat",
            endpoint="http://127.0.0.1:9914/v1",
            model_name="profile-model",
        )],
    ))
    routed = []

    async def activate(profile):
        runtime.busting._active_profile = profile

    async def fake_chat(endpoint, messages):
        routed.append((endpoint.base_url, endpoint.model_name, messages))
        return "reply"

    runtime.busting._ensure_active = activate
    monkeypatch.setattr(runtime_module, "chat", fake_chat)
    endpoint = EndpointConfig(
        host="http://127.0.0.1",
        port=9912,
        base_path="/v1",
        model_name="base-model",
        timeout_sec=10,
    )
    try:
        result = await runtime._chat(
            "llm_main", endpoint, [{"role": "user", "content": "hello"}]
        )
        assert result == "reply"
        assert routed[0][0] == "http://127.0.0.1:9914/v1"
        assert routed[0][1] == "profile-model"
        assert endpoint.base_url == "http://127.0.0.1:9912/v1"
    finally:
        await runtime.busting.close()
        runtime.close()


def test_admin_api_hot_reload_masks_secrets(tmp_path):
    settings = build_settings(tmp_path)
    app = create_app(settings)
    headers = {"Authorization": "Bearer test-token"}
    with TestClient(app) as client:
        endpoint = {
            "host": "http://127.0.0.1",
            "port": 9912,
            "base_path": "/v1",
            "api_key": "endpoint-secret",
            "model_name": "new-model",
            "timeout_sec": 30,
            "max_retries": 2,
            "allow_fallback": False,
            "enabled": True,
        }
        response = client.put(
            "/admin/endpoints/llm_main?test_connection=false",
            json=endpoint,
            headers=headers,
        )
        assert response.status_code == 200
        assert "endpoint-secret" not in response.text
        version = response.json()["config_version"]
        preset = client.post(
            "/admin/presets/local/capture",
            headers=headers,
        )
        assert preset.status_code == 200
        applied = client.post(
            "/admin/presets/local/apply?test_connection=false",
            headers=headers,
        )
        assert applied.status_code == 200
        mcp_response = client.put(
            "/admin/mcp/search",
            json={
                "server_id": "search",
                "name": "Search",
                "transport": "stdio",
                "command": "python -m search_server",
                "env": {"API_TOKEN": "mcp-secret"},
            },
            headers=headers,
        )
        assert mcp_response.status_code == 200
        assert mcp_response.json()["config_version"] == version + 3
        toggled = client.patch(
            "/admin/mcp/search",
            json={"enabled": False},
            headers=headers,
        )
        assert toggled.status_code == 200
        assert toggled.json()["config_version"] == version + 4
        policy = client.put(
            "/admin/acl/default-policy",
            json={"policy": "deny"},
            headers=headers,
        )
        assert policy.status_code == 200
        assert policy.json()["config_version"] == version + 5
        reload_response = client.post("/admin/reload", headers=headers)
        assert reload_response.status_code == 200
    database = connect(settings.base_data_dir / "admin" / "control.db")
    endpoint_secret = database.execute(
        "SELECT api_key_enc FROM ai_endpoints WHERE slot='llm_main'"
    ).fetchone()["api_key_enc"]
    mcp_secret = database.execute(
        "SELECT env_enc FROM mcp_servers WHERE server_id='search'"
    ).fetchone()["env_enc"]
    assert "endpoint-secret" not in endpoint_secret
    assert "mcp-secret" not in mcp_secret
    preset_row = database.execute(
        "SELECT config_json,api_key_enc FROM ai_endpoint_presets WHERE preset_id='local'"
    ).fetchone()
    assert "endpoint-secret" not in preset_row["config_json"]
    assert preset_row["api_key_enc"] != "endpoint-secret"
    database.close()


def test_admin_api_validates_module_retry_and_file_limits(tmp_path):
    settings = build_settings(tmp_path)
    app = create_app(settings)
    headers = {"Authorization": "Bearer test-token"}
    with TestClient(app) as client:
        response = client.put(
            "/admin/modules/media_docs",
            headers=headers,
            json={
                "enabled": True,
                "endpoint": "http://vision.local/v1",
                "config": {
                    "provider": "openai_compatible",
                    "model_name": "vision-model",
                    "max_retries": 8,
                },
            },
        )
    assert response.status_code == 422


def test_admin_api_accepts_bing_rss_without_endpoint_or_key(tmp_path):
    settings = build_settings(tmp_path)
    app = create_app(settings)
    headers = {"Authorization": "Bearer test-token"}
    with TestClient(app) as client:
        response = client.put(
            "/admin/mcp-search",
            json={
                "engine": "bing",
                "enabled": True,
                "api_key": "",
                "endpoint": "",
            },
            headers=headers,
        )
        assert response.status_code == 200

    database = connect(settings.base_data_dir / "admin" / "control.db")
    config = database.execute(
        "SELECT engine,endpoint,enabled FROM mcp_search_config WHERE id=1"
    ).fetchone()
    assert tuple(config) == ("bing", "", 1)
    database.close()


@pytest.mark.asyncio
async def test_disabled_module_returns_exact_safe_message(tmp_path):
    runtime = build_runtime(tmp_path)
    request = JobRequest(bot_id="b", chat_id=1, user_id=1, steps=[JobStep(module="tts")])
    runtime.submit(request)
    result = await runtime.execute(request)
    assert result == {"text": UNAVAILABLE}
    row = runtime.jobs_db.execute("SELECT status,error_text,stage FROM jobs WHERE job_id=?", (request.job_id,)).fetchone()
    assert row["status"] == "failed"
    assert row["error_text"]
    assert row["stage"] == "tts:run"
    runtime.close()


@pytest.mark.asyncio
async def test_unavailable_mcp_step_returns_exact_safe_message(tmp_path):
    runtime = build_runtime(tmp_path)
    request = JobRequest(
        bot_id="b",
        chat_id=1,
        user_id=1,
        steps=[
            JobStep(
                module="mcp_tool",
                mcp_server_id="missing",
                mcp_tool="lookup",
            )
        ],
    )
    runtime.submit(request)
    result = await runtime.execute(request)
    assert result == {"text": UNAVAILABLE}
    row = runtime.jobs_db.execute(
        "SELECT status,error_text,trace_id FROM jobs WHERE job_id=?", (request.job_id,)
    ).fetchone()
    assert row["status"] == "failed"
    assert row["error_text"]
    assert row["trace_id"] == request.trace_id
    runtime.close()


@pytest.mark.asyncio
async def test_llm_retries_then_uses_enabled_fallback(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    runtime.save_endpoint(
        "llm_main",
        EndpointConfig(
            host="http://127.0.0.1",
            port=9912,
            model_name="primary",
            max_retries=1,
            allow_fallback=True,
        ),
    )
    runtime.save_endpoint(
        "llm_fallback",
        EndpointConfig(
            host="http://127.0.0.1",
            port=9913,
            model_name="fallback",
            max_retries=0,
        ),
    )
    calls = []

    async def failing_primary(config, messages):
        calls.append(config.model_name)
        if config.model_name == "primary":
            raise RuntimeError("primary unavailable")
        return "fallback response"

    monkeypatch.setattr(runtime_module, "chat", failing_primary)
    request = JobRequest(bot_id="b", chat_id=1, user_id=1, steps=[JobStep(module="llm_main")])
    runtime.submit(request)
    result = await runtime.execute(request)
    assert result["text"] == "fallback response"
    assert calls == ["primary", "primary", "fallback"]
    runtime.close()


@pytest.mark.asyncio
async def test_llm_context_includes_system_prompt_history_and_previous_step_output(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    runtime.save_endpoint(
        "llm_main",
        EndpointConfig(
            host="http://127.0.0.1",
            port=9912,
            model_name="primary",
            max_retries=0,
        ),
    )
    captured_messages = []

    async def capture_chat(config, messages):
        captured_messages.extend(messages)
        return "response"

    monkeypatch.setattr(runtime_module, "chat", capture_chat)
    request = JobRequest(
        bot_id="worker-1",
        chat_id=1,
        user_id=1,
        steps=[
            JobStep(
                module="llm_main",
                params={
                    "prompt": "What did the search find?",
                    "context_messages": [
                        {"role": "system", "content": "Answer in Russian."},
                        {"role": "user", "content": "Find a fact."},
                        {"role": "assistant", "content": "I will search."},
                    ],
                },
            )
        ],
    )
    await runtime._run_step(request.steps[0], request, {"text": "Search snippets"})

    assert [message["role"] for message in captured_messages] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert "What did the search find?" in captured_messages[-1]["content"]
    assert "Search snippets" in captured_messages[-1]["content"]
    runtime.close()


@pytest.mark.asyncio
async def test_configured_secrets_are_redacted_from_results(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    secret = "private-api-key-value"
    runtime.save_endpoint(
        "llm_main",
        EndpointConfig(
            host="http://127.0.0.1",
            port=9912,
            model_name="test",
            api_key=secret,
            max_retries=0,
        ),
    )

    async def leaking_chat(config, messages):
        return f"The secret is {secret}"

    monkeypatch.setattr(runtime_module, "chat", leaking_chat)
    request = JobRequest(bot_id="b", chat_id=1, user_id=1, steps=[JobStep(module="llm_main")])
    runtime.submit(request)
    result = await runtime.execute(request)
    assert secret not in result["text"]
    assert "[REDACTED]" in result["text"]
    runtime.close()


def test_hop_count_rejected(tmp_path):
    runtime = build_runtime(tmp_path)
    request = JobRequest(
        bot_id="b", chat_id=1, user_id=1, hop_count=4,
        steps=[JobStep(module="llm_main")],
    )
    with pytest.raises(ValueError, match="hop_count"):
        runtime.submit(request)
    runtime.close()


def test_artifact_ttl_purges_old_files(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts", ttl_sec=5)
    artifact_id = store.put("docs", b"payload", ".txt")
    path = store.resolve(artifact_id)
    os.utime(path, (time.time() - 10, time.time() - 10))
    assert store.purge_expired() == 1
    with pytest.raises(FileNotFoundError):
        store.resolve(artifact_id)


@pytest.mark.asyncio
async def test_http_module_persists_returned_base64_artifact(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    runtime._module_state["tts"] = {
        "enabled": True,
        "endpoint": "http://adapter.test/tts",
        "api_key": "",
        "config": {},
    }

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "artifact_base64": base64.b64encode(b"audio-bytes").decode("ascii"),
                "artifact_category": "audio",
                "artifact_suffix": ".mp3",
            }

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(runtime_module.httpx, "AsyncClient", FakeClient)
    result = await runtime._run_http_module("tts", JobStep(module="tts"), {})

    artifact = result["artifacts"][0]
    assert artifact["category"] == "audio"
    assert runtime.artifacts.resolve(artifact["artifact_id"]).read_bytes() == b"audio-bytes"
    runtime.close()


@pytest.mark.asyncio
async def test_mcp_search_llm_tts_image_pipeline(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """INSERT INTO mcp_search_config
        (id,engine,enabled,max_results) VALUES(1,'duckduckgo',1,3)"""
    )
    runtime.control_db.commit()
    runtime.save_endpoint(
        "llm_main",
        EndpointConfig(host="http://127.0.0.1", port=9912, model_name="test", enabled=True),
    )

    async def fake_search(self, query):
        return [{"title": "result", "url": "https://example.test", "snippet": query}]

    async def fake_chat(config, messages):
        assert "result" in str(messages)
        return "A generated description"

    async def fake_http_module(self, module, step, state):
        return {**state, f"{module}_artifact": f"{module}-ok"}

    monkeypatch.setattr(search_module.SearchAdapter, "search", fake_search)
    monkeypatch.setattr(runtime_module, "chat", fake_chat)
    monkeypatch.setattr(BrokerRuntime, "_run_http_module", fake_http_module)
    for module in ("tts", "image_gen"):
        runtime.control_db.execute(
            "INSERT INTO module_settings(module_id,endpoint,enabled) VALUES(?,?,1)",
            (module, "http://adapter.local/run"),
        )
    runtime.control_db.commit()
    runtime.reload_config()
    request = JobRequest(
        bot_id="b", chat_id=1, user_id=1,
        steps=[
            JobStep(module="mcp_search", params={"query": "local models"}),
            JobStep(module="llm_main"),
            JobStep(module="tts"),
            JobStep(module="image_gen"),
        ],
    )
    runtime.submit(request)
    result = await runtime.execute(request)
    assert result["text"] == "A generated description"
    assert result["tts_artifact"] == "tts-ok"
    assert result["image_gen_artifact"] == "image_gen-ok"
    runtime.close()
