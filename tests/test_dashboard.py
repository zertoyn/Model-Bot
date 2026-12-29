from __future__ import annotations

import base64
from pathlib import Path

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.config import Settings
from app.dashboard import main as dashboard_module
from app.dashboard.main import create_app
from app.db import connect
from app.security import SecretBox


def build_settings(tmp_path) -> Settings:
    return Settings(
        base_data_dir=tmp_path / "data",
        broker_host="127.0.0.1",
        broker_port=8000,
        broker_url="http://127.0.0.1:8000",
        broker_admin_token="test-broker-token",
        master_key=Fernet.generate_key().decode(),
        llama_base_url="http://127.0.0.1:9912",
        llama_model="test-model",
        llama_timeout_sec=10,
        max_hops=4,
        artifact_ttl_sec=10,
        control_bot_token="",
        control_owner_ids=(),
    )


def test_dashboard_requires_basic_auth_and_redacts_secrets(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    app = create_app(settings)
    database = connect(settings.base_data_dir / "admin" / "control.db")
    secret_box = SecretBox(settings.master_key)
    database.execute(
        """INSERT INTO bots(bot_id,token_enc,username,system_prompt)
        VALUES(?,?,?,?)""",
        ("12345", secret_box.encrypt("123456:worker-secret-value"), "test_worker", "be helpful"),
    )
    database.execute(
        """INSERT INTO ai_endpoints(slot,host,port,base_path,api_key_enc,model_name)
        VALUES(?,?,?,?,?,?)""",
        (
            "llm_main", "http://127.0.0.1", 9912, "/v1",
            secret_box.encrypt("endpoint-secret-value"), "test-model",
        ),
    )
    database.commit()
    database.close()

    client = TestClient(app)
    assert client.get("/").status_code == 401
    response = client.get("/", auth=("admin", "long-test-password-123"))
    assert response.status_code == 200
    assert "Model Bot" in response.text
    assert "внешний процесс" in response.text
    assert "Загрузить модели с сервера" in response.text
    assert 'slot:"llm_main"' in response.text
    assert response.headers["cache-control"] == "no-store"
    assert "dashboardApiBase" in response.text

    config = client.get("/api/config", auth=("admin", "long-test-password-123"))
    assert config.status_code == 200
    serialized = config.text
    assert "123456:worker-secret-value" not in serialized
    assert "endpoint-secret-value" not in serialized
    assert config.json()["endpoints"][0]["api_key_masked"] == "••••••••"
    assert config.json()["bots"][0]["username"] == "test_worker"
    assert config.json()["bots"][0]["triggers"] == []


def test_dashboard_saves_per_bot_module_triggers(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    client = TestClient(create_app(settings))
    database = connect(settings.base_data_dir / "admin" / "control.db")
    database.execute(
        "INSERT INTO bots(bot_id,token_enc,username) VALUES(?,?,?)",
        ("12345", "encrypted-token", "image_worker"),
    )
    database.commit()
    database.close()
    auth = ("admin", "long-test-password-123")

    page = client.get("/", auth=auth)
    assert "Триггеры модулей" in page.text
    assert "data-trigger-rule" in page.text
    assert "Команды рабочих ИИ-ботов" in page.text
    assert "/sdapi/v1/txt2img" in page.text

    update = client.post(
        "/api/bots/12345/triggers",
        auth=auth,
        headers={"X-Model-Bot-Request": "dashboard"},
        json={"triggers": [{"trigger": "нарисуй", "module": "image_gen"}]},
    )
    assert update.status_code == 200
    assert update.json()["triggers"] == [{"trigger": "нарисуй", "module": "image_gen"}]

    config = client.get("/api/config", auth=auth)
    assert config.json()["bots"][0]["triggers"] == [
        {"trigger": "нарисуй", "module": "image_gen"}
    ]

    invalid = client.post(
        "/api/bots/12345/triggers",
        auth=auth,
        headers={"X-Model-Bot-Request": "dashboard"},
        json={"triggers": [
            {"trigger": "нарисуй", "module": "image_gen"},
            {"trigger": "НАРИСУЙ", "module": "tts"},
        ]},
    )
    assert invalid.status_code == 422


def test_dashboard_has_busting_page_and_proxies_validated_profile_settings(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    forwarded = []

    class FakeResponse:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method, url, headers, json=None):
            forwarded.append((method, url, headers, json))
            return FakeResponse({
                "config": json or {"enabled": False, "profiles": []},
                "status": {"active_profile": "", "buffered_jobs": 3},
                "config_version": 10,
            })

    monkeypatch.setattr(dashboard_module.httpx, "AsyncClient", FakeAsyncClient)
    client = TestClient(create_app(settings))
    auth = ("admin", "long-test-password-123")
    page = client.get("/", auth=auth)
    assert "Busting / VRAM" in page.text
    assert "save-busting" in page.text
    assert "data-busting-file" in page.text
    assert "JSON-конфигурация профилей" not in page.text
    assert "Ожидание ответа генератора, секунд" in page.text
    assert "Это не таймаут ответа." in page.text

    current = client.get("/api/busting", auth=auth)
    assert current.status_code == 200
    assert current.json()["status"]["buffered_jobs"] == 3

    profile = {
        "enabled": True,
        "profiles": [{
            "id": "vision",
            "name": "Vision",
            "modules": ["media_docs"],
            "start_script": r"C:\models\vision.bat",
            "endpoint": "http://127.0.0.1:9914/v1",
            "health_url": "http://127.0.0.1:9914/health",
            "model_name": "vision",
            "startup_timeout_sec": 120,
            "shutdown_timeout_sec": 15,
        }],
    }
    saved = client.put(
        "/api/busting",
        auth=auth,
        headers={"X-Model-Bot-Request": "dashboard"},
        json=profile,
    )
    assert saved.status_code == 200
    assert forwarded[-1][0] == "PUT"
    assert forwarded[-1][3]["profiles"][0]["modules"] == ["media_docs"]

    invalid = client.put(
        "/api/busting",
        auth=auth,
        headers={"X-Model-Bot-Request": "dashboard"},
        json={
            "enabled": True,
            "profiles": [
                {"id": "one", "name": "One", "modules": ["llm_main"], "start_script": "one.bat"},
                {"id": "two", "name": "Two", "modules": ["llm_main"], "start_script": "two.bat"},
            ],
        },
    )
    assert invalid.status_code == 422


def test_dashboard_uploads_batch_to_private_data_and_detects_endpoint(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    client = TestClient(create_app(settings))
    payload = b'llama-server.exe --host 0.0.0.0 --port 9914 --mmproj "vision.mmproj"\n'

    response = client.post(
        "/api/busting/scripts",
        auth=("admin", "long-test-password-123"),
        headers={"X-Model-Bot-Request": "dashboard"},
        json={
            "filename": "vision.bat",
            "content_base64": base64.b64encode(payload).decode("ascii"),
        },
    )

    assert response.status_code == 200
    result = response.json()
    assert result["detected"]["host"] == "127.0.0.1"
    assert result["detected"]["port"] == 9914
    assert result["detected"]["module"] == "media_docs"
    stored_script = settings.base_data_dir / "admin" / "busting-scripts"
    uploaded_path = Path(result["start_script"])
    assert uploaded_path.parent == stored_script
    assert uploaded_path.read_bytes() == payload

    rejected = client.post(
        "/api/busting/scripts",
        auth=("admin", "long-test-password-123"),
        headers={"X-Model-Bot-Request": "dashboard"},
        json={"filename": "not-a-script.txt", "content_base64": base64.b64encode(payload).decode("ascii")},
    )
    assert rejected.status_code == 400


def test_dashboard_health_checks_the_configured_external_llm_main_endpoint(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    client = TestClient(create_app(settings))
    database = connect(settings.base_data_dir / "admin" / "control.db")
    database.execute(
        """INSERT INTO ai_endpoints(slot,host,port,base_path,api_key_enc,model_name,enabled)
        VALUES(?,?,?,?,?,?,1)
        ON CONFLICT(slot) DO UPDATE SET host=excluded.host,port=excluded.port,
        base_path=excluded.base_path,enabled=1""",
        ("llm_main", "http://10.12.0.44", 9913, "/v1", "", "remote-llama"),
    )
    database.commit()
    database.close()
    checked_urls: list[str] = []

    class FakeResponse:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code
            self.is_success = status_code < 400

    class FakeAsyncClient:
        def __init__(self, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str) -> FakeResponse:
            checked_urls.append(url)
            status_code = 200 if url == "http://10.12.0.44:9913/health" else 503
            return FakeResponse(status_code)

    monkeypatch.setattr(dashboard_module.httpx, "AsyncClient", FakeAsyncClient)
    overview = client.get(
        "/api/overview",
        auth=("admin", "long-test-password-123"),
    )

    assert overview.status_code == 200
    assert "http://10.12.0.44:9913/health" in checked_urls
    assert overview.json()["services"]["llama"]["online"] is True


def test_dashboard_discovers_models_using_saved_endpoint_key_without_returning_it(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    client = TestClient(create_app(settings))
    secret_box = SecretBox(settings.master_key)
    database = connect(settings.base_data_dir / "admin" / "control.db")
    database.execute(
        """INSERT INTO ai_endpoints(slot,host,port,base_path,api_key_enc,model_name)
        VALUES(?,?,?,?,?,?)
        ON CONFLICT(slot) DO UPDATE SET api_key_enc=excluded.api_key_enc""",
        ("llm_main", "http://127.0.0.1", 9912, "/v1", secret_box.encrypt("saved-server-key"), "local"),
    )
    database.commit()
    database.close()
    forwarded = {}

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"models": ["loaded-local-model"]}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method, url, headers, json):
            forwarded.update(method=method, url=url, headers=headers, payload=json)
            return FakeResponse()

    monkeypatch.setattr(dashboard_module.httpx, "AsyncClient", FakeAsyncClient)
    response = client.post(
        "/api/endpoints/llm_main/models",
        auth=("admin", "long-test-password-123"),
        headers={"X-Model-Bot-Request": "dashboard"},
        json={
            "host": "http://127.0.0.1",
            "port": 9912,
            "base_path": "/v1",
            "timeout_sec": 12,
        },
    )

    assert response.status_code == 200
    assert response.json()["models"] == ["loaded-local-model"]
    assert forwarded["method"] == "POST"
    assert forwarded["url"].endswith("/admin/endpoints/discover")
    assert forwarded["payload"]["api_key"] == "saved-server-key"
    assert "saved-server-key" not in response.text


def test_dashboard_mutations_require_csrf_and_bump_config_version(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    app = create_app(settings)
    client = TestClient(app)
    auth = ("admin", "long-test-password-123")
    initial_version = client.get("/api/config", auth=auth).json()["config_version"]

    assert client.put(
        "/api/acl",
        auth=auth,
        json={"entry_type": "allowed_users", "entry_id": "424242"},
    ).status_code == 403

    response = client.put(
        "/api/acl",
        auth=auth,
        headers={"X-Model-Bot-Request": "dashboard"},
        json={"entry_type": "allowed_users", "entry_id": "424242"},
    )
    assert response.status_code == 200
    assert response.json()["config_version"] == initial_version + 1

    config = client.get("/api/config", auth=auth).json()
    assert config["config_version"] == initial_version + 1
    assert config["acl"]["allowed_users"][0]["user_id"] == 424242

    database = connect(settings.base_data_dir / "admin" / "control.db")
    database.execute(
        "INSERT INTO allowed_chats(chat_id,response_mode) VALUES(?,?)",
        (-1009876543210, "mention"),
    )
    database.commit()
    database.close()
    response = client.put(
        "/api/acl",
        auth=auth,
        headers={"X-Model-Bot-Request": "dashboard"},
        json={"entry_type": "allowed_chats", "entry_id": "-1009876543210"},
    )
    assert response.status_code == 200
    database = connect(settings.base_data_dir / "admin" / "control.db")
    mode = database.execute(
        "SELECT response_mode FROM allowed_chats WHERE chat_id=?",
        (-1009876543210,),
    ).fetchone()["response_mode"]
    database.close()
    assert mode == "mention"


def test_dashboard_updates_worker_prompt_without_exposing_token(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    app = create_app(settings)
    database = connect(settings.base_data_dir / "admin" / "control.db")
    database.execute(
        "INSERT INTO bots(bot_id,token_enc,username) VALUES(?,?,?)",
        ("98765", SecretBox(settings.master_key).encrypt("98765:another-secret"), "prompt_bot"),
    )
    database.commit()
    database.close()

    client = TestClient(app)
    initial_version = client.get(
        "/api/config", auth=("admin", "long-test-password-123")
    ).json()["config_version"]
    response = client.post(
        "/api/bots/98765/prompt",
        auth=("admin", "long-test-password-123"),
        headers={"X-Model-Bot-Request": "dashboard"},
        json={"system_prompt": "Отвечай кратко и понятно"},
    )
    assert response.status_code == 200
    assert response.json()["config_version"] == initial_version + 1
    config = client.get("/api/config", auth=("admin", "long-test-password-123")).json()
    assert config["bots"][0]["system_prompt"] == "Отвечай кратко и понятно"
    assert "another-secret" not in str(config)


def test_dashboard_updates_worker_lifecycle_messages(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    app = create_app(settings)
    database = connect(settings.base_data_dir / "admin" / "control.db")
    database.execute(
        "INSERT INTO bots(bot_id,token_enc,username) VALUES(?,?,?)",
        ("98765", SecretBox(settings.master_key).encrypt("98765:another-secret"), "status_bot"),
    )
    database.commit()
    database.close()

    client = TestClient(app)
    auth = ("admin", "long-test-password-123")
    csrf = {"X-Model-Bot-Request": "dashboard"}
    before = client.get("/api/config", auth=auth).json()["config_version"]
    denied = client.post(
        "/api/bots/98765/lifecycle",
        auth=auth,
        json={
            "status_chat_id": 42,
            "startup_message": "{bot_name} active ({id}) at {timestamp}",
            "shutdown_message": "{username} stopping: {reason}",
            "reply_to_message": False,
        },
    )
    assert denied.status_code == 403

    saved = client.post(
        "/api/bots/98765/lifecycle",
        auth=auth,
        headers=csrf,
        json={
            "status_chat_id": 42,
            "startup_message": "{bot_name} active ({id}) at {timestamp}",
            "shutdown_message": "{username} stopping: {reason}",
            "reply_to_message": False,
        },
    )
    assert saved.status_code == 200
    assert saved.json()["config_version"] == before + 1
    bot_config = client.get("/api/config", auth=auth).json()["bots"][0]
    assert bot_config["status_chat_id"] == 42
    assert bot_config["startup_message"] == "{bot_name} active ({id}) at {timestamp}"
    assert bot_config["shutdown_message"] == "{username} stopping: {reason}"
    assert bot_config["reply_to_message"] is False

    invalid = client.post(
        "/api/bots/98765/lifecycle",
        auth=auth,
        headers=csrf,
        json={
            "status_chat_id": 42,
            "startup_message": "{unknown} active",
            "shutdown_message": "Offline",
            "reply_to_message": True,
        },
    )
    assert invalid.status_code == 422


def test_dashboard_saves_safe_group_role_mapping(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    client = TestClient(create_app(settings))
    database = connect(settings.base_data_dir / "admin" / "control.db")
    database.execute(
        """INSERT INTO group_members_cache(
        group_chat_id,user_id,username,full_name,role,status
        ) VALUES(-100,7,'admin','Admin','admin','administrator')"""
    )
    database.commit()
    database.close()
    auth = ("admin", "long-test-password-123")
    csrf = {"X-Model-Bot-Request": "dashboard"}
    before = client.get("/api/config", auth=auth).json()["config_version"]
    mapping = {
        "member": "member",
        "administrator": "member",
        "creator": "creator",
        "restricted": "member",
        "left": "member",
        "kicked": "member",
    }

    saved = client.put(
        "/api/group-role-mapping",
        auth=auth,
        headers=csrf,
        json={"mapping": mapping},
    )
    assert saved.status_code == 200
    assert saved.json()["config_version"] == before + 1
    config = client.get("/api/config", auth=auth).json()
    assert config["group_role_mapping"] == mapping
    assert config["group_role_settings"] == {
        "enabled": True,
        "default_role": "member",
        "unknown_status_fallback": "member",
    }
    database = connect(settings.base_data_dir / "admin" / "control.db")
    assert database.execute(
        "SELECT role FROM group_members_cache WHERE user_id=7"
    ).fetchone()["role"] == "member"
    database.close()

    disabled = client.put(
        "/api/group-role-mapping",
        auth=auth,
        headers=csrf,
        json={
            "mapping": mapping,
            "enabled": False,
            "default_role": "member",
            "unknown_status_fallback": "member",
        },
    )
    assert disabled.status_code == 200
    config = client.get("/api/config", auth=auth).json()
    assert config["group_role_settings"]["enabled"] is False
    database = connect(settings.base_data_dir / "admin" / "control.db")
    assert database.execute(
        "SELECT role FROM group_members_cache WHERE user_id=7"
    ).fetchone()["role"] == "admin"
    database.close()

    unsafe = dict(mapping)
    unsafe["member"] = "admin"
    rejected = client.put(
        "/api/group-role-mapping",
        auth=auth,
        headers=csrf,
        json={"mapping": unsafe},
    )
    assert rejected.status_code == 422


def test_dashboard_saves_llama_vision_runtime_fields_without_exposing_other_env(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    monkeypatch.setattr(dashboard_module, "PROJECT_ROOT", tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("KEEP_PRIVATE=do-not-return\nAUTO_START_LLAMA=false\n", encoding="utf-8")
    client = TestClient(create_app(settings))
    auth = ("admin", "long-test-password-123")
    csrf = {"X-Model-Bot-Request": "dashboard"}

    external_saved = client.put(
        "/api/llama-runtime",
        auth=auth,
        headers=csrf,
        json={
            "auto_start": False,
            "server_exe": r".\llama-server.exe",
            "model_path": r".\models\vision.gguf",
            "mmproj_path": r".\models\vision-mmproj.gguf",
            "mmproj_auto": False,
            "port": 9912,
            "context_size": 8192,
        },
    )
    assert external_saved.status_code == 200
    assert external_saved.json()["restart_required"] is False
    assert external_saved.json()["restart_command"] is None

    before = client.get("/api/llama-runtime", auth=auth)
    assert before.status_code == 200
    assert "KEEP_PRIVATE" not in before.text
    saved = client.put(
        "/api/llama-runtime",
        auth=auth,
        headers=csrf,
        json={
            "auto_start": True,
            "server_exe": r".\llama-server.exe",
            "model_path": r".\models\vision.gguf",
            "mmproj_path": r".\models\vision-mmproj.gguf",
            "mmproj_auto": False,
            "port": 9912,
            "context_size": 8192,
        },
    )
    assert saved.status_code == 200
    assert saved.json()["restart_required"] is True
    assert client.get("/api/llama-runtime", auth=auth).json()["mmproj_path"] == (
        r".\models\vision-mmproj.gguf"
    )
    disabled = client.put(
        "/api/llama-runtime",
        auth=auth,
        headers=csrf,
        json={
            "auto_start": False,
            "server_exe": r".\llama-server.exe",
            "model_path": r".\models\vision.gguf",
            "mmproj_path": r".\models\vision-mmproj.gguf",
            "mmproj_auto": False,
            "port": 9912,
            "context_size": 8192,
        },
    )
    assert disabled.status_code == 200
    assert disabled.json()["restart_required"] is True
    assert "-Stop" in disabled.json()["restart_command"]
    assert "KEEP_PRIVATE=do-not-return" in env_file.read_text(encoding="utf-8")
    assert "vision-mmproj.gguf" in env_file.read_text(encoding="utf-8")


def test_dashboard_supports_owner_selected_local_credentials(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_USERNAME", "test-owner")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "weak-test-password")
    client = TestClient(create_app(settings))

    assert client.get("/api/overview", auth=("admin", "weak-test-password")).status_code == 401
    assert client.get("/api/overview", auth=("test-owner", "weak-test-password")).status_code == 200


def test_dashboard_lan_binding_requires_opt_in_and_filters_clients(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_HOST", "172.31.255.5")
    monkeypatch.setenv("DASHBOARD_LAN_CIDR", "172.31.255.0/24")
    monkeypatch.setenv("DASHBOARD_ALLOW_LAN", "false")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "long-test-password-123")
    try:
        create_app(settings)
    except RuntimeError as exc:
        assert "DASHBOARD_ALLOW_LAN=true" in str(exc)
    else:
        raise AssertionError("A non-loopback bind must require an explicit LAN opt-in.")

    monkeypatch.setenv("DASHBOARD_ALLOW_LAN", "true")
    app = create_app(settings)
    lan_client = TestClient(app, client=("172.31.255.20", 12345))
    outside_client = TestClient(app, client=("203.0.113.3", 12345))
    auth = ("admin", "long-test-password-123")
    assert lan_client.get("/api/overview", auth=auth).status_code == 200
    assert outside_client.get("/api/overview", auth=auth).status_code == 403
