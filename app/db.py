from __future__ import annotations

import sqlite3
from pathlib import Path

CONTROL_SCHEMA = """
CREATE TABLE IF NOT EXISTS bots (
  bot_id TEXT PRIMARY KEY, token_enc TEXT NOT NULL, username TEXT,
  system_prompt TEXT NOT NULL DEFAULT '',
  triggers_json TEXT NOT NULL DEFAULT '[]',
  status_chat_id INTEGER NOT NULL DEFAULT 0,
  startup_message TEXT NOT NULL DEFAULT '',
  shutdown_message TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS ai_endpoints (
  slot TEXT PRIMARY KEY, host TEXT NOT NULL, port INTEGER NOT NULL,
  base_path TEXT NOT NULL DEFAULT '/v1', api_key_enc TEXT NOT NULL DEFAULT '',
  model_name TEXT NOT NULL, timeout_sec REAL NOT NULL DEFAULT 60,
  max_retries INTEGER NOT NULL DEFAULT 1, allow_fallback INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS ai_endpoint_presets (
  preset_id TEXT PRIMARY KEY, name TEXT NOT NULL, config_json TEXT NOT NULL,
  api_key_enc TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS mcp_servers (
  server_id TEXT PRIMARY KEY, name TEXT NOT NULL, transport TEXT NOT NULL,
  endpoint TEXT NOT NULL DEFAULT '', command TEXT NOT NULL DEFAULT '',
  env_enc TEXT NOT NULL DEFAULT '', headers_enc TEXT NOT NULL DEFAULT '',
  tools_json TEXT NOT NULL DEFAULT '[]', enabled INTEGER NOT NULL DEFAULT 1,
  timeout_sec REAL NOT NULL DEFAULT 15, max_output_chars INTEGER NOT NULL DEFAULT 12000,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS mcp_search_config (
  id INTEGER PRIMARY KEY CHECK(id=1), engine TEXT NOT NULL DEFAULT 'duckduckgo',
  base_url TEXT NOT NULL DEFAULT '', endpoint TEXT NOT NULL DEFAULT '',
  api_key_enc TEXT NOT NULL DEFAULT '',
  max_results INTEGER NOT NULL DEFAULT 5, language TEXT NOT NULL DEFAULT 'en',
  safe_search INTEGER NOT NULL DEFAULT 1, allowed_domains TEXT NOT NULL DEFAULT '[]',
  blocked_domains TEXT NOT NULL DEFAULT '[]', cache_ttl_sec INTEGER NOT NULL DEFAULT 300,
  enabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS module_settings (
  module_id TEXT PRIMARY KEY, endpoint TEXT NOT NULL DEFAULT '',
  api_key_enc TEXT NOT NULL DEFAULT '', config_json TEXT NOT NULL DEFAULT '{}',
  enabled INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS busting_config (
  id INTEGER PRIMARY KEY CHECK(id=1),
  config_json TEXT NOT NULL DEFAULT '{"enabled":false,"profiles":[]}',
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS bot_mcp_permissions (
  bot_id TEXT NOT NULL, server_id TEXT NOT NULL, allowlist TEXT NOT NULL DEFAULT '[]',
  denylist TEXT NOT NULL DEFAULT '[]', PRIMARY KEY(bot_id,server_id)
);
CREATE TABLE IF NOT EXISTS admin_users (
  user_id INTEGER PRIMARY KEY, role TEXT NOT NULL,
  can_edit_ai_keys INTEGER NOT NULL DEFAULT 0, can_edit_endpoints INTEGER NOT NULL DEFAULT 0,
  can_manage_mcp INTEGER NOT NULL DEFAULT 0, can_manage_bots INTEGER NOT NULL DEFAULT 0,
  can_edit_acl INTEGER NOT NULL DEFAULT 0, can_view_logs INTEGER NOT NULL DEFAULT 0,
  can_purge_artifacts INTEGER NOT NULL DEFAULT 0, can_manage_admins INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS allowed_chats (chat_id INTEGER PRIMARY KEY, response_mode TEXT NOT NULL DEFAULT 'all');
CREATE TABLE IF NOT EXISTS allowed_users (user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS blocked_users (user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS trusted_groups (
  chat_id INTEGER PRIMARY KEY, min_role TEXT NOT NULL DEFAULT 'member',
  allow_dm INTEGER NOT NULL DEFAULT 0, sync_interval_sec INTEGER NOT NULL DEFAULT 3600
);
CREATE TABLE IF NOT EXISTS group_members_cache (
  group_chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT NOT NULL DEFAULT '',
  full_name TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT 'member',
  status TEXT NOT NULL DEFAULT 'member', updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(group_chat_id,user_id)
);
CREATE TABLE IF NOT EXISTS acl_audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, chat_id INTEGER,
  decision TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS system_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT OR IGNORE INTO system_meta(key,value) VALUES ('config_version','0');
INSERT OR IGNORE INTO system_meta(key,value) VALUES ('default_policy','deny');
INSERT OR IGNORE INTO system_meta(key,value) VALUES (
  'group_role_mapping',
  '{"member":"member","administrator":"admin","creator":"creator","restricted":"member","left":"member","kicked":"member","unknown":"member"}'
);
INSERT OR IGNORE INTO system_meta(key,value) VALUES (
  'group_role_settings',
  '{"enabled":true,"default_role":"member","unknown_status_fallback":"member"}'
);
CREATE TABLE IF NOT EXISTS mcp_search_cache (
  cache_key TEXT PRIMARY KEY, result_json TEXT NOT NULL, expires_at REAL NOT NULL
);
"""

JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL, hop_count INTEGER NOT NULL,
  bot_id TEXT NOT NULL, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
  stage TEXT NOT NULL, status TEXT NOT NULL, priority TEXT NOT NULL,
  payload_json TEXT NOT NULL, result_json TEXT, error_text TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS memory_entries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  bot_id TEXT NOT NULL,
  user_id INTEGER NOT NULL,
  chat_id INTEGER NOT NULL,
  query TEXT NOT NULL,
  answer TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_memory_entries_scope
ON memory_entries(bot_id,user_id,id DESC);
CREATE INDEX IF NOT EXISTS idx_memory_entries_chat_scope
ON memory_entries(bot_id,user_id,chat_id,id DESC);
CREATE TABLE IF NOT EXISTS memory_summaries (
  bot_id TEXT NOT NULL,
  user_id INTEGER NOT NULL,
  chat_id INTEGER NOT NULL,
  summary TEXT NOT NULL,
  last_entry_id INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(bot_id,user_id,chat_id)
);
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=15, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=15000")
    return connection


def migrate(control_path: Path, jobs_path: Path) -> None:
    with connect(control_path) as db:
        db.executescript(CONTROL_SCHEMA)
        db.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(1)")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(mcp_search_config)")}
        if "endpoint" not in columns:
            db.execute("ALTER TABLE mcp_search_config ADD COLUMN endpoint TEXT NOT NULL DEFAULT ''")
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(2)")
        preset_columns = {row["name"] for row in db.execute("PRAGMA table_info(ai_endpoint_presets)")}
        if "api_key_enc" not in preset_columns:
            db.execute("ALTER TABLE ai_endpoint_presets ADD COLUMN api_key_enc TEXT NOT NULL DEFAULT ''")
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(3)")
        mcp_columns = {row["name"] for row in db.execute("PRAGMA table_info(mcp_servers)")}
        if "max_output_chars" not in mcp_columns:
            db.execute("ALTER TABLE mcp_servers ADD COLUMN max_output_chars INTEGER NOT NULL DEFAULT 12000")
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(4)")
        bot_columns = {row["name"] for row in db.execute("PRAGMA table_info(bots)")}
        if "system_prompt" not in bot_columns:
            db.execute("ALTER TABLE bots ADD COLUMN system_prompt TEXT NOT NULL DEFAULT ''")
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(5)")
        mcp_default_migration = db.execute(
            "SELECT 1 FROM schema_migrations WHERE version=6"
        ).fetchone()
        if mcp_default_migration is None:
            db.execute(
                """INSERT OR IGNORE INTO mcp_servers
                (server_id,name,transport,command,tools_json,enabled,timeout_sec,max_output_chars)
                VALUES(
                    'duckduckgo','DuckDuckGo Search','stdio','duckduckgo-mcp-server',
                    '[]',1,60,12000
                )"""
            )
            db.execute(
                """INSERT OR IGNORE INTO bot_mcp_permissions
                (bot_id,server_id,allowlist,denylist)
                SELECT bot_id,'duckduckgo','["search","fetch_content","expand_link"]','[]'
                FROM bots"""
            )
            db.execute(
                "UPDATE system_meta SET value=CAST(value AS INTEGER)+1 WHERE key='config_version'"
            )
            db.execute("INSERT INTO schema_migrations(version) VALUES(6)")
        lifecycle_columns = {row["name"] for row in db.execute("PRAGMA table_info(bots)")}
        for name, declaration in (
            ("status_chat_id", "INTEGER NOT NULL DEFAULT 0"),
            ("startup_message", "TEXT NOT NULL DEFAULT ''"),
            ("shutdown_message", "TEXT NOT NULL DEFAULT ''"),
            ("reply_to_message", "INTEGER NOT NULL DEFAULT 1"),
        ):
            if name not in lifecycle_columns:
                db.execute(f"ALTER TABLE bots ADD COLUMN {name} {declaration}")
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(7)")
        db.execute(
            "INSERT OR IGNORE INTO system_meta(key,value) VALUES('group_role_mapping',?)",
            ('{"member":"member","administrator":"admin","creator":"creator","restricted":"member","left":"member","kicked":"member","unknown":"member"}',),
        )
        db.execute(
            "INSERT OR IGNORE INTO system_meta(key,value) VALUES('group_role_settings',?)",
            ('{"enabled":true,"default_role":"member","unknown_status_fallback":"member"}',),
        )
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(8)")
        trigger_columns = {row["name"] for row in db.execute("PRAGMA table_info(bots)")}
        if "triggers_json" not in trigger_columns:
            db.execute("ALTER TABLE bots ADD COLUMN triggers_json TEXT NOT NULL DEFAULT '[]'")
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(9)")
        db.execute(
            """INSERT OR IGNORE INTO busting_config(id,config_json)
            VALUES(1,'{"enabled":false,"profiles":[]}')"""
        )
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(10)")
    with connect(jobs_path) as db:
        db.executescript(JOBS_SCHEMA)
        db.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(1)")


def bump_config_version(db: sqlite3.Connection) -> int:
    db.execute(
        "UPDATE system_meta SET value=CAST(value AS INTEGER)+1 WHERE key='config_version'"
    )
    row = db.execute("SELECT value FROM system_meta WHERE key='config_version'").fetchone()
    return int(row["value"])
