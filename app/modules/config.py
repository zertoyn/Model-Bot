from __future__ import annotations

from typing import Any

MODULE_PROVIDERS = {
    "memory": {"builtin", "http"},
    "media_docs": {"http", "builtin", "openai_compatible", "llama_cpp"},
    "stt": {"http", "openai_compatible"},
    "image_gen": {"http", "openai_compatible", "stable_diffusion_webui"},
    "tts": {"http", "openai_compatible"},
}

DOCUMENT_EXTENSIONS = {
    ".pdf", ".docx", ".html", ".htm", ".txt", ".md", ".csv", ".json",
    ".xml", ".log", ".py", ".yaml", ".yml", ".toml", ".ini",
}
MEDIA_EXTENSIONS = {
    "media_docs": DOCUMENT_EXTENSIONS | {".jpg", ".jpeg", ".png", ".webp", ".gif"},
    "stt": {".wav", ".mp3", ".ogg", ".oga", ".m4a", ".flac", ".webm", ".audio"},
    "image_gen": set(),
    "tts": set(),
    "memory": set(),
}
ALIASES = {
    "backend": "provider",
    "model": "model_name",
    "timeout": "timeout_sec",
    "retries": "max_retries",
    "max_file_size": "max_file_bytes",
}
DOCUMENT_MIMES = [
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/json",
    "application/xml",
    "application/x-yaml",
    "application/x-python-code",
    "text/csv",
    "text/html",
    "text/markdown",
    "text/plain",
    "text/xml",
    "text/yaml",
]
AUDIO_EXTENSIONS = [".wav", ".mp3", ".ogg", ".oga", ".m4a", ".flac", ".webm", ".audio"]
AUDIO_MIMES = [
    "application/octet-stream",
    "audio/aac",
    "audio/flac",
    "audio/mp4",
    "audio/mpeg",
    "audio/ogg",
    "audio/wav",
    "audio/webm",
    "audio/x-wav",
]


def default_module_config(module: str) -> dict[str, Any]:
    if module not in MODULE_PROVIDERS:
        raise ValueError(f"Unknown configurable module '{module}'")
    provider = {
        "memory": "builtin",
        "media_docs": "builtin",
        "stt": "http",
        "image_gen": "http",
        "tts": "http",
    }[module]
    defaults: dict[str, Any] = {
        "provider": provider,
        "timeout_sec": 90,
        "max_retries": 1,
        "max_file_bytes": 25 * 1024 * 1024,
    }
    if module == "media_docs":
        defaults.update(
            {
                "max_document_chars": 24000,
                "chunk_chars": 3000,
                "chunk_overlap_chars": 0,
                "chunk_strategy": "paragraph",
                "processing_mode": "auto",
                "vision_detail": "auto",
                "empty_file_behavior": "reject",
                "corrupt_file_behavior": "reject",
                "allowed_extensions": sorted(
                    DOCUMENT_EXTENSIONS | {".jpg", ".jpeg", ".png", ".webp", ".gif"}
                ),
                "allowed_mime_types": sorted(
                    set(DOCUMENT_MIMES)
                    | {"image/jpeg", "image/png", "image/webp", "image/gif"}
                ),
                "temperature": 0.2,
                "max_tokens": 1200,
            }
        )
    elif module == "stt":
        defaults.update(
            {"allowed_extensions": AUDIO_EXTENSIONS, "allowed_mime_types": AUDIO_MIMES}
        )
    elif module == "memory":
        defaults.update(
            {
                "memory_scope": "chat",
                "ttl_days": 90,
                "max_entries": 1000,
                "max_results": 3,
                "min_match_tokens": 1,
                "summarize_enabled": False,
                "summarize_after": 12,
            }
        )
    elif module == "image_gen":
        defaults.update(
            {
                "width": 1024,
                "height": 1024,
                "steps": 20,
                "cfg_scale": 7.0,
                "negative_prompt": "",
                "sampler_name": "Euler a",
            }
        )
    return defaults

INTEGER_LIMITS = {
    "max_retries": (0, 5),
    "max_file_bytes": (1, 25 * 1024 * 1024),
    "max_document_chars": (1, 100_000),
    "chunk_chars": (256, 12_000),
    "chunk_overlap_chars": (0, 2_000),
    "max_tokens": (1, 32_768),
    "max_entries": (1, 10_000),
    "max_results": (1, 5),
    "min_match_tokens": (1, 12),
    "ttl_days": (0, 3_650),
    "summarize_after": (4, 500),
    "width": (64, 2048),
    "height": (64, 2048),
    "steps": (1, 150),
}


def validate_module_config(module: str, config: dict[str, Any]) -> dict[str, Any]:
    if module not in MODULE_PROVIDERS:
        raise ValueError(f"Unknown configurable module '{module}'")
    if not isinstance(config, dict):
        raise ValueError("Module config must be an object")

    normalized = dict(config)
    for alias, canonical in ALIASES.items():
        if alias not in normalized:
            continue
        if canonical in normalized and normalized[canonical] != normalized[alias]:
            raise ValueError(f"{alias} conflicts with {canonical}")
        normalized[canonical] = normalized.pop(alias)
    normalized = {**default_module_config(module), **normalized}

    provider = normalized.get("provider")
    if provider is not None:
        if not isinstance(provider, str) or provider not in MODULE_PROVIDERS[module]:
            raise ValueError(f"Unsupported provider for {module}")
    fallback = normalized.get("fallback_backend")
    if fallback == "":
        normalized.pop("fallback_backend", None)
        fallback = None
    if fallback is not None:
        if (
            not isinstance(fallback, str)
            or fallback not in MODULE_PROVIDERS[module]
            or fallback == provider
        ):
            raise ValueError(f"Unsupported fallback_backend for {module}")

    for key, (minimum, maximum) in INTEGER_LIMITS.items():
        if key not in normalized:
            continue
        value = normalized[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer")
        if not minimum <= value <= maximum:
            raise ValueError(f"{key} must be between {minimum} and {maximum}")
    if module == "image_gen":
        for key in ("width", "height"):
            if normalized[key] % 8:
                raise ValueError(f"{key} must be divisible by 8")

    if "timeout_sec" in normalized:
        timeout = normalized["timeout_sec"]
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("timeout_sec must be numeric")
        if not 1 <= float(timeout) <= 600:
            raise ValueError("timeout_sec must be between 1 and 600")
        normalized["timeout_sec"] = float(timeout)

    if "temperature" in normalized:
        temperature = normalized["temperature"]
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
            raise ValueError("temperature must be numeric")
        if not 0 <= float(temperature) <= 2:
            raise ValueError("temperature must be between 0 and 2")
        normalized["temperature"] = float(temperature)
    if "cfg_scale" in normalized:
        cfg_scale = normalized["cfg_scale"]
        if isinstance(cfg_scale, bool) or not isinstance(cfg_scale, (int, float)):
            raise ValueError("cfg_scale must be numeric")
        if not 0 <= float(cfg_scale) <= 30:
            raise ValueError("cfg_scale must be between 0 and 30")
        normalized["cfg_scale"] = float(cfg_scale)
    if "negative_prompt" in normalized and (
        not isinstance(normalized["negative_prompt"], str)
        or len(normalized["negative_prompt"]) > 12000
    ):
        raise ValueError("negative_prompt must be a string of at most 12000 characters")

    chunk_chars = int(normalized.get("chunk_chars", 3000))
    overlap = int(normalized.get("chunk_overlap_chars", 0))
    if overlap >= chunk_chars:
        raise ValueError("chunk_overlap_chars must be smaller than chunk_chars")
    if overlap > chunk_chars // 2:
        raise ValueError("chunk_overlap_chars cannot exceed half of chunk_chars")
    for key, allowed in (
        ("chunk_strategy", {"paragraph", "fixed"}),
        ("processing_mode", {"auto", "text", "ocr", "vision"}),
        ("vision_detail", {"auto", "low", "high"}),
    ):
        if key in normalized and (
            not isinstance(normalized[key], str) or normalized[key] not in allowed
        ):
            raise ValueError(f"Invalid {key}")
    for key in ("allowed_extensions",):
        if key in normalized:
            values = normalized[key]
            if not isinstance(values, list) or not values:
                raise ValueError(f"{key} must be a non-empty array")
            if any(
                not isinstance(item, str)
                or not item.startswith(".")
                or len(item) > 16
                or not item[1:].isalnum()
                for item in values
            ):
                raise ValueError(f"{key} must contain file extensions such as .pdf")
            extensions = {item.casefold() for item in values}
            unsupported = extensions - MEDIA_EXTENSIONS[module]
            if unsupported:
                raise ValueError(
                    f"{key} contains unsupported extensions: {', '.join(sorted(unsupported))}"
                )
            normalized[key] = sorted(extensions)
    if "allowed_mime_types" in normalized:
        values = normalized["allowed_mime_types"]
        if not isinstance(values, list) or not values:
            raise ValueError("allowed_mime_types must be a non-empty array")
        if any(
            not isinstance(item, str)
            or "/" not in item
            or len(item) > 127
            or any(char.isspace() for char in item)
            for item in values
        ):
            raise ValueError("allowed_mime_types must contain MIME types")
        normalized["allowed_mime_types"] = sorted(
            {item.casefold() for item in values}
        )
    for key in ("empty_file_behavior", "corrupt_file_behavior"):
        if key in normalized and (
            not isinstance(normalized[key], str)
            or normalized[key] not in {"reject", "caption_only"}
        ):
            raise ValueError(f"{key} must be 'reject' or 'caption_only'")
    if "mmproj_path" in normalized:
        value = normalized["mmproj_path"]
        if not isinstance(value, str) or len(value) > 1000:
            raise ValueError("mmproj_path must be a string of at most 1000 characters")

    if "memory_scope" in normalized:
        memory_scope = normalized["memory_scope"]
        if not isinstance(memory_scope, str) or memory_scope not in {"chat", "user", "bot"}:
            raise ValueError("memory_scope must be 'chat', 'user', or 'bot'")
    if "summarize_enabled" in normalized and not isinstance(normalized["summarize_enabled"], bool):
        raise ValueError("summarize_enabled must be a boolean")

    for key in (
        "model_name", "language", "prompt", "voice", "size", "quality",
        "endpoint", "response_format", "processing_mode", "sampler_name",
    ):
        value = normalized.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > 500):
            raise ValueError(f"{key} must be a string of at most 500 characters")

    return normalized
