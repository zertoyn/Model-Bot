from __future__ import annotations

from typing import Any

import httpx

from app.models import EndpointConfig


async def chat(config: EndpointConfig, messages: list[dict[str, Any]]) -> str:
    if not config.enabled:
        raise RuntimeError("LLM endpoint is disabled")
    headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
    url = f"{config.base_url}/chat/completions"
    timeout = httpx.Timeout(config.timeout_sec)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            url,
            headers=headers,
            json={"model": config.model_name, "messages": messages},
        )
        response.raise_for_status()
        payload: dict[str, Any] = response.json()
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("LLM endpoint returned an invalid completion response") from exc
    if isinstance(content, list):
        content = "\n".join(
            item["text"]
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("LLM endpoint returned empty completion text")
    return content
