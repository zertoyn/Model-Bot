from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from aiogram.enums import ChatType

from app.acl.engine import AccessDecision
from app.db import connect, migrate
from app.models import JobStep
from app.triggers import match_bot_trigger, validate_bot_triggers
from app.workers.tg_worker.main import TelegramWorker


def test_worker_job_wait_includes_image_timeout_and_busting_startup(tmp_path):
    control_path = tmp_path / "control.db"
    migrate(control_path, tmp_path / "jobs.db")
    worker = object.__new__(TelegramWorker)
    worker.control_db = connect(control_path)
    worker.settings = SimpleNamespace(llama_timeout_sec=90)
    worker.control_db.execute(
        "INSERT INTO module_settings(module_id,config_json,enabled) VALUES(?,?,1)",
        ("image_gen", json.dumps({"timeout_sec": 600, "max_retries": 0})),
    )
    worker.control_db.execute(
        "UPDATE busting_config SET config_json=? WHERE id=1",
        (json.dumps({
            "enabled": True,
            "profiles": [{
                "id": "image",
                "name": "Image generator",
                "modules": ["image_gen"],
                "start_script": "image.bat",
                "startup_timeout_sec": 180,
                "shutdown_timeout_sec": 20,
            }],
        }),),
    )
    worker.control_db.commit()
    try:
        assert worker._job_wait_timeout_sec([JobStep(module="image_gen")]) == 835
    finally:
        worker.control_db.close()


@pytest.mark.asyncio
async def test_worker_fetches_telegram_identity_before_polling():
    worker = object.__new__(TelegramWorker)
    worker.bot_username = None
    worker.bot_user_id = None
    worker.bot_id = "worker-1"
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

    async def ignore_lifecycle(field):
        return None

    async def wait_for_shutdown():
        await asyncio.sleep(60)

    worker._send_lifecycle_message = ignore_lifecycle
    worker._watch_shutdown_request = wait_for_shutdown
    await worker.run()


@pytest.mark.asyncio
async def test_worker_answers_as_html_reply_to_the_original_message():
    worker = object.__new__(TelegramWorker)
    calls = []

    async def answer(text, **kwargs):
        calls.append((text, kwargs))

    message = SimpleNamespace(message_id=77, answer=answer)
    await worker._send_answer(message, "Use **bold** and *italic*. <script>")

    assert calls[0][0] == "Use <b>bold</b> and <i>italic</i>. &lt;script&gt;"
    assert calls[0][1]["parse_mode"] == "HTML"
    assert calls[0][1]["reply_parameters"].message_id == 77
    assert calls[0][1]["reply_parameters"].allow_sending_without_reply is True


@pytest.mark.asyncio
async def test_worker_sends_configured_lifecycle_notification(tmp_path):
    worker = object.__new__(TelegramWorker)
    worker.bot_id = "worker-1"
    worker.control_db = connect(tmp_path / "control.db")
    worker.control_db.execute(
        """CREATE TABLE bots(
        bot_id TEXT PRIMARY KEY, status_chat_id INTEGER NOT NULL,
        startup_message TEXT NOT NULL, shutdown_message TEXT NOT NULL
        )"""
    )
    worker.control_db.execute(
        "INSERT INTO bots VALUES('worker-1',42,'Bot is active','Bot is stopping')"
    )
    worker.control_db.commit()
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            sent.append((chat_id, text, kwargs))

    worker.bot = FakeBot()
    try:
        await worker._send_lifecycle_message("startup_message")
        await worker._send_lifecycle_message("shutdown_message")
        assert [item[:2] for item in sent] == [(42, "Bot is active"), (42, "Bot is stopping")]
    finally:
        worker.control_db.close()


@pytest.mark.asyncio
async def test_worker_expands_lifecycle_template_and_can_disable_reply_markup(tmp_path):
    worker = object.__new__(TelegramWorker)
    worker.bot_id = "worker-77"
    worker.bot_username = "sample_bot"
    worker.bot_name = "Sample Bot"
    worker.shutdown_reason = "planned restart"
    worker.control_db = connect(tmp_path / "control.db")
    migrate(tmp_path / "control.db", tmp_path / "jobs.db")
    worker.control_db.execute(
        """INSERT INTO bots(
        bot_id,token_enc,username,status_chat_id,startup_message,shutdown_message,reply_to_message
        ) VALUES(?,?,?,?,?,?,?)""",
        (
            "worker-77",
            "encrypted",
            "sample_bot",
            42,
            "{bot_name} @{username} {id} {bot_username} {bot_id} {timestamp} {time}",
            "{reason}",
            0,
        ),
    )
    worker.control_db.commit()
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            sent.append((chat_id, text, kwargs))

    worker.bot = FakeBot()
    message = SimpleNamespace(message_id=9)
    try:
        assert worker._reply_parameters(message) is None
        await worker._send_lifecycle_message("startup_message")
        await worker._send_lifecycle_message("shutdown_message")
        assert sent[0][0] == 42
        assert "Sample Bot @sample_bot worker-77 sample_bot worker-77" in sent[0][1]
        assert "{timestamp}" not in sent[0][1]
        assert sent[1][1] == "planned restart"
        assert all(call[2]["parse_mode"] == "HTML" for call in sent)
    finally:
        worker.control_db.close()


def test_worker_adds_optional_local_memory_retrieve_and_store_steps(tmp_path):
    worker = object.__new__(TelegramWorker)
    worker.control_db = connect(tmp_path / "control.db")
    worker.control_db.execute(
        "CREATE TABLE module_settings(module_id TEXT PRIMARY KEY,enabled INTEGER NOT NULL,config_json TEXT NOT NULL DEFAULT '{}')"
    )
    worker.control_db.execute(
        "INSERT INTO module_settings(module_id,enabled) VALUES('memory',1)"
    )
    worker.control_db.commit()
    steps = [JobStep(module="llm_main")]

    try:
        worker._add_memory_steps(steps, "What is my preferred language?")
        assert [(step.module, step.action) for step in steps] == [
            ("memory", "retrieve"),
            ("llm_main", "run"),
            ("memory", "store"),
        ]
        assert steps[0].params == {"query": "What is my preferred language?"}
        assert steps[2].params == {"query": "What is my preferred language?"}
    finally:
        worker.control_db.close()


def test_worker_adds_memory_summarization_only_when_enabled(tmp_path):
    worker = object.__new__(TelegramWorker)
    worker.control_db = connect(tmp_path / "control.db")
    worker.control_db.execute(
        "CREATE TABLE module_settings(module_id TEXT PRIMARY KEY,enabled INTEGER NOT NULL,config_json TEXT NOT NULL)"
    )
    worker.control_db.execute(
        "INSERT INTO module_settings VALUES('memory',1,'{\"provider\":\"builtin\",\"summarize_enabled\":true}')"
    )
    worker.control_db.commit()
    steps = [JobStep(module="llm_main")]

    try:
        worker._add_memory_steps(steps, "Remember this fact")
        assert [(step.module, step.action) for step in steps] == [
            ("memory", "retrieve"),
            ("llm_main", "run"),
            ("memory", "store"),
            ("memory", "summarize"),
        ]
    finally:
        worker.control_db.close()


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


def test_bot_triggers_match_only_at_message_start_and_keep_remaining_context():
    triggers = validate_bot_triggers([
        {"trigger": "нарисуй", "module": "image_gen"},
        {"trigger": "поиск", "module": "web_research"},
    ])

    assert match_bot_trigger("НАРИСУЙ: красный воздушный шар", triggers) == (
        "image_gen",
        "красный воздушный шар",
    )
    assert match_bot_trigger("поисковик на столе", triggers) is None
    assert match_bot_trigger("выполни поиск погоды в Риге", triggers) is None
    with pytest.raises(ValueError):
        validate_bot_triggers([
            {"trigger": "go", "module": "tts"},
            {"trigger": "GO", "module": "image_gen"},
        ])


@pytest.mark.asyncio
async def test_worker_help_lists_current_commands_and_bot_triggers(tmp_path):
    control_path = tmp_path / "control.db"
    migrate(control_path, tmp_path / "jobs.db")
    worker = object.__new__(TelegramWorker)
    worker.bot_id = "worker-1"
    worker.bot_username = "sample_worker"
    worker.bot_user_id = 123
    worker.control_db = connect(control_path)
    worker.control_db.execute(
        "INSERT INTO bots(bot_id,token_enc,username,triggers_json) VALUES(?,?,?,?)",
        (
            "worker-1",
            "encrypted",
            "sample_worker",
            '[{"trigger":"нарисуй","module":"image_gen"}]',
        ),
    )
    worker.control_db.commit()
    sent = []

    async def send_answer(_message, text):
        sent.append(text)

    worker._send_answer = send_answer
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=42),
        chat=SimpleNamespace(type=ChatType.PRIVATE),
        text="/help",
    )
    try:
        await worker.help(message)
        assert len(sent) == 1
        assert "/image <описание>" in sent[0]
        assert "нарисуй <контекст>" in sent[0]
        assert "image_gen сейчас выключен" in sent[0]
    finally:
        worker.control_db.close()


@pytest.mark.asyncio
async def test_group_trigger_routes_to_its_module_and_forwards_only_following_context(tmp_path):
    worker = object.__new__(TelegramWorker)
    worker.bot_username = "sample_worker"
    worker.bot_user_id = 123
    worker.bot_id = "worker-1"
    control_path = tmp_path / "control.db"
    migrate(control_path, tmp_path / "jobs.db")
    worker.control_db = connect(control_path)
    worker.control_db.execute(
        """INSERT INTO bots(bot_id,token_enc,username,triggers_json)
        VALUES(?,?,?,?)""",
        (
            "worker-1",
            "encrypted",
            "sample_worker",
            '[{"trigger":"нарисуй","module":"image_gen"}]',
        ),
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
            assert kwargs["mentioned"] is True
            return AccessDecision(True, "allowed_user")

    async def sync_membership(*args):
        return None

    async def submit(message, user_id, steps):
        submitted.append((user_id, steps))
        return "response"

    worker._acl = lambda: FakeACL()
    worker._sync_membership = sync_membership
    worker._submit_and_reply = submit
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=42, username="person", full_name="Person"),
        chat=SimpleNamespace(id=-100, type=ChatType.GROUP),
        text="Нарисуй: уютную библиотеку @sample_worker",
        reply_to_message=None,
    )

    try:
        await worker.on_text(message)
        assert submitted[0][0] == 42
        assert [step.module for step in submitted[0][1]] == ["llm_main", "image_gen"]
        assert submitted[0][1][0].params["prompt"] == "уютную библиотеку"
        assert submitted[0][1][1].module == "image_gen"
    finally:
        worker.state_db.close()
        worker.control_db.close()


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
    worker.bot_id = "worker-1"
    worker.jobs_db = connect(tmp_path / "jobs.db")
    worker.jobs_db.execute(
        """CREATE TABLE memory_entries(
        id INTEGER PRIMARY KEY,bot_id TEXT,user_id INTEGER,chat_id INTEGER,
        query TEXT,answer TEXT
        )"""
    )
    worker.jobs_db.execute(
        """CREATE TABLE memory_summaries(
        bot_id TEXT,user_id INTEGER,chat_id INTEGER,summary TEXT,last_entry_id INTEGER,
        PRIMARY KEY(bot_id,user_id,chat_id)
        )"""
    )
    worker.jobs_db.executemany(
        "INSERT INTO memory_entries(bot_id,user_id,chat_id,query,answer) VALUES(?,?,?,?,?)",
        [
            ("worker-1", 42, 10, "favorite color", "blue"),
            ("worker-1", 99, 10, "favorite color", "red"),
        ],
    )
    worker.jobs_db.commit()
    worker._conversation_locks = {}
    worker._save_conversation_turn(10, 42, "first", "answer")
    worker._save_conversation_turn(20, 42, "second", "answer")
    worker._save_conversation_turn(10, 99, "other user", "private answer")

    replies = []

    async def answer(text, **kwargs):
        replies.append(text)

    message = SimpleNamespace(
        message_id=15,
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
        assert worker.jobs_db.execute(
            "SELECT COUNT(*) FROM memory_entries WHERE user_id=42"
        ).fetchone()[0] == 0
        assert worker.jobs_db.execute(
            "SELECT COUNT(*) FROM memory_entries WHERE user_id=99"
        ).fetchone()[0] == 1
        assert "удалена" in replies[0]
    finally:
        worker.jobs_db.close()
        worker.state_db.close()
