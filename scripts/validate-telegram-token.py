from __future__ import annotations

import asyncio
import os
import sys

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramUnauthorizedError


async def validate(token: str) -> int:
    bot = Bot(token)
    try:
        identity = await bot.get_me()
        username = f"@{identity.username}" if identity.username else "no username"
        print(f"Telegram token accepted: {username}")
        return 0
    except TelegramUnauthorizedError:
        print("Telegram rejected the token (Unauthorized).")
        return 1
    except TelegramAPIError as exc:
        print(f"Could not validate token with Telegram ({type(exc).__name__}).")
        return 2
    finally:
        await bot.session.close()


def main() -> None:
    token = os.environ.get("MODEL_BOT_SETUP_TOKEN", "")
    if not token:
        print("No Telegram token was supplied for validation.")
        raise SystemExit(2)
    raise SystemExit(asyncio.run(validate(token)))


if __name__ == "__main__":
    main()
