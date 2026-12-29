from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def detect_start_script_defaults(filename: str, content: bytes) -> dict[str, str | int]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("cp1251", errors="replace")

    file_name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    sample = f"{file_name} {text}".lower()
    forge_webui = any(
        term in sample
        for term in ("webui.bat", "stable-diffusion", "stable diffusion", "--ckpt")
    )
    if any(term in sample for term in ("gigaam", "stt", "speech", "audio", "аудио", "реч")):
        module, default_port, api_path = "stt", 9915, ""
    elif any(term in sample for term in ("tts", "synth", "озвуч", "синтез")):
        module, default_port, api_path = "tts", 9916, ""
    elif forge_webui:
        module, default_port, api_path = "image_gen", 7860, ""
    elif any(term in sample for term in ("image_gen", "image-gen", "txt2img", "генерац")):
        module, default_port, api_path = "image_gen", 9917, ""
    elif any(term in sample for term in ("mmproj", "vision", "обработ", "изображ", "документ")):
        module, default_port, api_path = "media_docs", 9914, "/v1"
    else:
        module, default_port, api_path = "llm_main", 9912, "/v1"

    port_match = re.search(r"(?i)--port(?:\s+|=)[\"']?(\d{1,5})", text)
    if not port_match:
        port_match = re.search(
            r"(?im)^\s*(?:set\s+)?(?:\"?\s*)?(?:GIGAAM_PORT|LLAMA_PORT|SERVER_PORT)\s*=\s*[\"']?(\d{1,5})",
            text,
        )
    port = int(port_match.group(1)) if port_match else default_port
    if not 1 <= port <= 65535:
        port = default_port

    host_match = re.search(
        r"(?i)--host(?:\s+|=)(?:\"([^\"]+)\"|'([^']+)'|([^\s^]+))",
        text,
    )
    if not host_match:
        host_match = re.search(
            r"(?im)^\s*(?:set\s+)?(?:\"?\s*)?(?:GIGAAM_HOST|LLAMA_HOST|SERVER_HOST)\s*=\s*[\"']?([^\"'\r\n]+)",
            text,
        )
    configured_host = next(
        (value.strip().strip('"\'') for value in host_match.groups() if value),
        "",
    ) if host_match else ""
    host = "127.0.0.1" if configured_host in {"", "0.0.0.0", "::", "[::]"} else configured_host
    if "llama-server" in sample or "llama.cpp" in sample:
        api_path = "/v1"

    result: dict[str, str | int] = {
        "module": module,
        "host": host,
        "port": port,
        "api_path": api_path,
        "health_path": "/sdapi/v1/samplers" if forge_webui else "/health",
        "detection": "автоматически определено из имени и параметров BAT-файла",
    }
    if forge_webui:
        result["provider"] = "stable_diffusion_webui"
    return result


class BustingProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    name: str = Field(min_length=1, max_length=100)
    modules: list[Literal[
        "llm_main", "llm_fallback", "memory_llm", "memory",
        "media_docs", "stt", "tts", "image_gen",
    ]] = Field(default_factory=list, max_length=8)
    enabled: bool = True
    start_script: str = Field(default="", max_length=1000)
    stop_script: str = Field(default="", max_length=1000)
    endpoint: str = Field(default="", max_length=1000)
    health_url: str = Field(default="", max_length=1000)
    model_name: str = Field(default="", max_length=200)
    python_executable: str = Field(default="", max_length=1000)
    venv_dir: str = Field(default="", max_length=500)
    startup_timeout_sec: int = Field(default=180, ge=2, le=900)
    shutdown_timeout_sec: int = Field(default=20, ge=1, le=180)

    @field_validator("start_script", "stop_script")
    @classmethod
    def validate_script_path(cls, value: str) -> str:
        value = value.strip()
        if any(char in value for char in ("\0", "\r", "\n", '"')):
            raise ValueError("Script paths cannot contain quotes or line breaks")
        if value and not value.lower().endswith((".bat", ".cmd", ".ps1", ".sh", ".py")):
            raise ValueError("Scripts must use .bat, .cmd, .ps1, .sh, or .py")
        return value

    @field_validator("python_executable", "venv_dir")
    @classmethod
    def validate_python_environment(cls, value: str) -> str:
        value = value.strip()
        if any(char in value for char in ("\0", "\r", "\n", '"')):
            raise ValueError("Python runtime settings cannot contain quotes or line breaks")
        return value

    @field_validator("endpoint", "health_url")
    @classmethod
    def validate_http_url(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return value
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("URLs must be absolute http(s) URLs without credentials, query, or fragment")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("URL port is invalid") from exc
        return value.rstrip("/")

    @field_validator("modules")
    @classmethod
    def unique_modules(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("A model profile cannot list a module more than once")
        return value


class BustingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    profiles: list[BustingProfile] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def validate_profiles(self) -> "BustingConfig":
        ids = [profile.id.casefold() for profile in self.profiles]
        if len(ids) != len(set(ids)):
            raise ValueError("Busting profile IDs must be unique")
        assignments: dict[str, str] = {}
        for profile in self.profiles:
            if not profile.enabled or not profile.start_script.strip():
                continue
            for module in profile.modules:
                previous = assignments.get(module)
                if previous:
                    raise ValueError(
                        f"Module '{module}' is assigned to multiple enabled profiles"
                    )
                assignments[module] = profile.id
        return self


def decode_busting_config(raw: str | None) -> BustingConfig:
    if not raw:
        return BustingConfig()
    import json

    return BustingConfig.model_validate(json.loads(raw))
