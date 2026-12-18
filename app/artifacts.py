from __future__ import annotations

import time
import re
from pathlib import Path
from uuid import uuid4


class ArtifactStore:
    CATEGORIES = {"audio", "images", "docs"}

    def __init__(self, root: Path, ttl_sec: int) -> None:
        if ttl_sec <= 0:
            raise ValueError("Artifact TTL must be positive")
        self.root = root.resolve()
        self.ttl_sec = ttl_sec
        for category in self.CATEGORIES:
            (self.root / category).mkdir(parents=True, exist_ok=True)

    def put(self, category: str, data: bytes, suffix: str = ".bin") -> str:
        if category not in self.CATEGORIES:
            raise ValueError("Unsupported artifact category")
        if not re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix):
            raise ValueError("Invalid artifact suffix")
        if len(data) > 25 * 1024 * 1024:
            raise ValueError("Artifact exceeds 25 MiB")
        artifact_id = str(uuid4())
        path = self.root / category / f"{artifact_id}{suffix}"
        path.write_bytes(data)
        return artifact_id

    def resolve(self, artifact_id: str) -> Path:
        if not artifact_id or any(c not in "0123456789abcdef-" for c in artifact_id.lower()):
            raise ValueError("Invalid artifact id")
        matches = [path for category in self.CATEGORIES for path in (self.root / category).glob(f"{artifact_id}.*")]
        if len(matches) != 1:
            raise FileNotFoundError("Artifact does not exist")
        resolved = matches[0].resolve()
        if self.root not in resolved.parents:
            raise ValueError("Artifact path escaped storage root")
        return resolved

    def purge_expired(self, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else now) - self.ttl_sec
        removed = 0
        for category in self.CATEGORIES:
            for path in (self.root / category).iterdir():
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
        return removed
