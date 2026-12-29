from __future__ import annotations

import sqlite3
import json
from dataclasses import dataclass

ROLE_LEVEL = {"member": 1, "admin": 2, "creator": 3}
STATUS_MAX_ROLE = {
    "member": "member",
    "administrator": "admin",
    "creator": "creator",
    "restricted": "member",
    "left": "member",
    "kicked": "member",
    "unknown": "member",
}
DEFAULT_ROLE_MAPPING = dict(STATUS_MAX_ROLE)
DEFAULT_ROLE_SETTINGS = {
    "enabled": True,
    "default_role": "member",
    "unknown_status_fallback": "member",
}


def validate_role_mapping(value: dict[str, str]) -> dict[str, str]:
    required = set(STATUS_MAX_ROLE) - {"unknown"}
    if not required.issubset(value) or set(value) - set(STATUS_MAX_ROLE):
        raise ValueError("Role mapping must define known Telegram statuses only")
    for status, role in value.items():
        if role not in ROLE_LEVEL:
            raise ValueError(f"Unsupported role for Telegram status '{status}'")
        if ROLE_LEVEL[role] > ROLE_LEVEL[STATUS_MAX_ROLE[status]]:
            raise ValueError(f"Role mapping cannot escalate Telegram status '{status}'")
    return dict(value)


def validate_role_settings(value: dict[str, object]) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("Group role settings must be an object")
    enabled = value.get("enabled", True)
    default_role = value.get("default_role", "member")
    fallback = value.get("unknown_status_fallback", "member")
    if not isinstance(enabled, bool):
        raise ValueError("Group role mapping enabled must be a boolean")
    if default_role != "member" or fallback != "member":
        raise ValueError("Default and unknown-status fallback roles must remain member")
    return {
        "enabled": enabled,
        "default_role": "member",
        "unknown_status_fallback": "member",
    }


def role_for_status(db: sqlite3.Connection, status: str) -> str:
    mapping = DEFAULT_ROLE_MAPPING
    settings = DEFAULT_ROLE_SETTINGS
    row = db.execute(
        "SELECT value FROM system_meta WHERE key='group_role_mapping'"
    ).fetchone()
    if row:
        try:
            stored = json.loads(row["value"])
            if isinstance(stored, dict):
                mapping = validate_role_mapping(stored)
        except (json.JSONDecodeError, TypeError, ValueError):
            mapping = DEFAULT_ROLE_MAPPING
    settings_row = db.execute(
        "SELECT value FROM system_meta WHERE key='group_role_settings'"
    ).fetchone()
    if settings_row:
        try:
            stored_settings = json.loads(settings_row["value"])
            if isinstance(stored_settings, dict):
                settings = validate_role_settings(stored_settings)
        except (json.JSONDecodeError, TypeError, ValueError):
            settings = DEFAULT_ROLE_SETTINGS
    if not settings["enabled"]:
        mapping = DEFAULT_ROLE_MAPPING
    return mapping.get(
        status,
        str(settings["unknown_status_fallback"] or settings["default_role"]),
    )


@dataclass(frozen=True)
class AccessDecision:
    allowed: bool
    reason: str


class ACLEngine:
    def __init__(self, db: sqlite3.Connection, default_policy: str | None = None) -> None:
        if default_policy is None:
            row = db.execute(
                "SELECT value FROM system_meta WHERE key='default_policy'"
            ).fetchone()
            default_policy = row["value"] if row else "deny"
        if default_policy not in {"allow", "deny"}:
            raise ValueError("default_policy must be 'allow' or 'deny'")
        self.db = db
        self.default_policy = default_policy

    def check(
        self,
        user_id: int,
        chat_id: int,
        *,
        is_private: bool,
        mentioned: bool = False,
        is_reply: bool = False,
    ) -> AccessDecision:
        if self.db.execute("SELECT 1 FROM blocked_users WHERE user_id=?", (user_id,)).fetchone():
            return AccessDecision(False, "blocked_user")
        if self.db.execute("SELECT 1 FROM allowed_users WHERE user_id=?", (user_id,)).fetchone():
            return AccessDecision(True, "allowed_user")
        allowed_chat = self.db.execute(
            "SELECT response_mode FROM allowed_chats WHERE chat_id=?", (chat_id,)
        ).fetchone()
        if allowed_chat:
            mode = allowed_chat["response_mode"]
            if mode == "all" or (mode == "mention" and mentioned) or (mode == "reply" and is_reply):
                return AccessDecision(True, "allowed_chat")
        group_id = chat_id
        if is_private:
            trusted = self.db.execute(
                "SELECT chat_id,min_role,allow_dm FROM trusted_groups WHERE allow_dm=1"
            ).fetchall()
            for group in trusted:
                member = self.db.execute(
                    "SELECT role,status FROM group_members_cache WHERE group_chat_id=? AND user_id=?",
                    (group["chat_id"], user_id),
                ).fetchone()
                if (
                    member
                    and member["status"] in {"member", "administrator", "creator"}
                    and ROLE_LEVEL.get(member["role"], 0) >= ROLE_LEVEL.get(group["min_role"], 99)
                ):
                    return AccessDecision(True, "trusted_group_member_dm")
        else:
            trusted = self.db.execute(
                "SELECT min_role FROM trusted_groups WHERE chat_id=?", (group_id,)
            ).fetchone()
            member = self.db.execute(
                "SELECT role,status FROM group_members_cache WHERE group_chat_id=? AND user_id=?",
                (group_id, user_id),
            ).fetchone()
            if (
                trusted
                and member
                and member["status"] in {"member", "administrator", "creator"}
                and ROLE_LEVEL.get(member["role"], 0) >= ROLE_LEVEL.get(trusted["min_role"], 99)
            ):
                return AccessDecision(True, "trusted_group_member")
        return AccessDecision(self.default_policy == "allow", "default_policy")

    def cache_member(
        self,
        group_chat_id: int,
        user_id: int,
        username: str,
        full_name: str,
        role: str,
        status: str,
    ) -> None:
        if role not in ROLE_LEVEL:
            raise ValueError(f"Unknown member role: {role}")
        if status not in STATUS_MAX_ROLE:
            raise ValueError(f"Unknown Telegram membership status: {status}")
        if ROLE_LEVEL[role] > ROLE_LEVEL[STATUS_MAX_ROLE[status]]:
            raise ValueError(f"Role '{role}' exceeds Telegram membership status '{status}'")
        self.db.execute(
            """INSERT INTO group_members_cache
            (group_chat_id,user_id,username,full_name,role,status,updated_at)
            VALUES(?,?,?,?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(group_chat_id,user_id) DO UPDATE SET
            username=excluded.username,full_name=excluded.full_name,role=excluded.role,
            status=excluded.status,updated_at=CURRENT_TIMESTAMP""",
            (group_chat_id, user_id, username, full_name, role, status),
        )
