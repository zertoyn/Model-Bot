from __future__ import annotations

from types import SimpleNamespace

import json

import pytest
from aiogram.enums import ChatType
from cryptography.fernet import Fernet

from app.config import Settings
from app.control_bot.main import ControlBot, menu
from app.db import connect, migrate
from app.workers.tg_worker.main import TelegramWorker


class FakeState:
    def __init__(self, data=None) -> None:
        self.data = data or {}

    async def clear(self) -> None:
        self.data.clear()

    async def update_data(self, **values) -> None:
        self.data.update(values)

    async def set_state(self, state) -> None:
        self.state = state

    async def get_data(self):
        return self.data


class FakeMessage:
    def __init__(self, user_id: int, text: str) -> None:
        self.from_user = SimpleNamespace(id=user_id)
        self.chat = SimpleNamespace(id=user_id, type=ChatType.PRIVATE)
        self.reply_to_message = None
        self.text = text
        self.response = None
        self.reply_markup = None

    async def answer(self, text: str, **kwargs) -> None:
        self.response = text
        self.reply_markup = kwargs.get("reply_markup")

    async def edit_text(self, text: str, **kwargs) -> None:
        self.response = text
        self.reply_markup = kwargs.get("reply_markup")


class FakeCallback:
    def __init__(self, user_id: int, data: str) -> None:
        self.from_user = SimpleNamespace(id=user_id)
        self.data = data
        self.message = FakeMessage(user_id, "")
        self.answered = False

    async def answer(self, *args, **kwargs) -> None:
        self.answered = True


@pytest.mark.asyncio
async def test_control_bot_unmatched_start_still_opens_admin_menu(tmp_path):
    settings = Settings(
        base_data_dir=tmp_path / "data",
        broker_host="127.0.0.1",
        broker_port=8000,
        broker_url="http://127.0.0.1:8000",
        broker_admin_token="test-token",
        master_key=Fernet.generate_key().decode(),
        llama_base_url="http://127.0.0.1:9912",
        llama_model="test",
        llama_timeout_sec=5,
        max_hops=4,
        artifact_ttl_sec=10,
        control_bot_token="123456:test-only",
        control_owner_ids=(1234,),
    )
    settings.ensure_directories()
    migrate(
        settings.base_data_dir / "admin" / "control.db",
        settings.base_data_dir / "audit" / "jobs.db",
    )
    bot = ControlBot(settings)
    message = FakeMessage(1234, "/start")
    try:
        await bot.on_unmatched_text(message, FakeState())
        assert message.response == "Панель управления"
        assert message.reply_markup.inline_keyboard[0][0].callback_data == "quick:start"
        await bot.help(message)
        assert "Руководство по настройке" in message.response
        assert "/help" in message.response

        bot.db.execute(
            "INSERT INTO bots(bot_id,token_enc,username) VALUES(?,?,?)",
            ("456", "encrypted-token", "sample_worker"),
        )
        bot.db.commit()
        prompt_message = FakeMessage(1234, "Отвечай кратко и на русском языке.")
        await bot.set_bot_prompt(prompt_message, FakeState({"prompt_bot_id": "456"}))
        saved_prompt = bot.db.execute(
            "SELECT system_prompt FROM bots WHERE bot_id='456'"
        ).fetchone()["system_prompt"]
        assert saved_prompt == prompt_message.text
        assert "применяется без перезапуска" in prompt_message.response
    finally:
        await bot.close()


def test_control_menu_exposes_quick_start_help_and_advanced():
    callbacks = {
        button.callback_data
        for row in menu().inline_keyboard
        for button in row
    }

    assert {"quick:start", "menu:help", "menu:advanced"} <= callbacks


@pytest.mark.asyncio
async def test_control_bot_edits_worker_reply_and_lifecycle_settings(tmp_path):
    settings = Settings(
        base_data_dir=tmp_path / "data",
        broker_host="127.0.0.1",
        broker_port=8000,
        broker_url="http://127.0.0.1:8000",
        broker_admin_token="test-token",
        master_key=Fernet.generate_key().decode(),
        llama_base_url="http://127.0.0.1:9912",
        llama_model="test",
        llama_timeout_sec=5,
        max_hops=4,
        artifact_ttl_sec=10,
        control_bot_token="123456:test-only",
        control_owner_ids=(1234,),
    )
    settings.ensure_directories()
    migrate(
        settings.base_data_dir / "admin" / "control.db",
        settings.base_data_dir / "audit" / "jobs.db",
    )
    bot = ControlBot(settings)
    bot.db.execute(
        "INSERT INTO bots(bot_id,token_enc,username) VALUES(?,?,?)",
        ("456", "encrypted-token", "sample_worker"),
    )
    bot.db.commit()
    try:
        settings_callback = FakeCallback(1234, "bot:settings:456")
        await bot.on_callback(settings_callback, FakeState())
        assert "Настройки рабочего бота" in settings_callback.message.response
        assert any(
            button.callback_data == "bot:setting:startup:456"
            for row in settings_callback.message.reply_markup.inline_keyboard
            for button in row
        )

        await bot.on_callback(FakeCallback(1234, "bot:reply:456"), FakeState())
        row = bot.db.execute(
            "SELECT reply_to_message FROM bots WHERE bot_id='456'"
        ).fetchone()
        assert row["reply_to_message"] == 0

        status_chat_state = FakeState({"lifecycle_bot_id": "456"})
        status_chat_message = FakeMessage(1234, "-1001234567890")
        await bot.set_bot_status_chat(status_chat_message, status_chat_state)
        row = bot.db.execute(
            "SELECT status_chat_id FROM bots WHERE bot_id='456'"
        ).fetchone()
        assert row["status_chat_id"] == -1001234567890

        state = FakeState({"lifecycle_bot_id": "456"})
        template_message = FakeMessage(1234, "Готов: {bot_name} ({id}) в {timestamp}")
        await bot.set_bot_startup_message(template_message, state)
        row = bot.db.execute(
            "SELECT startup_message FROM bots WHERE bot_id='456'"
        ).fetchone()
        assert row["startup_message"] == template_message.text
        assert "сохранён" in template_message.response

        invalid_state = FakeState({"lifecycle_bot_id": "456"})
        invalid_message = FakeMessage(1234, "{unrecognized}")
        await bot.set_bot_shutdown_message(invalid_message, invalid_state)
        row = bot.db.execute(
            "SELECT shutdown_message FROM bots WHERE bot_id='456'"
        ).fetchone()
        assert row["shutdown_message"] == ""
        assert "Неизвестная переменная" in invalid_message.response
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_control_bot_saves_per_worker_triggers_and_reports_applied_rules(tmp_path):
    settings = Settings(
        base_data_dir=tmp_path / "data",
        broker_host="127.0.0.1",
        broker_port=8000,
        broker_url="http://127.0.0.1:8000",
        broker_admin_token="test-token",
        master_key=Fernet.generate_key().decode(),
        llama_base_url="http://127.0.0.1:9912",
        llama_model="test",
        llama_timeout_sec=5,
        max_hops=4,
        artifact_ttl_sec=10,
        control_bot_token="123456:test-only",
        control_owner_ids=(1234,),
    )
    settings.ensure_directories()
    migrate(
        settings.base_data_dir / "admin" / "control.db",
        settings.base_data_dir / "audit" / "jobs.db",
    )
    bot = ControlBot(settings)
    bot.db.execute(
        "INSERT INTO bots(bot_id,token_enc,username) VALUES(?,?,?)",
        ("456", "encrypted-token", "sample_worker"),
    )
    bot.db.commit()
    try:
        edit = FakeCallback(1234, "bot:settings:456")
        await bot.on_callback(edit, FakeState())
        assert "Триггеры:" in edit.message.response
        assert "Настроить триггеры модулей" in {
            button.text
            for row in edit.message.reply_markup.inline_keyboard
            for button in row
        }

        edit = FakeCallback(1234, "bot:triggers:456")
        await bot.on_callback(edit, FakeState())
        assert "нарисуй" in edit.message.response
        trigger_state = FakeState({"trigger_bot_id": "456"})
        update = FakeMessage(
            1234,
            '[{"trigger":"нарисуй","module":"image_gen"},{"trigger":"озвучь","module":"tts"}]',
        )
        await bot.set_bot_triggers(update, trigger_state)
        row = bot.db.execute(
            "SELECT triggers_json FROM bots WHERE bot_id='456'"
        ).fetchone()
        assert json.loads(row["triggers_json"]) == json.loads(update.text)
        assert "применены без перезапуска" in update.response

        applied = FakeCallback(1234, "menu:applied")
        await bot.on_callback(applied, FakeState())
        assert "sample_worker" in applied.message.response
        assert "image_gen" in applied.message.response
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_control_bot_can_view_and_save_busting_configuration(tmp_path, monkeypatch):
    settings = Settings(
        base_data_dir=tmp_path / "data",
        broker_host="127.0.0.1",
        broker_port=8000,
        broker_url="http://127.0.0.1:8000",
        broker_admin_token="test-token",
        master_key=Fernet.generate_key().decode(),
        llama_base_url="http://127.0.0.1:9912",
        llama_model="test",
        llama_timeout_sec=5,
        max_hops=4,
        artifact_ttl_sec=10,
        control_bot_token="123456:test-only",
        control_owner_ids=(1234,),
    )
    settings.ensure_directories()
    migrate(
        settings.base_data_dir / "admin" / "control.db",
        settings.base_data_dir / "audit" / "jobs.db",
    )
    forwarded = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "config": {"enabled": False, "profiles": []},
                "status": {"active_name": "", "process_running": False, "buffered_jobs": 2},
                "config_version": 10,
            }

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, headers):
            return FakeResponse()

        async def put(self, url, json, headers):
            forwarded.append((url, json, headers))
            return FakeResponse()

    monkeypatch.setattr("app.control_bot.main.httpx.AsyncClient", FakeAsyncClient)
    bot = ControlBot(settings)
    try:
        advanced = FakeCallback(1234, "menu:advanced")
        await bot.on_callback(advanced, FakeState())
        assert "menu:busting" in {
            button.callback_data
            for row in advanced.message.reply_markup.inline_keyboard
            for button in row
        }

        open_busting = FakeCallback(1234, "menu:busting")
        await bot.on_callback(open_busting, FakeState())
        assert "буфере Broker" in open_busting.message.response
        assert "Текущий JSON" in open_busting.message.response

        raw = (
            '{"enabled":true,"profiles":[{"id":"vision","name":"Vision",'
            '"modules":["media_docs"],"start_script":"C:\\\\models\\\\vision.bat",'
            '"endpoint":"http://127.0.0.1:9914/v1",'
            '"health_url":"http://127.0.0.1:9914/health"}]}'
        )
        message = FakeMessage(1234, raw)
        await bot.save_busting_config(message, FakeState())
        assert "сохранены" in message.response
        assert forwarded[0][1]["profiles"][0]["modules"] == ["media_docs"]
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_worker_help_is_available_without_request_acl_and_hidden_from_blocked_users(tmp_path):
    db = connect(tmp_path / "control.db")
    db.execute("CREATE TABLE blocked_users(user_id INTEGER PRIMARY KEY)")
    db.commit()
    worker = object.__new__(TelegramWorker)
    worker.control_db = db

    allowed_user = FakeMessage(42, "/help")
    blocked_user = FakeMessage(43, "/help")
    db.execute("INSERT INTO blocked_users(user_id) VALUES(43)")
    db.commit()

    try:
        await worker.help(allowed_user)
        await worker.help(blocked_user)

        assert "Команды этого бота" in allowed_user.response
        assert blocked_user.response is None
    finally:
        db.close()
