from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    base_data_dir: Path
    broker_host: str
    broker_port: int
    broker_url: str
    broker_admin_token: str
    master_key: str
    llama_base_url: str
    llama_model: str
    llama_timeout_sec: float
    max_hops: int
    artifact_ttl_sec: int
    control_bot_token: str
    control_owner_ids: tuple[int, ...]

    @classmethod
    def from_env(cls) -> "Settings":
        owner_ids = tuple(
            int(value.strip())
            for value in os.getenv("CONTROL_OWNER_IDS", "").split(",")
            if value.strip()
        )
        return cls(
            base_data_dir=Path(os.getenv("BASE_DATA_DIR", "data")).expanduser().resolve(),
            broker_host=os.getenv("BROKER_HOST", "127.0.0.1"),
            broker_port=int(os.getenv("BROKER_PORT", "8000")),
            broker_url=os.getenv("BROKER_URL", "http://127.0.0.1:8000").rstrip("/"),
            broker_admin_token=os.getenv("BROKER_ADMIN_TOKEN", ""),
            master_key=os.getenv("MASTER_KEY", ""),
            llama_base_url=os.getenv("LLAMA_BASE_URL", "http://127.0.0.1:9912").rstrip("/"),
            llama_model=os.getenv("LLAMA_MODEL", "local-model"),
            llama_timeout_sec=float(os.getenv("LLAMA_TIMEOUT_SEC", "90")),
            max_hops=int(os.getenv("MAX_HOPS", "4")),
            artifact_ttl_sec=int(os.getenv("ARTIFACT_TTL_SEC", "86400")),
            control_bot_token=os.getenv("CONTROL_BOT_TOKEN", ""),
            control_owner_ids=owner_ids,
        )

    def ensure_directories(self) -> None:
        paths = (
            self.base_data_dir / "admin",
            self.base_data_dir / "audit",
            self.base_data_dir / "artifacts" / "audio",
            self.base_data_dir / "artifacts" / "images",
            self.base_data_dir / "artifacts" / "docs",
            self.base_data_dir / "bots",
            self.base_data_dir / "mcp" / "cache",
            self.base_data_dir / "mcp" / "logs",
            self.base_data_dir / "memory" / "profiles",
            self.base_data_dir / "media" / "parsed",
            self.base_data_dir / "media" / "cache",
            self.base_data_dir / "stt" / "transcripts",
            self.base_data_dir / "image_gen" / "out",
            self.base_data_dir / "image_gen" / "workflows",
            self.base_data_dir / "tts" / "out",
            self.base_data_dir / "tts" / "voices",
            self.base_data_dir.parent / "models",
        )
        for path in paths:
            path.mkdir(parents=True, exist_ok=True)
