from __future__ import annotations

import re
from typing import Any


TRIGGER_MODULES = frozenset({
    "llm_main",
    "web_research",
    "mcp_search",
    "memory",
    "tts",
    "image_gen",
})
_TRIGGER_WORD = re.compile(r"^[\w-]{1,32}$", re.UNICODE)


def validate_bot_triggers(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError("Triggers must be a list with no more than 20 entries")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {"trigger", "module"}:
            raise ValueError("Each trigger must contain exactly trigger and module")
        trigger = item["trigger"]
        module = item["module"]
        if not isinstance(trigger, str) or not _TRIGGER_WORD.fullmatch(trigger):
            raise ValueError("Trigger must be 1–32 letters, digits, underscores, or hyphens")
        if not isinstance(module, str) or module not in TRIGGER_MODULES:
            raise ValueError(f"Module must be one of: {', '.join(sorted(TRIGGER_MODULES))}")
        normalized = trigger.casefold()
        if normalized in seen:
            raise ValueError("Trigger words must be unique, ignoring case")
        seen.add(normalized)
        result.append({"trigger": trigger, "module": module})
    return result


def match_bot_trigger(text: str, triggers: list[dict[str, str]]) -> tuple[str, str] | None:
    stripped = text.lstrip()
    folded = stripped.casefold()
    for entry in triggers:
        word = entry["trigger"]
        prefix = word.casefold()
        if not folded.startswith(prefix):
            continue
        if len(stripped) > len(word) and (
            stripped[len(word)].isalnum() or stripped[len(word)] == "_"
        ):
            continue
        context = stripped[len(word):].lstrip(" \t\r\n,:;.!?—-")
        return entry["module"], context
    return None
