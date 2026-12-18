from __future__ import annotations

from types import SimpleNamespace

import pytest
from aiogram.enums import ChatType

from app.acl.engine import AccessDecision
from app.db import connect, migrate
from app.workers.tg_worker.main import TelegramWorker


@pytest.mark.asyncio
async def test_worker_fetches_telegram_identity_before_polling():
    worker = object.__new__(TelegramWorker)
    worker.bot_username = None
    worker.bot_user_id = None
    expected_identity = SimpleNamespace(username="sample_worker", id=123)

    class FakeBot:
        async def get_me(self):
            return expected_identity

    class FakeDispatcher:
        def resolve_used_update_types(self):
            return ["message"]

        async def start_polling(self, bot, allowed_updates):
            assert worker.bot_username == expected_identity.username
            assert worker.bot_user_id == expected_identity.id
            assert bot is worker.bot
            assert allowed_updates == ["message"]

    worker.bot = FakeBot()
    worker.dispatcher = FakeDispatcher()

    await worker.run()


@pytest.mark.asyncio
async def test_private_text_update_uses_prompt_and_remembers_completed_turn(tmp_path):
    worker = object.__new__(TelegramWorker)
    worker.bot = object()
    worker.bot_username = "sample_worker"
    worker.bot_user_id = 123
    worker.bot_id = "worker-1"
    control_path = tmp_path / "control.db"
    migrate(control_path, tmp_path / "jobs.db")
    worker.control_db = connect(control_path)
    worker.control_db.execute(
        "INSERT INTO bots(bot_id,token_enc,username,system_prompt) VALUES(?,?,?,?)",
        ("worker-1", "encrypted", "sample_worker", "Answer briefly and in Russian."),
    )
    worker.control_db.commit()
    worker.state_db = connect(tmp_path / "worker.db")
    worker.state_db.execute(
        """CREATE TABLE conversation_history(
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    worker._conversation_locks = {}
    submitted = []

    class FakeACL:
        def check(self, user_id, chat_id, **kwargs):
            return AccessDecision(True, "allowed_user")

    async def sync_membership(*args):
        return None

    async def submit(message, user_id, steps):
        submitted.append((message, user_id, steps))
        return "response"

    worker._acl = lambda: FakeACL()
    worker._sync_membership = sync_membership
    worker._submit_and_reply = submit
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=42, username="person", full_name="Person"),
        chat=SimpleNamespace(id=42, type=ChatType.PRIVATE),
        text="hello",
        reply_to_message=None,
    )

    try:
        await worker.on_text(message)
        assert submitted[0][1] == 42
        assert submitted[0][2][0].params["prompt"] == "hello"
        assert submitted[0][2][0].params["context_messages"] == [
            {"role": "system", "content": "Answer briefly and in Russian."}
        ]

        message.text = "second question"
        await worker.on_text(message)
        assert submitted[1][2][0].params["context_messages"] == [
            {"role": "system", "content": "Answer briefly and in Russian."},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "response"},
        ]

        message.chat = SimpleNamespace(id=-100, type=ChatType.GROUP)
        message.text = "ignored in group"
        await worker.on_text(message)
        assert len(submitted) == 2

        message.text = "hello @sample_worker"
        await worker.on_text(message)
        assert len(submitted) == 3
        assert submitted[2][2][0].params["prompt"] == "hello"
        assert submitted[2][2][0].params["context_messages"][0]["role"] == "system"

        message.text = "reply without mention"
        message.reply_to_message = SimpleNamespace(from_user=SimpleNamespace(id=123))
        await worker.on_text(message)
        assert len(submitted) == 4
        assert submitted[3][2][0].params["prompt"] == "reply without mention"
    finally:
        worker.state_db.close()
        worker.control_db.close()


def test_group_addressing_requires_mention_or_reply_to_this_bot():
    worker = object.__new__(TelegramWorker)
    worker.bot_username = "sample_worker"
    worker.bot_user_id = 123
    group = SimpleNamespace(type=ChatType.GROUP)
    message = SimpleNamespace(chat=group, reply_to_message=None)

    assert not worker._is_addressed_to_bot(message, "hello")
    assert worker._is_addressed_to_bot(message, "hello @sample_worker")
    assert not worker._is_addressed_to_bot(message, "hello @sample_worker_2")

    message.reply_to_message = SimpleNamespace(from_user=SimpleNamespace(id=123))
    assert worker._is_addressed_to_bot(message, "hello")
    message.reply_to_message.from_user.id = 456
    assert not worker._is_addressed_to_bot(message, "hello")


def test_search_commands_use_verified_web_research():
    steps = TelegramWorker._text_steps("/search latest Python release")

    assert steps[0].module == "web_research"
    assert steps[0].params == {
        "query": "latest Python release",
        "max_results": 6,
        "pages_to_read": 4,
    }
    assert steps[0].on_error == "skip_degrade"
    assert steps[1].module == "llm_main"
    research_prompt = next(
        message["content"]
        for message in steps[1].params["context_messages"]
        if message["role"] == "system"
    )
    assert "содержимым прочитанных страниц" in research_prompt
    assert "Markdown-ссылками" in research_prompt


@pytest.mark.asyncio
async def test_reset_command_deletes_only_calling_users_history_across_chats(tmp_path):
    worker = object.__new__(TelegramWorker)
    worker.bot_username = "sample_worker"
    worker.bot_user_id = 123
    worker.state_db = connect(tmp_path / "worker.db")
    worker.state_db.execute(
        """CREATE TABLE conversation_history(
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    worker._conversation_locks = {}
    worker._save_conversation_turn(10, 42, "first", "answer")
    worker._save_conversation_turn(20, 42, "second", "answer")
    worker._save_conversation_turn(10, 99, "other user", "private answer")

    replies = []

    async def answer(text):
        replies.append(text)

    message = SimpleNamespace(
        from_user=SimpleNamespace(id=42),
        chat=SimpleNamespace(id=10, type=ChatType.PRIVATE),
        text="/reset",
        reply_to_message=None,
        answer=answer,
    )

    try:
        await worker.reset_history(message)
        assert worker.state_db.execute(
            "SELECT COUNT(*) FROM conversation_history WHERE user_id=42"
        ).fetchone()[0] == 0
        assert worker.state_db.execute(
            "SELECT COUNT(*) FROM conversation_history WHERE user_id=99"
        ).fetchone()[0] == 2
        assert "удалена" in replies[0]
    finally:
        worker.state_db.close()
