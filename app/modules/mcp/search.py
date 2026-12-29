from __future__ import annotations

import asyncio
import html
import json
import re
from html.parser import HTMLParser
from xml.etree import ElementTree
from urllib.parse import parse_qs, quote, urlsplit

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
        elif engine == "wikipedia":
            results = await self._wikipedia(query, max_results)
        elif engine == "bing":
            results = await asyncio.to_thread(
                self._bing_rss,
                query,
                max_results,
                str(self.config.get("language", "en")),
                bool(self.config.get("safe_search", True)),
            )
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
    def _bing_rss(
        query: str, max_results: int, language: str, safe_search: bool
    ) -> list[dict[str, str]]:
        with httpx.Client(timeout=12, follow_redirects=True) as client:
            response = client.get(
                "https://www.bing.com/search",
                params={
                    "q": query,
                    "format": "rss",
                    "setlang": language,
                    "adlt": "strict" if safe_search else "off",
                },
                headers={
                    "User-Agent": "ModelBot/1.0 (web research)",
                    "Accept": "application/rss+xml, application/xml",
                },
            )
            response.raise_for_status()
        try:
            root = ElementTree.fromstring(response.content)
        except ElementTree.ParseError as exc:
            raise RuntimeError("Bing search returned invalid RSS") from exc
        results = []
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            url = (item.findtext("link") or "").strip()
            description = item.findtext("description") or ""
            snippet = html.unescape(re.sub(r"<[^>]*>", " ", description))
            snippet = re.sub(r"\s+", " ", snippet).strip()
            if title and url:
                results.append({"title": title, "url": url, "snippet": snippet})
            if len(results) >= max_results:
                break
        return results

    @staticmethod
    def _duckduckgo(query: str, max_results: int, safe_search: bool) -> list[dict[str, str]]:
        with httpx.Client(timeout=12, follow_redirects=True) as client:
            response = client.get(
                "https://html.duckduckgo.com/html/",
                params={"q": query, "kp": "1" if safe_search else "-2"},
                headers={"User-Agent": "ModelBot/1.0 (+https://github.com/)"},
            )
            response.raise_for_status()
        parser = _DuckDuckGoHTMLParser(max_results)
        parser.feed(response.text)
        return parser.results[:max_results]

    @staticmethod
    async def _wikipedia(query: str, max_results: int) -> list[dict[str, str]]:
        language = str(SearchAdapter._language_from_query(query))
        endpoint = f"https://{language}.wikipedia.org/w/api.php"
        async with httpx.AsyncClient(
            timeout=12,
            headers={"User-Agent": "ModelBot/1.0 (verified web research)"},
        ) as client:
            response = await client.get(
                endpoint,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "srlimit": max_results,
                    "format": "json",
                    "utf8": 1,
                },
            )
            response.raise_for_status()
            payload = response.json()
        rows = payload.get("query", {}).get("search", [])
        results = []
        for row in rows[:max_results]:
            title = str(row.get("title", "")).strip()
            if not title:
                continue
            snippet = re.sub(r"<[^>]*>", "", str(row.get("snippet", "")))
            results.append({
                "title": title,
                "url": f"https://{language}.wikipedia.org/wiki/{quote(title.replace(' ', '_'), safe='()_')}",
                "snippet": html.unescape(snippet),
            })
        return results

    @staticmethod
    def _language_from_query(query: str) -> str:
        language = "ru" if re.search(r"[А-Яа-яЁё]", query) else "en"
        return language

    def _filter_domains(self, rows: list[dict[str, str]]) -> list[dict[str, str]]:
        allowed = {str(x).lower() for x in self.config.get("allowed_domains", [])}
        blocked = {str(x).lower() for x in self.config.get("blocked_domains", [])}
        output = []
        for row in rows:
            url = str(row.get("url", ""))
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                continue
            domain = (parsed.hostname or "").lower()
            if allowed and not any(domain == item or domain.endswith("." + item) for item in allowed):
                continue
            if any(domain == item or domain.endswith("." + item) for item in blocked):
                continue
            output.append(row)
        return output


class _DuckDuckGoHTMLParser(HTMLParser):
    def __init__(self, limit: int) -> None:
        super().__init__(convert_charrefs=True)
        self.limit = limit
        self.results: list[dict[str, str]] = []
        self._current: dict[str, str] | None = None
        self._capture: str | None = None
        self._capture_parts: list[str] = []

    def close(self) -> None:
        super().close()
        self._finish()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())
        if tag == "a" and "result__a" in classes:
            if self._current:
                self._finish()
            url = str(attributes.get("href") or "")
            if url.startswith("//"):
                url = "https:" + url
            parsed = urlsplit(url)
            if parsed.hostname and parsed.hostname.endswith("duckduckgo.com"):
                target = parse_qs(parsed.query).get("uddg", [])
                if target:
                    url = target[0]
            self._current = {"url": url, "title": "", "snippet": ""}
            self._capture = "title"
            self._capture_parts = []
        elif tag == "a" and "result__snippet" in classes and self._current:
            self._capture = "snippet"
            self._capture_parts = []

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._capture_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._capture and self._current:
            self._current[self._capture] = "".join(self._capture_parts).strip()
            self._capture = None
            self._capture_parts = []
            if self._current.get("title") and len(self.results) + 1 >= self.limit:
                self._finish()

    def _finish(self) -> None:
        if self._current and self._current.get("url") and self._current.get("title"):
            self.results.append(self._current)
        self._current = None
        self._capture = None
        self._capture_parts = []
