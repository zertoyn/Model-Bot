from __future__ import annotations

import re


def sanitize_output(value: str, max_chars: int = 12000) -> str:
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)
    text = re.sub(r"(?i)(api[_-]?key|token|password|secret)\s*[:=]\s*\S+", r"\1=[REDACTED]", text)
    return text[:max_chars]
