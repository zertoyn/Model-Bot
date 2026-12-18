from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import shlex
import sqlite3
import sys
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from app.modules.mcp.sanitize import sanitize_output
from app.security import SecretBox


class MCPGateway:
    def __init__(self, db: sqlite3.Connection, secrets: SecretBox) -> None:
        self.db = db
        self.secrets = secrets

    def get_server(self, server_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM mcp_servers WHERE server_id=?", (server_id,)).fetchone()
        if row is None:
            raise RuntimeError("MCP server is not configured")
        server = dict(row)
        if not server["enabled"]:
            raise RuntimeError("MCP server is disabled")
        server["env"] = json.loads(self.secrets.decrypt(server["env_enc"]) or "{}")
        server["headers"] = json.loads(self.secrets.decrypt(server["headers_enc"]) or "{}")
        server["tools"] = json.loads(server["tools_json"])
        if server["transport"] not in {"stdio", "sse", "streamable_http"}:
            raise RuntimeError("Unsupported MCP transport")
        if server["transport"] != "stdio" and not server["endpoint"].startswith(("http://", "https://")):
            raise RuntimeError("MCP HTTP endpoint must use HTTP or HTTPS")
        return server

    async def list_tools(self, server_id: str) -> list[dict[str, Any]]:
        server = self.get_server(server_id)
        result = await self._request(server, "tools/list", {})
        tools = result.get("tools", [])
        if not isinstance(tools, list):
            raise RuntimeError("MCP tools/list returned an invalid schema")
        self.db.execute(
            "UPDATE mcp_servers SET tools_json=?,updated_at=CURRENT_TIMESTAMP WHERE server_id=?",
            (json.dumps(tools), server_id),
        )
        self.db.commit()
        return tools

    async def call_tool(
        self, server_id: str, tool: str, arguments: dict[str, Any], *, bot_id: str
    ) -> str:
        server = self.get_server(server_id)
        allowed = server["tools"]
        if allowed and tool not in {item.get("name") for item in allowed}:
            raise RuntimeError("MCP tool is not in the cached allowlist")
        permissions = self.db.execute(
            "SELECT allowlist,denylist FROM bot_mcp_permissions WHERE bot_id=? AND server_id=?",
            (bot_id, server_id),
        ).fetchone()
        if permissions is None:
            raise RuntimeError("MCP server is not enabled for this bot")
        denylist = set(json.loads(permissions["denylist"]))
        allowlist = set(json.loads(permissions["allowlist"]))
        if tool in denylist or (allowlist and tool not in allowlist):
            raise RuntimeError("MCP tool is not permitted")
        result = await self._request(server, "tools/call", {"name": tool, "arguments": arguments})
        return sanitize_output(
            json.dumps(result, ensure_ascii=False), int(server["max_output_chars"])
        )

    async def _request(self, server: dict[str, Any], method: str, params: dict[str, Any]) -> dict[str, Any]:
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        timeout = float(server["timeout_sec"])
        if server["transport"] == "stdio":
            command = server["command"]
            if not command:
                raise RuntimeError("MCP stdio command is not configured")
            command_args = shlex.split(command)
            child_env = {
                **os.environ,
                "PATH": os.pathsep.join(
                    [str(Path(sys.executable).parent), os.environ.get("PATH", "")]
                ),
                **server["env"],
            }
            if server["server_id"] == "duckduckgo":
                child_env["DDG_REF_URL_THRESHOLD"] = "0"
            if command_args and not Path(command_args[0]).is_absolute():
                resolved = shutil.which(command_args[0], path=child_env["PATH"])
                if resolved:
                    command_args[0] = resolved
            process = await asyncio.create_subprocess_exec(
                *command_args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=child_env,
            )
            line = b""
            try:
                if process.stdin is None or process.stdout is None:
                    raise RuntimeError("MCP stdio pipes could not be opened")
                initialize = {
                    "jsonrpc": "2.0", "id": 0, "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "model-bot", "version": "0.1.0"},
                    },
                }
                process.stdin.write((json.dumps(initialize) + "\n").encode())
                await process.stdin.drain()
                init_response = await self._read_stdio_response(process.stdout, 0, timeout)
                if init_response is None:
                    raise RuntimeError("MCP stdio initialization returned no response")
                if "error" in init_response or not isinstance(init_response.get("result"), dict):
                    raise RuntimeError("MCP stdio initialization failed")
                process.stdin.write(
                    (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode()
                )
                await process.stdin.drain()
                process.stdin.write((json.dumps(request) + "\n").encode())
                await process.stdin.drain()
                response = await self._read_stdio_response(process.stdout, request["id"], timeout)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                raise RuntimeError("MCP stdio request timed out")
            finally:
                if process.returncode is None:
                    if process.stdin and not process.stdin.is_closing():
                        process.stdin.close()
                        try:
                            await process.stdin.wait_closed()
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                    try:
                        await asyncio.wait_for(process.wait(), 2)
                    except asyncio.TimeoutError:
                        if process.returncode is None:
                            process.terminate()
                            try:
                                await asyncio.wait_for(process.wait(), 2)
                            except asyncio.TimeoutError:
                                process.kill()
                                await process.wait()
            if process.returncode:
                raise RuntimeError("MCP stdio server exited with an error")
            if response is None:
                raise RuntimeError("MCP stdio server returned no response")
        else:
            endpoint = server["endpoint"]
            headers = dict(server["headers"])
            headers.setdefault("Content-Type", "application/json")
            headers.setdefault("Accept", "application/json, text/event-stream")
            init_request = {
                "jsonrpc": "2.0", "id": 0, "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "model-bot", "version": "0.1.0"},
                },
            }
            async with httpx.AsyncClient(timeout=timeout) as client:
                if server["transport"] == "sse":
                    response = await self._sse_rpc(
                        client, endpoint, headers, init_request, request, timeout
                    )
                else:
                    init_result, session_id = await self._http_rpc(
                        client, endpoint, headers, init_request, None
                    )
                    if init_result is None or "error" in init_result:
                        raise RuntimeError("MCP HTTP initialization failed")
                    init_headers = dict(headers)
                    if session_id:
                        init_headers["Mcp-Session-Id"] = session_id
                    notification = await client.post(
                        endpoint,
                        headers=init_headers,
                        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    )
                    notification.raise_for_status()
                    response, _ = await self._http_rpc(
                        client, endpoint, init_headers, request, session_id
                    )
                    if response is None:
                        raise RuntimeError("MCP server did not return a response")
        if "error" in response:
            raise RuntimeError("MCP server returned a tool error")
        result = response.get("result")
        if not isinstance(result, dict):
            raise RuntimeError("MCP server returned an invalid response")
        return result

    @staticmethod
    async def _read_stdio_response(
        stream: asyncio.StreamReader, expected_id: int, timeout: float
    ) -> dict[str, Any] | None:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            line = await asyncio.wait_for(stream.readline(), remaining)
            if not line:
                return None
            try:
                message = json.loads(line.decode())
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("MCP stdio server returned invalid JSON") from exc
            if not isinstance(message, dict):
                raise RuntimeError("MCP stdio server returned a non-object message")
            if message.get("id") == expected_id:
                return message

    @staticmethod
    async def _http_rpc(
        client: httpx.AsyncClient,
        endpoint: str,
        headers: dict[str, str],
        request: dict[str, Any],
        session_id: str | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        request_headers = dict(headers)
        if session_id:
            request_headers["Mcp-Session-Id"] = session_id
        response = await client.post(endpoint, headers=request_headers, json=request)
        response.raise_for_status()
        session_id = response.headers.get("Mcp-Session-Id", session_id)
        if response.status_code == 202 or not response.content:
            return None, session_id
        if "text/event-stream" in response.headers.get("content-type", ""):
            parsed = None
            for line in response.text.splitlines():
                if line.startswith("data:"):
                    try:
                        parsed = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict) and parsed.get("id") == request.get("id"):
                        break
            if not isinstance(parsed, dict):
                raise RuntimeError("MCP stream did not contain a JSON-RPC response")
            return parsed, session_id
        parsed = response.json()
        if not isinstance(parsed, dict):
            raise RuntimeError("MCP server returned an invalid JSON-RPC response")
        return parsed, session_id

    @staticmethod
    async def _sse_rpc(
        client: httpx.AsyncClient,
        endpoint: str,
        headers: dict[str, str],
        initialize: dict[str, Any],
        request: dict[str, Any],
        timeout: float,
    ) -> dict[str, Any]:
        stream_headers = {**headers, "Accept": "text/event-stream"}
        async with client.stream("GET", endpoint, headers=stream_headers) as stream:
            stream.raise_for_status()
            lines = stream.aiter_lines()
            message_endpoint = ""
            event_name = ""
            while not message_endpoint:
                line = await asyncio.wait_for(lines.__anext__(), timeout)
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:") and event_name == "endpoint":
                    message_endpoint = urljoin(endpoint, line[5:].strip())
            base_url = urlsplit(endpoint)
            message_url = urlsplit(message_endpoint)
            if (message_url.scheme, message_url.hostname, message_url.port) != (
                base_url.scheme, base_url.hostname, base_url.port
            ):
                raise RuntimeError("MCP SSE message endpoint must remain on the configured origin")

            async def post_and_wait(payload: dict[str, Any]) -> dict[str, Any] | None:
                sent = await client.post(message_endpoint, headers=headers, json=payload)
                sent.raise_for_status()
                expected_id = payload.get("id")
                if expected_id is None:
                    return None
                deadline = asyncio.get_running_loop().time() + timeout
                event = ""
                data_lines: list[str] = []
                while True:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    try:
                        line = await asyncio.wait_for(lines.__anext__(), remaining)
                    except StopAsyncIteration as exc:
                        raise RuntimeError("MCP SSE stream closed before returning a response") from exc
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].strip())
                    elif not line and data_lines:
                        if event == "message":
                            try:
                                result = json.loads("\n".join(data_lines))
                            except json.JSONDecodeError:
                                result = None
                            if isinstance(result, dict) and result.get("id") == expected_id:
                                return result
                        event = ""
                        data_lines = []

            init_result = await post_and_wait(initialize)
            if init_result is None or "error" in init_result:
                raise RuntimeError("MCP SSE initialization failed")
            await post_and_wait({"jsonrpc": "2.0", "method": "notifications/initialized"})
            result = await post_and_wait(request)
            if result is None:
                raise RuntimeError("MCP SSE server did not return a response")
            return result
