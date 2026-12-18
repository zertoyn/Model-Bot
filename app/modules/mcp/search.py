from __future__ import annotations

import asyncio
import json
from urllib.parse import urlparse

import httpx


class SearchAdapter:
    def __init__(self, config: dict[str, object]) -> None:
        self.config = config

    async def search(self, query: str) -> list[dict[str, str]]:
        if not self.config.get("enabled"):
            raise RuntimeError("MCP search is disabled")
        engine = str(self.config.get("engine", "duckduckgo"))
        max_results = max(1, min(int(self.config.get("max_results", 5)), 20))
        if engine == "searxng":
            base_url = str(self.config.get("base_url", "")).rstrip("/")
            if not base_url:
                raise RuntimeError("SearXNG base_url is not configured")
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.get(
                    f"{base_url}/search",
                    params={"q": query, "format": "json", "language": self.config.get("language", "en"), "safesearch": int(bool(self.config.get("safe_search", True)))},
                )
                response.raise_for_status()
                rows = response.json().get("results", [])
            results = [
                {"title": str(row.get("title", "")), "url": str(row.get("url", "")), "snippet": str(row.get("content", ""))}
                for row in rows[:max_results]
            ]
        elif engine == "tavily":
            key = str(self.config.get("api_key", ""))
            if not key:
                raise RuntimeError("Tavily API key is not configured")
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.post(
                    str(self.config.get("endpoint", "https://api.tavily.com/search")),
                    json={
                        "api_key": key,
                        "query": query,
                        "max_results": max_results,
                        "search_depth": "basic",
                        "include_domains": self.config.get("allowed_domains", []),
                        "exclude_domains": self.config.get("blocked_domains", []),
                    },
                )
                response.raise_for_status()
                rows = response.json().get("results", [])
            results = [
                {"title": str(row.get("title", "")), "url": str(row.get("url", "")), "snippet": str(row.get("content", ""))}
                for row in rows[:max_results]
            ]
        elif engine in {"brave", "custom_http"}:
            endpoint = str(self.config.get("endpoint", ""))
            if not endpoint:
                raise RuntimeError(f"{engine} search endpoint is not configured")
            headers = {}
            key = str(self.config.get("api_key", ""))
            if key:
                headers["X-Subscription-Token" if engine == "brave" else "Authorization"] = key if engine == "brave" else f"Bearer {key}"
            async with httpx.AsyncClient(timeout=15) as client:
                params = {"q": query, "count": max_results}
                if engine == "brave":
                    params["safesearch"] = "moderate" if self.config.get("safe_search", True) else "off"
                    params["search_lang"] = str(self.config.get("language", "en"))
                response = await client.get(endpoint, params=params, headers=headers)
                response.raise_for_status()
                data = response.json()
            rows = data.get("web", {}).get("results", data.get("results", []))
            results = [
                {"title": str(row.get("title", "")), "url": str(row.get("url", "")), "snippet": str(row.get("description", row.get("snippet", "")))}
                for row in rows[:max_results]
            ]
        elif engine == "duckduckgo":
            results = await asyncio.to_thread(
                self._duckduckgo,
                query,
                max_results,
                bool(self.config.get("safe_search", True)),
            )
        else:
            raise RuntimeError(f"Unsupported search engine: {engine}")
        return self._filter_domains(results)

    @staticmethod
    def _duckduckgo(query: str, max_results: int, safe_search: bool) -> list[dict[str, str]]:
        # Public HTML endpoint requires no API key; response parsing is deliberately bounded.
        import re

        with httpx.Client(timeout=12, follow_redirects=True) as client:
            response = client.get(
                "https://html.duckduckgo.com/html/",
                params={"q": query, "kp": "1" if safe_search else "-2"},
            )
            response.raise_for_status()
        anchors = re.findall(
            r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
            response.text,
            re.IGNORECASE | re.DOTALL,
        )
        snippets = re.findall(r'<a[^>]+class="result__snippet"[^>]*>(.*?)</a>', response.text, re.IGNORECASE | re.DOTALL)
        clean = lambda text: re.sub(r"<[^>]+>", "", text).replace("&amp;", "&").strip()
        return [
            {"title": clean(title), "url": url, "snippet": clean(snippets[index]) if index < len(snippets) else ""}
            for index, (url, title) in enumerate(anchors[:max_results])
        ]

    def _filter_domains(self, rows: list[dict[str, str]]) -> list[dict[str, str]]:
        allowed = {str(x).lower() for x in self.config.get("allowed_domains", [])}
        blocked = {str(x).lower() for x in self.config.get("blocked_domains", [])}
        output = []
        for row in rows:
            domain = (urlparse(row["url"]).hostname or "").lower()
            if allowed and not any(domain == item or domain.endswith("." + item) for item in allowed):
                continue
            if any(domain == item or domain.endswith("." + item) for item in blocked):
                continue
            output.append(row)
        return output
