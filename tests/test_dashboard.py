from __future__ import annotations

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.config import Settings
from app.dashboard.main import create_app
from app.db import connect
from app.security import SecretBox


def build_settings(tmp_path) -> Settings:
    return Settings(
        base_data_dir=tmp_path / "data",
        broker_host="127.0.0.1",
        broker_port=7689,
        broker_url="http://127.0.0.1:7689",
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

    config = client.get("/api/config", auth=("admin", "long-test-password-123"))
    assert config.status_code == 200
    serialized = config.text
    assert "123456:worker-secret-value" not in serialized
    assert "endpoint-secret-value" not in serialized
    assert config.json()["endpoints"][0]["api_key_masked"] == "••••••••"
    assert config.json()["bots"][0]["username"] == "test_worker"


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


def test_dashboard_supports_owner_selected_local_credentials(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_USERNAME", "test-owner")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "weak-test-password")
    client = TestClient(create_app(settings))

    assert client.get("/api/overview", auth=("admin", "weak-test-password")).status_code == 401
    assert client.get("/api/overview", auth=("test-owner", "weak-test-password")).status_code == 200


def test_dashboard_lan_binding_requires_opt_in_and_filters_clients(tmp_path, monkeypatch):
    settings = build_settings(tmp_path)
    monkeypatch.setenv("DASHBOARD_HOST", "192.168.10.5")
    monkeypatch.setenv("DASHBOARD_LAN_CIDR", "192.168.10.0/24")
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
    lan_client = TestClient(app, client=("192.168.10.20", 12345))
    outside_client = TestClient(app, client=("10.8.1.3", 12345))
    auth = ("admin", "long-test-password-123")
    assert lan_client.get("/api/overview", auth=auth).status_code == 200
    assert outside_client.get("/api/overview", auth=auth).status_code == 403
