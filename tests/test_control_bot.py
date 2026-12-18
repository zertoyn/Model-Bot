from __future__ import annotations

from types import SimpleNamespace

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
        return None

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
        control_bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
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

        assert "Как пользоваться ботом" in allowed_user.response
        assert blocked_user.response is None
    finally:
        db.close()
