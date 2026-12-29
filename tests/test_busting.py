from __future__ import annotations

import asyncio
import socket

import pytest

from app.busting.config import BustingConfig, BustingProfile, detect_start_script_defaults
from app.busting.manager import BustingManager
from app.broker.runtime import BrokerRuntime
from app.db import connect, migrate
from app.models import EndpointConfig


def test_start_script_detection_uses_loopback_for_wildcard_listener_and_finds_port():
    detected = detect_start_script_defaults(
        "обработка_изображений.bat",
        b'call llama-server.exe --host 0.0.0.0 --port 9914 --mmproj "vision.mmproj"\n',
    )

    assert detected["module"] == "media_docs"
    assert detected["host"] == "127.0.0.1"
    assert detected["port"] == 9914
    assert detected["api_path"] == "/v1"


def test_start_script_detection_reads_audio_environment_settings():
    detected = detect_start_script_defaults(
        "audio.bat",
        b'set "GIGAAM_HOST=127.0.0.1"\nset "GIGAAM_PORT=9915"\n',
    )

    assert detected["module"] == "stt"
    assert detected["host"] == "127.0.0.1"
    assert detected["port"] == 9915


def test_start_script_detection_recognizes_stable_diffusion_webui_forge():
    detected = detect_start_script_defaults(
        "images.bat",
        b'cd /d "C:\\ai\\webui"\n'
        b'set "COMMANDLINE_ARGS=--listen --port 7860 --api --ckpt model.safetensors"\n'
        b"call webui.bat\n",
    )

    assert detected["module"] == "image_gen"
    assert detected["provider"] == "stable_diffusion_webui"
    assert detected["host"] == "127.0.0.1"
    assert detected["port"] == 7860
    assert detected["api_path"] == ""
    assert detected["health_path"] == "/sdapi/v1/samplers"


def make_manager(tmp_path) -> BustingManager:
    control_path = tmp_path / "control.db"
    migrate(control_path, tmp_path / "jobs.db")
    return BustingManager(connect(control_path), tmp_path)


def test_busting_config_rejects_duplicate_module_assignment():
    with pytest.raises(ValueError, match="assigned to multiple"):
        BustingConfig.model_validate({
            "enabled": True,
            "profiles": [
                {"id": "text", "name": "Text", "modules": ["llm_main"], "start_script": "text.bat"},
                {"id": "vision", "name": "Vision", "modules": ["llm_main"], "start_script": "vision.bat"},
            ],
        })


def test_missing_start_script_profile_keeps_normal_module_route(tmp_path):
    async def scenario() -> None:
        manager = make_manager(tmp_path)
        try:
            config = BustingConfig.model_validate({
                "enabled": True,
                "profiles": [
                    {"id": "not-configured", "name": "Not configured", "modules": ["llm_main"]},
                ],
            })
            await manager.configure(config)
            calls = []

            async def operation(profile):
                calls.append(profile)
                return "normal"

            assert await manager.run_for("llm_main", operation) == "normal"
            assert calls == [None]
            assert manager.status()["process_running"] is False
        finally:
            manager.control_db.close()

    asyncio.run(scenario())


def test_nonempty_but_missing_script_fails_the_configured_profile_explicitly(tmp_path):
    async def scenario() -> None:
        manager = make_manager(tmp_path)
        try:
            await manager.configure(BustingConfig(
                enabled=True,
                profiles=[BustingProfile(
                    id="text",
                    name="Text",
                    modules=["llm_main"],
                    start_script=str(tmp_path / "missing.bat"),
                )],
            ))
            with pytest.raises(RuntimeError, match="Could not activate"):
                await manager.run_for("llm_main", lambda profile: asyncio.sleep(0))
            assert manager.status()["active_profile"] == ""
            assert "RuntimeError" in manager.status()["last_error"]
        finally:
            manager.control_db.close()

    asyncio.run(scenario())


def test_busting_switches_profiles_only_after_previous_request_finishes(tmp_path):
    async def scenario() -> None:
        manager = make_manager(tmp_path)
        profiles = [
            BustingProfile.model_validate({
                "id": "text", "name": "Text", "modules": ["llm_main"],
                "start_script": "text.bat",
            }),
            BustingProfile.model_validate({
                "id": "vision", "name": "Vision", "modules": ["media_docs"],
                "start_script": "vision.bat",
            }),
        ]
        await manager.configure(BustingConfig(enabled=True, profiles=profiles))
        events = []

        async def activate(profile):
            previous = manager._active_profile
            if previous and previous.id != profile.id:
                events.append(f"stopped:{previous.id}")
            manager._active_profile = profile
            events.append(f"ready:{profile.id}")

        async def operation(name, module):
            async def run(profile):
                assert profile is not None
                events.append(f"begin:{name}:{manager._active_profile.id}")
                await asyncio.sleep(0.02)
                events.append(f"end:{name}:{manager._active_profile.id}")
                return name

            return await manager.run_for(module, run)

        manager._ensure_active = activate
        try:
            results = await asyncio.gather(
                operation("request-1", "llm_main"),
                operation("request-2", "media_docs"),
            )
            assert results == ["request-1", "request-2"]
            assert events.index("end:request-1:text") < events.index("stopped:text")
            assert events.index("stopped:text") < events.index("begin:request-2:vision")
        finally:
            manager._active_profile = None
            manager.control_db.close()

    asyncio.run(scenario())


def test_busting_starts_and_stops_only_its_profile_processes(tmp_path):
    async def scenario() -> None:
        def reserve_port() -> int:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                return int(sock.getsockname()[1])

        first_port, second_port = reserve_port(), reserve_port()
        for profile_id, port in (("text", first_port), ("vision", second_port)):
            (tmp_path / f"{profile_id}.py").write_text(
                "import os\n"
                "if os.environ.get('PYTHON') != 'test-python': raise SystemExit(2)\n"
                "if os.environ.get('VENV_DIR') != 'venv-test': raise SystemExit(3)\n"
                "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
                "class Handler(BaseHTTPRequestHandler):\n"
                " def do_GET(self):\n"
                "  self.send_response(200)\n"
                "  self.end_headers()\n"
                " def log_message(self, *args):\n"
                "  return None\n"
                f"HTTPServer(('127.0.0.1', {port}), Handler).serve_forever()\n",
                encoding="utf-8",
            )
        manager = make_manager(tmp_path)
        await manager.configure(BustingConfig(
            enabled=True,
            profiles=[
                BustingProfile(
                    id="text", name="Text", modules=["llm_main"],
                    start_script=str(tmp_path / "text.py"),
                    health_url=f"http://127.0.0.1:{first_port}/health",
                    startup_timeout_sec=10,
                    python_executable="test-python",
                    venv_dir="venv-test",
                ),
                BustingProfile(
                    id="vision", name="Vision", modules=["media_docs"],
                    start_script=str(tmp_path / "vision.py"),
                    health_url=f"http://127.0.0.1:{second_port}/health",
                    startup_timeout_sec=10,
                    python_executable="test-python",
                    venv_dir="venv-test",
                ),
            ],
        ))
        try:
            async def get_profile(module):
                return await manager.run_for(module, lambda profile: asyncio.sleep(0, result=profile.id))

            assert await get_profile("llm_main") == "text"
            first_process = manager._process
            assert first_process and first_process.poll() is None
            assert await get_profile("media_docs") == "vision"
            assert first_process.poll() is not None
            assert manager.status()["active_profile"] == "vision"
        finally:
            await manager.close()
            manager.control_db.close()

    asyncio.run(scenario())


def test_model_profile_overrides_chat_endpoint_and_model_without_mutating_base():
    endpoint = EndpointConfig(
        host="http://127.0.0.1",
        port=9912,
        base_path="/v1",
        model_name="default-model",
        timeout_sec=20,
    )
    profile = BustingProfile(
        id="vision",
        name="Vision",
        modules=["llm_main"],
        start_script="vision.bat",
        endpoint="http://127.0.0.1:9914/v1",
        model_name="vision-model",
    )

    routed = BrokerRuntime._endpoint_for_profile(endpoint, profile)

    assert routed.base_url == "http://127.0.0.1:9914/v1"
    assert routed.model_name == "vision-model"
    assert endpoint.base_url == "http://127.0.0.1:9912/v1"
