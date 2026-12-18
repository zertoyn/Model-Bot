from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit


_RESULT_URL = re.compile(r"^\s*URL:\s*(\S+)", re.IGNORECASE)
_RESULT_TITLE = re.compile(r"^\s*\d+\.\s+(.+?)\s*$")
_RESULT_SUMMARY = re.compile(r"^\s*Summary:\s*(.*?)\s*$", re.IGNORECASE)
_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)
_MAX_URL_LENGTH = 2048


def extract_tool_text(value: str) -> str:
    try:
        payload: Any = json.loads(value)
    except json.JSONDecodeError:
        return value

    if isinstance(payload, dict):
        structured = payload.get("structuredContent")
        if isinstance(structured, dict) and isinstance(structured.get("result"), str):
            return structured["result"]
        result = payload.get("result")
        if isinstance(result, str):
            return result
        content = payload.get("content")
        if isinstance(content, list):
            chunks = [
                item["text"]
                for item in content
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            ]
            if chunks:
                return "\n".join(chunks)
    return value


def parse_search_results(value: str, *, limit: int = 8) -> list[dict[str, str]]:
    if limit < 1:
        return []
    results: list[dict[str, str]] = []
    current: dict[str, str] = {}
    seen_urls: set[str] = set()

    def finish() -> None:
        nonlocal current
        result = _validated_result(current)
        if result and result["url"] not in seen_urls:
            results.append(result)
            seen_urls.add(result["url"])
        current = {}

    for line in value.splitlines():
        title_match = _RESULT_TITLE.match(line)
        if title_match:
            finish()
            current["title"] = title_match.group(1).strip()
            continue
        url_match = _RESULT_URL.match(line)
        if url_match:
            current["url"] = url_match.group(1).strip()
            continue
        summary_match = _RESULT_SUMMARY.match(line)
        if summary_match:
            current["snippet"] = summary_match.group(1).strip()
    finish()
    return results[:limit]


def parse_search_result_rows(
    rows: list[dict[str, str]], *, limit: int = 8
) -> list[dict[str, str]]:
    if limit < 1:
        return []
    results: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for row in rows:
        result = _validated_result(row)
        if result and result["url"] not in seen_urls:
            results.append(result)
            seen_urls.add(result["url"])
            if len(results) >= limit:
                break
    return results


def _validated_result(value: dict[str, str]) -> dict[str, str] | None:
    url = value.get("url", "").rstrip(".,;:)>]")
    if not url or len(url) > _MAX_URL_LENGTH:
        return None
    parsed = urlsplit(url)
    try:
        parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        return None
    return {
        "title": value.get("title", "").strip()[:300] or parsed.hostname,
        "url": url,
        "snippet": value.get("snippet", "").strip()[:1000],
    }


def parse_relevant_indices(value: str, source_count: int) -> set[int]:
    try:
        payload: Any = json.loads(value)
    except json.JSONDecodeError:
        match = _JSON_OBJECT.search(value)
        if match is None:
            raise ValueError("The research verifier did not return JSON")
        try:
            payload = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise ValueError("The research verifier returned invalid JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("relevant"), list):
        raise ValueError("The research verifier returned an invalid relevance result")

    indices: set[int] = set()
    for value in payload["relevant"]:
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= source_count:
            indices.add(value)
    return indices


def build_research_evidence(
    query: str,
    sources: list[dict[str, str]],
    *,
    search_message: str = "",
) -> str:
    if not sources:
        detail = search_message.strip() or "Поисковик не вернул доступных страниц."
        return (
            f"Интернет-поиск по запросу «{query}» не дал проверенных страниц. "
            f"Не выдавай предположения за результаты поиска. {detail}"
        )

    parts = [
        f"Результаты исследования запроса «{query}». "
        "Ниже приведено фактическое содержимое открытых веб-страниц, а не только поисковые сниппеты."
    ]
    for index, source in enumerate(sources, start=1):
        parts.append(
            f"\nИсточник {index}\n"
            f"Заголовок: {source['title']}\n"
            f"URL: {source['url']}\n"
            f"Содержимое страницы:\n{source['content']}"
        )
    return "\n".join(parts)
