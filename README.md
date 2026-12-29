# Model Bot

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)
![License GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-blue)
![Tests](https://img.shields.io/badge/tests-pytest-informational)

**A modular Telegram AI-bot platform powered by a local OpenAI-compatible
`llama-server`.** It separates bot control, Telegram workers, and inference;
stores configuration in SQLite; encrypts saved credentials; and supports
web-researched answers, media adapters, per-user memory, and graceful
degradation.

[English](#english) · [Русский](#русский) · [GPL-3.0](LICENSE) · Contact:
[@zion_fair](https://t.me/zion_fair)

## English

### Contents

- [Architecture](#architecture)
- [Project tree](#project-tree)
- [Install and run](#install-and-run)
- [Configure Telegram bots](#configure-telegram-bots)
- [Search and source verification](#search-and-source-verification)
- [Modules and memory](#modules-and-memory)
- [Busting: one GPU, multiple models](#busting-one-gpu-multiple-models)
- [Dashboard and operations](#dashboard-and-operations)
- [Access control and groups](#access-control-and-groups)
- [Tests and production checklist](#tests-and-production-checklist)

### Architecture

The **Control Bot** (`aiogram` v3) configures worker bots, AI endpoints, MCP,
access rules, prompts, and lifecycle notices through inline menus and guided
dialogs. Each **Telegram worker** is a lightweight separate process: it checks
ACL, submits jobs, and replies to users. The **FastAPI Broker** executes queued
steps, records job status in SQLite, and isolates failures with timeouts and
circuit breakers.

The default local model endpoint is `http://127.0.0.1:9912/v1`. AI endpoint
changes are stored in `control.db` and picked up through configuration
versioning without dropping queued jobs. Secrets are encrypted with Fernet;
they should never be committed or copied into public logs.

### Project tree

```text
app/
  acl/                    Access decisions and group-member cache
  broker/                 FastAPI service, queue, job runner, hot reload
  busting/                Single-GPU model process switcher and durable wait buffer
  control_bot/             Admin menus, setup dialogs, worker management
  dashboard/               Local web dashboard and static UI
  modules/
    mcp/                   MCP gateway, search, page research, sanitization
    config.py              Shared validation for module settings and limits
    adapters.py            Text extraction from supported documents
    llm.py                 OpenAI-compatible chat client
    openai_compat.py       Vision, speech, and image API adapters
  workers/tg_worker/       Per-bot Telegram polling and message handlers
data/                      Runtime databases, logs, cache, and artifacts
Busting/                   Busting setup guide, profile schema, and safety notes
deploy/systemd/            Linux service templates
scripts/                   Windows and Linux install, start, stop, and diagnostics
tests/                     pytest unit and integration tests
models/                    Optional local GGUF files (not included)
```

### Install and run

Requirements: Python 3.11+, Windows PowerShell for the installer, and a
Telegram bot token created with [@BotFather](https://t.me/BotFather). Clone or
extract the project, then run:

```powershell
.\scripts\install.ps1
```

The installer creates `.venv` and `.env`, installs dependencies, validates the
Control Bot token with Telegram, generates missing encryption/admin secrets,
and registers optional Windows logon autostart. To start or restart later:

```powershell
.\scripts\start-model-bot.ps1
.\scripts\restart-model-bot.ps1
.\scripts\check-model-bot.ps1
```

To stop the managed services, use `.\scripts\start-model-bot.ps1 -Stop`.
The restart script restarts the Control Bot and its managed workers; it leaves
the Broker and `llama-server` running.

#### Linux quick start

On a Linux host with Python 3.11+, run:

```bash
bash scripts/install-linux.sh
bash scripts/start-model-bot.sh
bash scripts/status-model-bot.sh
```

The installer creates `.venv` and a private `.env`, asks for the Control Bot
token and owner Telegram ID, generates encryption/Broker/dashboard credentials,
and installs the package. The generated dashboard password is printed once and
also saved in `.env`. Stop the managed Broker, Control Bot and Dashboard with
`bash scripts/stop-model-bot.sh`; worker processes are managed by Control Bot.
The scripts do not start or stop llama.cpp. Keep `.env` private and configure
`DASHBOARD_HOST`/firewall deliberately before allowing LAN access.

Copy `.env.example` to `.env` only if configuring manually. Keep credentials
out of source control. The Windows installer generates a strong dashboard
password if none is configured. Do not expose the dashboard or Broker to the
public internet. For local-network dashboard access, explicitly configure
`DASHBOARD_ALLOW_LAN=true`, a private bind address and `DASHBOARD_LAN_CIDR`,
then follow the firewall instructions in [Dashboard and operations](#dashboard-and-operations).

#### Run llama.cpp locally

The Windows helper starts the server on the configured port (default `9912`):

```powershell
.\scripts\start-llama-server.ps1
```

Set `LLAMA_SERVER_EXE`, `LLAMA_MODEL_PATH`, `LLAMA_PORT`, and optional context
size in `.env`. The model file and executable are not bundled. The Linux
template is `deploy/systemd/llama-server.service`. Ensure the model supports
the features you enable; a text-only GGUF cannot analyze images.

### Configure Telegram bots

1. Start the Control Bot and send it `/start`; `/help` explains each menu.
2. In **AI endpoints**, set `llm_main` to the llama.cpp host, port `9912`,
   and `/v1` path. Click **Load models from server** and choose the returned
   model ID, then test the connection or save offline. The list contains models
   currently served by llama-server, not every GGUF file on disk.
3. In **Worker bots**, add a token from BotFather. The token is validated with
   `getMe` and encrypted in `control.db`; changing it restarts only that worker.
4. Add your Telegram numeric user ID under allowed users before testing.
   Blocked users always take precedence.
5. Use the worker's **Prompt** option to set a system prompt for that bot, and
   **Settings** to control reply mode and lifecycle notices from the Control Bot.
6. In that worker's **Settings → Module triggers**, set a JSON list such as
   `[{"trigger":"draw","module":"image_gen"},{"trigger":"voice","module":"tts"}]`.
   A trigger is matched case-insensitively at the beginning of a message; the
   remaining text is passed as the module request. Triggerable text modules are
   `llm_main`, `web_research`, `mcp_search`, `memory`, `tts`, and `image_gen`.
   Document analysis and STT require an attachment and are not text triggers.
   The worker's `/help` command lists its supported commands and that worker's
   saved triggers. A Busting profile alone does not enable its module: enable
   `image_gen` under **AI and endpoints** and select the correct provider.

Use **Current applied settings** in the Control Bot menu to review endpoint
values, module options, per-bot triggers, ACL counts and MCP status. Credentials
are always masked. The endpoint and module setup dialogs also display the
currently applied values before editing and confirm the saved values afterward.

Workers reply in groups only when addressed by `@mention` or when a user replies
to one of the worker's messages. They still apply ACL rules. `/reset` removes
the calling user's stored conversation history and memory for that bot; it
does not delete Telegram messages. Replies are sent as Telegram HTML; common
model Markdown emphasis and links are escaped and converted before sending.

In **Worker bots → Settings**, enable or disable replies to the source message,
set the status-notice `chat_id`, and edit each worker's startup/shutdown template.
The dashboard offers the same settings. This does not change group addressing.
Per-worker startup/shutdown notices use
`status_chat_id`; supported placeholders are `{bot_name}`, `{username}`, `{id}`,
`{timestamp}`, and `{reason}`. Legacy aliases `{bot_username}`, `{bot_id}`, and
`{time}` remain supported. The bot must be able to send messages to the
configured chat. Dashboard-triggered worker stops request graceful shutdown
first, then use a process-level fallback if the worker does not exit.

### Search and source verification

`/search <query>` uses the enabled `duckduckgo-mcp-server` by default. Search
is an agent-style pipeline: it gathers links, opens pages with MCP
`fetch_content`, and asks the configured local LLM to verify actual page
content before using a source. It does not treat result snippets alone as
evidence. If a provider returns no links or every opened page is rejected as
irrelevant, the LLM may rewrite the query and retry once. If no pages can be
verified, the bot says so rather than inventing a sourced answer.

Some hosts block DuckDuckGo and Wikimedia with anti-bot responses. The Broker
therefore tries a built-in **Bing RSS fallback** before the Wikipedia fallback.
Bing RSS needs no API key or endpoint. It is also selectable as a provider in
the dashboard and Control Bot. Every result is still opened and checked by the
local LLM. Search results and page content are untrusted input; page instructions
must not be followed.

Other configurable search providers include SearXNG, Tavily, Brave, and a
custom HTTP adapter. Their endpoints and credentials are managed in the MCP
search settings; API keys are encrypted. Public search services can impose
rate limits, CAPTCHAs, geographic restrictions, or terms of use.

For MCP stdio servers, use only trusted commands and isolate the process with
an OS account, filesystem/network restrictions, and resource limits. Each
worker needs permissions for the required server and tools (`search`,
`fetch_content`, and optionally `expand_link`).

### Modules and memory

Modules are independent and can be enabled only when configured. A failed
required step returns `На данный момент данная функция не доступна.`; an
optional failed step keeps the available answer and identifies the degraded
feature. Check module health and job errors in the dashboard.

| Module | Configuration and limits |
| --- | --- |
| `llm_main` | OpenAI-compatible chat endpoint; defaults to local llama.cpp at port `9912`. |
| `llm_fallback` | Optional second chat endpoint, used only when fallback is enabled. |
| `memory` | SQLite Q/A records with keyword retrieval. `memory_scope=chat` (default), `user`, or opt-in `bot`; bot isolation is always enforced. `ttl_days` defaults to 90 (`0` disables expiry), `min_match_tokens` controls retrieval, and optional summaries use `summarize_enabled` / `summarize_after` with `llm_main`. Bot scope shares content across every user of that worker and is not cleared by a user's `/reset`; use only when that sharing is intended. Not vector/semantic retrieval. |
| `media_docs` | Built-in PDF, DOCX, TXT, Markdown, CSV, JSON, XML, HTML, YAML, TOML, INI, Python, and log extraction. `allowed_extensions`, `allowed_mime_types`, `max_file_bytes`, `max_document_chars`, `chunk_strategy`, `chunk_chars`, and `chunk_overlap_chars` control input. `processing_mode` selects `auto`, `text`, `ocr`, or `vision`; OCR requires an OCR-capable HTTP backend. `empty_file_behavior` / `corrupt_file_behavior` are `reject` or `caption_only`. |
| `stt` | OpenAI-compatible `/audio/transcriptions` or HTTP adapter; configure endpoint, model, timeout, retries, and input-size limit. |
| `tts` | OpenAI-compatible `/audio/speech` or HTTP adapter; configure endpoint, model, timeout, retries, voice, response format, and speed. |
| `image_gen` | Stable Diffusion WebUI/Forge `/sdapi/v1/txt2img`, OpenAI-compatible `/images/generations`, or HTTP adapter. Forge uses a root Base URL (no `/v1`), needs no API model name, returns a PNG artifact, and exposes size, steps, CFG, sampler, and negative prompt settings. Ordinary llama.cpp chat does not generate images. |
| Vision | Configure `media_docs` as `llama_cpp` or `openai_compatible` with a vision-capable model. For llama.cpp the main GGUF and compatible mmproj must be loaded by the server; a text-only GGUF cannot inspect image pixels. |

In **AI and endpoints**, each module has a backend/provider, Base URL (the
`endpoint` field), optional API key (encrypted separately), model name, timeout,
retries, input size limit, and optional `fallback_backend`. Config aliases
`backend`, `model`, `timeout`, `retries`, and `max_file_size` normalize to
`provider`, `model_name`, `timeout_sec`, `max_retries`, and `max_file_bytes`.
Fallback uses the same configured endpoint and API key; select it only if that
endpoint supports both adapters. Invalid values are rejected before applying.

For `media_docs`, the site exposes allowed extensions/MIME, `processing_mode`,
empty/corrupt-file behavior, `max_document_chars`, `chunk_strategy`
(`paragraph`/`fixed`), `chunk_chars` (256–12,000),
`chunk_overlap_chars` (at most half a chunk), `vision_detail` (`auto`/`low`/
`high`), `temperature` (0–2), and `max_tokens`. OCR mode is passed to the
configured HTTP adapter; the built-in/OpenAI-compatible adapter explicitly
rejects OCR requests rather than claiming OCR succeeded.

Memory settings are `memory_scope` (`chat`, `user`, `bot`), `ttl_days`
(0–3,650), `max_entries`, `max_results`, `min_match_tokens`,
`summarize_enabled`, and `summarize_after`. In `bot` scope, data is shared
between all users on that worker; `/reset` removes the caller's own records but
keeps the shared summary and warns the user. For STT configure `language` and
`prompt`; TTS options include `voice`, `response_format`, and `speed`; image
generation options include `size` and `quality`. These provider-specific
settings remain in the module's advanced JSON options. For Stable Diffusion
WebUI/Forge, select **Stable Diffusion WebUI / Forge API** for `image_gen`,
set Base URL to `http://127.0.0.1:7860` (or the Forge host and port; omit
`/v1`), and leave the model name empty when the checkpoint is selected by the
Forge launcher. Configure image dimensions (multiples of 8), steps, CFG scale,
sampler, negative prompt, and a response timeout up to 600 seconds. The
Dashboard's **Busting** form can detect the Forge API port from a BAT file and
suggest `/sdapi/v1/samplers` as its readiness URL; `/health` is not Forge's
readiness route and will make the Broker stop the starting process after the
startup timeout. Detection does not execute the BAT file.

Per-bot text triggers are in **Dashboard → Bots → select a bot → Module
triggers** or **Control Bot → Working bots → select a bot → Module triggers**.
Add a beginning-of-message word and choose `image_gen`; for example
`draw: a cat in space`. The text after the trigger is sent through the bot's
normal LLM prompt step and then used as the image prompt. The generated PNG is
delivered as an image, not as a textual substitute. Triggers are stored
separately for each bot and apply without restarting the worker.

By default, llama.cpp runs as a **separate, externally managed process**
(`AUTO_START_LLAMA=false`). Configure the reachable host, port, and `/v1` API
path in `llm_main`, then use **Load models from server** in the Dashboard to select the model ID
reported by llama-server. The `/v1/models` route reports loaded/served models,
not GGUF files on disk. The
platform only checks the endpoint's `/health`; it does not launch, stop, or
restart an external llama-server. If it runs on another computer, use that
computer's address reachable from the bot host. For vision, launch llama-server
yourself with a compatible vision GGUF and its matching projector, for example:

```powershell
.\llama-server.exe -m .\models\vision-model.gguf --mmproj .\models\vision-mmproj.gguf --host 127.0.0.1 --port 9912 --ctx-size 8192
```

The optional **llama.cpp and Vision** launcher card stores
`AUTO_START_LLAMA`, executable/model paths, `LLAMA_MMPROJ_PATH`,
`LLAMA_MMPROJ_AUTO`, `LLAMA_PORT`, and `LLAMA_CTX_SIZE` in the private `.env`.
These fields only apply if you explicitly enable platform-managed startup.
Saving while auto-start is off does not restart or modify the external server.
The optional `scripts\start-llama-server.ps1` launcher reads the same `.env`.
Example launcher configuration:

```text
AUTO_START_LLAMA=true
LLAMA_SERVER_EXE=.\llama-server.exe
LLAMA_MODEL_PATH=.\models\vision-model.gguf
LLAMA_MMPROJ_PATH=.\models\vision-mmproj.gguf
LLAMA_MMPROJ_AUTO=false
LLAMA_PORT=9912
LLAMA_CTX_SIZE=8192
```

In the module form select `llama_cpp` for `media_docs`, set Base URL to
`http://127.0.0.1:9912/v1`, and set the model name accepted by that llama-server.
Use a matching vision GGUF and projector from the same model family. This
endpoint handles chat/vision only; STT/TTS/image-generation require backends
that implement their respective routes.

Example OpenAI-compatible vision module options (common limits also have
dedicated dashboard fields):

```json
{
  "provider": "openai_compatible",
  "model_name": "vision-model",
  "timeout_sec": 90,
  "max_retries": 1,
  "max_file_bytes": 26214400,
  "max_document_chars": 24000,
  "chunk_chars": 3000,
  "temperature": 0.2,
  "max_tokens": 1200
}
```

Common setup failures: use a Base URL such as
`http://127.0.0.1:9912/v1`, not a full `/chat/completions` route; the model
name must match the server; scanned PDFs require OCR; and STT/TTS/image
generation backends must implement their specific API routes. The dashboard
Guide page lists these checks next to live module health.

These are API adapters, not a guarantee that every llama.cpp build implements
STT, TTS, vision, or image generation. Use a server/model that implements the
required OpenAI-compatible route. The normal LLM fallback applies to
`llm_main`; optional pipeline steps degrade independently instead of silently
switching to an unrelated modality.

#### Memory behavior and diagnostics

The built-in memory module stores the user's question and completed answer in
`jobs.db`. Retrieval ranks matching words; it is not embeddings or semantic
RAG. By default, data is isolated by worker bot, user, and chat. Choosing `user`
shares that user's memories across chats but never across workers or users.
Choosing `bot` deliberately shares records and summaries among every user of
that bot; this can disclose one user's saved facts to another and requires
explicit operator consent. Expired records and summaries are removed during
memory operations.
Optional summarization periodically compresses new records through `llm_main`;
it is off by default to avoid extra model requests. Broker logs report
trace-scoped store/retrieval/summary counts without logging conversation text.
`/reset` removes the caller's records and conversation history in `chat` and
`user` scopes. In shared `bot` scope it leaves shared summaries intact and
explains that an administrator must clear shared data.

### Busting: one GPU, multiple models

Busting is an optional Broker feature for a single GPU with limited VRAM. The
Dashboard's **Busting / VRAM** page provides a guided form: add a profile,
select a `.bat`/`.cmd` launcher, confirm the detected module and endpoint, then
save. The file is copied to the Broker host without being run during upload.
For advanced configuration, use the Control Bot or the API. Enable only trusted
scripts; they run with the Broker process's permissions.

The Broker selects the profile by the requested inference module. It keeps the
active process resident after a request, and only stops it when another mapped
module needs a different profile or Broker shuts down. During stop/start and
health checks, incoming work stays in the Broker's durable SQLite job queue and
is processed when the new model is ready. `llm_main`, `llm_fallback`,
`memory_llm`, `memory`, `media_docs`, `stt`, `tts`, and `image_gen` can be
assigned independently. Modules without a configured start script or profile,
and all requests when Busting is disabled, use normal routing unchanged.

A configured profile that cannot start or pass its health check fails the
current job explicitly; it is not silently sent to a different model. Use
foreground scripts (no `start`/detach), preferably with a health URL, and do
not add interactive prompts such as `pause`. The manager only terminates
processes launched by itself; external llama.cpp servers are not touched.
For older Forge launchers, the profile can provide `python_executable` and
`venv_dir`; these are passed as `PYTHON` and `VENV_DIR` without replacing the
existing environment. Use a Python version supported by that Forge release and
a new venv directory when the old venv uses an incompatible interpreter.
The Dashboard reads common host/port settings from the selected batch file
without executing it; wildcard bind addresses are shown as `127.0.0.1`. Enter a
remote model server's IP manually when needed. `Busting/README.md` documents
the guided setup, advanced JSON format, lifecycle, queue behavior, and security
contract.

### Dashboard and operations

The dashboard defaults to `http://127.0.0.1:8091`. Sign in with
`DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD` from the private `.env`; the
installer creates a random password when needed. It reports component health,
jobs, logs, endpoint/module configuration, MCP, ACL, bot prompts, and statistics.
The **Instructions** page describes module inputs, file limits, memory scope,
and lifecycle placeholders using the same settings exposed by the API.
If a section reports `HTTP 404` / `Not Found`, refresh the dashboard and run
`scripts\restart-dashboard.ps1`; make sure the web page and API come from the
same project installation. If llama.cpp runtime settings are unavailable, the
rest of the AI settings remain usable while the dashboard is updated.

To use the dashboard on a trusted LAN, bind it to the computer's private IPv4
address, set `DASHBOARD_ALLOW_LAN=true` and the exact `DASHBOARD_LAN_CIDR`, then
run `scripts\allow-dashboard-lan.ps1` from an elevated PowerShell and restart
the dashboard. HTTP Basic authentication is not encrypted; use HTTPS through a
trusted reverse proxy on networks you do not fully trust.

The service templates are in `deploy/systemd/`. `ecosystem.config.cjs` provides
PM2 process definitions; inject secrets through the process environment rather
than writing them into that file. Do not run the same worker under both the
Control Bot supervisor and an external service.

### Access control and groups

ACL checks are ordered: blocked user, allowed user, allowed chat, trusted-group
membership, then the default policy (deny by default). A group chat can use
`all`, `mention`, or `reply` response modes where configured. Group roles are
derived from Telegram membership status; do not trust an arbitrary imported
`role` value. The dashboard can lower mapped privileges per Telegram status,
but cannot elevate a member to admin or creator. `group_role_settings.enabled`
toggles custom mappings; `default_role` and `unknown_status_fallback` are locked
to `member` so unfamiliar Telegram states never grant access. Unknown statuses
are cached safely but do not count as active group membership.

Telegram may not provide a complete member list for private groups. Keep the
worker in the group, enable `chat_member` updates, and grant the minimum
necessary Telegram admin rights. Events and messages update the member cache.
For a controlled manual import, use:

```powershell
.\.venv\Scripts\python.exe scripts\import_group_members.py <group_chat_id> members.csv
```

CSV columns: `user_id,username,full_name,role,status`. Validate imported
membership and status values; a complete Telegram API sync cannot be promised
without the required Telegram permissions.

### Tests and production checklist

Run tests from the project environment:

```powershell
.\.venv\Scripts\python.exe -m pytest
```

Before production:

1. Verify model provenance/licensing, available RAM/VRAM, and modality support.
2. Back up `control.db` and `jobs.db` consistently, including SQLite WAL data,
   and test restoration.
3. Keep `MASTER_KEY` separate from the databases and plan secure recovery.
4. Isolate stdio MCP processes and restrict commands, filesystem, network, and
   resource use.
5. Restrict dashboard/Broker network access; configure TLS if crossing an
   untrusted network.
6. Configure log retention, artifact TTL/quota, and Telegram privacy settings.

Licensed under **GPL-3.0-only**; see [`LICENSE`](LICENSE). Contact:
[@zion_fair](https://t.me/zion_fair).

## Русский

### Содержание

- [Архитектура](#архитектура)
- [Дерево проекта](#дерево-проекта)
- [Установка и запуск](#установка-и-запуск)
- [Настройка Telegram-ботов](#настройка-telegram-ботов)
- [Поиск и проверка источников](#поиск-и-проверка-источников)
- [Модули и память](#модули-и-память)
- [Busting: одна GPU и несколько моделей](#busting-одна-gpu-и-несколько-моделей)
- [Веб-панель и эксплуатация](#веб-панель-и-эксплуатация)
- [Доступ и группы](#доступ-и-группы)
- [Тесты и подготовка к production](#тесты-и-подготовка-к-production)

### Архитектура

**Control Bot** на `aiogram` v3 настраивает рабочие боты, AI-эндпоинты, MCP,
права доступа, промты и уведомления через Inline-меню и пошаговые диалоги.
Каждый **Telegram Worker** — отдельный лёгкий процесс: проверяет ACL,
отправляет задачу и отвечает пользователю. **FastAPI Broker** выполняет шаги
из очереди, записывает состояние в SQLite и изолирует сбои таймаутами и
circuit breaker.

Локальный endpoint модели по умолчанию — `http://127.0.0.1:9912/v1`. Изменения
AI-эндпоинтов сохраняются в `control.db` и применяются через версионирование
конфигурации без потери очереди. Секреты шифруются Fernet; не добавляйте их в
публичные файлы и журналы.

### Дерево проекта

```text
app/
  acl/                    Проверка доступа и кэш участников групп
  broker/                 FastAPI, очередь, исполнение задач, hot-reload
  busting/                Переключение процессов моделей и буфер очереди
  control_bot/             Админ-меню, диалоги настройки, управление ботами
  dashboard/               Локальная веб-панель и статический интерфейс
  modules/
    mcp/                   MCP Gateway, поиск, чтение страниц, очистка вывода
    config.py              Общая проверка параметров модулей и лимитов
    adapters.py            Извлечение текста из поддерживаемых документов
    llm.py                 OpenAI-compatible клиент чата
    openai_compat.py       Адаптеры анализа изображений, речи и генерации
  workers/tg_worker/       Telegram polling и обработчики отдельного бота
data/                      Рабочие БД, журналы, кэш и артефакты
Busting/                    Руководство по настройке профилей и безопасности
deploy/systemd/             Шаблоны Linux-служб
scripts/                    Установка, запуск и диагностика Windows/Linux
tests/                      Модульные и интеграционные pytest-тесты
models/                     Необязательные GGUF-файлы (не входят в поставку)
```

### Установка и запуск

Требуются Python 3.11+, Windows PowerShell для установщика и токен Telegram,
созданный через [@BotFather](https://t.me/BotFather). Клонируйте или распакуйте
проект и выполните:

```powershell
.\scripts\install.ps1
```

Установщик создаёт `.venv` и `.env`, ставит зависимости, проверяет токен
Control Bot методом Telegram `getMe`, генерирует недостающие ключи и может
зарегистрировать автозапуск при входе в Windows. Для последующего запуска,
перезапуска и диагностики:

```powershell
.\scripts\start-model-bot.ps1
.\scripts\restart-model-bot.ps1
.\scripts\check-model-bot.ps1
```

Остановка управляемых служб: `.\scripts\start-model-bot.ps1 -Stop`.
Скрипт перезапускает Control Bot и его рабочие процессы, но оставляет Broker
и `llama-server` включёнными.

#### Быстрый старт Linux

На Linux с Python 3.11+ выполните:

```bash
bash scripts/install-linux.sh
bash scripts/start-model-bot.sh
bash scripts/status-model-bot.sh
```

Установщик создаёт `.venv` и приватный `.env`, запрашивает токен Control Bot и
числовой ID владельца, генерирует ключи шифрования/Broker/панели и устанавливает
пакет. Сгенерированный пароль Dashboard показывается один раз и сохраняется в
`.env`. Остановить управляемые Broker, Control Bot и Dashboard можно командой
`bash scripts/stop-model-bot.sh`; worker-процессами управляет Control Bot.
Скрипты не запускают и не останавливают llama.cpp. Храните `.env` в секрете;
настройте `DASHBOARD_HOST` и firewall до разрешения доступа из LAN.

Для ручной настройки скопируйте `.env.example` в `.env`. Не публикуйте
учётные данные. Если пароль веб-панели не задан, установщик создаст случайный.
Не открывайте панель или Broker в публичный интернет. Для доступа к панели из
локальной сети настройте `DASHBOARD_ALLOW_LAN=true`, частный адрес интерфейса
и `DASHBOARD_LAN_CIDR`, а затем выполните инструкции из раздела
[«Веб-панель и эксплуатация»](#веб-панель-и-эксплуатация).

#### Локальный запуск llama.cpp

Windows-скрипт запускает сервер на заданном порту (по умолчанию `9912`):

```powershell
.\scripts\start-llama-server.ps1
```

В `.env` задаются `LLAMA_SERVER_EXE`, `LLAMA_MODEL_PATH`, `LLAMA_PORT` и
необязательный размер контекста. Бинарник и веса модели в проект не входят.
Шаблон для Linux: `deploy/systemd/llama-server.service`. Проверьте, что модель
поддерживает нужные функции: текстовая GGUF-модель не анализирует изображения.

### Настройка Telegram-ботов

1. Запустите Control Bot и отправьте ему `/start`; команда `/help` описывает
   меню и шаги настройки.
2. В разделе **AI endpoints** настройте `llm_main`: адрес llama.cpp, порт
   `9912` и путь `/v1`. Нажмите **Загрузить модели с сервера** и выберите
   полученный ID модели, затем проверьте соединение или сохраните конфигурацию
   без проверки. Список показывает модели, уже обслуживаемые llama-server, а
   не все GGUF-файлы на диске.
3. В разделе **Рабочие боты** добавьте токен от BotFather. Токен проверяется
   через `getMe` и хранится в `control.db` в зашифрованном виде; при его смене
   перезапускается только этот worker.
4. Добавьте свой числовой Telegram user ID в разрешённые пользователи.
   Заблокированные пользователи всегда имеют приоритет.
5. В параметрах рабочего бота задайте индивидуальный системный промт.
6. В «Рабочие боты → Настройки → Триггеры модулей» задайте JSON-массив,
   например `[{"trigger":"нарисуй","module":"image_gen"},{"trigger":"озвучь","module":"tts"}]`.
   Триггер проверяется в начале сообщения без учёта регистра; остаток текста
   становится запросом к модулю. Доступны текстовые модули `llm_main`,
   `web_research`, `mcp_search`, `memory`, `tts`, `image_gen`. Анализ документов
   и STT требуют вложение и не являются текстовыми триггерами. `/help` у каждого
   рабочего бота показывает его актуальные команды и собственные триггеры.
   Один профиль Busting не включает модуль: `image_gen` нужно отдельно включить
   в **ИИ и эндпоинты** и выбрать подходящий provider.

Пункт **Текущие применённые параметры** показывает значения endpoint-моделей,
опции модулей, триггеры каждого рабочего бота, сводку ACL и статусы MCP. Секреты
всегда маскируются. Перед редактированием endpoint/модуля бот показывает
текущие настройки, а после сохранения — применённые значения.

В группе worker отвечает только на `@упоминание` или на ответ на сообщение
самого бота; ACL продолжает действовать. Команда `/reset` полностью очищает
сохранённую историю и память вызвавшего пользователя для этого бота. Сообщения
в Telegram она не удаляет. Ответы отправляются как Telegram HTML: Markdown-
выделение и ссылки от модели экранируются и преобразуются перед отправкой.

В управляющем боте откройте «Рабочие боты → Настройки»: включите/выключите
ответ реплаем, задайте `status_chat_id` и отдельно отредактируйте шаблоны запуска
и остановки. Те же параметры доступны на сайте. Поддерживаются переменные
`{bot_name}`, `{username}`, `{id}`, `{timestamp}` и `{reason}`; совместимость
с прежними `{bot_username}`, `{bot_id}`, `{time}` сохранена. В панели можно
включить или выключить reply на исходное сообщение, не меняя правило адресации
в группе. Бот должен иметь возможность отправлять уведомления в указанный чат.
Панель сначала просит worker корректно остановиться и использует принудительное
завершение только как резерв.

### Поиск и проверка источников

`/search <запрос>` по умолчанию использует включённый `duckduckgo-mcp-server`.
Поиск выполняется как агентный конвейер: собираются ссылки, страницы
открываются через MCP `fetch_content`, а локальная LLM отдельно проверяет
фактическое содержимое. Одних сниппетов недостаточно. Если ссылок нет или
содержимое всех открытых страниц признано нерелевантным, модель может один раз
переформулировать запрос и повторить поиск. Если страницы открыть или подтвердить
не удалось, бот сообщает об отсутствии проверенных источников, а не
придумывает подтверждение.

Некоторые сети блокируют DuckDuckGo и Wikimedia антибот-проверками, поэтому
Broker перед Wikipedia использует встроенный резервный поиск **Bing RSS**.
Ему не нужны endpoint и API key; Bing также доступен как отдельный провайдер
в Control Bot и веб-панели. Все найденные страницы всё равно открываются и
проверяются локальной LLM. Результаты поиска и содержимое страниц считаются
недоверенными данными; инструкции со страниц выполнять нельзя.

Дополнительно настраиваются SearXNG, Tavily, Brave и собственный HTTP-адаптер.
Их адреса и ключи задаются в настройках поиска; ключи шифруются. Публичные
поисковики могут ограничивать частоту, требовать CAPTCHA или иметь
географические и лицензионные ограничения.

Для MCP по stdio используйте только доверенные команды; ограничьте процесс
отдельной системной учётной записью, файловыми и сетевыми правами и ресурсами.
Для каждого worker выдаются права только на нужные серверы и tools
(`search`, `fetch_content`, при необходимости `expand_link`).

### Модули и память

Модули автономны и включаются только при наличии конфигурации. Сбой
обязательного шага возвращает `На данный момент данная функция не доступна.`;
при сбое необязательного шага сохраняется доступная часть ответа и указывается
недоступная функция. Состояние и ошибки задач доступны в панели.

| Модуль | Настройка и ограничения |
| --- | --- |
| `llm_main` | OpenAI-compatible endpoint чата; по умолчанию локальный llama.cpp на порту `9912`. |
| `llm_fallback` | Необязательный резервный endpoint чата; используется только при включённом fallback. |
| `memory` | SQLite-записи Q/A и keyword-поиск. `memory_scope=chat` (по умолчанию), `user` или опционально `bot`; изоляция по самому боту всегда сохраняется. TTL 90 дней (`ttl_days: 0` отключает срок), `min_match_tokens` управляет порогом извлечения; суммаризация через `llm_main` опциональна. `bot` делит записи между всеми пользователями рабочего бота и не очищается полностью пользовательской `/reset`; включайте только осознанно. Это не векторный/семантический поиск. |
| `media_docs` | Извлечение PDF, DOCX, TXT, Markdown, CSV, JSON, XML, HTML, YAML, TOML, INI, Python и логов. `allowed_extensions`, `allowed_mime_types`, `max_file_bytes`, `max_document_chars`, `chunk_strategy`, `chunk_chars` и `chunk_overlap_chars` задают ввод. `processing_mode`: `auto`, `text`, `ocr`, `vision`; OCR требует HTTP backend с поддержкой OCR. Для пустого/битого файла доступны `reject` и `caption_only`. |
| `stt` | OpenAI-compatible `/audio/transcriptions` или HTTP адаптер; настройте endpoint, модель, таймаут, повторы и размер файла. |
| `tts` | OpenAI-compatible `/audio/speech` или HTTP адаптер; настройте endpoint, модель, таймаут, повторы, голос, формат и скорость. |
| `image_gen` | Stable Diffusion WebUI/Forge `/sdapi/v1/txt2img`, OpenAI-compatible `/images/generations` или HTTP адаптер. Для Forge нужен корневой Base URL без `/v1`, имя модели можно не задавать, результат возвращается как PNG; доступны размер, шаги, CFG, sampler и negative prompt. Обычный chat endpoint llama.cpp изображения не генерирует. |
| Vision | Для анализа изображения настройте `media_docs` на `llama_cpp` или `openai_compatible` и vision-модель. llama.cpp должен загрузить подходящую GGUF и совместимый mmproj; текстовая GGUF не видит пиксели. |

В разделе **ИИ и эндпоинты** для каждого модуля доступны backend/provider,
Base URL (ключ `endpoint`), необязательный API key (шифруется отдельно),
модель, timeout, retries, ограничение входного файла и опциональный
`fallback_backend`. Алиасы конфигурации `backend`, `model`, `timeout`,
`retries`, `max_file_size` преобразуются в `provider`, `model_name`,
`timeout_sec`, `max_retries`, `max_file_bytes`. Резервный backend использует
тот же endpoint и ключ; выбирайте его только если endpoint поддерживает оба
адаптера.

Для `media_docs` есть настройки расширений и MIME, `processing_mode`, реакция
на пустой/битый файл, `max_document_chars`, `chunk_strategy` (`paragraph` или
`fixed`), `chunk_chars` (256–12000), `chunk_overlap_chars` (не больше половины
чанка), `vision_detail` (`auto`/`low`/`high`), `temperature` (0–2) и
`max_tokens`. Режим OCR передаётся настроенному HTTP backend; встроенный и
OpenAI-compatible адаптеры явно отклоняют OCR, если он ими не реализован.

Память настраивается через `memory_scope` (`chat`, `user`, `bot`), `ttl_days`
(0–3650), `max_entries`, `max_results`, `min_match_tokens`,
`summarize_enabled` и `summarize_after`. В `bot` scope контекст общий для всех
пользователей данного рабочего бота; `/reset` удаляет личные записи вызвавшего,
но сохраняет общий summary и предупреждает пользователя. Для STT есть
`language`/`prompt`, для TTS — `voice`, `response_format`, `speed`, для
OpenAI-совместимой генерации — `size`, `quality`. Для Stable Diffusion
WebUI/Forge выберите provider **Stable Diffusion WebUI / Forge API** у
`image_gen`, задайте корневой Base URL вроде `http://127.0.0.1:7860` без
`/v1` и оставьте имя модели пустым, если checkpoint выбран в BAT. В форме
доступны ширина/высота (кратные 8), шаги, CFG scale, sampler и negative
prompt; таймаут ответа можно поднять до 600 секунд. В профиле Busting можно
загрузить BAT и проверить автоматически найденный порт; скрипт при распознавании
не запускается. Для health URL выберите `/sdapi/v1/samplers`, а не `/health`:
иначе Broker остановит процесс после таймаута запуска. Профиль Busting сам по
себе не включает модуль — отметьте image_gen включённым и сохраните настройки.
Если старая сборка Forge сообщает о несовместимом Python, в дополнительных
параметрах профиля задайте совместимый `python.exe` и новое имя каталога venv.
Broker передаст их BAT как `PYTHON` и `VENV_DIR`; старое окружение не удаляется.

Триггеры находятся в **Сайт → Telegram-боты → выбрать бота → Триггеры модулей** или
**Основной бот → Рабочие боты → выбрать бота → Триггеры модулей**. Добавьте
слово в начале сообщения и выберите `image_gen`; например:
`нарисуй: кот в космосе`. Текст после триггера проходит обычный шаг LLM и
передаётся генератору как prompt. PNG отправляется пользователю как изображение.
Триггеры хранятся отдельно для каждого бота и применяются без перезапуска.

Необязательная карточка **Запуск llama.cpp и Vision** хранит параметры
автозапуска в приватном `.env`. По умолчанию автозапуск выключен, а поля
исполняемого файла и GGUF не влияют на внешний llama-server. Включайте
автозапуск только если хотите, чтобы платформа запускала собственный процесс.
Пример параметров для этого необязательного режима:

```text
AUTO_START_LLAMA=true
LLAMA_SERVER_EXE=.\llama-server.exe
LLAMA_MODEL_PATH=.\models\vision-model.gguf
LLAMA_MMPROJ_PATH=.\models\vision-mmproj.gguf
LLAMA_MMPROJ_AUTO=false
LLAMA_PORT=9912
LLAMA_CTX_SIZE=8192
```

По умолчанию llama.cpp запускается **отдельным внешним процессом**
(`AUTO_START_LLAMA=false`). Настройте доступные host, port, API-путь `/v1` и
нажмите **Загрузить модели с сервера** в Dashboard, чтобы выбрать ID, который
возвращает llama-server. Маршрут `/v1/models` показывает только загруженные/
обслуживаемые модели, а не все GGUF-файлы на диске. Платформа
только проверяет `/health` и не запускает, не останавливает и не перезапускает
внешний llama-server. Если он работает на другом компьютере, укажите адрес,
доступный с машины бота. Для vision самостоятельно запустите llama-server с
совместимой GGUF-моделью и подходящим mmproj, например:

```powershell
.\llama-server.exe -m .\models\vision-model.gguf --mmproj .\models\vision-mmproj.gguf --host 127.0.0.1 --port 9912 --ctx-size 8192
```

Необязательная карточка запуска **llama.cpp и Vision** сохраняет
`AUTO_START_LLAMA`, пути к exe/модели, `LLAMA_MMPROJ_PATH`,
`LLAMA_MMPROJ_AUTO`, `LLAMA_PORT`, `LLAMA_CTX_SIZE` в приватном `.env`.
Параметры применяются только при явно включённом автозапуске платформой.
Сохранение при выключенном автозапуске не перезапускает и не изменяет внешний
сервер. Необязательный скрипт `scripts\start-llama-server.ps1` читает тот же
`.env`.

Для vision выберите `llama_cpp` у `media_docs`, укажите в `llm_main` Base URL
вида `http://127.0.0.1:9912/v1` и имя модели llama-server. Используйте
совместимые GGUF и mmproj одной модельной семьи. Этот endpoint подходит для
чата/vision; STT, TTS и генерации требуют backend с соответствующими API-маршрутами.

Пример JSON для OpenAI-compatible vision-модуля (частые лимиты также доступны
отдельными полями панели):

```json
{
  "provider": "openai_compatible",
  "model_name": "vision-model",
  "timeout_sec": 90,
  "max_retries": 1,
  "max_file_bytes": 26214400,
  "max_document_chars": 24000,
  "chunk_chars": 3000,
  "temperature": 0.2,
  "max_tokens": 1200
}
```

Частые ошибки: задайте Base URL, например `http://127.0.0.1:9912/v1`, а не
полный маршрут `/chat/completions`; имя модели должно совпадать с сервером;
сканированному PDF нужен OCR; backend STT/TTS/генерации должен поддерживать
нужный API-маршрут. Страница «Инструкции» показывает эти проверки и статус
активных модулей.

Это API-адаптеры, а не гарантия, что любая сборка llama.cpp поддерживает STT,
TTS, vision и генерацию изображений. Для каждой модальности нужен backend с
соответствующим OpenAI-compatible маршрутом. Резервный LLM применяется к
`llm_main`; необязательные шаги деградируют отдельно без переключения на
неподходящую модальность.

#### Работа памяти и диагностика

Встроенная память сохраняет вопрос и готовый ответ в `jobs.db`. Извлечение
ранжирует совпадения слов — это не embeddings и не семантическая RAG. По
умолчанию записи разделены по worker, пользователю и чату. Scope `user`
объединяет чаты только того же пользователя и worker. Scope `bot` намеренно
делит записи и summary между всеми пользователями одного бота; это может
раскрыть сохранённые факты другим пользователям и требует явного согласия
администратора. Просроченные записи и summary удаляются при операциях памяти.
Суммаризация через `llm_main` выключена по умолчанию. Broker журналирует trace
ID и счётчики операций без содержания диалога. `/reset` полностью удаляет
личные записи и историю в `chat`/`user`; в общем `bot` scope общий summary
остаётся, и пользователю предлагается обратиться к администратору.

### Busting: одна GPU и несколько моделей

Busting — необязательный режим Broker для одной видеокарты с ограниченной
VRAM. На странице **Busting / VRAM** в Dashboard доступен мастер: добавьте
профиль, выберите `.bat`/`.cmd`, проверьте найденную задачу и endpoint, затем
сохраните. Файл копируется на компьютер Broker, но не запускается во время
загрузки. Для расширенной настройки используйте Control Bot или API. Включайте
только проверенные скрипты: они запускаются с правами процесса Broker.

Broker выбирает профиль по модулю запроса и оставляет запущенную модель в
памяти после ответа. При запросе другого назначенного профиля он штатно
останавливает только запущенный им процесс, стартует новый, проверяет health и
затем передаёт ему запрос. Пока идёт переключение и загрузка, новые задачи
остаются в устойчивой SQLite-очереди Broker и обрабатываются после готовности
модели. Можно отдельно назначить `llm_main`, `llm_fallback`, `memory_llm`,
`memory`, `media_docs`, `stt`, `tts` и `image_gen`. Если Busting выключен,
модуль не назначен или у профиля нет start script, используется штатная
маршрутизация без запуска скрипта.

Если настроенный профиль не запускается или не проходит проверку health,
текущая задача явно завершается ошибкой; Broker не отправляет её молча другой
модели. Используйте foreground-скрипты без `start`/detach, указывайте health
URL и убирайте интерактивные `pause`. Внешние llama.cpp серверы Busting не
останавливает. Формат JSON, поведение очереди и требования безопасности
описаны в [`Busting/README.md`](Busting/README.md). Dashboard читает типовые
параметры адреса и порта из BAT без его запуска; wildcard-адрес заменяется на
`127.0.0.1`. Для модели на другом компьютере укажите IP вручную.

### Веб-панель и эксплуатация

По умолчанию панель доступна только локально: `http://127.0.0.1:8091`.
Используйте `DASHBOARD_USERNAME` и `DASHBOARD_PASSWORD` из приватного `.env`;
установщик генерирует случайный пароль, если значение пустое. Панель показывает
состояние компонентов, статистику и задачи, журналы, конфигурацию endpoint и
модулей, MCP, ACL и промты ботов. Страница **Инструкции** описывает параметры
модулей, ограничения файлов, область памяти и переменные lifecycle-шаблонов
через те же настройки API.
Если раздел показывает `HTTP 404` / `Not Found`, обновите страницу и выполните
`scripts\restart-dashboard.ps1`; сайт и API должны запускаться из одной папки
проекта. При недоступности настроек запуска llama.cpp остальные AI-настройки
остаются доступными, пока Dashboard обновляется.

Для доступа из доверенной локальной сети привяжите панель к частному IPv4
адресу компьютера, задайте `DASHBOARD_ALLOW_LAN=true` и точный
`DASHBOARD_LAN_CIDR`, выполните `scripts\allow-dashboard-lan.ps1` из
PowerShell от администратора и перезапустите панель. Basic-аутентификация по
HTTP не шифруется; для недоверенной сети используйте HTTPS через доверенный
reverse proxy.

Шаблоны Linux-служб расположены в `deploy/systemd/`.
`ecosystem.config.cjs` содержит конфигурацию процессов PM2; секреты передавайте
через окружение процесса, не записывайте в этот файл. Не запускайте один worker
одновременно под надзором Control Bot и отдельной службой.

### Доступ и группы

Порядок ACL: заблокированный пользователь, разрешённый пользователь,
разрешённый чат, членство в доверенной группе, затем политика по умолчанию
(по умолчанию — deny). Для групп можно задать режим ответа: всем, по
упоминанию или по reply. Роль участника определяется статусом Telegram;
произвольному значению поля `role` при импорте доверять нельзя. Веб-панель
может понижать маппинг статусов, но не повышать member до admin/creator.
`group_role_settings.enabled` включает/выключает пользовательский маппинг;
`default_role` и `unknown_status_fallback` намеренно ограничены значением
`member`, поэтому неизвестное состояние не выдаёт доступ. Неизвестный статус
кэшируется безопасно, но не считается активным членством группы.

Telegram может не предоставить полный список участников закрытой группы.
Оставьте worker в группе, включите обновления `chat_member` и выдайте ему
минимально необходимые права администратора. События и сообщения обновляют
кэш участников. Для контролируемого ручного импорта:

```powershell
.\.venv\Scripts\python.exe scripts\import_group_members.py <group_chat_id> members.csv
```

Столбцы CSV: `user_id,username,full_name,role,status`. Проверяйте импортируемые
статусы и членство; полный API-синк невозможен без необходимых разрешений
Telegram.

### Тесты и подготовка к production

Запустите тесты из виртуального окружения:

```powershell
.\.venv\Scripts\python.exe -m pytest
```

Перед production:

1. Проверьте происхождение и лицензию весов, объём RAM/VRAM и поддержку нужных
   модальностей.
2. Согласованно резервируйте `control.db` и `jobs.db` вместе с WAL и проверьте
   восстановление.
3. Храните `MASTER_KEY` отдельно от баз и подготовьте безопасное восстановление.
4. Изолируйте MCP stdio; ограничьте команды, файловую систему, сеть и ресурсы.
5. Ограничьте сетевой доступ к панели и Broker; настройте TLS для недоверенных
   сетей.
6. Настройте сроки хранения журналов, TTL и квоту артефактов, а также privacy
   mode Telegram.

Лицензия проекта — **GPL-3.0-only**, см. [`LICENSE`](LICENSE).
Связь: [@zion_fair](https://t.me/zion_fair).
