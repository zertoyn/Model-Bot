from __future__ import annotations

from enum import StrEnum
from typing import Any
from uuid import uuid4

from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Priority(StrEnum):
    INTERACTIVE = "interactive"
    BACKGROUND = "background"


class OnError(StrEnum):
    FAIL_USER_MSG = "fail_user_msg"
    SKIP_DEGRADE = "skip_degrade"
    RETRY = "retry"


class JobStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    module: str = Field(min_length=1, max_length=64)
    action: str = Field(default="run", min_length=1, max_length=64)
    endpoint_slot: str | None = None
    mcp_server_id: str | None = None
    mcp_tool: str | None = None
    input_artifact_ids: list[str] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)
    on_error: OnError = OnError.FAIL_USER_MSG


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = Field(default_factory=lambda: str(uuid4()))
    trace_id: str = Field(default_factory=lambda: str(uuid4()))
    hop_count: int = Field(default=0, ge=0)
    bot_id: str
    chat_id: int
    user_id: int
    priority: Priority = Priority.INTERACTIVE
    steps: list[JobStep] = Field(min_length=1, max_length=12)
    payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def require_hop_limit(self) -> "JobRequest":
        if self.hop_count > 32:
            raise ValueError("hop_count exceeds the absolute safety limit")
        return self


class JobResponse(BaseModel):
    job_id: str
    trace_id: str
    status: str
    result: dict[str, Any] | None = None
    error_text: str | None = None


class EndpointConfig(BaseModel):
    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)
    base_path: str = "/v1"
    api_key: str = ""
    model_name: str = Field(min_length=1)
    timeout_sec: float = Field(default=60, gt=0, le=600)
    max_retries: int = Field(default=1, ge=0, le=5)
    allow_fallback: bool = False
    enabled: bool = True

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        host = value.strip().rstrip("/")
        if not host or any(char.isspace() for char in host):
            raise ValueError("host must contain a valid hostname or IP address")
        parsed = urlsplit(host if "://" in host else f"//{host}")
        if parsed.scheme and parsed.scheme not in {"http", "https"}:
            raise ValueError("endpoint scheme must be HTTP or HTTPS")
        if not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username:
            raise ValueError("host must not contain credentials, paths, query, or fragment")
        try:
            embedded_port = parsed.port
        except ValueError as exc:
            raise ValueError("host contains an invalid port; configure port separately") from exc
        if embedded_port is not None:
            raise ValueError("configure the endpoint port separately from host")
        return host

    @field_validator("base_path")
    @classmethod
    def validate_base_path(cls, value: str) -> str:
        path = value.strip()
        if "?" in path or "#" in path or "\\" in path:
            raise ValueError("base_path must be a URL path without query or fragment")
        return path

    @property
    def base_url(self) -> str:
        return f"{self.host.rstrip('/')}:{self.port}{'/' + self.base_path.strip('/') if self.base_path.strip('/') else ''}"
