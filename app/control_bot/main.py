from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
from pathlib import Path

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.config import Settings
from app.db import bump_config_version, connect, migrate
from app.security import SecretBox, mask_secret

logger = logging.getLogger(__name__)


class EndpointWizard(StatesGroup):
    slot = State()
    host = State()
    port = State()
    model = State()
    api_key = State()


class BotWizard(StatesGroup):
    token = State()


class BotPromptWizard(StatesGroup):
    prompt = State()


class ACLWizard(StatesGroup):
    user_id = State()


class MCPWizard(StatesGroup):
    server_id = State()
    name = State()
    location = State()
    env = State()
    headers = State()


class SearchWizard(StatesGroup):
    endpoint = State()
    api_key = State()


class MCPAccessWizard(StatesGroup):
    bot_id = State()
    allowlist = State()
    denylist = State()


class AdminWizard(StatesGroup):
    entry = State()


class PresetWizard(StatesGroup):
    name = State()


class ModuleWizard(StatesGroup):
    endpoint = State()
    api_key = State()
    config = State()


class MCPTestWizard(StatesGroup):
    bot_id = State()
    tool = State()
    arguments = State()


def menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Быстрый старт", callback_data="quick:start")],
        [InlineKeyboardButton(text="Рабочие боты", callback_data="menu:bots"),
         InlineKeyboardButton(text="AI-модель", callback_data="menu:endpoint")],
        [InlineKeyboardButton(text="Помощь", callback_data="menu:help"),
         InlineKeyboardButton(text="Дополнительно", callback_data="menu:advanced")],
        [InlineKeyboardButton(text="Состояние", callback_data="menu:health")],
    ])


def back() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Назад", callback_data="back"),
         InlineKeyboardButton(text="Отмена", callback_data="cancel")]
    ])


class ControlBot:
    def __init__(self, settings: Settings) -> None:
        if not settings.control_bot_token:
            raise RuntimeError("CONTROL_BOT_TOKEN must be configured")
        if not settings.master_key:
            raise RuntimeError("MASTER_KEY must be configured")
        self.settings = settings
        self.db = connect(settings.base_data_dir / "admin" / "control.db")
        self.secrets = SecretBox(settings.master_key)
        for owner_id in settings.control_owner_ids:
            self.db.execute(
                """INSERT INTO admin_users(user_id,role,can_edit_ai_keys,can_edit_endpoints,
                can_manage_mcp,can_manage_bots,can_edit_acl,can_view_logs,can_purge_artifacts,
                can_manage_admins) VALUES(?,'owner',1,1,1,1,1,1,1,1)
                ON CONFLICT(user_id) DO UPDATE SET role='owner'""",
                (owner_id,),
            )
        self.db.commit()
        self.bot = Bot(settings.control_bot_token)
        self.dp = Dispatcher()
        self.dp.message.register(self.start, CommandStart())
        self.dp.message.register(self.help, Command("help"))
        self.dp.callback_query.register(self.on_callback)
        self.dp.message.register(self.endpoint_host, EndpointWizard.host)
        self.dp.message.register(self.endpoint_port, EndpointWizard.port)
        self.dp.message.register(self.endpoint_model, EndpointWizard.model)
        self.dp.message.register(self.endpoint_key, EndpointWizard.api_key)
        self.dp.message.register(self.add_bot_token, BotWizard.token)
        self.dp.message.register(self.add_acl_entry, ACLWizard.user_id)
        self.dp.message.register(self.mcp_server_id, MCPWizard.server_id)
        self.dp.message.register(self.mcp_name, MCPWizard.name)
        self.dp.message.register(self.mcp_location, MCPWizard.location)
        self.dp.message.register(self.mcp_env, MCPWizard.env)
        self.dp.message.register(self.mcp_headers, MCPWizard.headers)
        self.dp.message.register(self.search_endpoint, SearchWizard.endpoint)
        self.dp.message.register(self.search_api_key, SearchWizard.api_key)
        self.dp.message.register(self.mcp_permission_bot, MCPAccessWizard.bot_id)
        self.dp.message.register(self.mcp_permission_allowlist, MCPAccessWizard.allowlist)
        self.dp.message.register(self.mcp_permission_denylist, MCPAccessWizard.denylist)
        self.dp.message.register(self.add_admin, AdminWizard.entry)
        self.dp.message.register(self.capture_preset, PresetWizard.name)
        self.dp.message.register(self.module_endpoint, ModuleWizard.endpoint)
        self.dp.message.register(self.module_api_key, ModuleWizard.api_key)
        self.dp.message.register(self.module_config, ModuleWizard.config)
        self.dp.message.register(self.mcp_test_bot, MCPTestWizard.bot_id)
        self.dp.message.register(self.mcp_test_tool, MCPTestWizard.tool)
        self.dp.message.register(self.mcp_test_arguments, MCPTestWizard.arguments)
        self.dp.message.register(self.set_bot_prompt, BotPromptWizard.prompt)
        self.dp.message.register(self.on_unmatched_text, F.text)
        self.processes: dict[str, subprocess.Popen[bytes]] = {}
        self.worker_logs: dict[str, object] = {}

    def authorized(self, user_id: int) -> bool:
        return self.db.execute(
            "SELECT 1 FROM admin_users WHERE user_id=?", (user_id,)
        ).fetchone() is not None

    def permitted(self, user_id: int, permission: str) -> bool:
        row = self.db.execute(
            "SELECT role, " + permission + " AS permitted FROM admin_users WHERE user_id=?",
            (user_id,),
        ).fetchone()
        return bool(row and (row["role"] == "owner" or row["permitted"]))

    async def start(self, message: Message, state: FSMContext) -> None:
        await state.clear()
        if not message.from_user or not self.authorized(message.from_user.id):
            await message.answer("Доступ запрещён.")
            return
        await message.answer("Панель управления", reply_markup=menu())

    @staticmethod
    def help_text() -> str:
        return (
            "Руководство по настройке\n\n"
            "1) Откройте «Быстрый старт».\n"
            "2) Настройте AI-модель. Для локального llama.cpp обычно нужны адрес "
            "http://127.0.0.1, порт 9912, имя модели из конфигурации сервера и ключ «-», "
            "если сервер не требует ключа.\n"
            "3) Добавьте отдельного Telegram-бота в «Рабочие боты». Его токен выдаёт "
            "@BotFather; бот проверит токен через Telegram и сохранит его зашифрованным.\n"
            "4) Разрешите свой Telegram user ID в ACL. Без этого рабочий бот не отвечает "
            "(политика по умолчанию — deny).\n\n"
            "«AI-модель» меняет адрес/ключ inference endpoint. «Дополнительно» содержит "
            "MCP, поиск, модули, ACL, пресеты и администраторов. Для каждого рабочего "
            "бота можно отдельно задать system prompt в меню «Рабочие боты».\n"
            "Секреты вводите только в личном чате с управляющим ботом. Команда /start "
            "открывает меню, /help повторно показывает это руководство."
        )

    async def help(self, message: Message) -> None:
        if not message.from_user or not self.authorized(message.from_user.id):
            await message.answer("Доступ запрещён.")
            return
        await message.answer(self.help_text(), reply_markup=menu())

    async def show_quick_start(self, callback: CallbackQuery) -> None:
        owner_id = callback.from_user.id
        endpoint = self.db.execute(
            "SELECT enabled,host,port,model_name FROM ai_endpoints WHERE slot='llm_main'"
        ).fetchone()
        bot_count = self.db.execute(
            "SELECT COUNT(*) AS count FROM bots WHERE enabled=1"
        ).fetchone()["count"]
        blocked = self.db.execute(
            "SELECT 1 FROM blocked_users WHERE user_id=?", (owner_id,)
        ).fetchone()
        allowed = self.db.execute(
            "SELECT 1 FROM allowed_users WHERE user_id=?", (owner_id,)
        ).fetchone()
        if blocked:
            acl_status = "заблокирован (сначала снимите блокировку в ACL)"
        elif allowed:
            acl_status = "разрешён"
        else:
            acl_status = "нет персонального разрешения (доступ из доверенной группы тоже возможен)"
        endpoint_status = (
            f"включён ({endpoint['host']}:{endpoint['port']}, модель {endpoint['model_name']})"
            if endpoint and endpoint["enabled"]
            else "не настроен"
        )
        text = (
            "Быстрый старт — пройдите шаги по порядку:\n\n"
            f"1. AI-модель: {endpoint_status}\n"
            f"2. Рабочие Telegram-боты: {bot_count} включено\n"
            f"3. Доступ для вашего аккаунта: {acl_status}\n\n"
            "Нажмите нужный шаг. Не меняйте адреса и ключи, если используете локальный "
            "llama.cpp и он уже отвечает."
        )
        buttons = [
            [InlineKeyboardButton(text="1. Настроить AI-модель", callback_data="menu:endpoint")],
            [InlineKeyboardButton(text="2. Добавить рабочего бота", callback_data="bot:add")],
        ]
        if not blocked:
            buttons.append([
                InlineKeyboardButton(text="3. Разрешить мой аккаунт", callback_data="quick:allow_me")
            ])
        buttons.extend([
            [InlineKeyboardButton(text="Руководство", callback_data="menu:help")],
            [InlineKeyboardButton(text="В главное меню", callback_data="back")],
        ])
        if callback.message:
            await callback.message.edit_text(
                text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
            )

    async def show_advanced(self, callback: CallbackQuery) -> None:
        if callback.message:
            await callback.message.edit_text(
                "Дополнительные настройки\n\n"
                "Они нужны только для расширенных сценариев. Для обычной работы достаточно "
                "«Быстрого старта», AI endpoint, одного рабочего бота и разрешения в ACL.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Дополнительные AI endpoints", callback_data="endpoint:slots")],
                    [InlineKeyboardButton(text="ACL", callback_data="menu:acl"),
                     InlineKeyboardButton(text="MCP", callback_data="menu:mcp")],
                    [InlineKeyboardButton(text="Резервный поиск", callback_data="menu:search"),
                     InlineKeyboardButton(text="Модули", callback_data="menu:modules")],
                    [InlineKeyboardButton(text="Пресеты", callback_data="menu:presets"),
                     InlineKeyboardButton(text="Администраторы", callback_data="menu:admins")],
                    [InlineKeyboardButton(text="Очистить артефакты", callback_data="menu:artifacts")],
                    [InlineKeyboardButton(text="Назад", callback_data="back")],
                ]),
            )

    async def on_unmatched_text(self, message: Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        command = text.split(maxsplit=1)[0].split("@", 1)[0].casefold() if text else ""
        if command == "/start":
            await self.start(message, state)
        elif not message.from_user or not self.authorized(message.from_user.id):
            await message.answer("Доступ запрещён.")
        else:
            await message.answer("Команда не распознана. Откройте панель командой /start.", reply_markup=menu())

    async def on_callback(self, callback: CallbackQuery, state: FSMContext) -> None:
        if not callback.from_user or not self.authorized(callback.from_user.id):
            await callback.answer("Доступ запрещён", show_alert=True)
            return
        data = callback.data or ""
        if data in {"cancel", "back"}:
            await state.clear()
            if callback.message:
                await callback.message.edit_text("Панель управления", reply_markup=menu())
        elif data == "quick:start":
            await state.clear()
            await self.show_quick_start(callback)
        elif data == "menu:help":
            await state.clear()
            if callback.message:
                await callback.message.edit_text(
                    self.help_text(),
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="Быстрый старт", callback_data="quick:start")],
                        [InlineKeyboardButton(text="Назад", callback_data="back")],
                    ]),
                )
        elif data == "menu:advanced":
            await state.clear()
            await self.show_advanced(callback)
        elif data == "quick:allow_me":
            if not self.permitted(callback.from_user.id, "can_edit_acl"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            blocked = self.db.execute(
                "SELECT 1 FROM blocked_users WHERE user_id=?", (callback.from_user.id,)
            ).fetchone()
            if blocked:
                await callback.answer(
                    "Ваш аккаунт заблокирован. Снимите блокировку в ACL прежде чем разрешать доступ.",
                    show_alert=True,
                )
                return
            already_allowed = self.db.execute(
                "SELECT 1 FROM allowed_users WHERE user_id=?", (callback.from_user.id,)
            ).fetchone()
            if not already_allowed:
                self.db.execute(
                    "INSERT INTO allowed_users(user_id) VALUES(?)",
                    (callback.from_user.id,),
                )
                bump_config_version(self.db)
                self.db.commit()
            await self.show_quick_start(callback)
        elif data == "menu:endpoint":
            if not self.permitted(callback.from_user.id, "can_edit_endpoints") or not self.permitted(
                callback.from_user.id, "can_edit_ai_keys"
            ):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await state.update_data(endpoint_slot="llm_main")
            await state.set_state(EndpointWizard.host)
            if callback.message:
                await callback.message.edit_text(
                    "Настройка основной AI-модели.\n\n"
                    "Введите адрес сервера БЕЗ порта. Локальный llama.cpp: "
                    "http://127.0.0.1\n"
                    "Удалённый сервер: https://ваш-домен.example\n"
                    "Порт и путь API задаются отдельно; для llama.cpp обычно порт 9912, "
                    "путь /v1 добавится автоматически.",
                    reply_markup=back(),
                )
        elif data == "endpoint:slots":
            if not self.permitted(callback.from_user.id, "can_edit_endpoints") or not self.permitted(
                callback.from_user.id, "can_edit_ai_keys"
            ):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            if callback.message:
                await callback.message.edit_text(
                    "Дополнительные AI endpoints нужны только для резервной модели или отдельного "
                    "LLM для памяти. Для обычной настройки выберите «AI-модель».",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text=slot, callback_data=f"endpoint:slot:{slot}")]
                        for slot in ("llm_fallback", "memory_llm")
                    ] + [[InlineKeyboardButton(text="Назад", callback_data="menu:advanced")]]),
                )
        elif data.startswith("endpoint:slot:"):
            if not self.permitted(callback.from_user.id, "can_edit_endpoints") or not self.permitted(
                callback.from_user.id, "can_edit_ai_keys"
            ):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            slot = data.rsplit(":", 1)[1]
            if slot not in {"llm_main", "llm_fallback", "memory_llm"}:
                await callback.answer("Неизвестный endpoint slot", show_alert=True)
                return
            await state.update_data(endpoint_slot=slot)
            await state.set_state(EndpointWizard.host)
            if callback.message:
                await callback.message.edit_text(
                    "Введите адрес сервера БЕЗ порта, например http://127.0.0.1. "
                    "Порт и путь /v1 задаются отдельно.",
                    reply_markup=back(),
                )
        elif data == "menu:bots":
            if not self.permitted(callback.from_user.id, "can_manage_bots"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await self.show_bots(callback)
        elif data.startswith("bots:page:"):
            if not self.permitted(callback.from_user.id, "can_manage_bots"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await self.show_bots(callback, int(data.rsplit(":", 1)[1]))
        elif data == "bot:add":
            if not self.permitted(callback.from_user.id, "can_manage_bots"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await state.set_state(BotWizard.token)
            if callback.message:
                await callback.message.edit_text(
                    "Создайте отдельного бота через @BotFather и отправьте сюда его токен. "
                    "Бот проверит его в Telegram, затем сохранит зашифрованным. "
                    "Сообщение с токеном будет удалено; отправляйте токен только в личный чат "
                    "с управляющим ботом.",
                    reply_markup=back(),
                )
        elif data.startswith("bot:prompt:"):
            if not self.permitted(callback.from_user.id, "can_manage_bots"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            bot_id = data.rsplit(":", 1)[1]
            row = self.db.execute(
                "SELECT username,system_prompt FROM bots WHERE bot_id=?", (bot_id,)
            ).fetchone()
            if row is None:
                await callback.answer("Рабочий бот не найден", show_alert=True)
                return
            await state.update_data(prompt_bot_id=bot_id)
            await state.set_state(BotPromptWizard.prompt)
            if callback.message:
                prompt_status = "сейчас задан" if row["system_prompt"].strip() else "не задан"
                await callback.message.edit_text(
                    f"Настройка промта для @{row['username'] or bot_id} ({prompt_status}).\n\n"
                    "Отправьте system prompt: это постоянная инструкция для ответов этого бота "
                    "(например, роль, стиль и язык). Максимум 3500 символов. Отправьте '-' "
                    "чтобы очистить промт. Новое значение применяется к следующим запросам.",
                    reply_markup=back(),
                )
        elif data.startswith("bot:toggle:"):
            if not self.permitted(callback.from_user.id, "can_manage_bots"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            bot_id = data.rsplit(":", 1)[1]
            row = self.db.execute("SELECT enabled FROM bots WHERE bot_id=?", (bot_id,)).fetchone()
            if data.startswith("bot:toggle:confirm:") and row:
                action = "выключить" if row["enabled"] else "включить"
                if callback.message:
                    await callback.message.edit_text(
                        f"Подтвердите: {action} бота {bot_id}?",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(text="Подтвердить", callback_data=f"bot:toggle:yes:{bot_id}"),
                            InlineKeyboardButton(text="Отмена", callback_data="menu:bots"),
                        ]]),
                    )
            elif data.startswith("bot:toggle:yes:") and row:
                enabled = 0 if row["enabled"] else 1
                self.db.execute("UPDATE bots SET enabled=?,updated_at=CURRENT_TIMESTAMP WHERE bot_id=?", (enabled, bot_id))
                bump_config_version(self.db)
                self.db.commit()
                if enabled:
                    self._start_worker(bot_id)
                else:
                    self._stop_worker(bot_id)
                await self.on_callback_replace(callback, "Изменения сохранены.", menu())
        elif data == "menu:health":
            if not self.permitted(callback.from_user.id, "can_view_logs"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await self.show_health(callback)
        elif data == "menu:modules":
            if not self.permitted(callback.from_user.id, "can_edit_endpoints") or not self.permitted(
                callback.from_user.id, "can_edit_ai_keys"
            ):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await self.show_modules(callback)
        elif data.startswith("module:edit:"):
            if not self.permitted(callback.from_user.id, "can_edit_endpoints") or not self.permitted(
                callback.from_user.id, "can_edit_ai_keys"
            ):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            module_id = data.rsplit(":", 1)[1]
            if module_id not in {"memory", "media_docs", "stt", "image_gen", "tts"}:
                await callback.answer("Неизвестный модуль", show_alert=True)
                return
            await state.update_data(module_id=module_id)
            await state.set_state(ModuleWizard.endpoint)
            if callback.message:
                await callback.message.edit_text("Введите HTTP(S) adapter URL или '-' для выключения модуля.", reply_markup=back())
        elif data == "menu:mcp":
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await self.show_mcp(callback)
        elif data == "mcp:add":
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await state.set_state(MCPWizard.server_id)
            if callback.message:
                await callback.message.edit_text(
                    "Придумайте короткий уникальный ID латиницей, например local_search. "
                    "Это внутреннее имя сервера, пользователи его не видят.",
                    reply_markup=back(),
                )
        elif data.startswith("mcp:transport:"):
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            transport = data.rsplit(":", 1)[1]
            if transport not in {"stdio", "sse", "streamable_http"}:
                await callback.answer("Неизвестный транспорт", show_alert=True)
                return
            await state.update_data(transport=transport)
            await state.set_state(MCPWizard.location)
            if callback.message:
                label = (
                    "Введите команду запуска MCP-сервера. Для stdio используйте только "
                    "доверенную команду; изолируйте процесс и ограничьте его права."
                    if transport == "stdio"
                    else "Введите HTTP(S) endpoint MCP-сервера, включая путь, если он требуется."
                )
                await callback.message.edit_text(label, reply_markup=back())
        elif data.startswith("mcp:access:"):
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            server_id = data.rsplit(":", 1)[1]
            await state.update_data(permission_server_id=server_id)
            await state.set_state(MCPAccessWizard.bot_id)
            if callback.message:
                await callback.message.edit_text("Введите bot_id, которому назначить MCP-сервер.", reply_markup=back())
        elif data.startswith("mcp:test:") and data != "mcp:test:confirm":
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            server_id = data.rsplit(":", 1)[1]
            await state.update_data(test_server_id=server_id)
            await state.set_state(MCPTestWizard.bot_id)
            if callback.message:
                await callback.message.edit_text("Введите bot_id для проверки разрешений.", reply_markup=back())
        elif data.startswith("mcp:toggle:"):
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            server_id = data.rsplit(":", 1)[1]
            row = self.db.execute(
                "SELECT enabled FROM mcp_servers WHERE server_id=?", (server_id,)
            ).fetchone()
            if row is None:
                await callback.answer("MCP-сервер не найден", show_alert=True)
                return
            if data.startswith("mcp:toggle:confirm:"):
                action = "выключить" if row["enabled"] else "включить"
                if callback.message:
                    await callback.message.edit_text(
                        f"Подтвердите: {action} MCP-сервер {server_id}?",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(text="Подтвердить", callback_data=f"mcp:toggle:yes:{server_id}"),
                            InlineKeyboardButton(text="Отмена", callback_data="menu:mcp"),
                        ]]),
                    )
            elif data.startswith("mcp:toggle:yes:"):
                try:
                    async with httpx.AsyncClient(timeout=10) as client:
                        response = await client.patch(
                            f"{self.settings.broker_url}/admin/mcp/{server_id}",
                            json={"enabled": not bool(row["enabled"])},
                            headers={"Authorization": f"Bearer {self.settings.broker_admin_token}"},
                        )
                        response.raise_for_status()
                    await self.show_mcp(callback)
                except httpx.HTTPError:
                    await callback.answer("Не удалось изменить состояние MCP-сервера", show_alert=True)
                    return
        elif data.startswith("mcp:page:"):
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await self.show_mcp(callback, int(data.rsplit(":", 1)[1]))
        elif data.startswith("mcp:scan:"):
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            server_id = data.rsplit(":", 1)[1]
            headers = {"Authorization": f"Bearer {self.settings.broker_admin_token}"}
            try:
                async with httpx.AsyncClient(timeout=120) as client:
                    response = await client.post(
                        f"{self.settings.broker_url}/admin/mcp/{server_id}/tools/scan",
                        headers=headers,
                    )
                    response.raise_for_status()
                count = len(response.json().get("tools", []))
                await callback.answer(f"Схема обновлена: {count} tools", show_alert=True)
                return
            except httpx.HTTPError:
                await callback.answer("Не удалось получить tools/list", show_alert=True)
                return
        elif data.startswith("mcp:delete:"):
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            server_id = data.rsplit(":", 1)[1]
            if data.startswith("mcp:delete:confirm:"):
                await state.update_data(delete_mcp_server=server_id)
                if callback.message:
                    await callback.message.edit_text(
                        f"Удалить MCP-сервер «{server_id}»?",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(text="Подтвердить удаление", callback_data=f"mcp:delete:yes:{server_id}"),
                            InlineKeyboardButton(text="Отмена", callback_data="menu:mcp"),
                        ]]),
                    )
            elif data.startswith("mcp:delete:yes:"):
                try:
                    async with httpx.AsyncClient(timeout=120) as client:
                        response = await client.delete(
                            f"{self.settings.broker_url}/admin/mcp/{server_id}",
                            headers={"Authorization": f"Bearer {self.settings.broker_admin_token}"},
                        )
                        response.raise_for_status()
                    await state.clear()
                    await self.show_mcp(callback)
                except httpx.HTTPError:
                    await callback.answer("Удаление MCP-сервера не выполнено", show_alert=True)
                    return
        elif data == "menu:search":
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            if callback.message:
                await callback.message.edit_text(
                    "По умолчанию команда /search использует DuckDuckGo MCP. "
                    "Этот экран настраивает дополнительный поисковый адаптер для jobs, "
                    "которые явно используют модуль mcp_search.\n\nВыберите провайдера:",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=engine, callback_data=f"search:engine:{engine}")]
                    for engine in ("searxng", "tavily", "brave", "duckduckgo", "custom_http")
                    ] + [[InlineKeyboardButton(text="Назад", callback_data="back")]]),
                )
        elif data.startswith("search:engine:"):
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            engine = data.rsplit(":", 1)[1]
            if engine not in {"searxng", "tavily", "brave", "duckduckgo", "custom_http"}:
                await callback.answer("Неизвестный поисковик", show_alert=True)
                return
            await state.update_data(search_engine=engine)
            await state.set_state(SearchWizard.endpoint)
            if callback.message:
                await callback.message.edit_text(
                    "Настройка поисковика: введите base URL/endpoint. Для локального SearXNG "
                    "укажите его адрес; для DuckDuckGo без собственного URL отправьте '-'. "
                    "Следующим шагом бот спросит API key, если он требуется провайдеру.",
                    reply_markup=back(),
                )
        elif data == "menu:presets":
            if not self.permitted(callback.from_user.id, "can_edit_endpoints") or not self.permitted(
                callback.from_user.id, "can_edit_ai_keys"
            ):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await self.show_presets(callback)
        elif data.startswith("preset:apply:"):
            if not self.permitted(callback.from_user.id, "can_edit_endpoints") or not self.permitted(
                callback.from_user.id, "can_edit_ai_keys"
            ):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            _, _, mode, preset_id = data.split(":", 3)
            try:
                async with httpx.AsyncClient(timeout=120) as client:
                    response = await client.post(
                        f"{self.settings.broker_url}/admin/presets/{preset_id}/apply",
                        params={"test_connection": str(mode == "test").lower()},
                        headers={"Authorization": f"Bearer {self.settings.broker_admin_token}"},
                    )
                    response.raise_for_status()
                await callback.answer("Пресет проверен и применён" if mode == "test" else "Пресет применён")
                return
            except httpx.HTTPError:
                await callback.answer(
                    "Пресет не применён. Можно повторить без проверки.",
                    show_alert=True,
                )
                return
        elif data == "preset:capture":
            if not self.permitted(callback.from_user.id, "can_edit_endpoints") or not self.permitted(
                callback.from_user.id, "can_edit_ai_keys"
            ):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await state.set_state(PresetWizard.name)
            if callback.message:
                await callback.message.edit_text("Введите ID/название пресета для текущего AI endpoint.", reply_markup=back())
        elif data == "menu:admins":
            if not self.permitted(callback.from_user.id, "can_manage_admins"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await self.show_admins(callback)
        elif data == "menu:artifacts":
            if not self.permitted(callback.from_user.id, "can_purge_artifacts"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            if callback.message:
                await callback.message.edit_text(
                    "Удалить артефакты, срок хранения которых истёк?",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="Очистить", callback_data="artifacts:purge"),
                        InlineKeyboardButton(text="Назад", callback_data="back"),
                    ]]),
                )
        elif data == "artifacts:purge":
            if not self.permitted(callback.from_user.id, "can_purge_artifacts"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.post(
                        f"{self.settings.broker_url}/admin/artifacts/purge",
                        headers={"Authorization": f"Bearer {self.settings.broker_admin_token}"},
                    )
                    response.raise_for_status()
                removed = response.json().get("removed", 0)
                await callback.answer(f"Удалено: {removed}")
                return
            except httpx.HTTPError:
                await callback.answer("Очистка недоступна", show_alert=True)
                return
        elif data == "admin:add":
            if not self.permitted(callback.from_user.id, "can_manage_admins"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            await state.set_state(AdminWizard.entry)
            if callback.message:
                await callback.message.edit_text(
                    "Введите JSON: {\"user_id\":123,\"role\":\"operator\",\"permissions\":{\"can_view_logs\":true}}",
                    reply_markup=back(),
                )
        elif data == "admin:save:confirm":
            if not self.permitted(callback.from_user.id, "can_manage_admins"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            admin_data = await state.get_data()
            user_id = admin_data.get("pending_admin_user_id")
            role = admin_data.get("pending_admin_role")
            flags = admin_data.get("pending_admin_flags")
            if not isinstance(user_id, int) or role not in {"owner", "admin", "operator"} or not isinstance(flags, dict):
                await callback.answer("Диалог прав истёк", show_alert=True)
                return
            self._save_admin(user_id, role, flags)
            await state.clear()
            if callback.message:
                await callback.message.edit_text("Права администратора сохранены.", reply_markup=menu())
        elif data.startswith("admin:delete:"):
            if not self.permitted(callback.from_user.id, "can_manage_admins"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            user_id = int(data.rsplit(":", 1)[1])
            row = self.db.execute(
                "SELECT role FROM admin_users WHERE user_id=?", (user_id,)
            ).fetchone()
            if row is None:
                await callback.answer("Администратор не найден")
                return
            if row["role"] == "owner":
                await callback.answer("Сначала переведите owner в другую роль.", show_alert=True)
                return
            if data.startswith("admin:delete:confirm:"):
                if callback.message:
                    await callback.message.edit_text(
                        f"Удалить admin-права пользователя {user_id}?",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                            InlineKeyboardButton(text="Подтвердить удаление", callback_data=f"admin:delete:yes:{user_id}"),
                            InlineKeyboardButton(text="Отмена", callback_data="menu:admins"),
                        ]]),
                    )
            elif data.startswith("admin:delete:yes:"):
                self.db.execute("DELETE FROM admin_users WHERE user_id=?", (user_id,))
                bump_config_version(self.db)
                self.db.commit()
                await self.show_admins(callback)
        elif data.startswith("endpoint:apply:"):
            if not self.permitted(callback.from_user.id, "can_edit_endpoints") or not self.permitted(
                callback.from_user.id, "can_edit_ai_keys"
            ):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            data_from_state = await state.get_data()
            endpoint = data_from_state.get("endpoint")
            endpoint_slot = data_from_state.get("endpoint_slot", "llm_main")
            if not endpoint:
                await callback.answer("Диалог endpoint истёк. Начните заново.", show_alert=True)
                return
            test_connection = data == "endpoint:apply:test"
            headers = {"Authorization": f"Bearer {self.settings.broker_admin_token}"}
            try:
                async with httpx.AsyncClient(timeout=120) as client:
                    response = await client.put(
                        f"{self.settings.broker_url}/admin/endpoints/{endpoint_slot}",
                        params={"test_connection": str(test_connection).lower()},
                        json=endpoint,
                        headers=headers,
                    )
                    response.raise_for_status()
            except httpx.HTTPError:
                await callback.answer(
                    "Тест соединения или сохранение не прошли. Можно выбрать «Сохранить без теста».",
                    show_alert=True,
                )
                return
            await state.clear()
            if callback.message:
                await callback.message.edit_text(
                    "Endpoint проверен и сохранён." if test_connection else "Endpoint сохранён без теста.",
                    reply_markup=menu(),
                )
        elif data == "menu:acl":
            if not self.permitted(callback.from_user.id, "can_edit_acl"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            if callback.message:
                await callback.message.edit_text(
                    "Управление ACL\n\n"
                    "ACL решает, кто может отправлять запросы рабочим ботам. "
                    "«Разрешённые пользователи» обычно достаточно для личного теста. "
                    "«Заблокированные пользователи» имеют приоритет над любым разрешением.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Заблокировать пользователя", callback_data="acl:add:blocked_users")],
                    [InlineKeyboardButton(text="Разрешить пользователя", callback_data="acl:add:allowed_users")],
                    [InlineKeyboardButton(text="Разрешить чат", callback_data="acl:add:allowed_chats")],
                    [InlineKeyboardButton(text="Доверенная группа", callback_data="acl:add:trusted_groups")],
                    [InlineKeyboardButton(text="Политика по умолчанию", callback_data="acl:policy")],
                    [InlineKeyboardButton(text="Назад", callback_data="back")],
                ]))
        elif data == "acl:policy":
            if not self.permitted(callback.from_user.id, "can_edit_acl"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            current = self.db.execute(
                "SELECT value FROM system_meta WHERE key='default_policy'"
            ).fetchone()
            policy = current["value"] if current else "deny"
            if callback.message:
                await callback.message.edit_text(
                    f"Текущая default policy: {policy}. Изменение требует подтверждения.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="Установить deny", callback_data="acl:policy:choose:deny"),
                         InlineKeyboardButton(text="Установить allow", callback_data="acl:policy:choose:allow")],
                        [InlineKeyboardButton(text="Назад", callback_data="menu:acl")],
                    ]),
                )
        elif data.startswith("acl:policy:choose:"):
            if not self.permitted(callback.from_user.id, "can_edit_acl"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            policy = data.rsplit(":", 1)[1]
            if policy not in {"allow", "deny"}:
                await callback.answer("Неизвестная политика", show_alert=True)
                return
            if callback.message:
                await callback.message.edit_text(
                    f"Подтвердите установку default policy '{policy}'.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="Подтвердить", callback_data=f"acl:policy:confirm:{policy}"),
                        InlineKeyboardButton(text="Отмена", callback_data="menu:acl"),
                    ]]),
                )
        elif data.startswith("acl:policy:confirm:"):
            if not self.permitted(callback.from_user.id, "can_edit_acl"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            policy = data.rsplit(":", 1)[1]
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.put(
                        f"{self.settings.broker_url}/admin/acl/default-policy",
                        json={"policy": policy},
                        headers={"Authorization": f"Bearer {self.settings.broker_admin_token}"},
                    )
                    response.raise_for_status()
            except httpx.HTTPError:
                await callback.answer("Не удалось изменить ACL policy", show_alert=True)
                return
            if callback.message:
                await callback.message.edit_text(f"default policy: {policy}", reply_markup=menu())
        elif data.startswith("acl:add:"):
            if not self.permitted(callback.from_user.id, "can_edit_acl"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            entry_type = data.rsplit(":", 1)[1]
            if entry_type not in {"blocked_users", "allowed_users", "allowed_chats", "trusted_groups"}:
                await callback.answer("Неизвестный тип ACL", show_alert=True)
                return
            await state.update_data(acl_entry_type=entry_type)
            await state.set_state(ACLWizard.user_id)
            if callback.message:
                id_label = "user_id" if entry_type in {"blocked_users", "allowed_users"} else "chat_id"
                explanation = {
                    "blocked_users": "Блокировка имеет приоритет над любыми разрешениями.",
                    "allowed_users": "Пользователь сможет обращаться к рабочим ботам в личных чатах и группах.",
                    "allowed_chats": "Чату будет разрешён доступ; режим ответа настраивается отдельно через API.",
                    "trusted_groups": "Доступ будет выдаваться по кэшу членства; добавьте бота в группу и разрешите ему получать chat_member updates.",
                }[entry_type]
                await callback.message.edit_text(
                    f"{explanation}\n\nОтправьте числовой {id_label}. "
                    "Для группы ID обычно отрицательный; ID пользователя можно узнать у бота-информатора.",
                    reply_markup=back(),
                )
        elif data == "acl:confirm":
            if not self.permitted(callback.from_user.id, "can_edit_acl"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            data_from_state = await state.get_data()
            entry_type = data_from_state.get("acl_entry_type")
            entry_id = data_from_state.get("acl_entry_id")
            if entry_type not in {"blocked_users", "allowed_users", "allowed_chats", "trusted_groups"} or entry_id is None:
                await callback.answer("Диалог ACL истёк", show_alert=True)
                return
            self._insert_acl(entry_type, int(entry_id))
            await state.clear()
            if callback.message:
                await callback.message.edit_text("Правило ACL сохранено.", reply_markup=menu())
        elif data == "mcp:test:confirm":
            if not self.permitted(callback.from_user.id, "can_manage_mcp"):
                await callback.answer("Недостаточно прав", show_alert=True)
                return
            test_data = await state.get_data()
            payload = {
                "bot_id": test_data.get("test_bot_id", ""),
                "tool": test_data.get("test_tool", ""),
                "arguments": test_data.get("test_arguments", {}),
            }
            server_id = test_data.get("test_server_id", "")
            try:
                async with httpx.AsyncClient(timeout=60) as client:
                    response = await client.post(
                        f"{self.settings.broker_url}/admin/mcp/{server_id}/tools/test",
                        json=payload,
                        headers={"Authorization": f"Bearer {self.settings.broker_admin_token}"},
                    )
                    response.raise_for_status()
                result = response.json().get("result", "")
                await state.clear()
                if callback.message:
                    await callback.message.edit_text(
                        f"Результат теста:\n{str(result)[:3000]}",
                        reply_markup=menu(),
                    )
            except httpx.HTTPError:
                await callback.answer("Вызов MCP tool не выполнен", show_alert=True)
                return
        await callback.answer()

    async def on_callback_replace(self, callback: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup) -> None:
        if callback.message:
            await callback.message.edit_text(text, reply_markup=keyboard)

    async def show_health(self, callback: CallbackQuery) -> None:
        headers = {"Authorization": f"Bearer {self.settings.broker_admin_token}"}
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                response = await client.get(f"{self.settings.broker_url}/health", headers=headers)
                response.raise_for_status()
                health = response.json()
            text = f"Broker: {health['status']}\nConfig version: {health['config_version']}\nModules: {health['modules']}"
        except httpx.HTTPError:
            text = "Broker недоступен. Проверьте локальный сервис."
        if callback.message:
            await callback.message.edit_text(text, reply_markup=back())

    async def show_modules(self, callback: CallbackQuery) -> None:
        rows = self.db.execute(
            "SELECT module_id,endpoint,enabled FROM module_settings ORDER BY module_id"
        ).fetchall()
        configured = {row["module_id"]: row for row in rows}
        modules = ("memory", "media_docs", "stt", "image_gen", "tts")
        buttons = [[InlineKeyboardButton(
            text=f"{module} — {'вкл' if configured.get(module) and configured[module]['enabled'] else 'выкл'}",
            callback_data=f"module:edit:{module}",
        )] for module in modules]
        buttons.append([InlineKeyboardButton(text="Назад", callback_data="back")])
        if callback.message:
            await callback.message.edit_text(
                "Дополнительные адаптеры (STT, TTS, OCR/документы, память и генерация изображений). "
                "Если модуль не нужен, оставьте его выключенным. URL должен вести на сервис, "
                "совместимый с его HTTP-контрактом из README.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            )

    async def show_mcp(self, callback: CallbackQuery) -> None:
        await self.show_mcp_page(callback, 0)

    async def show_mcp_page(self, callback: CallbackQuery, page: int) -> None:
        page = max(0, page)
        total = self.db.execute("SELECT COUNT(*) AS count FROM mcp_servers").fetchone()["count"]
        rows = self.db.execute(
            "SELECT server_id,name,enabled FROM mcp_servers ORDER BY name LIMIT 8 OFFSET ?",
            (page * 8,),
        ).fetchall()
        buttons = [[InlineKeyboardButton(text="Добавить / изменить MCP", callback_data="mcp:add")]]
        for row in rows:
            buttons.append([
                InlineKeyboardButton(
                    text=f"{row['name']} ({'вкл' if row['enabled'] else 'выкл'})",
                    callback_data=f"mcp:scan:{row['server_id']}",
                ),
                InlineKeyboardButton(text="Вкл/выкл", callback_data=f"mcp:toggle:confirm:{row['server_id']}"),
                InlineKeyboardButton(text="Доступ", callback_data=f"mcp:access:{row['server_id']}"),
                InlineKeyboardButton(text="Тест tool", callback_data=f"mcp:test:{row['server_id']}"),
                InlineKeyboardButton(text="Удалить", callback_data=f"mcp:delete:confirm:{row['server_id']}"),
            ])
        navigation = []
        if page > 0:
            navigation.append(InlineKeyboardButton(text="Назад", callback_data=f"mcp:page:{page - 1}"))
        if (page + 1) * 8 < total:
            navigation.append(InlineKeyboardButton(text="Далее", callback_data=f"mcp:page:{page + 1}"))
        if navigation:
            buttons.append(navigation)
        buttons.append([InlineKeyboardButton(text="Назад", callback_data="back")])
        if callback.message:
            await callback.message.edit_text(
                "MCP подключает дополнительные инструменты и источники данных. "
                "Сначала добавьте сервер, затем отсканируйте tools и отдельно выдайте доступ "
                "конкретному рабочему боту.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            )

    async def show_bots(self, callback: CallbackQuery, page: int = 0) -> None:
        page = max(0, page)
        total = self.db.execute("SELECT COUNT(*) AS count FROM bots").fetchone()["count"]
        bots = self.db.execute(
            "SELECT bot_id,username,enabled,system_prompt FROM bots ORDER BY bot_id LIMIT 8 OFFSET ?",
            (page * 8,),
        ).fetchall()
        buttons = [[InlineKeyboardButton(text="Добавить бота", callback_data="bot:add")]]
        for row in bots:
            buttons.append([
                InlineKeyboardButton(
                    text=f"{row['username'] or row['bot_id']} — {'вкл' if row['enabled'] else 'выкл'}",
                    callback_data=f"bot:toggle:confirm:{row['bot_id']}",
                ),
                InlineKeyboardButton(
                    text="Промт: задан" if row["system_prompt"].strip() else "Задать промт",
                    callback_data=f"bot:prompt:{row['bot_id']}",
                ),
            ])
        navigation = []
        if page > 0:
            navigation.append(InlineKeyboardButton(text="Назад", callback_data=f"bots:page:{page - 1}"))
        if (page + 1) * 8 < total:
            navigation.append(InlineKeyboardButton(text="Далее", callback_data=f"bots:page:{page + 1}"))
        if navigation:
            buttons.append(navigation)
        buttons.append([InlineKeyboardButton(text="В главное меню", callback_data="back")])
        if callback.message:
            await callback.message.edit_text(
                "Рабочие боты принимают запросы пользователей; управляющий бот ими не является. "
                "Добавьте токен отдельного бота, затем разрешите свой user ID в ACL. "
                "Нажмите на существующего бота, чтобы включить или выключить его.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            )

    async def show_presets(self, callback: CallbackQuery) -> None:
        rows = self.db.execute(
            "SELECT preset_id,name FROM ai_endpoint_presets ORDER BY name"
        ).fetchall()
        buttons = [[
            InlineKeyboardButton(text=f"{row['name']} — проверить", callback_data=f"preset:apply:test:{row['preset_id']}"),
            InlineKeyboardButton(text="Без теста", callback_data=f"preset:apply:save:{row['preset_id']}"),
        ] for row in rows]
        buttons.append([InlineKeyboardButton(text="Сохранить текущий endpoint", callback_data="preset:capture")])
        buttons.append([InlineKeyboardButton(text="Назад", callback_data="back")])
        if callback.message:
            await callback.message.edit_text(
                "Пресеты сохраняют настройки AI endpoint для быстрого переключения. "
                "«Проверить» сначала тестирует связь; «Без теста» подходит для подготовки "
                "конфигурации, когда сервер временно выключен.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
            )

    async def show_admins(self, callback: CallbackQuery) -> None:
        rows = self.db.execute(
            "SELECT user_id,role FROM admin_users ORDER BY user_id LIMIT 20"
        ).fetchall()
        buttons = [[InlineKeyboardButton(text="Добавить / изменить", callback_data="admin:add")]]
        for row in rows:
            buttons.append([
                InlineKeyboardButton(text=f"{row['user_id']} — {row['role']}", callback_data="admin:add"),
                InlineKeyboardButton(text="Удалить", callback_data=f"admin:delete:confirm:{row['user_id']}"),
            ])
        buttons.append([InlineKeyboardButton(text="Назад", callback_data="back")])
        if callback.message:
            await callback.message.edit_text("Администраторы и granular permissions:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

    async def endpoint_host(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not (
            self.permitted(message.from_user.id, "can_edit_endpoints")
            and self.permitted(message.from_user.id, "can_edit_ai_keys")
        ):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        host = (message.text or "").strip()
        if not host or any(char.isspace() for char in host):
            await message.answer("Некорректный host. Попробуйте ещё раз.", reply_markup=back())
            return
        await state.update_data(host=host)
        await state.set_state(EndpointWizard.port)
        await message.answer(
            "Введите порт числом от 1 до 65535. Для локального llama.cpp обычно "
            "9912. Не добавляйте порт в адрес из предыдущего шага."
        )

    async def endpoint_port(self, message: Message, state: FSMContext) -> None:
        try:
            port = int(message.text or "")
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            await message.answer("Порт должен быть числом от 1 до 65535.")
            return
        await state.update_data(port=port)
        await state.set_state(EndpointWizard.model)
        await message.answer(
            "Введите имя модели, которое принимает ваш сервер OpenAI-совместимого API. "
            "Для llama.cpp это обычно имя из параметра --alias; если alias не задан, "
            "укажите значение, которое сервер ожидает в поле model."
        )

    async def endpoint_model(self, message: Message, state: FSMContext) -> None:
        model = (message.text or "").strip()
        if not model:
            await message.answer("Имя модели не может быть пустым.")
            return
        await state.update_data(model=model)
        await state.set_state(EndpointWizard.api_key)
        await message.answer(
            "Введите API key для этого AI-сервера. Для локального llama.cpp без "
            "авторизации отправьте дефис (-). Введённое сообщение будет удалено, "
            "ключ сохранится зашифрованным и в меню будет показана только маска."
        )

    async def endpoint_key(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not (
            self.permitted(message.from_user.id, "can_edit_endpoints")
            and self.permitted(message.from_user.id, "can_edit_ai_keys")
        ):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        data = await state.get_data()
        from app.models import EndpointConfig

        key = (message.text or "").strip()
        try:
            await message.delete()
        except TelegramAPIError:
            logger.info("Could not remove the incoming endpoint key message")
        key = "" if key == "-" else key
        host = data["host"]
        if "://" in host:
            scheme, host = host.split("://", 1)
            host = f"{scheme}://{host}"
        else:
            host = f"http://{host}"
        endpoint = EndpointConfig(
            host=host, port=data["port"], model_name=data["model"], api_key=key,
            base_path="/v1", timeout_sec=90,
        )
        data["endpoint_slot"] = data.get("endpoint_slot", "llm_main")
        await state.update_data(endpoint=endpoint.model_dump(), endpoint_slot=data["endpoint_slot"])
        await message.answer(
            f"Ключ: {mask_secret(key)}. Проверить соединение перед применением? "
            "Проверка отправит запрос к адресу и модели выше. Если сервер ещё не запущен, "
            "можно сохранить без теста.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Проверить и сохранить", callback_data="endpoint:apply:test"),
                InlineKeyboardButton(text="Сохранить без теста", callback_data="endpoint:apply:save"),
            ], [InlineKeyboardButton(text="Отмена", callback_data="cancel")]]),
        )

    async def mcp_server_id(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_manage_mcp"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        server_id = (message.text or "").strip()
        if not server_id or len(server_id) > 30 or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for char in server_id):
            await message.answer("ID может содержать только буквы, цифры, точку, дефис и подчёркивание.")
            return
        await state.update_data(server_id=server_id)
        await state.set_state(MCPWizard.name)
        await message.answer("Введите понятное название, например «Внутренний поиск».")

    async def mcp_name(self, message: Message, state: FSMContext) -> None:
        name = (message.text or "").strip()
        if not name or len(name) > 100:
            await message.answer("Название должно содержать от 1 до 100 символов.")
            return
        await state.update_data(name=name)
        await message.answer(
            "Выберите транспорт, который поддерживает сервер: stdio запускает локальную "
            "команду, SSE и Streamable HTTP подключаются по сети.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=transport, callback_data=f"mcp:transport:{transport}")]
                for transport in ("stdio", "sse", "streamable_http")
            ]),
        )

    async def mcp_location(self, message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        location = (message.text or "").strip()
        if not location:
            await message.answer("Значение не может быть пустым.")
            return
        field = "command" if data["transport"] == "stdio" else "endpoint"
        await state.update_data(**{field: location})
        await state.set_state(MCPWizard.env)
        await message.answer(
            'Введите переменные окружения как JSON object со строками, например '
            '{"API_KEY":"значение"}, либо дефис (-), если они не нужны. Сообщение будет удалено, '
            "значения сохраняются зашифрованными."
        )

    async def mcp_env(self, message: Message, state: FSMContext) -> None:
        try:
            await message.delete()
        except TelegramAPIError:
            logger.info("Could not remove the incoming MCP env message")
        try:
            env = {} if (message.text or "").strip() == "-" else json.loads(message.text or "")
            if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            await message.answer("Ожидается JSON object со строковыми значениями или '-'.")
            return
        await state.update_data(env=env)
        await state.set_state(MCPWizard.headers)
        await message.answer(
            'Введите HTTP headers как JSON object со строками, например '
            '{"Authorization":"Bearer значение"}, либо дефис (-), если headers не нужны. '
            "Сообщение будет удалено и секреты зашифрованы."
        )

    async def mcp_headers(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_manage_mcp"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        try:
            await message.delete()
        except TelegramAPIError:
            logger.info("Could not remove the incoming MCP headers message")
        try:
            headers_value = {} if (message.text or "").strip() == "-" else json.loads(message.text or "")
            if not isinstance(headers_value, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in headers_value.items()
            ):
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            await message.answer("Ожидается JSON object со строковыми значениями или '-'.")
            return
        data = await state.get_data()
        payload = {
            "server_id": data["server_id"],
            "name": data["name"],
            "transport": data["transport"],
            "endpoint": data.get("endpoint", ""),
            "command": data.get("command", ""),
            "env": data.get("env", {}),
            "headers": headers_value,
            "enabled": True,
        }
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.put(
                    f"{self.settings.broker_url}/admin/mcp/{data['server_id']}",
                    json=payload,
                    headers={"Authorization": f"Bearer {self.settings.broker_admin_token}"},
                )
                response.raise_for_status()
        except httpx.HTTPError:
            await message.answer("Не удалось сохранить MCP-конфигурацию.")
            return
        await state.clear()
        await message.answer("MCP-сервер сохранён. Назначьте доступ конкретным ботам кнопкой «Доступ».", reply_markup=menu())

    async def mcp_permission_bot(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_manage_mcp"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        bot_id = (message.text or "").strip()
        if self.db.execute("SELECT 1 FROM bots WHERE bot_id=?", (bot_id,)).fetchone() is None:
            await message.answer("Такой bot_id не зарегистрирован.")
            return
        await state.update_data(permission_bot_id=bot_id)
        await state.set_state(MCPAccessWizard.allowlist)
        await message.answer("Введите разрешённые tools через запятую или '*' для всех tools.")

    async def mcp_test_bot(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_manage_mcp"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        bot_id = (message.text or "").strip()
        if self.db.execute("SELECT 1 FROM bots WHERE bot_id=?", (bot_id,)).fetchone() is None:
            await message.answer("Такой bot_id не зарегистрирован.")
            return
        await state.update_data(test_bot_id=bot_id)
        await state.set_state(MCPTestWizard.tool)
        await message.answer("Введите точное имя MCP tool.")

    async def mcp_test_tool(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_manage_mcp"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        tool = (message.text or "").strip()
        if not tool:
            await message.answer("Имя tool не может быть пустым.")
            return
        await state.update_data(test_tool=tool)
        await state.set_state(MCPTestWizard.arguments)
        await message.answer("Введите JSON arguments для tool или '{}' если аргументы пусты.")

    async def mcp_test_arguments(self, message: Message, state: FSMContext) -> None:
        try:
            await message.delete()
        except TelegramAPIError:
            logger.info("Could not remove the incoming MCP test arguments")
        try:
            arguments = json.loads(message.text or "")
            if not isinstance(arguments, dict):
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            await message.answer("Аргументы должны быть JSON object.")
            return
        await state.update_data(test_arguments=arguments)
        await message.answer(
            "Вызов MCP tool может иметь побочные эффекты. Подтвердите тест.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Запустить тест", callback_data="mcp:test:confirm"),
                InlineKeyboardButton(text="Отмена", callback_data="cancel"),
            ]]),
        )

    async def mcp_permission_allowlist(self, message: Message, state: FSMContext) -> None:
        value = (message.text or "").strip()
        allowlist = [] if value == "*" else [item.strip() for item in value.split(",") if item.strip()]
        await state.update_data(permission_allowlist=allowlist)
        await state.set_state(MCPAccessWizard.denylist)
        await message.answer("Введите запрещённые tools через запятую или '-' если список пуст.")

    async def mcp_permission_denylist(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_manage_mcp"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        data = await state.get_data()
        value = (message.text or "").strip()
        denylist = [] if value == "-" else [item.strip() for item in value.split(",") if item.strip()]
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.put(
                    f"{self.settings.broker_url}/admin/mcp/{data['permission_server_id']}/permissions/{data['permission_bot_id']}",
                    json={"allowlist": data["permission_allowlist"], "denylist": denylist},
                    headers={"Authorization": f"Bearer {self.settings.broker_admin_token}"},
                )
                response.raise_for_status()
        except httpx.HTTPError:
            await message.answer("Не удалось сохранить разрешения MCP.")
            return
        await state.clear()
        await message.answer("Разрешения сохранены.", reply_markup=menu())

    async def add_admin(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_manage_admins"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        try:
            data = json.loads(message.text or "")
            user_id = int(data["user_id"])
            role = data["role"]
            permissions = data.get("permissions", {})
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            await message.answer("Неверный формат. Введите JSON с user_id, role и permissions.")
            return
        permission_names = {
            "can_edit_ai_keys", "can_edit_endpoints", "can_manage_mcp",
            "can_manage_bots", "can_edit_acl", "can_view_logs",
            "can_purge_artifacts", "can_manage_admins",
        }
        if role not in {"owner", "admin", "operator"} or not isinstance(permissions, dict):
            await message.answer("Роль должна быть owner, admin или operator; permissions — JSON object.")
            return
        if any(name not in permission_names or not isinstance(value, bool) for name, value in permissions.items()):
            await message.answer("Неизвестный флаг или не boolean значение в permissions.")
            return
        existing = self.db.execute(
            "SELECT role FROM admin_users WHERE user_id=?", (user_id,)
        ).fetchone()
        if existing and existing["role"] == "owner" and role != "owner":
            owner_count = self.db.execute(
                "SELECT COUNT(*) AS count FROM admin_users WHERE role='owner'"
            ).fetchone()["count"]
            if owner_count <= 1:
                await message.answer("Нельзя понизить единственного owner.")
                return
        flags = {name: int(role == "owner" or permissions.get(name, False)) for name in permission_names}
        await state.update_data(
            pending_admin_user_id=user_id,
            pending_admin_role=role,
            pending_admin_flags=flags,
        )
        await message.answer(
            f"Подтвердите роль {role} и флаги прав для user_id {user_id}.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Подтвердить", callback_data="admin:save:confirm"),
                InlineKeyboardButton(text="Отмена", callback_data="cancel"),
            ]]),
        )

    def _save_admin(self, user_id: int, role: str, flags: dict[str, int]) -> None:
        columns = ",".join(flags)
        placeholders = ",".join("?" for _ in flags)
        updates = ",".join(f"{name}=excluded.{name}" for name in flags)
        self.db.execute(
            f"""INSERT INTO admin_users(user_id,role,{columns}) VALUES(?,?,{placeholders})
            ON CONFLICT(user_id) DO UPDATE SET role=excluded.role,{updates}""",
            (user_id, role, *flags.values()),
        )
        bump_config_version(self.db)
        self.db.commit()

    async def capture_preset(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not (
            self.permitted(message.from_user.id, "can_edit_endpoints")
            and self.permitted(message.from_user.id, "can_edit_ai_keys")
        ):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        preset_id = (message.text or "").strip()
        if not preset_id or len(preset_id) > 40 or any(
            char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for char in preset_id
        ):
            await message.answer("ID должен содержать до 40 букв, цифр, точки, дефиса или подчёркивания.")
            return
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(
                    f"{self.settings.broker_url}/admin/presets/{preset_id}/capture",
                    headers={"Authorization": f"Bearer {self.settings.broker_admin_token}"},
                )
                response.raise_for_status()
        except httpx.HTTPError:
            await message.answer("Не удалось сохранить пресет.")
            return
        await state.clear()
        await message.answer("Пресет сохранён с шифрованием API key.", reply_markup=menu())

    async def search_endpoint(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_manage_mcp"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        endpoint = (message.text or "").strip()
        await state.update_data(search_endpoint="" if endpoint == "-" else endpoint)
        await state.set_state(SearchWizard.api_key)
        await message.answer(
            "Введите API key выбранного поисковика или '-' если он не требуется. "
            "Сообщение удалится после ввода, в интерфейсе секрет будет замаскирован."
        )

    async def search_api_key(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_manage_mcp"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        try:
            await message.delete()
        except TelegramAPIError:
            logger.info("Could not remove the incoming search API key message")
        data = await state.get_data()
        api_key = (message.text or "").strip()
        payload = {
            "engine": data["search_engine"],
            "base_url": data.get("search_endpoint", ""),
            "endpoint": data.get("search_endpoint", ""),
            "api_key": "" if api_key == "-" else api_key,
            "enabled": True,
        }
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.put(
                    f"{self.settings.broker_url}/admin/mcp-search",
                    json=payload,
                    headers={"Authorization": f"Bearer {self.settings.broker_admin_token}"},
                )
                response.raise_for_status()
        except httpx.HTTPError:
            await message.answer("Не удалось сохранить настройки поисковика.")
            return
        await state.clear()
        await message.answer(f"Поисковик настроен. API key: {mask_secret(payload['api_key'])}", reply_markup=menu())

    async def module_endpoint(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not (
            self.permitted(message.from_user.id, "can_edit_endpoints")
            and self.permitted(message.from_user.id, "can_edit_ai_keys")
        ):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        endpoint = (message.text or "").strip()
        if endpoint != "-" and not endpoint.startswith(("http://", "https://")):
            await message.answer("Нужен HTTP(S) URL или '-'.")
            return
        await state.update_data(module_endpoint="" if endpoint == "-" else endpoint, module_enabled=endpoint != "-")
        await state.set_state(ModuleWizard.api_key)
        await message.answer("Введите API key адаптера или '-' если ключ не нужен.")

    async def module_api_key(self, message: Message, state: FSMContext) -> None:
        try:
            await message.delete()
        except TelegramAPIError:
            logger.info("Could not remove the incoming module API key message")
        await state.update_data(module_api_key="" if (message.text or "").strip() == "-" else (message.text or "").strip())
        await state.set_state(ModuleWizard.config)
        await message.answer("Введите JSON config (например {\"timeout_sec\":30}) или '{}'.")

    async def module_config(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not (
            self.permitted(message.from_user.id, "can_edit_endpoints")
            and self.permitted(message.from_user.id, "can_edit_ai_keys")
        ):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        try:
            module_config = json.loads(message.text or "")
            if not isinstance(module_config, dict):
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            await message.answer("Config должен быть JSON object.")
            return
        data = await state.get_data()
        payload = {
            "endpoint": data["module_endpoint"],
            "api_key": data["module_api_key"],
            "enabled": data["module_enabled"],
            "config": module_config,
        }
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.put(
                    f"{self.settings.broker_url}/admin/modules/{data['module_id']}",
                    json=payload,
                    headers={"Authorization": f"Bearer {self.settings.broker_admin_token}"},
                )
                response.raise_for_status()
        except httpx.HTTPError:
            await message.answer("Не удалось сохранить конфигурацию модуля.")
            return
        await state.clear()
        await message.answer("Конфигурация модуля сохранена.", reply_markup=menu())

    async def add_bot_token(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_manage_bots"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        token = (message.text or "").strip()
        try:
            await message.delete()
        except TelegramAPIError:
            logger.info("Could not remove the incoming token message from the admin chat")
        if not token:
            await message.answer("Токен пуст. Отправьте токен или нажмите Отмена.")
            return
        try:
            candidate = Bot(token)
            identity = await candidate.get_me()
        except TelegramAPIError:
            logger.warning("Bot token validation failed without logging token")
            await message.answer("Telegram не подтвердил токен. Проверьте его и повторите.")
            return
        finally:
            if "candidate" in locals():
                await candidate.session.close()
        self.db.execute(
            """INSERT INTO bots(bot_id,token_enc,username,enabled,updated_at)
            VALUES(?,?,?,1,CURRENT_TIMESTAMP) ON CONFLICT(bot_id) DO UPDATE SET
            token_enc=excluded.token_enc,username=excluded.username,enabled=1,
            updated_at=CURRENT_TIMESTAMP""",
            (str(identity.id), self.secrets.encrypt(token), identity.username),
        )
        self.db.execute(
            """INSERT OR IGNORE INTO bot_mcp_permissions
            (bot_id,server_id,allowlist,denylist)
            VALUES(?,'duckduckgo','["search","fetch_content","expand_link"]','[]')""",
            (str(identity.id),),
        )
        bump_config_version(self.db)
        self.db.commit()
        self._stop_worker(str(identity.id))
        self._start_worker(str(identity.id))
        await state.clear()
        await message.answer(f"Бот @{identity.username or identity.id} добавлен.", reply_markup=menu())

    async def set_bot_prompt(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_manage_bots"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        data = await state.get_data()
        bot_id = data.get("prompt_bot_id")
        if not isinstance(bot_id, str) or not bot_id:
            await state.clear()
            await message.answer("Диалог настройки промта истёк. Начните заново из меню «Рабочие боты».")
            return
        raw_prompt = message.text or ""
        if len(raw_prompt) > 3500:
            await message.answer("Промт слишком длинный. Максимум 3500 символов.")
            return
        prompt = "" if raw_prompt.strip() == "-" else raw_prompt.strip()
        cursor = self.db.execute(
            "UPDATE bots SET system_prompt=?,updated_at=CURRENT_TIMESTAMP WHERE bot_id=?",
            (prompt, bot_id),
        )
        if cursor.rowcount == 0:
            await state.clear()
            await message.answer("Рабочий бот не найден. Откройте список ботов и повторите.")
            return
        bump_config_version(self.db)
        self.db.commit()
        await state.clear()
        status = "очищен; будет использован стандартный промт" if not prompt else "сохранён"
        await message.answer(
            f"Промт рабочего бота {status}. Изменение применяется без перезапуска.",
            reply_markup=menu(),
        )

    async def add_acl_entry(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not self.permitted(message.from_user.id, "can_edit_acl"):
            await state.clear()
            await message.answer("Недостаточно прав.")
            return
        try:
            entry_id = int((message.text or "").strip())
        except ValueError:
            await message.answer("ID должен быть целым числом. Попробуйте ещё раз.", reply_markup=back())
            return
        data = await state.get_data()
        entry_type = data["acl_entry_type"]
        await state.update_data(acl_entry_id=entry_id)
        await message.answer(
            f"Подтвердите изменение ACL: {entry_type} → {entry_id}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Подтвердить", callback_data="acl:confirm"),
                InlineKeyboardButton(text="Отмена", callback_data="cancel"),
            ]]),
        )

    def _insert_acl(self, entry_type: str, entry_id: int) -> None:
        if entry_type not in {"allowed_users", "blocked_users", "allowed_chats", "trusted_groups"}:
            raise ValueError("Unsupported ACL entry type")
        if entry_type == "allowed_chats":
            self.db.execute(
                "INSERT INTO allowed_chats(chat_id,response_mode) VALUES(?,'all') ON CONFLICT(chat_id) DO NOTHING",
                (entry_id,),
            )
        elif entry_type == "trusted_groups":
            self.db.execute(
                "INSERT INTO trusted_groups(chat_id,min_role,allow_dm) VALUES(?,'member',0) ON CONFLICT(chat_id) DO NOTHING",
                (entry_id,),
            )
        else:
            self.db.execute(f"INSERT OR IGNORE INTO {entry_type}(user_id) VALUES(?)", (entry_id,))
        bump_config_version(self.db)
        self.db.commit()

    def _start_worker(self, bot_id: str) -> None:
        process = self.processes.get(bot_id)
        if process and process.poll() is None:
            return
        log_dir = self.settings.base_data_dir / "bots" / bot_id
        log_dir.mkdir(parents=True, exist_ok=True)
        log_handle = (log_dir / "bot.log").open("a", encoding="utf-8")
        previous = self.worker_logs.pop(bot_id, None)
        if previous:
            previous.close()
        self.processes[bot_id] = subprocess.Popen(
            [sys.executable, "-m", "app.workers.tg_worker.main", bot_id],
            cwd=Path(__file__).resolve().parents[2],
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        self.worker_logs[bot_id] = log_handle

    def _stop_worker(self, bot_id: str) -> None:
        process = self.processes.pop(bot_id, None)
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        log_handle = self.worker_logs.pop(bot_id, None)
        if log_handle:
            log_handle.close()

    async def run(self) -> None:
        await self.dp.start_polling(self.bot)

    async def close(self) -> None:
        for bot_id in tuple(self.processes):
            self._stop_worker(bot_id)
        await self.bot.session.close()
        self.db.close()


async def _main() -> None:
    settings = Settings.from_env()
    settings.ensure_directories()
    migrate(settings.base_data_dir / "admin" / "control.db", settings.base_data_dir / "audit" / "jobs.db")
    control = ControlBot(settings)
    rows = control.db.execute("SELECT bot_id FROM bots WHERE enabled=1").fetchall()
    for row in rows:
        control._start_worker(row["bot_id"])
    watchdog = asyncio.create_task(_watch_workers(control), name="telegram-worker-watchdog")
    try:
        await control.run()
    finally:
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        await control.close()


async def _watch_workers(control: ControlBot) -> None:
    while True:
        await asyncio.sleep(5)
        rows = control.db.execute("SELECT bot_id FROM bots WHERE enabled=1").fetchall()
        for row in rows:
            process = control.processes.get(row["bot_id"])
            if process is None or process.poll() is not None:
                logger.warning("Restarting stopped Telegram worker bot_id=%s", row["bot_id"])
                control._start_worker(row["bot_id"])


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(_main())


if __name__ == "__main__":
    run()
