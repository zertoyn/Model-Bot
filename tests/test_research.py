from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from app.broker.runtime import BrokerRuntime
from app.config import Settings
from app.db import connect, migrate
from app.models import EndpointConfig, JobRequest, JobStep
from app.modules.mcp.research import (
    extract_tool_text,
    parse_relevant_indices,
    parse_search_results,
    parse_search_result_rows,
)
from app.modules.mcp.gateway import MCPGateway
from app.modules.mcp.search import SearchAdapter, _DuckDuckGoHTMLParser
from app.security import SecretBox
from app.broker import runtime as runtime_module


def build_runtime(tmp_path) -> BrokerRuntime:
    settings = Settings(
        base_data_dir=tmp_path / "data",
        broker_host="127.0.0.1",
        broker_port=8000,
        broker_url="http://127.0.0.1:8000",
        broker_admin_token="test-token",
        master_key=Fernet.generate_key().decode(),
        llama_base_url="http://127.0.0.1:9912",
        llama_model="test-model",
        llama_timeout_sec=10,
        max_hops=4,
        artifact_ttl_sec=10,
        control_bot_token="",
        control_owner_ids=(),
    )
    settings.ensure_directories()
    migrate(
        settings.base_data_dir / "admin" / "control.db",
        settings.base_data_dir / "audit" / "jobs.db",
    )
    return BrokerRuntime(settings, SecretBox(settings.master_key))


def test_search_results_parse_urls_and_reject_non_web_links():
    formatted = """Found 2 search results:

1. Official Python docs
   URL: https://docs.python.org/3/library/asyncio.html
   Summary: asyncio documentation

2. Invalid URL
   URL: javascript:alert(1)
   Summary: ignore
"""
    results = parse_search_results(formatted)
    assert results == [
        {
            "title": "Official Python docs",
            "url": "https://docs.python.org/3/library/asyncio.html",
            "snippet": "asyncio documentation",
        }
    ]


def test_duckduckgo_parser_handles_attribute_order_and_redirect_urls():
    parser = _DuckDuckGoHTMLParser(5)
    parser.feed(
        '<a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.example.test%2Fasyncio" '
        'class="result__a">Official <b>asyncio</b> docs</a>'
        '<a class="result__snippet">Async <em>documentation</em> &amp; examples</a>'
    )
    parser.close()

    assert parser.results == [
        {
            "title": "Official asyncio docs",
            "url": "https://docs.example.test/asyncio",
            "snippet": "Async documentation & examples",
        }
    ]


def test_bing_rss_search_parses_and_limits_verified_web_links(monkeypatch):
    xml = b"""<?xml version="1.0"?>
    <rss><channel>
      <item><title>Official &amp; useful</title><link>https://docs.example.test/a</link>
        <description>&lt;b&gt;Documentation&lt;/b&gt; &amp; examples</description></item>
      <item><title>Second result</title><link>https://docs.example.test/b</link>
        <description>Second page</description></item>
    </channel></rss>"""

    class FakeClient:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is True

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get(self, url, *, params, headers):
            assert url == "https://www.bing.com/search"
            assert params == {
                "q": "asyncio",
                "format": "rss",
                "setlang": "en",
                "adlt": "strict",
            }
            assert headers["Accept"] == "application/rss+xml, application/xml"
            return SimpleNamespace(
                content=xml,
                raise_for_status=lambda: None,
            )

    monkeypatch.setattr("app.modules.mcp.search.httpx.Client", FakeClient)

    results = SearchAdapter._bing_rss("asyncio", 1, "en", True)

    assert results == [{
        "title": "Official & useful",
        "url": "https://docs.example.test/a",
        "snippet": "Documentation & examples",
    }]


@pytest.mark.asyncio
async def test_bing_search_adapter_filters_non_web_results(monkeypatch):
    async def fake_to_thread(function, *args):
        return [
            {"title": "Good", "url": "https://docs.example.test/a", "snippet": "docs"},
            {"title": "Unsafe", "url": "javascript:alert(1)", "snippet": ""},
        ]

    monkeypatch.setattr("app.modules.mcp.search.asyncio.to_thread", fake_to_thread)

    results = await SearchAdapter({
        "enabled": True,
        "engine": "bing",
        "max_results": 5,
    }).search("asyncio")

    assert results == [{
        "title": "Good",
        "url": "https://docs.example.test/a",
        "snippet": "docs",
    }]


def test_structured_search_results_reject_invalid_and_duplicate_urls():
    rows = [
        {"title": "Good result", "url": "https://docs.example.test/page", "snippet": "API docs"},
        {"title": "Duplicate", "url": "https://docs.example.test/page", "snippet": ""},
        {"title": "Unsafe", "url": "javascript:alert(1)", "snippet": ""},
        {"title": "Credentials", "url": "https://user:pass@example.test/page", "snippet": ""},
    ]

    assert parse_search_result_rows(rows) == [
        {
            "title": "Good result",
            "url": "https://docs.example.test/page",
            "snippet": "API docs",
        }
    ]


def test_extract_search_text_and_validate_relevance_indices():
    wrapped = json.dumps({
        "structuredContent": {"result": "Found results"},
        "content": [{"type": "text", "text": "fallback"}],
    })
    assert extract_tool_text(wrapped) == "Found results"
    assert parse_relevant_indices('{"relevant":[1,3,99,true]}', 3) == {1, 3}
    with pytest.raises(ValueError):
        parse_relevant_indices("not JSON", 2)


@pytest.mark.asyncio
async def test_web_research_reads_and_ai_verifies_page_content(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """UPDATE mcp_servers SET tools_json=?,enabled=1
        WHERE server_id='duckduckgo'""",
        (json.dumps([{"name": "search"}, {"name": "fetch_content"}]),),
    )
    runtime.control_db.execute(
        """INSERT INTO bot_mcp_permissions(bot_id,server_id,allowlist,denylist)
        VALUES('worker-1','duckduckgo','["search","fetch_content","expand_link"]','[]')"""
    )
    runtime.control_db.commit()
    runtime.save_endpoint(
        "llm_main",
        EndpointConfig(
            host="http://127.0.0.1",
            port=9912,
            model_name="test-model",
            enabled=True,
        ),
    )

    content_by_url = {
        "https://docs.example.test/asyncio": (
            "asyncio is a library to write concurrent code using the async and await syntax. "
            "It provides infrastructure for writing single-threaded concurrent code."
        ) * 3,
        "https://unrelated.example.test/cooking": (
            "This page contains recipes for making bread and cake. " * 12
        ),
    }

    async def fake_call_tool(self, server_id, tool, arguments, *, bot_id):
        assert server_id == "duckduckgo"
        assert bot_id == "worker-1"
        if tool == "search":
            result = (
                "Found 2 search results:\n\n"
                "1. asyncio documentation\n"
                "   URL: https://docs.example.test/asyncio\n"
                "   Summary: asyncio API reference\n\n"
                "2. Recipe site\n"
                "   URL: https://unrelated.example.test/cooking\n"
                "   Summary: bread and cake\n"
            )
        else:
            result = content_by_url[arguments["url"]]
        return json.dumps({"structuredContent": {"result": result}})

    calls = []

    async def fake_chat(config, messages):
        calls.append(messages)
        if "релевантность источников" in messages[0]["content"]:
            sources = json.loads(messages[1]["content"])["sources"]
            assert len(sources) == 2
            return '{"relevant":[1]}'
        return "Ответ со ссылкой на [официальную документацию](https://docs.example.test/asyncio)."

    monkeypatch.setattr(MCPGateway, "call_tool", fake_call_tool)
    monkeypatch.setattr(runtime_module, "chat", fake_chat)
    request = JobRequest(
        bot_id="worker-1",
        chat_id=1,
        user_id=1,
        steps=[
            JobStep(
                module="web_research",
                params={
                    "query": "Что предоставляет asyncio?",
                    "max_results": 6,
                    "pages_to_read": 4,
                },
                on_error="fail_user_msg",
            ),
            JobStep(
                module="llm_main",
                params={"prompt": "Что предоставляет asyncio?", "context_messages": []},
            ),
        ],
    )
    runtime.submit(request)
    result = await runtime.execute(request)

    assert len(calls) == 2
    assert result["research_verified"] is True
    final_prompt = calls[-1][-1]["content"]
    assert "https://docs.example.test/asyncio" in final_prompt
    assert "https://unrelated.example.test/cooking" not in final_prompt
    assert "фактическое содержимое открытых веб-страниц" in final_prompt
    assert result["text"].startswith("Ответ со ссылкой")
    assert result["research_sources"] == [
        {
            "title": "asyncio documentation",
            "url": "https://docs.example.test/asyncio",
        }
    ]
    runtime.close()


@pytest.mark.asyncio
async def test_web_research_uses_configured_search_provider(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """UPDATE mcp_servers SET tools_json=?,enabled=1
        WHERE server_id='duckduckgo'""",
        (json.dumps([{"name": "search"}, {"name": "fetch_content"}]),),
    )
    runtime.control_db.execute(
        """INSERT INTO bot_mcp_permissions(bot_id,server_id,allowlist,denylist)
        VALUES('worker-search','duckduckgo','["search","fetch_content"]','[]')"""
    )
    runtime.control_db.execute(
        """INSERT OR REPLACE INTO mcp_search_config
        (id,engine,base_url,api_key_enc,max_results,enabled)
        VALUES(1,'searxng','https://search.example.test',?,5,1)""",
        (runtime.secrets.encrypt(""),),
    )
    runtime.control_db.commit()
    runtime.save_endpoint(
        "llm_main",
        EndpointConfig(
            host="http://127.0.0.1",
            port=9912,
            model_name="test-model",
            enabled=True,
        ),
    )

    async def fake_search(self, query):
        assert self.config["engine"] == "searxng"
        assert query == "What does asyncio provide?"
        return [
            {
                "title": "asyncio documentation",
                "url": "https://docs.example.test/asyncio",
                "snippet": "asyncio API reference",
            }
        ]

    async def fake_call_tool(self, server_id, tool, arguments, *, bot_id):
        assert tool == "fetch_content"
        assert arguments["url"] == "https://docs.example.test/asyncio"
        return json.dumps({
            "structuredContent": {
                "result": (
                    "asyncio provides infrastructure for writing concurrent code "
                    "using the async and await syntax. "
                ) * 5
            }
        })

    async def fake_chat(config, messages):
        assert "релевантность источников" in messages[0]["content"]
        return '{"relevant":[1]}'

    monkeypatch.setattr(runtime_module.SearchAdapter, "search", fake_search)
    monkeypatch.setattr(MCPGateway, "call_tool", fake_call_tool)
    monkeypatch.setattr(runtime_module, "chat", fake_chat)
    request = JobRequest(
        bot_id="worker-search",
        chat_id=1,
        user_id=1,
        steps=[
            JobStep(
                module="web_research",
                params={"query": "What does asyncio provide?"},
            )
        ],
    )
    runtime.submit(request)
    result = await runtime.execute(request)

    assert result["research_verified"] is True
    assert result["research_sources"] == [
        {
            "title": "asyncio documentation",
            "url": "https://docs.example.test/asyncio",
        }
    ]
    runtime.close()


@pytest.mark.asyncio
async def test_web_research_uses_wikipedia_when_mcp_returns_no_results(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """UPDATE mcp_servers SET tools_json=?,enabled=1
        WHERE server_id='duckduckgo'""",
        (json.dumps([{"name": "search"}, {"name": "fetch_content"}]),),
    )
    runtime.control_db.execute(
        """INSERT INTO bot_mcp_permissions(bot_id,server_id,allowlist,denylist)
        VALUES('worker-wiki','duckduckgo','["search","fetch_content"]','[]')"""
    )
    runtime.control_db.commit()
    runtime.save_endpoint(
        "llm_main",
        EndpointConfig(
            host="http://127.0.0.1",
            port=9912,
            model_name="test-model",
            enabled=True,
        ),
    )
    calls = []
    searched = []

    async def fake_search(self, query):
        assert query == "Что такое asyncio?"
        searched.append(self.config["engine"])
        if self.config["engine"] == "bing":
            return []
        assert self.config["engine"] == "wikipedia"
        return [{
            "title": "asyncio",
            "url": "https://ru.wikipedia.org/wiki/asyncio",
            "snippet": "Документация и описание asyncio",
        }]

    async def fake_call_tool(self, server_id, tool, arguments, *, bot_id):
        calls.append(tool)
        if tool == "search":
            return json.dumps({
                "structuredContent": {"result": "No results were found for your search query."}
            })
        return json.dumps({
            "structuredContent": {
                "result": (
                    "asyncio is a Python library for writing concurrent code using "
                    "async and await syntax. "
                ) * 5
            }
        })

    async def fake_chat(config, messages):
        return '{"relevant":[1]}'

    monkeypatch.setattr(runtime_module.SearchAdapter, "search", fake_search)
    monkeypatch.setattr(MCPGateway, "call_tool", fake_call_tool)
    monkeypatch.setattr(runtime_module, "chat", fake_chat)
    request = JobRequest(
        bot_id="worker-wiki",
        chat_id=1,
        user_id=1,
        steps=[JobStep(module="web_research", params={"query": "Что такое asyncio?"})],
    )
    runtime.submit(request)
    result = await runtime.execute(request)

    assert result["research_verified"] is True
    assert result["research_sources"][0]["url"] == "https://ru.wikipedia.org/wiki/asyncio"
    assert calls == ["search", "fetch_content"]
    assert searched == ["bing", "wikipedia"]
    runtime.close()


@pytest.mark.asyncio
async def test_web_research_uses_bing_when_duckduckgo_returns_no_results(tmp_path, monkeypatch):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """UPDATE mcp_servers SET tools_json=?,enabled=1
        WHERE server_id='duckduckgo'""",
        (json.dumps([{"name": "search"}, {"name": "fetch_content"}]),),
    )
    runtime.control_db.execute(
        """INSERT INTO bot_mcp_permissions(bot_id,server_id,allowlist,denylist)
        VALUES('worker-bing','duckduckgo','["search","fetch_content"]','[]')"""
    )
    runtime.control_db.commit()
    runtime.save_endpoint(
        "llm_main",
        EndpointConfig(host="http://127.0.0.1", port=9912, model_name="test-model", enabled=True),
    )
    calls = []

    async def fake_search(self, query):
        calls.append(self.config["engine"])
        if self.config["engine"] == "bing":
            return [{
                "title": "asyncio docs",
                "url": "https://docs.example.test/asyncio",
                "snippet": "Official asyncio docs",
            }]
        return []

    async def fake_call_tool(self, server_id, tool, arguments, *, bot_id):
        if tool == "search":
            return json.dumps({
                "structuredContent": {"result": "No results were found."}
            })
        return json.dumps({
            "structuredContent": {
                "result": ("asyncio provides asynchronous I/O for Python. " * 10)
            }
        })

    async def fake_chat(config, messages):
        return '{"relevant":[1]}'

    monkeypatch.setattr(runtime_module.SearchAdapter, "search", fake_search)
    monkeypatch.setattr(MCPGateway, "call_tool", fake_call_tool)
    monkeypatch.setattr(runtime_module, "chat", fake_chat)
    request = JobRequest(
        bot_id="worker-bing",
        chat_id=1,
        user_id=1,
        steps=[JobStep(module="web_research", params={"query": "asyncio"})],
    )
    runtime.submit(request)
    result = await runtime.execute(request)

    assert result["research_verified"] is True
    assert result["research_sources"] == [{
        "title": "asyncio docs",
        "url": "https://docs.example.test/asyncio",
    }]
    assert calls == ["bing"]
    runtime.close()


@pytest.mark.asyncio
async def test_web_research_refines_query_after_unrelated_pages_are_rejected(
    tmp_path, monkeypatch
):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """UPDATE mcp_servers SET tools_json=?,enabled=1
        WHERE server_id='duckduckgo'""",
        (json.dumps([{"name": "search"}, {"name": "fetch_content"}]),),
    )
    runtime.control_db.execute(
        """INSERT INTO bot_mcp_permissions(bot_id,server_id,allowlist,denylist)
        VALUES('worker-refine','duckduckgo','["search","fetch_content"]','[]')"""
    )
    runtime.control_db.commit()
    runtime.save_endpoint(
        "llm_main",
        EndpointConfig(host="http://127.0.0.1", port=9912, model_name="test-model", enabled=True),
    )
    original_query = "What does Python asyncio provide?"
    refined_query = "Python asyncio official documentation"
    rewriter_output = "Python asyncio documentation overview"
    search_queries = []
    irrelevant_url = "https://grammar.example.test/do-does"
    relevant_url = "https://docs.example.test/asyncio"

    async def fake_search(self, query):
        assert self.config["engine"] == "bing"
        search_queries.append(query)
        url = irrelevant_url if query == original_query else relevant_url
        return [{"title": "Search result", "url": url, "snippet": "Result"}]

    async def fake_call_tool(self, server_id, tool, arguments, *, bot_id):
        if tool == "search":
            return json.dumps({
                "structuredContent": {"result": "No results were found."}
            })
        content = (
            "English grammar explains the present-tense forms of the verb do. " * 8
            if arguments["url"] == irrelevant_url
            else "asyncio is a library to write concurrent code using async and await. " * 8
        )
        return json.dumps({"structuredContent": {"result": content}})

    chat_calls = []

    async def fake_chat(config, messages):
        system_prompt = messages[0]["content"]
        chat_calls.append(system_prompt)
        if "Ты агент веб-поиска" in system_prompt:
            return rewriter_output
        source_url = json.loads(messages[1]["content"])["sources"][0]["url"]
        return '{"relevant":[1]}' if source_url == relevant_url else '{"relevant":[]}'

    monkeypatch.setattr(runtime_module.SearchAdapter, "search", fake_search)
    monkeypatch.setattr(MCPGateway, "call_tool", fake_call_tool)
    monkeypatch.setattr(runtime_module, "chat", fake_chat)
    request = JobRequest(
        bot_id="worker-refine",
        chat_id=1,
        user_id=1,
        steps=[JobStep(module="web_research", params={"query": original_query})],
    )
    runtime.submit(request)
    result = await runtime.execute(request)

    assert result["research_verified"] is True
    assert result["research_sources"] == [{
        "title": "Search result",
        "url": relevant_url,
    }]
    assert search_queries == [original_query, refined_query]
    assert len(chat_calls) == 3
    runtime.close()


@pytest.mark.asyncio
async def test_web_research_falls_back_to_duckduckgo_when_configured_search_is_empty(
    tmp_path, monkeypatch
):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """UPDATE mcp_servers SET tools_json=?,enabled=1
        WHERE server_id='duckduckgo'""",
        (json.dumps([{"name": "search"}, {"name": "fetch_content"}]),),
    )
    runtime.control_db.execute(
        """INSERT INTO bot_mcp_permissions(bot_id,server_id,allowlist,denylist)
        VALUES('worker-fallback','duckduckgo','["search","fetch_content"]','[]')"""
    )
    runtime.control_db.execute(
        """INSERT OR REPLACE INTO mcp_search_config
        (id,engine,base_url,api_key_enc,max_results,enabled)
        VALUES(1,'searxng','https://search.example.test',?,5,1)""",
        (runtime.secrets.encrypt(""),),
    )
    runtime.control_db.commit()
    runtime.save_endpoint(
        "llm_main",
        EndpointConfig(
            host="http://127.0.0.1",
            port=9912,
            model_name="test-model",
            enabled=True,
        ),
    )

    calls = []

    async def fake_call_tool(self, server_id, tool, arguments, *, bot_id):
        calls.append(tool)
        if tool == "search":
            return json.dumps({
                "structuredContent": {
                    "result": (
                        "1. asyncio documentation\n"
                        "   URL: https://docs.example.test/asyncio\n"
                        "   Summary: asyncio API reference"
                    )
                }
            })
        return json.dumps({
            "structuredContent": {
                "result": (
                    "asyncio provides infrastructure for writing concurrent code "
                    "using the async and await syntax. "
                ) * 5
            }
        })

    async def fake_chat(config, messages):
        return '{"relevant":[1]}'

    monkeypatch.setattr(MCPGateway, "call_tool", fake_call_tool)
    monkeypatch.setattr(runtime_module, "chat", fake_chat)

    async def no_wikipedia(self, query):
        return []

    monkeypatch.setattr(runtime_module.SearchAdapter, "search", no_wikipedia)
    request = JobRequest(
        bot_id="worker-fallback",
        chat_id=1,
        user_id=1,
        steps=[JobStep(module="web_research", params={"query": "asyncio"})],
    )
    runtime.submit(request)
    result = await runtime.execute(request)

    assert result["research_verified"] is True
    assert calls == ["search", "fetch_content"]
    runtime.close()


@pytest.mark.asyncio
async def test_web_research_does_not_answer_from_llm_when_no_sources_are_verified(
    tmp_path, monkeypatch
):
    runtime = build_runtime(tmp_path)
    runtime.control_db.execute(
        """INSERT INTO bot_mcp_permissions(bot_id,server_id,allowlist,denylist)
        VALUES('worker-2','duckduckgo','["search","fetch_content"]','[]')"""
    )
    runtime.control_db.commit()
    search_queries = []

    async def fake_call_tool(self, server_id, tool, arguments, *, bot_id):
        assert tool == "search"
        search_queries.append(arguments["query"])
        return json.dumps({
            "structuredContent": {
                "result": "No results were found for your search query."
            }
        })

    chat_calls = []

    async def fake_chat(config, messages):
        chat_calls.append(messages)
        if "Ты агент веб-поиска" in messages[0]["content"]:
            return "Python asyncio official documentation"
        raise AssertionError("The LLM must not invent an answer without verified pages.")

    async def no_wikipedia(self, query):
        return []

    monkeypatch.setattr(MCPGateway, "call_tool", fake_call_tool)
    monkeypatch.setattr(runtime_module, "chat", fake_chat)
    monkeypatch.setattr(runtime_module.SearchAdapter, "search", no_wikipedia)
    request = JobRequest(
        bot_id="worker-2",
        chat_id=1,
        user_id=1,
        steps=[
            JobStep(
                module="web_research",
                params={"query": "Find a specific verified fact"},
                on_error="skip_degrade",
            ),
            JobStep(
                module="llm_main",
                params={"prompt": "Find a specific verified fact", "context_messages": []},
            ),
        ],
    )
    runtime.submit(request)
    result = await runtime.execute(request)

    assert result["research_verified"] is False
    assert result["research_sources"] == []
    assert "Не удалось найти и проверить страницы" in result["text"]
    assert search_queries == [
        "Find a specific verified fact",
        "Python asyncio official documentation",
    ]
    assert len(chat_calls) == 1
    runtime.close()
