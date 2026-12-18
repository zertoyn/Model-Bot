from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken


class SecretBox:
    def __init__(self, key: str) -> None:
        if not key:
            raise ValueError("MASTER_KEY is required to encrypt secrets")
        try:
            self._fernet = Fernet(key.encode("ascii"))
        except (ValueError, UnicodeEncodeError) as exc:
            raise ValueError("MASTER_KEY must be a valid Fernet key") from exc

    def encrypt(self, value: str) -> str:
        if not value:
            return ""
        return self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, value: str) -> str:
        if not value:
            return ""
        try:
            return self._fernet.decrypt(value.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, UnicodeEncodeError) as exc:
            raise ValueError("Encrypted secret could not be decrypted") from exc


def mask_secret(value: str) -> str:
    if not value:
        return "(not set)"
    if len(value) < 8:
        return "*" * len(value)
    return f"{value[:3]}…{value[-3:]}"
